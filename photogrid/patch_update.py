"""Применение дельта-обновления (patch) отдельным helper-процессом.

Схема обновления без установщика:

1. Приложение скачивает ``patch-<from>-to-<to>.zip`` и проверяет sha256 из
   подписанного манифеста;
2. кладёт архив в ``%APPDATA%\\PhotoEnjoyer\\updates\\<to>.zip``;
3. запускает ``EcoBuroSystem.exe --apply-patch <zip> --wait-pid <pid>``
   из копии каталога (``%LOCALAPPDATA%\\PhotoEnjoyer\\helper``) и сразу
   выходит — файлы нельзя заменять на живом процессе, а сам helper не
   должен держать открытыми ``_internal`` приложения;
4. этот модуль (helper) ждёт завершения старого процесса, распаковывает
   архив во временную папку, проверяет, что все пути внутри каталога
   приложения, делает резервную копию заменяемых файлов, заменяет их и
   перезапускает приложение.

Почему helper — тот же exe, а не отдельная программа: у нас onedir-сборка
PyInstaller, и запуск ``EcoBuroSystem.exe --apply-patch`` не создаёт Tk-окно.
Модуль импортируется из ``app.run()`` до создания Tk-корня, поэтому здесь
нельзя трогать tkinter: только stdlib.

Безопасность:

* zip повторно проверяется по sha256 (защита от подмены между скачиванием и
  распаковкой);
* распаковка только внутрь каталога приложения: ``..``, абсолютные пути,
  симлинки, зашифрованные записи и зарезервированные имена Windows
  отклоняются;
* ни один файл из архива не запускается — только копируется на место;
* при ошибке после начала замены выполняется откат из резервной копии и
  запускается прежняя версия.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

from . import branding

# Пределы и таймауты (вынесены в константы, чтобы их видели тесты).
WAIT_PID_TIMEOUT = 60.0          # сколько ждём выхода старого процесса, секунд
BACKUP_LIMIT = 50 * 1024 * 1024  # 50 МБ: больше не бэкапим, только заменяем
MAX_UNPACKED = 2 * 1024 ** 3     # защита от zip-бомбы: 2 ГиБ распакованных
REPLACE_ATTEMPTS = 12            # попыток os.replace (антивирус/индексатор)
REPLACE_DELAY = 0.25             # пауза между попытками, секунд
STALE_AGE = 60 * 60              # *.old старше часа можно удалять при старте
STARTUP_GRACE = 5.0              # сколько следим за запуском новой версии

METADATA_NAME = "patch.json"
_ARCHIVE_NAME = re.compile(r"^patch-(?P<from>[^-]+)-to-(?P<to>.+)\.zip$", re.I)
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_IS_WINDOWS = os.name == "nt"


class PatchError(RuntimeError):
    """Понятная ошибка применения патча (текст показывается пользователю)."""


class PatchWaitTimeout(PatchError):
    """Старое приложение не завершилось: обновление не начато.

    Отдельный тип нужен, чтобы не запускать второй экземпляр «текущей
    версии»: первый всё ещё работает.
    """


# =====================================================================
#  ЖУРНАЛ
# =====================================================================
class PatchLog:
    """Журнал helper'а: ``updates\\patch.log`` + stdout.

    Tk ещё не создан, поэтому писать в интерфейс нельзя. Если папка
    обновлений недоступна на запись — остаётся только stdout, и это не
    должно ронять обновление.
    """

    LIMIT = 1024 * 1024   # 1 МБ, один архив .1 — как у остальных журналов

    def __init__(self, updates_dir):
        self.path = Path(updates_dir) / "patch.log"
        self._ready = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate()
            self._ready = True
        except OSError:
            self._ready = False

    def _rotate(self):
        try:
            if self.path.exists() and self.path.stat().st_size > self.LIMIT:
                backup = self.path.with_name(self.path.name + ".1")
                try:
                    backup.unlink()
                except OSError:
                    pass
                self.path.replace(backup)
        except OSError:
            pass

    def __call__(self, message: str):
        self.write(message)

    def write(self, message: str):
        line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}"
        try:
            print(f"[patch] {message}")
        except Exception:
            pass
        if not self._ready:
            return
        try:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


# =====================================================================
#  ПУТИ
# =====================================================================
def user_updates_dir() -> Path:
    """``%APPDATA%\\PhotoEnjoyer\\updates`` (или аналог на другой ОС)."""
    from . import updater          # локальный импорт: updater не тянет Tk
    return updater.user_data_dir() / "updates"


def app_dir_default() -> Path:
    """Каталог приложения: папка EXE в сборке, корень проекта в исходниках."""
    if getattr(sys, "frozen", False):
        try:
            return Path(sys.executable).resolve().parent
        except OSError:
            return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def app_exe_name() -> str:
    """Имя исполняемого файла: из сборки (``sys.executable``), иначе бренд."""
    if getattr(sys, "frozen", False):
        try:
            return Path(sys.executable).name
        except OSError:
            pass
    return f"{branding.APP_EXE_NAME}.exe" if _IS_WINDOWS \
        else branding.APP_EXE_NAME


# =====================================================================
#  ОЖИДАНИЕ PID
# =====================================================================
_KERNEL32 = None


def _kernel32_lib():
    """Ленивая загрузка kernel32 с явными типами (HANDLE — 64-битный!)."""
    global _KERNEL32
    if _KERNEL32 is None:
        from ctypes import wintypes

        lib = ctypes.WinDLL("kernel32", use_last_error=True)
        lib.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                    wintypes.DWORD]
        lib.OpenProcess.restype = wintypes.HANDLE
        lib.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        lib.WaitForSingleObject.restype = wintypes.DWORD
        lib.CloseHandle.argtypes = [wintypes.HANDLE]
        lib.CloseHandle.restype = wintypes.BOOL
        _KERNEL32 = lib
    return _KERNEL32


def _pid_alive(pid: int) -> bool:
    """Жив ли процесс. На Windows — OpenProcess+WaitForSingleObject.

    ``os.kill(pid, 0)`` на Windows вызывает TerminateProcess (сигнал 0 —
    код выхода), поэтому использовать его нельзя ни в каком виде.
    """
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    try:
        k32 = _kernel32_lib()
    except Exception:
        return False
    SYNCHRONIZE = 0x00100000
    handle = k32.OpenProcess(SYNCHRONIZE, False, int(pid))
    if not handle:
        # Нет процесса или нет доступа. Считаем, что он уже завершился:
        # иначе helper ждал бы впустую все 60 секунд.
        return False
    try:
        WAIT_TIMEOUT = 0x00000102
        return k32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
    finally:
        try:
            k32.CloseHandle(handle)
        except Exception:
            pass


def wait_for_pid(pid, timeout: float = WAIT_PID_TIMEOUT,
                 poll: float = 0.25, probe=None) -> bool:
    """Ждать завершения процесса ``pid`` не дольше ``timeout`` секунд.

    Возвращает True, если процесс завершился (или pid не задан), False —
    если время вышло. ``probe`` — точка подмены в тестах: функция
    ``probe(pid) -> bool`` (True — процесс ещё жив).
    """
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return True
    if pid <= 0:
        return True
    probe = probe or _pid_alive
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        if not probe(pid):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(max(0.01, poll), remaining))


# =====================================================================
#  БЕЗОПАСНАЯ РАСПАКОВКА
# =====================================================================
def safe_relative_path(name) -> Path:
    """Относительный путь из записи zip или отклонение ``PatchError``.

    Отклоняем всё, чем можно выйти из каталога приложения или получить
    неожиданную семантику Windows:

    * абсолютные пути и буквы диска (``C:``);
    * элементы ``..`` (в том числе с обратными слешами);
    * символ ``:`` (потоки NTFS), хвостовые точки/пробелы;
    * зарезервированные имена устройств (``CON``, ``NUL``, ``COM1``…).
    """
    raw = str(name or "").replace("\\", "/")
    if not raw or "\x00" in raw:
        raise PatchError("пустое имя файла в архиве")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise PatchError(f"абсолютный путь в архиве: {name}")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts:
        raise PatchError(f"некорректный путь в архиве: {name}")
    for part in parts:
        if part == "..":
            raise PatchError(f"выход за каталог приложения в архиве: {name}")
        if ":" in part:
            raise PatchError(f"недопустимый символ ':' в архиве: {name}")
        if part.endswith((" ", ".")):
            raise PatchError(f"недопустимое окончание имени в архиве: {name}")
        if part.split(".")[0].upper() in _WINDOWS_RESERVED:
            raise PatchError(f"зарезервированное имя в архиве: {name}")
    return Path(*parts)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_archive_sha256(zip_path, expected: str) -> bool:
    """Сверка архива с sha256 из манифеста (пустая строка — проверка не задана)."""
    if not expected:
        return True
    try:
        return _sha256_file(Path(zip_path)).lower() == str(expected).lower()
    except OSError:
        return False


def extract_patch(zip_path, dest_dir, log=None) -> dict:
    """Распаковать патч в ``dest_dir``, проверив каждый путь.

    Возвращает ``{"meta", "files", "removed", "dir"}``:

    * ``meta`` — содержимое ``patch.json`` из архива (может быть пустым);
    * ``files`` — список реально распакованных путей (posix, без patch.json);
    * ``removed`` — пути, которые helper должен удалить в каталоге приложения.

    Внутри zip ``patch.json`` лежит рядом с файлами и НЕ применяется к
    приложению: это метаданные (список удалённых файлов и ожидаемые хэши).
    """
    zip_path = Path(zip_path)
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    meta: dict = {}
    extracted: list[str] = []
    seen: set[str] = set()
    total = 0

    try:
        zf = zipfile.ZipFile(zip_path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise PatchError(f"архив обновления повреждён: {exc}") from exc

    with zf:
        for info in zf.infolist():
            normalized = info.filename.replace("\\", "/")
            if normalized.rstrip("/") == METADATA_NAME:
                if info.is_dir():
                    continue
                try:
                    meta = json.loads(zf.read(info).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise PatchError(f"некорректный {METADATA_NAME}: {exc}") from exc
                if not isinstance(meta, dict):
                    raise PatchError(f"некорректный {METADATA_NAME}: ожидался объект")
                continue
            if info.is_dir():
                continue
            # Симлинки и шифрованные записи нам не нужны и опасны.
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise PatchError(f"символическая ссылка в архиве: {info.filename}")
            if info.flag_bits & 0x1:
                raise PatchError(f"зашифрованный файл в архиве: {info.filename}")

            rel = safe_relative_path(normalized)
            key = rel.as_posix().lower()
            if key in seen:
                raise PatchError(f"дубликат файла в архиве: {rel.as_posix()}")
            seen.add(key)

            total += int(info.file_size or 0)
            if total > MAX_UNPACKED:
                raise PatchError("архив обновления слишком большой в распакованном виде")

            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out, 1 << 20)
            if target.stat().st_size != info.file_size:
                raise PatchError(f"размер распакованного файла не совпал: {rel}")
            extracted.append(rel.as_posix())

    removed: list[str] = []
    for item in (meta.get("removed") or []):
        rel = safe_relative_path(item)
        removed.append(rel.as_posix())

    # Сверяем состав архива с patch.json: так ловим недокачанный/битый zip
    # даже при совпавшем sha256 (например, ошибку самой сборки патча).
    files_meta = meta.get("files")
    if isinstance(files_meta, dict) and files_meta:
        expected = {str(p).replace("\\", "/").lower() for p in files_meta}
        actual = {p.lower() for p in extracted}
        if expected != actual:
            missing = sorted(expected - actual)[:3]
            extra = sorted(actual - expected)[:3]
            raise PatchError(
                "состав архива не совпадает с patch.json"
                + (f"; нет: {missing}" if missing else "")
                + (f"; лишние: {extra}" if extra else ""))

    if log:
        log(f"распаковано файлов: {len(extracted)}, к удалению: {len(removed)}")
    return {"meta": meta, "files": extracted, "removed": removed, "dir": dest}


# =====================================================================
#  КОПИЯ ДЛЯ HELPER'А
# =====================================================================
def helper_copy_dir() -> Path:
    """Постоянная папка для копии helper'а (перезаписывается обновлениями)."""
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(base) / branding.APP_SLUG / "helper"


