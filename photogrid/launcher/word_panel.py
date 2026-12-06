"""Панель модуля Word: пошаговый HUD-сценарий установки.

Сценарий по-прежнему работает в рабочем потоке (``WordFlow``), панель только
показывает ход, спрашивает согласие и итог. Сеть и установка не блокируют
интерфейс.

Визуально панель — HUD из ``screens.ai_hud``: тёмная палитра, рамка с
уголками, моно-лейблы. Три шага сценария:

    Проверка Word → Установка → Проверка после установки

Текущий шаг подсвечен магентой, выполненные — lime, ошибка — red. Ошибки
показываются строкой в панели (без модальных окон), у неактивных кнопок есть
подсказки.
"""
import os
import queue
import sys
import threading
import time
import tkinter as tk
import webbrowser

from .. import icons
from ..screens import ai_hud
from ..ui_widgets import Tooltip, rounded_rect
from ..word import detect as wdetect
from ..word import flow as wflow
from ..word import logs, service

# Три шага HUD-сценария. Ключи короткие — их видят тесты и логика панели.
STORY_STEPS = (
    ("check", "ПРОВЕРКА WORD"),
    ("install", "УСТАНОВКА"),
    ("postcheck", "ПРОВЕРКА ПОСЛЕ УСТАНОВКИ"),
)

# Шаги сценария WordFlow → шаги HUD-сценария.
_FLOW_TO_STORY = {
    "check": "check",
    "package": "install",
    "consent": "install",
    "download": "install",
    "verify": "install",
    "install": "install",
    "launch": "postcheck",
}

_HINT_INSTALLED = "Word уже установлен — можно открыть"
_HINT_ADMIN = "Нужны права администратора: подтвердите запрос UAC"
_HINT_NETWORK = "Нет интернета для загрузки установщика"


def fmt_size(n):
    n = float(n)
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.2f} ГБ"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.0f} МБ"
    return f"{n / 1024:.0f} КБ"


def fmt_eta(sec):
    sec = int(max(0, sec))
    if sec >= 3600:
        return f"{sec // 3600} ч {sec % 3600 // 60} мин"
    if sec >= 60:
        return f"{sec // 60} мин"
    return f"{sec} с"


def fmt_dur(sec):
    """Длительность шага для HUD: ``0:07``, ``1:23``, ``1:02:03``."""
    sec = int(max(0, sec))
    if sec >= 3600:
        return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"
    return f"{sec // 60}:{sec % 60:02d}"


def story_color(state):
    """Цвет шага: текущий — магента, готово — lime, ошибка — red."""
    return {
        "running": ai_hud.MAGENTA,
        "ok": ai_hud.LIME,
        "fail": ai_hud.RED,
        "warn": ai_hud.AMBER,
        "skip": ai_hud.DIM,
    }.get(str(state), ai_hud.DIM)


def _ui_scale(widget):
    """Масштаб интерфейса из Tk: 1.0 при 100 %, 1.5 при 150 %."""
    try:
        value = float(widget.tk.call("tk", "scaling"))
        return max(1.0, round(value / (96.0 / 72.0), 2))
    except (tk.TclError, ValueError, TypeError):
        return 1.0


