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
import sys
import threading
import tkinter as tk

from PIL import ImageTk

from .. import anim, branding, icons, updater
from ..account import gate
from ..config import Config
from ..theme import DARK, apply_theme, system_font_family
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

# Проверка обновлений при показе меню: короткий таймаут, чтобы отсутствие
# сети не задерживало интерфейс (сам запрос идёт в отдельном потоке).
UPDATE_CHECK_TIMEOUT = 4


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
    """Высота содержимого карточки (без фона) по фактическим bbox элементов."""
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
        self.hue = icons.NEON[module.hue]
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
            col = _blend_hex(self.hue, p["surface"], 0.20 + 0.20 * hv)
            rounded_rect(cv, cx - mt.button_w // 2, button_top,
                         cx + mt.button_w // 2, button_top + mt.button_h,
                         radius=mt.button_h // 2, fill=fade(col), outline="",
                         tags=tag)
            cv.create_text(cx, button_top + mt.button_h // 2, text="Открыть  →",
                           fill=fade(self.hue), font=mt.button_font(), tags=tag)
        else:
            cv.create_text(cx, button_top + mt.button_h // 2, text="Только в Windows",
                           fill=fade(icons.NEON["orange"]), font=mt.button_font(),
                           tags=tag)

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
                 badge=False):
        super().__init__(master, width=size, height=size, bg=palette["bg"],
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
                         fill=_blend_hex(p["surface_hi"], p["bg"], 0.75 * k),
                         outline=_blend_hex(self.hue, p["bg"], 0.45 * hv),
                         width=1)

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
                             fill=self.hue, outline=p["bg"], width=1)


