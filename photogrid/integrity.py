"""Проверка целостности файлов сборки по ``files.json``.

Схема индекса (создаёт ``build.py`` после PyInstaller и подписи EXE)::

    {
      "version": "1.3.2.0",
      "generated": "2026-12-06T01:23:45Z",
      "files": {
        "EcoBuroSystem.exe": {"size": 1234567, "sha256": "…"},
        "_internal/python313.dll": {"size": 45678, "sha256": "…"}
      }
    }

Ключи — пути относительно папки, где лежит EXE (``/`` в качестве
разделителя). ``mtime`` в индексе необязателен и поддерживается на случай,
если его начнут писать позже (Inno Setup не сохраняет исходные метки
времени, поэтому в штатной сборке его нет — иначе быстрая проверка ругалась
бы на каждом установленном файле).

Зачем два режима:

* ``check_fast`` — только ``stat`` (размер, а при наличии — mtime). Укладывается
  в доли секунды на пару тысяч файлов; ловит обрезанные/недокачанные файлы.
* ``check_full`` — потоковый sha256. Ловит подмену/порчу файла того же размера,
  но читает всю папку, поэтому запускается в фоне после старта или по кнопке
  «Проверить файлы» в «О программе».

Ни одна из функций не должна ронять запуск: отсутствие ``files.json``
(dev-режим, старая сборка) — это штатное «проверка пропущена», а не ошибка.
Журнал — ``integrity.log`` рядом с EXE, а если папка только для чтения —
``%APPDATA%\\PhotoEnjoyer\\integrity.log``.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from stat import S_ISREG

from .branding import APP_SLUG

INDEX_NAME = "files.json"
LOG_NAME = "integrity.log"
_CHUNK = 1 << 20                     # 1 МиБ: потоковое чтение/хэширование
_SKIP_SUFFIXES = (".log", ".tmp")    # не индексируем изменяемые файлы

# path -> ((mtime_ns, size), index). Кэш только в памяти процесса.
_INDEX_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}
_LOG_TARGETS: dict[str, Path | None] = {}


# =====================================================================
#  ПУТИ
# =====================================================================
def find_exe_dir() -> Path:
    """Папка EXE (frozen) или корень проекта при запуске из исходников."""
    if getattr(sys, "frozen", False):
        try:
            return Path(sys.executable).resolve().parent
        except OSError:
            return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def index_path(app_dir=None) -> Path:
    return Path(app_dir) / INDEX_NAME if app_dir is not None \
        else find_exe_dir() / INDEX_NAME


def _user_data_dir() -> Path:
    """Копия правила updater.user_data_dir без жёсткого импорта."""
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA")
                    or (Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME")
                    or (Path.home() / ".local" / "share"))
    return base / APP_SLUG


# =====================================================================
#  ЖУРНАЛ
# =====================================================================
def log_path(app_dir=None) -> Path | None:
    """Куда писать ``integrity.log``: рядом с EXE, иначе в данных пользователя.

    Проверка прав делается реальной попыткой открыть файл на дозапись:
    ``os.access`` на Windows врёт, особенно для Program Files с UAC.
    """
    base = Path(app_dir) if app_dir is not None else find_exe_dir()
    key = str(base)
    if key in _LOG_TARGETS:
        return _LOG_TARGETS[key]

    candidates = [base / LOG_NAME, _user_data_dir() / LOG_NAME]
    for candidate in candidates:
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            with open(candidate, "a", encoding="utf-8"):
                pass
            _LOG_TARGETS[key] = candidate
            return candidate
        except OSError:
            continue
    _LOG_TARGETS[key] = None
    return None


def log(message: str, app_dir=None) -> None:
    """Добавить строку в журнал целостности. Никогда не бросает исключений."""
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}\n"
    target = log_path(app_dir)
    if target is not None:
        try:
            with open(target, "a", encoding="utf-8") as fh:
                fh.write(line)
            return
        except OSError:
            pass
    try:
        print(f"[integrity] {message}")
    except Exception:
        pass


# =====================================================================
#  ИНДЕКС
# =====================================================================
def _files(index) -> dict:
    """Достать словарь файлов из payload'а ``load_index`` (или сырого dict)."""
    if not isinstance(index, dict):
        return {}
    files = index.get("files")
    if isinstance(files, dict):
        return files
    return index