def read_patch_meta(zip_path) -> dict:
    """Прочитать ``patch.json`` из архива, не распаковывая файлы.

    Возвращает ``{"files": [posix], "removed": [posix]}``. Ошибки чтения и
    небезопасные пути просто пропускаются: копия helper'а — оптимизация,
    а не проверка безопасности (её делает :func:`extract_patch`).
    """
    result = {"files": [], "removed": []}
    try:
        with zipfile.ZipFile(zip_path) as zf:
            try:
                raw = zf.read(METADATA_NAME)
            except KeyError:
                return result
    except (OSError, zipfile.BadZipFile):
        return result
    try:
        meta = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return result
    if not isinstance(meta, dict):
        return result
    for item in (meta.get("files") or {}):
        try:
            result["files"].append(safe_relative_path(item).as_posix())
        except PatchError:
            continue
    for item in (meta.get("removed") or []):
        try:
            result["removed"].append(safe_relative_path(item).as_posix())
        except PatchError:
            continue
    return result


def prepare_helper_copy(app_dir, zip_path, dest_dir) -> Path | None:
    """Создать копию приложения для helper-процесса.

    Зачем: helper, запущенный из каталога приложения, загружает
    ``_internal/base_library.zip``, ``python313.dll`` и часть ``.pyd`` —
    Windows не даёт заменить эти файлы, пока они открыты. Копия решает
    проблему:

    * ``EcoBuroSystem.exe`` копируется всегда (иначе нельзя подменить
      работающий exe);
    * файлы ``_internal``, которые есть в патче, копируются (helper
      загрузит их копии, а настоящие останутся свободны);
    * остальные файлы ``_internal`` — жёсткие ссылки (мгновенно, без
      копирования 100+ МБ), а на FAT/exFAT — обычные копии.

    Возвращает путь к exe копии или None, если копию сделать не удалось
    (тогда вызывающий код предлагает полный установщик).
    """
    app_dir = Path(app_dir)
    dest = Path(dest_dir)
    exe_name = app_exe_name()
    source_exe = app_dir / exe_name
    if not source_exe.is_file():
        return None

    # Прошлую копию можно удалить: её helper давно завершился. Если файл
    # всё ещё занят (крайне редкий повторный запуск) — берём новое имя.
    try:
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        for stale in dest.parent.glob(f"{dest.name}-*"):
            shutil.rmtree(stale, ignore_errors=True)
    except OSError:
        pass
    if dest.exists():
        dest = dest.with_name(f"{dest.name}-{uuid.uuid4().hex[:8]}")
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None

    meta = read_patch_meta(zip_path)
    changed = set(meta["files"])
    removed = set(meta["removed"])

    try:
        shutil.copy2(source_exe, dest / exe_name)
        internal = app_dir / "_internal"
        if internal.is_dir():
            for path in internal.rglob("*"):
                if not path.is_file():
                    continue
                rel = (Path("_internal") / path.relative_to(internal)).as_posix()
                target = dest / Path(*rel.split("/"))
                target.parent.mkdir(parents=True, exist_ok=True)
                if rel in changed or rel in removed:
                    shutil.copy2(path, target)
                    continue
                try:
                    os.link(path, target)
                except OSError:
                    # Другой том/FAT — копируем. Это медленнее, но корректно.
                    shutil.copy2(path, target)
    except OSError:
        shutil.rmtree(dest, ignore_errors=True)
        return None
    return dest / exe_name


