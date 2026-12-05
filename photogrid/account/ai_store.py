"""Хранилище чатов AI-ассистента: отдельная история на пользователя.

Один файл на логин: ``%APPDATA%\\PhotoEnjoyer\\ai_chats\\<login>.json``.
Логин санитизируется (запрещённые символы Windows заменяются на «_»), а
неизвестный/пустой логин попадает в ``guest.json`` — чужой человек не увидит
переписку.

Структура файла::

    {"version": 1, "active": "<id>",
     "chats": [{"id": "<uuid>", "title": "...", "mode": "chat" | "agent",
                "created": <ts>, "updated": <ts>, "dsh_session_id": "...",
                "pinned": false, "scroll": 1.0,
                "messages": [{"role": "user" | "assistant", "text": "...",
                              "ts": <ts>, "attachments": [
                                  {"name": "...", "size": 0, "kind": "..."}]}]}]}

``scroll`` — доля 0..1: верхняя позиция ленты в чате (1.0 — «в самом
низу»). ``pinned`` — закреплённый чат поднимается в списке.

Запись атомарная: временный файл рядом + ``os.replace``. Битый JSON не
удаляется: он уезжает в ``<файл>.bak``, а пользователь получает пустую
историю. Старый общий ``ai_history.json`` (одна история на профиль)
переносится в первый чат и переименовывается в ``ai_history.json.migrated``.

Модуль намеренно не знает про Tkinter и сеть: его можно тестировать отдельно.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path

from .. import branding

VERSION = 1
STORE_DIRNAME = "ai_chats"
GUEST_LOGIN = "guest"
DEFAULT_TITLE = "Новый чат"
TITLE_LIMIT = 40                 # авто-заголовок: первая строка/40 символов
RENAME_LIMIT = 80                # ручное имя может быть чуть длиннее
MAX_TEXT = 200_000               # страховка от мегабайтных сообщений в JSON
MODES = ("chat", "agent")
LEGACY_NAME = "ai_history.json"
MIGRATED_SUFFIX = ".migrated"

# Запрещённые в именах Windows символы и управляющие коды.
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


# ------------------------------------------------------------------ пути
def appdata_dir() -> Path:
    """Каталог настроек приложения (``%APPDATA%\\PhotoEnjoyer``)."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / branding.APP_SLUG
    if os.name == "nt":
        return Path.home() / "AppData" / "Roaming" / branding.APP_SLUG
    return Path.home() / f".{branding.APP_SLUG.lower()}"


def store_dir() -> Path:
    """Каталог с файлами чатов: ``...\\PhotoEnjoyer\\ai_chats``."""
    return appdata_dir() / STORE_DIRNAME


def sanitize_login(login) -> str:
    """Безопасное имя файла пользователя; неизвестный логин → ``guest``."""
    text = str(login or "").strip()
    text = _BAD_CHARS.sub("_", text)
    text = re.sub(r"\s+", "_", text)
    text = text.strip(" .")
    if len(text) > 64:
        text = text[:64].rstrip(" .")
    if not text or text in (".", ".."):
        return GUEST_LOGIN
    return text


def store_path(login, path=None) -> Path:
    """Путь к файлу чатов. ``path`` — явный файл для тестов/превью."""
    if path is not None:
        return Path(path)
    return store_dir() / f"{sanitize_login(login)}.json"


# -------------------------------------------------------------- структура
def empty_data(active: str = "") -> dict:
    """Пустая история в актуальной версии формата."""
    return {"version": VERSION, "active": str(active or ""), "chats": []}


def _now() -> float:
    return float(time.time())


def _as_ts(value, default=None) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return _now() if default is None else float(default)


def _one_line(value, limit) -> str:
    """Любой текст → одна строка без переводов, не длиннее ``limit``."""
    text = " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())
    if limit and len(text) > limit:
        text = text[: max(1, int(limit) - 1)].rstrip() + "…"
    return text