class HubScreen:
    def __init__(self, root, session=None):
        self.root, self.session = root, session
        self.p = p = DARK
        apply_theme(root, p)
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
        self._saved_geometry = None    # позиция меню до запуска редактора
        self.cards = []
        self.toasts = ToastManager(root, p)
        # обновление: None — иконки нет; словарь analyze() — иконка с подсветкой
        self._update_info = None
        self._update_check_started = False
        self._update_result = None
        self._update_ready = threading.Event()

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
        self._cancel_titlebar = schedule_dark_titlebar(
            root, dark=True, caption_color=p["bg"],
            text_color=p["text"], border_color=p["border"])

        self.backdrop = NeonBackdrop(self.cv, self.W, self.H, p)
        self._build()
        if anim.effects_enabled():
            self.backdrop.start()
        # проверка манифеста — в фоне, чтобы меню появилось сразу
        self._start_update_check()
        self._track("hub_open")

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

        Ничего не пересобирает: позиция окна, карточки, фон и уже проигранные
        анимации остаются как были. Сбрасываются только «занято» и результат
        прошлого действия. False — меню успели закрыть, работать дальше нельзя.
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
            self.root.configure(bg=self.p["bg"])
            apply_theme(self.root, "dark")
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
            # тёмный титул: после редактора мог остаться светлый (тема light)
            self._cancel_titlebar = schedule_dark_titlebar(
                self.root, dark=True, caption_color=self.p["bg"],
                text_color=self.p["text"], border_color=self.p["border"])
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
        except tk.TclError:
            pass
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

        Любая ошибка — в том числе отсутствие сети и таймаут — означает
        «обновления нет»: меню не должно показывать иконку и не должно падать.
        """
        try:
            manifest = updater.fetch_manifest(
                self._manifest_url(), timeout=UPDATE_CHECK_TIMEOUT)
            info = updater.analyze(manifest)
        except Exception:
            return None
        return info if info.get("available") else None

    def _start_update_check(self):
        """Запускает проверку обновлений один раз, в отдельном потоке.

        Поток не трогает Tk: результат кладётся в поле и будится событие, а
        главный поток забирает его коротким опросом after(). Так проверка
        работает и под mainloop, и в тестах, где крутится только update().
        """
        if self._update_check_started or self._closed or self._finished:
            return
        self._update_check_started = True
        self._update_result = None
        self._update_ready = threading.Event()

        def worker():
            self._update_result = self._fetch_update_info()
            self._update_ready.set()

        threading.Thread(target=worker, name="hub-update-check",
                         daemon=True).start()
        try:
            self.root.after(80, self._poll_update_check)
        except (tk.TclError, RuntimeError):
            pass

    def _poll_update_check(self):
        """Забирает результат фоновой проверки в главном потоке Tk."""
        if self._closed or self._finished:
            return
        if not self._update_ready.is_set():
            try:
                self.root.after(80, self._poll_update_check)
            except (tk.TclError, RuntimeError):
                pass
            return
        self._apply_update_info(self._update_result)

    def _apply_update_info(self, info):
        """Показывает иконку «Обновление» только при реально новой версии."""
        if self._closed or self._finished:
            return
        new_info = info if info and info.get("available") else None
        was_available = self._update_info is not None
        self._update_info = new_info
        # диалог обновления берёт данные из signal-шины updater: без этого
        # клик по иконке заново ходил бы в сеть и мог сказать «URL не настроен»
        try:
            updater.set_pending(new_info)
        except Exception:
            pass
        if (new_info is not None) != was_available:
            # ряд иконок становится длиннее/короче — пересобираем только его
            self._build_actions()
        if new_info is not None:
            version = new_info.get("remote") or ""
            self._track("update_available", version=version)

    def _track(self, event, **data):
        if self.session is not None:
            try:
                self.session.track(event, **data)
            except Exception:
                pass

    # ---------------------------------------------------------------- отрисовка
    def _build(self):
        p, cv, s = self.p, self.cv, self.s
        family = system_font_family()

        def font(pt, weight=None):
            size = max(7, int(round(pt * 96 / 72 * s)))
            return (family, -size) if weight is None else (family, -size, weight)

        self._logo = ImageTk.PhotoImage(
            icons.logo_pil(max(16, int(round(36 * s))), p["accent"], "P", 1.0))
        cv.create_image(int(56 * s), int(48 * s), image=self._logo, tags="hub")
        cv.create_text(int(94 * s), int(40 * s), text=branding.APP_NAME,
                       anchor="w", fill=p["text"], font=font(16, "bold"), tags="hub")
        cv.create_text(int(94 * s), int(62 * s), text="Меню приложений",
                       anchor="w", fill=p["text_dim"], font=font(10), tags="hub")

        s_ = self.session
        self.btn_logout = None
        self.license_item = None
        if s_ is not None:
            days = s_.days_left()
            lic = ("бессрочная лицензия" if days is None and s_.license_active
                   else f"лицензия: осталось {days} дн." if s_.license_active else "лицензия не активна")
            chip = f"{s_.username}  ·  {lic}" + ("  ·  без сети" if s_.offline else "")
            self.license_item = cv.create_text(
                self.W - int(150 * s), int(50 * s), text=chip,
                anchor="e", fill=p["text_dim"], font=font(10), tags="hub")
            self.btn_logout = tk.Button(
                self.frame, text="Выйти", command=self._logout, bd=0, relief="flat",
                cursor="hand2", bg=p["surface_alt"], fg=p["text"],
                activebackground=p["surface_hi"], activeforeground=p["text"],
                font=font(10), padx=int(round(14 * s)), pady=int(round(6 * s)),
                highlightthickness=0, takefocus=0)
            cv.create_window(self.W - int(70 * s), int(50 * s),
                             window=self.btn_logout, tags="hub")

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

        «Обновление» добавляется только когда проверка манифеста нашла новую
        версию; без сети и без обновления иконки нет вовсе. «Админка» — только
        администратору.
        """
        entries = [
            ("theme", "theme", "orange", "Тема\nТёмная / светлая"),
            ("settings", "settings", "violet",
             "Настройки\nТема, анимации, обновления"),
            ("about", "info", "cyan",
             "О программе\nВерсия, горячие клавиши, что нового"),
        ]
        s_ = self.session
        # Личный кабинет переехал сюда из рельса редактора. Без сессии его
        # нет: гостю показывать лицензию, устройства и пароль нечего.
        if s_ is not None:
            entries.insert(0, ("account", "user", "pink",
                               f"Личный кабинет\n{s_.username} · лицензия, "
                               "устройства, пароль"))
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
        except tk.TclError:
            pass

    def _build_actions(self):
        """Ряд служебных иконок в нижней строке, справа от «версия …».

        Координаты считаются от фактического размера окна (W x H) и масштаба,
        поэтому при 100/150 % ряд остаётся в резервной строке FOOTER_H и не
        пересекается ни с карточками, ни с «Выйти»/лицензией в шапке.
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
        for key, kind, hue, tooltip in entries:
            btn = _ServiceButton(
                self.frame, self.p, kind, size, icons.NEON[hue],
                command=lambda k=key: self._service_action(k),
                tooltip=tooltip, badge=(key == "update"))
            self.cv.create_window(x, y, window=btn, tags="hub_actions")
            self.action_buttons[key] = btn
            x += size + gap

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

        Меню намеренно не открывает окна редактора само: для настроек,
        «О программе», админки и обновления оно возвращает действие наружу
        (``("action", name)``), а app.py выполняет его теми же функциями, что и
        редактор. Исключение — «Тема»: её можно переключить прямо здесь.
        """
        if self._closed or self._busy:
            return
        if name == "theme":
            self._toggle_theme()
            return

        self.action = name
        self.result = ("action", name)
        self._busy = True
        self._track("hub_action", name=name)
        # окно меню не разрушаем: диалог откроется поверх него, а app.py
        # после возврата из диалога вызовет resume() и это же меню продолжит
        # работу — без пересоздания и повторных анимаций
        self._done.set(True)

    def _toggle_theme(self):
        """Переключает тему редактора и сохраняет выбор в конфиг.

        Само меню всегда тёмное (как экран входа), поэтому здесь только
        сохраняем настройку и подтверждаем её тостом — палитра применится при
        открытии редактора.
        """
        try:
            config = Config()
            config["theme"] = "light" if config["theme"] == "dark" else "dark"
            config.save()
        except Exception as exc:
            print(f"[hub] не удалось переключить тему: {exc!r}")
            return
        level = "светлая" if config["theme"] == "light" else "тёмная"
        self.action = "theme"          # для единообразия с остальными действиями
        self._track("theme_toggle", theme=config["theme"])
        try:
            self.toasts.show(f"Тема редактора: {level}", kind="info")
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
            # окно закрыли напрямую (крестик/Esc/уничтожение) — вернуть меню,
            # если других окон модулей не осталось
            if not self.module_windows and getattr(self, "_hub_withdrawn", False):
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
        """Возвращает меню на экран после закрытия окна модуля."""
        try:
            if not self._finished and self.frame.winfo_exists():
                self.root.deiconify()
                self.root.lift()
                self.root.focus_force()
                self._hub_withdrawn = False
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
        self.result = None
        self._done.set(True)

    def _finish(self):
        if getattr(self, "_finished", False):
            return
        self._finished = True
        self._closed = True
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
        self.backdrop.stop()
        try:
            self._cancel_titlebar()            # снять отложенные вызовы DWM
        except Exception:
            pass
        for c in self.cards:
            c.close()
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
