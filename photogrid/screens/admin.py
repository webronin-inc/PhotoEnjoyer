"""Админка внутри программы (видна только администратору).

Вкладки: Обзор · Пользователи · AI · Ключи · Логи · Библиотека · Новости · Сервер.
Все данные берутся с сервера; действия записываются там же в журнал аудита.

Оформление — общий HUD (``ai_hud``): тёмные панели с уголками, моно-лейблы,
магентовая полоса активной вкладки. Таблицы умеют сортировку по клику на
заголовок, фильтр в шапке, чередование строк и пустое состояние. Формы
проверяют поля на месте (подпись под полем + красная рамка), блокируются на
время запроса и показывают тост об успехе.
"""
import re
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, ttk

from .. import fx, icons
from ..account import library as lib
from ..account.api import ApiError, NetworkError
from ..ui_widgets import SegmentedControl, _blend_hex, rounded_rect
from . import ai_hud, dialogs
from .hud_pages import HudTabs, ScrollArea, mono as hud_mono

EVENT_TYPES = ["", "app_start", "app_exit", "login", "register", "key_activated", "error",
               "export_save", "export_copy", "template_apply", "library_install",
               "batch_run", "editor_open", "pdf_export", "watermark_apply", "caption_style"]
EVENT_NAMES = {"app_start": "запуск", "app_exit": "выход", "login": "вход", "register": "регистрация",
               "key_activated": "активация ключа", "error": "ошибка", "export_save": "сохранение",
               "export_copy": "копирование", "template_apply": "шаблон", "library_install": "из библиотеки",
               "batch_run": "пакетная", "editor_open": "редактор", "pdf_export": "PDF",
               "watermark_apply": "водяной знак", "caption_style": "подписи"}
LIC_NAMES = {"active": "активна", "expired": "истекла", "revoked": "отозвана", "none": "нет"}
TOPUP_NAMES = {"pending": "ожидает", "approved": "подтверждена", "rejected": "отклонена"}


def _ts(ts, fmt="%d.%m.%Y %H:%M"):
    return time.strftime(fmt, time.localtime(ts)) if ts else "—"


def _num_text(value):
    """Число с пробелами по разрядам: 2000000 → «2 000 000», мусор → «—»."""
    try:
        return f"{int(value):,}".replace(",", " ")
    except (TypeError, ValueError):
        return "—"


def _pick(data, *keys, default=None):
    """Первое непустое поле из списка: сервер может называть поля по-разному."""
    if not isinstance(data, dict):
        return default
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return default


def _topup_login(item):
    """Логин из заявки на пополнение (поле или вложенный объект user)."""
    name = _pick(item, "username", "login", "user_name")
    if name:
        return str(name)
    user = item.get("user") if isinstance(item, dict) else None
    if isinstance(user, dict):
        return str(_pick(user, "username", "login", "name", default="—"))
    return str(user) if user else "—"


def _btn(parent, p, text, cmd, danger=False, primary=False, width=None):
    """Кнопка действия в HUD-стиле (класс ``tk.Button`` — его ищут тесты)."""
    fg = "#ffffff" if danger else ("#04141A" if primary else p["text"])
    b = tk.Button(parent, text=text, command=cmd, bd=0, relief="flat",
                  cursor="hand2",
                  bg=ai_hud.RED if danger else (p["accent"] if primary else p["surface_alt"]),
                  fg=fg,
                  activebackground=(ai_hud.mix(ai_hud.RED, "#ffffff", 0.2) if danger
                                    else p["accent_hi"] if primary else p["surface_hi"]),
                  activeforeground=("#ffffff" if danger else
                                    ("#04141A" if primary else p["text"])),
                  disabledforeground=p["dim"], font=ai_hud.font_mono(9, True),
                  padx=12, pady=7, highlightthickness=0, takefocus=1,
                  highlightbackground=p["border"])
    if width:
        b.configure(width=width)
    return b


def _entry(parent, p, width=16, var=None):
    return tk.Entry(parent, textvariable=var, width=width, bg=p["panel2"], fg=p["text"],
                    insertbackground=p["accent_hi"], relief="flat", bd=0,
                    font=ai_hud.font_text(10),
                    highlightthickness=1, highlightbackground=p["border"],
                    highlightcolor=p["accent"])


def _mark_entry(entry, invalid, message=None):
    """Красная рамка поля и подпись ошибки под ним (без модальных окон)."""
    try:
        entry.configure(highlightbackground=ai_hud.RED if invalid else ai_hud.BORDER,
                        highlightcolor=ai_hud.RED if invalid else ai_hud.CYAN)
    except tk.TclError:
        return
    holder = getattr(entry, "_error_label", None)
    if holder is None:
        holder = tk.Label(entry.master, text="", bg=entry.master.cget("bg"),
                          fg=ai_hud.RED, font=ai_hud.font_mono(8), anchor="w",
                          justify="left")
        entry._error_label = holder
    if invalid and message:
        holder.configure(text=str(message))
        try:
            holder.pack(fill=tk.X, pady=(2, 0))
        except tk.TclError:
            pass
    else:
        try:
            holder.pack_forget()
        except tk.TclError:
            pass


def _apply_hud_style(root):
    """Тёмные ttk-таблицы админки.

    На Windows тема ``vista`` игнорирует фон строк Treeview, поэтому на время
    жизни админки включаем ``clam``; при уходе с раздела возвращаем прежнюю
    тему, чтобы не перекрашивать остальное приложение.
    """
    try:
        style = ttk.Style(root)
        style.theme_use("clam")
        row_h = max(20, int(round(tkfont.Font(font=ai_hud.font_text(9)).
                                  metrics("linespace") * 1.55)))
        style.configure("Hud.Treeview", background=ai_hud.PANEL,
                        fieldbackground=ai_hud.PANEL, foreground=ai_hud.TEXT,
                        borderwidth=0, rowheight=row_h,
                        font=ai_hud.font_text(9))
        style.configure("Hud.Treeview.Heading", background=ai_hud.PANEL2,
                        foreground=ai_hud.MUTED, relief="flat",
                        font=ai_hud.font_mono(8, True), padding=(6, 6))
        style.map("Hud.Treeview",
                  background=[("selected", ai_hud.mix(ai_hud.PANEL2, ai_hud.MAGENTA, 0.35))],
                  foreground=[("selected", ai_hud.TEXT)])
        style.map("Hud.Treeview.Heading",
                  background=[("active", ai_hud.mix(ai_hud.PANEL2, ai_hud.CYAN, 0.18))],
                  foreground=[("active", ai_hud.TEXT)])
        style.configure("Hud.Vertical.TScrollbar", background=ai_hud.PANEL2,
                        troughcolor=ai_hud.BG, bordercolor=ai_hud.BORDER,
                        arrowcolor=ai_hud.MUTED)
        style.configure("Hud.Horizontal.TScrollbar", background=ai_hud.PANEL2,
                        troughcolor=ai_hud.BG, bordercolor=ai_hud.BORDER,
                        arrowcolor=ai_hud.MUTED)
        style.configure("TCombobox", fieldbackground=ai_hud.PANEL2,
                        background=ai_hud.PANEL2, foreground=ai_hud.TEXT,
                        arrowcolor=ai_hud.MUTED, bordercolor=ai_hud.BORDER,
                        selectbackground=ai_hud.PANEL2,
                        selectforeground=ai_hud.TEXT)
    except Exception:
        pass


def _setup_hud_style(root):
    try:
        previous = ttk.Style(root).theme_use()
    except Exception:
        previous = None
    _apply_hud_style(root)
    return previous


def _sort_key(value):
    """Ключ сортировки: числа по величине, даты по времени, остальное текстом."""
    text = str(value if value is not None else "").strip()
    if text in ("", "—"):
        return (9, "")
    if "∞" in text or text.lower() == "бессрочно":
        return (0, float("inf"))
    cleaned = (text.replace(" ", "").replace("\u00a0", "")
               .replace("₽", "").replace(",", "."))
    try:
        return (0, float(cleaned))
    except ValueError:
        pass
    for fmt in ("%d.%m.%Y %H:%M", "%d.%m.%Y", "%H:%M"):
        try:
            return (1, time.mktime(time.strptime(text, fmt)))
        except (ValueError, OverflowError):
            continue
    return (2, text.lower())