def auto_title(text) -> str:
    """Заголовок чата по первому сообщению: первая строка, до 40 символов."""
    raw = str(text or "")
    for line in raw.splitlines():
        line = " ".join(line.split())
        if line:
            return _one_line(line, TITLE_LIMIT)
    return DEFAULT_TITLE


def _clean_title(value) -> str:
    return _one_line(value, RENAME_LIMIT) or DEFAULT_TITLE


def _clean_ratio(value, default=1.0) -> float:
    """Доля прокрутки 0..1 (1.0 — лента внизу); мусор → ``default``."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    if number != number:                       # NaN
        return float(default)
    return max(0.0, min(1.0, number))


def _clean_attachment(item):
    """Одно вложение из файла → безопасные метаданные (без пути/содержимого)."""
    if not isinstance(item, dict):
        return None
    name = str(item.get("name") or "").strip()
    if not name:
        return None
    try:
        size = max(0, int(item.get("size") or 0))
    except (TypeError, ValueError):
        size = 0
    kind = str(item.get("kind") or "file").strip().lower() or "file"
    return {"name": name[:160], "size": size, "kind": kind[:20]}


# Публичное имя для UI: метаданные вложения без пути и текста.
clean_attachment = _clean_attachment


def _clean_message(item):
    """Сообщение из файла/кода → словарь схемы (или None)."""
    if not isinstance(item, dict):
        return None
    role = str(item.get("role") or "").strip().lower()
    if role not in ("user", "assistant"):
        return None
    text = item.get("text")
    if text is None:                       # совместимость со старым форматом
        text = item.get("content")
    text = str(text or "")
    attachments = [a for a in (_clean_attachment(x) for x in (item.get("attachments") or [])) if a]
    if not text.strip() and not attachments:
        return None
    return {
        "role": role,
        "text": text[:MAX_TEXT],
        "ts": _as_ts(item.get("ts")),
        "attachments": attachments,
    }


def _clean_chat(item):
    """Чат из файла → словарь схемы (или None)."""
    if not isinstance(item, dict):
        return None
    chat_id = str(item.get("id") or "").strip()
    if not chat_id:
        return None
    mode = str(item.get("mode") or "chat").strip().lower()
    if mode not in MODES:
        mode = "chat"
    created = _as_ts(item.get("created"))
    messages = [m for m in (_clean_message(x) for x in (item.get("messages") or [])) if m]
    return {
        "id": chat_id,
        "title": _clean_title(item.get("title")),
        "mode": mode,
        "created": created,
        "updated": _as_ts(item.get("updated"), created),
        "dsh_session_id": str(item.get("dsh_session_id") or "").strip(),
        "pinned": bool(item.get("pinned")),
        "scroll": _clean_ratio(item.get("scroll"), 1.0),
        "messages": messages,
    }


def normalize(data) -> dict:
    """Привести любые данные к актуальной структуре и убрать дубли id."""
    if not isinstance(data, dict):
        return empty_data()
    chats, seen = [], set()
    for item in data.get("chats") or []:
        chat = _clean_chat(item)
        if chat is None or chat["id"] in seen:
            continue
        seen.add(chat["id"])
        chats.append(chat)
    active = str(data.get("active") or "")
    if active not in seen:
        active = chats[0]["id"] if chats else ""
    return {"version": VERSION, "active": active, "chats": chats}


def get_chat(data, chat_id=None):
    """Чат по id (по умолчанию активный) или None."""
    if not isinstance(data, dict):
        return None
    target = str(chat_id or data.get("active") or "")
    for chat in data.get("chats") or []:
        if isinstance(chat, dict) and chat.get("id") == target:
            return chat
    return None


def sorted_chats(data):
    """Чаты для списка: закреплённые сверху, дальше свежие."""
    chats = [c for c in (data.get("chats") or []) if isinstance(c, dict)]
    return sorted(chats, key=lambda c: (bool(c.get("pinned")),
                                        float(c.get("updated") or 0),
                                        float(c.get("created") or 0)),
                  reverse=True)


def set_active(data, chat_id) -> bool:
    """Сделать чат активным (только если он существует)."""
    if get_chat(data, chat_id) is None:
        return False
    data["active"] = chat_id
    return True


def new_chat(data, mode="chat", title=None) -> dict:
    """Добавить чат и сделать его активным. Возвращает сам чат.

    Для агентского чата сразу создаётся ``dsh_session_id``: движок при старте
    сначала попробует resume, а если сессии ещё нет — начнёт новую с этим id.
    Так история DSH привязана к чату с первого запуска.
    """
    mode = str(mode or "chat").strip().lower()
    if mode not in MODES:
        mode = "chat"
    now = _now()
    chat = {
        "id": uuid.uuid4().hex,
        "title": _clean_title(title) if title else DEFAULT_TITLE,
        "mode": mode,
        "created": now,
        "updated": now,
        "dsh_session_id": uuid.uuid4().hex if mode == "agent" else "",
        "pinned": False,
        # Новый чат открывается внизу ленты.
        "scroll": 1.0,
        "messages": [],
    }
    data.setdefault("version", VERSION)
    data.setdefault("chats", []).append(chat)
    data["active"] = chat["id"]
    return chat


def delete_chat(data, chat_id) -> bool:
    """Удалить чат; активным становится самый свежий из оставшихся."""
    chat = get_chat(data, chat_id)
    if chat is None:
        return False
    data["chats"] = [c for c in data.get("chats") or [] if c.get("id") != chat["id"]]
    if data.get("active") == chat["id"]:
        rest = sorted_chats(data)
        data["active"] = rest[0]["id"] if rest else ""
    return True


def rename_chat(data, chat_id, title) -> bool:
    """Переименовать чат (пустое имя → «Новый чат»)."""
    chat = get_chat(data, chat_id)
    if chat is None:
        return False
    chat["title"] = _clean_title(title)
    chat["updated"] = _now()
    return True


def touch(data, chat_id) -> bool:
    """Отметить чат изменённым (для сортировки списка)."""
    chat = get_chat(data, chat_id)
    if chat is None:
        return False
    chat["updated"] = _now()
    return True


def set_scroll(data, chat_id, value) -> bool:
    """Запомнить позицию ленты чата (доля 0..1, 1.0 — внизу)."""
    chat = get_chat(data, chat_id)
    if chat is None:
        return False
    chat["scroll"] = round(_clean_ratio(value, 1.0), 4)
    return True


def set_pinned(data, chat_id, pinned) -> bool:
    """Закрепить/открепить чат (закреплённые идут первыми в списке)."""
    chat = get_chat(data, chat_id)
    if chat is None:
        return False
    chat["pinned"] = bool(pinned)
    return True


def toggle_pinned(data, chat_id) -> bool | None:
    """Переключить закрепление; возвращает новое состояние или None."""
    chat = get_chat(data, chat_id)
    if chat is None:
        return None
    chat["pinned"] = not bool(chat.get("pinned"))
    return chat["pinned"]


def append_message(data, chat_id, message):
    """Дописать сообщение в чат и обновить время/авто-заголовок.

    Возвращает сохранённое сообщение (уже очищенное) или None.
    """
    chat = get_chat(data, chat_id)
    if chat is None:
        return None
    msg = _clean_message(message)
    if msg is None:
        return None
    chat.setdefault("messages", []).append(msg)
    chat["updated"] = msg["ts"] or _now()
    if chat.get("title") in ("", DEFAULT_TITLE) and msg["role"] == "user":
        # Первое сообщение может быть без текста — тогда берём имя файла.
        source = msg["text"].strip()
        if not source and msg["attachments"]:
            source = str(msg["attachments"][0].get("name") or "")
        if source:
            chat["title"] = auto_title(source)
    return msg


def format_chat_time(ts, now=None) -> str:
    """Время для списка чатов: «14:05», «вчера», «02.12»."""
    try:
        moment = datetime.datetime.fromtimestamp(float(ts))
    except (TypeError, ValueError, OSError):
        return ""
    today = (now or datetime.datetime.now()).date()
    day = moment.date()
    if day == today:
        return moment.strftime("%H:%M")
    if day == today - datetime.timedelta(days=1):
        return "вчера"
    if day.year == today.year:
        return moment.strftime("%d.%m")
    return moment.strftime("%d.%m.%y")


# ------------------------------------------------------------------ чтение
def _backup_broken(target: Path) -> None:
    """Битый файл → ``<имя>.bak`` (не теряем данные и не мешаем загрузке)."""
    backup = target.with_name(target.name + ".bak")
    try:
        os.replace(target, backup)
    except OSError:
        pass


def _legacy_path(target: Path, explicit_path) -> Path:
    """Где лежит старый общий ``ai_history.json``."""
    if explicit_path is not None:
        return target.parent / LEGACY_NAME
    return appdata_dir() / LEGACY_NAME


def _legacy_messages(path: Path):
    """Сообщения старого формата ``ai_history.json`` → сообщения чатов."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return []
    if isinstance(raw, dict):               # запас совместимости
        raw = raw.get("messages")
    if not isinstance(raw, list):
        return []
    messages = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        # Старый формат: role/content; новый: role/text.
        msg = _clean_message({
            "role": item.get("role"),
            "text": item.get("content") if "content" in item else item.get("text"),
            "ts": item.get("ts"),
        })
        if msg is not None:
            messages.append(msg)
    return messages


