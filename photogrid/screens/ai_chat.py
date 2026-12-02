"""Окно «AI-ассистент»: чат с моделью через сервер Eco Buro System.

Панель открывается хабом в отдельном Toplevel (как КП/Договор) и живёт в
тёмной палитре приложения. Сеть — только в фоновом потоке: рабочий поток
кладёт результат в очередь, а главный поток Tk забирает его по ``after``.
Ни один виджет здесь не трогается из потока.

Конструктор: ``AiChatPanel(parent, p, session, on_back, client=None)``.
``client`` нужен тестам и скриншотам: подставной клиент не ходит в сеть.
"""
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk

from .. import icons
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

    def __init__(self, panel, role, text, kind="normal"):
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

        tk.Label(self.bubble, text=("Вы" if user else "AI-ассистент"),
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


class AiChatPanel(tk.Frame):
    """Раздел «AI-ассистент»: лента сообщений, ввод, баланс и пополнение."""

    WIDTH, HEIGHT = 700, 560

    def __init__(self, parent, p, session, on_back, client=None):
        super().__init__(parent, bg=p["surface"], highlightthickness=1,
                         highlightbackground=p["border"])
        self.p = p
        self.session = session
        self.on_back = on_back
        self.client = client if client is not None else AiClient(session=session)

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
        self._q = queue.Queue()
        self._job = None
        self._pending = 0
        self._typing_job = None
        self._typing_dots = 0
        self._resize_job = None
        self._notice_job = None
        self._awaiting_user = False
        self._topup_dialog = None

        self._build()
        self.bind("<Destroy>", self._on_destroy, add="+")
        # Хаб тоже вызывает start(); повторный вызов безопасен.
        self.start()

    # ------------------------------------------------------------- размеры
    def _px(self, value):
        return max(1, int(round(value * self._scale)))

    def _font(self, size, bold=False):
        return ((self._family, size, "bold") if bold
                else (self._family, size))

    def _ghost(self, parent, text, command, bg=None, size=9, padx=10, pady=6):
        base = bg or self.p["surface_alt"]
        button = tk.Button(
            parent, text=text, command=command, bd=0, relief="flat",
            cursor="hand2", bg=base, fg=self.p["text_dim"],
            activebackground=self.p["surface_hi"], activeforeground=self.p["text"],
            font=self._font(size), padx=self._px(padx), pady=self._px(pady),
            highlightthickness=0, takefocus=0,
        )
        button.bind("<Enter>", lambda _e: button.configure(
            bg=self.p["surface_hi"], fg=self.p["text"]))
        button.bind("<Leave>", lambda _e: button.configure(
            bg=base, fg=self.p["text_dim"]))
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
        self.title_label = tk.Label(
            title_box, text="AI-ассистент", bg=p["surface"], fg=p["text"],
            font=self._font(19, True))
        self.title_label.pack(anchor="w")
        tk.Label(title_box, text="Вопросы по экспертизе, тексты и расчёты",
                 bg=p["surface"], fg=p["text_dim"],
                 font=self._font(10)).pack(anchor="w")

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

    # ------------------------------------------------------------- старт
    def start(self):
        """Загружает локальную историю и баланс (повторный вызов безопасен)."""
        if self._started or self._closed:
            return
        self._started = True
        self._load_history()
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
        self.btn_send.set_enabled(not self.busy)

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

    def _add_bubble(self, role, text, kind="normal"):
        if self._closed:
            return None
        bubble = _Bubble(self, role, str(text), kind=kind)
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
        if busy:
            self._start_typing()
        else:
            self._stop_typing()
        self.btn_send.set_enabled(not self.busy and not self.blocked)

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
        for attr in ("_job", "_typing_job", "_resize_job", "_notice_job"):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    self.after_cancel(job)
                except Exception:
                    pass
                setattr(self, attr, None)
        self._topup_dialog = None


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
