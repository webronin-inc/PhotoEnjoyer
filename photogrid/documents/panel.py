"""Tkinter-панель «Коммерческое предложение» и «Договор».

Конструктор: ``DocumentsPanel(parent, p, kind, on_back, session=None)``,
где ``kind`` — ``"kp"`` или ``"dogovor"``. Панель рисуется в палитре
приложения (``p = DARK``): карточки, GradientButton, тёмные поля.

Импорт Tkinter и Pillow отложен до первого обращения к DocumentsPanel,
поэтому модели, шаблоны и сумма прописью тестируются без дисплея.
"""
from __future__ import annotations

import queue
import tempfile
import threading
from datetime import date
from pathlib import Path

from . import money
from .docx_builder import (
    build_contract_docx, build_proposal_docx, contract_preview_text,
    proposal_preview_text,
)
from .models import (
    PAYMENT_MODES, TERM_PHRASES, Contract, Customer, Proposal, areas,
    experts_for_area, format_date_dot, parse_date,
)
from .templates import fill_template, templates_for

# Заполняются в _panel_class(): до этого модуль можно импортировать без Tk.
tk = None
Image = None
ImageTk = None
GradientButton = None
enable_mousewheel = None
_PanelScrollbar = None
_PANEL_CLS = None


CONDITIONS = [
    ("", "без уточнения"),
    ("после осмотра объекта", "после осмотра"),
    ("после получения всех необходимых документов", "после документов"),
    ("после обследования и получения всех необходимых документов", "после обследования и документов"),
]


def _panel_class():
    """Собрать класс панели после импорта Tkinter/Pillow."""
    global tk, Image, ImageTk, GradientButton, enable_mousewheel, _PanelScrollbar, _PANEL_CLS
    if _PANEL_CLS is not None:
        return _PANEL_CLS
    import tkinter as tk  # noqa: PLC0415 — отложенный импорт
    from PIL import Image, ImageTk  # noqa: PLC0415
    from ..ui_widgets import GradientButton, enable_mousewheel  # noqa: PLC0415

    class PanelScrollbar(tk.Canvas):
        """Тонкая полоса прокрутки в палитре панели.

        Системный tk.Scrollbar на Windows рисуется светлой темой (и в снимке
        PrintWindow выглядит белой полосой), поэтому полосу рисуем сами.
        """

        def __init__(self, master, palette, command, width=8):
            super().__init__(master, width=width, height=1,
                             bg=palette["surface_alt"],
                             highlightthickness=0, bd=0, takefocus=0,
                             cursor="arrow")
            self._palette = palette
            self._command = command
            self._first, self._last = 0.0, 1.0
            self._drag = False
            self._hover = False
            self.bind("<Configure>", lambda _e: self._redraw())
            self.bind("<Button-1>", self._on_press)
            self.bind("<B1-Motion>", self._on_drag)
            self.bind("<ButtonRelease-1>", self._on_release)
            self.bind("<Enter>", lambda _e: self._set_hover(True))
            self.bind("<Leave>", lambda _e: self._set_hover(False))
            self.bind("<MouseWheel>", self._on_wheel)

        def set(self, first, last):
            self._first, self._last = float(first), float(last)
            self._redraw()

        def _set_hover(self, hover):
            self._hover = hover
            self._redraw()

        def _thumb(self):
            height = max(1, self.winfo_height())
            first = max(0.0, min(1.0, self._first))
            last = max(first, min(1.0, self._last))
            top, bottom = first * height, last * height
            minimum = max(16, int(height * 0.08))
            if bottom - top < minimum:
                bottom = min(height, top + minimum)
            return top, bottom

        def _redraw(self):
            self.delete("all")
            width, height = self.winfo_width(), self.winfo_height()
            if height <= 2 or self._last - self._first >= 0.999:
                return  # всё помещается — полосы нет
            top, bottom = self._thumb()
            if self._drag:
                color = self._palette["accent"]
            elif self._hover:
                color = self._palette["text_dim"]
            else:
                color = self._palette["text_faint"]
            self.create_line(width / 2, top + 3, width / 2, max(top + 4, bottom - 3),
                             width=max(3, width - 4), capstyle="round", fill=color)

        def _on_press(self, event):
            self._drag = True
            self._scroll_to(event.y)
            self._redraw()

        def _on_drag(self, event):
            if self._drag:
                self._scroll_to(event.y)

        def _on_release(self, _event):
            self._drag = False
            self._redraw()

        def _scroll_to(self, y):
            height = max(1, self.winfo_height())
            span = self._last - self._first
            if span >= 0.999:
                return
            self._command("moveto", max(0.0, min(1.0, y / height - span / 2)))

        def _on_wheel(self, event):
            if event.delta:
                self._command("scroll", int(-event.delta / 120), "units")
            return "break"

    _PanelScrollbar = PanelScrollbar
    _PANEL_CLS = type(
        "DocumentsPanel",
        (_DocumentsPanelMixin, tk.Frame),
        {"__module__": __name__, "__doc__": _DocumentsPanelMixin.__doc__},
    )
    return _PANEL_CLS


def __getattr__(name):
    if name == "DocumentsPanel":
        return _panel_class()
    raise AttributeError(name)