def load_index(app_dir=None, refresh: bool = False) -> dict | None:
    """Прочитать и закэшировать ``files.json``.

    ``None`` — индекса нет или он нечитаем/повреждён. Это штатная ситуация
    для dev-запуска, поэтому вызывающий код просто пропускает проверку.
    """
    base = Path(app_dir) if app_dir is not None else find_exe_dir()
    path = base / INDEX_NAME
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None

    key = str(path)
    signature = (stat.st_mtime_ns, stat.st_size)
    cached = _INDEX_CACHE.get(key)
    if not refresh and cached is not None and cached[0] == signature:
        return cached[1]

    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        log(f"index unreadable ({path}): {exc}", base)
        return None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        log(f"index is not valid JSON ({path}): {exc}", base)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        log(f"index has invalid structure ({path})", base)
        return None

    files: dict[str, dict] = {}
    skipped = 0
    for rel, meta in data["files"].items():
        if not isinstance(rel, str) or not rel or not isinstance(meta, dict):
            skipped += 1
            continue
        size = meta.get("size")
        digest = meta.get("sha256")
        if (not isinstance(size, int) or isinstance(size, bool) or size < 0
                or not isinstance(digest, str) or not digest):
            skipped += 1
            continue
        entry = {"size": int(size), "sha256": digest.strip().lower()}
        if meta.get("mtime") is not None:
            try:
                entry["mtime"] = float(meta["mtime"])
            except (TypeError, ValueError):
                pass
        # В индексе — POSIX-разделители; на Windows Path сам поймёт "/".
        files[rel.replace("\\", "/")] = entry

    index = {
        "version": str(data.get("version") or ""),
        "generated": str(data.get("generated") or ""),
        "files": files,
    }
    _INDEX_CACHE[key] = (signature, index)
    if len(_INDEX_CACHE) > 16:                     # кэш не должен расти вечно
        _INDEX_CACHE.pop(next(iter(_INDEX_CACHE)), None)
    message = (f"index loaded: version={index['version'] or '?'} "
               f"files={len(files)}")
    if skipped:
        message += f" skipped_entries={skipped}"
    log(message, base)
    return index


def clear_cache() -> None:
    """Сбросить кэш индекса (нужно тестам и горячей перезагрузке)."""
    _INDEX_CACHE.clear()


# =====================================================================
#  ПРОВЕРКИ
# =====================================================================
def _resolve(base: Path, rel: str, *, root: Path | None = None) -> Path | None:
    """Безопасно превратить ключ индекса в путь внутри ``base``.

    Индекс — внешний файл: запись ``../../Windows/System32/...`` не должна
    заставить нас читать что-то вне папки приложения. Возвращает ``None`` для
    небезопасного пути.

    ``root`` — уже разрешённый ``base`` (его считаем один раз на проверку:
    ``Path.resolve()`` на каждом файле стоит дороже самого ``stat``).
    """
    if not isinstance(rel, str) or not rel:
        return None
    try:
        base_root = Path(root) if root is not None else base.resolve()
        # normpath схлопывает ".." и абсолютные хвосты без обращения к диску;
        # проверка relative_to не даёт выйти за пределы папки приложения.
        target = Path(os.path.normpath(os.path.join(str(base_root), rel)))
        target.relative_to(base_root)
    except (OSError, RuntimeError, ValueError, TypeError):
        return None
    return target


def _failure(rel: str, reason: str, **extra) -> dict:
    item = {"path": rel, "reason": reason}
    item.update(extra)
    return item