# =====================================================================
#  ПРАВА И UAC
# =====================================================================
def is_writable(directory) -> bool:
    """Реальная проверка записи (``os.access`` на Windows врёт при UAC)."""
    try:
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".pe-write-", dir=str(directory))
        os.close(fd)
        os.unlink(name)
        return True
    except OSError:
        return False


def relaunch_elevated(extra_args, log=None) -> bool:
    """Перезапустить helper через ShellExecuteW ``runas`` (UAC) один раз.

    ``extra_args`` — аргументы БЕЗ имени программы (то, что было в
    ``sys.argv[1:]``). Возвращает True, если Windows приняла запрос (сам
    пользователь мог нажать «Нет» — тогда дочерний процесс просто не
    появится, и это выяснится по отсутствию обновления).
    """
    if os.name != "nt":
        if log:
            log("UAC недоступен: повышение прав поддерживается только на Windows")
        return False
    try:
        from ctypes import wintypes

        params = subprocess.list2cmdline([str(a) for a in extra_args])
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.ShellExecuteW.argtypes = [
            wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
            wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int]
        shell32.ShellExecuteW.restype = ctypes.c_void_p
        rc = shell32.ShellExecuteW(
            None, "runas", str(sys.executable), params, None, 1)
        value = int(rc or 0)
        if log:
            log(f"UAC: ShellExecuteW(runas) -> {value}")
        return value > 32
    except Exception as exc:          # noqa: BLE001 — UAC не должен ронять helper
        if log:
            log(f"UAC: не удалось перезапуститься: {exc!r}")
        return False


