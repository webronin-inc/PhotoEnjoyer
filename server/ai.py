"""AI-ассистент: кошелёк в токенах, журнал запросов и прокси к DeepSeek API.

Модуль ничего не знает про WSGI: он принимает соединение SQLite и обычные
значения. Ошибки для клиента поднимаются как `AiError(status, code, message)` —
приложение (`server/app.py`) превращает их в JSON тем же способом, что и
`HttpError`.

Ключ DeepSeek API читается из переменной окружения в момент запроса и никогда
не пишется в базу, в настройки и в тексты ошибок.
"""
import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.request

from . import db

DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
# Выход дороже входа в 4 раза ($1.20 против $0.30 за 1M в пик) — так списание
# честно повторяет стоимость запроса.
OUT_WEIGHT = 4
TIMEOUT = 60
# Проверка подключения должна отвечать быстро: 20 секунд хватает и сети, и
# прокси хостинга, но владелец не ждёт минуту.
PING_TIMEOUT = 20
PING_MESSAGE = "ping"

# Признаки ответа прокси, который блокирует сайт по белому списку. Обычный
# 403 от самого DeepSeek (неверный ключ) этих слов не содержит, поэтому
# стадии proxy и auth не путаются.
PROXY_BLOCK_MARKERS = ("allowlist", "whitelist", "white list", "белый список",
                       "not allowed", "not permitted", "blocked by proxy",
                       "proxy", "squid", "zscaler", "fortinet", "access denied")

MAX_MESSAGES = 20
MAX_CHARS = 8000
RATE_LIMIT = 10
RATE_WINDOW = 60
# Агентский прокси (DSH) ходит чаще обычного чата: одна сессия — это десятки
# шагов «модель → инструмент → модель». Считаем по токенам, но от лавины
# запросов всё равно прикрываемся частотой.
AGENT_RATE_LIMIT = 30

TOPUP_STATUSES = ("pending", "approved", "rejected")
MAX_AMOUNT_RUB = 100_000


class AiError(Exception):
    """Ошибка, которую приложение отдаст клиенту как JSON."""

    def __init__(self, status, code, message, **extra):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


# ------------------------------------------------------------------ настройки
def settings(con):
    """Настройки ai_* с подстановкой значений по умолчанию для старых баз."""
    stored = db.get_settings(con)
    return {k: stored.get(k, v) for k, v in db.AI_SETTINGS.items()}


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# -------------------------------------------------------------------- кошелёк
def wallet_get(con, user_id):
    """Баланс пользователя в токенах (0, если кошелька ещё нет)."""
    row = con.execute("SELECT balance FROM ai_wallet WHERE user_id=?",
                      (int(user_id),)).fetchone()
    return int(row["balance"]) if row else 0


def wallet_add(con, user_id, tokens):
    """Начисляет (или списывает при отрицательном значении) токены.

    Баланс не уходит ниже нуля: списать больше, чем есть, нельзя — разницу
    покрывает владелец сервера, а клиент не показывает отрицательный баланс.
    Изменение не коммитится: транзакцией управляет вызывающий код.
    """
    tokens = int(tokens)
    now = db.now()
    con.execute(
        "INSERT INTO ai_wallet(user_id, balance, updated_at) VALUES(?, MAX(0, ?), ?) "
        "ON CONFLICT(user_id) DO UPDATE SET "
        "balance=MAX(0, ai_wallet.balance + ?), updated_at=excluded.updated_at",
        (int(user_id), tokens, now, tokens))
    return wallet_get(con, user_id)


def charge_amount(tokens_in, tokens_out):
    """Сколько токенов стоит запрос: вход + 4 × выход."""
    return as_int(tokens_in) + OUT_WEIGHT * as_int(tokens_out)


def charge(con, user_id, tokens_in, tokens_out):
    """Списывает с кошелька стоимость запроса и возвращает списанную сумму."""
    amount = charge_amount(tokens_in, tokens_out)
    if amount:
        wallet_add(con, user_id, -amount)
    return amount


def usage_log(con, user_id, model="", tokens_in=0, tokens_out=0, charged=0,
              ok=1, error=""):
    """Пишет строку в журнал ai_usage (по нему же считается лимит частоты)."""
    cur = con.execute(
        "INSERT INTO ai_usage(ts, user_id, model, tokens_in, tokens_out, charged, ok, error) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (db.now(), int(user_id), str(model)[:60], int(tokens_in), int(tokens_out),
         int(charged), 1 if ok else 0, str(error)[:200]))
    return cur.lastrowid


