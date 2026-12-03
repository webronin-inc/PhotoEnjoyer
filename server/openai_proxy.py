"""OpenAI-совместимый прокси к DeepSeek для агентского движка DSH.

DSH (DeepSeek Harness) — внешний движок (MIT), который запускается у
пользователя и общается с моделью по OpenAI-протоколу:
``POST {base}/chat/completions``, SSE-стриминг, ``tools``/``tool_calls``.
Настоящий ключ DeepSeek остаётся на сервере: DSH получает токен сессии
PhotoEnjoyer (``Authorization: Bearer ...``), а этот модуль проверяет токен,
настройки, лимиты и баланс пользователя и пересылает запрос в DeepSeek.

Модуль не знает про WSGI: приложение (``server/app.py``) передаёт объект
``App``, запрос и соединение SQLite. Ошибки поднимаются как ``OpenAiError`` —
приложение превращает их в тело ошибки в формате OpenAI (DSH его понимает).

Учёт: списание ``input + 4 × output`` и строка в ``ai_usage`` — после ответа.
При стриме ``usage`` берётся из последнего чанка, где он есть; если провайдер
его не прислал — оценка по длине текста (символы / 4) с пометкой
``usage_estimated`` в журнале.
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
# Файл журнала диагностики: выставляется в chat_completions (рядом с базой).
_LOG_PATH = None
# Агентский шаг бывает долгим (рассуждения + инструменты) — таймаут с запасом.
TIMEOUT = 300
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
def _authorize(app, req, con):
    """Тот же auth(), что у остальных защищённых роутов, но ошибки — OpenAI.

    Лицензию не требуем жёстко (как и /api/v1/ai/chat): доступ решает
    включённый ассистент и баланс. Заблокированный пользователь и отвязанное
    устройство по-прежнему получают отказ из общего auth().
    """
    from .app import HttpError         # локальный импорт: app импортирует этот модуль

    try:
        return app.auth(req, con, license_required=False)
    except HttpError as e:
        if e.status == 401:
            # DSH различает «ключ неверный» по коду invalid_api_key
            raise OpenAiError(401, "invalid_api_key",
                              "Недействительный токен сессии. Войдите в приложение заново.")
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


def _check_enabled(settings):
    """Включён ли ассистент и задан ли ключ DeepSeek; возвращает ключ."""
    if settings["ai_enabled"] != "1":
        raise OpenAiError(503, "ai_disabled",
                          "AI-ассистент отключён администратором.",
                          type="service_unavailable")
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise OpenAiError(503, "ai_disabled",
                          "На сервере не настроен ключ DeepSeek API — функция недоступна. "
                          "Обратитесь к администратору.",
                          type="service_unavailable")
    return key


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


def _apply_thinking(body, settings, agent):
    """Агенту по умолчанию выключаем reasoning — иначе первый токен идёт вечность.

    DSH включает ``thinking`` по умолчанию, и DeepSeek может «думать» десятки
    секунд, пока прокси и клиент считают соединение простаивающим. Значение
    ``ai_agent_thinking=1`` возвращает поведение клиента: поле не трогаем.
    """
    if agent and str(settings.get("ai_agent_thinking", "0")) != "1":
        body["thinking"] = {"type": "disabled"}


# ------------------------------------------------------------------ upstream
def _open_upstream(payload, key, stream):
    """Открывает запрос к DeepSeek; ошибки соединения обрабатывает вызывающий."""
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(UPSTREAM_URL, data=raw, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "text/event-stream" if stream else "application/json")
    request.add_header("Authorization", "Bearer " + key)
    return open_request(request, TIMEOUT, ai.proxy_url())


def _upstream_error(status=None, detail=""):
    if status:
        message = f"DeepSeek вернул ошибку {status}."
        if detail:
            message += f" {detail[:200]}"
        message += " Попробуйте позже."
    else:
        message = "DeepSeek недоступен. Попробуйте позже."
    return OpenAiError(502, "upstream_error", message, type="upstream_error")


def _log_failed(con, user_id, model):
    """Неудачная попытка тоже попадает в журнал — она считается лимитом частоты."""
    try:
        ai.bill(con, user_id, model, 0, 0, ok=0, error="upstream_error")
        con.commit()
    except Exception:                   # noqa: BLE001 — журнал не должен ломать ответ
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


def _read_stream(resp, q):
    """Читает upstream в отдельном потоке и складывает строки в очередь.

    Пока DeepSeek «думает», ``readline`` блокируется — основной генератор в
    это время свободен и может слать keepalive. Поток обязан положить
    сентинел в ``finally`` при любом исходе: иначе генератор будет ждать
    вечно и слать пинги уже после закрытия upstream.
    """
    error, exc = "", ""
    try:
        for line in _iter_lines(resp):
            q.put(line)
    except Exception as e:              # noqa: BLE001 — сеть/чтение после старта
        error, exc = "upstream_error", type(e).__name__
    finally:
        try:
            resp.close()
        except Exception:               # noqa: BLE001 — закрытие не должно ронять поток
            pass
        q.put(_StreamEnd(error, exc))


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


def _stream(resp, body, model, user_id, db_path):
    """Генератор тела SSE: отдаёт строки по мере прихода и ведёт учёт.

    Строки upstream читает отдельный поток и складывает в очередь, а генератор
    ждёт их не дольше ``PING_INTERVAL``: на тишине уходит keepalive
    ``: ping``. ``usage`` — последний чанк, где он есть (при include_usage
    провайдер шлёт его в финальном чанке с пустым choices). При обрыве клиента
    WSGI-сервер вызывает close() → GeneratorExit → upstream закрывается в
    finally, а уже полученный usage всё равно списывается.
    """
    usage = None
    parts = []
    error = ""
    exc_type = ""
    done = False
    started = time.monotonic()
    q = queue.Queue()
    reader = threading.Thread(target=_read_stream, args=(resp, q),
                              name="ai-proxy-reader", daemon=True)
    reader.start()
    _log_stream(f"stream start user={user_id} model={_log_value(model)}")
    try:
        while True:
            try:
                item = q.get(timeout=PING_INTERVAL)
            except queue.Empty:
                # upstream молчит — держим соединение живым
                yield PING
                continue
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
        try:
            resp.close()
        except Exception:               # noqa: BLE001
            pass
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
    _apply_thinking(body, settings, agent)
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

    if stream:
        # Ошибки открытия уже обработаны: дальше поток отдаём лениво.
        return 200, StreamResponse(_stream(resp, body, model, user["id"], app.db_path)), {}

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


def models(app, req, con):
    """GET /v1/models — DSH иногда спрашивает список моделей перед стартом."""
    _authorize(app, req, con)
    model = ai.settings(con)["ai_model"]
    return 200, {"object": "list",
                 "data": [{"id": model, "object": "model"}]}, {}