def _result(ok, checked, failed, started, skipped=False, total=None) -> dict:
    result = {
        "ok": bool(ok),
        "checked": int(checked),
        "failed": failed,
        "skipped": bool(skipped),
        "elapsed": max(0.0, time.perf_counter() - started),
    }
    if total is not None:
        result["total"] = int(total)
    return result


def _log_failures(result: dict, app_dir, label: str) -> None:
    if result["failed"]:
        for item in result["failed"][:20]:
            log(f"{label}: FAIL {item.get('path')} — {item.get('reason')}",
                app_dir)
        if len(result["failed"]) > 20:
            log(f"{label}: … ещё {len(result['failed']) - 20} ошибок", app_dir)


def check_fast(app_dir=None, index=None) -> dict:
    """Быстрая проверка по размеру (и mtime, если он есть в индексе).

    Ничего не читает из файлов, только ``stat``. Возвращает::

        {"ok": bool, "checked": N, "failed": [...],
         "skipped": bool, "elapsed": sec}
    """
    started = time.perf_counter()
    base = Path(app_dir) if app_dir is not None else find_exe_dir()
    try:
        base_root = base.resolve()
    except OSError:
        base_root = base
    if index is None:
        index = load_index(base)
    if not index:
        result = _result(True, 0, [], started, skipped=True)
        log("check_fast: skipped (files.json not found)", base)
        return result

    files = _files(index)
    failed: list[dict] = []
    checked = 0
    for rel, meta in files.items():
        checked += 1
        target = _resolve(base, rel, root=base_root)
        if target is None:
            failed.append(_failure(rel, "unsafe_path"))
            continue
        try:
            stat = target.stat()
        except FileNotFoundError:
            failed.append(_failure(rel, "missing"))
            continue
        except OSError as exc:
            failed.append(_failure(rel, "error", detail=str(exc)))
            continue
        try:
            expected = int(meta.get("size", -1))
        except (TypeError, ValueError):
            failed.append(_failure(rel, "invalid_index"))
            continue
        if not S_ISREG(stat.st_mode):
            failed.append(_failure(rel, "not_file",
                                   expected_size=expected))
            continue
        if stat.st_size != expected:
            failed.append(_failure(rel, "size", expected_size=expected,
                                   actual_size=stat.st_size))
            continue
        if meta.get("mtime") is not None:
            try:
                expected_mtime = float(meta["mtime"])
            except (TypeError, ValueError):
                expected_mtime = None
            # 2 с — запас на округление/копирование файла; Inno метки времени
            # не сохраняет, поэтому в штатном индексе поля mtime нет.
            if expected_mtime is not None and \
                    abs(stat.st_mtime - expected_mtime) > 2.0:
                failed.append(_failure(rel, "mtime",
                                       expected_mtime=expected_mtime,
                                       actual_mtime=stat.st_mtime))

    result = _result(not failed, checked, failed, started)
    log(f"check_fast: ok={result['ok']} checked={checked} "
        f"failed={len(failed)} elapsed={result['elapsed']:.3f}s", base)
    _log_failures(result, base, "check_fast")
    return result


def _notify(progress_cb, done: int, total: int) -> None:
    if progress_cb is None:
        return
    try:
        progress_cb(done, total)
    except Exception:
        pass                    # сломанный UI-колбэк не должен ломать проверку


