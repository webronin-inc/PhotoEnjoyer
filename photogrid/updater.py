"""Ядро системы обновлений: проверка, скачивание, применение."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

from .version import __version__, compare, is_newer
from . import branding
import threading

# URL по умолчанию — замените на свой при публикации
DEFAULT_MANIFEST_URL = branding.APP_MANIFEST_URL


class DownloadCancelled(Exception):
    """Пользователь отменил скачивание (кнопка «Отмена» в диалоге)."""


# ---------- окружение ----------
def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    """Папка, где лежит EXE (или корень проекта при запуске из исходников)."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def user_data_dir() -> Path:
    """Куда писать данные пользователя (настройки, плагины, кэш)."""
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        return base / branding.APP_SLUG
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / branding.APP_SLUG
    base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / branding.APP_SLUG


def external_plugins_dir() -> Path:
    """Пользовательская папка для внешних плагинов (всегда доступна на запись)."""
    d = user_data_dir() / "plugins"
    d.mkdir(parents=True, exist_ok=True)
    return d


def portable_plugins_dir() -> Path:
    """Папка плагинов рядом с EXE (portable-режим, только чтение)."""
    return app_dir() / "plugins"


def current_exe() -> Path:
    if is_frozen():
        return Path(sys.executable).resolve()
    return None


# ---------- проверка ----------
def fetch_manifest(url: str, timeout: int = 10,
                   require_signature: bool = True) -> dict:
    req = urllib.request.Request(url, headers={
        "User-Agent": branding.user_agent(),
        "Cache-Control": "no-cache",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))

    if require_signature:
        if not verify_manifest_signature(data):
            raise ValueError(
                "Манифест не подписан или подпись неверна — обновление отклонено"
            )
    return data


def analyze(manifest: dict) -> dict:
    """Возвращает инфо об обновлении: available, version, notes, ...

    Поле ``patch`` — необязательный блок манифеста для дельта-обновления::

        "patch": {"from_version": "1.4.0.0", "url": "...",
                  "sha256": "...", "size": 1234567}

    ``patch_available`` истинно только когда одновременно: есть новая
    версия, блок ``patch`` полон и ``from_version`` совпадает с текущей
    версией. Иначе клиент обязан идти полным путём через установщик:
    наложить патч на чужую версию нельзя.
    """
    remote = (manifest.get("version") or "").strip()
    patch = manifest.get("patch")
    if not isinstance(patch, dict):
        patch = {}
    else:
        patch = dict(patch)
    patch_from = str(patch.get("from_version") or "").strip()
    patch_ok = bool(
        remote
        and is_newer(remote, __version__)
        and patch_from
        and compare(patch_from, __version__) == 0
        and str(patch.get("url") or "").strip()
        and str(patch.get("sha256") or "").strip()
    )
    info = {
        "current": __version__,
        "remote": remote,
        "available": bool(remote) and is_newer(remote, __version__),
        "notes": manifest.get("notes", ""),
        "release_date": manifest.get("release_date", ""),
        "download_url": manifest.get("download_url", ""),
        "sha256": manifest.get("sha256", ""),
        "plugins": manifest.get("plugins", []) or [],
        "homepage": manifest.get("homepage", ""),
        "patch": patch,
        "patch_available": patch_ok,
    }
    return info


def update_method(info: dict) -> str:
    """Какой путь выбрать: ``"patch"`` (дельта) или ``"installer"`` (полный).

    Единственное условие быстрого пути — ``patch_available`` из
    :func:`analyze`. Любая нестыковка версий/хэша автоматически возвращает
    полный установщик, поэтому старые релизы и битые манифесты продолжают
    обновляться как раньше.
    """
    return "patch" if (info or {}).get("patch_available") else "installer"


def format_size(size) -> str:
    """Размер в человекочитаемом виде для диалога («12,3 МБ»)."""
    try:
        value = int(size)
    except (TypeError, ValueError):
        return "—"
    if value >= 1 << 20:
        return f"{value / (1 << 20):.1f} МБ"
    if value >= 1 << 10:
        return f"{value / (1 << 10):.0f} КБ"
    return f"{value} Б"


