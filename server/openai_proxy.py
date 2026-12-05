"""Прокси к DeepSeek для агентского движка DSH: OpenAI и Anthropic Messages.

DSH (DeepSeek Harness) — внешний движок (MIT), который запускается у
пользователя. Для DeepSeek он использует **Anthropic Messages API**:
``POST {base}/messages`` (``dsh-llm-deepseek``), а не OpenAI chat completions.
Поэтому сервер принимает оба протокола:

* ``POST /v1/chat/completions`` — OpenAI-совместимый (старые сборки DSH и
  сторонние клиенты), ответы/ошибки в формате OpenAI;
* ``POST /v1/messages`` — Anthropic Messages API (``anthropic-version``,
  ``x-api-key``, SSE с событиями ``message_start``/``content_block_delta``/
  ``message_delta``/``message_stop``), ответы/ошибки в формате Anthropic.

Настоящий ключ DeepSeek остаётся на сервере: DSH получает токен сессии
PhotoEnjoyer (``x-api-key`` или ``Authorization: Bearer ...``), а этот модуль
проверяет токен, настройки, лимиты и баланс пользователя и пересылает запрос
в DeepSeek.

Модуль не знает про WSGI: приложение (``server/app.py``) передаёт объект
``App``, запрос и соединение SQLite. Ошибки поднимаются как ``OpenAiError``
(формат OpenAI) или его наследник ``AnthropicError`` (формат Anthropic) —
приложение превращает их в тело ошибки соответствующего протокола.

Стрим не ждёт DeepSeek: HTTP-статус и заголовки SSE отдаются сразу, соединение
с DeepSeek открывается в фоновом потоке, а клиент до этого получает keepalive
``: ping``. Ошибка открытия приходит отдельным SSE-событием (статус уже 200).

Учёт: списание ``input + 4 × output`` и строка в ``ai_usage`` — после ответа.
Для Anthropic вход считается как ``input_tokens`` + ``cache_read_input_tokens``
+ ``cache_creation_input_tokens``. Если провайдер не прислал ``usage`` —
оценка по длине текста (символы / 4) с пометкой ``usage_estimated``.
"""
import http.client
import json
import os
import queue
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

from . import ai, db

UPSTREAM_URL = ai.DEEPSEEK_URL
# Anthropic-совместимый endpoint DeepSeek (официальный адрес из DSH:
# PUBLIC_BASE_URL = "https://api.deepseek.com/anthropic" + "/v1/messages").
ANTHROPIC_URL = "https://api.deepseek.com/anthropic/v1/messages"
# Версия протокола по умолчанию: DSH всегда шлёт 2023-06-01, но клиент может
# прислать свою — её и пересылаем.
ANTHROPIC_VERSION = "2023-06-01"
# Тот же предел тела, что и у остальных запросов приложения (app.MAX_BODY).
# Проверяем явно, чтобы /v1/messages отвечал ошибкой Anthropic, а не 500.
MAX_BODY_BYTES = 12 * 1024 * 1024
# Файл журнала диагностики: выставляется в chat_completions (рядом с базой).
_LOG_PATH = None
# Агентский шаг бывает долгим (рассуждения + инструменты) — таймаут с запасом.
TIMEOUT = 300
# Отдельный предел на ОТКРЫТИЕ upstream при стриме: клиент уже получил 200 и
# пинги, но если DeepSeek не отдал заголовки за минуту, это уже недоступность,
# а не «думает». После заголовков чтение снова идёт с TIMEOUT (см.
# _restore_read_timeout), поэтому долгие паузы между чанками не рвут поток.
OPEN_TIMEOUT = 60
RATE_LIMIT = ai.AGENT_RATE_LIMIT       # 30 запросов в минуту на пользователя
RATE_WINDOW = ai.RATE_WINDOW

# Для «обычного» запроса действуют те же пределы, что у /api/v1/ai/chat.
# Агентский запрос (tools/tool_calls/role=tool) несёт результаты инструментов,
# поэтому его пределы выше: иначе длинный вывод инструмента рвёт сессию DSH.
MAX_MESSAGES = ai.MAX_MESSAGES          # 20
MAX_CHARS = ai.MAX_CHARS                # 8000
AGENT_MAX_MESSAGES = 100
AGENT_MAX_CHARS = 100_000

# Заголовки SSE. Content-Length не ставим: поток небуферизованный, длину
# заранее знать нельзя. X-Accel-Buffering отключает буферизацию в nginx.
STREAM_HEADERS = [
    ("Content-Type", "text/event-stream"),
    ("Cache-Control", "no-cache"),
    ("X-Accel-Buffering", "no"),
    ("X-Content-Type-Options", "nosniff"),
]

# Пока upstream «думает», клиент не должен видеть тишину: хостинг (uWSGI) и
# сам DSH считают простаивающее соединение оборванным. Каждые PING_INTERVAL
# секунд отправляем комментарий SSE — он валиден и клиентами игнорируется.
PING_INTERVAL = 10
PING = b": ping\n\n"


class OpenAiError(Exception):
    """Ошибка прокси в формате OpenAI: {"error": {message, type, code}}."""

    def __init__(self, status, code, message, type="invalid_request_error", **extra):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.type = str(type)
        self.extra = extra

    def as_body(self):
        error = {"message": self.message, "type": self.type, "code": self.code}
        error.update(self.extra)
        return {"error": error}


class AnthropicError(OpenAiError):
    """Ошибка прокси в формате Anthropic Messages API.

    Anthropic отвечает ``{"type": "error", "error": {"type", "message"}}``;
    HTTP-статус остаётся нашим (402/429/502/503), а ``type`` — из словаря
    Anthropic (``invalid_request_error``, ``authentication_error``,
    ``rate_limit_error``, ``api_error``, ``overloaded_error`` и т. п.).
    """

    def __init__(self, status, error_type, message, **extra):
        # В Anthropic тип ошибки — и есть «код»: держим их одним значением,
        # чтобы as_body() не подставлял OpenAI-тип по умолчанию.
        super().__init__(status, error_type, message, type=error_type, **extra)

    def as_body(self):
        error = {"type": self.type, "message": self.message}
        # balance/min_charge/retry_after не обязательны для DSH, но помогают
        # клиенту и диагностике; поля протокола не перекрываем.
        for key, value in self.extra.items():
            error.setdefault(key, value)
        return {"type": "error", "error": error}


def anthropic_error_type(status):
    """Тип ошибки Anthropic по HTTP-статусу (для отказов самого прокси)."""
    status = int(status)
    if status == 401:
        return "authentication_error"
    if status == 403:
        return "permission_error"
    if status == 404:
        return "not_found_error"
    if status == 413:
        return "request_too_large"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "api_error"
    return "invalid_request_error"


class StreamResponse:
    """Небуферизованный ответ WSGI: приложение вернёт ``iterator`` как тело.

    WSGI-сервер сам вызывает ``close()`` у итератора при обрыве клиента —
    генератор в ``_stream`` ловит ``GeneratorExit`` и закрывает upstream.
    """

    def __init__(self, iterator, headers=None):
        self.iterator = iterator
        self.headers = headers or list(STREAM_HEADERS)