def bill(con, user_id, model, tokens_in, tokens_out, ok=1, error=""):
    """Списание + строка журнала одним вызовом; возвращает списанную сумму.

    Нужен агентскому прокси: там расход известен только после ответа (а при
    стриме — после последнего чанка), и важно записать журнал даже тогда, когда
    провайдер не прислал ``usage``.
    """
    charged = charge(con, user_id, tokens_in, tokens_out)
    usage_log(con, user_id, model, tokens_in, tokens_out, charged, ok=ok, error=error)
    return charged


def estimate_tokens(text):
    """Грубая оценка токенов по длине текста: символы / 4.

    Используется только когда провайдер не прислал ``usage`` (например, при
    стриме без ``include_usage``): точность здесь не нужна, важно не оставить
    запрос бесплатным.
    """
    return max(0, len(text or "") // 4)


def estimate_messages_tokens(messages):
    """Оценка входа по тексту сообщений (для агентских запросов с tools)."""
    parts = []
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, str):
                    parts.append(part)
                elif isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append(part["text"])
        tool_calls = item.get("tool_calls")
        if tool_calls:
            parts.append(json.dumps(tool_calls, ensure_ascii=False))
    return estimate_tokens("".join(parts))


def rate_limited(con, user_id, now=None, limit=None, window=None):
    """Не больше limit запросов за window секунд на пользователя.

    По умолчанию — лимит обычного чата (10/мин). Агентский прокси передаёт
    свои значения (30/мин), не заводя отдельную таблицу.
    """
    now = now or db.now()
    limit = RATE_LIMIT if limit is None else max(1, int(limit))
    window = RATE_WINDOW if window is None else max(1, int(window))
    row = con.execute("SELECT COUNT(*) c FROM ai_usage WHERE user_id=? AND ts>?",
                      (int(user_id), now - window)).fetchone()
    return int(row["c"]) >= limit


# ------------------------------------------------------------------ заявки
def topup_row(con, topup_id):
    row = con.execute(
        "SELECT t.*, u.username FROM ai_topup t LEFT JOIN users u ON u.id=t.user_id "
        "WHERE t.id=?", (int(topup_id),)).fetchone()
    return dict(row) if row else None


def topup_create(con, user_id, amount_rub, note, rub_per_million=None):
    """Заявка на пополнение: токены считаются по текущему тарифу.

    ``rub_per_million`` можно не передавать — тогда тариф берётся из настроек
    сервера на момент создания заявки (позже смена тарифа её не пересчитает).
    """
    amount_rub = as_int(amount_rub)
    if not 1 <= amount_rub <= MAX_AMOUNT_RUB:
        raise AiError(400, "bad_amount",
                      f"Сумма пополнения — от 1 до {MAX_AMOUNT_RUB} ₽")
    rate = as_int(rub_per_million, 0) if rub_per_million is not None else 0
    if rate <= 0:
        rate = as_int(settings(con)["ai_rub_per_million"], 0)
    if rate <= 0:                       # защита от деления на ноль
        rate = as_int(db.AI_SETTINGS["ai_rub_per_million"])
    tokens = amount_rub * 1_000_000 // rate
    if tokens <= 0:
        raise AiError(400, "bad_amount", "При таком тарифе получается 0 токенов")
    cur = con.execute(
        "INSERT INTO ai_topup(ts, user_id, amount_rub, tokens, note, status) "
        "VALUES(?,?,?,?,?,'pending')",
        (db.now(), int(user_id), amount_rub, tokens, str(note)[:200]))
    return topup_row(con, cur.lastrowid)


def topup_decide(con, topup_id, action, admin_id, tokens=None, note=""):
    """Подтверждает или отклоняет заявку. Approve начисляет токены, reject — нет."""
    if action not in ("approve", "reject"):
        raise AiError(400, "bad_action", "Действие: approve или reject")
    row = con.execute("SELECT * FROM ai_topup WHERE id=?", (int(topup_id),)).fetchone()
    if not row:
        raise AiError(404, "not_found", "Заявка не найдена")
    if row["status"] != "pending":
        raise AiError(409, "already_decided", "Заявка уже обработана")
    credit = 0
    if action == "approve":
        credit = int(row["tokens"]) if tokens is None else as_int(tokens, -1)
        if credit < 0:
            raise AiError(400, "bad_request",
                          "Количество токенов — целое неотрицательное число")
        if credit:
            wallet_add(con, row["user_id"], credit)
    con.execute(
        "UPDATE ai_topup SET status=?, admin_id=?, decided_at=?, admin_note=? WHERE id=?",
        ("approved" if action == "approve" else "rejected", int(admin_id), db.now(),
         str(note)[:200], int(topup_id)))
    return topup_row(con, topup_id)


