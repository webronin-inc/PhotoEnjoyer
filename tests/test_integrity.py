"""Тесты проверки целостности и сплэша.

Ядро (без Tk) проверяет индекс, быстрый/полный режимы и журнал; UI-часть —
что сплэш создаётся на уже существующем root, не ставит grab и закрывается.
"""
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import pytest

from photogrid import integrity


def _write(root: Path, rel: str, data: bytes = b"data") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _make_index(root: Path, extra: dict | None = None) -> dict:
    """Собрать files.json по фактическим файлам каталога."""
    files = {}
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        if path.name == "files.json":
            continue
        rel = path.relative_to(root).as_posix()
        files[rel] = {
            "size": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
    if extra:
        files.update(extra)
    payload = {
        "version": "9.9.9",
        "generated": "2026-12-06T00:00:00Z",
        "files": files,
    }
    (root / "files.json").write_text(json.dumps(payload), encoding="utf-8")
    integrity.clear_cache()
    return payload


def _pump(root, seconds: float = 0.35):
    end = time.time() + seconds
    while time.time() < end:
        try:
            root.update()
        except Exception:
            return
        time.sleep(0.005)


# =====================================================================
#  ИНДЕКС И БЫСТРАЯ ПРОВЕРКА
# =====================================================================
def test_load_index_missing_is_silent(tmp_path):
    integrity.clear_cache()
    assert integrity.load_index(tmp_path) is None

    result = integrity.check_fast(tmp_path)
    assert result["ok"] is True
    assert result["checked"] == 0
    assert result["skipped"] is True
    assert result["failed"] == []


def test_load_index_rejects_broken_json(tmp_path):
    integrity.clear_cache()
    (tmp_path / "files.json").write_text("{не json", encoding="utf-8")
    assert integrity.load_index(tmp_path) is None
    assert integrity.check_fast(tmp_path)["skipped"] is True


def test_check_fast_ok_and_log_written(tmp_path):
    _write(tmp_path, "EcoBuroSystem.exe", b"exe")
    _write(tmp_path, "_internal/python313.dll", b"dll")
    _write(tmp_path, "_internal/runtime/data.bin", b"payload")
    index = _make_index(tmp_path)
    loaded = integrity.load_index(tmp_path)
    assert loaded is not None

    result = integrity.check_fast(tmp_path, index)
    assert result["ok"] is True
    assert result["checked"] == 3
    assert result["failed"] == []
    assert result["elapsed"] >= 0

    log_file = integrity.log_path(tmp_path)
    assert log_file is not None and log_file.name == "integrity.log"
    text = log_file.read_text(encoding="utf-8")
    assert "check_fast: ok=True" in text
    assert "index loaded" in text


def test_check_fast_detects_bad_size_and_missing_file(tmp_path):
    _write(tmp_path, "good.txt", b"1234")
    _write(tmp_path, "changed.txt", b"1234")
    _write(tmp_path, "gone.txt", b"1234")
    index = _make_index(tmp_path)

    # размер изменился (и файл стал длиннее), lost-файл удалён
    (tmp_path / "changed.txt").write_bytes(b"123456789")
    (tmp_path / "gone.txt").unlink()

    result = integrity.check_fast(tmp_path, index)
    assert result["ok"] is False
    assert result["checked"] == 3
    reasons = {item["path"]: item["reason"] for item in result["failed"]}
    assert reasons["changed.txt"] == "size"
    assert reasons["gone.txt"] == "missing"
    assert "good.txt" not in reasons


def test_check_fast_checks_mtime_only_if_present(tmp_path):
    path = _write(tmp_path, "only_size.txt", b"abcd")
    index = _make_index(tmp_path)

    # без mtime изменение метки времени не считается ошибкой
    os.utime(path, (time.time() + 100, time.time() + 100))
    assert integrity.check_fast(tmp_path, index)["ok"] is True

    # с mtime — считается
    index["files"]["only_size.txt"]["mtime"] = path.stat().st_mtime
    os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 100))
    result = integrity.check_fast(tmp_path, index)
    assert result["ok"] is False
    assert result["failed"][0]["reason"] == "mtime"


def test_check_fast_rejects_path_outside_app_dir(tmp_path):
    evil = tmp_path / "evil.txt"
    evil.write_bytes(b"x")
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    index = {
        "version": "1",
        "files": {"../evil.txt": {
            "size": 1,
            "sha256": hashlib.sha256(b"x").hexdigest(),
        }},
    }
    result = integrity.check_fast(app_dir, index)
    assert result["ok"] is False
    assert result["failed"][0]["reason"] == "unsafe_path"