def load(login, path=None, legacy=None) -> dict:
    """Прочитать историю пользователя (с миграцией старого файла).

    * нет файла → пустая история (для известного логина пробуем миграцию);
    * битый JSON → бэкап ``.bak`` и пустая история;
    * старый ``ai_history.json`` → первый чат + ``.migrated``.

    Миграция не выполняется для ``guest``: старый файл общий для профиля, и
    без входа непонятно, чья это переписка.
    """
    target = store_path(login, path)
    if target.exists():
        try:
            raw = json.loads(target.read_text(encoding="utf-8-sig"))
        except Exception:
            _backup_broken(target)
            return empty_data()
        if not isinstance(raw, dict):
            _backup_broken(target)
            return empty_data()
        return normalize(raw)

    data = empty_data()
    legacy_path = Path(legacy) if legacy is not None else _legacy_path(target, path)
    if sanitize_login(login) == GUEST_LOGIN or not legacy_path.exists():
        return data

    messages = _legacy_messages(legacy_path)
    if not messages:
        return data

    chat = new_chat(data, "chat")
    chat["messages"] = messages
    chat["title"] = auto_title(next(
        (m["text"] for m in messages if m["role"] == "user" and m["text"].strip()),
        ""))
    try:
        stamp = legacy_path.stat().st_mtime
    except OSError:
        stamp = _now()
    chat["created"] = chat["updated"] = stamp
    data["active"] = chat["id"]
    if save(login, data, path=target):
        try:
            os.replace(legacy_path,
                       legacy_path.with_name(legacy_path.name + MIGRATED_SUFFIX))
        except OSError:
            pass
    return data


# ------------------------------------------------------------------ запись
def save(login, data, path=None) -> bool:
    """Атомарно записать историю. Ошибки диска не роняют окно — False."""
    target = store_path(login, path)
    payload = json.dumps(normalize(data), ensure_ascii=False, indent=1)
    tmp = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".ai_chats-", suffix=".tmp",
                                   dir=str(target.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)             # на Windows заменяет атомарно
        tmp = None
        return True
    except Exception:
        return False
    finally:
        if tmp:
            try:
                os.unlink(tmp)              # не оставляем хвостов при сбое
            except OSError:
                pass

