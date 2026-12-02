"""Окно «AI-ассистент»: чат через сервер и локальный агент DeepSeek Harness.

Панель открывается хабом в отдельном Toplevel (как КП/Договор) и живёт в
тёмной палитре приложения. Сеть — только в фоновом потоке: рабочий поток
кладёт результат в очередь, а главный поток Tk забирает его по ``after``.
Ни один виджет здесь не трогается из потока.

Два режима в шапке: «Чат» (прежний серверный чат) и «Агент» (локальный
движок ``photogrid.ai_engine``, DSH). Движок импортируется лениво: пока
режим «Агент» не включён, необязательные зависимости не загружаются.
События движка идут через очередь, подтверждения — через ``threading.Event``:
поток движка ждёт ответа, а диалог показывает главный поток.

Конструктор: ``AiChatPanel(parent, p, session, on_back, client=None, *,
config=None, engine_factory=None, mode=None, mode_file=None, workspace=None,
home_dir=None)``.
``client``/``engine_factory`` нужны тестам и скриншотам: подставные объекты
не ходят в сеть. ``mode`` жёстко задаёт стартовый режим (иначе он читается
из конфига/``ai_mode.json``), ``mode_file``/``workspace``/``home_dir``
переопределяют пути.
"""
import json
import os
import queue
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

from .. import branding, icons
from ..account.ai import (
    HISTORY_LIMIT, MESSAGES, AiClient, AiError, format_balance, format_number,
    tokens_for_rub, trim_history,
)
from ..theme import system_font_family
from ..ui_widgets import GradientButton, _blend_hex, enable_mousewheel
from ..window_chrome import schedule_dark_titlebar, ui_scale

GREETING = ("Здравствуйте! Я AI-ассистент Eco Buro System. Спрошу по экспертизе, "
            "помогу с текстом, письмом или расчётом. Чем займёмся?")
WARNING = ("Сообщения отправляются в DeepSeek через сервер Eco Buro System.")
HINT = "Enter — отправить · Shift+Enter — новая строка"
NO_DETAILS = "Реквизиты уточняйте у администратора"

# ------------------------------------------------------------------ режимы
MODE_CHAT = "chat"
MODE_AGENT = "agent"
MODES = (MODE_CHAT, MODE_AGENT)
CHAT_SUBTITLE = "Вопросы по экспертизе, тексты и расчёты"
AGENT_SUBTITLE = "Локальный DeepSeek Harness: файлы и инструменты"
AGENT_HINT = ("Агент работает в выбранной папке. Опасные действия он "
              "спрашивает у вас.\n" + HINT)
AGENT_WARNING = ("Инструменты DeepSeek Harness выполняются на этом компьютере. "
                 "Перед каждым опасным действием появится подтверждение.")
AGENT_GREETING = ("Режим «Агент» включён. Я работаю в папке «{folder}»: могу "
                  "читать и создавать файлы, искать по ним и выполнять команды. "
                  "Опасные действия вы подтверждаете сами.")
MODE_FILE_NAME = "ai_mode.json"
DEFAULT_AGENT_MODEL = "deepseek-flash"
AGENT_MAX_TOKENS = 8192
AGENT_HOME_FOLDER = "dsh"
DEFAULT_WORKSPACE = ("Documents", "Eco Buro System")

# Готовые тексты для ошибок движка (в ленте — только человеческие фразы).
ENGINE_MESSAGES = {
    "engine_missing": ("Не найден движок DeepSeek Harness. Установите DSH "
                       "и перезапустите программу."),
    "runtime": ("Не найден рантайм для DeepSeek Harness. Установите Node.js "
                "и перезапустите программу."),
    "timeout": ("Агент не ответил вовремя. Попробуйте ещё раз или упростите "
                "запрос."),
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
    "pending": ("ожидает подтверждения", "warning"),
    "approved": ("подтверждена", "success"),
    "rejected": ("отклонена", "danger"),
}


def _format_ts(value):
    """Время заявки для списка: «02.12.2026»."""
    try:
        return time.strftime("%d.%m.%Y", time.localtime(int(value)))
    except (TypeError, ValueError, OSError):
        return ""


class _Bubble:
    """Одно сообщение ленты: подпись роли и read-only Text с выделением.

    Text выбран вместо Label, потому что он умеет выделять текст мышью и
    копировать его по Ctrl+C — это требование к окну чата.
    """

    def __init__(self, panel, role, text, kind="normal", who=None):
        p = panel.p
        self.panel = panel
        self.role = role
        self.text_widget = None
        self.frame = tk.Frame(panel.feed_inner, bg=p["surface"])
        self.frame.pack(fill=tk.X, padx=panel._px(6), pady=panel._px(3))

        user = role == "user"
        if kind == "error":
            bg = _blend_hex(p["danger"], p["surface"], 0.13)
            border = p["danger"]
            who_color = p["danger"]
        elif user:
            bg = p["accent_soft"]
            border = _blend_hex(p["accent"], p["border"], 0.55)
            who_color = p["accent"]
        else:
            bg = p["surface_alt"]
            border = p["border"]
            who_color = icons.NEON["cyan"]

        self.bubble = tk.Frame(self.frame, bg=bg, highlightthickness=1,
                               highlightbackground=border)
        if user:
            self.bubble.pack(side=tk.RIGHT, anchor="e",
                             padx=(panel._px(60), panel._px(4)))
        else:
            self.bubble.pack(side=tk.LEFT, anchor="w",
                             padx=(panel._px(4), panel._px(60)))

        tk.Label(self.bubble, text=(who or ("Вы" if user else "AI-ассистент")),
                 bg=bg, fg=who_color,
                 font=panel._font(8, True)).pack(
                     anchor="w", padx=panel._px(9), pady=(panel._px(5), 0))

        widget = tk.Text(
            self.bubble, wrap="word", width=panel._bubble_chars(), height=1,
            bd=0, relief="flat", bg=bg, fg=(p["text"] if kind != "error" else p["text"]),
            insertbackground=p["text"], highlightthickness=0,
            font=panel._font(10), padx=panel._px(9), pady=panel._px(2),
            cursor="xterm",
        )
        widget.insert("1.0", text)
        widget.configure(state="disabled")
        widget.pack(fill=tk.X, padx=panel._px(1), pady=(0, panel._px(5)))
        widget.bind("<Control-c>", lambda _e, w=widget: panel._copy_selection(w))
        widget.bind("<Control-C>", lambda _e, w=widget: panel._copy_selection(w))
        widget.bind("<Control-a>", lambda _e, w=widget: panel._select_all(w))
        widget.bind("<MouseWheel>", panel._on_wheel)
        widget.bind("<Button-4>", panel._on_wheel)
        widget.bind("<Button-5>", panel._on_wheel)
        self.text_widget = widget
        panel._bubbles.append(widget)
        panel.after_idle(lambda w=widget: panel._fit_bubble(w))

    def append_text(self, chunk):
        """Дописать кусок потокового ответа в тот же пузырь (режим «Агент»)."""
        chunk = str(chunk or "")
        widget = self.text_widget
        if not chunk or widget is None:
            return
        try:
            if not widget.winfo_exists():
                return
            widget.configure(state="normal")
            widget.insert("end-1c", chunk)
            widget.configure(state="disabled")
        except tk.TclError:
            return
        try:
            self.panel.after_idle(lambda w=widget: self.panel._fit_bubble(w))
            self.panel.after_idle(self.panel._scroll_to_bottom)
        except tk.TclError:
            pass

    def get_text(self):
        try:
            return self.text_widget.get("1.0", "end-1c")
        except (AttributeError, tk.TclError):
            return ""