def topup_list(con, status="pending"):
    """Список заявок для админки; status='all' — без фильтра."""
    sql = ("SELECT t.*, u.username, a.username admin_name FROM ai_topup t "
           "LEFT JOIN users u ON u.id=t.user_id "
           "LEFT JOIN users a ON a.id=t.admin_id")
    args = []
    if status != "all":
        sql += " WHERE t.status=?"
        args.append(status)
    sql += " ORDER BY t.id DESC LIMIT 500"
    return [dict(x) for x in con.execute(sql, args).fetchall()]


# ------------------------------------------------------------------ админка
def users_with_balance(con, query=""):
    """Пользователи с балансом и суммой списаний — для вкладки «AI»."""
    sql = ("SELECT u.id, u.username, u.role, u.created_at, u.banned, "
           "COALESCE(w.balance, 0) balance, "
           "COALESCE((SELECT SUM(x.charged) FROM ai_usage x "
           "          WHERE x.user_id=u.id AND x.ok=1), 0) spent, "
           "COALESCE((SELECT COUNT(*) FROM ai_usage x "
           "          WHERE x.user_id=u.id AND x.ok=1), 0) requests "
           "FROM users u LEFT JOIN ai_wallet w ON w.user_id=u.id")
    args = []
    if query:
        sql += " WHERE u.username LIKE ? OR u.note LIKE ?"
        args = [f"%{query}%", f"%{query}%"]
    sql += " ORDER BY u.username COLLATE NOCASE LIMIT 500"
    return [dict(x) for x in con.execute(sql, args).fetchall()]


# ------------------------------------------------------------------- DeepSeek
def clean_messages(raw):
    """Проверяет историю чата: 1–20 сообщений, до 8000 символов каждое.

    Роли system в списке нет — системную инструкцию добавляет сервер, иначе
    клиент мог бы переписать правила ассистента.
    """
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_MESSAGES:
        raise AiError(400, "bad_messages",
                      f"Нужно от 1 до {MAX_MESSAGES} сообщений")
    out = []
    for item in raw:
        if not isinstance(item, dict):
            raise AiError(400, "bad_messages", "Каждое сообщение — объект {role, content}")
        role, content = item.get("role"), item.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            raise AiError(400, "bad_messages",
                          "Роль — user или assistant, content — строка")
        content = content.strip()
        if not content:
            raise AiError(400, "bad_messages", "Пустое сообщение")
        if len(content) > MAX_CHARS:
            raise AiError(400, "bad_messages",
                          f"Сообщение длиннее {MAX_CHARS} символов")
        out.append({"role": role, "content": content})
    return out


def clamp_max_tokens(value, limit):
    """max_tokens зажат в 1…ai_max_tokens; если не задан — берём лимит."""
    limit = max(1, as_int(limit, 1200))
    n = as_int(value, limit)
    return min(max(1, n), limit)


# --------------------------------------------------------------- прокси/сеть
def proxy_url(environ=None):
    """URL прокси из стандартных переменных окружения ('' — без прокси).

    Для HTTPS-запроса к DeepSeek важен порядок: HTTPS_PROXY, затем ALL_PROXY,
    затем HTTP_PROXY. Регистр букв не важен — на Linux встречаются оба
    варианта записи. NO_PROXY по-прежнему учитывает ProxyHandler при самом
    соединении.
    """
    env = os.environ if environ is None else environ
    found = {}
    for name, value in env.items():
        name = str(name).lower()
        if name not in ("https_proxy", "all_proxy", "http_proxy"):
            continue
        value = str(value or "").strip()
        if value:
            found[name] = value
    for name in ("https_proxy", "all_proxy", "http_proxy"):
        if found.get(name):
            return found[name]
    return ""