class _Bar(tk.Canvas):
    """Тонкий прогресс-бар HUD. Умеет определённый и «бегущий» прогресс."""

    def __init__(self, parent, p, width=520, scale=1.0):
        height = max(8, int(round(10 * scale)))
        super().__init__(parent, width=int(width), height=height,
                         bg=p["surface"], highlightthickness=0, bd=0, takefocus=0)
        self.p, self._bw, self.value = p, int(width), 0.0
        self.indeterminate = False
        self._phase = 0.0
        self._job = None
        self._height = height
        self.bind("<Configure>", self._on_configure, add="+")
        self.bind("<Destroy>", self._on_destroy, add="+")

    def set(self, v):
        self.value = max(0.0, min(1.0, float(v)))
        self._draw()

    def start_indeterminate(self):
        self.indeterminate = True
        if self._job is None:
            self._spin()

    def stop_indeterminate(self):
        self.indeterminate = False
        self._draw()

    def _on_configure(self, event):
        # Растягиваем полосу по ширине панели (окно может менять размер).
        if event.width and event.width != self._bw:
            self._bw = int(event.width)
            self._draw()

    def _spin(self):
        self._job = None
        try:
            if not self.winfo_exists() or not self.indeterminate:
                return
            self._phase = (self._phase + 0.035) % 1.0
            self._draw()
            self._job = self.after(33, self._spin)
        except tk.TclError:
            pass

    def _on_destroy(self, event):
        if event.widget is self and self._job is not None:
            try:
                self.after_cancel(self._job)
            except Exception:
                pass
            self._job = None

    def _draw(self):
        try:
            self.delete("all")
        except tk.TclError:
            return
        p = self.p
        w = max(1, self._bw)
        h = self._height
        # Дорожка светлее подложки: иначе на тёмной панели виден только
        # бегущий сегмент, и непонятно, что это прогресс-бар.
        rounded_rect(self, 0, 1, w, h - 1, radius=max(3, h // 2),
                     fill=ai_hud.mix(p["surface_alt"], p["border"], 0.85),
                     outline="")
        col = ai_hud.CYAN
        if self.indeterminate:
            span = w * 0.28
            x0 = (w + span) * self._phase - span
            rounded_rect(self, max(0, x0), 1, min(w, x0 + span), h - 1,
                         radius=max(3, h // 2), fill=col, outline="")
        elif self.value > 0:
            body = max(4, int(w * self.value))
            rounded_rect(self, 0, 1, body, h - 1, radius=max(3, h // 2),
                         fill=col, outline="")


class _Story(tk.Canvas):
    """Три шага сценария: номер/иконка, статус и время каждого шага.

    Время тикает, пока шаг ``running``: панель перерисовывает холст каждые
    500 мс. Цвета: running — магента, ok — lime, fail — red, warn — янтарь.
    """

    def __init__(self, parent, p, scale=1.0):
        self.s, self.p = scale, p
        self._font = ai_hud.font_mono(8, True)
        self._state_font = ai_hud.font_mono(7)
        self._detail_font = ai_hud.font_mono(7)
        height = int(round(112 * scale))
        super().__init__(parent, width=int(round(540 * scale)), height=height,
                         bg=p["surface"], highlightthickness=0, bd=0,
                         takefocus=0)
        self._h = height
        self.state = {key: "pending" for key, _ in STORY_STEPS}
        self.started, self.finished = {}, {}
        self.detail = {}
        self._last_width = 0
        self.bind("<Configure>", self._on_configure, add="+")
        self._redraw()

    # ------------------------------------------------------------ состояние
    def reset(self):
        self.state = {key: "pending" for key, _ in STORY_STEPS}
        self.started, self.finished = {}, {}
        self.detail = {}
        self._redraw()

    def set(self, step, state, detail=""):
        if step not in self.state:
            return
        previous = self.state[step]
        now = time.time()
        if state == "running":
            if previous != "running" or step not in self.started:
                self.started[step] = now
            self.finished.pop(step, None)
        elif state == "pending":
            self.started.pop(step, None)
            self.finished.pop(step, None)
        else:
            self.started.setdefault(step, now)
            self.finished[step] = now
        self.state[step] = state
        if detail:
            self.detail[step] = str(detail)
        self._redraw()

    def elapsed(self, step):
        start = self.started.get(step)
        if start is None:
            return None
        end = self.finished.get(step, time.time())
        return max(0.0, end - start)

    def status_text(self, step):
        """Подпись статуса шага (используется и тестами, и рисованием)."""
        state = self.state.get(step, "pending")
        seconds = self.elapsed(step)
        dur = fmt_dur(seconds or 0)
        if state == "pending":
            return "ОЖИДАНИЕ"
        if state == "running":
            return f"ИДЁТ {dur}"
        if state == "ok":
            return f"ГОТОВО {dur}"
        if state == "warn":
            return f"ВНИМАНИЕ {dur}"
        if state == "fail":
            return f"ОШИБКА {dur}"
        if state == "skip":
            return f"ПРОПУЩЕНО {dur}"
        return "ОЖИДАНИЕ"

    def active(self):
        """Активный шаг: идущий, затем проблемный, затем первый ожидающий.

        На ошибке подсвечиваем именно упавший шаг, а не следующий пустой —
        иначе статус-строка врёт «ШАГ 3/3», когда сломался второй.
        """
        for index, (key, _title) in enumerate(STORY_STEPS):
            if self.state.get(key) == "running":
                return index, key
        attention = [(index, key) for index, (key, _t) in enumerate(STORY_STEPS)
                     if self.state.get(key) in ("fail", "warn")]
        if attention:
            return attention[-1]
        for index, (key, _title) in enumerate(STORY_STEPS):
            if self.state.get(key) == "pending":
                return index, key
        key = STORY_STEPS[-1][0]
        return len(STORY_STEPS) - 1, key

    # -------------------------------------------------------------- рисование
    def _on_configure(self, event):
        if event.width > 1 and event.width != self._last_width:
            self._last_width = int(event.width)
            self._redraw()

    def redraw(self):
        self._redraw()

    def _redraw(self):
        try:
            self.delete("all")
        except tk.TclError:
            return
        p, s = self.p, self.s
        width = max(self.winfo_width(), int(round(540 * s)), 120)
        margin = int(round(18 * s))
        gap = int(round(12 * s))
        cell = max(60.0, (width - 2 * margin - 2 * gap) / 3.0)
        node_y = int(round(24 * s))
        label_y = node_y + int(round(24 * s))
        state_y = label_y + int(round(14 * s))
        detail_y = state_y + int(round(14 * s))
        radius = int(round(10 * s))
        centers = [margin + cell / 2 + i * (cell + gap) for i in range(3)]

        # Соединительные линии: выполненные сегменты — lime, остальные — бордер.
        for index in range(2):
            left_key = STORY_STEPS[index][0]
            done = self.state.get(left_key) in ("ok", "warn", "skip")
            color = ai_hud.LIME if done else p["border"]
            self.create_line(centers[index] + radius + int(4 * s), node_y,
                             centers[index + 1] - radius - int(4 * s), node_y,
                             fill=color, width=max(1, int(round(1 * s))),
                             tags=("connector",))

        for index, (key, title) in enumerate(STORY_STEPS):
            cx = centers[index]
            state = self.state.get(key, "pending")
            color = story_color(state)
            if state == "running":
                glow = ai_hud.mix(p["surface"], ai_hud.MAGENTA, 0.30)
                self.create_oval(cx - radius * 1.8, node_y - radius * 1.8,
                                 cx + radius * 1.8, node_y + radius * 1.8,
                                 fill=glow, outline="", tags=(f"node_{key}",))
                self.create_oval(cx - radius, node_y - radius,
                                 cx + radius, node_y + radius,
                                 fill=p["surface_alt"], outline=color,
                                 width=max(1, int(round(2 * s))),
                                 tags=(f"node_{key}",))
            elif state in ("ok", "warn", "fail"):
                self.create_oval(cx - radius, node_y - radius,
                                 cx + radius, node_y + radius,
                                 fill=ai_hud.mix(p["surface"], color, 0.16),
                                 outline=color, width=max(1, int(round(1 * s))),
                                 tags=(f"node_{key}",))
            else:
                self.create_oval(cx - radius, node_y - radius,
                                 cx + radius, node_y + radius,
                                 fill=p["surface_alt"], outline=p["border"],
                                 width=max(1, int(round(1 * s))),
                                 tags=(f"node_{key}",))
            symbol = {"ok": "✓", "warn": "!", "fail": "✕", "skip": "—"}.get(
                state, str(index + 1))
            self.create_text(cx, node_y, text=symbol, fill=color,
                             font=self._font, tags=(f"symbol_{key}",))
            self.create_text(cx, label_y, text=title, fill=color,
                             font=self._font, anchor="center",
                             tags=(f"label_{key}",))
            self.create_text(cx, state_y, text=self.status_text(key), fill=color,
                             font=self._state_font, anchor="center",
                             tags=(f"state_{key}",))
            detail = self.detail.get(key, "")
            if detail:
                # Длина детали ограничена шириной колонки: текст не наезжает
                # на соседний шаг даже при 150 % DPI.
                limit = max(8, int(cell / max(1.0, 5.2 * s)))
                detail = ai_hud.short(detail, limit)
                self.create_text(cx, detail_y, text=detail, fill=ai_hud.DIM,
                                 font=self._detail_font, anchor="center",
                                 tags=(f"detail_{key}",))

    def set_detail(self, step, text):
        """Обновить пояснение шага, не меняя его статус и время."""
        if step in self.state:
            self.detail[step] = str(text or "")
            self._redraw()


class WordPanel(tk.Frame):
    """on_back() вызывается при возврате в меню."""

    def __init__(self, parent, p, session, on_back, flow_factory=None, log=None):
        super().__init__(parent, bg=ai_hud.BG, highlightthickness=0)
        self.p, self.session, self.on_back = p, session, on_back
        self.flow_factory = flow_factory or service.make_flow
        self.log = log or logs.get_logger()
        self.hud = dict(ai_hud.HUD)
        self.s = _ui_scale(self)
        self._q = queue.Queue()
        self._cancel = threading.Event()
        self._answer = None
        self._ask_event = None
        self._thread = None
        self._job = None
        self._clock_job = None
        self._running = False
        self._closed = False
        self._consent_pending = False
        self._installed = False       # любая версия Word найдена
        self._word_ok = False         # найдена подходящая версия (2021)
        self._flow_state = {}
        self._speed = (time.time(), 0)
        self._rate = 0.0
        self.outcome = None
        self._tips = {}
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._build()

    # ---------------------------------------------------------------- сборка
    def _build(self):
        p, s = self.hud, self.s
        shell = ai_hud.HudPanel(self, scale=s, bg=p["panel"], border=p["border"],
                                brackets=True, pad=0)
        self.shell = shell
        shell.pack(fill=tk.BOTH, expand=True)
        body = shell.content
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(4, weight=1)

        # ---- шапка ------------------------------------------------------
        head = tk.Frame(body, bg=p["panel"])
        head.grid(row=0, column=0, sticky="ew",
                  padx=int(round(18 * s)), pady=(int(round(14 * s)), int(round(6 * s))))
        icon_size = int(round(44 * s))
        ic = tk.Canvas(head, width=icon_size, height=icon_size,
                       bg=p["panel"], highlightthickness=0, bd=0, takefocus=0)
        ic.pack(side=tk.LEFT)
        icons.draw_neon(ic, "word", icon_size / 2, icon_size / 2,
                        size=int(round(26 * s)), color=icons.NEON["blue"])
        box = tk.Frame(head, bg=p["panel"])
        box.pack(side=tk.LEFT, padx=(int(round(10 * s)), 0))
        ai_hud.label(box, "MICROSOFT WORD", size=15, bold=True,
                     color=p["text"], bg=p["panel"], font=ai_hud.font_head(15)).pack(anchor="w")
        ai_hud.label(box, "СЦЕНАРИЙ УСТАНОВКИ · ПРОВЕРКА → УСТАНОВКА → ПРОВЕРКА",
                     size=8, color=p["text_dim"], bg=p["panel"],
                     font=ai_hud.font_mono(8), mono=True).pack(anchor="w")
        ai_hud.Chip(head, s, "HUD · МОДУЛЬ", fg=ai_hud.CYAN, bg=p["surface_alt"],
                    border=ai_hud.mix(ai_hud.CYAN, p["surface_alt"], 0.35),
                    font=ai_hud.font_mono(7, True)).pack(side=tk.RIGHT)

        # ---- шаги сценария ---------------------------------------------
        story_card = ai_hud.HudPanel(body, scale=s, bg=p["surface_alt"],
                                     border=p["border"], brackets=False, pad=0)
        story_card.grid(row=1, column=0, sticky="ew",
                        padx=int(round(18 * s)), pady=(0, int(round(6 * s))))
        story_sec = ai_hud.Section(story_card.content, s, "ШАГИ УСТАНОВКИ",
                                   color=ai_hud.CYAN, bg=p["surface_alt"],
                                   pad=int(round(8 * s)))
        story_sec.pack(fill=tk.X, padx=int(round(8 * s)),
                       pady=(int(round(6 * s)), int(round(6 * s))))
        self.story = _Story(story_sec.body, p, s)
        self.story.pack(fill=tk.X)

        # ---- статус и прогресс -----------------------------------------
        status_card = ai_hud.HudPanel(body, scale=s, bg=p["surface_alt"],
                                      border=p["border"], brackets=False, pad=0)
        status_card.grid(row=2, column=0, sticky="ew",
                         padx=int(round(18 * s)), pady=(0, int(round(4 * s))))
        self.status_sec = ai_hud.Section(status_card.content, s, "СТАТУС",
                                         color=ai_hud.MAGENTA, bg=p["surface_alt"],
                                         pad=int(round(8 * s)))
        self.status_sec.pack(fill=tk.X, padx=int(round(8 * s)),
                             pady=(int(round(6 * s)), int(round(8 * s))))
        status_body = self.status_sec.body

        row = tk.Frame(status_body, bg=p["surface_alt"])
        row.pack(fill=tk.X)
        self.state_chip = ai_hud.Chip(row, s, "ОЖИДАНИЕ", fg=ai_hud.MUTED,
                                      bg=p["surface"], border=p["border"],
                                      font=ai_hud.font_mono(7, True))
        self.state_chip.pack(side=tk.LEFT)
        self.time_chip = ai_hud.Chip(row, s, "ШАГ 1/3 · 0:00", fg=ai_hud.DIM,
                                     bg=p["surface"], border=p["border"],
                                     font=ai_hud.font_mono(7))
        self.time_chip.pack(side=tk.RIGHT)

        self.msg = ai_hud.label(status_body, "", size=10, color=p["text"],
                                bg=p["surface_alt"], wrap=int(round(520 * s)))
        self.msg.pack(fill=tk.X, pady=(int(round(4 * s)), 0))
        self.hint = ai_hud.label(status_body, "", size=8, color=p["text_dim"],
                                 bg=p["surface_alt"], wrap=int(round(520 * s)),
                                 mono=True, font=ai_hud.font_mono(8))
        self.hint.pack(fill=tk.X, pady=(int(round(2 * s)), 0))

        self.prog = tk.Frame(status_body, bg=p["surface_alt"])
        self.bar = _Bar(self.prog, p, width=int(round(520 * s)), scale=s)
        self.bar.pack(fill=tk.X)
        self.prog_text = ai_hud.label(self.prog, "", size=8, color=p["text_faint"],
                                      bg=p["surface_alt"], mono=True,
                                      font=ai_hud.font_mono(8))
        self.prog_text.pack(fill=tk.X, pady=(int(round(3 * s)), 0))
        self.cancel_link = ai_hud.label(self.prog, "× Отменить загрузку", size=8,
                                        color=ai_hud.CYAN, bg=p["surface_alt"],
                                        mono=True, font=ai_hud.font_mono(8))
        self.cancel_link.configure(cursor="hand2")
        self.cancel_link.bind("<Button-1>", lambda _e: self._cancel_download())

        # ---- согласие (встроено в панель, без модального окна) ---------
        self.consent = ai_hud.HudPanel(body, scale=s, bg=p["surface_alt"],
                                       border=ai_hud.MAGENTA, brackets=True, pad=0)
        self.consent.grid(row=3, column=0, sticky="ew",
                          padx=int(round(18 * s)), pady=(int(round(4 * s)), 0))
        cbody = self.consent.content
        self.consent_title = ai_hud.label(cbody, "", size=11, bold=True,
                                          color=p["text"], bg=p["surface_alt"],
                                          wrap=int(round(500 * s)))
        self.consent_title.pack(fill=tk.X, padx=int(round(14 * s)),
                                pady=(int(round(12 * s)), int(round(4 * s))))
        self.consent_body = ai_hud.label(cbody, "", size=9, color=p["text_dim"],
                                         bg=p["surface_alt"], wrap=int(round(500 * s)))
        self.consent_body.pack(fill=tk.X, padx=int(round(14 * s)))
        crow = tk.Frame(cbody, bg=p["surface_alt"])
        crow.pack(fill=tk.X, padx=int(round(14 * s)),
                  pady=(int(round(12 * s)), int(round(12 * s))))
        self.btn_yes = ai_hud.HudButton(crow, s, text="УСТАНОВИТЬ",
                                        command=lambda: self._answer_consent(True),
                                        variant="primary", accent=ai_hud.LIME,
                                        height=int(round(32 * s)),
                                        font=ai_hud.font_mono(9, True),
                                        bg=p["surface_alt"])
        self.btn_yes.pack(side=tk.LEFT)
        self.btn_no = ai_hud.HudButton(crow, s, text="ОТМЕНА",
                                       command=lambda: self._answer_consent(False),
                                       variant="ghost", accent=ai_hud.CYAN,
                                       height=int(round(32 * s)),
                                       font=ai_hud.font_mono(9, True),
                                       bg=p["surface_alt"])
        self.btn_no.pack(side=tk.LEFT, padx=(int(round(8 * s)), 0))
        self.consent.grid_remove()

        # ---- нижние кнопки и статус-строка -----------------------------
        spacer = tk.Frame(body, bg=p["panel"])
        spacer.grid(row=4, column=0, sticky="nsew")
        ai_hud.rule(body, p["border"]).grid(row=5, column=0, sticky="ew")

        self.actions = tk.Frame(body, bg=p["panel"])
        self.actions.grid(row=6, column=0, sticky="ew",
                          padx=int(round(16 * s)),
                          pady=(int(round(8 * s)), int(round(6 * s))))
        button_font = ai_hud.font_mono(9, True)
        button_h = int(round(34 * s))
        self.buttons = {}
        for key, text, variant, accent, fg, command in (
                ("check", "ПРОВЕРИТЬ", "primary", ai_hud.CYAN, None, self.start),
                ("install", "УСТАНОВИТЬ", "primary", ai_hud.MAGENTA, None,
                 self._install_clicked),
                ("open", "ОТКРЫТЬ WORD", "ghost", ai_hud.LIME, ai_hud.LIME,
                 self.open_word),
                ("back", "НАЗАД", "ghost", ai_hud.CYAN, ai_hud.TEXT, self.on_back)):
            button = ai_hud.HudButton(self.actions, self.s, text=text,
                                      command=command, variant=variant,
                                      accent=accent, height=button_h,
                                      font=button_font, bg=p["panel"], fg=fg)
            self.buttons[key] = button
        self.buttons["check"].pack(side=tk.LEFT, padx=(0, int(round(8 * s))))
        self.buttons["install"].pack(side=tk.LEFT, padx=(0, int(round(8 * s))))
        self.buttons["open"].pack(side=tk.LEFT, padx=(0, int(round(8 * s))))
        self.btn_log = ai_hud.HudButton(self.actions, self.s, text="ОТКРЫТЬ ЖУРНАЛ",
                                        command=self.open_log, variant="danger",
                                        accent=ai_hud.RED, height=button_h,
                                        font=button_font, bg=p["panel"])
        self.buttons["back"].pack(side=tk.RIGHT)
        self.btn_log.pack(side=tk.RIGHT, padx=(0, int(round(8 * s))))
        self.btn_log.pack_forget()

        statusbar = tk.Frame(body, bg=p["panel"])
        statusbar.grid(row=7, column=0, sticky="ew",
                       padx=int(round(16 * s)),
                       pady=(int(round(2 * s)), int(round(8 * s))))
        self.status_label = ai_hud.label(statusbar, "СИСТЕМА · ОЖИДАНИЕ", size=7,
                                         color=ai_hud.DIM, bg=p["panel"],
                                         mono=True, font=ai_hud.font_mono(7))
        self.status_label.pack(side=tk.LEFT)
        self.clock_label = ai_hud.label(statusbar, "ШАГ 1/3 · 0:00", size=7,
                                        color=ai_hud.DIM, bg=p["panel"],
                                        mono=True, font=ai_hud.font_mono(7))
        self.clock_label.pack(side=tk.RIGHT)

        for key, tip in (
                ("check", "Проверить установленный Word"),
                ("install", "Установить Word 2021"),
                ("open", "Открыть Word"),
                ("back", "Вернуться в меню")):
            self._tips[key] = Tooltip(self.buttons[key], tip, p)
        self.msg.configure(text="Готов к проверке Word.")
        self.hint.configure(text="Нажмите «ПРОВЕРИТЬ», чтобы начать.")
        self._update_buttons()

    # ------------------------------------------------------------ управление
    def start(self):
        """Запустить сценарий проверки/установки в рабочем потоке."""
        if self._closed:
            return
        self._running = True
        self._cancel = threading.Event()
        self.outcome = None
        self._installed = False
        self._word_ok = False
        self._flow_state = {}
        self._consent_pending = False
        self._answer = None
        self.story.reset()
        self.consent.grid_remove()
        self._hide_progress()
        self.msg.configure(text="Проверяем установленный Word…", fg=self.hud["text"])
        self.hint.configure(text="Читаем данные о версии Word из реестра.",
                            fg=self.hud["text_dim"])
        self._set_state("ПРОВЕРКА", ai_hud.CYAN)
        self._update_buttons()
        q = self._q

        def report(step, state, detail=""):
            q.put(("step", step, state, detail))

        last = [0.0]

        def progress(stage, done, total):
            now = time.time()
            if now - last[0] < 0.1 and done < total:
                return
            last[0] = now
            q.put(("progress", stage, done, total))

        flow = self.flow_factory(self.session, self._ask_from_thread, report, progress,
                                 self._cancel, log=self.log)

        def work():
            try:
                q.put(("done", flow.run()))
            except Exception as e:
                self.log.exception("Сбой сценария Word")
                q.put(("done", wflow.Outcome(
                    "error", "Что-то пошло не так. Подробности — в журнале.",
                    type(e).__name__)))

        self._thread = threading.Thread(target=work, daemon=True, name="word-flow")
        self._thread.start()
        self._poll()
        self._tick()

    def _ask_from_thread(self, ctx):
        ev = threading.Event()
        self._q.put(("ask", ctx, ev))
        while not ev.wait(0.5):
            if self._closed:
                return False
        return bool(self._answer)

    def _poll(self):
        if self._closed:
            return
        try:
            while True:
                kind, *rest = self._q.get_nowait()
                if kind == "step":
                    self._on_step(*rest)
                elif kind == "progress":
                    self._on_progress(*rest)
                elif kind == "ask":
                    self._on_ask(*rest)
                elif kind == "done":
                    return self._on_done(rest[0])
        except queue.Empty:
            pass
        self._job = self.after(40, self._poll)

    # ------------------------------------------------------------- шаги/статусы
    def _on_step(self, step, state, detail):
        self._flow_state[step] = (state, detail)
        story_key = _FLOW_TO_STORY.get(step)
        if story_key:
            self._apply_flow(step, state, detail, story_key)
        self._refresh_clock()

    def _apply_flow(self, step, state, detail, story_key):
        p = self.hud
        if step == "check":
            if state == "running":
                self.story.set("check", "running", "Читаем версию Word…")
                self.msg.configure(text="Проверяем установленный Word…", fg=p["text"])
                self.hint.configure(text="Читаем данные о версии Word из реестра.",
                                    fg=p["text_dim"])
            elif state == "ok":
                self._installed = self._word_ok = True
                self.story.set("check", "ok", detail or "Word найден")
                self.story.set("install", "skip", "Установка не требуется")
                self.msg.configure(text=detail or "Word уже установлен", fg=ai_hud.LIME)
                self.hint.configure(text=_HINT_INSTALLED, fg=p["text_dim"])
            elif state == "warn":
                self._installed = True
                self._word_ok = False
                self.story.set("check", "warn", detail or "Версия не подходит")
                self.msg.configure(text=detail or "Установлена другая версия Word",
                                   fg=ai_hud.AMBER)
                self.hint.configure(text="Версия не подходит — можно установить Word 2021.",
                                    fg=p["text_dim"])
            elif state == "fail":
                self.story.set("check", "fail", detail or "Проверка не удалась")
                self.msg.configure(text=detail or "Не удалось проверить Word.",
                                   fg=ai_hud.RED)
                self.hint.configure(text="Проверьте журнал модуля Word.", fg=ai_hud.RED)
        elif story_key == "install":
            if state == "running":
                if step == "package":
                    text = "Получаем данные об установщике…"
                    hint = "Подключаемся к серверу обновлений."
                elif step == "consent":
                    text = "Нужно подтверждение установки"
                    hint = "Установщик запустится от имени администратора."
                elif step == "download":
                    text = "Загружаем установщик…"
                    hint = "Файл будет проверен по контрольной сумме."
                elif step == "verify":
                    text = "Проверяем скачанный файл…"
                    hint = "Сверяем SHA-256 с описанием на сервере."
                else:
                    text = "Устанавливаем Word 2021…"
                    hint = "Идёт установка — окно закрывать не нужно."
                self.story.set("install", "running", text)
                self.msg.configure(text=text, fg=p["text"])
                self.hint.configure(text=hint, fg=p["text_dim"])
                self._set_state("УСТАНОВКА", ai_hud.MAGENTA)
            elif state == "ok":
                if step == "install":
                    self.story.set("install", "ok", detail or "Установка завершена")
                    self.msg.configure(text="Установка завершена", fg=ai_hud.LIME)
                    self.hint.configure(text="Проверяем Word после установки…",
                                        fg=p["text_dim"])
                elif step == "package":
                    self.story.set_detail("install", detail or "Данные получены")
            elif state == "fail":
                self.story.set("install", "fail", detail or "Ошибка установки")
                self.msg.configure(text=detail or "Не удалось установить Word.",
                                   fg=ai_hud.RED)
            elif state == "skip":
                # Сервер считает установленную версию подходящей — установка
                # не нужна; показываем шаг прозрачным, но с временем.
                self.story.set("install", "skip", "Установка не требуется")
        elif story_key == "postcheck":
            if state == "running":
                self.story.set("postcheck", "running",
                               "Проверяем Word после установки…")
                self.msg.configure(text="Проверяем Word после установки…",
                                   fg=p["text"])
                self.hint.configure(text="Убеждаемся, что Word 2021 установился.",
                                    fg=p["text_dim"])
                self._set_state("ПРОВЕРКА", ai_hud.CYAN)
            elif state == "ok":
                self.story.set("postcheck", "ok", "Word запущен")
                self.msg.configure(text="Word запущен.", fg=ai_hud.LIME)
                self.hint.configure(text=_HINT_INSTALLED, fg=p["text_dim"])
            elif state == "fail":
                self.story.set("postcheck", "fail", detail or "Word не найден")
                self.msg.configure(text=detail or "Word не обнаружен после установки.",
                                   fg=ai_hud.RED)

        # Прогресс-бар: загрузка — определённый, установка — «бегущий».
        if step == "download" and state == "running":
            self._show_progress()
            self.bar.stop_indeterminate()
            self.bar.set(0.0)
            self.prog_text.configure(text="Подключаемся к серверу…")
            self._show_cancel(True)
            self._speed = (time.time(), 0)
        elif step == "verify" and state in ("running", "ok"):
            self._show_progress()
            self.bar.stop_indeterminate()
            self._show_cancel(False)
        elif step == "install" and state == "running":
            self._show_progress()
            self.bar.start_indeterminate()
            self.prog_text.configure(text="Ожидаем завершения установки…")
            self._show_cancel(False)
        elif step == "install" and state in ("ok", "fail", "skip"):
            self.bar.stop_indeterminate()
            self._show_cancel(False)
        self.story.set_detail(story_key, self.story.detail.get(story_key, ""))
        self._update_buttons()
        self._refresh_clock()

    def _on_progress(self, stage, done, total):
        total = max(total, 1)
        self._show_progress()
        done = max(0, done)
        if stage == "download":
            now = time.time()
            t0, d0 = self._speed
            if now - t0 >= 0.8:
                self._speed = (now, done)
                self._rate = (done - d0) / max(now - t0, 0.001)
            rate = self._rate
            eta = (total - done) / rate if rate > 0 else 0
            self.bar.set(done / total)
            percent = int(100 * done / total)
            self.prog_text.configure(
                text=f"{fmt_size(done)} из {fmt_size(total)} · {percent}%"
                     + (f"  ·  {fmt_size(rate)}/с  ·  осталось {fmt_eta(eta)}"
                        if rate > 0 else ""))
            self.story.set_detail("install", f"Загрузка {percent}%")
        else:
            self.bar.set(done / total)
            percent = int(100 * done / total)
            self.prog_text.configure(text=f"Проверяем целостность файла… {percent}%")
            self.story.set_detail("install", f"Проверка файла {percent}%")

    def _on_ask(self, ctx, ev):
        p = self.hud
        self._ask_event = ev
        self._consent_pending = True
        self.story.set("install", "running", "Ждём подтверждения")
        self.consent_title.configure(
            text=f"Установить {ctx['target']}?" if not ctx["installed"]
            else f"Обновить Word до версии {ctx['target']}?")
        self.consent_body.configure(text=(
            f"Сейчас: {ctx['current']}.\n"
            f"Установщик ({ctx['size_text']}) будет скачан с вашего сервера ({ctx['host']}), "
            f"проверен по контрольной сумме и запущен от имени администратора.\n"
            f"Нужен действующий лицензионный ключ Microsoft Office."
            + (f"\n{ctx['notes']}" if ctx.get("notes") else "")))
        self.msg.configure(text="Нужно подтверждение установки", fg=p["text"])
        self.hint.configure(text="Установщик запустится от имени администратора.",
                            fg=p["text_dim"])
        self.consent.grid()
        self.btn_yes.focus_set()
        self._update_buttons()

    def _answer_consent(self, yes):
        self._answer = bool(yes)
        self._consent_pending = False
        self.consent.grid_remove()
        self._update_buttons()
        ev = self._ask_event
        if ev is not None:
            ev.set()

    def _install_clicked(self):
        """«УСТАНОВИТЬ»: подтверждает согласие или повторяет сценарий."""
        if self._consent_pending:
            self._answer_consent(True)
        else:
            self.start()

    def _cancel_download(self):
        self._cancel.set()
        self.prog_text.configure(text="Отменяем…")
        self._show_cancel(False)

    # -------------------------------------------------------------- прогресс
    def _show_progress(self):
        if not self.prog.winfo_ismapped():
            self.prog.pack(fill=tk.X, pady=(int(round(6 * self.s)), 0))

    def _hide_progress(self):
        self.bar.stop_indeterminate()
        self._show_cancel(False)
        self.prog.pack_forget()

    def _show_cancel(self, visible):
        if visible:
            if not self.cancel_link.winfo_ismapped():
                self.cancel_link.pack(anchor="w",
                                      pady=(int(round(3 * self.s)), 0))
        else:
            self.cancel_link.pack_forget()

    # ------------------------------------------------------------------ итог
    def _on_done(self, out):
        self._running = False
        self._consent_pending = False
        self.outcome = out
        if self._clock_job is not None:
            try:
                self.after_cancel(self._clock_job)
            except Exception:
                pass
            self._clock_job = None
        self.bar.stop_indeterminate()
        self._hide_progress()
        self.consent.grid_remove()
        self._apply_outcome(out)
        self._update_buttons()
        self._refresh_clock()

    def _apply_outcome(self, out):
        p = self.hud
        kind = out.kind
        message = out.message or ""
        if kind == "launched":
            self._installed = self._word_ok = True
            self.story.set("postcheck", "ok", "Word запущен")
            if self.story.state.get("install") == "pending":
                self.story.set("install", "skip", "Установка не требовалась")
            self.msg.configure(text=message, fg=ai_hud.LIME)
            self.hint.configure(text=_HINT_INSTALLED, fg=p["text_dim"])
            self._set_state("ГОТОВО", ai_hud.LIME)
        elif kind == "declined":
            if self.story.state.get("install") in ("running", "pending"):
                self.story.set("install", "warn", "Отменено пользователем")
            self.msg.configure(text=message, fg=p["text_dim"])
            self.hint.configure(text="Установка отменена — можно проверить снова.",
                                fg=p["text_dim"])
            self._set_state("ОТМЕНЕНО", ai_hud.MUTED)
        elif kind == "cancelled":
            if self.story.state.get("install") == "running":
                self.story.set("install", "warn", "Загрузка отменена")
            self.msg.configure(text=message, fg=p["text_dim"])
            self.hint.configure(text="Загрузка отменена — можно повторить.",
                                fg=p["text_dim"])
            self._set_state("ОТМЕНЕНО", ai_hud.AMBER)
        elif kind == "reboot":
            if self.story.state.get("install") != "ok":
                self.story.set("install", "ok", "Установка завершена")
            self.story.set("postcheck", "warn", "Нужна перезагрузка")
            self.msg.configure(text=message, fg=ai_hud.AMBER)
            self.hint.configure(text="Установка завершена — перезагрузите компьютер "
                                     "и проверьте снова.", fg=p["text_dim"])
            self._set_state("ПЕРЕЗАГРУЗКА", ai_hud.AMBER)
        elif kind == "unsupported":
            self.story.set("check", "warn", "Платформа не Windows")
            self.msg.configure(text=message, fg=ai_hud.AMBER)
            self.hint.configure(text="Модуль Word работает только в Windows.",
                                fg=p["text_dim"])
            self._set_state("НЕДОСТУПНО", ai_hud.AMBER)
        elif kind == "error":
            self._apply_error(out)
        else:
            self.msg.configure(text=message, fg=p["text"])
            self.hint.configure(text="Сценарий завершён.", fg=p["text_dim"])
            self._set_state("ГОТОВО", p["text_dim"])

    def _apply_error(self, out):
        p = self.hud
        message = out.message or "Что-то пошло не так."
        detail = str(out.detail or "").lower()
        text = message.lower()
        admin = ("1223" in detail or "admin" in detail
                 or "администратор" in text or "uac" in text)
        network = any(code in detail for code in
                      ("package:network", "download:network", ":http",
                       "no_server", "network")) or "нет связи" in text or \
            "нет интернета" in text
        not_post = "not_detected" in detail
        if not_post:
            self.story.set("install", "ok", "Установка завершена")
            self.story.set("postcheck", "fail", "Word не обнаружен")
            self.hint.configure(text="Word не обнаружен после установки — откройте журнал.",
                                fg=ai_hud.RED)
        elif admin:
            self.story.set("install", "fail", "Нет прав администратора")
            self.hint.configure(text=_HINT_ADMIN, fg=ai_hud.RED)
        elif network:
            self.story.set("install", "fail", "Нет связи с сервером")
            self.hint.configure(text=_HINT_NETWORK, fg=ai_hud.RED)
        else:
            _index, active = self.story.active()
            if self.story.state.get(active) in ("pending", "running"):
                self.story.set(active, "fail", "Ошибка сценария")
            self.hint.configure(text="Что-то пошло не так — подробности в журнале.",
                                fg=ai_hud.RED)
        self.msg.configure(text=message, fg=ai_hud.RED)
        self._set_state("ОШИБКА", ai_hud.RED)

    # ---------------------------------------------------------------- кнопки
    def _update_buttons(self):
        consent = bool(self._consent_pending)
        running = bool(self._running)
        finished = self.outcome is not None
        kind = self.outcome.kind if self.outcome is not None else None
        # Проверку можно повторить, когда сценарий не идёт (или после итога).
        check_ok = not running and not consent
        # Установку предлагаем, если Word 2021 не найден и сценарий не идёт;
        # во время согласия — как основное действие подтверждения.
        can_install = consent or (not running and not self._word_ok
                                  and (finished or self.outcome is None))
        can_open = self._installed and not running and not consent
        self.buttons["check"].set_enabled(check_ok)
        self.buttons["install"].set_enabled(can_install)
        self.buttons["open"].set_enabled(can_open)
        self.buttons["back"].set_enabled(True)

        if not check_ok:
            check_tip = "Дождитесь завершения текущего шага"
        else:
            check_tip = "Проверить Word заново"
        if can_install:
            install_tip = ("Подтвердить установку Word 2021" if consent
                           else "Повторить проверку и установку Word 2021")
        elif self._word_ok:
            install_tip = "Word уже установлен — установка не требуется"
        elif running:
            install_tip = "Идёт установка — дождитесь завершения"
        else:
            install_tip = "Сначала проверьте Word"
        if can_open:
            open_tip = "Word уже установлен — можно открыть"
        elif running or consent:
            open_tip = "Дождитесь окончания установки"
        else:
            open_tip = "Сначала проверьте Word"
        self._set_tip("check", check_tip)
        self._set_tip("install", install_tip)
        self._set_tip("open", open_tip)
        self._set_tip("back", "Вернуться в меню")
        # Кнопка журнала нужна только когда есть что разбирать.
        if kind in ("error", "reboot"):
            if not self.btn_log.winfo_ismapped():
                self.btn_log.pack(side=tk.RIGHT, padx=(0, int(round(8 * self.s))))
        else:
            self.btn_log.pack_forget()

    def _set_tip(self, key, text):
        tip = self._tips.get(key)
        if tip is not None:
            tip.text = str(text)

    # --------------------------------------------------------------- статусы
    def _set_state(self, text, color):
        self.state_chip.set_text(text, fg=color)
        self.state_chip.set_colors(fg=color,
                                   border=ai_hud.mix(color, self.hud["surface_alt"], 0.35),
                                   bg=ai_hud.mix(self.hud["surface_alt"], color, 0.08))
        self.status_label.configure(text=f"СИСТЕМА · {text}")

    def _refresh_clock(self):
        try:
            index, key = self.story.active()
            seconds = self.story.elapsed(key) or 0
            self.clock_label.configure(text=f"ШАГ {index + 1}/3 · {fmt_dur(seconds)}")
            self.time_chip.set_text(f"ШАГ {index + 1}/3 · {fmt_dur(seconds)}",
                                    fg=story_color(self.story.state.get(key)))
        except tk.TclError:
            pass

    def _tick(self):
        """Обновлять время шага, пока сценарий работает."""
        self._clock_job = None
        if self._closed:
            return
        try:
            self.story.redraw()
            self._refresh_clock()
        except tk.TclError:
            return
        if self._running:
            self._clock_job = self.after(500, self._tick)

    # --------------------------------------------------------------- действия
    def open_word(self):
        """Открыть уже установленный Word (без повторной установки)."""
        if self._running:
            return
        try:
            info = wdetect.detect_word()
            if not info.installed:
                self.msg.configure(text="Word не найден — сначала установите его.",
                                   fg=ai_hud.AMBER)
                self.hint.configure(text="Сначала проверьте Word и установите его.",
                                    fg=self.hud["text_dim"])
                return
            service.launch_word(info)
            self.msg.configure(text="Word запущен.", fg=ai_hud.LIME)
            self.hint.configure(text=_HINT_INSTALLED, fg=self.hud["text_dim"])
        except Exception:
            self.log.exception("Не удалось открыть Word")
            self.msg.configure(text="Не удалось открыть Word. Подробности — в журнале.",
                               fg=ai_hud.RED)
            self.hint.configure(text="Проверьте журнал модуля Word.", fg=ai_hud.RED)

    def open_log(self):
        path = logs.log_path_in_use()
        try:
            if sys.platform == "win32":
                os.startfile(str(path))          # noqa: S606
            else:
                webbrowser.open(path.as_uri())
        except Exception:
            pass

    def _on_destroy(self, event):
        if event.widget is self:
            self._closed = True
            self._cancel.set()
            ev = self._ask_event
            if ev is not None:
                ev.set()
            for job in (self._job, self._clock_job):
                if job is not None:
                    try:
                        self.after_cancel(job)
                    except Exception:
                        pass
            self._job = None
            self._clock_job = None
