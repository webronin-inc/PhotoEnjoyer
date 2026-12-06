"""Регрессионные тесты на исправленные баги. Запуск: pytest -q"""
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).parent.parent
sys.path.insert(0, str(HERE))


# ------------------------------------------------------------------ version
def test_version_parse_accepts_v_prefix():
    from photogrid.version import parse, is_newer
    assert parse("v5.0.2") == (5, 0, 2)
    assert parse("V1.2") == (1, 2)
    assert is_newer("v0.0.0.10", "0.0.0.9") is True


# ------------------------------------------------------------------- config
def _isolated_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))


def test_config_restores_plugin_settings(monkeypatch, tmp_path):
    """watermark/updates сохранялись, но не загружались при старте."""
    _isolated_home(monkeypatch, tmp_path)
    from photogrid.config import Config

    c = Config()
    c.data["watermark"] = {"enabled": True, "text": "hello"}
    c.data["updates"] = {"auto_check": False}
    c["cell_size"] = 1234
    c.save()

    c2 = Config()
    assert c2.data["watermark"] == {"enabled": True, "text": "hello"}
    assert c2.data["updates"] == {"auto_check": False}
    assert c2["cell_size"] == 1234


def test_config_rejects_garbage(monkeypatch, tmp_path):
    _isolated_home(monkeypatch, tmp_path)
    from photogrid.config import Config, DEFAULTS

    c = Config()
    c.path.write_text('{"layout": "нет такой", "mode": "zzz", '
                      '"cell_size": "big", "theme": 5}', encoding="utf-8")
    c2 = Config()
    assert c2["layout"] == DEFAULTS["layout"]
    assert c2["mode"] == DEFAULTS["mode"]
    assert c2["cell_size"] == DEFAULTS["cell_size"]
    assert c2["theme"] == DEFAULTS["theme"]

    c.path.write_text("не json", encoding="utf-8")
    assert Config()["cell_size"] == DEFAULTS["cell_size"]


def test_layout_cells():
    from photogrid.config import layout_cells
    assert layout_cells("1×1 — одно фото") == 1
    assert layout_cells("3×3 — сетка") == 9
    assert layout_cells("неизвестная") == 4


# --------------------------------------------------------------------- core
def test_load_rgb_applies_exif_orientation(tmp_path):
    """Фото с EXIF-поворотом не должны ложиться «на бок»."""
    from PIL import Image
    from photogrid.core import load_rgb

    img = Image.new("RGB", (200, 100), "#ff0000")
    exif = Image.Exif()
    exif[0x0112] = 6            # повернуть на 90° по часовой
    p = tmp_path / "rot.jpg"
    img.save(p, exif=exif)

    out = load_rgb(str(p), "#ffffff")
    assert out.size == (100, 200)


def test_load_rgb_transparency_uses_background(tmp_path):
    from PIL import Image
    from photogrid.core import load_rgb

    p = tmp_path / "t.png"
    Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(p)
    assert load_rgb(str(p), "#00ff00").getpixel((5, 5)) == (0, 255, 0)


def test_load_rgb_releases_file(tmp_path):
    """На Windows открытый файл нельзя удалить — load_rgb должен его закрывать."""
    from PIL import Image
    from photogrid.core import load_rgb

    p = tmp_path / "a.png"
    Image.new("RGB", (10, 10), "#123456").save(p)
    load_rgb(str(p), "#ffffff")
    p.unlink()
    assert not p.exists()


def test_collage_single_cell_and_unknown_layout(tmp_path):
    from PIL import Image
    from photogrid.core import build_collage
    from photogrid.config import DEFAULTS

    p = tmp_path / "a.png"
    Image.new("RGB", (50, 50), "#ff0000").save(p)
    cfg = dict(DEFAULTS, layout="1×1 — одно фото", cell_size=100, border=0)
    assert build_collage([str(p)], cfg).size == (100, 100)

    cfg["layout"] = "несуществующая"       # раньше — KeyError
    assert build_collage([str(p)], cfg).size == (200, 200)