def open_request(request, timeout, proxy=""):
    """Открывает запрос через прокси из окружения или напрямую.

    Если переменные прокси заданы, он передаётся явно через ProxyHandler —
    так понятно, используется ли прокси, и не мешает кеш глобального opener-а
    urllib. Без переменных остаётся обычный urlopen, как было раньше.
    """
    if proxy:
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        return urllib.request.build_opener(handler).open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


def error_text(error, limit=4000):
    """Тело HTTP-ошибки как текст — только для классификации, наружу не уходит."""
    try:
        raw = error.read(limit) or b""
    except Exception:
        raw = b""
    try:
        error.close()
    except Exception:
        pass
    return raw[:limit].decode("utf-8", "replace")


def looks_like_proxy_block(text):
    """Похож ли ответ на страницу прокси, закрывшего сайт по белому списку."""
    low = str(text or "").lower()
    return any(marker in low for marker in PROXY_BLOCK_MARKERS)


def error_stage(status, text):
    """Стадия ошибки: proxy (прокси/allowlist), auth (ключ) или api."""
    if status == 407 or (status == 403 and looks_like_proxy_block(text)):
        return "proxy"
    if status in (401, 403):
        return "auth"
    return "api"


def ping(model):
    """Минимальный запрос к DeepSeek для диагностики подключения.

    Всегда возвращает словарь для админского эндпоинта и никогда не бросает
    исключение: владелец должен увидеть причину (конфиг, сеть, ключ, прокси,
    API), а не «DeepSeek не ответил». Ключ API не попадает в message/hint.
    """
    model = str(model or "").strip()
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    proxy = proxy_url()
    proxy_text = "используется" if proxy else "нет"

    def fail(stage, message, hint, http_status=None):
        out = {"ok": False, "stage": stage}
        if http_status is not None:
            out["http_status"] = int(http_status)
        out["message"] = message
        out["hint"] = hint
        out["proxy"] = proxy_text
        return out

    if not key:
        return fail("config", "На сервере не задан ключ DeepSeek API.",
                    "Задайте переменную окружения DEEPSEEK_API_KEY и перезапустите сервер.")
    if not model:
        return fail("config", "Не выбрана модель DeepSeek.",
                    "Укажите модель во вкладке AI и сохраните настройки.")

    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": PING_MESSAGE}],
        "max_tokens": 1,
        "stream": False,
        "thinking": {"type": "disabled"},
    }, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(DEEPSEEK_URL, data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Authorization", "Bearer " + key)

    started = time.monotonic()
    try:
        with open_request(request, PING_TIMEOUT, proxy) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        status = e.code
        # allowlist-текст бывает и в теле, и в reason — смотрим оба, но
        # наружу отдаём только человеческое объяснение
        stage = error_stage(status, error_text(e) + " " + str(getattr(e, "reason", "") or ""))
        if stage == "proxy":
            if status == 407:
                return fail("proxy", "Прокси хостинга требует авторизацию (407).",
                            "Укажите логин и пароль в HTTPS_PROXY, например "
                            "http://user:pass@proxy:3128.", status)
            return fail("proxy",
                        f"Прокси хостинга заблокировал запрос к api.deepseek.com ({status}).",
                        "Хостинг блокирует api.deepseek.com: нужен платный тариф, VPS "
                        "или добавление домена в белый список прокси.", status)
        if stage == "auth":
            return fail("auth", f"DeepSeek отклонил ключ API ({status}).",
                        "Проверьте DEEPSEEK_API_KEY: ключ мог быть отозван, удалён "
                        "или содержать лишние пробелы.", status)
        if status == 429:
            hint = "Слишком много запросов: подождите минуту и повторите проверку."
        elif status >= 500:
            hint = "Сбой на стороне DeepSeek: повторите проверку позже."
        else:
            hint = ("Повторите позже; если ошибка постоянная — проверьте модель "
                    "в настройках AI.")
        return fail("api", f"DeepSeek вернул ошибку {status}.", hint, status)
    except (urllib.error.URLError, socket.timeout, TimeoutError, ssl.SSLError, OSError) as e:
        reason = getattr(e, "reason", e)
        text = str(reason or e)
        low = text.lower()
        # Прокси отвечает на CONNECT кодом 403/407, и http.client сообщает об
        # этом как об ошибке туннеля — это точно блокировка прокси, а не ответ
        # DeepSeek с неверным ключом.
        if "tunnel connection failed" in low and ("403" in low or "407" in low):
            status = 407 if "407" in low else 403
            message = ("Прокси хостинга требует авторизацию (407)." if status == 407
                       else f"Прокси хостинга заблокировал запрос к api.deepseek.com ({status}).")
            hint = ("Укажите логин и пароль в HTTPS_PROXY, например "
                    "http://user:pass@proxy:3128." if status == 407 else
                    "Хостинг блокирует api.deepseek.com: нужен платный тариф, VPS "
                    "или добавление домена в белый список прокси.")
            return fail("proxy", message, hint, status)
        is_timeout = isinstance(reason, (socket.timeout, TimeoutError)) or \
            "timed out" in low or "timeout" in low
        is_tls = isinstance(reason, ssl.SSLError) or any(
            word in low for word in ("ssl", "tls", "certificate"))
        if is_timeout:
            message = f"DeepSeek не ответил за {PING_TIMEOUT} секунд."
        elif is_tls:
            message = "Ошибка TLS при подключении к DeepSeek."
        else:
            message = "Не удалось связаться с DeepSeek."
        hint = ("Проверьте прокси хостинга (HTTPS_PROXY/HTTP_PROXY) и доступность "
                "api.deepseek.com." if proxy else
                "Проверьте интернет на сервере и доступность api.deepseek.com.")
        return fail("network", message, hint)
    except Exception:  # noqa: BLE001 — диагностика не должна отдавать 500
        return fail("network", "Не удалось выполнить проверку подключения.",
                    "Посмотрите журнал сервера: возможно, ошибка в настройках "
                    "прокси или TLS.")

    latency_ms = int(round((time.monotonic() - started) * 1000))
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("choices"), list):
        return fail("api", "DeepSeek вернул неожиданный ответ.",
                    "Повторите проверку позже; если ошибка постоянная — проверьте "
                    "модель в настройках AI.")
    return {"ok": True, "model": model, "latency_ms": latency_ms}


