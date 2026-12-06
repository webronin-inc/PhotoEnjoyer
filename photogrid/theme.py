"""Тёмная/светлая тема, шрифты, ttk-стили."""
import sys
import tkinter as tk
from tkinter import ttk


def system_font_family():
    if sys.platform == "win32":
        for family in ("Segoe UI Variable Text", "Segoe UI", "Tahoma"):
            if _font_exists(family):
                return family
        return "Segoe UI"
    if sys.platform == "darwin":
        return "SF Pro Text"
    return "Inter"


_font_cache = {}


def _font_exists(family):
    if family in _font_cache:
        return _font_cache[family]
    try:
        import tkinter.font as tkfont
        root = tk._default_root
        if root is None:
            _font_cache[family] = True
            return True
        families = set(tkfont.families(root))
        ok = family in families
    except Exception:
        ok = True
    _font_cache[family] = ok
    return ok


def get_font(size=10, bold=False, italic=False):
    style = ""
    if bold and italic:
        style = "bold italic"
    elif bold:
        style = "bold"
    elif italic:
        style = "italic"
    if style:
        return (system_font_family(), size, style)
    return (system_font_family(), size)


# ---------------------------------------------------------------- палитры
# Ключ "neon" — те же имена оттенков, что icons.NEON, но подогнанные под фон
# темы: в тёмной это яркие «трубки», в светлой — затемнённые, чтобы подписи и
# иконки на белом читались (WCAG AA, контраст ≥ 4,5:1 для текста).
DARK = {
    "scheme":        "dark",
    "bg":            "#0f0f17",   # нейтральный тёмный фон
    "surface":       "#18181f",   # панели
    "surface_alt":   "#21212a",   # поля ввода
    "surface_hi":    "#2a2a36",   # hover
    "border":        "#26262f",
    "border_soft":   "#1f1f27",

    "text":          "#e6e6ef",
    "text_dim":      "#8a8a9c",
    # было #5a5a6c — на фоне давало 2,83:1 (на полях ввода 2,4:1);
    # для вторичного текста нужно ≥ 3:1 на любом фоне темы
    "text_faint":    "#6e6e8a",

    "accent":        "#7c7cff",   # мягкий индиго
    "accent_hi":     "#9292ff",   # hover
    "accent_lo":     "#6666e0",   # pressed
    "accent2":       "#7c7cff",   # без градиента — тот же цвет
    "accent_soft":   "#25254a",

    "success":       "#4ade80",
    "danger":        "#f87171",
    "warning":       "#fbbf24",

    "slot_bg":       "#1a1a22",
    "slot_border":   "#2a2a36",
    "shadow":        "#000000",

    "neon": {
        "violet": "#a07bff", "cyan": "#23e5ff", "pink": "#ff4fd8",
        "lime": "#86ff6b", "orange": "#ffa23d", "blue": "#4f8bff",
        "red": "#ff5470", "white": "#e9ecff",
    },
}

LIGHT = {
    "scheme":        "light",
    # светлый HUD: не «белый лист», а прохладный фон с белыми панелями
    "bg":            "#F5F7FA",
    "surface":       "#FFFFFF",
    "surface_alt":   "#EDF1F7",   # поля ввода
    "surface_hi":    "#E2E8F1",   # hover
    "border":        "#D6DEE8",
    "border_soft":   "#E6EBF3",

    "text":          "#10161E",
    "text_dim":      "#4A5568",
    "text_faint":    "#66707C",

    "accent":        "#0E7490",   # циан (темнее, чем в тёмной теме)
    "accent_hi":     "#0B6178",
    "accent_lo":     "#084C5D",
    "accent2":       "#BE185D",   # магента (темнее, чем в тёмной теме)
    "accent_soft":   "#D8EEF3",

    "success":       "#15803D",
    "danger":        "#B91C1C",
    "warning":       "#B45309",

    "slot_bg":       "#F0F3F8",
    "slot_border":   "#D6DEE8",
    "shadow":        "#C3CDD9",

    "neon": {
        "violet": "#6D28D9", "cyan": "#0E7490", "pink": "#BE185D",
        "lime": "#4D7C0F", "orange": "#B45309", "blue": "#1D4ED8",
        "red": "#BE123C", "white": "#334155",
    },
}