def message_box(text: str, title: str = "Обновление", flags: int = 0x10):
    """Понятный диалог без Tk (helper ещё не создал окно)."""
    try:
        print(f"[patch] {title}: {text}")
    except Exception:
        pass
    if os.name != "nt":
        return
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR,
                                       wintypes.LPCWSTR, wintypes.UINT]
        user32.MessageBoxW.restype = ctypes.c_int
        user32.MessageBoxW(None, str(text), str(title), int(flags))
    except Exception:
        pass


# =====================================================================
#  ФАЙЛОВЫЕ ОПЕРАЦИИ
# =====================================================================
def _replace_with_retry(src, dst, log=None, attempts: int = REPLACE_ATTEMPTS,
                        delay: float = REPLACE_DELAY) -> None:
    """``os.replace`` с ретраями: файл может держать антивирус/индексатор."""
    src, dst = Path(src), Path(dst)
    last: OSError | None = None
    for attempt in range(max(1, int(attempts))):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            last = exc
            retryable = (isinstance(exc, PermissionError)
                         or getattr(exc, "winerror", None) in (5, 32)
                         or getattr(exc, "errno", None) in (13, 16))
            if not retryable or attempt == attempts - 1:
                raise
            time.sleep(delay)
    if last is not None:
        raise last


def _unlink_with_retry(path, attempts: int = REPLACE_ATTEMPTS,
                       delay: float = REPLACE_DELAY) -> None:
    path = Path(path)
    last: OSError | None = None
    for attempt in range(max(1, int(attempts))):
        try:
            path.unlink()
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            last = exc
            if attempt == attempts - 1:
                raise
            time.sleep(delay)
    if last is not None:
        raise last


def _move_aside(target: Path, log=None) -> Path | None:
    """Убрать занятый файл переименованием (running exe/DLL можно переименовать).

    Возвращает путь ``*.old`` или None, если отодвинуть не удалось.
    """
    old = target.with_name(target.name + ".old")
    try:
        if old.exists():
            _unlink_with_retry(old)
    except OSError:
        pass
    try:
        _replace_with_retry(target, old, log)
        return old
    except OSError as exc:
        if log:
            log(f"не удалось отодвинуть занятый файл {target.name}: {exc}")
        return None


