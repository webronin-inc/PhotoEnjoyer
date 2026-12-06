"""Раздел «Мероприятия» в HUD-стиле.

Карточки событий: дата/время, место, статус («скоро» / «идёт» / «прошло»)
и кнопка «ОТКРЫТЬ». Открытие ссылки идёт в фоновом потоке, поэтому окно
не замирает даже если браузер запускается секундами; ошибка показывается
строкой внизу панели, без модальных диалогов.

Импорт модуля не создаёт Tk-окно: корень Tk создаёт вызывающий код (меню,
превью или тест). Палитра и компоненты — только ``ai_hud``.
"""
from __future__ import annotations

import os
import queue
import threading
import tkinter as tk
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import ai_hud

SANTA_URL = "https://santa-bureau.layero.app/"

__all__ = [
    "Event", "EventsPanel", "SANTA_URL", "DEFAULT_EVENTS", "EVENTS",
    "event_status", "status_label", "status_color", "sort_events",
    "format_event_date", "format_event_time",
]

_MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
_MONTHS_SHORT = (
    "ЯНВ", "ФЕВ", "МАР", "АПР", "МАЙ", "ИЮН",
    "ИЮЛ", "АВГ", "СЕН", "ОКТ", "НОЯ", "ДЕК",
)


@dataclass(frozen=True)
class Event:
    """Событие бюро: дата/время, место и ссылка или файл."""

    key: str
    title: str
    starts_at: datetime
    subtitle: str = ""
    place: str = ""
    description: str = ""
    url: str = ""
    path: str = ""
    ends_at: datetime | None = None

    @property
    def finishes_at(self) -> datetime:
        """Конец события: явный или через три часа после начала."""
        return self.ends_at or (self.starts_at + timedelta(hours=3))

    @property
    def target(self) -> str:
        """Куда ведёт «ОТКРЫТЬ»: ссылка важнее файла."""
        return self.url or self.path


DEFAULT_EVENTS: tuple[Event, ...] = (
    Event(
        key="newyear",
        title="Новый год",
        subtitle="Тайный Санта · секретный обмен подарками",
        starts_at=datetime(2026, 12, 31, 23, 0),
        ends_at=datetime(2027, 1, 1, 3, 0),
        place="santa-bureau.layero.app",
        description=(
            "Регистрация по фамилии и имени, жеребьёвка и конверт "
            "с пожеланиями. Последний проект бюро — «Тайный Санта»."
        ),
        url=SANTA_URL,
    ),
)

# Совместимость с прежним именем данных: панель читает EVENTS по умолчанию.
EVENTS = DEFAULT_EVENTS


def format_event_date(event: Event) -> str:
    """«31 декабря 2026» — дата события без времени."""
    start = event.starts_at
    return f"{start.day} {_MONTHS[start.month - 1]} {start.year}"


def format_event_time(event: Event) -> str:
    """«23:00» или «23:00–03:00», если конец задан явно."""
    start = event.starts_at
    text = f"{start.hour:02d}:{start.minute:02d}"
    if event.ends_at is not None:
        text += f"–{event.ends_at.hour:02d}:{event.ends_at.minute:02d}"
    return text


def event_status(event: Event, now: datetime | None = None) -> str:
    """Статус события: ``soon`` (скоро), ``ongoing`` (идёт) или ``past`` (прошло)."""
    moment = now or datetime.now()
    if moment < event.starts_at:
        return "soon"
    if moment <= event.finishes_at:
        return "ongoing"
    return "past"


def status_label(status: str) -> str:
    """Подпись статуса для чипа — ровно так, как в задании."""
    return {"soon": "скоро", "ongoing": "идёт"}.get(status, "прошло")


def status_color(status: str) -> str:
    """Цвет статуса: скоро — lime, идёт — amber, прошло — dim."""
    return {"soon": ai_hud.LIME, "ongoing": ai_hud.AMBER}.get(
        status, ai_hud.DIM)