def check_full(app_dir=None, index=None, progress_cb=None) -> dict:
    """Полная проверка sha256 с потоковым чтением.

    ``progress_cb(done, total)`` вызывается сразу с ``(0, total)``, затем
    после каждого файла. Возвращает тот же набор полей, что ``check_fast``,
    плюс ``total``.
    """
    started = time.perf_counter()
    base = Path(app_dir) if app_dir is not None else find_exe_dir()
    try:
        base_root = base.resolve()
    except OSError:
        base_root = base
    if index is None:
        index = load_index(base)
    if not index:
        result = _result(True, 0, [], started, skipped=True, total=0)
        log("check_full: skipped (files.json not found)", base)
        _notify(progress_cb, 0, 0)
        return result

    files = _files(index)
    total = len(files)
    failed: list[dict] = []
    done = 0
    _notify(progress_cb, 0, total)
    for rel, meta in files.items():
        target = _resolve(base, rel, root=base_root)
        if target is None:
            failed.append(_failure(rel, "unsafe_path"))
        else:
            try:
                stat = target.stat()
                try:
                    expected_size = int(meta.get("size", -1))
                except (TypeError, ValueError):
                    expected_size = -1
                if not S_ISREG(stat.st_mode):
                    failed.append(_failure(rel, "not_file"))
                elif stat.st_size != expected_size:
                    failed.append(_failure(
                        rel, "size",
                        expected_size=expected_size,
                        actual_size=stat.st_size))
                else:
                    digest = hashlib.sha256()
                    with open(target, "rb") as fh:
                        for chunk in iter(lambda: fh.read(_CHUNK), b""):
                            digest.update(chunk)
                    actual = digest.hexdigest()
                    expected = str(meta.get("sha256") or "").lower()
                    if not expected or actual != expected:
                        failed.append(_failure(rel, "sha256",
                                               expected_sha256=expected,
                                               actual_sha256=actual))
            except FileNotFoundError:
                failed.append(_failure(rel, "missing"))
            except OSError as exc:
                failed.append(_failure(rel, "error", detail=str(exc)))
        done += 1
        _notify(progress_cb, done, total)

    result = _result(not failed, done, failed, started, total=total)
    log(f"check_full: ok={result['ok']} checked={done}/{total} "
        f"failed={len(failed)} elapsed={result['elapsed']:.3f}s", base)
    _log_failures(result, base, "check_full")
    return result


def start_background_check(root=None, app_dir=None, index=None) -> threading.Thread | None:
    """Полная проверка в фоновом потоке после старта. Результат — в журнал.

    ``root`` принимается для единообразия вызова из app.run, но Tk из этого
    потока не трогается: значит, нет ни гонок, ни «main thread is not in main
    loop» даже если окно уже закрыли.
    """
    base = Path(app_dir) if app_dir is not None else find_exe_dir()
    if index is None:
        index = load_index(base)
    if not index:
        log("background full check: skipped (files.json not found)", base)
        return None

    def worker():
        try:
            check_full(base, index)
        except Exception as exc:                 # последний рубеж
            log(f"background full check crashed: {exc!r}", base)

    thread = threading.Thread(target=worker, name="integrity-full-check",
                              daemon=True)
    thread.start()
    return thread


