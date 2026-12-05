"""SQLite: схема и небольшие помощники."""
import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    pw TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',
    banned INTEGER NOT NULL DEFAULT 0,
    ban_reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    last_login INTEGER,
    lic_plan TEXT NOT NULL DEFAULT '',
    lic_expires INTEGER,
    lic_active INTEGER NOT NULL DEFAULT 0,
    max_devices INTEGER NOT NULL DEFAULT 1,
    usage_stats INTEGER NOT NULL DEFAULT 1,
    must_change_pw INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS license_keys(
    key TEXT PRIMARY KEY,
    plan TEXT NOT NULL,
    days INTEGER NOT NULL,
    max_devices INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    created_by INTEGER,
    note TEXT NOT NULL DEFAULT '',
    used_by INTEGER,
    used_at INTEGER,
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS devices(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    hwid TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    last_version TEXT NOT NULL DEFAULT '',
    UNIQUE(user_id, hwid)
);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    user_id INTEGER,
    type TEXT NOT NULL,
    version TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS ix_events_user ON events(user_id);
CREATE TABLE IF NOT EXISTS audit(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    admin_id INTEGER,
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS login_attempts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    username TEXT NOT NULL,
    ip TEXT NOT NULL,
    ok INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_attempts_ts ON login_attempts(ts);
CREATE TABLE IF NOT EXISTS announcements(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    level TEXT NOT NULL DEFAULT 'info',
    pinned INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS library(
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '1',
    kind TEXT NOT NULL DEFAULT 'templates',
    count INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    downloads INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- AI-ассистент: кошелёк в токенах, журнал запросов и заявки на пополнение.
-- Всё создаётся через IF NOT EXISTS: обновление сервера не трогает старые данные.
CREATE TABLE IF NOT EXISTS ai_wallet(
    user_id INTEGER PRIMARY KEY,
    balance INTEGER NOT NULL DEFAULT 0,      -- токены
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_usage(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    charged INTEGER NOT NULL DEFAULT 0,
    ok INTEGER NOT NULL DEFAULT 1,
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_ai_usage_user_ts ON ai_usage(user_id, ts);
CREATE TABLE IF NOT EXISTS ai_topup(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    amount_rub INTEGER NOT NULL,
    tokens INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',  -- pending|approved|rejected
    admin_id INTEGER,
    decided_at INTEGER,
    admin_note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_ai_topup_user ON ai_topup(user_id, id);
CREATE INDEX IF NOT EXISTS ix_ai_topup_status ON ai_topup(status);
"""

DEFAULT_SETTINGS = {
    "maintenance": "0",
    "maintenance_text": "Идут технические работы. Попробуйте позже.",
    "min_version": "0.0.0.0",
    "latest_version": "",
    "download_url": "",
    "support_contact": "",
    "motd": "",
}

# Системная инструкция ассистента: добавляется сервером, клиент её не присылает.
AI_SYSTEM_PROMPT = (
    "Ты — AI-ассистент программы Eco Buro System (PhotoEnjoyer) для фотографов "
    "и фотостудий. Отвечай по-русски, кратко и по делу, без выдуманных фактов. "
    "Помогай с текстами, договорами, коммерческими предложениями, подписями к "
    "фотографиям, подбором кадров и вопросами работы программы. Если вопрос не "
    "по теме — вежливо верни разговор к работе программы."
)

# Настройки AI-ассистента. Держим отдельно от DEFAULT_SETTINGS, чтобы общий
# админский /settings не показывал и не менял их: у AI свои GET/POST /admin/ai/settings.
AI_SETTINGS = {
    "ai_enabled": "0",
    "ai_model": "deepseek-flash",
    "ai_trial_tokens": "50000",
    "ai_rub_per_million": "150",
    "ai_max_tokens": "1200",
    # Агентский режим (DSH) пишет длинные ответы и цепочки инструментов —
    # для него отдельный, более высокий предел ответа.
    "ai_agent_max_tokens": "8192",
    # Reasoning: "0" — принудительно выключаем thinking для всех запросов
    # (быстрее и дешевле), "1" — разрешаем и не трогаем поле клиента.
    # Управляется из /admin/ai/settings; клиентский тумблер не может обойти "0".
    "ai_agent_thinking": "0",
    "ai_min_charge": "500",
    "ai_pay_details": "",
    "ai_system_prompt": AI_SYSTEM_PROMPT,
}

# Все известные ключи (общие + AI) — для init_db и консольной команды `set`.
ALL_SETTINGS = {**DEFAULT_SETTINGS, **AI_SETTINGS}


def now():
    return int(time.time())


def connect(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    # journal по умолчанию: WAL ненадёжен на сетевых ФС хостингов
    con = sqlite3.connect(path, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def init_db(con):
    con.executescript(SCHEMA)
    # INSERT OR IGNORE: на существующей базе добавляются только недостающие
    # строки, уже изменённые администратором значения не перезаписываются.
    for k, v in ALL_SETTINGS.items():
        con.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (k, v))
    con.commit()


def get_settings(con):
    return {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM settings")}


def set_setting(con, key, value):
    con.execute("INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