class _ModeSwitch(tk.Frame):
    """Сегменты «Чат» / «Агент» в шапке окна."""

    def __init__(self, parent, panel, command):
        p = panel.p
        super().__init__(parent, bg=p["surface_alt"], highlightthickness=1,
                         highlightbackground=p["border"])
        self.panel = panel
        self.command = command
        self._buttons = {}
        for key, title in ((MODE_CHAT, "Чат"), (MODE_AGENT, "Агент")):
            button = tk.Button(
                self, text=title, bd=0, relief="flat", cursor="hand2",
                bg=p["surface_alt"], fg=p["text_dim"],
                activebackground=p["surface_hi"], activeforeground=p["text"],
                font=panel._font(9), padx=panel._px(9), pady=panel._px(2),
                highlightthickness=0, takefocus=0,
                command=lambda k=key: self.command(k),
            )
            button.pack(side=tk.LEFT, padx=panel._px(2), pady=panel._px(2))
            self._buttons[key] = button
        self.set_mode(MODE_CHAT)

    def set_mode(self, mode):
        p = self.panel.p
        for key, button in self._buttons.items():
            active = key == mode
            try:
                button.configure(
                    bg=p["accent"] if active else p["surface_alt"],
                    fg="#ffffff" if active else p["text_dim"],
                    activebackground=(p["accent_hi"] if active else p["surface_hi"]),
                    activeforeground="#ffffff" if active else p["text"],
                    font=self.panel._font(9, active),
                )
            except tk.TclError:
                pass


class _ToolCard:
    """Карточка вызова инструмента в ленте: действие, аргументы, результат."""

    def __init__(self, panel, name, args=None, phase="start"):
        self.panel = panel
        self.name = str(name or "tool")
        self.phase = phase
        self.finished = False
        self.failed = False
        self.args_text = _short_args(args)
        self._start_title, self._done_title, icon = _tool_action(self.name)
        p = panel.p
        self.frame = tk.Frame(
            panel.feed_inner, bg=p["surface_alt"], highlightthickness=1,
            highlightbackground=p["border"])
        self.frame.pack(fill=tk.X, padx=panel._px(18), pady=panel._px(3))

        self._icon = tk.Canvas(
            self.frame, width=panel._px(30), height=panel._px(30),
            bg=p["surface_alt"], highlightthickness=0, bd=0)
        self._icon.pack(side=tk.LEFT, padx=(panel._px(8), panel._px(4)),
                        pady=panel._px(6))
        icons.draw_neon(self._icon, icon, panel._px(15), panel._px(15),
                        size=panel._px(16), color=icons.NEON["cyan"])

        body = tk.Frame(self.frame, bg=p["surface_alt"])
        body.pack(side=tk.LEFT, fill=tk.X, expand=True,
                  padx=(0, panel._px(9)), pady=panel._px(5))

        top = tk.Frame(body, bg=p["surface_alt"])
        top.pack(fill=tk.X)
        self.title_label = tk.Label(
            top, text=self._start_title, bg=p["surface_alt"], fg=p["text"],
            font=panel._font(9, True), anchor="w")
        self.title_label.pack(side=tk.LEFT)
        self.status_label = tk.Label(
            top, text="выполняется", bg=p["surface_alt"], fg=p["warning"],
            font=panel._font(8, True), anchor="e")
        self.status_label.pack(side=tk.RIGHT)

        self.name_label = tk.Label(
            body, text=self.name, bg=p["surface_alt"], fg=icons.NEON["cyan"],
            font=panel._font(8), anchor="w")
        self.name_label.pack(fill=tk.X, pady=(panel._px(1), 0))
        self.args_label = tk.Label(
            body, text=("Аргументы: " + self.args_text) if self.args_text
            else "Без аргументов",
            bg=p["surface_alt"], fg=p["text_dim"], font=panel._font(8),
            anchor="w")
        self.args_label.pack(fill=tk.X)
        self.result_label = tk.Label(
            body, text="", bg=p["surface_alt"], fg=p["success"],
            font=panel._font(8), anchor="w")
        self.result_label.pack(fill=tk.X)
        self.result_label.pack_forget()

    def finish(self, result=None, error=False):
        """Инструмент завершился: статус, цвет и краткий результат."""
        self.finished = True
        self.failed = bool(error)
        p = self.panel.p
        try:
            self.title_label.configure(
                text=self._tool_title_done() if not error else "Инструмент не выполнился")
            self.status_label.configure(
                text="ошибка" if error else "готово",
                fg=p["danger"] if error else p["success"])
            self.frame.configure(
                highlightbackground=p["danger"] if error else p["border"])
            text = _one_line(result, 110)
            if not text:
                text = "Ошибка" if error else "Готово"
            self.result_label.configure(
                text=("Ошибка: " + text) if error else ("Результат: " + text),
                fg=p["danger"] if error else p["success"])
            self.result_label.pack(fill=tk.X)
        except tk.TclError:
            pass
        self.panel._schedule_feed_scroll()

    def _tool_title_done(self):
        _start, done, _icon = _tool_action(self.name)
        return done