# =====================================================================
#  КНОПКА «ПРОВЕРИТЬ ФАЙЛЫ» В «О ПРОГРАММЕ»
# =====================================================================
def show_check_dialog(app, parent=None) -> None:
    """Небольшое окно с прогрессом полной проверки. Без grab_set.

    Это не заглушка: результат и все несовпадения пишутся в ``integrity.log``,
    а окно лишь показывает прогресс и итог. Окно можно закрыть — проверка
    доработает в фоне и не уронит приложение.
    """
    import queue
    import tkinter as tk
    from tkinter import messagebox

    from .screens import ai_hud

    root = getattr(app, "root", None)
    if root is None:
        return
    base = find_exe_dir()
    index = load_index(base)
    if index is None:
        log("manual check: skipped (files.json not found)", base)
        messagebox.showinfo(
            "Проверка файлов",
            "Файл files.json не найден — это dev-режим или старая сборка.\n"
            "Проверка целостности пропущена.",
            parent=parent or root)
        return

    p = ai_hud.HUD
    top = tk.Toplevel(parent or root)
    top.title("Проверка файлов")
    top.configure(bg=p["bg"])
    top.resizable(False, False)
    try:
        top.transient(parent or root)
        top.attributes("-topmost", True)
    except tk.TclError:
        pass
    width, height = 440, 196
    parent_w = (parent or root)
    try:
        parent_w.update_idletasks()
        x = parent_w.winfo_rootx() + max(0, (parent_w.winfo_width() - width) // 2)
        y = parent_w.winfo_rooty() + max(0, (parent_w.winfo_height() - height) // 3)
    except tk.TclError:
        x = y = 120
    top.geometry(f"{width}x{height}+{max(0, x)}+{max(0, y)}")

    panel = ai_hud.HudPanel(top, bg=p["bg"], border=p["borderHi"])
    panel.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)
    content = panel.content

    tk.Label(content, text="ПРОВЕРКА ФАЙЛОВ", bg=p["bg"], fg=p["text"],
             font=ai_hud.font_mono(9, True), anchor="w"
             ).pack(fill=tk.X, padx=18, pady=(16, 2))
    subtitle = tk.Label(
        content, text=f"{len(index.get('files') or {})} файлов · sha256",
        bg=p["bg"], fg=p["muted"], font=ai_hud.font_mono(8), anchor="w")
    subtitle.pack(fill=tk.X, padx=18)

    bar = tk.Canvas(content, height=4, bg=p["border"], highlightthickness=0,
                    bd=0)
    bar.pack(fill=tk.X, padx=18, pady=(16, 10))
    fill = bar.create_rectangle(0, 0, 0, 4, fill=p["cyan"], outline="")

    status = tk.Label(content, text="…", bg=p["bg"], fg=p["muted"],
                      font=ai_hud.font_mono(8), anchor="w")
    status.pack(fill=tk.X, padx=18)

    buttons = tk.Frame(content, bg=p["bg"])
    buttons.pack(fill=tk.X, padx=14, pady=(12, 0))
    close_btn = ai_hud.HudButton(buttons, 1.0, text="Закрыть",
                                 command=top.destroy, variant="ghost",
                                 height=28, padx=14)
    close_btn.pack(side=tk.RIGHT)

    events: queue.Queue = queue.Queue()

    def progress(done, total):
        events.put(("progress", done, total))

    def worker():
        try:
            result = check_full(base, index, progress_cb=progress)
        except Exception as exc:                 # не оставляем окно в «…»
            result = {"ok": False, "checked": 0, "failed": [],
                      "skipped": False, "elapsed": 0.0,
                      "error": repr(exc)}
            log(f"manual check crashed: {exc!r}", base)
        events.put(("done", result))

    threading.Thread(target=worker, name="integrity-manual-check",
                     daemon=True).start()

    def draw(done, total):
        try:
            width_px = max(1, bar.winfo_width())
            frac = 0.0 if not total else max(0.0, min(1.0, done / total))
            bar.coords(fill, 0, 0, int(width_px * frac), 4)
            status.configure(text=f"проверено {done} из {total}")
        except tk.TclError:
            pass

    def poll():
        try:
            if not top.winfo_exists():
                return
        except tk.TclError:
            return
        finished = None
        try:
            while True:
                item = events.get_nowait()
                if item[0] == "progress":
                    draw(item[1], item[2])
                elif item[0] == "done":
                    finished = item[1]
        except queue.Empty:
            pass
        if finished is not None:
            total = int(finished.get("total") or 0)
            draw(total, total)
            try:
                if finished.get("error"):
                    status.configure(
                        text="✗ проверка прервана — подробности в integrity.log",
                        fg=p["red"])
                    bar.itemconfigure(fill, fill=p["red"])
                elif finished.get("ok"):
                    status.configure(
                        text=f"✓ всё в порядке · {finished['elapsed']:.1f} с"
                             .replace(".", ","),
                        fg=p["lime"])
                    bar.itemconfigure(fill, fill=p["lime"])
                else:
                    bad = finished.get("failed") or []
                    status.configure(
                        text=f"✗ проблем: {len(bad)} — подробности в integrity.log",
                        fg=p["red"])
                    bar.itemconfigure(fill, fill=p["red"])
            except tk.TclError:
                pass
            return
        try:
            top.after(70, poll)
        except tk.TclError:
            pass

    top.after(50, poll)
