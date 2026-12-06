"""Киберпанк-HUD для окна «AI-ассистент»: палитра, шрифты и компоненты.

Здесь нет своей логики чата — только виджеты и чистые функции рисования,
которые собирает ``ai_chat.AiChatPanel``. Всё на Tkinter/Canvas: ни Pillow,
ни сторонних тем не требуется (неоновые иконки берём из ``photogrid.icons``,
они уже кэшируют PhotoImage).

Стиль: тёмный фон, тонкие бордеры, угловые «скобки» у панелей, моно-цифры.
Скруглений в Tk нет — объём компенсируют рамки, подсветка бордера и
двухслойные подложки. Анимаций здесь нет: двигаются только hover-состояния,
как и в остальном окне.
"""
import tkinter as tk
import tkinter.font as tkfont

from .. import icons
from ..theme import system_font_family

# ------------------------------------------------------------------ палитра
BG = "#070A10"        # фон окна и ленты
PANEL = "#0C1117"     # панели: рейл, инспектор, композер
PANEL2 = "#10161E"    # подложки строк, карточек, полей
BORDER = "#1B2733"    # тонкий бордер
BORDER_HI = "#2B3F52"  # бордер под курсором/активная рамка
TEXT = "#E6EDF3"
MUTED = "#8B98A5"
DIM = "#5A6673"
CYAN = "#22D3EE"
MAGENTA = "#F472B6"
LIME = "#A3E635"
AMBER = "#F59E0B"
RED = "#EF4444"
GRID = "#111A24"      # сетка ленты
# Скан-линии ленты: две почти одинаковые тёмные краски чередуются каждые
# 3 px — так «строчность» видна на тёмном фоне, но не читается как полосы.
SCAN_A = "#0A0F16"
SCAN_B = "#0B1119"
SCAN_STEP = 3
# Поиск по ленте (пункт 4): жёлтая подложка совпадений и янтарная — текущего.
# На тёмном фоне чистый жёлтый режет глаз, поэтому берём приглушённые
# оттенки: подложка читается как маркер, но текст остаётся контрастным.
SEARCH_HIT_BG = "#4A3A0E"
SEARCH_HIT_FG = "#FDE68A"
SEARCH_CUR_BG = "#F59E0B"
SEARCH_CUR_FG = "#140E00"

# Семантические имена + совместимость с прежними ключами темы (surface/accent…):
# старые места окна (баннер, диалоги пополнения) читают их через panel.p.
HUD = {
    "bg": BG, "panel": PANEL, "panel2": PANEL2,
    "border": BORDER, "borderHi": BORDER_HI, "border_hi": BORDER_HI,
    "text": TEXT, "muted": MUTED, "dim": DIM,
    "cyan": CYAN, "magenta": MAGENTA, "lime": LIME, "amber": AMBER,
    "red": RED, "grid": GRID,
    "search_hit": SEARCH_HIT_BG, "search_hit_fg": SEARCH_HIT_FG,
    "search_cur": SEARCH_CUR_BG, "search_cur_fg": SEARCH_CUR_FG,
    # ---- совместимость со старой палитрой DARK
    "surface": PANEL, "surface_alt": PANEL2, "surface_hi": BORDER,
    "text_dim": MUTED, "text_faint": DIM,
    "accent": CYAN, "accent_hi": "#67E8F9", "accent_lo": "#0891B2",
    "accent_soft": "#0A2730", "border_soft": "#141C26",
    "success": LIME, "warning": AMBER, "danger": RED,
    "shadow": "#000000", "slot_bg": PANEL2, "slot_border": BORDER,
}

# Полупрозрачности Tk не умеет — считаем промежуточные цвета сами.
_MIX_CACHE = {}