def sort_events(events, now: datetime | None = None) -> list[Event]:
    """Сортировка по дате: ближайшие вперёд, прошедшие — после, свежие сверху.

    Так первая карточка — всегда то, что скоро или уже идёт, а архив
    не оттесняет актуальные события вниз.
    """
    moment = now or datetime.now()
    future: list[Event] = []
    past: list[Event] = []
    for event in events or ():
        if event_status(event, moment) == "past":
            past.append(event)
        else:
            future.append(event)
    future.sort(key=lambda item: item.starts_at)
    past.sort(key=lambda item: item.starts_at, reverse=True)
    return future + past


class _EventCard(tk.Frame):
    """Одна HUD-карточка события: дата, название, место, статус, «ОТКРЫТЬ»."""

    def __init__(self, parent, event: Event, status: str,
                 command, scale=1.0):
        p = ai_hud.HUD
        super().__init__(parent, bg=p["panel2"], highlightthickness=1,
                         highlightbackground=p["border"], bd=0)
        self.event = event
        self.status = status
        self.scale = scale
        self._command = command
        self._hover = False
        self._px = lambda value: max(1, int(round(value * scale)))
        self._build()
        self._bind_card()

    # ---- вид
    def _build(self):
        p, px = ai_hud.HUD, self._px
        moment = self.status
        dim = moment == "past"
        fg = p["dim"] if dim else p["text"]

        body = tk.Frame(self, bg=p["panel2"])
        body.pack(fill=tk.BOTH, expand=True, padx=px(14), pady=px(12))
        body.grid_columnconfigure(3, weight=1)

        date_box = tk.Canvas(body, width=px(58), height=px(58),
                             bg=p["panel2"], highlightthickness=0, bd=0)
        date_box.grid(row=0, column=0, rowspan=3, sticky="n")
        self._date_canvas = date_box
        self._draw_date(date_box, dim)

        head = tk.Frame(body, bg=p["panel2"])
        head.grid(row=0, column=1, columnspan=3, sticky="ew",
                  padx=(px(12), 0))
        head.grid_columnconfigure(0, weight=1)
        self.title_label = tk.Label(
            head, text=self.event.title, bg=p["panel2"], fg=fg,
            font=ai_hud.font_head(13), anchor="w", justify="left")
        self.title_label.grid(row=0, column=0, sticky="w")

        color = status_color(moment)
        self.status_chip = ai_hud.Chip(
            head, self.scale, status_label(moment), fg=color,
            bg=ai_hud.mix(p["panel2"], color, 0.10),
            border=ai_hud.mix(color, p["panel2"], 0.45),
            font=ai_hud.font_mono(7, True), padx=7, pady=1)
        self.status_chip.grid(row=0, column=1, sticky="e")

        if self.event.subtitle:
            tk.Label(body, text=self.event.subtitle, bg=p["panel2"],
                     fg=p["dim"] if dim else p["muted"],
                     font=ai_hud.font_text(9), anchor="w", justify="left",
                     wraplength=px(360)).grid(
                         row=1, column=1, columnspan=3, sticky="ew",
                         padx=(px(12), 0), pady=(px(2), 0))

        meta_parts = [format_event_date(self.event),
                      format_event_time(self.event)]
        if self.event.place:
            meta_parts.append(self.event.place)
        tk.Label(body, text="  ·  ".join(meta_parts), bg=p["panel2"],
                 fg=p["dim"] if dim else p["muted"],
                 font=ai_hud.font_mono(8), anchor="w").grid(
                     row=2, column=1, sticky="w", padx=(px(12), 0),
                     pady=(px(3), 0))

        if self.event.description:
            tk.Label(body, text=self.event.description, bg=p["panel2"],
                     fg=p["dim"], font=ai_hud.font_text(9), anchor="w",
                     justify="left", wraplength=px(360)).grid(
                         row=3, column=1, columnspan=3, sticky="ew",
                         padx=(px(12), 0), pady=(px(5), 0))

        actions = tk.Frame(body, bg=p["panel2"])
        actions.grid(row=0, column=4, rowspan=4, sticky="e")
        self.btn_open = ai_hud.HudButton(
            actions, self.scale, text="ОТКРЫТЬ", command=self._invoke,
            variant="primary" if not dim else "ghost",
            height=self._px(30), font=ai_hud.font_mono(8, True))
        self.btn_open.pack(side=tk.TOP)
        if dim:
            self.btn_open.set_enabled(False)
            tk.Label(actions, text="событие прошло", bg=p["panel2"],
                     fg=p["dim"], font=ai_hud.font_mono(7)).pack(
                         side=tk.TOP, pady=(self._px(4), 0))
        elif self.event.target:
            kind = "в браузере" if self.event.url else "файл"
            tk.Label(actions, text=kind, bg=p["panel2"], fg=p["dim"],
                     font=ai_hud.font_mono(7)).pack(
                         side=tk.TOP, pady=(self._px(4), 0))

    def _draw_date(self, canvas, dim):
        p, px = ai_hud.HUD, self._px
        canvas.delete("all")
        canvas.configure(bg=p["panel2"])
        color = p["dim"] if dim else ai_hud.CYAN
        canvas.create_rectangle(1, 1, px(57), px(57), outline=p["border"])
        canvas.create_text(px(29), px(22), text=str(self.event.starts_at.day),
                           fill=color, font=ai_hud.font_head(20))
        canvas.create_text(px(29), px(42),
                           text=_MONTHS_SHORT[self.event.starts_at.month - 1],
                           fill=p["dim"] if dim else p["muted"],
                           font=ai_hud.font_mono(7, True))

    # ---- поведение
    def _bind_card(self):
        """Клик по карточке (кроме кнопки) открывает событие."""
        widgets = [self]
        for child in self.winfo_children():
            widgets.append(child)
            widgets.extend(child.winfo_children())
        for widget in widgets:
            if widget is self.btn_open:
                continue
            widget.bind("<Button-1>", lambda _e: self._invoke(), add="+")
            widget.bind("<Enter>", self._on_enter, add="+")
            widget.bind("<Leave>", self._on_leave, add="+")

    def _invoke(self):
        if self.status == "past":
            return
        if callable(self._command):
            self._command(self.event)

    def _on_enter(self, _event=None):
        self._hover = True
        self.configure(highlightbackground=ai_hud.HUD["border_hi"])

    def _on_leave(self, _event=None):
        self._hover = False
        self.configure(highlightbackground=ai_hud.HUD["border"])


