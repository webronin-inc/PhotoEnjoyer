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
    PAYMENT_MODES, TERM_PHRASES, Contract, Customer,
    DocumentRef, Proposal, area_groups, experts_for_area, format_date_dot,
    group_for_code, parse_date, split_questions, sro_available, sro_document,
)
from .templates import fill_template, templates_for

# Заполняются в _panel_class(): до этого модуль можно импортировать без Tk.
tk = None
Image = None
ImageTk = None
GradientButton = None
enable_mousewheel = None
_PanelScrollbar = None
_Card = None
_ExpertPicker = None
_PanelCheck = None
_PANEL_CLS = None


CONDITIONS = [
    ("", "без уточнения"),
    ("после осмотра объекта", "после осмотра"),
    ("после получения всех необходимых документов", "после документов"),
    ("после обследования и получения всех необходимых документов", "после обследования и документов"),
]


def _experts_count(count: int) -> str:
    """«7 экспертов», «3 эксперта», «1 эксперт» — подпись в выпадающем списке."""
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} эксперт"
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return f"{count} эксперта"
    return f"{count} экспертов"


def _short_name(expert) -> str:
    """«Щавелев С.В.» — компактная подпись выбранного эксперта."""
    parts = (expert.name or "").split()
    if len(parts) >= 3:
        return f"{parts[0]} {parts[1][0]}.{parts[2][0]}."
    if len(parts) == 2:
        return f"{parts[0]} {parts[1][0]}."
    return expert.name or ""


