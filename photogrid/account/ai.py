"""Клиент AI-ассистента: запросы к нашему серверу и локальная история.

Ключ DeepSeek в клиент не попадает: здесь только методы нашего API
(``/api/v1/ai/state``, ``/ai/chat``, ``/ai/topup``), а с моделью общается
сервер. Ошибки сервера переводятся в готовые русские сообщения, чтобы окно
не показывало пользователю машинные коды.

История переписки лежит в ``%APPDATA%\\PhotoEnjoyer\\ai_history.json``
(последние 30 сообщений). Запись атомарная: сначала временный файл рядом,
затем ``os.replace`` — оборванная запись не оставит битый JSON. В запрос
уходит не больше 20 последних сообщений, как требует сервер.
"""
import json
import os
import tempfile
import threading
from pathlib import Path

from .. import branding
from .api import ApiError, NetworkError

HISTORY_NAME = "ai_history.json"
HISTORY_LIMIT = 30              # сколько сообщений храним локально
CONTEXT_LIMIT = 20              # сколько сообщений отправляем на сервер
MAX_CHARS = 8000                # ограничение сервера на одно сообщение
CHAT_TIMEOUT = 120.0            # модель может думать долго — не рвём сразу

# Готовые тексты для интерфейса: окно ничего не досочиняет.
MESSAGES = {
    "no_balance": "Закончились токены. Нажмите «Пополнить», чтобы продолжить.",
    "ai_disabled": "AI-ассистент отключён администратором. Попробуйте позже.",
    "rate_limited": "Слишком много запросов подряд. Подождите минуту и повторите.",
    "upstream_error": "DeepSeek не ответил. Попробуйте ещё раз через минуту.",
    "not_updated": "Функция появится после обновления сервера.",
    "bad_messages": "Сообщение пустое или слишком длинное (до 8000 символов).",
    "unauthorized": "Войдите в аккаунт, чтобы пользоваться AI-ассистентом.",
    "network": "Нет связи с сервером. Проверьте интернет и попробуйте снова.",
    "bad_amount": "Введите сумму пополнения в рублях.",
    "server": "Сервер не смог обработать запрос. Попробуйте ещё раз.",
}

# Коды, после которых окно блокирует ввод до исправления ситуации.
BLOCKING_CODES = ("no_balance", "ai_disabled", "not_updated", "unauthorized")


