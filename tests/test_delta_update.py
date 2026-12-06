"""Тесты дельта-обновления: сборка патча, манифест, helper и откат.

Проверяем без реального Program Files и без сети: патч собирается из двух
``files.json``, применяется во временном каталоге, а ожидание pid замокано.
"""
import hashlib
import json
import os
import sys
import time
import zipfile
from pathlib import Path

import pytest

import build
import photogrid
from photogrid import patch_update, updater
from photogrid.version import __version__


# =====================================================================
#  ВСПОМОГАТЕЛЬНОЕ
# =====================================================================
def _entry(path: Path) -> dict:
    data = path.read_bytes()
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _manifest(patch=None, version: str = "99.0.0.0") -> dict:
    data = {
        "version": version,
        "notes": "тест",
        "download_url": "https://example.test/Setup.exe",
        "sha256": "a" * 64,
    }
    if patch is not None:
        data["patch"] = patch
    return data


def _patch_manifest(sha: str = "b" * 64, from_version: str = None) -> dict:
    return {
        "from_version": from_version or __version__,
        "url": "https://example.test/patch.zip",
        "sha256": sha,
        "size": 1234567,
    }


def _make_patch(path: Path, files: dict, removed=None, to_version: str = "2.0.0.0") -> Path:
    """Собрать минимальный patch-zip с patch.json (как build.py)."""
    payload = {name: data.encode("utf-8") for name, data in files.items()}
    meta = {
        "from_version": "1.0.0.0",
        "to_version": to_version,
        "files": {
            name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in payload.items()
        },
        "removed": list(removed or []),
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("patch.json", json.dumps(meta))
        for name, data in payload.items():
            zf.writestr(name, data)
    return path


# =====================================================================
#  1. СБОРКА ПАТЧА ИЗ ДВУХ files.json
# =====================================================================
def test_build_patch_only_changed_and_removed(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "same.txt").write_text("same", encoding="utf-8")
    (app / "changed.txt").write_text("NEW", encoding="utf-8")
    (app / "added.txt").write_text("ADDED", encoding="utf-8")
    current_files = {
        name: _entry(app / name)
        for name in ("same.txt", "changed.txt", "added.txt")
    }
    (app / "files.json").write_text(
        json.dumps({"version": "1.0.1.0", "files": current_files}),
        encoding="utf-8")
    base = {
        "version": "1.0.0.0",
        "files": {
            "same.txt": _entry(app / "same.txt"),
            "changed.txt": {"size": 3, "sha256": "0" * 64},
            "gone.txt": {"size": 4, "sha256": "1" * 64},
        },
    }
    out = tmp_path / "out"
    info = build.build_patch_archive(
        app, {"version": "1.0.1.0", "files": current_files}, base, out,
        "1.0.0.0", "1.0.1.0")

    assert info["zip"] == "patch-1.0.0.0-to-1.0.1.0.zip"
    archive = out / info["zip"]
    assert archive.is_file()
    with zipfile.ZipFile(archive) as zf:
        names = set(zf.namelist())
        meta = json.loads(zf.read("patch.json").decode("utf-8"))
    assert {"changed.txt", "added.txt", "files.json", "patch.json"} <= names
    assert "same.txt" not in names
    assert "gone.txt" not in names
    assert info["removed"] == ["gone.txt"]
    assert set(info["files"]) == {"changed.txt", "added.txt", "files.json"}
    assert meta["removed"] == ["gone.txt"]
    assert set(meta["files"]) == set(info["files"])

    # Внешний patch.json: обязательные поля и хэш реального архива.
    external = json.loads((out / "patch.json").read_text(encoding="utf-8"))
    for key in ("from_version", "to_version", "sha256", "size",
                "files", "removed"):
        assert key in external
    assert external["from_version"] == "1.0.0.0"
    assert external["to_version"] == "1.0.1.0"
    assert external["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert external["size"] == archive.stat().st_size

    # Патч можно распаковать и применить: состав совпадает с patch.json.
    payload = patch_update.extract_patch(archive, tmp_path / "unpacked")
    assert set(payload["files"]) == {"changed.txt", "added.txt", "files.json"}
    assert payload["removed"] == ["gone.txt"]


def test_build_patch_ignores_extra_index_metadata(tmp_path):
    """mtime и прочие поля в files.json не делают файл «изменённым»."""
    app = tmp_path / "app"
    app.mkdir()
    (app / "same.txt").write_text("same", encoding="utf-8")
    entry = _entry(app / "same.txt")
    (app / "files.json").write_text(
        json.dumps({"version": "1.0.1.0", "files": {"same.txt": entry}}),
        encoding="utf-8")
    base = {"version": "1.0.0.0",
            "files": {"same.txt": {**entry, "mtime": 1234567890}}}
    info = build.build_patch_archive(
        app, {"version": "1.0.1.0", "files": {"same.txt": entry}},
        base, tmp_path / "out", "1.0.0.0", "1.0.1.0")
    assert set(info["files"]) == {"files.json"}
    assert info["removed"] == []


def test_build_patch_detects_stale_index(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "a.txt").write_text("real", encoding="utf-8")
    (app / "files.json").write_text(
        json.dumps({"version": "1.0.1.0",
                    "files": {"a.txt": {"size": 4, "sha256": "deadbeef"}}}),
        encoding="utf-8")
    with pytest.raises(ValueError):
        build.build_patch_archive(
            app, {"version": "1.0.1.0",
                  "files": {"a.txt": {"size": 4, "sha256": "deadbeef"}}},
            {"version": "1.0.0.0", "files": {}},
            tmp_path / "out", "1.0.0.0", "1.0.1.0")


# =====================================================================
#  2. МАНИФЕСТ И ВЫБОР БЫСТРОГО ПУТИ
# =====================================================================
def test_manifest_patch_only_for_matching_version():
    info = updater.analyze(_manifest(_patch_manifest()))
    assert info["available"] is True
    assert info["patch_available"] is True
    assert updater.update_method(info) == "patch"

    mismatch = updater.analyze(
        _manifest(_patch_manifest(from_version="0.0.0.1")))
    assert mismatch["available"] is True
    assert mismatch["patch_available"] is False
    assert updater.update_method(mismatch) == "installer"

    no_patch = updater.analyze(_manifest())
    assert no_patch["patch_available"] is False
    assert updater.update_method(no_patch) == "installer"

    # Без sha256 быстрый путь не предлагаем: архив нельзя проверить.
    unsigned = updater.analyze(
        _manifest({"from_version": __version__,
                   "url": "https://example.test/p.zip"}))
    assert unsigned["patch_available"] is False
    assert updater.update_method(unsigned) == "installer"

    # Старая версия на сервере — обновления нет, патч тоже не нужен.
    old = updater.analyze(_manifest(_patch_manifest(), version="0.0.0.1"))
    assert old["available"] is False
    assert old["patch_available"] is False


def test_manifest_patch_ignores_non_dict():
    info = updater.analyze(_manifest("not-a-dict"))
    assert info["patch"] == {}
    assert info["patch_available"] is False


# =====================================================================
#  3. СКАЧИВАНИЕ ПАТЧА: SHA256 И ОТМЕНА
# =====================================================================
def test_download_patch_verifies_sha256(tmp_path, monkeypatch):
    good = hashlib.sha256(b"payload").hexdigest()

    def fake_download(url, dest, progress_cb=None, cancel_cb=None):
        Path(dest).write_bytes(b"payload")
        return Path(dest)

    monkeypatch.setattr(updater, "download_file", fake_download)

    dest = tmp_path / "updates" / "1.0.0.0.zip"
    info = updater.analyze(_manifest(_patch_manifest(sha=good)))
    result = updater.download_patch(info, dest=dest)
    assert Path(result).read_bytes() == b"payload"

    bad = updater.analyze(_manifest(_patch_manifest(sha="0" * 64)))
    dest2 = tmp_path / "updates" / "bad.zip"
    with pytest.raises(ValueError):
        updater.download_patch(bad, dest=dest2)
    assert not dest2.exists(), "битый архив не должен оставаться на диске"


def test_download_patch_propagates_cancel(tmp_path, monkeypatch):
    def cancelled(url, dest, progress_cb=None, cancel_cb=None):
        raise updater.DownloadCancelled("загрузка отменена")

    monkeypatch.setattr(updater, "download_file", cancelled)
    info = updater.analyze(_manifest(_patch_manifest()))
    with pytest.raises(updater.DownloadCancelled):
        updater.download_patch(info, dest=tmp_path / "x.zip")


def test_download_file_honours_cancel_cb(tmp_path, monkeypatch):
    class FakeResponse:
        headers = {"Content-Length": "4"}
        closed = False

        def read(self, n):
            if getattr(self, "_done", False):
                return b""
            self._done = True
            return b"data"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(updater.urllib.request, "urlopen",
                        lambda req, timeout=30: FakeResponse())
    dest = tmp_path / "f.bin"
    with pytest.raises(updater.DownloadCancelled):
        updater.download_file("https://x/f", dest, cancel_cb=lambda: True)
    assert not dest.exists()
    assert not dest.with_name("f.bin.part").exists()


# =====================================================================
#  4. РАСПАКОВКА: ЗАЩИТА ОТ ..
# =====================================================================
@pytest.mark.parametrize("bad", [
    "../evil.txt",
    "..\\evil.txt",
    "sub/../../evil.txt",
    "/evil.txt",
    "C:/evil.txt",
    "CON.txt",
    "sub/NUL.txt",
])
def test_extract_rejects_unsafe_paths(tmp_path, bad):
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("patch.json", json.dumps({"files": {}}))
        zf.writestr(bad, "evil")
    out = tmp_path / "out"
    with pytest.raises(patch_update.PatchError):
        patch_update.extract_patch(archive, out)
    assert not (tmp_path / "evil.txt").exists()
    assert not (out / "evil.txt").exists()


def test_extract_rejects_symlink_entries(tmp_path):
    archive = tmp_path / "link.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        info = zipfile.ZipInfo("link")
        info.external_attr = (0o120777 << 16)
        zf.writestr(info, "target")
    with pytest.raises(patch_update.PatchError):
        patch_update.extract_patch(archive, tmp_path / "out")


# =====================================================================
#  5. БЭКАП, ПРИМЕНЕНИЕ И ОТКАТ
# =====================================================================
def test_apply_backup_and_rollback(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "old.txt").write_text("OLD", encoding="utf-8")
    (app / "stale.txt").write_text("STALE", encoding="utf-8")
    archive = _make_patch(
        tmp_path / "patch-1.0.0.0-to-2.0.0.0.zip",
        {"old.txt": "NEW", "new.txt": "CREATED"},
        removed=["stale.txt"])
    updates = tmp_path / "updates"

    result = patch_update.apply_patch(
        archive, app, to_version="2.0.0.0", updates_dir=updates,
        relaunch=False)

    assert result["ok"] is True
    assert result["files"] == 2
    assert result["removed"] == 1
    assert (app / "old.txt").read_text(encoding="utf-8") == "NEW"
    assert (app / "new.txt").read_text(encoding="utf-8") == "CREATED"
    assert not (app / "stale.txt").exists()

    backup = updates / "backup-2.0.0.0"
    assert (backup / "old.txt").read_text(encoding="utf-8") == "OLD"
    assert (backup / "stale.txt").read_text(encoding="utf-8") == "STALE"
    assert (backup / "backup.json").is_file()
    assert (updates / "patch.log").is_file()

    failures = patch_update.rollback(backup, app)
    assert failures == []
    assert (app / "old.txt").read_text(encoding="utf-8") == "OLD"
    assert not (app / "new.txt").exists()
    assert (app / "stale.txt").read_text(encoding="utf-8") == "STALE"


def test_apply_rolls_back_on_replace_error(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    (app / "old.txt").write_text("OLD", encoding="utf-8")
    archive = _make_patch(
        tmp_path / "patch-1.0.0.0-to-2.0.0.0.zip",
        {"old.txt": "NEW", "second.txt": "ALSO"})
    updates = tmp_path / "updates"
    original = patch_update._install_file
    calls = {"n": 0}

    def flaky(source, target, log=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("файл занят")
        return original(source, target, log)

    monkeypatch.setattr(patch_update, "_install_file", flaky)
    with pytest.raises(patch_update.PatchError):
        patch_update.apply_patch(
            archive, app, to_version="2.0.0.0", updates_dir=updates,
            relaunch=False)
    assert (app / "old.txt").read_text(encoding="utf-8") == "OLD"
    assert not (app / "second.txt").exists()


def test_apply_refuses_wrong_archive_sha(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "a.txt").write_text("OLD", encoding="utf-8")
    archive = _make_patch(
        tmp_path / "patch-1.0.0.0-to-2.0.0.0.zip", {"a.txt": "NEW"})
    with pytest.raises(patch_update.PatchError):
        patch_update.apply_patch(
            archive, app, to_version="2.0.0.0",
            updates_dir=tmp_path / "updates", relaunch=False,
            sha256="0" * 64)
    assert (app / "a.txt").read_text(encoding="utf-8") == "OLD"


def test_apply_rolls_back_when_new_version_crashes(tmp_path, monkeypatch):
    """Если новая версия упала сразу после запуска — helper откатывается."""
    app = tmp_path / "app"
    app.mkdir()
    (app / "a.txt").write_text("OLD", encoding="utf-8")
    archive = _make_patch(
        tmp_path / "patch-1.0.0.0-to-2.0.0.0.zip", {"a.txt": "NEW"})

    class CrashedProcess:
        def poll(self):
            return 1

    monkeypatch.setattr(patch_update, "launch_app",
                        lambda app_dir, log=None: CrashedProcess())
    monkeypatch.setattr(patch_update, "_survived_startup",
                        lambda process, seconds=5: False)
    with pytest.raises(patch_update.PatchError):
        patch_update.apply_patch(
            archive, app, to_version="2.0.0.0",
            updates_dir=tmp_path / "updates", relaunch=True)
    assert (app / "a.txt").read_text(encoding="utf-8") == "OLD"


def test_internal_files_replaced_individually(tmp_path):
    """Файлы ``_internal`` меняются по одному: helper работает из копии."""
    app = tmp_path / "app"
    internal = app / "_internal"
    (internal / "pkg").mkdir(parents=True)
    (internal / "same.txt").write_text("SAME", encoding="utf-8")
    (internal / "changed.txt").write_text("OLD", encoding="utf-8")
    (internal / "pkg" / "deep.txt").write_text("DEEP", encoding="utf-8")
    (internal / "removed.txt").write_text("REMOVE", encoding="utf-8")
    archive = _make_patch(
        tmp_path / "patch-1.0.0.0-to-2.0.0.0.zip",
        {
            "_internal/changed.txt": "NEW",
            "_internal/new.txt": "CREATED",
            "_internal/pkg/deep.txt": "DEEP",
        },
        removed=["_internal/removed.txt"])
    updates = tmp_path / "updates"

    result = patch_update.apply_patch(
        archive, app, to_version="2.0.0.0", updates_dir=updates,
        relaunch=False)
    assert result["ok"] is True
    assert (internal / "same.txt").read_text(encoding="utf-8") == "SAME"
    assert (internal / "changed.txt").read_text(encoding="utf-8") == "NEW"
    assert (internal / "new.txt").read_text(encoding="utf-8") == "CREATED"
    assert (internal / "pkg" / "deep.txt").read_text(encoding="utf-8") == "DEEP"
    assert not (internal / "removed.txt").exists()

    failures = patch_update.rollback(updates / "backup-2.0.0.0", app)
    assert failures == []
    assert (internal / "changed.txt").read_text(encoding="utf-8") == "OLD"
    assert not (internal / "new.txt").exists()
    assert (internal / "removed.txt").read_text(encoding="utf-8") == "REMOVE"
    assert (internal / "same.txt").read_text(encoding="utf-8") == "SAME"


def test_prepare_helper_copy_hardlinks_unchanged(tmp_path):
    """Копия helper'а: exe и изменённые файлы копируются, остальное — ссылки."""
    app = tmp_path / "app"
    internal = app / "_internal"
    internal.mkdir(parents=True)
    (app / "EcoBuroSystem.exe").write_bytes(b"exe-bytes")
    (internal / "same.bin").write_bytes(b"same")
    (internal / "changed.bin").write_bytes(b"old")
    archive = _make_patch(
        tmp_path / "patch-1.0.0.0-to-2.0.0.0.zip",
        {"_internal/changed.bin": "new"})
    helper_dir = tmp_path / "helper"

    helper_exe = patch_update.prepare_helper_copy(app, archive, helper_dir)
    assert helper_exe == helper_dir / "EcoBuroSystem.exe"
    assert helper_exe.read_bytes() == b"exe-bytes"
    assert (helper_dir / "_internal" / "changed.bin").read_bytes() == b"old"
    same_src = internal / "same.bin"
    same_dst = helper_dir / "_internal" / "same.bin"
    assert same_dst.read_bytes() == b"same"
    # На NTFS неизменённый файл — жёсткая ссылка (тот же inode).
    if same_src.stat().st_ino:
        assert same_dst.stat().st_ino == same_src.stat().st_ino
    # Настоящий каталог приложения не тронут.
    assert (internal / "changed.bin").read_bytes() == b"old"


# =====================================================================
#  6. ПРАВА: UAC ЗАПРАШИВАЕТСЯ РОВНО ОДИН РАЗ
# =====================================================================
def test_no_write_permission_requests_uac_once(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    archive = _make_patch(
        tmp_path / "patch-1.0.0.0-to-2.0.0.0.zip", {"a.txt": "NEW"})
    updates = tmp_path / "updates"
    monkeypatch.setattr(patch_update, "is_writable", lambda directory: False)
    calls = []

    def fake_elevate(args, log=None):
        calls.append(list(args))
        return True

    monkeypatch.setattr(patch_update, "relaunch_elevated", fake_elevate)
    result = patch_update.apply_patch(
        archive, app, to_version="2.0.0.0", updates_dir=updates,
        relaunch=False, elevated=False)
    assert result["elevated"] is True
    assert "--elevated" in calls[0]
    assert not (app / "a.txt").exists()

    # Повторный запуск уже с --elevated: UAC не дёргаем второй раз.
    calls.clear()
    with pytest.raises(patch_update.PatchError):
        patch_update.apply_patch(
            archive, app, to_version="2.0.0.0", updates_dir=updates,
            relaunch=False, elevated=True)
    assert calls == []


# =====================================================================
#  7. ОЖИДАНИЕ PID (МОК)
# =====================================================================
def test_wait_for_pid_returns_when_process_exits():
    states = iter([True, True, False, True])
    seen = []

    def probe(pid):
        seen.append(pid)
        return next(states)

    assert patch_update.wait_for_pid(
        4321, timeout=5, poll=0.001, probe=probe) is True
    assert seen == [4321, 4321, 4321]


def test_wait_for_pid_times_out():
    started = time.monotonic()
    assert patch_update.wait_for_pid(
        4321, timeout=0.15, poll=0.02, probe=lambda pid: True) is False
    assert time.monotonic() - started >= 0.1


def test_wait_for_pid_zero_is_immediate():
    assert patch_update.wait_for_pid(0, timeout=5) is True


def test_pid_probe_sees_live_process():
    """Настоящий (не мок) опрос процесса: свой pid всегда жив.

    Ловит поломки ctypes-прототипов (HANDLE 64-бит) и случайное затенение
    имени ленивой загрузки kernel32.
    """
    assert patch_update._pid_alive(os.getpid()) is True


def test_apply_patch_waits_for_pid(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    archive = _make_patch(
        tmp_path / "patch-1.0.0.0-to-2.0.0.0.zip", {"a.txt": "NEW"})
    monkeypatch.setattr(patch_update, "wait_for_pid",
                        lambda pid, timeout=60, probe=None: False)
    with pytest.raises(patch_update.PatchError):
        patch_update.apply_patch(
            archive, app, to_version="2.0.0.0",
            updates_dir=tmp_path / "updates", relaunch=False, wait_pid=99999)
    assert not (app / "a.txt").exists()


# =====================================================================
#  8. КОМАНДА HELPER'А И CLI
# =====================================================================
def test_launch_patch_helper_command(tmp_path, monkeypatch):
    captured = {}

    class FakePopen:
        def __init__(self, args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs

    monkeypatch.setattr(updater, "is_frozen", lambda: True)
    monkeypatch.setattr(updater, "current_exe",
                        lambda: Path(r"C:\Apps\EcoBuroSystem.exe"))
    monkeypatch.setattr(
        patch_update, "prepare_helper_copy",
        lambda app_dir, zip_path, dest: Path(r"C:\Helper\EcoBuroSystem.exe"))
    monkeypatch.setattr(updater.subprocess, "Popen", FakePopen)

    ok = updater.launch_patch_helper(
        tmp_path / "1.zip", "2.0.0.0", pid=777, sha256="ab" * 32)
    assert ok is True
    args = captured["args"]
    assert args[0] == r"C:\Helper\EcoBuroSystem.exe"
    assert args[args.index("--apply-patch") + 1] == str(tmp_path / "1.zip")
    assert args[args.index("--wait-pid") + 1] == "777"
    assert args[args.index("--sha256") + 1] == "ab" * 32
    # Настоящий каталог приложения передаётся helper'у явно.
    assert args[args.index("--app-dir") + 1] == r"C:\Apps"


def test_cli_runs_patch_and_returns_zero(tmp_path, monkeypatch):
    seen = {}
    archive = _make_patch(tmp_path / "patch-1.0.0.0-to-2.0.0.0.zip",
                          {"a.txt": "NEW"})

    def fake_apply(zip_path, app_dir, **kwargs):
        seen["zip"] = Path(zip_path)
        seen["app"] = Path(app_dir)
        seen["sha"] = kwargs.get("sha256")
        return {"ok": True, "elevated": False}

    monkeypatch.setattr(patch_update, "apply_patch", fake_apply)
    code = patch_update.cli([
        "--apply-patch", str(archive),
        "--updates-dir", str(tmp_path / "updates"),
        "--app-dir", str(tmp_path / "app"),
        "--sha256", "cd" * 32,
        "--no-relaunch", "--no-messagebox",
    ])
    assert code == 0
    assert seen["zip"] == archive
    assert seen["sha"] == "cd" * 32


def test_cli_shows_message_and_launches_old_version(tmp_path, monkeypatch):
    seen = {}

    def failing_apply(*args, **kwargs):
        raise patch_update.PatchError("нехватка места")

    monkeypatch.setattr(patch_update, "apply_patch", failing_apply)
    monkeypatch.setattr(patch_update, "message_box",
                        lambda text, title="", flags=0:
                        seen.setdefault("text", text))
    monkeypatch.setattr(patch_update, "launch_app",
                        lambda app_dir, log=None:
                        seen.setdefault("launched", True) or True)

    code = patch_update.cli([
        "--apply-patch", str(tmp_path / "x.zip"),
        "--updates-dir", str(tmp_path / "updates"),
        "--app-dir", str(tmp_path / "app"),
    ])
    assert code == 1
    assert "нехватка места" in seen["text"]
    assert seen.get("launched") is True


def test_cli_timeout_does_not_start_second_instance(tmp_path, monkeypatch):
    seen = {}

    def timeout_apply(*args, **kwargs):
        raise patch_update.PatchWaitTimeout("программа ещё работает")

    monkeypatch.setattr(patch_update, "apply_patch", timeout_apply)
    monkeypatch.setattr(patch_update, "message_box",
                        lambda text, title="", flags=0:
                        seen.setdefault("text", text))
    monkeypatch.setattr(patch_update, "launch_app",
                        lambda app_dir, log=None:
                        seen.setdefault("launched", True) or True)

    code = patch_update.cli([
        "--apply-patch", str(tmp_path / "x.zip"),
        "--updates-dir", str(tmp_path / "updates"),
        "--app-dir", str(tmp_path / "app"),
    ])
    assert code == 2
    assert "программа ещё работает" in seen["text"]
    assert "launched" not in seen


# =====================================================================
#  9. app.run: --apply-patch ОБРАБАТЫВАЕТСЯ ДО TK
# =====================================================================
def test_app_run_routes_apply_patch_before_tk(monkeypatch):
    from photogrid import app as app_module

    recorded = []

    class FakePatchUpdate:
        @staticmethod
        def cli(argv):
            recorded.append(list(argv))
            return 0

    monkeypatch.setattr(photogrid, "patch_update", FakePatchUpdate,
                        raising=False)
    monkeypatch.setattr(
        app_module.sys, "argv",
        ["EcoBuroSystem.exe", "--apply-patch", "1.zip", "--wait-pid", "5"])

    with pytest.raises(SystemExit) as excinfo:
        app_module.run()
    assert excinfo.value.code == 0
    assert recorded == [["--apply-patch", "1.zip", "--wait-pid", "5"]]
