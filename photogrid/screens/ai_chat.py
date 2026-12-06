"""Окно «AI-ассистент»: чат через сервер и локальный агент DeepSeek Harness.

Внешний вид — тёмный киберпанк-HUD в духе DeepSeek Harness Web: верхняя
панель 56 px (вордмарк, сегменты «ЧАТ/АГЕНТ», связь, баланс), левый рейл
сессий 232 px, центральная лента с композером, правый инспектор «Пульт»
264 px (сворачивается) и статус-строка 24 px. Палитра и компоненты — в
``ai_hud.py``; здесь остаётся поведение: история, вложения, подтверждения,
прокрутка и движок DSH.

Панель открывается хабом в отдельном Toplevel (как КП/Договор). Сеть —
только в фоновом потоке: рабочий поток кладёт результат в очередь, а
главный поток Tk забирает его по ``after``. Ни один виджет здесь не
трогается из потока.

Два режима в шапке: «Чат» (прежний серверный чат) и «Агент» (локальный
движок ``photogrid.ai_engine``, DSH). Движок импортируется лениво: пока
режим «Агент» не включён, необязательные зависимости не загружаются.
События движка идут через очередь, подтверждения — через ``threading.Event``:
поток движка ждёт ответа, а диалог показывает главный поток.

Слева — список чатов пользователя (``photogrid.account.ai_store``): у каждого
чата своя история, режим и ``dsh_session_id``. При переключении чата старый
движок закрывается, а новый создаётся при следующей отправке с id сессии
этого чата (движок сделает resume). Вложения (скрепка у поля ввода) читаются
в текст для серверного чата или превращаются в content-блоки/пометки с путём
для агента.

«Пульт» считает показатели: токены за ход (вход/выход из usage движка,
«списано» — разница баланса до/после через ``AiClient.state()``), суммы за
сессию, список вызванных инструментов и подтверждения за сегодня.

Пункт 6 плана: файлы можно перетащить в ленту или композер (tkdnd). Папка
разворачивается рекурсивно (до 3 уровней и 20 файлов), дальше действуют те
же лимиты, что у скрепки: 5 файлов, 25 МБ, поддерживаемые форматы. Ошибки
показываются строкой-тостом, без модальных окон.

Пункт 7 и дополнения: между лентой и композером живёт сворачиваемая панель
«АКТИВНОСТЬ» — текущий шаг, таймлайн из событий ``{"type": "tool"}``,
счётчик шагов ``N / ai_step_limit`` и отдельная строка подагента. При
достижении лимита шагов движок останавливается, а в ленте появляется
системная строка «Продолжить?». Под композером — черновая оценка стоимости
запроса (символы/4, тариф из ``/ai/state``, множитель мышления 2,5).

Дополнительные функции (пункты 3, 4, 7, 10–12 плана): экспорт переписки в
Markdown/TXT/PDF (PDF — только при доступном Word), поиск по заголовкам чатов
и ленте с подсветкой (Ctrl+F), превью картинок-вложений (Pillow, до 220×160),
копирование ответа и Markdown-исходника, регенерация последнего ответа с
пометкой «(повтор)», горячие клавиши и HUD-справка «?».

Конструктор: ``AiChatPanel(parent, p, session, on_back, client=None, *,
config=None, engine_factory=None, mode=None, mode_file=None, workspace=None,
home_dir=None, store_dir=None, store_path=None, login=None,
settings_opener=None)``.
``client``/``engine_factory`` нужны тестам и скриншотам: подставные объекты
не ходят в сеть. ``mode`` жёстко задаёт стартовый режим (иначе он читается
из чата/конфига/``ai_mode.json``), ``mode_file``/``workspace``/``home_dir``/
``store_dir``/``store_path``/``login`` переопределяют пути. ``settings_opener``
— необязательный колбэк «открыть настройки AI»: без него Ctrl+, показывает
тост-заглушку и разворачивает «Пульт».
"""
import json
import math
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import uuid
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from urllib.parse import urlparse

from .. import branding, icons
from ..account import ai_store
from ..account.ai import (
    FALLBACK_BANNER, FALLBACK_NOTE, HISTORY_LIMIT, MAX_CHARS, MESSAGES,
    AiClient, AiError, diagnose_network, format_balance, format_number,
    format_rub, tokens_for_rub, trim_history,
)
from ..theme import system_font_family
from ..ui_widgets import GradientButton, _blend_hex, enable_mousewheel
from ..window_chrome import schedule_dark_titlebar, ui_scale
from . import ai_hud
from .ai_hud import HUD

GREETING = ("Здравствуйте! Я AI-ассистент Eco Buro System. Спрошу по экспертизе, "
            "помогу с текстом, письмом или расчётом. Чем займёмся?")
HINT = "Enter — отправить · Shift+Enter — новая строка"
STATUS_HINT = ("Ctrl+K — чат  ·  Ctrl+F — поиск  ·  Ctrl+Enter — отправить  ·  "
               "? — клавиши")
NO_DETAILS = "Реквизиты уточняйте у администратора"

# --------------------------------------------------------------- горячие клавиши
# Справка и подсказки. Список — единый источник правды: его показывают
# и HUD-оверлей «?», и справка в статус-строке (пункт 10 плана).
HOTKEYS = (
    ("Ctrl+K", "Новый чат"),
    ("Ctrl+F", "Поиск по чатам и сообщениям"),
    ("Ctrl+Enter", "Отправить сообщение"),
    ("Esc", "Стоп · закрыть поиск · закрыть меню"),
    ("Ctrl+Shift+P", "Свернуть/развернуть «Пульт»"),
    ("Ctrl+,", "Настройки AI"),
    ("Enter", "Отправить (в поле ввода)"),
    ("Shift+Enter", "Новая строка"),
    ("PageUp / PageDown", "Листать ленту"),
    ("Home / End", "Начало / конец ленты"),
)
HOTKEYS_TITLE = "ГОРЯЧИЕ КЛАВИШИ"
HOTKEYS_HINT = "Esc — закрыть справку"
SETTINGS_STUB_TEXT = ("Отдельного окна настроек AI пока нет: мышление, модель, "
                      "скан-линии и шаги — в «Пульте» справа.")

# --------------------------------------------------------------- экспорт (п. 3)
# Форматы: расширение → (подпись диалога, шаблон файла). PDF появляется
# только при доступном Word/LibreOffice (photogrid.documents.pdf_export).
EXPORT_FORMATS = {
    "md": ("Markdown", "*.md"),
    "txt": ("Текст", "*.txt"),
    "pdf": ("PDF", "*.pdf"),
}
EXPORT_MODE_NAMES = {"chat": "Чат", "agent": "Агент"}
EXPORT_ROLE_NAMES = {"user": "ВЫ", "assistant": "AI-АССИСТЕНТ"}
EXPORT_AGENT_ROLE = "АГЕНТ"
EXPORT_PDF_HINT = "нужен Word или LibreOffice"
PNG_JPG_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")

# --------------------------------------------------------------- поиск (п. 4)
# Теги Text для подсветки: ``search_hit`` — все совпадения, ``search_cur`` —
# текущее (янтарное). Имена постоянные: их же снимает Esc.
SEARCH_TAG = "ai_search_hit"
SEARCH_CURRENT_TAG = "ai_search_cur"
SEARCH_EMPTY_TEXT = "0 из 0"
SEARCH_NONE_TEXT = "нет совпадений"
SEARCH_HINT = "Enter — далее · Shift+Enter — назад · Esc — закрыть"

# ---------------------------------------------------------- превью картинок (п. 7)
# Миниатюра не больше 220×160 (в логических пикселях, до умножения на DPI):
# в ленте она не должна занимать пол-экрана. Кэш — по абсолютному пути.
THUMB_SIZE = (220, 160)


# ------------------------------------------------------------------ режимы
MODE_CHAT = "chat"
MODE_AGENT = "agent"
MODES = (MODE_CHAT, MODE_AGENT)
AGENT_GREETING = ("Режим «Агент» включён. Я работаю в папке «{folder}»: могу "
                  "читать и создавать файлы, искать по ним и выполнять команды. "
                  "Опасные действия вы подтверждаете сами.")

# Прокрутка ленты. В Tk клавиши PageUp/PageDown называются Prior/Next:
# последовательностей «<PageDown>» в Tk нет, есть только <Next>.
FEED_KEYS = ("<Prior>", "<Next>", "<Home>", "<End>")
FEED_PAGE_UP = ("Prior", "Page_Up")
FEED_PAGE_DOWN = ("Next", "Page_Down")
WHEEL_SEQUENCES = ("<MouseWheel>", "<Button-4>", "<Button-5>")
# «Совсем внизу» для ручной прокрутки: 0.95 — допуск автоскролла, а это —
# признак, что человек вернулся к концу ленты и снова можно следовать за ней.
FEED_BOTTOM_EPS = 0.9995


# Колесо мыши теперь вешается не через bind_all, а точечно на каждую зону
# (лента/список чатов/«Пульт»/поле ввода) помощником ``_bind_wheel``. Так
# колесо над одной зоной не двигает соседнюю и не зависит от того, какое окно
# сейчас в фокусе.

MODE_FILE_NAME = "ai_mode.json"
DEFAULT_AGENT_MODEL = "deepseek-flash"
AGENT_MAX_TOKENS = 8192
# Страховка UI поверх движка. Жёсткий лимит тишины в движке — 20 минут
# (ECOBURO_AI_SILENCE_LIMIT); окно не должно показывать ошибку раньше него,
# поэтому берём на минуту больше. Это только подстраховка от «движок вообще
# не прислал ни on_done, ни on_error», а не рабочий таймаут.
AGENT_UI_WATCHDOG_MS = 21 * 60 * 1000
# Индикатор хода: секунды рядом с «Думает…»/«Отвечает…» обновляются раз в
# секунду. Через 3 минуты тишины движок присылает status/slow — тогда (или по
# нашему собственному счётчику) появляется приписка, но ход не рвётся.
AGENT_TICK_MS = 1000
AGENT_SLOW_SECONDS = 180.0
AGENT_SLOW_HINT = "(модель размышляет — это может занять время)"
# Статус, пока движок после падения рантайма поднимает новый процесс.
AGENT_RETRY_TEXT = "Перезапускаю движок…"
AGENT_RETRY_LINE = "Рантайм перезапущен, повторяю запрос…"
# Fallback без потока: движок повторяет ход коротким ответом.
AGENT_FALLBACK_TEXT = "Повторяю без потока…"
AGENT_FALLBACK_LINE = FALLBACK_BANNER
# «Глубокое мышление»: подписи тумблера и предупреждение о цене.
THINKING_LOCKED = "Отключено администратором"
THINKING_WARNING = "дороже в 2–3 раза, медленнее"
THINKING_IDLE = "выключено — быстрее и дешевле"
MODEL_PRICE_SUFFIX = "₽ за 1 млн"
AGENT_HOME_FOLDER = "dsh"
DEFAULT_WORKSPACE = ("Documents", "Eco Buro System")

# ---- пункт 6: перетаскивание файлов -------------------------------------
# Тип tkdnd для файлов (строкой, чтобы не тянуть tkinterdnd2 на импорте).
DND_FILES_TYPE = "DND_Files"
# Папку разворачиваем не глубже трёх уровней и не больше 20 файлов: иначе
# случайно брошенная папка с проектом заставила бы читать сотни файлов.
DND_MAX_FILES = 20
DND_MAX_DEPTH = 3
DROP_HINT_TEXT = "Отпустите, чтобы прикрепить"

# ---- пункт 7 и лимит шагов ----------------------------------------------
# Лимит шагов агента по умолчанию; значение переопределяется конфигом
# ``ai_step_limit`` (UI читает его при старте окна).
AGENT_STEP_LIMIT = 30
# Текст продолжения: повторяем не весь запрос, а просим агента продолжить —
# сессия DSH уже помнит контекст предыдущего хода.
CONTINUE_PROMPT = "Продолжи с того же места — лимит шагов увеличен."
# Предупреждение о большом числе шагов в панели «Активность».
ACTIVITY_WARN_STEPS = 20

# ---- оценка стоимости до отправки --------------------------------------
# Черновая оценка: ~4 символа на токен. Картинка не читается на клиенте,
# поэтому для неё берём номинальный «вес» в символах — только для оценки.
COST_CHARS_PER_TOKEN = 4
COST_DEBOUNCE_MS = 300
COST_THINKING_FACTOR = 2.5
COST_IMAGE_CHARS = 1200

# Готовые тексты для ошибок движка (в ленте — только человеческие фразы).
ENGINE_MESSAGES = {
    "engine_missing": ("Не найден движок DeepSeek Harness. Установите DSH "
                       "и перезапустите программу."),
    "runtime": ("Не найден рантайм для DeepSeek Harness. Установите Node.js "
                "и перезапустите программу."),
    "timeout": ("Агент не ответил вовремя. Попробуйте ещё раз или упростите "
                "запрос."),
    "silence_timeout": ("Сервер долго не присылал событий — ход остановлен, "
                        "чтобы не держать окно. Попробуйте ещё раз."),
    "stream_broken": ("Соединение обрывается даже при коротком ответе. "
                      "Включите VPN и повторите запрос."),
    "network": MESSAGES["network"],
    "server": "Движок не смог обработать запрос. Попробуйте ещё раз.",
}

# Как называть действие инструмента в карточке: (старт, конец, иконка).
_TOOL_KINDS = (
    (("read", "open", "cat", "view", "head"), ("Читает файл…", "Прочитал файл", "book")),
    (("write", "save", "edit", "create", "patch", "append", "mkdir"),
     ("Записывает файл…", "Записал файл", "save")),
    (("ls", "list", "glob", "dir", "tree"), ("Смотрит папку…", "Посмотрел папку", "folder")),
    (("search", "grep", "find", "scan"), ("Ищет по файлам…", "Закончил поиск", "eye")),
    (("run", "bash", "shell", "exec", "command", "terminal"),
     ("Выполняет команду…", "Выполнил команду", "server")),
    (("fetch", "http", "web", "url", "browse"),
     ("Открывает страницу…", "Открыл страницу", "cloud")),
    (("delete", "remove", "rm"), ("Удаляет файл…", "Удалил файл", "delete")),
)


def _tool_action(name):
    """Имя инструмента → (что делает сейчас, что сделал, иконка)."""
    low = str(name or "").strip().lower()
    for prefixes, titles in _TOOL_KINDS:
        if low.startswith(prefixes) or any(p in low for p in prefixes):
            return titles
    return ("Вызывает инструмент…", "Выполнил инструмент", "tools")


def _activity_title(name, args=None):
    """Человеческое название шага для панели «Активность».

    Берём то же имя инструмента, что и карточка ленты, но формулируем
    коротко и по-русски: «Читает файл КП.docx», «Ищет в интернете»,
    «Пишет файл отчёт.md». Аргументы нужны только для подписи цели.
    """
    low = str(name or "").strip().lower()
    target = ""
    if isinstance(args, dict):
        for key in ("path", "file", "filePath", "filename", "pattern",
                    "query", "command", "url", "task", "description"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                target = _one_line(value, 40)
                break
    elif isinstance(args, str):
        target = _one_line(args, 40)
    # Длинный путь показываем хвостом: имя файла важнее каталогов.
    base = re.split(r"[\\/]", target)[-1] if target else ""
    base = _one_line(base, 32)

    # «Интернет» проверяем раньше поиска: web_search — это не grep.
    if any(key in low for key in ("web", "fetch", "http", "url", "browse")):
        return "Ищет в интернете" + (f": {base}" if base else "")
    if "subagent" in low or "sub-agent" in low:
        return "Запускает подагента" + (f": {base}" if base else "")
    if any(key in low for key in ("read", "open", "cat", "view", "head")):
        return "Читает файл" + (f" {base}" if base else "")
    if any(key in low for key in ("write", "save", "edit", "create",
                                  "patch", "append", "mkdir")):
        return "Пишет файл" + (f" {base}" if base else "")
    if any(key in low for key in ("ls", "list", "glob", "dir", "tree")):
        return "Смотрит папку" + (f" {base}" if base else "")
    if any(key in low for key in ("grep", "find", "scan", "search")):
        return "Ищет по файлам" + (f": {base}" if base else "")
    if any(key in low for key in ("run", "bash", "shell", "exec",
                                  "command", "terminal")):
        return "Выполняет команду" + (f": {base}" if base else "")
    if any(key in low for key in ("delete", "remove", "rm")):
        return "Удаляет файл" + (f" {base}" if base else "")
    title = str(name or "").strip()
    return "Вызывает инструмент" + (f": {title}" if title else "")


# Признаки подагента в событии инструмента (пункт 7.4): движок может
# прислать их как в самом событии, так и в ``args``/``result``.
_SUBAGENT_KEYS = ("subagent", "agentId", "agent_id", "parentSession",
                  "parent_session", "childSession", "child_session")


def _subagent_event_info(event):
    """Событие инструмента → ``(имя/задача, статус, цвет)`` или ``None``.

    Блок подагента появляется только если в событии есть явный признак:
    имя инструмента ``subagent``/``team`` или одно из полей ``agentId``,
    ``agent_id``, ``parentSession``. Обычный вызов инструмента возвращает
    ``None`` — и в панели ничего не появляется, без ошибок.
    """
    if not isinstance(event, dict):
        return None
    merged = dict(event)
    for key in ("args", "data", "result"):
        value = event.get(key)
        if isinstance(value, dict):
            for nested_key, nested_value in value.items():
                merged.setdefault(nested_key, nested_value)
    low = str(event.get("name") or event.get("tool") or "").lower()
    flagged = ("subagent" in low or "sub-agent" in low or low == "team"
               or any(key in merged for key in _SUBAGENT_KEYS))
    if not flagged:
        return None
    name = ""
    for key in ("task", "description", "title", "agentId", "agent_id",
                "subagent", "name"):
        value = merged.get(key)
        if isinstance(value, str) and value.strip():
            name = _one_line(value, 48)
            break
    tool_name = str(event.get("name") or "")
    if name and name == tool_name:
        name = ""                    # «Подагент: subagent» ничего не говорит
    phase = str(event.get("phase") or "start").lower()
    if phase in ("end", "done", "finish"):
        if _tool_failed(event):
            return (name or "без имени", "ошибка", "red")
        return (name or "без имени", "готово", "lime")
    if phase == "error":
        return (name or "без имени", "ошибка", "red")
    return (name or "без имени", "работает", "amber")


def _one_line(value, limit=90):
    """Любое значение → одна строка без переводов, обрезанная по ``limit``."""
    if value is None:
        return ""
    if isinstance(value, dict):
        parts = []
        for key, item in list(value.items())[:6]:
            parts.append(f"{key}={_one_line(item, 36)}")
        if len(value) > 6:
            parts.append("…")
        text = ", ".join(parts)
    elif isinstance(value, (list, tuple)):
        text = ", ".join(_one_line(item, 36) for item in list(value)[:6])
        if len(value) > 6:
            text += ", …"
    else:
        text = str(value)
    text = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    if len(text) > limit:
        text = text[: max(1, limit - 1)].rstrip() + "…"
    return text


def _short_path(path, limit=58):
    """Путь в одну строку: длинный хвост важнее начала."""
    text = str(path or "")
    if len(text) <= limit:
        return text
    return "…" + text[-(limit - 1):]


# --------------------------------------------------------------- вложения
ATTACH_MAX_FILES = 5
ATTACH_MAX_TOTAL = 25 * 1024 * 1024          # все файлы вместе
ATTACH_TEXT_MAX = 200 * 1024                 # один текстовый файл
ATTACH_IMAGE_MAX = 10 * 1024 * 1024          # одна картинка

TEXT_SUFFIXES = frozenset({".txt", ".md", ".json", ".csv", ".py", ".log"})
IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})
DOC_SUFFIXES = frozenset({".docx", ".pdf"})
SUPPORTED_SUFFIXES = TEXT_SUFFIXES | IMAGE_SUFFIXES | DOC_SUFFIXES

ATTACH_FILETYPES = [
    ("Поддерживаемые файлы",
     "*.txt *.md *.json *.csv *.py *.log *.docx *.pdf *.png *.jpg *.jpeg *.webp"),
    ("Тексты", "*.txt *.md *.json *.csv *.py *.log"),
    ("Документы", "*.docx *.pdf"),
    ("Изображения", "*.png *.jpg *.jpeg *.webp"),
    ("Все файлы", "*.*"),
]


def expand_dropped_paths(paths, max_files=DND_MAX_FILES,
                         max_depth=DND_MAX_DEPTH):
    """Развернуть пути из drag & drop: файлы и папки → поддерживаемые файлы.

    Папка обходится рекурсивно, но не глубже ``max_depth`` уровней вложенности
    и не больше ``max_files`` файлов. Возвращает ``(files, skipped)``:
    ``files`` — найденные файлы поддерживаемых форматов, ``skipped`` —
    сколько файлов отброшено (неподдерживаемый формат или лимит).

    Функция не читает содержимое файлов — только строит список путей,
    поэтому её можно звать до проверки лимитов вложений.
    """
    found, skipped = [], 0

    def add_file(path):
        nonlocal skipped
        if len(found) >= max_files:
            skipped += 1
            return
        if path.suffix.lower() in SUPPORTED_SUFFIXES:
            found.append(path)
        else:
            skipped += 1

    for raw in paths or []:
        # TkinterDnD отдаёт пути списком; на всякий случай снимаем фигурные
        # скобки, если событие пришло строкой без splitlist.
        text = str(raw or "").strip()
        if text.startswith("{") and text.endswith("}"):
            text = text[1:-1]
        if not text:
            continue
        target = Path(text).expanduser()
        try:
            if target.is_dir():
                for current, dirs, names in os.walk(target):
                    dirs.sort()
                    depth = len(Path(current).relative_to(target).parts)
                    # На последнем разрешённом уровне дальше не спускаемся,
                    # но файлы этого уровня ещё берём.
                    if depth >= max_depth:
                        dirs[:] = []
                    for name in sorted(names):
                        if len(found) >= max_files:
                            skipped += 1
                            continue
                        add_file(Path(current) / name)
            elif target.is_file():
                add_file(target)
            else:
                skipped += 1
        except OSError:
            skipped += 1
    return found, skipped


class AttachmentError(Exception):
    """Понятная пользователю ошибка вложения (текст уже готов для ленты)."""


def format_size(size) -> str:
    """Размер файла для чипа: «640 Б», «12,3 КБ», «1,4 МБ»."""
    try:
        value = max(0, int(size))
    except (TypeError, ValueError):
        value = 0
    if value < 1024:
        return f"{value} Б"
    kb = value / 1024.0
    if kb < 1024:
        return f"{kb:.1f}".replace(".", ",") + " КБ"
    return f"{kb / 1024.0:.1f}".replace(".", ",") + " МБ"


def attachment_chip_text(att, limit=None) -> str:
    """Подпись вложения в ленте и в поле ввода: «📎 имя (размер)»."""
    att = att if isinstance(att, dict) else {}
    name = str(att.get("name") or "файл")
    text = f"📎 {name} ({format_size(att.get('size'))})"
    if limit and len(text) > int(limit):
        text = text[: max(1, int(limit) - 1)].rstrip() + "…"
    return text


def attachment_metadata(attachments):
    """Только метаданные для истории: имя, размер, тип (без пути и текста)."""
    out = []
    for att in attachments or []:
        if not isinstance(att, dict):
            continue
        item = ai_store.clean_attachment(att)   # та же схема, что в хранилище
        if item:
            out.append(item)
    return out


def _read_text(path: Path) -> str:
    """Текст в UTF-8/CP1251; ошибки декодирования заменяем, но файл читаем."""
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _read_docx(path: Path) -> str:
    try:
        from docx import Document
    except Exception as exc:
        raise AttachmentError(
            "Для файлов .docx нужен python-docx. Установите зависимость "
            "и перезапустите программу.") from exc
    try:
        document = Document(str(path))
    except Exception as exc:
        raise AttachmentError(f"Не удалось открыть Word-документ: {exc}") from exc
    parts = [p.text.strip() for p in document.paragraphs if p.text.strip()]
    for table in getattr(document, "tables", []) or []:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    text = "\n".join(parts).strip()
    if not text:
        raise AttachmentError("В Word-документе нет текста.")
    return text


def _read_pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except Exception as exc:
        raise AttachmentError(
            "Для файлов .pdf нужен pypdf. Установите зависимость "
            "и перезапустите программу.") from exc
    try:
        reader = PdfReader(str(path))
        if getattr(reader, "is_encrypted", False):
            try:
                reader.decrypt("")
            except Exception:
                pass
        parts = []
        for page in reader.pages:
            try:
                text = page.extract_text() or ""
            except Exception:
                text = ""
            if text.strip():
                parts.append(text.strip())
    except AttachmentError:
        raise
    except Exception as exc:
        raise AttachmentError(f"Не удалось прочитать PDF: {exc}") from exc
    text = "\n\n".join(parts).strip()
    if not text:
        raise AttachmentError(
            "В PDF нет текстового слоя (похоже, это скан) — прикрепите "
            "документ с текстом или картинку.")
    return text


def load_attachment(path) -> dict:
    """Прочитать один файл и вернуть вложение или бросить AttachmentError.

    Текстовые файлы и документы отдают ``text``; картинки — путь и тип
    ``image``. Проверки размера здесь, лимиты на количество/сумму — в
    ``append_attachment``.
    """
    target = Path(path).expanduser()
    try:
        if not target.exists():
            raise AttachmentError(f"Файл не найден: {target.name}")
        if not target.is_file():
            raise AttachmentError(f"Это не файл: {target.name}")
        size = target.stat().st_size
    except AttachmentError:
        raise
    except OSError as exc:
        raise AttachmentError(f"Не удалось открыть файл «{target.name}»: {exc}") from exc

    suffix = target.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise AttachmentError(
            f"Формат {suffix or 'без расширения'} не поддерживается. "
            "Можно прикрепить txt, md, json, csv, py, log, docx, pdf, "
            "png, jpg, jpeg или webp.")
    if size > ATTACH_MAX_TOTAL:
        raise AttachmentError(
            f"Файл «{target.name}» больше 25 МБ — прикрепите файл меньше.")
    if suffix in IMAGE_SUFFIXES:
        if size > ATTACH_IMAGE_MAX:
            raise AttachmentError(
                f"Изображение «{target.name}» больше 10 МБ — прикрепите "
                "файл меньше.")
        return {"name": target.name, "size": size, "kind": "image",
                "path": str(target.resolve())}

    if suffix in TEXT_SUFFIXES and size > ATTACH_TEXT_MAX:
        raise AttachmentError(
            f"Текстовый файл «{target.name}» больше 200 КБ — прикрепите "
            "файл меньше или разбейте его на части.")
    if suffix == ".docx":
        kind, text = "docx", _read_docx(target)
    elif suffix == ".pdf":
        kind, text = "pdf", _read_pdf(target)
    else:
        try:
            text = _read_text(target)
        except OSError as exc:
            raise AttachmentError(
                f"Не удалось прочитать файл «{target.name}»: {exc}") from exc
        kind = "text"
    if not text.strip():
        raise AttachmentError(f"Файл «{target.name}» пуст.")
    return {"name": target.name, "size": size, "kind": kind,
            "path": str(target.resolve()), "text": text}


def append_attachment(current, path) -> dict:
    """Добавить файл к списку с проверкой количества, дублей и суммы."""
    current = current if isinstance(current, list) else []
    if len(current) >= ATTACH_MAX_FILES:
        raise AttachmentError(
            f"Можно прикрепить не больше {ATTACH_MAX_FILES} файлов.")
    target = Path(path).expanduser()
    try:
        resolved = str(target.resolve())
    except OSError:
        resolved = str(target)
    for item in current:
        if str(item.get("path") or "") == resolved:
            raise AttachmentError(f"Файл «{target.name}» уже прикреплён.")
    att = load_attachment(target)
    total = sum(int(item.get("size") or 0) for item in current) + att["size"]
    if total > ATTACH_MAX_TOTAL:
        raise AttachmentError(
            "Вложения весят больше 25 МБ. Уберите лишние файлы и попробуйте "
            "снова.")
    current.append(att)
    return att


def compose_chat_text(text, attachments, limit=MAX_CHARS) -> str:
    """Сообщение для серверного чата: текст + блоки «Файл: имя».

    Сервер принимает только текст, поэтому изображения идут пометкой
    ``[изображение: имя]``, а содержимое файлов — обычным текстом. Длинное
    сообщение подрезается до лимита сервера (8000 символов).
    """
    parts = []
    base = str(text or "").strip()
    if base:
        parts.append(base)
    for att in attachments or []:
        if not isinstance(att, dict):
            continue
        name = str(att.get("name") or "файл")
        if att.get("kind") == "image":
            parts.append(f"[изображение: {name}]")
            continue
        content = str(att.get("text") or "").strip()
        parts.append(f"Файл: {name}\n{content}")
    result = "\n\n".join(part for part in parts if part).strip()
    if limit and len(result) > int(limit):
        result = result[: max(0, int(limit) - 24)].rstrip() + "\n… (сокращено)"
    return result


def agent_content_blocks(text, attachments):
    """Content-блоки для агента.

    SDK принимает ``contentBlocks``, но формат image-блока в нём не описан
    явно, а ``AgentEngine.run`` ждёт строку. Поэтому картинка представлена
    блоком ``{"type": "image", "path": ...}``: ``blocks_to_prompt`` превратит
    её в пометку с путём, и агент сможет прочитать файл сам.
    """
    blocks = []
    base = str(text or "").strip()
    if base:
        blocks.append({"type": "text", "text": base})
    for att in attachments or []:
        if not isinstance(att, dict):
            continue
        name = str(att.get("name") or "файл")
        if att.get("kind") == "image":
            blocks.append({"type": "image", "name": name,
                           "path": str(att.get("path") or "")})
            continue
        content = str(att.get("text") or "")
        blocks.append({"type": "text", "text": f"Файл: {name}\n{content}"})
    return blocks


def blocks_to_prompt(blocks) -> str:
    """Content-блоки → строка для ``AgentEngine.run`` (он принимает только str)."""
    parts = []
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "image":
            name = str(block.get("name") or "файл")
            path = str(block.get("path") or "")
            parts.append(f"[изображение: {name}, путь: {path}]" if path
                         else f"[изображение: {name}]")
        else:
            text = str(block.get("text") or "")
            if text:
                parts.append(text)
    return "\n\n".join(part for part in parts if part).strip()


def agent_prompt(text, attachments) -> str:
    """Итоговая строка для агента: текст, файлы и пути к картинкам."""
    return blocks_to_prompt(agent_content_blocks(text, attachments))


def _tool_failed(event):
    """Считаем ли результат инструмента ошибкой (формат события нестрогий)."""
    for key in ("error", "failed", "is_error"):
        value = event.get(key)
        if isinstance(value, str) and value.strip().lower() in ("", "false", "0", "none"):
            continue
        if value:
            return True
    result = event.get("result")
    if isinstance(result, dict):
        if result.get("error") or result.get("ok") is False:
            return True
    if isinstance(result, str):
        head = result.strip().lower()
        if head.startswith(("error", "ошибка", "traceback", "exception", "failed")):
            return True
    return False


class _AgentEngineUnavailable(Exception):
    """Движок не удалось даже создать (нет модуля/рантайма)."""

    def __init__(self, code, cause=None):
        super().__init__(code)
        self.code = code
        self.cause = cause


def _engine_error_info(exc):
    """Ошибка движка → (машинный код, человеческий текст) для ленты.

    Движок может прислать исключение, строку или словарь ``{code, message}``.
    Сначала смотрим код/HTTP-статус, затем — узнаваемые слова в тексте.
    """
    if isinstance(exc, _AgentEngineUnavailable):
        return exc.code, ENGINE_MESSAGES.get(exc.code, ENGINE_MESSAGES["server"])
    if isinstance(exc, AiError):
        return exc.code, exc.message
    if exc is None or (isinstance(exc, str) and not exc.strip()):
        return "engine", ENGINE_MESSAGES["server"]

    status, code, message = None, "", ""
    if isinstance(exc, dict):
        code = str(exc.get("code") or "")
        status = exc.get("status")
        message = str(exc.get("message") or "").strip()
        error = exc.get("error")
        if isinstance(error, dict):
            code = code or str(error.get("code") or "")
            message = message or str(error.get("message") or "").strip()
        elif error and not message:
            message = str(error)
    else:
        code = str(getattr(exc, "code", "") or "")
        status = getattr(exc, "status", None)
        message = (str(getattr(exc, "message", "") or "").strip()
                   or str(exc))

    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    low = (message or "").lower()

    # Коды самого движка DSH (photogrid.ai_engine) — их тексты уже русские.
    if code in ("not_installed", "runtime_missing"):
        return "engine_missing", message or ENGINE_MESSAGES["engine_missing"]
    if code == "silence_timeout":
        return "silence_timeout", message or ENGINE_MESSAGES["silence_timeout"]
    if code in ("timeout", "start_timeout"):
        return "timeout", message or ENGINE_MESSAGES["timeout"]
    if code == "workspace_error":
        return "workspace_error", message or ENGINE_MESSAGES["server"]
    if code == "start_failed":
        return "start_failed", message or ENGINE_MESSAGES["server"]
    if code == "unauthorized":
        return "unauthorized", message or MESSAGES["unauthorized"]
    if code == "no_balance":
        return "no_balance", message or MESSAGES["no_balance"]
    if code == "rate_limited":
        return "rate_limited", message or MESSAGES["rate_limited"]
    if code == "ai_disabled":
        return "ai_disabled", message or MESSAGES["ai_disabled"]
    if code == "unavailable":
        return "unavailable", message or ENGINE_MESSAGES["server"]
    if code == "bad_request":
        return "bad_messages", message or MESSAGES["bad_messages"]
    if code == "stream_broken":
        return "stream_broken", message or ENGINE_MESSAGES["stream_broken"]
    if code in ("upstream_error", "runtime_error", "runtime_stopped"):
        return "engine", message or ENGINE_MESSAGES["server"]

    if code == "no_balance" or status == 402:
        return "no_balance", MESSAGES["no_balance"]
    if code == "ai_disabled" or status == 503:
        return "ai_disabled", MESSAGES["ai_disabled"]
    if code == "rate_limited" or status == 429:
        return "rate_limited", MESSAGES["rate_limited"]
    if code in ("unauthorized", "token_invalid", "token_expired") or status in (401, 403):
        return "unauthorized", MESSAGES["unauthorized"]
    if "401" in low or "unauthorized" in low or "invalid api key" in low:
        return "unauthorized", MESSAGES["unauthorized"]
    if "402" in low or "no_balance" in low or "insufficient balance" in low:
        return "no_balance", MESSAGES["no_balance"]
    if "429" in low or "rate limit" in low or "too many requests" in low:
        return "rate_limited", MESSAGES["rate_limited"]
    if isinstance(exc, ImportError) or "no module named" in low or "cannot import" in low:
        return "engine_missing", ENGINE_MESSAGES["engine_missing"]
    if "dsh" in low and ("not found" in low or "не найден" in low):
        return "engine_missing", ENGINE_MESSAGES["engine_missing"]
    if "node" in low and ("not found" in low or "не найден" in low or "runtime" in low):
        return "runtime", ENGINE_MESSAGES["runtime"]
    if "timeout" in low or "timed out" in low or "таймаут" in low or "deadline" in low:
        return "timeout", ENGINE_MESSAGES["timeout"]
    if "network" in low or "connection" in low or "connect" in low or "сеть" in low:
        return "network", ENGINE_MESSAGES["network"]
    text = message or ENGINE_MESSAGES["server"]
    if len(text) > 400:
        text = text[:399].rstrip() + "…"
    return "engine", f"Агент остановился: {text}"


def _default_engine_factory(**kwargs):
    """Ленивый импорт движка: без DSH окно чата работает как раньше."""
    try:
        from ..ai_engine import AgentEngine
    except Exception as exc:
        raise _AgentEngineUnavailable("engine_missing", exc) from exc
    return AgentEngine(**kwargs)


def mode_file_path():
    """``%APPDATA%\\PhotoEnjoyer\\ai_mode.json`` (или домашняя папка)."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = Path(appdata) / branding.APP_SLUG
    elif os.name == "nt":
        base = Path.home() / "AppData" / "Roaming" / branding.APP_SLUG
    else:
        base = Path.home() / f".{branding.APP_SLUG.lower()}"
    return base / MODE_FILE_NAME


def load_mode_data(path=None):
    """Читает режим/папку. Битый файл — пустые значения, без исключений."""
    target = Path(path) if path is not None else mode_file_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return raw if isinstance(raw, dict) else {}


def save_mode_data(data, path=None):
    """Атомарно пишет режим/папку. Сбой диска окно не роняет."""
    target = Path(path) if path is not None else mode_file_path()
    tmp = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(dict(data or {}), ensure_ascii=False, indent=1)
        fd, tmp = tempfile.mkstemp(prefix=".ai_mode-", suffix=".tmp",
                                   dir=str(target.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
        tmp = None
        return True
    except Exception:
        return False
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass

STATUS_TEXT = {
    "pending": ("ОЖИДАЕТ", "amber"),
    "approved": ("ЗАЧИСЛЕНО", "lime"),
    "rejected": ("ОТКЛОНЕНО", "red"),
}


def _format_ts(value):
    """Время заявки для списка: «02.12.2026»."""
    try:
        return time.strftime("%d.%m.%Y", time.localtime(int(value)))
    except (TypeError, ValueError, OSError):
        return ""


def _bubble_clock(value=None):
    """Время сообщения для шапки пузыря: «15:02» (или текущее)."""
    try:
        stamp = float(value) if value else time.time()
        return time.strftime("%H:%M", time.localtime(stamp))
    except (TypeError, ValueError, OSError):
        return time.strftime("%H:%M")


def _duration_text(seconds):
    """Длительность хода: «0:12»."""
    try:
        total = max(0, int(round(float(seconds))))
    except (TypeError, ValueError):
        total = 0
    return f"{total // 60}:{total % 60:02d}"


# ==================================================== экспорт переписки (п. 3)
# Форматирование вынесено в чистые функции: их легко проверить тестом без
# Tk, а панель отвечает только за диалог сохранения и тост.
def strip_markdown(text) -> str:
    """Markdown → обычный текст для «КОПИРОВАТЬ» и .txt.

    Убираем только разметку: заборы ``` , обратные кавычки вокруг кода, ** и
    __ , одиночные *курсивы*, решётки заголовков и «>» цитат. Содержимое
    строк не меняется — это важно для писем и КП, которые копируют из ответа.
    """
    lines = []
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            continue                       # строка-забор, не текст сообщения
        line = re.sub(r"^\s{0,3}#{1,6}\s*", "", line)
        line = re.sub(r"^\s{0,3}>\s?", "", line)
        line = re.sub(r"(\*\*|__)(.+?)\1", r"\2", line)
        line = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", line)
        line = line.replace("`", "")
        lines.append(line)
    return "\n".join(lines)


def _export_datetime(value) -> str:
    """Дата и время для шапки экспорта: «06.12.2026 02:41»."""
    try:
        stamp = float(value) if value else time.time()
        return time.strftime("%d.%m.%Y %H:%M", time.localtime(stamp))
    except (TypeError, ValueError, OSError):
        return time.strftime("%d.%m.%Y %H:%M")


def _export_role_name(chat, role) -> str:
    """Подпись роли в экспорте: ВЫ / AI-АССИСТЕНТ / АГЕНТ."""
    if role == "user":
        return EXPORT_ROLE_NAMES["user"]
    if str((chat or {}).get("mode") or MODE_CHAT) == MODE_AGENT:
        return EXPORT_AGENT_ROLE
    return EXPORT_ROLE_NAMES["assistant"]


def _export_attachment_list(attachments) -> list:
    """Подписи вложений для экспорта: «имя — размер (тип)»."""
    out = []
    for att in attachments or []:
        if not isinstance(att, dict):
            continue
        name = str(att.get("name") or "файл")
        kind = str(att.get("kind") or "file")
        out.append(f"{name} — {format_size(att.get('size'))} ({kind})")
    return out


def _export_messages(chat):
    """Сообщения чата в безопасном виде (без None и лишних типов)."""
    out = []
    for message in (chat or {}).get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "assistant")
        text = str(message.get("text") or "")
        if not text.strip() and not message.get("attachments"):
            continue
        out.append({"role": role, "text": text,
                    "ts": message.get("ts"),
                    "attachments": message.get("attachments") or []})
    return out


def format_chat_markdown(chat) -> str:
    """Переписка чата в Markdown: заголовок, дата, режим, сообщения, файлы."""
    chat = chat if isinstance(chat, dict) else {}
    title = str(chat.get("title") or ai_store.DEFAULT_TITLE).strip()
    mode = str(chat.get("mode") or MODE_CHAT)
    messages = _export_messages(chat)
    lines = [f"# {title}", ""]
    lines.append(f"- **Дата:** {_export_datetime(chat.get('created'))}")
    lines.append(f"- **Режим:** {EXPORT_MODE_NAMES.get(mode, mode)}")
    lines.append(f"- **Сообщений:** {len(messages)}")
    session_id = str(chat.get("dsh_session_id") or "").strip()
    if session_id:
        lines.append(f"- **Сессия DSH:** `{session_id}`")
    lines.append("")
    for message in messages:
        role = _export_role_name(chat, message["role"])
        stamp = _bubble_clock(message.get("ts"))
        lines.append("---")
        lines.append("")
        lines.append(f"## {role} · {stamp}")
        lines.append("")
        text = message["text"].strip()
        lines.append(text if text else "_сообщение без текста_")
        lines.append("")
        attachments = _export_attachment_list(message["attachments"])
        if attachments:
            lines.append("**Вложения:**")
            lines.append("")
            for item in attachments:
                lines.append(f"- `{item}`")
            lines.append("")
    if not messages:
        lines.append("_Сообщений пока нет._")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def format_chat_text(chat) -> str:
    """Та же переписка обычным текстом для .txt (markdown-разметка снята)."""
    chat = chat if isinstance(chat, dict) else {}
    title = str(chat.get("title") or ai_store.DEFAULT_TITLE).strip()
    mode = str(chat.get("mode") or MODE_CHAT)
    messages = _export_messages(chat)
    lines = [title.upper(), "=" * len(title), ""]
    lines.append(f"Дата: {_export_datetime(chat.get('created'))}")
    lines.append(f"Режим: {EXPORT_MODE_NAMES.get(mode, mode)}")
    lines.append(f"Сообщений: {len(messages)}")
    session_id = str(chat.get("dsh_session_id") or "").strip()
    if session_id:
        lines.append(f"Сессия DSH: {session_id}")
    lines.append("")
    for message in messages:
        role = _export_role_name(chat, message["role"])
        stamp = _bubble_clock(message.get("ts"))
        lines.append("-" * 46)
        lines.append(f"{role} · {stamp}")
        lines.append("")
        text = strip_markdown(message["text"]).strip()
        lines.append(text if text else "(сообщение без текста)")
        lines.append("")
        attachments = _export_attachment_list(message["attachments"])
        if attachments:
            lines.append("Вложения:")
            for item in attachments:
                lines.append(f"  - {item}")
            lines.append("")
    if not messages:
        lines.append("Сообщений пока нет.")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def safe_export_filename(chat, fmt) -> str:
    """Имя файла по умолчанию: заголовок чата без запрещённых символов."""
    chat = chat if isinstance(chat, dict) else {}
    title = str(chat.get("title") or ai_store.DEFAULT_TITLE)
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", title)
    title = " ".join(title.split())[:60].strip(" .") or "chat"
    stamp = time.strftime("%Y-%m-%d")
    return f"{title} {stamp}.{fmt}"


def pdf_available() -> bool:
    """Есть ли чем сделать PDF (Word/LibreOffice через pdf_export).

    Импорт ленивый: без Word модуль pdf_export тянет win32com и лишний раз
    трогает реестр, а окно чата должно открываться быстро.
    """
    try:
        from ..documents.pdf_export import word_available
        return bool(word_available())
    except Exception:
        return False


def _write_chat_docx(chat, target) -> Path:
    """Сохранить переписку в .docx — промежуточный шаг для PDF через Word."""
    from docx import Document
    chat = chat if isinstance(chat, dict) else {}
    document = Document()
    document.add_heading(str(chat.get("title") or ai_store.DEFAULT_TITLE), level=0)
    mode = str(chat.get("mode") or MODE_CHAT)
    document.add_paragraph(f"Дата: {_export_datetime(chat.get('created'))}")
    document.add_paragraph(f"Режим: {EXPORT_MODE_NAMES.get(mode, mode)}")
    for message in _export_messages(chat):
        document.add_paragraph("")
        role = _export_role_name(chat, message["role"])
        run = document.add_paragraph().add_run(
            f"{role} · {_bubble_clock(message.get('ts'))}")
        run.bold = True
        text = strip_markdown(message["text"]).strip()
        if text:
            document.add_paragraph(text)
        for item in _export_attachment_list(message["attachments"]):
            document.add_paragraph(f"Вложение: {item}")
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(target))
    return target


def export_chat_pdf(chat, path) -> Path:
    """Переписка → PDF через Word. Бросает исключение, если Word недоступен."""
    from ..documents import pdf_export
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="ai-export-"))
    try:
        docx_path = _write_chat_docx(chat, workdir / "chat.docx")
        result = pdf_export.docx_to_pdf(docx_path, path)
        return Path(result or path)
    finally:
        # Временный DOCX не нужен пользователю: PDF уже готов (или ошибка).
        for item in workdir.glob("*"):
            try:
                item.unlink()
            except OSError:
                pass
        try:
            workdir.rmdir()
        except OSError:
            pass


class _Bubble:
    """Одно сообщение ленты: шапка роли, Text с markdown и подвал метрик.

    Text выбран вместо Label, потому что он умеет выделять текст мышью и
    копировать его по Ctrl+C — это требование к окну чата. Маркеры markdown
    не меняют содержимое: они лишь прячутся тегом ``elide``, поэтому
    ``get()`` возвращает исходный текст сообщения (его видит история).
    """

    def __init__(self, panel, role, text, kind="normal", who=None,
                 attachments=None, ts=None):
        p = panel.p
        self.panel = panel
        self.role = role
        self.kind = kind
        self.ts = ts
        self.text_widget = None
        self.attachment_labels = []
        self.image_labels = []
        self.metrics = {}
        self.header_label = None
        self.header_time = None
        self.footer = None
        self.footer_label = None
        # Подвал ответа: копирование и повтор (пункты 11–12 плана).
        self.copy_row = None
        self.btn_copy = None
        self.btn_copy_md = None
        self.btn_repeat = None
        self.repeat_note = None
        self.repeat_marked = False
        user = role == "user"
        error = kind == "error"
        # Ошибки и разрешения — служебные строки ленты (тонкая линия с
        # иконкой), а не полноценные панели сообщений.
        system = kind in ("system", "error")
        # Агентские сообщения занимают всю ширину ленты, пользовательские —
        # компактная панель справа: так переписка читается как диалог.
        self.full_width = not user and not system
        if system:
            bg = p["bg"]
            border = bg
            who_color = p["red"] if error else p["muted"]
        elif user:
            bg = p["panel2"]
            border = ai_hud.mix(p["cyan"], p["border"], 0.72)
            who_color = p["cyan"]
        else:
            bg = p["panel"]
            border = p["border"]
            who_color = p["cyan"]
        self.bg = bg
        self.user = user

        self.bubble = tk.Frame(
            panel.feed_inner, bg=bg,
            highlightthickness=(0 if system else 1),
            highlightbackground=border)
        # Внутри пузыря лежат шапка, тело и подвал; наружу — только рамка.
        self.frame = self.bubble
        if system:
            self.bubble.pack(anchor="w", fill=tk.X,
                             padx=panel._px(18), pady=panel._px(1))
        elif user:
            self.bubble.pack(anchor="e",
                             padx=(panel._px(120), panel._px(14)),
                             pady=panel._px(4))
        else:
            self.bubble.pack(anchor="w", fill=tk.X,
                             padx=panel._px(16), pady=panel._px(5))

        if system:
            self._build_system(panel, text, attachments, error=error)
            return

        # ---- шапка: «ВЫ · 15:01» / «● АГЕНТ · deepseek-flash · 15:02»
        # Одна строка-подпись и, для агента, точка-индикатор: минимум виджетов
        # на сообщение — важно для ленты в 50 пузырей.
        self.header = tk.Frame(self.bubble, bg=bg)
        self.header.pack(fill=tk.X, padx=panel._px(11),
                         pady=(panel._px(7), 0))
        if not user:
            dot = tk.Canvas(self.header, width=panel._px(8),
                            height=panel._px(8), bg=bg,
                            highlightthickness=0, bd=0, takefocus=0)
            dot.pack(side=tk.LEFT, padx=(0, panel._px(5)))
            ai_hud.draw_dot(dot, panel._px(4), panel._px(4),
                            p["red"] if error else p["lime"],
                            radius=max(2, panel._px(2)))
        if user:
            header_text = "ВЫ · " + _bubble_clock(ts)
        elif who == "Агент" or who == "АГЕНТ":
            header_text = (f"АГЕНТ · {panel._agent_model()} · "
                           f"{_bubble_clock(ts)}")
        else:
            header_text = (f"AI-АССИСТЕНТ · {panel._agent_model()} · "
                           f"{_bubble_clock(ts)}")
        self.header_label = tk.Label(
            self.header, text=header_text, bg=bg,
            fg=(who_color if user else p["muted"]),
            font=ai_hud.font_mono(8), anchor="w")
        self.header_label.pack(side=(tk.RIGHT if user else tk.LEFT))
        self.header_time = self.header_label

        # ---- тело: Text с выделением и markdown
        chars = panel._bubble_chars(role)
        widget = tk.Text(
            self.bubble, wrap="word",
            width=(chars if user else 1), height=1,
            bd=0, relief="flat", bg=bg, fg=p["text"],
            insertbackground=p["text"], highlightthickness=0,
            font=ai_hud.font_text(10), padx=panel._px(11),
            pady=panel._px(6), spacing1=panel._px(1),
            spacing3=panel._px(1), cursor="xterm",
        )
        widget.insert("1.0", text)
        widget.configure(state="disabled")
        widget.pack(fill=tk.X, padx=panel._px(1), pady=(0, panel._px(4)))
        self._bind_text(widget)
        self.text_widget = widget
        panel._bubbles.append(widget)
        panel._bubble_objects.append(self)
        if not user:
            ai_hud.configure_markdown(widget, panel._scale)
            if str(text or "").strip():
                ai_hud.apply_markdown(widget, panel._scale)
        # Высоту прикидываем сразу по ширине ленты: иначе при открытии
        # 50 пузырей Tk пересчитывает раскладку 50 раз ещё до первой отрисовки.
        panel._prime_bubble_height(widget, role, text)
        if attachments:
            self.add_attachments(attachments)
        if not user:
            # Кнопки «КОПИРОВАТЬ»/«КОПИРОВАТЬ MD» и «ПОВТОРИТЬ» живут в
            # подвале ответа. Для служебных строк (system/error) их нет.
            self._build_footer()

    # ------------------------------------------------------------ подвал ответа
    def _build_footer(self):
        """Подвал ответа: копирование одной кнопкой и «повтор» последнего.

        Кнопка «ПОВТОРИТЬ» показана только у последнего ответа — панель
        управляет этим через ``_update_repeat_buttons``. Метрики хода делят
        тот же подвал и выравниваются вправо, чтобы не спорить с кнопками.
        """
        panel = self.panel
        p = panel.p
        self.footer = tk.Frame(self.bubble, bg=self.bg)
        self.footer.pack(fill=tk.X, padx=panel._px(9),
                         pady=(0, panel._px(5)))
        self.copy_row = tk.Frame(self.footer, bg=self.bg)
        self.copy_row.pack(side=tk.LEFT)
        self.btn_copy = ai_hud.HudButton(
            self.copy_row, panel._scale, "КОПИРОВАТЬ", self.copy_plain,
            variant="subtle", height=panel._px(18), padx=4,
            font=ai_hud.font_mono(7, True), fg=p["dim"], bg=self.bg)
        self.btn_copy.pack(side=tk.LEFT)
        self.btn_copy_md = ai_hud.HudButton(
            self.copy_row, panel._scale, "КОПИРОВАТЬ MD", self.copy_markdown,
            variant="subtle", height=panel._px(18), padx=4,
            font=ai_hud.font_mono(7, True), fg=p["dim"], bg=self.bg)
        self.btn_copy_md.pack(side=tk.LEFT, padx=(panel._px(2), 0))
        # «ПОВТОРИТЬ» у последнего ответа: пакуется по требованию панели.
        self.btn_repeat = ai_hud.HudButton(
            self.copy_row, panel._scale, "ПОВТОРИТЬ", panel.regenerate,
            variant="subtle", height=panel._px(18), padx=4,
            font=ai_hud.font_mono(7, True), fg=p["amber"], bg=self.bg)
        self.footer_label = tk.Label(
            self.footer, text="", bg=self.bg,
            fg=p["dim"], font=ai_hud.font_mono(7))
        self.footer_label.pack(side=tk.RIGHT)

    def copy_plain(self):
        """«КОПИРОВАТЬ»: текст ответа без markdown-разметки."""
        return self.panel._copy_text(strip_markdown(self.get_text()))

    def copy_markdown(self):
        """«КОПИРОВАТЬ MD»: исходный markdown ответа."""
        return self.panel._copy_text(self.get_text())

    def mark_repeat(self):
        """Пометить старый ответ как «(повтор)» — его не удаляем при повторе."""
        if self.repeat_marked or self.footer is None:
            return False
        try:
            self.repeat_note = tk.Label(
                self.footer, text="(повтор)", bg=self.bg,
                fg=self.panel.p["amber"], font=ai_hud.font_mono(7))
            self.repeat_note.pack(side=tk.LEFT, padx=(self.panel._px(6), 0))
            self.repeat_marked = True
        except tk.TclError:
            return False
        return True

    # ------------------------------------------------------- вложения (п. 7)
    def _build_system(self, panel, text, attachments, error=False):
        """Тонкая служебная строка: иконка, dim/красный текст, без панели."""
        p = panel.p
        color = ai_hud.mix(p["red"], p["text"], 0.35) if error else p["dim"]
        row = tk.Frame(self.bubble, bg=p["bg"])
        row.pack(fill=tk.X)
        icon = tk.Canvas(row, width=panel._px(16), height=panel._px(16),
                         bg=p["bg"], highlightthickness=0, bd=0, takefocus=0)
        icon.pack(side=tk.LEFT, padx=(0, panel._px(6)),
                  pady=(panel._px(2), 0))
        icons.draw(icon, "alert" if error else "info",
                   panel._px(8), panel._px(8),
                   size=panel._px(12), color=(p["red"] if error else p["dim"]))
        widget = tk.Text(
            row, wrap="word", width=1, height=1, bd=0, relief="flat",
            bg=p["bg"], fg=color, insertbackground=color,
            highlightthickness=0, font=ai_hud.font_mono(9),
            padx=0, pady=0, cursor="xterm",
        )
        widget.insert("1.0", text)
        widget.configure(state="disabled")
        widget.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._bind_text(widget)
        self.text_widget = widget
        panel._bubbles.append(widget)
        panel._bubble_objects.append(self)
        # Высоту прикидываем сразу по ширине ленты: иначе при открытии
        # 50 пузырей Tk пересчитывает раскладку 50 раз ещё до первой отрисовки.
        panel._prime_bubble_height(widget, "assistant", text)
        if attachments:
            self.add_attachments(attachments)

    def _bind_text(self, widget):
        panel = self.panel
        widget.bind("<Control-c>", lambda _e, w=widget: panel._copy_selection(w))
        widget.bind("<Control-C>", lambda _e, w=widget: panel._copy_selection(w))
        widget.bind("<Control-a>", lambda _e, w=widget: panel._select_all(w))
        # Колесо и PageUp/PageDown над текстом пузыря крутят ленту, а не сам
        # Text: общий помощник вешает их точечно и безопасно для Tk.
        panel._bind_wheel(widget, "feed")

    def add_attachments(self, attachments):
        """Вложения сообщения: миниатюра для картинок, чип — для остальных.

        Пункт 7: картинка показывается превью до 220×160 (Pillow), клик
        открывает файл системным просмотрщиком. DOCX/PDF/текст остаются
        прежней строкой «📎 имя (размер)» — их содержимое и так уходит в
        контекст модели.
        """
        p = self.panel.p
        for att in attachments or []:
            if not isinstance(att, dict):
                continue
            photo = None
            if str(att.get("kind") or "").lower() == "image":
                photo = self.panel._attachment_thumbnail(att)
            if photo is not None:
                self._add_image_preview(att, photo)
                continue
            label = tk.Label(
                self.bubble, text=attachment_chip_text(att, 44),
                bg=self.bg, fg=p["muted"], font=ai_hud.font_mono(8),
                anchor="e" if self.role == "user" else "w", justify="left")
            label.pack(anchor=("e" if self.role == "user" else "w"),
                       padx=self.panel._px(11),
                       pady=(0, self.panel._px(3)))
            self.attachment_labels.append(label)

    def _add_image_preview(self, att, photo):
        """Миниатюра вложения-картинки с подписью; клик — открыть файл."""
        panel = self.panel
        p = panel.p
        anchor = "e" if self.role == "user" else "w"
        wrap = tk.Frame(self.bubble, bg=self.bg)
        wrap.pack(anchor=anchor, padx=panel._px(11),
                  pady=(0, panel._px(4)))
        holder = tk.Frame(
            wrap, bg=p["panel2"], highlightthickness=1,
            highlightbackground=ai_hud.mix(p["cyan"], p["border"], 0.55),
            cursor="hand2")
        holder.pack(anchor=anchor)
        label = tk.Label(holder, image=photo, bd=0, bg=p["panel2"],
                         cursor="hand2", takefocus=0)
        label.image = photo                # держим ссылку: иначе Tk сотрёт
        label.pack(padx=1, pady=1)
        caption = tk.Label(
            wrap, text=f"🖼 {str(att.get('name') or 'картинка')} · "
                       f"{format_size(att.get('size'))}",
            bg=self.bg, fg=p["dim"], font=ai_hud.font_mono(7),
            anchor=anchor, cursor="hand2")
        caption.pack(anchor=anchor, pady=(panel._px(1), 0))
        for widget in (holder, label, caption):
            widget.bind("<Button-1>",
                        lambda _event, a=dict(att): panel._open_attachment(a),
                        add="+")
            widget.bind("<Enter>", lambda _e, w=holder: w.configure(
                highlightbackground=p["cyan"]), add="+")
            widget.bind("<Leave>", lambda _e, w=holder: w.configure(
                highlightbackground=ai_hud.mix(p["cyan"], p["border"], 0.55)),
                add="+")
        self.image_labels.append(label)

    def set_metrics(self, tokens=None, seconds=None):
        """Подвал агентского пузыря: «1 230 t · 0:12» после хода."""
        if self.role == "user" or self.kind == "system":
            return
        parts = []
        if tokens:
            parts.append(f"{format_number(int(tokens))} t")
        if seconds is not None:
            parts.append(_duration_text(seconds))
        if not parts:
            return
        try:
            if self.footer is None:
                self._build_footer()
            self.footer_label.configure(text="  ·  ".join(parts))
            self.footer.pack(fill=tk.X, padx=self.panel._px(9),
                             pady=(0, self.panel._px(5)))
            self.metrics = {"tokens": tokens, "seconds": seconds}
        except tk.TclError:
            pass

    def append_text(self, chunk):
        """Дописать кусок потокового ответа в тот же пузырь (режим «Агент»)."""
        chunk = str(chunk or "")
        widget = self.text_widget
        if not chunk or widget is None:
            return
        try:
            if not widget.winfo_exists():
                return
            # Позицию проверяем до дописывания текста, иначе доля уже уедет.
            self.panel._clear_follow_if_at_bottom()
            widget.configure(state="normal")
            widget.insert("end-1c", chunk)
            widget.configure(state="disabled")
            widget._fitted_width = None
        except tk.TclError:
            return
        try:
            self.panel.after_idle(lambda w=widget: self.panel._fit_bubble(w))
            self.panel.after_idle(self.panel._scroll_to_bottom)
        except tk.TclError:
            pass

    def finish_stream(self):
        """Поток закончился: разметить markdown и пересчитать высоту."""
        widget = self.text_widget
        if widget is None or self.user or self.kind == "system":
            return
        try:
            ai_hud.apply_markdown(widget, self.panel._scale)
            widget._fitted_width = None
            self.panel._fit_bubble(widget)
        except (tk.TclError, AttributeError):
            pass

    def get_text(self):
        try:
            return self.text_widget.get("1.0", "end-1c")
        except (AttributeError, tk.TclError):
            return ""


class _ModeSwitch(tk.Frame):
    """Сегменты «ЧАТ | АГЕНТ» в верхней панели.

    Активный сегмент получает неоновую подложку и бордер своего режима,
    неактивный остаётся приглушённым — как сегмент-контрол в DSH Web.
    """

    def __init__(self, parent, panel, command):
        p = panel.p
        super().__init__(parent, bg=p["panel"], highlightthickness=1,
                         highlightbackground=p["border"])
        self.panel = panel
        self.command = command
        self._buttons = {}
        for key, title in ((MODE_CHAT, "ЧАТ"), (MODE_AGENT, "АГЕНТ")):
            button = tk.Button(
                self, text=title, bd=0, relief="flat", cursor="hand2",
                bg=p["panel"], fg=p["muted"],
                activebackground=p["panel2"], activeforeground=p["text"],
                font=ai_hud.font_head(9, True), padx=panel._px(14),
                pady=panel._px(3), highlightthickness=1,
                highlightbackground=p["border"], takefocus=0,
                command=lambda k=key: self.command(k),
            )
            button.pack(side=tk.LEFT, padx=panel._px(2),
                        pady=panel._px(2))
            self._buttons[key] = button
        self.set_mode(MODE_CHAT)

    def set_mode(self, mode):
        p = self.panel.p
        for key, button in self._buttons.items():
            active = key == mode
            # Активный сегмент — магентовый; цвет режима (циан/магента)
            # остаётся только в данных «Пульта», не в хроме.
            color = p["magenta"]
            try:
                button.configure(
                    bg=(ai_hud.tint(color, 0.18) if active else p["panel"]),
                    fg=(color if active else p["muted"]),
                    activebackground=ai_hud.tint(color, 0.26),
                    activeforeground=p["text"],
                    highlightbackground=(color if active else p["border"]),
                    highlightcolor=(color if active else p["border"]),
                    font=ai_hud.font_head(9, True),
                )
            except tk.TclError:
                pass


class _ToolCard:
    """Компактная карточка вызова инструмента в ленте.

    Слева — иконка по типу инструмента (папка/файл/терминал/глобус), дальше
    название, аргументы одной строкой моно и статус-чип: ВЫПОЛНЯЕТСЯ,
    ГОТОВО или ОШИБКА. Результат показывается отдельной строкой после
    завершения — как в HUD-журнале DSH.
    """

    def __init__(self, panel, name, args=None, phase="start"):
        self.panel = panel
        self.name = str(name or "tool")
        self.phase = phase
        self.finished = False
        self.failed = False
        self.args_text = _short_args(args)
        self._start_title, self._done_title, _icon = _tool_action(self.name)
        self.started_at = time.time()
        p = panel.p
        self.frame = tk.Frame(
            panel.feed_inner, bg=p["panel2"], highlightthickness=1,
            highlightbackground=p["border"])
        self.frame.pack(fill=tk.X, padx=panel._px(26), pady=panel._px(3))

        icon_kind = ai_hud.tool_icon(self.name)
        icon_color = ai_hud.tool_icon_color(self.name)
        self._icon = tk.Canvas(
            self.frame, width=panel._px(28), height=panel._px(28),
            bg=p["panel2"], highlightthickness=0, bd=0, takefocus=0)
        self._icon.pack(side=tk.LEFT, padx=(panel._px(8), panel._px(6)),
                        pady=panel._px(7))
        icons.draw_neon(self._icon, icon_kind, panel._px(14), panel._px(14),
                        size=panel._px(15), color=icon_color)

        body = tk.Frame(self.frame, bg=p["panel2"])
        body.pack(side=tk.LEFT, fill=tk.X, expand=True,
                  padx=(0, panel._px(9)), pady=panel._px(5))

        top = tk.Frame(body, bg=p["panel2"])
        top.pack(fill=tk.X)
        self.title_label = tk.Label(
            top, text=self._start_title, bg=p["panel2"], fg=p["text"],
            font=ai_hud.font_text(9, True), anchor="w")
        self.title_label.pack(side=tk.LEFT)
        self.status_chip = ai_hud.Chip(
            top, panel._scale, "ВЫПОЛНЯЕТСЯ", fg=p["amber"],
            bg=ai_hud.tint(p["amber"], 0.12),
            border=ai_hud.mix(p["amber"], p["panel2"], 0.45),
            font=ai_hud.font_mono(7, True), padx=6, pady=1)
        self.status_chip.pack(side=tk.RIGHT)
        self.status_label = self.status_chip.label
        self.time_label = tk.Label(
            top, text=_bubble_clock(self.started_at), bg=p["panel2"],
            fg=p["dim"], font=ai_hud.font_mono(7), anchor="e")
        self.time_label.pack(side=tk.RIGHT, padx=(0, panel._px(8)))

        name_row = tk.Frame(body, bg=p["panel2"])
        name_row.pack(fill=tk.X, pady=(panel._px(1), 0))
        self.name_label = tk.Label(
            name_row, text=self.name, bg=p["panel2"], fg=icon_color,
            font=ai_hud.font_mono(8), anchor="w")
        self.name_label.pack(side=tk.LEFT)
        self.args_label = tk.Label(
            body, text=("Аргументы: " + self.args_text) if self.args_text
            else "Без аргументов",
            bg=p["panel2"], fg=p["muted"], font=ai_hud.font_mono(8),
            anchor="w", justify="left")
        self.args_label.pack(fill=tk.X)
        self.result_label = tk.Label(
            body, text="", bg=p["panel2"], fg=p["lime"],
            font=ai_hud.font_mono(8), anchor="w", justify="left")
        self.result_label.pack(fill=tk.X)
        self.result_label.pack_forget()

    def finish(self, result=None, error=False):
        """Инструмент завершился: статус, цвет и краткий результат."""
        self.finished = True
        self.failed = bool(error)
        p = self.panel.p
        color = p["red"] if error else p["lime"]
        try:
            self.title_label.configure(
                text=self._tool_title_done() if not error else "Инструмент не выполнился")
            self.status_chip.set_text("ОШИБКА" if error else "ГОТОВО", color)
            self.status_chip.set_colors(
                border=ai_hud.mix(color, p["panel2"], 0.45),
                bg=ai_hud.tint(color, 0.10))
            self.frame.configure(
                highlightbackground=(p["red"] if error else p["border"]))
            text = _one_line(result, 110)
            if not text:
                text = "Ошибка" if error else "Готово"
            self.result_label.configure(
                text=("Ошибка: " + text) if error else ("Результат: " + text),
                fg=color)
            self.result_label.pack(fill=tk.X)
        except tk.TclError:
            pass
        self.panel._schedule_feed_scroll()

    def _tool_title_done(self):
        _start, done, _icon = _tool_action(self.name)
        return done


class _ApprovalDialog(tk.Toplevel):
    """Подтверждение действия агента в HUD-стиле.

    Панель с уголками, чип инструмента, аргументы одной моно-строкой (с
    обрезкой «…»), причина и предупреждение о работе вне рабочей папки.
    Три кнопки: РАЗРЕШИТЬ (lime), НА СЕГОДНЯ (cyan), ЗАПРЕТИТЬ (red).
    ``Esc`` — запретить, ``Enter`` — разрешить. Окно тёмное целиком, включая
    заголовок и поля; обратного отсчёта нет — подтверждение ждёт сколько нужно.
    """

    def __init__(self, panel, request, on_choice):
        super().__init__(panel)
        self.panel = panel
        self.p = panel.p
        self._on_choice = on_choice
        self._closed = False
        self._scale = panel._scale
        request = request if isinstance(request, dict) else {}
        self.request = request
        self.tool = str(request.get("tool") or request.get("name")
                        or request.get("tool_name") or "tool")
        self.reason = str(request.get("reason") or request.get("why") or "").strip()
        args = (request.get("args") or request.get("arguments")
                or request.get("input") or request.get("parameters") or "")
        self.args_text = _short_args(args, 64) if args else ""
        self.outside = self._outside(request)

        self.title("Разрешить действие? — DeepSeek Harness")
        self.configure(bg=self.p["bg"])
        try:
            self.transient(panel.winfo_toplevel())
        except tk.TclError:
            pass
        self.protocol("WM_DELETE_WINDOW", lambda: self.choose("reject"))
        # Esc = запретить, Enter = разрешить. Привязки — на само окно, поэтому
        # работают и когда фокус на любой из кнопок-канвасов.
        self.bind("<Escape>", lambda _e: self.choose("reject"))
        self.bind("<Return>", lambda _e: self.choose("once"))
        self.bind("<KP_Enter>", lambda _e: self.choose("once"))
        self._build()
        self.update_idletasks()
        width = max(self._px(540), self.winfo_reqwidth())
        height = max(self._px(360), self.winfo_reqheight())
        try:
            screen_w = self.winfo_screenwidth()
            screen_h = self.winfo_screenheight()
            width = min(width, int(screen_w * 0.92))
            height = min(height, int(screen_h * 0.9))
            x = max(0, panel.winfo_rootx() + (panel.winfo_width() - width) // 2)
            y = max(0, panel.winfo_rooty() + (panel.winfo_height() - height) // 3)
        except tk.TclError:
            x = y = 0
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.minsize(min(width, self._px(480)), min(height, self._px(320)))
        try:
            schedule_dark_titlebar(self, dark=True, caption_color=self.p["bg"],
                                   text_color=self.p["text"],
                                   border_color=self.p["border"])
        except Exception:
            pass
        try:
            self.grab_set()
            self.focus_force()
        except tk.TclError:
            pass
        self.bind("<Destroy>", self._on_destroy, add="+")

    # ------------------------------------------------------------- размеры
    def _px(self, value):
        return max(1, int(round(value * self._scale)))

    def _font(self, size, bold=False):
        return ((self.panel._family, size, "bold") if bold
                else (self.panel._family, size))

    def _label(self, parent, text, size=9, color=None, bold=False, **kwargs):
        return tk.Label(parent, text=text, bg=kwargs.pop("bg", self.p["panel"]),
                        fg=color or self.p["muted"],
                        font=self._font(size, bold),
                        anchor=kwargs.pop("anchor", "w"),
                        justify=kwargs.pop("justify", "left"), **kwargs)

    def _outside(self, request):
        """Работает ли действие за пределами рабочей папки."""
        for key in ("outside", "outside_workspace", "files_outside", "external"):
            if key in request:
                return bool(request[key])
        text = str(request.get("reason") or "").lower()
        return any(word in text for word in
                   ("вне рабоч", "за пределами", "вне папк", "outside", "external"))

    # ---------------------------------------------------------------- вид
    def _build(self):
        p = self.p
        self.panel_frame = ai_hud.HudPanel(
            self, self._scale, bg=p["panel"], border=p["border"],
            brackets=True)
        self.panel_frame.pack(fill=tk.BOTH, expand=True,
                              padx=self._px(10), pady=self._px(10))
        body = tk.Frame(self.panel_frame.content, bg=p["panel"])
        body.pack(fill=tk.BOTH, expand=True,
                  padx=self._px(16), pady=self._px(12))
        body.grid_columnconfigure(0, weight=1)

        # ---- заголовок
        self.heading = tk.Label(
            body, text="РАЗРЕШИТЬ ДЕЙСТВИЕ?", bg=p["panel"], fg=p["text"],
            font=ai_hud.font_head(15), anchor="w")
        self.heading.grid(row=0, column=0, sticky="w")
        # Совместимость: раньше заголовок назывался title_label.
        self.title_label = self.heading
        self._label(body, "DeepSeek Harness хочет выполнить:",
                    size=8, color=p["dim"]).grid(
                        row=1, column=0, sticky="w", pady=(self._px(2), 0))

        # ---- инструмент: чип + иконка
        tool_row = tk.Frame(body, bg=p["panel"])
        tool_row.grid(row=2, column=0, sticky="ew", pady=(self._px(9), 0))
        icon_canvas = tk.Canvas(tool_row, width=self._px(20),
                                height=self._px(20), bg=p["panel"],
                                highlightthickness=0, bd=0)
        icon_canvas.pack(side=tk.LEFT, padx=(0, self._px(7)))
        icons.draw_neon(icon_canvas, ai_hud.tool_icon(self.tool),
                        self._px(10), self._px(10), size=self._px(13),
                        color=p["magenta"])
        self.tool_chip = ai_hud.Chip(
            tool_row, self._scale, self.tool, fg=p["magenta"],
            bg=ai_hud.tint(p["magenta"], 0.12),
            border=ai_hud.mix(p["magenta"], p["panel"], 0.45),
            font=ai_hud.font_mono(9, True), padx=9, pady=3)
        self.tool_chip.pack(side=tk.LEFT)
        # Совместимость с прежними тестами: tool_label — подпись чипа.
        self.tool_label = self.tool_chip.label

        # ---- аргументы одной моно-строкой (обрезаны «…»)
        self._label(body, "АРГУМЕНТЫ", size=7, color=p["dim"], bold=True).grid(
            row=3, column=0, sticky="w", pady=(self._px(9), self._px(2)))
        self.args_label = tk.Label(
            body, text=("Аргументы: " + self.args_text) if self.args_text
            else "Аргументы: —",
            bg=p["panel2"], fg=p["text"], font=ai_hud.font_mono(9),
            anchor="w", justify="left",
            padx=self._px(9), pady=self._px(6), highlightthickness=1,
            highlightbackground=p["border"], bd=0)
        self.args_label.grid(row=4, column=0, sticky="ew")

        # ---- причина
        self._label(body, "ПРИЧИНА", size=7, color=p["dim"], bold=True).grid(
            row=5, column=0, sticky="w", pady=(self._px(9), self._px(2)))
        self.reason_label = self._label(
            body, self.reason or "Причина не указана.", size=9,
            color=p["text"], wraplength=self._px(470))
        self.reason_label.grid(row=6, column=0, sticky="w")

        # ---- предупреждение о доступе вне рабочей папки
        scope = tk.Frame(body, bg=p["panel"])
        scope.grid(row=7, column=0, sticky="ew", pady=(self._px(9), 0))
        self.scope_box = tk.Canvas(
            scope, width=self._px(16), height=self._px(16),
            bg=p["panel"], highlightthickness=0, bd=0)
        self.scope_box.pack(side=tk.LEFT, anchor="n", pady=self._px(1))
        self._draw_scope_box()
        scope_text = tk.Frame(scope, bg=p["panel"])
        scope_text.pack(side=tk.LEFT, fill=tk.X, expand=True,
                        padx=(self._px(8), 0))
        self.scope_label = tk.Label(
            scope_text, text="Доступ к файлам вне рабочей папки",
            bg=p["panel"], fg=(p["amber"] if self.outside else p["muted"]),
            font=ai_hud.font_text(9, True), anchor="w")
        self.scope_label.pack(anchor="w")
        self.scope_hint = self._label(
            scope_text,
            ("Инструмент может читать и менять файлы за пределами выбранной папки."
             if self.outside else
             "Инструмент работает внутри выбранной рабочей папки."),
            size=8, color=p["dim"], wraplength=self._px(440))
        self.scope_hint.pack(anchor="w")

        # ---- кнопки: разрешить / на сегодня / запретить
        actions = tk.Frame(body, bg=p["panel"])
        actions.grid(row=8, column=0, sticky="ew", pady=(self._px(13), 0))
        self.btn_allow = ai_hud.HudButton(
            actions, self._scale, "РАЗРЕШИТЬ", lambda: self.choose("once"),
            variant="primary", accent=p["lime"], height=self._px(34),
            padx=14, font=ai_hud.font_mono(9, True), bg=p["panel"])
        self.btn_allow.pack(side=tk.LEFT)
        self.btn_once = self.btn_allow
        self.btn_today = ai_hud.HudButton(
            actions, self._scale, "НА СЕГОДНЯ", lambda: self.choose("today"),
            variant="ghost", accent=p["cyan"], height=self._px(34),
            padx=12, font=ai_hud.font_mono(9, True), fg=p["cyan"],
            bg=p["panel"])
        self.btn_today.pack(side=tk.LEFT, padx=(self._px(7), 0))
        self.btn_reject = ai_hud.HudButton(
            actions, self._scale, "ЗАПРЕТИТЬ", lambda: self.choose("reject"),
            variant="danger", height=self._px(34), padx=12,
            font=ai_hud.font_mono(9, True), bg=p["panel"])
        self.btn_reject.pack(side=tk.RIGHT)
        self._label(actions, "Esc — запретить · Enter — разрешить",
                    size=7, color=p["dim"]).pack(side=tk.RIGHT,
                                                  padx=(0, self._px(9)))

    def _draw_scope_box(self):
        p = self.p
        size = self._px(14)
        try:
            self.scope_box.delete("all")
            self.scope_box.create_rectangle(
                1, 1, size, size,
                outline=(p["amber"] if self.outside else p["border"]),
                fill=(ai_hud.tint(p["amber"], 0.18)
                      if self.outside else p["panel2"]))
            if self.outside:
                self.scope_box.create_line(
                    self._px(3), self._px(8), self._px(6), self._px(11),
                    self._px(12), self._px(4),
                    fill=p["amber"], width=max(1, self._px(1)))
        except tk.TclError:
            pass

    # ------------------------------------------------------------- ответ
    def choose(self, answer):
        """Зафиксировать ответ (``once``/``today``/``reject``) и закрыть окно."""
        answer = answer if answer in ("once", "today", "reject") else "reject"
        if self._closed:
            return
        self._closed = True
        callback = self._on_choice
        try:
            self.grab_release()
        except tk.TclError:
            pass
        try:
            self.destroy()
        except tk.TclError:
            pass
        if callback is not None:
            try:
                callback(answer, self.tool)
            except Exception:
                pass

    def abort(self):
        """Закрыть без ответа (окно панели уничтожается)."""
        self._closed = True
        try:
            self.grab_release()
        except tk.TclError:
            pass
        try:
            self.destroy()
        except tk.TclError:
            pass

    def _on_destroy(self, event):
        if event.widget is self:
            self._closed = True


def _short_args(args, limit=90):
    """Аргументы инструмента в одну короткую строку для карточки."""
    return _one_line(args, limit)


class _Wordmark(tk.Frame):
    """Вордмарк ``ECO BURO AI``: обычное начертание + крупный градиентный AI.

    Tk не умеет градиент в тексте, поэтому ``AI`` рисуется на Canvas по
    буквам: ``A`` ближе к циану, ``I`` — к магенте, а вокруг каждой буквы
    лежат приглушённые копии-ореолы. Это дешёвая имитация свечения без
    Pillow и без реального blur.
    """

    ECO_TEXT = "ECO BURO"
    AI_TEXT = "AI"

    def __init__(self, parent, scale=1.0, bg=ai_hud.PANEL):
        super().__init__(parent, bg=bg)
        self.scale = max(0.75, float(scale or 1.0))
        self._bg = bg
        self.eco_size = 13
        self.ai_size = 18                     # на 5 pt крупнее «ECO BURO»
        self.eco_font = ai_hud.font_text(self.eco_size, False)
        self.ai_font = ai_hud.font_head(self.ai_size, True)
        self.ai_colors = (ai_hud.CYAN, ai_hud.MAGENTA)
        self.eco_label = tk.Label(
            self, text=self.ECO_TEXT, bg=bg, fg=ai_hud.TEXT,
            font=self.eco_font, anchor="w", bd=0)
        self.eco_label.pack(side=tk.LEFT, padx=(0, self._px(7)))
        self.ai_canvas = tk.Canvas(
            self, bg=bg, highlightthickness=0, bd=0, takefocus=0)
        self.ai_canvas.pack(side=tk.LEFT)
        self._draw_ai()

    def _px(self, value):
        return max(1, int(round(value * self.scale)))

    def _draw_ai(self):
        try:
            font = tkfont.Font(font=self.ai_font)
        except (tk.TclError, TypeError):
            font = None
        heights = []
        if font is not None:
            try:
                heights.append(int(font.metrics("linespace")))
            except tk.TclError:
                pass
        height = max(self._px(24), (heights[0] if heights else self._px(24)))
        widths = []
        for char in self.AI_TEXT:
            try:
                widths.append(int(font.measure(char)) if font is not None else 14)
            except tk.TclError:
                widths.append(14)
        width = max(self._px(18), sum(widths) + self._px(4))
        try:
            self.ai_canvas.configure(width=width, height=height)
            self.ai_canvas.delete("all")
            total = self.AI_TEXT or "AI"
            x = self._px(1)
            for index, char in enumerate(total):
                if len(total) > 1:
                    t = index / float(len(total) - 1)
                else:
                    t = 0.5
                color = ai_hud.mix(self.ai_colors[0], self.ai_colors[1], t)
                # Ореол: те же буквы на ±1 px и приглушённые к фону.
                halo = ai_hud.mix(self._bg, color, 0.35)
                for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                    self.ai_canvas.create_text(
                        x + dx, height / 2 + dy, text=char, anchor="w",
                        font=self.ai_font, fill=halo, tags="ai_glow")
                self.ai_canvas.create_text(
                    x, height / 2, text=char, anchor="w",
                    font=self.ai_font, fill=color, tags="ai_char")
                x += widths[index]
            # Тонкая световая линия под AI — «лёгкая подсветка» без blur.
            self.ai_canvas.create_line(
                self._px(1), height - self._px(1), x, height - self._px(1),
                fill=ai_hud.mix(ai_hud.MAGENTA, ai_hud.PANEL, 0.45),
                tags="ai_glow", width=1)
        except tk.TclError:
            pass

    def drawn_colors(self):
        """Цвета букв на Canvas — для тестов формата вордмарка."""
        try:
            return [self.ai_canvas.itemcget(item, "fill")
                    for item in self.ai_canvas.find_withtag("ai_char")]
        except tk.TclError:
            return []


class AiChatPanel(tk.Frame):
    """Окно «AI-ассистент» в стиле тёмного киберпанк-HUD.

    Каркас: верхняя панель 56 px, левый рейл сессий 232 px, центральная
    лента с композером, правый инспектор «Пульт» 264 px и статус-строка
    24 px. Вся логика чата (движок DSH, история, вложения, подтверждения,
    прокрутка) осталась прежней — перерисован только слой представления.
    """

    WIDTH, HEIGHT = 1120, 780
    MIN_WIDTH, MIN_HEIGHT = 980, 680

    def __init__(self, parent, p, session, on_back, client=None, *,
                 config=None, engine_factory=None, mode=None, mode_file=None,
                 workspace=None, home_dir=None, store_dir=None,
                 store_path=None, login=None, settings_opener=None):
        # Окно живёт в собственной фиксированной HUD-палитре: p приходит из
        # темы приложения, но киберпанк-стиль не должен зависеть от темы.
        super().__init__(parent, bg=HUD["bg"], highlightthickness=0, bd=0)
        self._theme = p
        self.p = HUD
        self.session = session
        self.on_back = on_back
        self.client = client if client is not None else AiClient(session=session)
        self._config = config
        self._engine_factory = engine_factory
        self._mode_file = Path(mode_file) if mode_file is not None else None
        self._home_dir = Path(home_dir) if home_dir is not None else None
        # Явная папка (тесты/скриншоты) важнее сохранённой в конфиге.
        self._workspace_override = Path(workspace) if workspace is not None else None
        # Хранилище чатов: явные пути нужны тестам и скриншотам.
        self._store_dir = Path(store_dir) if store_dir is not None else None
        self._store_path = Path(store_path) if store_path is not None else None
        self._store_login = (str(login) if login
                             else (self._session_login() or ai_store.GUEST_LOGIN))

        try:
            top = parent.winfo_toplevel()
            top.update_idletasks()
            self._scale = max(0.75, min(2.5, float(ui_scale(top))))
        except Exception:
            self._scale = 1.0
        self._family = system_font_family()

        # состояние
        self.ai_state = {}
        self.balance = None
        self.min_charge = 500
        self.rub_per_million = 150
        self.blocked = False
        self.busy = False
        self._started = False
        self._closed = False
        self._history = []
        self._bubbles = []
        self._bubble_objects = []
        # Пользователь сам прокрутил ленту вверх: автоскролл новых сообщений
        # не должен возвращать его вниз, даже если до низа меньше 5 %.
        self._feed_user_scrolled = False
        self._q = queue.Queue()
        self._job = None
        self._pending = 0
        self._typing_job = None
        self._typing_dots = 0
        self._resize_job = None
        self._notice_job = None
        self._awaiting_user = False
        self._topup_dialog = None
        self._grid_job = None
        self._grid_size = (0, 0)
        self._geometry_job = None
        self._window_fitted = False
        self._inspector_open = True
        self._inspector_job = None

        # ---- пункт 6: drag & drop файлов в ленту и композер
        # DnD включается только на TkinterDnD-корне: на обычном Tk методы
        # tkdnd недоступны, и окно продолжает работать без перетаскивания.
        self._dnd_available = False
        self._dnd_installed = False
        self._dnd_types = (DND_FILES_TYPE,)
        self._dnd_bound = set()
        self._drop_active = False

        # ---- пункт 7: панель «Активность» и лимит шагов
        # Счётчик шагов живёт в пределах сессии (чата): при переключении чата
        # он обнуляется. ``_step_limit_base`` — значение из конфига,
        # ``_agent_step_limit`` — текущий лимит (после «Продолжить» растёт).
        self._activity_open = True
        self._step_limit_base = AGENT_STEP_LIMIT
        self._agent_step_limit = AGENT_STEP_LIMIT
        self._agent_steps = 0
        self._agent_limit_hit = False
        self._activity_steps = []
        self._activity_running = 0
        self._activity_current = ""
        self._activity_phase = "idle"
        self._activity_subagent = None
        self._step_limit_row = None
        self.btn_limit_continue = None
        self.btn_limit_stop = None
        self._activity_job = None

        # ---- оценка стоимости до отправки (дополнение к плану)
        self._cost_job = None
        self._cost_text = ""

        # ---- скан-линии и анимации (пункт 4 плана)
        # Скан-линии включены по умолчанию; состояние живёт в конфиге
        # ``ai_scanlines``. Пульсация точки «Думает…» уважает ``anim_level``:
        # при выключенных анимациях точка статична.
        self._scanlines = True
        self.scanlines_enabled = True
        self._animations = True
        if self._config is not None:
            try:
                self._scanlines = bool(self._config.get("ai_scanlines", True))
                level = str(self._config.get("anim_level", "full") or "full")
                self._animations = (level != "off"
                                    and bool(self._config.get("animations", True)))
            except Exception:
                self._scanlines = True
                self._animations = True
        self.scanlines_enabled = bool(self._scanlines)
        self.animations_enabled = bool(self._animations)
        self._pulse_job = None
        self._pulse_step = 0
        self._pulse_active = False

        # ---- показатели инспектора «Пульт»
        # За ход: вход/выход берём из usage движка, «списано» — по разнице
        # баланса до/после (AiClient.state() после хода). За сессию копим.
        self._turn_usage = {"in": 0, "out": 0, "charged": 0,
                            "tokens": 0, "seconds": 0.0}
        self._session_usage = {"in": 0, "out": 0, "charged": 0}
        self._balance_before_turn = None
        self._turn_started = None
        self._turn_pending_state = False
        self._tool_stats = {}
        self._approvals = {"date": time.strftime("%d.%m.%Y"),
                           "allowed": 0, "denied": 0, "today": 0,
                           "last": ""}
        self._online = False
        self._state_latency_ms = None
        self._submit_times = {}
        # Рантайм DSH считается живым, пока движок не пожаловался.
        self._runtime_state = "OK"

        # ---- «Глубокое мышление» и выбор модели (пункт 8 плана)
        # _thinking_pref — выбор пользователя (сохраняется), _thinking —
        # фактическое состояние с учётом запрета администратора.
        self._thinking_pref = None
        self._thinking = False
        self._thinking_allowed = False
        self._thinking_locked_logged = False
        self._models = []
        self._selected_model = ""
        self._model_buttons = []
        self._insp_model_single = None

        # ---- диагностика сети и fallback без потока (пункт 2 плана)
        self._diag_report = None
        self._diag_busy = False
        self._last_chat_messages = None
        self._agent_retry_fallback = False

        # ---- режим «Агент»: движок, очередь событий, подтверждения
        self._mode = MODE_CHAT
        self._agent_q = queue.Queue()
        self._agent_job = None
        self._agent_ui_job = None
        # Фаза статуса и часы хода: «Думает… 0:37», «Перезапускаю движок…».
        self._agent_phase = "idle"
        self._agent_started_at = None
        self._agent_last_event = None
        self._agent_slow = False
        self._agent_tick_job = None
        self._agent_stop_thread = None
        self._engine = None
        self._engine_ready = False
        self._engine_errors = 0
        self._agent_busy = False
        self._agent_stopping = False
        self._agent_cancelled = False
        self._agent_text_widget = None
        self._agent_streamed = False
        self._agent_greeted = False
        self._tool_cards = []
        self._approval_dialog = None
        self._pending_approvals = []
        self._last_prompt = ""

        # ---- вложения и список чатов
        self._pending_attachments = []
        self._attachment_chip_labels = []
        self._chat_rows = []
        self._inflight_chat_id = None
        self._store = {}
        # ---- превью картинок (п. 7): кэш PhotoImage по пути и карта
        # «имя файла → путь» для сообщений, отправленных в этой сессии.
        # В историю путь не пишется (приватность), поэтому после перезапуска
        # окна картинка снова показывается строкой-чипом.
        self._thumb_cache = {}
        self._attachment_paths = {}
        # ---- поиск (п. 4) и меню экспорта (п. 3)
        self._search_open = False
        self._search_results = []
        self._search_index = -1
        self._export_menu = None
        self._export_menu_items = {}
        self._export_bindings = []
        self._hotkeys_dialog = None
        self._settings_opener = settings_opener
        self._last_export = None
        # Прокрутка: отложенное сохранение позиции ленты, точечные привязки
        # колеса и скроллбар списка чатов, который виден только при
        # переполнении.
        self._scroll_job = None
        self._restore_jobs = []
        self._chat_scroll_visible = True
        self._wheel_bindings = []
        self._wheel_bound = set()
        self._chat_menu = None
        self._menu_bindings = []
        self._last_revealed_chat = None

        # ---- режим по умолчанию и хранилище
        stored = self._read_mode_state()
        # Свёрнутость панели «Активность» и лимит шагов — из конфига/ai_mode.
        saved_activity = stored.get("activity_open")
        if saved_activity is not None:
            self._activity_open = bool(saved_activity)
        try:
            saved_limit = int(stored.get("step_limit") or AGENT_STEP_LIMIT)
        except (TypeError, ValueError):
            saved_limit = AGENT_STEP_LIMIT
        self._step_limit_base = max(1, saved_limit)
        self._agent_step_limit = self._step_limit_base
        # Выбор мышления/модели переживает перезапуск окна. None у мышления —
        # «пользователь ещё не выбирал», тогда берём серверный default.
        saved_thinking = stored.get("thinking")
        self._thinking_pref = (bool(saved_thinking)
                               if isinstance(saved_thinking, bool) else None)
        self._selected_model = str(stored.get("model") or "").strip()
        stored_mode = str(stored.get("mode") or MODE_CHAT)
        requested_mode = (mode if mode in MODES
                          else (stored_mode if stored_mode in MODES else MODE_CHAT))
        store_target = self._store_path
        if store_target is None and self._store_dir is not None:
            store_target = self._store_dir / f"{ai_store.sanitize_login(self._store_login)}.json"
        self._store = ai_store.load(self._store_login, path=store_target)
        # Состояние «Пульта» переживает перезапуск окна (и режима).
        saved_inspector = stored.get("inspector_open")
        self._inspector_open = (True if saved_inspector is None
                                else bool(saved_inspector))
        if not self._store.get("chats"):
            # Новый пользователь: чат создаём в памяти, файл появится при
            # первом сохранении (открытие окна не должно писать на диск).
            ai_store.new_chat(self._store, requested_mode)
        chat = ai_store.get_chat(self._store)
        if mode in MODES:
            self._initial_mode = mode
            if chat is not None and chat.get("mode") != mode:
                chat["mode"] = mode
        else:
            self._initial_mode = (str(chat.get("mode"))
                                  if chat is not None else requested_mode)
            if self._initial_mode not in MODES:
                self._initial_mode = requested_mode

        if self._workspace_override is not None:
            self._workspace = self._workspace_override
        else:
            saved_workspace = str(stored.get("workspace") or "").strip()
            self._workspace = (Path(saved_workspace).expanduser()
                               if saved_workspace else self._default_workspace())

        # Счётчик подтверждений «за сегодня» переживает перезапуск окна.
        saved_approvals = stored.get("approvals")
        if isinstance(saved_approvals, dict):
            today = time.strftime("%d.%m.%Y")
            if str(saved_approvals.get("date") or "") == today:
                for key in ("allowed", "denied", "today"):
                    try:
                        self._approvals[key] = int(saved_approvals.get(key) or 0)
                    except (TypeError, ValueError):
                        pass
                self._approvals["date"] = today
                self._approvals["last"] = str(saved_approvals.get("last") or "")

        self._build()
        # Список чатов нарисует start() — второй проход здесь только тормозит.
        self._render_pending_attachments()
        self._apply_mode(self._initial_mode, save=False)
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._install_hotkeys()
        # Хаб тоже вызывает start(); повторный вызов безопасен.
        self.start()

    # ------------------------------------------------------- горячие клавиши
    def _install_hotkeys(self):
        """Развесить сочетания на окно и поле ввода (пункт 10 плана).

        ``bind_all`` не годится: у Text уже есть свои <Control-k>/<Control-f>
        (удалить строку, сдвинуть курсор), поэтому поле перехватывает клавишу
        первым, а окно — всё остальное. Обработчики возвращают ``"break"``,
        чтобы классовая привязка Text не сработала второй раз.
        """
        self._hotkey_window = self.winfo_toplevel()
        self._hotkey_ids = []
        bindings = (
            (("<Control-k>", "<Control-K>"), self._on_new_chat_hotkey),
            (("<Control-f>", "<Control-F>"), self._on_search_hotkey),
            (("<Control-Return>", "<Control-KP_Enter>"), self._on_send_hotkey),
            (("<Escape>",), self._on_escape_hotkey),
            (("<Control-Shift-P>", "<Control-Shift-p>"),
             self._on_inspector_hotkey),
            (("<Control-comma>",), self._on_settings_hotkey),
        )
        for sequences, handler in bindings:
            for sequence in sequences:
                for widget in (self._hotkey_window, self.input):
                    try:
                        funcid = widget.bind(sequence, handler, add="+")
                    except (tk.TclError, AttributeError):
                        continue
                    self._hotkey_ids.append((widget, sequence, funcid))

    def _own_window_event(self, event):
        """Событие пришло из этого окна, а не из диалога пополнения/справки."""
        try:
            widget = getattr(event, "widget", None)
            if widget is not None:
                return widget.winfo_toplevel() is self.winfo_toplevel()
        except (tk.TclError, AttributeError):
            pass
        return True

    def _on_new_chat_hotkey(self, event=None):
        """Ctrl+K: новый чат в активном режиме (только в своём окне)."""
        if not self._own_window_event(event):
            return None
        self.new_chat()
        return "break"

    def _on_search_hotkey(self, event=None):
        """Ctrl+F: открыть (или закрыть) строку поиска по чатам и ленте."""
        if not self._own_window_event(event):
            return None
        if self._search_open:
            self._close_search()
        else:
            self.open_search()
        return "break"

    def _on_send_hotkey(self, event=None):
        """Ctrl+Enter: отправить, не дожидаясь Enter (в поле ввода тоже)."""
        if not self._own_window_event(event):
            return None
        if self._closed or self._agent_busy or self.busy or self.blocked:
            return "break"
        self.send()
        return "break"

    def _on_escape_hotkey(self, event=None):
        """Esc: стоп → закрыть поиск → закрыть меню (в этом порядке).

        Меню и поиск закрываются раньше остановки: если человек что-то
        искал во время хода, Esc должен сначала убрать подсказку, а не
        прервать ответ. Диалоги (подтверждение, справка) сюда не попадают:
        у них своя привязка Esc и своё окно.
        """
        if not self._own_window_event(event):
            return None
        if self._chat_menu is not None:
            self._close_chat_menu()
            return "break"
        if self._export_menu is not None:
            self._close_export_menu()
            return "break"
        if self._search_open:
            self._close_search()
            return "break"
        if self._agent_busy:
            self.stop_agent()
            return "break"
        if self._hotkeys_dialog is not None:
            self._close_hotkeys()
            return "break"
        return None

    def _on_inspector_hotkey(self, event=None):
        """Ctrl+Shift+P: свернуть/развернуть «Пульт»."""
        if not self._own_window_event(event):
            return None
        self.toggle_inspector()
        return "break"

    def _on_settings_hotkey(self, event=None):
        """Ctrl+,: настройки AI (или заглушка с тостом, если их ещё нет)."""
        if not self._own_window_event(event):
            return None
        self.open_ai_settings()
        return "break"

    def open_ai_settings(self):
        """Открыть настройки AI или честно сказать, что их пока нет.

        Хаб не передаёт окно настроек в панель, поэтому по умолчанию это
        заглушка: тост и развёрнутый «Пульт» — там живут все настройки AI.
        Тесты/будущие экраны могут передать ``settings_opener``.
        """
        opener = getattr(self, "_settings_opener", None)
        if callable(opener):
            try:
                opener()
                return True
            except Exception:
                pass
        self.set_inspector_open(True)
        self._flash_notice(SETTINGS_STUB_TEXT, self.p["amber"])
        return False

    # --------------------------------------------------- справка «?» (п. 10)
    def open_hotkeys(self):
        """Открыть HUD-справку со всеми горячими клавишами."""
        if self._closed:
            return None
        dialog = getattr(self, "_hotkeys_dialog", None)
        if dialog is not None:
            try:
                if dialog.winfo_exists():
                    dialog.lift()
                    dialog.focus_force()
                    return dialog
            except tk.TclError:
                pass
            self._hotkeys_dialog = None
        self._hotkeys_dialog = _HotkeysDialog(self)
        return self._hotkeys_dialog

    def _close_hotkeys(self):
        """Закрыть справку (Esc, крестик, закрытие окна чата)."""
        dialog, self._hotkeys_dialog = getattr(self, "_hotkeys_dialog", None), None
        if dialog is None:
            return None
        try:
            dialog.close()
        except Exception:              # noqa: BLE001 - закрытие не должно падать
            pass
        return None

    # ------------------------------------------------------------- размеры
    def _px(self, value):
        return max(1, int(round(value * self._scale)))

    def _font(self, size, bold=False):
        return ((self._family, size, "bold") if bold
                else (self._family, size))

    def _mono(self, size=8, bold=False):
        return ai_hud.font_mono(size, bold)

    def _head(self, size=12, bold=True):
        return ai_hud.font_head(size, bold)

    def _ghost(self, parent, text, command, bg=None, size=9, padx=10, pady=6,
               fg=None):
        """Плоская ghost-кнопка HUD (совместимость со старыми вызовами)."""
        return ai_hud.HudButton(
            parent, self._scale, text, command, variant="ghost",
            height=self._px(pady * 2 + size + 8), padx=padx,
            font=self._mono(size, True), fg=fg, bg=bg or self.p["panel"])

    # ---------------------------------------------------------------- вид
    def _build(self):
        """Собрать каркас: топбар, рейл, лента, композер, пульт, статус."""
        p = self.p
        self.configure(bg=p["bg"])
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_topbar()

        body = tk.Frame(self, bg=p["bg"])
        body.grid(row=1, column=0, sticky="nsew")
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(1, weight=1)
        self.body = body

        self.sidebar = self._build_sidebar(body)

        center = tk.Frame(body, bg=p["bg"])
        center.grid(row=0, column=1, sticky="nsew")
        center.grid_rowconfigure(1, weight=1)          # тянется лента
        center.grid_columnconfigure(0, weight=1)
        center.bind("<Configure>", self._on_center_configure, add="+")
        self.center = center

        self._build_banner(center)
        self._build_fallback_banner(center)
        self._build_feed(center)
        # Строка поиска — оверлей поверх ленты (п. 4): кладём её в holder,
        # чтобы она не отнимала высоту у сообщений и не ломала раскладку.
        self._build_search()

        # Строка «Отпустите, чтобы прикрепить» — только пока файл тащат над
        # окном; в обычном состоянии скрыта и места не занимает.
        self.drop_hint = tk.Label(
            center, text=DROP_HINT_TEXT, bg=p["bg"], fg=p["cyan"],
            font=self._mono(8, True), anchor="w")
        self.drop_hint.grid(row=2, column=0, sticky="ew", padx=self._px(24),
                            pady=(self._px(2), 0))
        self.drop_hint.grid_remove()

        # Панель «Активность» — между лентой и композером (пункт 7).
        self._build_activity(center)

        # «Печатает…»: тонкая строка между лентой и композером.
        self.typing = tk.Label(
            center, text="Печатает…", bg=p["bg"], fg=p["cyan"],
            font=self._mono(8), anchor="w")
        self.typing.grid(row=4, column=0, sticky="w", padx=self._px(24),
                         pady=(self._px(1), 0))
        self.typing.grid_remove()

        self._build_composer(center)

        # Подпись под композером убрана: короткая строка о том, где
        # выполняются инструменты, живёт в «Пульте» (секция ИНСТРУМЕНТЫ).
        self._build_inspector(body)
        self._build_statusbar()
        # Состояние «Пульта» (свёрнут/развёрнут) — из ai_mode.json/конфига.
        self._apply_inspector_open()

        # Колесо мыши — точечно по зонам: лента, список чатов, «Пульт», поле
        # ввода. Никаких bind_all: колесо над одной зоной не двигает другую.
        self._install_wheel()
        self._install_dnd()
        self._sync_feed_scrollbar()
        self._sync_chat_scrollbar()
        self._refresh_inspector()
        self._render_activity()
        self._set_online(False)

    # ------------------------------------------------------------- верхняя панель
    def _build_topbar(self):
        p = self.p
        self.topbar = tk.Frame(self, bg=p["panel"], height=self._px(56),
                               highlightthickness=0, bd=0)
        self.topbar.grid(row=0, column=0, sticky="ew")
        self.topbar.grid_propagate(False)
        self.topbar.grid_columnconfigure(1, weight=1)
        self.topbar.grid_rowconfigure(0, weight=1)

        left = tk.Frame(self.topbar, bg=p["panel"])
        left.grid(row=0, column=0, sticky="w", padx=(self._px(10), 0))

        self.btn_back = ai_hud.HudButton(
            left, self._scale, "←", self._back, variant="subtle",
            width=self._px(26), height=self._px(26),
            font=self._head(11), fg=p["muted"], bg=p["panel"])
        self.btn_back.pack(side=tk.LEFT)

        self._icon = tk.Canvas(left, width=self._px(34), height=self._px(34),
                               bg=p["panel"], highlightthickness=0, bd=0,
                               takefocus=0)
        self._icon.pack(side=tk.LEFT, padx=(self._px(4), self._px(8)))
        icons.draw_neon(self._icon, "shield", self._px(17), self._px(17),
                        size=self._px(21), color=p["cyan"])

        titles = tk.Frame(left, bg=p["panel"])
        titles.pack(side=tk.LEFT)
        # Вордмарк: «ECO BURO» обычным начертанием и крупный AI с градиентом.
        # Строка-подпись под ним убрана — заголовок говорит сам за себя.
        self.wordmark = _Wordmark(titles, self._scale, bg=p["panel"])
        self.wordmark.pack(anchor="w")
        self.title_label = self.wordmark.eco_label
        self.brand_label = self.title_label
        self.ai_label = self.wordmark.ai_canvas

        self.mode_switch = _ModeSwitch(self.topbar, self, self.set_mode)
        self.mode_switch.grid(row=0, column=1)

        right = tk.Frame(self.topbar, bg=p["panel"])
        right.grid(row=0, column=2, sticky="e", padx=(0, self._px(10)))

        self.btn_inspector = ai_hud.HudButton(
            right, self._scale, "ПУЛЬТ ▸", self.toggle_inspector,
            variant="subtle", height=self._px(26),
            font=self._mono(7, True), fg=p["muted"], bg=p["panel"])
        self.btn_inspector.pack(side=tk.RIGHT, padx=(self._px(6), 0))

        # Экспорт переписки (п. 3): меню форматов прямо из шапки.
        self.btn_export = ai_hud.HudButton(
            right, self._scale, "ЭКСПОРТ", self._show_export_menu,
            variant="subtle", height=self._px(26),
            font=self._mono(7, True), fg=p["cyan"], bg=p["panel"])
        self.btn_export.pack(side=tk.RIGHT, padx=(self._px(6), 0))

        # «?» — справка по горячим клавишам (п. 10).
        self.btn_help = ai_hud.HudButton(
            right, self._scale, "?", self.open_hotkeys,
            variant="subtle", width=self._px(24), height=self._px(26),
            font=self._head(9), fg=p["muted"], bg=p["panel"])
        self.btn_help.pack(side=tk.RIGHT, padx=(self._px(4), 0))

        self.btn_topup = ai_hud.HudButton(
            right, self._scale, "ПОПОЛНИТЬ", self.open_topup,
            variant="ghost", height=self._px(28), padx=10,
            font=self._mono(7, True), fg=p["cyan"], bg=p["panel"])
        self.btn_topup.pack(side=tk.RIGHT, padx=(self._px(8), 0))

        # Чип баланса: моно-цифры «1 952 130 t · 3,9 ₽».
        self.balance_chip = ai_hud.Chip(
            right, self._scale, "—", fg=p["text"], bg=p["panel2"],
            border=p["border"], font=self._mono(9), padx=10, pady=4)
        self.balance_chip.pack(side=tk.RIGHT, padx=(self._px(8), 0))
        self.balance_label = self.balance_chip.label

        conn = tk.Frame(right, bg=p["panel"])
        conn.pack(side=tk.RIGHT, padx=(self._px(12), 0))
        self._conn_dot = tk.Canvas(conn, width=self._px(10),
                                   height=self._px(10), bg=p["panel"],
                                   highlightthickness=0, bd=0, takefocus=0)
        self._conn_dot.pack(side=tk.LEFT, padx=(0, self._px(5)))
        ai_hud.draw_dot(self._conn_dot, self._px(5), self._px(5), p["red"],
                        radius=max(2, self._px(2)))
        self.conn_label = tk.Label(
            conn, text="OFFLINE", bg=p["panel"], fg=p["red"],
            font=self._mono(7, True))
        self.conn_label.pack(side=tk.LEFT)

        # Тонкая линия под топбаром — граница панели.
        tk.Frame(self.topbar, bg=p["border"], height=1).place(
            relx=0, rely=1.0, y=-1, relwidth=1)

    # ------------------------------------------------------------------ лента
    def _build_banner(self, center):
        """Баннер блокировки (нулевой баланс, отключённый AI)."""
        p = self.p
        self.banner = tk.Frame(
            center, bg=ai_hud.mix(p["red"], p["panel"], 0.12),
            highlightthickness=1, highlightbackground=p["red"])
        self.banner.grid(row=0, column=0, sticky="ew", padx=self._px(16),
                         pady=(self._px(10), 0))
        self.banner.grid_columnconfigure(0, weight=1)
        self.banner_title = tk.Label(
            self.banner, text="Закончились токены",
            bg=self.banner["bg"], fg=p["red"], font=self._head(10),
            anchor="w")
        self.banner_title.grid(row=0, column=0, sticky="w",
                              padx=(self._px(12), self._px(8)),
                              pady=(self._px(7), 0))
        self.banner_text = tk.Label(
            self.banner, text="", bg=self.banner["bg"], fg=p["muted"],
            font=self._mono(8), anchor="w", justify="left",
            wraplength=self._px(420))
        self.banner_text.grid(row=1, column=0, sticky="w",
                              padx=(self._px(12), self._px(8)),
                              pady=(0, self._px(7)))
        self.banner_topup = ai_hud.HudButton(
            self.banner, self._scale, "ПОПОЛНИТЬ", self.open_topup,
            variant="danger", height=self._px(28), padx=12,
            font=self._mono(8, True), bg=self.banner["bg"])
        self.banner_topup.grid(row=0, column=1, rowspan=2,
                               padx=(self._px(8), self._px(12)),
                               pady=self._px(8))
        self.banner.grid_remove()

    def _build_fallback_banner(self, center):
        """Баннер обрыва: «Соединение прервано…» с кнопкой «Повторить».

        Показывается, когда клиент/движок автоматически повторяет запрос без
        потока. При успехе скрывается, при повторной неудаче остаётся с
        кнопкой ручного повтора.
        """
        p = self.p
        self.fallback_banner = tk.Frame(
            center, bg=ai_hud.mix(p["panel"], p["amber"], 0.16),
            highlightthickness=1, highlightbackground=p["amber"])
        self.fallback_banner.grid(row=0, column=0, sticky="ew",
                                  padx=self._px(16), pady=(self._px(10), 0))
        self.fallback_banner.grid_columnconfigure(0, weight=1)
        self.fallback_title = tk.Label(
            self.fallback_banner, text="СОЕДИНЕНИЕ ПРЕРВАНО",
            bg=self.fallback_banner["bg"], fg=p["amber"],
            font=self._head(10), anchor="w")
        self.fallback_title.grid(row=0, column=0, sticky="w",
                                 padx=(self._px(12), self._px(8)),
                                 pady=(self._px(7), 0))
        self.fallback_text = tk.Label(
            self.fallback_banner, text=FALLBACK_BANNER,
            bg=self.fallback_banner["bg"], fg=p["text"],
            font=self._mono(8), anchor="w", justify="left",
            wraplength=self._px(440))
        self.fallback_text.grid(row=1, column=0, sticky="w",
                                padx=(self._px(12), self._px(8)),
                                pady=(0, self._px(7)))
        self.btn_fallback_retry = ai_hud.HudButton(
            self.fallback_banner, self._scale, "ПОВТОРИТЬ",
            self._retry_after_fallback, variant="primary",
            height=self._px(28), padx=12, font=self._mono(8, True),
            bg=self.fallback_banner["bg"])
        self.btn_fallback_retry.grid(row=0, column=1, rowspan=2,
                                     padx=(self._px(8), self._px(12)),
                                     pady=self._px(8))
        self.fallback_banner.grid_remove()

    def _show_fallback_banner(self, text=None):
        """Показать баннер обрыва (не поверх блокирующего баннера)."""
        if self._closed or self.blocked:
            return
        try:
            if text:
                self.fallback_text.configure(text=str(text))
            self.fallback_banner.grid()
        except (tk.TclError, AttributeError):
            pass

    def _hide_fallback_banner(self):
        try:
            self.fallback_banner.grid_remove()
        except (tk.TclError, AttributeError):
            pass

    def _retry_after_fallback(self):
        """Кнопка «Повторить» на баннере: повторить последний запрос."""
        self._hide_fallback_banner()
        if self._mode == MODE_AGENT:
            self.retry_agent()
        else:
            self._retry_last_chat()

    def _retry_last_chat(self):
        """Повторить последний серверный вопрос после обрыва."""
        if self._closed or self.busy or self.blocked:
            return False
        messages = list(self._last_chat_messages or [])
        if not messages:
            self._flash_notice("Нет вопроса для повтора.")
            return False
        self._hide_fallback_banner()
        self._awaiting_user = True
        self._begin_turn()
        self._set_busy(True)
        client = self.client
        self._submit(
            lambda: client.chat(messages,
                                on_fallback=self._on_chat_fallback), "chat")
        return True

    def _on_chat_fallback(self, text=None):
        """Колбэк клиента (из рабочего потока): показать «Повторяю без потока…»."""
        try:
            self._q.put(("chat_fallback", text or FALLBACK_NOTE))
        except Exception:           # noqa: BLE001 - колбэк не должен падать
            pass

    def _on_chat_fallback_ui(self, text=None):
        """Главный поток: строка в ленте и баннер обрыва во время повтора."""
        if self._closed:
            return
        message = str(text or FALLBACK_BANNER)
        self._add_bubble("assistant", FALLBACK_NOTE, kind="system")
        self._show_fallback_banner(message)

    def _build_feed(self, center):
        """Лента: Canvas с фоном-сеткой, прокруткой и пузырями сообщений."""
        p = self.p
        # Рамка ленты: в обычном состоянии совпадает с фоном и не видна, при
        # перетаскивании файла загорается цианом (пункт 6).
        holder = tk.Frame(center, bg=p["bg"], highlightthickness=2,
                          highlightbackground=p["bg"], bd=0)
        holder.grid(row=1, column=0, sticky="nsew")
        holder.grid_columnconfigure(0, weight=1)
        holder.grid_rowconfigure(0, weight=1)
        self.feed_holder = holder

        self.feed_canvas = tk.Canvas(
            holder, bg=p["bg"], highlightthickness=0, bd=0,
            height=self._px(320), width=self._px(420), takefocus=True)
        self.feed_canvas.grid(row=0, column=0, sticky="nsew")
        self._feed_scroll_visible = True
        self.feed_scroll = ttk.Scrollbar(
            holder, orient="vertical", command=self.feed_canvas.yview,
            style="Vertical.TScrollbar")
        self.feed_scroll.grid(row=0, column=1, sticky="ns",
                              padx=(self._px(1), 0))
        # Тащат скроллбар мышью — это ручная прокрутка, автоскролл молчит.
        for sequence in ("<ButtonPress-1>", "<B1-Motion>"):
            self.feed_scroll.bind(sequence, self._mark_user_scroll, add="+")
        self.feed_canvas.configure(yscrollcommand=self.feed_scroll.set)

        self.feed_inner = tk.Frame(self.feed_canvas, bg=p["bg"])
        self._feed_window = self.feed_canvas.create_window(
            (0, 0), window=self.feed_inner, anchor="nw")
        # Сетка живёт в самом содержимом, поэтому едет вместе с лентой и
        # просвечивает в отступах между панелями сообщений.
        self.feed_grid = tk.Canvas(
            self.feed_inner, bg=p["bg"], highlightthickness=0, bd=0,
            takefocus=0)
        self.feed_grid.place(x=0, y=0, relwidth=1, relheight=1)
        self.feed_grid.bind("<Configure>", self._schedule_feed_grid, add="+")
        self.feed_grid.bind("<Button-1>", self._focus_feed, add="+")

        self.feed_inner.bind("<Configure>", self._on_feed_inner_configure, add="+")
        self.feed_canvas.bind("<Configure>", self._on_feed_canvas_configure, add="+")
        # Клавиатурная прокрутка: клик по ленте отдаёт ей фокус, а Prior/Next
        # (PageUp/PageDown в терминах Tk) листают на страницу.
        for sequence in FEED_KEYS:
            self.feed_canvas.bind(sequence, self._on_feed_key)
        self.feed_canvas.bind("<Button-1>", self._focus_feed, add="+")
        self.feed_inner.bind("<Button-1>", self._focus_feed, add="+")

    # --------------------------------------------------- поиск по чатам (п. 4)
    def _build_search(self):
        """Строка поиска — HUD-оверлей в правом верхнем углу ленты.

        Отдельная строка в раскладке отнимала бы высоту у сообщений, поэтому
        панель кладётся поверх ``feed_holder`` через ``place``. Скрытая
        панель не занимает места и не мешает прокрутке.
        """
        p = self.p
        bar = ai_hud.HudPanel(
            self.feed_holder, self._scale, bg=p["panel2"],
            border=p["amber"], brackets=True)
        self.search_bar = bar
        self._search_place = {"relx": 1.0, "x": -self._px(12),
                              "y": self._px(10), "anchor": "ne"}
        inner = tk.Frame(bar.content, bg=p["panel2"])
        inner.pack(fill=tk.BOTH, expand=True,
                   padx=self._px(9), pady=self._px(7))
        top = tk.Frame(inner, bg=p["panel2"])
        top.pack(fill=tk.X)
        tk.Label(top, text="ПОИСК", bg=p["panel2"], fg=p["amber"],
                 font=self._mono(7, True)).pack(side=tk.LEFT)
        self.search_counter = tk.Label(
            top, text=SEARCH_EMPTY_TEXT, bg=p["panel2"], fg=p["muted"],
            font=self._mono(8, True), anchor="w")
        self.search_counter.pack(side=tk.LEFT, padx=(self._px(8), 0))
        self.btn_search_close = ai_hud.HudButton(
            top, self._scale, "✕", self._close_search, variant="subtle",
            width=self._px(20), height=self._px(20),
            font=self._mono(8, True), fg=p["muted"], bg=p["panel2"])
        self.btn_search_close.pack(side=tk.RIGHT)
        self.btn_search_next = ai_hud.HudButton(
            top, self._scale, "↓", self.search_next, variant="subtle",
            width=self._px(20), height=self._px(20),
            font=self._mono(8, True), fg=p["cyan"], bg=p["panel2"])
        self.btn_search_next.pack(side=tk.RIGHT, padx=(0, self._px(2)))
        self.btn_search_prev = ai_hud.HudButton(
            top, self._scale, "↑", self.search_prev, variant="subtle",
            width=self._px(20), height=self._px(20),
            font=self._mono(8, True), fg=p["cyan"], bg=p["panel2"])
        self.btn_search_prev.pack(side=tk.RIGHT, padx=(0, self._px(2)))

        self.search_input = tk.Entry(
            inner, width=24, bd=0, relief="flat", bg=p["panel"],
            fg=p["text"], insertbackground=p["amber"], highlightthickness=1,
            highlightbackground=p["border"], highlightcolor=p["amber"],
            font=ai_hud.font_mono(9), takefocus=True)
        self.search_input.pack(fill=tk.X, pady=(self._px(5), 0))
        self.search_hint = tk.Label(
            inner, text=SEARCH_HINT, bg=p["panel2"], fg=p["dim"],
            font=self._mono(7), anchor="w")
        self.search_hint.pack(fill=tk.X, pady=(self._px(3), 0))
        # Пустая панель не должна висеть над лентой.
        bar.place_forget()

        self.search_input.bind("<KeyRelease>", self._on_search_key, add="+")
        self.search_input.bind("<Return>", self.search_next)
        self.search_input.bind("<Shift-Return>", self.search_prev)
        self.search_input.bind("<Down>", self.search_next)
        self.search_input.bind("<Up>", self.search_prev)
        self.search_input.bind("<Escape>", self._on_search_escape)

    def open_search(self):
        """Открыть поиск (Ctrl+F) и поставить фокус в поле."""
        if self._closed:
            return None
        self._close_chat_menu()
        self._close_export_menu()
        self._search_open = True
        try:
            self.search_bar.place(**self._search_place)
            self.search_bar.lift()
            self.search_input.focus_set()
            self.search_input.select_range(0, tk.END)
        except (tk.TclError, AttributeError):
            self._search_open = False
            return None
        self._search_refresh()
        return self.search_bar

    # Публичный алиас: так проще вызывать из тестов и будущих клавиш.
    def close_search(self):
        """Закрыть поиск и снять подсветку (Esc)."""
        return self._close_search()

    def _on_search_escape(self, event=None):
        """Esc в строке поиска: закрыть только поиск, не трогая ход агента."""
        self._close_search()
        return "break"

    def _close_search(self):
        self._search_open = False
        self._clear_search_marks()
        self._search_results = []
        self._search_index = -1
        try:
            self.search_bar.place_forget()
        except (tk.TclError, AttributeError):
            pass
        try:
            self.search_counter.configure(text=SEARCH_EMPTY_TEXT)
        except (tk.TclError, AttributeError):
            pass
        return True

    def _on_search_key(self, event=None):
        """Ввод в строке поиска: пересчитать совпадения на каждый символ."""
        keysym = str(getattr(event, "keysym", "") or "")
        if keysym in ("Return", "KP_Enter", "Escape", "Up", "Down"):
            return None
        self._search_refresh()
        return None

    def _search_text_widgets(self):
        """Text-виджеты ленты, в которых ищем (живые и существующие)."""
        out = []
        for bubble in list(self._bubble_objects):
            widget = getattr(bubble, "text_widget", None)
            if widget is None:
                continue
            try:
                if widget.winfo_exists():
                    out.append(widget)
            except tk.TclError:
                continue
        return out

    def _configure_search_tags(self, widget):
        """Жёлтая подложка совпадений и янтарная — текущего (теги Text)."""
        p = self.p
        try:
            widget.tag_configure(SEARCH_TAG, background=p["search_hit"],
                                 foreground=p["search_hit_fg"])
            widget.tag_configure(SEARCH_CURRENT_TAG,
                                 background=p["search_cur"],
                                 foreground=p["search_cur_fg"])
        except tk.TclError:
            pass

    def _clear_search_marks(self):
        """Снять подсветку со всех сообщений и строк списка чатов."""
        for widget in self._search_text_widgets():
            try:
                widget.tag_remove(SEARCH_TAG, "1.0", "end")
                widget.tag_remove(SEARCH_CURRENT_TAG, "1.0", "end")
            except tk.TclError:
                continue
        for row in getattr(self, "_chat_rows", []):
            self._highlight_search_row(row, False)
        return None

    def _highlight_search_row(self, row, on):
        """Подсветить строку списка чатов, где совпал заголовок."""
        if row is None:
            return
        frame = row.get("row")
        title = row.get("title")
        if frame is None or title is None:
            return
        try:
            if on:
                if "search_saved" not in row:
                    row["search_saved"] = (frame.cget("highlightbackground"),
                                           title.cget("fg"))
                frame.configure(highlightbackground=self.p["amber"])
                title.configure(fg=self.p["amber"])
            else:
                saved = row.pop("search_saved", None)
                if saved:
                    frame.configure(highlightbackground=saved[0])
                    title.configure(fg=saved[1])
        except tk.TclError:
            pass

    def _search_refresh(self):
        """Пересчитать совпадения: заголовки чатов + текст текущей ленты."""
        self._clear_search_marks()
        self._search_results = []
        self._search_index = -1
        try:
            query = self.search_input.get().strip()
        except (tk.TclError, AttributeError):
            query = ""
        if not self._search_open or not query:
            self._set_search_counter()
            return 0
        needle = query.lower()
        # 1) Текст сообщений текущей ленты: все вхождения, включая повторы.
        for bubble in list(self._bubble_objects):
            widget = getattr(bubble, "text_widget", None)
            if widget is None:
                continue
            try:
                if not widget.winfo_exists():
                    continue
                text = widget.get("1.0", "end-1c")
            except tk.TclError:
                continue
            low = text.lower()
            if len(low) != len(text):
                # Регистр изменил длину (редкие Unicode-случаи): ищем через
                # регулярное выражение, чтобы индексы остались верными.
                positions = [m.start() for m in re.finditer(re.escape(needle),
                                                            low, re.IGNORECASE)]
            else:
                positions, start = [], 0
                while True:
                    found = low.find(needle, start)
                    if found < 0:
                        break
                    positions.append(found)
                    start = found + max(1, len(needle))
            if not positions:
                continue
            self._configure_search_tags(widget)
            for pos in positions:
                begin = f"1.0 + {pos} chars"
                end = f"1.0 + {pos + len(query)} chars"
                try:
                    widget.tag_add(SEARCH_TAG, begin, end)
                    widget.tag_raise(SEARCH_TAG)
                except tk.TclError:
                    continue
                self._search_results.append({
                    "kind": "message", "widget": widget,
                    "start": begin, "end": end,
                    "bubble": bubble,
                })
        # 2) Заголовки чатов: подсвечиваем строку в рейле и запоминаем её.
        for chat in ai_store.sorted_chats(self._store):
            title = str(chat.get("title") or "")
            if needle in title.lower():
                self._search_results.append({
                    "kind": "title", "chat_id": chat.get("id"),
                    "title": title,
                })
        if self._search_results:
            self._search_goto(0)
        else:
            self._set_search_counter()
        return len(self._search_results)

    def _set_search_counter(self, text=None):
        text = text if text is not None else SEARCH_EMPTY_TEXT
        try:
            self.search_counter.configure(
                text=text,
                fg=(self.p["dim"] if not self._search_results
                    else self.p["amber"]))
        except (tk.TclError, AttributeError):
            pass
        return text

    def search_next(self, event=None):
        """Следующее совпадение (Enter в строке поиска, кнопка «↓»)."""
        if not self._search_open:
            return "break"
        if not self._search_results:
            self._search_refresh()
        elif self._search_index >= 0:
            self._search_goto(self._search_index + 1)
        return "break"

    def search_prev(self, event=None):
        """Предыдущее совпадение (Shift+Enter, кнопка «↑»)."""
        if not self._search_open:
            return "break"
        if not self._search_results:
            self._search_refresh()
        elif self._search_index >= 0:
            self._search_goto(self._search_index - 1)
        return "break"

    def _search_goto(self, index):
        """Перейти к совпадению: подсветить, прокрутить, обновить счётчик."""
        total = len(self._search_results)
        if not total:
            self._set_search_counter()
            return -1
        index = int(index) % total
        self._search_index = index
        for widget in self._search_text_widgets():
            try:
                widget.tag_remove(SEARCH_CURRENT_TAG, "1.0", "end")
            except tk.TclError:
                continue
        for row in getattr(self, "_chat_rows", []):
            self._highlight_search_row(row, False)
        result = self._search_results[index]
        if result.get("kind") == "message":
            widget = result.get("widget")
            try:
                widget.tag_add(SEARCH_CURRENT_TAG, result["start"], result["end"])
                widget.tag_raise(SEARCH_CURRENT_TAG)
                widget.see(result["start"])
            except tk.TclError:
                pass
            self._scroll_widget_into_feed(widget)
        else:
            row = next((item for item in self._chat_rows
                        if item.get("id") == result.get("chat_id")), None)
            if row is not None:
                self._highlight_search_row(row, True)
                self._scroll_row_into_view(row)
        self._set_search_counter(f"{index + 1} из {total}")
        return index

    def _scroll_widget_into_feed(self, widget):
        """Прокрутить ленту так, чтобы совпадение было видно (примерно треть)."""
        try:
            if widget is None or not widget.winfo_exists():
                return
            self.feed_inner.update_idletasks()
            offset = widget.winfo_rooty() - self.feed_inner.winfo_rooty()
            total = max(1, int(self.feed_inner.winfo_height()))
            view = max(1, int(self.feed_canvas.winfo_height()))
            target = (offset - view * 0.3) / float(total)
            self.feed_canvas.yview_moveto(max(0.0, min(1.0, target)))
        except (tk.TclError, AttributeError):
            pass

    def _schedule_feed_grid(self, _event=None):
        """Перерисовать сетку ленты не чаще, чем раз в 60 мс."""
        if self._closed or self._grid_job is not None:
            return
        try:
            self._grid_job = self.after(60, self._paint_feed_grid)
        except tk.TclError:
            self._grid_job = None

    def _paint_feed_grid(self):
        self._grid_job = None
        if self._closed:
            return
        try:
            width = self.feed_grid.winfo_width()
            height = self.feed_grid.winfo_height()
            step = self._px(32)
            if width <= 1 or height <= 1:
                return
            state = (width, height, bool(self._scanlines))
            if state == self._grid_size:
                return
            self._grid_size = state
            ai_hud.paint_grid(self.feed_grid, width, height, step=step,
                              color=self.p["grid"])
            if self._scanlines:
                ai_hud.paint_scanlines(
                    self.feed_grid, width, height, step=ai_hud.SCAN_STEP,
                    color_a=ai_hud.SCAN_A, color_b=ai_hud.SCAN_B)
            else:
                self.feed_grid.delete("scanlines")
            self.feed_grid.lower()
        except tk.TclError:
            pass

    # ------------------------------------------------ скан-линии (пункт 4)
    def set_scanlines(self, enabled, save=True):
        """Включить/выключить скан-линии и запомнить выбор в конфиге."""
        self._scanlines = bool(enabled)
        self.scanlines_enabled = self._scanlines
        self._render_scanline_controls()
        # Форсируем перерисовку: сигнатура кэша включает флаг линий.
        self._grid_size = (0, 0)
        self._schedule_feed_grid()
        if save and self._config is not None:
            try:
                self._config["ai_scanlines"] = bool(self._scanlines)
                self._config.save()
            except Exception:
                pass
        return self._scanlines

    def toggle_scanlines(self):
        return self.set_scanlines(not self._scanlines)

    def _render_scanline_controls(self):
        btn = getattr(self, "btn_scanlines", None)
        if btn is None:
            return
        try:
            btn.set_text("СКАН-ЛИНИИ: " + ("ВКЛ" if self._scanlines else "ВЫКЛ"))
            btn._fg = self.p["magenta"] if self._scanlines else self.p["dim"]
            btn._accent = self.p["magenta"] if self._scanlines else self.p["border"]
            btn._draw()
        except (tk.TclError, AttributeError):
            pass
        hint = getattr(self, "scanlines_hint", None)
        if hint is not None:
            try:
                hint.configure(
                    text=("имитация ЭЛТ · шаг 3 px · ~4 %"
                          if self._scanlines else "выключено — читать проще"),
                    fg=self.p["dim"])
            except tk.TclError:
                pass

    def _install_wheel(self):
        """Развесить колесо по зонам один раз (повторный вызов безопасен)."""
        if self._closed:
            return
        for widget, target in (
                (getattr(self, "feed_canvas", None), "feed"),
                (getattr(self, "feed_inner", None), "feed"),
                (getattr(self, "feed_grid", None), "feed"),
                (getattr(self, "chat_canvas", None), "chats"),
                (getattr(self, "chat_list", None), "chats"),
                (getattr(self, "inspector_canvas", None), "inspector"),
                (getattr(self, "_inspector_body", None), "inspector"),
                (getattr(self, "input", None), "input")):
            self._bind_wheel(widget, target)
        # PageUp/PageDown/Home/End: привязка на окно (не bind_all!), а
        # ``_on_feed_key_global`` решает по фокусу, листать ли ленту.
        try:
            top = self.winfo_toplevel()
        except (tk.TclError, AttributeError):
            return
        for sequence in FEED_KEYS:
            try:
                funcid = top.bind(sequence, self._on_feed_key_global, add="+")
            except tk.TclError:
                continue
            self._wheel_bindings.append((top, sequence, funcid))

    def _bind_wheel(self, widget, target):
        """Помощник прокрутки: повесить колесо на ``widget`` и его потомков.

        ``target`` — что крутить: ``feed`` (лента), ``chats`` (список чатов),
        ``inspector`` («Пульт») или ``input`` (поле ввода — там колесо
        прокручивает текст штатными привязками Tk, мы его не перехватываем).

        Привязки точечные, без ``bind_all``: событие над одной зоной не
        уходит в соседнюю. Для ленты сюда же добавляются PageUp/PageDown/
        Home/End — они листают ленту только когда фокус в ней.
        """
        if widget is None or self._closed:
            return None
        try:
            if not widget.winfo_exists():
                return None
            key = str(widget)
        except tk.TclError:
            return None
        if key not in self._wheel_bound:
            self._wheel_bound.add(key)
            for sequence in WHEEL_SEQUENCES:
                try:
                    funcid = widget.bind(
                        sequence,
                        # ``*args`` — страховка от Tk, который в редких
                        # случаях зовёт команду без объекта события.
                        lambda *args, t=target: self._on_zone_wheel(
                            args[0] if args else None, t),
                        add="+")
                except tk.TclError:
                    continue
                self._wheel_bindings.append((widget, sequence, funcid))
            if target == "feed":
                for sequence in FEED_KEYS:
                    try:
                        widget.bind(sequence, self._on_feed_key, add="+")
                    except tk.TclError:
                        pass
        # Новые дочерние виджеты (пузыри, карточки инструментов, строки
        # чатов) появляются позже — их тоже привязываем.
        try:
            children = list(widget.winfo_children())
        except tk.TclError:
            children = []
        for child in children:
            self._bind_wheel(child, target)
        return None

    def _on_zone_wheel(self, event, target):
        """Колесо над конкретной зоной: крутим только её и гасим событие."""
        try:
            if target == "input":
                # У Text своя прокрутка текста — не мешаем классовой привязке.
                return None
            if target == "inspector":
                self._scroll_inspector(event)
                return "break"
            if target == "chats":
                self._scroll_chat_list(event)
                return "break"
            steps = self._wheel_steps(event)
            if not steps:
                return None
            self._apply_feed_scroll(steps, "units")
            self._after_feed_nav()
            return "break"
        except tk.TclError:
            return None

    def _on_center_configure(self, event):
        """Переносы длинных подписей считаем от реальной ширины центра."""
        width = max(180, int(event.width) - self._px(36))
        for widget, reserve in ((self.banner_text, self._px(130)),):
            if widget is None:
                continue
            try:
                widget.configure(wraplength=max(120, width - reserve))
            except (tk.TclError, AttributeError):
                pass
        self._schedule_feed_grid()

    # ---------------------------------------------------------------- композер
    def _build_composer(self, center):
        p = self.p
        self.composer = ai_hud.HudPanel(
            center, self._scale, bg=p["panel"], border=p["border"],
            brackets=True)
        self.composer.grid(row=5, column=0, sticky="ew", padx=self._px(16),
                           pady=(self._px(8), 0))
        # Рамка композера — это и есть «input_frame» для проверок колеса.
        self.input_frame = self.composer

        inner = tk.Frame(self.composer.content, bg=p["panel"])
        inner.pack(fill=tk.BOTH, expand=True,
                   padx=self._px(12), pady=self._px(9))
        inner.grid_columnconfigure(0, weight=1)
        self._composer_inner = inner

        # ---- строка агента: папка, статус, «сменить»
        self.agent_bar = tk.Frame(inner, bg=p["panel"])
        self.agent_bar.grid(row=0, column=0, sticky="ew",
                            pady=(0, self._px(5)))
        self.agent_bar.grid_columnconfigure(1, weight=1)
        self._ws_icon = tk.Canvas(
            self.agent_bar, width=self._px(16), height=self._px(16),
            bg=p["panel"], highlightthickness=0, bd=0, takefocus=0)
        self._ws_icon.grid(row=0, column=0, sticky="w",
                           padx=(0, self._px(5)))
        icons.draw(self._ws_icon, "folder", self._px(8), self._px(8),
                   size=self._px(12), color=p["cyan"])
        self.workspace_label = tk.Label(
            self.agent_bar, text="", bg=p["panel"], fg=p["muted"],
            font=self._mono(8), anchor="w")
        self.workspace_label.grid(row=0, column=1, sticky="ew")
        self.agent_status_box = tk.Frame(self.agent_bar, bg=p["panel"])
        self.agent_status_box.grid(row=0, column=2, sticky="e",
                                   padx=(self._px(6), 0))
        # Пульсирующая точка «Думает…»: маленький Canvas, который после
        # перерисовывается по таймеру (см. _pulse_tick).
        self.agent_status_dot = tk.Canvas(
            self.agent_status_box, width=self._px(12), height=self._px(12),
            bg=p["panel"], highlightthickness=0, bd=0, takefocus=0)
        self.agent_status_dot.pack(side=tk.LEFT, padx=(0, self._px(4)))
        self._draw_status_dot(self.p["cyan"], 2)
        self.agent_status = tk.Label(
            self.agent_status_box, text="Готов", bg=p["panel"], fg=p["muted"],
            font=self._mono(8, True), anchor="e")
        self.agent_status.pack(side=tk.LEFT)
        self.btn_workspace = ai_hud.HudButton(
            self.agent_bar, self._scale, "СМЕНИТЬ", self.change_workspace,
            variant="subtle", height=self._px(20), padx=6,
            font=self._mono(7, True), fg=p["cyan"], bg=p["panel"])
        self.btn_workspace.grid(row=0, column=3, sticky="e",
                                padx=(self._px(6), 0))
        self.btn_change_folder = self.btn_workspace
        self.agent_bar.grid_remove()

        # ---- чипы вложений (над полем, чтобы не сжимать ввод)
        self.attach_bar = tk.Frame(inner, bg=p["panel"])
        self.attach_bar.grid(row=1, column=0, sticky="ew",
                             pady=(0, self._px(4)))
        self.attach_bar.grid_remove()

        # ---- многострочное поле без рамки: рамку даёт композер
        self.input = tk.Text(
            inner, height=3, width=20, wrap="word", bd=0, relief="flat",
            bg=p["panel"], fg=p["text"], insertbackground=p["cyan"],
            highlightthickness=0, font=ai_hud.font_text(10),
            padx=self._px(2), pady=self._px(2),
            spacing1=self._px(1), spacing3=self._px(1), undo=True,
        )
        self.input.grid(row=2, column=0, sticky="ew")
        self.input.bind("<FocusIn>", self._on_input_focus, add="+")
        self.input.bind("<FocusOut>", self._on_input_blur, add="+")
        self.input.bind("<Return>", self._on_return)
        self.input.bind("<Shift-Return>", lambda _e: None)
        self.input.bind("<KeyRelease>", self._on_input_key, add="+")

        # ---- нижний ряд: скрепка слева, счётчик и кнопки справа
        bottom = tk.Frame(inner, bg=p["panel"])
        bottom.grid(row=3, column=0, sticky="ew", pady=(self._px(6), 0))
        self._composer_actions = bottom

        self.btn_attach = tk.Button(
            bottom, text="📎", command=self.choose_attachments, bd=0,
            relief="flat", cursor="hand2", bg=p["panel"], fg=p["muted"],
            activebackground=p["panel2"], activeforeground=p["cyan"],
            disabledforeground=p["dim"],
            font=(self._family, 11), padx=self._px(7), pady=self._px(3),
            highlightthickness=1, highlightbackground=p["border"],
            highlightcolor=p["cyan"], takefocus=0)
        self.btn_attach.pack(side=tk.LEFT)
        self.btn_attach.bind("<Enter>", lambda _e: self.btn_attach.configure(
            fg=p["cyan"], highlightbackground=p["cyan"]))
        self.btn_attach.bind("<Leave>", lambda _e: self.btn_attach.configure(
            fg=p["muted"], highlightbackground=p["border"]))
        self.attach_count = tk.Label(
            bottom, text="", bg=p["panel"], fg=p["dim"],
            font=self._mono(7), anchor="w")
        self.attach_count.pack(side=tk.LEFT, padx=(self._px(6), 0))

        self.btn_stop = ai_hud.HudButton(
            bottom, self._scale, "СТОП", self.stop_agent, variant="danger",
            height=self._px(30), padx=12, font=self._mono(8, True),
            bg=p["panel"])
        self.btn_stop.pack(side=tk.RIGHT)
        self.btn_stop.pack_forget()
        self.btn_send = ai_hud.HudButton(
            bottom, self._scale, "ОТПРАВИТЬ", self.send, variant="primary",
            height=self._px(30), padx=14, font=self._head(9),
            bg=p["panel"])
        self.btn_send.pack(side=tk.RIGHT)
        self.char_count = tk.Label(
            bottom, text="0 / 8000", bg=p["panel"], fg=p["dim"],
            font=self._mono(7), anchor="e")
        self.char_count.pack(side=tk.RIGHT, padx=(0, self._px(10)))
        self.btn_retry = ai_hud.HudButton(
            bottom, self._scale, "ПОВТОРИТЬ", self.retry_agent,
            variant="ghost", height=self._px(30), padx=10,
            font=self._mono(8, True), fg=p["amber"], bg=p["panel"])
        self.btn_retry.pack(side=tk.RIGHT, padx=(0, self._px(6)))
        self.btn_retry.pack_forget()

        self.notice = tk.Label(
            inner, text="", bg=p["panel"], fg=p["amber"],
            font=self._mono(7), anchor="w", justify="left")
        self.notice.grid(row=4, column=0, sticky="ew", pady=(self._px(3), 0))
        self._update_char_count()

        # ---- оценка стоимости до отправки (под композером)
        self.cost_estimate = tk.Label(
            center, text="", bg=p["bg"], fg=p["dim"],
            font=self._mono(7), anchor="w")
        self.cost_estimate.grid(row=6, column=0, sticky="w",
                                padx=self._px(20),
                                pady=(self._px(2), self._px(4)))
        self.cost_estimate.grid_remove()

    # ------------------------------------------------------- «Активность» (п. 7)
    def _build_activity(self, center):
        """Сворачиваемая панель «АКТИВНОСТЬ» между лентой и композером.

        В шапке — заголовок, счётчик шагов ``N / 30`` и кнопка свернуть.
        В теле: текущий шаг, отдельная строка подагента (появляется только
        при явных признаках) и таймлайн выполненных шагов. Карточки
        инструментов остаются в ленте — панель показывает сводку.
        """
        p = self.p
        self.activity = ai_hud.HudPanel(
            center, self._scale, bg=p["panel"], border=p["border"],
            brackets=False)
        self.activity.grid(row=3, column=0, sticky="ew", padx=self._px(16),
                           pady=(self._px(6), 0))
        self.activity.grid_columnconfigure(0, weight=1)

        header = tk.Frame(self.activity.content, bg=p["panel"])
        header.pack(fill=tk.X, padx=self._px(10),
                    pady=(self._px(5), self._px(2)))
        self.activity_title = tk.Label(
            header, text="АКТИВНОСТЬ", bg=p["panel"], fg=p["muted"],
            font=self._mono(8, True), anchor="w")
        self.activity_title.pack(side=tk.LEFT)
        self.activity_counter = tk.Label(
            header, text=f"0 / {self._agent_step_limit}", bg=p["panel"],
            fg=p["dim"], font=self._mono(8, True), anchor="e")
        self.activity_counter.pack(side=tk.RIGHT)
        self.btn_activity = ai_hud.HudButton(
            header, self._scale, "СВЕРНУТЬ ▾", self.toggle_activity,
            variant="subtle", height=self._px(18), padx=6,
            font=self._mono(7, True), fg=p["muted"], bg=p["panel"])
        self.btn_activity.pack(side=tk.RIGHT, padx=(0, self._px(8)))

        self.activity_body = tk.Frame(self.activity.content, bg=p["panel"])
        self.activity_body.pack(fill=tk.X, padx=self._px(10),
                                pady=(0, self._px(5)))

        # ---- текущий шаг: «Сейчас: Думает» / «Сейчас: Читает файл КП.docx»
        self.activity_current_row = tk.Frame(self.activity_body, bg=p["panel"])
        self.activity_current_row.pack(fill=tk.X, pady=(0, self._px(3)))
        self._activity_dot = tk.Canvas(
            self.activity_current_row, width=self._px(10),
            height=self._px(10), bg=p["panel"], highlightthickness=0, bd=0,
            takefocus=0)
        self._activity_dot.pack(side=tk.LEFT, padx=(0, self._px(5)))
        ai_hud.draw_dot(self._activity_dot, self._px(5), self._px(5),
                        p["dim"], radius=max(2, self._px(2)), glow=False)
        self.activity_current = tk.Label(
            self.activity_current_row, text="Сейчас: —", bg=p["panel"],
            fg=p["muted"], font=self._mono(8), anchor="w")
        self.activity_current.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # ---- подагент: строка есть в раскладке, но скрыта до события
        self.subagent_row = tk.Frame(self.activity_body, bg=p["panel"])
        self._subagent_dot = tk.Canvas(
            self.subagent_row, width=self._px(10), height=self._px(10),
            bg=p["panel"], highlightthickness=0, bd=0, takefocus=0)
        self._subagent_dot.pack(side=tk.LEFT, padx=(0, self._px(5)))
        self.subagent_label = tk.Label(
            self.subagent_row, text="", bg=p["panel"], fg=p["amber"],
            font=self._mono(8), anchor="w")
        self.subagent_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        # Строку подагента не пакуем: при первом событии она встанет перед
        # таймлайном (см. _render_subagent).

        # Предупреждение о большом числе шагов: в плане — после 20 шагов.
        self.activity_warning = tk.Label(
            self.activity_body, text="", bg=p["panel"], fg=p["amber"],
            font=self._mono(7), anchor="w")
        # Лейбл в раскладку не ставим: он появится сам при N > 20.

        # ---- таймлайн: время + шаг + статус, только для чтения
        self.activity_timeline = tk.Text(
            self.activity_body, height=6, wrap="none", bd=0, relief="flat",
            bg=p["panel2"], fg=p["muted"], insertbackground=p["muted"],
            highlightthickness=1, highlightbackground=p["border"],
            font=self._mono(8), padx=self._px(6), pady=self._px(3),
            spacing1=0, spacing3=0, takefocus=0)
        self.activity_timeline.pack(fill=tk.X)
        self.activity_timeline.configure(state="disabled")
        self.activity_timeline.tag_configure("time", foreground=p["dim"])
        self.activity_timeline.tag_configure("title", foreground=p["muted"])
        self.activity_timeline.tag_configure("run", foreground=p["amber"])
        self.activity_timeline.tag_configure("ok", foreground=p["lime"])
        self.activity_timeline.tag_configure("err", foreground=p["red"])
        self.activity_timeline.tag_configure("empty", foreground=p["dim"])

        self._apply_activity_open()

    def toggle_activity(self):
        """Кнопка «Свернуть/Развернуть» панели «Активность»."""
        return self.set_activity_open(not self._activity_open)

    def set_activity_open(self, opened, *, save=True):
        """Показать/скрыть тело панели и сохранить выбор в конфиге."""
        self._activity_open = bool(opened)
        self._apply_activity_open()
        if save:
            self._save_mode_state()
        return self._activity_open

    def _apply_activity_open(self):
        """Разложить тело панели по текущему состоянию ``_activity_open``."""
        if not hasattr(self, "activity_body") or self._closed:
            return
        try:
            if self._activity_open:
                # Порядок pack важен: тело — после шапки.
                if self.activity_body.winfo_manager() == "":
                    self.activity_body.pack(fill=tk.X, padx=self._px(10),
                                            pady=(0, self._px(5)))
                self.btn_activity.set_text("СВЕРНУТЬ ▾")
            else:
                self.activity_body.pack_forget()
                self.btn_activity.set_text("РАЗВЕРНУТЬ ▸")
        except (tk.TclError, AttributeError):
            pass

    def _render_activity(self):
        """Перерисовать счётчик, текущий шаг, подагента и таймлайн."""
        if self._closed or not hasattr(self, "activity_counter"):
            return
        p = self.p
        steps = int(self._agent_steps)
        limit = max(1, int(self._agent_step_limit))
        if steps >= limit:
            counter_color = p["red"]
        elif steps > ACTIVITY_WARN_STEPS:
            counter_color = p["amber"]
        else:
            counter_color = p["dim"]
        try:
            self.activity_counter.configure(text=f"{steps} / {limit}",
                                            fg=counter_color)
        except tk.TclError:
            return

        # Текущий шаг: инструмент важнее общей фазы хода.
        current = self._activity_current
        if not current and self._agent_busy:
            current = {"thinking": "Думает", "answering": "Отвечает",
                       "retrying": "Перезапускает движок",
                       "approval": "Ждёт подтверждения"}.get(
                           self._activity_phase, "Работает")
        if not current and self._agent_limit_hit:
            current = f"Лимит шагов: {limit}"
        if not current and steps:
            current = "Готов"
        # Больше 20 шагов (но лимит ещё не достигнут) — предупреждаем:
        # возможно, агент зациклился на чтении/поиске.
        try:
            if ACTIVITY_WARN_STEPS < steps < limit:
                self.activity_warning.configure(
                    text=f"Шагов больше {ACTIVITY_WARN_STEPS} — проверьте, "
                         f"не зациклился ли агент.")
                if self.activity_warning.winfo_manager() == "":
                    self.activity_warning.pack(
                        fill=tk.X, pady=(0, self._px(2)),
                        before=self.activity_timeline)
            else:
                self.activity_warning.pack_forget()
        except (tk.TclError, AttributeError):
            pass
        try:
            self.activity_current.configure(
                text="Сейчас: " + (current or "—"),
                fg=(p["cyan"] if self._agent_busy else p["muted"]))
            ai_hud.draw_dot(
                self._activity_dot, self._px(5), self._px(5),
                (p["red"] if self._agent_limit_hit else
                 p["cyan"] if self._agent_busy else p["dim"]),
                radius=max(2, self._px(2)), glow=False)
        except (tk.TclError, AttributeError):
            pass

        self._render_activity_timeline()

    def _render_activity_timeline(self):
        """Таймлайн: ``12:04:33  Читает файл КП.docx  готово``."""
        widget = getattr(self, "activity_timeline", None)
        if widget is None:
            return
        p = self.p
        symbols = {"run": "…", "ok": "✓", "error": "✗"}
        words = {"run": "выполняется", "ok": "готово", "error": "ошибка"}
        try:
            widget.configure(state="normal")
            widget.delete("1.0", "end")
            if not self._activity_steps:
                empty = ("Пока нет шагов — запустите агента."
                         if self._mode == MODE_AGENT else
                         "Шаги инструментов появятся в режиме «Агент».")
                widget.insert("end", empty + "\n", "empty")
            for step in self._activity_steps[-80:]:
                status = str(step.get("status") or "run")
                tag = {"run": "run", "ok": "ok",
                       "error": "err"}.get(status, "title")
                try:
                    clock = time.strftime(
                        "%H:%M:%S", time.localtime(float(step.get("ts") or 0)))
                except (TypeError, ValueError, OSError):
                    clock = "--:--:--"
                widget.insert("end", f"{clock}  ", "time")
                widget.insert("end", str(step.get("title") or "шаг"), "title")
                widget.insert("end",
                              f"  {symbols.get(status, '·')} "
                              f"{words.get(status, status)}\n", tag)
            widget.configure(state="disabled")
            widget.see("end")
        except tk.TclError:
            pass
        try:
            widget.configure(highlightbackground=(
                p["red"] if self._agent_limit_hit else p["border"]))
        except tk.TclError:
            pass

    def _start_activity_step(self, name, args=None):
        """Инструмент начался: добавить шаг в таймлайн и посчитать его."""
        if self._closed:
            return
        title = _activity_title(name, args)
        self._activity_steps.append({
            "ts": time.time(), "name": str(name or "tool"),
            "title": title, "status": "run", "result": ""})
        self._activity_steps = self._activity_steps[-200:]
        self._agent_steps += 1
        self._activity_running += 1
        self._activity_current = title
        self._render_activity()
        self._schedule_feed_scroll()
        # Лимит шагов: 30-й (или настроенный) шаг останавливает движок и
        # спрашивает, продолжать ли (см. _hit_step_limit).
        if (self._agent_busy and not self._agent_limit_hit
                and self._agent_steps >= self._agent_step_limit):
            self._hit_step_limit()

    def _finish_activity_step(self, name, failed=False, result=None):
        """Инструмент завершился: закрыть шаг, обновить статус и счётчик."""
        if self._closed:
            return
        step = None
        for candidate in reversed(self._activity_steps):
            if (candidate.get("status") == "run"
                    and candidate.get("name") == str(name or "tool")):
                step = candidate
                break
        if step is None:
            # Конец без старта: событие не теряем и считаем шагом.
            step = {"ts": time.time(), "name": str(name or "tool"),
                    "title": _activity_title(name), "status": "run",
                    "result": ""}
            self._activity_steps.append(step)
            self._agent_steps += 1
        step["status"] = "error" if failed else "ok"
        step["result"] = _one_line(result, 60) if result else ""
        self._activity_running = max(0, self._activity_running - 1)
        if self._activity_running == 0 and not self._agent_limit_hit:
            # Инструмент закончился — снова фаза хода, а не название шага.
            self._activity_current = ""
        self._render_activity()
        self._schedule_feed_scroll()

    def _render_subagent(self):
        """Показать строку «Подагент: <задача> · <статус>» (если есть)."""
        info = self._activity_subagent
        if not info or self._closed:
            return
        p = self.p
        color = {"amber": p["amber"], "lime": p["lime"],
                 "red": p["red"]}.get(str(info.get("color")), p["amber"])
        try:
            self.subagent_label.configure(
                text=f"Подагент: {info.get('name') or 'без имени'} · "
                     f"{info.get('status') or 'работает'}",
                fg=color)
            ai_hud.draw_dot(self._subagent_dot, self._px(5), self._px(5),
                            color, radius=max(2, self._px(2)), glow=False)
            if self.subagent_row.winfo_manager() == "":
                self.subagent_row.pack(
                    fill=tk.X, pady=(0, self._px(3)),
                    before=self.activity_timeline)
        except (tk.TclError, AttributeError):
            pass

    def _hide_subagent(self):
        """Скрыть строку подагента (сброс сессии)."""
        self._activity_subagent = None
        try:
            self.subagent_row.pack_forget()
        except (tk.TclError, AttributeError):
            pass

    def _apply_subagent_event(self, event):
        """Событие инструмента с признаками подагента → отдельная строка."""
        info = _subagent_event_info(event)
        if info is None:
            return False
        name, status, color = info
        self._activity_subagent = {"name": name, "status": status,
                                   "color": color}
        self._render_subagent()
        return True

    def _reset_agent_activity(self):
        """Обнулить счётчик и таймлайн (новый чат = новая сессия)."""
        self._agent_steps = 0
        self._agent_step_limit = max(1, int(self._step_limit_base))
        self._agent_limit_hit = False
        self._activity_steps = []
        self._activity_running = 0
        self._activity_current = ""
        self._activity_phase = "idle"
        self._step_limit_row = None
        self.btn_limit_continue = None
        self.btn_limit_stop = None
        self._hide_subagent()
        self._render_activity()

    # -------------------------------------------------- лимит шагов агента
    def _show_step_limit_row(self, force=False):
        """Системная строка «Достигнут лимит N шагов. Продолжить?».

        ``force=True`` — новый лимит после «Продолжить»: старая строка уже
        с погашенными кнопками, поэтому рисуем новую с актуальным числом.
        """
        if self._step_limit_row is not None and not force:
            return self._step_limit_row
        p = self.p
        limit = max(1, int(self._agent_step_limit))
        row = tk.Frame(self.feed_inner, bg=p["bg"])
        row.pack(fill=tk.X, padx=self._px(18), pady=self._px(2))
        label = tk.Label(
            row, text=f"Достигнут лимит {limit} шагов. Продолжить?",
            bg=p["bg"], fg=p["amber"], font=self._mono(9), anchor="w",
            justify="left")
        label.pack(side=tk.LEFT, fill=tk.X, expand=True,
                   padx=(self._px(6), self._px(8)))
        btn_stop = ai_hud.HudButton(
            row, self._scale, "ОСТАНОВИТЬСЯ", self._dismiss_step_limit,
            variant="danger", height=self._px(26), padx=10,
            font=self._mono(7, True), fg=p["red"], bg=p["bg"])
        btn_stop.pack(side=tk.RIGHT)
        btn_continue = ai_hud.HudButton(
            row, self._scale, "ПРОДОЛЖИТЬ",
            lambda: self._continue_after_step_limit(row),
            variant="primary", height=self._px(26), padx=12,
            font=self._mono(7, True), bg=p["bg"])
        btn_continue.pack(side=tk.RIGHT, padx=(0, self._px(6)))
        row.buttons = (btn_continue, btn_stop)
        row.label = label
        self._step_limit_row = row
        self.btn_limit_continue = btn_continue
        self.btn_limit_stop = btn_stop
        if self._dnd_installed:
            self._register_drop_target(row)
        self._schedule_feed_scroll()
        return row

    def _hit_step_limit(self):
        """Достигнут лимит шагов: остановить движок и спросить пользователя."""
        if self._agent_limit_hit or self._closed:
            return False
        self._agent_limit_hit = True
        self._activity_current = f"Лимит шагов: {self._agent_step_limit}"
        self._show_step_limit_row(force=True)
        self._render_activity()
        self._agent_set_status(
            f"Лимит шагов: {self._agent_step_limit}", self.p["amber"])
        # stop() гасит рантайм; окно при этом сразу разблокирует ввод.
        self.stop_agent()
        return True

    def _continue_after_step_limit(self, row=None):
        """«ПРОДОЛЖИТЬ»: поднять лимит ещё на шаг-базу и возобновить агента."""
        if self._closed:
            return False
        # stop() гасит рантайм в фоне: не плодим второй движок на той же
        # папке home, а мягко повторяем клик через мгновение.
        stop_thread = self._agent_stop_thread
        if stop_thread is not None and stop_thread.is_alive():
            self._flash_notice("Агент останавливается, подождите секунду.")
            try:
                self.after(300, lambda r=row: self._continue_after_step_limit(r))
            except tk.TclError:
                pass
            return False
        row = row if row is not None else self._step_limit_row
        if row is not None:
            try:
                for button in getattr(row, "buttons", ()):
                    button.set_enabled(False)
                row.label.configure(
                    text=f"Лимит увеличен до "
                         f"{self._agent_step_limit + self._step_limit_base} "
                         f"шагов — продолжаю.")
            except (tk.TclError, AttributeError):
                pass
        self._agent_step_limit += max(1, int(self._step_limit_base))
        self._agent_limit_hit = False
        self._activity_current = "Продолжает после лимита"
        self._render_activity()
        self._flash_notice(
            f"Лимит шагов увеличен до {self._agent_step_limit}.")
        if self._agent_busy or self.busy or self.blocked:
            return True
        self._last_prompt = CONTINUE_PROMPT
        self._start_agent_job(CONTINUE_PROMPT)
        return True

    def _dismiss_step_limit(self, row=None):
        """«ОСТАНОВИТЬСЯ»: оставить ход остановленным, кнопки погасить."""
        row = row if row is not None else self._step_limit_row
        if row is not None:
            try:
                for button in getattr(row, "buttons", ()):
                    button.set_enabled(False)
                row.label.configure(text="Ход остановлен на лимите шагов.")
            except (tk.TclError, AttributeError):
                pass
        self._agent_current_after_stop()
        return False

    def _agent_current_after_stop(self):
        """Подпись текущего шага после остановки."""
        self._activity_current = ""
        self._render_activity()
        if not self._agent_busy:
            self._agent_set_status("Остановлено", self.p["warning"])

    # ------------------------------------------------------ стоимость (доп.)
    def _cost_chars(self):
        """Символы запроса для грубой оценки: текст поля + текст вложений."""
        try:
            chars = len(self._input_value())
        except (tk.TclError, AttributeError):
            chars = 0
        for att in self._pending_attachments or []:
            if not isinstance(att, dict):
                continue
            if att.get("kind") == "image":
                chars += COST_IMAGE_CHARS       # картинка — номинальный вес
            else:
                chars += len(str(att.get("text") or ""))
        return max(0, chars)

    def _cost_estimate_text(self):
        """Строка «≈ N t · X ₽» (с пометкой мышления) или пустая строка."""
        chars = self._cost_chars()
        if chars <= 0:
            return ""
        try:
            tokens = max(1, int(round(chars / float(COST_CHARS_PER_TOKEN))))
        except (TypeError, ValueError, ZeroDivisionError):
            tokens = 0
        thinking = bool(getattr(self, "_thinking", False))
        if thinking:
            tokens = max(1, int(round(tokens * COST_THINKING_FACTOR)))
        try:
            tariff = float(getattr(self, "rub_per_million", 150) or 0)
        except (TypeError, ValueError):
            tariff = 0.0
        rub = tokens * tariff / 1_000_000.0
        rub_text = format_rub(rub)
        if rub > 0 and rub_text in ("0", "0,0"):
            rub_text = "<0,1"
        text = f"≈ {format_number(tokens)} t · {rub_text} ₽"
        if thinking:
            text += " (с мышлением)"
        return text

    def _schedule_cost_estimate(self):
        """Пересчитать оценку после паузы 300 мс (не на каждый символ)."""
        if self._closed:
            return
        job, self._cost_job = self._cost_job, None
        if job is not None:
            try:
                self.after_cancel(job)
            except Exception:
                pass
        try:
            self._cost_job = self.after(COST_DEBOUNCE_MS,
                                        self._render_cost_estimate)
        except tk.TclError:
            self._cost_job = None

    def _render_cost_estimate(self):
        """Показать/скрыть строку оценки стоимости под композером."""
        self._cost_job = None
        if self._closed:
            return
        text = self._cost_estimate_text()
        self._cost_text = text
        widget = getattr(self, "cost_estimate", None)
        if widget is None:
            return
        try:
            if text:
                widget.configure(text=text)
                widget.grid()
            else:
                widget.grid_remove()
        except tk.TclError:
            pass

    # ------------------------------------------------------ drag & drop (п. 6)
    def _install_dnd(self):
        """Зарегистрировать ленту и композер как drop-цели (если tkdnd есть)."""
        if self._dnd_installed or self._closed:
            return False
        try:
            # Импорт нужен ради константы и методов BaseWidget. Пакет tkdnd
            # подгружаем в текущий Tk-корень сами: для приёма файлов не важно,
            # создан ли он через TkinterDnD.Tk или обычным tk.Tk.
            from tkinterdnd2 import TkinterDnD
            TkinterDnD._require(self.winfo_toplevel())
        except Exception:
            self._dnd_available = False
            self._dnd_installed = True
            return False
        self._dnd_types = (DND_FILES_TYPE,)
        probe = getattr(self, "feed_holder", None)
        try:
            # Первую регистрацию делаем без «глушения» ошибок: если tkdnd не
            # поднялся, DnD должен быть выключен, а не притворяться живым.
            probe.drop_target_register(*self._dnd_types)
            probe.dnd_bind("<<Drop>>", self._on_drop)
            probe.dnd_bind("<<DropEnter>>", self._on_drop_enter)
            probe.dnd_bind("<<DropLeave>>", self._on_drop_leave)
            self._dnd_bound.add(str(probe))
            self._dnd_available = True
        except (tk.TclError, AttributeError):
            self._dnd_available = False
            self._dnd_installed = True
            return False
        for widget in (getattr(self, "feed_holder", None),
                       getattr(self, "composer", None)):
            if widget is not None:
                self._register_drop_target(widget)
        self._dnd_installed = True
        return self._dnd_available

    def _register_drop_target(self, widget):
        """Повесить приём файлов на ``widget`` и всех его потомков.

        tkdnd доставляет события конкретному виджету под курсором и не
        всплывает к родителю, поэтому Label внутри пузыря без регистрации
        «съел» бы перетаскивание. Обходим дерево итеративно (без глубокой
        рекурсии) и запоминаем уже привязанные виджеты.
        """
        if widget is None or self._closed:
            return
        stack = [widget]
        while stack:
            current = stack.pop()
            try:
                key = str(current)
            except tk.TclError:
                continue
            if key not in self._dnd_bound:
                self._dnd_bound.add(key)
                try:
                    current.drop_target_register(*self._dnd_types)
                    current.dnd_bind("<<Drop>>", self._on_drop)
                    current.dnd_bind("<<DropEnter>>", self._on_drop_enter)
                    current.dnd_bind("<<DropLeave>>", self._on_drop_leave)
                except (tk.TclError, AttributeError):
                    continue
            try:
                stack.extend(current.winfo_children())
            except tk.TclError:
                continue

    def _on_drop_enter(self, _event=None):
        """Курсор с файлами вошёл в drop-зону: подсветка и подсказка."""
        self._set_drop_active(True)
        return "copy"          # tkdnd ждёт действие, иначе drop не примут

    def _on_drop_leave(self, _event=None):
        """Курсор ушёл из drop-зоны: вернуть обычную рамку."""
        self._set_drop_active(False)
        return None

    def _set_drop_active(self, active):
        """Включить/выключить циановую подсветку ленты и композера."""
        active = bool(active and not self._closed)
        if active == self._drop_active:
            return
        self._drop_active = active
        try:
            if active:
                self.composer.set_glow(self.p["cyan"])
                self.feed_holder.configure(
                    highlightbackground=self.p["cyan"])
                self.drop_hint.grid()
            else:
                # Композер мог быть в фокусе — тогда возвращаем не пустую
                # рамку, а обычное циановое свечение поля ввода.
                focused = False
                try:
                    focused = self.focus_get() is self.input
                except (tk.TclError, AttributeError):
                    focused = False
                if focused:
                    self.composer.set_glow(self.p["cyan"])
                else:
                    self.composer.clear_glow()
                    self.composer.set_border(
                        ai_hud.mix(ai_hud.mode_color(self._mode),
                                   self.p["border"], 0.45))
                self.feed_holder.configure(
                    highlightbackground=self.p["bg"])
                self.drop_hint.grid_remove()
        except (tk.TclError, AttributeError):
            pass

    def _on_drop(self, event):
        """Файлы брошены: развернуть папки, проверить лимиты и прикрепить."""
        self._set_drop_active(False)
        if self._closed:
            return "copy"
        data = getattr(event, "data", "")
        if isinstance(data, (list, tuple)):
            items = [str(item) for item in data]
        else:
            text = str(data or "")
            try:
                items = list(self.tk.splitlist(text))
            except (tk.TclError, ValueError):
                items = [text] if text else []
            # Один путь с пробелами без фигурных скобок Tcl разрежет на части:
            # если исходная строка существует как файл, считаем её одним путём.
            if len(items) > 1 and text and not text.lstrip().startswith("{"):
                try:
                    if Path(text).expanduser().exists():
                        items = [text]
                except OSError:
                    pass
        self._attach_dropped_paths(items)
        return "copy"

    def _attach_dropped_paths(self, items):
        """Прикрепить пути из drop-события с теми же лимитами, что у скрепки."""
        if not items:
            return [], []
        if self.blocked or self.busy or self._agent_busy:
            self._flash_notice("Дождитесь ответа или нажмите «Стоп».")
            return [], ["busy"]
        files, skipped = expand_dropped_paths(items)
        if not files:
            self._flash_notice(
                "Поддерживаемые файлы не найдены. Можно прикрепить txt, md, "
                "json, csv, py, log, docx, pdf, png, jpg, jpeg или webp.")
            return [], ["unsupported"]
        added, errors = [], []
        for path in files:
            if len(self._pending_attachments) >= ATTACH_MAX_FILES:
                errors.append(
                    f"Можно прикрепить не больше {ATTACH_MAX_FILES} файлов.")
                break
            try:
                added.append(append_attachment(self._pending_attachments, path))
            except AttachmentError as exc:
                errors.append(str(exc))
            except Exception as exc:       # noqa: BLE001 - drop не должен падать
                errors.append(
                    f"Не удалось прикрепить «{Path(path).name}»: {exc}")
        self._render_pending_attachments()
        # Итог одним тостом: ошибки/пропуски не открывают модальных окон.
        parts = []
        if added:
            parts.append(f"Прикреплено файлов: {len(added)}.")
            if len(files) > len(added):
                parts.append(f"Найдено файлов: {len(files)}.")
        if errors:
            parts.append(" ".join(dict.fromkeys(errors[:2])))
        if skipped:
            parts.append(f"Пропущено файлов: {skipped}.")
        if parts:
            self._flash_notice(" ".join(parts)[:240])
        self._update_char_count()
        self._schedule_cost_estimate()
        return added, errors

    def _on_input_focus(self, _event=None):
        try:
            # Двухслойное свечение рамки + магентовая кнопка отправки:
            # акценты активных элементов — магента, данные остаются цианом.
            self.composer.set_glow(self.p["cyan"])
            self.btn_send.set_accent(self.p["magenta"])
        except (tk.TclError, AttributeError):
            pass

    def _on_input_blur(self, _event=None):
        try:
            self.composer.clear_glow()
            self.composer.set_border(
                ai_hud.mix(ai_hud.mode_color(self._mode),
                           self.p["border"], 0.45))
            self.btn_send.set_accent(self.p["cyan"])
        except (tk.TclError, AttributeError):
            pass

    def _on_input_key(self, _event=None):
        self._update_char_count()
        self._schedule_cost_estimate()

    def _update_char_count(self, value=None):
        """Счётчик символов в правом краю композера."""
        if value is None:
            value = len(self._input_value())
        try:
            limit = 8000
            color = (self.p["red"] if value > limit else
                     self.p["amber"] if value > limit * 0.9 else self.p["dim"])
            self.char_count.configure(text=f"{value} / {limit:,}".replace(",", " "),
                                      fg=color)
        except (tk.TclError, AttributeError):
            pass
        try:
            self.attach_count.configure(
                text=(f"{len(self._pending_attachments)} файл(а)"
                      if self._pending_attachments else ""))
        except (tk.TclError, AttributeError):
            pass

    # ------------------------------------------------------------------ рейл
    def _build_sidebar(self, parent):
        """Левый рейл сессий: «Новый чат», разделы ЧАТЫ/АГЕНТЫ и действия.

        Разделы видны всегда: пустой список подписан «нет чатов»/«нет
        агентов». Кнопка «Новый чат» создаёт чат в активном режиме, а
        маленькие «+ЧАТ»/«+АГЕНТ» — в указанном, не переключая режим
        заранее.
        """
        p = self.p
        rail = tk.Frame(parent, bg=p["panel"], width=self._px(232),
                        highlightthickness=1, highlightbackground=p["border"],
                        bd=0)
        rail.grid(row=0, column=0, sticky="ns")
        # Панель не должна раздуваться от длинных названий чатов.
        # Дети рейла упакованы pack, поэтому гасим именно pack-пропагацию.
        rail.pack_propagate(False)

        head = tk.Frame(rail, bg=p["panel"])
        head.pack(fill=tk.X, padx=self._px(10),
                  pady=(self._px(10), self._px(6)))
        tk.Label(head, text="СЕССИИ", bg=p["panel"], fg=p["muted"],
                 font=self._mono(7, True), anchor="w").pack(side=tk.LEFT)
        self.rail_count = tk.Label(
            head, text="0", bg=p["panel"], fg=p["dim"],
            font=self._mono(7), anchor="e")
        self.rail_count.pack(side=tk.RIGHT)

        self.btn_new_chat = ai_hud.HudButton(
            rail, self._scale, "＋ НОВЫЙ ЧАТ", self.new_chat,
            variant="primary", height=self._px(32), padx=10,
            font=self._head(9), bg=p["panel"])
        self.btn_new_chat.pack(fill=tk.X, padx=self._px(8),
                               pady=(0, self._px(4)))

        # Явное создание: не зависит от того, какой сегмент включён сверху.
        quick = tk.Frame(rail, bg=p["panel"])
        quick.pack(fill=tk.X, padx=self._px(8), pady=(0, self._px(4)))
        self.btn_new_chat_mode = ai_hud.HudButton(
            quick, self._scale, "+ЧАТ", lambda: self.new_chat(MODE_CHAT),
            variant="ghost", height=self._px(24), padx=6,
            font=self._mono(7, True), bg=p["panel"])
        self.btn_new_chat_mode.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.btn_new_agent_mode = ai_hud.HudButton(
            quick, self._scale, "+АГЕНТ", lambda: self.new_chat(MODE_AGENT),
            variant="ghost", height=self._px(24), padx=6,
            font=self._mono(7, True), fg=p["magenta"], bg=p["panel"])
        self.btn_new_agent_mode.pack(side=tk.LEFT, fill=tk.X, expand=True,
                                     padx=(self._px(4), 0))

        list_holder = tk.Frame(rail, bg=p["panel"])
        list_holder.pack(fill=tk.BOTH, expand=True,
                         padx=self._px(4), pady=(self._px(4), 0))
        self._chat_list_holder = list_holder
        self.chat_canvas = tk.Canvas(
            list_holder, bg=p["panel"], highlightthickness=0, bd=0,
            width=self._px(196))
        self.chat_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.chat_scroll = ttk.Scrollbar(
            list_holder, orient="vertical", command=self.chat_canvas.yview,
            style="Vertical.TScrollbar")
        self._chat_scroll_visible = True
        self.chat_canvas.configure(yscrollcommand=self.chat_scroll.set)
        self.chat_list = tk.Frame(self.chat_canvas, bg=p["panel"])
        self._chat_window = self.chat_canvas.create_window(
            (0, 0), window=self.chat_list, anchor="nw")
        self.chat_list.bind(
            "<Configure>", lambda _e: self._on_chat_list_configure(), add="+")
        self.chat_canvas.bind(
            "<Configure>", lambda e: self._on_chat_canvas_configure(e), add="+")

        # ---- два постоянных раздела: «ЧАТЫ» и «АГЕНТЫ»
        self.chat_sections = {}
        self.chat_section_headers = {}
        self.chat_section_bodies = {}
        self.chat_section_empty = {}
        self.chat_section_counts = {}
        for mode_key, title, empty_text in (
                (MODE_CHAT, "ЧАТЫ", "нет чатов"),
                (MODE_AGENT, "АГЕНТЫ", "нет агентов")):
            section = tk.Frame(self.chat_list, bg=p["panel"])
            section.pack(fill=tk.X, pady=(self._px(7), self._px(1)))
            header_row = tk.Frame(section, bg=p["panel"])
            header_row.pack(fill=tk.X, padx=(self._px(8), self._px(8)))
            header = tk.Label(
                header_row, text=title, bg=p["panel"], fg=p["dim"],
                font=self._mono(7, True), anchor="w")
            header.pack(side=tk.LEFT)
            count = tk.Label(
                header_row, text="0", bg=p["panel"], fg=p["dim"],
                font=self._mono(7), anchor="e")
            count.pack(side=tk.RIGHT)
            body = tk.Frame(section, bg=p["panel"])
            body.pack(fill=tk.X, pady=(self._px(2), 0))
            empty = tk.Label(
                section, text=empty_text, bg=p["panel"],
                fg=p["dim"], font=self._mono(7), anchor="w")
            # Пустая подпись живёт между заголовком и телом раздела.
            empty.pack(fill=tk.X, padx=self._px(10), pady=(self._px(1), 0))
            body.pack_forget()
            body.pack(fill=tk.X, pady=(self._px(2), 0))
            self.chat_sections[mode_key] = section
            self.chat_section_headers[mode_key] = header
            self.chat_section_bodies[mode_key] = body
            self.chat_section_empty[mode_key] = empty
            self.chat_section_counts[mode_key] = count

        bottom = tk.Frame(rail, bg=p["panel"])
        bottom.pack(side=tk.BOTTOM, fill=tk.X, padx=self._px(8),
                    pady=(self._px(6), self._px(8)))
        self.btn_rename_chat = ai_hud.HudButton(
            bottom, self._scale, "Переименовать", self.rename_chat_dialog,
            variant="ghost", height=self._px(26), padx=8,
            font=self._mono(8), bg=p["panel"])
        self.btn_rename_chat.pack(fill=tk.X)
        self.btn_delete_chat = ai_hud.HudButton(
            bottom, self._scale, "Удалить", self.delete_chat_dialog,
            variant="danger", height=self._px(26), padx=8,
            font=self._mono(8), bg=p["panel"])
        self.btn_delete_chat.pack(fill=tk.X, pady=(self._px(3), 0))
        return rail

    # --------------------------------------------------------------- инспектор
    def _build_inspector(self, parent):
        """Правый «Пульт»: сессия, токены, инструменты, подтверждения, связь."""
        p = self.p
        outer = ai_hud.HudPanel(
            parent, self._scale, bg=p["panel"], border=p["border"],
            brackets=True)
        outer.grid(row=0, column=2, sticky="nsew", padx=(self._px(6), 0))
        # Ширина инспектора фиксирована, содержимое упаковано pack.
        outer.pack_propagate(False)
        outer.configure(width=self._px(264))
        self.inspector = outer

        head = tk.Frame(outer.content, bg=p["panel"])
        head.pack(fill=tk.X, padx=self._px(12), pady=(self._px(10), self._px(6)))
        tk.Label(head, text="ПУЛЬТ", bg=p["panel"], fg=p["text"],
                 font=self._head(11), anchor="w").pack(side=tk.LEFT)
        tk.Label(head, text="HUD", bg=p["panel"], fg=p["dim"],
                 font=self._mono(7, True), anchor="w").pack(
                     side=tk.LEFT, padx=(self._px(6), 0))
        self.btn_collapse = ai_hud.HudButton(
            head, self._scale, "▸", self.toggle_inspector, variant="subtle",
            width=self._px(20), height=self._px(20),
            font=self._head(10), fg=p["muted"], bg=p["panel"])
        self.btn_collapse.pack(side=tk.RIGHT)
        ai_hud.rule(outer.content, p["border"]).pack(fill=tk.X,
                                                    padx=self._px(12))

        # Содержимое «Пульта» прокручивается: при 150 % DPI секций больше,
        # чем высоты окна, и ни одна строка не должна обрезаться.
        holder = tk.Frame(outer.content, bg=p["panel"])
        holder.pack(fill=tk.BOTH, expand=True, padx=self._px(12),
                    pady=(self._px(4), self._px(2)))
        self._inspector_holder = holder
        self.inspector_canvas = tk.Canvas(
            holder, bg=p["panel"], highlightthickness=0, bd=0,
            takefocus=False)
        self.inspector_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self._inspector_scroll_visible = False
        self.inspector_scroll = ttk.Scrollbar(
            holder, orient="vertical", command=self.inspector_canvas.yview,
            style="Vertical.TScrollbar")
        self.inspector_canvas.configure(yscrollcommand=self.inspector_scroll.set)
        body = tk.Frame(self.inspector_canvas, bg=p["panel"])
        self._inspector_window = self.inspector_canvas.create_window(
            (0, 0), window=body, anchor="nw")
        body.bind("<Configure>", self._on_inspector_inner_configure, add="+")
        self.inspector_canvas.bind(
            "<Configure>", self._on_inspector_canvas_configure, add="+")
        self._inspector_body = body

        # ---- СЕССИЯ
        section = ai_hud.Section(body, self._scale, "СЕССИЯ", color=p["magenta"])
        section.pack(fill=tk.X, pady=(0, self._px(6)))
        self.insp_session_id = ai_hud.StatRow(
            section.body, self._scale, "ID", "—")
        self.insp_session_id.pack(fill=tk.X)
        self.insp_mode = ai_hud.StatRow(
            section.body, self._scale, "РЕЖИМ", "ЧАТ")
        self.insp_mode.pack(fill=tk.X)
        self.insp_model = ai_hud.StatRow(
            section.body, self._scale, "МОДЕЛЬ", DEFAULT_AGENT_MODEL)
        self.insp_model.pack(fill=tk.X)
        self.insp_workspace = ai_hud.StatRow(
            section.body, self._scale, "ПАПКА", "—")
        self.insp_workspace.pack(fill=tk.X)
        self.btn_inspector_folder = ai_hud.HudButton(
            section.body, self._scale, "СМЕНИТЬ ПАПКУ",
            self.change_workspace, variant="ghost",
            height=self._px(24), padx=6, font=self._mono(7, True),
            fg=p["cyan"], bg=p["panel"])
        self.btn_inspector_folder.pack(fill=tk.X, pady=(self._px(4), 0))

        # ---- МОДЕЛЬ
        # Список из state["models"]: одна модель — неизменяемая строка с ценой,
        # несколько — кликабельные строки. Выбор хранится в конфиге (ai_model)
        # и передаётся в AgentEngine(model=...).
        section = ai_hud.Section(body, self._scale, "МОДЕЛЬ", color=p["magenta"])
        section.pack(fill=tk.X, pady=(0, self._px(6)))
        self.insp_models_frame = tk.Frame(section.body, bg=p["panel"])
        self.insp_models_frame.pack(fill=tk.X)
        self._render_models()

        # ---- ГЛУБОКОЕ МЫШЛЕНИЕ
        section = ai_hud.Section(body, self._scale, "МЫШЛЕНИЕ",
                                 color=p["magenta"])
        section.pack(fill=tk.X, pady=(0, self._px(6)))
        think_head = tk.Frame(section.body, bg=p["panel"])
        think_head.pack(fill=tk.X)
        tk.Label(think_head, text="ГЛУБОКОЕ МЫШЛЕНИЕ", bg=p["panel"],
                 fg=p["text"], font=self._mono(7, True), anchor="w").pack(
                     side=tk.LEFT)
        switch = tk.Frame(think_head, bg=p["panel"])
        switch.pack(side=tk.RIGHT)
        self.btn_thinking_off = ai_hud.HudButton(
            switch, self._scale, "ВЫКЛ", lambda: self.set_thinking(False),
            variant="ghost", height=self._px(20), padx=5,
            font=self._mono(7, True), fg=p["muted"], bg=p["panel"])
        self.btn_thinking_off.pack(side=tk.LEFT)
        self.btn_thinking_on = ai_hud.HudButton(
            switch, self._scale, "ВКЛ", lambda: self.set_thinking(True),
            variant="ghost", height=self._px(20), padx=5,
            font=self._mono(7, True), fg=p["muted"], bg=p["panel"])
        self.btn_thinking_on.pack(side=tk.LEFT, padx=(self._px(3), 0))
        self.insp_thinking_hint = tk.Label(
            section.body, text="", bg=p["panel"], fg=p["dim"],
            font=self._mono(7), anchor="w", justify="left",
            wraplength=self._px(228))
        self.insp_thinking_hint.pack(fill=tk.X, pady=(self._px(3), 0))
        self._render_thinking_controls()

        # ---- ВИД: скан-линии ленты (включаются/выключаются на лету)
        section = ai_hud.Section(body, self._scale, "ВИД", color=p["magenta"])
        section.pack(fill=tk.X, pady=(0, self._px(6)))
        self.btn_scanlines = ai_hud.HudButton(
            section.body, self._scale, "СКАН-ЛИНИИ: ВКЛ",
            self.toggle_scanlines, variant="ghost", height=self._px(24),
            padx=6, font=self._mono(7, True), fg=p["magenta"],
            bg=p["panel"])
        self.btn_scanlines.pack(fill=tk.X)
        self.scanlines_hint = tk.Label(
            section.body, text="имитация ЭЛТ · шаг 3 px · ~4 %",
            bg=p["panel"], fg=p["dim"], font=self._mono(7), anchor="w")
        self.scanlines_hint.pack(fill=tk.X, pady=(self._px(3), 0))
        self._render_scanline_controls()

        # ---- ТОКЕНЫ
        section = ai_hud.Section(body, self._scale, "ТОКЕНЫ · ХОД",
                                 color=p["magenta"])
        section.pack(fill=tk.X, pady=(0, self._px(6)))
        self.insp_turn_in = ai_hud.StatRow(
            section.body, self._scale, "ВХОД", "0")
        self.insp_turn_in.pack(fill=tk.X)
        self.insp_turn_out = ai_hud.StatRow(
            section.body, self._scale, "ВЫХОД", "0")
        self.insp_turn_out.pack(fill=tk.X)
        self.insp_turn_charged = ai_hud.StatRow(
            section.body, self._scale, "СПИСАНО", "0")
        self.insp_turn_charged.pack(fill=tk.X)
        ai_hud.rule(section.body, p["border"]).pack(
            fill=tk.X, pady=(self._px(5), self._px(4)))
        tk.Label(section.body, text="ЗА СЕССИЮ", bg=p["panel"], fg=p["dim"],
                 font=self._mono(7, True), anchor="w").pack(
                     fill=tk.X, pady=(0, self._px(2)))
        self.insp_session_total = ai_hud.StatRow(
            section.body, self._scale, "СУММА", "0 t")
        self.insp_session_total.pack(fill=tk.X)
        self.insp_session_cost = ai_hud.StatRow(
            section.body, self._scale, "СТОИМОСТЬ", "0 ₽")
        self.insp_session_cost.pack(fill=tk.X)
        self.insp_balance = ai_hud.StatRow(
            section.body, self._scale, "БАЛАНС", "—")
        self.insp_balance.pack(fill=tk.X)

        # ---- ИНСТРУМЕНТЫ
        section = ai_hud.Section(body, self._scale, "ИНСТРУМЕНТЫ",
                                 color=p["magenta"])
        section.pack(fill=tk.X, pady=(0, self._px(6)))
        self.insp_tools_frame = tk.Frame(section.body, bg=p["panel"])
        self.insp_tools_frame.pack(fill=tk.X)
        self._tools_section = section
        self.insp_tools_total = tk.Label(
            section.body, text="0 вызовов", bg=p["panel"], fg=p["dim"],
            font=self._mono(7), anchor="w")
        # Короткая строка вместо подписи под композером: где именно
        # выполняются инструменты. Текст зависит от режима (см. _apply_mode).
        self.insp_local_note = tk.Label(
            section.body, text="инструменты выполняются на этом ПК",
            bg=p["panel"], fg=p["dim"], font=self._mono(7), anchor="w",
            justify="left", wraplength=self._px(228))
        self.insp_local_note.pack(fill=tk.X, pady=(self._px(3), 0))

        # ---- ПОДТВЕРЖДЕНИЯ
        section = ai_hud.Section(body, self._scale, "ПОДТВЕРЖДЕНИЯ",
                                 color=p["magenta"])
        section.pack(fill=tk.X, pady=(0, self._px(6)))
        self.insp_approvals = ai_hud.StatRow(
            section.body, self._scale, "ЗА СЕГОДНЯ", "0")
        self.insp_approvals.pack(fill=tk.X)
        self.insp_approvals_allowed = ai_hud.StatRow(
            section.body, self._scale, "РАЗРЕШЕНО", "0")
        self.insp_approvals_allowed.pack(fill=tk.X)
        self.insp_approvals_denied = ai_hud.StatRow(
            section.body, self._scale, "ЗАПРЕЩЕНО", "0")
        self.insp_approvals_denied.pack(fill=tk.X)
        self.insp_approvals_last = tk.Label(
            section.body, text="", bg=p["panel"], fg=p["dim"],
            font=self._mono(7), anchor="w")
        self.insp_approvals_last.pack_forget()

        # ---- СВЯЗЬ
        section = ai_hud.Section(body, self._scale, "СВЯЗЬ", color=p["magenta"])
        section.pack(fill=tk.X)
        self.insp_server = ai_hud.StatRow(
            section.body, self._scale, "СЕРВЕР", "—")
        self.insp_server.pack(fill=tk.X)
        self.insp_latency = ai_hud.StatRow(
            section.body, self._scale, "ЗАДЕРЖКА", "— мс")
        self.insp_latency.pack(fill=tk.X)
        self.insp_runtime = ai_hud.StatRow(
            section.body, self._scale, "РАНТАЙМ", "—")
        self.insp_runtime.pack(fill=tk.X)
        self.insp_connection = ai_hud.StatRow(
            section.body, self._scale, "СТАТУС", "OFFLINE")
        self.insp_connection.pack(fill=tk.X)
        # Кнопка диагностики: DNS → TCP → HTTPS → AI → поток, отчёт по шагам.
        self.btn_diag = ai_hud.HudButton(
            section.body, self._scale, "ПРОВЕРИТЬ СЕТЬ",
            self.run_network_diagnostics, variant="ghost",
            height=self._px(24), padx=6, font=self._mono(7, True),
            fg=p["cyan"], bg=p["panel"])
        self.btn_diag.pack(fill=tk.X, pady=(self._px(4), 0))
        self.diag_frame = tk.Frame(section.body, bg=p["panel"])
        self.diag_frame.pack(fill=tk.X, pady=(self._px(3), 0))

    def _on_inspector_inner_configure(self, _event=None):
        try:
            self.inspector_canvas.configure(
                scrollregion=self.inspector_canvas.bbox("all"))
        except tk.TclError:
            return
        self._sync_inspector_scroll()

    def _on_inspector_canvas_configure(self, event):
        try:
            self.inspector_canvas.itemconfigure(
                self._inspector_window, width=max(1, event.width))
        except tk.TclError:
            return
        self._sync_inspector_scroll()

    def _sync_inspector_scroll(self):
        """Скроллбар «Пульта» виден только при переполнении (маленькое окно)."""
        if self._closed:
            return
        try:
            content = int(self._inspector_body.winfo_reqheight())
            visible = int(self.inspector_canvas.winfo_height())
            if visible <= 1:
                return
            need = content > visible + 1
            if need == getattr(self, "_inspector_scroll_visible", False):
                return
            self._inspector_scroll_visible = need
            if need:
                self.inspector_scroll.pack(side=tk.RIGHT, fill=tk.Y)
            else:
                self.inspector_scroll.pack_forget()
        except (tk.TclError, AttributeError, TypeError, ValueError):
            pass

    def _scroll_inspector(self, event):
        """Колесо над инспектором листает «Пульт», а не ленту."""
        steps = self._wheel_steps(event)
        if not steps:
            return
        try:
            self.inspector_canvas.yview_scroll(steps, "units")
        except (tk.TclError, AttributeError):
            pass

    def toggle_inspector(self):
        """Свернуть/развернуть правый инспектор кнопкой «ПУЛЬТ»."""
        if self._closed:
            return self._inspector_open
        return self.set_inspector_open(not self._inspector_open)

    def set_inspector_open(self, opened, *, save=True):
        """Задать состояние «Пульта» (развернуть/свернуть) и применить его."""
        if self._closed:
            return self._inspector_open
        self._inspector_open = bool(opened)
        self._apply_inspector_open()
        # Состояние «Пульта» запоминается вместе с режимом.
        if save:
            self._save_mode_state()
        return self._inspector_open

    def _apply_inspector_open(self):
        """Показать/скрыть инспектор по ``self._inspector_open``."""
        try:
            if self._inspector_open:
                self.inspector.grid()
            else:
                self.inspector.grid_remove()
        except (tk.TclError, AttributeError):
            pass
        try:
            self.btn_inspector.set_text(
                "ПУЛЬТ ▸" if self._inspector_open else "ПУЛЬТ ◂")
        except (tk.TclError, AttributeError):
            pass
        try:
            self.after_idle(self._sync_inspector_scroll)
        except tk.TclError:
            pass

    def _refresh_inspector(self):
        """Обновить показатели «Пульта» из состояния окна."""
        if self._closed:
            return
        try:
            chat = self._active_chat() or {}
            session_id = str(chat.get("dsh_session_id") or "")
            mode = str(chat.get("mode") or self._mode)
            turn = self._turn_usage
            session = self._session_usage
            total = int(session.get("in", 0)) + int(session.get("out", 0))
            cost = float(session.get("charged", 0)) * self.rub_per_million / 1e6
            balance = self.balance
            base = self._engine_base_url()
            server = base or "—"
            if base:
                try:
                    server = urlparse(base).netloc or base
                except ValueError:
                    pass
            self.insp_session_id.set(session_id[-8:] if session_id else "—")
            self.insp_mode.set(
                "АГЕНТ" if mode == MODE_AGENT else "ЧАТ",
                ai_hud.mode_color(mode))
            self.insp_model.set(self._agent_model())
            self.insp_workspace.set(_short_path(self._workspace, 20))
            self.insp_turn_in.set(format_number(turn.get("in", 0)))
            self.insp_turn_out.set(format_number(turn.get("out", 0)))
            self.insp_turn_charged.set(
                format_number(turn.get("charged", 0)),
                self.p["amber"] if turn.get("charged") else self.p["text"])
            self.insp_session_total.set(f"{format_number(total)} t")
            self.insp_session_cost.set(f"{format_rub(cost)} ₽")
            self.insp_balance.set(
                ("—" if balance is None else f"{format_number(balance)} t"),
                self.p["red"] if (balance is not None
                                  and balance < self.min_charge) else self.p["text"])
            self.insp_server.set(_short_path(server, 18))
            self.insp_latency.set(
                ("— мс" if self._state_latency_ms is None
                 else f"{self._state_latency_ms} мс"))
            runtime_color = {"OK": self.p["lime"], "ОШИБКА": self.p["red"],
                             "ЗАНЯТ": self.p["amber"]}.get(
                                 self._runtime_state, self.p["muted"])
            self.insp_runtime.set(self._runtime_state, runtime_color)
            self.insp_connection.set(
                "ONLINE" if self._online else "OFFLINE",
                self.p["lime"] if self._online else self.p["red"])
            approvals = self._approvals
            allowed = int(approvals.get("allowed", 0))
            denied = int(approvals.get("denied", 0))
            self.insp_approvals.set(str(int(approvals.get("today", 0))))
            self.insp_approvals_allowed.set(
                str(allowed), self.p["lime"] if allowed else self.p["muted"])
            self.insp_approvals_denied.set(
                str(denied), self.p["red"] if denied else self.p["muted"])
            last = str(approvals.get("last") or "")
            self.insp_approvals_last.configure(
                text=("последнее: " + _short_path(last, 24)) if last else "")
            if last and not self.insp_approvals_last.winfo_manager():
                self.insp_approvals_last.pack(fill=tk.X,
                                              pady=(self._px(2), 0))
            elif not last and self.insp_approvals_last.winfo_manager():
                self.insp_approvals_last.pack_forget()
            try:
                self.rail_count.configure(
                    text=str(len(self._store.get("chats") or [])))
            except (tk.TclError, AttributeError):
                pass
        except (tk.TclError, AttributeError, KeyError, TypeError, ValueError):
            pass
        # Динамические строки «Пульта» тоже должны принимать колесо.
        self._bind_wheel(getattr(self, "_inspector_body", None), "inspector")

    # ------------------------------------------------- мышление и модель
    def _render_models(self):
        """Нарисовать список моделей из ``state["models"]`` с ценами.

        Одна модель — неизменяемая строка «id · цена»; несколько — строки-
        кнопки, выбранная подсвечена. Выбор уходит в ``ai_model``.
        """
        frame = getattr(self, "insp_models_frame", None)
        if frame is None:
            return
        try:
            for child in frame.winfo_children():
                child.destroy()
            self._model_buttons = []
            self._insp_model_single = None
            models = list(self._models or [])
            if not models:
                tk.Label(frame, text="—", bg=self.p["panel"],
                         fg=self.p["dim"], font=self._mono(7),
                         anchor="w").pack(fill=tk.X)
                return
            if len(models) == 1:
                item = models[0]
                row = tk.Frame(frame, bg=self.p["panel"])
                row.pack(fill=tk.X)
                tk.Label(row, text=str(item.get("id") or "—"),
                         bg=self.p["panel"], fg=self.p["text"],
                         font=self._mono(8, True), anchor="w").pack(side=tk.LEFT)
                price = item.get("price_per_million")
                tk.Label(row, text=self._price_text(price),
                         bg=self.p["panel"], fg=self.p["cyan"],
                         font=self._mono(7), anchor="e").pack(side=tk.RIGHT)
                self._insp_model_single = row
                tk.Label(frame, text="единственная модель", bg=self.p["panel"],
                         fg=self.p["dim"], font=self._mono(7),
                         anchor="w").pack(fill=tk.X)
                return
            for item in models:
                model_id = str(item.get("id") or "").strip()
                if not model_id:
                    continue
                selected = model_id == self._agent_model()
                btn = ai_hud.HudButton(
                    frame, self._scale,
                    f"{model_id} · {self._price_text(item.get('price_per_million'))}",
                    lambda mid=model_id: self.set_model(mid),
                    variant=("primary" if selected else "ghost"),
                    height=self._px(22), padx=5,
                    font=self._mono(7, True),
                    fg=self.p["text"], bg=self.p["panel"], anchor="w")
                btn.pack(fill=tk.X, pady=(0, self._px(2)))
                self._model_buttons.append((model_id, btn))
            self._bind_wheel(frame, "inspector")
        except (tk.TclError, AttributeError, TypeError, ValueError):
            pass

    def _price_text(self, price):
        """Цена модели: «150 ₽ за 1 млн» (или «—»)."""
        try:
            value = float(price)
        except (TypeError, ValueError):
            return "—"
        return f"{format_number(round(value))} {MODEL_PRICE_SUFFIX}"

    def _render_thinking_controls(self):
        """Показать тумблер мышления: доступен/заблокирован и предупреждение."""
        if self._closed:
            return
        allowed = bool(self._thinking_allowed)
        on = bool(self._thinking)
        try:
            for btn, active in ((getattr(self, "btn_thinking_off", None),
                                 not on),
                                (getattr(self, "btn_thinking_on", None), on)):
                if btn is None:
                    continue
                btn.variant = "primary" if active and allowed else "ghost"
                btn.set_enabled(allowed)
                btn._draw()
            hint = getattr(self, "insp_thinking_hint", None)
            if hint is None:
                return
            if not allowed:
                hint.configure(text=THINKING_LOCKED, fg=self.p["red"])
            elif on:
                hint.configure(text=THINKING_WARNING, fg=self.p["amber"])
            else:
                hint.configure(text=THINKING_IDLE, fg=self.p["dim"])
        except (tk.TclError, AttributeError):
            pass

    def set_thinking(self, enabled, *, save=True):
        """Тумблер «Глубокое мышление»: сохранить выбор и пересоздать движок.

        Мышление — стартовый параметр SDK, поэтому движок закрывается сразу,
        а следующий запрос создаст его заново с тем же ``dsh_session_id``.
        Если админ запретил — тумблер неактивен, значение не меняется.
        """
        if self._closed:
            return False
        if not self._thinking_allowed:
            self._flash_notice("Глубокое мышление отключено администратором.")
            self._render_thinking_controls()
            return False
        if self._agent_busy or self.busy:
            self._flash_notice("Дождитесь ответа или нажмите «Стоп».")
            self._render_thinking_controls()
            return False
        value = bool(enabled)
        if value == self._thinking and self._thinking_pref is not None:
            return True
        self._thinking_pref = value
        self._thinking = value
        if save:
            self._save_mode_state()
        # Старый движок создан с другим reasoning_effort — закрываем.
        self._close_engine()
        self._render_thinking_controls()
        self._refresh_inspector()
        # Оценка стоимости учитывает множитель мышления — пересчитать.
        self._schedule_cost_estimate()
        self._flash_notice(
            "Глубокое мышление включено." if value
            else "Глубокое мышление выключено.")
        return True

    def set_model(self, model_id, *, save=True):
        """Выбрать модель из ``state["models"]``; пересоздать движок."""
        if self._closed:
            return False
        model_id = str(model_id or "").strip()
        ids = [str(item.get("id") or "").strip() for item in self._models or []]
        if not model_id or model_id not in ids:
            return False
        if self._agent_busy or self.busy:
            self._flash_notice("Дождитесь ответа или нажмите «Стоп».")
            return False
        if model_id == self._selected_model:
            return True
        self._selected_model = model_id
        if save:
            self._save_mode_state()
        # Модель — параметр создания движка: закрываем, новый поднимется при
        # следующей отправке с тем же id сессии.
        self._close_engine()
        self._render_models()
        self._refresh_inspector()
        return True

    def _apply_ai_preferences(self, state):
        """Применить ``thinking_allowed/default`` и ``models`` из /ai/state."""
        allowed = bool(state.get("thinking_allowed"))
        self._thinking_allowed = allowed
        previous = bool(self._thinking)
        if self._thinking_pref is None and allowed:
            self._thinking_pref = bool(state.get("thinking_default"))
        wanted = bool(self._thinking_pref) and allowed
        # Админ запретил, а у пользователя было включено: честно показываем
        # «Выкл» и пишем предупреждение в engine.log (без ошибки в ленте).
        if allowed:
            self._thinking_locked_logged = False
        elif bool(self._thinking_pref) and not self._thinking_locked_logged:
            self._thinking_locked_logged = True
            self._log_thinking_locked()
        if previous and not wanted and not allowed:
            # Движок мог быть создан с reasoning_effort=high — закрываем,
            # чтобы следующий ход не отправил запрещённый параметр.
            if not (self._agent_busy or self.busy):
                self._close_engine()
        self._thinking = wanted

        models = []
        raw = state.get("models")
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                model_id = str(item.get("id") or "").strip()
                if not model_id:
                    continue
                models.append({"id": model_id,
                               "price_per_million": item.get("price_per_million")})
        if not models:
            default_model = str(state.get("model") or "").strip()
            if default_model:
                models = [{"id": default_model,
                           "price_per_million": state.get("rub_per_million")}]
        self._models = models
        ids = [item["id"] for item in models]
        if self._selected_model not in ids:
            server_model = str(state.get("model") or "").strip()
            self._selected_model = (server_model if server_model in ids
                                    else (ids[0] if ids else ""))
        self._render_models()
        self._render_thinking_controls()
        # Тариф и множитель мышления могли измениться — оценка стоимости
        # должна обновиться, даже если текст уже введён.
        self._schedule_cost_estimate()

    def _log_thinking_locked(self):
        """Предупреждение в engine.log: мышление выключено администратором."""
        try:
            from ..ai_engine import log_warning
            log_warning("thinking: администратор запретил глубокое мышление — "
                        "тумблер принудительно выключен")
        except Exception:           # noqa: BLE001 - журнал не должен мешать UI
            pass

    # ---------------------------------------------------- диагностика сети
    def run_network_diagnostics(self):
        """Запустить проверку сети в фоне и показать отчёт по шагам."""
        if self._closed or self._diag_busy:
            return None
        self._diag_busy = True
        self._diag_report = None
        try:
            self.btn_diag.set_text("ПРОВЕРЯЮ…")
            self.btn_diag.set_enabled(False)
        except (tk.TclError, AttributeError):
            pass
        self._render_diag_placeholder("Проверяю сеть: DNS → TCP → HTTPS → "
                                      "AI → поток…")
        client = self.client
        model = self._agent_model()

        def worker():
            fn = getattr(client, "diagnostics", None)
            if callable(fn):
                return fn(model=model)
            return diagnose_network(getattr(client, "api", None), model=model)

        self._submit(worker, "diag")
        return True

    def _render_diag_placeholder(self, text):
        frame = getattr(self, "diag_frame", None)
        if frame is None:
            return
        try:
            for child in frame.winfo_children():
                child.destroy()
            tk.Label(frame, text=text, bg=self.p["panel"], fg=self.p["dim"],
                     font=self._mono(7), anchor="w", justify="left",
                     wraplength=self._px(228)).pack(fill=tk.X)
        except (tk.TclError, AttributeError):
            pass

    def _apply_diagnostics(self, report):
        """Показать отчёт диагностики: шаги, времена и вердикт."""
        self._diag_busy = False
        try:
            self.btn_diag.set_enabled(True)
            self.btn_diag.set_text("ПРОВЕРИТЬ СЕТЬ")
        except (tk.TclError, AttributeError):
            pass
        self._diag_report = report if isinstance(report, dict) else {}
        frame = getattr(self, "diag_frame", None)
        if frame is None:
            return
        try:
            for child in frame.winfo_children():
                child.destroy()
            steps = self._diag_report.get("steps") or []
            for step in steps:
                if not isinstance(step, dict):
                    continue
                row = tk.Frame(frame, bg=self.p["panel"])
                row.pack(fill=tk.X, pady=(0, self._px(1)))
                skipped = bool(step.get("skipped"))
                ok = bool(step.get("ok")) and not skipped
                mark = "—" if skipped else ("✓" if ok else "✗")
                color = (self.p["dim"] if skipped
                         else (self.p["lime"] if ok else self.p["red"]))
                tk.Label(row, text=mark, bg=self.p["panel"], fg=color,
                         font=self._mono(8, True), width=1,
                         anchor="w").pack(side=tk.LEFT)
                body = tk.Frame(row, bg=self.p["panel"])
                body.pack(side=tk.LEFT, fill=tk.X, expand=True,
                          padx=(self._px(3), 0))
                tk.Label(body, text=str(step.get("title") or ""),
                         bg=self.p["panel"], fg=self.p["text"],
                         font=self._mono(7, True), anchor="w").pack(fill=tk.X)
                detail = str(step.get("detail") or "")
                if detail:
                    tk.Label(body, text=detail, bg=self.p["panel"],
                             fg=color if not skipped else self.p["dim"],
                             font=self._mono(7), anchor="w", justify="left",
                             wraplength=self._px(170)).pack(fill=tk.X)
                try:
                    ms = int(step.get("ms") or 0)
                except (TypeError, ValueError):
                    ms = 0
                tk.Label(row, text=f"{ms} мс", bg=self.p["panel"],
                         fg=self.p["dim"], font=self._mono(7),
                         anchor="e").pack(side=tk.RIGHT)
            verdict = str(self._diag_report.get("verdict") or "")
            text = str(self._diag_report.get("verdict_text") or "—")
            color = {"network_ok": self.p["lime"],
                     "server_down": self.p["red"],
                     "stream_broken": self.p["amber"]}.get(
                         verdict, self.p["muted"])
            tk.Label(frame, text=text, bg=self.p["panel"], fg=color,
                     font=self._mono(7, True), anchor="w", justify="left",
                     wraplength=self._px(228)).pack(
                         fill=tk.X, pady=(self._px(3), 0))
            self._bind_wheel(frame, "inspector")
        except (tk.TclError, AttributeError, TypeError, ValueError):
            pass

    def _render_tool_stats(self):
        """Список инструментов в инспекторе: имя и число вызовов."""
        frame = getattr(self, "insp_tools_frame", None)
        if frame is None:
            return
        try:
            for child in frame.winfo_children():
                child.destroy()
            stats = sorted(self._tool_stats.items(),
                           key=lambda item: (-item[1], item[0]))
            total = sum(self._tool_stats.values())
            if not stats:
                tk.Label(frame, text="вызовов не было", bg=self.p["panel"],
                         fg=self.p["dim"], font=self._mono(7),
                         anchor="w").pack(fill=tk.X)
            for name, count in stats[:6]:
                row = tk.Frame(frame, bg=self.p["panel"])
                row.pack(fill=tk.X, pady=self._px(1))
                dot = tk.Canvas(row, width=self._px(6), height=self._px(6),
                                bg=self.p["panel"], highlightthickness=0,
                                bd=0, takefocus=0)
                dot.pack(side=tk.LEFT)
                ai_hud.draw_dot(dot, self._px(3), self._px(3),
                                ai_hud.tool_icon_color(name),
                                radius=max(1, self._px(1)), glow=False)
                tk.Label(row, text=_short_path(name, 16), bg=self.p["panel"],
                         fg=self.p["muted"], font=self._mono(7),
                         anchor="w").pack(side=tk.LEFT, padx=(self._px(5), 0))
                tk.Label(row, text=str(count), bg=self.p["panel"],
                         fg=self.p["text"], font=self._mono(7),
                         anchor="e").pack(side=tk.RIGHT)
            self.insp_tools_total.configure(text=f"{total} вызовов")
            # Новые строки инструментов тоже должны крутить «Пульт».
            self._bind_wheel(frame, "inspector")
            try:
                self._tools_section.chip.set_text(
                    f"ИНСТРУМЕНТЫ · {total}" if total else "ИНСТРУМЕНТЫ")
            except (AttributeError, tk.TclError):
                pass
        except tk.TclError:
            pass

    def _set_online(self, online):
        """Индикатор соединения: точка lime/red и подпись ONLINE/OFFLINE."""
        self._online = bool(online)
        try:
            size = self._px(10)
            self._conn_dot.delete("all")
            ai_hud.draw_dot(self._conn_dot, size / 2, size / 2,
                            self.p["lime"] if self._online else self.p["red"],
                            radius=max(2, self._px(2)))
            self.conn_label.configure(
                text=("ONLINE" if self._online else "OFFLINE"),
                fg=(self.p["lime"] if self._online else self.p["red"]))
        except (tk.TclError, AttributeError):
            pass
        self._refresh_inspector()

    # ------------------------------------------------------------- статус-строка
    def _build_statusbar(self):
        p = self.p
        self.statusbar = tk.Frame(self, bg=p["panel"],
                                  height=self._px(24),
                                  highlightthickness=1,
                                  highlightbackground=p["border"])
        self.statusbar.grid(row=2, column=0, sticky="ew")
        self.statusbar.grid_propagate(False)
        self.statusbar.grid_columnconfigure(1, weight=1)
        self.status_left = tk.Label(
            self.statusbar, text="DSH · sdk · runtime OK", bg=p["panel"],
            fg=p["muted"], font=self._mono(7), anchor="w")
        self.status_left.grid(row=0, column=0, sticky="w",
                              padx=(self._px(12), 0))
        self.status_hint = tk.Label(
            self.statusbar, text=STATUS_HINT, bg=p["panel"], fg=p["dim"],
            font=self._mono(7), anchor="center")
        self.status_hint.grid(row=0, column=1, sticky="ew")
        # Правая часть («ECO BURO SYSTEM … · DEEPSEEK-FLASH») убрана: версия
        # и модель живут в «Пульте», а статус-строка — только состояние и
        # подсказки, без дублирования.

    def _update_statusbar(self):
        """Левая часть статус-строки: фактическое состояние рантайма."""
        try:
            runtime = self._runtime_state
            self.status_left.configure(
                text=f"DSH · sdk · runtime {runtime}",
                fg=(self.p["red"] if runtime == "ОШИБКА" else self.p["muted"]))
        except (tk.TclError, AttributeError):
            pass

    # -------------------------------------------------------------- чаты
    def _active_chat(self):
        """Активный чат из хранилища (или None, если список пуст)."""
        return ai_store.get_chat(self._store)

    def _save_store(self):
        """Атомарно сохранить все чаты пользователя; сбой диска не критичен."""
        target = self._store_path
        if target is None and self._store_dir is not None:
            target = (self._store_dir /
                      f"{ai_store.sanitize_login(self._store_login)}.json")
        try:
            return ai_store.save(self._store_login, self._store, path=target)
        except Exception:
            return False

    def _render_chat_list(self):
        """Перерисовать оба раздела: строки, «нет чатов/агентов», подсветка.

        Списки не смешиваются: чаты с ``mode="chat"`` живут только в разделе
        «Чаты», агентские сессии — только в «Агентах», даже если у них общий
        пользователь и одна лента истории.
        """
        if not hasattr(self, "chat_list") or self._closed:
            return
        try:
            for body in self.chat_section_bodies.values():
                for child in body.winfo_children():
                    child.destroy()
        except (AttributeError, tk.TclError):
            return
        p = self.p
        self._chat_rows = []
        active = str(self._store.get("active") or "")
        chats = ai_store.sorted_chats(self._store)
        counts = {}
        for mode_key in MODES:
            body = self.chat_section_bodies.get(mode_key)
            if body is None:
                continue
            group = [chat for chat in chats
                     if str(chat.get("mode") or MODE_CHAT) == mode_key]
            counts[mode_key] = len(group)
            empty = self.chat_section_empty.get(mode_key)
            if empty is not None:
                try:
                    if group:
                        empty.pack_forget()
                    else:
                        empty.pack(fill=tk.X, padx=self._px(10),
                                   pady=(self._px(1), 0))
                except tk.TclError:
                    pass
            for chat in group:
                self._chat_rows.append(self._build_chat_row(body, chat, active))
        # Счётчики разделов и общее число сессий в шапке рейла.
        for mode_key, count_widget in getattr(
                self, "chat_section_counts", {}).items():
            try:
                count_widget.configure(text=str(counts.get(mode_key, 0)))
            except tk.TclError:
                pass
        try:
            self.rail_count.configure(text=str(len(chats)))
        except (tk.TclError, AttributeError):
            pass
        self._update_chat_section_headers()
        try:
            # Без update_idletasks: scrollregion считаем по запрошенной высоте
            # списка — открытие окна не должно ждать полной раскладки рейла.
            width = max(1, int(self.chat_canvas.winfo_width()))
            self.chat_canvas.configure(
                scrollregion=(0, 0, width,
                              max(1, self.chat_list.winfo_reqheight())))
        except tk.TclError:
            pass
        self._sync_chat_scrollbar()

    def _build_chat_row(self, parent, chat, active):
        """Строка сессии: заголовок, время и «≈ токены» моно, левая неон-полоса.

        Активная строка получает магентовую полосу слева, магентовую подложку
        и двухслойную рамку: внешняя тёмная + внутренняя магентовая (свечение
        без blur). При наведении подсвечивается внешний бордер.
        """
        p = self.p
        chat_id = chat.get("id")
        selected = chat_id == active
        bg = ai_hud.tint(p["magenta"], 0.10) if selected else p["panel"]
        outer_border = (ai_hud.mix(p["magenta"], p["bg"], 0.55)
                        if selected else p["panel"])
        row = tk.Frame(parent, bg=bg, cursor="hand2", highlightthickness=1,
                       highlightbackground=outer_border, bd=0)
        row.pack(fill=tk.X, padx=self._px(5), pady=self._px(2))

        # Внутренний слой свечения: горит только у активного чата.
        glow = tk.Frame(
            row, bg=bg, cursor="hand2",
            highlightthickness=(1 if selected else 0),
            highlightbackground=(p["magenta"] if selected else bg), bd=0)
        glow.pack(fill=tk.BOTH, expand=True, padx=self._px(1),
                  pady=self._px(1))

        bar = tk.Frame(glow, bg=p["magenta"] if selected else bg,
                       width=self._px(2))
        bar.pack(side=tk.LEFT, fill=tk.Y)

        body = tk.Frame(glow, bg=bg, cursor="hand2")
        body.pack(side=tk.LEFT, fill=tk.X, expand=True,
                  padx=(self._px(7), self._px(6)),
                  pady=(self._px(4), self._px(4)))
        title = tk.Label(
            body, text=("📌 " if chat.get("pinned") else "")
            + _one_line(chat.get("title") or ai_store.DEFAULT_TITLE, 22),
            bg=bg, fg=(p["text"] if selected else p["muted"]),
            font=ai_hud.font_text(9, selected), anchor="w", justify="left",
            cursor="hand2")
        title.pack(fill=tk.X)
        # Режим уже задан заголовком раздела; в строке — время и объём сессии.
        stamp = ai_store.format_chat_time(chat.get("updated"))
        approx = sum(len(str(m.get("text") or ""))
                     for m in (chat.get("messages") or [])) // 4
        meta = tk.Label(
            body, text=f"{stamp or '—'} · ≈ {format_number(approx)} t",
            bg=bg, fg=p["dim"], font=self._mono(7), anchor="w",
            cursor="hand2")
        meta.pack(fill=tk.X, pady=(self._px(1), 0))

        def hover(_event=None, on=True):
            if selected:
                return
            try:
                row.configure(highlightbackground=(p["borderHi"] if on
                                                   else p["panel"]))
            except tk.TclError:
                pass

        for widget in (row, glow, bar, body, title, meta):
            widget.bind("<Button-1>",
                        lambda _event, cid=chat_id: self.activate_chat(cid))
            # Правый клик — контекстное меню именно этого чата.
            widget.bind("<Button-3>",
                        lambda event, cid=chat_id: self._show_chat_menu(
                            event, cid), add="+")
            widget.bind("<Enter>", hover, add="+")
            widget.bind("<Leave>", lambda _e: hover(on=False), add="+")
            self._bind_wheel(widget, "chats")
        return {"id": chat_id, "row": row, "glow": glow, "bar": bar,
                "title": title, "time": meta,
                "mode": chat.get("mode") or MODE_CHAT}

    def _update_chat_section_headers(self):
        """Заголовок активного режима — магентовый, второй — приглушённый."""
        for mode_key, header in getattr(self, "chat_section_headers", {}).items():
            color = self.p["magenta"]
            active = mode_key == self._mode
            try:
                header.configure(fg=(color if active else self.p["dim"]))
            except tk.TclError:
                pass
            count = getattr(self, "chat_section_counts", {}).get(mode_key)
            if count is not None:
                try:
                    count.configure(fg=(color if active else self.p["dim"]))
                except tk.TclError:
                    pass

    def _show_chat_section(self, mode):
        """Прокрутить боковой список к разделу выбранного режима."""
        if self._closed:
            return
        section = getattr(self, "chat_sections", {}).get(mode)
        if section is None:
            return
        try:
            # Сначала дешёвая проверка: если список целиком влезает, раскладку
            # не форсируем (update_idletasks на 50 чатах заметно тормозит).
            height = self.chat_canvas.winfo_height()
            if height <= 1:
                height = max(1, int(self.chat_canvas.cget("height") or 1))
            if self.chat_list.winfo_reqheight() <= height:
                self.chat_canvas.yview_moveto(0.0)
                return
            self.chat_canvas.update_idletasks()
            bbox = self.chat_canvas.bbox("all")
            if not bbox:
                return
            total = max(1, bbox[3] - bbox[1])
            if total <= height:
                self.chat_canvas.yview_moveto(0.0)
                return
            header = self.chat_section_headers.get(mode)
            top = section.winfo_y() + (header.winfo_y() if header is not None else 0)
            offset = max(0, min(total - height, top - self._px(2)))
            self.chat_canvas.yview_moveto(offset / total)
        except (tk.TclError, TypeError, ValueError):
            pass

    def _on_chat_list_configure(self):
        """Список чатов изменился: пересчитать scrollregion и скроллбар."""
        try:
            width = max(1, int(self.chat_canvas.winfo_width()))
            self.chat_canvas.configure(
                scrollregion=self.chat_canvas.bbox("all") or
                (0, 0, width, max(1, self.chat_list.winfo_reqheight())))
        except tk.TclError:
            return
        self._sync_chat_scrollbar()

    def _on_chat_canvas_configure(self, event):
        try:
            self.chat_canvas.itemconfigure(self._chat_window,
                                           width=max(1, event.width))
        except tk.TclError:
            return
        self._sync_chat_scrollbar()

    def _sync_chat_scrollbar(self):
        """Скроллбар списка чатов виден только при переполнении."""
        if self._closed:
            return
        try:
            content = int(self.chat_list.winfo_reqheight())
            visible = int(self.chat_canvas.winfo_height())
            if visible <= 1:
                visible = int(self.chat_canvas.cget("height") or 1)
            need = content > visible + 1
        except (tk.TclError, TypeError, ValueError):
            return
        self._set_chat_scrollbar_visible(need)

    def _set_chat_scrollbar_visible(self, visible):
        visible = bool(visible)
        if visible == self._chat_scroll_visible:
            return
        self._chat_scroll_visible = visible
        try:
            if visible:
                self.chat_scroll.pack(side=tk.RIGHT, fill=tk.Y)
            else:
                self.chat_scroll.pack_forget()
        except tk.TclError:
            pass

    def _scroll_chat_list(self, event):
        """Прокрутить боковой список на шаг колеса (без исключений)."""
        steps = self._wheel_steps(event)
        if not steps:
            return
        try:
            self.chat_canvas.yview_scroll(steps, "units")
        except tk.TclError:
            pass

    # ------------------------------------------------ меню списка чатов
    def _show_chat_menu(self, event, chat_id):
        """Контекстное меню чата: переименовать, закрепить, удалить.

        Это внутриоконный HUD-оверлей, а не нативный ``tk.Menu``: нативный
        ``tk_popup`` уходит в собственный цикл событий и блокирует код, а
        оверлей рисуется поверх панели, попадает на скриншот и полностью
        управляется нами. Закрывается по Esc, клику вне меню и по выбору
        пункта; при нехватке места снизу раскрывается вверх.
        """
        chat = ai_store.get_chat(self._store, chat_id)
        if chat is None or self._closed:
            return None
        self._close_chat_menu()
        p = self.p
        try:
            menu = tk.Frame(
                self, bg=p["panel2"], highlightthickness=1,
                highlightbackground=p["borderHi"], bd=0)
        except tk.TclError:
            return None
        self._chat_menu = menu
        pinned = bool(chat.get("pinned"))
        items = (
            ("Переименовать",
             lambda cid=chat_id: self.rename_chat_dialog(cid)),
            ("Открепить" if pinned else "Закрепить",
             lambda cid=chat_id: self.toggle_chat_pin(cid)),
            ("Экспорт…",
             lambda cid=chat_id: self.export_chat_dialog("md", chat_id=cid)),
            None,
            ("Удалить", lambda cid=chat_id: self.delete_chat_dialog(cid)),
        )
        for item in items:
            if item is None:
                tk.Frame(menu, bg=p["border"], height=1).pack(
                    fill=tk.X, padx=self._px(6), pady=self._px(3))
                continue
            text, command = item
            row = tk.Label(
                menu, text=text, bg=p["panel2"], fg=p["text"],
                font=self._mono(8), anchor="w", cursor="hand2",
                padx=self._px(12), pady=self._px(5))
            row.pack(fill=tk.X)

            def invoke(_event=None, cmd=command):
                # Сначала закрываем оверлей, затем выполняем действие:
                # диалог переименования/удаления откроется уже без меню.
                self._close_chat_menu()
                cmd()
                return "break"

            def hover(_event=None, widget=row, on=True):
                try:
                    widget.configure(
                        bg=(ai_hud.tint(p["cyan"], 0.18) if on
                            else p["panel2"]))
                except tk.TclError:
                    pass

            row.bind("<Button-1>", invoke, add="+")
            row.bind("<Enter>", hover, add="+")
            row.bind("<Leave>", lambda _e, w=row: hover(w, on=False),
                     add="+")
        # Esc и клик вне меню закрывают оверлей. Esc вешаем и на само окно,
        # и на панель: синтетическое событие (тесты, некоторые оболочки) может
        # прийти прямо на панель, не поднимаясь до привязки Toplevel.
        try:
            top = self.winfo_toplevel()
            for widget in (top, self):
                try:
                    funcid = widget.bind(
                        "<Escape>", lambda _e: self._close_chat_menu(), add="+")
                except tk.TclError:
                    continue
                self._menu_bindings.append((widget, "<Escape>", funcid))
            for widget in (top, self):
                try:
                    funcid = widget.bind(
                        "<Button-1>",
                        lambda e: self._on_menu_click_outside(e), add="+")
                except tk.TclError:
                    continue
                self._menu_bindings.append((widget, "<Button-1>", funcid))
        except (tk.TclError, AttributeError):
            pass
        # Раскладываем и поднимаем меню над остальными виджетами панели.
        try:
            menu.update_idletasks()
            width = max(1, int(menu.winfo_reqwidth()))
            height = max(1, int(menu.winfo_reqheight()))
            panel_w = max(1, int(self.winfo_width()))
            panel_h = max(1, int(self.winfo_height()))
            try:
                x = int(event.x_root) - int(self.winfo_rootx())
                y = int(event.y_root) - int(self.winfo_rooty())
            except (AttributeError, TypeError, ValueError, tk.TclError):
                x = y = 0
            x, y = self._fit_menu_position(x, y, width, height,
                                           panel_w, panel_h)
            menu.place(x=x, y=y)
            menu.lift()
        except tk.TclError:
            self._close_chat_menu()
            return None
        return menu

    def _on_menu_click_outside(self, event):
        """Клик по панели: меню закрывается, клик по самому меню — нет."""
        menu = getattr(self, "_chat_menu", None)
        if menu is None:
            return None
        try:
            widget = event.widget
            window = str(widget)
            root = str(menu)
        except (AttributeError, tk.TclError):
            return None
        if window == root or window.startswith(root + "."):
            return None
        self._close_chat_menu()
        return None

    @staticmethod
    def _fit_menu_position(x, y, width, height, screen_w, screen_h):
        """Точка меню: не вылезает за экран и открывается вверх при нехватке."""
        x = max(0, min(int(x), max(0, int(screen_w) - int(width) - 2)))
        if int(y) + int(height) > int(screen_h) - 2:
            # Снизу места нет — раскрываем вверх от курсора.
            y = max(0, int(y) - int(height))
        y = max(0, min(int(y), max(0, int(screen_h) - int(height) - 2)))
        return int(x), int(y)

    def _close_chat_menu(self):
        """Закрыть контекстное меню и снять временные привязки."""
        menu, self._chat_menu = getattr(self, "_chat_menu", None), None
        for widget, sequence, funcid in getattr(self, "_menu_bindings", []):
            try:
                widget.unbind(sequence, funcid)
            except (tk.TclError, AttributeError):
                pass
        self._menu_bindings = []
        if menu is not None:
            try:
                menu.destroy()
            except tk.TclError:
                pass
        return None

    # ------------------------------------------------ меню экспорта (п. 3)
    def _show_export_menu(self, event=None):
        """HUD-меню форматов экспорта: Markdown / Текст / PDF.

        PDF-пункт неактивен и несёт подсказку, если Word/LibreOffice не
        найден: скрывать пункт целиком хуже — человек не понимает, почему
        формата нет. Ошибки — тостом, без модальных окон.
        """
        if self._closed:
            return None
        self._close_chat_menu()
        self._close_export_menu()
        p = self.p
        try:
            menu = tk.Frame(self, bg=p["panel2"], highlightthickness=1,
                            highlightbackground=p["borderHi"], bd=0)
        except tk.TclError:
            return None
        self._export_menu = menu
        self._export_menu_items = {}
        pdf_ok = pdf_available()

        def add_item(key, title, hint, enabled, command):
            row = tk.Frame(menu, bg=p["panel2"],
                           cursor=("hand2" if enabled else "arrow"))
            row.pack(fill=tk.X)
            label = tk.Label(
                row, text=title, bg=p["panel2"],
                fg=(p["text"] if enabled else p["dim"]),
                font=self._mono(8), anchor="w",
                padx=self._px(12), pady=self._px(5),
                cursor=("hand2" if enabled else "arrow"))
            label.pack(fill=tk.X)
            detail = tk.Label(
                row, text=hint, bg=p["panel2"], fg=p["dim"],
                font=self._mono(7), anchor="w",
                padx=self._px(12), cursor=("hand2" if enabled else "arrow"))
            if hint:
                detail.pack(fill=tk.X, padx=0, pady=(0, self._px(4)))

            def invoke(_event=None, cmd=command, ok=enabled):
                self._close_export_menu()
                if ok:
                    cmd()
                else:
                    self._flash_notice("PDF недоступен: " + EXPORT_PDF_HINT + ".",
                                       self.p["amber"])
                return "break"

            for widget in (row, label, detail):
                widget.bind("<Button-1>", invoke, add="+")
                widget.bind("<Enter>", lambda _e, w=row: w.configure(
                    bg=ai_hud.tint(p["cyan"], 0.14)), add="+")
                widget.bind("<Leave>", lambda _e, w=row: w.configure(
                    bg=p["panel2"]), add="+")
            self._export_menu_items[key] = {
                "row": row, "label": label, "detail": detail,
                "enabled": bool(enabled), "title": title, "hint": hint}

        add_item("md", "Markdown (.md)", "заголовок, дата, режим, сообщения, вложения",
                 True, lambda: self.export_chat_dialog("md"))
        add_item("txt", "Текст (.txt)", "то же без markdown-разметки",
                 True, lambda: self.export_chat_dialog("txt"))
        add_item("pdf", "PDF (.pdf)",
                 "" if pdf_ok else EXPORT_PDF_HINT,
                 pdf_ok, lambda: self.export_chat_dialog("pdf"))

        # Esc и клик вне меню закрывают оверлей (и на окне, и на панели —
        # синтетическое событие может не дойти до привязки Toplevel).
        try:
            top = self.winfo_toplevel()
            for widget in (top, self):
                for sequence, handler in (
                        ("<Escape>", lambda _e: self._close_export_menu()),
                        ("<Button-1>", self._on_export_click_outside)):
                    try:
                        funcid = widget.bind(sequence, handler, add="+")
                    except tk.TclError:
                        continue
                    self._export_bindings.append((widget, sequence, funcid))
        except (tk.TclError, AttributeError):
            pass
        try:
            menu.update_idletasks()
            width = max(1, int(menu.winfo_reqwidth()))
            height = max(1, int(menu.winfo_reqheight()))
            anchor = getattr(self, "btn_export", None)
            try:
                x = (anchor.winfo_rootx() - self.winfo_rootx()
                     if anchor is not None else 0)
                y = (anchor.winfo_rooty() - self.winfo_rooty()
                     + anchor.winfo_height() + self._px(2)
                     if anchor is not None else 0)
            except (tk.TclError, AttributeError, TypeError):
                x = y = 0
            x, y = self._fit_menu_position(
                x, y, width, height,
                max(1, int(self.winfo_width())), max(1, int(self.winfo_height())))
            menu.place(x=x, y=y)
            menu.lift()
        except tk.TclError:
            self._close_export_menu()
            return None
        return menu

    def _on_export_click_outside(self, event):
        """Клик мимо меню экспорта закрывает его (внутри — не закрывает)."""
        menu = getattr(self, "_export_menu", None)
        if menu is None:
            return None
        try:
            window = str(event.widget)
            root = str(menu)
        except (AttributeError, tk.TclError):
            return None
        if window == root or window.startswith(root + "."):
            return None
        self._close_export_menu()
        return None

    def _close_export_menu(self):
        """Закрыть меню экспорта и снять его временные привязки."""
        menu, self._export_menu = getattr(self, "_export_menu", None), None
        self._export_menu_items = {}
        for widget, sequence, funcid in getattr(self, "_export_bindings", []):
            try:
                widget.unbind(sequence, funcid)
            except (tk.TclError, AttributeError):
                pass
        self._export_bindings = []
        if menu is not None:
            try:
                menu.destroy()
            except tk.TclError:
                pass
        return None

    def export_chat_dialog(self, fmt="md", chat_id=None):
        """Спросить путь и сохранить переписку в выбранном формате."""
        if self._closed:
            return None
        fmt = str(fmt or "md").strip().lower()
        if fmt not in EXPORT_FORMATS:
            fmt = "md"
        chat = (ai_store.get_chat(self._store, chat_id) if chat_id
                else self._active_chat())
        if chat is None:
            return None
        if fmt == "pdf" and not pdf_available():
            self._flash_notice("PDF недоступен: " + EXPORT_PDF_HINT + ".",
                               self.p["amber"])
            return None
        label, pattern = EXPORT_FORMATS[fmt]
        try:
            path = filedialog.asksaveasfilename(
                parent=self.winfo_toplevel(),
                title="Экспорт переписки",
                initialfile=safe_export_filename(chat, fmt),
                defaultextension="." + fmt,
                filetypes=[(label, pattern), ("Все файлы", "*.*")])
        except tk.TclError:
            return None
        if not path:
            return None
        return self.export_chat(fmt, path, chat_id=chat_id)

    def export_chat(self, fmt="md", path=None, chat_id=None):
        """Сохранить переписку в файл (``path`` — без диалога, для тестов).

        Возвращает путь или None. Тост «Сохранено» — единственное
        уведомление об успехе: модальных окон на успешные операции нет.
        """
        if self._closed:
            return None
        fmt = str(fmt or "md").strip().lower()
        chat = (ai_store.get_chat(self._store, chat_id) if chat_id
                else self._active_chat())
        if chat is None:
            return None
        if fmt == "pdf":
            if not pdf_available():
                self._flash_notice("PDF недоступен: " + EXPORT_PDF_HINT + ".",
                                   self.p["amber"])
                return None
        elif fmt not in ("md", "txt"):
            self._flash_notice("Неизвестный формат экспорта.", self.p["amber"])
            return None
        if path is None:
            return self.export_chat_dialog(fmt, chat_id=chat_id)
        target = Path(path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if fmt == "md":
                target.write_text(format_chat_markdown(chat), encoding="utf-8")
            elif fmt == "txt":
                target.write_text(format_chat_text(chat), encoding="utf-8")
            else:
                export_chat_pdf(chat, target)
        except Exception as exc:                # noqa: BLE001 - ошибка в тост
            self._flash_notice(f"Не удалось сохранить: {exc}", self.p["amber"])
            return None
        self._last_export = target
        self._flash_notice(f"Сохранено: {target.name}", self.p["lime"])
        return target

    def toggle_chat_pin(self, chat_id):
        """Закрепить/открепить чат (пункт контекстного меню)."""
        pinned = ai_store.toggle_pinned(self._store, chat_id)
        if pinned is None:
            return None
        self._save_store()
        self._render_chat_list()
        try:
            self._reveal_chat(chat_id)
        except tk.TclError:
            pass
        self._flash_notice("Чат закреплён." if pinned else "Чат откреплён.")
        return pinned

    def _reveal_chat(self, chat_id):
        """Прокрутить список так, чтобы строка чата была видна целиком."""
        if self._closed:
            return False
        row = next((item for item in self._chat_rows
                    if item.get("id") == chat_id), None)
        if row is None:
            return False
        self._last_revealed_chat = chat_id
        try:
            self.after_idle(lambda r=row: self._scroll_row_into_view(r))
        except tk.TclError:
            return False
        return True

    def _scroll_row_into_view(self, row):
        """Довести список до строки: вверх/вниз ровно на нехватку места."""
        if self._closed:
            return
        try:
            canvas = self.chat_canvas
            widget = row.get("row")
            if widget is None or not widget.winfo_exists():
                return
            # Суммируем y по предкам до chat_list: row живёт внутри раздела.
            top = 0
            node = widget
            ancestor = self.chat_list
            while node is not None and node is not ancestor:
                top += int(node.winfo_y())
                node = node.master
            if node is not ancestor:
                return
            bottom = top + int(widget.winfo_height())
            view_top = int(canvas.canvasy(0))
            view_h = max(1, int(canvas.winfo_height()))
            total = max(1, int(self.chat_list.winfo_reqheight()))
            if top < view_top:
                target = top
            elif bottom > view_top + view_h:
                target = bottom - view_h
            else:
                return
            canvas.yview_moveto(max(0.0, min(1.0, target / total)))
        except (tk.TclError, TypeError, ValueError, AttributeError):
            return

    def _clear_feed(self):
        """Очистить ленту перед показом другого чата (сетка остаётся)."""
        # Поиск держит ссылки на Text-виджеты ленты: их нельзя оставлять
        # после перерисовки, иначе подсветка уйдёт в мёртвые виджеты.
        self._close_search()
        try:
            for child in self.feed_inner.winfo_children():
                if child is getattr(self, "feed_grid", None):
                    continue
                child.destroy()
        except tk.TclError:
            pass
        self._bubbles = []
        self._bubble_objects = []
        self._tool_cards = []
        self._agent_text_widget = None
        self._agent_streamed = False
        # Новый чат — новая сессия: шаги, лимит и подагент начинаются с нуля.
        self._reset_agent_activity()
        try:
            self.feed_grid.lower()
        except (tk.TclError, AttributeError):
            pass
        self._schedule_feed_geometry()
        self._update_repeat_buttons()

    def _render_active_chat(self):
        """Показать сообщения активного чата (или приветствие пустого)."""
        if self._closed:
            return
        chat = self._active_chat()
        if chat is None:
            return
        mode = str(chat.get("mode") or MODE_CHAT)
        messages = list(chat.get("messages") or [])
        for message in messages:
            role = str(message.get("role") or "assistant")
            who = "Агент" if (mode == MODE_AGENT and role == "assistant") else None
            self._add_bubble(role, str(message.get("text") or ""), who=who,
                             attachments=message.get("attachments") or [],
                             ts=message.get("ts"))
        self._history = trim_history([
            {"role": m.get("role"), "content": m.get("text") or ""}
            for m in messages if str(m.get("text") or "").strip()
        ])[-HISTORY_LIMIT:]
        if not messages:
            if mode == MODE_AGENT:
                self._agent_greet()
            else:
                self._mark_greeting(self._add_bubble("assistant", GREETING))
        # «ПОВТОРИТЬ» — только у последнего ответа (п. 12).
        self._update_repeat_buttons()
        # Ширина ленты окончательно определяется после раскладки окна:
        # пересчитываем пузыри ещё раз, иначе последняя строка может обрезаться.
        try:
            self.after(80, self._apply_bubble_width)
            self.after(300, self._apply_bubble_width)
        except tk.TclError:
            pass
        # При открытии/переключении чата возвращаем сохранённую позицию
        # ленты (новый чат хранит 1.0 — «внизу»).
        self._restore_feed_scroll(chat)

    def _close_engine(self):
        """Закрыть движок текущего чата (в фоне) перед переключением."""
        self._engine_ready = False
        self._agent_text_widget = None
        self._inflight_chat_id = None
        self._last_prompt = ""
        try:
            self._hide_retry()
        except (AttributeError, tk.TclError):
            pass
        engine, self._engine = self._engine, None
        if engine is not None:
            threading.Thread(target=self._shutdown_engine, args=(engine,),
                             daemon=True, name="ai-agent-close").start()

    def activate_chat(self, chat_id):
        """Переключить активный чат: закрыть старый движок, показать историю."""
        if self._closed:
            return False
        chat = ai_store.get_chat(self._store, chat_id)
        if chat is None or chat_id == self._store.get("active"):
            return False
        if self._agent_busy or self.busy:
            self._flash_notice("Дождитесь ответа или нажмите «Стоп».")
            return False
        # Позицию чтения старого чата фиксируем до смены active.
        self._flush_scroll()
        self._close_engine()
        self._store["active"] = chat_id
        self._save_store()
        self._pending_attachments = []
        self._render_pending_attachments()
        self._agent_greeted = False
        self._apply_mode(str(chat.get("mode") or MODE_CHAT), save=False)
        self._clear_feed()
        self._render_active_chat()
        self._render_chat_list()
        self._save_mode_state()
        return True

    def new_chat(self, mode=None):
        """Создать чат и переключиться на него.

        Без аргумента — в активном режиме (сегмент «Чат»/«Агент» сверху).
        Явный ``mode`` нужен кнопкам «+ Чат»/«+ Агент»: они создают чат в
        своём разделе и переводят переключатель на него.
        """
        if self._closed:
            return None
        if self._agent_busy or self.busy:
            self._flash_notice("Дождитесь ответа или нажмите «Стоп».")
            return None
        target_mode = mode if mode in MODES else self._mode
        self._flush_scroll()
        self._close_engine()
        chat = ai_store.new_chat(self._store, target_mode)
        self._save_store()
        self._pending_attachments = []
        self._render_pending_attachments()
        self._agent_greeted = False
        self._apply_mode(str(chat.get("mode") or MODE_CHAT), save=False)
        self._clear_feed()
        self._render_active_chat()
        self._render_chat_list()
        # +Чат/+Агент: список прокручивается к только что созданной строке.
        self._reveal_chat(chat["id"])
        self._save_mode_state()
        self._flash_notice("Создан новый чат.")
        return chat

    def rename_chat_dialog(self, chat_id=None):
        """Спросить новое имя чата и сохранить его (``chat_id`` — из меню)."""
        chat = (ai_store.get_chat(self._store, chat_id) if chat_id
                else self._active_chat())
        if chat is None or self._closed:
            return False
        try:
            title = simpledialog.askstring(
                "Переименовать чат", "Название чата:",
                initialvalue=str(chat.get("title") or ""),
                parent=self.winfo_toplevel())
        except Exception:
            return False
        if title is None:
            return False
        return self.rename_chat(title, chat_id=chat.get("id"))

    def rename_chat(self, title, chat_id=None):
        """Переименовать чат (без диалога — для тестов и меню)."""
        chat = (ai_store.get_chat(self._store, chat_id) if chat_id
                else self._active_chat())
        if chat is None or self._closed:
            return False
        if not str(title or "").strip():
            self._flash_notice("Название чата не может быть пустым.")
            return False
        ai_store.rename_chat(self._store, chat["id"], title)
        self._save_store()
        self._render_chat_list()
        return True

    def delete_chat_dialog(self, chat_id=None):
        """Спросить подтверждение и удалить чат (``chat_id`` — из меню)."""
        chat = (ai_store.get_chat(self._store, chat_id) if chat_id
                else self._active_chat())
        if chat is None or self._closed:
            return False
        if self._agent_busy or self.busy:
            self._flash_notice("Дождитесь ответа или нажмите «Стоп».")
            return False
        try:
            confirmed = messagebox.askyesno(
                "Удалить чат?",
                f"Удалить чат «{chat.get('title') or ai_store.DEFAULT_TITLE}»?\n"
                "Сообщения этого чата будут потеряны.",
                parent=self.winfo_toplevel())
        except Exception:
            confirmed = False
        return self.delete_chat(chat.get("id")) if confirmed else False

    def delete_chat(self, chat_id=None):
        """Удалить чат; если чатов не осталось — создать новый.

        Удаление неактивного чата из контекстного меню не трогает ленту и
        движок открытого чата.
        """
        chat = (ai_store.get_chat(self._store, chat_id) if chat_id
                else self._active_chat())
        if chat is None or self._closed:
            return False
        if self._agent_busy or self.busy:
            self._flash_notice("Дождитесь ответа или нажмите «Стоп».")
            return False
        removed_active = (chat["id"] == self._store.get("active"))
        if removed_active:
            self._flush_scroll()
            self._close_engine()
        ai_store.delete_chat(self._store, chat["id"])
        if not self._store.get("chats"):
            ai_store.new_chat(self._store, self._mode)
        self._save_store()
        if not removed_active:
            # Открытый чат остался прежним: перерисовываем только список.
            self._render_chat_list()
            self._flash_notice("Чат удалён.")
            return True
        self._pending_attachments = []
        self._render_pending_attachments()
        self._agent_greeted = False
        current = self._active_chat()
        if current is not None:
            self._apply_mode(str(current.get("mode") or MODE_CHAT), save=False)
        self._clear_feed()
        self._render_active_chat()
        self._render_chat_list()
        self._save_mode_state()
        self._flash_notice("Чат удалён.")
        return True

    def _append_store_message(self, role, text, attachments=None,
                              chat_id=None):
        """Дописать сообщение в чат и сразу сохранить файл."""
        chat = ai_store.get_chat(self._store, chat_id) if chat_id else self._active_chat()
        if chat is None:
            return None
        msg = ai_store.append_message(self._store, chat["id"], {
            "role": role, "text": text, "ts": time.time(),
            "attachments": attachment_metadata(attachments),
        })
        if msg is not None:
            self._save_store()
            self._render_chat_list()
        return msg

    # ---------------------------------------------------------- вложения
    def choose_attachments(self):
        """Системный диалог: выбрать сразу несколько файлов."""
        if self._closed:
            return []
        try:
            chosen = filedialog.askopenfilenames(
                parent=self.winfo_toplevel(),
                title="Прикрепить файлы к сообщению",
                filetypes=ATTACH_FILETYPES)
        except tk.TclError:
            chosen = ()
        if not chosen:
            return []
        added, _errors = self.add_attachments(chosen)
        return added

    def add_attachments(self, paths):
        """Добавить файлы (пути) с лимитами; вернуть (добавленные, ошибки)."""
        added, errors = [], []
        for path in paths or []:
            try:
                attachment = append_attachment(self._pending_attachments, path)
            except AttachmentError as exc:
                errors.append(str(exc))
                continue
            except Exception as exc:
                errors.append(f"Не удалось прикрепить «{Path(path).name}»: {exc}")
                continue
            added.append(attachment)
            # Картинка: запоминаем путь, чтобы превью работало и после
            # перерисовки ленты (в историю путь не пишется — приватность).
            self._remember_attachment_path(attachment)
        self._render_pending_attachments()
        if errors:
            self._flash_notice(" ".join(errors[:2]))
        elif added:
            self._flash_notice(f"Прикреплено файлов: {len(added)}.")
        return added, errors

    # ------------------------------------------------ превью картинок (п. 7)
    def _remember_attachment_path(self, attachment):
        """Запомнить путь к файлу по имени (только в памяти этой сессии)."""
        if not isinstance(attachment, dict):
            return None
        path = str(attachment.get("path") or "").strip()
        name = str(attachment.get("name") or "").strip()
        if not path or not name:
            return None
        self._attachment_paths[name] = path
        return path

    def _attachment_path(self, attachment):
        """Путь к файлу вложения: из самого словаря или из карты сессии."""
        if not isinstance(attachment, dict):
            return ""
        path = str(attachment.get("path") or "").strip()
        if path and os.path.isfile(path):
            return path
        name = str(attachment.get("name") or "").strip()
        if name:
            cached = str(self._attachment_paths.get(name) or "")
            if cached and os.path.isfile(cached):
                return cached
        return ""

    def _attachment_thumbnail(self, attachment):
        """Pillow-миниатюра до 220×160; кэш по абсолютному пути.

        Возвращает ``PhotoImage`` или None (файла нет/битый/нет Pillow) —
        тогда сообщение покажет обычную строку-чип, а не пустую рамку.
        """
        path = self._attachment_path(attachment)
        if not path:
            return None
        cached = self._thumb_cache.get(path)
        if cached is not None:
            return cached
        try:
            from PIL import Image, ImageTk
        except Exception:
            return None
        try:
            image = Image.open(path)
            image.load()
            # До 220×160 в логических пикселях; на 150 % DPI масштабируем,
            # чтобы миниатюра не выглядела крошечной.
            limit = (self._px(THUMB_SIZE[0]), self._px(THUMB_SIZE[1]))
            image.thumbnail(limit)
            photo = ImageTk.PhotoImage(image, master=self)
        except Exception:
            return None
        self._thumb_cache[path] = photo
        return photo

    def _open_attachment(self, attachment):
        """Клик по превью: открыть файл системным просмотрщиком."""
        path = self._attachment_path(attachment)
        if not path:
            self._flash_notice("Файл недоступен: путь не сохранён в истории.",
                               self.p["amber"])
            return False
        return self._open_path(path)

    def _open_path(self, path):
        """Открыть файл средствами ОС; ошибка — тостом, не исключением."""
        target = str(path or "")
        if not target or not os.path.isfile(target):
            self._flash_notice("Файл не найден на диске.", self.p["amber"])
            return False
        try:
            if os.name == "nt":
                os.startfile(target)          # noqa: S606 - Windows shell open
            elif sys.platform == "darwin":
                subprocess.Popen(["open", target])
            else:
                subprocess.Popen(["xdg-open", target])
        except Exception as exc:              # noqa: BLE001 - показываем тостом
            self._flash_notice(f"Не удалось открыть файл: {exc}", self.p["amber"])
            return False
        return True

    # ------------------------------------------------ копирование (п. 11)
    def _copy_text(self, text, toast="Скопировано"):
        """Положить текст в буфер обмена и показать тост."""
        try:
            self.clipboard_clear()
            self.clipboard_append(str(text or ""))
            self.update_idletasks()
        except tk.TclError:
            return False
        self._flash_notice(toast, self.p["lime"])
        return True

    def remove_attachment(self, index):
        """Убрать вложение по номеру (крестик на чипе)."""
        try:
            index = int(index)
        except (TypeError, ValueError):
            return False
        if 0 <= index < len(self._pending_attachments):
            self._pending_attachments.pop(index)
            self._render_pending_attachments()
            return True
        return False

    def _clear_attachments(self):
        self._pending_attachments = []
        self._render_pending_attachments()

    def _render_pending_attachments(self):
        """Чипы «📎 имя (размер)» с крестиком над полем ввода."""
        if not hasattr(self, "attach_bar") or self._closed:
            return
        # Стоимость зависит от вложений — пересчитываем после паузы.
        self._schedule_cost_estimate()
        p = self.p
        try:
            for child in self.attach_bar.winfo_children():
                child.destroy()
        except tk.TclError:
            return
        self._attachment_chip_labels = []
        if not self._pending_attachments:
            try:
                self.attach_bar.grid_remove()
            except tk.TclError:
                pass
            return
        try:
            self.attach_bar.grid()
        except tk.TclError:
            return
        # Два чипа в ряд: при 5 файлах панель не растягивает окно по ширине.
        for column in range(2):
            self.attach_bar.grid_columnconfigure(column, weight=1,
                                                 uniform="attach")
        for index, att in enumerate(self._pending_attachments):
            chip = tk.Frame(self.attach_bar, bg=p["surface_alt"],
                            highlightthickness=1,
                            highlightbackground=p["border"])
            chip.grid(row=index // 2, column=index % 2, sticky="w",
                      padx=(0, self._px(4)), pady=(0, self._px(3)))
            label = tk.Label(
                chip, text=attachment_chip_text(att, 30), bg=p["surface_alt"],
                fg=p["text_dim"], font=self._font(8), anchor="w")
            label.pack(side=tk.LEFT, padx=(self._px(6), self._px(2)),
                       pady=self._px(2))
            close = tk.Button(
                chip, text="✕", command=lambda i=index: self.remove_attachment(i),
                bd=0, relief="flat", cursor="hand2", bg=p["surface_alt"],
                fg=p["text_faint"], activebackground=p["surface_hi"],
                activeforeground=p["danger"], font=self._font(8),
                padx=self._px(3), pady=0, highlightthickness=0, takefocus=0)
            close.pack(side=tk.LEFT, padx=(0, self._px(3)))
            self._attachment_chip_labels.append(label)

    # ------------------------------------------------------------- режимы
    @property
    def mode(self):
        return self._mode

    @property
    def workspace(self):
        return self._workspace

    def _default_workspace(self):
        """Папка агента по умолчанию: ``Документы/Eco Buro System``."""
        return Path.home().joinpath(*DEFAULT_WORKSPACE)

    def _read_mode_state(self):
        """Режим, папка и счётчик подтверждений из Config или ``ai_mode.json``."""
        if self._config is not None:
            try:
                state = {"mode": self._config.get("ai_mode"),
                         "workspace": self._config.get("ai_workspace"),
                         "thinking": self._config.get("ai_thinking"),
                         "model": self._config.get("ai_model"),
                         "inspector_open": self._config.get("ai_inspector_open"),
                         "activity_open": self._config.get(
                             "ai_activity_open", True),
                         "step_limit": self._config.get(
                             "ai_step_limit", AGENT_STEP_LIMIT)}
                approvals = self._config.get("ai_approvals")
                if approvals is not None:
                    state["approvals"] = approvals
                return state
            except Exception:
                return {}
        return load_mode_data(self._mode_file)

    def _save_mode_state(self):
        """Сохранить режим (и папку) в конфиг или ``ai_mode.json``."""
        thinking = bool(self._thinking_pref if self._thinking_pref is not None
                        else self._thinking)
        payload = {"mode": self._mode, "workspace": str(self._workspace),
                   "approvals": dict(self._approvals),
                   "thinking": thinking,
                   "model": str(self._selected_model or ""),
                   "inspector_open": bool(self._inspector_open),
                   "activity_open": bool(self._activity_open),
                   "step_limit": int(self._step_limit_base)}
        if self._config is not None:
            try:
                self._config["ai_mode"] = self._mode
                self._config["ai_workspace"] = str(self._workspace)
                self._config["ai_approvals"] = dict(self._approvals)
                self._config["ai_thinking"] = thinking
                self._config["ai_model"] = str(self._selected_model or "")
                self._config["ai_inspector_open"] = bool(self._inspector_open)
                self._config["ai_activity_open"] = bool(self._activity_open)
                self._config["ai_step_limit"] = int(self._step_limit_base)
                self._config.save()
                return
            except Exception:
                pass
        save_mode_data(payload, self._mode_file)

    def _apply_mode(self, mode, *, save=False):
        """Переключить интерфейс между «Чат» и «Агент» (без потери ленты)."""
        mode = mode if mode in MODES else MODE_CHAT
        self._mode = mode
        agent = mode == MODE_AGENT
        try:
            self.mode_switch.set_mode(mode)
            # Короткая строка о том, где выполняются инструменты, — в
            # «Пульте», вместо прежней подписи под композером.
            self.insp_local_note.configure(
                text=("инструменты выполняются на этом ПК" if agent
                      else "сообщения идут через сервер Eco Buro System"))
            # Неоновая полоса композера окрашивается в цвет режима.
            self.composer.set_border(
                ai_hud.mix(ai_hud.mode_color(mode), self.p["border"], 0.45))
            if agent:
                self._stop_typing()
                self.typing.grid_remove()
                self.agent_bar.grid()
            else:
                self.agent_bar.grid_remove()
                self.typing.grid_remove()
        except tk.TclError:
            pass
        self._update_send_state()
        # Разделы списка слева: подсветить текущий и показать его заголовок.
        self._update_chat_section_headers()
        self._update_workspace_label()
        self._update_statusbar()
        self._refresh_inspector()
        self._render_activity()
        try:
            self.after_idle(lambda m=mode: self._show_chat_section(m))
        except tk.TclError:
            pass
        if save:
            self._save_mode_state()

    def set_mode(self, mode):
        """Клик по сегменту «Чат»/«Агент»: режим запоминается в текущем чате."""
        if mode not in MODES or mode == self._mode:
            return
        if self._agent_busy or self.busy:
            self._flash_notice("Дождитесь ответа или нажмите «Стоп».")
            return
        chat = self._active_chat()
        if chat is not None:
            self._flush_scroll()
            chat["mode"] = mode
            if mode == MODE_AGENT and not chat.get("dsh_session_id"):
                # Сессия DSH привязывается к чату; движок создастся при отправке.
                chat["dsh_session_id"] = uuid.uuid4().hex
            ai_store.touch(self._store, chat["id"])
            self._save_store()
        self._close_engine()
        self._apply_mode(mode, save=True)
        self._render_chat_list()
        if chat is not None and not chat.get("messages"):
            # Пустой чат: показываем приветствие уже нового режима, без
            # смеси «чатового» и «агентского» приветствий.
            self._agent_greeted = False
            self._clear_feed()
            self._render_active_chat()
        else:
            self._agent_greeted = bool(chat and chat.get("messages"))

    # Совместимое имя: режим переключают и из кода, и кликом по сегменту.
    switch_mode = set_mode

    def _agent_greet(self):
        self._agent_greeted = True
        folder = _short_path(self._workspace, 52)
        self._mark_greeting(self._add_bubble(
            "assistant", AGENT_GREETING.format(folder=folder), who="Агент"))

    def _mark_greeting(self, widget):
        """Пометить приветствие: у него не должно быть «ПОВТОРИТЬ».

        Приветствие — не ответ на запрос: повторять нечего, поэтому кнопка
        повтора у него скрыта, а копирование остаётся.
        """
        bubble = self._bubble_for(widget) if widget is not None else None
        if bubble is not None:
            bubble.is_greeting = True
            self._update_repeat_buttons()
        return bubble

    # ------------------------------------------------------------ папка
    def _update_workspace_label(self):
        try:
            self.workspace_label.configure(
                text="Рабочая папка: " + _short_path(self._workspace, 38))
        except tk.TclError:
            pass
        self._refresh_inspector()

    def change_workspace(self):
        """Выбрать другую рабочую папку агента через системный диалог."""
        if self._closed:
            return None
        if self._agent_busy:
            self._flash_notice("Сначала дождитесь ответа агента или нажмите «Стоп».")
            return None
        initial = self._workspace if self._workspace.exists() else Path.home()
        try:
            chosen = filedialog.askdirectory(
                parent=self.winfo_toplevel(),
                title="Рабочая папка агента",
                initialdir=str(initial), mustexist=False)
        except tk.TclError:
            chosen = ""
        if not chosen:
            return None
        self._set_workspace(Path(chosen))
        return self._workspace

    def _set_workspace(self, path):
        """Сменить папку и пересоздать движок (старый закроется в фоне)."""
        self._workspace = Path(path).expanduser()
        self._update_workspace_label()
        self._save_mode_state()
        engine = self._engine
        self._engine = None
        self._engine_ready = False
        if engine is not None:
            # Разрешения «на сегодня» привязаны к папке — забываем их.
            threading.Thread(target=self._shutdown_engine,
                             args=(engine, True), daemon=True,
                             name="ai-agent-close").start()
        if not self._closed:
            self._add_bubble(
                "assistant", "Рабочая папка агента: " + _short_path(self._workspace, 70),
                who="Агент")
            self._agent_set_status("Готов")
            self._flash_notice("Рабочая папка изменена.")
            self._refresh_inspector()

    # ------------------------------------------------------- движок: пути
    def _session_login(self):
        """Логин из объекта сессии (без обрезки до «local»)."""
        session = self.session
        name = ""
        if session is not None:
            try:
                name = str(getattr(session, "username", "") or "")
            except Exception:
                name = ""
            if not name:
                info = getattr(session, "info", None)
                if isinstance(info, dict):
                    name = str((info.get("user") or {}).get("username") or "")
        return "".join(ch for ch in name if ch.isalnum() or ch in "-_.").strip()

    def _agent_login(self):
        """Имя папки агента: текущий логин или ``local``."""
        return self._session_login() or "local"

    def _agent_home(self):
        """``%APPDATA%\\PhotoEnjoyer\\dsh\\<логин>`` (или явный путь)."""
        if self._home_dir is not None:
            return self._home_dir
        appdata = os.environ.get("APPDATA")
        if appdata:
            base = Path(appdata) / branding.APP_SLUG
        elif os.name == "nt":
            base = Path.home() / "AppData" / "Roaming" / branding.APP_SLUG
        else:
            base = Path.home() / f".{branding.APP_SLUG.lower()}"
        return base / AGENT_HOME_FOLDER / self._agent_login()

    def _engine_base_url(self):
        """OpenAI-совместимый адрес прокси (DSH допишет ``/chat/completions``)."""
        api = getattr(self.session, "api", None)
        if api is None:
            try:
                api = getattr(self.client, "api", None)
            except Exception:
                api = None
        for attr in ("base_url", "base"):
            value = getattr(api, attr, None)
            if not value:
                continue
            base = str(value).rstrip("/")
            # У ApiClient поле ``base`` — корень сервера; прокси живёт под /v1.
            if attr == "base" and not base.endswith("/v1"):
                base += "/v1"
            return base
        return ""

    def _engine_api_key(self):
        token = getattr(self.session, "token", "") if self.session is not None else ""
        if not token:
            api = getattr(self.session, "api", None)
            token = getattr(api, "token", "") if api is not None else ""
        return str(token or "")

    def _agent_model(self):
        """Фактическая модель: выбор пользователя важнее серверного default."""
        model = str(self._selected_model or "").strip()
        if not model:
            model = str(self.ai_state.get("model") or "").strip()
        return model or DEFAULT_AGENT_MODEL

    # --------------------------------------------------- движок: создание
    def _ensure_agent_session(self, chat):
        """У агентского чата всегда есть dsh_session_id — иначе resume невозможен."""
        if not isinstance(chat, dict):
            return ""
        session_id = str(chat.get("dsh_session_id") or "").strip()
        if not session_id:
            session_id = uuid.uuid4().hex
            chat["dsh_session_id"] = session_id
            self._save_store()
        return session_id

    def _create_engine(self):
        """Создать и запустить движок (вызывается только из рабочего потока)."""
        workspace = Path(self._workspace)
        home = Path(self._agent_home())
        for folder in (workspace, home):
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass                   # движок сам сообщит о недоступной папке
        factory = self._engine_factory or _default_engine_factory
        chat = self._active_chat() or {}
        dsh_session_id = str(chat.get("dsh_session_id") or "").strip()
        engine = factory(
            session=self.session, workspace=workspace, home=home,
            model=self._agent_model(), base_url=self._engine_base_url(),
            api_key=self._engine_api_key(), max_tokens=AGENT_MAX_TOKENS,
            thinking=bool(self._thinking),
            dsh_session_id=dsh_session_id or None,
            on_event=self._engine_on_event,
            on_approval=self._engine_on_approval,
            on_done=self._engine_on_done,
            on_error=self._engine_on_error,
        )
        return engine

    def _shutdown_engine(self, engine, forget=False):
        """Остановить и закрыть движок. Никогда не бросает (фоновый поток)."""
        if engine is None:
            return
        if forget:
            action = getattr(engine, "forget_approvals", None)
            if callable(action):
                try:
                    action()
                except Exception:
                    pass
        for method in ("stop", "close"):
            action = getattr(engine, method, None)
            if callable(action):
                try:
                    action()
                except Exception:
                    pass

    # -------------------------------------------------- движок: колбэки
    def _engine_on_event(self, event):
        """Событие движка из рабочего потока — только очередь."""
        self._agent_q.put(("event", event))

    def _engine_on_done(self, payload=None):
        self._agent_q.put(("done", payload))

    def _engine_on_error(self, error=None):
        self._engine_errors += 1
        self._agent_q.put(("error", error))

    def _engine_on_approval(self, request):
        """Блокирует поток движка, пока главный поток не вернёт ответ."""
        item = {
            "request": request if isinstance(request, dict) else {"tool": str(request)},
            "event": threading.Event(),
            "holder": {},
        }
        self._agent_q.put(("approval", item))
        started = time.time()
        while not item["event"].wait(0.25):
            # Окно закрыли или движок завис — не держим поток вечно.
            if self._closed or time.time() - started > 900:
                return "reject"
        return item["holder"].get("answer", "reject")

    # ------------------------------------------------------ отправка
    def _agent_send(self):
        """Отправить запрос агенту (в фоне) вместе с вложениями."""
        if self._closed or self._agent_busy or self.busy or self.blocked:
            return
        stop_thread = self._agent_stop_thread
        if stop_thread is not None and stop_thread.is_alive():
            # «Стоп» уже нажат, старый рантайм ещё гасится в фоне — не плодим
            # второй экземпляр движка на той же папке home.
            self._flash_notice("Агент останавливается, подождите секунду.")
            return
        text = self._input_value().strip()
        attachments = list(self._pending_attachments)
        if not text and not attachments:
            self._flash_notice("Введите сообщение или прикрепите файл.")
            return
        if len(text) > 8000:
            self._flash_notice("Сообщение длиннее 8000 символов — сократите его.")
            return
        if self.balance is not None and self.balance < self.min_charge:
            self._block("Закончились токены",
                        "На балансе меньше минимального запроса. Пополните "
                        "баланс, чтобы продолжить.", show_topup=True)
            return

        chat = self._active_chat()
        if chat is None:
            return
        self._ensure_agent_session(chat)
        # AgentEngine.run принимает строку, поэтому content-блоки превращаем в
        # текст: файлы — с заголовком, картинки — с путём для чтения агентом.
        prompt = agent_prompt(text, attachments)
        if not prompt:
            self._flash_notice("Сообщение пустое.")
            return
        self._inflight_chat_id = chat["id"]
        self._add_bubble("user", text, attachments=attachments)
        self._append_store_message("user", text, attachments, chat_id=chat["id"])
        self._clear_input()
        self._clear_attachments()
        self._last_prompt = prompt
        self._start_agent_job(prompt)

    def _start_agent_job(self, prompt):
        """Запустить движок/запрос в фоне и включить опрос очереди."""
        if self._closed:
            return
        chat = self._active_chat()
        if chat is not None and not self._inflight_chat_id:
            self._inflight_chat_id = chat["id"]
        self._agent_streamed = False
        self._agent_text_widget = None
        self._agent_stopping = False
        self._agent_cancelled = False
        self._agent_retry_fallback = False
        self._hide_fallback_banner()
        self._hide_retry()
        self._begin_turn()
        self._agent_set_busy(True)
        # Новый ход — новые часы: секунды всегда считаются от отправки.
        self._agent_started_at = None
        self._agent_begin_phase("thinking", reset=True)
        create = self._engine is None or not self._engine_ready
        threading.Thread(target=self._agent_worker, args=(prompt, create),
                         daemon=True, name="ai-agent").start()
        self._ensure_agent_poll()

    def _agent_worker(self, prompt, create):
        """Рабочий поток: создать/запустить движок и выполнить run()."""
        if self._closed:
            return
        tag = "start_error" if create else "run_error"
        try:
            engine = self._engine
            if engine is None:
                engine = self._create_engine()
            if engine is None:
                raise _AgentEngineUnavailable("engine_missing")
            if create:
                # Ссылку кладём сразу: кнопка «Стоп» не должна ждать опроса.
                self._engine = engine
                errors_before = self._engine_errors
                started = engine.start()
                if started is False:
                    if self._agent_cancelled or self._closed:
                        return
                    # Движок уже сообщил причину через on_error; если нет —
                    # покажем общую ошибку запуска, чтобы окно не зависло.
                    if self._engine_errors == errors_before:
                        self._agent_q.put(
                            ("start_error", _AgentEngineUnavailable("start_failed")))
                    return
                self._agent_q.put(("engine_ready", engine))
            if self._closed or self._agent_cancelled:
                if create:
                    self._shutdown_engine(engine)
                return
            engine.run(prompt)
        except _AgentEngineUnavailable as exc:
            self._agent_q.put((tag, exc))
        except Exception as exc:              # поток не должен «умирать молча»
            self._agent_q.put((tag, exc))

    def _agent_set_busy(self, busy):
        self._agent_busy = bool(busy)
        try:
            if self._agent_busy:
                # СТОП стоит справа от «Отправить» — как в макете композера.
                self.btn_stop.pack(side=tk.RIGHT, before=self.btn_send)
            else:
                self.btn_stop.pack_forget()
        except (tk.TclError, AttributeError):
            pass
        if self._agent_busy:
            self._arm_agent_watchdog()
        else:
            # Ход завершён: часы и отметка последнего события больше не нужны.
            self._agent_phase = "idle"
            self._agent_started_at = None
            self._agent_last_event = None
            self._agent_slow = False
            self._cancel_agent_tick()
            self._disarm_agent_watchdog()
            if self._runtime_state != "ОШИБКА":
                self._runtime_state = "OK"
            # «Активность»: ход закончился — текущий шаг «Готов». После
            # лимита шагов подпись не трогаем: там своё сообщение.
            self._activity_phase = "idle"
            if not self._activity_running and not self._agent_limit_hit:
                self._activity_current = "Готов" if self._agent_steps else ""
        self._update_statusbar()
        self._update_send_state()
        self._refresh_inspector()
        self._render_activity()

    # ------------------------------------------------- страховка от зависания
    def _arm_agent_watchdog(self):
        """Завести таймер: если ход не закрылся, окно само снимет блокировку."""
        self._disarm_agent_watchdog()
        if self._closed:
            return
        try:
            self._agent_ui_job = self.after(AGENT_UI_WATCHDOG_MS,
                                            self._agent_ui_timeout)
        except tk.TclError:
            self._agent_ui_job = None

    def _disarm_agent_watchdog(self):
        job, self._agent_ui_job = getattr(self, "_agent_ui_job", None), None
        if job is not None:
            try:
                self.after_cancel(job)
            except Exception:
                pass

    def _agent_ui_timeout(self):
        """Движок не отдал ни on_done, ни on_error — снимаем «Думает…» сами."""
        self._agent_ui_job = None
        if self._closed or not self._agent_busy:
            return
        if self._approval_dialog is not None or self._pending_approvals:
            # Пользователь ещё выбирает «Разрешить/Запретить» — это не
            # зависание, просто ждём ответа и продлеваем страховку.
            self._arm_agent_watchdog()
            return
        self._agent_cancelled = True
        self._agent_stopping = True
        engine, self._engine = self._engine, None
        self._engine_ready = False
        if engine is not None:
            threading.Thread(target=self._shutdown_engine, args=(engine,),
                             daemon=True, name="ai-agent-timeout").start()
        self._handle_engine_error(
            {"code": "silence_timeout",
             "message": ENGINE_MESSAGES["silence_timeout"]},
            from_start=False)

    def _update_send_state(self):
        """Пока идёт ход, поле ввода и кнопки выключены.

        Раньше блокировалась только кнопка: Enter продолжал отправлять
        сообщения, и пользователь видел несколько «Привет!» подряд. Теперь
        поле ввода переводится в ``disabled`` — Tk не отдаёт ему клавиши, и
        повторно отправить сообщение нельзя до ``on_done``/``on_error``.
        """
        busy = self.blocked or self.busy or self._agent_busy
        try:
            self.btn_send.set_enabled(not busy)
        except (tk.TclError, AttributeError):
            pass
        try:
            self.btn_attach.configure(state=("disabled" if busy else "normal"))
        except (AttributeError, tk.TclError):
            pass
        try:
            self.input.configure(
                state=("disabled" if busy else "normal"),
                fg=(self.p["dim"] if busy else self.p["text"]),
            )
        except (AttributeError, tk.TclError, KeyError):
            pass
        self._update_char_count()

    def _agent_set_status(self, text, color=None):
        try:
            self.agent_status.configure(
                text=text, fg=color or self.p["text_dim"])
        except tk.TclError:
            pass
        # Точка пульсирует только в «Думает…» и только при включённых
        # анимациях. В остальных состояниях она статична.
        if str(text or "").startswith("Думает"):
            self._start_status_pulse()
        else:
            self._stop_status_pulse()

    # -------------------------------------------- пульсирующая точка (п. 4)
    def _draw_status_dot(self, color, radius):
        """Перерисовать точку статуса: ореол + ядро, без blur (Tk не умеет)."""
        canvas = getattr(self, "agent_status_dot", None)
        if canvas is None:
            return
        try:
            width = max(1, canvas.winfo_width())
            height = max(1, canvas.winfo_height())
            if width <= 1:
                width = height = self._px(12)
            canvas.delete("all")
            ai_hud.draw_dot(canvas, width / 2.0, height / 2.0, color,
                            radius=max(1, self._px(radius)), glow=True)
        except (tk.TclError, AttributeError):
            pass

    def _start_status_pulse(self):
        self._pulse_active = True
        if not self._animations or self._closed:
            # Анимации выключены — показываем спокойную точку.
            self._draw_status_dot(self.p["muted"], 2)
            return
        if self._pulse_job is None:
            self._pulse_step = 0
            self._pulse_tick()

    def _stop_status_pulse(self):
        self._pulse_active = False
        job, self._pulse_job = self._pulse_job, None
        if job is not None:
            try:
                self.after_cancel(job)
            except Exception:
                pass
        self._draw_status_dot(self.p["muted"], 2)

    def _pulse_tick(self):
        self._pulse_job = None
        if (self._closed or not self._pulse_active
                or not self._animations):
            return
        self._pulse_step = (self._pulse_step + 1) % 24
        phase = (1.0 - math.cos(2.0 * math.pi * self._pulse_step / 24.0)) / 2.0
        color = ai_hud.mix(self.p["cyan"], self.p["magenta"], phase)
        self._draw_status_dot(color, 2.0 + 2.0 * phase)
        try:
            self._pulse_job = self.after(90, self._pulse_tick)
        except tk.TclError:
            self._pulse_job = None

    # ------------------------------------------- индикатор хода (секунды)
    def _agent_begin_phase(self, phase, reset=False):
        """Переключить фазу статуса агента и запустить часы фазы.

        Фазы: ``thinking`` — «Думает… 0:37» (до первого текста), ``answering``
        — «Отвечает… 0:12» (первый text/tool), ``retrying`` — «Перезапускаю
        движок…», ``approval`` — ждём человека, ``idle`` — ход завершён.

        ``reset=True`` начинает новый ход. Переход thinking→answering (и
        обратно после повтора) тоже перезапускает счётчик: таймер «Отвечает»
        считается от первого текста, а не от отправки.
        """
        if self._closed:
            return
        now = time.monotonic()
        previous = self._agent_phase
        self._agent_phase = phase
        phase_changed = phase != previous
        # Часы перезапускаем на новом ходу, при входе в «Отвечает…» и после
        # перезапуска рантайма. Возврат из «Ждёт подтверждения» продолжает
        # прежний счётчик «Думает…».
        restart_clock = (reset or self._agent_started_at is None
                         or (phase_changed and (
                             phase == "answering"
                             or previous in ("idle", "retrying"))))
        if restart_clock:
            self._agent_started_at = now
        self._agent_last_event = now
        if phase in ("thinking", "answering"):
            # Любая активность сервера снимает «slow»-приписку.
            self._agent_slow = False
        # Панель «Активность»: инструмент важнее фазы, поэтому подпись
        # текущего шага меняем только когда ни один инструмент не выполняется.
        self._activity_phase = phase
        if not self._activity_running:
            self._activity_current = {
                "thinking": "Думает", "answering": "Отвечает",
                "retrying": "Перезапускает движок",
                "approval": "Ждёт подтверждения",
                "idle": "Готов", "done": "Готов"}.get(phase, "")
            self._render_activity()
        self._agent_status_render()
        self._arm_agent_tick()

    def _agent_status_render(self):
        """Собрать текст статуса: секунды, повтор и подсказка о тишине."""
        if self._agent_phase not in ("thinking", "answering", "retrying"):
            return
        if self._agent_phase == "retrying":
            text = (AGENT_FALLBACK_TEXT if self._agent_retry_fallback
                    else AGENT_RETRY_TEXT)
            color = self.p["warning"]
        else:
            started = self._agent_started_at or time.monotonic()
            elapsed = max(0, int(time.monotonic() - started))
            clock = f"{elapsed // 60}:{elapsed % 60:02d}"
            if self._agent_phase == "answering":
                text = f"Отвечает… {clock}"
                color = self.p["lime"]
            else:
                text = f"Думает… {clock}"
                color = icons.NEON["cyan"]
        # Подсказка: либо движок прислал status/slow, либо мы сами видим, что
        # событий нет 3 минуты. Ход при этом НЕ прерывается.
        slow = self._agent_slow
        last = self._agent_last_event
        if (not slow and last is not None and self._agent_phase != "retrying"
                and time.monotonic() - last >= AGENT_SLOW_SECONDS):
            slow = True
        if slow and self._agent_phase != "retrying":
            text += " " + AGENT_SLOW_HINT
        self._agent_set_status(text, color)

    def _arm_agent_tick(self):
        """Завести обновление статуса раз в секунду (идемпотентно)."""
        self._cancel_agent_tick()
        if self._closed or not self._agent_busy:
            return
        if self._agent_phase not in ("thinking", "answering", "retrying"):
            return
        try:
            self._agent_tick_job = self.after(AGENT_TICK_MS, self._agent_tick)
        except tk.TclError:
            self._agent_tick_job = None

    def _cancel_agent_tick(self):
        job, self._agent_tick_job = self._agent_tick_job, None
        if job is not None:
            try:
                self.after_cancel(job)
            except Exception:
                pass

    def _agent_tick(self):
        """Раз в секунду обновить «Думает… 0:37» и проверить тишину."""
        self._agent_tick_job = None
        if self._closed or not self._agent_busy:
            return
        if self._agent_phase not in ("thinking", "answering", "retrying"):
            return
        self._agent_status_render()
        self._arm_agent_tick()

    def _hide_retry(self):
        try:
            self.btn_retry.pack_forget()
        except tk.TclError:
            pass

    def _show_retry(self):
        try:
            self.btn_retry.pack(side=tk.RIGHT, padx=(0, self._px(6)),
                                before=self.char_count)
        except (tk.TclError, AttributeError):
            pass

    # ---------------------------------------------------- очередь агента
    def _ensure_agent_poll(self):
        if self._agent_job is None and not self._closed:
            try:
                self._agent_job = self.after(30, self._agent_poll)
            except tk.TclError:
                self._agent_job = None

    def _agent_poll(self):
        """Главный поток: забрать события движка и обновить виджеты."""
        self._agent_job = None
        if self._closed:
            return
        while True:
            try:
                kind, payload = self._agent_q.get_nowait()
            except queue.Empty:
                break
            if kind == "event":
                self._agent_on_event(payload)
            elif kind == "approval":
                self._queue_approval(payload)
            elif kind == "engine_ready":
                self._engine = payload
                self._engine_ready = True
                if not self._agent_busy:
                    self._runtime_state = "OK"
                self._update_statusbar()
                self._refresh_inspector()
            elif kind == "done":
                self._on_agent_done(payload)
            elif kind == "error":
                self._handle_engine_error(payload, from_start=False)
            elif kind == "start_error":
                self._handle_engine_error(payload, from_start=True)
            elif kind == "run_error":
                self._handle_engine_error(payload, from_start=False)
        if (self._agent_busy or self._approval_dialog is not None
                or self._pending_approvals):
            try:
                self._agent_job = self.after(40, self._agent_poll)
            except tk.TclError:
                self._agent_job = None

    # ------------------------------------------------- события агента
    def _agent_on_event(self, event):
        if not isinstance(event, dict):
            return
        kind = str(event.get("type") or event.get("kind") or "")
        if kind == "status":
            state = str(event.get("state") or "")
            if state == "slow":
                # Модель долго молчит, но работает: показываем приписку и
                # НЕ считаем это событием сервера (иначе таймер сбрасывался
                # бы сам собой).
                if self._agent_busy:
                    self._agent_slow = True
                    self._agent_status_render()
                return
        # Любое настоящее событие движка продлевает жизнь подсказке о
        # «долгом» молчании.
        self._agent_last_event = time.monotonic()
        if kind == "status":
            state = str(event.get("state") or "")
            if state == "thinking" and self._agent_busy:
                # Не откатываем «Отвечает…» назад в «Думает…»: движок может
                # прислать session.status running и во время ответа.
                if self._agent_phase != "answering":
                    self._agent_slow = False
                    self._agent_begin_phase("thinking")
            elif state == "answering" and self._agent_busy:
                self._agent_slow = False
                self._agent_begin_phase("answering")
            elif state == "retrying" and self._agent_busy:
                # Движок перезапускает рантайм и повторит тот же prompt.
                # Даём повторной попытке полное окно страховки UI.
                self._arm_agent_watchdog()
                # Часть текста от первой попытки могла уже прийти: закрываем
                # её пузырь, чтобы ответ повтора не приклеился к обрывку.
                self._finish_stream_bubble()
                self._agent_text_widget = None
                self._agent_retry_fallback = bool(event.get("fallback"))
                self._agent_begin_phase("retrying")
                if self._agent_retry_fallback:
                    # DPI оборвал поток: линия в ленте + баннер с «Повторить».
                    self._add_bubble("assistant", AGENT_FALLBACK_LINE,
                                     kind="system", who="Агент")
                    self._show_fallback_banner(FALLBACK_BANNER)
                else:
                    self._add_bubble("assistant", AGENT_RETRY_LINE,
                                     kind="system", who="Агент")
                self._schedule_feed_scroll()
            elif state == "idle" and self._agent_busy:
                # Ход закончился: гасим часы, чтобы тик не вернул «Думает…»
                # поверх «Готово» (on_done следом снимет блокировку).
                self._agent_phase = "done"
                self._cancel_agent_tick()
                self._agent_set_status("Готово", self.p["success"])
        elif kind == "text":
            chunk = event.get("text")
            if chunk is None:
                chunk = event.get("delta")
            if chunk:
                self._agent_slow = False
                self._agent_append_text(str(chunk))
        elif kind == "tool":
            self._agent_slow = False
            self._agent_on_tool(event)

    def _agent_on_tool(self, event):
        """Вызов инструмента → карточка в ленте (старт и конец).

        Параллельно обновляем панель «Активность»: карточка показывает
        подробности в ленте, панель — короткую сводку и счётчик шагов.
        События подагента в ленту карточкой не попадают — для них есть
        отдельная строка «Подагент: …» (пункт 7.4).
        """
        if self._agent_busy and self._agent_phase == "thinking":
            # Первый инструмент — тоже начало ответа.
            self._agent_begin_phase("answering")
        # Признаки подагента проверяем до карточки и счётчика шагов.
        if self._apply_subagent_event(event):
            self._schedule_feed_scroll()
            return
        phase = str(event.get("phase") or "start").lower()
        name = str(event.get("name") or event.get("tool") or "tool")
        args = event.get("args")
        if phase in ("end", "done", "finish", "error"):
            card = self._find_running_card(name)
            if card is None:                  # конец без старта — не теряем событие
                self._count_tool(name)
                card = _ToolCard(self, name, args, phase="start")
                self._bind_wheel(card.frame, "feed")
                if self._dnd_installed:
                    self._register_drop_target(card.frame)
                self._tool_cards.append(card)
            failed = phase == "error" or _tool_failed(event)
            card.finish(event.get("result"), error=failed)
            self._finish_activity_step(name, failed=failed,
                                       result=event.get("result"))
        else:
            # Текст после инструмента — новый пузырь; предыдущий закрываем.
            self._finish_stream_bubble()
            self._agent_text_widget = None
            self._count_tool(name)
            card = _ToolCard(self, name, args, phase="start")
            self._bind_wheel(card.frame, "feed")
            if self._dnd_installed:
                self._register_drop_target(card.frame)
            self._tool_cards.append(card)
            self._start_activity_step(name, args)
        if self._agent_busy and self._agent_phase == "thinking":
            self._agent_status_render()
        self._schedule_feed_scroll()

    def _count_tool(self, name):
        """Учесть вызов инструмента в инспекторе «Пульт»."""
        key = str(name or "tool")
        self._tool_stats[key] = self._tool_stats.get(key, 0) + 1
        self._render_tool_stats()
        self._refresh_inspector()

    def _find_running_card(self, name):
        for card in reversed(self._tool_cards):
            if not card.finished and card.name == name:
                return card
        return None

    def _agent_append_text(self, chunk):
        if self._agent_busy and self._agent_phase == "thinking":
            # Первый текст — фаза «Отвечает…», таймер ответа с нуля.
            self._agent_begin_phase("answering")
        widget = self._agent_text_widget
        if widget is None:
            # Новый пузырь не должен начинаться с пустых строк: иначе после
            # карточки инструмента остаётся визуальная «дыра».
            chunk = str(chunk).lstrip("\r\n")
            if not chunk:
                return
            widget = self._add_bubble("assistant", "", who="Агент")
            self._agent_text_widget = widget
        bubble = self._bubble_for(widget)
        if bubble is not None:
            bubble.append_text(chunk)
            self._agent_streamed = True
            self._schedule_feed_scroll()

    def _bubble_for(self, widget):
        for bubble in self._bubble_objects:
            if bubble.text_widget is widget:
                return bubble
        return None

    def _finish_stream_bubble(self):
        """Закрыть текущий потоковый пузырь: разметка markdown + высота."""
        bubble = self._bubble_for(self._agent_text_widget)
        if bubble is not None:
            bubble.finish_stream()

    def _schedule_feed_scroll(self):
        if self._closed:
            return
        try:
            self.after_idle(self._scroll_to_bottom)
        except tk.TclError:
            pass

    # ------------------------------------------------- завершение
    def _on_agent_done(self, payload):
        if self._closed:
            return
        # Секунды хода считаем до сброса «занято»: _agent_set_busy чистит часы.
        elapsed = 0.0
        if self._turn_started is not None:
            elapsed = max(0.0, time.monotonic() - self._turn_started)
        self._finish_stream_bubble()
        self._agent_set_busy(False)
        self._hide_fallback_banner()
        self._agent_text_widget = None
        stopped = self._agent_stopping
        self._agent_stopping = False
        if isinstance(payload, dict) and payload.get("error"):
            self._handle_engine_error(payload.get("error"), from_start=False)
            return
        text = ""
        chat_id = self._inflight_chat_id
        usage = None
        balance_after = None
        if isinstance(payload, dict):
            text = str(payload.get("text") or payload.get("reply") or "").strip()
            # Движок возвращает фактический id сессии DSH — храним его в чате,
            # чтобы следующее открытие сделало resume именно этой сессии.
            session_id = str(payload.get("session") or "").strip()
            chat = ai_store.get_chat(self._store, chat_id) if chat_id else None
            if chat is not None and session_id and chat.get("dsh_session_id") != session_id:
                chat["dsh_session_id"] = session_id
                self._save_store()
            usage = payload.get("usage")
            if isinstance(usage, dict):
                self._track_usage(usage)
            balance = payload.get("balance")
            if balance is not None:
                try:
                    balance_after = int(balance)
                    self.balance = balance_after
                    self._update_balance_label()
                except (TypeError, ValueError):
                    balance_after = None
        elif isinstance(payload, str):
            text = payload.strip()
        if text and not self._agent_streamed:
            self._add_bubble("assistant", text, who="Агент")
        if text and not stopped:
            self._append_store_message("assistant", text, chat_id=chat_id)
        if not stopped:
            # «Списано» окончательно уточнит state() сразу после хода.
            self._finish_turn_metrics(usage, balance_after=balance_after,
                                      seconds=elapsed,
                                      wait_state=(balance_after is None))
        if stopped:
            self._agent_set_status("Остановлено", self.p["warning"])
            self._runtime_state = "OK"
        else:
            self._agent_set_status("Готово", self.p["success"])
            self._hide_retry()
        self._inflight_chat_id = None
        self._schedule_feed_scroll()
        # Баланс мог измениться после агентского запроса — обновляем из state.
        if not stopped:
            self.refresh_state()

    def _handle_engine_error(self, exc, from_start=False):
        """Ошибка движка: человеческий текст, статус и «Повторить»."""
        if self._closed:
            return
        code, message = _engine_error_info(exc)
        self._finish_stream_bubble()
        self._agent_set_busy(False)
        self._agent_stopping = False
        self._agent_text_widget = None
        self._runtime_state = "ОШИБКА"
        self._update_statusbar()
        self._refresh_inspector()
        self._add_bubble("assistant", message, kind="error", who="Агент")
        self._agent_set_status("Ошибка", self.p["danger"])
        self._show_retry()              # «Повторить» есть у любой ошибки
        if code == "stream_broken":
            # Короткий повтор тоже оборвался: предлагаем VPN и кнопку повтора.
            self._show_fallback_banner(FALLBACK_BANNER)
        blocking = code in ("no_balance", "ai_disabled", "not_updated", "unauthorized")
        if code in ("silence_timeout", "timeout", "runtime_stopped",
                    "runtime_error", "upstream_error"):
            # Рантайм мог быть погашен (watchdog/«Стоп»): следующий запрос
            # должен поднять его заново, а не идти в мёртвый процесс.
            self._engine_ready = False
        if from_start or code in ("engine_missing", "runtime", "start_failed",
                                  "workspace_error"):
            engine, self._engine = self._engine, None
            self._engine_ready = False
            if engine is not None:
                threading.Thread(target=self._shutdown_engine, args=(engine,),
                                 daemon=True, name="ai-agent-close").start()
        if code == "no_balance":
            self._block("Закончились токены", message, show_topup=True)
        elif blocking:
            titles = {"ai_disabled": "AI-ассистент отключён",
                      "not_updated": "Сервер не обновлён",
                      "unauthorized": "Нужен вход в аккаунт"}
            self._block(titles[code], message, show_topup=False)
        self._schedule_feed_scroll()

    def stop_agent(self):
        """Кнопка «Стоп»: прервать текущий запрос агента.

        ``engine.stop()`` закрывает рантайм и ждёт рабочий поток — это может
        занять секунды, поэтому гасим движок в фоне: окно должно отреагировать
        мгновенно и сразу снять блокировку с поля ввода.
        """
        if self._closed or not self._agent_busy:
            return
        self._finish_stream_bubble()
        self._hide_fallback_banner()
        self._agent_cancelled = True
        self._agent_stopping = True
        # Если висит подтверждение — закрываем его отказом, иначе поток
        # движка останется ждать ответа до таймаута.
        dialog = self._approval_dialog
        if dialog is not None:
            try:
                dialog.choose("reject")
            except Exception:
                pass
        pending, self._pending_approvals = self._pending_approvals, []
        for item in pending:
            self._resolve_approval(item, "reject", "tool")
        engine, self._engine = self._engine, None
        self._engine_ready = False      # следующий запрос снова поднимет рантайм
        if engine is not None:
            thread = threading.Thread(
                target=self._shutdown_engine, args=(engine,),
                daemon=True, name="ai-agent-stop")
            self._agent_stop_thread = thread
            thread.start()
        self._agent_set_busy(False)
        self._agent_set_status("Остановлено", self.p["warning"])
        # Ручная остановка: в «Активности» так и пишем (лимит шагов ставит
        # свою подпись и сюда не попадает).
        if not self._agent_limit_hit:
            self._activity_current = "Остановлено"
            self._render_activity()
        self._flash_notice("Агент остановлен.")

    def retry_agent(self):
        """Повторить последний запрос после ошибки."""
        if self._closed or self._agent_busy or self.blocked:
            return
        stop_thread = self._agent_stop_thread
        if stop_thread is not None and stop_thread.is_alive():
            self._flash_notice("Агент останавливается, подождите секунду.")
            return
        prompt = str(self._last_prompt or "").strip()
        if not prompt:
            return
        self._hide_retry()
        self._start_agent_job(prompt)

    # -------------------------------------------------- регенерация (п. 12)
    def _last_user_message(self, chat=None):
        """Последнее сообщение пользователя в чате (или None)."""
        chat = chat if chat is not None else self._active_chat()
        if chat is None:
            return None
        for message in reversed(chat.get("messages") or []):
            if str(message.get("role") or "") == "user":
                return message
        return None

    def regenerate(self):
        """«ПОВТОРИТЬ»: заново отправить последний запрос пользователя.

        Новое сообщение пользователя в историю не пишется — запрос тот же.
        Старый ответ остаётся в ленте с пометкой «(повтор)». Для агента
        повторяем сохранённый ``_last_prompt`` (сессия DSH помнит контекст),
        для чата — обрезаем историю до последнего вопроса, чтобы модель не
        продолжала собственный ответ.
        """
        if self._closed:
            return None
        if self._agent_busy or self.busy or self.blocked:
            self._flash_notice("Дождитесь ответа или нажмите «Стоп».")
            return None
        chat = self._active_chat()
        if chat is None:
            return None
        last_user = self._last_user_message(chat)
        if last_user is None:
            self._flash_notice("Нет запроса, который можно повторить.")
            return None
        # Помечаем именно предыдущий ответ: он остаётся в истории.
        old_answer = None
        for bubble in reversed(getattr(self, "_bubble_objects", [])):
            if (getattr(bubble, "role", "") == "assistant"
                    and getattr(bubble, "kind", "normal") not in ("system", "error")):
                old_answer = bubble
                break
        if old_answer is not None:
            old_answer.mark_repeat()
        if self._mode == MODE_AGENT:
            prompt = str(self._last_prompt or "").strip()
            if not prompt:
                prompt = agent_prompt(str(last_user.get("text") or ""),
                                      last_user.get("attachments") or [])
            if not prompt:
                self._flash_notice("Нет запроса, который можно повторить.")
                return None
            self._hide_retry()
            self._inflight_chat_id = chat["id"]
            self._start_agent_job(prompt)
            self._flash_notice("Повторяю последний запрос…", self.p["cyan"])
            return prompt
        # Серверный чат: история до последнего вопроса включительно.
        prefix = []
        for message in chat.get("messages") or []:
            prefix.append({"role": message.get("role"),
                           "content": str(message.get("text") or "")})
            if message is last_user:
                break
        prefix = trim_history([item for item in prefix
                               if str(item.get("content") or "").strip()])
        if not prefix:
            self._flash_notice("Нет запроса, который можно повторить.")
            return None
        self._inflight_chat_id = chat["id"]
        self._history = prefix
        self._last_chat_messages = list(prefix)
        self._awaiting_user = True
        self._hide_fallback_banner()
        self._begin_turn()
        self._set_busy(True)
        client = self.client
        self._submit(
            lambda: client.chat(list(prefix),
                                on_fallback=self._on_chat_fallback), "chat")
        self._flash_notice("Повторяю последний запрос…", self.p["cyan"])
        return prefix

    # ------------------------------------------------------ подтверждения
    def _queue_approval(self, item):
        if not isinstance(item, dict):
            return
        if self._approval_dialog is not None:
            self._pending_approvals.append(item)
            return
        self._show_approval(item)

    def _show_approval(self, item):
        request = item.get("request") or {}
        if self._closed:
            self._resolve_approval(item, "reject", request.get("tool", "tool"))
            return
        try:
            self._approval_dialog = _ApprovalDialog(
                self, request,
                lambda answer, tool: self._finish_approval(item, answer, tool))
        except tk.TclError:
            self._approval_dialog = None
            self._resolve_approval(item, "reject", request.get("tool", "tool"))
            return
        self._agent_begin_phase("approval")
        self._agent_set_status("Ждёт подтверждения", self.p["warning"])

    def _finish_approval(self, item, answer, tool):
        self._approval_dialog = None
        self._resolve_approval(item, answer, tool)
        if self._pending_approvals and not self._closed:
            try:
                self.after(30, self._show_next_approval)
            except tk.TclError:
                pass

    def _resolve_approval(self, item, answer, tool):
        """Отдать ответ ждущему потоку и показать строку в ленте."""
        holder = item.get("holder")
        if isinstance(holder, dict):
            holder["answer"] = answer
        event = item.get("event")
        if event is not None:
            try:
                event.set()
            except Exception:
                pass
        if self._closed:
            return
        line = {"today": "Разрешено на сегодня: ",
                "once": "Разрешено: ",
                "reject": "Запрещено: "}.get(answer, "Запрещено: ")
        # Разрешения — служебные строки ленты (тонкая линия с иконкой).
        self._add_bubble("assistant", line + str(tool), kind="system",
                         who="Агент")
        self._count_approval(answer, tool)
        if self._agent_busy and self._agent_phase != "retrying":
            # Человек ответил — снова «Думает…», счётчик продолжает идти.
            self._agent_begin_phase("thinking")
        self._schedule_feed_scroll()

    def _count_approval(self, answer, tool):
        """Счётчик подтверждений «за сегодня» для инспектора."""
        today = time.strftime("%d.%m.%Y")
        if self._approvals.get("date") != today:
            self._approvals = {"date": today, "allowed": 0, "denied": 0,
                               "today": 0, "last": ""}
        self._approvals["today"] = int(self._approvals.get("today", 0)) + 1
        if answer == "reject":
            self._approvals["denied"] = int(self._approvals.get("denied", 0)) + 1
        else:
            self._approvals["allowed"] = int(self._approvals.get("allowed", 0)) + 1
        self._approvals["last"] = str(tool or "")
        self._refresh_inspector()
        self._save_mode_state()

    def _show_next_approval(self):
        if self._closed or self._approval_dialog is not None:
            return
        if not self._pending_approvals:
            return
        self._show_approval(self._pending_approvals.pop(0))

    # ------------------------------------------------------------- старт
    def start(self):
        """Загружает чаты пользователя и баланс (повторный вызов безопасен).

        Хаб вызывает ``start()`` ещё раз после показа окна — этим пользуемся,
        чтобы дожать размер окна 1120×780 (мин. 980×680) уже на экране.
        """
        if self._closed:
            return
        if not self._started:
            self._started = True
            self._render_active_chat()
            self._render_chat_list()
            self.refresh_state()
        self._refresh_inspector()
        self._update_statusbar()
        self._schedule_window_fit()

    def _schedule_window_fit(self):
        """Поставить подгонку размера окна после раскладки (идемпотентно)."""
        if self._window_fitted or self._closed:
            return
        try:
            self.after(1, self._fit_window_size)
        except tk.TclError:
            pass

    def _fit_window_size(self):
        """Довести Toplevel до 1120×780 (мин. 980×680), не сужая его.

        Панель живёт и внутри тестового ``Tk``-корня — там геометрию не
        трогаем. На маленьком экране размер аккуратно ужимается, чтобы окно
        целиком влезало при 150 % DPI.
        """
        self._window_fitted = True
        if self._closed:
            return
        try:
            top = self.winfo_toplevel()
            if not isinstance(top, tk.Toplevel) or not top.winfo_exists():
                return
            screen_w = max(800, int(top.winfo_screenwidth()))
            screen_h = max(600, int(top.winfo_screenheight()))
            max_w = max(self._px(760), int(screen_w * 0.94))
            max_h = max(self._px(520), int(screen_h * 0.90))
            want_w = min(self._px(self.WIDTH), max_w)
            want_h = min(self._px(self.HEIGHT), max_h)
            min_w = min(self._px(self.MIN_WIDTH), max_w)
            min_h = min(self._px(self.MIN_HEIGHT), max_h)
            want_w = max(want_w, min_w)
            want_h = max(want_h, min_h)
            cur_w = max(1, int(top.winfo_width()))
            cur_h = max(1, int(top.winfo_height()))
            new_w, new_h = max(cur_w, want_w), max(cur_h, want_h)
            if new_w != cur_w or new_h != cur_h:
                x = int(top.winfo_x())
                y = int(top.winfo_y())
                if x <= 0 and y <= 0:
                    x = max(0, (screen_w - new_w) // 2)
                    y = max(0, (screen_h - new_h) // 3)
                top.geometry(f"{new_w}x{new_h}+{x}+{y}")
            # Пользователь может ужать окно до 980×680 (в масштабе DPI),
            # но не меньше: тогда рейл и «Пульт» ещё помещаются.
            top.minsize(int(min_w), int(min_h))
        except (tk.TclError, AttributeError, TypeError, ValueError):
            pass

    def _load_history(self):
        """Совместимое имя: показать сообщения активного чата."""
        self._render_active_chat()

    # ------------------------------------------------------------ баланс
    def refresh_state(self):
        if self._closed:
            return
        self._submit(self.client.state, "state")

    def _apply_state(self, data):
        self.ai_state = dict(data or {})
        self.pay = self.ai_state.get("pay") or {}
        try:
            self.balance = int(self.ai_state.get("balance"))
        except (TypeError, ValueError):
            self.balance = None
        try:
            self.min_charge = int(self.ai_state.get("min_charge") or 500)
        except (TypeError, ValueError):
            self.min_charge = 500
        try:
            self.rub_per_million = float(self.ai_state.get("rub_per_million") or 150)
        except (TypeError, ValueError):
            self.rub_per_million = 150
        # Глубокое мышление и модели приходят с сервера: тумблер честно
        # показывает запрет администратора, а выбор модели — из списка.
        self._apply_ai_preferences(self.ai_state)
        self._update_balance_label()
        self._update_statusbar()
        self._set_online(True)
        # После агентского хода именно state() даёт фактический баланс:
        # «списано» = баланс до хода − баланс после.
        if getattr(self, "_turn_pending_state", False):
            self._turn_pending_state = False
            self._apply_state_turn_delta()

        if not self.ai_state.get("enabled", True):
            self._block("AI-ассистент отключён", MESSAGES["ai_disabled"],
                        show_topup=False)
        elif self.balance is not None and self.balance < self.min_charge:
            self._block("Закончились токены",
                        "На балансе меньше минимального запроса. Пополните "
                        "баланс, чтобы продолжить.", show_topup=True)
        else:
            self._unblock()
        if self._topup_dialog is not None:
            self._topup_dialog.refresh_requests(
                self.ai_state.get("requests") or [])
        self._refresh_inspector()

    def _apply_state_turn_delta(self):
        """Пересчитать «списано» за ход по фактическому балансу из state()."""
        before = self._balance_before_turn
        if before is None or self.balance is None:
            return
        charged = max(0, int(before) - int(self.balance))
        old = int(self._turn_usage.get("charged") or 0)
        if charged != old:
            self._turn_usage["charged"] = charged
            self._session_usage["charged"] = max(
                0, int(self._session_usage.get("charged") or 0) + (charged - old))
        self._refresh_inspector()

    def _begin_turn(self):
        """Начать ход: запомнить баланс «до» и обнулить счётчики за ход."""
        self._balance_before_turn = self.balance
        self._turn_started = time.monotonic()
        self._turn_usage = {"in": 0, "out": 0, "charged": 0,
                            "tokens": 0, "seconds": 0.0}
        self._turn_pending_state = False
        self._refresh_inspector()

    @staticmethod
    def _usage_int(usage, key):
        try:
            return max(0, int((usage or {}).get(key) or 0))
        except (TypeError, ValueError, AttributeError):
            return 0

    def _finish_turn_metrics(self, usage=None, balance_after=None,
                             seconds=None, wait_state=False):
        """Записать показатели хода в инспектор и в подвал последнего пузыря."""
        turn = self._turn_usage
        turn["in"] = self._usage_int(usage, "in")
        turn["out"] = self._usage_int(usage, "out")
        turn["tokens"] = turn["in"] + turn["out"]
        if seconds is None and self._turn_started is not None:
            seconds = time.monotonic() - self._turn_started
        turn["seconds"] = max(0.0, float(seconds or 0.0))
        charged = 0
        if self._balance_before_turn is not None and balance_after is not None:
            try:
                charged = max(0, int(self._balance_before_turn)
                              - int(balance_after))
            except (TypeError, ValueError):
                charged = 0
        if not charged:
            charged = self._usage_int(usage, "charged")
        turn["charged"] = charged
        self._session_usage["in"] += turn["in"]
        self._session_usage["out"] += turn["out"]
        self._session_usage["charged"] += charged
        # Агентский ход дополнительно уточняется через state() после ответа.
        self._turn_pending_state = bool(wait_state)
        self._apply_turn_metrics_to_last_bubble()
        self._refresh_inspector()
        self._turn_started = None

    def _apply_turn_metrics_to_last_bubble(self):
        """Подвал агентского пузыря: «1 230 t · 0:12»."""
        bubble = next((item for item in reversed(self._bubble_objects)
                       if not item.user and item.kind != "system"), None)
        if bubble is None:
            return
        try:
            bubble.set_metrics(self._turn_usage.get("tokens"),
                               self._turn_usage.get("seconds"))
        except (tk.TclError, AttributeError):
            pass

    def _update_balance_label(self):
        """Чип баланса: моно «1 952 130 t · 3,9 ₽»."""
        if self.balance is None:
            text = "—"
        else:
            rub = float(self.balance) * float(self.rub_per_million) / 1_000_000
            text = f"{format_number(self.balance)} t · {format_rub(rub)} ₽"
        try:
            self.balance_label.configure(text=text)
        except (tk.TclError, AttributeError):
            pass
        self._refresh_inspector()

    def _on_state_error(self, exc):
        # Ошибка соединения видна и в топбаре: точка краснеет, статус OFFLINE.
        self._set_online(False)
        if exc.code == "no_balance":
            title = "Закончились токены"
        elif exc.code == "ai_disabled":
            title = "AI-ассистент отключён"
        elif exc.code == "not_updated":
            title = "Сервер не обновлён"
        elif exc.code == "unauthorized":
            title = "Нужен вход в аккаунт"
        else:
            # Нет связи: ввод не блокируем — сервер может вернуться.
            self._add_bubble("assistant", exc.message, kind="error")
            try:
                self.balance_label.configure(text="—")
            except (tk.TclError, AttributeError):
                pass
            return
        self._block(title, exc.message, show_topup=(exc.code == "no_balance"))

    def _block(self, title, text, show_topup=True):
        self.blocked = True
        self._hide_fallback_banner()
        self.banner_title.configure(text=title)
        self.banner_text.configure(text=text)
        if show_topup:
            self.banner_topup.grid()
        else:
            self.banner_topup.grid_remove()
        self.banner.grid()
        self.balance_label.configure(fg=self.p["danger"])
        try:
            self.input.configure(state="disabled", fg=self.p["text_faint"])
        except tk.TclError:
            pass
        self._update_send_state()

    def _unblock(self):
        self.blocked = False
        self.banner.grid_remove()
        self.balance_label.configure(fg=self.p["text"])
        try:
            self.input.configure(state="normal", fg=self.p["text"])
        except tk.TclError:
            pass
        self._update_send_state()

    # ------------------------------------------------------------- лента
    def _feed_width_hint(self):
        """Ширина ленты для предварительного расчёта высоты пузырей."""
        try:
            width = int(self.feed_canvas.winfo_width())
            if width > 20:
                return width
        except (tk.TclError, AttributeError):
            pass
        return max(self._px(260),
                   self._px(self.WIDTH) - self._px(232) - self._px(264)
                   - self._px(34))

    def _prime_bubble_height(self, widget, role, text):
        """Задать высоту Text до показа окна: первая отрисовка без 50 relayout."""
        text = str(text or "")
        if not text.strip():
            return
        try:
            font = self._measure_font(widget.cget("font"))
            char = max(5, font.measure("0"))
            if role == "user":
                width = self._bubble_chars(role) * char + 2 * self._px(11) + 2
            else:
                width = max(80, self._feed_width_hint() - self._px(34))
            widget.configure(height=self._wrapped_lines(text, width, font))
            widget._fitted_width = width
        except (tk.TclError, TypeError, ValueError):
            pass

    def _bubble_chars(self, role="assistant"):
        """Ширина пузыря в символах: пользователь узкий, агент почти во всю ленту."""
        width = 0
        try:
            width = self.feed_canvas.winfo_width()
        except tk.TclError:
            width = 0
        if width <= 1:
            # Лента уже не на всю ширину окна: рейл 232 + пульт 264.
            width = (self._px(self.WIDTH) - self._px(232) - self._px(264)
                     - self._px(40))
        try:
            import tkinter.font as tkfont
            char = max(5, tkfont.Font(font=ai_hud.font_text(10)).measure("0"))
        except Exception:
            char = max(5, int(7 * self._scale))
        factor = 0.66 if role == "user" else 0.92
        return max(18, int(width * factor / char))

    def _add_bubble(self, role, text, kind="normal", who=None,
                    attachments=None, ts=None):
        if self._closed:
            return None
        # Проверяем позицию до вставки: после неё доля прокрутки уже сдвинется.
        self._clear_follow_if_at_bottom()
        bubble = _Bubble(self, role, str(text), kind=kind, who=who,
                         attachments=attachments, ts=ts)
        # Новый пузырь — новая зона колеса: подписываем его и всех детей.
        self._bind_wheel(getattr(bubble, "frame", None), "feed")
        # ...и новая drop-зона: файл можно бросить прямо на текст сообщения.
        if self._dnd_installed:
            self._register_drop_target(getattr(bubble, "frame", None))
        self.after_idle(self._scroll_to_bottom)
        self._schedule_feed_geometry()
        # «ПОВТОРИТЬ» переезжает к последнему ответу.
        self._update_repeat_buttons()
        return bubble.text_widget

    def _update_repeat_buttons(self):
        """Показать «ПОВТОРИТЬ» только у последнего ответа ассистента."""
        last = None
        for bubble in getattr(self, "_bubble_objects", []):
            if (getattr(bubble, "role", "") == "assistant"
                    and getattr(bubble, "kind", "normal") not in ("system", "error")
                    and not getattr(bubble, "is_greeting", False)):
                last = bubble
        for bubble in getattr(self, "_bubble_objects", []):
            button = getattr(bubble, "btn_repeat", None)
            if button is None:
                continue
            try:
                if bubble is last:
                    button.pack(side=tk.LEFT, padx=(self._px(6), 0))
                else:
                    button.pack_forget()
            except tk.TclError:
                continue
        return last

    def _measure_font(self, spec):
        """Кэш tkfont.Font: измерение ширины не должно создавать шрифт каждый раз."""
        cache = getattr(self, "_font_cache", None)
        if cache is None:
            cache = self._font_cache = {}
        key = str(spec)
        font = cache.get(key)
        if font is None:
            import tkinter.font as tkfont
            font = tkfont.Font(font=spec)
            cache[key] = font
        return font

    def _wrapped_lines(self, text, width, font):
        """Сколько строк займёт текст при переносе по словам.

        Tk ``Text.count -displaylines`` ненадёжен, пока виджет не отрисован
        (возвращает 1 на уже перенесённом тексте), поэтому считаем сами по
        фактической ширине и метрикам шрифта.
        """
        available = max(20, width - 2 * self._px(12) - 2)
        lines = 0
        for paragraph in str(text).split("\n"):
            if not paragraph:
                lines += 1
                continue
            current = ""
            for word in paragraph.split(" "):
                candidate = word if not current else current + " " + word
                if font.measure(candidate) <= available:
                    current = candidate
                    continue
                if current:
                    lines += 1
                    current = ""
                while font.measure(word) > available:
                    low, high = 1, len(word)
                    while low < high:                 # самый длинный префикс
                        middle = (low + high + 1) // 2
                        if font.measure(word[:middle]) <= available:
                            low = middle
                        else:
                            high = middle - 1
                    word = word[low:]
                    lines += 1
                current = word
            lines += 1
        return max(1, lines)

    def _fit_bubble(self, widget):
        """Подбирает высоту Text по числу строк после переноса.

        Пока лента ещё не разложена (ширина 1 px), считать строки нельзя:
        пробуем позже, когда Text получит нормальную ширину.
        """
        try:
            if not widget.winfo_exists():
                return
            width = widget.winfo_width()
            if width <= 20:
                self.after(60, lambda w=widget: self._fit_bubble(w))
                return
            # Высота зависит от ширины и текста: если ни то, ни другое не
            # менялось (повторный проход после раскладки), не считаем заново.
            fitted = getattr(widget, "_fitted_width", None)
            if fitted is not None and abs(fitted - width) <= max(2, self._px(6)):
                return
            font = self._measure_font(widget.cget("font"))
            text = widget.get("1.0", "end-1c")
            widget.configure(height=self._wrapped_lines(text, width, font))
            widget._fitted_width = width
            self._schedule_feed_geometry()
        except (tk.TclError, TypeError, ValueError):
            pass

    def _resize_bubbles(self):
        for bubble in list(self._bubble_objects):
            widget = bubble.text_widget
            try:
                if widget is None or not widget.winfo_exists():
                    continue
                if not getattr(bubble, "full_width", False) and bubble.kind != "system":
                    chars = self._bubble_chars(bubble.role)
                    if int(widget.cget("width")) != chars:
                        widget.configure(width=chars)
                # Высота уже посчитана для этой ширины — не плодим idle-задачи
                # (50 пузырей не должны давать 50 лишних пересчётов).
                fitted = getattr(widget, "_fitted_width", None)
                if (fitted is not None
                        and abs(fitted - widget.winfo_width())
                        <= max(2, self._px(6))):
                    continue
                self.after_idle(lambda w=widget: self._fit_bubble(w))
            except tk.TclError:
                pass

    def _sync_feed_viewport(self):
        """Растянуть полотно ленты на видимую высоту: сетка видна и в пустом чате.

        Окно-элемент Canvas получает высоту ``max(контент, видимая часть)``.
        Когда сообщений больше экрана, высота равна контенту и прокрутка
        работает как обычно; когда меньше — фон-сетка заполняет пустоту.
        """
        try:
            canvas_h = int(self.feed_canvas.winfo_height())
            if canvas_h <= 1:
                canvas_h = int(self.feed_canvas.cget("height") or 1)
            required = max(1, int(self.feed_inner.winfo_reqheight()))
            target = max(required, canvas_h)
            current = int(self.feed_canvas.itemcget(self._feed_window, "height") or 0)
            if target != current:
                self.feed_canvas.itemconfigure(self._feed_window, height=target)
        except (tk.TclError, TypeError, ValueError, AttributeError):
            pass

    def _on_feed_inner_configure(self, _event=None):
        try:
            self.feed_canvas.configure(scrollregion=self.feed_canvas.bbox("all"))
        except tk.TclError:
            return
        self._sync_feed_viewport()
        self._sync_feed_scrollbar()
        self._schedule_feed_grid()
        self.after_idle(self._scroll_to_bottom)

    def _on_feed_canvas_configure(self, event):
        try:
            self.feed_canvas.itemconfigure(self._feed_window,
                                           width=max(1, event.width))
        except tk.TclError:
            return
        self._sync_feed_viewport()
        if self._resize_job is not None:
            try:
                self.after_cancel(self._resize_job)
            except Exception:
                pass
        self._resize_job = self.after(120, self._apply_bubble_width)
        self.after_idle(self._sync_feed_scrollbar)
        self._schedule_feed_grid()

    def _apply_bubble_width(self):
        self._resize_job = None
        self._resize_bubbles()
        self._schedule_feed_geometry()

    def _schedule_feed_geometry(self):
        """Отложить общий пересчёт ленты: 50 пузырей не должны делать O(n²)."""
        if self._closed or self._geometry_job is not None:
            return
        try:
            self._geometry_job = self.after(16, self._refresh_feed_geometry)
        except tk.TclError:
            self._geometry_job = None

    def _refresh_feed_geometry(self):
        """Пересчитать высоту полотна и видимость скроллбара ленты.

        Таймер срабатывает раньше idle-раскладки, поэтому саму синхронизацию
        откладываем на idle: там ``winfo_reqheight`` уже учитывает новые пузыри.
        """
        self._geometry_job = None
        if self._closed:
            return
        try:
            self.after_idle(self._apply_feed_geometry)
        except tk.TclError:
            pass

    def _apply_feed_geometry(self):
        if self._closed:
            return
        try:
            # Один раз на пачку сообщений: заставляем Tk пересчитать
            # запрошенную высоту, иначе winfo_reqheight ещё старый.
            self.feed_inner.update_idletasks()
        except tk.TclError:
            return
        self._sync_feed_viewport()
        self._sync_feed_scrollbar()
        self._schedule_feed_grid()

    def _sync_feed_scrollbar(self):
        """Скроллбар виден только тогда, когда лента не влезает целиком."""
        if self._closed:
            return
        try:
            bbox = self.feed_canvas.bbox("all")
            content = max(0, int(bbox[3]) - int(bbox[1])) if bbox else 0
            visible = int(self.feed_canvas.winfo_height())
            if visible <= 1:
                # Окно ещё не разложено (или тест без mapping): берём высоту
                # из конфигурации Canvas, иначе скроллбар «мигал» бы всегда.
                visible = int(self.feed_canvas.cget("height") or 1)
        except (tk.TclError, TypeError, ValueError):
            return
        self._set_feed_scrollbar_visible(content > visible + 1)

    def _set_feed_scrollbar_visible(self, visible):
        visible = bool(visible)
        if visible == self._feed_scroll_visible:
            return
        self._feed_scroll_visible = visible
        try:
            if visible:
                self.feed_scroll.grid()
            else:
                self.feed_scroll.grid_remove()
        except tk.TclError:
            pass

    def _at_feed_bottom(self):
        """Стоит ли лента внизу; 0.95 — запас на округление и одну строку."""
        try:
            view = self.feed_canvas.yview()
            return float(view[1]) > 0.95
        except (tk.TclError, TypeError, ValueError, IndexError):
            return True

    def _mark_user_scroll(self, _event=None):
        """Запомнить, что ленту двигает человек, а не новый текст."""
        self._cancel_scroll_restore()
        self._feed_user_scrolled = True
        self._schedule_scroll_save()
        return None

    def _after_feed_nav(self):
        """Обновить флаг «пользователь ушёл из низа» после прокрутки."""
        self._cancel_scroll_restore()
        try:
            self._feed_user_scrolled = (
                float(self.feed_canvas.yview()[1]) < FEED_BOTTOM_EPS)
        except (tk.TclError, TypeError, ValueError, IndexError):
            self._feed_user_scrolled = True
        self._schedule_scroll_save()

    def _clear_follow_if_at_bottom(self):
        """Лента в самом низу — снова можно следовать за новыми сообщениями."""
        try:
            if float(self.feed_canvas.yview()[1]) >= FEED_BOTTOM_EPS:
                self._feed_user_scrolled = False
        except (tk.TclError, TypeError, ValueError, IndexError):
            pass

    def _apply_feed_scroll(self, amount, what, fallback_fraction=0.03):
        """Прокрутить ленту на ``amount`` единиц/страниц.

        Если Canvas ещё не разложен (высота 1 px — скрытое окно или тест),
        ``yview_scroll`` не сдвигает вид: в этом случае двигаем долей
        полотна, чтобы прокрутка работала и без реального окна.
        """
        canvas = self.feed_canvas
        try:
            before = canvas.yview()
            canvas.yview_scroll(amount, what)
            first = float(canvas.yview()[0])
            # Пока окно не разложено (высота 1 px — скрытое окно/тест),
            # yview_scroll двигает содержимое на доли процента. Двигаем
            # заметной долей полотна, чтобы прокрутка работала и без экрана.
            if (canvas.winfo_height() <= 1
                    and abs(first - float(before[0])) < fallback_fraction / 2):
                target = float(before[0]) + amount * fallback_fraction
                canvas.yview_moveto(max(0.0, min(1.0, target)))
        except (tk.TclError, TypeError, ValueError, IndexError):
            pass

    def _scroll_to_bottom(self, force=False):
        """Прокрутить ленту вниз, не выдёргивая пользователя из чтения.

        ``force=True`` — при открытии/переключении чата. Иначе автоскролл
        срабатывает только если пользователь и так внизу (``yview()[1] >
        0.95``). Если же он крутил колесо/клавиши или тащил скроллбар,
        новые сообщения его не дёргают до возвращения в самый низ.

        Метод вызывается и через ``after`` — после закрытия окна или
        пересборки ленты Canvas может быть уже уничтожен, поэтому любые
        ошибки Tk здесь глушим: прокрутка не должна ронять окно.
        """
        try:
            if self._closed:
                return
            canvas = self.feed_canvas
            try:
                if not canvas.winfo_exists():
                    return
            except Exception:           # noqa: BLE001 — виджет уже уничтожен
                return
            try:
                view = canvas.yview()
                last = float(view[1])
            except (tk.TclError, TypeError, ValueError, IndexError):
                last = 1.0
            if force:
                self._feed_user_scrolled = False
            elif self._feed_user_scrolled:
                if last < FEED_BOTTOM_EPS:
                    return
                self._feed_user_scrolled = False
            elif last <= 0.95:
                return
            try:
                canvas.update_idletasks()
                canvas.yview_moveto(1.0)
            except tk.TclError:
                pass
            self._schedule_scroll_save()
        except Exception:               # noqa: BLE001 — фоновая прокрутка не критична
            return

    # --------------------------------------- позиция скролла в хранилище
    def _read_feed_scroll(self):
        """Текущая позиция ленты: 1.0 — внизу, иначе верхняя доля 0..1."""
        try:
            view = self.feed_canvas.yview()
            top = float(view[0])
            bottom = float(view[1])
        except (tk.TclError, TypeError, ValueError, IndexError, AttributeError):
            return None
        if bottom >= FEED_BOTTOM_EPS:
            return 1.0
        return max(0.0, min(1.0, top))

    def _schedule_scroll_save(self):
        """Отложенно сохранить позицию ленты (не чаще раза в 0.6 с)."""
        if self._closed or self._scroll_job is not None:
            return
        try:
            self._scroll_job = self.after(600, self._save_active_scroll)
        except tk.TclError:
            self._scroll_job = None

    def _save_active_scroll(self):
        """Записать позицию скролла активного чата в ``ai_store``."""
        self._scroll_job = None
        chat = self._active_chat()
        value = self._read_feed_scroll()
        if chat is None or value is None:
            return False
        if abs(float(chat.get("scroll", 1.0)) - value) < 0.002:
            return False
        ai_store.set_scroll(self._store, chat["id"], value)
        self._save_store()
        return True

    def _flush_scroll(self):
        """Сразу сохранить позицию (перед переключением/закрытием чата)."""
        job, self._scroll_job = self._scroll_job, None
        if job is not None:
            try:
                self.after_cancel(job)
            except Exception:
                pass
        return self._save_active_scroll()

    def _restore_feed_scroll(self, chat=None):
        """Вернуть позицию ленты чата после перерисовки.

        Сначала ставим флаг «читаю выше», чтобы автоскролл от новой
        раскладки не прыгнул вниз, затем несколько раз применяем сохранённую
        долю: геометрия пузырей досчитывается после idle, а высота полотна
        меняется ещё несколько сотен миллисекунд.
        """
        if self._closed:
            return
        self._cancel_scroll_restore()
        chat = chat if isinstance(chat, dict) else (self._active_chat() or {})
        try:
            value = float(chat.get("scroll", 1.0))
        except (TypeError, ValueError):
            value = 1.0
        value = max(0.0, min(1.0, value))
        self._feed_user_scrolled = value < FEED_BOTTOM_EPS
        if value >= FEED_BOTTOM_EPS:
            # Обычный случай (новый/старый чат без позиции) — сразу вниз, без
            # отложенных задач, которые могли бы дёрнуть ленту позже.
            self._scroll_to_bottom(force=True)
            return
        for delay in (0, 120, 360, 700):
            try:
                job = self.after(delay, lambda v=value: self._apply_saved_scroll(v))
            except tk.TclError:
                return
            self._restore_jobs.append(job)

    def _cancel_scroll_restore(self):
        """Пользователь сам взялся за колесо — отложенное восстановление снять."""
        for job in getattr(self, "_restore_jobs", []):
            try:
                self.after_cancel(job)
            except Exception:
                pass
        self._restore_jobs = []

    def _apply_saved_scroll(self, value):
        """Применить сохранённую долю к ленте (с защитой от TclError)."""
        if self._closed:
            return
        try:
            canvas = self.feed_canvas
            if not canvas.winfo_exists():
                return
            canvas.update_idletasks()
            if value >= FEED_BOTTOM_EPS:
                self._feed_user_scrolled = False
                canvas.yview_moveto(1.0)
            else:
                self._feed_user_scrolled = True
                canvas.yview_moveto(max(0.0, min(1.0, float(value))))
        except (tk.TclError, TypeError, ValueError, AttributeError):
            return

    def _focus_feed(self, _event=None):
        """Клик по ленте отдаёт фокус Canvas — для PageUp/PageDown."""
        try:
            self.feed_canvas.focus_set()
        except tk.TclError:
            pass
        return None

    def _on_feed_key(self, event):
        """PageUp/PageDown/Home/End листают ленту, когда фокус в ней."""
        keysym = str(getattr(event, "keysym", "") or "")
        try:
            if keysym in FEED_PAGE_UP:
                self._apply_feed_scroll(-1, "pages", 0.35)
            elif keysym in FEED_PAGE_DOWN:
                self._apply_feed_scroll(1, "pages", 0.35)
            elif keysym == "Home":
                self.feed_canvas.yview_moveto(0.0)
            elif keysym == "End":
                self.feed_canvas.yview_moveto(1.0)
            else:
                return None
        except tk.TclError:
            return None
        self._after_feed_nav()
        return "break"

    def _on_feed_key_global(self, event):
        """Клавиши ленты с привязки на окне: только когда фокус не в поле ввода.

        Нужны, чтобы PageUp/PageDown работали и когда фокус остался на окне
        (например, после клика по пустому месту), и когда он на пузыре.
        Смотрим и на цель события, и на фокус: синтетическое событие может
        прийти на Canvas, пока фокус в другом окне тестового процесса.
        """
        try:
            own_toplevel = self.winfo_toplevel()
            widget = getattr(event, "widget", None)
            if widget is not None:
                if widget.winfo_toplevel() is not own_toplevel:
                    return None          # диалог пополнения/подтверждения
                window = str(widget)
                for target in (getattr(self, "input", None),
                               getattr(self, "input_frame", None)):
                    if target is not None and self._is_inside(window, target):
                        return None      # в поле ввода своя прокрутка текста
                own = str(self)
                if (window == str(own_toplevel) or window == own
                        or window.startswith(own + ".")):
                    return self._on_feed_key(event)
            focus = self.focus_get()
        except (tk.TclError, KeyError, AttributeError):
            return self._on_feed_key(event)
        if focus is None:
            return self._on_feed_key(event)
        try:
            if focus.winfo_toplevel() is not own_toplevel:
                return None
            window = str(focus)
        except tk.TclError:
            return self._on_feed_key(event)
        for target in (getattr(self, "input", None),
                       getattr(self, "input_frame", None)):
            if target is not None and self._is_inside(window, target):
                return None
        return self._on_feed_key(event)

    @staticmethod
    def _is_inside(window, ancestor):
        """Является ли Tk-путь ``window`` потомком ``ancestor`` (или им самим)."""
        root = str(ancestor)
        return window == root or window.startswith(root + ".")

    @staticmethod
    def _wheel_steps(event):
        """Событие колеса → число строк (X11 num или Windows delta).

        На 150 % DPI Windows иногда присылает delta 180/240 вместо 120;
        деление на 120 давало «двойной шаг». Считаем один щелчок одной
        строкой при любом масштабе — прокрутка остаётся одинаковой.
        """
        num = getattr(event, "num", None)
        if num == 4:
            return -1
        if num == 5:
            return 1
        try:
            delta = int(getattr(event, "delta", 0) or 0)
        except (TypeError, ValueError):
            delta = 0
        if not delta:
            return 0
        return -1 if delta > 0 else 1

    def _copy_selection(self, widget):
        try:
            text = widget.get("sel.first", "sel.last")
        except tk.TclError:
            return "break"
        if text:
            try:
                self.clipboard_clear()
                self.clipboard_append(text)
            except tk.TclError:
                pass
        return "break"

    def _select_all(self, widget):
        try:
            widget.tag_add("sel", "1.0", "end-1c")
            widget.mark_set("insert", "end-1c")
        except tk.TclError:
            pass
        return "break"

    # ------------------------------------------------------------- ввод
    def _input_value(self):
        try:
            return self.input.get("1.0", "end-1c")
        except tk.TclError:
            return ""

    def _clear_input(self):
        try:
            self.input.delete("1.0", "end")
        except tk.TclError:
            pass
        # Поле опустело — оценка стоимости должна исчезнуть (с задержкой).
        self._schedule_cost_estimate()

    def _on_return(self, _event=None):
        # Пока идёт ход (агент или серверный чат), Enter ничего не отправляет:
        # повторная отправка — главный источник «двойных Привет!».
        if self._closed or self._agent_busy or self.busy or self.blocked:
            return "break"
        self.send()
        return "break"

    def send(self):
        """Отправляет вопрос в фоне; кнопка блокируется до ответа."""
        if self._mode == MODE_AGENT:
            return self._agent_send()
        if self._closed or self.busy or self.blocked:
            return
        text = self._input_value().strip()
        attachments = list(self._pending_attachments)
        if not text and not attachments:
            self._flash_notice("Введите сообщение или прикрепите файл.")
            return
        if len(text) > 8000:
            self._flash_notice("Сообщение длиннее 8000 символов — сократите его.")
            return
        composed = compose_chat_text(text, attachments)
        if not composed:
            self._flash_notice("Сообщение пустое.")
            return
        chat = self._active_chat()
        if chat is None:
            return

        self._inflight_chat_id = chat["id"]
        self._add_bubble("user", text, attachments=attachments)
        self._append_store_message("user", text, attachments, chat_id=chat["id"])
        # В контекст сервера уходит текст с содержимым файлов; в истории
        # остаются только исходный текст и метаданные вложений.
        self._history = trim_history([
            {"role": m.get("role"), "content": m.get("text") or ""}
            for m in chat.get("messages") or []
            if str(m.get("text") or "").strip()
        ])[-HISTORY_LIMIT:]
        if not self._history or self._history[-1].get("role") != "user":
            self._history.append({"role": "user", "content": composed})
        else:
            self._history[-1]["content"] = composed
        self._history = trim_history(self._history)[-HISTORY_LIMIT:]

        self._clear_input()
        self._clear_attachments()
        self._hide_fallback_banner()
        self._awaiting_user = True
        self._begin_turn()
        self._set_busy(True)
        client, messages = self.client, list(self._history)
        self._last_chat_messages = list(messages)
        # on_fallback вызывается из рабочего потока клиента: он лишь кладёт
        # событие в очередь, а ленту/баннер трогает главный поток (_poll).
        self._submit(
            lambda: client.chat(messages,
                                on_fallback=self._on_chat_fallback), "chat")

    def _set_busy(self, busy):
        self.busy = bool(busy)
        if busy and self._mode == MODE_CHAT:
            self._start_typing()
        else:
            self._stop_typing()
        self._update_send_state()

    def _start_typing(self):
        self.typing.grid()
        self._typing_dots = 0
        self._typing_tick()

    def _typing_tick(self):
        if not self.busy or self._closed:
            return
        self.typing.configure(text="Печатает" + "." * (self._typing_dots % 3 + 1))
        self._typing_dots += 1
        try:
            self._typing_job = self.after(400, self._typing_tick)
        except tk.TclError:
            self._typing_job = None

    def _stop_typing(self):
        if self._typing_job is not None:
            try:
                self.after_cancel(self._typing_job)
            except Exception:
                pass
            self._typing_job = None
        try:
            self.typing.grid_remove()
        except tk.TclError:
            pass

    def _flash_notice(self, text, color=None):
        try:
            self.notice.configure(text=text, fg=color or self.p["warning"])
        except tk.TclError:
            return
        if self._notice_job is not None:
            try:
                self.after_cancel(self._notice_job)
            except Exception:
                pass
        self._notice_job = self.after(6000, self._clear_notice)

    def _clear_notice(self):
        self._notice_job = None
        try:
            self.notice.configure(text="")
        except tk.TclError:
            pass

    # --------------------------------------------------------- фон/очередь
    def _submit(self, fn, tag):
        """Выполнить сетевой вызов в фоне и положить результат в очередь.

        В поток передаём только функцию и очередь — без ссылки на панель:
        иначе закрытое окно осталось бы жить в потоке и Tk-объекты могли
        освободиться не в главном потоке (Tcl этого не прощает).
        """
        self._pending += 1
        results = self._q
        # Засекаем старт: по разнице с приходом ответа считаем задержку probe.
        self._submit_times[tag] = time.monotonic()

        def worker():
            try:
                result = fn()
            except AiError as exc:
                results.put((tag + "_error", exc))
            except Exception as exc:              # поток не должен «умирать молча»
                results.put((tag + "_error",
                             AiError("server", MESSAGES["server"],
                                     data={"detail": str(exc)})))
            else:
                results.put((tag + "_ok", result))

        threading.Thread(target=worker, daemon=True, name=f"ai-{tag}").start()
        self._ensure_poll()

    def _ensure_poll(self):
        if self._job is None and not self._closed:
            try:
                self._job = self.after(30, self._poll)
            except tk.TclError:
                self._job = None

    def _poll(self):
        self._job = None
        if self._closed:
            return
        while True:
            try:
                kind, payload = self._q.get_nowait()
            except queue.Empty:
                break
            # Служебные сообщения (например, «повторяю без потока») не
            # завершают фоновую задачу и не должны уменьшать счётчик.
            if kind.endswith("_error"):
                tag = kind[:-6]
                self._pending = max(0, self._pending - 1)
            elif kind.endswith("_ok"):
                tag = kind[:-3]
                self._pending = max(0, self._pending - 1)
            else:
                tag = kind
            if kind == "chat_fallback":
                self._on_chat_fallback_ui(payload)
                continue
            if kind == "diag_ok":
                self._submit_times.pop("diag", None)
                self._apply_diagnostics(payload)
                continue
            if kind == "diag_error":
                self._submit_times.pop("diag", None)
                self._apply_diagnostics({"verdict": "server_down",
                                         "verdict_text": "Сервер недоступен",
                                         "steps": []})
                continue
            started = self._submit_times.pop(tag, None)
            if tag == "state" and started is not None:
                # «Задержка probe» — время ответа /ai/state в миллисекундах.
                self._state_latency_ms = max(
                    1, int(round((time.monotonic() - started) * 1000)))
            if kind == "state_ok":
                self._apply_state(payload)
            elif kind == "state_error":
                self._on_state_error(payload)
            elif kind == "chat_ok":
                self._on_chat_ok(payload)
            elif kind == "chat_error":
                self._on_chat_error(payload)
        if self._pending > 0:
            try:
                self._job = self.after(50, self._poll)
            except tk.TclError:
                self._job = None

    def _on_chat_ok(self, data):
        self._set_busy(False)
        self._awaiting_user = False
        self._set_online(True)
        self._hide_fallback_banner()
        reply = str(data.get("reply") or "").strip()
        if not reply:
            self._add_bubble("assistant", MESSAGES["server"], kind="error")
            return
        chat_id = self._inflight_chat_id
        self._history.append({"role": "assistant", "content": reply})
        self._history = trim_history(self._history)
        self._append_store_message("assistant", reply, chat_id=chat_id)
        self._inflight_chat_id = None
        balance = data.get("balance")
        if balance is not None:
            try:
                self.balance = int(balance)
            except (TypeError, ValueError):
                pass
            self._update_balance_label()
        self._add_bubble("assistant", reply)
        if data.get("usage"):
            self._track_usage(data.get("usage"))
        self._finish_turn_metrics(data.get("usage"),
                                  balance_after=data.get("balance"))
        if self.balance is not None and self.balance < self.min_charge:
            self._block("Закончились токены",
                        "На балансе меньше минимального запроса. Пополните "
                        "баланс, чтобы продолжить.", show_topup=True)

    def _on_chat_error(self, exc):
        self._set_busy(False)
        fallback_failed = bool((getattr(exc, "data", None) or {}).get(
            "stream_fallback_failed"))
        # При повторной неудаче вопрос оставляем в истории: кнопка «Повторить»
        # на баннере отправит его ещё раз без дублей.
        if (not fallback_failed and self._awaiting_user and self._history
                and self._history[-1].get("role") == "user"):
            # Вопрос не сохраняем: после ошибки его можно отправить заново.
            self._history.pop()
            chat_id = self._inflight_chat_id
            chat = ai_store.get_chat(self._store, chat_id) if chat_id else None
            if chat is not None and chat.get("messages"):
                last = chat["messages"][-1]
                if last.get("role") == "user":
                    chat["messages"].pop()
                    ai_store.touch(self._store, chat["id"])
                    self._save_store()
                    self._render_chat_list()
        self._awaiting_user = False
        self._inflight_chat_id = None
        self._add_bubble("assistant", exc.message, kind="error")
        if exc.code == "no_balance":
            # Кэш баланса мог устареть, но 402 — достаточная причина блокировки.
            # Новый баланс подтянется, когда администратор подтвердит заявку.
            self._block("Закончились токены", exc.message, show_topup=True)
        elif exc.code in ("ai_disabled", "not_updated", "unauthorized"):
            titles = {"ai_disabled": "AI-ассистент отключён",
                      "not_updated": "Сервер не обновлён",
                      "unauthorized": "Нужен вход в аккаунт"}
            # Пополнение помогает только при нехватке токенов.
            self._block(titles[exc.code], exc.message, show_topup=False)
        if fallback_failed:
            # Обрыв повторился и без потока — предлагаем VPN и ручной повтор.
            self._show_fallback_banner(FALLBACK_BANNER)

    def _track_usage(self, usage):
        if self.session is None or not hasattr(self.session, "track"):
            return
        try:
            self.session.track(
                "ai_chat", tokens_in=usage.get("in"), tokens_out=usage.get("out"),
                charged=usage.get("charged"), balance=self.balance)
        except Exception:
            pass

    # ------------------------------------------------------------ топ-ап
    def open_topup(self):
        """Диалог пополнения: реквизиты, сумма, заявка и её статус."""
        if self._closed:
            return None
        if self._topup_dialog is not None:
            try:
                if self._topup_dialog.winfo_exists():
                    self._topup_dialog.lift()
                    self._topup_dialog.focus_force()
                    return self._topup_dialog
            except tk.TclError:
                pass
            self._topup_dialog = None
        self._topup_dialog = _TopupDialog(self)
        return self._topup_dialog

    def _back(self):
        if self.on_back is not None:
            self.on_back()

    # ------------------------------------------------------------ закрытие
    def _on_destroy(self, event):
        if event.widget is not self:
            return
        self._closed = True
        # Точечные привязки колеса живут на конкретных виджетах; при их
        # уничтожении Tk сам снимает команды, но чистим и наш список, чтобы
        # не держать ссылки на мёртвые виджеты.
        for widget, sequence, funcid in getattr(self, "_wheel_bindings", []):
            try:
                widget.unbind(sequence, funcid)
            except (tk.TclError, AttributeError):
                pass
        self._wheel_bindings = []
        self._wheel_bound = set()
        self._cancel_scroll_restore()
        self._close_chat_menu()
        # Позицию чтения активного чата сохраняем, пока лента ещё жива.
        try:
            self._save_active_scroll()
        except Exception:               # noqa: BLE001 - закрытие не должно падать
            pass
        for widget, sequence, funcid in getattr(self, "_hotkey_ids", []):
            try:
                widget.unbind(sequence, funcid)
            except (tk.TclError, AttributeError):
                pass
        self._hotkey_ids = []
        # Поиск/меню/справка держат временные привязки — снимаем их тоже.
        try:
            self._close_search()
            self._close_export_menu()
            self._close_hotkeys()
        except Exception:               # noqa: BLE001 - закрытие не должно падать
            pass
        for attr in ("_job", "_typing_job", "_resize_job", "_notice_job",
                     "_agent_job", "_agent_ui_job", "_agent_tick_job",
                     "_grid_job", "_geometry_job", "_inspector_job",
                     "_pulse_job", "_scroll_job", "_cost_job",
                     "_activity_job"):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    self.after_cancel(job)
                except Exception:
                    pass
                setattr(self, attr, None)
        self._topup_dialog = None
        # Диалог подтверждения мог быть открыт — закрываем без ответа.
        dialog, self._approval_dialog = self._approval_dialog, None
        if dialog is not None:
            try:
                dialog.abort()
            except Exception:
                pass
        # Движок живёт в своих потоках: stop/close не должны вешать Tk.
        engine, self._engine = self._engine, None
        self._engine_ready = False
        if engine is not None:
            threading.Thread(target=self._shutdown_engine, args=(engine,),
                             daemon=True, name="ai-agent-close").start()


class _HotkeysDialog(tk.Toplevel):
    """HUD-оверлей «ГОРЯЧИЕ КЛАВИШИ»: сочетание → действие.

    Маленькое немодальное окно поверх чата: список берётся из ``HOTKEYS``,
    поэтому статус-строка, справка и обработчики не расходятся. Esc и
    крестик закрывают; фокус на кнопке «ЗАКРЫТЬ», чтобы Enter тоже работал.
    """

    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self.p = panel.p
        self._scale = panel._scale
        self._closed = False
        self.rows = []
        self.withdraw()
        try:
            self.title("Горячие клавиши — AI-ассистент")
        except tk.TclError:
            pass
        self.configure(bg=self.p["bg"])
        try:
            self.transient(panel.winfo_toplevel())
        except tk.TclError:
            pass
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda _e: self.close())
        self._build()
        self.update_idletasks()
        try:
            width = max(self._px(420), int(self.winfo_reqwidth()))
            height = max(self._px(300), int(self.winfo_reqheight()))
            x = max(0, panel.winfo_rootx()
                    + (panel.winfo_width() - width) // 2)
            y = max(0, panel.winfo_rooty()
                    + (panel.winfo_height() - height) // 3)
            self.geometry(f"{width}x{height}+{x}+{y}")
        except tk.TclError:
            pass
        # Тёмный титул: светлая полоса над HUD-панелью выглядела бы чужой.
        try:
            schedule_dark_titlebar(
                self, dark=True, caption_color=self.p["panel"],
                text_color=self.p["text"], border_color=self.p["border"])
        except Exception:
            pass
        self.deiconify()
        try:
            self.lift()
            self.btn_close.focus_set()
        except tk.TclError:
            pass

    def _px(self, value):
        return max(1, int(round(value * self._scale)))

    def _build(self):
        p = self.p
        outer = tk.Frame(self, bg=p["bg"])
        outer.pack(fill=tk.BOTH, expand=True, padx=self._px(12),
                   pady=self._px(12))
        card = ai_hud.HudPanel(
            outer, self._scale, bg=p["panel"], border=p["borderHi"],
            brackets=True)
        card.pack(fill=tk.BOTH, expand=True)
        inner = tk.Frame(card.content, bg=p["panel"])
        inner.pack(fill=tk.BOTH, expand=True,
                   padx=self._px(16), pady=self._px(12))

        head = tk.Frame(inner, bg=p["panel"])
        head.pack(fill=tk.X)
        tk.Label(head, text=HOTKEYS_TITLE, bg=p["panel"], fg=p["text"],
                 font=ai_hud.font_head(12)).pack(side=tk.LEFT)
        ai_hud.Chip(head, self._scale, "DSH · AI", fg=p["cyan"],
                    bg=p["panel2"], border=p["border"],
                    font=ai_hud.font_mono(7, True)).pack(side=tk.RIGHT)
        self.heading = head.winfo_children()[0]
        tk.Label(inner, text="Сочетания работают в окне AI-ассистента.",
                 bg=p["panel"], fg=p["dim"],
                 font=ai_hud.font_mono(8), anchor="w").pack(
            fill=tk.X, pady=(self._px(2), self._px(8)))

        for key, action in HOTKEYS:
            row = tk.Frame(inner, bg=p["panel"])
            row.pack(fill=tk.X, pady=self._px(2))
            chip = ai_hud.Chip(
                row, self._scale, key, fg=p["cyan"], bg=p["panel2"],
                border=p["border"], font=ai_hud.font_mono(8, True),
                padx=8, pady=2)
            chip.pack(side=tk.LEFT)
            label = tk.Label(row, text=action, bg=p["panel"], fg=p["text"],
                             font=ai_hud.font_mono(8), anchor="w")
            label.pack(side=tk.LEFT, padx=(self._px(12), 0))
            self.rows.append({"key": key, "action": action,
                              "chip": chip, "label": label})

        tk.Frame(inner, bg=p["border"], height=1).pack(
            fill=tk.X, pady=self._px(8))
        foot = tk.Frame(inner, bg=p["panel"])
        foot.pack(fill=tk.X)
        tk.Label(foot, text=HOTKEYS_HINT, bg=p["panel"], fg=p["dim"],
                 font=ai_hud.font_mono(7), anchor="w").pack(side=tk.LEFT)
        self.btn_close = ai_hud.HudButton(
            foot, self._scale, "ЗАКРЫТЬ", self.close, variant="ghost",
            height=self._px(24), padx=10,
            font=ai_hud.font_mono(8, True), fg=p["cyan"], bg=p["panel"])
        self.btn_close.pack(side=tk.RIGHT)

    def close(self, _event=None):
        """Закрыть справку и отпустить ссылку в панели."""
        if self._closed:
            return None
        self._closed = True
        try:
            if getattr(self.panel, "_hotkeys_dialog", None) is self:
                self.panel._hotkeys_dialog = None
        except tk.TclError:
            pass
        try:
            self.destroy()
        except tk.TclError:
            pass
        return None


class _TopupDialog(tk.Toplevel):
    """Пополнение баланса в HUD-стиле.

    Панель с уголками, крупная сумма, быстрые кнопки, живой расчёт токенов,
    реквизиты в моно-блоке с копированием и список последних заявок с
    цветными статусами. Ошибки показываются строкой внутри диалога — никаких
    модальных окон. Окно целиком тёмное, включая заголовок и поля ввода.
    """

    QUICK_AMOUNTS = (500, 1000, 3000)

    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self.p = panel.p
        self._closed = False
        self._busy = False
        self._q = queue.Queue()
        self._job = None
        self._toast_job = None
        self._requests = []
        self.request_rows = []
        self._scale = panel._scale
        self._tariff = 150

        self.title("Пополнение баланса — AI-ассистент")
        self.configure(bg=self.p["bg"])
        try:
            self.transient(panel.winfo_toplevel())
        except tk.TclError:
            pass
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda _e: self.close())
        self._build()
        self._apply_state(panel.ai_state)

        self.update_idletasks()
        width = max(self._px(560), self.winfo_reqwidth())
        height = max(self._px(600), self.winfo_reqheight())
        try:
            screen_w = self.winfo_screenwidth()
            screen_h = self.winfo_screenheight()
            width = min(width, int(screen_w * 0.94))
            height = min(height, int(screen_h * 0.9))
            x = max(0, panel.winfo_rootx() + (panel.winfo_width() - width) // 2)
            y = max(0, panel.winfo_rooty() + (panel.winfo_height() - height) // 2)
        except tk.TclError:
            x = y = 0
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.minsize(min(width, self._px(500)), min(height, self._px(520)))
        try:
            schedule_dark_titlebar(self, dark=True, caption_color=self.p["bg"],
                                   text_color=self.p["text"],
                                   border_color=self.p["border"])
        except Exception:
            pass
        try:
            self.grab_set()
        except tk.TclError:
            pass
        self.bind("<Destroy>", self._on_destroy, add="+")

    # ------------------------------------------------------------- размеры
    def _px(self, value):
        return max(1, int(round(value * self._scale)))

    def _font(self, size, bold=False):
        return ((self.panel._family, size, "bold") if bold
                else (self.panel._family, size))

    def _label(self, parent, text, size=9, color=None, bold=False, **kwargs):
        return tk.Label(parent, text=text, bg=kwargs.pop("bg", self.p["panel"]),
                        fg=color or self.p["muted"], font=self._font(size, bold),
                        anchor=kwargs.pop("anchor", "w"),
                        justify=kwargs.pop("justify", "left"), bd=0, **kwargs)

    # ---------------------------------------------------------------- вид
    def _build(self):
        p = self.p
        self.panel_frame = ai_hud.HudPanel(
            self, self._scale, bg=p["panel"], border=p["border"],
            brackets=True)
        self.panel_frame.pack(fill=tk.BOTH, expand=True,
                              padx=self._px(10), pady=self._px(10))
        body = tk.Frame(self.panel_frame.content, bg=p["panel"])
        body.pack(fill=tk.BOTH, expand=True,
                  padx=self._px(16), pady=self._px(12))
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(6, weight=1)

        # ---- заголовок и баланс
        head = tk.Frame(body, bg=p["panel"])
        head.grid(row=0, column=0, sticky="ew")
        head.grid_columnconfigure(0, weight=1)
        self.heading = tk.Label(
            head, text="ПОПОЛНЕНИЕ", bg=p["panel"], fg=p["text"],
            font=ai_hud.font_head(15), anchor="w")
        self.heading.grid(row=0, column=0, sticky="w")
        self.balance_top = tk.Label(
            head, text="—", bg=p["panel"], fg=p["cyan"],
            font=ai_hud.font_mono(8, True), anchor="e")
        self.balance_top.grid(row=0, column=1, sticky="e")
        self._label(body, "Переведите сумму и создайте заявку — администратор "
                          "подтвердит оплату.", size=8,
                    color=p["dim"]).grid(row=1, column=0, sticky="w",
                                         pady=(self._px(2), 0))

        # ---- крупная сумма
        amount_row = tk.Frame(body, bg=p["panel"])
        amount_row.grid(row=2, column=0, sticky="ew", pady=(self._px(10), 0))
        self.amount_entry = tk.Entry(
            amount_row, width=8, bd=0, relief="flat", justify="right",
            bg=p["panel2"], fg=p["text"], insertbackground=p["cyan"],
            selectbackground=ai_hud.tint(p["magenta"], 0.35),
            selectforeground=p["text"], highlightthickness=1,
            highlightbackground=p["border"], highlightcolor=p["magenta"],
            font=ai_hud.font_head(24))
        self.amount_entry.pack(side=tk.LEFT, ipady=self._px(4))
        self.amount_entry.insert(0, "300")
        tk.Label(amount_row, text="₽", bg=p["panel"], fg=p["lime"],
                 font=ai_hud.font_head(18)).pack(side=tk.LEFT,
                                                 padx=(self._px(7), 0))
        # Без StringVar: Tk-переменные, пережившие окно, роняют процесс на
        # Tcl_AsyncDelete в фоновом потоке.
        self.amount_entry.bind("<KeyRelease>", lambda _e: self._update_preview())
        self.amount_entry.bind("<FocusOut>", lambda _e: self._update_preview())

        quick = tk.Frame(body, bg=p["panel"])
        quick.grid(row=3, column=0, sticky="ew", pady=(self._px(7), 0))
        self._label(quick, "БЫСТРО", size=7, color=p["dim"], bold=True).pack(
            side=tk.LEFT, padx=(0, self._px(7)))
        self.btn_quick = {}
        for amount, title in ((500, "500"), (1000, "1 000"), (3000, "3 000 ₽")):
            button = ai_hud.HudButton(
                quick, self._scale, title,
                lambda a=amount: self.set_amount(a),
                variant="ghost", height=self._px(24), padx=8,
                font=ai_hud.font_mono(8, True), fg=p["cyan"], bg=p["panel"])
            button.pack(side=tk.LEFT, padx=(0, self._px(5)))
            self.btn_quick[amount] = button

        self.preview = tk.Label(
            body, text="", bg=p["panel"], fg=p["lime"],
            font=ai_hud.font_mono(9, True), anchor="w")
        self.preview.grid(row=4, column=0, sticky="w", pady=(self._px(6), 0))

        # ---- реквизиты в моно-блоке + копирование
        details_card = tk.Frame(body, bg=p["panel2"], highlightthickness=1,
                                highlightbackground=p["border"], bd=0)
        details_card.grid(row=5, column=0, sticky="ew", pady=(self._px(9), 0))
        details_card.grid_columnconfigure(0, weight=1)
        self._label(details_card, "РЕКВИЗИТЫ ДЛЯ ОПЛАТЫ", size=7,
                    color=p["dim"], bold=True, bg=p["panel2"]).grid(
                        row=0, column=0, columnspan=2, sticky="w",
                        padx=self._px(11), pady=(self._px(7), 0))
        self.details_label = tk.Label(
            details_card, text=NO_DETAILS, bg=p["panel2"], fg=p["text"],
            font=ai_hud.font_mono(9), anchor="w", justify="left",
            wraplength=self._px(360))
        self.details_label.grid(row=1, column=0, sticky="ew",
                                padx=self._px(11), pady=(self._px(3),
                                                         self._px(8)))
        self.btn_copy = ai_hud.HudButton(
            details_card, self._scale, "СКОПИРОВАТЬ", self.copy_details,
            variant="ghost", height=self._px(24), padx=7,
            font=ai_hud.font_mono(7, True), fg=p["cyan"], bg=p["panel2"])
        self.btn_copy.grid(row=1, column=1, sticky="ne",
                           padx=(0, self._px(9)), pady=(self._px(3), 0))
        self.toast_label = tk.Label(
            details_card, text="", bg=p["panel2"], fg=p["lime"],
            font=ai_hud.font_mono(7, True), anchor="e")
        self.toast_label.grid(row=2, column=1, sticky="e",
                              padx=(0, self._px(9)), pady=(0, self._px(6)))

        # ---- комментарий
        note_row = tk.Frame(body, bg=p["panel"])
        note_row.grid(row=6, column=0, sticky="new", pady=(self._px(8), 0))
        note_row.grid_columnconfigure(1, weight=1)
        self._label(note_row, "КОММЕНТАРИЙ", size=7, color=p["dim"],
                    bold=True).grid(row=0, column=0, sticky="w",
                                    padx=(0, self._px(8)))
        self.note_entry = tk.Entry(
            note_row, bd=0, relief="flat", bg=p["panel2"], fg=p["text"],
            insertbackground=p["cyan"],
            selectbackground=ai_hud.tint(p["magenta"], 0.35),
            selectforeground=p["text"], highlightthickness=1,
            highlightbackground=p["border"], highlightcolor=p["magenta"],
            font=self._font(9))
        self.note_entry.grid(row=0, column=1, sticky="ew", ipady=self._px(4))

        # ---- действия и строка ошибки (без модальных окон)
        actions = tk.Frame(body, bg=p["panel"])
        actions.grid(row=7, column=0, sticky="ew", pady=(self._px(10), 0))
        actions.grid_columnconfigure(1, weight=1)
        self.btn_paid = ai_hud.HudButton(
            actions, self._scale, "Я ОПЛАТИЛ", self._pay,
            variant="primary", accent=p["lime"], height=self._px(34),
            padx=14, font=ai_hud.font_mono(9, True), bg=p["panel"])
        self.btn_paid.grid(row=0, column=0, sticky="w")
        self.status = tk.Label(
            actions, text="", bg=p["panel"], fg=p["muted"],
            font=self._font(9), anchor="w", justify="left",
            wraplength=self._px(360))
        self.status.grid(row=0, column=1, sticky="w", padx=(self._px(10), 0))

        # ---- последние заявки
        requests_card = tk.Frame(body, bg=p["panel"], highlightthickness=1,
                                 highlightbackground=p["border"], bd=0)
        requests_card.grid(row=8, column=0, sticky="nsew",
                           pady=(self._px(10), 0))
        requests_card.grid_columnconfigure(0, weight=1)
        requests_card.grid_rowconfigure(1, weight=1)
        req_head = tk.Frame(requests_card, bg=p["panel"])
        req_head.grid(row=0, column=0, sticky="ew", padx=self._px(10),
                      pady=(self._px(7), self._px(3)))
        req_head.grid_columnconfigure(1, weight=1)
        self._label(req_head, "ПОСЛЕДНИЕ ЗАЯВКИ", size=7, color=p["dim"],
                    bold=True).grid(row=0, column=0, sticky="w")
        self._label(req_head, "ОЖИДАЕТ · ЗАЧИСЛЕНО · ОТКЛОНЕНО", size=7,
                    color=p["dim"]).grid(row=0, column=1, sticky="e")

        holder = tk.Frame(requests_card, bg=p["panel"])
        holder.grid(row=1, column=0, sticky="nsew", padx=self._px(6),
                    pady=(0, self._px(6)))
        holder.grid_columnconfigure(0, weight=1)
        holder.grid_rowconfigure(0, weight=1)
        self.req_canvas = tk.Canvas(holder, bg=p["panel"],
                                    highlightthickness=0, bd=0,
                                    height=self._px(120))
        self.req_canvas.grid(row=0, column=0, sticky="nsew")
        req_scroll = ttk.Scrollbar(holder, orient="vertical",
                                   command=self.req_canvas.yview,
                                   style="Vertical.TScrollbar")
        req_scroll.grid(row=0, column=1, sticky="ns", padx=(self._px(2), 0))
        self.req_canvas.configure(yscrollcommand=req_scroll.set)
        self.req_inner = tk.Frame(self.req_canvas, bg=p["panel"])
        self._req_window = self.req_canvas.create_window(
            (0, 0), window=self.req_inner, anchor="nw")
        self.req_inner.bind(
            "<Configure>", lambda _e: self.req_canvas.configure(
                scrollregion=self.req_canvas.bbox("all")), add="+")
        self.req_canvas.bind(
            "<Configure>", lambda e: self.req_canvas.itemconfigure(
                self._req_window, width=max(1, e.width)), add="+")
        enable_mousewheel(self.req_canvas)

        bottom = tk.Frame(body, bg=p["panel"])
        bottom.grid(row=9, column=0, sticky="ew", pady=(self._px(9), 0))
        self.btn_close = ai_hud.HudButton(
            bottom, self._scale, "ЗАКРЫТЬ", self.close, variant="ghost",
            height=self._px(26), padx=10, font=ai_hud.font_mono(8),
            fg=p["muted"], bg=p["panel"])
        self.btn_close.pack(side=tk.RIGHT)

        self._update_preview()

    # ---------------------------------------------------------- состояние
    def _apply_state(self, state):
        state = dict(state or {})
        pay = state.get("pay") or {}
        details = str(pay.get("details") or "").strip()
        contact = str(pay.get("contact") or "").strip()
        if details:
            text = details + (f"\n\n{contact}" if contact else "")
        else:
            text = NO_DETAILS
        try:
            self.details_label.configure(text=text)
        except tk.TclError:
            return
        try:
            self._tariff = float(state.get("rub_per_million") or 150)
        except (TypeError, ValueError):
            self._tariff = 150
        balance = state.get("balance")
        try:
            self.balance_top.configure(
                text=("БАЛАНС · " + format_number(balance) + " t"
                      if balance is not None else "БАЛАНС · —"))
        except (tk.TclError, AttributeError):
            pass
        self._update_preview()
        self.refresh_requests(state.get("requests") or [])

    def refresh_requests(self, requests):
        self._requests = [r for r in (requests or []) if isinstance(r, dict)]
        self._render_requests()

    def _render_requests(self):
        try:
            for child in self.req_inner.winfo_children():
                child.destroy()
        except tk.TclError:
            return
        p = self.p
        self.request_rows = []
        if not self._requests:
            self._label(self.req_inner, "Заявок пока нет", size=8,
                        color=p["dim"]).pack(anchor="w",
                                             padx=self._px(4),
                                             pady=self._px(4))
            return
        for request in self._requests[:20]:
            status = str(request.get("status") or "").lower()
            status_text, color_key = STATUS_TEXT.get(
                status, ((status or "—").upper(), "dim"))
            color = p.get(color_key, p["dim"])
            row = tk.Frame(self.req_inner, bg=p["panel2"],
                           highlightthickness=1,
                           highlightbackground=p["border"], bd=0)
            row.pack(fill=tk.X, pady=self._px(2), padx=self._px(2))
            row.grid_columnconfigure(1, weight=1)
            date = _format_ts(request.get("ts"))
            amount = format_number(request.get("amount_rub"))
            tokens = format_number(request.get("tokens"))
            self._label(row, f"{date} · {amount} ₽" if date else f"{amount} ₽",
                        size=8, color=p["text"], bg=p["panel2"]).grid(
                            row=0, column=0, sticky="w", padx=self._px(8),
                            pady=self._px(5))
            self._label(row, f"{tokens} t", size=7, color=p["dim"],
                        bg=p["panel2"]).grid(row=0, column=1, sticky="w",
                                             padx=(self._px(8), 0))
            status_label = tk.Label(
                row, text=status_text, bg=ai_hud.tint(color, 0.14),
                fg=color, font=ai_hud.font_mono(7, True), padx=self._px(6),
                pady=self._px(1), bd=0)
            status_label.grid(row=0, column=2, sticky="e",
                              padx=self._px(8), pady=self._px(3))
            self.request_rows.append({"row": row, "status": status_text,
                                      "status_label": status_label,
                                      "color": color,
                                      "tokens": tokens})

    # ------------------------------------------------------------ сумма
    def get_amount_text(self):
        return self.amount_entry.get()

    def set_amount(self, value):
        """Записать сумму (из кнопки/теста) и сразу пересчитать токены."""
        text = str(value).strip()
        digits = "".join(ch for ch in text if ch.isdigit())
        if digits:
            text = format_number(int(digits))
        self.amount_entry.delete(0, "end")
        self.amount_entry.insert(0, text)
        self._update_preview()

    def _amount(self):
        digits = "".join(ch for ch in self.amount_entry.get() if ch.isdigit())
        try:
            return int(digits)
        except (TypeError, ValueError):
            return 0

    def _update_preview(self):
        amount = self._amount()
        if amount <= 0:
            text = "Введите сумму, чтобы увидеть количество токенов"
            color = self.p["dim"]
        else:
            tokens = tokens_for_rub(amount, getattr(self, "_tariff", 150))
            text = f"получите {format_number(tokens)} t"
            color = self.p["lime"]
        try:
            self.preview.configure(text=text, fg=color)
        except tk.TclError:
            pass

    # ------------------------------------------------------------ буфер
    def copy_details(self):
        """Скопировать реквизиты в буфер и показать тост «Скопировано»."""
        try:
            text = str(self.details_label.cget("text") or "").strip()
        except tk.TclError:
            return False
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update_idletasks()
        except tk.TclError:
            pass
        self._show_toast("Скопировано")
        return True

    def _show_toast(self, text="Скопировано"):
        try:
            self.toast_label.configure(text=str(text))
        except (tk.TclError, AttributeError):
            return
        if self._toast_job is not None:
            try:
                self.after_cancel(self._toast_job)
            except Exception:
                pass
            self._toast_job = None
        try:
            self._toast_job = self.after(1600, self._hide_toast)
        except tk.TclError:
            self._toast_job = None

    def _hide_toast(self):
        self._toast_job = None
        if self._closed:
            return
        try:
            self.toast_label.configure(text="")
        except tk.TclError:
            pass

    # ------------------------------------------------------------ заявка
    def _pay(self):
        if self._closed or self._busy:
            return
        amount = self._amount()
        if amount <= 0:
            self._set_status(MESSAGES["bad_amount"], self.p["red"])
            return
        self._busy = True
        self.btn_paid.set_enabled(False)
        self._set_status("Создаём заявку…", self.p["muted"])
        note = self.note_entry.get().strip()
        client, results = self.panel.client, self._q

        def worker():
            # Ссылок на окно в потоке нет: диалог может закрыться раньше ответа.
            try:
                result = client.topup(amount, note)
            except AiError as exc:
                results.put(("error", exc))
            except Exception:
                results.put(("error", AiError("server", MESSAGES["server"])))
            else:
                results.put(("ok", result))

        threading.Thread(target=worker, daemon=True, name="ai-topup").start()
        self._poll()

    def _poll(self):
        self._job = None
        if self._closed:
            return
        try:
            kind, payload = self._q.get_nowait()
        except queue.Empty:
            try:
                self._job = self.after(60, self._poll)
            except tk.TclError:
                self._job = None
            return
        self._busy = False
        self.btn_paid.set_enabled(True)
        if kind == "ok":
            self._set_status("Заявка создана. Ждём подтверждения администратора.",
                             self.p["lime"])
            self._remember_request(payload)
            self.panel.refresh_state()
        else:
            self._set_status(payload.message, self.p["red"])

    def _remember_request(self, payload):
        """Сразу показываем заявку из ответа, не дожидаясь обновления state."""
        if not isinstance(payload, dict):
            return
        request = payload.get("request") or payload.get("topup") or payload
        if not isinstance(request, dict):
            return
        if not ({"id", "tokens", "amount_rub"} & set(request)):
            return
        self._requests.insert(0, request)
        self._render_requests()

    def _set_status(self, text, color):
        try:
            self.status.configure(text=text, fg=color)
        except tk.TclError:
            pass

    def close(self):
        if self._closed:
            return
        self._closed = True
        for job_name in ("_job", "_toast_job"):
            job = getattr(self, job_name, None)
            if job is not None:
                try:
                    self.after_cancel(job)
                except Exception:
                    pass
                setattr(self, job_name, None)
        try:
            self.grab_release()
        except tk.TclError:
            pass
        if self.panel._topup_dialog is self:
            self.panel._topup_dialog = None
        try:
            self.destroy()
        except tk.TclError:
            pass
        # Список заявок пользуется enable_mousewheel и снимает bind_all при
        # уходе курсора — возвращаем колесо ленте после закрытия диалога.
        self.panel._install_wheel()

    def _on_destroy(self, event):
        if event.widget is self:
            self._closed = True
            if self.panel._topup_dialog is self:
                self.panel._topup_dialog = None
            self.panel._install_wheel()