# ------------------------------------------------------------------ транспорт
def open_request(request, timeout, proxy=""):
    """Единственная точка выхода в сеть — тесты подменяют её без сети.

    Повторяет поведение ``ai.open_request``: при заданном прокси создаёт
    отдельный opener, иначе пользуется обычным urlopen.
    """
    return ai.open_request(request, timeout, proxy)


# --------------------------------------------------------------- авторизация
def _token_from_request(req):
    """Токен сессии PhotoEnjoyer из запроса.

    DSH подставляет наш токен в ``x-api-key`` (Anthropic-стиль), остальные
    клиенты — в ``Authorization: Bearer``. Оба варианта равнозначны.
    """
    key = req.environ.get("HTTP_X_API_KEY")
    if isinstance(key, str) and key.strip():
        return key.strip()
    header = getattr(req, "auth_header", "") or ""
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return ""


def _authorize(app, req, con, anthropic=False):
    """Тот же auth(), что у остальных защищённых роутов, но ошибки прокси.

    ``app.auth`` читает только ``Authorization``, поэтому выбранный токен
    (из ``x-api-key`` или ``Authorization``) подставляем в это поле. Лицензию
    не требуем жёстко (как и /api/v1/ai/chat): доступ решает включённый
    ассистент и баланс. Заблокированный пользователь и отвязанное устройство
    по-прежнему получают отказ из общего auth().
    """
    from .app import HttpError         # локальный импорт: app импортирует этот модуль

    token = _token_from_request(req)
    if token:
        req.auth_header = "Bearer " + token
    elif anthropic:
        raise AnthropicError(401, "authentication_error", "Требуется вход")
    try:
        return app.auth(req, con, license_required=False)
    except HttpError as e:
        if e.status == 401:
            message = "Недействительный токен сессии. Войдите в приложение заново."
            if anthropic:
                # DSH различает «ключ неверный» по типу authentication_error
                raise AnthropicError(401, "authentication_error", message)
            # DSH различает «ключ неверный» по коду invalid_api_key
            raise OpenAiError(401, "invalid_api_key", message)
        if anthropic:
            raise AnthropicError(e.status, anthropic_error_type(e.status), e.message)
        raise OpenAiError(e.status, e.code, e.message)


# ------------------------------------------------------------------ проверки
def _read_body(req):
    """JSON-тело запроса; ошибки разбора — тоже в формате OpenAI."""
    try:
        return req.json()
    except Exception as e:              # noqa: BLE001 — HttpError из app.Request
        status = int(getattr(e, "status", 400) or 400)
        code = getattr(e, "code", "invalid_request")
        message = getattr(e, "message", "Некорректный JSON")
        raise OpenAiError(status, code, message)


def _check_enabled(settings, anthropic=False):
    """Включён ли ассистент и задан ли ключ DeepSeek; возвращает ключ."""
    if settings["ai_enabled"] != "1":
        message = "AI-ассистент отключён администратором."
        if anthropic:
            raise AnthropicError(503, "api_error", message)
        raise OpenAiError(503, "ai_disabled", message, type="service_unavailable")
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        message = ("На сервере не настроен ключ DeepSeek API — функция недоступна. "
                   "Обратитесь к администратору.")
        if anthropic:
            raise AnthropicError(503, "api_error", message)
        raise OpenAiError(503, "ai_disabled", message, type="service_unavailable")
    return key


def _read_anthropic_body(req):
    """Тело /v1/messages: JSON-объект, ошибки — в формате Anthropic.

    Предел размера проверяем и здесь: ``app.Request.body`` уже отдаёт 413 на
    ``CONTENT_LENGTH`` больше лимита, но проверка нужна и для честного
    сообщения в протоколе Anthropic (request_too_large), а не 500.
    """
    try:
        raw = req.body
    except Exception as e:              # noqa: BLE001 — HttpError из app.Request
        status = int(getattr(e, "status", 400) or 400)
        raise AnthropicError(status, anthropic_error_type(status),
                             getattr(e, "message", "Некорректный запрос"))
    if len(raw) > MAX_BODY_BYTES:
        raise AnthropicError(413, "request_too_large", "Слишком большой запрос")
    if not raw:
        raise AnthropicError(400, "invalid_request_error", "Тело запроса пустое")
    try:
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise AnthropicError(400, "invalid_request_error", "Некорректный JSON")
    if not isinstance(body, dict):
        raise AnthropicError(400, "invalid_request_error", "Ожидался JSON-объект")
    return body, len(raw)


def _content_text(content):
    """Текст сообщения: строка или массив частей (OpenAI multimodal)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, str):
                out.append(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                out.append(part["text"])
        return "".join(out)
    return ""


def _is_agent_request(body):
    """Агентский ли это запрос (tools / tool_calls / роль tool)."""
    if body.get("tools"):
        return True
    messages = body.get("messages")
    if isinstance(messages, list):
        for item in messages:
            if not isinstance(item, dict):
                continue
            if item.get("role") == "tool" or item.get("tool_calls") or item.get("function_call"):
                return True
    return False


def _validate_messages(body, agent):
    """Проверяет форму сообщений и пределы; неизвестные поля не трогает."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise OpenAiError(400, "invalid_request_error",
                          "messages — непустой список сообщений")
    max_messages = AGENT_MAX_MESSAGES if agent else MAX_MESSAGES
    max_chars = AGENT_MAX_CHARS if agent else MAX_CHARS
    if len(messages) > max_messages:
        raise OpenAiError(400, "invalid_request_error",
                          f"Слишком много сообщений: не больше {max_messages}")
    for item in messages:
        if not isinstance(item, dict):
            raise OpenAiError(400, "invalid_request_error",
                              "Каждое сообщение — объект {role, content}")
        role = item.get("role")
        if not isinstance(role, str) or not role:
            raise OpenAiError(400, "invalid_request_error", "У сообщения нет роли")
        content = item.get("content")
        if content is not None and not isinstance(content, (str, list)):
            raise OpenAiError(400, "invalid_request_error",
                              "content — строка или массив частей")
        text = _content_text(content)
        if not agent and not text.strip():
            raise OpenAiError(400, "invalid_request_error", "Пустое сообщение")
        if len(text) > max_chars:
            raise OpenAiError(400, "invalid_request_error",
                              f"Сообщение длиннее {max_chars} символов")


def _apply_limits(body, settings, agent):
    """Дополняет тело модели и лимитами, сохраняя все остальные поля."""
    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        # DSH присылает model, но пустой/отсутствующий подменяем на настройку
        body["model"] = str(settings["ai_model"])
    key = "ai_agent_max_tokens" if agent else "ai_max_tokens"
    default = 8192 if agent else 1200
    limit = max(1, ai.as_int(settings.get(key), default))
    if body.get("max_tokens") is not None:
        n = ai.as_int(body.get("max_tokens"), -1)
        if n < 0:
            raise OpenAiError(400, "invalid_request_error",
                              "max_tokens должен быть целым неотрицательным числом")
        body["max_tokens"] = min(max(1, n), limit)
    # usage нужен для честного списания: DSH его не всегда просит
    if bool(body.get("stream")):
        options = body.get("stream_options")
        if not isinstance(options, dict):
            body["stream_options"] = {"include_usage": True}
        elif "include_usage" not in options:
            body["stream_options"] = {**options, "include_usage": True}


