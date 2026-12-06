"""Общий каркас сервисных страниц в киберпанк-HUD (пункты 10.4 и 10.5).

Здесь нет логики аккаунта, настроек или «О программе» — только то, что у них
общее:

* ``HudPage`` — одинаковый каркас: шапка с названием и версией, рабочая
  область (при необходимости прокручиваемая), нижняя строка действий и
  кнопка «← Назад»;
* ``HudTabs`` / ``HudSideNav`` — меню в HUD-стиле: моно-лейблы, тонкие
  рамки, активный пункт — магентовая полоса, hover — подсветка. ``HudTabs``
  сделан совместимым с ``SegmentedControl`` по ``_cells``/``_choose``, чтобы
  админка и тесты переходили на него без переписывания;
* ``PageHost`` — маленький мост между страницами и приложением: конфиг,
  сессия, фоновые задачи, сброс настроек. Полноценный ``App`` для служебных
  страниц не нужен и слишком дорог.

Палитра страниц всегда тёмная (``ai_hud.HUD``) независимо от темы хаба —
так требует план: HUD-элементы остаются киберпанком и в светлой теме.
"""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
import tkinter.font as tkfont
from pathlib import Path
from tkinter import messagebox

from .. import anim, branding, icons
from ..config import DEFAULTS, Config
from ..toast import ToastManager
from ..ui_widgets import enable_mousewheel
from . import ai_hud

HUD = ai_hud.HUD
BG = HUD["bg"]
PANEL = HUD["panel"]
PANEL2 = HUD["panel2"]
BORDER = HUD["border"]
BORDER_HI = HUD["borderHi"]
TEXT = HUD["text"]
MUTED = HUD["muted"]
DIM = HUD["dim"]
CYAN = HUD["cyan"]
MAGENTA = HUD["magenta"]
LIME = HUD["lime"]
AMBER = HUD["amber"]
RED = HUD["red"]


# --------------------------------------------------------------- шрифты/цвета
def mono(size=9, bold=False):
    return ai_hud.font_mono(size, bold)


def text(size=10, bold=False):
    return ai_hud.font_text(size, bold)


def head(size=12, bold=True):
    return ai_hud.font_head(size, bold)


def mix(color_a, color_b, t):
    return ai_hud.mix(color_a, color_b, t)


def tint(color, alpha=0.14):
    """Приглушённая подложка цвета на панели HUD."""
    return mix(PANEL, color, alpha)


# --------------------------------------------------------------- системные мелочи
def desktop_dir() -> Path:
    """Рабочий стол пользователя (в т.ч. «Рабочий стол» и OneDrive)."""
    home = Path.home()
    candidates = [home / "Desktop", home / "Рабочий стол"]
    if os.name == "nt":
        one = os.environ.get("OneDrive")
        if one:
            candidates.insert(0, Path(one) / "Desktop")
        profile = os.environ.get("USERPROFILE")
        if profile:
            candidates.append(Path(profile) / "Desktop")
    for candidate in candidates:
        try:
            if candidate.is_dir():
                return candidate
        except OSError:
            continue
    return home


def open_path(path) -> bool:
    """Открыть папку/файл системным приложением. Ошибки — не исключением."""
    target = str(path)
    try:
        if sys.platform == "win32":
            os.startfile(target)                     # noqa: S606 — штатно для Windows
        elif sys.platform == "darwin":
            subprocess.Popen(["open", target])
        else:
            subprocess.Popen(["xdg-open", target])
        return True
    except Exception:
        return False


def open_url(url) -> bool:
    """Открыть ссылку в браузере, не роняя страницу."""
    try:
        import webbrowser
        webbrowser.open(str(url))
        return True
    except Exception:
        return False


def human_size(size) -> str:
    """1234567 → «1,2 МБ» (русская запятая, без лишних знаков)."""
    try:
        value = float(size)
    except (TypeError, ValueError):
        return "—"
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if value < 1024 or unit == "ГБ":
            if unit == "Б":
                return f"{int(value)} Б"
            return f"{value:.1f}".replace(".", ",") + f" {unit}"
        value /= 1024.0
    return "—"


