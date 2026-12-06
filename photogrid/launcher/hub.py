"""Общее меню: после входа пользователь выбирает приложение.

HubScreen.run() возвращает: "photo" — запускать приложение «Фото» (меню
на время прячется в том же окне), "logout" — пользователь вышел из аккаунта,
None — окно закрыли, ("action", имя) — служебное действие (личный кабинет,
настройки, «О программе», админка, обновление) нужно выполнить вызывающему
коду, не открывая окна редактора.

Модули Word, «КП», «Договор», «Мероприятия» и «AI-ассистент» открываются
каждый в своём Toplevel поверх меню; меню остаётся на экране и продолжает
работать после закрытия окна модуля.

Вёрстка карточек не использует жёсткие смещения: каждый следующий блок
(иконка → заголовок → подзаголовок → кнопка) ставится по фактическому
``Canvas.bbox`` предыдущего. Поэтому подзаголовок любой длины раздвигает
карточку, а не наезжает на соседние элементы. Размер окна, карточек, шрифтов
и радиусов считается от фактического DPI (``winfo_fpixels('1i') / 96``), а
карточки раскладываются сеткой в один или два ряда.
"""
import queue
import sys
import threading
import time
import tkinter as tk

from PIL import ImageTk

from .. import anim, branding, icons, updater
from ..account import gate
from ..config import Config
from ..theme import apply_theme, get_palette, system_font_family
from ..toast import ToastManager
from ..ui_widgets import Tooltip, _blend_hex, rounded_rect
from ..window_chrome import schedule_dark_titlebar, ui_scale
from .backdrop import NeonBackdrop
from .registry import MODULES
from .word_panel import WordPanel

# Опорные размеры при 96 dpi (100 %). Фактические — HubScreen.W / HubScreen.H.
BASE_W, BASE_H = 960, 620
W, H = BASE_W, BASE_H            # совместимость со старым кодом

HEADER_BOTTOM = 184              # нижняя граница шапки «Что запустим?»
FOOTER_H = 40                    # место под строку версии
CARD_MAX_W = 340
CARD_GAP = 28
SIDE_MARGIN = 56

# Ряд служебных иконок в нижней строке (опорные размеры при 96 dpi).
ACTION_SIZE = 30                 # сторона кнопки
ACTION_GAP = 8                   # зазор между кнопками
ACTION_MARGIN = 24               # отступ от правого края окна

# Проверка обновлений при показе меню: сам запрос идёт в отдельном потоке,
# поэтому таймаут не задерживает интерфейс. 10 с — с запасом на медленную сеть.
UPDATE_CHECK_TIMEOUT = 10

# Повторные проверки: раз в 15 минут и при возврате фокуса в окно, но не чаще
# раза в 2 минуты (иначе переключение между окном модуля и хабом дёргало бы
# сеть на каждый клик).
UPDATE_INTERVAL_MS = 15 * 60 * 1000
FOCUS_MIN_INTERVAL = 120.0        # секунд
UPDATE_POLL_MS = 80               # как часто главный поток забирает результат
UPDATE_STALE_EXTRA = 5.0          # запас к таймауту, прежде чем бросить проверку


def _grid_shape(n):
    """(ряды, колонки) для n карточек: 1–2 — один ряд, 3–6 — два ряда."""
    n = max(1, int(n))
    if n <= 2:
        return 1, n
    return 2, (n + 1) // 2


class _CardMetrics:
    """Размеры, отступы и шрифты карточки при текущем масштабе интерфейса."""

    def __init__(self, scale):
        s = self.s = float(scale)

        def px(value):
            return int(round(value * s))

        self.pad_x = px(20)
        self.pad_top = px(26)
        self.pad_bottom = px(18)
        self.gap_icon = px(10)
        self.gap_title = px(4)
        self.gap_button = px(12)
        self.icon = px(54)
        self.icon_box = self.icon + 2 * icons.neon_pad(self.icon)
        self.title_px = max(11, px(26))
        self.sub_px = max(8, px(12))
        self.button_px = max(8, px(12))
        self.button_w = px(124)
        self.button_h = px(30)
        self.radius = px(22)
        self.family = system_font_family()

    def title_font(self):
        return (self.family, -self.title_px, "bold")

    def sub_font(self):
        return (self.family, -self.sub_px)

    def button_font(self):
        return (self.family, -self.button_px, "bold")


def _draw_content(cv, metrics, module, cx, top, width, *, tag, title_fill,
                  subtitle_fill, icon_color, glow):
    """Рисует иконку, заголовок и подзаголовок строго сверху вниз.

    Возвращает y, с которого начинается блок кнопки. Позиция каждого
    следующего блока считается от ``cv.bbox`` уже созданного элемента, поэтому
    текст в 1–4 строки не пересекается с соседями.
    """
    inner = max(40, int(width) - 2 * metrics.pad_x)
    y = top + metrics.pad_top

    item = icons.draw_neon(cv, module.icon, cx, y + metrics.icon_box // 2,
                           size=metrics.icon, color=icon_color, glow=glow,
                           tags=tag)
    box = cv.bbox(item)
    y = (box[3] if box else y + metrics.icon_box) + metrics.gap_icon

    item = cv.create_text(cx, y, text=module.title, width=inner,
                          fill=title_fill, font=metrics.title_font(),
                          justify="center", anchor="n", tags=tag)
    box = cv.bbox(item)
    y = (box[3] if box else y + metrics.title_px) + metrics.gap_title

    if module.subtitle:
        item = cv.create_text(cx, y, text=module.subtitle, width=inner,
                              fill=subtitle_fill, font=metrics.sub_font(),
                              justify="center", anchor="n", tags=tag)
        box = cv.bbox(item)
        y = (box[3] if box else y + metrics.sub_px) + metrics.gap_button
    else:
        y += metrics.gap_button
    return y


def _measure_content(cv, metrics, module, width):
    """Высота содержимого карточки (без фона) по фактическим bbox элементов.

    Цвета здесь не важны: элементы сразу удаляются — замеряем только габариты
    (поэтому временные заливки не участвуют в оформлении и не зависят от темы).
    """
    tag = f"_measure_{module.id}"
    try:
        cv.delete(tag)
        button_top = _draw_content(cv, metrics, module, int(width) // 2, 0,
                                   width, tag=tag, title_fill="#ffffff",
                                   subtitle_fill="#ffffff",
                                   icon_color="#ffffff", glow=0.8)
        return button_top + metrics.button_h + metrics.pad_bottom
    finally:
        cv.delete(tag)


def _log_panel_error(title, exc):
    """Печатает ошибку панели в stderr, не прерывая работу меню."""
    import traceback
    print(f"[hub] панель «{title}» не открылась: {exc!r}", file=sys.stderr)
    traceback.print_exc()


def _module_missing(root, title, exc):
    """Сообщает, что модуль ещё не собран (например, собран не полностью)."""
    _log_panel_error(title, exc)
    try:
        from tkinter import messagebox
        messagebox.showinfo(title,
                            "Раздел пока недоступен в этой сборке.\n\n"
                            f"Подробности: {exc}", parent=root)
    except Exception:
        pass