# ------------------------------------------------------------------ updater
class _FakeRoot:
    """Как настоящий Tk: after() кладёт вызов в очередь главного потока,
    он выполняется ПОЗЖЕ — когда рабочий поток уже вышел из блока except."""
    def __init__(self):
        self.queue = []

    def after(self, _ms, fn):
        self.queue.append(fn)

    def run_pending(self, timeout=5):
        import time
        deadline = time.time() + timeout
        while not self.queue and time.time() < deadline:
            time.sleep(0.01)
        time.sleep(0.2)                      # дать потоку завершиться
        while self.queue:
            self.queue.pop(0)()


def test_check_async_reports_errors(monkeypatch):
    """`except ... as e` + lambda давало NameError: ошибка проверки терялась."""
    from photogrid import updater

    def boom(*a, **k):
        raise ValueError("нет сети")
    monkeypatch.setattr(updater, "fetch_manifest", boom)

    got, root = [], _FakeRoot()
    updater.check_async(root, "https://x", lambda i, e: got.append((i, e)))
    root.run_pending()
    assert got, "callback не был вызван"
    info, err = got[0]
    assert info is None
    assert isinstance(err, ValueError) and "нет сети" in str(err)


def test_check_async_success(monkeypatch):
    from photogrid import updater

    monkeypatch.setattr(updater, "fetch_manifest",
                        lambda *a, **k: {"version": "99.0.0"})
    got, root = [], _FakeRoot()
    updater.check_async(root, "https://x", lambda i, e: got.append((i, e)))
    root.run_pending()
    info, err = got[0]
    assert err is None and info["available"] is True


class _FakeResponse:
    def __init__(self, chunks, length):
        self._chunks = list(chunks)
        self.headers = {"Content-Length": str(length)}

    def read(self, _n):
        if not self._chunks:
            return b""
        c = self._chunks.pop(0)
        if isinstance(c, Exception):
            raise c
        return c

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_download_is_atomic(monkeypatch, tmp_path):
    from photogrid import updater

    dest = tmp_path / "plugin.py"
    dest.write_text("OLD", encoding="utf-8")

    # обрыв посреди загрузки
    monkeypatch.setattr(
        updater.urllib.request, "urlopen",
        lambda *a, **k: _FakeResponse([b"abc", OSError("reset")], 6))
    with pytest.raises(OSError):
        updater.download_file("https://x", dest)
    assert dest.read_text(encoding="utf-8") == "OLD"       # старый файл цел
    assert not list(tmp_path.glob("*.part"))               # мусора нет

    # сервер отдал меньше, чем обещал в Content-Length
    monkeypatch.setattr(
        updater.urllib.request, "urlopen",
        lambda *a, **k: _FakeResponse([b"abc"], 10))
    with pytest.raises(IOError):
        updater.download_file("https://x", dest)
    assert dest.read_text(encoding="utf-8") == "OLD"

    # успех
    monkeypatch.setattr(
        updater.urllib.request, "urlopen",
        lambda *a, **k: _FakeResponse([b"NEW"], 3))
    updater.download_file("https://x", dest)
    assert dest.read_text(encoding="utf-8") == "NEW"


def test_plugin_update_sanitizes_name_and_keeps_old_on_bad_sha(monkeypatch,
                                                               tmp_path):
    from photogrid import updater

    monkeypatch.setattr(updater, "external_plugins_dir", lambda: tmp_path)

    def fake_download(url, dest, progress_cb=None, chunk=0):
        Path(dest).write_text("NEW", encoding="utf-8")
        return dest
    monkeypatch.setattr(updater, "download_file", fake_download)

    # попытка выйти за пределы папки плагинов
    rep = updater.apply_plugin_updates(
        [{"name": "../../evil", "url": "https://x"}])
    assert rep[0]["ok"] and rep[0]["name"] == "evil.py"
    assert (tmp_path / "evil.py").exists()
    assert not (tmp_path.parent / "evil.py").exists()

    # неверный sha256 не должен стирать рабочий плагин
    (tmp_path / "good.py").write_text("WORKING", encoding="utf-8")
    rep = updater.apply_plugin_updates(
        [{"name": "good", "url": "https://x", "sha256": "0" * 64}])
    assert not rep[0]["ok"]
    assert (tmp_path / "good.py").read_text(encoding="utf-8") == "WORKING"
    assert not list(tmp_path.glob("*.new"))


