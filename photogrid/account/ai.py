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
import socket
import ssl
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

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

# ------------------------------------------------------ fallback без потока
# DPI и провайдеры часто рвут долгие потоковые соединения. Если ошибка похожа
# именно на обрыв (а не на отказ модели), повторяем запрос ещё раз без потока.
FALLBACK_NOTE = "Повторяю без потока…"
FALLBACK_BANNER = ("Соединение прервано. Возможно, провайдер ограничивает "
                   "длинные соединения — повторяю без потока.")
FALLBACK_VPN_ADVICE = ("Соединение обрывается даже без потока. Включите VPN "
                       "и повторите запрос.")
# Узкие признаки обрыва: обычная «нет сети» или 402/429 сюда не попадают.
_STREAM_BREAK_HINTS = (
    "transport", "stream", "sse", "connection", "connect", "reset",
    "aborted", "abort", "broken pipe", "eof", "hang up", "timed out",
    "timeout", "closed", "unreachable", "обрыв", "соедин", "поток",
    "таймаут", "закрыт", "разорван",
)
_STREAM_BREAK_CODES = frozenset({
    "transport_error", "transport_closed", "stream_closed", "stream_error",
    "connection_error", "connection_reset", "timeout", "read_timeout",
    "upstream_error",
})


def _looks_like_stream_break(*texts):
    """Текст похож на обрыв соединения/потока (а не на отказ модели)."""
    low = " ".join(str(item or "").lower() for item in texts)
    return bool(low) and any(hint in low for hint in _STREAM_BREAK_HINTS)


def is_stream_break(exc):
    """Ошибка клиента — признак оборванного потока/соединения?

    Понимает ``AiError`` (им уже обёрнут ответ сервера), ``ApiError`` и
    ``NetworkError``. ``upstream_error``/502 считаем обрывом: сервер так же
    отвечает, когда DPI рвёт его соединение с DeepSeek.
    """
    if exc is None:
        return False
    status = getattr(exc, "status", None)
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    code = str(getattr(exc, "code", "") or "").lower()
    message = str(getattr(exc, "message", "") or "")
    data = getattr(exc, "data", None) or {}
    detail = str(data.get("detail") or "") if isinstance(data, dict) else ""
    if code in _STREAM_BREAK_CODES or status in (502, 504):
        return True
    if status in (400, 401, 402, 403, 404, 413, 429):
        return False
    return _looks_like_stream_break(code, message, detail, exc)


# ----------------------------------------------------- диагностика сети
DIAG_STEP_ORDER = ("dns", "tcp", "status", "state", "stream")
DIAG_TITLES = {
    "dns": "DNS",
    "tcp": "TCP 443",
    "status": "HTTPS /status",
    "state": "AI-состояние",
    "stream": "Пробный поток",
}
DIAG_TIMEOUTS = {"dns": 3.0, "tcp": 4.0, "status": 5.0, "state": 8.0,
                 "stream": 20.0}


def _diag_step(step_id, ok, started, detail="", skipped=False):
    """Один шаг отчёта: время в мс и человеческий результат."""
    return {
        "id": step_id,
        "title": DIAG_TITLES.get(step_id, step_id),
        "ok": bool(ok),
        "skipped": bool(skipped),
        "ms": max(0, int(round((time.monotonic() - started) * 1000))),
        "detail": str(detail or "")[:240],
    }


def _diag_skipped(step_id, started, reason):
    return _diag_step(step_id, False, started, reason, skipped=True)