def patch_zip_path(to_version: str) -> Path:
    """Куда кладётся скачанный патч: ``<APPDATA>\\PhotoEnjoyer\\updates\\<to>.zip``."""
    name = str(to_version or "update").strip() or "update"
    # версия приходит из манифеста — никаких разделителей пути в имени
    name = "".join(ch for ch in name if ch.isalnum() or ch in "._-")
    directory = user_data_dir() / "updates"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{name}.zip"



# ---------- скачивание ----------
def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download_file(url: str, dest: Path,
                  progress_cb=None, chunk: int = 65536,
                  cancel_cb=None) -> Path:
    """Скачивает url в dest. progress_cb(got_bytes, total_bytes|None).

    Пишет во временный *.part и подменяет файл только после полной загрузки,
    поэтому обрыв связи не оставляет повреждённый файл (особенно важно для
    плагинов, которые потом исполняются).

    ``cancel_cb`` — необязательная функция без аргументов: если вернёт True,
    загрузка прерывается исключением :class:`DownloadCancelled`, а ``.part``
    удаляется. Используется кнопкой «Отмена» в диалоге обновления.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers={
        "User-Agent": branding.user_agent(),
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            total = None
            try:
                total = int(r.headers.get("Content-Length") or 0) or None
            except Exception:
                pass
            got = 0
            with open(part, "wb") as f:
                while True:
                    if cancel_cb is not None and cancel_cb():
                        raise DownloadCancelled("загрузка отменена")
                    buf = r.read(chunk)
                    if not buf:
                        break
                    f.write(buf)
                    got += len(buf)
                    if progress_cb:
                        progress_cb(got, total)
            if total and got != total:
                raise IOError(f"загрузка оборвана: получено {got} из {total} байт")
        os.replace(part, dest)
    except BaseException:
        try:
            part.unlink()
        except OSError:
            pass
        raise
    return dest


def verify_sha256(path: Path, expected: str) -> bool:
    if not expected:
        return True  # проверка не задана
    return _sha256_file(path).lower() == expected.lower()


# ---------- дельта-обновление (patch) ----------
def download_patch(info: dict, progress_cb=None, cancel_cb=None,
                   dest: Path | None = None) -> Path:
    """Скачать и проверить ``patch-*.zip`` из манифеста.

    Хэш берётся из уже проверенного (подписанного) манифеста. При
    несовпадении файл удаляется и бросается ``ValueError``: применять
    повреждённый архив нельзя, клиент остаётся на установщике.
    """
    patch = (info or {}).get("patch") or {}
    if not (info or {}).get("patch_available"):
        raise ValueError("быстрое обновление недоступно для этой версии")
    url = str(patch.get("url") or "").strip()
    if not url:
        raise ValueError("в манифесте нет ссылки на патч")
    target = Path(dest) if dest is not None else patch_zip_path(
        (info or {}).get("remote") or "")
    target.parent.mkdir(parents=True, exist_ok=True)
    download_file(url, target, progress_cb=progress_cb,
                  cancel_cb=cancel_cb)
    expected = str(patch.get("sha256") or "").strip()
    if expected and not verify_sha256(target, expected):
        try:
            target.unlink()
        except OSError:
            pass
        raise ValueError("sha256 патча не совпадает — файл повреждён или подменён")
    return target


def launch_patch_helper(zip_path, to_version: str, pid=None,
                        sha256: str = "") -> bool:
    """Запустить helper ``--apply-patch`` и вернуть управление.

    Helper — копия ``EcoBuroSystem.exe`` в ``%LOCALAPPDATA%\\PhotoEnjoyer\\
    helper``. Копия нужна потому, что процесс, запущенный из каталога
    приложения, держит открытыми ``base_library.zip``/``python313.dll`` —
    заменить их на живом процессе Windows нельзя. Копия ждёт наш pid,
    меняет файлы настоящего каталога и перезапускает приложение.
    """
    if not is_frozen():
        return False
    exe = current_exe()
    if exe is None:
        return False
    from . import patch_update
    try:
        helper_exe = patch_update.prepare_helper_copy(
            exe.parent, Path(zip_path), patch_update.helper_copy_dir())
    except Exception as exc:          # noqa: BLE001 — копия не должна ронять UI
        try:
            print(f"[update] копия helper'а не создана: {exc}")
        except Exception:
            pass
        return False
    if helper_exe is None:
        return False

    args = [
        str(helper_exe), "--apply-patch", str(Path(zip_path)),
        "--wait-pid", str(int(pid if pid is not None else os.getpid())),
        "--to-version", str(to_version or ""),
        "--app-dir", str(exe.parent),
    ]
    if sha256:
        args += ["--sha256", str(sha256)]
    DETACHED_PROCESS = 0x00000008
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    try:
        subprocess.Popen(args, cwd=str(helper_exe.parent), close_fds=True,
                         creationflags=DETACHED_PROCESS |
                                       CREATE_NEW_PROCESS_GROUP)
        return True
    except OSError as exc:
        try:
            print(f"[update] не удалось запустить helper патча: {exc}")
        except Exception:
            pass
        return False



# ---------- применение (подмена exe) ----------
def schedule_self_replace(new_exe: Path) -> bool:
    """Планирует подмену работающего EXE при выходе. True — если сработало.

    Windows: bat-скрипт с циклом попыток.
    Linux/macOS: sh-скрипт.
    """
    if not is_frozen():
        return False
    cur = current_exe()
    if cur is None:
        return False

    tmp = Path(tempfile.mkdtemp(prefix="photogrid_upd_"))
    helper = tmp / ("update.bat" if os.name == "nt" else "update.sh")

    if os.name == "nt":
        script = f"""@echo off