class _ApprovalDialog(tk.Toplevel):
    """Модальное подтверждение действия агента (тёмное, как остальные окна)."""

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
        self.outside = self._outside(request)

        self.title("Разрешить действие? — DeepSeek Harness")
        self.configure(bg=self.p["surface"])
        try:
            self.transient(panel.winfo_toplevel())
        except tk.TclError:
            pass
        self.protocol("WM_DELETE_WINDOW", lambda: self.choose("reject"))
        self.bind("<Escape>", lambda _e: self.choose("reject"))
        self._build()
        self.update_idletasks()
        width = max(self._px(520), self.winfo_reqwidth())
        height = max(self._px(340), self.winfo_reqheight())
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
        self.minsize(min(width, self._px(460)), min(height, self._px(300)))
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
        return tk.Label(parent, text=text, bg=kwargs.pop("bg", self.p["surface"]),
                        fg=color or self.p["text_dim"],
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
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)

        head = tk.Frame(self, bg=p["surface"])
        head.grid(row=0, column=0, sticky="ew", padx=self._px(20),
                  pady=(self._px(16), 0))
        self.title_label = self._label(head, "Разрешить действие?", size=17,
                                       color=p["text"], bold=True)
        self.title_label.pack(anchor="w")
        self._label(head, "DeepSeek Harness хочет выполнить:",
                    size=9).pack(anchor="w", pady=(self._px(2), 0))

        # ---- имя инструмента
        tool_card = tk.Frame(self, bg=p["surface_alt"], highlightthickness=1,
                             highlightbackground=p["border"])
        tool_card.grid(row=1, column=0, sticky="ew", padx=self._px(20),
                       pady=(self._px(10), 0))
        icon_canvas = tk.Canvas(tool_card, width=self._px(34),
                                height=self._px(34), bg=p["surface_alt"],
                                highlightthickness=0, bd=0)
        icon_canvas.pack(side=tk.LEFT, padx=(self._px(10), self._px(6)),
                         pady=self._px(8))
        icons.draw_neon(icon_canvas, "tools", self._px(17), self._px(17),
                        size=self._px(18), color=icons.NEON["cyan"])
        self.tool_label = tk.Label(
            tool_card, text=self.tool, bg=p["surface_alt"], fg=p["text"],
            font=self._font(12, True), anchor="w")
        self.tool_label.pack(side=tk.LEFT, fill=tk.X, expand=True,
                             padx=(0, self._px(10)), pady=self._px(8))

        # ---- причина
        reason_text = self.reason or "Причина не указана."
        self.reason_label = self._label(
            self, reason_text, size=9, color=p["text_dim"],
            wraplength=self._px(470))
        self.reason_label.grid(row=2, column=0, sticky="ew",
                               padx=self._px(22), pady=(self._px(8), 0))

        # ---- пояснение про доступ к файлам
        scope = tk.Frame(self, bg=p["surface"])
        scope.grid(row=3, column=0, sticky="new", padx=self._px(22),
                   pady=(self._px(8), 0))
        self.scope_box = tk.Canvas(
            scope, width=self._px(16), height=self._px(16),
            bg=p["surface"], highlightthickness=0, bd=0)
        self.scope_box.pack(side=tk.LEFT, anchor="n", pady=self._px(1))
        self._draw_scope_box()
        scope_text = tk.Frame(scope, bg=p["surface"])
        scope_text.pack(side=tk.LEFT, fill=tk.X, expand=True,
                        padx=(self._px(8), 0))
        self.scope_label = tk.Label(
            scope_text, text="Доступ к файлам вне рабочей папки",
            bg=p["surface"], fg=(p["warning"] if self.outside else p["text_dim"]),
            font=self._font(9, True), anchor="w")
        self.scope_label.pack(anchor="w")
        self.scope_hint = self._label(
            scope_text,
            ("Инструмент может читать и менять файлы за пределами выбранной папки."
             if self.outside else
             "Инструмент работает внутри выбранной рабочей папки."),
            size=8, color=p["text_faint"], wraplength=self._px(440))
        self.scope_hint.pack(anchor="w")

        # ---- кнопки
        actions = tk.Frame(self, bg=p["surface"])
        actions.grid(row=4, column=0, sticky="ew", padx=self._px(20),
                     pady=(self._px(12), self._px(16)))
        self.btn_allow = GradientButton(
            actions, p, text="Разрешить", icon="check", height=self._px(40),
            command=lambda: self.choose("once"))
        self.btn_allow.pack(side=tk.LEFT)
        self.btn_once = self.btn_allow
        self.btn_today = tk.Button(
            actions, text="Разрешить на сегодня", command=lambda: self.choose("today"),
            bd=0, relief="flat", cursor="hand2", bg=p["surface_alt"],
            fg=p["accent"], activebackground=p["surface_hi"],
            activeforeground=p["accent_hi"], font=self._font(9, True),
            padx=self._px(12), pady=self._px(8), highlightthickness=0,
            takefocus=0)
        self.btn_today.pack(side=tk.LEFT, padx=(self._px(8), 0))
        self.btn_reject = tk.Button(
            actions, text="Запретить", command=lambda: self.choose("reject"),
            bd=0, relief="flat", cursor="hand2", bg=p["surface_alt"],
            fg=p["danger"], activebackground=_blend_hex(p["danger"], p["surface"], 0.2),
            activeforeground="#ffffff", font=self._font(9),
            padx=self._px(14), pady=self._px(8), highlightthickness=0,
            takefocus=0)
        self.btn_reject.pack(side=tk.RIGHT)

    def _draw_scope_box(self):
        p = self.p
        size = self._px(14)
        try:
            self.scope_box.delete("all")
            self.scope_box.create_rectangle(
                1, 1, size, size,
                outline=(p["warning"] if self.outside else p["border"]),
                fill=(_blend_hex(p["warning"], p["surface"], 0.18)
                      if self.outside else p["surface_alt"]))
            if self.outside:
                self.scope_box.create_line(
                    self._px(3), self._px(8), self._px(6), self._px(11),
                    self._px(12), self._px(4),
                    fill=p["warning"], width=max(1, self._px(1)))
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