def _install_file(source: Path, target: Path, log=None) -> None:
    """Положить распакованный файл на место с обходом блокировки.

    Сначала копируем рядом с целью (та же файловая система — ``os.replace``
    не умеет переносить между дисками), затем атомарно подменяем. Если файл
    занят (например, работающий exe или загруженная DLL), отодвигаем его в
    ``*.old`` и пробуем снова.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(f".{target.name}.new-{uuid.uuid4().hex[:8]}")
    try:
        shutil.copy2(source, staging)
        try:
            _replace_with_retry(staging, target, log)
            return
        except OSError:
            if not target.exists():
                raise
        old = _move_aside(target, log)
        if old is None:
            raise PatchError(f"файл занят и не заменяется: {target.name}")
        try:
            _replace_with_retry(staging, target, log)
        except OSError:
            # Вернуть старый файл на место, если новый встать не смог.
            try:
                _replace_with_retry(old, target, log)
            except OSError:
                pass
            raise
    finally:
        try:
            if staging.exists():
                staging.unlink()
        except OSError:
            pass


def cleanup_stale_old(app_dir, log=None) -> int:
    """Удалить ``*.old`` и ``_internal.old*`` от прошлых обновлений.

    Свой собственный ``.old`` helper удалить не сможет — Windows не даёт
    стирать работающий образ, — поэтому чистим только файлы старше часа.
    """
    removed = 0
    now = time.time()
    app_dir = Path(app_dir)
    try:
        candidates = list(app_dir.rglob("*.old"))
    except OSError:
        candidates = []
    for path in candidates:
        try:
            if now - path.stat().st_mtime < STALE_AGE:
                continue
            path.unlink()
            removed += 1
        except OSError:
            continue
    # Каталоги _internal.old*: после выхода helper'а их можно снести целиком.
    try:
        old_dirs = [p for p in app_dir.iterdir()
                    if p.is_dir() and p.name.startswith("_internal.old")]
    except OSError:
        old_dirs = []
    for directory in old_dirs:
        try:
            if now - directory.stat().st_mtime < STALE_AGE:
                continue
            shutil.rmtree(directory, ignore_errors=True)
            if not directory.exists():
                removed += 1
        except OSError:
            continue
    if removed and log:
        log(f"удалено старых *.old: {removed}")
    return removed


# =====================================================================
#  РЕЗЕРВНАЯ КОПИЯ И ОТКАТ
# =====================================================================
def _copy_to_backup(source: Path, backup_dir: Path, rel: Path) -> None:
    dest = backup_dir / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, dest)


def make_backup(app_dir, backup_dir, payload, removed, to_version: str,
                log=None, limit: int = BACKUP_LIMIT) -> dict:
    """Сохранить заменяемые/удаляемые файлы перед изменением.

    ``payload`` — список posix-путей из архива, ``removed`` — список
    удаляемых. Общий размер копии ограничен ``limit``: файлы сверх лимита
    помечаются в ``skipped`` (их откат будет неполным, но обновление не
    должно падать из-за места на диске).
    """
    app_dir = Path(app_dir)
    backup_dir = Path(backup_dir)
    if backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)
    backup_dir.mkdir(parents=True, exist_ok=True)

    state = {
        "to_version": str(to_version),
        "app_dir": str(app_dir),
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "replaced": [],
        "removed": [],
        "created": [],
        "skipped": [],
    }
    total = 0

    def save(rel_posix: str, kind: str):
        nonlocal total
        rel = Path(*rel_posix.split("/"))
        target = app_dir / rel
        if not target.is_file():
            if kind != "removed":
                state["created"].append(rel_posix)
            return
        size = target.stat().st_size
        if total + size > limit:
            state["skipped"].append(rel_posix)
            if log:
                log(f"бэкап пропущен (лимит {limit // (1024 * 1024)} МБ): {rel_posix}")
            return
        try:
            _copy_to_backup(target, backup_dir, rel)
            total += size
            state[kind].append(rel_posix)
        except OSError as exc:
            state["skipped"].append(rel_posix)
            if log:
                log(f"бэкап не удался ({rel_posix}): {exc}")

    for rel_posix in payload:
        save(rel_posix, "replaced")
    for rel_posix in removed:
        save(rel_posix, "removed")

    state["total_bytes"] = total
    try:
        (backup_dir / "backup.json").write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        if log:
            log(f"не удалось записать backup.json: {exc}")
    if log:
        log(f"бэкап: {len(state['replaced'])} заменённых, "
            f"{len(state['removed'])} удалённых, "
            f"{len(state['created'])} новых, {total / 1048576:.1f} МБ")
    return state


def rollback(backup_dir, app_dir, log=None) -> list[str]:
    """Вернуть файлы из резервной копии. Возвращает список неудач."""
    backup_dir = Path(backup_dir)
    app_dir = Path(app_dir)
    state_path = backup_dir / "backup.json"
    if not state_path.exists():
        if log:
            log(f"откат невозможен: нет {state_path}")
        return ["backup.json не найден"]
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        if log:
            log(f"откат невозможен: {exc}")
        return [str(exc)]

    failures: list[str] = []

    def restore(rel_posix: str):
        try:
            rel = safe_relative_path(rel_posix)
        except PatchError as exc:
            failures.append(f"{rel_posix}: {exc}")
            return
        saved = backup_dir / rel
        target = app_dir / rel
        if not saved.is_file():
            failures.append(rel_posix)
            return
        try:
            _install_file(saved, target, log)
        except Exception as exc:      # noqa: BLE001 — откат идёт до конца
            failures.append(f"{rel_posix}: {exc}")

    for rel_posix in state.get("replaced") or []:
        restore(rel_posix)
    for rel_posix in state.get("removed") or []:
        restore(rel_posix)
    for rel_posix in state.get("created") or []:
        try:
            rel = safe_relative_path(rel_posix)
        except PatchError as exc:
            failures.append(f"{rel_posix}: {exc}")
            continue
        try:
            _unlink_with_retry(app_dir / rel)
        except OSError as exc:
            failures.append(f"{rel_posix}: {exc}")

    # Файлы, не попавшие в бэкап из-за лимита, восстановить нельзя —
    # честно перечисляем их в журнале и в результате.
    for rel_posix in state.get("skipped") or []:
        failures.append(f"{rel_posix}: не было в резервной копии")

    if log:
        log("откат завершён" + (f" с ошибками: {failures}" if failures else ""))
    return failures


# =====================================================================
#  ПРИМЕНЕНИЕ
# =====================================================================
def _remove_file(path: Path, log=None) -> None:
    """Удалить файл; занятый — отодвинуть в ``*.old`` (не критично)."""
    try:
        _unlink_with_retry(path)
    except OSError:
        old = _move_aside(path, log)
        if old is None and log:
            log(f"не удалось удалить {path.name} — файл останется")


def _normalize_target(app_dir: Path, rel_posix: str) -> Path:
    """Собрать путь внутри app_dir и ещё раз проверить, что он не выходит наружу."""
    rel = safe_relative_path(rel_posix)
    target = (app_dir / rel).resolve()
    root = app_dir.resolve()
    try:
        if os.path.commonpath([str(root), str(target)]) != str(root):
            raise PatchError(f"путь вне каталога приложения: {rel_posix}")
    except ValueError as exc:        # разные диски — точно не наш случай
        raise PatchError(f"путь вне каталога приложения: {rel_posix}") from exc
    return target


def _sorted_for_replace(files: list[str]) -> list[str]:
    """Сначала exe, потом остальное: при сбое exe откат проще.

    Порядок не критичен для целостности (откат идёт по backup.json), но
    ``EcoBuroSystem.exe`` удобно ставить первым — новый процесс запускается
    уже после того, как все файлы на месте.
    """
    exe = app_exe_name().lower()
    return sorted(files, key=lambda p: (p.lower() != exe, p.lower()))


def apply_patch(zip_path, app_dir, *, to_version: str = "", wait_pid=None,
                wait_timeout: float = WAIT_PID_TIMEOUT, sha256: str = "",
                updates_dir=None, relaunch: bool = True,
                elevated: bool = False, log=None, probe=None) -> dict:
    """Применить патч. Основная точка входа helper'а и тестов.

    Параметры:

    * ``zip_path`` — скачанный ``patch-*.zip``;
    * ``app_dir`` — каталог приложения, куда кладутся файлы;
    * ``to_version`` — версия, к которой обновляемся (для путей бэкапа);
    * ``wait_pid`` — pid старого приложения, которое надо дождаться;
    * ``sha256`` — ожидаемый хэш архива (повторная проверка);
    * ``updates_dir`` — override папки ``updates`` (тесты);
    * ``relaunch`` — запускать ли приложение после успеха (тесты);
    * ``elevated`` — helper уже перезапущен с правами администратора.

    Возвращает словарь результата. При ошибке бросает ``PatchError``:
    к этому моменту выполнен откат, если что-то успели заменить.
    """
    zip_path = Path(zip_path)
    app_dir = Path(app_dir)
    updates_root = Path(updates_dir) if updates_dir else user_updates_dir()
    updates_root.mkdir(parents=True, exist_ok=True)
    log = log or PatchLog(updates_root)
    if not to_version:
        match = _ARCHIVE_NAME.match(zip_path.name)
        to_version = match.group("to") if match else "unknown"
    safe_version = re.sub(r"[^0-9A-Za-z._-]+", "_", str(to_version)) or "update"

    log("=" * 60)
    log(f"применение патча {zip_path.name} -> {to_version}")
    log(f"каталог приложения: {app_dir}")
    log(f"ожидание pid: {wait_pid}")

    # 1. Дождаться выхода старого приложения: иначе файлы заняты, а
    # перезапуск «текущей версии» при ошибке создал бы второй экземпляр.
    if wait_pid:
        if not wait_for_pid(wait_pid, timeout=wait_timeout, probe=probe):
            raise PatchWaitTimeout(
                f"приложение не завершилось за {int(wait_timeout)} с — "
                "обновление отложено. Закройте программу и повторите.")
        log("старый процесс завершился")

    if not zip_path.is_file():
        raise PatchError(f"архив обновления не найден: {zip_path}")
    if sha256 and not verify_archive_sha256(zip_path, sha256):
        raise PatchError("sha256 архива не совпадает с манифестом — обновление отменено")

    # 2. Права: Program Files без UAC не обновить.
    if not is_writable(app_dir):
        if elevated:
            raise PatchError(
                "нет прав на запись в каталог приложения даже после повышения "
                "прав. Запустите программу от имени администратора или "
                "установите её в папку пользователя.")
        log("каталог приложения недоступен на запись — запрашиваю UAC")
        args = list(sys.argv[1:])
        if "--elevated" not in args:
            args.append("--elevated")
        if relaunch_elevated(args, log):
            return {"ok": True, "elevated": True, "to_version": to_version}
        raise PatchError(
            "не удалось получить права на запись (UAC отклонён). "
            "Обновление не установлено, запускается текущая версия.")

    cleanup_stale_old(app_dir, log)

    # 3. Распаковка во временную папку рядом с updates: пути проверяются.
    extract_dir = updates_root / f".extract-{safe_version}-{uuid.uuid4().hex[:8]}"
    backup_dir = updates_root / f"backup-{safe_version}"
    backup_made = False
    applied = False
    try:
        payload = extract_patch(zip_path, extract_dir, log)
        files = payload["files"]
        removed = payload["removed"]
        log(f"к применению: {len(files)} файлов, к удалению: {len(removed)}")

        # 4. Резервная копия до первой замены.
        make_backup(app_dir, backup_dir, files, removed, to_version, log)
        backup_made = True
        applied = True

        # 5. Замена файлов и удаление лишних. Helper запускается из
        # отдельной копии каталога (см. prepare_helper_copy), поэтому файлы
        # приложения не заняты его собственными DLL и заменяются напрямую.
        for rel_posix in _sorted_for_replace(files):
            target = _normalize_target(app_dir, rel_posix)
            _install_file(extract_dir / Path(*rel_posix.split("/")), target, log)
        log(f"заменено файлов: {len(files)}")

        for rel_posix in removed:
            target = _normalize_target(app_dir, rel_posix)
            # Сам helper сейчас работает из копии exe — удаление настоящего
            # exe не требуется, но защищаемся от битого patch.json.
            if target.name.lower() == app_exe_name().lower():
                log(f"пропущено удаление работающего exe: {rel_posix}")
                continue
            _remove_file(target, log)
        log(f"удалено файлов: {len(removed)}")
    except BaseException as exc:
        if applied and backup_made:
            log(f"ошибка применения: {exc!r} — откат")
            failures = rollback(backup_dir, app_dir, log)
            if failures:
                log(f"ОТКАТ НЕПОЛНЫЙ, файлы: {failures}")
                raise PatchError(
                    f"{exc}\n\nОткат выполнен не полностью. Переустановите "
                    f"программу установщиком. Не восстановлены: "
                    f"{', '.join(str(f) for f in failures[:5])}") from exc
        else:
            log(f"ошибка до изменения файлов: {exc!r}")
        if isinstance(exc, PatchError):
            raise
        raise PatchError(str(exc) or exc.__class__.__name__) from exc
    finally:
        shutil.rmtree(extract_dir, ignore_errors=True)

    log(f"обновление до {to_version} применено успешно")
    if relaunch:
        process = launch_app(app_dir, log)
        if process is None:
            log("не удалось запустить новую версию — откат")
            failures = rollback(backup_dir, app_dir, log) if backup_made else []
            detail = (" Откат неполный: " + ", ".join(failures[:3])) \
                if failures else ""
            raise PatchError(
                "обновление установлено, но новую версию не удалось запустить."
                + detail)
        if not _survived_startup(process):
            log("новая версия завершилась с ошибкой — откат")
            failures = rollback(backup_dir, app_dir, log) if backup_made else []
            detail = (" Откат неполный: " + ", ".join(failures[:3])) \
                if failures else ""
            raise PatchError(
                "новая версия не запустилась и была отменена; восстановлена "
                "прежняя." + detail)
        log("приложение перезапущено")
    return {
        "ok": True,
        "elevated": False,
        "to_version": to_version,
        "files": len(files),
        "removed": len(removed),
        "backup": str(backup_dir),
    }


def launch_app(app_dir, log=None):
    """Запустить приложение отдельным независимым процессом.

    Возвращает объект ``Popen`` (или None при ошибке). По нему вызывающий
    код может проверить, что новая версия не упала сразу после запуска.
    """
    app_dir = Path(app_dir)
    exe = app_dir / app_exe_name()
    if not exe.is_file():
        alternative = app_dir / f"{branding.APP_EXE_NAME}.exe"
        exe = alternative if alternative.is_file() else exe
    if not exe.is_file():
        if log:
            log(f"не найден exe для перезапуска в {app_dir}")
        return None
    creationflags = 0
    if os.name == "nt":
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        creationflags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    try:
        return subprocess.Popen([str(exe)], cwd=str(app_dir), close_fds=True,
                                creationflags=creationflags)
    except OSError as exc:
        if log:
            log(f"не удалось запустить {exe.name}: {exc}")
        return None


def _survived_startup(process, seconds: float = STARTUP_GRACE) -> bool:
    """Не упала ли новая версия сразу после запуска (окно до ``seconds``).

    Возвращает True, если процесс жив спустя окно ожидания или завершился
    штатно (код 0 — например, пользователь сам закрыл окно). Ненулевой код
    в первые секунды считаем падением: тогда helper откатывается.
    """
    if process is None or not hasattr(process, "poll"):
        return True
    deadline = time.monotonic() + max(0.0, float(seconds))
    while time.monotonic() < deadline:
        code = process.poll()
        if code is not None:
            return code == 0
        time.sleep(0.1)
    return True


# =====================================================================
#  CLI (helper)
# =====================================================================
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="EcoBuroSystem --apply-patch",
        description="Применить дельта-обновление без установщика")
    parser.add_argument("--apply-patch", dest="zip_path", required=True,
                        metavar="ZIP", help="скачанный patch-*.zip")
    parser.add_argument("--wait-pid", dest="wait_pid", type=int, default=0,
                        help="pid процесса, который должен завершиться")
    parser.add_argument("--wait-timeout", dest="wait_timeout", type=float,
                        default=WAIT_PID_TIMEOUT)
    parser.add_argument("--sha256", default="", help="ожидаемый хэш архива")
    parser.add_argument("--to-version", default="", help="версия назначения")
    parser.add_argument("--app-dir", default="", help="каталог приложения (тесты)")
    parser.add_argument("--updates-dir", default="", help="папка updates (тесты)")
    parser.add_argument("--elevated", action="store_true",
                        help="helper уже перезапущен с правами администратора")
    parser.add_argument("--no-relaunch", action="store_true",
                        help="не запускать приложение после применения")
    parser.add_argument("--no-messagebox", action="store_true",
                        help="не показывать диалоги (автотесты/диагностика)")
    return parser


def cli(argv) -> int:
    """Точка входа ``--apply-patch``. Возвращает код выхода процесса."""
    parser = build_parser()
    args = parser.parse_args(argv)

    updates_dir = Path(args.updates_dir) if args.updates_dir else user_updates_dir()
    app_dir = Path(args.app_dir) if args.app_dir else app_dir_default()
    log = PatchLog(updates_dir)

    try:
        result = apply_patch(
            args.zip_path, app_dir,
            to_version=args.to_version,
            wait_pid=args.wait_pid,
            wait_timeout=args.wait_timeout,
            sha256=args.sha256,
            updates_dir=updates_dir,
            relaunch=not args.no_relaunch,
            elevated=bool(args.elevated),
            log=log,
        )
    except PatchWaitTimeout as exc:
        # Старое приложение всё ещё работает: второй экземпляр не запускаем.
        log(f"обновление отложено: {exc}")
        if not args.no_messagebox:
            message_box(
                f"Обновление не установлено.\n\n{exc}\n\n"
                f"Программа уже запущена — закройте её и повторите обновление.",
                title=f"{branding.APP_NAME}: обновление",
                flags=0x30)
        return 2
    except Exception as exc:          # noqa: BLE001 — пользователю нужен внятный текст
        log(f"ОШИБКА применения патча: {exc!r}")
        if not args.no_messagebox:
            message_box(
                f"Не удалось установить обновление.\n\n{exc}\n\n"
                f"Запускается текущая версия программы.",
                title=f"{branding.APP_NAME}: обновление",
                flags=0x10)
        if not args.no_relaunch:
            launch_app(app_dir, log)
        return 1

    if result.get("elevated"):
        # Управление передано elevated-процессу: этот helper выходит молча.
        return 0
    return 0


if __name__ == "__main__":       # pragma: no cover — запуск вручную
    raise SystemExit(cli(sys.argv[1:]))