class _Table(tk.Frame):
    """HUD-таблица: сортировка по клику, фильтр в шапке, пустое состояние.

    Внутри — штатный ``ttk.Treeview``: действия админки и тесты работают с ним
    как раньше (``get_children``, ``item``, ``selection_set``), а оформление и
    поиск живут в обёртке.
    """

    def __init__(self, parent, p, columns, widths, height=12, *, search=True,
                 empty_text="Пока пусто", name="таблица"):
        super().__init__(parent, bg=p["bg"])
        self.p = p
        self.columns = list(columns)
        self.widths = list(widths)
        self.rows = {}
        self._all_rows = []
        self._sort_col = None
        self._sort_desc = False
        self._empty_text = empty_text
        self._name = name
        self._loading = False

        # --- шапка таблицы: фильтр/поиск + счётчик
        self.header = tk.Frame(self, bg=p["bg"])
        self.header.pack(fill=tk.X, pady=(0, 4))
        self.filter_var = tk.StringVar()
        if search:
            tk.Label(self.header, text="ФИЛЬТР", bg=p["bg"], fg=p["dim"],
                     font=ai_hud.font_mono(7, True)).pack(side=tk.LEFT, padx=(0, 6))
            self.filter_entry = _entry(self.header, p, 24, self.filter_var)
            self.filter_entry.pack(side=tk.LEFT, ipady=3)
            self.filter_entry.bind("<Escape>", lambda e: (self.filter_var.set(""), "break")[1])
            self.clear_btn = tk.Button(
                self.header, text="×", command=lambda: self.filter_var.set(""),
                bg=p["bg"], fg=p["dim"], bd=0, relief="flat", cursor="hand2",
                activebackground=p["bg"], activeforeground=p["accent"],
                font=ai_hud.font_mono(10), padx=4, takefocus=0)
            self.clear_btn.pack(side=tk.LEFT, padx=(2, 8))
        else:
            self.filter_entry = None
        self.count_label = tk.Label(self.header, text="", bg=p["bg"], fg=p["dim"],
                                    font=ai_hud.font_mono(8), anchor="e")
        self.count_label.pack(side=tk.RIGHT)

        # --- тело таблицы и пустое состояние
        self.body = tk.Frame(self, bg=p["panel"])
        self.body.pack(fill=tk.BOTH, expand=True)
        self.tree = ttk.Treeview(self.body, columns=[c[0] for c in columns],
                                 show="headings", height=height,
                                 selectmode="browse", style="Hud.Treeview")
        for index, ((key, title), w) in enumerate(zip(columns, widths)):
            self.tree.heading(key, text=title,
                              command=lambda k=key: self._sort_by(k))
            self.tree.column(key, width=w, anchor="w", stretch=(w >= 120))
        self.vsb = tk.Scrollbar(self.body, orient="vertical",
                                command=self.tree.yview, bg=ai_hud.PANEL2,
                                troughcolor=ai_hud.BG, activebackground=ai_hud.BORDER_HI,
                                bd=0, highlightthickness=0, width=10, relief="flat")
        self.hsb = tk.Scrollbar(self.body, orient="horizontal",
                                command=self.tree.xview, bg=ai_hud.PANEL2,
                                troughcolor=ai_hud.BG, activebackground=ai_hud.BORDER_HI,
                                bd=0, highlightthickness=0, relief="flat")
        self.tree.configure(yscrollcommand=self.vsb.set,
                            xscrollcommand=self.hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.vsb.grid(row=0, column=1, sticky="ns")
        self.hsb.grid(row=1, column=0, sticky="ew")
        self.body.rowconfigure(0, weight=1)
        self.body.columnconfigure(0, weight=1)

        self.empty = tk.Label(self.body, text="", bg=ai_hud.PANEL,
                              fg=ai_hud.MUTED, font=ai_hud.font_mono(9),
                              justify="center")
        self.empty.place(relx=0.5, rely=0.5, anchor="center")
        self.empty.lift()

        self.tree.tag_configure("row_odd", background=ai_hud.mix(
            ai_hud.PANEL, ai_hud.PANEL2, 0.55))
        self.tree.tag_configure("row_even", background=ai_hud.PANEL)
        self.filter_var.trace_add("write", lambda *a: self._apply_filter())

    # ---- данные
    def set(self, rows):
        self._loading = False
        self._all_rows = list(rows)
        self._apply_filter()
        return self

    def set_loading(self, text="Загрузка…"):
        """Скелетон на время загрузки.

        Если в таблице уже есть строки (обновление после действия), их не
        выкидываем: пользователь не видит «мигания» и не теряет выделение, а
        свежие данные заменят их, когда придут.
        """
        self._loading = True
        if self._all_rows:
            self.count_label.configure(text="обновление…")
            return
        self._all_rows = []
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        self.empty.configure(text=text)
        try:
            self.empty.place(relx=0.5, rely=0.5, anchor="center")
        except tk.TclError:
            pass
        self.count_label.configure(text="")

    def _filtered(self):
        needle = " ".join(self.filter_var.get().split()).lower() if self.filter_entry else ""
        if not needle:
            return list(self._all_rows)
        tokens = needle.split()
        result = []
        for row in self._all_rows:
            blob = " ".join(str(v) for v in row[1]).lower()
            if all(token in blob for token in tokens):
                result.append(row)
        return result

    def _apply_filter(self):
        rows = self._filtered()
        if self._sort_col is not None:
            index = self._sort_col
            rows.sort(key=lambda row: _sort_key(row[1][index]),
                      reverse=self._sort_desc)
        self._render(rows)

    def _render(self, rows):
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        for index, (key, values, data) in enumerate(rows):
            iid = self.tree.insert("", "end", values=values,
                                   tags=("row_odd" if index % 2 else "row_even",))
            self.rows[iid] = data
        total = len(self._all_rows)
        shown = len(rows)
        if self._loading:
            text = "Загрузка…"
        elif not shown:
            text = ("Ничего не найдено" if self.filter_entry
                    and self.filter_var.get().strip() else self._empty_text)
        else:
            text = ""
        self.empty.configure(text=text)
        try:
            if text:
                self.empty.place(relx=0.5, rely=0.5, anchor="center")
                self.empty.lift()
            else:
                self.empty.place_forget()
        except tk.TclError:
            pass
        self.count_label.configure(
            text=(f"{shown} из {total}" if shown != total else f"{total}") if total else "")

    def _sort_by(self, key):
        keys = [c[0] for c in self.columns]
        try:
            index = keys.index(key)
        except ValueError:
            return
        if self._sort_col == index:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_col, self._sort_desc = index, False
        for pos, (col_key, title) in enumerate(self.columns):
            arrow = ""
            if pos == self._sort_col:
                arrow = " ▼" if self._sort_desc else " ▲"
            try:
                self.tree.heading(col_key, text=title + arrow)
            except tk.TclError:
                pass
        self._apply_filter()

    def selected(self):
        sel = self.tree.selection()
        return self.rows.get(sel[0]) if sel else None


class _Field(tk.Frame):
    """Поле формы HUD: подпись слева/сверху, рамка, ошибка под полем."""

    def __init__(self, parent, p, label, var, *, width=16, label_width=0,
                 inline=True):
        bg = parent.cget("bg") if hasattr(parent, "cget") else p["surface"]
        super().__init__(parent, bg=bg)
        self.p = p
        self.var = var
        self.label_text = label
        if inline:
            # Подпись и поле — в отдельной строке, ошибка пакуется под ней,
            # а не справа от поля (pack side=left иначе уводит её вбок).
            self._row = tk.Frame(self, bg=bg)
            self._row.pack(fill=tk.X)
            self.label = tk.Label(self._row, text=label, bg=bg, fg=p["text"],
                                  font=ai_hud.font_text(10),
                                  width=label_width or 0, anchor="w")
            self.label.pack(side=tk.LEFT)
            self.entry = _entry(self._row, p, width, var)
            self.entry.pack(side=tk.LEFT, ipady=4)
        else:
            self.label = tk.Label(self, text=label, bg=bg, fg=p["muted"],
                                  font=ai_hud.font_mono(8, True), anchor="w")
            self.label.pack(fill=tk.X)
            self.entry = _entry(self, p, width, var)
            self.entry.pack(fill=tk.X, ipady=5)
            self._row = self
        self.error = tk.Label(self, text="", bg=bg, fg=ai_hud.RED,
                              font=ai_hud.font_mono(8), anchor="w",
                              justify="left")
        self._error_shown = False

    def set_error(self, message):
        self.entry.configure(highlightbackground=ai_hud.RED,
                             highlightcolor=ai_hud.RED)
        self.error.configure(text=str(message))
        if not self._error_shown:
            self.error.pack(fill=tk.X, pady=(2, 0))
            self._error_shown = True

    def clear_error(self):
        self.entry.configure(highlightbackground=self.p["border"],
                             highlightcolor=self.p["accent"])
        self.error.configure(text="")
        if self._error_shown:
            self.error.pack_forget()
            self._error_shown = False

    def set_enabled(self, enabled):
        try:
            self.entry.configure(state="normal" if enabled else "disabled")
        except tk.TclError:
            pass


class _ProgressBar(tk.Frame):
    """Небольшой HUD-индикатор долгой операции: текст + бегущая полоса."""

    def __init__(self, parent, p):
        bg = parent.cget("bg")
        super().__init__(parent, bg=bg)
        self.p = p
        self.label = tk.Label(self, text="", bg=bg, fg=p["muted"],
                              font=ai_hud.font_mono(8), anchor="w")
        self.label.pack(fill=tk.X)
        self.canvas = tk.Canvas(self, height=5, bg=p["panel2"],
                                highlightthickness=0, takefocus=0)
        self.canvas.pack(fill=tk.X, pady=(2, 0))
        self._pos = 0.0
        self._job = None
        self._hide_job = None
        self._running = False
        self.bind("<Destroy>", self._on_destroy, add="+")

    def start(self, text="Выполняется…"):
        self.label.configure(text=text, fg=self.p["muted"])
        if self._hide_job is not None:
            try:
                self.after_cancel(self._hide_job)
            except Exception:
                pass
            self._hide_job = None
        try:
            if not self.winfo_ismapped():
                self.pack(fill=tk.X, pady=(4, 0))
        except tk.TclError:
            pass
        self._running = True
        self._tick()

    def set_text(self, text):
        self.label.configure(text=str(text))

    def _tick(self):
        if not self._running:
            return
        try:
            width = max(20, self.canvas.winfo_width())
            self.canvas.delete("all")
            self.canvas.create_rectangle(0, 0, width, 5,
                                         fill=self.p["panel2"], outline="")
            self._pos = (self._pos + 0.035) % 1.25
            span = max(18, width * 0.28)
            x = self._pos * (width + span) - span
            self.canvas.create_rectangle(x, 0, x + span, 5,
                                         fill=ai_hud.CYAN, outline="")
            self._job = self.after(40, self._tick)
        except tk.TclError:
            self._job = None

    def stop(self, text=None, error=False):
        self._running = False
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except Exception:
                pass
            self._job = None
        try:
            self.canvas.delete("all")
            if text:
                self.label.configure(text=str(text),
                                     fg=ai_hud.RED if error else ai_hud.LIME)
            if self._hide_job is not None:
                try:
                    self.after_cancel(self._hide_job)
                except Exception:
                    pass
            self._hide_job = self.after(1800, self._hide)
        except tk.TclError:
            pass

    def _hide(self):
        self._hide_job = None
        if not self._running:
            try:
                self.pack_forget()
            except tk.TclError:
                pass

    def _on_destroy(self, event):
        if event.widget is not self:
            return
        self._running = False
        for job in (self._job, self._hide_job):
            if job is not None:
                try:
                    self.after_cancel(job)
                except Exception:
                    pass
        self._job = self._hide_job = None


class _TabsStrip(tk.Frame):
    """Горизонтальные HUD-вкладки с прокруткой, если они не влезают."""

    def __init__(self, master, options, variable, p):
        super().__init__(master, bg=p["bg"])
        self.p = p
        self.variable = variable
        try:
            _measure = tkfont.Font(font=ai_hud.font_mono(8, True))
            _tabs_h = _measure.metrics("linespace") + 2 * 5 + 4
        except Exception:
            _tabs_h = 26
        self.canvas = tk.Canvas(self, bg=p["bg"], highlightthickness=0,
                                height=_tabs_h, takefocus=0)
        self.tabs = HudTabs(self.canvas, options, variable=variable)
        self._item = self.canvas.create_window((0, 0), window=self.tabs,
                                               anchor="nw")
        self.canvas.configure(scrollregion=(0, 0, self.tabs._total_w,
                                            self.tabs._h))
        self.canvas.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.left_btn = tk.Button(self, text="‹", command=lambda: self._scroll(-1),
                                  bg=p["panel2"], fg=p["muted"], bd=0,
                                  relief="flat", cursor="hand2",
                                  activebackground=p["surface_hi"],
                                  activeforeground=p["accent"],
                                  font=ai_hud.font_mono(10, True), padx=6,
                                  takefocus=0)
        self.right_btn = tk.Button(self, text="›", command=lambda: self._scroll(1),
                                   bg=p["panel2"], fg=p["muted"], bd=0,
                                   relief="flat", cursor="hand2",
                                   activebackground=p["surface_hi"],
                                   activeforeground=p["accent"],
                                   font=ai_hud.font_mono(10, True), padx=6,
                                   takefocus=0)
        self._overflow = False
        self.canvas.bind("<Configure>", lambda _e: self._sync(), add="+")
        for widget in (self.canvas, self.tabs):
            widget.bind("<Shift-MouseWheel>", self._on_wheel, add="+")
            widget.bind("<MouseWheel>", self._on_wheel, add="+")
        self._trace_id = variable.trace_add(
            "write", lambda *a: self._ensure_active_soon())
        self.bind("<Destroy>", self._on_destroy, add="+")

    def _ensure_active_soon(self):
        try:
            if self.winfo_exists():
                self.after(10, self._ensure_active)
        except tk.TclError:
            pass

    def _on_destroy(self, event):
        if event.widget is self and self._trace_id is not None:
            try:
                self.variable.trace_remove("write", self._trace_id)
            except Exception:
                pass
            self._trace_id = None

    def _sync(self):
        width = max(1, self.canvas.winfo_width())
        overflow = self.tabs._total_w > width + 1
        if overflow != self._overflow:
            self._overflow = overflow
            # Порядок pack важен: если canvas уже растянут, кнопки стрелок,
            # упакованные после него, оказываются за правым краем. Перепаковываем
            # canvas последним, когда место действительно нужно.
            self.canvas.pack_forget()
            self.left_btn.pack_forget()
            self.right_btn.pack_forget()
            if overflow:
                self.right_btn.pack(side=tk.RIGHT, padx=(4, 0))
                self.left_btn.pack(side=tk.RIGHT, padx=(4, 0))
            self.canvas.pack(side=tk.LEFT, fill=tk.X, expand=True)
            if not overflow:
                self.canvas.xview_moveto(0)
        self.canvas.configure(scrollregion=(0, 0, self.tabs._total_w,
                                            self.tabs._h))

    def _on_wheel(self, event):
        if getattr(event, "state", 0) & 0x1:           # Shift + колесо
            delta = getattr(event, "delta", 0)
            if delta:
                self._scroll(1 if delta < 0 else -1)
            return "break"
        # Без Shift обычное колесо тоже листает вкладки, если есть запас:
        # вертикального списка здесь нет, событие не должно пропадать.
        if self._overflow:
            delta = getattr(event, "delta", 0)
            if delta:
                self._scroll(1 if delta < 0 else -1)
                return "break"
        return None

    def _scroll(self, direction):
        if not self._overflow:
            return
        width = max(1, self.canvas.winfo_width())
        step = 0.22 if direction > 0 else -0.22
        try:
            self.canvas.xview_scroll(int(direction * max(40, width * 0.35)), "units")
        except tk.TclError:
            pass
        self.canvas.xview_moveto(max(0.0, min(1.0, self.canvas.xview()[0] + step)))
        self._ensure_active()

    def _ensure_active(self):
        if not self._overflow:
            return
        key = self.tabs.get()
        cell = self.tabs._cells.get(key)
        if not cell:
            return
        x0, x1, _label = cell
        total = max(1, self.tabs._total_w)
        width = max(1, self.canvas.winfo_width())
        start = self.canvas.xview()[0] * total
        if x0 < start:
            self.canvas.xview_moveto(x0 / total)
        elif x1 > start + width:
            self.canvas.xview_moveto(max(0.0, (x1 - width) / total))


def build_admin_view(parent, app):
    # Админка всегда тёмная HUD-страница, независимо от темы хаба.
    p = dict(ai_hud.HUD)
    s = app.session
    root = tk.Frame(parent, bg=p["bg"])
    if s is None or not s.is_admin:
        tk.Label(root, text="Раздел доступен только администратору", bg=p["bg"], fg=p["text_dim"],
                 font=("Segoe UI", 12)).pack(expand=True)
        return root
    _previous_ttk_theme = _setup_hud_style(root)
    if _previous_ttk_theme and _previous_ttk_theme != "clam":
        def _restore_theme(_event=None):
            try:
                ttk.Style(root).theme_use(_previous_ttk_theme)
            except Exception:
                pass

        def _apply_theme(_event=None):
            _apply_hud_style(root)

        root.bind("<Map>", lambda e: _apply_theme() if e.widget is root else None,
                  add="+")
        root.bind("<Unmap>", lambda e: _restore_theme() if e.widget is root else None,
                  add="+")
        root.bind("<Destroy>", lambda e: _restore_theme() if e.widget is root else None,
                  add="+")
    api = s.api

    def call(method, path, data=None, query=None, raw=None, done=None, toast=None,
             on_finish=None):
        def work():
            return api.admin(method, path, data=data, query=query, raw=raw)

        def ok(res):
            if toast:
                app.toasts.show(toast, kind="success")
            if done:
                done(res)
            if on_finish:
                on_finish(True)

        def fail(e):
            msg = e.message if isinstance(e, ApiError) else (
                "Нет связи с сервером" if isinstance(e, NetworkError) else str(e))
            app.toasts.show(msg, kind="error")
            if on_finish:
                on_finish(False)
        app.run_task(work, ok, fail)

    # ------------------------------------------------------------ шапка (HUD)
    # Меню админки — киберпанк-HUD независимо от темы хаба: тёмная полоса,
    # моно-лейблы, тонкие рамки, угловые скобки, магентовая активная вкладка.
    hud = ai_hud.HUD
    head_panel = ai_hud.HudPanel(root, bg=hud["bg"], border=hud["border"],
                                 brackets=True)
    head_panel.pack(fill=tk.X, padx=8, pady=(6, 0))
    head = tk.Frame(head_panel.content, bg=hud["bg"])
    head.pack(fill=tk.X, padx=12, pady=(9, 8))
    ic = tk.Canvas(head, width=48, height=48, bg=hud["bg"],
                   highlightthickness=0, bd=0, takefocus=0)
    ic.pack(side=tk.LEFT)
    icons.draw_neon(ic, "shield", 24, 24, size=26, color=ai_hud.RED, glow=0.85)
    box = tk.Frame(head, bg=hud["bg"])
    box.pack(side=tk.LEFT, padx=(8, 0))
    tk.Label(box, text="ECO BURO SYSTEM // АДМИНКА", bg=hud["bg"],
             fg=hud["muted"], font=hud_mono(8, True), anchor="w"
             ).pack(anchor="w")
    tk.Label(box, text="АДМИНКА", bg=hud["bg"], fg=hud["text"],
             font=hud_mono(14, True), anchor="w").pack(anchor="w")
    tk.Label(head, text="СИСТЕМНЫЙ РАЗДЕЛ · ОПЕРАЦИИ И ЖУРНАЛ",
             bg=hud["bg"], fg=hud["dim"], font=hud_mono(8), anchor="e"
             ).pack(side=tk.RIGHT, padx=(0, 4))
    ai_hud.Chip(head, 1.0, "ADMIN", fg=ai_hud.RED, bg=hud["panel2"],
                border=ai_hud.mix(ai_hud.RED, hud["panel2"], 0.35),
                padx=8, pady=2).pack(side=tk.RIGHT, padx=(0, 10))

    tabs_panel = ai_hud.HudPanel(root, bg=hud["bg"], border=hud["border"],
                                 brackets=True)
    tabs_panel.pack(fill=tk.X, padx=8, pady=(4, 8))
    tab_var = tk.StringVar(value="overview")
    tabs_strip = _TabsStrip(
        tabs_panel.content,
        [("overview", "Обзор"), ("users", "Пользователи"),
         ("ai", "AI"), ("keys", "Ключи"), ("logs", "Логи"),
         ("library", "Библиотека"), ("word", "Word"),
         ("news", "Новости"), ("server", "Сервер")],
        tab_var, p)
    tabs_strip.pack(fill=tk.X, padx=8, pady=6)
    tabs = tabs_strip.tabs
    holder = tk.Frame(root, bg=p["bg"])
    holder.pack(fill=tk.BOTH, expand=True, padx=8)
    pages = {}

    # ============================================================ ОБЗОР
    def page_overview(f):
        grid = tk.Frame(f, bg=p["bg"])
        grid.pack(fill=tk.X)
        cards = {}
        spec = [("users", "Пользователей", "users", "violet"), ("active_licenses", "Активных лицензий", "key", "pink"),
                ("expiring_7d", "Истекают за 7 дней", "alert", "orange"), ("online_24h", "Были за 24 ч", "user", "cyan"),
                ("keys_unused", "Свободных ключей", "key", "lime"), ("devices", "Устройств", "server", "blue"),
                ("events_24h", "Событий за 24 ч", "chart", "violet"), ("failed_logins_24h", "Неудачных входов", "ban", "red")]
        for i, (k, title, kind, hue) in enumerate(spec):
            c = tk.Frame(grid, bg=p["surface"], highlightthickness=1,
                         highlightbackground=p["border"])
            c.grid(row=i // 4, column=i % 4, padx=6, pady=6, sticky="nsew")
            grid.columnconfigure(i % 4, weight=1, uniform="s")
            tk.Frame(c, bg=icons.NEON[hue], height=2).pack(fill=tk.X)
            cv = tk.Canvas(c, width=44, height=44, bg=p["surface"], highlightthickness=0)
            cv.pack(side=tk.LEFT, padx=(10, 0), pady=10)
            icons.draw_neon(cv, kind, 22, 22, size=20, color=icons.NEON[hue], glow=0.75)
            col = tk.Frame(c, bg=p["surface"])
            col.pack(side=tk.LEFT, padx=(2, 12))
            num = tk.Label(col, text="…", bg=p["surface"], fg=p["text"],
                           font=ai_hud.font_mono(18, True))
            num.pack(anchor="w")
            tk.Label(col, text=title, bg=p["surface"], fg=p["muted"],
                     font=ai_hud.font_mono(8)).pack(anchor="w")
            cards[k] = num
        chart = tk.Canvas(f, height=190, bg=p["surface"], highlightthickness=1, highlightbackground=p["border"])
        chart.pack(fill=tk.X, padx=6, pady=(10, 6))
        top = tk.Label(f, text="", bg=p["bg"], fg=p["text_dim"], font=("Segoe UI", 9), justify="left", anchor="w")
        top.pack(fill=tk.X, padx=8)

        def draw(ov):
            for k, lab in cards.items():
                lab.configure(text=str(ov.get(k, "—")))
            chart.delete("all")
            series = ov["series"]
            w, h = max(chart.winfo_width(), 700), 190
            mx = max([d["events"] for d in series] + [1])
            bw = (w - 60) / len(series)
            chart.create_text(14, 14, text="События и входы за 14 дней", anchor="w", fill=p["text"],
                              font=("Segoe UI", 10, "bold"))
            for i, d in enumerate(series):
                x = 30 + i * bw
                for val, col, off in ((d["events"], icons.NEON["violet"], 0), (d["logins"], icons.NEON["cyan"], bw * 0.42)):
                    bh = (h - 70) * (val / mx)
                    rounded_rect(chart, x + off, h - 28 - bh, x + off + bw * 0.38, h - 28, radius=3,
                                 fill=_blend_hex(col, p["surface"], 0.9), outline="")
                chart.create_text(x + bw * 0.4, h - 14, text=_ts(d["day"], "%d.%m"), fill=p["text_faint"],
                                  font=("Segoe UI", 8))
            tops = ", ".join(f"{EVENT_NAMES.get(t['type'], t['type'])}: {t['c']}" for t in ov["top_events"])
            top.configure(text="Популярные события за неделю — " + (tops or "пока нет данных"))

        def refresh():
            for lab in cards.values():
                lab.configure(text="…")
            call("GET", "/overview", done=draw,
                 on_finish=lambda ok: None if ok else [
                     lab.configure(text="—") for lab in cards.values()])
        f.refresh = refresh
        return f

    # ============================================================ ПОЛЬЗОВАТЕЛИ
    def page_users(f):
        bar = tk.Frame(f, bg=p["bg"])
        bar.pack(fill=tk.X, pady=(0, 6))
        q = tk.StringVar()
        tk.Label(bar, text="ПОИСК", bg=p["bg"], fg=p["dim"],
                 font=ai_hud.font_mono(7, True)).pack(side=tk.LEFT, padx=(0, 6))
        e = _entry(bar, p, 26, q)
        e.pack(side=tk.LEFT, ipady=4)
        e.bind("<Return>", lambda ev: f.refresh())
        _btn(bar, p, "Найти", lambda: f.refresh()).pack(side=tk.LEFT, padx=(8, 0))
        table = _Table(f, p, [("u", "Логин"), ("r", "Роль"), ("l", "Лицензия"), ("e", "До"), ("d", "Устр."),
                              ("ll", "Последний вход"), ("n", "Заметка")], [150, 80, 100, 100, 60, 130, 200],
                       name="Пользователи")
        table.pack(fill=tk.BOTH, expand=True)
        acts = tk.Frame(f, bg=p["bg"])
        acts.pack(fill=tk.X, pady=(8, 0))

        def sel():
            u = table.selected()
            if not u:
                app.set_status("Сначала выберите пользователя в таблице")
            return u

        def act(action, data=None, toast="Готово", after=None):
            u = sel()
            if u:
                call("POST", f"/users/{u['id']}/{action}", data or {}, toast=toast,
                     done=after or (lambda r: f.refresh()))

        def ban():
            u = sel()
            if not u:
                return
            if u["banned"]:
                return act("unban", toast="Разблокирован")
            dialogs.ask(app, "Блокировка", [("reason", "Причина (необязательно)", "", False)],
                        lambda v: act("ban", {"reason": v["reason"]}, "Заблокирован"), ok_text="Заблокировать")

        def extend():
            def go(v):
                try:
                    d = int(v["days"])
                except ValueError:
                    return "Введите число дней (можно отрицательное)"
                act("extend", {"days": d}, f"Срок изменён на {d} дн.")
            if sel():
                dialogs.ask(app, "Продлить лицензию", [("days", "На сколько дней", "30", False)], go)

        def devices():
            def go(v):
                try:
                    act("set-devices", {"max_devices": int(v["n"])}, "Лимит обновлён")
                except ValueError:
                    return "Введите число"
            if sel():
                dialogs.ask(app, "Лимит устройств", [("n", "От 1 до 50", "1", False)], go)

        def reset_pw():
            u = sel()
            if not u:
                return

            def shown(r):
                dialogs.show_text(app, "Временный пароль", r["new_password"], note=(
                    f"Передайте пароль пользователю {u['username']}: при входе программа попросит "
                    "задать свой."))
            dialogs.confirm(app, "Сбросить пароль?", f"Для {u['username']} будет создан новый "
                            "временный пароль.", lambda: act("reset-password", after=shown))

        def delete():
            u = sel()
            if u:
                dialogs.confirm(app, "Удалить пользователя?", f"{u['username']} и все его данные "
                                "будут удалены безвозвратно.", lambda: act("delete", toast="Удалён"),
                                danger=True, ok_text="Удалить")

        def note():
            u = sel()
            if u:
                dialogs.ask(app, "Заметка", [("n", "Текст", u.get("note", ""), False)],
                            lambda v: act("note", {"note": v["n"]}, "Сохранено"))

        def role():
            u = sel()
            if u:
                new = "user" if u["role"] == "admin" else "admin"
                dialogs.confirm(app, "Сменить роль?", f"{u['username']} станет «{new}».",
                                lambda: act("set-role", {"role": new}, "Роль изменена"))

        buttons = (("Заблокировать / разблокировать", ban, False), ("Продлить…", extend, False),
                                  ("Бессрочно", lambda: act("unlimited", toast="Лицензия бессрочная"), False),
                                  ("Отозвать лицензию", lambda: act("revoke-license", toast="Лицензия отозвана"), False),
                                  ("Лимит устройств…", devices, False),
                                  ("Сбросить устройства", lambda: act("reset-devices", toast="Устройства сброшены"), False),
                                  ("Новый пароль", reset_pw, False), ("Заметка", note, False),
                                  ("Роль", role, False), ("Удалить", delete, True))
        for i, (text, cmd, danger) in enumerate(buttons):       # два ряда, чтобы всё влезало
            _btn(acts, p, text, cmd, danger).grid(row=i // 5, column=i % 5, sticky="ew",
                                                  padx=(0, 6), pady=3)
        for c in range(5):
            acts.columnconfigure(c, weight=1, uniform="ab")


        def draw(res):
            rows = []
            for u in res["items"]:
                lic = LIC_NAMES.get(u["license"], u["license"])
                if u["banned"]:
                    lic = "заблокирован"
                rows.append((u["id"], (u["username"], u["role"], lic,
                                       "бессрочно" if (u["expires"] is None and u["license"] == "active") else _ts(u["expires"], "%d.%m.%Y"),
                                       f"{u['devices']}/{u['max_devices']}", _ts(u["last_login"]), u["note"]), u))
            table.set(rows)

        def refresh():
            table.set_loading("Загружаем пользователей…")
            call("GET", "/users", query={"q": q.get()}, done=draw,
                 on_finish=lambda ok: None if ok else table.set([]))
        f.refresh = refresh
        f.table = table
        f.search_var = q
        return f

    # ============================================================ КЛЮЧИ
    def page_keys(f):
        form = tk.Frame(f, bg=p["bg"])
        form.pack(fill=tk.X, pady=(0, 4))
        vars_ = {"count": tk.StringVar(value="1"), "days": tk.StringVar(value="30"),
                 "dev": tk.StringVar(value="1"), "plan": tk.StringVar(value="Стандарт"),
                 "note": tk.StringVar()}
        fields = {}
        for label, key, w in (("Штук", "count", 5), ("Дней (0 — бессрочно)", "days", 7),
                              ("Устройств", "dev", 5), ("Тариф", "plan", 14),
                              ("Заметка", "note", 18)):
            field = _Field(form, p, label, vars_[key], width=w, inline=False)
            field.pack(side=tk.LEFT, padx=(0, 12), anchor="n")
            fields[key] = field
        act_row = tk.Frame(f, bg=p["bg"])
        act_row.pack(fill=tk.X, pady=(0, 6))
        # Кнопка выпуска — внизу панели формы, как «Сохранить» в остальных.
        issue_btn = _btn(act_row, p, "Выпустить", lambda: issue(), primary=True)
        issue_btn.pack(side=tk.LEFT)
        key_status = tk.Label(act_row, text="", bg=p["bg"], fg=p["muted"],
                              font=ai_hud.font_mono(8), anchor="w")
        key_status.pack(side=tk.LEFT, padx=(10, 0))
        progress = _ProgressBar(f, p)
        progress.pack(fill=tk.X, pady=(0, 4))
        progress.pack_forget()

        def issue():
            for field in fields.values():
                field.clear_error()
            errors = False
            body = {}
            for key, label, minimum, parse in (
                    ("count", "Штук", 1, int), ("days", "Дней", 0, int),
                    ("dev", "Устройств", 1, int)):
                raw = vars_[key].get().strip().replace(" ", "")
                try:
                    value = parse(raw)
                    if value < minimum:
                        raise ValueError
                except (TypeError, ValueError):
                    fields[key].set_error("Целое число" +
                                          (f", не меньше {minimum}" if minimum else ""))
                    errors = True
                    continue
                body["count" if key == "count" else
                     "days" if key == "days" else "max_devices"] = value
            if errors:
                key_status.configure(text="Проверьте выделенные поля", fg=ai_hud.RED)
                return
            body["plan"] = vars_["plan"].get().strip() or "Стандарт"
            body["note"] = vars_["note"].get().strip()
            key_status.configure(text="Выпускаем ключи…", fg=p["muted"])
            issue_btn.configure(state="disabled")
            for field in fields.values():
                field.set_enabled(False)
            progress.start("Выпускаем ключи…")

            def shown(r):
                text = "\n".join(r["keys"])
                dialogs.show_text(app, "Ключи выпущены", text, note="Скопируйте и передайте пользователям. "
                                  "Каждый ключ работает один раз.")
                f.refresh()

            def finish(ok):
                issue_btn.configure(state="normal")
                for field in fields.values():
                    field.set_enabled(True)
                if ok:
                    key_status.configure(text="Готово", fg=ai_hud.LIME)
                    progress.stop("Ключи выпущены")
                else:
                    key_status.configure(text="Не удалось выпустить ключи", fg=ai_hud.RED)
                    progress.stop("Ошибка запроса", error=True)
            call("POST", "/keys", body, done=shown, on_finish=finish)

        table = _Table(f, p, [("k", "Ключ"), ("pl", "Тариф"), ("d", "Дней"), ("v", "Устр."), ("s", "Статус"),
                              ("u", "Кто активировал"), ("c", "Создан"), ("n", "Заметка")],
                       [170, 100, 60, 60, 110, 130, 120, 160], name="Ключи")
        table.pack(fill=tk.BOTH, expand=True)
        acts = tk.Frame(f, bg=p["bg"])
        acts.pack(fill=tk.X, pady=(8, 0))

        def revoke():
            k = table.selected()
            if k:
                dialogs.confirm(app, "Отозвать ключ?", f"{k['key']} перестанет работать.", lambda: call(
                    "POST", f"/keys/{k['key']}/revoke", {}, toast="Ключ отозван", done=lambda r: f.refresh()),
                    danger=True, ok_text="Отозвать")

        def copy():
            k = table.selected()
            if k:
                app.root.clipboard_clear()
                app.root.clipboard_append(k["key"])
                app.set_status("Ключ скопирован")
        _btn(acts, p, "Копировать ключ", copy).pack(side=tk.LEFT, padx=(0, 6))
        _btn(acts, p, "Отозвать", revoke, True).pack(side=tk.LEFT)

        def draw(res):
            rows = []
            for k in res["items"]:
                st = "отозван" if k["revoked"] else ("использован" if k["used_by"] else "свободен")
                rows.append((k["key"], (k["key"], k["plan"], k["days"] or "∞", k["max_devices"], st,
                                        k.get("used_by_name") or "", _ts(k["created_at"], "%d.%m.%Y"), k["note"]), k))
            table.set(rows)

        def refresh():
            table.set_loading("Загружаем ключи…")
            call("GET", "/keys", done=draw,
                 on_finish=lambda ok: None if ok else table.set([]))
        f.refresh = refresh
        f.table = table
        f.fields = fields
        f.issue_button = issue_btn
        f.status = key_status
        return f

    # ============================================================ ЛОГИ
    def page_logs(f):
        bar = tk.Frame(f, bg=p["bg"])
        bar.pack(fill=tk.X, pady=(0, 6))
        user = tk.StringVar()
        etype = tk.StringVar()
        tk.Label(bar, text="Пользователь", bg=p["bg"], fg=p["muted"],
                 font=ai_hud.font_mono(8)).pack(side=tk.LEFT, padx=(0, 4))
        _entry(bar, p, 16, user).pack(side=tk.LEFT, ipady=4, padx=(0, 12))
        tk.Label(bar, text="Событие", bg=p["bg"], fg=p["muted"],
                 font=ai_hud.font_mono(8)).pack(side=tk.LEFT, padx=(0, 4))
        cb = ttk.Combobox(bar, textvariable=etype, values=EVENT_TYPES, width=16,
                          state="readonly")
        cb.pack(side=tk.LEFT, padx=(0, 12))
        state = {"offset": 0}
        info = tk.Label(bar, text="", bg=p["bg"], fg=p["dim"],
                        font=ai_hud.font_mono(8))
        table = _Table(f, p, [("t", "Время"), ("u", "Пользователь"), ("e", "Событие"), ("v", "Версия"), ("d", "Данные")],
                       [140, 140, 130, 90, 400], name="Журнал")
        progress = _ProgressBar(f, p)
        progress.pack(fill=tk.X, pady=(4, 0))
        progress.pack_forget()

        def query():
            return {"user": user.get(), "type": etype.get(), "limit": 100, "offset": state["offset"]}

        def draw(res):
            rows = [(e["id"], (_ts(e["ts"]), e["username"] or "—", EVENT_NAMES.get(e["type"], e["type"]),
                               e["version"], e["data"]), e) for e in res["items"]]
            table.set(rows)
            info.configure(text=f"{state['offset'] + 1 if res['items'] else 0}–{state['offset'] + len(res['items'])} из {res['total']}")
            state["total"] = res["total"]

        def page(delta):
            state["offset"] = max(0, min(state["offset"] + delta, max(0, state.get("total", 0) - 1)))
            f.refresh(keep=True)

        def export():
            path = filedialog.asksaveasfilename(parent=app.root, defaultextension=".csv", initialfile="events.csv",
                                                filetypes=[("CSV", "*.csv")])
            if not path:
                return

            def work():
                data, _ = api.request("GET", "/admin/events.csv", query={k: v for k, v in query().items()
                                                                           if k in ("user", "type")}, want_bytes=True,
                                      timeout=30)
                with open(path, "wb") as fh:
                    fh.write(data)
            progress.start("Экспортируем журнал в CSV…")

            def ok(_r):
                progress.stop("CSV сохранён")
                app.toasts.show("CSV сохранён", kind="success")

            def fail(e):
                progress.stop("Не удалось сохранить CSV", error=True)
                app.toasts.show(str(e), kind="error")
            app.run_task(work, ok, fail)
        _btn(bar, p, "Показать", lambda: (state.update(offset=0), f.refresh(keep=True)), primary=True).pack(side=tk.LEFT)
        _btn(bar, p, "Экспорт CSV", export).pack(side=tk.LEFT, padx=(8, 0))
        info.pack(side=tk.RIGHT)
        _btn(bar, p, "›", lambda: page(100)).pack(side=tk.RIGHT, padx=(4, 8))
        _btn(bar, p, "‹", lambda: page(-100)).pack(side=tk.RIGHT)
        table.pack(fill=tk.BOTH, expand=True)

        def refresh(keep=False):
            if not keep:
                state["offset"] = 0
            table.set_loading("Загружаем журнал…")
            call("GET", "/events", query=query(), done=draw,
                 on_finish=lambda ok: None if ok else table.set([]))
        f.refresh = refresh
        f.table = table
        return f

    # ============================================================ БИБЛИОТЕКА
    def page_library(f):
        table = _Table(f, p, [("n", "Название"), ("i", "ID"), ("c", "Шаблонов"), ("v", "Версия"), ("a", "Автор"),
                              ("d", "Скачиваний"), ("t", "Загружен")], [200, 150, 80, 70, 120, 90, 130],
                       name="Библиотека")
        acts = tk.Frame(f, bg=p["bg"])
        acts.pack(fill=tk.X, pady=(0, 8))
        table.pack(fill=tk.BOTH, expand=True)
        progress = _ProgressBar(f, p)
        progress.pack(fill=tk.X, pady=(4, 0))
        progress.pack_forget()

        def upload():
            path = filedialog.askopenfilename(parent=app.root, filetypes=[("Пакет шаблонов", "*.zip")])
            if not path:
                return
            progress.start("Загружаем пакет…")

            def work():
                with open(path, "rb") as fh:
                    data = fh.read()
                return api.admin("POST", "/library", raw=data)

            def ok(_res):
                progress.stop("Пакет загружен")
                app.toasts.show("Пакет загружен", kind="success")
                f.refresh()

            def fail(e):
                msg = e.message if isinstance(e, ApiError) else str(e)
                progress.stop("Не удалось загрузить пакет", error=True)
                app.toasts.show(msg, kind="error")
            app.run_task(work, ok, fail)

        def from_mine():
            from .templates import _load_user_templates
            mine = _load_user_templates()
            if not mine:
                return app.set_status("Сначала сохраните свои шаблоны в разделе «Шаблоны»")

            def go(v):
                pid = v["id"].strip().lower()
                if not v["name"].strip():
                    return "Введите название"
                data = lib.build_pack(pid, v["name"].strip(), v["desc"], s.username, mine)
                call("POST", "/library", raw=data, toast=f"Опубликовано шаблонов: {len(mine)}",
                     done=lambda r: f.refresh())
            dialogs.ask(app, "Опубликовать мои шаблоны", [("id", "ID (латиница, цифры, - и _)", "my-pack", False),
                                                         ("name", "Название пакета", "", False),
                                                         ("desc", "Описание", "", False)], go,
                        text=f"В пакет войдут все ваши шаблоны ({len(mine)}).", ok_text="Опубликовать", width=460)

        def delete():
            k = table.selected()
            if k:
                dialogs.confirm(app, "Удалить пакет?", f"«{k['name']}» исчезнет из библиотеки у всех.",
                                lambda: call("DELETE", f"/library/{k['id']}", toast="Удалено",
                                             done=lambda r: f.refresh()), danger=True, ok_text="Удалить")
        _btn(acts, p, "Опубликовать мои шаблоны…", from_mine, primary=True).pack(side=tk.LEFT)
        _btn(acts, p, "Загрузить .zip…", upload).pack(side=tk.LEFT, padx=(8, 0))
        _btn(acts, p, "Удалить", delete, True).pack(side=tk.LEFT, padx=(8, 0))

        def draw(res):
            table.set([(i["id"], (i["name"], i["id"], i["count"], i["version"], i["author"], i["downloads"],
                                  _ts(i["created_at"], "%d.%m.%Y")), i) for i in res["items"]])

        def _lib_list(cb):
            app.run_task(lambda: api.library(), lambda items: cb({"items": items}),
                         lambda e: (table.set([]),
                                    app.toasts.show(str(e), kind="error")))

        def refresh():
            table.set_loading("Загружаем библиотеку…")
            _lib_list(draw)
        f.refresh = refresh
        f.table = table
        return f

    # ============================================================ НОВОСТИ
    def page_news(f):
        form = tk.Frame(f, bg=p["bg"])
        form.pack(fill=tk.X, pady=(0, 6))
        title = tk.StringVar()
        body = tk.StringVar()
        level = tk.StringVar(value="info")
        pinned = tk.BooleanVar(value=False)
        title_field = _Field(form, p, "Заголовок", title, width=22, inline=False)
        title_field.pack(side=tk.LEFT, padx=(0, 10), anchor="n")
        body_field = _Field(form, p, "Текст", body, width=40, inline=False)
        body_field.pack(side=tk.LEFT, padx=(0, 10), anchor="n")
        level_box = tk.Frame(form, bg=p["bg"])
        level_box.pack(side=tk.LEFT, padx=(0, 10), anchor="n")
        tk.Label(level_box, text="Уровень", bg=p["bg"], fg=p["muted"],
                 font=ai_hud.font_mono(8)).pack(anchor="w")
        SegmentedControl(level_box, {**p, "surface": p["bg"]},
                         [("info", "Инфо"), ("warn", "Важно"),
                          ("success", "Радость")],
                         variable=level).pack(anchor="w")
        tk.Checkbutton(form, text="Закрепить", variable=pinned, bg=p["bg"],
                       fg=p["text"], selectcolor=p["surface_alt"],
                       activebackground=p["bg"], activeforeground=p["text"],
                       highlightthickness=0, bd=0,
                       font=ai_hud.font_text(9)).pack(side=tk.LEFT, anchor="n",
                                                      pady=(18, 0))
        act_row = tk.Frame(f, bg=p["bg"])
        act_row.pack(fill=tk.X, pady=(0, 6))
        publish_btn = _btn(act_row, p, "Опубликовать", lambda: publish(),
                           primary=True)
        publish_btn.pack(side=tk.LEFT)
        news_status = tk.Label(act_row, text="", bg=p["bg"], fg=p["muted"],
                               font=ai_hud.font_mono(8), anchor="w")
        news_status.pack(side=tk.LEFT, padx=(10, 0))
        progress = _ProgressBar(f, p)
        progress.pack(fill=tk.X, pady=(4, 0))
        progress.pack_forget()

        def publish():
            title_field.clear_error()
            if not title.get().strip():
                title_field.set_error("Нужен заголовок")
                news_status.configure(text="Заполните обязательное поле", fg=ai_hud.RED)
                return
            if len(title.get().strip()) > 120:
                title_field.set_error("Не длиннее 120 символов")
                return
            publish_btn.configure(state="disabled")
            progress.start("Публикуем…")
            news_status.configure(text="Публикуем…", fg=p["muted"])

            def finish(ok):
                publish_btn.configure(state="normal")
                if ok:
                    news_status.configure(text="Опубликовано", fg=ai_hud.LIME)
                    progress.stop("Опубликовано")
                else:
                    news_status.configure(text="Не удалось опубликовать", fg=ai_hud.RED)
                    progress.stop("Ошибка запроса", error=True)
            call("POST", "/announcements", {"title": title.get().strip(),
                                            "body": body.get(), "level": level.get(),
                                            "pinned": pinned.get()},
                 toast="Опубликовано",
                 done=lambda r: (title.set(""), body.set(""), f.refresh()),
                 on_finish=finish)

        table = _Table(f, p, [("t", "Дата"), ("h", "Заголовок"), ("b", "Текст"), ("l", "Уровень"), ("p", "Закреплено")],
                       [110, 220, 420, 90, 90], height=7, name="Новости")
        table.pack(fill=tk.BOTH, expand=True)
        acts = tk.Frame(f, bg=p["bg"])
        acts.pack(fill=tk.X, pady=(8, 0))
        _btn(acts, p, "Удалить выбранную", lambda: (lambda a: a and call(
            "DELETE", f"/announcements/{a['id']}", toast="Удалено", done=lambda r: f.refresh()))(table.selected()),
             True).pack(side=tk.LEFT)

        def draw(items):
            table.set([(a["id"], (_ts(a["ts"], "%d.%m.%Y"), a["title"], a["body"], a["level"],
                                  "да" if a["pinned"] else ""), a) for a in items])

        def refresh():
            table.set_loading("Загружаем новости…")
            app.run_task(lambda: api.announcements(), draw,
                         lambda e: (table.set([]),
                                    app.toasts.show(str(e), kind="error")))
        f.refresh = refresh
        f.table = table
        f.title_field = title_field
        f.publish_button = publish_btn
        f.status = news_status
        return f

    # ============================================================ СЕРВЕР
    def page_server(f):
        form = tk.Frame(f, bg=p["surface"], highlightthickness=1,
                        highlightbackground=p["border"])
        form.pack(fill=tk.X, pady=(0, 8))
        inner = tk.Frame(form, bg=p["surface"])
        inner.pack(fill=tk.X, padx=16, pady=10)
        tk.Label(inner, text="НАСТРОЙКИ СЕРВЕРА", bg=p["surface"],
                 fg=p["muted"], font=ai_hud.font_mono(8, True)).pack(anchor="w",
                                                                    pady=(0, 4))
        sv = {k: tk.StringVar() for k in ("maintenance_text", "min_version", "latest_version", "download_url",
                                          "support_contact", "motd")}
        maint = tk.StringVar(value="off")
        row = tk.Frame(inner, bg=p["surface"])
        row.pack(fill=tk.X, pady=3)
        tk.Label(row, text="Технические работы", bg=p["surface"], fg=p["text"],
                 font=ai_hud.font_text(10), width=24, anchor="w").pack(side=tk.LEFT)
        SegmentedControl(row, p, [("off", "Выкл"), ("on", "Вкл")],
                         variable=maint).pack(side=tk.LEFT)
        fields = {}
        for key, label in (("maintenance_text", "Текст для пользователей"),
                           ("min_version", "Минимальная версия программы"),
                           ("latest_version", "Последняя версия"),
                           ("download_url", "Ссылка на скачивание"),
                           ("support_contact", "Контакт поддержки"),
                           ("motd", "Сообщение на экране входа")):
            field = _Field(inner, p, label, sv[key], width=60, label_width=30,
                           inline=True)
            field.pack(fill=tk.X, pady=3)
            fields[key] = field

        status = tk.Label(inner, text="", bg=p["surface"], fg=p["muted"],
                          font=ai_hud.font_mono(8), anchor="w", justify="left",
                          wraplength=820)
        status.pack(fill=tk.X, pady=(6, 0))
        progress = _ProgressBar(inner, p)
        progress.pack(fill=tk.X, pady=(2, 0))
        progress.pack_forget()
        save_btn = _btn(inner, p, "Сохранить", lambda: save(), primary=True)
        save_btn.pack(anchor="w", pady=(8, 0))

        def validate():
            for field in fields.values():
                field.clear_error()
            errors = []
            for key in ("min_version", "latest_version"):
                value = sv[key].get().strip()
                if value and not re.fullmatch(r"\d+(\.\d+){1,3}", value):
                    fields[key].set_error("Формат: 1.2.3.4")
                    errors.append(key)
            min_v = sv["min_version"].get().strip()
            latest = sv["latest_version"].get().strip()
            if min_v and latest and re.fullmatch(r"\d+(\.\d+){1,3}", min_v) \
                    and re.fullmatch(r"\d+(\.\d+){1,3}", latest):
                from ..version import compare
                if compare(latest, min_v) < 0:
                    fields["latest_version"].set_error(
                        "Не может быть меньше минимальной версии")
                    errors.append("latest_version")
            url = sv["download_url"].get().strip()
            if url and not re.match(r"https?://", url, re.I):
                fields["download_url"].set_error("Нужна ссылка https://…")
                errors.append("download_url")
            if maint.get() == "on" and not sv["maintenance_text"].get().strip():
                fields["maintenance_text"].set_error(
                    "Заполните текст — его увидят пользователи")
                errors.append("maintenance_text")
            if len(sv["motd"].get().strip()) > 240:
                fields["motd"].set_error("Не длиннее 240 символов")
                errors.append("motd")
            if errors:
                status.configure(text="Проверьте выделенные поля", fg=ai_hud.RED)
                return False
            return True

        def save():
            if not validate():
                return
            body = {k: v.get().strip() for k, v in sv.items()}
            body["maintenance"] = maint.get() == "on"
            save_btn.configure(state="disabled")
            for field in fields.values():
                field.set_enabled(False)
            status.configure(text="Сохраняем настройки…", fg=p["muted"])
            progress.start("Сохраняем настройки сервера…")

            def finish(ok):
                save_btn.configure(state="normal")
                for field in fields.values():
                    field.set_enabled(True)
                if ok:
                    status.configure(text="Сохранено", fg=ai_hud.LIME)
                    progress.stop("Сохранено")
                else:
                    status.configure(text="Не удалось сохранить", fg=ai_hud.RED)
                    progress.stop("Ошибка запроса", error=True)
            call("POST", "/settings", body, toast="Настройки сохранены",
                 done=lambda r: status.configure(text="Сохранено",
                                                fg=ai_hud.LIME),
                 on_finish=finish)

        tk.Label(f, text="ЖУРНАЛ ДЕЙСТВИЙ АДМИНИСТРАТОРОВ", bg=p["bg"],
                 fg=p["dim"], font=ai_hud.font_mono(8, True)).pack(
            anchor="w", pady=(4, 4))
        audit = _Table(f, p, [("t", "Время"), ("a", "Кто"), ("x", "Действие"), ("g", "Объект"), ("d", "Детали")],
                       [130, 110, 150, 160, 300], height=8, name="Аудит")
        audit.pack(fill=tk.BOTH, expand=True)

        def draw_settings(res):
            st = res["settings"]
            for k in sv:
                sv[k].set(st.get(k, ""))
            maint.set("on" if st.get("maintenance") == "1" else "off")
            for field in fields.values():
                field.clear_error()
            status.configure(text="")
            f.settings_loaded = True

        def refresh():
            status.configure(text="Загружаем настройки…", fg=p["muted"])
            audit.set_loading("Загружаем журнал…")
            call("GET", "/settings", done=draw_settings,
                 on_finish=lambda ok: None if ok else status.configure(
                     text="Не удалось загрузить настройки", fg=ai_hud.RED))
            call("GET", "/audit", done=lambda r: audit.set(
                [(i, (_ts(a["ts"]), a["admin"] or "—", a["action"], a["target"], a["detail"]), a)
                 for i, a in enumerate(r["items"])]),
                on_finish=lambda ok: None if ok else audit.set([]))
        f.refresh = refresh
        f.fields = fields
        f.save_button = save_btn
        f.status = status
        f.audit_table = audit
        f.maint_var = maint
        return f

    # ============================================================ WORD
    def page_word(f):
        """Описание установщика Word 2021 для модуля «Word» (само описание подписывается
        сервером; сам файл лежит на вашем файловом хосте по https)."""
        box = tk.Frame(f, bg=p["surface"], highlightthickness=1, highlightbackground=p["border"])
        box.pack(fill=tk.X, pady=(0, 8))
        inner = tk.Frame(box, bg=p["surface"])
        inner.pack(fill=tk.X, padx=16, pady=12)
        enabled = tk.StringVar(value="off")
        sv = {k: tk.StringVar() for k in ("target", "match", "url", "sha256", "size", "filename",
                                          "args", "notes")}
        entries = {}
        sv["target"].set("Word 2021")
        sv["match"].set("2021")
        row = tk.Frame(inner, bg=p["surface"])
        row.pack(fill=tk.X, pady=3)
        tk.Label(row, text="Выдавать пользователям", bg=p["surface"], fg=p["text"],
                 font=("Segoe UI", 10), width=26, anchor="w").pack(side=tk.LEFT)
        SegmentedControl(row, p, [("off", "Выкл"), ("on", "Вкл")], variable=enabled).pack(side=tk.LEFT)
        for key, label, w in (("target", "Название версии", 24), ("match", "Признак «подходит» (через запятую)", 24),
                              ("url", "Ссылка на установщик (https)", 64), ("sha256", "SHA-256 файла", 64),
                              ("size", "Размер, байт", 16), ("filename", "Имя файла (.exe / .msi)", 28),
                              ("args", "Аргументы запуска ({config} — файл настроек)", 48),
                              ("notes", "Примечание для пользователя", 48)):
            r = tk.Frame(inner, bg=p["surface"])
            r.pack(fill=tk.X, pady=3)
            tk.Label(r, text=label, bg=p["surface"], fg=p["text"], font=("Segoe UI", 10), width=26,
                     anchor="w").pack(side=tk.LEFT)
            entry = _entry(r, p, w, sv[key])
            entry.pack(side=tk.LEFT, ipady=4)
            entries[key] = entry
        rx = tk.Frame(inner, bg=p["surface"])
        rx.pack(fill=tk.X, pady=3)
        tk.Label(rx, text="Файл настроек (config.xml)", bg=p["surface"], fg=p["text"],
                 font=("Segoe UI", 10), width=26, anchor="nw").pack(side=tk.LEFT)
        xml = tk.Text(rx, width=64, height=5, bg=p["surface_alt"], fg=p["text"], relief="flat", bd=0,
                      font=("Consolas", 9), insertbackground=p["text"], padx=8, pady=6,
                      highlightthickness=1, highlightbackground=p["border"])
        xml.pack(side=tk.LEFT)
        status = tk.Label(inner, text="", bg=p["surface"], fg=p["text_dim"], font=("Segoe UI", 9),
                          anchor="w", justify="left", wraplength=760)
        status.pack(fill=tk.X, pady=(6, 0))
        progress = _ProgressBar(inner, p)
        progress.pack(fill=tk.X, pady=(4, 0))
        progress.pack_forget()

        def fill_from_file(path):
            import hashlib
            import os

            def work():
                h = hashlib.sha256()
                with open(path, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
                return h.hexdigest(), os.path.getsize(path), os.path.basename(path)

            def done(res):
                sv["sha256"].set(res[0])
                sv["size"].set(str(res[1]))
                sv["filename"].set(res[2])
                progress.stop("Контрольная сумма посчитана")
                status.configure(text="Контрольная сумма и размер посчитаны. Не забудьте нажать «Сохранить».")
            status.configure(text="Считаем контрольную сумму… (большой файл — до минуты)")
            progress.start("Считаем SHA-256…")
            app.run_task(work, done, lambda e: (
                progress.stop("Не удалось прочитать файл", error=True),
                status.configure(text=f"Не удалось прочитать файл: {e}")))

        def pick():
            path = filedialog.askopenfilename(parent=app.root, filetypes=[("Установщик", "*.exe *.msi"), ("Все файлы", "*.*")])
            if path:
                fill_from_file(path)

        def save():
            for entry in entries.values():
                _mark_entry(entry, False)
            errors = False
            if enabled.get() == "on":
                url = sv["url"].get().strip()
                if url and not re.match(r"https?://", url, re.I):
                    _mark_entry(entries["url"], True, "Нужна ссылка https://…")
                    errors = True
                sha = sv["sha256"].get().strip()
                if sha and not re.fullmatch(r"[0-9a-fA-F]{64}", sha):
                    _mark_entry(entries["sha256"], True,
                                "64 шестнадцатеричных символа")
                    errors = True
                size = sv["size"].get().strip()
                if size and not size.isdigit():
                    _mark_entry(entries["size"], True, "Размер — целое число байт")
                    errors = True
                if not sv["filename"].get().strip():
                    _mark_entry(entries["filename"], True, "Укажите имя файла")
                    errors = True
            if errors:
                status.configure(text="Проверьте выделенные поля", fg=ai_hud.RED)
                return
            body = {"enabled": enabled.get() == "on", **{k: v.get() for k, v in sv.items()},
                    "config_xml": xml.get("1.0", "end").strip()}
            save_btn.configure(state="disabled")
            progress.start("Сохраняем описание установщика…")
            status.configure(text="Сохраняем…", fg=p["muted"])

            def finish(ok):
                save_btn.configure(state="normal")
                if ok:
                    status.configure(text="Сохранено.", fg=ai_hud.LIME)
                    progress.stop("Сохранено")
                else:
                    status.configure(text="Не удалось сохранить", fg=ai_hud.RED)
                    progress.stop("Ошибка запроса", error=True)
            call("POST", "/software/word", body,
                 toast="Описание установщика сохранено",
                 done=lambda r: status.configure(text="Сохранено.", fg=ai_hud.LIME),
                 on_finish=finish)

        bar = tk.Frame(inner, bg=p["surface"])
        bar.pack(fill=tk.X, pady=(10, 0))
        save_btn = _btn(bar, p, "Сохранить", save, primary=True)
        save_btn.pack(side=tk.LEFT)
        _btn(bar, p, "Выбрать файл и посчитать SHA-256…", pick).pack(side=tk.LEFT, padx=(8, 0))
        tk.Label(f, text="Установщик должен лежать на вашем сервере и открываться по https. Здесь хранится только его "
                         "описание: ссылка, контрольная сумма и параметры — их подписывает сервер, поэтому программа "
                         "запустит только тот файл, который вы указали. Лицензия Microsoft Office — на вашей стороне.",
                 bg=p["bg"], fg=p["text_faint"], font=("Segoe UI", 9), justify="left", wraplength=900,
                 anchor="w").pack(fill=tk.X, padx=4)

        def draw(res):
            pk = res["package"]
            enabled.set("on" if pk.get("enabled") else "off")
            for k in sv:
                v = pk.get(k, "")
                sv[k].set(", ".join(v) if isinstance(v, list) and k == "match" else
                          " ".join(v) if isinstance(v, list) else str(v if v not in (None, 0) else ""))
            for entry in entries.values():
                _mark_entry(entry, False)
            xml.delete("1.0", "end")
            xml.insert("1.0", pk.get("config_xml", ""))
            status.configure(text="")

        def refresh():
            status.configure(text="Загружаем описание установщика…", fg=p["muted"])
            call("GET", "/software/word", done=draw,
                 on_finish=lambda ok: None if ok else status.configure(
                     text="Не удалось загрузить описание", fg=ai_hud.RED))
        f.refresh = refresh
        f.fill_from_file = fill_from_file
        f.fields = entries
        f.save_button = save_btn
        f.status = status
        return f

    # ============================================================ AI
    def page_ai(f):
        """AI-ассистент: балансы пользователей, заявки на пополнение и настройки.

        Слева — таблица пользователей с балансами и заявки, справа — форма
        настроек. Если сервер старый (на /admin/ai/* отвечает 404), вместо
        вкладки показываем «Функция появится после обновления сервера» и
        дальше просто ничего не запрашиваем.
        """
        state = {"legacy": False}

        body = tk.Frame(f, bg=p["bg"])
        body.pack(fill=tk.BOTH, expand=True)
        # плашка для старого сервера: показывается вместо обычного содержимого
        notice = tk.Frame(f, bg=p["bg"])
        tk.Label(notice, text="Функция появится после обновления сервера",
                 bg=p["bg"], fg=p["muted"], font=ai_hud.font_mono(11)).pack(expand=True)

        def show_legacy():
            if state["legacy"]:
                return
            state["legacy"] = True
            for widget in (left_scroll, right_scroll):
                try:
                    widget.pack_forget()
                except tk.TclError:
                    pass
            # ttk.Treeview внутри Canvas-окна остаётся «mapped» даже после
            # скрытия родителя — прячем сами таблицы, чтобы старая вкладка не
            # мигала пустыми списками.
            for table in (users, topups):
                try:
                    table.tree.grid_remove()
                except tk.TclError:
                    pass
            body.pack_forget()
            notice.pack(fill=tk.BOTH, expand=True)

        def fail(e):
            # 404 — не поломка, а «сервер ещё не обновлён»: молча меняем вкладку
            if isinstance(e, ApiError) and e.status == 404:
                show_legacy()
                return
            msg = e.message if isinstance(e, ApiError) else (
                "Нет связи с сервером" if isinstance(e, NetworkError) else str(e))
            app.toasts.show(msg, kind="error")

        def get(path, query=None, done=None, on_finish=None):
            def ok(res):
                if done:
                    done(res)
                if on_finish:
                    on_finish(True)

            def bad(e):
                print("[DBG] get failed", path, repr(e))
                fail(e)
                if on_finish:
                    on_finish(False)
            def bad(e):
                fail(e)
                if on_finish:
                    on_finish(False)
            app.run_task(lambda: api.admin("GET", path, query=query), ok, bad)

        def post(path, data, done=None, toast=None, on_finish=None):
            def ok(res):
                if toast:
                    app.toasts.show(toast, kind="success")
                if done:
                    done(res)
                if on_finish:
                    on_finish(True)

            def bad(e):
                fail(e)
                if on_finish:
                    on_finish(False)
            app.run_task(lambda: api.admin("POST", path, data=data), ok, bad)

        def section(parent, text):
            tk.Label(parent, text=text, bg=p["bg"], fg=p["dim"],
                     font=ai_hud.font_mono(8, True)).pack(anchor="w", pady=(0, 4))

        cols = tk.Frame(body, bg=p["bg"])
        cols.pack(fill=tk.BOTH, expand=True)
        left_scroll = ScrollArea(cols, bg=p["bg"])
        left_scroll.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        left = left_scroll.content
        # Правая колонка настроек прокручивается: при 100–150 % и на невысоком
        # окне форма не обрезается, а все поля и кнопки остаются в иерархии.
        right_scroll = ScrollArea(cols, bg=p["bg"])
        right_scroll.pack(side=tk.LEFT, fill=tk.BOTH, padx=(16, 0))
        right = right_scroll.content

        # -------------------------------------------------- пользователи
        section(left, "ПОЛЬЗОВАТЕЛИ И БАЛАНСЫ")
        bar = tk.Frame(left, bg=p["bg"])
        bar.pack(fill=tk.X, pady=(0, 6))
        q = tk.StringVar()
        tk.Label(bar, text="Логин", bg=p["bg"], fg=p["muted"],
                 font=ai_hud.font_mono(8)).pack(side=tk.LEFT, padx=(0, 6))
        search = _entry(bar, p, 24, q)
        search.pack(side=tk.LEFT, ipady=5)
        search.bind("<Return>", lambda ev: load_users())
        _btn(bar, p, "Найти", lambda: load_users()).pack(side=tk.LEFT, padx=(8, 0))
        _btn(bar, p, "Обновить", lambda: refresh()).pack(side=tk.LEFT, padx=(6, 0))
        users_info = tk.Label(bar, text="", bg=p["bg"], fg=p["dim"],
                              font=ai_hud.font_mono(8))
        users_info.pack(side=tk.RIGHT)
        users = _Table(left, p, [("u", "Логин"), ("r", "Роль"), ("b", "Баланс токенов"),
                                 ("s", "Потрачено за всё время")], [150, 80, 150, 170],
                       height=7, name="AI-пользователи")
        users.pack(fill=tk.X)
        uacts = tk.Frame(left, bg=p["bg"])
        uacts.pack(fill=tk.X, pady=(6, 12))
        _btn(uacts, p, "Начислить", lambda: credit(1), primary=True).pack(side=tk.LEFT)
        _btn(uacts, p, "Списать", lambda: credit(-1)).pack(side=tk.LEFT, padx=(8, 0))

        # -------------------------------------------------- заявки
        section(left, "ЗАЯВКИ НА ПОПОЛНЕНИЕ")
        tbar = tk.Frame(left, bg=p["bg"])
        tbar.pack(fill=tk.X, pady=(0, 6))
        tfilter = tk.StringVar(value="pending")
        SegmentedControl(tbar, {**p, "surface": p["bg"]},
                         [("pending", "Ожидающие"), ("all", "Все")],
                         variable=tfilter, padx=12, pady=5).pack(side=tk.LEFT)
        tinfo = tk.Label(tbar, text="", bg=p["bg"], fg=p["dim"],
                         font=ai_hud.font_mono(8))
        tinfo.pack(side=tk.RIGHT)
        topups = _Table(left, p, [("t", "Дата"), ("u", "Логин"), ("a", "Сумма, ₽"),
                                  ("k", "Токенов"), ("n", "Заметка"), ("s", "Статус")],
                        [120, 110, 90, 110, 220, 100], height=5,
                        name="AI-заявки")
        topups.pack(fill=tk.BOTH, expand=True)
        tacts = tk.Frame(left, bg=p["bg"])
        tacts.pack(fill=tk.X, pady=(6, 0))
        _btn(tacts, p, "Подтвердить", lambda: approve(), primary=True).pack(side=tk.LEFT)
        _btn(tacts, p, "Отклонить", lambda: reject(), True).pack(side=tk.LEFT, padx=(8, 0))

        # -------------------------------------------------- настройки
        section(right, "НАСТРОЙКИ")
        box = tk.Frame(right, bg=p["surface"], highlightthickness=1, highlightbackground=p["border"])
        box.pack(fill=tk.BOTH, expand=True)
        inner = tk.Frame(box, bg=p["surface"])
        inner.pack(fill=tk.X, padx=14, pady=10)
        ai_vars = {k: tk.StringVar() for k in ("ai_model", "ai_trial_tokens",
                                               "ai_rub_per_million", "ai_max_tokens",
                                               "ai_min_charge")}
        ai_entries = {}
        enabled = tk.StringVar(value="off")
        row = tk.Frame(inner, bg=p["surface"])
        row.pack(fill=tk.X, pady=2)
        tk.Label(row, text="Функция включена", bg=p["surface"], fg=p["text"],
                 font=ai_hud.font_text(10), width=30, anchor="w").pack(side=tk.LEFT)
        SegmentedControl(row, p, [("off", "Выкл"), ("on", "Вкл")],
                         variable=enabled).pack(side=tk.LEFT)
        # Глубокое мышление: пользовательский тумблер в «Пульте» работает только
        # если администратор разрешил. Сервер при запрете принудительно ставит
        # thinking=disabled, что бы клиент ни прислал.
        thinking = tk.StringVar(value="off")
        trow = tk.Frame(inner, bg=p["surface"])
        trow.pack(fill=tk.X, pady=(2, 0))
        tk.Label(trow, text="Глубокое мышление разрешено", bg=p["surface"], fg=p["text"],
                 font=ai_hud.font_text(10), width=30, anchor="w").pack(side=tk.LEFT)
        SegmentedControl(trow, p, [("off", "Выкл"), ("on", "Вкл")],
                         variable=thinking).pack(side=tk.LEFT)
        thinking_hint = tk.Label(
            inner, text="Включает режим размышления модели. Дороже в 2–3 раза и "
                        "медленнее, но качественнее на сложных задачах. Если "
                        "выключено — пользователи не смогут включить его у себя.",
            bg=p["surface"], fg=p["dim"], font=ai_hud.font_text(9),
            justify="left", anchor="w", wraplength=430)
        thinking_hint.pack(fill=tk.X, pady=(0, 4))
        for key, label, width in (("ai_model", "Модель", 24),
                                  ("ai_trial_tokens", "Приветственный баланс, ток.", 12),
                                  ("ai_rub_per_million", "Рублей за 1 млн токенов", 12),
                                  ("ai_max_tokens", "Максимум токенов в ответе", 12),
                                  ("ai_min_charge", "Минимум токенов для запроса", 12)):
            r = tk.Frame(inner, bg=p["surface"])
            r.pack(fill=tk.X, pady=2)
            tk.Label(r, text=label, bg=p["surface"], fg=p["text"],
                     font=ai_hud.font_text(10), width=30, anchor="w").pack(side=tk.LEFT)
            entry = _entry(r, p, width, ai_vars[key])
            entry.pack(side=tk.LEFT, ipady=4)
            ai_entries[key] = entry

        def area(label, height):
            """Многострочное поле настроек (реквизиты, системная инструкция)."""
            r = tk.Frame(inner, bg=p["surface"])
            r.pack(fill=tk.X, pady=2)
            tk.Label(r, text=label, bg=p["surface"], fg=p["text"], font=("Segoe UI", 10),
                     width=30, anchor="nw").pack(side=tk.LEFT)
            t = tk.Text(r, width=34, height=height, bg=p["surface_alt"], fg=p["text"],
                        relief="flat", bd=0, font=("Consolas", 9), insertbackground=p["text"],
                        padx=8, pady=6, wrap="word", highlightthickness=1,
                        highlightbackground=p["border"])
            t.pack(side=tk.LEFT)
            return t

        pay = area("Реквизиты для оплаты", 3)
        prompt = area("Системная инструкция", 4)
        ai_status = tk.Label(inner, text="", bg=p["surface"], fg=p["text_dim"],
                             font=ai_hud.font_mono(8), justify="left",
                             wraplength=320, anchor="w")
        ai_status.pack(fill=tk.X, pady=(6, 0))
        ai_progress = _ProgressBar(inner, p)
        ai_progress.pack(fill=tk.X, pady=(2, 0))
        ai_progress.pack_forget()
        save_btn = _btn(inner, p, "Сохранить", lambda: save(), primary=True)
        save_btn.pack(anchor="w", pady=(6, 0))

        # -------------------------------------------------- подключение
        # Отдельный блок внутри карточки настроек: быстрая проверка ключа,
        # сети и прокси хостинга. Результат — строкой статуса, без диалогов.
        tk.Frame(inner, bg=p["border"], height=1).pack(fill=tk.X, pady=(8, 6))
        tk.Label(inner, text="ПОДКЛЮЧЕНИЕ", bg=p["surface"], fg=p["dim"],
                 font=ai_hud.font_mono(8, True)).pack(anchor="w", pady=(0, 4))
        ping_row = tk.Frame(inner, bg=p["surface"])
        ping_row.pack(fill=tk.X)
        ping_btn = _btn(ping_row, p, "Проверить подключение", lambda: ping())
        ping_btn.pack(side=tk.LEFT)
        ping_status = tk.Label(inner, text="", bg=p["surface"], fg=p["text_dim"],
                               font=ai_hud.font_mono(8), justify="left",
                               wraplength=310, anchor="w")
        ping_status.pack(fill=tk.X, pady=(4, 0))
        ping_progress = _ProgressBar(inner, p)
        ping_progress.pack(fill=tk.X, pady=(2, 0))
        ping_progress.pack_forget()

        # -------------------------------------------------- данные
        def draw_users(res):
            items = (res.get("items") if isinstance(res, dict) else res) or []
            rows = []
            for u in items:
                spent = _pick(u, "spent", "spent_tokens", "used_tokens", "used", "total_spent")
                rows.append((_pick(u, "id", "user_id"), (
                    _pick(u, "username", "login", "name", default="—"),
                    _pick(u, "role", default="user"),
                    _num_text(_pick(u, "balance", "tokens", default=0)),
                    _num_text(spent) if spent is not None else "—"), u))
            users.set(rows)
            users_info.configure(text=f"Пользователей: {len(rows)}")

        def draw_topups(res):
            items = (res.get("items") if isinstance(res, dict) else res) or []
            rows = []
            for t in items:
                st = t.get("status") or "pending"
                rows.append((t.get("id"), (
                    _ts(_pick(t, "ts", "created_at", default=0)),
                    _topup_login(t),
                    _num_text(_pick(t, "amount_rub", "amount", default=0)),
                    _num_text(_pick(t, "tokens", "expected_tokens", default=0)),
                    (_pick(t, "note", default="") or "")[:120],
                    TOPUP_NAMES.get(st, st)), t))
            topups.set(rows)
            pending = sum(1 for t in items if (t.get("status") or "pending") == "pending")
            tinfo.configure(text=f"Ожидают: {pending}" if tfilter.get() == "all"
                            else f"Заявок: {len(rows)}")

        def draw_settings(res):
            st = res.get("settings", res) if isinstance(res, dict) else {}

            def value(key):
                v = st.get(key)
                if isinstance(v, bool):
                    return "1" if v else "0"
                return "" if v is None else str(v)

            enabled.set("on" if value("ai_enabled").strip().lower() in ("1", "true", "on", "yes")
                        else "off")
            thinking.set("on" if value("ai_agent_thinking").strip().lower() in
                         ("1", "true", "on", "yes") else "off")
            for key in ai_vars:
                ai_vars[key].set(value(key))
            for entry in ai_entries.values():
                _mark_entry(entry, False)
            pay.delete("1.0", "end")
            pay.insert("1.0", value("ai_pay_details"))
            prompt.delete("1.0", "end")
            prompt.insert("1.0", value("ai_system_prompt"))

        def load_users():
            users.set_loading("Загружаем пользователей…")
            get("/ai/users", query={"q": q.get().strip()}, done=draw_users,
                on_finish=lambda ok: None if ok else users.set([]))

        def load_topups():
            topups.set_loading("Загружаем заявки…")
            get("/ai/topups", query={"status": tfilter.get()}, done=draw_topups,
                on_finish=lambda ok: None if ok else topups.set([]))

        def refresh():
            if state["legacy"]:
                return
            load_users()
            load_topups()
            get("/ai/settings", done=draw_settings)

        tfilter.trace_add("write", lambda *a: load_topups())

        # -------------------------------------------------- действия
        def credit(sign):
            u = users.selected()
            if not u:
                return app.set_status("Сначала выберите пользователя в таблице")
            login = _pick(u, "username", "login", default="пользователь")
            balance = _num_text(_pick(u, "balance", "tokens", default=0))
            action = "Начислить" if sign > 0 else "Списать"

            def go(v):
                raw = str(v["tokens"]).replace(" ", "").replace("\u00a0", "")
                try:
                    n = int(raw)
                except ValueError:
                    return "Введите целое число токенов"
                if n <= 0:
                    return "Число токенов должно быть больше нуля"
                post("/ai/credit", {"user_id": _pick(u, "id", "user_id"), "tokens": sign * n,
                                    "note": str(v.get("note", "")).strip()},
                     toast=f"{'Начислено' if sign > 0 else 'Списано'}: {_num_text(n)} токенов",
                     done=lambda r: load_users())

            dialogs.ask(app, f"{action} токены",
                        [("tokens", "Сколько токенов", "", False),
                         ("note", "Заметка (необязательно)", "", False)], go,
                        text=f"{login}: сейчас на балансе {balance} токенов.", ok_text=action)

        def selected_topup():
            t = topups.selected()
            if not t:
                app.set_status("Сначала выберите заявку в таблице")
                return None
            if (t.get("status") or "pending") != "pending":
                app.set_status("Заявка уже обработана — обновите список")
                return None
            return t

        def approve():
            t = selected_topup()
            if not t:
                return
            # Сумму сверяет сервер: он пересчитывает токены по текущему тарифу
            # и не начислит, если заявка не совпадает с ожидаемой. Ошибку покажем тостом.
            login = _topup_login(t)
            amount = _num_text(_pick(t, "amount_rub", "amount", default=0))
            tokens = _num_text(_pick(t, "tokens", "expected_tokens", default=0))
            dialogs.confirm(
                app, "Подтвердить пополнение?",
                f"{login}: {amount} ₽ → {tokens} токенов.\n"
                "Убедитесь, что деньги пришли: токены будут начислены сразу.",
                lambda: post(f"/ai/topup/{_pick(t, 'id')}", {"action": "approve"},
                             toast="Токены начислены",
                             done=lambda r: (load_topups(), load_users())),
                ok_text="Подтвердить")

        def reject():
            t = selected_topup()
            if not t:
                return
            amount = _num_text(_pick(t, "amount_rub", "amount", default=0))
            dialogs.confirm(
                app, "Отклонить заявку?",
                f"Заявка {_topup_login(t)} на {amount} ₽ будет отклонена, токены не начислятся.",
                lambda: post(f"/ai/topup/{_pick(t, 'id')}", {"action": "reject"},
                             toast="Заявка отклонена", done=lambda r: load_topups()),
                danger=True, ok_text="Отклонить")

        def save():
            numbers, errors = {}, []
            for entry in ai_entries.values():
                _mark_entry(entry, False)
            # те же границы, что у сервера: тариф и лимит ответа — не меньше 1
            for key, label, minimum in (("ai_trial_tokens", "приветственный баланс", 0),
                                        ("ai_rub_per_million", "тариф", 1),
                                        ("ai_max_tokens", "максимум токенов в ответе", 1),
                                        ("ai_min_charge", "минимум для запроса", 0)):
                raw = ai_vars[key].get().strip().replace(" ", "").replace("\u00a0", "")
                if not raw.isdigit():
                    message = f"«{label}» — целое число не меньше {minimum}"
                    errors.append(message)
                    _mark_entry(ai_entries[key], True, f"Целое число, не меньше {minimum}")
                elif int(raw) < minimum:
                    message = f"«{label}» — не меньше {minimum}"
                    errors.append(message)
                    _mark_entry(ai_entries[key], True, f"Не меньше {minimum}")
                else:
                    numbers[key] = int(raw)
            if not ai_vars["ai_model"].get().strip():
                errors.append("укажите модель")
                _mark_entry(ai_entries["ai_model"], True, "Укажите модель")
            if errors:
                ai_status.configure(text="Не сохранено: " + "; ".join(errors),
                                    fg=ai_hud.RED)
                app.set_status("Проверьте настройки AI")
                return
            body = {key: ai_vars[key].get().strip() for key in ai_vars}
            body.update({key: str(n) for key, n in numbers.items()})
            body["ai_enabled"] = "1" if enabled.get() == "on" else "0"
            body["ai_agent_thinking"] = "1" if thinking.get() == "on" else "0"
            body["ai_pay_details"] = pay.get("1.0", "end").strip()
            body["ai_system_prompt"] = prompt.get("1.0", "end").strip()

            save_btn.configure(state="disabled")
            for entry in ai_entries.values():
                entry.configure(state="disabled")
            ai_status.configure(text="Сохраняем…", fg=p["muted"])
            ai_progress.start("Сохраняем настройки AI…")

            def done(res):
                ai_status.configure(text="Сохранено. Новые значения уже на сервере.",
                                    fg=ai_hud.LIME)
                get("/ai/settings", done=draw_settings)   # показываем то, что реально легло

            def finish(ok):
                save_btn.configure(state="normal")
                for entry in ai_entries.values():
                    entry.configure(state="normal")
                if ok:
                    ai_progress.stop("Сохранено")
                else:
                    ai_status.configure(text="Не удалось сохранить настройки AI",
                                        fg=ai_hud.RED)
                    ai_progress.stop("Ошибка запроса", error=True)
            post("/ai/settings", body, done=done, toast="Настройки AI сохранены",
                 on_finish=finish)

        # -------------------------------------------------- проверка связи
        def show_ping(res):
            ping_btn.configure(state="normal")
            ping_progress.stop()
            res = res if isinstance(res, dict) else {}
            if res.get("ok"):
                model = str(res.get("model") or ai_vars["ai_model"].get() or "DeepSeek")
                latency = res.get("latency_ms")
                ms = f"{int(latency)}" if isinstance(latency, (int, float)) else "—"
                ping_status.configure(text=f"DeepSeek отвечает ({model}, {ms} мс)",
                                      fg=icons.NEON["lime"])
                return
            stage = str(res.get("stage") or "api")
            code = res.get("http_status")
            head = f"Ошибка ({stage}" + (f", HTTP {code}" if code else "") + ")"
            text = f"{head}: {res.get('message') or 'нет подробностей'}"
            hint = str(res.get("hint") or "").strip()
            if hint:
                text += f"\nПодсказка: {hint}"
            ping_status.configure(text=text, fg=icons.NEON["red"])

        def fail_ping(e):
            ping_btn.configure(state="normal")
            ping_progress.stop()
            if isinstance(e, ApiError) and e.status == 404:
                show_legacy()
                return
            msg = e.message if isinstance(e, ApiError) else (
                "нет связи с сервером" if isinstance(e, NetworkError) else str(e))
            ping_status.configure(text="Проверка не удалась: " + msg, fg=icons.NEON["red"])

        def ping():
            if state["legacy"]:
                return
            ping_btn.configure(state="disabled")
            ping_status.configure(text="Проверяю подключение к DeepSeek…", fg=p["muted"])
            ping_progress.start("Проверяем подключение…")
            # сервер ждёт DeepSeek до 20 с — клиенту даём запас, чтобы
            # получить диагностику, а не собственный таймаут
            app.run_task(lambda: api.request("POST", "/admin/ai/ping", data={}, timeout=30),
                         show_ping, fail_ping)

        f.ai_vars = ai_vars            # ссылки для проверок интерфейса
        f.ai_thinking = thinking
        f.ai_thinking_hint = thinking_hint
        f.ai_status = ai_status
        f.ai_ping_status = ping_status
        f.ai_ping_button = ping_btn
        f.ai_filter = tfilter
        f.ai_pay, f.ai_prompt = pay, prompt
        f.users_table = users
        f.topups_table = topups
        f.ai_save = save_btn
        f.ai_fields = ai_entries
        f.ai_progress = ai_progress
        f.notice = notice
        f.refresh = refresh
        return f

    builders = {"overview": page_overview, "users": page_users, "keys": page_keys, "logs": page_logs,                "library": page_library, "word": page_word, "news": page_news,
                "server": page_server, "ai": page_ai}

    def show(*_):
        key = tab_var.get()

        def swap():
            for k, fr in pages.items():
                fr.pack_forget()
            if key not in pages:
                pages[key] = builders[key](tk.Frame(holder, bg=p["bg"]))
            pages[key].pack(fill=tk.BOTH, expand=True)
            pages[key].refresh()

        # смена вкладки: мягкое перекрёстное затухание через фон + выезд 12 px
        fx.crossfade_swap(
            holder, swap, p["bg"], ms=170,
            after=lambda: fx.panel_in(pages.get(key), dy=12, ms=220))

    tab_var.trace_add("write", show)
    root.refresh = lambda: show()
    root.after(50, show)
    return root