class AiChatPanel(tk.Frame):
    """Раздел «AI-ассистент»: лента сообщений, ввод, баланс и пополнение."""

    WIDTH, HEIGHT = 700, 560

    def __init__(self, parent, p, session, on_back, client=None, *,
                 config=None, engine_factory=None, mode=None, mode_file=None,
                 workspace=None, home_dir=None):
        super().__init__(parent, bg=p["surface"], highlightthickness=1,
                         highlightbackground=p["border"])
        self.p = p
        self.session = session
        self.on_back = on_back
        self.client = client if client is not None else AiClient(session=session)
        self._config = config
        self._engine_factory = engine_factory
        self._mode_file = Path(mode_file) if mode_file is not None else None
        self._home_dir = Path(home_dir) if home_dir is not None else None
        # Явная папка (тесты/скриншоты) важнее сохранённой в конфиге.
        self._workspace_override = Path(workspace) if workspace is not None else None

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
        self._q = queue.Queue()
        self._job = None
        self._pending = 0
        self._typing_job = None
        self._typing_dots = 0
        self._resize_job = None
        self._notice_job = None
        self._awaiting_user = False
        self._topup_dialog = None

        # ---- режим «Агент»: движок, очередь событий, подтверждения
        self._mode = MODE_CHAT
        self._agent_q = queue.Queue()
        self._agent_job = None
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

        stored = self._read_mode_state()
        if mode in MODES:
            self._initial_mode = mode
        else:
            stored_mode = str(stored.get("mode") or MODE_CHAT)
            self._initial_mode = stored_mode if stored_mode in MODES else MODE_CHAT
        if self._workspace_override is not None:
            self._workspace = self._workspace_override
        else:
            saved_workspace = str(stored.get("workspace") or "").strip()
            self._workspace = (Path(saved_workspace).expanduser()
                               if saved_workspace else self._default_workspace())

        self._build()
        self._apply_mode(self._initial_mode, save=False)
        self.bind("<Destroy>", self._on_destroy, add="+")
        # Хаб тоже вызывает start(); повторный вызов безопасен.
        self.start()

    # ------------------------------------------------------------- размеры
    def _px(self, value):
        return max(1, int(round(value * self._scale)))

    def _font(self, size, bold=False):
        return ((self._family, size, "bold") if bold
                else (self._family, size))

    def _ghost(self, parent, text, command, bg=None, size=9, padx=10, pady=6,
               fg=None):
        base = bg or self.p["surface_alt"]
        color = fg or self.p["text_dim"]
        button = tk.Button(
            parent, text=text, command=command, bd=0, relief="flat",
            cursor="hand2", bg=base, fg=color,
            activebackground=self.p["surface_hi"], activeforeground=self.p["text"],
            font=self._font(size), padx=self._px(padx), pady=self._px(pady),
            highlightthickness=0, takefocus=0,
        )
        button.bind("<Enter>", lambda _e: button.configure(
            bg=self.p["surface_hi"], fg=self.p["text"]))
        button.bind("<Leave>", lambda _e: button.configure(
            bg=base, fg=color))
        return button

    # ---------------------------------------------------------------- вид
    def _build(self):
        p = self.p
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        # ---- шапка: назад, иконка, название, баланс, «Пополнить»
        head = tk.Frame(self, bg=p["surface"])
        head.grid(row=0, column=0, sticky="ew", padx=self._px(20),
                  pady=(self._px(14), 0))
        head.grid_columnconfigure(2, weight=1)

        back = self._ghost(head, "←  Назад", self._back, bg=p["surface"])
        back.grid(row=0, column=0, rowspan=2, sticky="w",
                  padx=(0, self._px(10)))

        self._icon = tk.Canvas(head, width=self._px(46), height=self._px(46),
                               bg=p["surface"], highlightthickness=0, bd=0)
        self._icon.grid(row=0, column=1, rowspan=2, sticky="w")
        icons.draw_neon(self._icon, "wand", self._px(23), self._px(23),
                        size=self._px(27), color=icons.NEON["cyan"])

        title_box = tk.Frame(head, bg=p["surface"])
        title_box.grid(row=0, column=2, rowspan=2, sticky="w",
                       padx=(self._px(8), 0))
        title_row = tk.Frame(title_box, bg=p["surface"])
        title_row.pack(anchor="w")
        self.title_label = tk.Label(
            title_row, text="AI-ассистент", bg=p["surface"], fg=p["text"],
            font=self._font(19, True))
        self.title_label.pack(side=tk.LEFT)
        self.mode_switch = _ModeSwitch(title_row, self, self.set_mode)
        self.mode_switch.pack(side=tk.LEFT, padx=(self._px(12), 0))
        self.subtitle_label = tk.Label(
            title_box, text=CHAT_SUBTITLE, bg=p["surface"], fg=p["text_dim"],
            font=self._font(10))
        self.subtitle_label.pack(anchor="w")

        right = tk.Frame(head, bg=p["surface"])
        right.grid(row=0, column=3, rowspan=2, sticky="e",
                   padx=(self._px(12), 0))
        self.balance_chip = tk.Frame(right, bg=p["surface_alt"],
                                     highlightthickness=1,
                                     highlightbackground=p["border"])
        self.balance_chip.pack(anchor="e")
        self.balance_label = tk.Label(
            self.balance_chip, text="Баланс загружается…",
            bg=p["surface_alt"], fg=p["text"], font=self._font(10, True))
        self.balance_label.pack(padx=self._px(10), pady=(self._px(4), 0))
        self.balance_hint = tk.Label(
            self.balance_chip, text="токены на счёте", bg=p["surface_alt"],
            fg=p["text_faint"], font=self._font(8))
        self.balance_hint.pack(padx=self._px(10), pady=(0, self._px(4)))

        self.btn_topup = GradientButton(
            right, p, text="Пополнить", icon="plus", height=self._px(32),
            command=self.open_topup)
        self.btn_topup.pack(anchor="e", pady=(self._px(6), 0))

        tk.Frame(self, bg=p["border"], height=1).grid(
            row=1, column=0, sticky="ew", padx=self._px(20),
            pady=(self._px(10), 0))

        # ---- лента сообщений
        holder = tk.Frame(self, bg=p["surface"])
        holder.grid(row=2, column=0, sticky="nsew", padx=self._px(14),
                    pady=(self._px(8), 0))
        holder.grid_columnconfigure(0, weight=1)
        holder.grid_rowconfigure(0, weight=1)

        self.feed_canvas = tk.Canvas(holder, bg=p["surface"],
                                     highlightthickness=0, bd=0,
                                     height=self._px(170))
        self.feed_canvas.grid(row=0, column=0, sticky="nsew")
        self.feed_scroll = ttk.Scrollbar(
            holder, orient="vertical", command=self.feed_canvas.yview,
            style="Vertical.TScrollbar")
        self.feed_scroll.grid(row=0, column=1, sticky="ns",
                              padx=(self._px(2), 0))
        self.feed_canvas.configure(yscrollcommand=self.feed_scroll.set)

        self.feed_inner = tk.Frame(self.feed_canvas, bg=p["surface"])
        self._feed_window = self.feed_canvas.create_window(
            (0, 0), window=self.feed_inner, anchor="nw")
        self.feed_inner.bind("<Configure>", self._on_feed_inner_configure, add="+")
        self.feed_canvas.bind("<Configure>", self._on_feed_canvas_configure, add="+")
        enable_mousewheel(self.feed_canvas)

        # ---- «Печатает…»
        self.typing = tk.Label(self, text="Печатает…", bg=p["surface"],
                               fg=icons.NEON["cyan"], font=self._font(9),
                               anchor="w")
        self.typing.grid(row=3, column=0, sticky="w",
                         padx=self._px(22), pady=(self._px(2), 0))
        self.typing.grid_remove()

        # ---- строка агента: рабочая папка, статус, «Стоп»/«Повторить»
        # Занимает ту же строку, что «Печатает…»: режимы взаимоисключающие.
        self.agent_bar = tk.Frame(self, bg=p["surface"])
        self.agent_bar.grid(row=3, column=0, sticky="ew", padx=self._px(20),
                            pady=(self._px(4), 0))
        self.agent_bar.grid_columnconfigure(1, weight=1)

        self._ws_icon = tk.Canvas(
            self.agent_bar, width=self._px(18), height=self._px(18),
            bg=p["surface"], highlightthickness=0, bd=0)
        self._ws_icon.grid(row=0, column=0, sticky="w", padx=(0, self._px(4)))
        icons.draw(self._ws_icon, "folder", self._px(9), self._px(9),
                   size=self._px(14), color=icons.NEON["cyan"])
        self.workspace_label = tk.Label(
            self.agent_bar, text="", bg=p["surface"], fg=p["text_dim"],
            font=self._font(8), anchor="w")
        self.workspace_label.grid(row=0, column=1, sticky="ew")
        self.btn_workspace = self._ghost(
            self.agent_bar, "Сменить папку", self.change_workspace,
            bg=p["surface"], size=8, padx=8, pady=3)
        self.btn_workspace.grid(row=0, column=2, sticky="e",
                                padx=(self._px(6), 0))
        self.btn_change_folder = self.btn_workspace

        status_row = tk.Frame(self.agent_bar, bg=p["surface"])
        status_row.grid(row=1, column=0, columnspan=3, sticky="ew",
                        pady=(self._px(2), 0))
        self.agent_status = tk.Label(
            status_row, text="Готов", bg=p["surface"], fg=p["text_dim"],
            font=self._font(9), anchor="w")
        self.agent_status.pack(side=tk.LEFT)
        self.btn_stop = self._ghost(
            status_row, "Стоп", self.stop_agent, bg=p["surface"], size=8,
            padx=12, pady=3, fg=p["danger"])
        self.btn_stop.pack(side=tk.RIGHT)
        self.btn_stop.pack_forget()
        self.btn_retry = self._ghost(
            status_row, "Повторить", self.retry_agent, bg=p["surface"],
            size=8, padx=10, pady=3, fg=p["accent"])
        self.btn_retry.pack(side=tk.RIGHT, padx=(0, self._px(6)))
        self.btn_retry.pack_forget()
        self._update_workspace_label()
        self.agent_bar.grid_remove()

        # ---- баннер блокировки (по умолчанию скрыт)
        self.banner = tk.Frame(
            self, bg=_blend_hex(p["danger"], p["surface"], 0.14),
            highlightthickness=1, highlightbackground=p["danger"])
        self.banner.grid(row=4, column=0, sticky="ew", padx=self._px(20),
                         pady=(self._px(8), 0))
        self.banner.grid_columnconfigure(0, weight=1)
        self.banner_title = tk.Label(
            self.banner, text="Закончились токены",
            bg=self.banner["bg"], fg=p["danger"], font=self._font(10, True),
            anchor="w")
        self.banner_title.grid(row=0, column=0, sticky="w",
                               padx=(self._px(12), self._px(8)),
                               pady=(self._px(7), 0))
        self.banner_text = tk.Label(
            self.banner, text="", bg=self.banner["bg"], fg=p["text_dim"],
            font=self._font(9), anchor="w", justify="left",
            wraplength=self._px(470))
        self.banner_text.grid(row=1, column=0, sticky="w",
                              padx=(self._px(12), self._px(8)),
                              pady=(0, self._px(7)))
        self.banner_topup = self._ghost(
            self.banner, "Пополнить", self.open_topup,
            bg=self.banner["bg"], size=9, padx=12, pady=6)
        self.banner_topup.configure(fg=p["danger"], activeforeground="#ffffff",
                                    activebackground=p["danger"])
        self.banner_topup.grid(row=0, column=1, rowspan=2,
                               padx=(self._px(8), self._px(12)),
                               pady=self._px(8))
        self.banner.grid_remove()

        # ---- поле ввода и кнопка
        area = tk.Frame(self, bg=p["surface"])
        area.grid(row=5, column=0, sticky="ew", padx=self._px(20),
                  pady=(self._px(8), 0))
        area.grid_columnconfigure(0, weight=1)

        self.input_frame = tk.Frame(
            area, bg=p["surface_alt"], highlightthickness=1,
            highlightbackground=p["border"], highlightcolor=p["accent"])
        self.input_frame.grid(row=0, column=0, sticky="ew")
        self.input = tk.Text(
            self.input_frame, height=3, width=20, wrap="word", bd=0, relief="flat",
            bg=p["surface_alt"], fg=p["text"], insertbackground=p["text"],
            highlightthickness=0, font=self._font(10),
            padx=self._px(10), pady=self._px(8),
        )
        self.input.pack(fill=tk.BOTH, expand=True)
        self.input.bind("<FocusIn>", lambda _e: self.input_frame.configure(
            highlightbackground=p["accent"]), add="+")
        self.input.bind("<FocusOut>", lambda _e: self.input_frame.configure(
            highlightbackground=p["border"]), add="+")
        self.input.bind("<Return>", self._on_return)
        self.input.bind("<Shift-Return>", lambda _e: None)

        self.btn_send = GradientButton(
            area, p, text="Отправить", icon="wand", height=self._px(44),
            command=self.send)
        self.btn_send.grid(row=0, column=1, sticky="se",
                           padx=(self._px(10), 0))

        # ---- подсказка, мелкий шрифт и служебные сообщения
        self.notice = tk.Label(self, text="", bg=p["surface"], fg=p["warning"],
                               font=self._font(8), anchor="w", justify="left")
        self.notice.grid(row=6, column=0, sticky="ew", padx=self._px(22),
                         pady=(self._px(3), 0))

        self.warning = tk.Label(
            self, text=f"{HINT}\n{WARNING}", bg=p["surface"],
            fg=p["text_faint"], font=self._font(8), anchor="w", justify="left")
        self.warning.grid(row=7, column=0, sticky="ew", padx=self._px(22),
                          pady=(0, self._px(12)))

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
        """Режим и папка: из переданного Config, иначе из ``ai_mode.json``."""
        if self._config is not None:
            try:
                return {"mode": self._config.get("ai_mode"),
                        "workspace": self._config.get("ai_workspace")}
            except Exception:
                return {}
        return load_mode_data(self._mode_file)

    def _save_mode_state(self):
        """Сохранить режим (и папку) в конфиг или ``ai_mode.json``."""
        payload = {"mode": self._mode, "workspace": str(self._workspace)}
        if self._config is not None:
            try:
                self._config["ai_mode"] = self._mode
                self._config["ai_workspace"] = str(self._workspace)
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
            self.subtitle_label.configure(
                text=AGENT_SUBTITLE if agent else CHAT_SUBTITLE)
            self.warning.configure(
                text=AGENT_WARNING if agent else f"{HINT}\n{WARNING}")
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
        if save:
            self._save_mode_state()
        if agent and self._started and not self._agent_greeted:
            self._agent_greet()

    def set_mode(self, mode):
        """Клик по сегменту «Чат»/«Агент»."""
        if mode not in MODES or mode == self._mode:
            return
        if self._agent_busy:
            self._flash_notice("Агент ещё работает — дождитесь ответа "
                               "или нажмите «Стоп».")
            return
        self._apply_mode(mode, save=True)

    # Совместимое имя: режим переключают и из кода, и кликом по сегменту.
    switch_mode = set_mode

    def _agent_greet(self):
        self._agent_greeted = True
        folder = _short_path(self._workspace, 52)
        self._add_bubble("assistant", AGENT_GREETING.format(folder=folder),
                         who="Агент")

    # ------------------------------------------------------------ папка
    def _update_workspace_label(self):
        try:
            self.workspace_label.configure(
                text="Рабочая папка: " + _short_path(self._workspace, 64))
        except tk.TclError:
            pass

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

    # ------------------------------------------------------- движок: пути
    def _agent_login(self):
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
        name = "".join(ch for ch in name if ch.isalnum() or ch in "-_.").strip()
        return name or "local"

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
        model = str(self.ai_state.get("model") or "").strip()
        return model or DEFAULT_AGENT_MODEL

    # --------------------------------------------------- движок: создание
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
        engine = factory(
            session=self.session, workspace=workspace, home=home,
            model=self._agent_model(), base_url=self._engine_base_url(),
            api_key=self._engine_api_key(), max_tokens=AGENT_MAX_TOKENS,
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
        """Отправить запрос агенту (в фоне), не меняя чат-логику."""
        if self._closed or self._agent_busy or self.busy or self.blocked:
            return
        text = self._input_value().strip()
        if not text:
            self._flash_notice("Введите сообщение.")
            return
        if len(text) > 8000:
            self._flash_notice("Сообщение длиннее 8000 символов — сократите его.")
            return
        if self.balance is not None and self.balance < self.min_charge:
            self._block("Закончились токены",
                        "На балансе меньше минимального запроса. Пополните "
                        "баланс, чтобы продолжить.", show_topup=True)
            return
        self._clear_input()
        self._add_bubble("user", text)
        self._last_prompt = text
        self._start_agent_job(text)

    def _start_agent_job(self, prompt):
        """Запустить движок/запрос в фоне и включить опрос очереди."""
        if self._closed:
            return
        self._agent_streamed = False
        self._agent_text_widget = None
        self._agent_stopping = False
        self._agent_cancelled = False
        self._hide_retry()
        self._agent_set_busy(True)
        self._agent_set_status("Думает…", icons.NEON["cyan"])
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
                self.btn_stop.pack(side=tk.RIGHT)
            else:
                self.btn_stop.pack_forget()
        except tk.TclError:
            pass
        self._update_send_state()

    def _update_send_state(self):
        try:
            self.btn_send.set_enabled(
                not self.blocked and not self.busy and not self._agent_busy)
        except tk.TclError:
            pass

    def _agent_set_status(self, text, color=None):
        try:
            self.agent_status.configure(
                text=text, fg=color or self.p["text_dim"])
        except tk.TclError:
            pass

    def _hide_retry(self):
        try:
            self.btn_retry.pack_forget()
        except tk.TclError:
            pass

    def _show_retry(self):
        try:
            self.btn_retry.pack(side=tk.RIGHT, padx=(0, self._px(6)))
        except tk.TclError:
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
        if kind == "text":
            chunk = event.get("text")
            if chunk is None:
                chunk = event.get("delta")
            if chunk:
                self._agent_append_text(str(chunk))
        elif kind == "tool":
            self._agent_on_tool(event)
        elif kind == "status":
            state = str(event.get("state") or "")
            if state == "thinking" and self._agent_busy:
                self._agent_set_status("Думает…", icons.NEON["cyan"])
            elif state == "idle" and self._agent_busy:
                self._agent_set_status("Готово", self.p["success"])

    def _agent_on_tool(self, event):
        """Вызов инструмента → карточка в ленте (старт и конец)."""
        phase = str(event.get("phase") or "start").lower()
        name = str(event.get("name") or event.get("tool") or "tool")
        args = event.get("args")
        if phase in ("end", "done", "finish", "error"):
            card = self._find_running_card(name)
            if card is None:                  # конец без старта — не теряем событие
                card = _ToolCard(self, name, args, phase="start")
                self._tool_cards.append(card)
            failed = phase == "error" or _tool_failed(event)
            card.finish(event.get("result"), error=failed)
        else:
            self._agent_text_widget = None     # текст после инструмента — новый пузырь
            card = _ToolCard(self, name, args, phase="start")
            self._tool_cards.append(card)
        if self._agent_busy:
            self._agent_set_status("Думает…", icons.NEON["cyan"])
        self._schedule_feed_scroll()

    def _find_running_card(self, name):
        for card in reversed(self._tool_cards):
            if not card.finished and card.name == name:
                return card
        return None

    def _agent_append_text(self, chunk):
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
        self._agent_set_busy(False)
        self._agent_text_widget = None
        stopped = self._agent_stopping
        self._agent_stopping = False
        if isinstance(payload, dict) and payload.get("error"):
            self._handle_engine_error(payload.get("error"), from_start=False)
            return
        text = ""
        if isinstance(payload, dict):
            text = str(payload.get("text") or payload.get("reply") or "").strip()
            usage = payload.get("usage")
            if isinstance(usage, dict):
                self._track_usage(usage)
            balance = payload.get("balance")
            if balance is not None:
                try:
                    self.balance = int(balance)
                    self._update_balance_label()
                except (TypeError, ValueError):
                    pass
        elif isinstance(payload, str):
            text = payload.strip()
        if text and not self._agent_streamed:
            self._add_bubble("assistant", text, who="Агент")
        if stopped:
            self._agent_set_status("Остановлено", self.p["warning"])
        else:
            self._agent_set_status("Готово", self.p["success"])
            self._hide_retry()
        self._schedule_feed_scroll()
        # Баланс мог измениться после агентского запроса — обновляем из state.
        if not stopped:
            self.refresh_state()

    def _handle_engine_error(self, exc, from_start=False):
        """Ошибка движка: человеческий текст, статус и «Повторить»."""
        if self._closed:
            return
        code, message = _engine_error_info(exc)
        self._agent_set_busy(False)
        self._agent_stopping = False
        self._agent_text_widget = None
        self._add_bubble("assistant", message, kind="error", who="Агент")
        self._agent_set_status("Ошибка", self.p["danger"])
        self._show_retry()              # «Повторить» есть у любой ошибки
        blocking = code in ("no_balance", "ai_disabled", "not_updated", "unauthorized")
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
        """Кнопка «Стоп»: прервать текущий запрос агента."""
        if self._closed or not self._agent_busy:
            return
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
        engine = self._engine
        self._engine_ready = False      # следующий запрос снова поднимет рантайм
        if engine is not None:
            try:
                engine.stop()
            except Exception as exc:
                self._flash_notice(f"Не удалось остановить агента: {exc}")
        self._agent_set_busy(False)
        self._agent_set_status("Остановлено", self.p["warning"])
        self._flash_notice("Агент остановлен.")

    def retry_agent(self):
        """Повторить последний запрос после ошибки."""
        if self._closed or self._agent_busy or self.blocked:
            return
        prompt = str(self._last_prompt or "").strip()
        if not prompt:
            return
        self._hide_retry()
        self._start_agent_job(prompt)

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
        self._add_bubble("assistant", line + str(tool), who="Агент")
        self._agent_set_status("Думает…", icons.NEON["cyan"])
        self._schedule_feed_scroll()

    def _show_next_approval(self):
        if self._closed or self._approval_dialog is not None:
            return
        if not self._pending_approvals:
            return
        self._show_approval(self._pending_approvals.pop(0))

    # ------------------------------------------------------------- старт
    def start(self):
        """Загружает локальную историю и баланс (повторный вызов безопасен)."""
        if self._started or self._closed:
            return
        self._started = True
        self._load_history()
        if self._mode == MODE_AGENT and not self._agent_greeted:
            self._agent_greet()
        self.refresh_state()

    def _load_history(self):
        loader = getattr(self.client, "load_history", None)
        messages = []
        if callable(loader):
            try:
                messages = list(loader() or [])
            except Exception:
                messages = []
        self._history = trim_history(messages)[-HISTORY_LIMIT:]
        for message in self._history:
            self._add_bubble(message.get("role", "assistant"),
                             str(message.get("content", "")))
        if not self._history:
            self._add_bubble("assistant", GREETING)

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
        self._update_balance_label()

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

    def _update_balance_label(self):
        if self.balance is None:
            text = "Баланс неизвестен"
        else:
            text = format_balance(self.balance, self.rub_per_million)
        try:
            self.balance_label.configure(text=text)
        except tk.TclError:
            pass

    def _on_state_error(self, exc):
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
            self.balance_label.configure(text="Баланс неизвестен")
            return
        self._block(title, exc.message, show_topup=(exc.code == "no_balance"))

    def _block(self, title, text, show_topup=True):
        self.blocked = True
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
        self.btn_send.set_enabled(False)

    def _unblock(self):
        self.blocked = False
        self.banner.grid_remove()
        self.balance_label.configure(fg=self.p["text"])
        try:
            self.input.configure(state="normal", fg=self.p["text"])
        except tk.TclError:
            pass
        self.btn_send.set_enabled(not self.busy and not self._agent_busy)

    # ------------------------------------------------------------- лента
    def _bubble_chars(self):
        """Ширина пузыря в символах: ~72 % ленты, но не меньше 22."""
        width = 0
        try:
            width = self.feed_canvas.winfo_width()
        except tk.TclError:
            width = 0
        if width <= 1:
            width = self._px(self.WIDTH) - self._px(70)
        try:
            import tkinter.font as tkfont
            char = max(5, tkfont.Font(font=self._font(10)).measure("0"))
        except Exception:
            char = max(5, int(7 * self._scale))
        return max(22, int(width * 0.72 / char))

    def _add_bubble(self, role, text, kind="normal", who=None):
        if self._closed:
            return None
        bubble = _Bubble(self, role, str(text), kind=kind, who=who)
        self._bubble_objects.append(bubble)
        self.after_idle(self._scroll_to_bottom)
        return bubble.text_widget

    def _wrapped_lines(self, text, width, font):
        """Сколько строк займёт текст при переносе по словам.

        Tk ``Text.count -displaylines`` ненадёжен, пока виджет не отрисован
        (возвращает 1 на уже перенесённом тексте), поэтому считаем сами по
        фактической ширине и метрикам шрифта.
        """
        available = max(20, width - 2 * self._px(9) - 2)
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
            import tkinter.font as tkfont
            font = tkfont.Font(font=widget.cget("font"))
            text = widget.get("1.0", "end-1c")
            widget.configure(height=self._wrapped_lines(text, width, font))
        except (tk.TclError, TypeError, ValueError):
            pass

    def _resize_bubbles(self):
        chars = self._bubble_chars()
        for widget in list(self._bubbles):
            try:
                if not widget.winfo_exists():
                    continue
                if int(widget.cget("width")) != chars:
                    widget.configure(width=chars)
                # высоту пересчитываем всегда: при первом показе она могла
                # посчитаться до раскладки ленты
                self.after_idle(lambda w=widget: self._fit_bubble(w))
            except tk.TclError:
                pass

    def _on_feed_inner_configure(self, _event=None):
        try:
            self.feed_canvas.configure(scrollregion=self.feed_canvas.bbox("all"))
        except tk.TclError:
            return
        self.after_idle(self._scroll_to_bottom)

    def _on_feed_canvas_configure(self, event):
        try:
            self.feed_canvas.itemconfigure(self._feed_window,
                                           width=max(1, event.width))
        except tk.TclError:
            return
        if self._resize_job is not None:
            try:
                self.after_cancel(self._resize_job)
            except Exception:
                pass
        self._resize_job = self.after(120, self._apply_bubble_width)

    def _apply_bubble_width(self):
        self._resize_job = None
        self._resize_bubbles()

    def _scroll_to_bottom(self):
        if self._closed:
            return
        try:
            self.feed_canvas.update_idletasks()
            self.feed_canvas.yview_moveto(1.0)
        except tk.TclError:
            pass

    def _on_wheel(self, event):
        try:
            if getattr(event, "num", None) == 4:
                self.feed_canvas.yview_scroll(-1, "units")
            elif getattr(event, "num", None) == 5:
                self.feed_canvas.yview_scroll(1, "units")
            elif event.delta:
                self.feed_canvas.yview_scroll(int(-event.delta / 120), "units")
        except tk.TclError:
            pass
        return "break"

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

    def _on_return(self, _event=None):
        self.send()
        return "break"

    def send(self):
        """Отправляет вопрос в фоне; кнопка блокируется до ответа."""
        if self._mode == MODE_AGENT:
            return self._agent_send()
        if self._closed or self.busy or self.blocked:
            return
        text = self._input_value().strip()
        if not text:
            self._flash_notice("Введите сообщение.")
            return
        if len(text) > 8000:
            self._flash_notice("Сообщение длиннее 8000 символов — сократите его.")
            return

        self._clear_input()
        self._add_bubble("user", text)
        self._history.append({"role": "user", "content": text})
        self._history = trim_history(self._history)
        self._awaiting_user = True
        self._set_busy(True)
        client, messages = self.client, list(self._history)
        self._submit(lambda: client.chat(messages), "chat")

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
            self._pending = max(0, self._pending - 1)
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
        reply = str(data.get("reply") or "").strip()
        if not reply:
            self._add_bubble("assistant", MESSAGES["server"], kind="error")
            return
        self._history.append({"role": "assistant", "content": reply})
        self._history = trim_history(self._history)
        saver = getattr(self.client, "save_history", None)
        if callable(saver):
            try:
                saver(list(self._history))
            except Exception:
                pass                    # история не критична для ответа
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
        if self.balance is not None and self.balance < self.min_charge:
            self._block("Закончились токены",
                        "На балансе меньше минимального запроса. Пополните "
                        "баланс, чтобы продолжить.", show_topup=True)

    def _on_chat_error(self, exc):
        self._set_busy(False)
        if (self._awaiting_user and self._history
                and self._history[-1].get("role") == "user"):
            # Вопрос не сохраняем: после ошибки его можно отправить заново.
            self._history.pop()
        self._awaiting_user = False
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
        for attr in ("_job", "_typing_job", "_resize_job", "_notice_job",
                     "_agent_job"):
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


class _TopupDialog(tk.Toplevel):
    """Пополнение баланса: реквизиты, сумма, заявка, история заявок."""

    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self.p = panel.p
        self._closed = False
        self._busy = False
        self._q = queue.Queue()
        self._job = None
        self._requests = []
        self._scale = panel._scale

        self.title("Пополнить баланс — AI-ассистент")
        # фон = surface, как у панели: GradientButton рисует подложку того же
        # цвета, и вокруг кнопки не появляется чужой прямоугольник
        self.configure(bg=self.p["surface"])
        try:
            self.transient(panel.winfo_toplevel())
        except tk.TclError:
            pass
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda _e: self.close())
        self._build()
        self._apply_state(panel.ai_state)

        self.update_idletasks()
        width = max(self._px(500), self.winfo_reqwidth())
        height = max(self._px(520), self.winfo_reqheight())
        try:
            screen_w = self.winfo_screenwidth()
            screen_h = self.winfo_screenheight()
            width = min(width, int(screen_w * 0.92))
            height = min(height, int(screen_h * 0.88))
            x = max(0, panel.winfo_rootx() + (panel.winfo_width() - width) // 2)
            y = max(0, panel.winfo_rooty() + (panel.winfo_height() - height) // 2)
        except tk.TclError:
            x = y = 0
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.minsize(min(width, self._px(460)), min(height, self._px(440)))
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
        return tk.Label(parent, text=text, bg=kwargs.pop("bg", self.p["surface"]),
                        fg=color or self.p["text_dim"], font=self._font(size, bold),
                        anchor=kwargs.pop("anchor", "w"),
                        justify=kwargs.pop("justify", "left"), **kwargs)

    # ---------------------------------------------------------------- вид
    def _build(self):
        p = self.p
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(4, weight=1)

        head = tk.Frame(self, bg=p["surface"])
        head.grid(row=0, column=0, sticky="ew", padx=self._px(20),
                  pady=(self._px(16), 0))
        tk.Label(head, text="Пополнить баланс", bg=p["surface"], fg=p["text"],
                 font=self._font(17, True)).pack(anchor="w")
        tk.Label(head, text="Переведите сумму и создайте заявку — администратор "
                            "подтвердит оплату.",
                 bg=p["surface"], fg=p["text_dim"], font=self._font(9)).pack(
                     anchor="w", pady=(self._px(2), 0))

        # ---- реквизиты
        details_card = tk.Frame(self, bg=p["surface_alt"],
                                highlightthickness=1,
                                highlightbackground=p["border"])
        details_card.grid(row=1, column=0, sticky="ew", padx=self._px(20),
                          pady=(self._px(10), 0))
        self._label(details_card, "РЕКВИЗИТЫ ДЛЯ ОПЛАТЫ", size=8,
                    color=p["text_faint"], bold=True,
                    bg=p["surface_alt"]).pack(
                        anchor="w", padx=self._px(12), pady=(self._px(8), 0))
        self.details_label = self._label(
            details_card, NO_DETAILS, size=10, color=p["text"],
            bg=p["surface_alt"], wraplength=self._px(470))
        self.details_label.pack(anchor="w", padx=self._px(12),
                                pady=(self._px(2), self._px(9)))

        # ---- сумма
        form = tk.Frame(self, bg=p["surface"])
        form.grid(row=2, column=0, sticky="ew", padx=self._px(20),
                  pady=(self._px(10), 0))
        form.grid_columnconfigure(1, weight=1)
        self._label(form, "Сумма, ₽", size=9, color=p["text_dim"]).grid(
            row=0, column=0, sticky="w", padx=(0, self._px(10)))
        self.amount_entry = tk.Entry(
            form, width=10, bd=0, relief="flat",
            bg=p["surface_alt"], fg=p["text"], insertbackground=p["text"],
            highlightthickness=1, highlightbackground=p["border"],
            highlightcolor=p["accent"], font=self._font(10))
        self.amount_entry.insert(0, "300")
        self.amount_entry.grid(row=0, column=1, sticky="w")
        # Никаких tk.StringVar: Tk-переменные, дожившие до сборки мусора в
        # рабочем потоке, роняют процесс на Tcl_AsyncDelete (см. журнал тестов).
        self.amount_entry.bind("<KeyRelease>", lambda _e: self._update_preview())
        self.amount_entry.bind("<FocusOut>", lambda _e: self._update_preview())
        self.preview = self._label(form, "", size=10, color=icons.NEON["cyan"],
                                   bold=True)
        self.preview.grid(row=1, column=0, columnspan=2, sticky="w",
                          pady=(self._px(6), 0))

        note_row = tk.Frame(form, bg=p["surface"])
        note_row.grid(row=2, column=0, columnspan=2, sticky="ew",
                      pady=(self._px(6), 0))
        self._label(note_row, "Комментарий", size=8,
                    color=p["text_faint"]).pack(side=tk.LEFT,
                                                padx=(0, self._px(8)))
        self.note_entry = tk.Entry(
            note_row, bd=0, relief="flat", bg=p["surface_alt"], fg=p["text"],
            insertbackground=p["text"], highlightthickness=1,
            highlightbackground=p["border"], highlightcolor=p["accent"],
            font=self._font(9))
        self.note_entry.pack(side=tk.LEFT, fill=tk.X, expand=True,
                             ipady=self._px(4))

        actions = tk.Frame(self, bg=p["surface"])
        actions.grid(row=3, column=0, sticky="ew", padx=self._px(20),
                     pady=(self._px(10), 0))
        actions.grid_columnconfigure(0, weight=1)
        self.btn_paid = GradientButton(
            actions, p, text="Я оплатил", icon="check", height=self._px(40),
            command=self._pay)
        self.btn_paid.grid(row=0, column=0, sticky="w")
        self.status = self._label(actions, "", size=9, color=p["text_dim"])
        self.status.grid(row=0, column=1, sticky="w", padx=(self._px(12), 0))

        # ---- последние заявки
        requests_card = tk.Frame(self, bg=p["surface"], highlightthickness=1,
                                 highlightbackground=p["border"])
        requests_card.grid(row=4, column=0, sticky="nsew", padx=self._px(20),
                           pady=(self._px(10), 0))
        requests_card.grid_columnconfigure(0, weight=1)
        requests_card.grid_rowconfigure(1, weight=1)
        self._label(requests_card, "ПОСЛЕДНИЕ ЗАЯВКИ", size=8,
                    color=p["text_faint"], bold=True,
                    bg=p["surface"]).grid(
                        row=0, column=0, sticky="w", padx=self._px(12),
                        pady=(self._px(7), self._px(3)))

        holder = tk.Frame(requests_card, bg=p["surface"])
        holder.grid(row=1, column=0, sticky="nsew", padx=self._px(10),
                    pady=(0, self._px(8)))
        holder.grid_columnconfigure(0, weight=1)
        holder.grid_rowconfigure(0, weight=1)
        self.req_canvas = tk.Canvas(holder, bg=p["surface"],
                                    highlightthickness=0, bd=0,
                                    height=self._px(110))
        self.req_canvas.grid(row=0, column=0, sticky="nsew")
        req_scroll = ttk.Scrollbar(holder, orient="vertical",
                                   command=self.req_canvas.yview,
                                   style="Vertical.TScrollbar")
        req_scroll.grid(row=0, column=1, sticky="ns", padx=(self._px(2), 0))
        self.req_canvas.configure(yscrollcommand=req_scroll.set)
        self.req_inner = tk.Frame(self.req_canvas, bg=p["surface"])
        self._req_window = self.req_canvas.create_window(
            (0, 0), window=self.req_inner, anchor="nw")
        self.req_inner.bind(
            "<Configure>", lambda _e: self.req_canvas.configure(
                scrollregion=self.req_canvas.bbox("all")), add="+")
        self.req_canvas.bind(
            "<Configure>", lambda e: self.req_canvas.itemconfigure(
                self._req_window, width=max(1, e.width)), add="+")
        enable_mousewheel(self.req_canvas)

        bottom = tk.Frame(self, bg=p["surface"])
        bottom.grid(row=5, column=0, sticky="ew", padx=self._px(20),
                    pady=(self._px(10), self._px(14)))
        tk.Button(bottom, text="Закрыть", command=self.close, bd=0,
                  relief="flat", cursor="hand2", bg=p["surface_alt"],
                  fg=p["text"], activebackground=p["surface_hi"],
                  activeforeground=p["text"], font=self._font(9),
                  padx=self._px(16), pady=self._px(7),
                  highlightthickness=0, takefocus=0).pack(side=tk.RIGHT)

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
        if not self._requests:
            self._label(self.req_inner, "Заявок пока нет", size=9,
                        color=p["text_faint"], bg=p["surface"]).pack(
                            anchor="w", padx=self._px(2), pady=self._px(4))
            return
        for request in self._requests[:20]:
            row = tk.Frame(self.req_inner, bg=p["surface"])
            row.pack(fill=tk.X, pady=self._px(2))
            date = _format_ts(request.get("ts"))
            amount = format_number(request.get("amount_rub"))
            tokens = format_number(request.get("tokens"))
            status = str(request.get("status") or "").lower()
            status_text, color_key = STATUS_TEXT.get(
                status, (status or "—", "text_dim"))
            self._label(row, f"{date} · {amount} ₽" if date else f"{amount} ₽",
                        size=9, color=p["text"], bg=p["surface"]).pack(
                            side=tk.LEFT)
            self._label(row, f"{tokens} токенов", size=8,
                        color=p["text_faint"], bg=p["surface"]).pack(
                            side=tk.LEFT, padx=(self._px(10), 0))
            self._label(row, status_text, size=8,
                        color=p[color_key], bold=True,
                        bg=p["surface"]).pack(side=tk.RIGHT)

    # ------------------------------------------------------------ сумма
    def get_amount_text(self):
        return self.amount_entry.get()

    def set_amount(self, value):
        """Записать сумму из кода/теста и сразу пересчитать токены."""
        self.amount_entry.delete(0, "end")
        self.amount_entry.insert(0, str(value))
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
        else:
            tokens = tokens_for_rub(amount, getattr(self, "_tariff", 150))
            text = f"Получите {format_number(tokens)} токенов"
        try:
            self.preview.configure(text=text)
        except tk.TclError:
            pass

    # ------------------------------------------------------------ заявка
    def _pay(self):
        if self._closed or self._busy:
            return
        amount = self._amount()
        if amount <= 0:
            self._set_status(MESSAGES["bad_amount"], self.p["danger"])
            return
        self._busy = True
        self.btn_paid.set_enabled(False)
        self._set_status("Создаём заявку…", self.p["text_dim"])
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
                             self.p["success"])
            self._remember_request(payload)
            self.panel.refresh_state()
        else:
            self._set_status(payload.message, self.p["danger"])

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
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except Exception:
                pass
            self._job = None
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

    def _on_destroy(self, event):
        if event.widget is self:
            self._closed = True
            if self.panel._topup_dialog is self:
                self.panel._topup_dialog = None