def _resolve_with_timeout(host, port, timeout):
    """DNS с жёстким таймаутом: getaddrinfo не умеет timeout сам."""
    result = {}

    def worker():
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            result["ips"] = sorted({info[4][0] for info in infos if info[4]})
        except Exception as exc:  # noqa: BLE001 - причина уйдёт в отчёт
            result["error"] = exc

    thread = threading.Thread(target=worker, name="ai-diag-dns", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError(f"DNS не ответил за {timeout:g} с")
    if "error" in result:
        raise result["error"]
    return result.get("ips") or []


def _default_dns(host, port, timeout):
    return _resolve_with_timeout(host, port, timeout)


def _default_tcp(host, port, timeout):
    with socket.create_connection((host, port), timeout=timeout):
        return "соединение установлено"


def _stream_url(api):
    """Адрес потокового прокси (DSH ходит в /v1/chat/completions)."""
    base = str(getattr(api, "base", "") or getattr(api, "base_url", "")
               or "").rstrip("/")
    if not base:
        return ""
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _default_stream_probe(api, host, port, timeout, model):
    """Короткий POST со stream=true: проверяем, что поток живёт.

    Тратим минимум токенов (``max_tokens=1``). Ждём первое ``data:``-событие
    (или пинги, если модель думает) и ловим обрыв соединения. Если сервер
    отвечает 401/402/404 — эндпоинт есть, но проверить поток нельзя: шаг
    пропускается, чтобы отчёт не путал «нет баланса» с «рвётся поток».
    """
    url = _stream_url(api)
    if not url:
        return {"ok": False, "skipped": True, "detail": "адрес прокси не задан"}
    token = str(getattr(api, "token", "") or "")
    payload = {
        "model": str(model or "deepseek-flash"),
        "messages": [{"role": "user", "content": "ping"}],
        "stream": True,
        "max_tokens": 1,
    }
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "text/event-stream")
    request.add_header("User-Agent", f"{branding.APP_NAME}/diag")
    if token:
        request.add_header("Authorization", "Bearer " + token)
        request.add_header("x-api-key", token)
    ctx = getattr(api, "_ctx", None) or ssl.create_default_context()
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=ctx) as resp:
            ctype = str(resp.headers.get("Content-Type", ""))
            if "text/event-stream" not in ctype.lower():
                return {"ok": True, "skipped": True,
                        "detail": f"ответ не потоковый ({ctype or 'без типа'})"}
            # Держим соединение до первого data-события или до таймаута:
            # DPI обычно рвёт поток через десятки секунд, поэтому одного
            # заголовка 200 мало — нужно убедиться, что канал жив.
            started = time.monotonic()
            while time.monotonic() - started < timeout:
                line = resp.readline()
                if not line:
                    return {"ok": False, "skipped": False,
                            "detail": "поток закрылся без данных"}
                text = line.decode("utf-8", "replace").strip()
                if text.startswith("data:"):
                    if '"error"' in text or "'error'" in text:
                        return {"ok": False, "skipped": False,
                                "detail": f"сервер прислал ошибку в потоке: "
                                          f"{text[:120]}"}
                    elapsed = time.monotonic() - started
                    return {"ok": True, "skipped": False,
                            "detail": f"data-блок получен за {elapsed:.1f} с"}
                # Комментарии-пинги (": ping") просто держат соединение.
            return {"ok": True, "skipped": False,
                    "detail": f"соединение держалось {timeout:.0f} с "
                              "(данных модели не было)"}
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 402, 403, 404, 405):
            return {"ok": True, "skipped": True,
                    "detail": f"эндпоинт ответил {exc.code}: проверка потока "
                              "требует входа и баланса"}
        return {"ok": False, "skipped": False,
                "detail": f"HTTP {exc.code}"}
    except (urllib.error.URLError, TimeoutError, OSError, ConnectionError) as exc:
        return {"ok": False, "skipped": False,
                "detail": f"{type(exc).__name__}: {exc}"}