class _DocumentsPanelMixin:
    """Содержимое панели; наследуется вместе с tk.Frame в _panel_class()."""

    WIDTH = 920
    HEIGHT = 580

    def __init__(self, parent, p, kind, on_back, session=None):
        self.p = p
        self.kind = "dogovor" if str(kind).lower().startswith("dog") else "kp"
        self.on_back = on_back
        self.session = session
        self._q = queue.Queue()
        self._thumb_cache: dict = {}
        self._doc_windows: list = []
        self._job = None
        self._closed = False
        self._busy = False
        self._running = False
        self._started = False
        self._firm_key = "ano"
        self._term_phrase = TERM_PHRASES[0]
        self._proposal_work_type = "экспертиза"
        self._templates = templates_for(self.kind)
        self._area_options = [
            (code, f"{code} · {short}")
            for code, short, kp_text in areas()
            if kp_text and kp_text != "-"
        ]
        self._area_by_label = {label: code for code, label in self._area_options}
        self._experts_shown: list = []

        # масштаб берём из DPI, чтобы панель росла вместе со шрифтами
        try:
            from ..window_chrome import ui_scale  # noqa: PLC0415 — общий DPI-хелпер
            self._scale = max(0.75, min(2.5, float(ui_scale(parent.winfo_toplevel()))))
        except Exception:
            self._scale = 1.0
        self._panel_w, self._panel_h = self._fit_panel(parent)
        self._docs_width = self._calc_docs_width()
        self._size_fitted = False
        self._docs_fit_pending = False

        super().__init__(
            parent, bg=p["surface"], width=self._panel_w, height=self._panel_h,
            highlightthickness=1, highlightbackground=p["border"],
        )
        self.pack_propagate(False)
        self.grid_propagate(False)
        self.bind("<Map>", self._on_mapped, add="+")
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._build()

    # ------------------------------------------------------------------ вид
    def _font(self, size, bold=False):
        return ("Segoe UI", size, "bold") if bold else ("Segoe UI", size)

    def _button(self, parent, text, command, primary=False, width=None):
        if primary and GradientButton is not None:
            return GradientButton(parent, self.p, text=text, icon=None, height=38,
                                  command=command)
        return tk.Button(
            parent, text=text, command=command, bd=0, relief="flat",
            cursor="hand2", bg=self.p["surface_alt"], fg=self.p["text"],
            activebackground=self.p["surface_hi"], activeforeground=self.p["text"],
            font=self._font(9), padx=self._px(12), pady=self._px(8),
            highlightthickness=0, takefocus=0, width=width,
        )

    def _entry(self, parent, width=12, textvariable=None):
        return tk.Entry(
            parent, width=width, textvariable=textvariable, bd=0, relief="flat",
            bg=self.p["surface"], fg=self.p["text"], insertbackground=self.p["text"],
            highlightthickness=1, highlightbackground=self.p["border"],
            highlightcolor=self.p["accent"], font=self._font(10),
        )

    def _text(self, parent, height=2, width=38):
        return tk.Text(
            parent, height=height, width=width, wrap="word", bd=0, relief="flat",
            bg=self.p["surface"], fg=self.p["text"], insertbackground=self.p["text"],
            highlightthickness=1, highlightbackground=self.p["border"],
            highlightcolor=self.p["accent"], font=self._font(9),
            padx=6, pady=4,
        )

    def _label(self, parent, text, size=9, color=None, bold=False, **kwargs):
        return tk.Label(
            parent, text=text, bg=kwargs.pop("bg", self.p["surface_alt"]),
            fg=color or self.p["text_dim"], font=self._font(size, bold),
            anchor=kwargs.pop("anchor", "w"), justify=kwargs.pop("justify", "left"),
            **kwargs,
        )

    # ------------------------------------------------------------ вспомогательное
    def _px(self, value):
        """Опорный размер вёрстки (96 dpi) → реальные px под текущий DPI."""
        return max(1, int(round(value * self._scale)))

    def _fit_panel(self, parent):
        """Размер панели: опорные 920×580, но не больше свободного места."""
        width, height = self._px(920), self._px(580)
        margin = 2 * self._px(20)
        try:
            avail_w, avail_h = parent.winfo_width(), parent.winfo_height()
        except Exception:
            avail_w = avail_h = 1
        if avail_w > 1:
            width = max(self._px(320), min(width, avail_w - margin))
        if avail_h > 1:
            height = max(self._px(300), min(height, avail_h - margin))
        return width, height

    def _calc_docs_width(self):
        """Ширина правой колонки: 340 px, но не больше ~38 % панели."""
        wanted = self._px(340)
        ceiling = max(self._px(190), int(self._panel_w * 0.38))
        return max(self._px(180), min(wanted, ceiling))

    def _apply_docs_width(self):
        if not hasattr(self, "docs"):
            return
        self._docs_width = self._calc_docs_width()
        self.docs.configure(width=self._docs_width)
        if hasattr(self, "docs_expert"):
            self.docs_expert.configure(
                wraplength=max(self._px(120), self._docs_width - self._px(24)))

    def _on_mapped(self, event):
        """После показа подгоняем панель под реальный размер родителя."""
        if event.widget is not self or self._size_fitted:
            return
        self._size_fitted = True
        self._adapt_size()

    def _adapt_size(self):
        try:
            parent_w = self.master.winfo_width()
            parent_h = self.master.winfo_height()
        except Exception:
            return
        if parent_w <= 1 or parent_h <= 1:
            return
        margin = 2 * self._px(20)
        width = max(320, min(self._panel_w, parent_w - margin))
        height = max(300, min(self._panel_h, parent_h - margin))
        if (width, height) == (self._panel_w, self._panel_h):
            return
        self._panel_w, self._panel_h = width, height
        self.configure(width=width, height=height)
        self._apply_docs_width()

    # ------------------------------------------------------------ поля и кнопки
    def _field(self, parent, width=None, textvariable=None):
        """Однострочное поле с рамкой: (контейнер, Entry)."""
        frame = tk.Frame(parent, bg=self.p["surface"], height=self._px(26),
                         highlightthickness=1, highlightbackground=self.p["border"])
        if width is not None:
            frame.configure(width=self._px(width))
        frame.pack_propagate(False)
        frame.grid_propagate(False)
        entry = tk.Entry(
            frame, textvariable=textvariable, bd=0, relief="flat",
            bg=self.p["surface"], fg=self.p["text"],
            insertbackground=self.p["text"], highlightthickness=0,
            font=self._font(10),
        )
        entry.pack(fill=tk.BOTH, expand=True, padx=self._px(7))
        self._focus_border(frame, entry)
        return frame, entry

    def _inn_field(self, parent, width=140, textvariable=None):
        """Поле ИНН: серая подпись «ИНН» внутри рамки, справа — ввод цифр."""
        frame = tk.Frame(parent, bg=self.p["surface"], height=self._px(26),
                         width=self._px(width), highlightthickness=1,
                         highlightbackground=self.p["border"])
        frame.pack_propagate(False)
        frame.grid_propagate(False)
        tk.Label(frame, text="ИНН", bg=self.p["surface"], fg=self.p["text_faint"],
                 font=self._font(8)).pack(side=tk.LEFT, padx=(self._px(8), 0))
        entry = tk.Entry(
            frame, textvariable=textvariable, bd=0, relief="flat",
            bg=self.p["surface"], fg=self.p["text"],
            insertbackground=self.p["text"], highlightthickness=0,
            font=self._font(10),
        )
        entry.pack(side=tk.LEFT, fill=tk.BOTH, expand=True,
                   padx=(self._px(4), self._px(6)))
        self._focus_border(frame, entry)
        return frame, entry

    def _text_field(self, parent, lines=2):
        """Многострочное поле: рамка снаружи, внутри — Text без своей рамки."""
        frame = tk.Frame(parent, bg=self.p["surface"], highlightthickness=1,
                         highlightbackground=self.p["border"])
        widget = tk.Text(
            frame, height=lines, width=1, wrap="word", bd=0, relief="flat",
            bg=self.p["surface"], fg=self.p["text"],
            insertbackground=self.p["text"], highlightthickness=0,
            font=self._font(9), padx=self._px(6), pady=self._px(3),
        )
        widget.pack(fill=tk.BOTH, expand=True)
        self._focus_border(frame, widget)
        return frame, widget

    def _select(self, parent, variable, values, command=None, width=None):
        """Выпадающий список в стиле панели: поле + аккуратный «▾»."""
        p = self.p
        frame = tk.Frame(parent, bg=p["surface"], height=self._px(26),
                         highlightthickness=1, highlightbackground=p["border"],
                         cursor="hand2")
        if width is not None:
            frame.configure(width=self._px(width))
        frame.pack_propagate(False)
        frame.grid_propagate(False)
        arrow = tk.Label(frame, text="▾", bg=p["surface"], fg=p["text_dim"],
                         font=self._font(11), padx=self._px(3))
        arrow.pack(side=tk.RIGHT, fill=tk.Y)
        label = tk.Label(frame, textvariable=variable, bg=p["surface"], fg=p["text"],
                         font=self._font(9), anchor="w", padx=self._px(5))
        label.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        menu = tk.Menu(frame, tearoff=0, bg=p["surface_alt"], fg=p["text"],
                       activebackground=p["accent"], activeforeground="#ffffff",
                       bd=0, relief="flat", activeborderwidth=0, font=self._font(9))

        def choose(value):
            variable.set(value)
            if command:
                command(value)

        for value in values or [""]:
            menu.add_command(label=value or "—", command=lambda v=value: choose(v))

        def open_menu(_event=None):
            try:
                menu.tk_popup(frame.winfo_rootx(),
                              frame.winfo_rooty() + frame.winfo_height())
            finally:
                menu.grab_release()

        def hover(state):
            frame.configure(highlightbackground=p["text_faint"] if state else p["border"])

        for widget in (frame, label, arrow):
            widget.bind("<Button-1>", open_menu)
            widget.bind("<Enter>", lambda _e: hover(True))
            widget.bind("<Leave>", lambda _e: hover(False))
        frame._dsh_menu = menu          # держим ссылку на меню
        return frame

    def _focus_border(self, frame, widget):
        widget.bind("<FocusIn>", lambda _e: frame.configure(
            highlightbackground=self.p["accent"]), add="+")
        widget.bind("<FocusOut>", lambda _e: frame.configure(
            highlightbackground=self.p["border"]), add="+")

    def _scrollbar(self, parent, command, width=8):
        """Полоса прокрутки в палитре панели (см. PanelScrollbar)."""
        return _PanelScrollbar(parent, self.p, command, width=self._px(width))

    def _bar_button(self, parent, text, command, primary=False):
        """Кнопка нижней строки в контейнере фиксированной высоты."""
        height = self._px(34)
        box = tk.Frame(parent, bg=self.p["surface"], height=height)
        box.pack_propagate(False)
        if primary and GradientButton is not None:
            button = GradientButton(box, self.p, text=text, icon=None,
                                    height=height, command=command)
        else:
            button = tk.Button(
                box, text=text, command=command, bd=0, relief="flat",
                cursor="hand2", bg=self.p["surface_alt"], fg=self.p["text"],
                activebackground=self.p["surface_hi"], activeforeground=self.p["text"],
                font=self._font(9), padx=self._px(14), pady=0,
                highlightthickness=0, takefocus=0,
            )
        button.pack(fill=tk.BOTH, expand=True)
        box.configure(width=button.winfo_reqwidth())
        return box, button

    # ------------------------------------------------------------ placeholder
    def _set_placeholder(self, widget, hint):
        widget._dsh_placeholder = {"hint": hint, "on": False}
        self._restore_placeholder(widget)
        widget.bind("<FocusIn>", lambda _e: self._clear_placeholder(widget), add="+")
        widget.bind("<FocusOut>", lambda _e: self._restore_placeholder(widget), add="+")

    def _clear_placeholder(self, widget):
        state = getattr(widget, "_dsh_placeholder", None)
        if state and state["on"]:
            widget.delete("1.0", "end")
            widget.configure(fg=self.p["text"])
            state["on"] = False

    def _restore_placeholder(self, widget):
        state = getattr(widget, "_dsh_placeholder", None)
        if state is None:
            return
        if widget.get("1.0", "end-1c").strip():
            return
        widget.delete("1.0", "end")
        widget.insert("1.0", state["hint"])
        widget.configure(fg=self.p["text_faint"])
        state["on"] = True

    def _set_text(self, widget, value):
        """Записать текст, не путая его с placeholder-подсказкой."""
        state = getattr(widget, "_dsh_placeholder", None)
        if state is not None:
            state["on"] = False
        widget.delete("1.0", "end")
        widget.configure(fg=self.p["text"])
        if value:
            widget.insert("1.0", value)
        elif state is not None:
            self._restore_placeholder(widget)

    def _text_value(self, widget):
        state = getattr(widget, "_dsh_placeholder", None)
        if state is not None and state["on"]:
            return ""
        return widget.get("1.0", "end-1c")

    def _validate_price(self, proposed):
        """В поле стоимости — только цифры и пробелы-разделители."""
        return all(ch.isdigit() or ch in " \u00a0" for ch in proposed)

    # ------------------------------------------------------------ каркас панели
    def _build(self):
        p = self.p
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        head = tk.Frame(self, bg=p["surface"], height=self._px(54))
        head.grid(row=0, column=0, sticky="ew", padx=self._px(18),
                  pady=(self._px(10), 0))
        head.grid_propagate(False)
        head.grid_columnconfigure(1, weight=1)

        back = self._button(head, "←  Назад", self._back)
        back.grid(row=0, column=0, sticky="w")

        title_box = tk.Frame(head, bg=p["surface"])
        title_box.grid(row=0, column=1, sticky="w", padx=(self._px(12), 0))
        self.title_label = tk.Label(
            title_box,
            text="Коммерческое предложение" if self.kind == "kp" else "Договор",
            bg=p["surface"], fg=p["text"], font=self._font(16, True),
        )
        self.title_label.pack(anchor="w")
        self.subtitle = tk.Label(
            title_box,
            text=("Шапка, стоимость, эксперты и выгрузка в Word / PDF"
                  if self.kind == "kp" else
                  "Разделы 1–7, стоимость, эксперты и выгрузка в Word / PDF"),
            bg=p["surface"], fg=p["text_dim"], font=self._font(8),
        )
        self.subtitle.pack(anchor="w")

        org_box = tk.Frame(head, bg=p["surface"])
        org_box.grid(row=0, column=2, sticky="e")
        tk.Label(org_box, text="ОРГАНИЗАЦИЯ", bg=p["surface"], fg=p["text_faint"],
                 font=self._font(8, True)).pack(anchor="e", pady=(0, self._px(3)))
        seg = tk.Frame(org_box, bg=p["border"])
        seg.pack()
        self._org_buttons = {}
        for index, (key, label) in enumerate((("ooo", "ООО"), ("ano", "АНО"), ("ip", "ИП"))):
            button = tk.Button(
                seg, text=label, command=lambda k=key: self._set_org(k),
                bd=0, relief="flat", cursor="hand2", font=self._font(9, True),
                padx=self._px(14), pady=self._px(5), highlightthickness=0,
                takefocus=0,
            )
            button.pack(side=tk.LEFT, padx=(0 if index == 0 else 1, 0))
            self._org_buttons[key] = button

        tk.Frame(self, bg=p["border"], height=1).grid(
            row=1, column=0, sticky="ew", padx=self._px(18), pady=(self._px(8), 0))

        body = tk.Frame(self, bg=p["surface"])
        body.grid(row=2, column=0, sticky="nsew", padx=self._px(18),
                  pady=(self._px(8), 0))
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)

        self.form = tk.Frame(body, bg=p["surface_alt"], highlightthickness=1,
                             highlightbackground=p["border"])
        self.form.grid(row=0, column=0, sticky="nsew")
        self.form.grid_columnconfigure(0, weight=1)
        self.form.grid_rowconfigure(0, weight=1)
        self._build_form()

        self.docs = tk.Frame(body, bg=p["surface_alt"], width=self._docs_width,
                             highlightthickness=1,
                             highlightbackground=p["border"])
        self.docs.grid(row=0, column=1, sticky="nsew", padx=(self._px(12), 0))
        self.docs.grid_propagate(False)
        self.docs.grid_columnconfigure(0, weight=1)
        self.docs.grid_rowconfigure(1, weight=0)
        self._build_docs()

        bar = tk.Frame(self, bg=p["surface"], height=self._px(36))
        bar.grid(row=3, column=0, sticky="ew", padx=self._px(18),
                 pady=(self._px(8), self._px(10)))
        bar.grid_propagate(False)
        bar.grid_columnconfigure(0, weight=1)
        self._status_full = "Готово к работе"
        self._status_error = False
        self.status = tk.Label(
            bar, text=self._status_full, bg=p["surface"], fg=p["text_dim"],
            font=self._font(9), anchor="w", justify="left",
        )
        self.status.grid(row=0, column=0, sticky="ew")
        self.status.bind("<Configure>", lambda _e: self._apply_status())
        import tkinter.font as tkfont  # noqa: PLC0415 — нужен только для замера
        self._status_font = tkfont.Font(font=self._font(9))

        preview_box, self.btn_preview = self._bar_button(
            bar, "Предпросмотр", self._preview)
        preview_box.grid(row=0, column=1, padx=(self._px(8), 0), sticky="e")
        word_box, self.btn_word = self._bar_button(
            bar, "Скачать Word", self._save_word, primary=True)
        word_box.grid(row=0, column=2, padx=(self._px(8), 0), sticky="e")
        pdf_box, self.btn_pdf = self._bar_button(bar, "Скачать PDF", self._save_pdf)
        pdf_box.grid(row=0, column=3, padx=(self._px(8), 0), sticky="e")

    # ------------------------------------------------------------ форма
    def _build_form(self):
        p = self.p
        holder = tk.Frame(self.form, bg=p["surface_alt"])
        holder.grid(row=0, column=0, sticky="nsew")
        holder.grid_columnconfigure(0, weight=1)
        holder.grid_rowconfigure(0, weight=1)

        self.form_canvas = tk.Canvas(holder, bg=p["surface_alt"],
                                     highlightthickness=0, bd=0)
        self.form_scroll = self._scrollbar(holder, self.form_canvas.yview)
        self.form_canvas.configure(yscrollcommand=self._on_form_yscroll)
        self.form_canvas.grid(row=0, column=0, sticky="nsew")
        self.form_inner = tk.Frame(self.form_canvas, bg=p["surface_alt"])
        self._form_window = self.form_canvas.create_window(
            (self._px(12), self._px(6)), window=self.form_inner, anchor="nw")
        self._form_scroll_shown = False
        self.form_inner.bind("<Configure>", self._on_form_inner_configure, add="+")
        self.form_canvas.bind("<Configure>", self._on_form_canvas_configure, add="+")
        if enable_mousewheel is not None:
            enable_mousewheel(self.form_canvas)
            enable_mousewheel(self.form_inner)
        self._wrap_labels = []
        self._fill_form()
        self._bind_form_wheel(self.form_inner)

    def _bind_form_wheel(self, widget):
        """Колесо над полями тоже прокручивает форму (когда есть что крутить)."""
        skip = tuple(
            item for item in (
                getattr(self, "expert_list", None),
                getattr(self, "questions_text", None),
                getattr(self, "details_text", None),
                getattr(self, "addr_text", None),
            ) if item is not None
        )
        for child in widget.winfo_children():
            if child in skip:
                continue
            child.bind("<MouseWheel>", self._on_form_wheel, add="+")
            self._bind_form_wheel(child)

    def _on_form_wheel(self, event):
        if not self._form_scroll_shown or not event.delta:
            return None
        self.form_canvas.yview_scroll(int(-event.delta / 120), "units")
        return "break"

    def _fill_form(self):
        p, inner = self.p, self.form_inner
        gap, row_gap = self._px(8), self._px(4)
        top = self._px(4)
        inner.grid_columnconfigure(0, minsize=self._px(102))
        inner.grid_columnconfigure(1, weight=1)
        row = 0

        # организация
        self.firm_info = self._label(inner, "", size=8, color=p["text_faint"],
                                     anchor="nw", justify="left")
        self.firm_info.grid(row=row, column=0, columnspan=2, sticky="ew",
                            pady=(0, gap))
        self._wrap_labels.append(self.firm_info)
        row += 1

        # номер и дата
        self._label(inner, "Исх. №" if self.kind == "kp" else "Договор №").grid(
            row=row, column=0, sticky="w")
        meta = tk.Frame(inner, bg=p["surface_alt"])
        meta.grid(row=row, column=1, sticky="ew", pady=(0, row_gap))
        meta.grid_columnconfigure(0, weight=1)
        self.out_no_var = tk.StringVar(value="")
        out_box, self.out_no_entry = self._field(meta, textvariable=self.out_no_var)
        out_box.grid(row=0, column=0, sticky="ew")
        self._label(meta, "от").grid(row=0, column=1,
                                    padx=(self._px(8), self._px(4)), sticky="e")
        self.date_var = tk.StringVar(value=format_date_dot(date.today()))
        date_box, self.date_entry = self._field(
            meta, width=96, textvariable=self.date_var)
        date_box.grid(row=0, column=2, sticky="ew")
        row += 1

        # адресат и ИНН — одна линия: подпись | наименование | ИНН
        self._label(inner, "Кому" if self.kind == "kp" else "Заказчик").grid(
            row=row, column=0, sticky="nw", pady=(top, 0))
        addr = tk.Frame(inner, bg=p["surface_alt"])
        addr.grid(row=row, column=1, sticky="ew", pady=(0, gap))
        addr_box, self.addr_text = self._text_field(addr, lines=2)
        addr_box.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.inn_var = tk.StringVar(value="")
        inn_box, self.inn_entry = self._inn_field(
            addr, width=140, textvariable=self.inn_var)
        inn_box.pack(side=tk.LEFT, anchor="n", padx=(self._px(8), 0))
        row += 1

        if self.kind == "kp":
            row = self._fill_area_row(inner, row, row_gap)
            row = self._fill_object_row(inner, row, row_gap)
            row = self._fill_questions_row(inner, row, gap, top)
        else:
            row = self._fill_worktype_row(inner, row, row_gap)
            row = self._fill_object_row(inner, row, row_gap)
            row = self._fill_passport_row(inner, row, gap, top)

        row = self._fill_money_row(inner, row, row_gap)
        row = self._fill_term_row(inner, row, gap)
        self._fill_experts_row(inner, row, top)

    def _fill_area_row(self, parent, row, row_gap):
        self._label(parent, "Вид экспертизы").grid(row=row, column=0, sticky="w")
        preferred = next(
            (label for code, label in self._area_options if code == "16.1"),
            self._area_options[0][1] if self._area_options else "",
        )
        self.area_var = tk.StringVar(value=preferred)
        self.area_menu = self._select(
            parent, self.area_var, [label for _code, label in self._area_options],
            command=lambda _v: self._on_area())
        self.area_menu.grid(row=row, column=1, sticky="ew", pady=(0, row_gap))
        return row + 1

    def _fill_worktype_row(self, parent, row, row_gap):
        self._label(parent, "Вид работ").grid(row=row, column=0, sticky="w")
        line = tk.Frame(parent, bg=self.p["surface_alt"])
        line.grid(row=row, column=1, sticky="ew", pady=(0, row_gap))
        line.grid_columnconfigure(2, weight=1)
        self.work_type_var = tk.StringVar(value="экспертиза")
        self.work_type_menu = self._select(
            line, self.work_type_var, ["экспертиза", "рецензия", "исследование"],
            width=110)
        self.work_type_menu.grid(row=0, column=0, sticky="w")
        self._label(line, "оплата").grid(
            row=0, column=1, padx=(self._px(8), self._px(8)), sticky="w")
        self.payment_var = tk.StringVar(value=PAYMENT_MODES[0][1])
        self.payment_menu = self._select(
            line, self.payment_var, [label for _code, label in PAYMENT_MODES])
        self.payment_menu.grid(row=0, column=2, sticky="ew")
        # вид экспертизы в договоре не выводится, но нужен для фильтра
        preferred = next(
            (label for code, label in self._area_options if code == "16.1"),
            self._area_options[0][1] if self._area_options else "",
        )
        self.area_var = tk.StringVar(value=preferred)
        return row + 1

    def _fill_object_row(self, parent, row, row_gap):
        self._label(parent, "Объект").grid(row=row, column=0, sticky="w")
        self.object_var = tk.StringVar(value="")
        box, self.object_entry = self._field(parent, textvariable=self.object_var)
        box.grid(row=row, column=1, sticky="ew", pady=(0, row_gap))
        return row + 1

    def _fill_questions_row(self, parent, row, gap, top):
        self._label(parent, "Вопросы").grid(row=row, column=0, sticky="nw",
                                           pady=(top, 0))
        box, self.questions_text = self._text_field(parent, lines=3)
        box.grid(row=row, column=1, sticky="ew", pady=(0, gap))
        self._set_placeholder(self.questions_text,
                              "каждый вопрос — с новой строки")
        return row + 1

    def _fill_passport_row(self, parent, row, gap, top):
        self._label(parent, "Паспорт").grid(row=row, column=0, sticky="nw",
                                           pady=(top, 0))
        box, self.details_text = self._text_field(parent, lines=2)
        box.grid(row=row, column=1, sticky="ew", pady=(0, gap))
        self._set_placeholder(
            self.details_text, "1-я строка — паспорт, 2-я — адрес заказчика")
        return row + 1

    def _fill_money_row(self, parent, row, row_gap):
        self._label(parent, "Стоимость").grid(row=row, column=0, sticky="w")
        line = tk.Frame(parent, bg=self.p["surface_alt"])
        line.grid(row=row, column=1, sticky="ew", pady=(0, row_gap))
        self.price_var = tk.StringVar(value="")
        self._price_vcmd = (self.register(self._validate_price), "%P")
        box, self.price_entry = self._field(
            line, width=90, textvariable=self.price_var)
        self.price_entry.configure(validate="key", validatecommand=self._price_vcmd)
        self.price_entry.bind("<KeyRelease>", lambda _e: self._update_words())
        box.pack(side=tk.LEFT)
        # «руб.» вместо «₽»: знак рубля есть не во всех сборках Windows и в
        # мелком кегле читается как «Р».
        self._label(line, "руб.", size=10, color=self.p["text_dim"]).pack(
            side=tk.LEFT, padx=(self._px(6), self._px(8)))
        self.words_label = self._label(
            line, "—", size=8, color=self.p["text_faint"], anchor="w")
        self.words_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        return row + 1

    def _fill_term_row(self, parent, row, gap):
        self._label(parent, "Срок").grid(row=row, column=0, sticky="w")
        line = tk.Frame(parent, bg=self.p["surface_alt"])
        line.grid(row=row, column=1, sticky="ew", pady=(0, gap))
        line.grid_columnconfigure(2, weight=1)
        self.term_var = tk.StringVar(value="10-15")
        box, self.term_entry = self._field(
            line, width=84, textvariable=self.term_var)
        box.grid(row=0, column=0, sticky="w")
        self._label(line, "раб. дней").grid(
            row=0, column=1, padx=(self._px(6), self._px(8)), sticky="w")
        self.condition_var = tk.StringVar(value=CONDITIONS[0][1])
        self.condition_menu = self._select(
            line, self.condition_var, [label for _code, label in CONDITIONS])
        self.condition_menu.grid(row=0, column=2, sticky="ew")
        return row + 1

    def _fill_experts_row(self, parent, row, top):
        self._label(parent, "Эксперт").grid(row=row, column=0, sticky="nw",
                                          pady=(top, 0))
        box = tk.Frame(parent, bg=self.p["surface_alt"])
        box.grid(row=row, column=1, sticky="ew")
        box.grid_columnconfigure(0, weight=1)
        self.expert_list = tk.Listbox(
            box, height=6, selectmode=tk.EXTENDED, bd=0, relief="flat",
            bg=self.p["surface"], fg=self.p["text"],
            selectbackground=self.p["accent"], selectforeground="#ffffff",
            font=self._font(9), highlightthickness=1,
            highlightbackground=self.p["border"], activestyle="none",
        )
        self.expert_list.grid(row=0, column=0, sticky="nsew")
        scroll = self._scrollbar(box, self.expert_list.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.expert_list.configure(yscrollcommand=scroll.set)
        self.expert_list.bind("<<ListboxSelect>>", lambda _e: self._on_expert())

    # ------------------------------------------------------------ прокрутка формы
    def _on_form_inner_configure(self, _event=None):
        self.form_canvas.configure(scrollregion=self.form_canvas.bbox("all"))
        self._sync_form_scroll()

    def _on_form_canvas_configure(self, event):
        width = max(1, event.width - 2 * self._px(12))
        self.form_canvas.itemconfigure(self._form_window, width=width)
        self.form_canvas.configure(scrollregion=self.form_canvas.bbox("all"))
        for label in getattr(self, "_wrap_labels", ()):
            label.configure(wraplength=max(self._px(160), width))
        self._sync_form_scroll()

    def _on_form_yscroll(self, first, last):
        self.form_scroll.set(first, last)

    def _sync_form_scroll(self):
        """Полоса прокрутки появляется только если контент не влезает."""
        if getattr(self, "_closed", False):
            return
        try:
            need = (self.form_inner.winfo_reqheight() + self._px(12)
                    > self.form_canvas.winfo_height() + 1)
        except tk.TclError:
            return
        if need == self._form_scroll_shown:
            return
        self._form_scroll_shown = need
        if need:
            self.form_scroll.grid(row=0, column=1, sticky="ns")
        else:
            self.form_scroll.grid_remove()

    # ------------------------------------------------------------ правая колонка
    def _build_docs(self):
        p = self.p
        self._docs_head = head = tk.Frame(self.docs, bg=p["surface_alt"])
        head.grid(row=0, column=0, sticky="ew", padx=self._px(10),
                  pady=(self._px(8), self._px(2)))
        tk.Label(head, text="ДОКУМЕНТЫ ЭКСПЕРТА", bg=p["surface_alt"],
                 fg=p["text_faint"], font=self._font(8, True)).pack(anchor="w")
        self.docs_expert = tk.Label(
            head, text="Выберите эксперта", bg=p["surface_alt"], fg=p["text"],
            font=self._font(10, True), anchor="w", justify="left",
            wraplength=self._docs_width - self._px(24),
        )
        self.docs_expert.pack(fill=tk.X, pady=(self._px(2), 0))

        wrap = tk.Frame(self.docs, bg=p["surface_alt"])
        wrap.grid(row=1, column=0, sticky="nsew", padx=self._px(6),
                  pady=(self._px(2), 0))
        wrap.grid_columnconfigure(0, weight=1)
        wrap.grid_rowconfigure(0, weight=1)
        self.docs_canvas = tk.Canvas(wrap, bg=p["surface_alt"], highlightthickness=0)
        scroll = self._scrollbar(wrap, self.docs_canvas.yview)
        self.docs_canvas.configure(yscrollcommand=scroll.set)
        self.docs_canvas.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.docs_inner = tk.Frame(self.docs_canvas, bg=p["surface_alt"])
        self._docs_window = self.docs_canvas.create_window(
            (0, 0), window=self.docs_inner, anchor="nw")
        self.docs_inner.bind("<Configure>", self._on_docs_inner_configure, add="+")
        self.docs_canvas.bind("<Configure>", self._on_docs_canvas_configure, add="+")
        if enable_mousewheel is not None:
            enable_mousewheel(self.docs_canvas)
        self._build_templates()
        self._render_docs()

    def _on_docs_inner_configure(self, _event=None):
        self._schedule_docs_fit()

    def _on_docs_canvas_configure(self, event):
        self.docs_canvas.itemconfigure(self._docs_window, width=event.width)
        self._schedule_docs_fit()

    def _on_docs_wheel(self, event):
        if event.delta:
            self.docs_canvas.yview_scroll(int(-event.delta / 120), "units")
        return "break"

    def _schedule_docs_fit(self):
        if getattr(self, "_docs_fit_pending", False) or self._closed:
            return
        self._docs_fit_pending = True
        self.after_idle(self._run_docs_fit)

    def _run_docs_fit(self):
        self._docs_fit_pending = False
        self._fit_docs_viewport()

    @staticmethod
    def _grid_pady(widget):
        pady = widget.grid_info().get("pady", 0)
        if isinstance(pady, (tuple, list)):
            return sum(int(value) for value in pady)
        return 2 * int(pady)

    def _fit_docs_viewport(self):
        """Показать в документах целое число рядов, без половинок у края."""
        if not hasattr(self, "docs_canvas") or self._closed:
            return
        if not self.docs_canvas.winfo_ismapped():
            return
        tiles = [widget for widget in self.docs_inner.winfo_children()
                 if widget.winfo_manager() == "grid"]
        if not tiles:
            return
        rows: dict = {}
        for tile in tiles:
            rows.setdefault(int(tile.grid_info()["row"]), []).append(tile)
        starts, bottoms = {}, {}
        for number, group in rows.items():
            starts[number] = min(tile.winfo_y() for tile in group)
            bottoms[number] = (max(tile.winfo_y() + tile.winfo_height()
                                  for tile in group) + self._px(3))
        order = sorted(rows)
        total_bottom = max(bottoms.values())
        column = self.docs.winfo_height()
        rail_height = self._docs_rail.winfo_reqheight()
        chrome = (self._grid_pady(self._docs_head)
                  + self._grid_pady(self.docs_canvas.master)
                  + self._grid_pady(self._docs_rail))
        available = column - self._docs_head.winfo_height() - rail_height - chrome
        if available <= self._px(40):
            return
        max_rows = 2 if self._scale < 1.4 else 3
        chosen, height = 0, 0
        for number in order:
            if chosen >= max_rows:
                break
            if chosen and bottoms[number] > available:
                break
            chosen += 1
            height = bottoms[number]
        if chosen == 0:
            return
        if chosen < len(order):
            height = starts[order[chosen]]
        if int(self.docs_canvas.cget("height") or 0) != height:
            self.docs_canvas.configure(height=height)
        # если под шаблоны осталось немного места — растягиваем плитки,
        # а не оставляем полосу пустоты; при большом запасе не растягиваем
        leftover = column - self._docs_head.winfo_height() - height - rail_height - chrome
        stretch = (len(self._templates) > 4
                   and 0 < leftover <= self._px(120))
        self.docs.grid_rowconfigure(1, weight=0)
        self.docs.grid_rowconfigure(2, weight=1 if stretch else 0)
        if hasattr(self, "_tpl_grid"):
            for number in range(self._tpl_rows):
                self._tpl_grid.grid_rowconfigure(number, weight=1 if stretch else 0)
        self.docs_canvas.configure(scrollregion=(0, 0,
                                                 max(1, self.docs_canvas.winfo_width()),
                                                 total_bottom))

    def _build_templates(self):
        """Шаблоны — кликабельные плитки под документами эксперта."""
        p = self.p
        self._docs_rail = rail = tk.Frame(self.docs, bg=p["surface_alt"])
        rail.grid(row=2, column=0, sticky="nsew", padx=self._px(10),
                  pady=(self._px(6), self._px(8)))
        rail.grid_columnconfigure(0, weight=1)
        rail.grid_rowconfigure(2, weight=1)
        separator = tk.Frame(rail, bg=p["border"], height=1)
        separator.grid(row=0, column=0, sticky="ew", pady=(0, self._px(6)))
        tk.Label(rail, text="ШАБЛОНЫ", bg=p["surface_alt"], fg=p["text_faint"],
                 font=self._font(8, True)).grid(
                     row=1, column=0, sticky="w", pady=(0, self._px(4)))
        self._tpl_grid = grid = tk.Frame(rail, bg=p["surface_alt"])
        grid.grid(row=2, column=0, sticky="nsew")
        columns = 4 if len(self._templates) > 4 else max(2, len(self._templates))
        for column in range(columns):
            grid.grid_columnconfigure(column, weight=1, uniform="tpl")
        self._tpl_rows = max(1, (len(self._templates) + columns - 1) // columns)
        if columns >= 4:
            font_size = 7 if self._scale <= 1.05 else 6
        else:
            font_size = 8 if self._scale <= 1.05 else 7
        for index, item in enumerate(self._templates):
            button = tk.Button(
                grid, text=item["card"], command=lambda t=item: self._apply_template(t),
                bd=0, relief="flat", cursor="hand2", bg=p["surface"],
                fg=p["text_dim"], activebackground=p["accent_soft"],
                activeforeground=p["text"], font=self._font(font_size),
                padx=self._px(1), pady=self._px(3), highlightthickness=1,
                highlightbackground=p["border"], takefocus=0,
            )
            button.grid(row=index // columns, column=index % columns, sticky="nsew",
                        padx=self._px(1), pady=self._px(1))
            button.bind("<Enter>", lambda _e, b=button: b.configure(
                bg=p["surface_hi"], fg=p["text"]))
            button.bind("<Leave>", lambda _e, b=button: b.configure(
                bg=p["surface"], fg=p["text_dim"]))
        if len(self._templates) <= 4:
            tk.Label(
                rail, text="Шаблоны заполняют вид работ, объект, срок и стоимость.",
                bg=p["surface_alt"], fg=p["text_faint"], font=self._font(8),
                anchor="w", justify="left",
                wraplength=max(self._px(140), self._docs_width - self._px(24)),
            ).grid(row=3, column=0, sticky="ew", pady=(self._px(4), 0))

    # ------------------------------------------------------------------ старт
    def start(self):
        """Инициализировать значения (вызывает hub после установки панели)."""
        if self._started:
            return
        self._started = True
        self._set_org("ano")
        self._on_area()
        self._update_words()
        self._render_docs()

    def load_demo(self):
        """Заполнить панель примером — используется для скриншота."""
        self.start()
        if self.kind == "kp":
            template = self._templates[0] if self._templates else None
            if template:
                self._apply_template(template)
            self._select_expert_keys(["щавелев"])
            self.out_no_var.set("1714")
            self._set_text(self.addr_text, "Соломиной Ангелине Владимировне")
            self._update_words()
        else:
            self.out_no_var.set("0870К-2026")
            self._set_text(self.addr_text, "Головкин Артём Сергеевич")
            self.inn_var.set("")
            self.price_var.set("80 000")
            self.term_var.set("10-15")
            self.object_var.set("объекта экспертизы, указанного в Заявке Заказчика")
            self._set_text(
                self.details_text,
                "27 24 085618, выдан УМВД России по Калининградской области\n"
                "г. Калининград, ул. 9 Апреля, д. 50, кв. 15",
            )
            self._update_words()

    # ------------------------------------------------------------------ организация
    def _firm(self):
        from .models import get_firm
        return get_firm(self._firm_key)

    def _set_org(self, key):
        self._firm_key = key
        firm = self._firm()
        for org_key, button in self._org_buttons.items():
            selected = org_key == key
            button.configure(
                bg=self.p["accent"] if selected else self.p["surface_alt"],
                fg="#ffffff" if selected else self.p["text_dim"],
                activebackground=self.p["accent_hi"] if selected else self.p["surface_hi"],
                activeforeground="#ffffff" if selected else self.p["text"],
            )
        self.firm_info.configure(
            text=f"{firm.short_name}\n{firm.legal_line}  ·  {firm.contacts_line}",
            fg=self.p["text_dim"],
        )

    # ------------------------------------------------------------------ поля
    def _area_code(self):
        return self._area_by_label.get(self.area_var.get(), "")

    def _on_area(self):
        code = self._area_code()
        self._proposal_work_type = "экспертиза"
        selected = set(self._selected_expert_keys())
        self.expert_list.delete(0, "end")
        self._experts_shown = experts_for_area(code)
        for expert in self._experts_shown:
            self.expert_list.insert(
                "end", f"{expert.name}  ·  {len(expert.documents)} док.")
        for index, expert in enumerate(self._experts_shown):
            if expert.key in selected:
                self.expert_list.selection_set(index)
        if not self.expert_list.curselection() and self._experts_shown:
            self.expert_list.selection_set(0)
        selection = self.expert_list.curselection()
        if selection:
            self.expert_list.activate(selection[0])
            self.expert_list.see(selection[0])
        self._on_expert()
        self._update_words()

    def _selected_expert_keys(self):
        if not hasattr(self, "expert_list"):
            return []
        return [
            self._experts_shown[index].key
            for index in self.expert_list.curselection()
            if 0 <= index < len(self._experts_shown)
        ]

    def _selected_experts(self):
        return [
            self._experts_shown[index]
            for index in self.expert_list.curselection()
            if 0 <= index < len(self._experts_shown)
        ]

    def _select_expert_keys(self, keys):
        """Выделить экспертов по id (для шаблона и демонстрации)."""
        if not hasattr(self, "expert_list"):
            return
        wanted = set(keys or ())
        self.expert_list.selection_clear(0, "end")
        for index, expert in enumerate(self._experts_shown):
            if expert.key in wanted:
                self.expert_list.selection_set(index)
        if not self.expert_list.curselection() and self._experts_shown:
            self.expert_list.selection_set(0)
        selection = self.expert_list.curselection()
        if selection:
            self.expert_list.activate(selection[0])
            self.expert_list.see(selection[0])
        self._on_expert()

    def _on_expert(self):
        experts = self._selected_experts()
        if experts:
            self.docs_expert.configure(text=experts[0].name)
        else:
            self.docs_expert.configure(text="Выберите эксперта")
        self._render_docs()

    def _terms(self):
        for code, label in CONDITIONS:
            if label == self.condition_var.get():
                return code
        return ""

    def _price(self):
        text = self.price_var.get().replace("\u00a0", "").replace(" ", "").replace(",", ".")
        try:
            return float(text)
        except ValueError:
            return 0.0

    def _update_words(self):
        value = self._price()
        if value <= 0:
            self.words_label.configure(text="—", fg=self.p["text_faint"])
            return
        try:
            self.words_label.configure(
                text=f"{money.amount_words(value)} {money.rubles_word(int(value))}",
                fg=self.p["text_dim"],
            )
        except ValueError:
            self.words_label.configure(text="—", fg=self.p["text_faint"])

    def _apply_template(self, template):
        data = fill_template(template, self._firm())
        if self.kind == "kp":
            label = next(
                (label for code, label in self._area_options if code == data["area"]), None)
            if label:
                self.area_var.set(label)
                self._on_area()
            self.object_var.set(data["object_name"])
            self._set_text(self.questions_text, "\n".join(data["questions"]))
            self.term_var.set(data["term_range"])
            self._term_phrase = data["term_phrase"]
            condition = data["term_condition"]
            for code, cond_label in CONDITIONS:
                if code == condition:
                    self.condition_var.set(cond_label)
                    break
        else:
            self.work_type_var.set(data["work_type"])
            self.object_var.set(data["object_name"])
            self.term_var.set((data["term_work"] or "").split()[0] if data["term_work"] else "")
        if self.kind == "kp":
            self._proposal_work_type = data.get("work_type", "экспертиза")
        self.price_var.set(money.format_digits(data["price"], nbsp=False))
        self._update_words()
        self._set_status(f"Шаблон «{data['title']}» применён")

    # ------------------------------------------------------------------ модели
    def _addressee_lines(self):
        lines = [
            line.strip()
            for line in self._text_value(self.addr_text).splitlines()
            if line.strip()
        ]
        inn = self.inn_var.get().strip()
        if inn and not any(inn in line for line in lines):
            lines.append(f"ИНН {inn}")
        return lines

    def _make_proposal(self) -> Proposal:
        questions = [
            line.strip()
            for line in self._text_value(self.questions_text).splitlines()
            if line.strip()
        ]
        return Proposal(
            firm=self._firm(),
            out_no=self.out_no_var.get().strip(),
            out_date=parse_date(self.date_var.get(), date.today()),
            addressee_lines=self._addressee_lines(),
            exam_area=self._area_code(),
            work_type=self._proposal_work_type,
            object_name=self.object_var.get().strip(),
            questions=questions,
            price=self._price(),
            term_phrase=self._term_phrase,
            term_range=self.term_var.get().strip(),
            term_condition=self._terms(),
            experts=self._selected_experts(),
        )

    def _make_contract(self) -> Contract:
        work_type = self.work_type_var.get().strip() or "экспертиза"
        payment = "50/50" if self.payment_var.get() == "50 % + 50 %" else "100"
        term = self.term_var.get().strip()
        raw_lines = [
            line.strip()
            for line in self._text_value(self.addr_text).splitlines()
            if line.strip()
        ]
        details = [
            line.strip()
            for line in self._text_value(self.details_text).splitlines()
            if line.strip()
        ]
        customer = Customer.from_lines(raw_lines, self.inn_var.get().strip())
        if details:
            customer.passport = details[0]
        if len(details) > 1:
            customer.address = details[1]
        return Contract(
            firm=self._firm(),
            contract_no=self.out_no_var.get().strip(),
            contract_date=parse_date(self.date_var.get(), date.today()),
            customers=[customer],
            work_type=work_type,
            price=self._price(),
            payment_mode=payment,
            term_work=f"{term} рабочих дней" if term else "",
            object_name=self.object_var.get().strip(),
        )

    def _validate(self, model) -> bool:
        errors = model.validate()
        if errors:
            self._set_status("Проверьте поля: " + "; ".join(errors), error=True)
            return False
        return True

    # ------------------------------------------------------------------ действия
    def _preview(self):
        try:
            model = self._make_proposal() if self.kind == "kp" else self._make_contract()
            text = proposal_preview_text(model) if self.kind == "kp" else contract_preview_text(model)
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"Не удалось собрать предпросмотр: {exc}", error=True)
            return
        self._preview_window(
            "Предпросмотр КП" if self.kind == "kp" else "Предпросмотр договора", text)

    def _preview_window(self, title, text):
        p = self.p
        win = tk.Toplevel(self)
        win.title(title)
        win.geometry("760x650")
        win.configure(bg=p["surface"])
        win.transient(self.winfo_toplevel())
        frame = tk.Frame(win, bg=p["surface"])
        frame.pack(fill=tk.BOTH, expand=True, padx=14, pady=12)
        tk.Label(frame, text=title, bg=p["surface"], fg=p["text"],
                 font=self._font(13, True), anchor="w").pack(fill=tk.X, pady=(0, 6))
        body = tk.Frame(frame, bg=p["surface"])
        body.pack(fill=tk.BOTH, expand=True)
        text_widget = tk.Text(
            body, wrap="word", bd=0, relief="flat", bg=p["surface_alt"],
            fg=p["text"], insertbackground=p["text"], font=("Times New Roman", 11),
            padx=12, pady=10, highlightthickness=1,
            highlightbackground=p["border"],
        )
        scroll = self._scrollbar(body, text_widget.yview, width=10)
        text_widget.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        text_widget.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        text_widget.insert("1.0", text)
        text_widget.configure(state="disabled")
        self._doc_windows.append(win)

    def _save_word(self):
        if self._busy:
            return
        from tkinter import filedialog
        model = self._make_proposal() if self.kind == "kp" else self._make_contract()
        if not self._validate(model):
            return
        initial = model.default_filename()
        path = filedialog.asksaveasfilename(
            parent=self, title="Сохранить Word", defaultextension=".docx",
            initialfile=initial, filetypes=[("Документ Word", "*.docx")],
        )
        if not path:
            return
        builder = build_proposal_docx if self.kind == "kp" else build_contract_docx

        def work():
            builder(model, path)
            return f"Word сохранён: {Path(path).name}"

        self._run_task("Собираем документ Word…", work)

    def _save_pdf(self):
        if self._busy:
            return
        from tkinter import filedialog, messagebox
        from .pdf_export import docx_to_pdf, word_available

        if not word_available():
            self._set_status(
                "PDF недоступен: Microsoft Word не найден. Сохраните документ в Word.",
                error=True,
            )
            try:
                messagebox.showinfo(
                    "PDF недоступен",
                    "Microsoft Word не найден.\n\n"
                    "Сохраните документ в Word (.docx) — его можно открыть "
                    "и распечатать в любой программе.",
                    parent=self,
                )
            except Exception:
                pass
            return
        model = self._make_proposal() if self.kind == "kp" else self._make_contract()
        if not self._validate(model):
            return
        initial = model.default_filename().replace(".docx", ".pdf")
        path = filedialog.asksaveasfilename(
            parent=self, title="Сохранить PDF", defaultextension=".pdf",
            initialfile=initial, filetypes=[("Документ PDF", "*.pdf")],
        )
        if not path:
            return
        builder = build_proposal_docx if self.kind == "kp" else build_contract_docx

        def work():
            with tempfile.TemporaryDirectory(prefix="photoenjoyer_doc_") as tmp:
                docx_path = Path(tmp) / "document.docx"
                builder(model, docx_path)
                docx_to_pdf(docx_path, path)
            return f"PDF сохранён: {Path(path).name}"

        self._run_task("Собираем PDF через Word…", work)

    def _run_task(self, label, worker):
        self._busy = True
        self._running = True
        self._set_status(label)
        self._set_buttons(False)
        q = self._q

        def run():
            try:
                q.put(("ok", worker()))
            except Exception as exc:  # noqa: BLE001
                q.put(("err", str(exc) or type(exc).__name__))

        threading.Thread(target=run, name="documents-panel", daemon=True).start()
        self._poll()

    def _poll(self):
        if self._closed:
            return
        try:
            while True:
                kind, message = self._q.get_nowait()
                if kind == "ok":
                    self._busy = False
                    self._running = False
                    self._set_buttons(True)
                    self._set_status(message)
                    return
                if kind == "err":
                    self._busy = False
                    self._running = False
                    self._set_buttons(True)
                    self._set_status(message, error=True)
                    return
        except queue.Empty:
            pass
        self._job = self.after(80, self._poll)

    def _set_buttons(self, enabled):
        for button in (self.btn_preview, self.btn_pdf):
            try:
                button.configure(state=tk.NORMAL if enabled else tk.DISABLED)
            except Exception:
                pass

    def _set_status(self, text, error=False):
        self._status_full = text
        self._status_error = bool(error)
        self._apply_status()

    def _apply_status(self):
        """Статус — одна строка: длинный текст усекаем с «…», чтобы не прыгал."""
        if not hasattr(self, "status"):
            return
        text = self._status_full
        width = self.status.winfo_width()
        if width > self._px(60) and self._status_font.measure(text) > width:
            tail = "…"
            while text and self._status_font.measure(text + tail) > width:
                text = text[:-1]
            text = text.rstrip() + tail
        color = self.p["danger"] if self._status_error else self.p["text_dim"]
        if self.status.cget("text") != text or self.status.cget("fg") != color:
            self.status.configure(text=text, fg=color)

    def _back(self):
        if self._busy:
            self._set_status("Дождитесь окончания сохранения файла.")
            return
        try:
            self.on_back()
        except Exception:
            pass

    # ------------------------------------------------------------------ документы
    def _render_docs(self):
        if not hasattr(self, "docs_inner"):
            return
        for child in self.docs_inner.winfo_children():
            child.destroy()
        experts = self._selected_experts()
        if not experts:
            tk.Label(
                self.docs_inner,
                text="Выберите эксперта слева — покажу его дипломы и сертификаты.",
                bg=self.p["surface_alt"], fg=self.p["text_faint"],
                font=self._font(9), justify="left", anchor="nw",
                wraplength=max(self._px(120), self._docs_width - self._px(36)),
            ).pack(fill=tk.X, padx=self._px(8), pady=self._px(16))
            self._schedule_docs_fit()
            return
        expert = experts[0]
        self.docs_expert.configure(text=expert.name)
        docs = expert.documents
        if not docs:
            tk.Label(
                self.docs_inner, text="У эксперта нет загруженных документов.",
                bg=self.p["surface_alt"], fg=self.p["text_faint"],
                font=self._font(9),
                wraplength=max(self._px(120), self._docs_width - self._px(36)),
            ).pack(fill=tk.X, padx=self._px(8), pady=self._px(16))
            self._schedule_docs_fit()
            return
        self.docs_inner.grid_columnconfigure(0, weight=1)
        self.docs_inner.grid_columnconfigure(1, weight=1)
        for index, doc in enumerate(docs):
            tile = self._doc_tile(self.docs_inner, doc)
            tile.grid(row=index // 2, column=index % 2, sticky="nsew",
                      padx=self._px(3), pady=self._px(3))
        self._schedule_docs_fit()

    def _doc_tile(self, parent, doc):
        p = self.p
        thumb_w = max(80, self._px(136))
        tile = tk.Frame(parent, bg=p["surface"], highlightthickness=1,
                        highlightbackground=p["border"], cursor="hand2")
        photo = self._thumb(doc.preview_path)
        if photo is not None:
            image_label = tk.Label(tile, image=photo, bg=p["surface"], bd=0)
            image_label.image = photo
            image_label.pack(fill=tk.BOTH, expand=True, pady=(self._px(3), 0))
        else:
            image_label = tk.Label(
                tile, text=(doc.file.rsplit(".", 1)[-1].upper() if "." in doc.file else "ДОК"),
                bg=p["surface"], fg=p["text_faint"], font=self._font(13, True),
                height=4,
            )
            image_label.pack(fill=tk.BOTH, expand=True, pady=(self._px(3), 0))
        caption = tk.Label(
            tile, text=doc.label, bg=p["surface"], fg=p["text_dim"],
            font=self._font(7), justify="center",
            wraplength=max(self._px(90), thumb_w - self._px(4)),
        )
        caption.pack(fill=tk.X, padx=self._px(3), pady=(self._px(1), self._px(3)))
        for widget in (tile, image_label, caption):
            widget.bind("<Button-1>", lambda _e, d=doc: self._open_doc(d))
            widget.bind("<MouseWheel>", self._on_docs_wheel, add="+")
        return tile

    def _thumb(self, path):
        if not path:
            return None
        width = max(80, self._px(136))
        height = max(50, self._px(84))
        key = (str(path), width, height)
        if key in self._thumb_cache:
            return self._thumb_cache[key]
        try:
            image = Image.open(path).convert("RGB")
            image.thumbnail((width, height), Image.LANCZOS)
            photo = ImageTk.PhotoImage(image)
        except Exception:
            return None
        self._thumb_cache[key] = photo
        return photo

    def _open_doc(self, doc):
        p = self.p
        win = tk.Toplevel(self)
        win.title(doc.label)
        win.geometry("760x640")
        win.configure(bg=p["surface"])
        win.transient(self.winfo_toplevel())
        frame = tk.Frame(win, bg=p["surface"])
        frame.pack(fill=tk.BOTH, expand=True, padx=14, pady=12)
        tk.Label(frame, text=doc.label, bg=p["surface"], fg=p["text"],
                 font=self._font(12, True), anchor="w").pack(fill=tk.X)
        if doc.detail:
            tk.Label(frame, text=doc.detail, bg=p["surface"], fg=p["text_dim"],
                     font=self._font(9), anchor="w").pack(fill=tk.X, pady=(2, 6))
        if doc.preview_path:
            try:
                image = Image.open(doc.preview_path).convert("RGB")
                image.thumbnail((720, 530), Image.LANCZOS)
                photo = ImageTk.PhotoImage(image)
                label = tk.Label(frame, image=photo, bg=p["surface_alt"], bd=0)
                label.image = photo
                label.pack(fill=tk.BOTH, expand=True, pady=6)
            except Exception as exc:  # noqa: BLE001
                tk.Label(frame, text=f"Не удалось открыть превью: {exc}",
                         bg=p["surface"], fg=p["danger"], font=self._font(9),
                         wraplength=700).pack(pady=20)
        else:
            tk.Label(
                frame,
                text="Для этого документа превью не создано.\n"
                     f"Файл: {doc.file}",
                bg=p["surface"], fg=p["text_dim"], font=self._font(10),
                justify="center",
            ).pack(expand=True)
        self._button(frame, "Закрыть", win.destroy, width=10).pack(anchor="e", pady=(6, 0))
        self._doc_windows.append(win)

    # ------------------------------------------------------------------ уборка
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
        for win in self._doc_windows:
            try:
                win.destroy()
            except Exception:
                pass
        self._doc_windows.clear()
