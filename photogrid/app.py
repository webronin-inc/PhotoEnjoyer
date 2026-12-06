"""Главный класс приложения PhotoGrid."""
import os
import queue
import random
import shutil
import sys
import tempfile
import threading
import time
import uuid
import tkinter as tk
from tkinter import filedialog, messagebox, colorchooser

from PIL import Image, ImageTk

from .config import Config, LAYOUTS, IMAGE_EXTS, DEFAULTS
from . import anim, branding, fx, hotkeys, icons, popup
from .toast import ToastManager
from .core import build_collage
from .theme import apply_theme, DARK, LIGHT
from .window_chrome import (apply_dark_titlebar,
                            apply_dark_titlebar_to_toplevels,
                            schedule_dark_titlebar)
# HUD-язык редактора — тот же, что у окна AI: тёмная палитра и компоненты
# (HudPanel/HudButton/Chip) не зависят от темы хаба.
from .screens import ai_hud as hud
from .ui_widgets import (
    HoverButton, Slot, LogoMark, IconButton, ColorSwatch,
    SegmentedControl, CaptionEntry, neon_color, NEON_LEVELS,
    RailButton, GradientButton, GradientSlider, Tooltip, style_dropdown,
    AnimatedStatusBar, SmoothScrollFrame, HudProgressBar,
)

# Палитра редактора: всегда тёмный ai_hud (в хаб-теме может быть светлая).
# «scheme»/«accent2» добавлены для кода, который ожидает ключи палитры темы.
HUD_PALETTE = dict(hud.HUD)
HUD_PALETTE.update({"scheme": "dark", "accent2": hud.MAGENTA})


def _collect_image_paths(items):
    """Отфильтровать перетащенные элементы: файлы картинок + содержимое папок.

    Чистая функция без Tk — её удобно проверять тестом. Порядок файлов в
    папках фиксированный (сортировка), чтобы коллаж собирался предсказуемо.
    """
    files = []
    for item in items:
        try:
            path = os.fspath(item)
        except TypeError:
            path = str(item)
        if os.path.isdir(path):
            try:
                for name in sorted(os.listdir(path)):
                    full = os.path.join(path, name)
                    if (os.path.splitext(name)[1].lower() in IMAGE_EXTS
                            and os.path.isfile(full)):
                        files.append(full)
            except OSError:
                continue
        elif os.path.splitext(path)[1].lower() in IMAGE_EXTS:
            files.append(path)
    return files

# UTF-8 stdout
for _s in (sys.stdout, sys.stderr):
    if _s is not None and hasattr(_s, "reconfigure"):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _release_grabs(root):
    """Снимает текущий модальный grab приложения (в Tk он один).

    Нужно перед выходом по обновлению: установщик уже запущен, а окно
    обновления держит grab — без снятия destroy() оставляет «замороженное»
    окно, которое ничего не принимает.
    """
    try:
        holder = root.grab_current()
    except tk.TclError:
        return
    if holder is not None:
        try:
            holder.grab_release()
        except tk.TclError:
            pass


