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
import urllib.error
import urllib.request

from . import db

DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
# Выход дороже входа в 4 раза ($1.20 против $0.30 за 1M в пик) — так списание
# честно повторяет стоимость запроса.
OUT_WEIGHT = 4
TIMEOUT = 60

MAX_MESSAGES = 20
MAX_CHARS = 8000
RATE_LIMIT = 10
RATE_WINDOW = 60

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


def rate_limited(con, user_id, now=None):
    """Не больше RATE_LIMIT запросов за RATE_WINDOW секунд на пользователя."""
    now = now or db.now()
    row = con.execute("SELECT COUNT(*) c FROM ai_usage WHERE user_id=? AND ts>?",
                      (int(user_id), now - RATE_WINDOW)).fetchone()
    return int(row["c"]) >= RATE_LIMIT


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
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        # Тело ответа не пересказываем: в нём может быть служебная информация,
        # а ключ не должен попасть ни в лог, ни в JSON клиенту.
        code = e.code
        try:
            e.close()
        except Exception:
            pass
        if code in (401, 403):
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