def test_updater_unsubscribe():
    from photogrid import updater

    calls = []
    fn = calls.append
    updater.subscribe(fn)
    n = len(calls)
    updater.unsubscribe(fn)
    updater.set_pending(None)
    assert len(calls) == n


# ------------------------------------------------- обновление: диалог и выход
UPDATE_INFO = {
    "available": True, "current": "1.0.0.0", "remote": "9.9.9.9",
    "release_date": "2026-12-02", "notes": "тест", "plugins": [],
    "download_url": "https://example.invalid/setup.exe", "sha256": "0" * 64,
    "homepage": "",
}


def _pump(root, sec=0.2):
    end = time.time() + sec
    while time.time() < end:
        try:
            root.update()
        except Exception:
            return
        time.sleep(0.005)


def _pump_until(root, cond, timeout=6.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            root.update()
        except Exception:
            return cond()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _state(widget):
    """Состояние ttk-кнопки строкой (cget отдаёт Tcl-объект index)."""
    return str(widget.cget("state"))


@pytest.fixture
def tk_root():
    """Настоящий Tk-корень; ошибки колбэков копятся в root._errors."""
    tk = pytest.importorskip("tkinter")
    root, last = None, None
    # после уничтожения предыдущего корня Tk на Windows изредка не отдаёт
    # новый с первого раза — короткая повторная попытка убирает флейк
    for _ in range(3):
        try:
            root = tk.Tk()
            break
        except tk.TclError as exc:
            last = exc
            time.sleep(0.05)
    if root is None:
        pytest.skip(f"нет дисплея для Tk: {last!r}")
    root.geometry("300x200+20+20")
    root._errors = []
    root.report_callback_exception = lambda *a: root._errors.append(a)
    yield root
    try:
        root.destroy()
    except tk.TclError:
        pass


class _StubHost:
    """Минимальный хост, как _HubServiceHost для диалога обновления."""

    def __init__(self, root):
        from photogrid.theme import DARK
        self.root = root
        self.palette = DARK
        self.config = SimpleNamespace(data={"updates": {}})
        self.exit_calls = []

    def request_exit_for_update(self, delay_ms=0):
        self.exit_calls.append(delay_ms)


def _write_with_progress(dest, progress_cb=None):
    """Фейковая «загрузка»: 1 КБ файла и два шага прогресса."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = b"x" * 1024
    with open(dest, "wb") as f:
        f.write(data[:512])
        if progress_cb:
            progress_cb(512, 1024)
        f.write(data[512:])
        if progress_cb:
            progress_cb(1024, 1024)
    return dest


def _patch_update_network(monkeypatch, launched, download=None):
    """Подменяет сеть/установщик так, как будто мы собранный EXE."""
    from photogrid import updater

    monkeypatch.setattr(updater, "is_frozen", lambda: True)
    monkeypatch.setattr(updater, "verify_sha256", lambda path, expected: True)
    monkeypatch.setattr(updater, "launch_installer",
                        lambda path: launched.append(str(path)))
    if download is None:
        download = lambda url, dest, progress_cb=None, chunk=0: _write_with_progress(
            dest, progress_cb)
    monkeypatch.setattr(updater, "download_file", download)


def test_update_dialog_reaches_installer_and_requests_exit(tk_root, monkeypatch):
    """(а) «Обновить сейчас» доходит до запуска установщика и просит выход.

    Раньше фоновый поток звал self.top.after(...) и app.root.after(...) —
    в меню главный поток ждёт в wait_variable, и это падало с RuntimeError
    «main thread is not in main loop»: кнопка оставалась выключенной, а
    установщик ждал закрытия приложения.
    """
    from photogrid.plugins import updater_ui

    launched = []
    _patch_update_network(monkeypatch, launched)
    # выход не откладываем: тест не должен ждать 0,8 с
    monkeypatch.setattr(updater_ui._UpdateDialog, "EXIT_DELAY_MS", 0)

    host = _StubHost(tk_root)
    dialog = updater_ui._UpdateDialog(host, UPDATE_INFO)
    statuses = []
    orig_status = dialog._set_status
    dialog._set_status = lambda text: (statuses.append(str(text)),
                                       orig_status(text))

    dialog._install()
    assert dialog._installing is True
    assert _state(dialog.install_btn) == "disabled"

    assert _pump_until(tk_root, lambda: host.exit_calls, 8), statuses
    assert any("Запуск установщика" in s for s in statuses), statuses
    assert launched and launched[0].endswith(".exe")
    assert not tk_root._errors


def test_update_dialog_error_restores_buttons(tk_root, monkeypatch):
    """(б) ошибка загрузки → кнопки снова активны, статус начинается с «Ошибка»."""
    from photogrid.plugins import updater_ui

    launched = []

    def boom(url, dest, progress_cb=None, chunk=0):
        if progress_cb:
            progress_cb(256, 1024)
        raise OSError("нет сети")

    _patch_update_network(monkeypatch, launched, download=boom)
    monkeypatch.setattr(updater_ui._UpdateDialog, "EXIT_DELAY_MS", 0)

    host = _StubHost(tk_root)
    dialog = updater_ui._UpdateDialog(host, UPDATE_INFO)
    dialog._install()

    assert _pump_until(
        tk_root, lambda: dialog.status.cget("text").startswith("Ошибка"), 8)
    assert "нет сети" in dialog.status.cget("text")
    assert dialog._installing is False
    assert _state(dialog.install_btn) == "normal"
    assert _state(dialog.later_btn) == "normal"
    assert launched == []                    # установщик не запускали
    assert host.exit_calls == []             # приложение не закрываем
    dialog._close_dialog()


def test_update_dialog_timeout_restores_buttons(tk_root, monkeypatch):
    """Страховка: дольше 5 минут — ошибка и активные кнопки, а не вечное ожидание."""
    from photogrid.plugins import updater_ui

    launched = []

    def slow(url, dest, progress_cb=None, chunk=0):
        time.sleep(0.4)
        return _write_with_progress(dest, progress_cb)

    _patch_update_network(monkeypatch, launched, download=slow)
    monkeypatch.setattr(updater_ui._UpdateDialog, "EXIT_DELAY_MS", 0)

    host = _StubHost(tk_root)
    dialog = updater_ui._UpdateDialog(host, UPDATE_INFO)
    dialog._install()
    # как будто прошло больше DOWNLOAD_TIMEOUT
    dialog._deadline = time.monotonic() - 1

    assert _pump_until(
        tk_root,
        lambda: "время ожидания" in dialog.status.cget("text"), 5)
    assert _state(dialog.install_btn) == "normal"
    assert _state(dialog.later_btn) == "normal"
    assert dialog._installing is False
    time.sleep(0.5)                 # опоздавший воркер не должен запустить EXE
    _pump(tk_root, 0.2)
    assert launched == []
    dialog._close_dialog()
    assert not tk_root._errors


def test_update_dialog_manual_restart_when_not_frozen(tk_root, monkeypatch):
    """(4) из исходников установщик не запускаем: «Перезапустите вручную»."""
    from photogrid import updater
    from photogrid.plugins import updater_ui

    launched = []
    _patch_update_network(monkeypatch, launched)
    monkeypatch.setattr(updater, "is_frozen", lambda: False)

    host = _StubHost(tk_root)
    dialog = updater_ui._UpdateDialog(host, UPDATE_INFO)
    dialog._install()
    assert _pump_until(
        tk_root, lambda: "Перезапустите" in dialog.status.cget("text"), 5)
    assert launched == []
    assert host.exit_calls == []
    dialog._close_dialog()


def test_run_installer_and_exit_uses_request_exit(monkeypatch):
    """Запуск установщика не зовёт on_close напрямую — только request_exit."""
    from photogrid import updater

    launched = []
    monkeypatch.setattr(updater, "launch_installer",
                        lambda path: launched.append(str(path)))

    class Host:
        def __init__(self):
            self.root = object()          # Tk не нужен: request_exit есть
            self.calls = []

        def request_exit_for_update(self, delay_ms=0):
            self.calls.append(delay_ms)

    host = Host()
    updater.run_installer_and_exit("setup.exe", host, delay_ms=700)
    assert launched == ["setup.exe"]
    assert host.calls == [700]


def test_run_installer_and_exit_without_on_close_does_not_raise(monkeypatch):
    """У лёгкого хоста нет on_close/root — старый код падал в фоновом потоке."""
    from photogrid import updater

    monkeypatch.setattr(updater, "launch_installer", lambda path: None)

    class OldHost:
        pass

    updater.run_installer_and_exit("setup.exe", OldHost())   # не должно упасть
    updater.run_installer_and_exit("setup.exe", None)


def test_hub_host_requests_exit_without_destroying_menu_root(tk_root, monkeypatch,
                                                             tmp_path):
    """Выход из меню: хост зовёт владельца, а корень закрывает app.py."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    from photogrid.app import _HubServiceHost

    host = _HubServiceHost(tk_root, None)
    called = []
    host._on_exit = lambda: called.append(1)
    host.request_exit_for_update()
    assert _pump_until(tk_root, lambda: called, 3)
    assert called == [1]
    assert tk_root.winfo_exists()            # destroy здесь вешает vwait


def test_hub_host_exit_without_owner_closes_root(monkeypatch, tmp_path):
    """Хост без владельца (тесты/скрипты) закрывает корень сам."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("нет дисплея для Tk")
    from photogrid.app import _HubServiceHost

    host = _HubServiceHost(root, None)
    host.request_exit_for_update()
    end = time.time() + 3
    alive = True
    while time.time() < end:
        try:
            root.update()
            alive = bool(root.winfo_exists())
        except tk.TclError:
            alive = False
        if not alive:
            break
        time.sleep(0.01)
    assert not alive


def _walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from _walk(child)


def _padx(widget):
    value = widget.pack_info().get("padx", 0)
    if isinstance(value, (tuple, list)):
        return int(value[0])
    if isinstance(value, str):
        parts = value.split()
        return int(parts[0]) if parts else 0
    return int(value)


def test_about_has_no_check_updates_button(tk_root):
    """(в) В «О программе» нет кнопки проверки обновлений и её пустого места."""
    from photogrid.screens import about
    from photogrid.theme import DARK

    class _App:
        palette = DARK
        plugin_flags = {}
        root = None

        def __init__(self, root):
            self.root = root

        def _on_update_click(self):        # кнопка не должна его звать
            raise AssertionError("Кнопка «Проверить обновления» вернулась")

    app = _App(tk_root)
    top = about.show_about(app)
    _pump(tk_root, 0.4)

    widgets = list(_walk(top))
    texts = []
    for widget in widgets:
        try:
            if "text" in widget.keys():
                texts.append(str(widget.cget("text")))
        except Exception:
            pass
    assert "Проверить обновления" not in texts
    assert "Горячие клавиши" in texts and "GitHub" in texts

    # первый кнопочный ряд начинается без пустого левого отступа
    buttons = [w for w in widgets if w.winfo_class() == "Button"]
    hotkeys = next(b for b in buttons if b.cget("text") == "Горячие клавиши")
    github = next(b for b in buttons if b.cget("text") == "GitHub")
    assert hotkeys.master is github.master
    assert hotkeys.master.pack_slaves()[0] is hotkeys
    assert _padx(hotkeys) == 0
    assert _padx(github) == 8

    source = Path(about.__file__).read_text(encoding="utf-8")
    assert "Проверить обновления" not in source
    top.destroy()


# -------------------------------------------------- UI-зависимые (нужен tkinter)
def test_batch_collect_jobs(tmp_path):
    pytest.importorskip("tkinter")
    from PIL import Image
    from photogrid.screens import batch

    class Var:
        def __init__(self, v):
            self.v = v

        def get(self):
            return self.v

    def make(folder, n):
        folder.mkdir(parents=True, exist_ok=True)
        for i in range(n):
            Image.new("RGB", (4, 4)).save(folder / f"{i}.png")

    make(tmp_path / "a" / "same", 4)
    make(tmp_path / "b" / "same", 4)         # то же имя папки, другой родитель
    make(tmp_path / "out", 4)                # папка результата внутри входной
    make(tmp_path / "few", 2)

    logs = []
    jobs = batch._collect_jobs({"recursive": Var(True)}, str(tmp_path),
                               str(tmp_path / "out"), 4, logs.append)
    names = [n for n, _ in jobs]
    assert len(names) == 2 and len(set(names)) == 2      # без коллизий имён
    assert all(len(photos) == 4 for _, photos in jobs)
    assert not any("out" in n for n in names)            # результат не обходится

    # раскладка на 1 фото → задание на каждое фото
    jobs = batch._collect_jobs({"recursive": Var(False)}, str(tmp_path / "few"),
                               str(tmp_path / "x"), 1, logs.append)
    assert len(jobs) == 2


# ------------------------------------------------ целостность: сборка/старт
def test_build_files_index_schema_and_exclusions(tmp_path):
    """build.py пишет files.json рядом с exe: размеры, sha256, без логов/tmp."""
    import hashlib
    import json

    import build
    from photogrid.version import __version__

    app_dir = tmp_path / "EcoBuroSystem"
    (app_dir / "_internal" / "nested").mkdir(parents=True)
    (app_dir / "EcoBuroSystem.exe").write_bytes(b"exe-bytes")
    (app_dir / "_internal" / "python313.dll").write_bytes(b"dll-bytes")
    (app_dir / "_internal" / "nested" / "data.bin").write_bytes(b"data")
    (app_dir / "run.log").write_bytes(b"log")
    (app_dir / "update.tmp").write_bytes(b"tmp")
    (app_dir / "files.json").write_text("{}", encoding="utf-8")   # старый индекс

    target = build.write_files_index(app_dir)
    assert target == app_dir / "files.json"
    payload = json.loads(target.read_text(encoding="utf-8"))

    assert payload["version"] == __version__
    assert payload["generated"].endswith("Z")
    files = payload["files"]
    assert set(files) == {
        "EcoBuroSystem.exe",
        "_internal/python313.dll",
        "_internal/nested/data.bin",
    }
    for rel, meta in files.items():
        data = (app_dir / rel).read_bytes()
        assert meta["size"] == len(data)
        assert meta["sha256"] == hashlib.sha256(data).hexdigest()
    assert all("\\" not in rel for rel in files)      # POSIX-разделители


def test_build_files_index_missing_dir_returns_none(tmp_path):
    import build
    assert build.write_files_index(tmp_path / "nope") is None


def test_startup_integrity_skips_silently_without_files_json(tmp_path, monkeypatch):
    """Dev/старая сборка: нет files.json — ни сплэша с ошибкой, ни исключения."""
    from photogrid import integrity
    from photogrid import app as app_module

    integrity.clear_cache()
    monkeypatch.setattr(integrity, "find_exe_dir", lambda: tmp_path)
    monkeypatch.setattr(sys, "argv", ["PhotoEnjoyer", "--no-splash"])
    splash, index = app_module._startup_integrity(None)   # root не нужен
    assert splash is None and index is None
    assert integrity.check_fast(tmp_path)["skipped"] is True


def test_updater_startup_status_text(monkeypatch):
    from photogrid import updater

    updater.set_pending(None)
    assert updater.startup_status_text() is None
    updater.set_pending({"available": True, "remote": "1.3.3"})
    assert updater.startup_status_text() == "✓ 1.3.3 — доступна"
    updater.set_pending({"available": False, "remote": "1.3.3"})
    assert updater.startup_status_text() == "✓ актуальна"
    updater.set_pending(None)