class App:
    def __init__(self, root, session=None, on_back_to_hub=None):
        self.root = root
        self.session = session      # вошедший пользователь (None — вход отключён)
        # вызывается после «Назад»: app.run() возвращает управление в то же
        # окно меню. Если App запущен автономно (ярлык/--photo), колбэка нет.
        self._on_back_to_hub = on_back_to_hub
        self.returned_to_hub = False
        self._torn_down = False
        self._exit_for_update = False   # выход уже запрошен установщиком обновления
        self.config = Config()
        # Редактор фото всегда использует тёмный HUD ai_hud — независимо от
        # светлой/тёмной темы хаба (план 12.1: единый язык с окном AI).
        self.palette = HUD_PALETTE

        self.root.title(branding.window_title())
        self.root.geometry("1320x840")
        self.root.minsize(1120, 720)
        self._set_window_icon()
        # системная полоса заголовка — тёмная, в тон HUD (DWM, только Windows)
        schedule_dark_titlebar(self.root, dark=True,
                               caption_color=self.palette["bg"],
                               text_color=self.palette["text"],
                               border_color=self.palette["border"])
        # все диалоги/Toplevel редактора получают тот же титул автоматически
        apply_dark_titlebar_to_toplevels(
            self.root, dark=True,
            caption_color=self.palette["bg"],
            text_color=self.palette["text"],
            border_color=self.palette["border"])

        # ---- состояние ----
        _cols, _rows = LAYOUTS.get(self.config["layout"], (2, 2))
        self.photos = [None] * (_cols * _rows)
        self.captions = [""] * (_cols * _rows)   # ← подписи под фото

        self._tmp_dir = None        # папка для временных файлов (поворот, вставка…)
        self._syncing = False       # True, пока переменные UI синхронизируются с config
        self._undo_stack = []
        self._redo_stack = []
        self._undo_limit = 50
        self._last_layout_cols_rows = (_cols, _rows)
        self._status_reset_job = None

        self.selected_slot = None
        self.thumb_refs = [None] * len(self.photos)
        self.preview_ref = None
        self.last_save_path = None
        self._preview_job = None
        self.plugin_flags = {}
        self.collage_hooks = []
        self.rail_buttons = {}
        self.views = {}
        self.active_section = "collage"
        self.plugin_actions = {}

        # --- API для плагинов и состояние массового выбора ---
        self.slots_rebuilt_hooks = []   # вызываются после каждой пересборки слотов
        self.slot_actions = []          # пункты контекстного меню слота от плагинов
        self.marked = set()             # слоты, отмеченные для массового удаления
        self._mark_anchor = None
        self._drag_src = None           # перетаскивание фото между слотами
        self._drag_active = False
        self._drag_over = None
        self._preview_pil = None        # то, что сейчас показано в превью
        self._preview_seq = 0           # номер актуального запроса превью
        self._saving = False
        self._task_queue = queue.Queue()
        self._task_poll = None
        self._tasks_running = 0

        # --- HUD редактора: сетка с зумом, инструменты, прогресс экспорта ---
        self.active_tool = "grid"
        self.grid_thumb = self._clamp_zoom(
            self.config.get("grid_zoom", 168))
        self._slot_cells = []           # рамки «ячейка + поле подписи»
        self.caption_entries = []       # CaptionEntry по слотам
        self._grid_columns = 0          # текущее число колонок сетки
        self._grid_resize_job = None
        self._drop_active = False       # над сеткой тащат файлы
        self.dnd_ready = False          # tkinterdnd2 зарегистрирован в сетке
        self._export_active = False
        self._export_t0 = None
        self._export_job = None
        self._export_path = None
        self._caption_dialog = None
        self._preview_resize_job = None

        # необработанные ошибки интерфейса — в консоль и (если вошли) в журнал сервера
        self.root.report_callback_exception = self._on_tk_error

        anim.set_level(self.config["anim_level"])

        self.layout_var  = tk.StringVar(value=self.config["layout"])
        self.mode_var    = tk.StringVar(value=self.config["mode"])
        self.cell_var    = tk.IntVar(value=self.config["cell_size"])
        self.border_var  = tk.IntVar(value=self.config["border"])
        self.quality_var = tk.DoubleVar(value=self.config["quality"])

        self.ttk = apply_theme(self.root, "dark")
        self.root.configure(bg=self.palette["bg"])
        self._apply_hud_ttk()
        self.toasts = ToastManager(self.root, self.palette)

        self._build_layout()
        self._build_rail()
        self._build_body()
        self._build_statusbar()
        self._bind_shortcuts()

        for v in (self.layout_var, self.mode_var, self.cell_var, self.border_var):
            v.trace_add("write", lambda *a: self._on_settings_change())

        from .plugins import loader
        loader.load_all(self)
        self._plugins_loaded = True
        # плагин drag_drop вешает свои <<DropEnter>>/<<DropLeave>> без add —
        # наши обработчики подсветки должны встать после него (иначе заменятся)
        self._install_slot_dnd_hook()

        self.update_preview()
        self.update_status()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._fade_in_window()
        if self.session is not None:
            self.session.telemetry.start()
            self.track("app_start")
            self.root.after(30 * 60 * 1000, self._session_watch)

    def _fade_in_window(self):
        """Плавное появление окна при запуске."""
        if not anim.is_enabled():
            return

        def _set(a):
            try:
                self.root.attributes("-alpha", a)
            except Exception:
                pass

        try:
            self.root.attributes("-alpha", 0.0)
        except Exception:
            return
        anim.get(self.root).animate(380, _set, on_done=lambda: _set(1.0),
                                    key="startup-fade")

    # ==================================================================
    #  ИКОНКА ОКНА
    # ==================================================================
    def _set_window_icon(self):
        from pathlib import Path
        candidates = [Path(__file__).parent / "icon.ico"]
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "photogrid" / "icon.ico")
            candidates.append(Path(meipass) / "icon.ico")
        try:
            exe_dir = Path(sys.executable).parent
            candidates.append(exe_dir / "photogrid" / "icon.ico")
            candidates.append(exe_dir / "icon.ico")
        except Exception:
            pass

        icon_path = None
        for c in candidates:
            if c.exists():
                icon_path = c
                break

        if icon_path is None:
            print("[icon] Иконка не найдена — остаётся системная")
            return

        try:
            self.root.iconbitmap(default=str(icon_path))
        except Exception as e:
            print(f"[icon] iconbitmap не сработал: {e}")
            try:
                self._icon_img = tk.PhotoImage(file=str(icon_path))
                self.root.iconphoto(True, self._icon_img)
            except Exception as e2:
                print(f"[icon] iconphoto тоже не сработал: {e2}")

        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                    f"{branding.APP_SLUG}.{branding.APP_EXE_NAME}.1"
                )
            except Exception:
                pass

    # ==================================================================
    #  КОРНЕВОЙ LAYOUT
    # ==================================================================
    def _build_layout(self):
        p = self.palette
        self.main_frame = tk.Frame(self.root, bg=p["bg"])
        self.main_frame.pack(fill=tk.BOTH, expand=True)

        self.rail = tk.Frame(self.main_frame, bg=p["bg"], width=68)
        self.rail.pack(side=tk.LEFT, fill=tk.Y)
        self.rail.pack_propagate(False)

        self.content = tk.Frame(self.main_frame, bg=p["bg"])
        self.content.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

    # ==================================================================
    #  РЕЛЬС
    # ==================================================================
    # ключ, значок, неоновый оттенок, заголовок, описание, тип
    # тип: view — раздел в основной области, action — действие, flyout — меню
    RAIL_SECTIONS = (
        ("collage", "collage", "violet", "Коллаж",
         "Фото, раскладка и предпросмотр", "view"),
        ("templates", "template", "pink", "Шаблоны",
         "Готовые и свои стили оформления", "view"),
        ("batch", "layers", "orange", "Пакетная обработка",
         "Сразу много папок — в коллажи", "view"),
        ("library", "book", "blue", "Библиотека",
         "Наборы шаблонов от автора", "view"),
        None,
        ("editor", "edit", "cyan", "Редактор фото",
         "Фильтры, обрезка, рисование · Ctrl+E", "action"),
        ("tools", "tools", "lime", "Инструменты",
         "Подписи, водяной знак, PDF и другое", "flyout"),
        ("plugins", "plugins", "white", "Плагины",
         "Что подключено и какие есть действия", "view"),
    )

    _SECTION_BUILDERS = {
        "plugins": ("screens.plugins", "build_plugins_view"),
        "batch": ("screens.batch", "build_batch_view"),
        "templates": ("screens.templates", "build_templates_view"),
        "library": ("screens.library", "build_library_view"),
        "account": ("screens.account", "build_account_view"),
        "admin": ("screens.admin", "build_admin_view"),
    }

    def _build_rail(self):
        p = self.palette

        logo_wrap = tk.Frame(self.rail, bg=p["bg"])
        logo_wrap.pack(pady=(12, 8))
        logo = LogoMark(logo_wrap, p, size=40, letter="P")
        logo.pack()
        logo.configure(cursor="hand2")
        logo.bind("<Button-1>", lambda e: self.back_to_hub())
        Tooltip(logo, f"{branding.APP_NAME}\nНажмите — меню приложений", p)

        warm = []
        self._rail_meta = {}
        bg = p["bg"].lstrip("#")
        light = (int(bg[0:2], 16) * 299 + int(bg[2:4], 16) * 587
                 + int(bg[4:6], 16) * 114) / 1000 > 150

        def hue_color(hue):
            # «белый» неон на светлой теме не виден — берём графитовый оттенок
            return "#6b6f8a" if (hue == "white" and light) else icons.NEON[hue]

        # Служебные разделы (админка, настройки, «О программе», обновление)
        # живут только в общем меню — в редакторе их кнопок быть не должно.
        sections = list(self.RAIL_SECTIONS)
        for entry in sections:
            if entry is None:                       # тонкий разделитель групп
                tk.Frame(self.rail, bg=p["border_soft"], height=1,
                         width=28).pack(pady=6)
                continue
            key, kind, hue, title, desc, typ = entry
            self._rail_meta[key] = entry
            color = hue_color(hue)
            btn = RailButton(self.rail, p, kind=kind, size=42, hue=color,
                             command=lambda k=key: self._set_section(k),
                             tooltip=f"{title}\n{desc}")
            btn.pack(pady=2)
            self.rail_buttons[key] = btn
            warm += [(kind, 24, neon_color(color, p["text_dim"], g), g)
                     for g in NEON_LEVELS]

        tk.Frame(self.rail, bg=p["bg"]).pack(fill=tk.BOTH, expand=True)

        # Внизу рельса — «Назад» в меню приложений. Это не выход из аккаунта:
        # сессия, лицензия и настройки сохраняются, меню просто снова выходит
        # на передний план. «Личный кабинет» живёт в общем меню.
        back_wrap = tk.Frame(self.rail, bg=p["bg"])
        back_wrap.pack(side=tk.BOTTOM, pady=(4, 8))
        back_hue = hue_color("cyan")
        back_btn = RailButton(
            back_wrap, p, kind="logout", size=42, hue=back_hue,
            command=self.back_to_hub,
            tooltip="Назад\nВернуться в меню приложений")
        back_btn.pack()
        tk.Label(back_wrap, text="Назад", bg=p["bg"], fg=p["text_dim"],
                 font=("Segoe UI", 8)).pack(pady=(2, 0))
        self.rail_buttons["back"] = back_btn
        warm += [("logout", 24, neon_color(back_hue, p["text_dim"], g), g)
                 for g in NEON_LEVELS]

        icons.warm_neon(warm)           # готовим неон в фоне, чтобы не тормозило
        if anim.effects_enabled():      # вывеска «включается» по очереди
            for i, btn in enumerate(self.rail_buttons.values()):
                btn.power_on(delay_ms=350 + 90 * i)
        self._set_section("collage")

    def _set_section(self, key):
        meta = getattr(self, "_rail_meta", {}).get(key)
        typ = meta[5] if meta else "view"
        if typ == "action":
            self._rail_action(key)
            return
        if typ == "flyout":
            self._rail_flash(key)
            self._open_tools_menu(key)
            return

        if key in self._SECTION_BUILDERS and key not in self.views:
            import importlib
            modname, func = self._SECTION_BUILDERS[key]
            try:
                mod = importlib.import_module("." + modname, __package__)
                self.views[key] = getattr(mod, func)(self.content, self)
            except Exception as e:
                messagebox.showerror(
                    "Ошибка",
                    f"Не удалось открыть раздел «{key}»:\n{e}"
                )
                return

        prev = self.active_section
        for v in self.views.values():
            v.pack_forget()

        target = self.views.get(key)
        if target is not None:
            target.pack(fill=tk.BOTH, expand=True,
                        padx=(0, 14), pady=(14, 0))
            if key != prev and getattr(self, "_plugins_loaded", False):
                self._rise_in(target)

        for k, btn in self.rail_buttons.items():
            if k in self._rail_meta and self._rail_meta[k][5] != "view":
                continue                      # действия/меню не «залипают»
            btn.set_active(k == key)
        self.active_section = key

    def _rail_flash(self, key):
        btn = self.rail_buttons.get(key)
        if btn is not None and anim.effects_enabled():
            btn._start_flicker()

    def _rail_action(self, key):
        self._rail_flash(key)
        if key == "editor":
            try:
                from .plugins import photo_editor
                photo_editor._open_for_current(self)
            except Exception as e:
                self.set_status(f"Редактор недоступен: {e}")

    # значки для пунктов меню «Инструменты» по ключевым словам названия
    _TOOL_ICONS = (("подпис", "caption"), ("водян", "eye"), ("pdf", "download"),
                   ("шаблон", "template"), ("редактор", "edit"),
                   ("редактир", "edit"),
                   ("обрез", "edit"), ("буфер", "clipboard"),
                   ("пакет", "layers"), ("обнов", "refresh"),
                   ("сохран", "save"), ("загруз", "folder"),
                   ("откры", "folder"))

    def _tool_icon(self, label):
        low = label.lower()
        for word, icon in self._TOOL_ICONS:
            if word in low:
                return icon
        return "wand"

    def _open_tools_menu(self, key="tools"):
        """Меню «Инструменты»: собирается из действий, которые зарегистрировали
        плагины, — поэтому всегда актуально."""
        btn = self.rail_buttons.get(key)
        x = (btn.winfo_rootx() + btn.winfo_width() + 6) if btn else 80
        y = btn.winfo_rooty() if btn else 120
        items, seen = [], set()
        known = ("Файл", "Правка", "Вид", "Справка")
        groups = list(known) + [g for g in self.plugin_actions if g not in known]
        for g in groups:
            # шаблоны вынесены в отдельный раздел рельса — здесь не дублируем
            acts = [a for a in self.plugin_actions.get(g, [])
                    if a["label"] not in seen
                    and "шаблон" not in a["label"].lower()]
            if not acts:
                continue
            if items:
                items.append("-")
            items.append({"title": g})
            for a in acts:
                seen.add(a["label"])
                items.append({
                    "label": a["label"], "command": a["command"],
                    "icon": self._tool_icon(a["label"]),
                    "shortcut": a.get("accelerator") or "",
                })
        if not items:
            items = [{"label": "Нет доступных действий", "enabled": False}]
        popup.show(self.root, self.palette, items, x, y, min_width=250)

    def _rise_in(self, widget):
        """Раздел «всплывает» снизу вверх за ~220 мс."""
        def step(t):
            widget.pack_configure(pady=(int(14 + 26 * (1 - t)), 0))
        anim.get(self.root).animate(220, step, key="section-rise",
                                    easing=anim.ease_out_cubic)

    def show_settings(self):
        from .screens.settings import open_settings_dialog
        open_settings_dialog(self)

    # ==================================================================
    #  ОБНОВЛЕНИЯ
    # ==================================================================
    def _on_update_click(self):
        """Клик по кнопке обновления в рельсе."""
        try:
            from .plugins import updater_ui
            updater_ui.open_update_dialog(self)
        except Exception as e:
            print(f"[update] не удалось открыть диалог: {e}")

    def set_update_badge(self, info):
        """Значок обновления теперь живёт только в общем меню (launcher/hub.py).

        В редакторе кнопки «Обновление» больше нет — метод оставлен, потому что
        его вызывает плагин auto_updater (и reload_ui), и он должен оставаться
        безопасным no-op.
        """
        self._update_info = info

    # ==================================================================
    #  ХЕЛПЕРЫ ПАНЕЛЕЙ
    # ==================================================================
    def _panel(self, parent, p):
        outer = tk.Frame(parent, bg=p["border"], bd=0)
        inner = tk.Frame(outer, bg=p["surface"], bd=0)
        inner.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)
        return outer, inner

    def _section_title(self, parent, text, p):
        tk.Label(parent, text=text.upper(),
                 bg=p["surface"], fg=p["text_faint"],
                 font=("Segoe UI", 8, "bold"),
                 anchor="w").pack(fill=tk.X, padx=20, pady=(14, 6))

    def _small_button(self, parent, text, command, danger=False):
        p = self.palette
        accent = p["danger"] if danger else p["text"]
        btn = tk.Button(parent, text=text, command=command,
                        bg=p["surface_alt"], fg=accent,
                        activebackground=p["surface_hi"],
                        activeforeground=accent,
                        disabledforeground=p["text_faint"],
                        bd=0, relief="flat", cursor="hand2",
                        highlightthickness=0,
                        font=("Segoe UI", 9), padx=10, pady=5)
        btn.bind("<Enter>", lambda e: btn.cget("state") == "normal"
                 and btn.config(bg=p["surface_hi"]))
        btn.bind("<Leave>", lambda e: btn.config(bg=p["surface_alt"]))
        return btn

    def _section_divider(self, parent, p):
        wrap = tk.Frame(parent, bg=p["surface"])
        wrap.pack(fill=tk.X, padx=20, pady=(14, 0))
        tk.Frame(wrap, bg=p["border_soft"], height=1).pack(fill=tk.X)

    def _setting_label(self, parent, text, row, p):
        tk.Label(parent, text=text,
                 bg=p["surface"], fg=p["text"],
                 font=("Segoe UI", 10)).grid(
            row=row, column=0, sticky="w", pady=6)

    # ==================================================================
    #  BODY
    # ==================================================================
    def _apply_hud_ttk(self):
        """Подкрасить стандартные ttk-поля в тон HUD (тема хаба не важна)."""
        from tkinter import ttk
        p = self.palette
        try:
            style = ttk.Style(self.root)
            for name in ("TCombobox", "TSpinbox", "TEntry"):
                style.configure(
                    name, fieldbackground=p["surface_alt"],
                    background=p["surface_alt"], foreground=p["text"],
                    arrowcolor=p["text_dim"], bordercolor=p["border"],
                    lightcolor=p["surface_alt"], darkcolor=p["surface_alt"],
                    insertcolor=p["text"], selectbackground=p["accent"],
                    selectforeground="#04141A")
                style.map(
                    name,
                    fieldbackground=[("readonly", p["surface_alt"]),
                                     ("active", p["surface_hi"]),
                                     ("focus", p["surface_hi"])],
                    background=[("readonly", p["surface_alt"]),
                                ("active", p["surface_hi"])],
                    foreground=[("readonly", p["text"])],
                    bordercolor=[("focus", p["accent"])])
            for orient in ("Vertical", "Horizontal"):
                style.configure(
                    f"{orient}.TScrollbar",
                    background=p["surface_hi"], troughcolor=p["panel"],
                    bordercolor=p["panel"], lightcolor=p["surface_hi"],
                    darkcolor=p["surface_hi"], arrowcolor=p["text_dim"],
                    relief="flat", gripcount=0, arrowsize=12)
            style.map(f"{'Vertical'}.TScrollbar",
                      background=[("active", p["border"]),
                                  ("pressed", p["accent"])])
        except Exception:
            pass

    def _chip(self, parent, text="", color=None):
        """Компактный HUD-чип в палитре редактора."""
        p = self.palette
        color = color or p["text_dim"]
        return hud.Chip(
            parent, 1.0, text, fg=color, bg=p["surface_alt"],
            border=hud.mix(color, p["surface_alt"], 0.35),
            font=hud.font_mono(8, True), padx=7, pady=1)

    def _hud_button(self, parent, text, command, *, variant="ghost",
                    accent=None, height=28, padx=10, width=None):
        p = self.palette
        return hud.HudButton(
            parent, 1.0, text=text, command=command, variant=variant,
            height=height, padx=padx, width=width,
            accent=accent or p["cyan"], bg=p["panel"])

    def _magenta_palette(self):
        """Палитра для сегментов: активный инструмент — магента (план 12.1)."""
        p = dict(self.palette)
        p.update({
            "accent": hud.MAGENTA,
            "accent_hi": hud.mix(hud.MAGENTA, "#ffffff", 0.28),
            "accent_lo": hud.mix(hud.MAGENTA, "#000000", 0.35),
            "accent_soft": hud.mix(hud.PANEL2, hud.MAGENTA, 0.18),
        })
        return p

    def _build_body(self):
        import tkinter.ttk as ttk
        p = self.palette
        body = tk.Frame(self.content, bg=p["bg"])
        body.pack(fill=tk.BOTH, expand=True, padx=(0, 14), pady=(14, 0))

        self._build_header(body)

        work = tk.Frame(body, bg=p["bg"])
        work.pack(fill=tk.BOTH, expand=True, pady=(10, 0))

        self._build_tools_panel(work)
        self._build_right_panel(work)
        self._build_grid_panel(work)

        self._set_active_tool(self.active_tool)
        self.views["collage"] = body
        fx.stagger_rise([self.tools_panel, self.grid_panel, self.right_panel])

    # ------------------------------------------------------------------
    #  ШАПКА: «ФОТО» + действия
    # ------------------------------------------------------------------
    def _build_header(self, parent):
        p = self.palette
        header = hud.HudPanel(parent, 1.0, bg=p["panel"], border=p["border"],
                              brackets=True, pad=0)
        header.pack(fill=tk.X)
        self.header_panel = header
        inner = header.content

        left = tk.Frame(inner, bg=p["panel"])
        left.pack(side=tk.LEFT, padx=(14, 0), pady=8)
        # магентовая полоса — визуальный якорь названия редактора
        tk.Frame(left, bg=p["magenta"], width=3).pack(side=tk.LEFT, fill=tk.Y,
                                                      padx=(0, 12))
        words = tk.Frame(left, bg=p["panel"])
        words.pack(side=tk.LEFT)
        line = tk.Frame(words, bg=p["panel"])
        line.pack(anchor="w")
        tk.Label(line, text="ФОТО", bg=p["panel"], fg=p["text"],
                 font=hud.font_head(20)).pack(side=tk.LEFT)
        tk.Label(line, text=" / КОЛЛАЖ", bg=p["panel"], fg=p["cyan"],
                 font=hud.font_mono(9, True)).pack(side=tk.LEFT,
                                                   padx=(8, 0), pady=(5, 0))
        tk.Label(words, text="ECO BURO · РЕДАКТОР ФОТО",
                 bg=p["panel"], fg=p["text_dim"],
                 font=hud.font_mono(8)).pack(anchor="w")

        actions = tk.Frame(inner, bg=p["panel"])
        actions.pack(side=tk.RIGHT, padx=12, pady=8)
        self.header_open_btn = self._hud_button(
            actions, "ОТКРЫТЬ", self.choose_photos_dialog,
            variant="primary", height=30, padx=12)
        self.header_open_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.header_folder_btn = self._hud_button(
            actions, "ПАПКА", self.load_from_folder, height=30, padx=9)
        self.header_folder_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.header_captions_btn = self._hud_button(
            actions, "ПОДПИСИ", self.open_captions_dialog,
            height=30, padx=9, accent=p["magenta"])
        self.header_captions_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.header_refresh_btn = self._hud_button(
            actions, "F5", self.update_preview, height=30, padx=9)
        self.header_refresh_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.header_back_btn = self._hud_button(
            actions, "В МЕНЮ", self.back_to_hub, height=30, padx=9,
            accent=p["cyan"])
        self.header_back_btn.pack(side=tk.LEFT)

    # ------------------------------------------------------------------
    #  ЛЕВАЯ ПАНЕЛЬ: инструменты
    # ------------------------------------------------------------------
    def _build_tools_panel(self, parent):
        import tkinter.ttk as ttk
        p = self.palette
        panel = hud.HudPanel(parent, 1.0, bg=p["panel"], border=p["border"],
                             brackets=True, pad=0)
        panel.pack(side=tk.LEFT, fill=tk.Y)
        panel.configure(width=252)
        panel.pack_propagate(False)
        self.tools_panel = panel

        # Панель инструментов может не поместиться при 150 % DPI — прокрутка.
        scroll = SmoothScrollFrame(panel.content, p, bg=p["panel"], step=0.08)
        scroll.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)
        self.tools_scroll = scroll
        body = scroll.inner

        def section(title, color=None):
            sec = hud.Section(body, 1.0, title, color=color or p["cyan"],
                              bg=p["panel"], pad=0)
            sec.pack(fill=tk.X, padx=12, pady=(8, 1))
            return sec.body

        # --- инструмент (активный — магента) ---
        tools = section("ИНСТРУМЕНТ", p["magenta"])
        self.tool_segment = SegmentedControl(
            tools, self._magenta_palette(),
            [("grid", "СЕТКА"), ("captions", "ПОДПИСИ"),
             ("export", "ЭКСПОРТ")],
            value=self.active_tool, command=self._on_tool_change,
            font_size=7, padx=5, pady=4)
        self.tool_segment.pack(anchor="w")

        # --- раскладка и режим ---
        layout = section("РАСКЛАДКА")
        ttk.Combobox(layout, textvariable=self.layout_var,
                     values=list(LAYOUTS.keys()),
                     state="readonly").pack(fill=tk.X)
        mode_row = tk.Frame(layout, bg=p["panel"])
        mode_row.pack(fill=tk.X, pady=(8, 0))
        tk.Label(mode_row, text="Режим", bg=p["panel"], fg=p["text_dim"],
                 font=hud.font_mono(8)).pack(side=tk.LEFT)
        self.mode_segment = SegmentedControl(
            mode_row, self._magenta_palette(),
            [("fit", "Вписать"), ("fill", "Заполнить")],
            variable=self.mode_var, font_size=7, padx=6, pady=3)
        self.mode_segment.pack(side=tk.RIGHT)

        # --- зум сетки ---
        grid = section("СЕТКА")
        zoom_row = tk.Frame(grid, bg=p["panel"])
        zoom_row.pack(fill=tk.X)
        self.zoom_minus_btn = self._hud_button(
            zoom_row, "−", lambda: self._step_zoom(-1), height=26, padx=8,
            accent=p["magenta"])
        self.zoom_minus_btn.pack(side=tk.LEFT)
        self.zoom_label = tk.Label(
            zoom_row, text=f"{self.grid_thumb} px", bg=p["panel"],
            fg=p["text"], font=hud.font_mono(9, True))
        self.zoom_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.zoom_plus_btn = self._hud_button(
            zoom_row, "+", lambda: self._step_zoom(1), height=26, padx=8,
            accent=p["magenta"])
        self.zoom_plus_btn.pack(side=tk.LEFT)
        tk.Label(grid, text="колесо · −/+ зум",
                 bg=p["panel"], fg=p["text_faint"],
                 font=hud.font_mono(7)).pack(anchor="w", pady=(4, 0))

        # --- ячейка: размер, рамка, цвета ---
        cell = section("ЯЧЕЙКА")
        fields = tk.Frame(cell, bg=p["panel"])
        fields.pack(fill=tk.X)
        fields.columnconfigure(1, weight=1)

        def field_label(text, row):
            tk.Label(fields, text=text, bg=p["panel"], fg=p["text_dim"],
                     font=hud.font_mono(8)).grid(
                row=row, column=0, sticky="w", pady=3)

        field_label("Размер", 0)
        size_row = tk.Frame(fields, bg=p["panel"])
        size_row.grid(row=0, column=1, sticky="e", pady=3)
        ttk.Spinbox(size_row, from_=50, to=4000, increment=50,
                    textvariable=self.cell_var, width=6).pack(side=tk.LEFT)
        tk.Label(size_row, text="px", bg=p["panel"], fg=p["text_faint"],
                 font=hud.font_mono(7)).pack(side=tk.LEFT, padx=(5, 0))

        field_label("Рамка", 1)
        border_row = tk.Frame(fields, bg=p["panel"])
        border_row.grid(row=1, column=1, sticky="e", pady=3)
        ttk.Spinbox(border_row, from_=0, to=300, increment=5,
                    textvariable=self.border_var, width=6).pack(side=tk.LEFT)
        tk.Label(border_row, text="px", bg=p["panel"], fg=p["text_faint"],
                 font=hud.font_mono(7)).pack(side=tk.LEFT, padx=(5, 0))

        field_label("Цвет рамки", 2)
        self.border_color_btn = ColorSwatch(
            fields, p, color=self.config["border_color"], size=30,
            command=self._choose_border_color)
        self.border_color_btn.grid(row=2, column=1, sticky="e", pady=3)

        field_label("Фон ячейки", 3)
        self.bg_color_btn = ColorSwatch(
            fields, p, color=self.config["bg_color"], size=30,
            command=self._choose_bg_color)
        self.bg_color_btn.grid(row=3, column=1, sticky="e", pady=3)

        # --- фото: загрузка/очистка ---
        photos = section("ФОТО")
        self.tools_open_btn = self._hud_button(
            photos, "ЗАГРУЗИТЬ ФОТО", self.choose_photos_dialog,
            variant="primary", height=30)
        self.tools_open_btn.pack(fill=tk.X, pady=(0, 5))
        self.folder_btn = self._hud_button(
            photos, "ИЗ ПАПКИ", self.load_from_folder, height=28)
        self.folder_btn.pack(fill=tk.X, pady=(0, 5))
        self.clear_all_btn = self._hud_button(
            photos, "ОЧИСТИТЬ ВСЁ", self.clear_all, variant="danger",
            height=28)
        self.clear_all_btn.pack(fill=tk.X)

        # --- массовый выбор ---
        bulk = section("ВЫДЕЛЕНО", p["amber"])
        self.mark_all_btn = self._hud_button(
            bulk, "ВЫБРАТЬ ВСЕ", self.toggle_mark_all, height=28)
        self.mark_all_btn.pack(fill=tk.X, pady=(0, 5))
        self.bulk_delete_btn = self._hud_button(
            bulk, "УДАЛИТЬ (0)", self.delete_marked, variant="danger",
            height=28)
        self.bulk_delete_btn.pack(fill=tk.X)
        tk.Label(bulk, text="Ctrl+клик — отметить",
                 bg=p["panel"], fg=p["text_faint"],
                 font=hud.font_mono(7)).pack(anchor="w", pady=(6, 0))

        scroll.bind_wheel_tree()

    # ------------------------------------------------------------------
    #  ЦЕНТР: сетка фото
    # ------------------------------------------------------------------
    def _build_grid_panel(self, parent):
        p = self.palette
        panel = hud.HudPanel(parent, 1.0, bg=p["panel"], border=p["border"],
                             brackets=True, pad=0)
        panel.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(12, 0))
        self.grid_panel = panel
        content = panel.content

        head = tk.Frame(content, bg=p["panel"])
        head.pack(fill=tk.X, padx=14, pady=(12, 4))
        tk.Label(head, text="СЕТКА ФОТО", bg=p["panel"], fg=p["text_faint"],
                 font=hud.font_mono(8, True)).pack(side=tk.LEFT)
        self.grid_count_chip = self._chip(head, "0 / 0", p["cyan"])
        self.grid_count_chip.pack(side=tk.LEFT, padx=(10, 0))
        self.selection_chip = self._chip(head, "выделено 0 из 0", p["text_dim"])
        self.selection_chip.pack(side=tk.LEFT, padx=(6, 0))
        self.zoom_chip = self._chip(head, f"{self.grid_thumb} px", p["magenta"])
        self.zoom_chip.pack(side=tk.RIGHT)
        self.readiness_chip = self._chip(head, "ГОТОВО", p["lime"])
        self.readiness_chip.pack(side=tk.RIGHT, padx=(0, 6))

        self.grid_scroll = SmoothScrollFrame(content, p, bg=p["panel"],
                                             step=0.08)
        self.grid_scroll.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 4))
        self.slots_grid = self.grid_scroll.inner
        self.slots_grid.configure(bg=p["panel"])
        self._cells_wrap = tk.Frame(self.slots_grid, bg=p["panel"])
        self._cells_wrap.pack(anchor="n", expand=True, pady=10)

        self.slot_widgets = []
        self._build_slots()

        foot = tk.Frame(content, bg=p["panel"])
        foot.pack(fill=tk.X, padx=14, pady=(0, 10))
        self._grid_hint_label = tk.Label(
            foot, text="Перетащите фото в ячейку · Ctrl+клик — отметить",
            bg=p["panel"], fg=p["text_faint"], font=hud.font_mono(7))
        self._grid_hint_label.pack(side=tk.LEFT)
        self.dnd_chip = self._chip(foot, "DND", p["text_faint"])
        self.dnd_chip.pack(side=tk.RIGHT)

        # баннер «отпустите» в нижней полосе: не закрывает миниатюры
        self._drop_banner = tk.Label(
            foot, text="ОТПУСТИТЕ, ЧТОБЫ ДОБАВИТЬ ФОТО",
            bg=hud.mix(p["panel"], p["magenta"], 0.18),
            fg=p["magenta"], font=hud.font_mono(8, True),
            padx=10, pady=2, bd=0)
        self.grid_scroll.canvas.bind("<Configure>", self._on_grid_resize,
                                     add="+")
        self._setup_grid_dnd()

    # ------------------------------------------------------------------
    #  ПРАВАЯ ПАНЕЛЬ: предпросмотр, подписи, экспорт
    # ------------------------------------------------------------------
    def _build_right_panel(self, parent):
        p = self.palette
        panel = hud.HudPanel(parent, 1.0, bg=p["panel"], border=p["border"],
                             brackets=True, pad=0)
        panel.pack(side=tk.RIGHT, fill=tk.Y)
        panel.configure(width=336)
        panel.pack_propagate(False)
        self.right_panel = panel
        content = panel.content

        head = tk.Frame(content, bg=p["panel"])
        head.pack(fill=tk.X, padx=14, pady=(12, 4))
        tk.Label(head, text="ПРЕДПРОСМОТР", bg=p["panel"],
                 fg=p["text_faint"],
                 font=hud.font_mono(8, True)).pack(side=tk.LEFT)
        self.preview_size_chip = self._chip(head, "—", p["cyan"])
        self.preview_size_chip.pack(side=tk.RIGHT)

        bottom = tk.Frame(content, bg=p["panel"])
        bottom.pack(side=tk.BOTTOM, fill=tk.X, padx=14, pady=(2, 10))

        stage = tk.Frame(content, bg=p["bg"], bd=0, highlightthickness=1,
                         highlightbackground=p["border"])
        stage.pack(fill=tk.BOTH, expand=True, padx=14, pady=(2, 8))
        self.preview_stage = stage
        self.preview_label = tk.Label(
            stage,
            text="Здесь появится коллаж\n\nВыберите фото\n"
                 "или перетащите их в ячейки",
            bg=p["bg"], fg=p["text_dim"],
            font=hud.font_text(10), justify="center", wraplength=250)
        self.preview_label.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        stage.bind("<Configure>", self._on_preview_stage_resize, add="+")

        self._build_caption_block(bottom)
        self._build_export_block(bottom)

    def _build_caption_block(self, parent):
        p = self.palette
        box = tk.Frame(parent, bg=p["panel"])
        box.pack(fill=tk.X, pady=(0, 6))
        self._caption_accent = tk.Frame(box, bg=p["border"], height=2)
        self._caption_accent.pack(fill=tk.X)
        row = tk.Frame(box, bg=p["panel"])
        row.pack(fill=tk.X, pady=(5, 2))
        tk.Label(row, text="ПОДПИСЬ", bg=p["panel"], fg=p["text_faint"],
                 font=hud.font_mono(8, True)).pack(side=tk.LEFT)
        self.caption_slot_chip = self._chip(row, "ЯЧЕЙКА 1", p["text_dim"])
        self.caption_slot_chip.pack(side=tk.RIGHT)
        self.caption_count_chip = self._chip(row, "0 / 0", p["cyan"])
        self.caption_count_chip.pack(side=tk.RIGHT, padx=(0, 6))

        self.caption_preview = tk.Label(
            box, text="Подпись не задана", bg=p["surface_alt"],
            fg=p["text_faint"], font=hud.font_text(9), justify="left",
            anchor="w", wraplength=284, padx=10, pady=5)
        self.caption_preview.pack(fill=tk.X, pady=(3, 5))
        self.caption_btn = self._hud_button(
            box, "НАСТРОИТЬ ПОДПИСИ", self.open_captions_dialog,
            height=26, accent=p["magenta"])
        self.caption_btn.pack(fill=tk.X)

    def _build_export_block(self, parent):
        p = self.palette
        box = tk.Frame(parent, bg=p["panel"])
        box.pack(fill=tk.X)
        self._export_accent = tk.Frame(box, bg=p["border"], height=2)
        self._export_accent.pack(fill=tk.X)
        row = tk.Frame(box, bg=p["panel"])
        row.pack(fill=tk.X, pady=(5, 2))
        tk.Label(row, text="ЭКСПОРТ", bg=p["panel"], fg=p["text_faint"],
                 font=hud.font_mono(8, True)).pack(side=tk.LEFT)
        self.quality_label = tk.Label(
            row, text=f"JPEG {int(self.config['quality'])}%",
            bg=p["panel"], fg=p["text"],
            font=hud.font_mono(8, True))
        self.quality_label.pack(side=tk.RIGHT)

        self.quality_slider = GradientSlider(
            box, p, from_=60, to=100,
            value=float(self.config["quality"]),
            command=self._on_quality_slider, height=20)
        self.quality_slider.pack(fill=tk.X, pady=(0, 2))
        self.quality_slider.bind("<Button-1>",
                                 lambda e: self._set_active_tool("export"),
                                 add="+")

        size_row = tk.Frame(box, bg=p["panel"])
        size_row.pack(fill=tk.X, pady=(0, 4))
        tk.Label(size_row, text="Выход", bg=p["panel"],
                 fg=p["text_dim"], font=hud.font_mono(8)).pack(side=tk.LEFT)
        self.output_size_label = tk.Label(
            size_row, text="—", bg=p["panel"], fg=p["cyan"],
            font=hud.font_mono(8, True))
        self.output_size_label.pack(side=tk.RIGHT)

        # --- прогресс экспорта: проценты, время, «открыть папку» ---
        prog = tk.Frame(box, bg=p["surface_alt"], highlightthickness=1,
                        highlightbackground=p["border"])
        prog.pack(fill=tk.X, pady=(2, 6))
        prow = tk.Frame(prog, bg=p["surface_alt"])
        prow.pack(fill=tk.X, padx=8, pady=(5, 2))
        tk.Label(prow, text="ПРОГРЕСС", bg=p["surface_alt"],
                 fg=p["text_faint"], font=hud.font_mono(7, True)).pack(
            side=tk.LEFT)
        self.export_percent = tk.Label(
            prow, text="0%", bg=p["surface_alt"], fg=p["cyan"],
            font=hud.font_mono(9, True))
        self.export_percent.pack(side=tk.RIGHT)
        self.export_time = tk.Label(
            prow, text="0:00", bg=p["surface_alt"], fg=p["text_dim"],
            font=hud.font_mono(8))
        self.export_time.pack(side=tk.RIGHT, padx=(0, 8))
        self.export_bar = HudProgressBar(prog, p, height=6,
                                         color=p["cyan"])
        self.export_bar.pack(fill=tk.X, padx=8, pady=(0, 3))
        erow = tk.Frame(prog, bg=p["surface_alt"])
        erow.pack(fill=tk.X, padx=8, pady=(0, 5))
        self.export_note = tk.Label(
            erow, text="Готов к сохранению", bg=p["surface_alt"],
            fg=p["text_dim"], font=hud.font_mono(7, True), anchor="w")
        self.export_note.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.open_folder_btn = self._hud_button(
            erow, "ОТКРЫТЬ ПАПКУ", self.open_export_folder,
            height=22, padx=6, accent=p["cyan"])
        self.open_folder_btn.pack(side=tk.RIGHT)
        self.open_folder_btn.set_enabled(False)

        self.save_btn = GradientButton(
            box, p, text="Сохранить как…", icon="save", height=40,
            command=lambda: self.combine_and_save(force_dialog=True))
        self.save_btn.pack(fill=tk.X, pady=(0, 5))
        self.save_btn.bind("<Button-1>",
                           lambda e: self._set_active_tool("export"),
                           add="+")
        self.copy_btn = self._hud_button(
            box, "КОПИРОВАТЬ В БУФЕР",
            self.copy_collage_to_clipboard_with_ui, height=28)
        self.copy_btn.pack(fill=tk.X)

    # ------------------------------------------------------------------
    #  ИНСТРУМЕНТЫ: переключение, подсветка
    # ------------------------------------------------------------------
    def _on_tool_change(self, key):
        self._set_active_tool(key, focus=True)
        names = {"grid": "Сетка фото", "captions": "Подписи",
                 "export": "Экспорт"}
        self.set_status(f"Инструмент: {names.get(key, key)}")

    def _set_active_tool(self, key, focus=False):
        """Активный инструмент: магентовая полоса у панели и сегмента."""
        if key not in ("grid", "captions", "export"):
            return
        self.active_tool = key
        try:
            if getattr(self, "tool_segment", None) is not None:
                self.tool_segment.set(key)
        except tk.TclError:
            pass
        p = self.palette
        if getattr(self, "grid_panel", None) is not None:
            self.grid_panel.set_border(p["magenta"] if key == "grid"
                                       else p["border"])
        for name, target in (("_caption_accent", "captions"),
                             ("_export_accent", "export")):
            accent = getattr(self, name, None)
            if accent is not None:
                try:
                    accent.configure(bg=p["magenta"] if key == target
                                     else p["border"])
                except tk.TclError:
                    pass
        if focus:
            try:
                if key == "captions" and self.caption_entries:
                    self.caption_entries[0].entry.focus_set()
                elif key == "grid":
                    self.grid_scroll.canvas.focus_set()
            except (tk.TclError, IndexError):
                pass

    # ------------------------------------------------------------------
    #  ЗУМ СЕТКИ
    # ------------------------------------------------------------------
    @staticmethod
    def _clamp_zoom(value):
        try:
            value = int(value)
        except (TypeError, ValueError):
            value = 168
        return max(112, min(240, value))

    def _thumb_size(self):
        """Размер миниатюры внутри ячейки (ячейка минус поля)."""
        return max(56, int(self.grid_thumb) - 18)

    def _step_zoom(self, direction):
        step = 16 if direction > 0 else -16
        self._set_grid_zoom(self.grid_thumb + step)

    def _set_grid_zoom(self, value):
        value = self._clamp_zoom(value)
        if value != self.grid_thumb:
            self.grid_thumb = value
            self.config["grid_zoom"] = value
            self.config.save()
            for slot in self.slot_widgets:
                slot.set_size(value)
            for i in range(len(self.photos)):
                self.update_slot(i)
        try:
            self.zoom_label.config(text=f"{value} px")
        except (AttributeError, tk.TclError):
            pass
        if getattr(self, "zoom_chip", None) is not None:
            self.zoom_chip.set_text(f"{value} px", self.palette["magenta"])
        self._regrid_slots(force=True)
        try:
            self.grid_scroll.bind_wheel_tree(self._cells_wrap)
        except (AttributeError, tk.TclError):
            pass
        self._update_grid_summary()
        self.set_status(f"Масштаб сетки: {value} px")
        return value

    # ------------------------------------------------------------------
    #  СЕТКА: колонки и отклик на ресайз
    # ------------------------------------------------------------------
    def _grid_columns_for_width(self):
        """Сколько ячеек влезает по ширине — без горизонтального скролла."""
        layout_cols = LAYOUTS.get(self.config["layout"], (2, 2))[0]
        try:
            width = self.grid_scroll.canvas.winfo_width()
        except AttributeError:
            width = 0
        if width < 80:
            width = 560
        per_cell = int(self.grid_thumb) + 24
        return max(1, min(layout_cols, max(1, (width - 8) // per_cell)))

    def _regrid_slots(self, force=False):
        if not self._slot_cells:
            self._grid_columns = 0
            return
        cols = self._grid_columns_for_width()
        if not force and cols == self._grid_columns:
            return
        self._grid_columns = cols
        for i, cell in enumerate(self._slot_cells):
            cell.grid(row=i // cols, column=i % cols, padx=6, pady=6,
                      sticky="n")
        for column in range(12):
            self._cells_wrap.columnconfigure(column, weight=0)
        scroll = getattr(self, "grid_scroll", None)
        if scroll is not None:
            scroll._on_inner()

    def _on_grid_resize(self, _event=None):
        if self._grid_resize_job is not None:
            try:
                self.root.after_cancel(self._grid_resize_job)
            except Exception:
                pass
        self._grid_resize_job = self.root.after(60, self._regrid_after_resize)

    def _regrid_after_resize(self):
        self._grid_resize_job = None
        self._regrid_slots()

    def _build_slots(self):
        p = self.palette
        for w in self._cells_wrap.winfo_children():
            w.destroy()

        self.slot_widgets = []
        self._slot_cells = []
        self.caption_entries = []
        cols, rows = LAYOUTS.get(self.config["layout"], (2, 2))
        total = cols * rows

        if len(self.photos) < total:
            self.photos.extend([None] * (total - len(self.photos)))
        elif len(self.photos) > total:
            self.photos = self.photos[:total]

        self.thumb_refs = [None] * total
        # выделенный слот мог остаться за пределами новой раскладки
        if self.selected_slot is not None and self.selected_slot >= total:
            self.selected_slot = None
        self.marked = {i for i in self.marked if i < total}
        if self._mark_anchor is not None and self._mark_anchor >= total:
            self._mark_anchor = None

        # Синхронизируем список подписей под новое количество слотов
        if len(self.captions) < total:
            self.captions.extend([""] * (total - len(self.captions)))

        for i in range(total):
            cell = tk.Frame(self._cells_wrap, bg=p["panel"])
            slot = Slot(
                cell, p, i,
                on_click=lambda e, idx=i: self.on_slot_click(idx, e),
                on_right_click=lambda e, idx=i: self.on_slot_context_menu(e, idx),
                on_double_click=lambda e, idx=i: self.on_slot_replace(idx),
                size=self.grid_thumb,
            )
            slot.pack()
            slot.bind("<ButtonPress-1>",
                      lambda e, idx=i: self._drag_start(idx, e), add="+")
            slot.bind("<B1-Motion>",
                      lambda e, idx=i: self._drag_move(idx, e), add="+")
            slot.bind("<ButtonRelease-1>",
                      lambda e, idx=i: self._drag_end(idx, e), add="+")
            self.slot_widgets.append(slot)
            self._bind_slot_dnd(slot)

            # --- поле для подписи под слотом ---
            cap_var = tk.StringVar(
                value=self.captions[i] if i < len(self.captions) else "")
            entry = CaptionEntry(cell, p, cap_var)
            entry.pack(fill=tk.X, pady=(4, 0))
            entry.entry.bind(
                "<FocusIn>",
                lambda e: self._set_active_tool("captions"), add="+")

            # сохраняем и обновляем превью при каждом изменении
            cap_var.trace_add(
                "write",
                lambda *a, idx=i, v=cap_var: self._on_caption_var_change(idx, v),
            )
            self._slot_cells.append(cell)
            self.caption_entries.append(entry)

        self.slot_containers = self.slot_widgets
        self.slot_labels = self.slot_widgets

        self._regrid_slots(force=True)
        for i in range(total):
            self.update_slot(i)

        # Колесо над новыми ячейками должно прокручивать сетку, а не теряться.
        try:
            self.grid_scroll.bind_wheel_tree(self._cells_wrap)
        except (AttributeError, tk.TclError):
            pass
        self._update_grid_summary()

        # Слоты — новые виджеты: всё, что было навешено на старые (например,
        # приёмники drag & drop), нужно навесить заново. Раньше это делалось
        # один раз при загрузке плагинов, поэтому после смены шаблона
        # перетаскивание фото в слоты переставало работать.
        for hook in list(self.slots_rebuilt_hooks):
            try:
                hook()
            except Exception as e:
                print(f"slots_rebuilt hook error: {e}")

    # ------------------------------------------------------------------
    #  DRAG & DROP ПРЯМО В СЕТКУ
    # ------------------------------------------------------------------
    def _setup_grid_dnd(self):
        """Приём файлов на пустую область сетки (ячейки регистрирует плагин)."""
        canvas = getattr(getattr(self, "grid_scroll", None), "canvas", None)
        if canvas is None or not hasattr(canvas, "drop_target_register"):
            self.dnd_ready = False
            return
        try:
            from tkinterdnd2 import DND_FILES, COPY
        except ImportError:
            self.dnd_ready = False
            return
        try:
            canvas.drop_target_register(DND_FILES)
            canvas.dnd_bind("<<DropEnter>>", self._on_grid_drop_enter)
            canvas.dnd_bind("<<DropLeave>>", self._on_grid_drop_leave)
            canvas.dnd_bind("<<Drop>>", self._on_grid_drop)
            self.dnd_ready = True
            self._dnd_copy = COPY
        except Exception as e:
            print(f"[dnd] сетка недоступна для перетаскивания: {e}")
            self.dnd_ready = False
        if getattr(self, "dnd_chip", None) is not None:
            self.dnd_chip.set_text("DND", self.palette["lime"]
                                   if self.dnd_ready
                                   else self.palette["text_faint"])

    def _bind_slot_dnd(self, slot):
        """Подсветка ячейки при перетаскивании (в дополнение к плагину)."""
        if not hasattr(slot, "drop_target_register"):
            return
        try:
            from tkinterdnd2 import DND_FILES
            slot.drop_target_register(DND_FILES)
            slot.dnd_bind("<<DropEnter>>",
                          lambda e, s=slot: self._on_slot_drop_enter(s),
                          add="+")
            slot.dnd_bind("<<DropLeave>>",
                          lambda e, s=slot: self._on_slot_drop_leave(s),
                          add="+")
        except Exception:
            pass

    def _rebind_slot_dnd_hints(self):
        """Повесить подсветку заново после плагина drag_drop.

        Плагин регистрирует ячейки раньше нас и вызывает dnd_bind без
        ``add="+"``, поэтому наши обработчики должны вставать после него —
        иначе магентовая подсветка ячейки при перетаскивании пропадала.
        """
        for slot in list(getattr(self, "slot_widgets", [])):
            self._bind_slot_dnd(slot)

    def _install_slot_dnd_hook(self):
        """Перепривязывать подсветку при каждой пересборке слотов."""
        fn = self._rebind_slot_dnd_hints
        if fn not in self.slots_rebuilt_hooks:
            self.slots_rebuilt_hooks.append(fn)
        self._rebind_slot_dnd_hints()

    def _on_slot_drop_enter(self, slot):
        try:
            slot.set_drop_hint(True)
        except tk.TclError:
            pass
        self._set_drop_visuals(True)

    def _on_slot_drop_leave(self, slot):
        try:
            slot.set_drop_hint(False)
        except tk.TclError:
            pass
        self._set_drop_visuals(False)

    def _on_grid_drop_enter(self, _event=None):
        self._set_drop_visuals(True)
        for slot in self.slot_widgets:
            try:
                slot.set_drop_hint(True)
            except tk.TclError:
                pass
        return getattr(self, "_dnd_copy", "copy")

    def _on_grid_drop_leave(self, _event=None):
        self._set_drop_visuals(False)
        for slot in self.slot_widgets:
            try:
                slot.set_drop_hint(False)
            except tk.TclError:
                pass

    def _set_drop_visuals(self, on):
        """Магентовая рамка сетки + баннер «отпустите» при перетаскивании."""
        on = bool(on)
        self._drop_active = on
        p = self.palette
        if getattr(self, "grid_panel", None) is not None:
            try:
                self.grid_panel.set_border(p["magenta"] if on else (
                    p["magenta"] if self.active_tool == "grid"
                    else p["border"]))
            except tk.TclError:
                pass
        banner = getattr(self, "_drop_banner", None)
        if banner is not None:
            try:
                if on:
                    self._grid_hint_label.pack_forget()
                    banner.pack(side=tk.LEFT, padx=(10, 0))
                else:
                    banner.pack_forget()
                    self._grid_hint_label.pack(side=tk.LEFT)
            except (AttributeError, tk.TclError):
                pass

    def _files_from_drop_event(self, event):
        data = getattr(event, "data", event)
        try:
            raw = self.root.tk.splitlist(data)
        except Exception:
            raw = [data]
        return _collect_image_paths(raw)

    def _on_grid_drop(self, event):
        """Файлы, брошенные на свободное место сетки → в свободные ячейки."""
        files = self._files_from_drop_event(event)
        self._set_drop_visuals(False)
        for slot in self.slot_widgets:
            try:
                slot.set_drop_hint(False)
            except tk.TclError:
                pass
        if not files:
            self.set_status("Перетащены не изображения")
            return getattr(self, "_dnd_copy", "copy")
        placed = self.fill_slots(files, start=None,
                                 undo_label="Перетаскивание фото")
        self.set_status(f"Перетащено файлов: {placed} → свободные ячейки")
        return getattr(self, "_dnd_copy", "copy")

    def _update_grid_summary(self):
        """Чипы над сеткой: сколько фото, выделено, масштаб, готовность."""
        if not hasattr(self, "grid_count_chip"):
            return
        p = self.palette
        n = sum(1 for path in self.photos if path)
        total = len(self.photos)
        self.grid_count_chip.set_text(f"{n} / {total}", p["cyan"])
        self.selection_chip.set_text(
            f"выделено {len(self.marked)} из {total}",
            p["amber"] if self.marked else p["text_dim"])
        try:
            self.zoom_chip.set_text(f"{self.grid_thumb} px", p["magenta"])
        except tk.TclError:
            pass
        if n >= total and total:
            self.readiness_chip.set_text("ГОТОВО", p["lime"])
        else:
            self.readiness_chip.set_text(f"НЕ ХВАТАЕТ {total - n}",
                                         p["amber"])
        self._update_caption_preview()

    def _update_caption_preview(self):
        """Превью подписи выбранной ячейки в правой панели."""
        if not hasattr(self, "caption_preview"):
            return
        p = self.palette
        idx = self.selected_slot
        if idx is None or idx >= len(self.captions):
            idx = next((i for i, c in enumerate(self.captions)
                        if c and c.strip()), 0)
        text = ""
        if 0 <= idx < len(self.captions):
            text = (self.captions[idx] or "").strip()
        try:
            self.caption_preview.config(
                text=text or "Подпись не задана",
                fg=p["text"] if text else p["text_faint"])
            self.caption_slot_chip.set_text(f"ЯЧЕЙКА {idx + 1}",
                                            p["text_dim"])
            filled = sum(1 for c in self.captions if c and c.strip())
            self.caption_count_chip.set_text(
                f"{filled} / {len(self.captions)}", p["cyan"])
        except tk.TclError:
            pass

    def open_captions_dialog(self):
        """Окно настроек подписей (плагин captions)."""
        opener = getattr(self, "_captions_opener", None)
        if opener:
            opener()
        else:
            self.set_status("Подписи недоступны: плагин не загружен")

    def _on_caption_var_change(self, idx, var):
        """Реагирует на ввод в поле подписи слота."""
        text = var.get()
        if idx >= len(self.captions):
            while len(self.captions) <= idx:
                self.captions.append("")
        self.captions[idx] = text
        self._update_caption_preview()
        self.schedule_preview()
    # ==================================================================
    #  STATUS BAR
    # ==================================================================
    def _build_statusbar(self):
        p = self.palette
        self._status_border = tk.Frame(self.root, bg=p["border_soft"], height=1)
        self._status_border.pack(fill=tk.X, side=tk.BOTTOM)

        self.status_bar = AnimatedStatusBar(self.root, p, height=34)
        self.status_bar.pack(fill=tk.X, side=tk.BOTTOM)

        self.status_var = tk.StringVar(value="Готово")
        self._status_reset_job = None

    # ==================================================================
    #  СЛОТЫ: содержимое
    # ==================================================================
    def update_slot(self, idx, animate=False):
        if idx >= len(self.slot_widgets):
            return
        slot = self.slot_widgets[idx]
        path = self.photos[idx] if idx < len(self.photos) else None
        if path is None:
            self.marked.discard(idx)
            slot.set_thumb(None)
            if idx < len(self.thumb_refs):
                self.thumb_refs[idx] = None
        else:
            try:
                thumb = self._make_thumb(path, self._thumb_size())
                slot.set_thumb(thumb, animate=animate)
                if idx < len(self.thumb_refs):
                    self.thumb_refs[idx] = thumb
            except Exception as e:
                print(f"Ошибка загрузки миниатюры слота {idx}: {e}")
                slot.set_thumb(None)
                if idx < len(self.thumb_refs):
                    self.thumb_refs[idx] = None
        slot.set_marked(idx in self.marked)
        slot.update_border(selected=(self.selected_slot == idx))
        self._update_caption_preview()

    def _make_thumb(self, path, size):
        from .core import load_rgb
        img = load_rgb(path, self.palette["slot_bg"])
        img.thumbnail((size, size), Image.LANCZOS)
        canvas = Image.new("RGB", (size, size), self.palette["slot_bg"])
        canvas.paste(img, ((size - img.width) // 2, (size - img.height) // 2))
        return ImageTk.PhotoImage(canvas)

    # ==================================================================
    #  КЛИКИ
    # ==================================================================
    def on_slot_click(self, idx, event=None):
        self._set_active_tool("grid")
        state = getattr(event, "state", 0) or 0
        if not isinstance(state, int):
            state = 0
        ctrl, shift = bool(state & 0x4), bool(state & 0x1)
        # Ctrl/Shift+клик — отметка для массового удаления; пока что-то
        # отмечено, обычный клик по фото тоже отмечает (а не меняет местами)
        if self.photos[idx] is not None and (ctrl or shift or self.marked):
            self._mark_click(idx, shift)
            return

        if self.photos[idx] is None:
            path = filedialog.askopenfilename(
                title=f"Выберите фото {idx + 1}",
                filetypes=[("Изображения", "*.jpg *.jpeg *.png *.bmp *.webp *.tif *.tiff *.gif"),
                           ("Все файлы", "*.*")]
            )
            if path:
                self._push_undo("Выбор фото")
                self.photos[idx] = path
                self.update_slot(idx, animate=True)
                self.schedule_preview()
                self.update_status()
            return

        if self.selected_slot is None:
            self.selected_slot = idx
            self.update_slot(idx)
        elif self.selected_slot == idx:
            self.selected_slot = None
            self.update_slot(idx)
        else:
            a, b = self.selected_slot, idx
            self._push_undo("Обмен фото")
            self.photos[a], self.photos[b] = self.photos[b], self.photos[a]
            self.selected_slot = None
            self.update_slot(a, animate=True)
            self.update_slot(b, animate=True)
            self.schedule_preview()

    # ------------------------------------------------------------------
    #  ПЕРЕТАСКИВАНИЕ ФОТО МЕЖДУ СЛОТАМИ (мышью)
    # ------------------------------------------------------------------
    def _slot_under_pointer(self, event):
        try:
            w = self.root.winfo_containing(event.x_root, event.y_root)
        except Exception:
            return None
        return w.index if isinstance(w, Slot) else None

    def _set_drag_over(self, idx):
        if idx == self._drag_over:
            return
        for i in (self._drag_over, idx):
            if i is not None and i < len(self.slot_widgets):
                w = self.slot_widgets[i]
                on = (i == idx)
                w.hover = on
                w._hv = 1.0 if on else 0.0
                w._redraw()
        self._drag_over = idx

    def _drag_start(self, idx, event):
        self._drag_src = (idx, event.x_root, event.y_root)
        self._drag_active = False

    def _drag_move(self, idx, event):
        src = self._drag_src
        if not src or src[0] != idx or self.photos[idx] is None:
            return
        if not self._drag_active:
            if abs(event.x_root - src[1]) + abs(event.y_root - src[2]) < 10:
                return
            self._drag_active = True
            try:
                self.slot_widgets[idx].config(cursor="fleur")
            except Exception:
                pass
        t = self._slot_under_pointer(event)
        self._set_drag_over(t if t != idx else None)

    def _drag_end(self, idx, event):
        src, active = self._drag_src, self._drag_active
        self._drag_src, self._drag_active = None, False
        if not (src and active) or src[0] != idx:
            return
        try:
            self.slot_widgets[idx].config(cursor="hand2")
        except Exception:
            pass
        self._set_drag_over(None)
        target = self._slot_under_pointer(event)
        if target is None or target == idx or target >= len(self.photos):
            self._deselect()
            return
        self._push_undo("Перенос фото")
        self.photos[idx], self.photos[target] = self.photos[target], self.photos[idx]
        self.selected_slot = None
        self.update_slot(idx, animate=True)
        self.update_slot(target, animate=True)
        self.schedule_preview()

    # ------------------------------------------------------------------
    #  МАССОВЫЙ ВЫБОР / УДАЛЕНИЕ
    # ------------------------------------------------------------------
    def _filled_indices(self):
        return [i for i, p in enumerate(self.photos) if p is not None]

    def _mark_click(self, idx, shift=False):
        self._deselect()
        if shift and self._mark_anchor is not None:
            lo, hi = sorted((self._mark_anchor, idx))
            for i in range(lo, hi + 1):
                if self.photos[i] is not None:
                    self.marked.add(i)
        else:
            if idx in self.marked:
                self.marked.discard(idx)
            else:
                self.marked.add(idx)
            self._mark_anchor = idx
        self._refresh_marks()

    def _refresh_marks(self):
        for i, w in enumerate(self.slot_widgets):
            w.set_marked(i in self.marked)
        self.update_status()

    def toggle_mark_all(self):
        filled = set(self._filled_indices())
        if not filled:
            return
        self._deselect()
        if self.marked >= filled:
            self.marked.clear()
        else:
            self.marked = set(filled)
        self._refresh_marks()

    def clear_marks(self):
        if self.marked:
            self.marked.clear()
            self._mark_anchor = None
            self._refresh_marks()

    def delete_marked(self):
        """Убирает все отмеченные фото разом (Ctrl+Z возвращает)."""
        targets = sorted(i for i in self.marked
                         if i < len(self.photos) and self.photos[i] is not None)
        if not targets:
            self.set_status("Сначала отметьте фото (Ctrl+клик)")
            return 0
        self._push_undo("Массовое удаление")
        for i in targets:
            self.photos[i] = None
        self.marked.clear()
        self._mark_anchor = None
        self.selected_slot = None
        for i in range(len(self.photos)):
            self.update_slot(i)
        self.schedule_preview()
        self.update_status()
        self.toasts.show(f"Убрано фото: {len(targets)}", kind="info",
                         action=("Вернуть", self.undo))
        return len(targets)

    def _focus_in_text(self):
        try:
            w = self.root.focus_get()
            return w is not None and w.winfo_class() in (
                "Entry", "TEntry", "Text", "TCombobox", "Spinbox", "TSpinbox")
        except Exception:
            return False

    def _on_delete_key(self):
        if self._focus_in_text():
            return
        if self.marked:
            self.delete_marked()
        elif self.selected_slot is not None:
            self.on_slot_clear(self.selected_slot)

    def _on_select_all_key(self):
        if self._focus_in_text():
            return
        self.toggle_mark_all()
        return "break"

    def _on_escape(self):
        if self.marked:
            self.clear_marks()
        else:
            self._deselect()

    def on_slot_context_menu(self, event, idx):
        has_photo = (idx < len(self.photos)) and (self.photos[idx] is not None)
        T = {"enabled": has_photo}
        items = [
            {"label": "Заменить фото…", "icon": "image", **T,
             "command": lambda: self.on_slot_replace(idx)},
            {"label": "Убрать из слота", "icon": "close", **T,
             "command": lambda: self.on_slot_clear(idx)},
            "-",
            {"label": "Повернуть вправо 90°", "icon": "refresh", **T,
             "command": lambda: self.rotate_slot(idx, 90)},
            {"label": "Повернуть влево 90°", "icon": "refresh", **T,
             "command": lambda: self.rotate_slot(idx, -90)},
            {"label": "Отразить по горизонтали", "icon": "shuffle", **T,
             "command": lambda: self.flip_slot(idx, "h")},
            {"label": "Отразить по вертикали", "icon": "shuffle", **T,
             "command": lambda: self.flip_slot(idx, "v")},
            "-",
            {"label": "Показать в проводнике", "icon": "folder", **T,
             "command": lambda: self.reveal_in_explorer(idx)},
            {"label": "Скопировать путь к файлу", "icon": "copy", **T,
             "command": lambda: self.copy_slot_path(idx)},
            "-",
            {"label": ("Снять отметку" if idx in self.marked
                       else "Отметить для удаления"),
             "icon": "check", **T, "command": lambda: self._mark_click(idx)},
        ]
        if self.marked:
            items.append({"label": f"Удалить отмеченные ({len(self.marked)})",
                          "icon": "delete", "danger": True,
                          "command": self.delete_marked})
        extra = [a for a in self.slot_actions
                 if has_photo or not a.get("needs_photo", True)]
        if extra:
            items.append("-")
            for act in extra:
                items.append({"label": act["label"],
                              "icon": self._tool_icon(act["label"]),
                              "command": lambda a=act: a["command"](idx)})
        popup.show(self.root, self.palette, items, event.x_root, event.y_root)

    def on_slot_clear(self, idx):
        if idx < len(self.photos) and self.photos[idx] is not None:
            self._push_undo("Очистка слота")
            self.photos[idx] = None
            if self.selected_slot == idx:
                self.selected_slot = None
            self.update_slot(idx)
            self.schedule_preview()
            self.update_status()
            self.toasts.show("Фото убрано", kind="info",
                             action=("Вернуть", self.undo), duration=3000)

    def on_slot_replace(self, idx):
        path = filedialog.askopenfilename(
            title=f"Заменить фото {idx + 1}",
            filetypes=[("Изображения", "*.jpg *.jpeg *.png *.bmp *.webp *.tif *.tiff *.gif"),
                       ("Все файлы", "*.*")]
        )
        if path:
            self._push_undo("Замена фото")
            self.photos[idx] = path
            if self.selected_slot == idx:
                self.selected_slot = None
            self.update_slot(idx, animate=True)
            self.schedule_preview()
            self.update_status()

    def _deselect(self):
        if self.selected_slot is not None:
            old = self.selected_slot
            self.selected_slot = None
            self.update_slot(old)

    # ==================================================================
    #  ПОВОРОТ / ОТРАЖЕНИЕ
    # ==================================================================
    def new_temp_path(self, prefix="pe", suffix=".png"):
        """Уникальный путь во временной папке приложения.

        Имена обязаны быть уникальными: раньше файл вида pe_rot_<слот>_90.png
        перезаписывался следующим поворотом, и в другом слоте/в undo
        внезапно оказывалась «чужая» картинка.
        """
        if self._tmp_dir is None or not os.path.isdir(self._tmp_dir):
            self._tmp_dir = tempfile.mkdtemp(
                prefix=f"{branding.APP_SLUG.lower()}_")
        return os.path.join(self._tmp_dir,
                            f"{prefix}_{uuid.uuid4().hex[:12]}{suffix}")

    def _transform_slot(self, idx, fn, undo_label, status_text, error_text):
        from .core import load_rgb
        path = self.photos[idx] if idx < len(self.photos) else None
        if path is None:
            return
        try:
            # load_rgb учитывает EXIF-ориентацию и прозрачность — результат
            # совпадает с тем, что видно в превью
            img = load_rgb(path, self.config["bg_color"])
            out = self.new_temp_path("pe_edit")
            fn(img).save(out, "PNG")
            self._push_undo(undo_label)
            self.photos[idx] = out
            self.update_slot(idx, animate=True)
            self.schedule_preview()
            self.set_status(status_text)
        except Exception as e:
            messagebox.showerror("Ошибка", f"{error_text}:\n{e}")

    def rotate_slot(self, idx, degrees):
        self._transform_slot(
            idx, lambda im: im.rotate(-degrees, expand=True),
            "Поворот фото", f"Фото {idx + 1} повёрнуто на {degrees}°",
            "Не удалось повернуть")

    def flip_slot(self, idx, direction="h"):
        method = (Image.FLIP_LEFT_RIGHT if direction == "h"
                  else Image.FLIP_TOP_BOTTOM)
        self._transform_slot(
            idx, lambda im: im.transpose(method),
            "Отражение фото", f"Фото {idx + 1} отражено",
            "Не удалось отразить")

    def reveal_in_explorer(self, idx):
        self.reveal_path(self.photos[idx])

    def reveal_path(self, path):
        if not path:
            return
        try:
            import subprocess
            folder = os.path.dirname(path)
            if sys.platform == "win32":
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", path])
            else:
                subprocess.Popen(["xdg-open", folder])
        except Exception as e:
            messagebox.showerror("Ошибка", f"Не удалось открыть:\n{e}")

    def copy_slot_path(self, idx):
        path = self.photos[idx]
        if not path:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(path)
            self.set_status(f"Путь скопирован: {path}")
        except Exception:
            pass

    # ==================================================================
    #  ОТМЕНА / ПОВТОР
    # ==================================================================
    def _push_undo(self, label=""):
        cfg_keys = ("layout", "mode", "cell_size", "border",
                    "border_color", "bg_color", "quality")
        state = {
            "photos": list(self.photos),
            "captions": list(self.captions),
            "config": {k: self.config.get(k) for k in cfg_keys},
            "label": label,
        }
        self._undo_stack.append(state)
        if len(self._undo_stack) > self._undo_limit:
            self._undo_stack.pop(0)
        self._redo_stack.clear()
        self.update_status()

    def undo(self):
        if not self._undo_stack:
            self.set_status("Отменять пока нечего")
            return
        cfg_keys = ("layout", "mode", "cell_size", "border",
                    "border_color", "bg_color", "quality")
        current = {
            "photos": list(self.photos),
            "captions": list(self.captions),
            "config": {k: self.config.get(k) for k in cfg_keys},
            "label": "",
        }
        state = self._undo_stack.pop()
        self._redo_stack.append(current)
        self._apply_state(state)
        self.set_status(f"Отменено: {state.get('label', '') or 'изменение'}")

    def redo(self):
        if not self._redo_stack:
            self.set_status("Повторять пока нечего")
            return
        cfg_keys = ("layout", "mode", "cell_size", "border",
                    "border_color", "bg_color", "quality")
        current = {
            "photos": list(self.photos),
            "captions": list(self.captions),
            "config": {k: self.config.get(k) for k in cfg_keys},
            "label": "",
        }
        state = self._redo_stack.pop()
        self._undo_stack.append(current)
        self._apply_state(state)
        self.set_status("Повторено")

    def _sync_vars_from_config(self):
        """Переносит значения из config в переменные/виджеты интерфейса.

        Переменные layout/mode/cell/border имеют trace, который пишет их
        значения обратно в config. Если выставлять их по одной, каждый trace
        затирал ещё не обновлённые значения старыми (так не применялись
        mode/размер/рамка из шаблона, сброс настроек и undo). Поэтому trace на
        время синхронизации выключен, а итоговое состояние применяется один раз.
        """
        self._syncing = True
        try:
            self.layout_var.set(self.config["layout"])
            self.mode_var.set(self.config["mode"])
            self.cell_var.set(self.config["cell_size"])
            self.border_var.set(self.config["border"])
            self.quality_var.set(self.config["quality"])
        finally:
            self._syncing = False

        if hasattr(self, "quality_label"):
            self.quality_label.config(
                text=f"JPEG {int(self.config['quality'])}%")
        if hasattr(self, "quality_slider"):
            self.quality_slider.set(self.config["quality"], notify=False)
        if hasattr(self, "border_color_btn"):
            self.border_color_btn.set_color(self.config["border_color"])
        if hasattr(self, "bg_color_btn"):
            self.bg_color_btn.set_color(self.config["bg_color"])

        new_layout = LAYOUTS.get(self.config["layout"], (2, 2))
        if self._last_layout_cols_rows != new_layout:
            self._last_layout_cols_rows = new_layout
            self._build_slots()

        self.config.save()
        self.schedule_preview()
        self.update_status()

    def _apply_state(self, state):
        self.marked.clear()
        self._mark_anchor = None
        self.photos = list(state["photos"])
        self.captions = list(state.get("captions", [""] * len(self.photos)))
        for k, v in state["config"].items():
            self.config[k] = v

        # слоты пересобираем всегда (фото/подписи заменены целиком)
        self._last_layout_cols_rows = LAYOUTS.get(self.config["layout"], (2, 2))
        self._sync_vars_from_config()
        self._build_slots()

    # ==================================================================
    #  ДЕЙСТВИЯ
    # ==================================================================
    def choose_photos_dialog(self):
        paths = filedialog.askopenfilenames(
            title=f"Выберите до {len(self.photos)} фотографий",
            filetypes=[("Изображения", "*.jpg *.jpeg *.png *.bmp *.webp *.tif *.tiff *.gif"),
                       ("Все файлы", "*.*")]
        )
        if not paths:
            return
        self._push_undo("Загрузка фото")
        paths = list(paths)[:len(self.photos)]
        for i in range(len(self.photos)):
            self.photos[i] = paths[i] if i < len(paths) else None
            self.update_slot(i, animate=True)
        self.selected_slot = None
        self.schedule_preview()
        self.update_status()

    def fill_slots(self, files, start=None, undo_label="Вставка фото"):
        """Раскладывает файлы по слотам начиная с start (по кругу).

        start=None — с выделенного слота, иначе с первого пустого.
        Число слотов берётся из текущей раскладки (а не «всегда 4»).
        Возвращает, сколько файлов размещено.
        """
        n = len(self.photos)
        files = list(files)[:n]
        if n == 0 or not files:
            return 0
        if start is None:
            start = self.selected_slot
        if start is None:
            start = next((i for i, p in enumerate(self.photos) if p is None), 0)
        start = start % n

        self._push_undo(undo_label)
        for k, path in enumerate(files):
            idx = (start + k) % n
            self.photos[idx] = path
            self.update_slot(idx, animate=True)
        self.selected_slot = None
        self.schedule_preview()
        self.update_status()
        return len(files)

    def load_from_folder(self):
        folder = filedialog.askdirectory(title="Выберите папку с фотографиями")
        if not folder:
            return
        try:
            files = sorted(
                f for f in os.listdir(folder)
                if os.path.splitext(f)[1].lower() in IMAGE_EXTS
            )
        except Exception as e:
            messagebox.showerror("Ошибка", f"Не удалось прочитать папку:\n{e}")
            return
        if not files:
            messagebox.showwarning("Внимание", "В папке не найдено изображений")
            return
        need = len(self.photos)
        if len(files) < need:
            messagebox.showinfo(
                "Информация",
                f"В папке найдено {len(files)} фото.\n"
                f"Будут заполнены только они."
            )
        self._push_undo("Загрузка папки")
        for i in range(need):
            self.photos[i] = os.path.join(folder, files[i]) if i < len(files) else None
            self.update_slot(i, animate=True)
        self.selected_slot = None
        self.schedule_preview()
        self.update_status()

    def clear_all(self):
        if not any(self.photos):
            return
        # подтверждение больше не нужно: действие отменяется (Ctrl+Z / «Вернуть»)
        self._push_undo("Очистка")
        self.photos = [None] * len(self.photos)
        self.captions = [""] * len(self.photos)
        self.marked.clear()
        self._mark_anchor = None
        self.selected_slot = None
        # слоты пересобираются (заодно очищаются поля подписей)
        self._build_slots()
        self.schedule_preview()
        self.update_status()
        self.toasts.show("Все фото убраны", kind="info",
                         action=("Вернуть", self.undo))

    def shuffle_photos(self):
        self._push_undo("Перемешивание")
        filled = [p for p in self.photos if p is not None]
        random.shuffle(filled)
        for i in range(len(self.photos)):
            self.photos[i] = filled[i] if i < len(filled) else None
            self.update_slot(i)
        self.selected_slot = None
        self.schedule_preview()

    def reset_settings(self, confirm=True):
        if confirm and not messagebox.askyesno(
                "Сброс", "Сбросить все настройки по умолчанию?"):
            return
        for k, v in DEFAULTS.items():
            if k != "theme":
                self.config[k] = v
        anim.set_level(self.config["anim_level"])
        self._sync_vars_from_config()

    def toggle_theme(self):
        self.config["theme"] = "light" if self.config["theme"] == "dark" else "dark"
        self.config.save()
        self.reload_ui()

    def reload_ui(self):
        saved_photos = list(self.photos)
        saved_captions = list(self.captions)
        saved_selected = self.selected_slot
        saved_last_save = self.last_save_path

        # старые виджеты исчезнут — их анимации и хуки больше не нужны
        anim.get(self.root).stop_all()
        self.slots_rebuilt_hooks.clear()
        self.slot_actions.clear()
        self._preview_seq += 1
        self._preview_pil = None
        self._export_reset()
        for name in ("_preview_resize_job", "_grid_resize_job"):
            job = getattr(self, name, None)
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
                setattr(self, name, None)

        try:
            if hasattr(self, "status_bar"):
                self.status_bar.stop()
        except Exception:
            pass

        for w in list(self.root.winfo_children()):
            if isinstance(w, tk.Toplevel):
                try:
                    w.grab_release()
                    w.destroy()
                except Exception:
                    pass

        for w in list(self.root.winfo_children()):
            try:
                w.destroy()
            except Exception:
                pass

        # Редактор фото всегда в тёмном HUD — тема хаба сюда не применяется.
        self.palette = HUD_PALETTE
        self.ttk = apply_theme(self.root, "dark")
        self.root.configure(bg=self.palette["bg"])
        self._apply_hud_ttk()
        # после смены темы обновляем и титул, и цвета для будущих диалогов
        apply_dark_titlebar(self.root, dark=True,
                            caption_color=self.palette["bg"],
                            text_color=self.palette["text"],
                            border_color=self.palette["border"])
        apply_dark_titlebar_to_toplevels(
            self.root, dark=True,
            caption_color=self.palette["bg"],
            text_color=self.palette["text"],
            border_color=self.palette["border"])
        self.toasts = ToastManager(self.root, self.palette)
        self.grid_thumb = self._clamp_zoom(
            self.config.get("grid_zoom", self.grid_thumb))

        self.rail_buttons = {}
        self.views = {}
        self.menu_buttons = []
        self.menus = {}
        self.thumb_refs = [None] * len(saved_photos)
        self.preview_ref = None
        self._preview_job = None
        self.active_section = "collage"

        self._build_layout()
        self._build_rail()
        self._build_body()
        self._build_statusbar()
        self._bind_shortcuts()

        self.photos = saved_photos
        self.captions = saved_captions
        self.selected_slot = saved_selected
        self.last_save_path = saved_last_save

        for i in range(len(self.photos)):
            self.update_slot(i)
        self.update_preview()
        self.update_status()

        try:
            from .plugins import loader
            self.plugin_flags.clear()
            self.plugin_actions.clear()
            # плагины регистрируются заново — без очистки хук водяного знака
            # накладывался бы повторно после каждой смены темы
            self.collage_hooks.clear()
            loader.load_all(self)
            self._install_slot_dnd_hook()
        except Exception as e:
            print(f"reload_ui: плагины не перезагружены: {e}")

        # Восстанавливаем значок обновления
        try:
            from . import updater
            pending = updater.get_pending()
            self.set_update_badge(pending)
        except Exception as e:
            print(f"reload_ui: не удалось восстановить значок обновления: {e}")

        self.set_status("Тема переключена")

    def _choose_border_color(self):
        color = colorchooser.askcolor(color=self.config["border_color"],
                                      title="Цвет рамки")[1]
        if color:
            self.config["border_color"] = color
            self.border_color_btn.set_color(color)
            self.config.save()
            self.schedule_preview()

    def _choose_bg_color(self):
        color = colorchooser.askcolor(color=self.config["bg_color"],
                                      title="Цвет фона ячейки")[1]
        if color:
            self.config["bg_color"] = color
            self.bg_color_btn.set_color(color)
            self.config.save()
            self.schedule_preview()

    def _on_quality_slider(self, value):
        q = int(round(value))
        self.quality_label.config(text=f"JPEG {q}%")
        self.config["quality"] = q
        self.config.save()

    def _on_settings_change(self):
        if self._syncing:
            return
        try:
            self.config["layout"] = self.layout_var.get()
            self.config["mode"] = self.mode_var.get()
            self.config["cell_size"] = int(self.cell_var.get())
            self.config["border"] = int(self.border_var.get())
        except (tk.TclError, ValueError):
            return
        if self.config["layout"] not in LAYOUTS:
            return

        cols, rows = LAYOUTS[self.config["layout"]]
        if self._last_layout_cols_rows != (cols, rows):
            self._last_layout_cols_rows = (cols, rows)
            self._build_slots()

        self.config.save()
        self.schedule_preview()
        self.update_status()

    # ==================================================================
    #  ПРЕДПРОСМОТР
    # ==================================================================
    def schedule_preview(self):
        if self._preview_job:
            self.root.after_cancel(self._preview_job)
        self._preview_job = self.root.after(250, self.update_preview)

    def _show_placeholder(self, text=None, error=False):
        p = self.palette
        self.preview_label.config(
            image="",
            text=text or "Здесь появится коллаж\n\nВыберите фото\n"
                         "или перетащите их в ячейки",
            bg=p["bg"])
        self.preview_ref = None
        self._preview_pil = None

    def _preview_max_size(self):
        """Предел превью по размеру сцены — картинка не обрезается панелью."""
        try:
            width = self.preview_stage.winfo_width()
            height = self.preview_stage.winfo_height()
        except (AttributeError, tk.TclError):
            width = height = 0
        limit_w = min(620, max(180, width - 12)) if width > 80 else 520
        limit_h = min(620, max(160, height - 12)) if height > 80 else 520
        return int(limit_w), int(limit_h)

    def _on_preview_stage_resize(self, _event=None):
        """Сцена изменилась — пересчитать превью (с задержкой, без спешки)."""
        if self._preview_resize_job is not None:
            try:
                self.root.after_cancel(self._preview_resize_job)
            except Exception:
                pass
        self._preview_resize_job = self.root.after(
            180, self._preview_after_resize)

    def _preview_after_resize(self):
        self._preview_resize_job = None
        if any(self.photos):
            self.schedule_preview()

    def _set_preview_image(self, img):
        self.preview_ref = ImageTk.PhotoImage(img)
        self.preview_label.config(image=self.preview_ref, text="",
                                  bg=self.palette["bg"])

    def _show_preview(self, img):
        """Показывает превью; новое изображение плавно проявляется поверх старого."""
        old = self._preview_pil
        self._preview_pil = img
        if not anim.is_enabled():
            self._set_preview_image(img)
            return

        bg = self.palette["bg"]
        w = max(img.width, old.width if old else 0)
        h = max(img.height, old.height if old else 0)

        def frame(im):
            c = Image.new("RGB", (w, h), bg)
            if im is not None:
                c.paste(im.convert("RGB"),
                        ((w - im.width) // 2, (h - im.height) // 2))
            return c

        a, b = frame(old), frame(img)

        def step(t):
            if self._preview_pil is not img:
                return
            self._set_preview_image(img if t >= 1.0 else Image.blend(a, b, t))

        anim.get(self.root).animate(240, step, key="preview-fade",
                                    easing=anim.ease_out_cubic)

    def update_preview(self, sync=False):
        """Пересобирает превью. Тяжёлая часть (загрузка и склейка фото) идёт
        в фоновом потоке, поэтому окно и анимации не замирают; устаревшие
        результаты отбрасываются по номеру запроса. sync=True — всё сразу."""
        self._preview_job = None
        self._preview_seq += 1
        seq = self._preview_seq

        if not any(self.photos):
            self._show_placeholder()
            if hasattr(self, "status_bar"):
                self.status_bar.set_progress(None)
            return

        photos = list(self.photos)
        captions = list(self.captions)
        cfg = dict(self.config.data)

        def work():
            return build_collage(photos, cfg, for_preview=True,
                                 captions=captions)

        def finish():
            if hasattr(self, "status_bar"):
                self.status_bar.set_progress(None)

        def done(img):
            if seq != self._preview_seq:
                return
            try:
                img = self.apply_collage_hooks(img, for_preview=True)
                img.thumbnail(self._preview_max_size(), Image.LANCZOS)
                self._show_preview(img)
            except Exception as e:
                self._show_placeholder(f"Ошибка:\n{e}")
            finish()

        def fail(e):
            if seq != self._preview_seq:
                return
            self._show_placeholder(f"Ошибка:\n{e}")
            finish()

        if hasattr(self, "status_bar"):
            self.status_bar.set_progress(0.5)

        if sync:
            try:
                done(work())
            except Exception as e:
                fail(e)
        else:
            self.run_task(work, done, fail)

    # ------------------------------------------------------------------
    #  ФОНОВЫЕ ЗАДАЧИ
    # ------------------------------------------------------------------
    def run_task(self, work, on_done=None, on_error=None):
        """Выполняет work() в потоке; on_done(результат) / on_error(исключение)
        вызываются в главном потоке (через очередь — вызывать Tk из чужого
        потока нельзя)."""
        self._tasks_running += 1

        def runner():
            try:
                res = work()
            except BaseException as e:      # noqa: BLE001 — пробрасываем в UI
                self._task_queue.put((on_error, e, True))
                return
            self._task_queue.put((on_done, res, False))

        threading.Thread(target=runner, daemon=True).start()
        self._ensure_task_poll()

    def _ensure_task_poll(self):
        if self._task_poll is None:
            try:
                self._task_poll = self.root.after(20, self._poll_tasks)
            except Exception:
                self._task_poll = None

    def _poll_tasks(self):
        self._task_poll = None
        while True:
            try:
                cb, val, is_err = self._task_queue.get_nowait()
            except queue.Empty:
                break
            self._tasks_running = max(0, self._tasks_running - 1)
            if cb is None:
                if is_err:
                    print(f"[task] ошибка: {val!r}")
                continue
            try:
                cb(val)
            except Exception as e:
                print(f"[task] ошибка обработчика: {e!r}")
        if self._tasks_running > 0:
            self._ensure_task_poll()

    # ==================================================================
    #  КОПИРОВАНИЕ В БУФЕР
    # ==================================================================
    def copy_collage_to_clipboard_with_ui(self):
        result = self.copy_collage_to_clipboard()
        if result is True:
            messagebox.showinfo("Готово",
                                "Коллаж скопирован в буфер обмена.\n"
                                "Вставьте его в любую программу (Ctrl+V).")
        elif isinstance(result, str):
            messagebox.showerror("Ошибка", result)

    def copy_collage_to_clipboard(self):
        if any(p is None for p in self.photos):
            return "Сначала выберите все фотографии!"

        try:
            img = build_collage(self.photos, self.config, for_preview=False,
                                captions=self.captions)
            img = self.apply_collage_hooks(img, for_preview=False)
        except Exception as e:
            return f"Не удалось собрать коллаж:\n{e}"

        if sys.platform == "win32":
            try:
                import win32clipboard
            except ImportError:
                return ("Не установлен модуль pywin32.\n\n"
                        "Установите: pip install pywin32")
            try:
                from io import BytesIO
                output = BytesIO()
                img.convert("RGB").save(output, "BMP")
                data = output.getvalue()[14:]
                output.close()

                win32clipboard.OpenClipboard()
                try:
                    win32clipboard.EmptyClipboard()
                    win32clipboard.SetClipboardData(win32clipboard.CF_DIB, data)
                finally:
                    win32clipboard.CloseClipboard()

                self.set_status("Коллаж скопирован в буфер обмена")
                self.track("export_copy", w=img.width, h=img.height)
                return True
            except Exception as e:
                return f"Ошибка копирования:\n{e}"

        try:
            import tempfile
            from pathlib import Path
            tmp = Path(tempfile.gettempdir()) / "collage_clipboard.png"
            img.save(tmp, "PNG")
            return (f"На вашей системе прямое копирование недоступно.\n"
                    f"Коллаж сохранён в файл:\n{tmp}")
        except Exception as e:
            return f"Ошибка: {e}"

    def _copy_collage_shortcut(self):
        result = self.copy_collage_to_clipboard()
        if result is True:
            self.set_status("Коллаж скопирован в буфер обмена")
        elif isinstance(result, str):
            messagebox.showerror("Ошибка", result)

    # ==================================================================
    #  ПРОГРЕСС ЭКСПОРТА (проценты + время + «Открыть папку»)
    # ==================================================================
    def _export_start(self, note="Сборка коллажа…"):
        """Начать показ прогресса долгого экспорта."""
        self._export_active = True
        self._export_t0 = time.monotonic()
        self._export_path = None
        if getattr(self, "open_folder_btn", None) is not None:
            self.open_folder_btn.set_enabled(False)
        self._export_set(0, note)
        self._export_tick()

    def _export_set(self, percent, note=None):
        if not hasattr(self, "export_bar"):
            return
        percent = int(max(0, min(100, round(float(percent)))))
        try:
            self.export_bar.set(percent / 100.0)
            self.export_percent.config(text=f"{percent}%")
            if note:
                # одна строка: длинное имя файла не наезжает на «Открыть папку»
                self.export_note.config(text=hud.short(note, 26),
                                        fg=self.palette["text_dim"])
            self._update_export_time()
        except tk.TclError:
            pass

    def _update_export_time(self):
        if self._export_t0 is None or not hasattr(self, "export_time"):
            return
        elapsed = int(max(0, time.monotonic() - self._export_t0))
        try:
            self.export_time.config(
                text=f"{elapsed // 60}:{elapsed % 60:02d}")
        except tk.TclError:
            pass

    def _export_tick(self):
        self._export_job = None
        if not self._export_active:
            return
        self._update_export_time()
        try:
            self._export_job = self.root.after(200, self._export_tick)
        except Exception:
            self._export_job = None

    def _export_stop_timer(self):
        self._export_active = False
        if self._export_job is not None:
            try:
                self.root.after_cancel(self._export_job)
            except Exception:
                pass
            self._export_job = None

    def _export_finish(self, path, note):
        """Экспорт завершён: 100 %, время остановлено, папка открываема."""
        self._export_stop_timer()
        self._export_path = path
        self._export_set(100, note)
        try:
            self.export_note.config(fg=self.palette["lime"])
            self.open_folder_btn.set_enabled(bool(path))
        except (AttributeError, tk.TclError):
            pass

    def _export_fail(self, note):
        self._export_stop_timer()
        self._export_set(0, note)
        try:
            self.export_note.config(fg=self.palette["danger"])
            self.open_folder_btn.set_enabled(False)
        except (AttributeError, tk.TclError):
            pass

    def _export_reset(self):
        """Сброс индикатора (смена темы/пересборка интерфейса)."""
        self._export_stop_timer()
        self._export_t0 = None
        self._export_path = None
        if getattr(self, "open_folder_btn", None) is not None:
            try:
                self.open_folder_btn.set_enabled(False)
            except tk.TclError:
                pass

    def open_export_folder(self):
        """Открыть папку последнего сохранения (кнопка после экспорта)."""
        path = self._export_path or self.last_save_path
        if not path:
            self.set_status("Папка появится после первого сохранения")
            return
        folder = os.path.dirname(os.path.abspath(path))
        try:
            import subprocess
            if sys.platform == "win32":
                os.startfile(folder)          # noqa: S606 — папка, не файл
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
            self.set_status(f"Открыта папка: {folder}")
        except Exception as e:
            self.set_status(f"Не удалось открыть папку: {e}")

    # ==================================================================
    #  СОХРАНЕНИЕ
    # ==================================================================
    def combine_and_save(self, force_dialog=True):
        if any(p is None for p in self.photos):
            messagebox.showwarning("Внимание", "Сначала выберите все фотографии!")
            return
        if not force_dialog and self.last_save_path:
            save_path = self.last_save_path
        else:
            save_path = filedialog.asksaveasfilename(
                title="Сохранить результат",
                defaultextension=".jpg",
                filetypes=[
                    ("JPEG",   "*.jpg *.jpeg"),
                    ("PNG",    "*.png"),
                    ("WebP",   "*.webp"),
                    ("TIFF",   "*.tif *.tiff"),
                    ("BMP",    "*.bmp"),
                    ("PDF",    "*.pdf"),
                    ("Все файлы", "*.*"),
                ],
                initialfile="collage.jpg",
            )
            if not save_path:
                return
            self.last_save_path = save_path

        if self._saving:
            self.set_status("Подождите — сохранение ещё идёт…")
            return
        self._saving = True
        self.set_status("Сохранение…")
        self._export_start("Сборка коллажа…")
        if hasattr(self, "status_bar"):
            self.status_bar.set_progress(0.15)

        photos = list(self.photos)
        captions = list(self.captions)
        cfg = dict(self.config.data)
        quality = int(self.config["quality"])

        def fail(e):
            self._saving = False
            self.set_status("Ошибка сохранения")
            self._export_fail("Не удалось сохранить")
            if hasattr(self, "status_bar"):
                self.status_bar.set_progress(None)
            messagebox.showerror("Ошибка", f"Не удалось сохранить:\n{e}")

        def built(img):
            # хуки плагинов (водяной знак и т.п.) работают с Tk-данными,
            # поэтому выполняются в главном потоке
            try:
                img = self.apply_collage_hooks(img, for_preview=False)
            except Exception as e:
                fail(e)
                return
            self._export_set(60, "Запись файла…")
            if hasattr(self, "status_bar"):
                self.status_bar.set_progress(0.6)
            self.run_task(lambda: (img, self._write_image(img, save_path, quality)),
                          saved, fail)

        def saved(res):
            img, size_mb = res
            self._saving = False
            if hasattr(self, "status_bar"):
                self.status_bar.set_progress(1.0)
                self.root.after(500, lambda: self.status_bar.set_progress(None))
            name = os.path.basename(save_path)
            self._export_finish(
                save_path, f"Сохранено · {size_mb:.2f} МБ")
            try:
                self.save_btn.burst()            # искры успеха
                self.track("export_save", w=img.width, h=img.height,
                           photos=sum(1 for x in self.photos if x))
            except Exception:
                pass
            self.set_status(
                f"Сохранено: {name}  ({img.width}×{img.height}, {size_mb:.2f} МБ)")
            self.toasts.show(
                f"Сохранено: {name}\n{img.width}×{img.height} · {size_mb:.2f} МБ",
                kind="success", action=("Показать",
                                        lambda: self.reveal_path(save_path)),
                duration=6000)

        self.run_task(
            lambda: build_collage(photos, cfg, for_preview=False,
                                  captions=captions),
            built, fail)

    @staticmethod
    def _write_image(img, save_path, quality):
        """Сохраняет картинку по расширению файла; возвращает размер в МБ."""
        ext = os.path.splitext(save_path)[1].lower()
        if ext in (".jpg", ".jpeg"):
            img.convert("RGB").save(save_path, "JPEG", quality=quality,
                                    optimize=True)
        elif ext == ".png":
            img.save(save_path, "PNG", optimize=True)
        elif ext == ".webp":
            img.save(save_path, "WEBP", quality=quality, method=6)
        elif ext in (".tif", ".tiff"):
            img.save(save_path, "TIFF", compression="tiff_lzw")
        elif ext == ".bmp":
            img.save(save_path, "BMP")
        elif ext == ".pdf":
            img.convert("RGB").save(save_path, "PDF", resolution=150,
                                    title="Collage")
        else:
            img.save(save_path)
        return os.path.getsize(save_path) / (1024 * 1024)

    # ==================================================================
    #  СТАТУС / СПРАВКА
    # ==================================================================
    def set_status(self, text):
        state = self._infer_status_state(text)

        if hasattr(self, "status_bar"):
            self.status_bar.set_status(text, state)

        if state in ("success", "error"):
            if self._status_reset_job:
                try:
                    self.root.after_cancel(self._status_reset_job)
                except Exception:
                    pass
            self._status_reset_job = self.root.after(2500, self._reset_status)

    def _infer_status_state(self, text):
        low = text.lower()
        if any(k in low for k in ("ошибка", "не удалось", "не найден", "не установлен")):
            return "error"
        # Раньше «busy» проверялся по подстроке «сохран», из-за чего «Сохранено…»
        # и «Шаблон сохранён» навсегда оставляли индикатор в режиме «занято».
        if text.rstrip().endswith(("…", "...")):
            return "busy"
        if any(k in low for k in ("готово", "сохранён", "сохранен", "скопирован",
                                  "применён", "применен", "загружен")):
            return "success"
        return "ready"

    def _reset_status(self):
        self._status_reset_job = None
        self.update_status()

    def _set_hud_action(self, button, text, enabled):
        """Обновить HUD-кнопку с учётом disabled-состояния."""
        if button is None:
            return
        try:
            if hasattr(button, "set_text") and hasattr(button, "set_enabled"):
                button.set_text(text)
                button.set_enabled(bool(enabled))
            else:
                button.config(text=text,
                              state="normal" if enabled else "disabled")
        except tk.TclError:
            pass

    def update_status(self):
        if not hasattr(self, "status_bar"):
            return

        n = sum(1 for p in self.photos if p)
        total = len(self.photos)
        cols, rows = LAYOUTS.get(self.config["layout"], (2, 2))
        cell = int(self.config.get("cell_size", 0))
        b = int(self.config.get("border", 0))
        w = cols * cell + (cols + 1) * b
        h = rows * cell + (rows + 1) * b
        ready = int(round(n * 100.0 / total)) if total else 0

        # Нижняя строка: сколько фото, размер выхода и готовность.
        base = (
            f"{n}/{total} фото   ·   {w}×{h} px   ·   "
            f"{self.config['layout']}"
        )
        self.status_bar.set_status(base, "ready")
        # Размер выхода уже есть в тексте слева — справа не дублируем.
        metrics = [("готовность", f"{ready}%")]
        if self.marked:
            metrics.insert(0, ("выделено", f"{len(self.marked)} / {total}"))
        self.status_bar.set_metrics(metrics)

        # Чипы над сеткой и в правой панели.
        self._update_grid_summary()
        p = self.palette
        if getattr(self, "preview_size_chip", None) is not None:
            self.preview_size_chip.set_text(f"{w}×{h}", p["cyan"])
        if getattr(self, "output_size_label", None) is not None:
            try:
                self.output_size_label.config(text=f"{w}×{h} px")
            except tk.TclError:
                pass

        # кнопки массовых действий
        n_marked = len(self.marked)
        filled = set(self._filled_indices())
        all_marked = bool(filled) and self.marked >= filled
        self._set_hud_action(self.bulk_delete_btn,
                             f"УДАЛИТЬ ({n_marked})", bool(n_marked))
        self._set_hud_action(self.mark_all_btn,
                             "СНЯТЬ ВСЕ" if all_marked else "ВЫБРАТЬ ВСЕ",
                             bool(filled))
        self._set_hud_action(self.clear_all_btn, "ОЧИСТИТЬ ВСЁ",
                             bool(filled))

    def show_hotkeys(self):
        from .screens import about
        about.show_hotkeys(self)

    def show_about(self):
        from .screens import about
        about.show_about(self)

    # ==================================================================
    #  API ДЛЯ ПЛАГИНОВ
    # ==================================================================
    def add_menu_item(self, menu_name, label, command, accelerator=None):
        items = self.plugin_actions.setdefault(menu_name, [])
        for item in items:
            if (item.get("label") == label
                    and item.get("accelerator") == accelerator):
                return True
        items.append({
            "label": label,
            "command": command,
            "accelerator": accelerator,
        })
        return True

    def add_menu(self, name):
        self.plugin_actions.setdefault(name, [])
        return None

    def add_slot_action(self, label, command, needs_photo=True):
        """Пункт контекстного меню слота. command(idx) вызывается с номером слота."""
        for act in self.slot_actions:
            if act["label"] == label:
                act["command"] = command
                return
        self.slot_actions.append({"label": label, "command": command,
                                  "needs_photo": needs_photo})

    def add_slots_rebuilt_hook(self, fn, call_now=True):
        """fn() вызывается после каждой пересборки слотов (смена шаблона,
        undo, очистка…) и один раз сразу, если call_now."""
        if fn not in self.slots_rebuilt_hooks:
            self.slots_rebuilt_hooks.append(fn)
        if call_now:
            fn()

    def register_collage_hook(self, fn):
        self.collage_hooks.append(fn)

    def apply_collage_hooks(self, img, for_preview=False):
        for fn in list(self.collage_hooks):
            try:
                res = fn(img, self, for_preview)
                if res is not None:
                    img = res
            except Exception as e:
                print(f"collage hook error: {e}")
        return img

    # ==================================================================
    #  ПРОЧЕЕ
    # ==================================================================
    def _bind_shortcuts(self):
        hotkeys.install(self.root)      # Ctrl+… работает на любой раскладке
        self.root.bind("<Control-o>", lambda e: self.choose_photos_dialog())
        self.root.bind("<Control-s>", lambda e: self.combine_and_save(force_dialog=False))
        self.root.bind("<Control-S>", lambda e: self.combine_and_save(force_dialog=True))
        self.root.bind("<F5>", lambda e: self.update_preview())
        self.root.bind("<Escape>", lambda e: self._on_escape())
        self.root.bind("<Delete>", lambda e: self._on_delete_key())
        self.root.bind("<Control-a>", lambda e: self._on_select_all_key())
        self.root.bind("<Control-A>", lambda e: self._on_select_all_key())
        self.root.bind("<Control-Shift-C>", lambda e: self._copy_collage_shortcut())
        self.root.bind("<Control-comma>", lambda e: self.show_settings())
        self.root.bind("<Control-z>", lambda e: self.undo())
        self.root.bind("<Control-Z>", lambda e: self.redo())
        self.root.bind("<Control-y>", lambda e: self.redo())
        # основное действие по плану 12.1 — Ctrl+Enter
        self.root.bind("<Control-Return>",
                       lambda e: self.combine_and_save(force_dialog=False))

    def _on_tk_error(self, exc, val, tb):
        import traceback
        traceback.print_exception(exc, val, tb)
        # только тип и короткое сообщение — без путей к файлам пользователя
        self.track("error", kind=exc.__name__, msg=str(val).split("\n")[0][:60])

    # ------------------------------------------------------------ аккаунт
    def track(self, event, **data):
        """Событие использования (если вход включён; иначе — ничего не делает)."""
        if self.session is not None:
            try:
                self.session.track(event, **data)
            except Exception:
                pass

    def _session_watch(self):
        """Раз в полчаса сверяемся с сервером: блокировка/отзыв лицензии
        вступают в силу без перезапуска программы."""
        if self.session is None or self.session.offline:
            return

        def work():
            return self.session.api.refresh()

        def done(resp):
            self.session.apply(resp)
            self.root.after(30 * 60 * 1000, self._session_watch)

        def fail(e):
            from .account.api import ApiError
            if isinstance(e, ApiError) and e.code in (
                    "banned", "device_removed", "token_invalid", "license_expired",
                    "license_revoked", "license_none"):
                messagebox.showwarning("Доступ закрыт", e.message + "\n\nПрограмма будет закрыта.")
                self.on_close()
            else:                                    # нет сети — попробуем позже
                self.root.after(10 * 60 * 1000, self._session_watch)

        self.run_task(work, done, fail)

    def _teardown_editor(self):
        """Убирает интерфейс редактора, не трогая корневое окно и сессию.

        Нужно для возврата в меню: Tk-корень и окно хаба живут дальше, поэтому
        разрушаем только виджеты редактора и снимаем его привязки с корня.
        """
        if self._torn_down:
            return
        self._torn_down = True
        # отложенные задачи редактора больше не должны срабатывать
        self._export_stop_timer()
        for name in ("_preview_job", "_status_reset_job", "_task_poll",
                     "_export_job", "_grid_resize_job", "_preview_resize_job"):
            job = getattr(self, name, None)
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
                setattr(self, name, None)
        try:
            self.status_bar.stop()
        except Exception:
            pass
        try:
            self.toasts.clear()
        except Exception:
            pass
        # привязки редактора к корню: иначе они сработают на экране меню
        for seq in ("<Control-o>", "<Control-s>", "<Control-S>", "<F5>",
                    "<Escape>", "<Delete>", "<Control-a>", "<Control-A>",
                    "<Control-Shift-C>", "<Control-comma>", "<Control-z>",
                    "<Control-Z>", "<Control-y>", "<Control-Return>"):
            try:
                self.root.unbind(seq)
            except tk.TclError:
                pass
        try:
            self.root.protocol("WM_DELETE_WINDOW", lambda: None)
        except tk.TclError:
            pass
        for widget in (getattr(self, "main_frame", None),
                       getattr(self, "status_bar", None),
                       getattr(self, "_status_border", None)):
            if widget is not None:
                try:
                    widget.destroy()
                except tk.TclError:
                    pass
        # настройки (раскладка, качество, папки) сохраняем — они общие с меню
        try:
            self.config.save()
        except Exception:
            pass
        if self._tmp_dir:
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
            self._tmp_dir = None

    def back_to_hub(self):
        """«Назад» из редактора: вернуться в меню без перезапуска и выхода.

        Сессия и лицензия остаются прежними, окно Tk не пересоздаётся:
        app.run() просто снова показывает то же окно меню (hub.resume()).
        """
        if self._torn_down:
            return
        self.returned_to_hub = True
        try:
            self.track("back_to_hub")
        except Exception:
            pass
        self._teardown_editor()
        callback = self._on_back_to_hub
        if callback is None:
            # автономный запуск (ярлык «Фото», --photo, тесты без меню)
            self.on_close()
            return
        try:
            callback()
        except Exception as exc:
            print(f"[hub] не удалось вернуться в меню: {exc!r}")

    def open_account(self):
        self._set_section("account")

    def on_close(self):
        if self.session is not None:
            try:
                self.track("app_exit")
                from .account import store as _store
                import time as _time
                _store.touch_last_seen(int(_time.time()))
                self.session.close()
            except Exception:
                pass
        try:
            if hasattr(self, "status_bar"):
                self.status_bar.stop()
        except Exception:
            pass
        self.config.save()
        if self._tmp_dir:
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
        self.root.destroy()

    def request_exit_for_update(self, delay_ms: int = 0):
        """Корректно закрыть редактор после запуска установщика обновления.

        Вызывать только из главного потока Tk (диалог обновления присылает
        событие через свою очередь). Снимает модальный grab, останавливает
        mainloop (quit + destroy) и сохраняет состояние — без вопроса
        «действительно выйти?» и без перезапуска процесса. Повторный вызов
        ничего не делает, поэтому Inno может закрыть нас в любой момент.
        """
        if self._torn_down or self._exit_for_update:
            return
        self._exit_for_update = True

        def _finish():
            try:
                if not self.root.winfo_exists():
                    return
            except tk.TclError:
                return
            _release_grabs(self.root)
            try:
                self.root.quit()
            except tk.TclError:
                pass
            try:
                self.on_close()
            except Exception as exc:       # noqa: BLE001 — выход важнее уборки
                print(f"[update] сбой при закрытии редактора: {exc!r}")
                try:
                    self.root.destroy()
                except tk.TclError:
                    pass

        try:
            self.root.after(max(0, int(delay_ms)), _finish)
        except (tk.TclError, RuntimeError):
            # сюда можно попасть только из чужого потока — тихо не глотаем
            self._exit_for_update = False
            raise


def _skip_hub():
    """Меню пропускается для ярлыка «Проверить обновления», флага --photo и в тестах."""
    return bool(os.environ.get("PE_NO_HUB")) or any(
        a in sys.argv for a in ("--photo", "--check-updates"))


class _HubServiceHost:
    """Мини-хост для служебных окон из меню приложений.

    Поднимать полноценный App ради «Настроек» слишком дорого: он собирает
    редактор и загружает плагины. Здесь есть только то, что нужно существующим
    окнам screens/settings.py, screens/about.py, screens/admin.py и
    plugins/updater_ui.py: конфиг, палитра, тосты и фоновые задачи. Сами окна
    не переписываются — app.py вызывает те же функции, что и редактор.
    """

    def __init__(self, root, session, on_exit=None):
        self.root = root
        self.session = session
        # как закрыть приложение после установки обновления (мост к HubScreen):
        # у меню нет App.on_close, а destroy() внутри wait_variable вешает
        # главный поток — поэтому выход делает владелец окна
        self._on_exit = on_exit
        self.config = Config()
        self.palette = DARK if self.config["theme"] == "dark" else LIGHT
        self.plugin_flags = {}
        self.toasts = ToastManager(root, self.palette)
        # фоновые задачи админки: очередь + опрос в главном потоке (как App)
        self._task_queue = queue.Queue()
        self._tasks_running = 0
        self._task_poll = None
        self._closed = False            # конфиг уже сохранён штатным close()
        self._exit_for_update = False   # выход запрошен установщиком обновления
        apply_theme(root, self.config["theme"])
        root.configure(bg=self.palette["bg"])
        # диалоги, созданные из меню, тоже получают тёмный титул
        apply_dark_titlebar_to_toplevels(
            root, dark=self.palette is DARK,
            caption_color=self.palette["bg"],
            text_color=self.palette["text"],
            border_color=self.palette["border"])

    # ---- сервисный интерфейс, который ожидают окна редактора
    def set_status(self, text):
        """В меню нет статус-бара — показываем короткий тост."""
        try:
            self.toasts.show(str(text), kind="info")
        except Exception:
            pass

    def run_task(self, work, on_done=None, on_error=None):
        """Фоновая задача с возвратом результата в главный поток (как App)."""
        self._tasks_running += 1

        def runner():
            try:
                result = work()
            except BaseException as exc:            # noqa: BLE001 — в UI
                self._task_queue.put((on_error, exc, True))
                return
            self._task_queue.put((on_done, result, False))

        threading.Thread(target=runner, daemon=True).start()
        self._ensure_task_poll()

    def _ensure_task_poll(self):
        if self._task_poll is None:
            try:
                self._task_poll = self.root.after(20, self._poll_tasks)
            except Exception:
                self._task_poll = None

    def _poll_tasks(self):
        self._task_poll = None
        while True:
            try:
                callback, value, is_error = self._task_queue.get_nowait()
            except queue.Empty:
                break
            self._tasks_running = max(0, self._tasks_running - 1)
            if callback is None:
                continue
            try:
                callback(value)
            except Exception as exc:
                print(f"[hub-task] ошибка обработчика: {exc!r}")
        if self._tasks_running > 0:
            self._ensure_task_poll()

    def reload_ui(self):
        """Смена темы в настройках: применяем палитру к меню и будущим окнам."""
        self.palette = DARK if self.config["theme"] == "dark" else LIGHT
        apply_theme(self.root, self.config["theme"])
        self.toasts.palette = self.palette
        apply_dark_titlebar_to_toplevels(
            self.root, dark=self.palette is DARK,
            caption_color=self.palette["bg"],
            text_color=self.palette["text"],
            border_color=self.palette["border"])

    def reset_settings(self, confirm=True):
        """Сброс настроек так же, как в редакторе (тема не сбрасывается)."""
        if confirm:
            from tkinter import messagebox
            if not messagebox.askyesno("Сброс", "Сбросить все настройки по умолчанию?"):
                return
        for key, value in DEFAULTS.items():
            if key != "theme":
                self.config[key] = value
        anim.set_level(self.config["anim_level"])
        self.config.save()

    def copy_collage_to_clipboard(self):
        """В меню нет коллажа — подсказываем, где это сделать."""
        return "Коллаж собирается в редакторе: откройте «Фото» и скопируйте его там."

    def close(self):
        """Сохраняет настройки; повторный вызов безопасен."""
        if self._closed:
            return
        self._closed = True
        try:
            self.config.save()
        except Exception:
            pass

    def request_exit_for_update(self, delay_ms: int = 0):
        """Закрыть приложение из установщика обновления (главный поток Tk).

        У меню нет полноценного App.on_close: раньше updater звал
        ``app.root.after(delay_ms, app.on_close)`` из фонового потока, получал
        RuntimeError и ничего не закрывал — установщик ждал, окно «висело».

        Здесь снимается grab и закрывается диалог, а дальнейший выход делает
        владелец окна (``on_exit`` → HubScreen.request_exit_for_update):
        app.py уничтожит корень уже после возврата из hub.run(). Destroy
        прямо внутри wait_variable блокирует главный поток навсегда.
        """
        if self._exit_for_update:
            return
        self._exit_for_update = True

        def _finish():
            _release_grabs(self.root)
            if callable(self._on_exit):
                try:
                    self._on_exit()
                    return
                except Exception as exc:   # noqa: BLE001 — закрыться надо в любом случае
                    print(f"[update] меню не удалось закрыть штатно: {exc!r}")
            # хост без владельца (тесты/скрипты) или сбой владельца: закрываем
            # корень сами (это безопасно вне wait_variable)
            self.close()
            try:
                self.root.quit()
            except tk.TclError:
                pass
            try:
                self.root.destroy()
            except tk.TclError:
                pass

        try:
            self.root.after(max(0, int(delay_ms)), _finish)
        except (tk.TclError, RuntimeError):
            # сюда можно попасть только из чужого потока — тихо не глотаем
            self._exit_for_update = False
            raise

    def on_close(self):
        """Совместимость со старым updater: он звал именно on_close."""
        self.request_exit_for_update()

    # ---- окна, которые раньше открывались из рельса редактора
    def show_settings(self):
        from .screens.settings import open_settings_dialog
        open_settings_dialog(self)

    def show_about(self):
        from .screens.about import show_about
        return show_about(self)

    def _on_update_click(self):
        from .plugins import updater_ui
        updater_ui.open_update_dialog(self)

    def check_updates(self):
        self._on_update_click()

    def show_admin(self):
        """Админка отдельным окном: внутри меню для неё нет места."""
        from .screens.admin import build_admin_view
        p = self.palette
        top = fx.toplevel(self.root)
        top.title(f"Админка — {branding.APP_NAME}")
        top.configure(bg=p["bg"])
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w = min(1240, max(900, int(sw * 0.86)))
        h = min(880, max(640, int(sh * 0.86)))
        try:
            self.root.update_idletasks()
            x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - w) // 2)
            y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - h) // 3)
            top.geometry(f"{w}x{h}+{x}+{y}")
        except tk.TclError:
            top.geometry(f"{w}x{h}")
        top.minsize(820, 560)
        top.transient(self.root)

        holder = tk.Frame(top, bg=p["bg"])
        holder.pack(fill=tk.BOTH, expand=True)
        view = build_admin_view(holder, self)
        view.pack(fill=tk.BOTH, expand=True)

        bar = tk.Frame(top, bg=p["bg"])
        bar.pack(fill=tk.X, padx=12, pady=(0, 10))
        GradientButton(bar, p, text="Назад в меню", height=36,
                       command=top.destroy).pack(side=tk.RIGHT)

        top.bind("<Escape>", lambda e: top.destroy())
        top.protocol("WM_DELETE_WINDOW", top.destroy)
        return top

    def show_account(self):
        """Личный кабинет отдельным окном — как раньше из рельса редактора."""
        from .screens.account import build_account_view
        if self.session is None:
            return None
        p = self.palette
        top = fx.toplevel(self.root)
        top.title(f"Личный кабинет — {branding.APP_NAME}")
        top.configure(bg=p["bg"])
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w = min(1060, max(880, int(sw * 0.74)))
        h = min(840, max(620, int(sh * 0.82)))
        try:
            self.root.update_idletasks()
            x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - w) // 2)
            y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - h) // 3)
            top.geometry(f"{w}x{h}+{x}+{y}")
        except tk.TclError:
            top.geometry(f"{w}x{h}")
        top.minsize(760, 560)
        top.transient(self.root)

        holder = tk.Frame(top, bg=p["bg"])
        holder.pack(fill=tk.BOTH, expand=True)
        view = build_account_view(holder, self)
        view.pack(fill=tk.BOTH, expand=True, padx=12, pady=(10, 0))

        bar = tk.Frame(top, bg=p["bg"])
        bar.pack(fill=tk.X, padx=12, pady=(0, 10))
        GradientButton(bar, p, text="Назад в меню", height=36,
                       command=top.destroy).pack(side=tk.RIGHT)

        top.bind("<Escape>", lambda e: top.destroy())
        top.protocol("WM_DELETE_WINDOW", top.destroy)
        return top


def _wait_for_window(root, top):
    """Ждёт закрытия окна; ошибки разрушенного Tk не считаются сбоем."""
    if top is None:
        # settings.py создаёт окно внутри функции и не возвращает его
        for child in root.winfo_children():
            if isinstance(child, tk.Toplevel):
                try:
                    if child.wm_overrideredirect():
                        continue
                except tk.TclError:
                    continue
                _wait_for_window(root, child)
                return
        return
    try:
        if top.winfo_exists():
            root.wait_window(top)
    except tk.TclError:
        pass


def _run_hub_action(name, root, session, hub=None):
    """Выполняет служебное действие из HubScreen и ждёт закрытия его окна.

    «Обновление» не ждём: проверка идёт в фоне, а диалог/сообщение сами
    модальны — меню спокойно возвращается на экран.

    ``hub`` нужен, чтобы установщик обновления мог корректно завершить меню:
    корень уничтожает app.py после возврата из hub.run(), а не диалог —
    destroy() прямо внутри wait_variable блокирует главный поток навсегда.
    """
    on_exit = getattr(hub, "request_exit_for_update", None) if hub else None
    host = _HubServiceHost(root, session, on_exit=on_exit)
    try:
        if name == "settings":
            host.show_settings()
            _wait_for_window(root, None)
        elif name == "about":
            _wait_for_window(root, host.show_about())
        elif name == "admin":
            _wait_for_window(root, host.show_admin())
        elif name == "account":
            _wait_for_window(root, host.show_account())
        elif name == "update":
            host.check_updates()
        else:
            print(f"[hub] неизвестное действие: {name!r}")
    finally:
        host.close()


def _relaunch_process():
    """Запускает новый экземпляр программы (сам процесс завершается снаружи)."""
    import subprocess
    args = [sys.executable] + (sys.argv[1:] if getattr(sys, "frozen", False) else sys.argv)
    try:
        subprocess.Popen(args)
    except Exception as e:
        print(f"[launcher] не удалось перезапустить: {e}")


def _agent_selftest() -> bool:
    """Диагностика агентского рантайма без запуска интерфейса.

    Вызывается флагом ``--agent-selftest``: поднимает ``AgentEngine`` с
    фиктивным адресом модели (сеть не нужна) и пишет отчёт в
    ``%TEMP%\\ecoburo_agent_selftest.log``. Нужен, чтобы на установленной
    копии понимать, что именно не загрузилось.
    """
    import tempfile
    import traceback
    from pathlib import Path

    log = Path(tempfile.gettempdir()) / "ecoburo_agent_selftest.log"
    lines = []
    try:
        from . import ai_engine
        lines.append(f"dsh_dir: {ai_engine._dsh_dir()}")
        lines.append(f"dsh_bin: {ai_engine._find_dsh_bin(ai_engine._dsh_dir())}")
        lines.append(f"frozen: {getattr(sys, 'frozen', False)}")
        lines.append(f"sys.path[0:3]: {sys.path[:3]}")
        lines.append(f"load_sdk: {ai_engine._load_sdk()}")
        lines.append(f"sdk_error: {ai_engine._sdk_error!r}")
        events = []
        engine = ai_engine.AgentEngine(
            None,
            workspace=Path(tempfile.gettempdir()) / "ecoburo-selftest-ws",
            home=Path(tempfile.gettempdir()) / "ecoburo-selftest-home",
            base_url="http://127.0.0.1:9/v1",
            api_key="selftest",
            on_event=lambda e: events.append(e),
            on_approval=lambda req: "reject",
            on_done=lambda r: None,
            on_error=lambda err: events.append({"error": err}),
        )
        started = engine.start()
        lines.append(f"start: {started}")
        lines.append(f"events: {events[:5]}")
        try:
            engine.close()
        except Exception:
            lines.append("close: " + traceback.format_exc())
    except Exception:
        lines.append(traceback.format_exc())
    log.write_text("\n".join(lines), encoding="utf-8")
    try:
        print("\n".join(lines))
    except Exception:
        pass
    return True


def _write_ui_error(text):
    """Дописать текст ошибки в ui_errors.log (и в stderr, если есть консоль)."""
    import datetime
    import os
    import pathlib

    try:
        base = pathlib.Path(os.environ.get("APPDATA") or pathlib.Path.home())
        path = base / "PhotoEnjoyer" / "ui_errors.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 1_000_000:
            path.replace(path.with_suffix(".log.1"))
        with open(path, "a", encoding="utf-8") as handle:
            stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            handle.write(f"\n=== {stamp} ===\n{text}\n")
    except Exception:
        pass
    try:
        print(text)
    except Exception:
        pass


def _tk_callback_error(_self, exc, val, tb):
    """Ошибка Tk-колбэка: в журнал, без модального «Application Error».

    Ставится на классы Tk и Toplevel, иначе ошибки в дочерних окнах
    (AI, админка, настройки) уходят в диалог Tcl с пустым сообщением.
    """
    import traceback
    _write_ui_error("".join(traceback.format_exception(exc, val, tb)))


def _install_global_error_handlers(root):
    """Перехват ошибок Tk (все окна), потоков и необработанных исключений."""
    import threading
    import traceback

    # Tk: и корень, и классы — Toplevel имеет собственный атрибут и не
    # наследует обработчик корня, из-за чего диалог Tcl всё равно всплывал.
    # Для экземпляра нужен именно трёхаргументный вызываемый объект:
    # присвоенная функция не связывается с self и получила бы 4 аргумента.
    root.report_callback_exception = (
        lambda exc, val, tb: _tk_callback_error(root, exc, val, tb))
    try:
        tk.Tk.report_callback_exception = _tk_callback_error
    except Exception:
        pass
    try:
        tk.Toplevel.report_callback_exception = _tk_callback_error
    except Exception:
        pass

    # Потоки: исключение в рабочем потоке не должно молча убивать поток.
    def thread_hook(args):
        _write_ui_error("".join(traceback.format_exception(
            args.exc_type, args.exc_value, args.exc_traceback)))

    try:
        threading.excepthook = thread_hook
    except Exception:
        pass

    # Главный поток: последний шанс записать причину перед закрытием.
    def excepthook(exc_type, exc, tb):
        _write_ui_error("".join(traceback.format_exception(exc_type, exc, tb)))

    sys.excepthook = excepthook


def _splash_disabled():
    """Аварийный выключатель сплэша (диагностика/CI/автотесты)."""
    return ("--no-splash" in sys.argv
            or os.environ.get("PHOTOGRID_NO_SPLASH") == "1")


def _startup_integrity(root):
    """Быстрая проверка файлов + сплэш ДО основного окна.

    Возвращает ``(splash, index)``. Сплэш показывается всегда (кроме
    ``--no-splash``), быстрое считывание ``stat`` укладывается в доли секунды.
    Если ``files.json`` нет — проверка молча пропускается: так запускаются
    dev-режим и старые сборки. При провале окно остаётся с красной строкой и
    кнопками, запуск ждёт решения пользователя.
    """
    import time

    from . import integrity, updater

    base = integrity.find_exe_dir()
    try:
        index = integrity.load_index(base)
    except Exception as exc:                 # проверка не имеет права уронить старт
        print(f"[integrity] load failed: {exc!r}")
        index = None

    if _splash_disabled():
        if index is not None:
            try:
                integrity.check_fast(base, index)
            except Exception as exc:
                print(f"[integrity] fast check failed: {exc!r}")
        return None, index

    splash = None
    try:
        from .screens.splash import show_splash
        splash = show_splash(root, updates=updater.get_pending())
    except Exception as exc:                 # нет дисплея/тема — запускаемся без него
        print(f"[splash] не удалось показать: {exc!r}")

    started = time.perf_counter()
    if index is None:
        integrity.log("startup fast check: skipped (files.json not found)", base)
        if splash is not None:
            splash.set_status("files", "—", ok=None)
        return splash, None

    try:
        result = integrity.check_fast(base, index)
    except Exception as exc:
        integrity.log(f"startup fast check crashed: {exc!r}", base)
        result = {"ok": False, "checked": 0, "skipped": False,
                  "failed": [{"path": "files.json", "reason": "internal_error"}],
                  "elapsed": time.perf_counter() - started}
    elapsed = time.perf_counter() - started

    if splash is not None:
        splash.set_files_result(result, elapsed)
        if not result.get("ok") and not result.get("skipped"):
            splash.show_failure(result.get("failed") or [])
            splash.wait_for_continue()
    return splash, index


def run():
    # Дельта-обновление: helper-процесс применяет скачанный патч. Это должно
    # произойти ДО создания Tk: окно не нужно, а старый exe ещё может быть
    # занят — helper ждёт наш pid и заменяет файлы после выхода приложения.
    if "--apply-patch" in sys.argv:
        from . import patch_update
        raise SystemExit(patch_update.cli(sys.argv[1:]))
    if "--agent-selftest" in sys.argv:
        _agent_selftest()
        return
    # DPI-awareness до создания Tk-корня: при запуске в обход sikisiki.py
    # (python -m, ярлык, тесты) окно иначе растянется битмапом на 125–150 %.
    from .window_chrome import enable_dpi_awareness
    enable_dpi_awareness()
    try:
        from tkinterdnd2 import TkinterDnD
        root = TkinterDnD.Tk()
    except ImportError:
        root = tk.Tk()
        print("ℹ tkinterdnd2 не установлен — drag & drop будет отключён.")

    _install_global_error_handlers(root)

    # тёмная полоса заголовка для всех экранов, включая окно входа
    schedule_dark_titlebar(root)
    # ...и для всех будущих Toplevel/диалогов (настройки, «О программе»,
    # админка, подтверждения) — перехватчик ставится один раз при старте
    apply_dark_titlebar_to_toplevels(
        root, caption_color=DARK["bg"], text_color=DARK["text"],
        border_color=DARK["border"])

    # ---- целостность и сплэш: быстрая проверка до окна входа/хаба ----
    from . import integrity
    splash, files_index = _startup_integrity(root)
    # Полная проверка sha256 — в фоне и с небольшой задержкой: сплэш уже
    # закрылся, хаб успел появиться, диск не отбирается у старта. Результат
    # (включая найденные расхождения) уходит в integrity.log.
    if files_index is not None:
        def _full_check_later():
            try:
                integrity.start_background_check(root, index=files_index)
            except Exception as exc:
                print(f"[integrity] background check not started: {exc!r}")

        try:
            root.after(1500, _full_check_later)
        except Exception:
            _full_check_later()

    # ---- вход: включается, когда указан адрес сервера и есть открытый ключ ----
    session = None
    from .account import gate
    if gate.enforced():
        from .screens.login import LoginScreen
        session = LoginScreen(root).run()
        if session is None:                      # окно входа закрыли
            try:
                root.destroy()
            except tk.TclError:
                pass
            return

    def _close_root():
        """Штатное завершение: закрыть сессию и уничтожить корневое окно."""
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        try:
            root.destroy()
        except tk.TclError:
            pass

    def _schedule_check_updates(instance):
        """Ярлык «Проверить обновления» из меню Пуск: диалог поверх редактора."""
        if "--check-updates" not in sys.argv:
            return

        def _check_now():
            try:
                from .plugins import updater_ui
                updater_ui.open_update_dialog(instance)
            except Exception as e:
                print(f"[update] --check-updates: {e}")
        root.after(1500, _check_now)

    # ---- общее меню: выбор приложения («Фото» / «Word», КП, договор…) ----
    if not _skip_hub():
        from .launcher.hub import HubScreen
        # Одно окно меню на всю сессию: служебные действия выполняются поверх
        # него, а resume() возвращает в то же меню без пересоздания.
        hub = HubScreen(root, session)
        while True:
            try:
                choice = hub.run()
            except tk.TclError:                  # окно закрыли во время действия
                return
            # меню вернуло служебное действие — выполняем его и возвращаемся
            if isinstance(choice, tuple) and choice and choice[0] == "action":
                try:
                    _run_hub_action(choice[1], root, session, hub=hub)
                except Exception as exc:         # сбой окна не должен ломать меню
                    print(f"[hub] действие «{choice[1]}» не выполнено: {exc!r}")
                # меню не пересоздаём: то же окно, та же позиция и анимации
                if not hub.resume():
                    _close_root()
                    return
                continue
            if choice == "photo":
                # меню прячем, редактор открывается в том же Tk-окне; «Назад»
                # в редакторе снова покажет это же меню без перезапуска
                if not hub.suspend():
                    _close_root()
                    return
                app = App(root, session=session, on_back_to_hub=root.quit)
                _schedule_check_updates(app)
                root.mainloop()
                if not getattr(app, "returned_to_hub", False):
                    # редактор закрыли крестиком: App.on_close уже всё убрал
                    return
                if not hub.resume():
                    _close_root()
                    return
                continue
            break
        if choice == "logout":                   # вышли из аккаунта → заново покажем вход
            _relaunch_process()
            try:
                root.destroy()
            except tk.TclError:
                pass
            return
        if choice is None:                       # окно меню закрыли
            _close_root()
            return
        # неизвестный выбор — не оставляем программу без окна
        _close_root()
        return

    app = App(root, session=session)
    _schedule_check_updates(app)
    root.mainloop()