def get_palette(name):
    """Палитра по имени темы: всё, кроме "light", считается тёмной."""
    return LIGHT if str(name).lower() == "light" else DARK


def apply_theme(root, name="dark"):
    palette = get_palette(name)
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    root.configure(bg=palette["bg"])

    style.configure("TFrame", background=palette["bg"])
    style.configure("Surface.TFrame", background=palette["surface"])
    style.configure("Bg.TFrame", background=palette["bg"])

    style.configure("TLabel", background=palette["surface"],
                    foreground=palette["text"], font=get_font(10))
    style.configure("Section.TLabel", background=palette["surface"],
                    foreground=palette["text_faint"], font=get_font(9, bold=True))
    style.configure("Dim.TLabel", background=palette["surface"],
                    foreground=palette["text_dim"], font=get_font(9))
    style.configure("Hint.TLabel", background=palette["surface"],
                    foreground=palette["text_faint"], font=get_font(9))

    style.configure("TButton",
                    background=palette["surface_alt"],
                    foreground=palette["text"],
                    borderwidth=0, focusthickness=0,
                    padding=(14, 10), font=get_font(10), relief="flat")
    style.map("TButton",
              background=[("active", palette["surface_hi"])],
              foreground=[("active", palette["text"])])

    style.configure("Accent.TButton",
                    background=palette["accent"],
                    foreground="#ffffff",
                    borderwidth=0, focusthickness=0,
                    padding=(16, 12), font=get_font(10, bold=True),
                    relief="flat")
    style.map("Accent.TButton",
              background=[("active", palette["accent_hi"]),
                          ("pressed", palette["accent_lo"])])

    style.configure("Ghost.TButton",
                    background=palette["surface"],
                    foreground=palette["text_dim"],
                    borderwidth=0, focusthickness=0,
                    padding=(10, 6), font=get_font(9), relief="flat")
    style.map("Ghost.TButton",
              background=[("active", palette["surface_alt"])],
              foreground=[("active", palette["text"])])

    style.configure("TRadiobutton",
                    background=palette["surface"],
                    foreground=palette["text"],
                    font=get_font(10),
                    focuscolor=palette["surface"],
                    indicatorcolor=palette["surface_alt"])
    style.map("TRadiobutton",
              background=[("active", palette["surface"])],
              foreground=[("active", palette["accent"])])

    style.configure("TCheckbutton",
                    background=palette["surface"],
                    foreground=palette["text"],
                    font=get_font(10),
                    focuscolor=palette["surface"])
    style.map("TCheckbutton",
              background=[("active", palette["surface"])],
              foreground=[("active", palette["accent"])])

    style.configure("TCombobox",
                    fieldbackground=palette["surface_alt"],
                    background=palette["surface_alt"],
                    foreground=palette["text"],
                    arrowcolor=palette["text_dim"],
                    borderwidth=0, padding=8, relief="flat")
    style.map("TCombobox",
              fieldbackground=[("readonly", palette["surface_alt"]),
                               ("active", palette["surface_hi"])],
              background=[("readonly", palette["surface_alt"]),
                          ("active", palette["surface_hi"])],
              foreground=[("readonly", palette["text"])])

    style.configure("TSpinbox",
                    fieldbackground=palette["surface_alt"],
                    background=palette["surface_alt"],
                    foreground=palette["text"],
                    arrowcolor=palette["text_dim"],
                    borderwidth=0, padding=6, relief="flat")
    style.map("TSpinbox",
              fieldbackground=[("focus", palette["surface_hi"])])

    # clam рисует рамку полей светлыми цветами по умолчанию (белая «окантовка»
    # на тёмной теме) — задаём рамку и подсветку фокуса явно
    for st in ("TEntry", "TCombobox", "TSpinbox"):
        style.configure(st, bordercolor=palette["border"],
                        lightcolor=palette["surface_alt"],
                        darkcolor=palette["surface_alt"], borderwidth=1,
                        insertcolor=palette["text"],
                        selectbackground=palette["accent"],
                        selectforeground="#ffffff")
        style.map(st, bordercolor=[("focus", palette["accent"]),
                                   ("hover", palette["text_faint"])],
                  lightcolor=[("focus", palette["surface_hi"])],
                  darkcolor=[("focus", palette["surface_hi"])])
    for st in ("TSpinbox", "TCombobox"):
        style.configure(st, arrowsize=12, arrowpadding=4)
    style.map("TSpinbox", background=[("active", palette["surface_hi"])])
    for st in ("TRadiobutton", "TCheckbutton"):
        style.configure(st, indicatorbackground=palette["surface_alt"],
                        indicatormargin=(0, 0, 6, 0),
                        upperbordercolor=palette["text_faint"],
                        lowerbordercolor=palette["text_faint"])
        style.map(st, indicatorbackground=[("selected", palette["accent"]),
                                           ("active", palette["surface_hi"])],
                  indicatorcolor=[("selected", palette["accent"])],
                  upperbordercolor=[("selected", palette["accent"])],
                  lowerbordercolor=[("selected", palette["accent"])])

    # выпадающий список Combobox — обычный tk.Listbox, красим через option db
    for key, val in (("background", palette["surface_alt"]),
                     ("foreground", palette["text"]),
                     ("selectBackground", palette["accent"]),
                     ("selectForeground", "#ffffff"),
                     ("borderWidth", 0), ("relief", "flat")):
        root.option_add(f"*TCombobox*Listbox.{key}", val)

    # таблицы (админка, логи)
    style.configure("Treeview", background=palette["surface_alt"],
                    fieldbackground=palette["surface_alt"], foreground=palette["text"],
                    bordercolor=palette["border"], lightcolor=palette["surface_alt"],
                    darkcolor=palette["surface_alt"], rowheight=30, borderwidth=0,
                    font=("Segoe UI", 10))
    style.map("Treeview", background=[("selected", palette["accent"])],
              foreground=[("selected", "#ffffff")])
    style.configure("Treeview.Heading", background=palette["surface"],
                    foreground=palette["text_dim"], relief="flat", borderwidth=0,
                    font=("Segoe UI", 9, "bold"), padding=(8, 8))
    style.map("Treeview.Heading", background=[("active", palette["surface_hi"])])

    # полосы прокрутки в тон интерфейсу (clam по умолчанию светлый)
    for orient in ("Vertical", "Horizontal"):
        st = f"{orient}.TScrollbar"
        style.configure(st, background=palette["surface_hi"], troughcolor=palette["surface_alt"],
                        bordercolor=palette["surface_alt"], lightcolor=palette["surface_hi"],
                        darkcolor=palette["surface_hi"], arrowcolor=palette["text_dim"],
                        relief="flat", gripcount=0, arrowsize=12)
        style.map(st, background=[("active", palette["border"]), ("pressed", palette["accent"])])

    style.configure("TScale",
                    background=palette["surface"],
                    troughcolor=palette["surface_alt"],
                    borderwidth=0, sliderthickness=14,
                    lightcolor=palette["accent"],
                    darkcolor=palette["accent"])

    style.configure("TSeparator", background=palette["border"])

    style.configure("TEntry",
                    fieldbackground=palette["surface_alt"],
                    foreground=palette["text"],
                    borderwidth=0, padding=8, relief="flat")
    style.map("TEntry",
              fieldbackground=[("focus", palette["surface_hi"])])

    style.configure("TProgressbar",
                    troughcolor=palette["surface_alt"],
                    background=palette["accent"],
                    borderwidth=0, thickness=6)

    return palette