def _panel_class():
    """Собрать класс панели после импорта Tkinter/Pillow."""
    global tk, Image, ImageTk, GradientButton, enable_mousewheel, _PanelScrollbar
    global _Card, _ExpertPicker, _PanelCheck, _PANEL_CLS
    if _PANEL_CLS is not None:
        return _PANEL_CLS
    import tkinter as tk  # noqa: PLC0415 — отложенный импорт
    from PIL import Image, ImageTk  # noqa: PLC0415
    from ..ui_widgets import (  # noqa: PLC0415
        GradientButton, enable_mousewheel, rounded_rect,
    )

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

    class RoundedCard(tk.Canvas):
        """Карточка со скруглёнными углами: фон рисуем на Canvas, контент — Frame.

        Внутри карточки — обычный Frame; он получает размер холста минус
        отступы, поэтому содержимое не наезжает на скругления.
        """

        def __init__(self, master, palette, padding=12, radius=14):
            super().__init__(master, bg=palette["bg"], highlightthickness=0,
                             bd=0, takefocus=0)
            self._palette = palette
            self._padding = padding
            self._radius = radius
            self.body = tk.Frame(self, bg=palette["surface"])
            self._window = self.create_window(
                padding, padding, window=self.body, anchor="nw")
            self.bind("<Configure>", self._on_resize, add="+")

        def _on_resize(self, event):
            self.delete("card-bg")
            rounded_rect(self, 1, 1, max(2, event.width - 1),
                         max(2, event.height - 1), radius=self._radius,
                         fill=self._palette["surface"],
                         outline=self._palette["border"], width=1,
                         tags="card-bg")
            self.tag_lower("card-bg")
            self.itemconfigure(
                self._window,
                width=max(1, event.width - 2 * self._padding),
                height=max(1, event.height - 2 * self._padding),
            )

    class ExpertPicker(tk.Canvas):
        """Список экспертов с чекбоксами: клик — отметка, Shift — диапазон.

        Обычный Listbox не умеет показывать чекбоксы, а Treeview в тёмной теме
        выглядит чужеродно. Рисуем строки сами: чекбокс, ФИО и число документов.
        """

        def __init__(self, master, palette, px, font, on_change):
            self._palette = palette
            self._px = px
            self._font = font
            self._on_change = on_change
            self._row = px(26)
            super().__init__(master, bg=palette["surface_alt"],
                             height=self._row * 4, highlightthickness=0,
                             bd=0, takefocus=0, cursor="hand2")
            self._experts = []
            self._selected = []
            self._anchor = None
            self._hover = -1
            self._font_obj = None
            self.bind("<Configure>", lambda _e: self._redraw(), add="+")
            self.bind("<Button-1>", self._on_click)
            self.bind("<Motion>", self._on_motion)
            self.bind("<Leave>", self._on_leave)
            self.bind("<MouseWheel>", self._on_wheel)

        # ---- данные
        @property
        def experts(self):
            return list(self._experts)

        def selected_keys(self):
            return list(self._selected)

        def selected_experts(self):
            return [expert for expert in self._experts
                    if expert.key in self._selected]

        def set_experts(self, experts, keys=()):
            self._experts = list(experts or [])
            wanted = set(keys or ())
            self._selected = [e.key for e in self._experts if e.key in wanted]
            self._anchor = None
            self._hover = -1
            self.yview_moveto(0)
            self._redraw()

        def select_keys(self, keys, notify=True):
            wanted = set(keys or ())
            self._selected = [e.key for e in self._experts if e.key in wanted]
            self._anchor = None
            self._redraw()
            self.ensure_visible()
            if notify and self._on_change:
                self._on_change()

        def ensure_visible(self):
            """Прокрутить список так, чтобы отмеченные строки были видны."""
            if not self._selected or not self._experts:
                return
            indexes = [index for index, expert in enumerate(self._experts)
                       if expert.key in self._selected]
            if not indexes:
                return
            total = max(1, len(self._experts) * self._row)
            top = max(0, min(indexes) - 1) * self._row
            self.yview_moveto(top / total)

        # ---- геометрия
        def _row_at(self, y):
            index = int(self.canvasy(y) // max(1, self._row))
            return index if 0 <= index < len(self._experts) else -1

        def _measure(self, text):
            if self._font_obj is None:
                import tkinter.font as tkfont  # noqa: PLC0415
                self._font_obj = tkfont.Font(font=self._font)
            return self._font_obj.measure(text)

        def _fit_text(self, text, limit):
            if self._measure(text) <= limit:
                return text
            while text and self._measure(text + "…") > limit:
                text = text[:-1]
            return text.rstrip() + "…"

        # ---- события
        def _on_click(self, event):
            index = self._row_at(event.y)
            if index < 0:
                return
            key = self._experts[index].key
            shift = bool(event.state & 0x0001)
            ctrl = bool(event.state & 0x0004)
            if shift and self._anchor is not None:
                low, high = sorted((self._anchor, index))
                if not ctrl:
                    self._selected = []
                for position in range(low, high + 1):
                    item = self._experts[position]
                    if item.key not in self._selected:
                        self._selected.append(item.key)
            else:
                if key in self._selected:
                    self._selected.remove(key)
                else:
                    self._selected.append(key)
                self._anchor = index
            self._redraw()
            if self._on_change:
                self._on_change()

        def _on_motion(self, event):
            index = self._row_at(event.y)
            if index != self._hover:
                self._hover = index
                self._redraw()

        def _on_leave(self, _event):
            if self._hover != -1:
                self._hover = -1
                self._redraw()

        def _on_wheel(self, event):
            if event.delta:
                self.yview_scroll(int(-event.delta / 120), "units")
            return "break"

        # ---- отрисовка
        def _redraw(self):
            self.delete("all")
            p = self._palette
            width = max(1, self.winfo_width())
            row = self._row
            for index, expert in enumerate(self._experts):
                top = index * row
                selected = expert.key in self._selected
                if selected:
                    rounded_rect(self, 3, top + 1, width - 3, top + row - 1,
                                 radius=7, fill=p["accent_soft"], outline="")
                elif index == self._hover:
                    rounded_rect(self, 3, top + 1, width - 3, top + row - 1,
                                 radius=7, fill=p["surface_hi"], outline="")
                box = self._px(13)
                x0, y0 = self._px(9), top + (row - box) // 2
                if selected:
                    rounded_rect(self, x0, y0, x0 + box, y0 + box, radius=4,
                                 fill=p["accent"], outline="")
                    self.create_line(
                        x0 + self._px(3), y0 + box * 0.55,
                        x0 + box * 0.42, y0 + box * 0.8,
                        x0 + box - self._px(3), y0 + box * 0.28,
                        fill="#ffffff", width=max(1, self._px(2)),
                        capstyle="round", joinstyle="round")
                else:
                    rounded_rect(self, x0, y0, x0 + box, y0 + box, radius=4,
                                 fill=p["surface"], outline=p["text_faint"])
                text_x = x0 + box + self._px(8)
                count_text = f"{len(expert.documents)} док."
                count_width = self._measure(count_text) + self._px(12)
                parts = (expert.name or "").split()
                if len(parts) >= 3:
                    full = f"{parts[0]} {parts[1][0]}.{parts[2][0]}."
                else:
                    full = expert.name or ""
                name = self._fit_text(full, width - text_x - count_width)
                self.create_text(text_x, top + row / 2, text=name, anchor="w",
                                 fill=p["text"], font=self._font)
                self.create_text(width - self._px(8), top + row / 2,
                                 text=count_text, anchor="e",
                                 fill=p["text_faint"], font=self._font)
            self.configure(scrollregion=(0, 0, width, max(row, row * len(self._experts))))

    class PanelCheck(tk.Canvas):
        """Галочка документа или тумблер СРО в палитре панели.

        Системный ``tk.Checkbutton`` на Windows рисует белый квадрат, который
        выбивается из тёмной темы, поэтому и галочку, и переключатель рисуем
        сами — как в списке экспертов.
        """

        def __init__(self, master, palette, variable, px, command=None,
                     style="check", background=None):
            self._palette = palette
            self._px = px
            self._variable = variable
            self._command = command
            self._style = style
            self._background = background or palette["surface_alt"]
            width = px(26) if style == "switch" else px(15)
            height = px(15)
            super().__init__(master, width=width, height=height,
                             bg=self._background, highlightthickness=0, bd=0,
                             cursor="hand2", takefocus=0)
            self._enabled = True
            self.bind("<Button-1>", self._on_click)
            variable.trace_add("write", lambda *_args: self.redraw())
            self.redraw()

        @property
        def enabled(self) -> bool:
            return self._enabled

        def set_enabled(self, enabled: bool):
            self._enabled = bool(enabled)
            self.configure(cursor="hand2" if self._enabled else "arrow")
            self.redraw()

        def get(self) -> bool:
            return bool(self._variable.get())

        def _on_click(self, _event=None):
            if not self._enabled:
                return None
            self._variable.set(not self._variable.get())
            if self._command is not None:
                self._command()
            return None

        def redraw(self):
            self.delete("all")
            if self._style == "switch":
                self._draw_switch()
            else:
                self._draw_check()

        def _draw_check(self):
            p, px = self._palette, self._px
            size = px(15)
            if bool(self._variable.get()):
                rounded_rect(self, 1, 1, size - 1, size - 1, radius=4,
                             fill=p["accent"], outline="")
                self.create_line(
                    size * 0.28, size * 0.52, size * 0.45, size * 0.70,
                    size * 0.74, size * 0.30, fill="#ffffff",
                    width=max(1, px(2)), capstyle="round", joinstyle="round")
            else:
                rounded_rect(self, 1, 1, size - 1, size - 1, radius=4,
                             fill=p["surface"], outline=p["text_faint"])

        def _draw_switch(self):
            p, px = self._palette, self._px
            width, height = px(26), px(15)
            on = bool(self._variable.get())
            if on:
                fill = p["accent"] if self._enabled else p["surface_hi"]
                outline = "" if self._enabled else p["border"]
            else:
                fill = p["surface"]
                outline = p["text_faint"] if self._enabled else p["border"]
            rounded_rect(self, 0, 0, width - 1, height - 1,
                         radius=height // 2, fill=fill, outline=outline)
            radius = height // 2 - px(2)
            cy = height / 2
            cx = width - radius - px(3) if on else radius + px(3)
            self.create_oval(cx - radius, cy - radius, cx + radius, cy + radius,
                             fill="#ffffff" if self._enabled else p["text_faint"],
                             outline="")

    _Card = RoundedCard
    _ExpertPicker = ExpertPicker
    _PanelCheck = PanelCheck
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
        # В списке — только понятные виды экспертизы (без кодов Минюста),
        # с числом экспертов в каждом.
        self._area_groups = area_groups()
        self._area_options = []
        self._area_by_label = {}
        for key, group in self._area_groups:
            count = len(experts_for_area(key))
            label = f"{group['label']} · {_experts_count(count)}"
            self._area_options.append((label, key))
            self._area_by_label[label] = key
        self._area_labels = [label for label, _key in self._area_options]
        self._experts_shown: list = []
        self._selected_keys: list[str] = []
        # выбор документов: ключ (id эксперта, файл) → включён ли в КП
        self._doc_checked: dict[tuple[str, str], bool] = {}
        self._doc_vars: dict[tuple[str, str], object] = {}
        self._sro_firm_key = None

        # масштаб берём из DPI, чтобы панель росла вместе со шрифтами.
        # До первого update_idletasks Tk ещё не знает фактический DPI и отдаёт
        # 72 dpi (масштаб 0.75), поэтому сначала «проявляем» окно.
        try:
            top = parent.winfo_toplevel()
            top.update_idletasks()
            from ..window_chrome import ui_scale  # noqa: PLC0415 — общий DPI-хелпер
            self._scale = max(0.75, min(2.5, float(ui_scale(top))))
        except Exception:
            self._scale = 1.0
        self._panel_w, self._panel_h = self._fit_panel(parent)
        self._base_w, self._base_h = self._px(920), self._px(580)
        self._docs_width = self._calc_docs_width()
        self._size_fitted = False
        self._docs_fit_pending = False
        self._compact = False

        super().__init__(
            parent, bg=p["bg"], width=self._panel_w, height=self._panel_h,
            highlightthickness=1, highlightbackground=p["border"],
        )
        self.pack_propagate(False)
        self.grid_propagate(False)
        self.bind("<Map>", self._on_mapped, add="+")
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._parent_configure_id = None
        try:
            self._parent_configure_id = parent.bind(
                "<Configure>", self._on_parent_configure, add="+")
        except Exception:
            pass
        self._build()

    # ------------------------------------------------------------------ вид
    def _font(self, size, bold=False):
        return ("Segoe UI", size, "bold") if bold else ("Segoe UI", size)

    def _button(self, parent, text, command, primary=False, width=None):
        if primary and GradientButton is not None:
            return GradientButton(parent, self.p, text=text, icon=None, height=38,
                                  command=command)
        return self._ghost_button(parent, text, command, width=width)

    def _ghost_button(self, parent, text, command, width=None, bg=None,
                      size=9, padx=12, pady=7):
        """Вторичная кнопка с hover-подсветкой в палитре панели."""
        base = bg or self.p["surface_alt"]
        button = tk.Button(
            parent, text=text, command=command, bd=0, relief="flat",
            cursor="hand2", bg=base, fg=self.p["text_dim"],
            activebackground=self.p["surface_hi"], activeforeground=self.p["text"],
            font=self._font(size), padx=self._px(padx), pady=self._px(pady),
            highlightthickness=0, takefocus=0, width=width,
        )
        button.bind("<Enter>", lambda _e: button.configure(
            bg=self.p["surface_hi"], fg=self.p["text"]))
        button.bind("<Leave>", lambda _e: button.configure(
            bg=base, fg=self.p["text_dim"]))
        return button

    def _check(self, parent, variable, command=None, style="check",
               background=None):
        """Своя галочка/тумблер в палитре панели (не белый системный)."""
        return _PanelCheck(
            parent, self.p, variable, self._px, command=command,
            style=style, background=background)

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

    def _card(self, parent, padding=12):
        """Карточка со скруглёнными углами; контент кладём в ``.body``."""
        return _Card(parent, self.p, padding=self._px(padding),
                     radius=self._px(14))

    def _section(self, parent, title, hint=""):
        """Секция-карточка внутри формы: заголовок, акцентная черта, тело."""
        p = self.p
        outer = tk.Frame(parent, bg=p["surface_alt"],
                         highlightthickness=1,
                         highlightbackground=p["border"])
        outer.pack(fill=tk.X, pady=(0, self._px(2)))
        head = tk.Frame(outer, bg=p["surface_alt"])
        head.pack(fill=tk.X, padx=self._px(10), pady=(self._px(3), 0))
        tk.Frame(head, bg=p["accent"], width=self._px(3),
                 height=self._px(11)).pack(side=tk.LEFT, padx=(0, self._px(7)))
        tk.Label(head, text=title.upper(), bg=p["surface_alt"],
                 fg=p["text_dim"], font=self._font(8, True)).pack(side=tk.LEFT)
        if hint:
            tk.Label(head, text=hint, bg=p["surface_alt"],
                     fg=p["text_faint"], font=self._font(7)).pack(side=tk.RIGHT)
        body = tk.Frame(outer, bg=p["surface_alt"])
        body.pack(fill=tk.X, padx=self._px(10), pady=(self._px(2), self._px(3)))
        return body

    def _field_group(self, parent, label):
        """Подпись над полем — в узких колонках это компактнее сетки."""
        box = tk.Frame(parent, bg=self.p["surface_alt"])
        box.pack(fill=tk.X, pady=(0, self._px(4)))
        tk.Label(box, text=label, bg=self.p["surface_alt"],
                 fg=self.p["text_faint"], font=self._font(8)).pack(anchor="w")
        return box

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
        self._apply_compact_layout()
        self._adapt_size()

    def _on_parent_configure(self, event):
        """Родитель вырос (окно ещё разворачивалось) — панель догоняет размер."""
        if event.widget is self.master and self._size_fitted and not self._closed:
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
        width = max(320, min(self._base_w, parent_w - margin))
        height = max(300, min(self._base_h, parent_h - margin))
        if (width, height) == (self._panel_w, self._panel_h):
            return
        self._panel_w, self._panel_h = width, height
        self.configure(width=width, height=height)
        self._apply_docs_width()
        self._apply_compact_layout()

    def _apply_compact_layout(self):
        """На низком окне показываем меньше строк, чтобы форма не уезжала."""
        compact = self._panel_h < self._px(570)
        self._compact = compact
        if hasattr(self, "questions_text"):
            lines = 2 if compact else 3
            if int(self.questions_text.cget("height")) != lines:
                self.questions_text.configure(height=lines)
        if hasattr(self, "expert_picker"):
            rows = 2 if compact else 4
            height = self._px(26 * rows)
            if int(self.expert_picker.cget("height")) != height:
                self.expert_picker.configure(height=height)
                self.expert_picker._redraw()
                self.after_idle(self.expert_picker.ensure_visible)
        self._update_firm_banner()
        self._sync_form_scroll()

    # ------------------------------------------------------------ поля и кнопки
    def _field(self, parent, width=None, textvariable=None):
        """Однострочное поле с рамкой: (контейнер, Entry)."""
        frame = tk.Frame(parent, bg=self.p["surface"], height=self._px(25),
                         highlightthickness=1, highlightbackground=self.p["border"],
                         highlightcolor=self.p["accent"])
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
        frame = tk.Frame(parent, bg=self.p["surface"], height=self._px(25),
                         width=self._px(width), highlightthickness=1,
                         highlightbackground=self.p["border"],
                         highlightcolor=self.p["accent"])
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
                         highlightbackground=self.p["border"],
                         highlightcolor=self.p["accent"])
        widget = tk.Text(
            frame, height=lines, width=1, wrap="word", bd=0, relief="flat",
            bg=self.p["surface"], fg=self.p["text"],
            insertbackground=self.p["text"], highlightthickness=0,
            font=self._font(9), padx=self._px(6), pady=self._px(3),
        )
        widget.pack(fill=tk.BOTH, expand=True)
        self._focus_border(frame, widget)
        return frame, widget

    def _select(self, parent, variable, values, command=None, width=None,
                size=9):
        """Выпадающий список в стиле панели: поле + аккуратный «▾»."""
        p = self.p
        frame = tk.Frame(parent, bg=p["surface"], height=self._px(25),
                         highlightthickness=1, highlightbackground=p["border"],
                         highlightcolor=p["accent"], cursor="hand2")
        if width is not None:
            frame.configure(width=self._px(width))
        frame.pack_propagate(False)
        frame.grid_propagate(False)
        arrow = tk.Label(frame, text="▾", bg=p["surface"], fg=p["text_dim"],
                         font=self._font(11), padx=self._px(3))
        arrow.pack(side=tk.RIGHT, fill=tk.Y)
        label = tk.Label(frame, textvariable=variable, bg=p["surface"], fg=p["text"],
                         font=self._font(size), anchor="w", padx=self._px(5))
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

    def _bar_button(self, parent, text, command, primary=False, width=None):
        """Кнопка нижней строки в контейнере фиксированной высоты."""
        height = self._px(36)
        box = tk.Frame(parent, bg=self.p["surface"], height=height)
        box.pack_propagate(False)
        if primary and GradientButton is not None:
            button = GradientButton(box, self.p, text=text, icon=None,
                                    height=height, command=command)
            button.pack(fill=tk.BOTH, expand=True)
            box.configure(width=button.winfo_reqwidth())
            return box, button
        button = self._ghost_button(box, text, command, padx=14, pady=0,
                                    size=9)
        button.pack(fill=tk.BOTH, expand=True)
        if width is not None:
            box.configure(width=self._px(width))
        else:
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
        from .. import icons  # noqa: PLC0415 — неоновые иконки раздела

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        head = tk.Frame(self, bg=p["bg"], height=self._px(72))
        head.grid(row=0, column=0, sticky="ew", padx=self._px(20),
                  pady=(self._px(12), 0))
        head.grid_propagate(False)
        head.grid_columnconfigure(2, weight=1)

        self._icon_canvas = tk.Canvas(
            head, width=self._px(46), height=self._px(46), bg=p["bg"],
            highlightthickness=0, bd=0)
        self._icon_canvas.grid(row=0, column=0, rowspan=2, sticky="w")
        icons.draw_neon(
            self._icon_canvas, "megaphone" if self.kind == "kp" else "book",
            self._px(23), self._px(23), size=self._px(26),
            color=icons.NEON["violet"])

        back = self._ghost_button(head, "←  Назад", self._back, bg=p["bg"],
                                  padx=10, pady=6)
        back.grid(row=0, column=1, rowspan=2, sticky="w",
                  padx=(self._px(10), self._px(14)))

        title_box = tk.Frame(head, bg=p["bg"])
        title_box.grid(row=0, column=2, rowspan=2, sticky="w")
        self.title_label = tk.Label(
            title_box,
            text="Коммерческое предложение" if self.kind == "kp" else "Договор",
            bg=p["bg"], fg=p["text"], font=self._font(19, True),
        )
        self.title_label.pack(anchor="w")
        self.subtitle = tk.Label(
            title_box,
            text=("Вид экспертизы, вопросы и эксперты — готовый Word / PDF"
                  if self.kind == "kp" else
                  "Реквизиты заказчика, условия и выгрузка в Word / PDF"),
            bg=p["bg"], fg=p["text_dim"], font=self._font(10),
        )
        self.subtitle.pack(anchor="w", pady=(self._px(2), 0))

        org_box = tk.Frame(head, bg=p["bg"])
        org_box.grid(row=0, column=3, rowspan=2, sticky="e")
        tk.Label(org_box, text="ОРГАНИЗАЦИЯ", bg=p["bg"], fg=p["text_faint"],
                 font=self._font(8, True)).pack(anchor="e", pady=(0, self._px(4)))
        seg = tk.Frame(org_box, bg=p["border"], padx=1, pady=1)
        seg.pack()
        self._org_buttons = {}
        for index, (key, label) in enumerate((("ooo", "ООО"), ("ano", "АНО"), ("ip", "ИП"))):
            button = tk.Button(
                seg, text=label, command=lambda k=key: self._set_org(k),
                bd=0, relief="flat", cursor="hand2", font=self._font(9, True),
                padx=self._px(14), pady=self._px(6), highlightthickness=0,
                takefocus=0,
            )
            button.pack(side=tk.LEFT, padx=(0 if index == 0 else 1, 0))
            self._org_buttons[key] = button

        tk.Frame(self, bg=p["border"], height=1).grid(
            row=1, column=0, sticky="ew", padx=self._px(20), pady=(self._px(10), 0))

        body = tk.Frame(self, bg=p["bg"])
        body.grid(row=2, column=0, sticky="nsew", padx=self._px(20),
                  pady=(self._px(8), 0))
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)

        self.form = self._card(body, padding=8)
        self.form.grid(row=0, column=0, sticky="nsew")
        self.form.body.grid_columnconfigure(0, weight=1)
        self.form.body.grid_rowconfigure(0, weight=1)
        self._build_form()

        self.docs = self._card(body, padding=10)
        self.docs.configure(width=self._docs_width)
        self.docs.grid(row=0, column=1, sticky="nsew", padx=(self._px(12), 0))
        self.docs.grid_propagate(False)
        self.docs.body.grid_columnconfigure(0, weight=1)
        self.docs.body.grid_rowconfigure(1, weight=0)
        self._build_docs()

        bar = tk.Frame(self, bg=p["surface"], height=self._px(54))
        bar.grid(row=3, column=0, sticky="ew", padx=self._px(20),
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
            bar, "Предпросмотр", self._preview, width=118)
        preview_box.grid(row=0, column=1, padx=(self._px(10), 0), sticky="e")
        pdf_box, self.btn_pdf = self._bar_button(bar, "Скачать PDF", self._save_pdf)
        pdf_box.grid(row=0, column=2, padx=(self._px(8), 0), sticky="e")
        word_box, self.btn_word = self._bar_button(
            bar, "Скачать Word", self._save_word, primary=True)
        word_box.grid(row=0, column=3, padx=(self._px(8), 0), sticky="e")

    # ------------------------------------------------------------ форма
    def _build_form(self):
        p = self.p
        holder = tk.Frame(self.form.body, bg=p["surface"])
        holder.grid(row=0, column=0, sticky="nsew")
        holder.grid_columnconfigure(0, weight=1)
        holder.grid_rowconfigure(0, weight=1)

        self.form_canvas = tk.Canvas(holder, bg=p["surface"],
                                     highlightthickness=0, bd=0)
        self.form_scroll = self._scrollbar(holder, self.form_canvas.yview)
        self.form_canvas.configure(yscrollcommand=self._on_form_yscroll)
        self.form_canvas.grid(row=0, column=0, sticky="nsew")
        self.form_inner = tk.Frame(self.form_canvas, bg=p["surface"])
        self._form_window = self.form_canvas.create_window(
            (self._px(2), self._px(2)), window=self.form_inner, anchor="nw")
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
                getattr(self, "passport_text", None),
                getattr(self, "address_text", None),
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
        inner.grid_columnconfigure(0, weight=1)

        # фирма — тихая плашка над секциями
        banner = tk.Frame(inner, bg=p["accent_soft"])
        banner.grid(row=0, column=0, sticky="ew", pady=(0, self._px(4)))
        self.firm_info = tk.Label(
            banner, text="", bg=p["accent_soft"], fg=p["text_dim"],
            font=self._font(8), anchor="w", justify="left",
        )
        self.firm_info.pack(fill=tk.X, padx=self._px(9), pady=self._px(1))
        self._wrap_labels.append(self.firm_info)

        # две колонки: слева реквизиты и эксперты, справа предмет и условия
        columns = tk.Frame(inner, bg=p["surface"])
        columns.grid(row=1, column=0, sticky="nsew")
        columns.grid_columnconfigure(0, weight=46, uniform="form")
        columns.grid_columnconfigure(1, weight=54, uniform="form")
        left = tk.Frame(columns, bg=p["surface"])
        left.grid(row=0, column=0, sticky="new")
        right = tk.Frame(columns, bg=p["surface"])
        right.grid(row=0, column=1, sticky="new",
                   padx=(self._px(10), 0))

        self._fill_document_section(left)
        if self.kind == "kp":
            self._fill_experts_section(left)
            self._fill_expertise_section(right)
            self._fill_terms_section(right)
        else:
            self._fill_customer_section(left)
            self._fill_terms_section(right, with_payment=True)

    # ---- секции формы
    def _fill_document_section(self, parent):
        p = self.p
        body = self._section(parent, "Реквизиты документа")

        meta = tk.Frame(body, bg=p["surface_alt"])
        meta.pack(fill=tk.X, pady=(0, self._px(6)))
        meta.grid_columnconfigure(0, weight=1)
        meta.grid_columnconfigure(1, minsize=self._px(86))
        left = tk.Frame(meta, bg=p["surface_alt"])
        left.grid(row=0, column=0, sticky="ew")
        tk.Label(left, text="Исх. №" if self.kind == "kp" else "Договор №",
                 bg=p["surface_alt"], fg=p["text_faint"],
                 font=self._font(8)).pack(anchor="w")
        self.out_no_var = tk.StringVar(value="")
        out_box, self.out_no_entry = self._field(left, textvariable=self.out_no_var)
        out_box.pack(fill=tk.X)
        right = tk.Frame(meta, bg=p["surface_alt"])
        right.grid(row=0, column=1, sticky="ew", padx=(self._px(8), 0))
        tk.Label(right, text="от", bg=p["surface_alt"], fg=p["text_faint"],
                 font=self._font(8)).pack(anchor="w")
        self.date_var = tk.StringVar(value=format_date_dot(date.today()))
        date_box, self.date_entry = self._field(
            right, width=86, textvariable=self.date_var)
        date_box.pack(fill=tk.X)

        addr = self._field_group(
            body, "Кому" if self.kind == "kp" else "Заказчик")
        addr_box, self.addr_text = self._text_field(addr, lines=2)
        addr_box.pack(fill=tk.X)
        self.inn_var = tk.StringVar(value="")
        inn_box, self.inn_entry = self._inn_field(
            body, width=120, textvariable=self.inn_var)
        inn_box.pack(fill=tk.X)

    def _fill_expertise_section(self, parent):
        p = self.p
        body = self._section(parent, "Экспертиза")

        area_group = self._field_group(body, "Вид экспертизы")
        preferred = next(
            (label for label, key in self._area_options if key == "stroytech"),
            self._area_labels[0] if self._area_labels else "",
        )
        self.area_var = tk.StringVar(value=preferred)
        self.area_menu = self._select(
            area_group, self.area_var, self._area_labels,
            command=lambda _v: self._on_area(), size=8)
        self.area_menu.pack(fill=tk.X)

        object_group = self._field_group(body, "Объект")
        self.object_var = tk.StringVar(value="")
        box, self.object_entry = self._field(
            object_group, textvariable=self.object_var)
        box.pack(fill=tk.X)

        qwrap = tk.Frame(body, bg=p["surface_alt"])
        qwrap.pack(fill=tk.X, pady=(0, self._px(2)))
        qhead = tk.Frame(qwrap, bg=p["surface_alt"])
        qhead.pack(fill=tk.X)
        tk.Label(qhead, text="Вопросы", bg=p["surface_alt"],
                 fg=p["text_faint"], font=self._font(8)).pack(side=tk.LEFT)
        self.questions_count = tk.Label(
            qhead, text="Вопросов: 0", bg=p["surface_alt"],
            fg=p["text_faint"], font=self._font(8), anchor="e",
        )
        self.questions_count.pack(side=tk.RIGHT)
        box, self.questions_text = self._text_field(qwrap, lines=3)
        box.pack(fill=tk.X)
        self._set_placeholder(self.questions_text,
                              "каждый вопрос — с новой строки")
        self._bind_questions_counter()

    def _bind_questions_counter(self):
        """Счётчик «Вопросов: N» обновляется при любом изменении поля."""
        self.questions_text.bind(
            "<<Modified>>", self._on_questions_modified, add="+")
        self.questions_text.bind(
            "<KeyRelease>", lambda _e: self._update_question_count(), add="+")
        self.questions_text.bind(
            "<FocusOut>", lambda _e: self._update_question_count(), add="+")

    def _on_questions_modified(self, _event=None):
        try:
            if not self.questions_text.edit_modified():
                return
            self.questions_text.edit_modified(False)
        except tk.TclError:
            return
        self._update_question_count()

    def _update_question_count(self):
        if not hasattr(self, "questions_count"):
            return
        count = len(split_questions(self._text_value(self.questions_text)))
        self.questions_count.configure(
            text=f"Вопросов: {count}",
            fg=self.p["text_dim"] if count else self.p["text_faint"])

    def _fill_customer_section(self, parent):
        body = self._section(parent, "Заказчик")
        passport = self._field_group(body, "Паспорт")
        box, self.passport_text = self._text_field(passport, lines=2)
        box.pack(fill=tk.X)
        self._set_placeholder(
            self.passport_text, "серия и номер, кем и когда выдан")
        address = self._field_group(body, "Адрес")
        box, self.address_text = self._text_field(address, lines=2)
        box.pack(fill=tk.X)
        self._set_placeholder(
            self.address_text, "адрес заказчика для реквизитов договора")

    def _fill_terms_section(self, parent, with_payment=False):
        p = self.p
        body = self._section(parent, "Стоимость и срок")
        if with_payment:
            pay_group = self._field_group(body, "Оплата")
            self.payment_var = tk.StringVar(value=PAYMENT_MODES[0][1])
            self.payment_menu = self._select(
                pay_group, self.payment_var,
                [label for _code, label in PAYMENT_MODES])
            self.payment_menu.pack(fill=tk.X)

        price_group = self._field_group(body, "Стоимость")
        line = tk.Frame(price_group, bg=p["surface_alt"])
        line.pack(fill=tk.X)
        self.price_var = tk.StringVar(value="")
        self._price_vcmd = (self.register(self._validate_price), "%P")
        box, self.price_entry = self._field(
            line, width=68, textvariable=self.price_var)
        self.price_entry.configure(validate="key", validatecommand=self._price_vcmd)
        self.price_entry.bind("<KeyRelease>", lambda _e: self._update_words())
        box.pack(side=tk.LEFT)
        # «руб.» вместо «₽»: знак рубля есть не во всех сборках Windows и в
        # мелком кегле читается как «Р».
        self._label(line, "руб.", size=9, color=p["text_dim"]).pack(
            side=tk.LEFT, padx=(self._px(5), self._px(4)))
        self.words_label = self._label(
            line, "—", size=7, color=p["text_faint"], anchor="w")
        self.words_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

        term_group = self._field_group(body, "Срок")
        line = tk.Frame(term_group, bg=p["surface_alt"])
        line.pack(fill=tk.X)
        line.grid_columnconfigure(2, weight=1)
        self.term_var = tk.StringVar(value="10-15")
        box, self.term_entry = self._field(
            line, width=56, textvariable=self.term_var)
        box.grid(row=0, column=0, sticky="w")
        self._label(line, "раб. дней", size=8).grid(
            row=0, column=1, padx=(self._px(4), self._px(5)), sticky="w")
        self.condition_var = tk.StringVar(value=CONDITIONS[0][1])
        self.condition_menu = self._select(
            line, self.condition_var, [label for _code, label in CONDITIONS],
            size=8)
        self.condition_menu.grid(row=0, column=2, sticky="ew")

    def _fill_experts_section(self, parent):
        p = self.p
        body = self._section(parent, "Эксперты",
                             "Ctrl / Shift")
        self.selected_label = tk.Label(
            body, text="Выбрано: —", bg=p["surface_alt"],
            fg=p["text_dim"], font=self._font(8), anchor="w", justify="left",
        )
        self.selected_label.pack(fill=tk.X, pady=(0, self._px(3)))
        self._wrap_labels.append(self.selected_label)

        line = tk.Frame(body, bg=p["surface_alt"])
        line.pack(fill=tk.X)
        line.grid_columnconfigure(0, weight=1)
        self.expert_picker = _ExpertPicker(
            line, p, self._px, self._font(9), self._on_expert_selection)
        self.expert_picker.grid(row=0, column=0, sticky="ew")
        self.expert_picker.configure(height=self._px(26 * 3))
        scroll = self._scrollbar(line, self.expert_picker.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.expert_picker.configure(yscrollcommand=scroll.set)
        # совместимость: раньше это был Listbox с тем же именем
        self.expert_list = self.expert_picker

    # ------------------------------------------------------------ прокрутка формы
    def _on_form_inner_configure(self, _event=None):
        self.form_canvas.configure(scrollregion=self.form_canvas.bbox("all"))
        self._sync_form_scroll()

    def _on_form_canvas_configure(self, event):
        width = max(1, event.width - 2 * self._px(2))
        self.form_canvas.itemconfigure(self._form_window, width=width)
        self.form_canvas.configure(scrollregion=self.form_canvas.bbox("all"))
        for label in getattr(self, "_wrap_labels", ()):
            label.configure(wraplength=max(self._px(120), width - self._px(44)))
        self._sync_form_scroll()

    def _on_form_yscroll(self, first, last):
        self.form_scroll.set(first, last)

    def _sync_form_scroll(self):
        """Полоса прокрутки появляется только если контент не влезает."""
        if getattr(self, "_closed", False):
            return
        try:
            need = (self.form_inner.winfo_reqheight()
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
        self._docs_head = head = tk.Frame(self.docs.body, bg=p["surface"])
        head.grid(row=0, column=0, sticky="ew", padx=self._px(6),
                  pady=(self._px(4), self._px(4)))
        tk.Label(head,
                 text="ДОКУМЕНТЫ ЭКСПЕРТОВ" if self.kind == "kp"
                 else "ПАРАМЕТРЫ ДОГОВОРА",
                 bg=p["surface"], fg=p["text_faint"],
                 font=self._font(8, True)).pack(anchor="w")
        self.docs_expert = tk.Label(
            head,
            text="Выберите эксперта" if self.kind == "kp" else "Реквизиты и условия",
            bg=p["surface"], fg=p["text"],
            font=self._font(10, True), anchor="w", justify="left",
            wraplength=self._docs_width - self._px(30),
        )
        self.docs_expert.pack(fill=tk.X, pady=(self._px(2), 0))
        self._build_docs_controls(head)

        wrap = tk.Frame(self.docs.body, bg=p["surface"])
        wrap.grid(row=1, column=0, sticky="nsew", padx=self._px(4),
                  pady=(self._px(2), 0))
        wrap.grid_columnconfigure(0, weight=1)
        wrap.grid_rowconfigure(0, weight=1)
        self.docs_canvas = tk.Canvas(wrap, bg=p["surface"], highlightthickness=0)
        scroll = self._scrollbar(wrap, self.docs_canvas.yview)
        self.docs_canvas.configure(yscrollcommand=scroll.set)
        self.docs_canvas.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.docs_inner = tk.Frame(self.docs_canvas, bg=p["surface"])
        self._docs_window = self.docs_canvas.create_window(
            (0, 0), window=self.docs_inner, anchor="nw")
        self.docs_inner.bind("<Configure>", self._on_docs_inner_configure, add="+")
        self.docs_canvas.bind("<Configure>", self._on_docs_canvas_configure, add="+")
        if enable_mousewheel is not None:
            enable_mousewheel(self.docs_canvas)
        if self.kind == "dogovor":
            # договору документы эксперта не нужны — сразу шаблоны
            wrap.grid_remove()
            self.docs.body.grid_rowconfigure(2, weight=1)
        self._build_templates()
        if self.kind == "dogovor" and hasattr(self, "_docs_rail"):
            self._docs_rail.grid_rowconfigure(2, weight=0)
        self._render_docs()

    def _build_docs_controls(self, head):
        """Над списком документов: «Выбрано: N из M», кнопки и тумблер СРО."""
        if self.kind != "kp":
            return
        p = self.p
        bar = tk.Frame(head, bg=p["surface"])
        bar.pack(fill=tk.X, pady=(self._px(4), 0))
        self.docs_selected_label = tk.Label(
            bar, text="Выбрано: 0 из 0", bg=p["surface"], fg=p["text_dim"],
            font=self._font(8), anchor="w",
        )
        self.docs_selected_label.pack(side=tk.LEFT)
        # справа налево: «Снять», «Только по виду», «Все» → слева направо
        for text, command in (("Снять", self._docs_select_none),
                              ("Только по виду", self._docs_select_area),
                              ("Все", self._docs_select_all)):
            self._ghost_button(
                bar, text, command, size=7, padx=5, pady=2,
            ).pack(side=tk.RIGHT, padx=(self._px(2), 0))

        sro = tk.Frame(head, bg=p["surface"])
        sro.pack(fill=tk.X, pady=(self._px(3), 0))
        self.sro_var = tk.BooleanVar(value=False)
        self.sro_check = self._check(
            sro, self.sro_var, self._on_sro_toggle, style="switch",
            background=p["surface"])
        self.sro_check.pack(side=tk.LEFT)
        self.sro_label = tk.Label(
            sro, text="Приложить СРО", bg=p["surface"], fg=p["text_dim"],
            font=self._font(8), anchor="w", cursor="hand2")
        self.sro_label.pack(side=tk.LEFT, padx=(self._px(6), 0))
        self.sro_label.bind("<Button-1>", self._on_sro_label_click)
        self.sro_hint = tk.Label(
            sro, text="", bg=p["surface"], fg=p["text_faint"],
            font=self._font(7), anchor="w",
        )
        self.sro_hint.pack(side=tk.LEFT, padx=(self._px(6), 0))

    # ------------------------------------------------------------ выбор документов
    @staticmethod
    def _doc_key(expert, doc):
        """Стабильный ключ галочки: эксперт + имя файла документа."""
        return (expert.key, doc.file or doc.title or doc.label)

    def _visible_docs(self, experts=None) -> list[tuple[object, object]]:
        """Пары (эксперт, документ) для правой колонки, кроме СРО.

        СРО — не галочка эксперта, а общий тумблер «Приложить СРО»: так
        свидетельство не попадёт в КП дважды.
        """
        pairs = []
        for expert in (self._selected_experts() if experts is None else experts):
            for doc in expert.documents:
                if doc.is_sro:
                    continue
                pairs.append((expert, doc))
        return pairs

    def _ensure_doc_defaults(self, experts=None):
        """Проставить галочки по виду экспертизы для ещё не размеченных документов."""
        area = self._area_key() if self.kind == "kp" else ""
        for expert, doc in self._visible_docs(
                self._selected_experts() if experts is None else experts):
            key = self._doc_key(expert, doc)
            if key not in self._doc_checked:
                self._doc_checked[key] = expert.doc_selected_by_default(doc, area)

    def _reset_doc_selection(self):
        """Смена вида экспертизы: галочки заново по умолчанию."""
        self._doc_checked.clear()
        self._doc_vars.clear()
        self._ensure_doc_defaults()

    def _set_doc_checked(self, predicate):
        """Отметить/снять документы: predicate(expert, doc) -> bool."""
        for expert, doc in self._visible_docs():
            key = self._doc_key(expert, doc)
            value = bool(predicate(expert, doc))
            self._doc_checked[key] = value
            var = self._doc_vars.get(key)
            if var is not None:
                try:
                    var.set(value)
                except tk.TclError:
                    pass
        self._update_docs_counter()

    def _docs_select_all(self):
        self._set_doc_checked(lambda _expert, _doc: True)

    def _docs_select_area(self):
        area = self._area_key()
        self._set_doc_checked(
            lambda expert, doc: expert.doc_selected_by_default(doc, area))

    def _docs_select_none(self):
        self._set_doc_checked(lambda _expert, _doc: False)

    def _on_doc_toggle(self, expert, doc, var):
        """Клик по галочке у превью: запомнить выбор и обновить счётчик."""
        self._doc_checked[self._doc_key(expert, doc)] = bool(var.get())
        self._update_docs_counter()

    def _update_docs_counter(self):
        """«Выбрано: N из M» по всем показанным экспертам."""
        if not hasattr(self, "docs_selected_label"):
            return
        pairs = self._visible_docs()
        chosen = sum(
            1 for expert, doc in pairs
            if self._doc_checked.get(self._doc_key(expert, doc)))
        self.docs_selected_label.configure(
            text=f"Выбрано: {chosen} из {len(pairs)}",
            fg=self.p["text"] if chosen else self.p["text_dim"])

    def _selected_document_refs(self) -> list[DocumentRef]:
        """Выбор галочек в модели: по порядку экспертов и документов."""
        refs = []
        for expert, doc in self._visible_docs():
            if self._doc_checked.get(self._doc_key(expert, doc)):
                refs.append(DocumentRef.from_doc(expert, doc))
        return refs

    # ------------------------------------------------------------ тумблер СРО
    def _sro_ready(self) -> bool:
        """Есть ли свидетельство СРО: блок в firms.json или файл у эксперта."""
        return sro_available(self._firm(), self._selected_experts())

    def _sro_path(self):
        """Файл СРО для приложений (может быть None — тогда только строка в КП)."""
        return sro_document(self._firm(), self._selected_experts())

    def _on_sro_toggle(self):
        if self.sro_var.get() and not self._sro_ready():
            self.sro_var.set(False)

    def _on_sro_label_click(self, _event=None):
        """Клик по подписи тоже переключает тумблер (если он активен)."""
        if self.sro_check.enabled:
            self.sro_var.set(not self.sro_var.get())
            self._on_sro_toggle()

    def _update_sro_state(self):
        """По умолчанию СРО включено у ООО; без документа — тумблер неактивен."""
        if not hasattr(self, "sro_check"):
            return
        firm = self._firm()
        ready = self._sro_ready()
        if self._sro_firm_key != firm.key:
            # при смене организации возвращаем значение по умолчанию
            self._sro_firm_key = firm.key
            self.sro_var.set(bool(ready and firm.key == "ooo"))
        elif not ready:
            self.sro_var.set(False)
        self.sro_check.set_enabled(ready)
        self.sro_label.configure(
            fg=self.p["text_dim"] if ready else self.p["text_faint"],
            cursor="hand2" if ready else "arrow")
        self.sro_hint.configure(text="" if ready else "документ не загружен")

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
        column = self.docs.body.winfo_height()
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
        self.docs.body.grid_rowconfigure(1, weight=0)
        self.docs.body.grid_rowconfigure(2, weight=1 if stretch else 0)
        if hasattr(self, "_tpl_grid"):
            for number in range(self._tpl_rows):
                self._tpl_grid.grid_rowconfigure(number, weight=1 if stretch else 0)
        self.docs_canvas.configure(scrollregion=(0, 0,
                                                 max(1, self.docs_canvas.winfo_width()),
                                                 total_bottom))

    def _build_templates(self):
        """Шаблоны — кликабельные плитки под документами эксперта."""
        p = self.p
        self._docs_rail = rail = tk.Frame(self.docs.body, bg=p["surface"])
        rail.grid(row=2, column=0, sticky="nsew", padx=self._px(6),
                  pady=(self._px(8), self._px(4)))
        rail.grid_columnconfigure(0, weight=1)
        rail.grid_rowconfigure(2, weight=1)
        separator = tk.Frame(rail, bg=p["border"], height=1)
        separator.grid(row=0, column=0, sticky="ew", pady=(0, self._px(6)))
        tk.Label(rail, text="ШАБЛОНЫ", bg=p["surface"], fg=p["text_faint"],
                 font=self._font(8, True)).grid(
                     row=1, column=0, sticky="w", pady=(0, self._px(4)))
        self._tpl_grid = grid = tk.Frame(rail, bg=p["surface"])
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
                bd=0, relief="flat", cursor="hand2", bg=p["surface_alt"],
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
                bg=p["surface_alt"], fg=p["text_dim"]))
        if len(self._templates) <= 4:
            note = ("Шаблоны заполняют реквизиты заказчика, срок и стоимость."
                    if self.kind == "dogovor" else
                    "Шаблоны заполняют вид экспертизы, объект, срок и стоимость.")
            tk.Label(
                rail, text=note,
                bg=p["surface"], fg=p["text_faint"], font=self._font(8),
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
            self._select_expert_keys(["щавелева", "мунько"])
            self.out_no_var.set("1714")
            self._set_text(self.addr_text, "Соломиной Ангелине Владимировне")
            self._update_words()
        else:
            self.out_no_var.set("0870К-2026")
            self._set_text(self.addr_text, "Головкин Артём Сергеевич")
            self.inn_var.set("")
            self.price_var.set("80 000")
            self.term_var.set("10-15")
            self._set_text(
                self.passport_text,
                "27 24 085618, выдан УМВД России по Калининградской области "
                "16.05.2016",
            )
            self._set_text(
                self.address_text,
                "г. Калининград, ул. 9 Апреля, д. 50, кв. 15",
            )
            self._update_words()

    # ------------------------------------------------------------------ организация
    def _firm(self):
        from .models import get_firm
        return get_firm(self._firm_key)

    def _update_firm_banner(self):
        """В низком окне оставляем только название — реквизиты есть в документах."""
        if not hasattr(self, "firm_info"):
            return
        firm = self._firm()
        text = firm.short_name if getattr(self, "_compact", False) else (
            f"{firm.short_name}  ·  {firm.legal_line}")
        self.firm_info.configure(text=text)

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
            if selected:
                button.unbind("<Enter>")
                button.unbind("<Leave>")
            else:
                button.bind("<Enter>", lambda _e, b=button: b.configure(
                    bg=self.p["surface_hi"], fg=self.p["text"]))
                button.bind("<Leave>", lambda _e, b=button: b.configure(
                    bg=self.p["surface_alt"], fg=self.p["text_dim"]))
        self._update_firm_banner()
        # у ООО тумблер СРО по умолчанию включён, у АНО/ИП — выключен
        self._update_sro_state()

    # ------------------------------------------------------------------ поля
    def _area_key(self):
        return self._area_by_label.get(self.area_var.get(), "")

    def _on_area(self):
        if self.kind != "kp" or not hasattr(self, "area_var"):
            return
        key = self._area_key()
        self._proposal_work_type = "экспертиза"
        previous = set(self._selected_expert_keys())
        self._experts_shown = experts_for_area(key)
        keep = [e.key for e in self._experts_shown if e.key in previous]
        if not keep and self._experts_shown:
            keep = [self._experts_shown[0].key]
        self._selected_keys = keep
        if hasattr(self, "expert_picker"):
            self.expert_picker.set_experts(self._experts_shown, keep)
            self.after_idle(self.expert_picker.ensure_visible)
        # другой вид экспертизы — другой набор документов по умолчанию
        self._reset_doc_selection()
        self._on_expert_selection()
        self._update_words()

    def _selected_expert_keys(self):
        if not hasattr(self, "expert_picker"):
            return []
        return self.expert_picker.selected_keys()

    def _selected_experts(self):
        if not hasattr(self, "expert_picker"):
            return []
        keys = set(self.expert_picker.selected_keys())
        return [expert for expert in self._experts_shown if expert.key in keys]

    def _select_expert_keys(self, keys):
        """Отметить экспертов по id (для шаблона и демонстрации)."""
        if not hasattr(self, "expert_picker"):
            return
        wanted = set(keys or ())
        self.expert_picker.select_keys(wanted, notify=False)
        if not self._selected_expert_keys() and self._experts_shown:
            self.expert_picker.select_keys(
                [self._experts_shown[0].key], notify=False)
        self._on_expert_selection()

    def _on_expert_selection(self):
        experts = self._selected_experts()
        if hasattr(self, "selected_label"):
            text = ", ".join(_short_name(expert) for expert in experts)
            self.selected_label.configure(
                text="Выбрано: " + (text or "—"),
                fg=self.p["text"] if experts else self.p["text_dim"])
        names = ", ".join(_short_name(expert) for expert in experts)
        self.docs_expert.configure(text=names or "Выберите эксперта")
        self._ensure_doc_defaults(experts)
        self._update_sro_state()
        self._render_docs()
        self._update_docs_counter()

    def _on_expert(self):
        """Совместимость со старым именем обработчика выбора эксперта."""
        self._on_expert_selection()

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
                text=money.amount_words(value),
                fg=self.p["text_dim"],
            )
        except ValueError:
            self.words_label.configure(text="—", fg=self.p["text_faint"])

    def _apply_template(self, template):
        data = fill_template(template, self._firm())
        if self.kind == "kp":
            group_key = group_for_code(data.get("area", ""))
            label = next(
                (label for label, key in self._area_options if key == group_key), None)
            if label:
                self.area_var.set(label)
                self._on_area()
            self.object_var.set(data["object_name"])
            self._set_text(self.questions_text, "\n".join(data["questions"]))
            self._update_question_count()
            self.term_var.set(data["term_range"])
            self._term_phrase = data["term_phrase"]
            condition = data["term_condition"]
            for code, cond_label in CONDITIONS:
                if code == condition:
                    self.condition_var.set(cond_label)
                    break
            self._proposal_work_type = data.get("work_type", "экспертиза")
        else:
            # договор не спрашивает вид работ и объект: шаблон задаёт срок и цену
            self.term_var.set(
                (data["term_work"] or "").split()[0] if data["term_work"] else "")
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
        questions = split_questions(self._text_value(self.questions_text))
        sro_enabled = bool(self.sro_var.get()) if hasattr(self, "sro_var") else False
        return Proposal(
            firm=self._firm(),
            out_no=self.out_no_var.get().strip(),
            out_date=parse_date(self.date_var.get(), date.today()),
            addressee_lines=self._addressee_lines(),
            exam_area=self._area_key(),
            work_type=self._proposal_work_type,
            object_name=self.object_var.get().strip(),
            questions=questions,
            price=self._price(),
            term_phrase=self._term_phrase,
            term_range=self.term_var.get().strip(),
            term_condition=self._terms(),
            experts=self._selected_experts(),
            # явный список (даже пустой) — «Снять всё» значит «без документов»
            selected_documents=self._selected_document_refs(),
            sro_clause=sro_enabled,
            sro_file=self._sro_path() if sro_enabled else None,
        )

    def _make_contract(self) -> Contract:
        payment = "50/50" if self.payment_var.get() == "50 % + 50 %" else "100"
        term = self.term_var.get().strip()
        raw_lines = [
            line.strip()
            for line in self._text_value(self.addr_text).splitlines()
            if line.strip()
        ]
        passport_lines = [
            " ".join(line.split())
            for line in self._text_value(self.passport_text).splitlines()
            if line.strip()
        ]
        address_lines = [
            " ".join(line.split())
            for line in self._text_value(self.address_text).splitlines()
            if line.strip()
        ]
        customer = Customer.from_lines(raw_lines, self.inn_var.get().strip())
        customer.passport = ", ".join(passport_lines)
        customer.address = ", ".join(address_lines)
        return Contract(
            firm=self._firm(),
            contract_no=self.out_no_var.get().strip(),
            contract_date=parse_date(self.date_var.get(), date.today()),
            customers=[customer],
            price=self._price(),
            payment_mode=payment,
            term_work=f"{term} рабочих дней" if term else "",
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
        from .pdf_export import build_pdf_with_appendix, word_available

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
        # Приложения — ровно то, что отмечено галочками, плюс СРО при тумблере.
        appendix_files = self._pdf_appendix_files(model)
        initial = model.default_filename().replace(".docx", ".pdf")
        if appendix_files:
            suffix = Path(initial).suffix or ".pdf"
            initial = f"{Path(initial).stem} (с приложениями){suffix}"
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
                result = build_pdf_with_appendix(
                    docx_path, path, appendix_files)
            return self._pdf_status(result, len(appendix_files))

        self._run_task("Собираем PDF через Word…", work)

    @staticmethod
    def _pdf_appendix_files(model) -> list[str]:
        """Файлы приложений из текущей модели (КП; у договора их может не быть)."""
        getter = getattr(model, "appendix_files", None)
        if not callable(getter):
            return []
        try:
            return [str(item) for item in getter() if item]
        except Exception:  # noqa: BLE001 — приложения не должны мешать экспорту
            return []

    @staticmethod
    def _pdf_status(result, requested: int) -> str:
        """Статус после сохранения: сколько страниц и сколько приложений вошло."""
        pages = int((result or {}).get("pages") or 0)
        if not requested:
            return f"PDF: {pages} стр. (приложения не выбраны)"
        appended = int((result or {}).get("appended") or 0)
        status = f"PDF с приложениями: {pages} стр."
        if appended < requested:
            status += f" (добавлено {appended} из {requested})"
        return status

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
            if self.kind == "dogovor":
                # у договора нет выбора эксперта — сразу показываем шаблоны
                self._schedule_docs_fit()
                return
            prompt = ("Выберите эксперта слева — покажу его дипломы и сертификаты.")
            tk.Label(
                self.docs_inner,
                text=prompt,
                bg=self.p["surface"], fg=self.p["text_faint"],
                font=self._font(9), justify="left", anchor="nw",
                wraplength=max(self._px(120), self._docs_width - self._px(36)),
            ).grid(row=0, column=0, columnspan=2, sticky="ew",
                   padx=self._px(8), pady=self._px(12))
            self._schedule_docs_fit()
            return
        self.docs_inner.grid_columnconfigure(0, weight=1)
        self.docs_inner.grid_columnconfigure(1, weight=1)
        self._doc_vars = {}
        row = 0
        for expert in experts:
            # СРО показываем не плиткой, а тумблером «Приложить СРО»
            docs = [doc for doc in expert.documents if not doc.is_sro]
            if len(experts) > 1:
                tk.Label(
                    self.docs_inner,
                    text=f"{_short_name(expert)}  ·  {len(docs)} док.",
                    bg=self.p["surface"], fg=self.p["text_dim"],
                    font=self._font(8, True), anchor="w",
                ).grid(row=row, column=0, columnspan=2, sticky="ew",
                       padx=self._px(4), pady=(self._px(8), self._px(2)))
                row += 1
            if not docs:
                tk.Label(
                    self.docs_inner, text="У эксперта нет загруженных документов.",
                    bg=self.p["surface"], fg=self.p["text_faint"],
                    font=self._font(9), anchor="w",
                    wraplength=max(self._px(120), self._docs_width - self._px(36)),
                ).grid(row=row, column=0, columnspan=2, sticky="ew",
                       padx=self._px(8), pady=self._px(8))
                row += 1
                continue
            for index, doc in enumerate(docs):
                tile = self._doc_tile(self.docs_inner, expert, doc)
                tile.grid(row=row + index // 2, column=index % 2, sticky="nsew",
                          padx=self._px(3), pady=self._px(3))
            row += (len(docs) + 1) // 2
        self._schedule_docs_fit()

    def _doc_tile(self, parent, expert, doc):
        p = self.p
        thumb_w = max(80, self._px(136))
        tile = tk.Frame(parent, bg=p["surface_alt"], highlightthickness=1,
                        highlightbackground=p["border"], cursor="hand2")
        photo = self._thumb(doc.thumb_path or doc.preview_path)
        if photo is not None:
            image_label = tk.Label(tile, image=photo, bg=p["surface_alt"], bd=0)
            image_label.image = photo
            image_label.pack(fill=tk.BOTH, expand=True, pady=(self._px(3), 0))
        else:
            image_label = tk.Label(
                tile, text=(doc.file.rsplit(".", 1)[-1].upper() if "." in doc.file else "ДОК"),
                bg=p["surface_alt"], fg=p["text_faint"], font=self._font(13, True),
                height=4,
            )
            image_label.pack(fill=tk.BOTH, expand=True, pady=(self._px(3), 0))
        caption = tk.Label(
            tile, text=doc.label, bg=p["surface_alt"], fg=p["text_dim"],
            font=self._font(7), justify="center",
            wraplength=max(self._px(90), thumb_w - self._px(4)),
        )
        caption.pack(fill=tk.X, padx=self._px(3), pady=(self._px(1), self._px(3)))

        # галочка выбора в правом верхнем углу плитки, рядом с превью;
        # у портретных сканов справа остаётся поля, поэтому чекбокс не
        # перекрывает сам документ
        key = self._doc_key(expert, doc)
        var = tk.BooleanVar(value=bool(self._doc_checked.get(key)))
        self._doc_vars[key] = var
        check = self._check(
            tile, var, lambda: self._on_doc_toggle(expert, doc, var))
        check.place(relx=1.0, x=-self._px(3), y=self._px(3), anchor="ne")

        for widget in (tile, image_label, caption):
            widget.bind("<Button-1>", lambda _e, d=doc: self._open_doc(d))
            widget.bind("<MouseWheel>", self._on_docs_wheel, add="+")
        return tile

    def _thumb(self, path):
        """Миниатюра плитки: сначала кэш 240 px, иначе уменьшаем превью на лету."""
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
        if self._parent_configure_id is not None:
            try:
                self.master.unbind("<Configure>", self._parent_configure_id)
            except Exception:
                pass
            self._parent_configure_id = None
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