class AiError(Exception):
    """Понятная пользователю ошибка AI-ассистента.

    ``code`` — машинный код (no_balance, ai_disabled, rate_limited,
    upstream_error, not_updated, unauthorized, bad_messages, bad_amount,
    network, server), ``message`` — готовый русский текст для интерфейса.
    """

    def __init__(self, code, message, status=None, data=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.data = data or {}

    @property
    def blocking(self):
        """Нужно ли блокировать ввод после такой ошибки."""
        return self.code in BLOCKING_CODES

    def __str__(self):
        return self.message


def human_error(exc):
    """ApiError/NetworkError/AiError → AiError с человеческим текстом.

    Коды сервера (``no_balance``, ``ai_disabled``…) важнее HTTP-статуса: сервер
    может вернуть 402 и без кода, а старый сервер без ``/ai/*`` — просто 404.
    """
    if isinstance(exc, AiError):
        return exc
    status = getattr(exc, "status", None)
    code = str(getattr(exc, "code", "") or "")
    data = getattr(exc, "data", None) or {}
    if isinstance(exc, NetworkError):
        return AiError("network", MESSAGES["network"], data={"detail": str(exc)})
    if code == "no_balance" or status == 402:
        key = "no_balance"
    elif code == "ai_disabled" or status == 503:
        key = "ai_disabled"
    elif code == "rate_limited" or status == 429:
        key = "rate_limited"
    elif code == "upstream_error" or status == 502:
        key = "upstream_error"
    elif code in ("http_404", "not_found") or status == 404:
        key = "not_updated"
    elif code in ("token_invalid", "unauthorized", "token_expired") or status in (401, 403):
        key = "unauthorized"
    elif code == "bad_amount":
        # У пополнения свой 400: показываем текст сервера про допустимую сумму.
        text = str(getattr(exc, "message", "") or "").strip() or MESSAGES["bad_amount"]
        return AiError("bad_amount", text, status=status, data=data)
    elif code == "bad_messages" or status == 400:
        key = "bad_messages"
    else:
        # Сервер обычно присылает русский message — показываем его как есть.
        text = str(getattr(exc, "message", "") or "").strip()
        return AiError("server", text or MESSAGES["server"], status=status, data=data)
    return AiError(key, MESSAGES[key], status=status, data=data)


# ------------------------------------------------------------------ формат
def format_number(value):
    """1234567 → «1 234 567» (тонкие пробелы не нужны, обычные читабельны)."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 0
    return f"{number:,}".replace(",", " ")


def format_rub(value):
    """Рубли без лишних нулей: 6.3 → «6,3», 150 → «150»."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        amount = 0.0
    if amount >= 100:
        return format_number(round(amount))
    text = f"{amount:.1f}".rstrip("0").rstrip(".")
    return (text or "0").replace(".", ",")


def tokens_for_rub(amount_rub, rub_per_million):
    """Сколько токенов дадут за сумму по тарифу «рублей за 1 млн»."""
    try:
        amount = float(amount_rub)
        tariff = float(rub_per_million)
    except (TypeError, ValueError):
        return 0
    if amount <= 0 or tariff <= 0:
        return 0
    return int(amount * 1_000_000 / tariff)


def format_balance(balance, rub_per_million):
    """Плашка баланса: «42 000 токенов · ≈ 6,3 ₽»."""
    balance = int(balance or 0)
    rub = balance * float(rub_per_million or 0) / 1_000_000
    return f"{format_number(balance)} токенов · ≈ {format_rub(rub)} ₽"


# ----------------------------------------------------------------- история
def history_file():
    """Путь к истории: ``%APPDATA%\\PhotoEnjoyer\\ai_history.json``.

    Если APPDATA не задан (не-Windows, тесты), используем домашнюю папку,
    чтобы клиент не падал и история не улетала в текущий каталог.
    """
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / branding.APP_SLUG / HISTORY_NAME
    if os.name == "nt":
        return Path.home() / "AppData" / "Roaming" / branding.APP_SLUG / HISTORY_NAME
    return Path.home() / f".{branding.APP_SLUG.lower()}" / HISTORY_NAME


def _clean(item):
    """Одно сообщение из файла/запроса → безопасный словарь (или None)."""
    if not isinstance(item, dict):
        return None
    role = str(item.get("role", "")).strip().lower()
    content = item.get("content")
    if role not in ("user", "assistant") or not isinstance(content, str):
        return None
    content = content.strip()
    if not content:
        return None
    return {"role": role, "content": content[:MAX_CHARS]}


def trim_history(messages, limit=HISTORY_LIMIT):
    """Оставляет только корректные сообщения, последние ``limit`` штук."""
    items = [m for m in (_clean(x) for x in (messages or [])) if m]
    if not limit or limit < 1:
        return items
    return items[-int(limit):]


def load_history(path=None):
    """Читает историю. Битый/чужой файл — пустая история, без исключений."""
    target = Path(path) if path is not None else history_file()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return []
    if isinstance(raw, dict):                    # запас совместимости
        raw = raw.get("messages")
    if not isinstance(raw, list):
        return []
    return trim_history(raw)


def save_history(messages, path=None):
    """Атомарно пишет историю. Ошибки диска не роняют окно — возвращаем False."""
    target = Path(path) if path is not None else history_file()
    payload = json.dumps(trim_history(messages), ensure_ascii=False, indent=1)
    tmp = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".ai_history-", suffix=".tmp",
                                   dir=str(target.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)                 # на Windows заменяет атомарно
        tmp = None
        return True
    except Exception:
        return False
    finally:
        if tmp:
            try:
                os.unlink(tmp)                  # не оставляем хвостов при сбое
            except OSError:
                pass


# ------------------------------------------------------------------ клиент
class AiClient:
    """Тонкая обёртка над ``ApiClient``/``Session`` для раздела AI.

    ``AiClient(session)`` берёт ``session.api`` и уже установленный токен.
    В тестах можно передать подставной ``api`` или готовый ``client``
    в панель, не поднимая сервер.
    """

    def __init__(self, session=None, api=None, path=None):
        self.session = session
        self._api = api if api is not None else getattr(session, "api", None)
        self.path = Path(path) if path is not None else None
        self._lock = threading.Lock()

    # ---- доступ к API
    @property
    def api(self):
        if self._api is None:
            if self.session is None:
                raise AiError("unauthorized", MESSAGES["unauthorized"])
            # Импорт отложен: cryptography нужна только реальному клиенту.
            from . import gate
            self._api = gate.make_api()
        return self._api

    def _request(self, method, path, data=None, timeout=None):
        """Один запрос с переводом любых сбоев в AiError."""
        try:
            api = self.api
            if timeout is not None:
                return api.request(method, path, data=data, timeout=timeout)
            return api.request(method, path, data=data)
        except AiError:
            raise
        except (NetworkError, ApiError) as exc:
            raise human_error(exc) from exc
        except Exception as exc:                # пустой адрес сервера, DNS, TLS…
            raise AiError("network", MESSAGES["network"],
                          data={"detail": str(exc)}) from exc

    # ---- методы API
    def state(self):
        """Баланс, тариф, реквизиты и последние заявки."""
        data = self._request("GET", "/ai/state")
        if not isinstance(data, dict):
            raise AiError("server", MESSAGES["server"])
        return data

    def chat(self, messages, max_tokens=None):
        """Отправить контекст и получить ответ модели."""
        payload = {"messages": self._prepare(messages)}
        if max_tokens is not None:
            try:
                payload["max_tokens"] = max(1, int(max_tokens))
            except (TypeError, ValueError):
                pass
        data = self._request("POST", "/ai/chat", data=payload, timeout=CHAT_TIMEOUT)
        if not isinstance(data, dict) or not isinstance(data.get("reply"), str):
            raise AiError("server", MESSAGES["server"],
                          data=data if isinstance(data, dict) else None)
        return data

    def topup(self, amount_rub, note=""):
        """Создать заявку на пополнение (оплата подтверждается вручную)."""
        try:
            amount = int(amount_rub)
        except (TypeError, ValueError):
            amount = 0
        if amount <= 0:
            raise AiError("bad_amount", MESSAGES["bad_amount"])
        data = self._request("POST", "/ai/topup", data={
            "amount_rub": amount, "note": str(note or "")[:500]})
        if not isinstance(data, dict):
            raise AiError("server", MESSAGES["server"])
        return data

    def _prepare(self, messages):
        """Контекст для сервера: только роли user/assistant, последние 20."""
        items = []
        for item in messages or []:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role", "")).strip().lower()
            content = item.get("content")
            if role not in ("user", "assistant") or not isinstance(content, str):
                continue
            content = content.strip()
            if not content:
                continue
            if len(content) > MAX_CHARS:
                raise AiError("bad_messages", MESSAGES["bad_messages"])
            items.append({"role": role, "content": content})
        items = items[-CONTEXT_LIMIT:]
        if not items or items[-1]["role"] != "user":
            raise AiError("bad_messages", MESSAGES["bad_messages"])
        return items

    # ---- локальная история
    def history_path(self):
        return self.path or history_file()

    def load_history(self):
        return load_history(self.history_path())

    def save_history(self, messages):
        with self._lock:
            return save_history(messages, self.history_path())

    def remember(self, user_text, reply_text):
        """Дописать пару «вопрос — ответ» и вернуть обрезанную историю."""
        messages = self.load_history()
        messages.append({"role": "user", "content": str(user_text)})
        messages.append({"role": "assistant", "content": str(reply_text)})
        messages = trim_history(messages)
        self.save_history(messages)
        return messages

    def clear_history(self):
        try:
            self.history_path().unlink()
        except OSError:
            pass