# =====================================================================
#  ПОЛНАЯ ПРОВЕРКА
# =====================================================================
def test_check_full_reports_progress_and_ok(tmp_path):
    for i in range(4):
        _write(tmp_path, f"_internal/f{i}.bin", f"data-{i}".encode())
    index = _make_index(tmp_path)

    calls = []
    result = integrity.check_full(tmp_path, index, progress_cb=lambda d, t: calls.append((d, t)))
    assert result["ok"] is True
    assert result["checked"] == 4
    assert result["total"] == 4
    assert calls[0] == (0, 4)
    assert calls[-1] == (4, 4)
    assert len(calls) == 5                 # старт + по одному на файл


def test_check_full_detects_same_size_corruption(tmp_path):
    _write(tmp_path, "same.bin", b"AAAA")
    index = _make_index(tmp_path)
    (tmp_path / "same.bin").write_bytes(b"BBBB")     # тот же размер

    result = integrity.check_full(tmp_path, index)
    assert result["ok"] is False
    assert result["failed"][0]["path"] == "same.bin"
    assert result["failed"][0]["reason"] == "sha256"


def test_check_full_counts_missing_in_progress(tmp_path):
    _write(tmp_path, "a.bin", b"a")
    _write(tmp_path, "b.bin", b"b")
    index = _make_index(tmp_path)
    (tmp_path / "b.bin").unlink()

    calls = []
    result = integrity.check_full(tmp_path, index, progress_cb=lambda d, t: calls.append((d, t)))
    assert result["ok"] is False
    assert result["checked"] == 2 and result["total"] == 2
    assert calls[-1] == (2, 2)
    assert result["failed"][0]["reason"] == "missing"


def test_check_full_tolerates_broken_progress_callback(tmp_path):
    _write(tmp_path, "a.bin", b"a")
    index = _make_index(tmp_path)

    def boom(done, total):
        raise RuntimeError("ui закрыт")

    assert integrity.check_full(tmp_path, index, progress_cb=boom)["ok"] is True


def test_log_falls_back_to_user_data_when_app_dir_unwritable(tmp_path, monkeypatch):
    """Program Files без прав: журнал уходит в %APPDATA%\\PhotoEnjoyer."""
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x", encoding="utf-8")       # путь-файл вместо папки
    fallback = tmp_path / "appdata"
    monkeypatch.setattr(integrity, "_user_data_dir", lambda: fallback)
    integrity._LOG_TARGETS.clear()

    target = integrity.log_path(blocker)
    assert target == fallback / "integrity.log"
    integrity.log("fallback works", blocker)
    assert "fallback works" in target.read_text(encoding="utf-8")


def test_find_exe_dir_dev_points_to_project_root(monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    root = integrity.find_exe_dir()
    assert (root / "photogrid" / "integrity.py").is_file()


# =====================================================================
#  СПЛЭШ (Tk)
# =====================================================================
@pytest.fixture
def root():
    pytest.importorskip("tkinter")
    import tkinter as tk

    try:
        r = tk.Tk()
    except tk.TclError:
        pytest.skip("нет дисплея для Tk")
    r.withdraw()
    yield r
    try:
        r.destroy()
    except tk.TclError:
        pass


def test_splash_uses_existing_root_and_auto_closes(root):
    from photogrid.screens import splash

    win = splash.show_splash(root, auto_close_ms=160)
    try:
        assert win.win.master is root
        assert root.grab_current() is None          # grab_set не ставим
        assert win.win.winfo_viewable()
        assert win._rows["files"].cget("text") == "…"
        _pump(root, 0.4)
        assert win.closed
        assert not win.win.winfo_exists()
    finally:
        win.close()


def test_splash_failure_red_line_buttons_and_continue(root):
    from photogrid.screens import splash
    from photogrid.screens import ai_hud

    win = splash.Splash(root, auto_close_ms=5000)
    try:
        win.show_failure([
            {"path": "_internal/python313.dll", "reason": "size"},
            {"path": "EcoBuroSystem.exe", "reason": "missing"},
        ])
        _pump(root, 0.2)
        assert win._buttons_visible
        assert win._rows["files"].cget("fg") == ai_hud.RED
        assert win.detail.cget("text").startswith("первый:")
        assert not win.closed                      # при провале не закрывается сам
        win._on_continue()
        _pump(root, 0.1)
        assert win.closed
        assert root.grab_current() is None
    finally:
        win.close()


def test_splash_files_result_format(root):
    from photogrid.screens import splash

    win = splash.Splash(root, auto_close_ms=5000)
    try:
        win.set_files_result({"ok": True, "checked": 3, "failed": [],
                              "skipped": False}, elapsed=0.42)
        assert win._rows["files"].cget("text") == "✓ 0,4 с"

        win.set_files_result({"ok": False, "checked": 3, "skipped": False,
                              "failed": [{"path": "a"}, {"path": "b"}]})
        assert win._rows["files"].cget("text") == "✗ 2 файла"
    finally:
        win.close()