class EventsPanel(tk.Frame):
    """HUD-панель «Мероприятия»; ``on_back()`` вызывается при возврате.

    ``events`` — список событий (по умолчанию ``DEFAULT_EVENTS``), ``now`` —
    момент для расчёта статусов (удобно в тестах и на скриншотах).
    Результат последней попытки открытия лежит в ``self.outcome``:
    None — ещё не открывали, "opened" — браузер запущен, "failed" — ошибка.
    """

    def __init__(self, parent, p=None, on_back=None, *, events=None,
                 now=None):
        self.p = ai_hud.HUD          # палитра только ai_hud
        self.on_back = on_back
        self._events = tuple(events) if events is not None else DEFAULT_EVENTS
        self._now = now
        self._scale = 1.0
        self._closed = False
        self._running = False
        self._job = None
        self._q: queue.Queue = queue.Queue()
        self.outcome = None
        self.cards: list[dict] = []
        self.btn_open = None
        self.current_event = None
        super().__init__(parent, bg=self.p["bg"], highlightthickness=1,
                         highlightbackground=self.p["border"])
        self._scale = self._ui_scale()
        self._build()
        self.bind("<Destroy>", self._on_destroy, add="+")

    # ---- геометрия
    def _ui_scale(self) -> float:
        if self.p is not ai_hud.HUD:
            return 1.0
        try:
            from ..window_chrome import ui_scale
            return max(0.75, min(2.5, float(ui_scale(self.winfo_toplevel()))))
        except Exception:
            return 1.0

    def _px(self, value) -> int:
        return max(1, int(round(value * self._scale)))

    # ---- каркас
    def _build(self):
        p, px = self.p, self._px
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        head = tk.Frame(self, bg=p["bg"], height=px(64))
        head.grid(row=0, column=0, sticky="ew", padx=px(18), pady=(px(12), 0))
        head.grid_propagate(False)
        head.grid_columnconfigure(2, weight=1)

        self.btn_back = ai_hud.HudButton(
            head, self._scale, text="←  НАЗАД", command=self._back,
            variant="ghost", height=px(28), font=ai_hud.font_mono(8, True))
        self.btn_back.grid(row=0, column=0, sticky="w")

        icon = tk.Canvas(head, width=px(42), height=px(42), bg=p["bg"],
                         highlightthickness=0, bd=0)
        icon.grid(row=0, column=1, rowspan=2, padx=(px(12), px(8)))
        from .. import icons  # noqa: PLC0415 — неон рисуем только при показе
        icons.draw_neon(icon, "megaphone", px(21), px(21), size=px(24),
                        color=icons.NEON["pink"])

        box = tk.Frame(head, bg=p["bg"])
        box.grid(row=0, column=2, rowspan=2, sticky="w")
        tk.Label(box, text="Мероприятия", bg=p["bg"], fg=p["text"],
                 font=ai_hud.font_head(19)).pack(anchor="w")
        self.subtitle = tk.Label(
            box, text="События и спецпроекты бюро", bg=p["bg"],
            fg=p["muted"], font=ai_hud.font_text(10))
        self.subtitle.pack(anchor="w", pady=(px(2), 0))

        self.count_chip = ai_hud.Chip(
            head, self._scale, text="", fg=p["cyan"], bg=p["panel2"],
            border=ai_hud.mix(p["cyan"], p["panel2"], 0.35),
            font=ai_hud.font_mono(8, True), padx=9, pady=3)
        self.count_chip.grid(row=0, column=3, rowspan=2, sticky="e")

        ai_hud.rule(self, p["border"], height=1).grid(
            row=1, column=0, sticky="ew", padx=px(18), pady=(px(10), 0))

        body = tk.Frame(self, bg=p["bg"])
        body.grid(row=2, column=0, sticky="nsew", padx=px(18),
                  pady=(px(10), 0))
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)

        self.canvas = tk.Canvas(body, bg=p["bg"], highlightthickness=0, bd=0,
                                takefocus=1)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.inner = tk.Frame(self.canvas, bg=p["bg"])
        self._window = self.canvas.create_window(
            (0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", self._on_inner_configure, add="+")
        self.canvas.bind("<Configure>", self._on_canvas_configure, add="+")
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Up>", lambda _e: self._scroll(-1))
        self.canvas.bind("<Down>", lambda _e: self._scroll(1))
        self.canvas.bind("<Prior>", lambda _e: self._scroll(-3))
        self.canvas.bind("<Next>", lambda _e: self._scroll(3))

        self.status = tk.Label(
            self, text="", bg=p["bg"], fg=p["muted"],
            font=ai_hud.font_text(9), anchor="w", justify="left",
            wraplength=px(520), height=2)
        self.status.grid(row=3, column=0, sticky="ew", padx=px(18),
                         pady=(px(6), px(12)))
        self._render_cards()

    # ---- карточки
    def _render_cards(self):
        p, px = self.p, self._px
        for child in self.inner.winfo_children():
            child.destroy()
        self.cards = []
        ordered = sort_events(self._events, self._now)
        if not ordered:
            self._empty_state()
            self.count_chip.set_text("СОБЫТИЙ: 0")
            self._set_status("Пока нет мероприятий.", p["dim"])
            return
        for index, event in enumerate(ordered):
            status = event_status(event, self._now)
            card = _EventCard(self.inner, event, status,
                              self.open_event, scale=self._scale)
            card.pack(fill=tk.X, pady=(0, px(8)))
            self._bind_wheel(card)
            self.cards.append({"event": event, "status": status,
                               "frame": card, "button": card.btn_open})
            if self.btn_open is None and status != "past":
                self.btn_open = card.btn_open
        self.count_chip.set_text(f"СОБЫТИЙ: {len(ordered)}")
        self._set_status("Выберите событие — откроется в браузере.", p["muted"])

    def _empty_state(self):
        p, px = self.p, self._px
        box = tk.Frame(self.inner, bg=p["panel2"], highlightthickness=1,
                       highlightbackground=p["border"])
        box.pack(fill=tk.X, pady=(px(4), 0))
        tk.Label(box, text="Пока нет мероприятий", bg=p["panel2"],
                 fg=p["text"], font=ai_hud.font_head(14)).pack(
                     anchor="w", padx=px(20), pady=(px(20), px(2)))
        tk.Label(box, text="События появятся здесь: дата, место и ссылка.",
                 bg=p["panel2"], fg=p["muted"],
                 font=ai_hud.font_text(9)).pack(
                     anchor="w", padx=px(20), pady=(0, px(20)))

    def _bind_wheel(self, widget):
        widget.bind("<MouseWheel>", self._on_wheel, add="+")
        for child in widget.winfo_children():
            self._bind_wheel(child)

    def _on_wheel(self, event):
        if event.delta:
            self.canvas.yview_scroll(int(-event.delta / 120), "units")
        return "break"

    def _scroll(self, units):
        self.canvas.yview_scroll(units, "units")
        return "break"

    def _on_inner_configure(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event):
        self.canvas.itemconfigure(self._window, width=max(1, event.width))

    # ---- действия
    def start(self):
        """Подготовить панель к показу (меню вызывает её после размещения)."""
        self._closed = False
        self._running = False
        self.outcome = None
        self._set_status("Выберите событие — откроется в браузере.",
                         self.p["muted"])
        try:
            self.canvas.focus_set()
        except tk.TclError:
            pass

    def open_event(self, event: Event | None = None):
        """Открыть событие (по умолчанию — первое актуальное), не блокируя окно."""
        if self._closed or self._running:
            return
        target = event or self._event_to_open()
        if target is None:
            self._set_status("Нет событий для открытия.", self.p["dim"])
            return
        if event_status(target, self._now) == "past":
            self._set_status("Событие уже прошло.", self.p["dim"])
            return
        if not target.target:
            self._set_status(f"У события «{target.title}» нет ссылки.", self.p["dim"])
            return
        self.current_event = target
        self._running = True
        self.outcome = None
        self._set_status(f"Открываем «{target.title}»…", self.p["muted"])
        threading.Thread(target=self._open_target, args=(target,), daemon=True,
                         name="events-open").start()
        self._poll()

    def _event_to_open(self) -> Event | None:
        for card in self.cards:
            if card["status"] != "past":
                return card["event"]
        return self.cards[0]["event"] if self.cards else None

    def _open_target(self, event: Event):
        """Фоновый поток: браузер/файл может запускаться секундами."""
        try:
            if event.url:
                opened = webbrowser.open(event.url)
            else:
                os.startfile(event.path)           # type: ignore[attr-defined]
                opened = True
        except Exception as exc:                    # noqa: BLE001 — падать нельзя
            self._q.put(("failed", event,
                         f"Не удалось открыть ({type(exc).__name__}). "
                         f"Откройте адрес вручную: {event.target}"))
            return
        if opened:
            self._q.put(("opened", event,
                         f"«{event.title}» открыт в браузере."))
        else:
            self._q.put(("failed", event,
                         f"Браузер не открылся. Адрес для ручного перехода: "
                         f"{event.target}"))

    def _poll(self):
        """Результат потока забираем в главном потоке Tk."""
        if self._closed:
            return
        try:
            kind, event, text = self._q.get_nowait()
        except queue.Empty:
            self._job = self.after(60, self._poll)
            return
        self._job = None
        self._running = False
        self.outcome = kind
        self.current_event = event
        self._set_status(text, ai_hud.LIME if kind == "opened" else ai_hud.RED)

    def _set_status(self, text, color):
        try:
            self.status.configure(text=text, fg=color)
        except tk.TclError:
            pass

    def _back(self):
        if self.on_back is not None:
            self.on_back()

    def _on_destroy(self, event):
        if event.widget is not self:
            return
        self._closed = True
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except Exception:
                pass
            self._job = None