:wait
move /y "{cur}" "{cur}.old" >nul 2>&1
if errorlevel 1 (
    timeout /t 1 /nobreak >nul
    goto wait
)
move /y "{new_exe}" "{cur}" >nul 2>&1
if errorlevel 1 (
    move /y "{cur}.old" "{cur}" >nul 2>&1
    exit /b 1
)
start "" "{cur}"
del "{cur}.old" >nul 2>&1
del "%~f0" >nul 2>&1
"""
    else:
        script = f"""#!/bin/sh
while ! mv -f "{cur}" "{cur}.old" 2>/dev/null; do sleep 1; done
mv -f "{new_exe}" "{cur}"
chmod +x "{cur}"
"{cur}" &
sleep 1
rm -f "{cur}.old"
rm -f "$0"
"""
    helper.write_text(script, encoding="utf-8")
    if os.name != "nt":
        os.chmod(helper, 0o755)

    try:
        if os.name == "nt":
            subprocess.Popen(["cmd", "/c", str(helper)],
                             creationflags=subprocess.DETACHED_PROCESS |
                                           subprocess.CREATE_NEW_PROCESS_GROUP,
                             close_fds=True)
        else:
            subprocess.Popen(["/bin/sh", str(helper)],
                             start_new_session=True, close_fds=True)
        return True
    except Exception as e:
        print(f"schedule_self_replace failed: {e}")
        return False


# ---------- применение обновления плагинов ----------
def apply_plugin_updates(plugins: list, progress_cb=None) -> list:
    """Скачивает и раскладывает внешние плагины в <app_dir>/plugins/.

    Каждый элемент: {name, url, sha256}
    Возвращает список отчётов: {name, ok, error}
    """
    target_dir = external_plugins_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    reports = []
    for item in plugins:
        name = item.get("name")
        url = item.get("url")
        sha = item.get("sha256", "")
        if not name or not url:
            continue
        # только имя файла — защита от "../../x.py" в манифесте
        name = Path(str(name)).name
        if not name or name.startswith("."):
            continue
        if not name.endswith(".py"):
            name += ".py"
        dest = target_dir / name
        report = {"name": name, "ok": False, "error": None}
        staged = dest.with_name(dest.name + ".new")
        try:
            # сначала во временный файл, проверяем, и только потом заменяем —
            # чтобы неудачное обновление не стёрло рабочий плагин
            download_file(url, staged, progress_cb=progress_cb)
            if sha and not verify_sha256(staged, sha):
                raise ValueError("sha256 mismatch")
            os.replace(staged, dest)
            report["ok"] = True
        except Exception as e:
            report["error"] = str(e)
            try:
                staged.unlink()
            except OSError:
                pass
        reports.append(report)
    return reports
# =====================================================================
#  СИГНАЛЬНАЯ ШИНА (для бейджика обновления в UI)
# =====================================================================
_listeners = []
_pending = {"info": None}


def subscribe(fn):
    """Подписка на изменения состояния обновления. fn(info|None)."""
    _listeners.append(fn)
    try:
        fn(_pending["info"])
    except Exception:
        pass


def unsubscribe(fn):
    """Отписка (нужна при перезагрузке интерфейса, чтобы не копились слушатели)."""
    try:
        _listeners.remove(fn)
    except ValueError:
        pass


def set_pending(info):
    """Установить/сбросить уведомление о доступном обновлении."""
    _pending["info"] = info
    for fn in list(_listeners):
        try:
            fn(info)
        except Exception:
            pass


def get_pending():
    return _pending["info"]


def startup_status_text():
    """Короткая строка для сплэша: результат последней проверки обновлений.

    ``None`` — проверка ещё не завершилась (сплэш честно оставит «…» и
    закроется, не дожидаясь сети). Формат: «✓ 1.3.3 — доступна» /
    «✓ актуальна».
    """
    info = get_pending()
    if not isinstance(info, dict):
        return None
    if info.get("available"):
        remote = str(info.get("remote") or "").strip()
        return f"✓ {remote} — доступна" if remote else "✓ доступна"
    return "✓ актуальна"


# =====================================================================
#  АСИНХРОННАЯ ПРОВЕРКА
# =====================================================================
def check_async(root, url, callback, timeout=10):
    """Проверяет манифест в фоне. callback(info|None, exception|None) в UI-потоке."""
    def worker():
        info, err = None, None
        try:
            manifest = fetch_manifest(url, timeout=timeout)
            info = analyze(manifest)
            info["_checked_url"] = url
        except Exception as e:
            # Python 3 удаляет `e` при выходе из except — в lambda её
            # использовать нельзя (NameError), поэтому сохраняем явно.
            err = e
        try:
            root.after(0, lambda: callback(info, err))
        except Exception:
            pass  # окно уже закрыто
    threading.Thread(target=worker, daemon=True).start()


def perform_check(app, silent=False, on_done=None):
    """Полный цикл проверки: URL → запрос → установка состояния."""
    url = app.config.data.get("updates", {}).get("manifest_url", "")
    if not url or "example.com" in url or "USER/REPO" in url:
        if on_done:
            on_done(None, "url_not_configured")
        return

    if not silent:
        app.set_status("Проверка обновлений…")

    def done(info, err):
        if info is not None:
            set_pending(info if info.get("available") else None)
        if on_done:
            on_done(info, err)

    check_async(app.root, url, done)


# =====================================================================
#  ОПРЕДЕЛЕНИЕ ТИПА УСТАНОВКИ
# =====================================================================
def is_installed_via_inno() -> bool:
    """True — если EXE поставлен через Inno Setup (есть unins*.exe рядом)."""
    if not is_frozen():
        return False
    d = current_exe().parent
    for pat in ("unins*.exe", "unins*.dat"):
        if list(d.glob(pat)):
            return True
    return False


# =====================================================================
#  УСТАНОВКА ОБНОВЛЕНИЯ (установщик в тихом режиме)
# =====================================================================
def launch_installer(installer_path):
    """Запускает установщик отдельным процессом и сразу возвращает управление.

    Через os.startfile (ShellExecute): на Windows процесс запускается
    через explorer, становится независимым и переживает нашу смерть, как
    будто пользователь кликнул по ярлыку. Ничего не делает с Tk, поэтому
    вызывать можно и из фонового потока. Закрытие приложения — отдельный
    шаг в главном потоке (``App.request_exit_for_update``).
    """
    from pathlib import Path
    from datetime import datetime

    cur = current_exe()
    if cur is None:
        raise RuntimeError("не удалось определить путь к EXE")

    work_dir = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / branding.APP_SLUG
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        work_dir = Path(tempfile.gettempdir())

    # Копия установщика в путь без кириллицы
    local_setup = work_dir / Path(installer_path).name
    try:
        shutil.copy2(installer_path, local_setup)
    except Exception:
        local_setup = Path(installer_path)

    launch_log = work_dir / "launch.log"
    install_log = work_dir / "install.log"

    def log(msg):
        try:
            with open(launch_log, "a", encoding="utf-8") as f:
                f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
        except Exception:
            pass

    log("=== Запуск обновления ===")
    log(f"Текущий EXE: {cur}")
    log(f"Установщик:  {local_setup}")

    if os.name == "nt":
        flags = ["/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                 "/CLOSEAPPLICATIONS", "/FORCECLOSEAPPLICATIONS"]
        # путь с пробелами должен быть в кавычках
        args = " ".join(flags) + f' "/LOG={install_log}"'

        log(f"os.startfile: {local_setup}")
        log(f"args: {args}")

        try:
            # ShellExecuteW запускает процесс через explorer —
            # он НЕ является дочерним и переживёт нашу смерть.
            os.startfile(str(local_setup), "open", args)
            log("✓ os.startfile выполнен")
        except Exception as e:
            log(f"✗ os.startfile упал: {e}")
            # Фоллбэк: обычный Popen (аргументы списком — без split по пробелам)
            DETACHED_PROCESS = 0x00000008
            CREATE_NEW_PROCESS_GROUP = 0x00000200
            subprocess.Popen(
                [str(local_setup)] + flags + [f"/LOG={install_log}"],
                creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                close_fds=True,
            )
            log("Запущен фоллбэк через Popen")
    else:
        subprocess.Popen([str(local_setup), "/SILENT"], start_new_session=True)


def run_installer_and_exit(installer_path, app=None, delay_ms: int = 800):
    """Запускает установщик и просит приложение корректно закрыться.

    ВАЖНО: вызывать только из главного потока Tk. Раньше эта функция сама
    делала ``app.root.after(delay_ms, app.on_close)``; из фонового потока
    (так её звал диалог обновления) в меню это падало с
    ``RuntimeError: main thread is not in main loop`` — главный поток ждёт в
    ``wait_variable``, а не в ``mainloop``. Установщик при этом уже стартовал
    и ждал закрытия приложения, которое не закрывалось: пользователь видел
    «зависание». Поэтому диалог обновления зовёт ``launch_installer()`` в
    фоне, а выход — ``request_exit_for_update()`` в главном потоке.

    Если у хоста нет ``request_exit_for_update`` (старый код), используется
    ``on_close`` — но только когда он действительно есть.
    """
    launch_installer(installer_path)
    if app is None:
        return
    request = getattr(app, "request_exit_for_update", None)
    if callable(request):
        request(delay_ms=delay_ms)
        return
    # совместимость: у произвольного хоста может не быть ни метода, ни root
    root = getattr(app, "root", None)
    on_close = getattr(app, "on_close", None)
    if root is not None and callable(on_close):
        root.after(int(delay_ms), on_close)


# ---------- подпись Ed25519 ----------
def _load_public_key():
    """Публичный ключ, вшитый в приложение."""
    from pathlib import Path
    try:
        from cryptography.hazmat.primitives import serialization
    except ImportError:
        return None

    # Ищем рядом с модулем (при запуске из .py)
    here = Path(__file__).parent / "public_key.pem"
    # Или внутри распакованного PyInstaller bundle
    if not here.exists():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            here = Path(meipass) / "photogrid" / "public_key.pem"
    if not here.exists():
        return None

    pem = here.read_bytes()
    return serialization.load_pem_public_key(pem)


def verify_manifest_signature(manifest: dict) -> bool:
    """Проверяет Ed25519-подпись манифеста.

    Манифест должен содержать поле 'signature' (base64).
    Подписывается канонизированный JSON БЕЗ поля signature.
    Если поле signature отсутствует — возвращаем False (строгий режим).
    """
    sig_b64 = manifest.get("signature")
    if not sig_b64:
        return False

    try:
        import base64
        from cryptography.exceptions import InvalidSignature
    except ImportError:
        print("cryptography не установлена — подпись не проверяется")
        return False

    pub = _load_public_key()
    if pub is None:
        print("Публичный ключ не найден — подпись не проверяется")
        return False

    # Канонизация: копия манифеста без signature, стабильный JSON
    payload = {k: v for k, v in manifest.items() if k != "signature"}
    canonical = json.dumps(payload, ensure_ascii=False,
                           sort_keys=True, separators=(",", ":")).encode("utf-8")

    try:
        pub.verify(base64.b64decode(sig_b64), canonical)
        return True
    except InvalidSignature:
        print("Подпись манифеста НЕВАЛИДНА")
        return False
    except Exception as e:
        print(f"Ошибка проверки подписи: {e}")
        return False