def mix(color_a, color_b, t):
    """Смешать два ``#rrggbb``: ``t=0`` — первый, ``t=1`` — второй."""
    key = (str(color_a).lower(), str(color_b).lower(), round(float(t), 3))
    cached = _MIX_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        a = tuple(int(str(color_a).lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
        b = tuple(int(str(color_b).lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
        k = max(0.0, min(1.0, float(t)))
        value = "#%02x%02x%02x" % tuple(
            int(round(x + (y - x) * k)) for x, y in zip(a, b))
    except (ValueError, TypeError):
        value = str(color_b)
    if len(_MIX_CACHE) > 512:
        _MIX_CACHE.clear()
    _MIX_CACHE[key] = value
    return value


def tint(color, t=PANEL):
    """Приглушить цвет к панели: подложки статусов и «неоновая» заливка."""
    return mix(PANEL, color, t)


# ------------------------------------------------------------------- шрифты
_mono_family = None
_semibold_family = None


def _families():
    try:
        root = tk._default_root
        return set(tkfont.families(root)) if root is not None else set()
    except (tk.TclError, AttributeError):
        return set()


def mono_family():
    """Моно-семейство: Consolas на Windows, иначе ближайший аналог."""
    global _mono_family
    if _mono_family is None:
        available = _families()
        for name in ("Consolas", "Cascadia Mono", "Courier New",
                     "DejaVu Sans Mono", "Menlo", "monospace"):
            if not available or name in available:
                _mono_family = name
                break
        else:
            _mono_family = "Consolas"
    return _mono_family


def semibold_family():
    """Заголовочное семейство: Segoe UI Semibold, если он есть в системе."""
    global _semibold_family
    if _semibold_family is None:
        available = _families()
        if not available or "Segoe UI Semibold" in available:
            _semibold_family = "Segoe UI Semibold"
        else:
            _semibold_family = system_font_family()
    return _semibold_family


def font_text(size=10, bold=False):
    """Обычный текст окна — Segoe UI."""
    return ((system_font_family(), size, "bold") if bold
            else (system_font_family(), size))


def font_head(size=12, bold=True):
    """Заголовки/вордмарк — Segoe UI Semibold."""
    family = semibold_family()
    return (family, size, "bold") if bold else (family, size)


def font_mono(size=8, bold=False):
    """Цифры, лейблы, аргументы — моно."""
    return ((mono_family(), size, "bold") if bold else (mono_family(), size))


# --------------------------------------------------------------- вспомогательное
def draw_corners(canvas, width, height, color=BORDER_HI, length=7):
    """Нарисовать четыре угловые «скобки» панели (тонкие линии Canvas)."""
    x1, y1 = 0, 0
    x2, y2 = max(1, width - 1), max(1, height - 1)
    for sx, sy, x, y in ((1, 1, x1, y1), (-1, 1, x2, y1),
                         (1, -1, x1, y2), (-1, -1, x2, y2)):
        canvas.create_line(x, y, x + sx * length, y, fill=color, tags="corner")
        canvas.create_line(x, y, x, y + sy * length, fill=color, tags="corner")


def draw_dot(canvas, x, y, color, radius=3, glow=True):
    """Неоновая точка: мягкий ореол + яркое ядро."""
    if glow:
        canvas.create_oval(x - radius * 2, y - radius * 2,
                           x + radius * 2, y + radius * 2,
                           fill=mix(BG, color, 0.28), outline="")
    canvas.create_oval(x - radius, y - radius, x + radius, y + radius,
                       fill=color, outline="")


def paint_grid(canvas, width, height, step=32, color=GRID, tags="hud_grid"):
    """Сетка ленты: линии каждые ``step`` px, цвет еле заметен."""
    canvas.delete(tags)
    if width <= 1 or height <= 1 or step < 8:
        return
    items = []
    x = 0
    while x <= width:
        items.append(canvas.create_line(x, 0, x, height, fill=color, tags=tags))
        x += step
    y = 0
    while y <= height:
        items.append(canvas.create_line(0, y, width, y, fill=color, tags=tags))
        y += step
    for item in items:                      # сетка всегда под содержимым
        canvas.tag_lower(item)


def paint_scanlines(canvas, width, height, step=SCAN_STEP,
                    color_a=SCAN_A, color_b=SCAN_B, tags="scanlines"):
    """Скан-линии ленты: горизонтальные штрихи каждые ``step`` px.

    Прозрачность Tk не поддерживает, поэтому берём две почти чёрные краски и
    чередуем их: на фоне ``BG`` получается «строчность» ~4 %. Линии живут в
    отдельном Canvas под содержимым, поэтому читаемость текста не страдает, а
    переключатель ``ai_scanlines`` просто очищает тег.
    """
    canvas.delete(tags)
    if width <= 1 or height <= 1 or step < 2:
        return 0
    items = []
    index = 0
    y = 0
    while y <= height:
        items.append(canvas.create_line(
            0, y, width, y,
            fill=(color_a if index % 2 == 0 else color_b), tags=tags))
        y += step
        index += 1
    if items:
        canvas.tag_lower(tags)
    return len(items)


class HudPanel(tk.Frame):
    """Панель HUD: бордер, подложка и угловые скобки.

    ``content`` — внутренний контейнер для детей. ``set_border`` перекрашивает
    рамку: так композер показывает фокус.
    """

    def __init__(self, parent, scale=1.0, *, bg=PANEL, border=BORDER,
                 brackets=True, pad=0, **kwargs):
        super().__init__(parent, bg=bg, bd=0, highlightthickness=1,
                         highlightbackground=border, **kwargs)
        self.scale = scale
        self._bg = bg
        self._border = border
        self._brackets = bool(brackets)
        self._glow = None
        self._corner_size = max(5, int(round(8 * scale)))
        self.content = tk.Frame(self, bg=bg)
        self.content.pack(fill=tk.BOTH, expand=True,
                          padx=pad, pady=pad)
        self._corner_canvases = []
        if self._brackets:
            self._build_corners()

    def _build_corners(self):
        size = self._corner_size
        places = ((0, 0), (1.0, 0), (0, 1.0), (1.0, 1.0))
        for relx, rely in places:
            canvas = tk.Canvas(self, width=size, height=size, bg=self._bg,
                               highlightthickness=0, bd=0, takefocus=0)
            x = 0 if relx == 0 else -(size - 1)
            y = 0 if rely == 0 else -(size - 1)
            canvas.place(relx=relx, rely=rely, x=x, y=y,
                         width=size, height=size)
            canvas.bind("<Configure>",
                        lambda _e=None, c=canvas: self._paint_corner(c))
            self._corner_canvases.append(canvas)

    def _paint_corner(self, canvas):
        width = max(1, canvas.winfo_width())
        height = max(1, canvas.winfo_height())
        canvas.delete("all")
        color = mix(self._border, BORDER_HI, 0.6)
        draw_corners(canvas, width, height, color=color,
                     length=max(3, width - 1))

    def set_border(self, color):
        """Сменить цвет рамки (фокус композера, ошибка, активный режим)."""
        if color == self._border and self._glow is None:
            return
        self._border = color
        if self._glow is not None:
            # Пока горит свечение, его внешний слой важнее обычной рамки.
            return
        try:
            self.configure(highlightbackground=color)
        except tk.TclError:
            return
        for canvas in self._corner_canvases:
            try:
                self._paint_corner(canvas)
            except tk.TclError:
                pass

    def set_glow(self, color):
        """Двухслойное свечение: тёмная внешняя рамка + цветная внутренняя.

        Tk не умеет blur, поэтому «неон» — это две рамки с зазором: внешняя
        приглушена к фону, внутренняя горит цветом. Вызывается у композера в
        фокусе. ``clear_glow`` возвращает обычную тонкую рамку.
        """
        self._glow = str(color)
        try:
            self.configure(highlightbackground=mix(color, BG, 0.55))
            self.content.configure(
                highlightthickness=max(1, int(round(2 * self.scale))),
                highlightbackground=color, highlightcolor=color)
        except tk.TclError:
            pass
        for canvas in self._corner_canvases:
            try:
                self._paint_corner(canvas)
            except tk.TclError:
                pass

    def clear_glow(self):
        """Погасить свечение и вернуть рамку к ``border``."""
        self._glow = None
        try:
            self.content.configure(highlightthickness=0)
            self.configure(highlightbackground=self._border)
        except tk.TclError:
            pass
        for canvas in self._corner_canvases:
            try:
                self._paint_corner(canvas)
            except tk.TclError:
                pass


class HudButton(tk.Canvas):
    """Плоская кнопка HUD с градиентом/бордером и hover-подсветкой.

    Варианты: ``primary`` (циан-градиент), ``ghost`` (прозрачная с бордером),
    ``danger`` (красный контур), ``subtle`` (без рамки). API совместим с
    прежними кнопками окна: ``is_enabled``/``set_enabled``/``_invoke``.
    """

    def __init__(self, master, scale=1.0, text="", command=None, *,
                 variant="ghost", height=28, padx=12, font=None,
                 fg=None, bg=None, accent=CYAN, width=None, anchor="center"):
        self.scale = scale
        self.variant = str(variant or "ghost")
        self.text = str(text or "")
        self._command = command
        self._enabled = True
        self._hover = False
        self._bg = bg or PANEL
        self._accent = accent
        self._fg = fg
        self._font = font or font_mono(8, True)
        self._height = max(16, int(height))
        self._anchor = anchor
        self._padx = int(round(padx * scale))
        try:
            measure = tkfont.Font(font=self._font).measure(self.text or " ")
        except (tk.TclError, TypeError):
            measure = len(self.text) * 7
        self._width = int(width) if width else max(
            self._height, measure + 2 * self._padx)
        super().__init__(master, width=self._width, height=self._height,
                         bg=self._bg, highlightthickness=0, bd=0,
                         cursor="hand2", takefocus=0)
        self.bind("<Configure>", self._draw, add="+")
        self.bind("<Enter>", self._on_enter, add="+")
        self.bind("<Leave>", self._on_leave, add="+")
        self.bind("<ButtonPress-1>", self._on_press, add="+")
        self.bind("<ButtonRelease-1>", self._on_release, add="+")
        self._draw()

    # ---- вид
    def _enter_color(self):
        if not self._enabled:
            return mix(self._bg, self._accent, 0.10)
        if self.variant == "primary":
            return mix(self._accent, TEXT, 0.35)
        if self.variant == "danger":
            return mix(self._bg, RED, 0.18)
        if self.variant == "subtle":
            return mix(self._bg, self._accent, 0.08)
        return mix(self._bg, self._accent, 0.12)

    def _palette_for_state(self):
        """(заливка, цвет бордера, цвет текста) для текущего состояния."""
        hover = self._hover and self._enabled
        if not self._enabled:
            return (mix(self._bg, BORDER, 0.25), mix(BORDER, BG, 0.35), DIM)
        if self.variant == "primary":
            fill = mix(self._accent, "#000000", 0.35) if not hover else \
                mix(self._accent, "#FFFFFF", 0.28)
            return (fill, mix(self._accent, "#FFFFFF", 0.45), "#04141A")
        if self.variant == "danger":
            fill = mix(self._bg, RED, 0.18 if hover else 0.08)
            return (fill, RED, mix(RED, "#FCA5A5", 0.35 if hover else 0.0))
        if self.variant == "subtle":
            return (self._bg, self._bg, CYAN if hover else MUTED)
        fill = self._enter_color() if hover else self._bg
        color = self._fg or (mix(self._accent, TEXT, 0.45) if hover else MUTED)
        return (fill, self._accent if hover else BORDER_HI, color)

    def _draw(self, _event=None):
        try:
            width = max(1, self.winfo_width())
            height = max(1, self.winfo_height())
        except tk.TclError:
            return
        fill, border, text_color = self._palette_for_state()
        self.delete("all")
        if self.variant == "primary" and self._enabled:
            top = mix(self._accent, "#FFFFFF", 0.18)
            bottom = mix(self._accent, "#000000", 0.45)
            steps = max(2, height - 2)
            for index in range(steps):
                shade = mix(top, bottom, index / max(1, steps - 1))
                self.create_line(1, index + 1, width - 1, index + 1,
                                 fill=shade, tags="fill")
        else:
            self.create_rectangle(1, 1, width - 1, height - 1,
                                  fill=fill, outline="", tags="fill")
        self.create_rectangle(1, 1, width - 1, height - 1,
                              outline=border, width=1, tags="border")
        if self._anchor == "w":
            x, anchor = 1 + self._padx, "w"
        else:
            x, anchor = width / 2, "center"
        self.create_text(x, height / 2, text=self.text, fill=text_color,
                         font=self._font, anchor=anchor, tags="text")

    # ---- поведение
    def _on_enter(self, _event=None):
        self._hover = True
        self._draw()

    def _on_leave(self, _event=None):
        self._hover = False
        self._draw()

    def _on_press(self, _event=None):
        if self._enabled and self.variant != "subtle":
            self.move("fill", 0, 1)

    def _on_release(self, event=None):
        if not self._enabled:
            return
        self._draw()
        # Клик считается только внутри кнопки — как у обычного tk.Button.
        try:
            if event is not None and not (0 <= event.x <= self.winfo_width()
                                          and 0 <= event.y <= self.winfo_height()):
                return
        except tk.TclError:
            pass
        self._invoke()

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        try:
            self.configure(cursor=("hand2" if self._enabled else "arrow"))
        except tk.TclError:
            pass
        self._draw()

    def is_enabled(self):
        return self._enabled

    def _invoke(self):
        if self._enabled and callable(self._command):
            try:
                self._command()
            except Exception:
                # Кнопка не должна ронять окно: ошибку покажет вызывающий код.
                pass

    # ``btn_stop.invoke()`` используется и старыми тестами/кодом.
    invoke = _invoke

    def set_text(self, text):
        self.text = str(text or "")
        self._draw()

    def set_accent(self, color):
        """Сменить неоновый акцент кнопки (фокус композера — магента)."""
        if color == self._accent:
            return
        self._accent = str(color)
        self._draw()

    # Совместимость: в тестах у кнопок читают cget("text").
    def cget(self, key):
        if str(key).lower() == "text":
            return self.text
        return super().cget(key)


class Chip(tk.Frame):
    """Компактный чип: моно-лейбл в тонкой рамке, опционально с точкой."""

    def __init__(self, parent, scale=1.0, text="", *, fg=MUTED, bg=PANEL2,
                 border=BORDER, font=None, padx=8, pady=2,
                 dot=None, dot_color=None):
        super().__init__(parent, bg=bg, highlightthickness=1,
                         highlightbackground=border, bd=0)
        self._bg = bg
        self._border = border
        if dot is not None:
            size = max(8, int(round(8 * scale)))
            canvas = tk.Canvas(self, width=size, height=size, bg=bg,
                               highlightthickness=0, bd=0, takefocus=0)
            canvas.pack(side=tk.LEFT, padx=(int(round(6 * scale)), 0))
            draw_dot(canvas, size / 2, size / 2, dot_color or dot,
                     radius=max(2, int(round(2 * scale))), glow=False)
        self.label = tk.Label(self, text=text, bg=bg, fg=fg,
                              font=font or font_mono(8, True), bd=0)
        self.label.pack(side=tk.LEFT, padx=(int(round(padx * scale)),
                                            int(round(padx * scale))),
                        pady=int(round(pady * scale)))

    def set_text(self, text, fg=None):
        try:
            self.label.configure(text=str(text or ""))
            if fg is not None:
                self.label.configure(fg=fg)
        except tk.TclError:
            pass

    def set_colors(self, fg=None, border=None, bg=None):
        try:
            if border is not None:
                self.configure(highlightbackground=border)
            if bg is not None:
                self.configure(bg=bg)
                self.label.configure(bg=bg)
            if fg is not None:
                self.label.configure(fg=fg)
        except tk.TclError:
            pass


class StatRow(tk.Frame):
    """Строка показателя: лейбл слева, моно-значение справа."""

    def __init__(self, parent, scale=1.0, label="", value="—", *,
                 value_color=TEXT, bg=PANEL, size=9):
        super().__init__(parent, bg=bg)
        self._bg = bg
        self.label = tk.Label(self, text=label, bg=bg, fg=DIM,
                              font=font_mono(8), anchor="w")
        self.label.pack(side=tk.LEFT)
        self.value_label = tk.Label(self, text=value, bg=bg, fg=value_color,
                                    font=font_mono(size), anchor="e")
        self.value_label.pack(side=tk.RIGHT)

    def set(self, value, color=None):
        try:
            self.value_label.configure(text=str(value))
            if color is not None:
                self.value_label.configure(fg=color)
        except tk.TclError:
            pass


class Section:
    """Секция инспектора: заголовок-чип, тонкая линия и тело."""

    def __init__(self, parent, scale=1.0, title="", *, color=MUTED,
                 bg=PANEL, pad=12):
        self.scale = scale
        self.frame = tk.Frame(parent, bg=bg)
        head = tk.Frame(self.frame, bg=bg)
        head.pack(fill=tk.X, pady=(0, max(1, int(round(2 * scale)))))
        self.chip = Chip(head, scale, title, fg=color, bg=PANEL2,
                         border=mix(color, PANEL2, 0.35),
                         font=font_mono(8, True), padx=7, pady=1)
        self.chip.pack(side=tk.LEFT)
        tk.Frame(head, bg=BORDER, height=1).pack(
            side=tk.LEFT, fill=tk.X, expand=True,
            padx=(max(4, int(round(8 * scale))), 0), pady=(0, 0))
        self.body = tk.Frame(self.frame, bg=bg)
        self.body.pack(fill=tk.X, padx=max(0, int(round(2 * scale))))

    def pack(self, **kwargs):
        self.frame.pack(**kwargs)
        return self

    def grid(self, **kwargs):
        self.frame.grid(**kwargs)
        return self


def label(parent, text="", *, size=10, bold=False, color=TEXT, bg=PANEL,
          anchor="w", justify="left", font=None, wrap=None, mono=False):
    """Ярлык HUD с нужным шрифтом; ``wrap`` — ширина переноса в px."""
    used = font or (font_mono(size, bold) if mono else font_text(size, bold))
    kwargs = {}
    if wrap:
        kwargs["wraplength"] = max(40, int(wrap))
    return tk.Label(parent, text=text, bg=bg, fg=color, font=used,
                    anchor=anchor, justify=justify, bd=0, **kwargs)


def rule(parent, color=BORDER, height=1, bg=None):
    """Тонкая линия-разделитель."""
    return tk.Frame(parent, bg=color, height=max(1, int(height)),
                    highlightthickness=0, bd=0)


# ------------------------------------------------------------ иконки инструментов
_FOLDER = ("ls", "dir", "list", "glob", "tree")
_TERMINAL = ("run", "bash", "shell", "exec", "command", "terminal", "python")
_GLOBE = ("fetch", "http", "web", "url", "browse", "search", "grep", "find",
          "scan", "crawl")
_FILE = ("read", "open", "cat", "view", "head", "write", "save", "edit",
         "create", "patch", "append", "mkdir", "delete", "remove", "rm")


def tool_icon(name):
    """Имя инструмента → иконка: папка/файл/терминал/глобус."""
    low = str(name or "").strip().lower()
    if any(word in low for word in _FOLDER):
        return "folder"
    if any(low.startswith(word) for word in _TERMINAL):
        return "server"
    if any(word in low for word in _GLOBE):
        return "cloud"
    if any(low.startswith(word) for word in _FILE):
        return "text"
    return "tools"


def tool_icon_color(name):
    """Цвет иконки инструмента: папка — циан, терминал — амбер, сеть — магента."""
    icon = tool_icon(name)
    return {"folder": CYAN, "server": AMBER, "cloud": MAGENTA,
            "text": LIME}.get(icon, MUTED)


# --------------------------------------------------------------- markdown-теги
_MD_TAGS = ("md_bold", "md_code", "md_block", "md_mark", "md_list",
            "md_h", "md_quote")


def _index(widget, offset):
    """Абсолютное смещение в тексте → Tk-индекс."""
    return widget.index("1.0 + %d chars" % max(0, int(offset)))


def _ranges_overlap(start, end, spans):
    return any(start < span_end and span_start < end
               for span_start, span_end in spans)


def configure_markdown(widget, scale=1.0):
    """Завести теги markdown в Text (шрифты и цвета HUD)."""
    px1 = max(2, int(round(2 * scale)))
    widget.tag_configure("md_bold", font=font_text(10, True))
    widget.tag_configure("md_code", font=font_mono(9),
                         background="#0A1218", foreground=mix(CYAN, TEXT, 0.45))
    block_style = {
        "font": font_mono(9),
        "background": "#0A1218",
        "foreground": mix(TEXT, CYAN, 0.12),
        "lmargin1": max(8, int(round(14 * scale))),
        "lmargin2": max(8, int(round(14 * scale))),
        "rmargin": max(4, int(round(8 * scale))),
        "spacing1": px1, "spacing3": px1,
        "lmargincolor": "#0F3A45",
    }
    try:
        widget.tag_configure("md_block", **block_style)
    except tk.TclError:
        # Старые сборки Tk без lmargincolor: остаётся тёмная подложка.
        block_style.pop("lmargincolor", None)
        widget.tag_configure("md_block", **block_style)
    widget.tag_configure("md_mark", elide=True)
    widget.tag_configure("md_list",
                         lmargin1=max(4, int(round(6 * scale))),
                         lmargin2=max(10, int(round(20 * scale))))
    widget.tag_configure("md_list_mark", foreground=CYAN)
    widget.tag_configure("md_h", font=font_head(11),
                         spacing1=max(3, int(round(5 * scale))),
                         spacing3=px1)
    widget.tag_configure("md_quote", foreground=MUTED, font=font_text(10, False),
                         lmargin1=max(6, int(round(10 * scale))),
                         lmargin2=max(6, int(round(10 * scale))))


def apply_markdown(widget, scale=1.0):
    """Разметить markdown в Text тегами, не меняя сам текст.

    Поддерживаются ``**жирный**``, `` `код` ``, ```блоки```, списки «- » и
    заголовки «# ». Маркеры скрываются тегом ``elide`` — поэтому ``get()``
    по-прежнему возвращает исходное сообщение (его сохраняет история).
    """
    try:
        text = widget.get("1.0", "end-1c")
    except tk.TclError:
        return
    for tag in _MD_TAGS:
        try:
            widget.tag_remove(tag, "1.0", "end")
        except tk.TclError:
            pass
    if not text:
        return

    # 1. Блоки кода — построчно, чтобы не путать их с инлайн-кодом.
    blocks = []
    offset = 0
    block_start = None
    for line in text.split("\n"):
        start = offset
        end = start + len(line)
        stripped = line.strip()
        if stripped.startswith("```"):
            try:
                widget.tag_add("md_block", _index(widget, start),
                               _index(widget, end))
                widget.tag_add("md_mark", _index(widget, start),
                               _index(widget, end))
            except tk.TclError:
                pass
            if block_start is None:
                block_start = start
            else:
                blocks.append((block_start, end))
                block_start = None
        elif block_start is not None:
            try:
                widget.tag_add("md_block", _index(widget, start),
                               _index(widget, end))
            except tk.TclError:
                pass
        offset = end + 1
    if block_start is not None:                # незакрытый блок при стриминге
        blocks.append((block_start, len(text)))

    # 2. Инлайн-части: `код` и **жирный** (вне блоков кода).
    code_spans = []
    offset = 0
    for line in text.split("\n"):
        start = offset
        end = start + len(line)
        offset = end + 1
        if _ranges_overlap(start, end, blocks):
            continue
        for outer, inner in _iter_inline_code(line):
            span = (start + inner[0], start + inner[1])
            if _ranges_overlap(span[0], span[1], blocks):
                continue
            code_spans.append(span)
            try:
                widget.tag_add("md_code", _index(widget, span[0]),
                               _index(widget, span[1]))
                widget.tag_add("md_mark", _index(widget, start + outer[0]),
                               _index(widget, start + inner[0]))
                widget.tag_add("md_mark", _index(widget, start + inner[1]),
                               _index(widget, start + outer[1]))
            except tk.TclError:
                pass
        for outer, inner in _iter_bold(line):
            span = (start + inner[0], start + inner[1])
            if (_ranges_overlap(span[0], span[1], blocks)
                    or _ranges_overlap(span[0], span[1], code_spans)):
                continue
            try:
                widget.tag_add("md_bold", _index(widget, span[0]),
                               _index(widget, span[1]))
                widget.tag_add("md_mark", _index(widget, start + outer[0]),
                               _index(widget, start + inner[0]))
                widget.tag_add("md_mark", _index(widget, start + inner[1]),
                               _index(widget, start + outer[1]))
            except tk.TclError:
                pass

    # 3. Списки, заголовки и цитаты — по префиксу строки.
    offset = 0
    for line in text.split("\n"):
        start = offset
        end = start + len(line)
        offset = end + 1
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        try:
            if stripped.startswith(("- ", "* ", "• ")):
                widget.tag_add("md_list", _index(widget, start),
                               _index(widget, end))
                widget.tag_add("md_list_mark", _index(widget, start + indent),
                               _index(widget, start + indent + 2))
            elif stripped.startswith("#"):
                widget.tag_add("md_h", _index(widget, start),
                               _index(widget, end))
                hashes = len(stripped) - len(stripped.lstrip("#"))
                widget.tag_add("md_mark", _index(widget, start + indent),
                               _index(widget, start + indent + hashes))
            elif stripped.startswith("> "):
                widget.tag_add("md_quote", _index(widget, start),
                               _index(widget, end))
        except tk.TclError:
            pass


def _iter_inline_code(line):
    """Границы `кода`: (внешние бэктики, содержимое)."""
    index = 0
    while index < len(line):
        start = line.find("`", index)
        if start < 0:
            return
        end = line.find("`", start + 1)
        if end < 0:
            return
        if end > start + 1:
            yield (start, end + 1), (start + 1, end)
        index = end + 1


def _iter_bold(line):
    """Границы **жирного**: (внешние маркеры, содержимое)."""
    index = 0
    while index < len(line):
        start = line.find("**", index)
        if start < 0:
            return
        end = line.find("**", start + 2)
        if end < 0:
            return
        if end > start + 2:
            yield (start, end + 2), (start + 2, end)
        index = end + 2


# -------------------------------------------------------------- мелочи стиля
def mode_color(mode):
    """Цвет режима: «чат» — циан, «агент» — магента."""
    return MAGENTA if str(mode).lower() == "agent" else CYAN


def status_color(status):
    """Цвет статус-чипа инструмента: готово/выполняется/ошибка."""
    return {"done": LIME, "error": RED}.get(str(status).lower(), AMBER)


def short(text, limit):
    """Одна строка без переводов, обрезанная по ``limit``."""
    value = " ".join(str(text or "").replace("\r", " ").split())
    if len(value) <= limit:
        return value
    return value[: max(1, limit - 1)].rstrip() + "…"


__all__ = [
    "BG", "PANEL", "PANEL2", "BORDER", "BORDER_HI", "TEXT", "MUTED", "DIM",
    "CYAN", "MAGENTA", "LIME", "AMBER", "RED", "GRID",
    "SCAN_A", "SCAN_B", "SCAN_STEP", "HUD",
    "mix", "tint", "mono_family", "semibold_family",
    "font_text", "font_head", "font_mono",
    "draw_corners", "draw_dot", "paint_grid", "paint_scanlines",
    "HudPanel", "HudButton", "Chip", "StatRow", "Section",
    "label", "rule", "tool_icon", "tool_icon_color",
    "configure_markdown", "apply_markdown", "mode_color", "status_color",
    "short", "icons",
]