def _thinking_allowed(settings):
    """Разрешено ли глубокое мышление (админская настройка ``ai_agent_thinking``).

    Настройка живёт только на сервере и не приходит от клиента, поэтому
    подделанный флаг из ``/api/v1/ai/state`` или тела запроса её не меняет.
    """
    return str(settings.get("ai_agent_thinking", "0")) == "1"


def _apply_thinking(body, settings):
    """Принудительно выключает reasoning, если администратор запретил.

    При запрете поле перезаписывается на ``disabled`` для любого запроса —
    и агентского, и обычного: клиент не может включить мышление у себя.
    При разрешении поле клиента не трогаем; если он его не прислал, решает
    модель (поле не добавляем).
    """
    if not _thinking_allowed(settings):
        body["thinking"] = {"type": "disabled"}


def _validate_anthropic_messages(body, agent):
    """Проверяет messages в формате Anthropic; чужие поля не трогает.

    Контент Anthropic — строка или массив блоков (``text``, ``tool_use``,
    ``tool_result``, ``image`` и т. п.). Поэтому пустой текст не считается
    ошибкой: у агента сообщение может состоять только из tool_result.
    Лимит символов считаем по текстовым блокам, чтобы длинный инструментальный
    вывод не обходил ограничение.
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise AnthropicError(400, "invalid_request_error",
                             "messages — непустой список сообщений")
    max_messages = AGENT_MAX_MESSAGES if agent else MAX_MESSAGES
    max_chars = AGENT_MAX_CHARS if agent else MAX_CHARS
    if len(messages) > max_messages:
        raise AnthropicError(400, "invalid_request_error",
                             f"Слишком много сообщений: не больше {max_messages}")
    for item in messages:
        if not isinstance(item, dict):
            raise AnthropicError(400, "invalid_request_error",
                                 "Каждое сообщение — объект {role, content}")
        role = item.get("role")
        if not isinstance(role, str) or not role:
            raise AnthropicError(400, "invalid_request_error", "У сообщения нет роли")
        content = item.get("content")
        if isinstance(content, str):
            if not content.strip():
                raise AnthropicError(400, "invalid_request_error", "Пустое сообщение")
            text = content
        elif isinstance(content, list):
            if not content:
                raise AnthropicError(400, "invalid_request_error", "Пустое сообщение")
            text = _content_text(content)
        else:
            raise AnthropicError(400, "invalid_request_error",
                                 "content — строка или массив блоков")
        if len(text) > max_chars:
            raise AnthropicError(400, "invalid_request_error",
                                 f"Сообщение длиннее {max_chars} символов")


def _apply_anthropic_limits(body, settings, agent):
    """Дополняет тело модели и лимитом вывода, сохраняя все остальные поля.

    В Anthropic Messages API ``max_tokens`` обязателен, поэтому отсутствие —
    ошибка клиента, а не повод подставить значение. Агентский запрос
    (есть ``tools``) зажимается до ``ai_agent_max_tokens``, обычный — до
    ``ai_max_tokens``; ``stream_options`` Anthropic не знает, его не добавляем.
    """
    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        body["model"] = str(settings["ai_model"])
    value = body.get("max_tokens")
    if value is None:
        raise AnthropicError(400, "invalid_request_error",
                             "Поле max_tokens обязательно: Anthropic Messages API "
                             "требует явный лимит вывода.")
    if isinstance(value, bool) or not isinstance(value, int):
        raise AnthropicError(400, "invalid_request_error",
                             "max_tokens должен быть целым числом")
    if value < 1:
        raise AnthropicError(400, "invalid_request_error",
                             "max_tokens должен быть не меньше 1")
    key = "ai_agent_max_tokens" if agent else "ai_max_tokens"
    default = 8192 if agent else 1200
    limit = max(1, ai.as_int(settings.get(key), default))
    body["max_tokens"] = min(value, limit)


def _apply_anthropic_thinking(body, settings):
    """То же для ``/v1/messages``: при запрете админа thinking всегда disabled.

    DSH обычно присылает поле сам. При разрешённом мышлении существующее
    значение (включая ``enabled``) не перезаписываем; если поля нет, не
    добавляем его вовсе — пусть решает модель.
    """
    if not _thinking_allowed(settings):
        body["thinking"] = {"type": "disabled"}


def _safe_header(value, limit=200):
    """Значение заголовка для upstream: без переводов строк (инъекция)."""
    return str(value or "").replace("\r", "").replace("\n", "").strip()[:limit]


def _anthropic_request_headers(req):
    """Версия и beta-флаги Anthropic из запроса (или значения по умолчанию)."""
    return {
        "version": _safe_header(req.environ.get("HTTP_ANTHROPIC_VERSION")) or ANTHROPIC_VERSION,
        "beta": _safe_header(req.environ.get("HTTP_ANTHROPIC_BETA")),
    }


# ------------------------------------------------------------------ upstream
def _open_upstream(payload, key, stream, timeout=TIMEOUT):
    """Открывает запрос к DeepSeek; ошибки соединения обрабатывает вызывающий.

    ``timeout`` ограничивает ожидание заголовков ответа. Не-стриминговый путь
    оставляет прежний TIMEOUT, а стрим передаёт остаток OPEN_TIMEOUT, чтобы не
    держать клиента без ответа, если DeepSeek молчит.
    """
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(UPSTREAM_URL, data=raw, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "text/event-stream" if stream else "application/json")
    request.add_header("Authorization", "Bearer " + key)
    return open_request(request, timeout, ai.proxy_url())


def _open_anthropic_upstream(payload, key, stream, headers, timeout=TIMEOUT):
    """Открывает запрос к Anthropic-совместимому endpoint DeepSeek.

    Тело уходит как есть (прокси не переписывает поля). Аутентификация —
    ``x-api-key`` как у Anthropic, плюс ``Authorization: Bearer`` на случай,
    если шлюз ждёт bearer. ``anthropic-beta`` пересылаем, только если клиент
    его прислал.
    """
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(ANTHROPIC_URL, data=raw, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "text/event-stream" if stream else "application/json")
    request.add_header("anthropic-version", headers.get("version") or ANTHROPIC_VERSION)
    if headers.get("beta"):
        request.add_header("anthropic-beta", headers["beta"])
    request.add_header("x-api-key", key)
    request.add_header("Authorization", "Bearer " + key)
    return open_request(request, timeout, ai.proxy_url())


def _restore_read_timeout(resp):
    """Возвращает сокету upstream таймаут чтения после получения заголовков.

    ``urlopen(timeout=...)`` задаёт один таймаут и на ожидание заголовков, и на
    последующие чтения. Короткий OPEN_TIMEOUT нужен только на открытие, а
    чтение чанков должно идти с прежним TIMEOUT: иначе долгая пауза между
    токенами оборвала бы живой стрим. Атрибуты HTTPResponse приватные, поэтому
    все обращения защищены — подставные ответы в тестах их просто не имеют.
    """
    sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
    if sock is None:
        return
    try:
        sock.settimeout(TIMEOUT)
    except Exception:                   # noqa: BLE001 — это лишь оптимизация чтения
        pass


def _upstream_error(status=None, detail="", anthropic=False):
    """Ошибка upstream: наш статус 502, тело — в формате клиента."""
    if status:
        message = f"DeepSeek вернул ошибку {status}."
        if detail:
            message += f" {detail[:200]}"
        message += " Попробуйте позже."
    else:
        message = "DeepSeek недоступен. Попробуйте позже."
    if anthropic:
        # 429/503/529 — перегрузка; остальные 5xx — общий api_error.
        error_type = "overloaded_error" if status in (429, 503, 529) else "api_error"
        return AnthropicError(502, error_type, message)
    return OpenAiError(502, "upstream_error", message, type="upstream_error")


def _log_failed(con, user_id, model):
    """Неудачная попытка тоже попадает в журнал — она считается лимитом частоты."""
    try:
        ai.bill(con, user_id, model, 0, 0, ok=0, error="upstream_error")
        con.commit()
    except Exception:                   # noqa: BLE001 — журнал не должен ломать ответ
        pass


def _log_failed_db(db_path, user_id, model):
    """То же для стрима: соединение запроса уже закрыто, открываем своё.

    Стрим отдаёт заголовки сразу, поэтому ошибка открытия upstream приходит
    в генератор уже после того, как приложение закрыло соединение с базой.
    """
    try:
        con = db.connect(db_path)
        try:
            _log_failed(con, user_id, model)
        finally:
            con.close()
    except Exception:                   # noqa: BLE001 — журнал не должен рвать поток
        pass


def _reply_text(data):
    """Текст ответа модели — для оценки usage, если провайдер её не прислал."""
    try:
        message = data["choices"][0]["message"]
        text = _content_text(message.get("content"))
        if not text and message.get("tool_calls"):
            text = json.dumps(message["tool_calls"], ensure_ascii=False)
        return text
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""


def _usage_from_payload(data, body):
    """(in, out, estimated) из JSON-ответа; недостающее оцениваем по тексту."""
    usage = data.get("usage") if isinstance(data, dict) else None
    estimated = False
    if isinstance(usage, dict):
        tokens_in = usage.get("prompt_tokens")
        tokens_out = usage.get("completion_tokens")
    else:
        tokens_in = tokens_out = None
    if tokens_in is None:
        tokens_in = ai.estimate_messages_tokens(body.get("messages"))
        estimated = True
    if tokens_out is None:
        tokens_out = ai.estimate_tokens(_reply_text(data))
        estimated = True
    return max(0, ai.as_int(tokens_in)), max(0, ai.as_int(tokens_out)), estimated


# --------------------------------------------------- usage Anthropic Messages
def _anthropic_input_tokens(usage):
    """Вход по usage Anthropic: обычный + чтение/создание кеша.

    ``input_tokens`` в Anthropic — только некешированный вход; платный вход
    складывается из него и обоих cache-полей. Если ни одного поля нет,
    возвращаем None, чтобы вызывающий оценил вход по тексту.
    """
    if not isinstance(usage, dict):
        return None
    total = 0
    found = False
    for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
        value = usage.get(key)
        if value is None:
            continue
        found = True
        total += max(0, ai.as_int(value))
    return total if found else None


def _merge_anthropic_usage(usage, extra):
    """Сливает usage из message_start и message_delta в один словарь.

    ``output_tokens`` в message_delta — накопительный итог, поэтому
    перезаписываем значение; input-поля приходят только в message_start.
    """
    if not isinstance(extra, dict):
        return
    for key in ("input_tokens", "output_tokens",
                "cache_read_input_tokens", "cache_creation_input_tokens"):
        value = extra.get(key)
        if value is not None:
            usage[key] = value


def _anthropic_reply_text(data):
    """Текст ответа Anthropic — для оценки usage, если её не прислали."""
    content = data.get("content") if isinstance(data, dict) else None
    parts = []
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            for key in ("text", "thinking"):
                value = block.get(key)
                if isinstance(value, str):
                    parts.append(value)
    return "".join(parts)


def _estimate_anthropic_input(body):
    """Оценка входа по тексту (system + сообщения + tools), символы / 4.

    Блоки tool_use/tool_result/image разбираем как JSON: их содержимое тоже
    уходит в модель и должно попадать в списание, когда usage не пришёл.
    """
    chunks = []
    system = body.get("system")
    if isinstance(system, str):
        chunks.append(system)
    elif isinstance(system, list):
        for part in system:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                chunks.append(part["text"])
    messages = body.get("messages")
    if isinstance(messages, list):
        for item in messages:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if isinstance(content, str):
                chunks.append(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, str):
                        chunks.append(block)
                    elif isinstance(block, dict):
                        text = block.get("text") or block.get("thinking")
                        if isinstance(text, str):
                            chunks.append(text)
                        elif block.get("type") in ("tool_use", "tool_result", "image"):
                            chunks.append(json.dumps(block, ensure_ascii=False))
    tools = body.get("tools")
    if tools:
        chunks.append(json.dumps(tools, ensure_ascii=False))
    return ai.estimate_tokens("".join(chunks))


def _anthropic_usage_from_payload(data, body):
    """(in, out, estimated) из JSON-ответа Anthropic; недостающее — оценка."""
    usage = data.get("usage") if isinstance(data, dict) else None
    estimated = False
    tokens_in = _anthropic_input_tokens(usage)
    tokens_out = usage.get("output_tokens") if isinstance(usage, dict) else None
    if tokens_in is None:
        tokens_in = _estimate_anthropic_input(body)
        estimated = True
    if tokens_out is None:
        tokens_out = ai.estimate_tokens(_anthropic_reply_text(data))
        estimated = True
    return max(0, ai.as_int(tokens_in)), max(0, ai.as_int(tokens_out)), estimated


# ---------------------------------------------------------------- SSE-стрим
def _iter_lines(resp):
    """Построчное чтение upstream: HTTPResponse умеет readline(), тесты — тоже."""
    readline = getattr(resp, "readline", None)
    if callable(readline):
        while True:
            line = readline()
            if not line:
                return
            yield line
    elif hasattr(resp, "__iter__"):     # запасной путь: итерируемые обёртки
        for line in resp:
            yield line
    else:                               # последний шанс — прочитать всё целиком
        for line in bytes(resp.read()).splitlines(keepends=True):
            yield line


class _StreamEnd:
    """Сентинел конца очереди: причина обрыва и тип исключения для лога."""

    __slots__ = ("error", "exc")

    def __init__(self, error="", exc=""):
        self.error = error
        self.exc = exc


def _read_stream(resp, q, user_id=0):
    """Читает upstream в отдельном потоке и складывает строки в очередь.

    Пока DeepSeek «думает», ``readline`` блокируется — основной генератор в
    это время свободен и может слать keepalive. Поток обязан положить
    сентинел в ``finally`` при любом исходе: иначе генератор будет ждать
    вечно и слать пинги уже после закрытия upstream.
    """
    error, exc = "", ""
    started = time.monotonic()
    first = True
    try:
        for line in _iter_lines(resp):
            if first and line.strip():
                first = False
                _log_stream(f"upstream first byte user={user_id} "
                            f"after={time.monotonic() - started:.2f}s")
            q.put(line)
    except Exception as e:              # noqa: BLE001 — сеть/чтение после старта
        error, exc = "upstream_error", type(e).__name__
    finally:
        try:
            resp.close()
        except Exception:               # noqa: BLE001 — закрытие не должно ронять поток
            pass
        q.put(_StreamEnd(error, exc))


class _OpenState:
    """Флаг «генератор уже закрылся» для потока фонового открытия upstream.

    Генератор может уйти раньше, чем поток открытия получит ответ (обрыв
    клиента или таймаут открытия). Тогда поток обязан сам закрыть запоздавший
    ответ, иначе соединение с DeepSeek останется висеть.
    """

    __slots__ = ("_lock", "_abandoned")

    def __init__(self):
        self._lock = threading.Lock()
        self._abandoned = False

    def abandon(self):
        with self._lock:
            self._abandoned = True

    def is_abandoned(self):
        with self._lock:
            return self._abandoned


def _close_quietly(resp):
    """Закрывает ответ upstream, не давая ошибке закрытия всплыть наружу."""
    try:
        resp.close()
    except Exception:                   # noqa: BLE001
        pass


def _sse_error(message):
    """SSE-событие ошибки в формате OpenAI, который понимает DSH."""
    payload = {"error": {"message": message, "type": "upstream_error",
                         "code": "upstream_error"}}
    return (b"data: " + json.dumps(payload, ensure_ascii=False).encode("utf-8")
            + b"\n\n")


def _anthropic_sse_error(message):
    """SSE-событие ошибки в формате Anthropic (``event: error`` + JSON).

    DSH сверяет строку ``event:`` с полем ``type`` в data, поэтому оба должны
    совпадать; после события поток закрывается без ``[DONE]``.
    """
    payload = {"type": "error", "error": {"type": "api_error", "message": message}}
    return (b"event: error\ndata: "
            + json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n\n")


def _open_stream_with(open_fn, q, state, user_id):
    """Открывает upstream в фоне и кладёт результат в очередь генератора.

    ``open_fn(timeout)`` — протокол-специфичный вызов (OpenAI или Anthropic).
    Генератор не должен ждать DeepSeek: пока этот поток соединяется, клиент
    уже получил 200, заголовки SSE и пинги. В очередь попадает ровно один
    управляющий элемент: ``("resp", response)`` при успехе либо
    ``("error", status, detail)`` при ошибке (HTTP, сеть, таймаут).

    Повтор один, как в не-стриминговом пути, но общий дедлайн — OPEN_TIMEOUT:
    остаток времени передаётся в ``urlopen`` каждой попытки, поэтому двух
    попыток по 60 секунд не будет.
    """
    status = None
    detail = ""
    started = time.monotonic()
    try:
        deadline = time.monotonic() + OPEN_TIMEOUT
        for attempt in (1, 2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                resp = open_fn(max(0.5, remaining))
            except urllib.error.HTTPError as e:
                status = e.code
                detail = (ai.error_text(e) or "").strip().replace("\n", " ")
                _log_stream(f"upstream http error user={user_id} "
                            f"status={e.code} attempt={attempt} "
                            f"after={time.monotonic() - started:.1f}s "
                            f"body={detail[:200]!r}")
                if e.code < 500 or attempt == 2:
                    break
                continue
            except (urllib.error.URLError, http.client.HTTPException,
                    socket.timeout, TimeoutError, OSError) as e:
                status = None
                detail = type(e).__name__
                _log_stream(f"upstream network error user={user_id} "
                            f"attempt={attempt} "
                            f"after={time.monotonic() - started:.1f}s "
                            f"error={detail}")
                if attempt == 2:
                    break
                continue
            if state.is_abandoned():
                _close_quietly(resp)
                return
            _restore_read_timeout(resp)
            _log_stream(f"upstream opened user={user_id} "
                        f"in={time.monotonic() - started:.2f}s")
            q.put(("resp", resp))
            return
    except Exception as e:              # noqa: BLE001 — поток не должен умереть молча
        status = None
        detail = type(e).__name__
        _log_stream(f"upstream network error user={user_id} "
                    f"attempt=? error={detail}")
    if not state.is_abandoned():
        q.put(("error", status, detail))


def _open_upstream_stream(payload, key, q, state, user_id):
    """Фоновое открытие OpenAI-совместимого upstream."""
    _open_stream_with(
        lambda timeout: _open_upstream(payload, key, True, timeout=timeout),
        q, state, user_id)


def _open_anthropic_stream(payload, key, headers, q, state, user_id):
    """Фоновое открытие Anthropic-совместимого upstream."""
    _open_stream_with(
        lambda timeout: _open_anthropic_upstream(payload, key, True, headers,
                                                 timeout=timeout),
        q, state, user_id)


def _log_stream(message):
    """Одна строка диагностики: stderr (Error log) и файл рядом с базой.

    На PythonAnywhere stderr виден только в Error log, а он иногда не
    обновляется; файл ``proxy.log`` можно открыть на вкладке Files и
    прислать как есть.
    """
    text = "[ai-proxy] " + message
    try:
        print(text, file=sys.stderr, flush=True)
    except Exception:                   # noqa: BLE001 — лог не должен ронять запрос
        pass
    path = _LOG_PATH
    if not path:
        return
    try:
        if os.path.exists(path) and os.path.getsize(path) > 2_000_000:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as handle:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            handle.write(f"{stamp} {text}\n")
    except Exception:                   # noqa: BLE001
        pass


def _set_log_path(db_path):
    """Запоминаем файл журнала рядом с базой (PE_DATA_DIR/proxy.log)."""
    global _LOG_PATH
    try:
        _LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(db_path)), "proxy.log")
    except Exception:                   # noqa: BLE001
        _LOG_PATH = None


def note_request(app, req):
    """Отметить в журнале любой запрос к /v1 — включая неизвестные пути."""
    _set_log_path(app.db_path)
    _log_stream(f"hit {req.method} {req.path}")


def _log_value(value, limit=60):
    """Клиентское значение в лог: без переводов строк, иначе лог подделать."""
    return str(value).replace("\r", " ").replace("\n", " ")[:limit]


def _sse_json(payload):
    """JSON из строки SSE (после ``data:``); None для [DONE] и мусора."""
    payload = payload.strip()
    if not payload or payload == b"[DONE]":
        return None
    try:
        return json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


def _collect_delta(data, parts):
    """Собирает текст дельты — только для оценки usage, клиенту уходит как есть."""
    choices = data.get("choices")
    if not isinstance(choices, list):
        return
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            continue
        for key in ("content", "reasoning_content"):
            value = delta.get(key)
            if isinstance(value, str):
                parts.append(value)


def _finalize_stream(db_path, user_id, model, body, usage, parts, error):
    """Списание и журнал после стрима — на отдельном соединении SQLite.

    Соединение запроса к этому моменту уже закрыто (приложение закрывает его
    сразу после ``dispatch``), поэтому открываем своё и закрываем в finally.
    Возвращает ``(tokens_in, tokens_out, charged, estimated)`` — эти числа
    нужны диагностической строке лога.
    """
    estimated = False
    if isinstance(usage, dict):
        tokens_in = usage.get("prompt_tokens")
        tokens_out = usage.get("completion_tokens")
        if tokens_in is None:
            tokens_in = ai.estimate_messages_tokens(body.get("messages"))
            estimated = True
        if tokens_out is None:
            tokens_out = ai.estimate_tokens("".join(parts))
            estimated = True
    elif error:
        # поток оборвался до usage — списывать нечего, но попытку журналируем
        tokens_in = tokens_out = 0
    else:
        tokens_in = ai.estimate_messages_tokens(body.get("messages"))
        tokens_out = ai.estimate_tokens("".join(parts))
        estimated = True
    tokens_in, tokens_out = max(0, ai.as_int(tokens_in)), max(0, ai.as_int(tokens_out))
    note = "usage_estimated" if estimated else ""
    if error:
        note = (note + ";" if note else "") + error
    charged = 0
    con = db.connect(db_path)
    try:
        charged = ai.bill(con, user_id, model, tokens_in, tokens_out,
                          ok=0 if error else 1, error=note)
        con.commit()
    except Exception:                   # noqa: BLE001 — учёт не должен рвать поток
        try:
            con.rollback()
        except Exception:               # noqa: BLE001
            pass
    finally:
        con.close()
    return tokens_in, tokens_out, charged, estimated


def _finalize_anthropic_stream(db_path, user_id, model, body, usage, parts, error):
    """Списание и журнал после Anthropic-стрима (своё соединение SQLite).

    ``usage`` — слитые поля message_start + message_delta. Вход включает
    cache-поля; если usage не пришёл вовсе, оцениваем по тексту. Возвращает
    ``(in, out, charged, estimated)`` для строки лога.
    """
    estimated = False
    if isinstance(usage, dict) and usage:
        tokens_in = _anthropic_input_tokens(usage)
        tokens_out = usage.get("output_tokens")
        if tokens_in is None:
            tokens_in = _estimate_anthropic_input(body)
            estimated = True
        if tokens_out is None:
            tokens_out = ai.estimate_tokens("".join(parts))
            estimated = True
    elif error:
        # поток оборвался до usage — списывать нечего, но попытку журналируем
        tokens_in = tokens_out = 0
    else:
        tokens_in = _estimate_anthropic_input(body)
        tokens_out = ai.estimate_tokens("".join(parts))
        estimated = True
    tokens_in, tokens_out = max(0, ai.as_int(tokens_in)), max(0, ai.as_int(tokens_out))
    note = "usage_estimated" if estimated else ""
    if error:
        note = (note + ";" if note else "") + error
    charged = 0
    con = db.connect(db_path)
    try:
        charged = ai.bill(con, user_id, model, tokens_in, tokens_out,
                          ok=0 if error else 1, error=note)
        con.commit()
    except Exception:                   # noqa: BLE001 — учёт не должен рвать поток
        try:
            con.rollback()
        except Exception:               # noqa: BLE001
            pass
    finally:
        con.close()
    return tokens_in, tokens_out, charged, estimated


def _stream(q, state, body, model, user_id, db_path):
    """Генератор тела SSE: сразу заголовки и пинги, затем данные upstream.

    Открытие upstream идёт в отдельном потоке (``_open_upstream_stream``),
    поэтому генератор не ждёт DeepSeek: пока соединение устанавливается,
    каждые ``PING_INTERVAL`` секунд клиент получает ``: ping``. Если открыть
    не удалось (HTTP-ошибка, сеть, таймаут ``OPEN_TIMEOUT``), в поток уходит
    SSE-событие ошибки и ``[DONE]``, а неудачная попытка пишется в ``ai_usage``
    через ``_log_failed``: HTTP-статус к этому моменту уже 200, и это нормально
    для стрима.

    После открытия строки upstream читает ``_read_stream`` и складывает в ту же
    очередь. ``usage`` — последний чанк, где он есть (при include_usage
    провайдер шлёт его в финальном чанке с пустым choices). При обрыве клиента
    WSGI-сервер вызывает close() → GeneratorExit → upstream закрывается в
    finally, а уже полученный usage всё равно списывается.
    """
    usage = None
    parts = []
    error = ""
    exc_type = ""
    done = False
    open_failed = False
    resp = None
    started = time.monotonic()
    open_deadline = started + OPEN_TIMEOUT
    _log_stream(f"stream start user={user_id} model={_log_value(model)}")
    try:
        while True:
            try:
                item = q.get(timeout=PING_INTERVAL)
            except queue.Empty:
                if resp is None and time.monotonic() >= open_deadline:
                    # DeepSeek не отдал заголовки за OPEN_TIMEOUT: не молчим,
                    # а сообщаем клиенту ошибку прямо в потоке.
                    state.abandon()
                    open_failed = True
                    error = "upstream_error"
                    exc_type = "open_timeout"
                    _log_stream(f"upstream open timeout user={user_id} "
                                f"after {OPEN_TIMEOUT:g}s")
                    _log_failed_db(db_path, user_id, model)
                    yield _sse_error(_upstream_error().message)
                    yield b"data: [DONE]\n\n"
                    done = True
                    break
                # upstream ещё открывается или молчит — держим соединение живым
                yield PING
                continue
            if isinstance(item, tuple) and item:
                if item[0] == "resp":
                    # upstream открыт — дальше строки читает отдельный поток
                    resp = item[1]
                    threading.Thread(target=_read_stream, args=(resp, q, user_id),
                                     name="ai-proxy-reader", daemon=True).start()
                    continue
                # ("error", status, detail) — открыть upstream не удалось
                open_failed = True
                error = "upstream_error"
                exc_type = "upstream_error"
                status, detail = item[1], item[2]
                _log_failed_db(db_path, user_id, model)
                yield _sse_error(_upstream_error(status, detail).message)
                yield b"data: [DONE]\n\n"
                done = True
                break
            if isinstance(item, _StreamEnd):
                error = error or item.error
                exc_type = exc_type or item.exc
                break
            stripped = item.strip()
            if stripped.startswith(b"data:"):
                data = _sse_json(stripped[5:])
                if isinstance(data, dict):
                    if isinstance(data.get("usage"), dict) and data["usage"]:
                        usage = data["usage"]
                    if "error" in data:
                        error = error or "upstream_error"
                        exc_type = exc_type or "upstream_error"
                    _collect_delta(data, parts)
            yield item
            if stripped == b"data: [DONE]":
                done = True
                # Не рвём сразу: пустая строка после [DONE] закрывает SSE-событие,
                # без неё часть клиентов не увидит конец потока.
                continue
            if done and not stripped:
                break
            if error:
                break
        # upstream закрылся без терминатора — добавляем сами: иначе клиент
        # будет ждать [DONE] до собственного таймаута.
        if not done and not error:
            yield b"data: [DONE]\n\n"
    except GeneratorExit:
        # клиент оборвал соединение — upstream закроем ниже
        error = error or "client_disconnected"
        raise
    except Exception as e:              # noqa: BLE001 — сеть после начала стрима
        error = error or "upstream_error"
        exc_type = exc_type or type(e).__name__
    finally:
        if resp is None:
            # поток открытия мог ещё не закончиться — пусть закроет ответ сам,
            # а запоздавший ответ, уже лежащий в очереди, закроем здесь
            state.abandon()
            while True:
                try:
                    late = q.get_nowait()
                except queue.Empty:
                    break
                if isinstance(late, tuple) and late and late[0] == "resp":
                    _close_quietly(late[1])
        else:
            _close_quietly(resp)
        if open_failed:
            # неудачную попытку уже записал _log_failed — повторно не списываем
            tokens_in = tokens_out = charged = 0
            estimated = False
        else:
            tokens_in, tokens_out, charged, estimated = _finalize_stream(
                db_path, user_id, model, body, usage, parts, error)
        if error == "client_disconnected":
            status = "client_disconnected"
        elif error:
            status = "error"
        elif estimated:
            status = "estimated"
        else:
            status = "ok"
        line = (f"stream done user={user_id} in={tokens_in} out={tokens_out} "
                f"charged={charged} status={status} "
                f"dur={time.monotonic() - started:.1f}")
        if exc_type:
            line += f" error={exc_type}"
        _log_stream(line)


def _anthropic_stream(q, state, body, model, user_id, db_path):
    """Генератор SSE Anthropic: события upstream как есть + keepalive.

    Открытие upstream идёт в фоне (``_open_anthropic_stream``), поэтому 200 и
    заголовки отдаются сразу; пока DeepSeek молчит, каждые ``PING_INTERVAL``
    секунд уходит ``: ping``. Строки upstream (``event:``/``data:``/пустая)
    пересылаются байт в байт: DSH сам разбирает SSE и сверяет ``event`` с
    ``type`` внутри data. ``[DONE]`` в Anthropic не используется и не
    добавляется.

    Usage собираем из ``message_start`` (вход) и ``message_delta`` (выход,
    накопительно). При ошибке открытия/чтения клиент получает
    ``event: error`` с телом Anthropic и поток закрывается.
    """
    usage = {}
    parts = []
    error = ""
    exc_type = ""
    done = False
    open_failed = False
    resp = None
    started = time.monotonic()
    open_deadline = started + OPEN_TIMEOUT
    _log_stream(f"messages stream start user={user_id} model={_log_value(model)}")
    try:
        while True:
            try:
                item = q.get(timeout=PING_INTERVAL)
            except queue.Empty:
                if resp is None and time.monotonic() >= open_deadline:
                    # DeepSeek не отдал заголовки за OPEN_TIMEOUT: сообщаем
                    # ошибку прямо в потоке, статус к этому моменту уже 200.
                    state.abandon()
                    open_failed = True
                    error = "upstream_error"
                    exc_type = "open_timeout"
                    _log_stream(f"upstream open timeout user={user_id} "
                                f"after {OPEN_TIMEOUT:g}s")
                    _log_failed_db(db_path, user_id, model)
                    yield _anthropic_sse_error(_upstream_error(anthropic=True).message)
                    break
                yield PING
                continue
            if isinstance(item, tuple) and item:
                if item[0] == "resp":
                    resp = item[1]
                    threading.Thread(target=_read_stream, args=(resp, q, user_id),
                                     name="ai-proxy-reader", daemon=True).start()
                    continue
                # ("error", status, detail) — открыть upstream не удалось
                open_failed = True
                error = "upstream_error"
                exc_type = "upstream_error"
                status, detail = item[1], item[2]
                _log_failed_db(db_path, user_id, model)
                yield _anthropic_sse_error(
                    _upstream_error(status, detail, anthropic=True).message)
                break
            if isinstance(item, _StreamEnd):
                error = error or item.error
                exc_type = exc_type or item.exc
                break
            stripped = item.strip()
            if stripped.startswith(b"data:"):
                data = _sse_json(stripped[5:])
                if isinstance(data, dict):
                    kind = data.get("type")
                    if kind == "message_start":
                        message = data.get("message")
                        if isinstance(message, dict):
                            _merge_anthropic_usage(usage, message.get("usage"))
                    elif kind == "message_delta":
                        _merge_anthropic_usage(usage, data.get("usage"))
                    elif kind == "content_block_delta":
                        delta = data.get("delta")
                        if isinstance(delta, dict):
                            for key in ("text", "thinking"):
                                value = delta.get(key)
                                if isinstance(value, str):
                                    parts.append(value)
                    elif kind == "error":
                        # Встроенная ошибка DeepSeek: уже отдаём её как есть,
                        # свою вторую не добавляем.
                        error = error or "upstream_error"
                        exc_type = exc_type or "upstream_error"
                    elif kind == "message_stop":
                        done = True
            yield item
            # После терминального события обязательно отдаём пустую строку,
            # закрывающую SSE-кадр, и только потом завершаем поток.
            if (done or error) and not stripped:
                break
    except GeneratorExit:
        error = error or "client_disconnected"
        raise
    except Exception as e:              # noqa: BLE001 — сеть после начала стрима
        error = error or "upstream_error"
        exc_type = exc_type or type(e).__name__
    finally:
        if resp is None:
            state.abandon()
            while True:
                try:
                    late = q.get_nowait()
                except queue.Empty:
                    break
                if isinstance(late, tuple) and late and late[0] == "resp":
                    _close_quietly(late[1])
        else:
            _close_quietly(resp)
        if open_failed:
            tokens_in = tokens_out = charged = 0
            estimated = False
        else:
            tokens_in, tokens_out, charged, estimated = _finalize_anthropic_stream(
                db_path, user_id, model, body, usage, parts, error)
        if error == "client_disconnected":
            status = "client_disconnected"
        elif error:
            status = "error"
        elif estimated:
            status = "estimated"
        else:
            status = "ok"
        line = (f"stream done user={user_id} in={tokens_in} out={tokens_out} "
                f"charged={charged} status={status} "
                f"dur={time.monotonic() - started:.1f}")
        if exc_type:
            line += f" error={exc_type}"
        _log_stream(line)


# ------------------------------------------------------------------ роуты
def chat_completions(app, req, con):
    """POST /v1/chat/completions — прокси к DeepSeek с учётом токенов."""
    user = _authorize(app, req, con)
    _set_log_path(app.db_path)
    settings = ai.settings(con)
    key = _check_enabled(settings)
    body = _read_body(req)
    agent = _is_agent_request(body)
    _validate_messages(body, agent)
    _apply_limits(body, settings, agent)
    _apply_thinking(body, settings)
    stream = bool(body.get("stream"))

    if ai.rate_limited(con, user["id"], limit=RATE_LIMIT, window=RATE_WINDOW):
        raise OpenAiError(429, "rate_limited",
                          "Слишком много запросов. Подождите минуту.",
                          type="rate_limit_error", retry_after=RATE_WINDOW)
    min_charge = ai.as_int(settings["ai_min_charge"], 500)
    balance = ai.wallet_get(con, user["id"])
    if balance < min_charge:
        raise OpenAiError(402, "no_balance",
                          "Закончились токены. Пополните баланс, чтобы продолжить.",
                          type="insufficient_quota",
                          balance=balance, min_charge=min_charge)

    model = str(body.get("model") or settings["ai_model"])
    raw_bytes = len(json.dumps(body, ensure_ascii=False).encode("utf-8"))
    tools = len(body.get("tools") or [])
    _log_stream(f"request user={user['id']} model={model} "
                f"stream={int(bool(body.get('stream')))} agent={int(agent)} "
                f"bytes={raw_bytes} tools={tools}")

    if stream:
        # Стрим не ждёт DeepSeek: upstream открывается в фоновом потоке, а
        # клиент сразу получает 200, заголовки SSE и следующие за ними пинги.
        # Ошибки открытия приходят событием уже в потоке (см. _stream).
        q = queue.Queue()
        state = _OpenState()
        threading.Thread(target=_open_upstream_stream,
                         args=(body, key, q, state, user["id"]),
                         name="ai-proxy-opener", daemon=True).start()
        return 200, StreamResponse(
            _stream(q, state, body, model, user["id"], app.db_path)), {}

    resp = None
    last_status = None
    last_detail = ""
    # Один быстрый повтор на транзиентные 5xx/сетевые ошибки DeepSeek.
    for attempt in (1, 2):
        try:
            resp = _open_upstream(body, key, stream)
            break
        except urllib.error.HTTPError as e:
            last_status = e.code
            last_detail = (ai.error_text(e) or "").strip().replace("\n", " ")
            _log_stream(f"upstream http error user={user['id']} "
                        f"status={e.code} attempt={attempt} body={last_detail[:200]!r}")
            if e.code < 500 or attempt == 2:
                _log_failed(con, user["id"], model)
                raise _upstream_error(e.code, last_detail)
        except (urllib.error.URLError, http.client.HTTPException,
                socket.timeout, TimeoutError, OSError) as e:
            last_detail = type(e).__name__
            _log_stream(f"upstream network error user={user['id']} "
                        f"attempt={attempt} error={last_detail}")
            if attempt == 2:
                _log_failed(con, user["id"], model)
                raise _upstream_error()

    # ---- не-стриминг: ответ как есть, учёт до возврата клиенту ----
    try:
        raw = resp.read()
    except (urllib.error.URLError, http.client.HTTPException,
            socket.timeout, TimeoutError, OSError):
        _log_failed(con, user["id"], model)
        raise _upstream_error()
    finally:
        try:
            resp.close()
        except Exception:               # noqa: BLE001
            pass
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        _log_failed(con, user["id"], model)
        raise OpenAiError(502, "upstream_error",
                          "DeepSeek вернул неожиданный ответ. Попробуйте позже.",
                          type="upstream_error")
    tokens_in, tokens_out, estimated = _usage_from_payload(data, body)
    ai.bill(con, user["id"], model, tokens_in, tokens_out,
            ok=1, error="usage_estimated" if estimated else "")
    con.commit()
    return 200, raw, {"Content-Type": "application/json"}


def messages(app, req, con):
    """POST /v1/messages — Anthropic Messages API для DSH.

    DSH формирует URL как ``{base}/v1/messages`` и шлёт токен в ``x-api-key``.
    Тело пересылается в Anthropic-совместимый endpoint DeepSeek без пересборки
    (только ``model``/``max_tokens``/``thinking`` по настройкам). Не-стрим
    возвращает JSON как есть; стрим — SSE-события как есть с keepalive.

    Query не разбираем: ``?beta=true`` DSH (и другие клиенты) могут добавлять,
    но на маршрут и тело он не влияет.
    """
    user = _authorize(app, req, con, anthropic=True)
    _set_log_path(app.db_path)
    settings = ai.settings(con)
    key = _check_enabled(settings, anthropic=True)
    body, raw_bytes = _read_anthropic_body(req)
    agent = _is_agent_request(body)
    _validate_anthropic_messages(body, agent)
    _apply_anthropic_limits(body, settings, agent)
    _apply_anthropic_thinking(body, settings)
    stream = bool(body.get("stream"))

    if ai.rate_limited(con, user["id"], limit=RATE_LIMIT, window=RATE_WINDOW):
        raise AnthropicError(429, "rate_limit_error",
                             "Слишком много запросов. Подождите минуту.",
                             retry_after=RATE_WINDOW)
    min_charge = ai.as_int(settings["ai_min_charge"], 500)
    balance = ai.wallet_get(con, user["id"])
    if balance < min_charge:
        raise AnthropicError(402, "invalid_request_error",
                             "Закончились токены. Пополните баланс, чтобы продолжить.",
                             balance=balance, min_charge=min_charge)

    model = str(body.get("model") or settings["ai_model"])
    tools = len(body.get("tools") or [])
    _log_stream(f"messages request user={user['id']} model={_log_value(model)} "
                f"stream={int(stream)} bytes={raw_bytes} tools={tools}")
    headers = _anthropic_request_headers(req)

    if stream:
        # Как и у chat/completions: ответ не ждёт DeepSeek, upstream открывается
        # в фоне, а клиент сразу получает 200, заголовки SSE и пинги.
        q = queue.Queue()
        state = _OpenState()
        threading.Thread(target=_open_anthropic_stream,
                         args=(body, key, headers, q, state, user["id"]),
                         name="ai-proxy-opener", daemon=True).start()
        return 200, StreamResponse(
            _anthropic_stream(q, state, body, model, user["id"], app.db_path)), {}

    resp = None
    last_detail = ""
    # Один быстрый повтор на транзиентные 5xx/сетевые ошибки DeepSeek.
    for attempt in (1, 2):
        try:
            resp = _open_anthropic_upstream(body, key, False, headers)
            break
        except urllib.error.HTTPError as e:
            last_detail = (ai.error_text(e) or "").strip().replace("\n", " ")
            _log_stream(f"upstream http error user={user['id']} "
                        f"status={e.code} attempt={attempt} body={last_detail[:200]!r}")
            if e.code < 500 or attempt == 2:
                _log_failed(con, user["id"], model)
                raise _upstream_error(e.code, last_detail, anthropic=True)
        except (urllib.error.URLError, http.client.HTTPException,
                socket.timeout, TimeoutError, OSError) as e:
            last_detail = type(e).__name__
            _log_stream(f"upstream network error user={user['id']} "
                        f"attempt={attempt} error={last_detail}")
            if attempt == 2:
                _log_failed(con, user["id"], model)
                raise _upstream_error(anthropic=True)

    # ---- не-стриминг: JSON DeepSeek отдаём клиенту как есть ----
    try:
        raw = resp.read()
    except (urllib.error.URLError, http.client.HTTPException,
            socket.timeout, TimeoutError, OSError):
        _log_failed(con, user["id"], model)
        raise _upstream_error(anthropic=True)
    finally:
        try:
            resp.close()
        except Exception:               # noqa: BLE001
            pass
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        _log_failed(con, user["id"], model)
        raise AnthropicError(502, "api_error",
                             "DeepSeek вернул неожиданный ответ. Попробуйте позже.")
    tokens_in, tokens_out, estimated = _anthropic_usage_from_payload(data, body)
    charged = ai.bill(con, user["id"], model, tokens_in, tokens_out,
                      ok=1, error="usage_estimated" if estimated else "")
    con.commit()
    _log_stream(f"messages done user={user['id']} in={tokens_in} out={tokens_out} "
                f"charged={charged} status={'estimated' if estimated else 'ok'}")
    return 200, raw, {"Content-Type": "application/json"}


def models(app, req, con):
    """GET /v1/models — DSH иногда спрашивает список моделей перед стартом."""
    _authorize(app, req, con)
    model = ai.settings(con)["ai_model"]
    return 200, {"object": "list",
                 "data": [{"id": model, "object": "model"}]}, {}