def chat(messages, model, max_tokens):
    """Запрос к DeepSeek. Возвращает {reply, usage:{in,out}}.

    Thinking отключён: DeepSeek по умолчанию включает режим рассуждений
    (`thinking` = enabled, effort high), а нам нужен предсказуемый и дешёвый
    ответ. Официальный способ — `"thinking": {"type": "disabled"}`.
    """
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise AiError(503, "ai_disabled",
                      "На сервере не настроен ключ DeepSeek API — функция недоступна. "
                      "Обратитесь к администратору.")
    body = json.dumps({
        "model": model,
        "messages": messages,
        "max_tokens": int(max_tokens),
        "stream": False,
        "thinking": {"type": "disabled"},
    }, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(DEEPSEEK_URL, data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Authorization", "Bearer " + key)
    proxy = proxy_url()
    try:
        with open_request(request, TIMEOUT, proxy) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        # Тело ответа не пересказываем: в нём может быть служебная информация,
        # а ключ не должен попасть ни в лог, ни в JSON клиенту. Текст нужен
        # только чтобы отличить блокировку прокси от отказа DeepSeek.
        code = e.code
        stage = error_stage(code, error_text(e) + " " + str(getattr(e, "reason", "") or ""))
        if stage == "proxy":
            message = ("Прокси хостинга блокирует api.deepseek.com — нужен платный "
                       "тариф, VPS или белый список.")
        elif code in (401, 403):
            message = "DeepSeek отклонил ключ API — проверьте DEEPSEEK_API_KEY на сервере."
        elif code == 429:
            message = "DeepSeek ограничил частоту запросов. Попробуйте позже."
        else:
            message = "Сервис DeepSeek вернул ошибку. Попробуйте позже."
        raise AiError(502, "upstream_error", message)
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError):
        raise AiError(502, "upstream_error",
                      "Не удалось связаться с DeepSeek. Попробуйте позже.")
    try:
        data = json.loads(raw.decode("utf-8"))
        choice = data["choices"][0]
        reply = choice["message"].get("content") or ""
        usage = data.get("usage") or {}
        tokens_in = as_int(usage.get("prompt_tokens"))
        tokens_out = as_int(usage.get("completion_tokens"))
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise AiError(502, "upstream_error",
                      "DeepSeek вернул неожиданный ответ. Попробуйте позже.")
    return {"reply": reply, "usage": {"in": tokens_in, "out": tokens_out}}