def _diag_report(base_url, steps):
    """Собрать вердикт по шагам (DNS/TCP/status важнее остальных)."""
    by_id = {step["id"]: step for step in steps}
    critical = [by_id[key] for key in ("dns", "tcp", "status") if key in by_id]
    stream = by_id.get("stream") or {}
    if any((not step["ok"]) and not step["skipped"] for step in critical):
        verdict = "server_down"
        text = "Сервер недоступен"
    elif (not stream.get("ok", True)) and not stream.get("skipped"):
        verdict = "stream_broken"
        text = "Поток обрывается — попробуйте без VPN/с VPN"
    else:
        verdict = "network_ok"
        text = "Сеть в порядке"
    return {
        "ok": verdict == "network_ok",
        "verdict": verdict,
        "verdict_text": text,
        "base_url": base_url,
        "steps": steps,
        "ts": time.time(),
    }


def diagnose_network(api=None, *, model="deepseek-flash", dns_resolver=None,
                     tcp_connector=None, stream_probe=None):
    """Проверить сеть по шагам: DNS → TCP → HTTPS → AI → поток.

    Возвращает словарь с ``steps`` (у каждого время и результат) и
    ``verdict``: ``network_ok``, ``server_down`` или ``stream_broken``.
    Никогда не бросает: любая ошибка превращается в шаг отчёта.

    ``dns_resolver``/``tcp_connector``/``stream_probe`` можно подменить в
    тестах — тогда реальная сеть не используется.
    """
    dns = dns_resolver or _default_dns
    tcp = tcp_connector or _default_tcp
    probe = stream_probe or _default_stream_probe
    steps = []
    base_url = str(getattr(api, "base", "") or getattr(api, "base_url", "")
                   or "").strip()
    parsed = urlparse(base_url) if base_url else None
    host = (parsed.hostname if parsed else "") or ""
    port = (parsed.port if parsed else None) or (
        443 if (parsed and parsed.scheme == "https") else 80)

    # 1. DNS
    started = time.monotonic()
    if not host:
        steps.append(_diag_step("dns", False, started, "адрес сервера не задан"))
        dns_ok = False
    else:
        try:
            ips = dns(host, port, DIAG_TIMEOUTS["dns"])
            values = ips if isinstance(ips, (list, tuple, set)) else [ips]
            values = [str(item) for item in values if item]
            steps.append(_diag_step(
                "dns", True, started,
                f"{host} → {', '.join(values[:3]) if values else 'адрес получен'}"))
            dns_ok = True
        except Exception as exc:  # noqa: BLE001 - причина уйдёт в отчёт
            steps.append(_diag_step("dns", False, started,
                                    f"{type(exc).__name__}: {exc}"))
            dns_ok = False

    # 2. TCP
    started = time.monotonic()
    if not dns_ok:
        steps.append(_diag_skipped("tcp", started, "пропущено: DNS не прошёл"))
        tcp_ok = False
    else:
        try:
            detail = tcp(host, port, DIAG_TIMEOUTS["tcp"])
            steps.append(_diag_step("tcp", True, started,
                                    detail or f"{host}:{port} доступен"))
            tcp_ok = True
        except Exception as exc:  # noqa: BLE001
            steps.append(_diag_step(
                "tcp", False, started,
                f"{host}:{port} — {type(exc).__name__}: {exc}"))
            tcp_ok = False

    # 3. HTTPS /status
    started = time.monotonic()
    if not tcp_ok:
        steps.append(_diag_skipped("status", started,
                                   "пропущено: TCP не прошёл"))
        status_ok = False
    else:
        try:
            data = api.request("GET", "/status", timeout=DIAG_TIMEOUTS["status"])
            version = ""
            if isinstance(data, dict):
                version = str(data.get("version") or data.get("server_build")
                              or "")
            steps.append(_diag_step(
                "status", True, started,
                ("сервер ответил" + (f": {version}" if version else ""))))
            status_ok = True
        except Exception as exc:  # noqa: BLE001
            steps.append(_diag_step(
                "status", False, started,
                f"{type(exc).__name__}: {getattr(exc, 'message', exc)}"))
            status_ok = False

    # 4. Короткий запрос с авторизацией (GET /ai/state)
    started = time.monotonic()
    if not status_ok:
        steps.append(_diag_skipped("state", started,
                                   "пропущено: HTTPS не прошёл"))
    else:
        try:
            data = api.request("GET", "/ai/state", timeout=DIAG_TIMEOUTS["state"])
            balance = data.get("balance") if isinstance(data, dict) else None
            detail = "ответ получен"
            if isinstance(balance, int):
                detail += f", баланс {format_number(balance)} t"
            steps.append(_diag_step("state", True, started, detail))
        except Exception as exc:  # noqa: BLE001
            code = str(getattr(exc, "code", "") or "")
            status = getattr(exc, "status", None)
            detail = f"{code or type(exc).__name__}"
            if status:
                detail += f" ({status})"
            if isinstance(exc, (ApiError, AiError)):
                # Сервер доступен, но запрос не принят — это не «сеть упала».
                steps.append(_diag_step(
                    "state", False, started,
                    detail + ": " + str(getattr(exc, "message", ""))[:160]))
            else:
                steps.append(_diag_step("state", False, started,
                                        f"{detail}: {exc}"))

    # 5. Пробный поток (если эндпоинт есть и есть баланс)
    started = time.monotonic()
    if not status_ok:
        steps.append(_diag_skipped("stream", started,
                                   "пропущено: HTTPS не прошёл"))
    else:
        try:
            result = probe(api, host, port, DIAG_TIMEOUTS["stream"], model)
            if not isinstance(result, dict):
                result = {"ok": False, "detail": str(result)}
            steps.append(_diag_step(
                "stream", bool(result.get("ok")), started,
                result.get("detail") or "", skipped=bool(result.get("skipped"))))
        except Exception as exc:  # noqa: BLE001
            steps.append(_diag_step(
                "stream", False, started,
                f"{type(exc).__name__}: {exc}"))

    return _diag_report(base_url, steps)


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

    def chat(self, messages, max_tokens=None, on_fallback=None):
        """Отправить контекст и получить ответ модели.

        Если ответ оборвался по транспорту (DPI/провайдер рвёт долгое
        соединение), один раз повторяем тот же запрос с ``stream=False`` и
        сообщаем об этом через ``on_fallback`` — окно покажет «Повторяю без
        потока…». Сам серверный ``/ai/chat`` не потоковый, но явный флаг
        оставляем: так fallback сработает и на будущем потоковом пути.
        """
        payload = {"messages": self._prepare(messages)}
        if max_tokens is not None:
            try:
                payload["max_tokens"] = max(1, int(max_tokens))
            except (TypeError, ValueError):
                pass
        try:
            data = self._request("POST", "/ai/chat", data=payload,
                                 timeout=CHAT_TIMEOUT)
        except AiError as exc:
            if not is_stream_break(exc):
                raise
            if on_fallback is not None:
                try:
                    on_fallback(FALLBACK_BANNER)
                except Exception:       # noqa: BLE001 - колбэк не должен мешать
                    pass
            try:
                data = self._request(
                    "POST", "/ai/chat",
                    data=dict(payload, stream=False),
                    timeout=CHAT_TIMEOUT)
            except AiError as second:
                if is_stream_break(second):
                    # Обрыв повторился — понятная ошибка с советом про VPN.
                    second.message = f"{second.message} {FALLBACK_VPN_ADVICE}"
                    second.data = dict(second.data or {},
                                       stream_fallback_failed=True)
                raise
            if not isinstance(data, dict):
                raise AiError("server", MESSAGES["server"])
            data = dict(data)
            data["stream_fallback"] = True
            return data
        if not isinstance(data, dict) or not isinstance(data.get("reply"), str):
            raise AiError("server", MESSAGES["server"],
                          data=data if isinstance(data, dict) else None)
        return data

    def diagnostics(self, model=None):
        """Проверить сеть по шагам (DNS → TCP → HTTPS → AI → поток)."""
        try:
            api = self.api
        except AiError:
            api = None
        return diagnose_network(api, model=model or "deepseek-flash")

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