def plural(n, one, few, many):
    """Русская форма числа: 1 файл / 2 файла / 5 файлов."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


# ------------------------------------------------------------------ фон задач
class PageHost:
    """Мини-хост для страниц: конфиг, сессия, фоновые задачи, сброс.

    Полноценный ``App`` здесь не нужен: страницы не работают с коллажем,
    плагинами и редактором. Все методы рассчитаны на вызов из главного
    потока Tk — результат фоновой задачи возвращается через очередь и
    ``after``, как в ``_HubServiceHost`` из app.py.
    """

    def __init__(self, root, session=None, on_exit=None, config=None):
        self.root = root
        self.session = session
        self.config = config if config is not None else Config()
        # Палитра страниц всегда HUD: светлая тема хаба их не перекрашивает.
        self.palette = HUD
        self.plugin_flags = {}
        self.toasts = None
        self._on_exit = on_exit
        self._task_queue = queue.Queue()
        self._tasks_running = 0
        self._task_poll = None
        self.closed = False
        self._fill_update_defaults()

    # ---- конфиг обновлений: без этого «Проверить обновления» скажет
    # «URL не настроен», хотя адрес по умолчанию есть в updater.
    def _fill_update_defaults(self):
        try:
            from .. import updater
            updates = self.config.data.setdefault("updates", {})
            if not updates.get("manifest_url"):
                updates["manifest_url"] = updater.DEFAULT_MANIFEST_URL
            updates.setdefault("auto_check", True)
            updates.setdefault("auto_install_plugins", True)
        except Exception:
            pass

    # ---- фоновые задачи
    def run_task(self, work, on_done=None, on_error=None):
        """Выполнить ``work`` в потоке и вернуть результат в главный поток."""
        self._tasks_running += 1

        def runner():
            try:
                result = work()
            except BaseException as exc:              # noqa: BLE001 — в UI
                self._task_queue.put((on_error, exc, True))
                return
            self._task_queue.put((on_done, result, False))

        threading.Thread(target=runner, daemon=True,
                         name="page-task").start()
        self._ensure_task_poll()

    def _ensure_task_poll(self):
        if self._task_poll is None:
            try:
                self._task_poll = self.root.after(25, self._poll_tasks)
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
            except Exception as exc:                  # окно могли закрыть
                print(f"[pages] ошибка обработчика задачи: {exc!r}")
        if self._tasks_running > 0:
            self._ensure_task_poll()

    # ---- сервисный интерфейс «как у App», но без редактора
    def set_status(self, message):
        if self.toasts is not None:
            try:
                self.toasts.show(str(message), kind="info", duration=2600)
            except Exception:
                pass

    def reload_ui(self):
        """Применить сохранённую тему к корню (хаб перерисуется при возврате)."""
        try:
            from ..theme import apply_theme
            apply_theme(self.root, self.config.get("theme", "dark"))
        except Exception:
            pass

    def reset_settings(self, confirm=True):
        """Сброс всех настроек к DEFAULTS (включая тему — на тёмную)."""
        if confirm:
            try:
                if not messagebox.askyesno(
                        "Сброс настроек",
                        "Вернуть все настройки к значениям по умолчанию?"):
                    return False
            except Exception:
                pass
        for key, value in DEFAULTS.items():
            self.config[key] = value
        # «Обновления» — вложенный словарь, в DEFAULTS его нет: сбрасываем
        # канал и автопроверку отдельно, иначе тумблеры остались бы прежними.
        try:
            from .. import updater
            updates = self.config.data.setdefault("updates", {})
            updates["auto_check"] = True
            updates["auto_install_plugins"] = True
            updates["manifest_url"] = updater.DEFAULT_MANIFEST_URL
        except Exception:
            pass
        try:
            anim.set_level(self.config.get("anim_level", "full"))
        except Exception:
            pass
        self.config.save()
        self._fill_update_defaults()
        self.reload_ui()
        return True

    def request_exit_for_update(self, delay_ms: int = 0):
        """Установщик обновления просит закрыть программу (мост к хабу)."""
        if callable(self._on_exit):
            try:
                self._on_exit()
            except Exception:
                pass

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.config.save()
        except Exception:
            pass


# --------------------------------------------------------------- прокрутка
class ScrollArea(tk.Frame):
    """Прокручиваемая область HUD: ``.content`` — куда складывать блоки."""

    def __init__(self, master, *, bg=BG):
        super().__init__(master, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.scroll = tk.Scrollbar(
            self, orient="vertical", command=self.canvas.yview,
            bg=PANEL2, troughcolor=BG, activebackground=BORDER_HI,
            bd=0, highlightthickness=0, width=10, relief="flat")
        self.content = tk.Frame(self.canvas, bg=bg)
        self._window = self.canvas.create_window((0, 0), window=self.content,
                                                 anchor="nw")
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.content.bind(
            "<Configure>",
            lambda _e: self.canvas.configure(
                scrollregion=self.canvas.bbox("all")))
        self.canvas.bind(
            "<Configure>",
            lambda e: self.canvas.itemconfigure(
                self._window, width=max(1, e.width)))
        enable_mousewheel(self.canvas)


# --------------------------------------------------------------- вкладки/меню
class HudTabs(tk.Canvas):
    """Горизонтальные вкладки-сегменты в HUD-стиле.

    Моно-лейблы в тонкой рамке, активный пункт — магентовая полоса снизу,
    hover — мягкая подсветка. По интерфейсу совместим с ``SegmentedControl``:
    ``_cells`` — значения по ключам, ``_choose``/``get``/``set``.
    """

    ACTIVE_COLOR = MAGENTA

    def __init__(self, master, options, value=None, variable=None, command=None,
                 padx=12, pady=5, font=None, height=None, bg=None):
        self._font = font or ai_hud.font_mono(8, True)
        self._opts = [(str(key), str(label)) for key, label in options]
        measure = tkfont.Font(font=self._font)
        self._cells = {}
        x = 1
        for key, label in self._opts:
            width = measure.measure(label.upper()) + 2 * padx
            self._cells[key] = (x, x + width, label.upper())
            x += width
        self._total_w = max(40, x + 1)
        self._h = int(height or (measure.metrics("linespace") + 2 * pady + 4))
        self._value = None
        self._hover = None
        self.variable = variable
        self.command = command
        self._trace_id = None
        self._bg = bg or BG
        super().__init__(master, width=self._total_w, height=self._h,
                         bg=self._bg, highlightthickness=0, bd=0,
                         cursor="hand2", takefocus=0)
        self.bind("<Button-1>", self._on_click)
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", lambda _e: self._set_hover(None))
        if variable is not None:
            self._trace_id = variable.trace_add(
                "write", lambda *a: self._from_variable())
            self.bind("<Destroy>", self._on_destroy, add="+")
            self._from_variable(initial=True)
        else:
            self.set(value if value is not None else self._opts[0][0],
                     animate=False)

    # ---- публичный API (как у SegmentedControl)
    def get(self):
        return self._value

    def set(self, value, notify=False, animate=True):
        value = str(value)
        if value not in self._cells:
            return
        self._value = value
        self._redraw()
        if notify and callable(self.command):
            self.command(value)

    def _choose(self, value):
        """Программный выбор вкладки (тесты и переходы по коду)."""
        value = str(value)
        if value not in self._cells:
            return
        changed = value != self._value
        self.set(value)
        if self.variable is not None:
            try:
                if str(self.variable.get()) != value:
                    self.variable.set(value)
            except Exception:
                pass
        if changed and callable(self.command):
            self.command(value)

    # ---- внутреннее
    def _cell_at(self, x):
        for key, (x0, x1, _label) in self._cells.items():
            if x0 <= x <= x1:
                return key
        return None

    def _on_click(self, event):
        value = self._cell_at(event.x)
        if value is not None:
            self._choose(value)

    def _on_motion(self, event):
        self._set_hover(self._cell_at(event.x))

    def _set_hover(self, value):
        if value != self._hover:
            self._hover = value
            self._redraw()

    def _from_variable(self, initial=False):
        try:
            value = str(self.variable.get())
        except Exception:
            return
        if value in self._cells and (initial or value != self._value):
            self.set(value)

    def _redraw(self):
        try:
            self.delete("all")
        except tk.TclError:
            return
        width, height = self._total_w, self._h
        # рамка меню: тонкая, без скруглений — как панели HUD
        self.create_rectangle(0, 0, width - 1, height - 1,
                              outline=BORDER, width=1)
        keys = list(self._cells)
        for index, key in enumerate(keys):
            x0, x1, label = self._cells[key]
            active = key == self._value
            hover = key == self._hover
            if active or hover:
                self.create_rectangle(
                    x0, 1, x1 - 1, height - 2, outline="",
                    fill=mix(PANEL2, MAGENTA, 0.16 if active else 0.07))
            if 0 < index < len(keys):
                self.create_line(x0, 1, x0, height - 2, fill=BORDER)
            color = TEXT if active else (HUD["text_dim"] if hover else MUTED)
            self.create_text((x0 + x1) / 2, height / 2 - 1,
                             text=label, fill=color, font=self._font)
            if active:
                # магентовая полоса активного пункта
                self.create_rectangle(
                    x0 + 1, height - 3, x1 - 1, height - 2,
                    fill=MAGENTA, outline="", tags="active_bar")

    def _on_destroy(self, event):
        if event.widget is self and self._trace_id is not None:
            try:
                self.variable.trace_remove("write", self._trace_id)
            except Exception:
                pass
            self._trace_id = None


class HudSideNav(tk.Canvas):
    """Вертикальное меню разделов: активный пункт — магентовая полоса слева."""

    ACTIVE_COLOR = MAGENTA

    def __init__(self, master, options, value=None, command=None,
                 padx=10, pady=6, font=None, width=None):
        self._font = font or ai_hud.font_mono(8, True)
        self._opts = [(str(key), str(label)) for key, label in options]
        measure = tkfont.Font(font=self._font)
        self._cells = {}
        y = 1
        row_h = measure.metrics("linespace") + 2 * pady + 2
        for key, label in self._opts:
            self._cells[key] = (y, y + row_h, label.upper())
            y += row_h
        self._row_h = row_h
        self._total_h = y + 1
        self._width = int(width or (max(measure.measure(v[2]) for v in self._cells.values())
                                    + 2 * padx + 10))
        self._value = str(value) if value is not None else self._opts[0][0]
        self._hover = None
        self.command = command
        self._bg = BG
        super().__init__(master, width=self._width, height=self._total_h,
                         bg=self._bg, highlightthickness=0, bd=0,
                         cursor="hand2", takefocus=0)
        self.bind("<Button-1>", self._on_click)
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", lambda _e: self._set_hover(None))
        self._redraw()

    def get(self):
        return self._value

    def set(self, value, notify=False):
        value = str(value)
        if value not in self._cells:
            return
        changed = value != self._value
        self._value = value
        self._redraw()
        if notify and changed and callable(self.command):
            self.command(value)

    def _choose(self, value):
        self.set(value, notify=True)

    def _cell_at(self, y):
        for key, (y0, y1, _label) in self._cells.items():
            if y0 <= y <= y1:
                return key
        return None

    def _on_click(self, event):
        value = self._cell_at(event.y)
        if value is not None:
            self._choose(value)

    def _on_motion(self, event):
        value = self._cell_at(event.y)
        if value != self._hover:
            self._hover = value
            self._redraw()

    def _redraw(self):
        try:
            self.delete("all")
        except tk.TclError:
            return
        self.create_rectangle(0, 0, self._width - 1, self._total_h - 1,
                              outline=BORDER, width=1, fill=PANEL)
        for index, (key, (y0, y1, label)) in enumerate(self._cells.items()):
            active = key == self._value
            hover = key == self._hover
            if active or hover:
                self.create_rectangle(
                    1, y0, self._width - 2, y1, outline="",
                    fill=mix(PANEL, MAGENTA, 0.14 if active else 0.06))
            if active:
                self.create_rectangle(1, y0, 3, y1, fill=MAGENTA, outline="")
            if index:
                self.create_line(6, y0, self._width - 7, y0, fill=BORDER)
            self.create_text(
                14, (y0 + y1) / 2, text=label, anchor="w",
                fill=TEXT if active else (HUD["text_dim"] if hover else MUTED),
                font=self._font)


# --------------------------------------------------------------- страница
class HudPage(tk.Frame):
    """Единый каркас страницы-модуля: шапка, тело, нижняя строка действий.

    Страница создаётся внутри окна, которое открывает хаб через
    ``HubScreen._open_module_window``. ``on_back`` закрывает это окно — хаб
    возвращается сам (``_focus_hub``). У страницы есть ``start()``, который
    вызывает механизм окон модулей, поэтому ей не нужен собственный
    Toplevel и она не ломает общий сценарий КП/Договора.
    """

    def __init__(self, parent, host, *, title, subtitle="", icon="shield",
                 hue="cyan", on_back=None, version_chip=True, build_date=True):
        super().__init__(parent, bg=BG)
        self.host = host
        self.on_back = on_back
        self.p = HUD
        self.top = parent.winfo_toplevel()
        self._closed = False
        self.title = title
        self.toasts = ToastManager(self.top, HUD)
        if host is not None:
            host.toasts = self.toasts
        self._build_header(title, subtitle, icon, hue,
                           version_chip, build_date)
        # нижняя строка — до тела, чтобы pack не отнял у неё место
        self.footer = tk.Frame(self, bg=BG)
        self.footer.pack(side=tk.BOTTOM, fill=tk.X, padx=10, pady=(0, 10))
        tk.Frame(self.footer, bg=BORDER, height=1).pack(fill=tk.X, pady=(0, 8))
        actions = tk.Frame(self.footer, bg=BG)
        actions.pack(fill=tk.X)
        self.actions_left = tk.Frame(actions, bg=BG)
        self.actions_left.pack(side=tk.LEFT)
        self.actions_right = tk.Frame(actions, bg=BG)
        self.actions_right.pack(side=tk.RIGHT)
        self.hint_label = tk.Label(actions, text="", bg=BG, fg=DIM,
                                   font=mono(8), anchor="w")
        self.hint_label.pack(side=tk.LEFT, padx=(10, 0))
        self.body = tk.Frame(self, bg=BG)
        self.body.pack(fill=tk.BOTH, expand=True, padx=10, pady=(8, 6))

    # ---- шапка
    def _build_header(self, title, subtitle, icon, hue, version_chip,
                      build_date):
        panel = ai_hud.HudPanel(self, bg=BG, border=BORDER, brackets=True)
        panel.pack(fill=tk.X, padx=10, pady=(8, 0))
        row = tk.Frame(panel.content, bg=BG)
        row.pack(fill=tk.X, padx=14, pady=(10, 9))
        icon_box = tk.Canvas(row, width=46, height=46, bg=BG,
                             highlightthickness=0, bd=0, takefocus=0)
        icon_box.pack(side=tk.LEFT)
        icons.draw_neon(icon_box, icon, 23, 23, size=26,
                        color=HUD.get(hue, CYAN), glow=0.85)
        titles = tk.Frame(row, bg=BG)
        titles.pack(side=tk.LEFT, padx=(10, 0))
        tk.Label(titles, text=f"ECO BURO SYSTEM // {title.upper()}",
                 bg=BG, fg=MUTED, font=mono(8, True), anchor="w"
                 ).pack(anchor="w")
        tk.Label(titles, text=title.upper(), bg=BG, fg=TEXT,
                 font=mono(15, True), anchor="w").pack(anchor="w")
        if subtitle:
            tk.Label(titles, text=subtitle, bg=BG, fg=MUTED,
                     font=text(9), anchor="w").pack(anchor="w", pady=(2, 0))
        right = tk.Frame(row, bg=BG)
        right.pack(side=tk.RIGHT)
        self.back_button = ai_hud.HudButton(
            right, 1.0, text="← НАЗАД", command=self._back,
            variant="ghost", height=30, padx=12)
        self.back_button.pack(side=tk.RIGHT)
        if version_chip:
            from ..version import __release_date__, __version__
            chip_text = f"v{__version__}"
            if build_date:
                chip_text += f" · {__release_date__}"
            chip = ai_hud.Chip(
                right, 1.0, chip_text, fg=CYAN, bg=PANEL2,
                border=mix(CYAN, PANEL2, 0.35), padx=9, pady=3)
            chip.pack(side=tk.RIGHT, padx=(0, 8))

    # ---- API страницы
    def add_action(self, label, command, *, variant="ghost", side="left"):
        """Добавить кнопку в нижнюю строку действий."""
        parent = self.actions_right if side == "right" else self.actions_left
        button = ai_hud.HudButton(parent, 1.0, text=label, command=command,
                                  variant=variant, height=30, padx=14)
        button.pack(side=tk.LEFT if side == "left" else tk.RIGHT,
                    padx=(0, 8) if side == "left" else (8, 0))
        return button

    def set_hint(self, message):
        try:
            self.hint_label.configure(text=str(message))
        except tk.TclError:
            pass

    def make_scroll(self):
        area = ScrollArea(self.body, bg=BG)
        area.pack(fill=tk.BOTH, expand=True)
        return area

    def toast(self, message, kind="info", duration=3200):
        try:
            return self.toasts.show(str(message), kind=kind,
                                    duration=duration)
        except Exception:
            return None

    # ---- жизненный цикл
    def start(self):
        """Вызывается механизмом окон модулей после показа окна."""
        method = getattr(self, "on_start", None)
        if callable(method):
            try:
                method()
            except Exception as exc:                  # страница не должна падать
                print(f"[pages] on_start: {exc!r}")

    def _back(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.toasts.clear()
        except Exception:
            pass
        if callable(self.on_back):
            self.on_back()


# --------------------------------------------------------------- блоки
class HudCard:
    """Карточка-блок с заголовком-чипом, линией и телом."""

    def __init__(self, parent, title, *, color=CYAN, bg=BG, pad=14):
        self.panel = ai_hud.HudPanel(parent, bg=bg, border=BORDER,
                                     brackets=True)
        head_row = tk.Frame(self.panel.content, bg=bg)
        head_row.pack(fill=tk.X, padx=pad, pady=(10, 6))
        ai_hud.Chip(head_row, 1.0, title, fg=color, bg=PANEL2,
                    border=mix(color, PANEL2, 0.35), padx=8, pady=2
                    ).pack(side=tk.LEFT)
        tk.Frame(head_row, bg=BORDER, height=1).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))
        self.body = tk.Frame(self.panel.content, bg=bg)
        self.body.pack(fill=tk.BOTH, expand=True, padx=pad, pady=(0, 12))

    def pack(self, **kwargs):
        self.panel.pack(**kwargs)
        return self

    def grid(self, **kwargs):
        self.panel.grid(**kwargs)
        return self


def info_row(parent, label, value, *, value_color=TEXT, mono_value=True,
             wrap=0, bg=BG):
    """Строка «лейбл — значение»; возвращает Label значения для обновлений."""
    row = tk.Frame(parent, bg=bg)
    row.pack(fill=tk.X, pady=2)
    tk.Label(row, text=str(label).upper(), bg=bg, fg=DIM,
             font=mono(8), anchor="w").pack(side=tk.LEFT)
    options = {}
    if wrap:
        options["wraplength"] = int(wrap)
    label_widget = tk.Label(
        row, text=str(value), bg=bg, fg=value_color,
        font=mono(9, True) if mono_value else text(10),
        anchor="e", justify="right", **options)
    label_widget.pack(side=tk.RIGHT, padx=(10, 0))
    return label_widget


def bullet(parent, message, *, color=MUTED, bg=BG, wrap=0):
    row = tk.Frame(parent, bg=bg)
    row.pack(fill=tk.X, pady=1)
    tk.Label(row, text="›", bg=bg, fg=MAGENTA,
             font=mono(9, True)).pack(side=tk.LEFT, anchor="n")
    options = {"wraplength": int(wrap)} if wrap else {}
    tk.Label(row, text=message, bg=bg, fg=color, font=text(9), anchor="w",
             justify="left", **options).pack(side=tk.LEFT, padx=(8, 0),
                                             fill=tk.X, expand=True)
    return row


def divider(parent, *, bg=BG, pady=(4, 4)):
    frame = tk.Frame(parent, bg=bg)
    frame.pack(fill=tk.X, pady=pady)
    tk.Frame(frame, bg=BORDER, height=1).pack(fill=tk.X)
    return frame


# --------------------------------------------------------------- диалоги
def show_text_dialog(parent, title, text, *, width=720, height=520):
    """Окно с прокручиваемым текстом в HUD (что нового, политика, справка)."""
    top = tk.Toplevel(parent)
    top.title(f"{title} — {branding.APP_NAME}")
    top.configure(bg=BG)
    top.geometry(f"{width}x{height}")
    top.minsize(420, 320)
    try:
        top.transient(parent)
    except tk.TclError:
        pass
    panel = ai_hud.HudPanel(top, bg=BG, border=BORDER, brackets=True)
    panel.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)
    content = panel.content
    head_row = tk.Frame(content, bg=BG)
    head_row.pack(fill=tk.X, padx=16, pady=(12, 6))
    tk.Label(head_row, text=title.upper(), bg=BG, fg=TEXT,
             font=head(13), anchor="w").pack(side=tk.LEFT)
    ai_hud.HudButton(head_row, 1.0, text="ЗАКРЫТЬ", command=top.destroy,
                     variant="ghost", height=26, padx=10).pack(side=tk.RIGHT)
    tk.Frame(content, bg=BORDER, height=1).pack(fill=tk.X, padx=16, pady=(0, 8))
    body = tk.Frame(content, bg=BG)
    body.pack(fill=tk.BOTH, expand=True, padx=16, pady=(0, 12))
    text_widget = tk.Text(body, bg=PANEL2, fg=TEXT, insertbackground=CYAN,
                          relief="flat", bd=0, wrap="word",
                          font=mono(9), padx=10, pady=8,
                          highlightthickness=1, highlightbackground=BORDER)
    scroll = tk.Scrollbar(body, orient="vertical",
                          command=text_widget.yview, bg=PANEL2,
                          troughcolor=BG, activebackground=BORDER_HI,
                          bd=0, highlightthickness=0, width=10)
    text_widget.configure(yscrollcommand=scroll.set)
    text_widget.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    scroll.pack(side=tk.RIGHT, fill=tk.Y)
    text_widget.insert("1.0", text)
    text_widget.configure(state="disabled")
    top.bind("<Escape>", lambda _e: top.destroy())
    try:
        top.after(30, top.focus_force)
    except tk.TclError:
        pass
    return top


def show_hotkeys_dialog(parent, groups):
    """Справка по горячим клавишам: таблица «сочетание — действие»."""
    top = tk.Toplevel(parent)
    top.title(f"Горячие клавиши — {branding.APP_NAME}")
    top.configure(bg=BG)
    top.geometry("780x600")
    top.minsize(520, 360)
    try:
        top.transient(parent)
    except tk.TclError:
        pass
    panel = ai_hud.HudPanel(top, bg=BG, border=BORDER, brackets=True)
    panel.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)
    content = panel.content
    head_row = tk.Frame(content, bg=BG)
    head_row.pack(fill=tk.X, padx=16, pady=(12, 6))
    tk.Label(head_row, text="ГОРЯЧИЕ КЛАВИШИ", bg=BG, fg=TEXT,
             font=head(13), anchor="w").pack(side=tk.LEFT)
    ai_hud.HudButton(head_row, 1.0, text="ЗАКРЫТЬ", command=top.destroy,
                     variant="ghost", height=26, padx=10).pack(side=tk.RIGHT)
    tk.Frame(content, bg=BORDER, height=1).pack(fill=tk.X, padx=16, pady=(0, 8))
    area = ScrollArea(content, bg=BG)
    area.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 10))
    for group, rows in groups:
        title = tk.Frame(area.content, bg=BG)
        title.pack(fill=tk.X, padx=4, pady=(8, 2))
        tk.Label(title, text=str(group).upper(), bg=BG, fg=MAGENTA,
                 font=mono(8, True), anchor="w").pack(side=tk.LEFT)
        tk.Frame(title, bg=BORDER, height=1).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))
        for keys, description in rows:
            row = tk.Frame(area.content, bg=BG)
            row.pack(fill=tk.X, padx=4, pady=1)
            tk.Label(row, text=keys, bg=PANEL2, fg=CYAN, font=mono(8, True),
                     padx=8, pady=2, highlightthickness=1,
                     highlightbackground=BORDER).pack(side=tk.LEFT)
            tk.Label(row, text=description, bg=BG, fg=MUTED, font=text(9),
                     anchor="w", justify="left",
                     wraplength=470).pack(side=tk.LEFT, padx=(12, 0))
    top.bind("<Escape>", lambda _e: top.destroy())
    return top


# --------------------------------------------------------------- «Сервис»
class HudToggle(tk.Canvas):
    """Тумблер в HUD-стиле: моно-подпись слева, «коробка» справа.

    Работает с ``tk.BooleanVar`` в обе стороны: клик меняет переменную,
    внешнее изменение переменной перерисовывает тумблер. Форма — тонкая
    рамка и магентовая заливка включённого состояния.
    """

    def __init__(self, master, label, variable=None, command=None,
                 font=None, bg=BG, width=None):
        self._font = font or ai_hud.font_mono(8, True)
        measure = tkfont.Font(font=self._font)
        self._label = str(label).upper()
        self._variable = variable if variable is not None else tk.BooleanVar(value=False)
        self._command = command
        self._bg = bg
        self._hover = False
        self._box_width = int(width or (measure.measure(self._label) + 16 + 46 + 10))
        self._h = max(22, measure.metrics("linespace") + 10)
        super().__init__(master, width=self._box_width, height=self._h, bg=bg,
                         highlightthickness=0, bd=0, cursor="hand2",
                         takefocus=0)
        self.bind("<Button-1>", self._toggle)
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self._trace_id = self._variable.trace_add(
            "write", lambda *a: self._redraw())
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._redraw()

    # ---- API
    def get(self):
        try:
            return bool(self._variable.get())
        except Exception:
            return False

    def set(self, value, notify=False):
        self._variable.set(bool(value))
        if notify and callable(self._command):
            self._command(bool(value))

    def invoke(self):
        self._toggle(None)

    # ---- внутреннее
    def _set_hover(self, flag):
        self._hover = bool(flag)
        self._redraw()

    def _toggle(self, _event=None):
        value = not self.get()
        self._variable.set(value)
        if callable(self._command):
            self._command(value)

    def _on_destroy(self, event):
        if event.widget is self and self._trace_id is not None:
            try:
                self._variable.trace_remove("write", self._trace_id)
            except Exception:
                pass
            self._trace_id = None

    def _redraw(self):
        try:
            self.delete("all")
        except tk.TclError:
            return
        on = self.get()
        width, height = self._box_width, self._h
        self.create_text(
            2, height / 2, text=self._label, anchor="w",
            fill=HUD["text_dim"] if self._hover else MUTED, font=self._font)
        box_w, box_h = 38, 16
        x0 = width - box_w - 2
        y0 = (height - box_h) / 2
        border = MAGENTA if self._hover or on else BORDER_HI
        self.create_rectangle(x0, y0, x0 + box_w, y0 + box_h,
                              outline=border, width=1,
                              fill=mix(PANEL2, MAGENTA, 0.20) if on else PANEL2)
        knob_x = x0 + box_w - 8 if on else x0 + 8
        self.create_oval(knob_x - 5, height / 2 - 5, knob_x + 5,
                         height / 2 + 5, fill=MAGENTA if on else DIM,
                         outline="")
        self.create_text(
            x0 - 8, height / 2, text="ВКЛ" if on else "ВЫКЛ",
            anchor="e", fill=MAGENTA if on else DIM, font=mono(7, True))


class ServiceTile(tk.Frame):
    """Плитка раздела на странице «Сервис»: иконка, название, описание."""

    def __init__(self, master, *, title, subtitle, icon, hue, command):
        super().__init__(master, bg=PANEL, highlightthickness=1,
                         highlightbackground=BORDER, bd=0, cursor="hand2",
                         takefocus=0)
        self.command = command
        self._hue = hue
        self._hover = False
        self.icon_box = tk.Canvas(self, width=56, height=56, bg=PANEL,
                                  highlightthickness=0, bd=0, takefocus=0)
        self.icon_box.pack(side=tk.LEFT, padx=(14, 0), pady=12)
        icons.draw_neon(self.icon_box, icon, 28, 28, size=26,
                        color=HUD.get(hue, CYAN), glow=0.9)
        box = tk.Frame(self, bg=PANEL)
        box.pack(side=tk.LEFT, padx=(12, 10), pady=12, fill=tk.X,
                 expand=True)
        self.title_label = tk.Label(box, text=title.upper(), bg=PANEL,
                                    fg=TEXT, font=head(12), anchor="w")
        self.title_label.pack(anchor="w")
        self.subtitle_label = tk.Label(box, text=subtitle, bg=PANEL, fg=MUTED,
                                       font=text(9), anchor="w", justify="left",
                                       wraplength=430)
        self.subtitle_label.pack(anchor="w", pady=(2, 0))
        self.arrow = tk.Label(self, text="ОТКРЫТЬ  →", bg=PANEL,
                              fg=HUD.get(hue, CYAN), font=mono(8, True))
        self.arrow.pack(side=tk.RIGHT, padx=(0, 16))
        for widget in (self, self.icon_box, box, self.title_label,
                       self.subtitle_label, self.arrow):
            widget.bind("<Button-1>", lambda _e: self.invoke())
            widget.bind("<Enter>", self._on_enter)
            widget.bind("<Leave>", self._on_leave)

    def _paint(self, color):
        try:
            self.configure(highlightbackground=color)
        except tk.TclError:
            pass

    def _on_enter(self, _event=None):
        self._hover = True
        self._paint(self._hue if isinstance(self._hue, str) and
                    self._hue.startswith("#") else HUD.get(self._hue, CYAN))

    def _on_leave(self, _event=None):
        self._hover = False
        self._paint(BORDER)

    def invoke(self):
        if callable(self.command):
            return self.command()
        return None


def build_service_page(parent, host, *, on_open, on_back):
    """Страница «Сервис»: три плитки-раздела вместо трёх иконок на хабе."""
    page = HudPage(parent, host, title="Сервис",
                   subtitle="Аккаунт, настройки и сведения о программе",
                   icon="apps", hue="violet", on_back=on_back)
    area = page.make_scroll()
    intro = ai_hud.HudPanel(area.content, bg=BG, border=BORDER,
                            brackets=True)
    intro.pack(fill=tk.X, padx=2, pady=(0, 10))
    intro_row = tk.Frame(intro.content, bg=BG)
    intro_row.pack(fill=tk.X, padx=14, pady=12)
    tk.Label(intro_row, text="СЕРВИСНЫЕ РАЗДЕЛЫ", bg=BG, fg=TEXT,
             font=head(12), anchor="w").pack(anchor="w")
    tk.Label(intro_row,
             text="Единое место для профиля, настроек программы и сведений "
                  "о сборке. Хаб вернётся по «← Назад».",
             bg=BG, fg=MUTED, font=text(9), anchor="w",
             justify="left", wraplength=720).pack(anchor="w", pady=(2, 0))

    page.tiles = {}
    specs = (
        ("account", "Аккаунт", "Профиль, лицензия, устройства и баланс "
                               "токенов", "user", "pink"),
        ("settings", "Настройки", "Общие, внешний вид, AI, обновления и "
                                  "сеть — с применением на лету",
         "settings", "violet"),
        ("about", "О программе", "Состояние сборки, что нового, компоненты, "
                                 "диагностика и горячие клавиши",
         "info", "cyan"),
    )
    for key, title, subtitle, icon, hue in specs:
        tile = ServiceTile(area.content, title=title, subtitle=subtitle,
                           icon=icon, hue=hue,
                           command=lambda k=key: on_open(k))
        tile.pack(fill=tk.X, padx=2, pady=4)
        page.tiles[key] = tile
    page.add_action("ГОТОВО", page._back, side="right")
    page.set_hint("Эти разделы раньше открывались отдельными иконками на хабе")
    return page


__all__ = [
    "HUD", "BG", "PANEL", "PANEL2", "BORDER", "TEXT", "MUTED", "DIM",
    "CYAN", "MAGENTA", "LIME", "AMBER", "RED",
    "mono", "text", "head", "mix", "tint",
    "desktop_dir", "open_path", "open_url", "human_size", "plural",
    "PageHost", "ScrollArea", "HudTabs", "HudSideNav", "HudPage", "HudCard",
    "HudToggle", "info_row", "bullet", "divider",
    "show_text_dialog", "show_hotkeys_dialog",
    "ServiceTile", "build_service_page",
]