class _ModuleCard:
    """Карточка модуля. Рисуется прямо на общем холсте меню (а не отдельным
    виджетом), поэтому вокруг неё видно неоновый фон, а не прямоугольник."""
    CW, CH = CARD_MAX_W, 290        # опорные размеры при 100 %

    def __init__(self, cv, p, module, metrics, width, height, cx, cy,
                 on_click, index=0):
        self.cv, self.p, self.module, self.on_click = cv, p, module, on_click
        self.metrics = metrics
        self.CW, self.CH = int(width), int(height)
        self.x0 = int(cx - self.CW / 2)
        self.y0 = int(cy - self.CH / 2)
        self.tag = f"card_{module.id}"
        self.cursor = "hand2" if module.available else "arrow"
        # оттенок карточки берём из палитры темы: в светлой теме неоновые
        # цвета заменяются затемнёнными, иначе на белом они не читаются
        self.hue = ((p.get("neon") or {}).get(module.hue)
                    or icons.NEON.get(module.hue, p["accent"]))
        self._hv, self._rv, self._fl = 0.0, 0.0, 1.0
        self._closed = False
        self._hidden = False          # карточка спрятана за открытой панелью
        self.content_h = _measure_content(cv, metrics, module, self.CW)
        cv.tag_bind(self.tag, "<Enter>", self._enter)
        cv.tag_bind(self.tag, "<Leave>", self._leave)
        cv.tag_bind(self.tag, "<Button-1>", self._click)
        anim.get(cv).animate(520, self._reveal, delay_ms=140 + 120 * index,
                             easing=anim.ease_out_cubic, key=(id(self), "rv"))

    def _root(self):                      # tween_attr ждёт у «виджета» метод _root()
        return self.cv._root()

    def _enter(self, e=None):
        try:
            self.cv.configure(cursor=self.cursor)
        except tk.TclError:
            return
        anim.tween_attr(self, "_hv", 1.0, 170, redraw=self._redraw)

    def _leave(self, e=None):
        try:
            self.cv.configure(cursor="")
        except tk.TclError:
            return
        anim.tween_attr(self, "_hv", 0.0, 240, redraw=self._redraw)

    def _reveal(self, t):
        self._rv = t
        self._redraw()

    def _click(self, e=None):
        if not self.module.available or self._closed:
            return
        if anim.effects_enabled():
            pts = ((0, 0.2), (0.25, 1.4), (0.5, 0.6), (1, 1.0))

            def upd(t):
                for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
                    if t <= t1:
                        self._fl = v0 + (v1 - v0) * (t - t0) / (t1 - t0)
                        break
                self._redraw()
            anim.get(self.cv).animate(300, upd, easing=anim.linear, key=(id(self), "fl"),
                                      on_done=lambda: (setattr(self, "_fl", 1.0), self._redraw()))
        self.cv.after(120, lambda: None if self._closed else self.on_click())

    def close(self):
        self._closed = True
        a = anim.get(self.cv)
        for k in ("rv", "fl", "_hv"):
            a.cancel((id(self), k))

    def _redraw(self):
        if self._closed or self._hidden:
            return
        cv, tag = self.cv, self.tag
        try:
            cv.delete(tag)
        except tk.TclError:
            return
        p, m, mt = self.p, self.module, self.metrics
        hv, rv = self._hv, self._rv
        ok = m.available
        ox, oy = self.x0, self.y0
        dy = oy + (1 - rv) * 22 * mt.s - 6 * hv * mt.s * (1 if ok else 0)
        cx = ox + self.CW // 2
        fade = lambda c: _blend_hex(c, p["bg"], rv)
        glow = round(min(1.4, (0.45 + 0.7 * hv) * self._fl * (1 if ok else 0.25)) * 4) / 4.0

        # содержимое центрируем по вертикали внутри общей высоты карточки
        top = dy + max(0, (self.CH - self.content_h) // 2)
        button_top = _draw_content(
            cv, mt, m, cx, top, self.CW, tag=tag,
            title_fill=fade(p["text"] if ok else p["text_dim"]),
            subtitle_fill=fade(p["text_dim"]),
            icon_color=self.hue if ok else p["text_faint"], glow=glow)

        if ok:
            # подложка кнопки почти прозрачная в обеих темах: на 20 % цветной
            # заливки контраст подписи падал до 4,1:1 (синий Word), а нужно
            # ≥ 4,5:1. Наведение показывает рамка и свечение, а не заливка.
            col = _blend_hex(self.hue, p["surface"],
                             0.06 if p.get("scheme") == "light" else 0.12)
            rounded_rect(cv, cx - mt.button_w // 2, button_top,
                         cx + mt.button_w // 2, button_top + mt.button_h,
                         radius=mt.button_h // 2, fill=fade(col), outline="",
                         tags=tag)
            cv.create_text(cx, button_top + mt.button_h // 2, text="Открыть  →",
                           fill=fade(self.hue), font=mt.button_font(), tags=tag)
        else:
            cv.create_text(cx, button_top + mt.button_h // 2, text="Только в Windows",
                           fill=fade((p.get("neon") or {}).get("orange")
                                     or icons.NEON["orange"]),
                           font=mt.button_font(), tags=tag)

        # фон создаём последним (чтобы он не перекрыл текст) и опускаем под него
        bg = rounded_rect(cv, ox + 4, dy + 10, ox + self.CW - 4, dy + self.CH - 4,
                          radius=mt.radius,
                          fill=fade(_blend_hex(p["surface_hi"], p["surface"], hv * 0.7)),
                          outline=fade(_blend_hex(self.hue, p["border"],
                                                  0.65 * hv if ok else 0)),
                          width=1 + int(hv * 1.2), tags=tag)
        items = cv.find_withtag(tag)
        if items and items[0] != bg:
            cv.tag_lower(bg, items[0])


class _ServiceButton(tk.Canvas):
    """Иконка-кнопка служебного действия в нижней строке меню.

    Стиль повторяет кнопки рельса редактора: неоновая иконка ``icons.draw_neon``
    и мягкая подложка, проявляющаяся при наведении. Тултип показывает подпись,
    поэтому ряд остаётся компактным и не спорит с карточками приложения.
    """

    def __init__(self, master, palette, kind, size, hue, command, tooltip,
                 badge=False, row_bg=None):
        # row_bg — цвет фона в этой точке холста: кнопка-холст непрозрачна,
        # поэтому в светлой теме её заливка должна совпадать с градиентом,
        # иначе вокруг иконки виден светлый квадрат
        self.row_bg = row_bg or palette["bg"]
        super().__init__(master, width=size, height=size, bg=self.row_bg,
                         highlightthickness=0, bd=0, cursor="hand2", takefocus=0)
        self.palette = palette
        self.size = int(size)
        self.kind = kind
        self.hue = hue
        self.command = command
        self.tooltip = tooltip          # текст подсказки (для проверок и отладки)
        self.badge = bool(badge)        # точка «есть обновление»
        self._hv = 0.0                 # плавное наведение 0..1
        self._pressed = False

        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        if tooltip:
            Tooltip(self, tooltip, palette)
        self._redraw()

    def _on_enter(self, _event=None):
        anim.tween_attr(self, "_hv", 1.0, duration=140, redraw=self._redraw)

    def _on_leave(self, _event=None):
        self._pressed = False
        anim.tween_attr(self, "_hv", 0.0, duration=180, redraw=self._redraw)

    def _on_press(self, _event=None):
        self._pressed = True
        self._redraw()
        # действие запускаем по нажатию: так работает и обычный клик, и
        # программный event_generate("<Button-1>") в тестах
        self.invoke()
        try:
            self.after(140, self._reset_press)   # подсветка не залипает
        except tk.TclError:
            pass

    def _reset_press(self):
        self._pressed = False
        self._redraw()

    def _on_release(self, _event=None):
        self._pressed = False
        self._redraw()

    def invoke(self):
        """Программный клик — так же, как у обычной tk.Button."""
        if self.command is not None:
            return self.command()
        return None

    def _redraw(self):
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        p, s, hv = self.palette, self.size, self._hv
        try:
            self.delete("all")
        except tk.TclError:
            return

        if hv > 0.01 or self._pressed:
            k = 1.0 if self._pressed else hv
            rounded_rect(self, 2, 2, s - 2, s - 2,
                         radius=max(6, int(round(s * 0.30))),
                         fill=_blend_hex(p["surface_hi"], self.row_bg, 0.75 * k),
                         outline=_blend_hex(self.hue, self.row_bg, 0.45 * hv),
                         width=1)
            # угловые скобки HUD: видны только при наведении/нажатии
            length = max(2, int(round(s * 0.16)))
            color = _blend_hex(self.hue, self.row_bg, 0.75 * k)
            for cx, cy, dx, dy in ((3, 3, 1, 1), (s - 3, 3, -1, 1),
                                   (3, s - 3, 1, -1), (s - 3, s - 3, -1, -1)):
                self.create_line(cx, cy, cx + dx * length, cy,
                                 fill=color, tags="corner")
                self.create_line(cx, cy, cx, cy + dy * length,
                                 fill=color, tags="corner")

        # свечение квантуем: кэш иконок не должен расти на каждом кадре
        glow = round((0.55 + 0.45 * hv) * 4) / 4.0
        icons.draw_neon(self, self.kind, s / 2, s / 2,
                        size=max(12, int(round(s * 0.52))),
                        color=self.hue, glow=glow)

        # Точка-подсветка: «Обновление» видно, даже когда иконка не в фокусе.
        if self.badge:
            r = max(2, int(round(s * 0.075)))
            x, y = s - r - 2, r + 2
            self.create_oval(x - r, y - r, x + r, y + r,
                             fill=self.hue, outline=self.row_bg, width=1)


class HubScreen:
    def __init__(self, root, session=None):
        self.root, self.session = root, session
        # тема хаба — из конфига; переключатель в шапке меняет её на лету
        self.theme = self._config_theme()
        self.p = p = get_palette(self.theme)
        self.result = None
        self.action = None             # имя служебного действия (или None)
        self.action_buttons = {}       # имя действия -> _ServiceButton
        self._busy = False             # окно действия уже открыто — меню не кликается
        self._done = tk.BooleanVar(value=False)
        self._finished = False         # меню окончательно закрыто
        self._exit_requested = False   # выход после установки обновления
        self._closed = False
        self._hub_withdrawn = False    # меню спрятано, пока открыт модуль
        self._panel = None             # последняя открытая панель (совместимость)
        self._panel_window = None      # её окно Toplevel
        self.module_windows = {}       # id модуля -> Toplevel с панелью
        self._service_host = None      # мини-хост для страниц «Сервис» (лениво)
        self._saved_geometry = None    # позиция меню до запуска редактора
        self.cards = []
        self.toasts = ToastManager(root, p)
        self.btn_theme = None          # переключатель темы в шапке
        self.btn_logout = None         # кнопка «Выйти» (только с сессией)
        self.backdrop = None
        self._theme_built = False      # _build() уже вызывался
        self._cancel_titlebar = lambda: None
        # обновление: None — иконки нет; словарь analyze() — иконка с подсветкой
        self._update_info = None
        self._update_checking = False  # запрос уже в полёте
        self._update_gen = 0           # поколение проверки (защита от старых ответов)
        self._update_queue = queue.Queue()
        self._update_timer_job = None  # периодический after
        self._update_poll_job = None   # опрос очереди в главном потоке
        self._last_update_check = 0.0  # time.monotonic() последней проверки
        self._update_started_at = 0.0
        self._focus_bind_id = None     # id привязки <FocusIn>
        self._deferred_update_toast = None   # тост, отложенный до показа хаба

        root.title(branding.APP_NAME)
        root.configure(bg=p["bg"])
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", self._close)

        self.frame = tk.Frame(root, bg=p["bg"])
        self.frame.pack(fill=tk.BOTH, expand=True)
        self.cv = tk.Canvas(self.frame, width=BASE_W, height=BASE_H,
                            bg=p["bg"], highlightthickness=0)
        self.cv.pack()

        # размеры окна и карточек зависят от DPI и числа модулей
        layout = self._fit_window()
        self.s = layout["scale"]
        self.mt = layout["metrics"]
        self.W, self.H = layout["w"], layout["h"]
        self._rows, self._cols = layout["rows"], layout["cols"]
        self._gap, self._cw, self._ch = layout["gap"], layout["cw"], layout["ch"]

        self.cv.configure(width=self.W, height=self.H)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry(f"{self.W}x{self.H}+{max(0, (sw - self.W) // 2)}"
                      f"+{max(0, (sh - self.H) // 3)}")

        # палитра, фон, карточки и иконки — одним проходом
        self._render_theme(self.theme)
        self._bind_focus()
        # проверка манифеста — сразу при открытии и далее по таймеру/фокусу
        self._schedule_update_timer()
        self._start_update_check(force=True, reason="start")
        self._track("hub_open")

    # --------------------------------------------------------------- тема
    @staticmethod
    def _config_theme():
        """Тема из конфига; повреждённый конфиг не должен ломать хаб."""
        try:
            return "light" if Config()["theme"] == "light" else "dark"
        except Exception:
            return "dark"

    def _hue(self, name):
        """Оттенок иконки из палитры темы (с запасным icons.NEON)."""
        return ((self.p.get("neon") or {}).get(name)
                or icons.NEON.get(name) or self.p["accent"])

    def _font(self, pt, weight=None):
        """Шрифт в пикселях от масштаба интерфейса (как в _build)."""
        size = max(7, int(round(pt * 96 / 72 * self.s)))
        family = system_font_family()
        return (family, -size) if weight is None else (family, -size, weight)

    def _backdrop_color_at(self, y):
        """Цвет фона витрины на высоте ``y`` — тот же градиент, что у backdrop.

        Кнопки-иконки — непрозрачные Tk-Canvas; чтобы их квадрат не выделялся
        на градиенте (особенно заметно в светлой теме), заливку подбираем по
        этой же формуле градиента.
        """
        bottom = _blend_hex(self.p["bg"], self.p["border"],
                            0.70 if self.p.get("scheme") != "light" else 0.55)
        t = max(0.0, min(1.0, float(y) / max(1, self.H - 1)))
        return _blend_hex(bottom, self.p["bg"], t)

    def _destroy_header_widgets(self):
        """Убирает кнопки шапки перед перерисовкой темы (без утечки виджетов)."""
        for attr in ("btn_logout", "btn_theme"):
            widget = getattr(self, attr, None)
            if widget is not None:
                try:
                    widget.destroy()
                except tk.TclError:
                    pass
            setattr(self, attr, None)

    def _render_theme(self, name, *, force=False):
        """Применяет тему и перерисовывает хаб целиком, без перезапуска.

        Размер окна и его позиция сохраняются: сетка карточек от темы не
        зависит. Состояние (``_update_info``, окна модулей, тосты) не
        сбрасывается — пересоздаются только виджеты шапки, ряд иконок и
        карточки. Возвращает True, если что-то перерисовали.
        """
        if self._closed or self._finished:
            return False
        name = "light" if str(name).lower() == "light" else "dark"
        if self._theme_built and name == self.theme and not force:
            return False
        try:
            geometry = self.root.geometry()
        except tk.TclError:
            geometry = None

        self.theme = name
        self.p = p = get_palette(name)
        apply_theme(self.root, name)
        try:
            self.root.configure(bg=p["bg"])
            self.frame.configure(bg=p["bg"])
            self.cv.configure(bg=p["bg"], width=self.W, height=self.H)
        except tk.TclError:
            return False

        # старые анимации и виджеты — вон; холст начинаем с чистого листа
        self._clear_actions()
        for card in self.cards:
            card.close()
        self.cards = []
        self._destroy_header_widgets()
        try:
            self.cv.delete("all")
        except tk.TclError:
            return False
        if self.backdrop is not None:
            self.backdrop.stop()
        self.backdrop = NeonBackdrop(self.cv, self.W, self.H, p)
        if anim.effects_enabled():
            self.backdrop.start()

        # тосты, созданные после переключения, должны быть в новой палитре
        try:
            self.toasts.palette = p
        except Exception:
            pass

        self._build()
        # системный титул: светлый для светлой темы, тёмный для тёмной
        try:
            self._cancel_titlebar()
        except Exception:
            pass
        self._cancel_titlebar = schedule_dark_titlebar(
            self.root, dark=(name == "dark"), caption_color=p["bg"],
            text_color=p["text"], border_color=p["border"])

        if geometry:
            # до первого показа WM может отдать «1x1+…» — такую геометрию
            # восстанавливать нельзя, иначе окно останется точкой
            try:
                size = geometry.split("+", 1)[0]
                gw, gh = (int(v) for v in size.split("x"))
            except (ValueError, TypeError):
                gw = gh = 0
            if gw > 1 and gh > 1:
                try:
                    self.root.geometry(geometry)
                except tk.TclError:
                    pass
        self._theme_built = True
        return True


    # ---------------------------------------------------------- размеры/сетка
    def _fit_window(self):
        """Подбирает масштаб, ширину карточек и размер окна под DPI и модули.

        Все размеры заданы в «опорных» пикселях при 96 dpi и умножаются на
        масштаб. Если окно не влезает в экран (например, 150 % на небольшом
        мониторе), масштаб уменьшается и замер повторяется — так вёрстка не
        вылезает за пределы W x H и не разъезжается.
        """
        n = max(1, len(MODULES))
        rows, cols = _grid_shape(n)
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        max_w, max_h = screen_w * 0.94, screen_h * 0.90
        s = max(0.6, min(3.0, ui_scale(self.root)))

        def calc(scale):
            metrics = _CardMetrics(scale)
            width = int(round(BASE_W * scale))
            gap = int(round(CARD_GAP * scale))
            margin = int(round(SIDE_MARGIN * scale))
            avail = max(120, width - 2 * margin)
            card_w = int(min(round(CARD_MAX_W * scale),
                             (avail - (cols - 1) * gap) / cols))
            card_w = max(80, card_w)
            card_h = max(_measure_content(self.cv, metrics, m, card_w)
                         for m in MODULES)
            card_h += int(round(8 * scale))   # запас на округление шрифта
            top = int(round(HEADER_BOTTOM * scale))
            footer = int(round(FOOTER_H * scale))
            need_h = top + rows * card_h + (rows - 1) * gap + footer
            height = max(int(round(BASE_H * scale)), need_h)
            return {"scale": scale, "metrics": metrics, "w": width,
                    "h": height, "rows": rows, "cols": cols, "gap": gap,
                    "cw": card_w, "ch": card_h}

        for _ in range(8):
            layout = calc(s)
            if layout["w"] <= max_w and layout["h"] <= max_h:
                return layout
            s = max(0.5, s * min(max_w / layout["w"], max_h / layout["h"]) * 0.98)
            if s <= 0.5:
                break
        return calc(s)

    def run(self):
        """Показывает меню и ждёт выбора, закрытия или служебного действия.

        Окно и все виджеты созданы в __init__ и переживают служебные действия:
        после диалога app.py вызывает resume(), а затем снова run() — это то же
        самое меню, без пересоздания и повторного запуска анимаций.
        """
        if self._finished:
            return self.result
        if self._exit_requested:
            return None
        self.root.wait_variable(self._done)
        return self.result

    def suspend(self):
        """Прячет меню, не разрушая его, пока работает редактор фото.

        Окно Tk и все виджеты остаются в памяти, поэтому возврат из редактора
        не пересоздаёт меню и не запускает анимации заново. Запоминаем позицию
        и размер — редактор меняет их под себя, а resume() вернёт прежние.
        """
        if self._finished:
            return False
        try:
            if not self.frame.winfo_exists():
                return False
        except tk.TclError:
            return False
        try:
            self._saved_geometry = self.root.geometry()
        except tk.TclError:
            self._saved_geometry = None
        try:
            self.frame.pack_forget()
        except tk.TclError:
            return False
        try:
            self.root.unbind("<Escape>")
        except tk.TclError:
            pass
        # следующий run() должен снова ждать, а не сразу вернуть "photo"
        self._done.set(False)
        return True

    def resume(self):
        """Возвращает управление в то же окно меню после диалога или редактора.

        Не пересоздаёт меню: позиция окна, карточки, фон и уже проигранные
        анимации остаются как были. Сбрасываются только «занято» и результат
        прошлого действия. Если в «Настройках» сменили тему — хаб
        перерисовывается здесь же, без перезапуска. False — меню успели
        закрыть, работать дальше нельзя.
        """
        if self._finished:
            return False
        try:
            if not self.frame.winfo_exists():
                return False
        except tk.TclError:
            return False

        if self._exit_requested:
            # установщик обновления уже стартовал: меню больше не показываем
            return False

        self._busy = False
        self.action = None
        self.result = None
        # следующий run() должен снова ждать, а не сразу вернуть старый результат
        self._done.set(False)

        # редактор мог распаковать/изменить корневое окно — возвращаем меню
        try:
            if not self.frame.winfo_manager():
                self.frame.pack(fill=tk.BOTH, expand=True)
            self.cv.configure(width=self.W, height=self.H)
            self.root.title(branding.APP_NAME)
            # тему могли переключить в «Настройках», пока меню было скрыто
            theme = self._config_theme()
            if theme != self.theme:
                self._render_theme(theme)
            else:
                self.root.configure(bg=self.p["bg"])
                apply_theme(self.root, self.theme)
            theme = self.theme       # после перерисовки тема та же
            # редактор ставил minsize 1120×720 — иначе меню 960×620 не вернётся
            self.root.minsize(1, 1)
            self.root.resizable(False, False)
            if self._saved_geometry:
                # вернулись из редактора — восстанавливаем прежний размер/позицию
                self.root.geometry(self._saved_geometry)
                self._saved_geometry = None
            # после служебного диалога геометрию не трогаем: меню уже на месте
            self.root.protocol("WM_DELETE_WINDOW", self._close)
            self.root.bind("<Escape>", lambda e: self._escape())
            # титул в тон теме: после редактора мог остаться противоположный
            try:
                self._cancel_titlebar()
            except Exception:
                pass
            self._cancel_titlebar = schedule_dark_titlebar(
                self.root, dark=(theme == "dark"),
                caption_color=self.p["bg"], text_color=self.p["text"],
                border_color=self.p["border"])
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
            self._flush_update_toast()      # хаб виден — отложенный тост уместен
        except tk.TclError:
            pass
        # «при открытии хаба»: повторная проверка, но не чаще двух минут
        self._start_update_check(force=False, reason="resume")
        return True

    # ------------------------------------------------------- проверка обновлений
    def _manifest_url(self):
        """URL манифеста: сохранённый в настройках или адрес по умолчанию."""
        try:
            cfg = Config()
            url = (cfg.data.get("updates") or {}).get("manifest_url") or ""
        except Exception:
            url = ""
        if not url or "example.com" in url or "USER/REPO" in url:
            url = updater.DEFAULT_MANIFEST_URL
        return url

    def _fetch_update_info(self):
        """Блокирующая проверка (вызывается только из фонового потока).

        Ошибки здесь не глотаются молча: поток-работник ловит их и передаёт в
        главный поток, где они уходят в журнал через ``track``, а интерфейс
        просто остаётся с прежним состоянием.
        """
        manifest = updater.fetch_manifest(
            self._manifest_url(), timeout=UPDATE_CHECK_TIMEOUT)
        info = updater.analyze(manifest)
        return info if info.get("available") else None

    def _bind_focus(self):
        """Проверка при получении окном фокуса (с защитой от частых вызовов)."""
        try:
            self._focus_bind_id = self.root.bind("<FocusIn>", self._on_focus,
                                                 add="+")
        except tk.TclError:
            self._focus_bind_id = None

    def _on_focus(self, _event=None):
        """<FocusIn> окна или любого его виджета — повод проверить обновление.

        Частые переключения фокуса (окно модуля ↔ хаб) не должны дёргать сеть:
        сама проверка отсекается по времени в ``_start_update_check``.
        """
        if self._closed or self._finished or self._busy:
            return
        if getattr(self, "_hub_withdrawn", False):
            return
        self._flush_update_toast()      # хаб снова на экране — показать отложенное
        self._start_update_check(force=False, reason="focus")

    def _schedule_update_timer(self):
        """Ставит периодическую проверку (каждые 15 минут)."""
        if self._closed or self._finished:
            return
        try:
            self._update_timer_job = self.root.after(
                UPDATE_INTERVAL_MS, self._periodic_update_check)
        except (tk.TclError, RuntimeError):
            self._update_timer_job = None

    def _periodic_update_check(self):
        """Сработал таймер: проверяем и сразу планируем следующий."""
        self._update_timer_job = None
        if self._closed or self._finished:
            return
        self._start_update_check(force=True, reason="timer")
        self._schedule_update_timer()

    def _arm_update_poll(self, delay=UPDATE_POLL_MS):
        if self._closed or self._finished:
            return
        try:
            self._update_poll_job = self.root.after(
                delay, self._poll_update_check)
        except (tk.TclError, RuntimeError):
            self._update_poll_job = None

    def _start_update_check(self, *, force=False, reason="manual"):
        """Запускает проверку манифеста в фоне.

        ``force=False`` — это фокус/открытие хаба: если с прошлой проверки
        прошло меньше :data:`FOCUS_MIN_INTERVAL`, ничего не делаем. Поток не
        трогает Tk: результат кладётся в очередь, а главный поток забирает его
        коротким опросом ``after`` — работает и под mainloop, и в тестах, где
        крутится только ``update()``. Возвращает True, если проверка началась.
        """
        if self._closed or self._finished:
            return False
        if self._update_checking:
            return False
        now = time.monotonic()
        if not force and (now - self._last_update_check) < FOCUS_MIN_INTERVAL:
            return False
        self._last_update_check = now
        self._update_started_at = now
        self._update_checking = True
        self._update_gen += 1
        gen = self._update_gen

        def worker():
            result, error = None, None
            try:
                result = self._fetch_update_info()
            except Exception as exc:          # сеть, таймаут, битый манифест
                error = exc
            # очередь потокобезопасна; Tk из фонового потока не трогаем
            try:
                self._update_queue.put((gen, result, error))
            except Exception:
                pass

        threading.Thread(target=worker, name="hub-update-check",
                         daemon=True).start()
        self._track("update_check", reason=reason)
        self._arm_update_poll()
        return True

    def _poll_update_check(self):
        """Забирает результат фоновой проверки в главном потоке Tk."""
        self._update_poll_job = None
        if self._closed or self._finished:
            return
        try:
            gen, result, error = self._update_queue.get_nowait()
        except queue.Empty:
            # поток мог зависнуть дольше таймаута — не ждём его вечно
            elapsed = time.monotonic() - self._update_started_at
            if elapsed > UPDATE_CHECK_TIMEOUT + UPDATE_STALE_EXTRA:
                self._update_checking = False
                self._track("update_check_timeout",
                            seconds=round(elapsed, 1))
                return
            self._arm_update_poll()
            return
        if gen != self._update_gen:
            # ответ предыдущей (уже брошенной) проверки — игнорируем
            self._arm_update_poll()
            return
        self._update_checking = False
        if error is not None:
            # тихо для пользователя, но с записью в журнал/телеметрию
            self._track("update_check_error",
                        error=f"{type(error).__name__}: {error}"[:120])
            return  # прежняя плашка остаётся: разовая ошибка сети её не снимает
        self._apply_update_info(result)

    def _apply_update_info(self, info):
        """Показывает иконку «Обновление» только при реально новой версии."""
        if self._closed or self._finished:
            return
        new_info = info if info and info.get("available") else None
        was_available = self._update_info is not None
        old_version = (self._update_info or {}).get("remote")
        new_version = (new_info or {}).get("remote")
        self._update_info = new_info
        # диалог обновления берёт данные из signal-шины updater: без этого
        # клик по иконке заново ходил бы в сеть и мог сказать «URL не настроен»
        try:
            updater.set_pending(new_info)
        except Exception:
            pass
        if ((new_info is not None) != was_available
                or old_version != new_version):
            # ряд иконок/подпись версии могли измениться — пересобираем его
            self._build_actions()
        if new_info is not None:
            version = new_version or ""
            self._track("update_available", version=version)
            self._announce_update(version)

    def _announce_update(self, version):
        """Тост «Вышла <версия>» — один раз на версию, без модальных окон.

        Показанная версия запоминается в конфиге (``update_seen_version``),
        поэтому после перезапуска уведомление не повторяется. Ошибка записи
        конфига не мешает показу и наоборот.
        """
        if not version:
            return
        config = None
        try:
            config = Config()
            if config.get("update_seen_version") == version:
                return
        except Exception:
            config = None
        if config is not None:
            try:
                config["update_seen_version"] = version
                config.save()
            except Exception:
                pass
        # тост показываем только когда хаб на экране: если открыт модуль в
        # отдельном Toplevel, корень скрыт и тост был бы невидим. Тогда
        # запоминаем версию и показавем уведомление при возврате в хаб.
        self._deferred_update_toast = version
        if not self._flush_update_toast():
            try:
                self.root.after_idle(self._flush_update_toast)
            except (tk.TclError, RuntimeError):
                pass

    def _hub_visible(self):
        """True, если окно хаба не скрыто под окном модуля/редактора."""
        if self._closed or self._finished or getattr(self, "_hub_withdrawn", False):
            return False
        try:
            return self.root.state() != "withdrawn"
        except tk.TclError:
            return False

    def _flush_update_toast(self):
        """Показывает отложенный тост «Вышла <версия>», если хаб виден."""
        version = self._deferred_update_toast
        if not version or not self._hub_visible():
            return False
        self._deferred_update_toast = None
        try:
            self.toasts.show(f"Вышла {version}", kind="info", duration=5200)
            self._track("update_toast", version=version)
        except Exception as exc:              # окно уже закрывается — не падаем
            print(f"[hub] тост об обновлении не показан: {exc!r}")
        return True

    def _track(self, event, **data):
        if self.session is not None:
            try:
                self.session.track(event, **data)
            except Exception:
                pass

    # ---------------------------------------------------------------- отрисовка
    def _build(self):
        p, cv, s = self.p, self.cv, self.s
        font = self._font

        self._logo = ImageTk.PhotoImage(
            icons.logo_pil(max(16, int(round(36 * s))), p["accent"], "P", 1.0))
        cv.create_image(int(56 * s), int(48 * s), image=self._logo, tags="hub")
        cv.create_text(int(94 * s), int(40 * s), text=branding.APP_NAME,
                       anchor="w", fill=p["text"], font=font(16, "bold"), tags="hub")
        cv.create_text(int(94 * s), int(62 * s), text="Меню приложений",
                       anchor="w", fill=p["text_dim"], font=font(10), tags="hub")

        # Переключатель темы в шапке: солнце — «станет светлее», луна — наоборот.
        # Клик мгновенно перерисовывает хаб и сохраняет выбор в конфиг.
        size = max(24, int(round(30 * s)))
        ty = int(round(50 * s))
        tx = self.W - int(round(20 * s)) - size // 2
        kind = "sun" if self.theme == "dark" else "moon"
        caption = "Светлая тема" if self.theme == "dark" else "Тёмная тема"
        self.btn_theme = _ServiceButton(
            self.frame, p, kind, size,
            self._hue("orange" if self.theme == "dark" else "cyan"),
            self._toggle_theme, f"Тема\n{caption}",
            row_bg=self._backdrop_color_at(ty))
        cv.create_window(tx, ty, window=self.btn_theme, tags="hub")

        s_ = self.session
        self.btn_logout = None
        self.license_item = None
        if s_ is not None:
            days = s_.days_left()
            lic = ("бессрочная лицензия" if days is None and s_.license_active
                   else f"лицензия: осталось {days} дн." if s_.license_active else "лицензия не активна")
            chip = f"{s_.username}  ·  {lic}" + ("  ·  без сети" if s_.offline else "")
            self.btn_logout = tk.Button(
                self.frame, text="Выйти", command=self._logout, bd=0, relief="flat",
                cursor="hand2", bg=p["surface_alt"], fg=p["text"],
                activebackground=p["surface_hi"], activeforeground=p["text"],
                font=font(10), padx=int(round(14 * s)), pady=int(round(6 * s)),
                highlightthickness=0, takefocus=0)
            self.btn_logout.update_idletasks()
            lw = max(1, self.btn_logout.winfo_reqwidth())
            lx = tx - size // 2 - int(round(14 * s)) - lw // 2
            cv.create_window(lx, ty, window=self.btn_logout, tags="hub")
            self.license_item = cv.create_text(
                lx - lw // 2 - int(round(14 * s)), ty, text=chip,
                anchor="e", fill=p["text_dim"], font=font(10), tags="hub")

        cv.create_text(self.W // 2, int(142 * s), text="Что запустим?",
                       fill=p["text"], font=font(30, "bold"), tags="hub")
        cv.create_text(self.W // 2, int(182 * s), text="Выберите приложение",
                       fill=p["text_dim"], font=font(11), tags="hub")
        from ..version import __version__
        self.version_item = cv.create_text(
            self.W // 2, self.H - int(22 * s),
            text=f"версия {__version__}", fill=p["text_faint"],
            font=font(9), tags="hub")

        self._build_actions()
        self._build_cards()
        self.root.bind("<Escape>", lambda e: self._escape())

    def _service_entries(self):
        """Состав ряда иконок: (ключ, иконка, неон, подпись тултипа).

        По плану 10.4 отдельных иконок «аккаунт», «настройки» и «о программе»
        больше нет: они живут внутри страницы «Сервис». В ряду остаются
        «Сервис», «Тема», «Админка» (только администратору) и «Обновление»
        (только когда проверка манифеста нашла новую версию).
        """
        entries = [
            ("service", "apps", "violet",
             "Сервис\nАккаунт, настройки и о программе"),
            ("theme", "theme", "orange", "Тема\nТёмная / светлая"),
        ]
        s_ = self.session
        is_admin = getattr(s_, "is_admin", False) or getattr(s_, "role", "") == "admin"
        if is_admin:
            entries.insert(0, ("admin", "shield", "red",
                               "Админка\nПользователи, ключи, логи, сервер"))
        if self._update_info is not None:
            version = self._update_info.get("remote") or ""
            entries.append(("update", "update", "lime",
                            f"Доступно обновление {version}\n"
                            "Нажмите для установки"))
        return entries

    def _clear_actions(self):
        """Убирает старый ряд иконок перед пересборкой (без утечки виджетов)."""
        for btn in getattr(self, "action_buttons", {}).values():
            try:
                btn.destroy()
            except tk.TclError:
                pass
        self.action_buttons = {}
        try:
            self.cv.delete("hub_actions")
            self.cv.configure(cursor="")   # подпись обновления исчезла — сброс
        except tk.TclError:
            pass

    def _build_actions(self):
        """Ряд служебных иконок в нижней строке, справа от «версия …».

        Координаты считаются от фактического размера окна (W x H) и масштаба,
        поэтому при 100/150 % ряд остаётся в резервной строке FOOTER_H и не
        пересекается ни с карточками, ни с «Выйти»/лицензией в шапке. Если
        есть обновление — слева от иконки появляется подпись «Доступна 1.3.3 —
        что нового»; она ведёт в тот же диалог, что и иконка.

        Сам ряд оформлен как HUD-меню (план 10.5): тонкая рамка, угловые
        скобки и моно-лейбл «СЕРВИС». Подложка непрозрачная и совпадает с
        градиентом витрины — иначе на светлой теме вокруг ряда был бы виден
        прямоугольник.
        """
        self._clear_actions()
        entries = self._service_entries()
        s = self.s
        size = max(24, int(round(ACTION_SIZE * s)))
        gap = max(4, int(round(ACTION_GAP * s)))
        margin = max(8, int(round(ACTION_MARGIN * s)))
        total = len(entries) * size + (len(entries) - 1) * gap
        y = self.H - int(round(FOOTER_H / 2 * s))
        x = self.W - margin - total + size // 2
        icons_left = x - size // 2

        # подпись меню — только если не наезжает на «версия …» по центру
        try:
            from ..screens.ai_hud import font_mono
            label_font = font_mono(8, True)
            import tkinter.font as tkfont
            label_w = tkfont.Font(font=label_font).measure("СЕРВИС")
        except Exception:
            label_font, label_w = ("Consolas", 8, "bold"), 56
        version_box = None
        try:
            if getattr(self, "version_item", None) is not None:
                version_box = self.cv.bbox(self.version_item)
        except tk.TclError:
            version_box = None
        limit = (version_box[2] if version_box else self.W // 2) + \
            int(round(18 * s))
        strip_x0 = icons_left - label_w - int(round(24 * s))
        show_label = strip_x0 > limit
        if not show_label:
            strip_x0 = icons_left - int(round(10 * s))
        strip_y0 = y - size // 2 - max(3, int(round(4 * s)))
        strip_y1 = y + size // 2 + max(3, int(round(4 * s)))
        strip_x1 = self.W - margin + max(4, int(round(6 * s)))
        self._menu_strip_x0 = strip_x0
        self._draw_menu_strip(strip_x0, strip_y0, strip_x1, strip_y1)
        if show_label:
            self.cv.create_text(
                strip_x0 + int(round(10 * s)), y, text="СЕРВИС",
                anchor="w", fill=self.p["text_faint"], font=label_font,
                tags=("hub_actions", "hub_menu_label"))

        for key, kind, hue, tooltip in entries:
            btn = _ServiceButton(
                self.frame, self.p, kind, size, self._hue(hue),
                command=lambda k=key: self._service_action(k),
                tooltip=tooltip, badge=(key == "update"),
                row_bg=self._backdrop_color_at(y))
            self.cv.create_window(x, y, window=btn, tags="hub_actions")
            self.action_buttons[key] = btn
            x += size + gap
        if self._update_info is not None:
            # подпись об обновлении — слева от HUD-рамки, чтобы не лечь на «СЕРВИС»
            self._draw_update_line(
                getattr(self, "_menu_strip_x0", icons_left) - gap, y)

    def _draw_menu_strip(self, x0, y0, x1, y1):
        """Тонкая рамка с угловыми скобками вокруг ряда иконок."""
        try:
            rounded_rect(self.cv, x0, y0, x1, y1,
                         radius=max(4, int(round(8 * self.s))),
                         fill=self._backdrop_color_at((y0 + y1) // 2),
                         outline=self.p["border"], width=1,
                         tags=("hub_actions", "hub_menu_strip"))
            # угловые скобки: короткие яркие штрихи поверх рамки
            length = max(3, int(round(6 * self.s)))
            color = self.p["text_faint"]
            corners = (
                (x0 + 1, y0 + 1, 1, 1), (x1 - 1, y0 + 1, -1, 1),
                (x0 + 1, y1 - 1, 1, -1), (x1 - 1, y1 - 1, -1, -1),
            )
            for cx, cy, dx, dy in corners:
                self.cv.create_line(cx, cy, cx + dx * length, cy,
                                    fill=color, tags=("hub_actions",
                                                      "hub_menu_corner"))
                self.cv.create_line(cx, cy, cx, cy + dy * length,
                                    fill=color, tags=("hub_actions",
                                                      "hub_menu_corner"))
        except tk.TclError:
            pass

    def _draw_update_line(self, x_right, y):
        """Подпись «Доступна <версия> — что нового» слева от иконок.

        Ширина ограничена: подпись не должна наезжать на «версия …» в центре
        нижней строки. Если места совсем нет — показываем короткий вариант,
        при этом бейдж на иконке остаётся в любом случае.
        """
        version = self._update_info.get("remote") or ""
        text = (f"Доступна {version} — что нового" if version
                else "Доступно обновление — что нового")
        try:
            item = self.cv.create_text(
                x_right, y, text=text, anchor="e", fill=self._hue("lime"),
                font=self._font(9, "bold"),
                tags=("hub_actions", "hub_update_line"))
            bbox = self.cv.bbox(item)
            limit = self.W // 2 + int(round(30 * self.s))
            if bbox and bbox[0] < limit:
                self.cv.itemconfigure(item, text="Обновление — что нового")
                bbox = self.cv.bbox(item)
                if bbox and bbox[0] < limit:
                    self.cv.delete(item)
                    return
            self.cv.tag_bind("hub_update_line", "<Button-1>",
                             lambda e: self._service_action("update"))
            self.cv.tag_bind("hub_update_line", "<Enter>",
                             lambda e: self._set_cursor("hand2"))
            self.cv.tag_bind("hub_update_line", "<Leave>",
                             lambda e: self._set_cursor(""))
        except tk.TclError:
            pass

    def _set_cursor(self, cursor):
        try:
            self.cv.configure(cursor=cursor)
        except tk.TclError:
            pass

    def _build_cards(self):
        """Раскладывает карточки сеткой: 1–2 в ряд, 3–6 — в два ряда."""
        n = len(MODULES)
        rows, cols = self._rows, self._cols
        gap, cw, ch = self._gap, self._cw, self._ch
        top = int(round(HEADER_BOTTOM * self.s))
        footer = int(round(FOOTER_H * self.s))
        block_h = rows * ch + (rows - 1) * gap
        start_y = top + max(0, (self.H - footer - top - block_h) // 2)

        for i, m in enumerate(MODULES):
            row, col = divmod(i, cols)
            in_row = min(cols, n - row * cols)
            row_w = in_row * cw + (in_row - 1) * gap
            x = (self.W - row_w) // 2 + col * (cw + gap) + cw // 2
            y = start_y + row * (ch + gap) + ch // 2
            self.cards.append(_ModuleCard(
                self.cv, self.p, m, self.mt, cw, ch, x, y,
                lambda m=m: self._open(m), index=i))

    # ---------------------------------------------------------------- переходы
    def _service_action(self, name):
        """Нажатие служебной иконки.

        «Тема» переключается прямо здесь. «Сервис» открывает страницу-меню
        (внутри неё — аккаунт, настройки и «О программе»), а «Админка» и
        «Обновление» по-прежнему возвращаются наружу как действие
        ``("action", name)``: их окна открывает app.py теми же функциями, что
        и редактор. Страницы сервиса хаб открывает сам через
        ``_open_module_window`` — так же, как КП и Договор: хаб уходит, а
        закрытие страницы возвращает его на место.
        """
        if self._closed or self._busy:
            return
        if name == "theme":
            self._toggle_theme()
            return
        if name == "service":
            self._show_service()
            return
        if name in ("account", "settings", "about"):
            # совместимость: старые кнопки/вызовы открывают страницу напрямую
            self._open_service_page(name)
            return

        self.action = name
        self.result = ("action", name)
        self._busy = True
        self._track("hub_action", name=name)
        # окно меню не разрушаем: диалог откроется поверх него, а app.py
        # после возврата из диалога вызовет resume() и это же меню продолжит
        # работу — без пересоздания и повторных анимаций
        self._done.set(True)

    # ------------------------------------------------------ страницы «Сервис»
    def _page_host(self):
        """Мини-хост для HUD-страниц: конфиг, сессия, задачи, выход.

        Создаётся лениво: гостю, который не открывал сервисные страницы,
        лишняя работа с конфигом не нужна. Хост живёт столько же, сколько
        хаб, и сохраняет конфиг при закрытии.
        """
        host = getattr(self, "_service_host", None)
        if host is None:
            from ..screens.hud_pages import PageHost
            host = PageHost(self.root, self.session,
                            on_exit=self.request_exit_for_update,
                            config=Config())
            self._service_host = host
        return host

    def _show_service(self):
        """Открыть страницу-меню «Сервис» в окне модуля."""
        if self._closed or self._finished:
            return None
        from ..screens.hud_pages import build_service_page
        host = self._page_host()
        return self._open_module_window(
            "service", "Сервис",
            lambda parent: build_service_page(
                parent, host,
                on_open=self._open_service_page,
                on_back=lambda: self._close_module_window("service")),
            *self.MODULE_SIZES["service"])

    def _open_service_page(self, kind):
        """Открыть «Аккаунт», «Настройки» или «О программе» как модуль.

        Если окно «Сервис» уже открыто, оно на время прячется: закрытие
        страницы вернёт его (а закрытие «Сервиса» — хаб). Так сохраняется
        единая навигация «хаб → сервис → страница → назад».
        """
        if self._closed or self._finished:
            return None
        kind = str(kind)
        if kind not in ("account", "settings", "about"):
            return None
        if kind in self.module_windows:
            self._focus_window(self.module_windows[kind])
            return self.module_windows[kind]

        service = self.module_windows.get("service")
        if service is not None:
            try:
                service.withdraw()
            except tk.TclError:
                service = None

        host = self._page_host()
        from ..screens.about import build_about_page
        from ..screens.account import build_account_page
        from ..screens.settings_page import build_settings_page

        titles = {"account": "Аккаунт", "settings": "Настройки",
                  "about": "О программе"}
        on_back = lambda: self._close_module_window(kind)   # noqa: E731

        if kind == "account":
            factory = lambda parent: build_account_page(   # noqa: E731
                parent, host, on_back=on_back,
                on_logout=self._logout_from_page)
        elif kind == "settings":
            factory = lambda parent: build_settings_page(  # noqa: E731
                parent, host, on_back=on_back,
                on_open_ai=self._show_ai)
        else:
            factory = lambda parent: build_about_page(     # noqa: E731
                parent, host, on_back=on_back)

        top = self._open_module_window(kind, titles[kind], factory,
                                       *self.MODULE_SIZES[kind])
        if top is None and service is not None:
            # страница не построилась — не оставляем пользователя без окна
            try:
                service.deiconify()
                service.lift()
                service.focus_force()
            except tk.TclError:
                pass
        return top

    def _logout_from_page(self):
        """«Выйти» на странице аккаунта: закрыть хаб с результатом logout."""
        self._track("hub_action", name="logout")
        gate.logout(self.session)
        self.result = "logout"
        self._finish()

    def _toggle_theme(self):
        """Переключает светлую/тёмную тему хаба и сразу её применяет.

        Выбор сохраняется в конфиг (``theme``), поэтому его видят и редактор,
        и «Настройки». Хаб перерисовывается на месте: окно не пересоздаётся,
        размер, позиция и состояние (карточки, бейдж обновления) сохраняются.
        """
        if self._closed or self._finished:
            return
        try:
            config = Config()
            new_theme = "light" if config["theme"] == "dark" else "dark"
            config["theme"] = new_theme
            config.save()
        except Exception as exc:
            print(f"[hub] не удалось переключить тему: {exc!r}")
            return
        self._track("theme_toggle", theme=new_theme)
        self._render_theme(new_theme)
        # тост уже после перерисовки: палитра тоста тоже новая
        level = "светлая" if new_theme == "light" else "тёмная"
        try:
            self.toasts.show(f"Тема: {level}", kind="info", duration=1800)
        except Exception:
            pass

    def _open(self, module):
        if self._busy:
            return
        self._track("module_open", id=module.id)
        if module.id == "word":
            self._show_word()
            return
        if module.id == "events":
            self._show_events()
            return
        if module.id in ("kp", "dogovor"):
            self._show_documents(module.id)
            return
        if module.id == "ai":
            self._show_ai()
            return
        # «Фото» открывается в этом же окне: меню не закрываем, а прячем —
        # после возврата из редактора оно продолжится с того же места.
        self.result = module.id
        self._busy = True
        self._done.set(True)

    # ------------------------------------------------------------ окна модулей
    # Опорные размеры окон при 100 %: панель не должна стать меньше, чем была,
    # когда жила прямо в меню.
    MODULE_SIZES = {
        "word": (620, 420),
        "events": (620, 420),
        "kp": (920, 580),
        "dogovor": (920, 580),
        "ai": (700, 560),
        # сервисные страницы: компактные окна, содержимое прокручивается
        "service": (760, 520),
        "account": (820, 560),
        "settings": (940, 600),
        "about": (900, 620),
    }

    def _open_module_window(self, module_id, title, factory, min_w, min_h):
        """Открывает панель модуля в отдельном Toplevel поверх меню.

        Меню при этом остаётся на экране: окно не модальное, его можно закрыть
        крестиком, клавишей Esc или кнопкой «Назад» внутри панели. Повторный
        выбор того же модуля поднимает уже открытое окно, а не плодит копии.
        """
        if self._closed or self._finished:
            return None
        existing = self.module_windows.get(module_id)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    self._focus_window(existing)
                    return existing
            except tk.TclError:
                pass
            self.module_windows.pop(module_id, None)

        p = self.p
        top = tk.Toplevel(self.root)
        top.withdraw()                     # покажем, когда посчитаем размер
        top.title(f"{title} — {branding.APP_NAME}")
        top.configure(bg=p["bg"])
        # transient НЕ ставим: окно модуля не должно прятаться вместе с меню —
        # на время работы модуля хаб убирается с экрана, а модуль остаётся
        top.protocol("WM_DELETE_WINDOW",
                     lambda: self._close_module_window(module_id, top))
        top.bind("<Escape>", lambda e: self._close_module_window(module_id, top))

        holder = tk.Frame(top, bg=p["bg"])
        holder.pack(fill=tk.BOTH, expand=True)
        pad = max(6, int(round(8 * self.s)))
        panel = factory(holder)
        panel.pack(fill=tk.BOTH, expand=True, padx=pad, pady=pad)
        top.update_idletasks()

        # окно не меньше прежней панели и не меньше её фактического запроса —
        # так ни один угол формы не обрезается ни на 100 %, ни на 150 %
        def _needed_size():
            return (max(int(round(min_w * self.s)),
                        max(1, panel.winfo_reqwidth()) + 2 * pad),
                    max(int(round(min_h * self.s)),
                        max(1, panel.winfo_reqheight()) + 2 * pad))

        w, h = _needed_size()
        try:
            rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
            rw, rh = self.root.winfo_width(), self.root.winfo_height()
            if rw <= 1 or rh <= 1:
                rw, rh = self.W, self.H
            x = max(0, rx + (rw - w) // 2)
            y = max(0, ry + (rh - h) // 2)
        except tk.TclError:
            x = y = 0
        top.geometry(f"{w}x{h}+{x}+{y}")
        top.minsize(w, h)                  # панель не должна ужиматься меньше
        # тот же тёмный системный титул, что у меню (глобальный перехватчик
        # мог не сработать, если меню создано без app.run())
        try:
            schedule_dark_titlebar(top, dark=True, caption_color=p["bg"],
                                   text_color=p["text"], border_color=p["border"])
        except Exception:
            pass

        self.module_windows[module_id] = top
        self._panel = panel
        self._panel_window = top
        self._panel_module = module_id

        def _forget(_event=None):
            # <Destroy> приходит и от дочерних виджетов — реагируем только на окно
            if _event is not None and _event.widget is not top:
                return
            if self.module_windows.get(module_id) is top:
                self.module_windows.pop(module_id, None)
            if self._panel_window is top:
                self._panel = None
                self._panel_window = None
            job = getattr(top, "_grow_job", None)
            if job is not None:
                try:
                    top.after_cancel(job)
                except Exception:
                    pass
                top._grow_job = None
            # окно закрыли напрямую (крестик/Esc/уничтожение) — вернуть меню
            # или спрятанное окно «Сервис», если страница была открыта из него
            if getattr(self, "_hub_withdrawn", False):
                self._focus_hub()

        top.bind("<Destroy>", _forget, add="+")
        # меню убираем с экрана: пока модуль открыт, видно только его окно,
        # а по «Назад»/крестику меню возвращается на то же место
        self._hub_withdrawn = True
        try:
            self.root.withdraw()
        except tk.TclError:
            pass
        top.deiconify()
        try:
            panel.start()
        except Exception as exc:            # панель не должна ронять меню
            _log_panel_error(title, exc)
            self._close_module_window(module_id, top)
            return None

        def _grow():
            """Панель по ходу работы показывает новые блоки (согласие Word,
            прогресс) — окно подрастает, но не уменьшается и не прыгает."""
            try:
                if not top.winfo_exists():
                    return
                need_w, need_h = _needed_size()
                cur_w, cur_h = top.winfo_width(), top.winfo_height()
                if need_w > cur_w or need_h > cur_h:
                    new_w, new_h = max(cur_w, need_w), max(cur_h, need_h)
                    top.geometry(f"{new_w}x{new_h}")
                    top.minsize(new_w, new_h)
                top._grow_job = top.after(400, _grow)
            except tk.TclError:
                pass

        top._grow_job = top.after(400, _grow)
        return top

    def _focus_window(self, top):
        try:
            top.deiconify()
            top.lift()
            top.focus_force()
        except tk.TclError:
            pass

    def _focus_hub(self):
        """Вернуть на экран меню или предыдущее окно модуля.

        Обычный случай — закрыли окно модуля, показываем хаб. Но у страниц
        «Сервис» есть вложенность: пока открыта «О программе», окно «Сервис»
        спрятано. Тогда после закрытия страницы возвращаем «Сервис», а хаб
        оставляем скрытым до закрытия самого «Сервиса».

        Здесь же подхватывается тема, сменённая в «Настройках»: хаб
        перерисовывается без перезапуска.
        """
        try:
            if self._finished or not self.frame.winfo_exists():
                return
            if self.module_windows:
                top = list(self.module_windows.values())[-1]
                try:
                    top.deiconify()
                    top.lift()
                    top.focus_force()
                    return
                except tk.TclError:
                    pass
            # тему могли переключить на странице настроек, пока хаб был скрыт
            theme = self._config_theme()
            if theme != self.theme:
                try:
                    self._render_theme(theme)
                except tk.TclError:
                    pass
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
            self._hub_withdrawn = False
            self._flush_update_toast()   # показать тост, отложенный модулем
        except tk.TclError:
            pass

    def _close_module_window(self, module_id, top=None):
        """Закрывает окно модуля и оставляет меню полностью рабочим."""
        if top is None:
            top = self.module_windows.get(module_id)
        if self.module_windows.get(module_id) is top:
            self.module_windows.pop(module_id, None)
        if self._panel_window is top:
            self._panel = None
            self._panel_window = None
        if top is not None:
            try:
                top.destroy()
            except tk.TclError:
                pass
        self._focus_hub()

    def _show_word(self, flow_factory=None):
        factory = flow_factory or getattr(self, "flow_factory", None)
        return self._open_module_window(
            "word", "Microsoft Word",
            lambda parent: WordPanel(parent, self.p, self.session,
                                     lambda: self._close_module_window("word"),
                                     flow_factory=factory),
            *self.MODULE_SIZES["word"])

    def _show_events(self):
        try:
            from .events_panel import EventsPanel
        except Exception as exc:                       # модуль ещё не собран
            _module_missing(self.root, "Мероприятия", exc)
            return None
        return self._open_module_window(
            "events", "Мероприятия",
            lambda parent: EventsPanel(parent, self.p,
                                       lambda: self._close_module_window("events")),
            *self.MODULE_SIZES["events"])

    def _show_documents(self, kind):
        try:
            from ..documents.panel import DocumentsPanel
        except Exception as exc:                       # модуль ещё не собран
            _module_missing(self.root, "КП и Договор", exc)
            return None
        module_id = "dogovor" if str(kind).lower().startswith("dog") else "kp"
        title = "Договор" if module_id == "dogovor" else "Коммерческое предложение"
        return self._open_module_window(
            module_id, title,
            lambda parent: DocumentsPanel(
                parent, self.p, module_id,
                lambda: self._close_module_window(module_id), session=self.session),
            *self.MODULE_SIZES[module_id])

    def _show_ai(self):
        """Окно AI-ассистента: чат с моделью через наш сервер."""
        try:
            from ..screens.ai_chat import AiChatPanel
        except Exception as exc:                       # модуль ещё не собран
            _module_missing(self.root, "AI-ассистент", exc)
            return None
        return self._open_module_window(
            "ai", "AI-ассистент",
            lambda parent: AiChatPanel(parent, self.p, self.session,
                                       lambda: self._close_module_window("ai")),
            *self.MODULE_SIZES["ai"])

    def _back_from_word(self):
        """Совместимость со старым API: закрыть последнюю открытую панель."""
        if self._panel_window is not None:
            module_id = getattr(self, "_panel_module", None)
            self._close_module_window(module_id, self._panel_window)

    _back_from_panel = _back_from_word

    def _escape(self):
        if self._busy:
            return
        if self._panel_window is not None:
            self._back_from_word()

    def _logout(self):
        if self._busy:
            return
        gate.logout(self.session)
        self.result = "logout"
        self._finish()

    def _close(self):
        self.result = None
        self._finish()

    def request_exit_for_update(self):
        """Выход из меню после запуска установщика обновления.

        Вызывается из главного потока, пока ``run()`` ждёт в
        ``wait_variable``. Будим ожидание с результатом None — app.py
        уничтожит корень сразу после возврата из ``run()``. Destroy прямо
        здесь, внутри ``wait_variable``, блокирует главный поток навсегда
        (проверено), поэтому окно и виджеты отсюда не трогаем.
        """
        if self._finished or self._exit_requested:
            return
        self._exit_requested = True
        self._cancel_update_jobs()      # таймеры не должны пережить выход
        self.result = None
        self._done.set(True)

    def _cancel_update_jobs(self):
        """Снимает все отложенные вызовы обновлений и привязку <FocusIn>.

        Вызывается при закрытии хаба и при выходе на установку обновления:
        висящий ``after`` после уничтожения окна — это TclError в консоли и
        лишний фоновый запрос в сеть.
        """
        for attr in ("_update_timer_job", "_update_poll_job"):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
                setattr(self, attr, None)
        if self._focus_bind_id is not None:
            try:
                self.root.unbind("<FocusIn>", self._focus_bind_id)
            except Exception:
                pass
            self._focus_bind_id = None
        self._update_checking = False

    def _finish(self):
        if getattr(self, "_finished", False):
            return
        self._finished = True
        self._closed = True
        # сначала таймеры/привязки: окно ещё живо, after_cancel отработает
        self._cancel_update_jobs()
        # если меню было спрятано под окном модуля — вернуть его, иначе окно
        # приложения «зависнет» невидимым
        if getattr(self, "_hub_withdrawn", False):
            try:
                self.root.deiconify()
            except tk.TclError:
                pass
            self._hub_withdrawn = False
        try:
            self.toasts.clear()
        except Exception:
            pass
        if self.backdrop is not None:
            self.backdrop.stop()
        try:
            self._cancel_titlebar()            # снять отложенные вызовы DWM
        except Exception:
            pass
        for c in self.cards:
            c.close()
        # мини-хост сервисных страниц сохраняет конфиг (настройки применяются
        # на лету, но запись — одна на закрытие хаба)
        host = getattr(self, "_service_host", None)
        if host is not None:
            try:
                host.close()
            except Exception:
                pass
            self._service_host = None
        try:
            self.root.unbind("<Escape>")
        except Exception:
            pass
        # окна модулей — отдельные Toplevel, их нужно закрыть вместе с меню
        for top in list(self.module_windows.values()):
            try:
                top.destroy()
            except tk.TclError:
                pass
        self.module_windows.clear()
        self._panel = None
        self._panel_window = None
        self.root.resizable(True, True)
        self.frame.destroy()
        self._done.set(True)
