"""Кастомные виджеты. Иконки — Segoe MDL2 Assets (Windows 10/11)."""
import tkinter as tk
import tkinter.ttk as ttk
import math
import random

from . import anim, icons


# ==============================================================
#  Скруглённый прямоугольник
# ==============================================================
def rounded_points(x1, y1, x2, y2, radius=8):
    """Точки сглаженного прямоугольника (общие для create и coords)."""
    radius = max(0, min(radius, (x2 - x1) / 2, (y2 - y1) / 2))
    return [
        x1 + radius, y1, x1 + radius, y1,
        x2 - radius, y1, x2 - radius, y1,
        x2, y1, x2, y1 + radius, x2, y1 + radius,
        x2, y2 - radius, x2, y2 - radius, x2, y2,
        x2 - radius, y2, x2 - radius, y2,
        x1 + radius, y2, x1 + radius, y2,
        x1, y2, x1, y2 - radius, x1, y2 - radius,
        x1, y1 + radius, x1, y1 + radius, x1, y1,
    ]


def rounded_rect(canvas, x1, y1, x2, y2, radius=8, **kwargs):
    return canvas.create_polygon(rounded_points(x1, y1, x2, y2, radius),
                                 smooth=True, **kwargs)


def set_rounded(canvas, item, x1, y1, x2, y2, radius=8):
    """Двигает/масштабирует уже созданный скруглённый прямоугольник."""
    canvas.coords(item, *rounded_points(x1, y1, x2, y2, radius))


# ==============================================================
#  Цветовые хелперы (перенесены наверх — используются везде)
# ==============================================================
def _blend_hex(c1, c2, alpha):
    """Смешивает c1 (foreground) и c2 (background) с весом alpha 0..1."""
    alpha = max(0.0, min(1.0, float(alpha)))

    def to_rgb(h):
        h = h.lstrip("#")
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)

    r1, g1, b1 = to_rgb(c1)
    r2, g2, b2 = to_rgb(c2)
    r = int(r1 * alpha + r2 * (1 - alpha))
    g = int(g1 * alpha + g2 * (1 - alpha))
    b = int(b1 * alpha + b2 * (1 - alpha))
    r = max(0, min(255, r))
    g = max(0, min(255, g))
    b = max(0, min(255, b))
    return f"#{r:02x}{g:02x}{b:02x}"


# ==============================================================
#  Иконки (собственный векторный набор, см. icons.py)
# ==============================================================
def draw_icon(canvas, kind, cx, cy, size=20, color="#ffffff"):
    """Рисует иконку по центру (cx, cy); не зависит от системных шрифтов."""
    return icons.draw(canvas, kind, cx, cy, size=size, color=color)


# ==============================================================
#  Tooltip
# ==============================================================
class Tooltip:
    def __init__(self, widget, text, palette, delay=450):
        self.widget = widget
        self.text = text
        self.palette = palette
        self.delay = delay
        self._after_id = None
        self._tip = None

        widget.bind("<Enter>", self._on_enter, add="+")
        widget.bind("<Leave>", self._on_leave, add="+")
        widget.bind("<Button-1>", self._on_leave, add="+")

    def _on_enter(self, event=None):
        self._cancel()
        self._after_id = self.widget.after(self.delay, self._show)

    def _on_leave(self, event=None):
        self._cancel()
        self._hide()

    def _cancel(self):
        if self._after_id:
            try:
                self.widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _show(self):
        if self._tip is not None:
            return
        try:
            x = self.widget.winfo_rootx() + self.widget.winfo_width() + 8
            y = self.widget.winfo_rooty() + (self.widget.winfo_height() // 2)
        except Exception:
            return

        p = self.palette
        tip = tk.Toplevel(self.widget)
        tip.wm_overrideredirect(True)
        tip.configure(bg=p["border"])
        try:
            tip.attributes("-topmost", True)
        except Exception:
            pass

        frame = tk.Frame(tip, bg=p["surface"], bd=0)
        frame.pack(padx=1, pady=1)
        tk.Label(frame, text=self.text, bg=p["surface"], fg=p["text"],
                 font=("Segoe UI", 9), padx=10, pady=5).pack()

        tip.update_idletasks()
        w = tip.winfo_width()
        h = tip.winfo_height()
        screen_w = tip.winfo_screenwidth()
        if x + w > screen_w - 8:
            x = self.widget.winfo_rootx() - w - 8
        tip.wm_geometry(f"+{x}+{y - h // 2}")
        self._tip = tip
        # плавное появление (если оконный менеджер поддерживает прозрачность)
        try:
            tip.attributes("-alpha", 0.0)
            anim.get(tip).animate(
                120, lambda t, w=tip: w.attributes("-alpha", t),
                key=("tip", id(self)), target=tip,
                easing=anim.ease_out_cubic)
        except Exception:
            pass

    def _hide(self):
        if self._tip is not None:
            try:
                anim.get(self.widget).cancel(("tip", id(self)))
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None


# ==============================================================
#  Кнопка меню
# ==============================================================
class ModernMenuButton(tk.Button):
    def __init__(self, master, text, palette, menu, **kwargs):
        super().__init__(
            master, text=text,
            bg=palette["bg"], fg=palette["text_dim"],
            activebackground=palette["surface_alt"],
            activeforeground=palette["text"],
            bd=0, relief="flat", highlightthickness=0,
            padx=14, pady=6, cursor="hand2",
            font=("Segoe UI", 10),
            command=self._open_menu, **kwargs,
        )
        self._palette = palette
        self._menu = menu
        self._hover = False
        self.bind("<Enter>", lambda e: self._hover_to(True))
        self.bind("<Leave>", lambda e: self._hover_to(False))

    def _hover_to(self, on):
        """Плавная подсветка пункта меню вместо мгновенной заливки."""
        if self._hover == on:
            return
        self._hover = on
        p = self._palette
        key = (id(self), "menu_hover")
        anim.animate_color(self, None, p["surface_alt"] if on else p["bg"],
                           ms=120, prop="bg", key=key)
        anim.animate_color(self, None, p["text"] if on else p["text_dim"],
                           ms=120, prop="fg", key=(id(self), "menu_fg"))

    def _open_menu(self):
        try:
            x = self.winfo_rootx()
            y = self.winfo_rooty() + self.winfo_height() + 4
            self._menu.tk_popup(x, y)
        finally:
            self._menu.grab_release()


def style_dropdown(menu, palette):
    try:
        menu.configure(
            bg=palette["surface"], fg=palette["text"],
            activebackground=palette["accent"],
            activeforeground="#ffffff",
            bd=0, relief="flat", activeborderwidth=0,
            font=("Segoe UI", 10),
        )
    except tk.TclError:
        pass


# ==============================================================
#  Логотип
# ==============================================================
class LogoMark(tk.Canvas):
    """Объёмный неоновый логотип. Свечение медленно «дышит» (только в режиме
    полных анимаций, ~12 кадров/с из кэша готовых картинок — почти бесплатно)."""

    def __init__(self, master, palette, size=40, letter="P", breathe=True, **kwargs):
        pad = int(size * 0.16)
        super().__init__(master, width=size + 2 * pad, height=size + 2 * pad,
                         bg=palette["bg"], highlightthickness=0, **kwargs)
        self.palette = palette
        self._size = size
        self._letter = letter
        self._phase = 0.0
        self._job = None
        self._img = None
        self._cache = {}
        self._item = self.create_image(0, 0, anchor="nw")
        self._breathe = bool(breathe)
        self._show(1.0)
        self.bind("<Destroy>", self._on_destroy, add="+")
        if breathe:
            try:                     # «дыхание» только у активного окна
                self.winfo_toplevel().bind("<FocusIn>", self._on_focus, add="+")
            except Exception:
                pass
            self._job = self.after(900, self._tick)

    def _on_focus(self, _event=None):
        """Вернулись в окно — возобновляем дыхание (в покое таймера нет)."""
        if self._breathe and self._job is None and anim.effects_enabled():
            try:
                self._job = self.after(60, self._tick)
            except tk.TclError:
                self._job = None

    def _show(self, glow):
        g = round(glow * 4) / 4.0                       # 5 уровней — 5 картинок
        img = self._cache.get(g)
        if img is None:
            img = icons.ImageTk.PhotoImage(
                icons.logo_pil(self._size, self.palette["accent"], self._letter, g))
            self._cache[g] = img
        self._img = img
        self.itemconfigure(self._item, image=img)

    def _tick(self):
        self._job = None
        try:
            if not self.winfo_exists() or not self._breathe:
                return
            if not anim.effects_enabled() or not self.winfo_ismapped():
                return
            # окно не в фокусе — не жжём CPU «дыханием» (возобновит FocusIn)
            try:
                focused = self.winfo_toplevel().focus_get() is not None
            except tk.TclError:
                focused = False
            if not focused:
                return
            self._phase = (self._phase + 0.018) % 1.0
            self._show(0.55 + 0.75 * anim.pulse_curve(self._phase))
            self._job = self.after(120, self._tick)
        except tk.TclError:
            pass

    def _on_destroy(self, event):
        if event.widget is self and self._job is not None:
            try:
                self.after_cancel(self._job)
            except Exception:
                pass
            self._job = None


NEON_LEVELS = (0.0, 0.25, 0.5, 0.75, 1.0, 1.25)


def neon_color(hue, dim_src, glow):
    """Цвет неоновой иконки для уровня свечения: выключена — приглушённая,
    горит — полный оттенок. Зависит только от уровня (мало вариантов в кэше)."""
    dim = _blend_hex(hue, dim_src, 0.62)
    return _blend_hex(dim, hue, min(1.0, glow * 1.3))


# ==============================================================
#  Кнопка раздела в рельсе (с анимацией пульсации)
# ==============================================================
class RailButton(tk.Canvas):
    """Кнопка раздела в рельсе.

    Наведение и активное состояние плавно анимируются. Если pulse=True —
    у активной кнопки пульсирует ореол (значок обновления); таймер пульсации
    работает ТОЛЬКО пока кнопка активна и видна на экране.

    Все элементы рисуются один раз, кадр меняет только coords/цвет/картинку —
    полотно не перерисовывается целиком.
    """

    def __init__(self, master, palette, kind, size=42,
                 command=None, tooltip=None, pulse=False, hue=None, **kwargs):
        super().__init__(
            master, width=size, height=size,
            bg=palette["bg"], highlightthickness=0,
            cursor="hand2", **kwargs,
        )
        self.palette = palette
        self.kind = kind
        self.hue = hue or icons.NEON["violet"]
        self._flick = 1.0       # множитель яркости: «мерцание» при включении
        self._boost = 0.0       # вспышка «включения вывески» при запуске
        self.size = size
        self._command = command
        self._hover = False
        self._active = False
        self._hv = 0.0          # 0..1 — «насколько наведена»
        self._av = 0.0          # 0..1 — «насколько активна»
        self._icon_img = None
        self._icon_key = None

        self._pulse_allowed = bool(pulse)
        self._pulse_phase = 0.0
        self._pulse_job = None

        # ---- постоянные элементы (создаются один раз) ----
        self._rings = []
        for _ in range(3):
            it = rounded_rect(self, 0, 0, size, size, radius=11,
                              fill="", outline=palette["accent"], width=2)
            self.itemconfigure(it, state="hidden")
            self._rings.append(it)
        self._glow_item = rounded_rect(self, 4, 4, size - 4, size - 4, radius=11,
                                       fill=palette["bg"], outline="")
        self._bar_item = rounded_rect(self, 0, 0, 3, 0, radius=1,
                                      fill=palette["accent"], outline="")
        self.itemconfigure(self._bar_item, state="hidden")
        self._icon_item = self.create_image(size / 2, size / 2, anchor="center")

        self.bind("<Button-1>", lambda e: command() if command else None)
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<Destroy>", self._on_destroy)

        self._redraw()
        self._tooltip = Tooltip(self, tooltip, palette) if tooltip else None

    # ---------- tooltip ----------
    def set_tooltip(self, text):
        if self._tooltip is None:
            self._tooltip = Tooltip(self, text, self.palette)
        else:
            self._tooltip.text = text

    # ---------- состояние ----------
    def set_active(self, active):
        active = bool(active)
        changed = active != self._active
        self._active = active
        if changed:
            anim.tween_attr(self, "_av", 1.0 if active else 0.0,
                            duration=220, easing=anim.ease_out_back
                            if active else anim.ease_out_cubic)
            if active and anim.effects_enabled():
                self._start_flicker()
        else:
            self._redraw()
        if active and self._pulse_allowed:
            self._start_pulse()
        else:
            self._stop_pulse()

    def _set_hover(self, h):
        self._hover = h
        anim.tween_attr(self, "_hv", 1.0 if h else 0.0, duration=120)

    # ---------- неоновое «мерцание» при включении ----------
    _FLICKER = ((0.0, 0.15), (0.14, 1.0), (0.28, 0.30), (0.42, 1.0),
                (0.56, 0.62), (0.72, 1.0), (1.0, 1.0))

    def power_on(self, delay_ms=0):
        """Неоновая «вывеска» загорается: вспышка с мерцанием, затем остывание
        до обычного состояния. Вызывается каскадом при запуске программы."""
        pts = self._FLICKER

        def upd(t):
            v = pts[-1][1]
            for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
                if t <= t1:
                    k = 0 if t1 == t0 else (t - t0) / (t1 - t0)
                    v = v0 + (v1 - v0) * k
                    break
            self._boost = max(0.0, v * (1.0 - t) * 1.25)
            self._redraw()

        def done():
            self._boost = 0.0
            self._redraw()

        anim.get(self).animate(760, upd, on_done=done, easing=anim.linear,
                               delay_ms=delay_ms, key=(id(self), "power_on"))

    def _start_flicker(self):
        pts = self._FLICKER

        def upd(t):
            for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
                if t <= t1:
                    k = 0 if t1 == t0 else (t - t0) / (t1 - t0)
                    self._flick = v0 + (v1 - v0) * k
                    break
            self._redraw()

        def done():
            self._flick = 1.0
            self._redraw()

        anim.get(self).animate(420, upd, on_done=done, easing=anim.linear,
                               key=(id(self), "flick"))

    # ---------- пульсация ----------
    def _start_pulse(self):
        if self._pulse_job is None:
            try:
                self._pulse_job = self.after(60, self._pulse_tick)
            except Exception:
                self._pulse_job = None

    def _stop_pulse(self):
        if self._pulse_job is not None:
            try:
                self.after_cancel(self._pulse_job)
            except Exception:
                pass
            self._pulse_job = None

    def _pulse_tick(self):
        self._pulse_job = None
        if not (self._pulse_allowed and self._active):
            return
        try:
            if not self.winfo_exists():
                return
            if not self.winfo_ismapped():
                # скрыта (pack_forget) — не жжём CPU; set_active(True)
                # при следующем показе запустит пульсацию снова
                return
            self._pulse_phase = (self._pulse_phase + 0.04) % 1.0
            self._redraw()
        except tk.TclError:
            return
        except Exception:
            pass
        self._start_pulse()

    def _on_destroy(self, event):
        if event.widget is self:
            self._pulse_allowed = False
            self._stop_pulse()
            try:
                an = anim.get(self)
                an.cancel((id(self), "_hv"))
                an.cancel((id(self), "_av"))
                an.cancel((id(self), "power_on"))
                an.cancel((id(self), "flick"))
            except Exception:
                pass

    # ---------- отрисовка (только нужные items) ----------
    def _redraw(self):
        p = self.palette
        s = self.size
        cx = s / 2
        hv = max(0.0, min(1.0, self._hv))
        av = max(0.0, min(1.5, self._av))
        av1 = min(1.0, av)

        if self._pulse_allowed and self._active:
            pulse = 0.5 - 0.5 * math.cos(2 * math.pi * self._pulse_phase)
            for it, (pad, base_alpha) in zip(
                    self._rings, ((3, 0.35), (1, 0.55), (-1, 0.75))):
                a = base_alpha * (0.4 + pulse * 0.6) * av1
                col = _blend_hex(p["accent"], p["bg"], a)
                self.itemconfigure(it, state="normal", outline=col, width=2)
                set_rounded(self, it, pad, pad, s - pad, s - pad, radius=11)
        else:
            for it in self._rings:
                self.itemconfigure(it, state="hidden")

        glow = max(hv, av1)
        if glow > 0.01:
            self.itemconfigure(self._glow_item, state="normal",
                               fill=_blend_hex(p["surface_alt"], p["bg"], glow))
        else:
            self.itemconfigure(self._glow_item, state="hidden")

        if av1 > 0.01:
            # акцентная полоска у левого края; «выезжает» по высоте
            half = s * 0.22 * av
            self.itemconfigure(self._bar_item, state="normal", fill=p["accent"])
            set_rounded(self, self._bar_item, 0, cx - half, 3, cx + half, radius=1)
        else:
            self.itemconfigure(self._bar_item, state="hidden")

        # неоновая трубка: меняем только картинку (кэш по цвету и свечению)
        glow = round(min(1.25, max(av * self._flick, hv * 0.55,
                                   self._boost)) * 4) / 4.0
        color = neon_color(self.hue, p["text_dim"], glow)
        key = (glow, color)
        if key != self._icon_key:
            try:
                self._icon_img = icons.tk_neon(self.kind, 24, color, glow)
                self.itemconfigure(self._icon_item, image=self._icon_img)
                self._icon_key = key
            except Exception:
                pass


# ==============================================================
#  Акцентная кнопка
# ==============================================================
class GradientButton(tk.Canvas):
    """Акцентная кнопка: подъём + свечение при наведении, «волна» от клика
    и микро-сжатие при нажатии. Элементы создаются один раз, кадр двигает
    только их — без delete("all") и без PIL на каждом кадре."""

    def __init__(self, master, palette, text, icon=None,
                 height=44, padx=18, command=None, **kwargs):
        self.palette = palette
        self.text = text
        self.icon = icon
        self._command = command
        self._hover = False
        self._hv = 0.0
        self._press = 0.0
        self._enabled = True
        self._pressed = False
        self._ripple = None          # (x, y, t) — волна от места клика
        self._ripple_img = None      # совместимость со старым API
        self._burst_t = None         # искры «успеха»
        self._burst_pts = []
        self._burst_items = []

        import tkinter.font as tkfont
        try:
            f = tkfont.Font(font=("Segoe UI", 10, "bold"))
            text_w = f.measure(text)
        except Exception:
            text_w = len(text) * 8

        icon_w = 22 if icon else 0
        icon_gap = 10 if icon else 0
        w = padx * 2 + icon_w + icon_gap + text_w
        h = height

        super().__init__(
            master, width=w, height=h,
            bg=palette["surface"], highlightthickness=0,
            cursor="hand2", **kwargs,
        )

        # ---- постоянные элементы ----
        self._halo = rounded_rect(self, 0, 0, w, h, radius=14,
                                  fill=palette["surface"], outline="")
        self._rim = rounded_rect(self, 0, 0, w, h, radius=13,
                                 fill="", outline="", width=1)
        self._body = rounded_rect(self, 1, 1, w - 1, h - 1, radius=12,
                                  fill=palette["accent"], outline="")
        self._edge = rounded_rect(self, 1, 1, w - 1, h - 1, radius=12,
                                  fill="", outline="", width=1)
        self._icon_item = None
        if icon:
            self._icon_item = draw_icon(self, icon, 27, h / 2, size=18,
                                        color="#ffffff")
        self._text_item = self.create_text(48 if icon else 18, h / 2,
                                           text=text, fill="#ffffff",
                                           font=("Segoe UI", 10, "bold"),
                                           anchor="w")

        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<Configure>", lambda e: self._apply())
        self._apply()

    # ------------------------------------------------------------- состояние
    def set_enabled(self, enabled):
        """disabled — без анимаций и без вызова команды."""
        enabled = bool(enabled)
        if enabled == self._enabled:
            return
        self._enabled = enabled
        if not enabled:
            self._hover = False
            self._pressed = False
            self._press = 0.0
            get = anim.get(self)
            get.cancel((id(self), "_hv"))
            get.cancel((id(self), "_press"))
            get.cancel((id(self), "ripple"))
            self._ripple = None
        try:
            self.configure(cursor="hand2" if enabled else "arrow")
        except tk.TclError:
            pass
        self._apply()

    def is_enabled(self):
        return self._enabled

    def _invoke(self):
        if self._enabled and self._command:
            self._command()

    def _on_press(self, e):
        if not self._enabled:
            return
        self._pressed = True
        anim.tween_attr(self, "_press", 1.0, duration=70,
                        easing=anim.ease_out_quad, redraw=self._apply)
        self._start_ripple(e.x, e.y)

    def _on_release(self, e):
        was = self._pressed
        self._pressed = False
        anim.tween_attr(self, "_press", 0.0, duration=140,
                        easing=anim.ease_out_cubic, redraw=self._apply)
        if not self._enabled:
            return
        inside = 0 <= e.x <= self.winfo_width() and 0 <= e.y <= self.winfo_height()
        if was and inside:
            self._invoke()

    def _set_hover(self, h):
        if not self._enabled:
            return
        self._hover = h
        if not h:
            self._pressed = False
        anim.tween_attr(self, "_hv", 1.0 if h else 0.0, duration=130,
                        redraw=self._apply)

    # ---------- эффекты (только в режиме полных анимаций) ----------
    def _start_ripple(self, x, y):
        if not anim.effects_enabled():
            return
        self._ripple = (x, y, 0.0)
        base = self._body_color()
        anim.ripple(
            self, x, y, "#ffffff", ms=460, bg=base, radius=12,
            key=(id(self), "ripple"),
            keep_above=[self._text_item] + ([self._icon_item]
                                            if self._icon_item is not None else []),
            on_frame=lambda p: setattr(self, "_ripple", (x, y, p)),
            on_done=lambda: setattr(self, "_ripple", None))

    def burst(self):
        """Праздничные искры — например, после успешного сохранения."""
        if not anim.effects_enabled():
            return
        import random
        p = self.palette
        w = max(int(self["width"]), self.winfo_width())
        h = int(self["height"])
        hues = list(icons.NEON.values())
        self._burst_pts = [
            (w * random.uniform(0.15, 0.85), h / 2,
             random.uniform(-1.0, 1.0), random.uniform(-1.4, -0.35),
             random.uniform(2.0, 4.2), random.choice(hues))
            for _ in range(22)]
        self._clear_burst()
        try:
            self._burst_items = [self.create_oval(0, 0, 0, 0, fill=hue,
                                                  outline="")
                                 for *_, hue in self._burst_pts]
        except tk.TclError:
            self._burst_items = []

        def upd(t):
            self._burst_t = t
            for it, (x0, y0, vx, vy, size, hue) in zip(self._burst_items,
                                                       self._burst_pts):
                x = x0 + vx * 60 * t
                y = y0 + (vy * 70 * t) + 90 * t * t        # «гравитация»
                r = size * (1 - t * 0.6)
                try:
                    self.coords(it, x - r, y - r, x + r, y + r)
                    self.itemconfigure(it, fill=_blend_hex(hue, p["accent"],
                                                           1 - t * 0.8))
                except tk.TclError:
                    pass

        def done():
            self._burst_t = None
            self._burst_pts = []
            self._clear_burst()

        anim.get(self).animate(760, upd, on_done=done, easing=anim.ease_out_quad,
                               key=(id(self), "burst"))

    def _clear_burst(self):
        for it in self._burst_items:
            try:
                self.delete(it)
            except tk.TclError:
                pass
        self._burst_items = []

    # ------------------------------------------------------------- отрисовка
    def _body_color(self):
        p = self.palette
        if not self._enabled:
            return _blend_hex(p["accent"], p["surface"], 0.42)
        color = _blend_hex(p["accent_hi"], p["accent"], self._hv)
        return _blend_hex(p["accent_lo"], color, min(1.0, self._press * 0.55))

    def _apply(self):
        """Обновляет только нужные items (цвета, координаты, картинку)."""
        try:
            w = max(int(self["width"]), self.winfo_width())
            h = int(self["height"])
        except (tk.TclError, ValueError):
            return
        if w <= 2 or h <= 2:
            return
        p = self.palette
        hv = max(0.0, min(1.0, self._hv))
        pr = max(0.0, min(1.0, self._press))
        color = self._body_color()
        lift = (-2.0 * hv + 1.5 * pr) if self._enabled else 0.0
        squash = 1.0 if pr > 0.2 else 0.0
        x1, y1 = 1 + squash, 1 + lift
        x2, y2 = w - 1 - squash, h - 1 + lift

        try:
            # мягкое свечение — та же плашка чуть больше тела
            set_rounded(self, self._halo, 0, 0, w, h, radius=14)
            self.itemconfigure(
                self._halo, state="normal" if hv > 0.01 else "hidden",
                fill=_blend_hex(p["accent_hi"], p["surface"],
                                0.30 * hv if self._enabled else 0.0))
            set_rounded(self, self._rim, 0, 0, w, h, radius=13)
            self.itemconfigure(
                self._rim,
                outline=_blend_hex(p["accent_hi"], p["surface"],
                                   0.62 * hv) if hv > 0.02 else "",
                width=1)
            set_rounded(self, self._body, x1, y1, x2, y2, radius=12)
            self.itemconfigure(self._body, fill=color)
            set_rounded(self, self._edge, x1, y1, x2, y2, radius=12)
            self.itemconfigure(
                self._edge,
                outline=_blend_hex("#ffffff", color, 0.34 * hv) if hv > 0.02 else "",
                width=1)
            cy = h / 2 + lift
            if self._icon_item is not None:
                self.coords(self._icon_item, 27, cy)
            self.coords(self._text_item, 48 if self.icon else 18, cy)
            self.itemconfigure(self._text_item,
                               fill="#ffffff" if self._enabled else p["text_dim"])
        except tk.TclError:
            pass


# ==============================================================
#  Глобальные привязки колеса мыши (безопасные)
# ==============================================================
# bind_all хранит Tcl-команду виджета-владельца. Если владельца уничтожили,
# пока курсор над ним (<Leave> не приходит), привязка остаётся, а команда
# удалена → «invalid command name ...» на каждый поворот колеса.
# Поэтому помним владельца и снимаем привязку при <Destroy>.
_WHEEL_SEQS = ("<MouseWheel>", "<Button-4>", "<Button-5>")
_wheel_owner = {}


def _wheel_claim(owner, handlers):
    for seq, fn in handlers.items():
        owner.bind_all(seq, fn)
        _wheel_owner[seq] = owner


def _wheel_release(owner):
    for seq in _WHEEL_SEQS:
        if _wheel_owner.get(seq) is owner:
            _wheel_owner.pop(seq, None)
            try:
                owner.unbind_all(seq)
            except Exception:
                pass


# ==============================================================
#  Слайдер
# ==============================================================
class GradientSlider(tk.Canvas):
    def __init__(self, master, palette, from_=0, to=100, value=50,
                 command=None, height=28, step=None, **kwargs):
        super().__init__(
            master, height=height,
            bg=palette["surface"], highlightthickness=0,
            cursor="hand2", **kwargs,
        )
        self.palette = palette
        self.from_ = float(from_)
        self.to = float(to)
        self.value = float(value)
        self._command = command
        self._track_y = height / 2
        self._width = 100
        self._hover = False
        self._drag = False
        self._hv = 0.0
        self.on_press = None      # необязательные хуки жеста: перед первым
        self.on_release = None    # изменением и после отпускания кнопки

        if step is None:
            self._step = max(1.0, (self.to - self.from_) / 100.0)
        else:
            self._step = float(step)

        self.bind("<Configure>", self._on_resize)
        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        # слайдер уничтожили под курсором (<Leave> не придёт) — снять bind_all
        self.bind("<Destroy>", lambda e: _wheel_release(self)
                  if e.widget is self else None, add="+")

        self.bind("<Left>",  lambda e: self._nudge(-1))
        self.bind("<Right>", lambda e: self._nudge(+1))
        self.bind("<Home>",  lambda e: self._set(self.from_))
        self.bind("<End>",   lambda e: self._set(self.to))

        try:
            self.configure(takefocus=1)
        except Exception:
            pass

    def set(self, v, notify=True):
        self._set(v, notify=notify)

    def get(self):
        return self.value

    def _set(self, v, notify=True):
        v = max(self.from_, min(self.to, float(v)))
        self.value = v
        self._redraw()
        if notify and self._command:
            self._command(self.value)

    def _nudge(self, direction):
        self._set(self.value + direction * self._step)
        return "break"

    def _on_enter(self, event):
        self._hover = True
        anim.tween_attr(self, "_hv", 1.0, duration=130)
        _wheel_claim(self, {
            "<MouseWheel>": self._on_wheel_global,
            "<Button-4>": lambda e: self._nudge(+1),
            "<Button-5>": lambda e: self._nudge(-1),
        })

    def _on_leave(self, event):
        if self._drag:
            return
        self._hover = False
        anim.tween_attr(self, "_hv", 0.0, duration=130)
        _wheel_release(self)

    def _on_wheel_global(self, event):
        if event.delta > 0:
            self._nudge(+1)
        elif event.delta < 0:
            self._nudge(-1)
        return "break"

    def _on_resize(self, e):
        self._width = e.width
        self._redraw()

    def _on_press(self, e):
        self._drag = True
        if self.on_press:
            self.on_press()
        try:
            self.focus_set()
        except Exception:
            pass
        self._update_from_x(e.x)

    def _on_drag(self, e):
        self._update_from_x(e.x)

    def _on_release(self, e):
        self._drag = False
        if self.on_release:
            self.on_release()

    def _update_from_x(self, x):
        pad = 14
        w = max(1, self._width - pad * 2)
        t = max(0.0, min(1.0, (x - pad) / w))
        new_val = self.from_ + t * (self.to - self.from_)
        self._set(new_val)

    def _redraw(self):
        self.delete("all")
        p = self.palette
        w = max(1, self._width)
        y = self._track_y
        pad = 14

        rounded_rect(self, pad, y - 2, w - pad, y + 2, radius=2,
                     fill=p["surface_hi"], outline="")

        t = (self.value - self.from_) / (self.to - self.from_) \
            if self.to != self.from_ else 0
        progress_x = pad + (w - pad * 2) * t

        if progress_x > pad:
            rounded_rect(self, pad, y - 2, progress_x, y + 2, radius=2,
                         fill=p["accent"], outline="")

        r = 8 + self._hv + (1 if self._drag else 0)
        cx = progress_x
        self.create_oval(cx - r, y - r + 1, cx + r, y + r + 1,
                         fill=p["shadow"], outline="")
        border_color = _blend_hex(p["accent_hi"], p["accent"], self._hv)
        self.create_oval(cx - r, y - r, cx + r, y + r,
                         fill="#ffffff", outline=border_color, width=2)


# ==============================================================
#  IconButton
# ==============================================================
class IconButton(tk.Canvas):
    """Компактная иконка-кнопка: подсветка, подъём 1 px, микро-нажатие.

    Рисуется один раз; кадр меняет только координаты/цвет/картинку."""

    def __init__(self, master, palette, kind="theme", size=36,
                 command=None, tooltip=None, **kwargs):
        super().__init__(
            master, width=size, height=size,
            bg=palette["bg"], highlightthickness=0,
            cursor="hand2", **kwargs,
        )
        self.palette = palette
        self.size = size
        self.kind = kind
        self._command = command
        self._hover = False
        self._hv = 0.0
        self._press = 0.0
        self._enabled = True
        self._pressed = False
        self._icon_key = None

        self._bg = rounded_rect(self, 3, 3, size - 3, size - 3, radius=9,
                                fill=palette["bg"], outline="")
        self.itemconfigure(self._bg, state="hidden")
        self._icon_item = self.create_image(size / 2, size / 2, anchor="center")

        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self._apply()

        if tooltip:
            Tooltip(self, tooltip, palette)

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        if not self._enabled:
            self._pressed = False
            self._press = 0.0
            anim.get(self).cancel((id(self), "_hv"))
        try:
            self.configure(cursor="hand2" if self._enabled else "arrow")
        except tk.TclError:
            pass
        self._apply()

    def _on_press(self, e):
        if not self._enabled:
            return
        self._pressed = True
        anim.tween_attr(self, "_press", 1.0, duration=70,
                        easing=anim.ease_out_quad, redraw=self._apply)

    def _on_release(self, e):
        was = self._pressed
        self._pressed = False
        anim.tween_attr(self, "_press", 0.0, duration=140,
                        easing=anim.ease_out_cubic, redraw=self._apply)
        inside = 0 <= e.x <= self.size and 0 <= e.y <= self.size
        if was and inside and self._enabled and self._command:
            self._command()

    def _set_hover(self, h):
        if not self._enabled:
            return
        self._hover = h
        anim.tween_attr(self, "_hv", 1.0 if h else 0.0, duration=120,
                        redraw=self._apply)

    def _apply(self):
        p = self.palette
        s = self.size
        hv = max(0.0, min(1.0, self._hv))
        pr = max(0.0, min(1.0, self._press))
        lift = -1.0 * hv + 1.0 * pr
        if hv > 0.01:
            self.itemconfigure(self._bg, state="normal",
                               fill=_blend_hex(p["surface_alt"], p["bg"], hv))
            self.coords(self._bg, *rounded_points(3, 3 + lift, s - 3,
                                                  s - 3 + lift, radius=9))
        else:
            self.itemconfigure(self._bg, state="hidden")
        color = _blend_hex(p["text"], p["text_dim"], hv)
        self.coords(self._icon_item, s / 2, s / 2 + lift)
        key = color
        if key != self._icon_key:
            try:
                self._icon_img = icons.tk_icon(self.kind, 18, color)
                self.itemconfigure(self._icon_item, image=self._icon_img)
                self._icon_key = key
            except Exception:
                pass


# ==============================================================
#  Слот под фото
# ==============================================================
class Slot(tk.Canvas):
    """Ячейка фото: миниатюра, номер ячейки или плейсхолдер «перетащите фото».

    Размер ячейки меняется зумом сетки (``set_size``) — поэтому W/H/RADIUS
    хранятся в экземпляре, а не только в классе. Рамка умеет показывать
    магентовую подсветку при перетаскивании файла прямо в ячейку.
    """

    W = 168
    H = 168
    RADIUS = 14

    def __init__(self, master, palette, index,
                 on_click, on_right_click, on_double_click, size=None):
        self.size_px = max(72, int(size if size is not None else self.W))
        self.W = self.H = self.size_px
        self.RADIUS = max(8, int(round(self.size_px * 0.083)))
        super().__init__(
            master, width=self.W, height=self.H,
            bg=palette["surface"], highlightthickness=0,
            cursor="hand2",
        )
        self.palette = palette
        self.index = index
        self.state = "empty"
        self.hover = False
        self.selected = False
        self.marked = False        # отмечен для массового удаления
        self.drop_hint = False     # над ячейкой тащат файл из Проводника
        self.thumb = None
        self._hv = 0.0             # плавное наведение 0..1
        self._sel = 0.0            # плавная подсветка выбора 0..1
        self._mark = 0.0           # плавная подсветка «отмечен» 0..1
        self._flash = 0.0          # вспышка при появлении фото 1→0
        self._reveal = 1.0         # проявление миниатюры 0→1

        self.bind("<Button-1>", on_click)
        self.bind("<Button-3>", on_right_click)
        self.bind("<Double-Button-1>", on_double_click)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self._redraw()

    # ------------------------------------------------------------------ размер
    def set_size(self, size):
        """Сменить размер ячейки (зум сетки). Миниатюру перерисует app."""
        size = max(72, int(size))
        if size == self.size_px:
            return
        self.size_px = size
        self.W = self.H = size
        self.RADIUS = max(8, int(round(size * 0.083)))
        try:
            self.configure(width=size, height=size)
        except tk.TclError:
            return
        self._redraw()

    def set_drop_hint(self, on):
        """Подсветка «сюда можно бросить фото» (магента, двойная рамка)."""
        on = bool(on)
        if on == self.drop_hint:
            return
        self.drop_hint = on
        self._redraw()

    def _font(self, size, bold=False):
        return ("Segoe UI", max(7, int(size)), "bold") if bold else \
            ("Segoe UI", max(7, int(size)))

    def _on_enter(self, _):
        self.hover = True
        anim.tween_attr(self, "_hv", 1.0, duration=120)

    def _on_leave(self, _):
        self.hover = False
        anim.tween_attr(self, "_hv", 0.0, duration=170)

    def set_thumb(self, photo_image, animate=False):
        had = self.state == "filled"
        self.thumb = photo_image
        self.state = "filled" if photo_image else "empty"
        if photo_image is not None and animate and not had:
            self.play_reveal()
        else:
            self._redraw()

    def play_reveal(self):
        """Миниатюра проявляется, по рамке пробегает вспышка акцентного цвета."""
        self._reveal = 0.0
        self._flash = 1.0
        a = anim.get(self)
        a.animate(300, self._set_reveal, key=(id(self), "reveal"),
                  easing=anim.ease_out_cubic)
        a.animate(460, self._set_flash, key=(id(self), "flash"),
                  easing=anim.ease_out_quad)

    def _set_reveal(self, t):
        self._reveal = t
        self._redraw()

    def _set_flash(self, t):
        self._flash = 1.0 - t
        self._redraw()

    def update_border(self, selected=False):
        selected = bool(selected)
        if selected != self.selected:
            self.selected = selected
            anim.tween_attr(self, "_sel", 1.0 if selected else 0.0,
                            duration=170, easing=anim.ease_out_cubic)
        else:
            self._redraw()

    def set_marked(self, marked):
        marked = bool(marked)
        if marked != self.marked:
            self.marked = marked
            anim.tween_attr(self, "_mark", 1.0 if marked else 0.0,
                            duration=150, easing=anim.ease_out_cubic)

    def _redraw(self):
        try:
            self.delete("all")
        except tk.TclError:
            return
        p = self.palette
        w, h = self.W, self.H
        r = self.RADIUS
        hv = max(0.0, min(1.0, self._hv))
        sel = max(0.0, min(1.0, self._sel))
        mark = max(0.0, min(1.0, self._mark))

        # базовая рамка/фон с наведением, затем плавно «включаются» выбор и метка
        bc = _blend_hex(p["accent_hi"], p["slot_border"], hv)
        bw = 1
        bg = _blend_hex(p["surface_hi"], p["slot_bg"], hv)
        if mark > 0.001:
            bc = _blend_hex(p["danger"], bc, mark)
            bg = _blend_hex(_blend_hex(p["danger"], p["slot_bg"], 0.10), bg, mark)
            bw = max(bw, 1 + round(mark))
        if sel > 0.001:
            bc = _blend_hex(p["accent"], bc, sel)
            bg = _blend_hex(p["accent_soft"], bg, sel)
            bw = max(bw, 1 + round(sel))

        if self._flash > 0.01 and not self.selected and not self.marked:
            bc = _blend_hex(p["accent_hi"], bc, self._flash)
            bw = 2

        # Магентовая подсветка при перетаскивании файла из Проводника:
        # двойная рамка + лёгкая заливка, чтобы ячейка читалась как цель.
        if self.drop_hint:
            magenta = p.get("magenta", p["accent"])
            bc = _blend_hex(magenta, bc, 0.95)
            bg = _blend_hex(_blend_hex(magenta, p["slot_bg"], 0.14), bg, 0.78)
            bw = max(bw, 2)

        rounded_rect(self, 1, 1, w - 1, h - 1, radius=r,
                     fill=bg, outline=bc, width=bw)

        if self.state == "filled" and self.thumb:
            self.create_image(w / 2, h / 2, image=self.thumb, anchor="center")
            if self._reveal < 0.999:
                # fade-in: «завеса» цвета слота с убывающей штриховкой
                stip = ("gray75" if self._reveal < 0.25 else
                        "gray50" if self._reveal < 0.55 else
                        "gray25" if self._reveal < 0.85 else "gray12")
                self.create_rectangle(3, 3, w - 3, h - 3, fill=bg,
                                      outline="", stipple=stip)
            self._draw_number_badge(w, h)
        else:
            cx, cy = w / 2, h / 2
            color = _blend_hex(p["accent"], p["text_faint"], hv)
            lift = 3 * hv                               # плюс «подпрыгивает»
            # неоновый плюс: «включается» при наведении
            glow = round(min(1.0, hv * 1.1) * 4) / 4.0
            icons.draw_neon(self, "plus", cx, cy - h * 0.16 - lift,
                            size=max(18, int(w * 0.15)),
                            color=neon_color(icons.NEON["violet"],
                                             p["text_faint"], glow),
                            glow=glow)
            tc = _blend_hex(p["text"], p["text_dim"], hv)
            if self.drop_hint:
                tc = p.get("magenta", p["accent"])
            self.create_text(cx, cy + h * 0.11,
                             text="Перетащите фото",
                             fill=tc, font=self._font(max(7, int(w / 17))))
            # номер ячейки — всегда виден, даже когда ячейка пустая
            self.create_text(cx, cy + h * 0.29,
                             text=f"ЯЧЕЙКА {self.index + 1}",
                             fill=p["text_faint"],
                             font=self._font(max(7, int(w / 24)), bold=True))

        if self.marked:
            # галочка-бейдж в правом верхнем углу
            bx, by, br = w - 20, 20, 11
            self.create_oval(bx - br, by - br, bx + br, by + br,
                             fill=p["danger"], outline="")
            self.create_line(bx - 5, by, bx - 1, by + 4, bx + 5, by - 4,
                             fill="#ffffff", width=2, capstyle="round",
                             joinstyle="round")

    def _draw_number_badge(self, w, h):
        """Номер ячейки поверх миниатюры: тёмная плашка и моно-цифры."""
        p = self.palette
        text = f"№{self.index + 1}"
        pad_x, pad_y = 5, 2
        bw = max(20, 8 * len(text) + 2 * pad_x)
        bh = max(15, int(round(w * 0.09)) + 2 * pad_y)
        x, y = 7, 7
        rounded_rect(self, x, y, x + bw, y + bh, radius=4,
                     fill=p.get("bg", p["slot_bg"]),
                     outline=p.get("border_hi", p["slot_border"]), width=1)
        self.create_text(x + bw / 2, y + bh / 2, text=text,
                         fill=p.get("cyan", p["accent_hi"]),
                         font=self._font(max(7, int(bh * 0.55)), bold=True))


# ==============================================================
#  ColorSwatch
# ==============================================================
class ColorSwatch(tk.Canvas):
    def __init__(self, master, palette, color="#ffffff", size=40,
                 command=None, **kwargs):
        super().__init__(
            master, width=size, height=size,
            bg=palette["surface"], highlightthickness=0,
            cursor="hand2", **kwargs,
        )
        self.palette = palette
        self.size = size
        self.color = color
        self._command = command
        self._hover = False
        self._hv = 0.0

        self.bind("<Button-1>", lambda e: command() if command else None)
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self._redraw()

    def set_color(self, color):
        self.color = color
        self._redraw()

    def _set_hover(self, h):
        self._hover = h
        anim.tween_attr(self, "_hv", 1.0 if h else 0.0, duration=140)

    def _redraw(self):
        self.delete("all")
        p = self.palette
        s = self.size
        border = _blend_hex(p["accent"], p["border"], self._hv)
        bw = 2 if self._hv > 0.5 else 1
        rounded_rect(self, 1, 1, s - 1, s - 1, radius=8,
                     fill="", outline=border, width=bw)
        pad = 5
        rounded_rect(self, pad, pad, s - pad, s - pad, radius=5,
                     fill=self.color, outline="")
        try:
            h = self.color.lstrip("#")
            r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
            if r + g + b > 600:
                rounded_rect(self, pad, pad, s - pad, s - pad, radius=5,
                             fill="", outline=p["border"], width=1)
        except Exception:
            pass


# ==============================================================
#  HoverButton
# ==============================================================
class HoverButton(tk.Button):
    def __init__(self, master, normal_bg, hover_bg,
                 normal_fg=None, hover_fg=None, **kwargs):
        kwargs.setdefault("bd", 0)
        kwargs.setdefault("relief", "flat")
        kwargs.setdefault("highlightthickness", 0)
        kwargs.setdefault("cursor", "hand2")
        super().__init__(
            master, bg=normal_bg,
            fg=normal_fg or kwargs.pop("fg", "#ffffff"),
            activebackground=hover_bg,
            activeforeground=hover_fg or kwargs.pop("activeforeground", "#ffffff"),
            **kwargs,
        )
        self._normal_bg = normal_bg
        self._hover_bg = hover_bg
        self._normal_fg = normal_fg
        self._hover_fg = hover_fg
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)

    def _on_enter(self, _):
        anim.animate_color(self, None, self._hover_bg, ms=110, prop="bg",
                           key=(id(self), "hover_bg"))
        if self._hover_fg:
            anim.animate_color(self, None, self._hover_fg, ms=110, prop="fg",
                               key=(id(self), "hover_fg"))

    def _on_leave(self, _):
        anim.animate_color(self, None, self._normal_bg, ms=150, prop="bg",
                           key=(id(self), "hover_bg"))
        if self._normal_fg:
            anim.animate_color(self, None, self._normal_fg, ms=150, prop="fg",
                               key=(id(self), "hover_fg"))


# ==============================================================
#  Колесо мыши для прокручиваемых Canvas
# ==============================================================
def enable_mousewheel(canvas):
    def _on_wheel(event):
        if event.delta:
            canvas.yview_scroll(int(-event.delta / 120), "units")
        return "break"

    def _on_wheel_linux_up(event):
        canvas.yview_scroll(-1, "units")
        return "break"

    def _on_wheel_linux_down(event):
        canvas.yview_scroll(1, "units")
        return "break"

    def _on_enter(event):
        _wheel_claim(canvas, {
            "<MouseWheel>": _on_wheel,
            "<Button-4>": _on_wheel_linux_up,
            "<Button-5>": _on_wheel_linux_down,
        })

    def _on_leave(event):
        _wheel_release(canvas)

    def _on_destroy(event):
        if event.widget is canvas:
            _wheel_release(canvas)

    canvas.bind("<Enter>", _on_enter, add="+")
    canvas.bind("<Leave>", _on_leave, add="+")
    canvas.bind("<Destroy>", _on_destroy, add="+")


# ==============================================================
#  Плавно прокручиваемая область (сетка фото, панель инструментов)
# ==============================================================
class SmoothScrollFrame(tk.Frame):
    """Область с вертикальной прокруткой: колесо/клавиши и плавный ход.

    Полоса прокрутки появляется только когда содержимое не помещается.
    Колесо обрабатывается прямой привязкой ко всем детям (а не bind_all),
    поэтому две такие области рядом не перехватывают событие друг у друга.
    """

    def __init__(self, master, palette, bg=None, height=200,
                 step=0.075, **kwargs):
        self.palette = palette
        self._bg = bg or palette.get("surface", palette.get("bg", "#111"))
        super().__init__(master, bg=self._bg, **kwargs)
        self._step = float(step)
        self._anim = anim.get(self)
        self._scroll_key = (id(self), "smooth-scroll")
        self._bar_visible = True

        self.canvas = tk.Canvas(self, bg=self._bg, height=height,
                                highlightthickness=0, bd=0, takefocus=1)
        self.vbar = ttk.Scrollbar(self, orient="vertical",
                                  command=self._on_scrollbar)
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.vbar.pack(side=tk.RIGHT, fill=tk.Y)

        self.inner = tk.Frame(self.canvas, bg=self._bg)
        self._win = self.canvas.create_window((0, 0), window=self.inner,
                                              anchor="nw")
        self.canvas.configure(yscrollcommand=self._on_yview)

        self.inner.bind("<Configure>", self._on_inner)
        self.canvas.bind("<Configure>", self._on_canvas)
        self.canvas.bind("<Destroy>", self._on_destroy, add="+")

        for seq, fn in (("<Prior>", lambda e: self.scroll_page(-1)),
                        ("<Next>", lambda e: self.scroll_page(1)),
                        ("<Home>", lambda e: self.scroll_home()),
                        ("<End>", lambda e: self.scroll_end()),
                        ("<Up>", lambda e: self.scroll_units(-1)),
                        ("<Down>", lambda e: self.scroll_units(1)),
                        ("<Button-1>", lambda e: self.canvas.focus_set())):
            try:
                self.canvas.bind(seq, fn)
            except tk.TclError:
                pass
        self.bind_wheel_tree()

    # ----------------------------------------------------------- геометрия
    def _on_inner(self, _event=None):
        try:
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        except tk.TclError:
            return
        self._sync_bar()

    def _on_canvas(self, event):
        try:
            # содержимое всегда по ширине области — горизонтального скролла нет
            self.canvas.itemconfigure(self._win, width=max(1, event.width))
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        except tk.TclError:
            return
        self._sync_bar()

    def _on_yview(self, first, last):
        try:
            self.vbar.set(first, last)
        except tk.TclError:
            return
        self._sync_bar()

    def _sync_bar(self):
        """Скрыть/показать полосу: она нужна только при переполнении."""
        try:
            first, last = self.canvas.yview()
        except tk.TclError:
            return
        need = first > 0.001 or last < 0.999
        if need == self._bar_visible:
            return
        self._bar_visible = need
        try:
            if need:
                self.vbar.pack(side=tk.RIGHT, fill=tk.Y)
            else:
                self.vbar.pack_forget()
        except tk.TclError:
            pass

    def _on_scrollbar(self, *args):
        try:
            if args and args[0] == "moveto":
                self.canvas.yview_moveto(float(args[1]))
            elif args and args[0] == "scroll":
                self.canvas.yview_scroll(int(args[1]), args[2])
        except (tk.TclError, ValueError, IndexError):
            pass
        self._sync_bar()

    # ------------------------------------------------------------- прокрутка
    def _walk(self, widget):
        yield widget
        try:
            children = widget.winfo_children()
        except tk.TclError:
            children = []
        for child in children:
            yield from self._walk(child)

    def bind_wheel_tree(self, widget=None):
        """Привязать колесо ко всем детям (вызывать после пересборки сетки)."""
        for child in self._walk(widget or self.inner):
            if getattr(child, "_pe_scroll_bound", False):
                continue
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                try:
                    child.bind(seq, self._on_wheel, add="+")
                except tk.TclError:
                    pass
            try:
                child._pe_scroll_bound = True
            except Exception:
                pass

    def _on_wheel(self, event):
        delta = getattr(event, "delta", 0)
        if delta:
            self.scroll_units(-delta / 120.0)
        else:
            num = getattr(event, "num", 0)
            self.scroll_units(-1 if num == 4 else 1)
        return "break"

    def scroll_units(self, units):
        """Плавный сдвиг на ``units`` «щелчков» колеса (дробные допустимы)."""
        try:
            first, last = self.canvas.yview()
        except tk.TclError:
            return
        span = last - first
        if span >= 0.999:
            return
        start = first
        target = max(0.0, min(1.0 - span, first + units * self._step))
        if abs(target - start) < 0.0005:
            return

        def upd(t):
            try:
                self.canvas.yview_moveto(start + (target - start) * t)
            except tk.TclError:
                pass

        self._anim.animate(110, upd, key=self._scroll_key,
                           easing=anim.ease_out_quad, target=self.canvas)

    def scroll_page(self, direction):
        try:
            first, last = self.canvas.yview()
        except tk.TclError:
            return "break"
        span = last - first
        if span >= 0.999:
            return "break"
        self.scroll_units(direction * 4)
        return "break"

    def scroll_home(self):
        try:
            self.canvas.yview_moveto(0.0)
        except tk.TclError:
            pass
        return "break"

    def scroll_end(self):
        try:
            self.canvas.yview_moveto(1.0)
        except tk.TclError:
            pass
        return "break"

    def _on_destroy(self, event):
        if event.widget is self.canvas:
            try:
                self._anim.cancel(self._scroll_key)
            except Exception:
                pass


# ==============================================================
#  HUD-индикатор прогресса (длинные операции: экспорт, сборка)
# ==============================================================
class HudProgressBar(tk.Canvas):
    """Тонкая полоса прогресса с неоновым заполнением и «искрой» на конце."""

    def __init__(self, master, palette, height=6, color=None, **kwargs):
        self.palette = palette
        self._color = color or palette.get("accent", "#22D3EE")
        self._value = 0.0
        super().__init__(master, height=max(4, int(height)),
                         bg=palette.get("surface", palette.get("bg", "#111")),
                         highlightthickness=0, bd=0, **kwargs)
        self.bind("<Configure>", lambda e: self._redraw())

    def set(self, value):
        value = max(0.0, min(1.0, float(value)))
        if abs(value - self._value) < 0.0005:
            return
        self._value = value
        self._redraw()

    def get(self):
        return self._value

    def _redraw(self):
        try:
            self.delete("all")
        except tk.TclError:
            return
        p = self.palette
        w = max(1, self.winfo_width())
        h = max(1, self.winfo_height())
        cy = h / 2
        rounded_rect(self, 0, cy - 2, w, cy + 2, radius=2,
                     fill=p.get("surface_hi", p.get("border", "#333")),
                     outline="")
        if self._value <= 0:
            return
        fill_w = max(2.0, (w - 2) * self._value)
        rounded_rect(self, 0, cy - 2, fill_w, cy + 2, radius=2,
                     fill=self._color, outline="")
        if fill_w > 8:
            self.create_oval(fill_w - 3, cy - 3, fill_w + 3, cy + 3,
                             fill="#ffffff", outline="")


# ==============================================================
#  Анимированный неоновый статус-бар
# ==============================================================
class _Particle:
    """Частица статус-бара.

    Раньше она возрождалась по истечении «жизни» (≈1–2 с) и успевала пролететь
    максимум ~100 px, поэтому все частицы кучковались у левого края. Теперь
    жизнь влияет только на мерцание, а возрождение — когда частица вылетела
    за правый край.
    """
    __slots__ = ("x", "y", "vx", "vy", "size", "alpha", "phase")

    def __init__(self, w, h, spread=True):
        self._respawn(w, h, spread)

    def _respawn(self, w, h, spread=False):
        self.x = random.uniform(0, w) if spread else -4.0
        self.y = random.uniform(h * 0.2, h * 0.8)
        self.vx = random.uniform(0.4, 1.6)
        self.vy = random.uniform(-0.12, 0.12)
        self.size = random.uniform(1.0, 2.2)
        self.alpha = random.uniform(0.3, 0.7)
        self.phase = random.random()

    def step(self, w, h, dt=1.0):
        self.x += self.vx * dt
        self.y += self.vy * dt
        self.phase = (self.phase + 0.02 * dt) % 1.0
        if self.y < h * 0.15 or self.y > h * 0.85:
            self.vy = -self.vy
        if self.x > w + 4:
            self._respawn(w, h)

    @property
    def twinkle(self):
        return 0.6 + 0.4 * math.sin(self.phase * 2 * math.pi)


class _PulseRing:
    __slots__ = ("r", "max_r", "alpha", "color")

    def __init__(self, color, max_r=22):
        self.r = 6.0
        self.max_r = max_r
        self.alpha = 0.9
        self.color = color

    def step(self):
        self.r += 1.4
        self.alpha -= 0.045

    @property
    def dead(self):
        return self.alpha <= 0 or self.r >= self.max_r


class AnimatedStatusBar(tk.Canvas):
    _STATE_COLORS = {
        "ready":   ("success", "#4ade80"),
        "busy":    ("accent",  "#7c7cff"),
        "error":   ("danger",  "#f87171"),
        "success": ("success", "#4ade80"),
    }

    def __init__(self, master, palette, height=34, **kwargs):
        super().__init__(
            master, height=height, bg=palette["bg"],
            highlightthickness=0, **kwargs,
        )
        self.palette = palette
        self.height = height
        self._width = 800

        self._text = "Готово"
        self._state = "ready"
        self._prev_state = "ready"
        self._progress = None
        self._pre_progress_state = "ready"
        self._metrics = []
        self._shown = {}        # отображаемые (анимируемые) значения счётчиков

        self._phase = 0.0
        self._wave_pos = 0.0
        self._ripple = 0.0

        self._particles = [_Particle(self._width, self.height) for _ in range(14)]
        self._rings = []

        self._job = None
        self._running = True
        self._error_count = 0

        self.bind("<Configure>", self._on_resize)
        self.bind("<Destroy>", self._on_destroy)
        self.bind("<Map>", lambda e: self._kick(), add="+")

        self._kick()

    def set_status(self, text, state="ready"):
        if state != self._state:
            self._prev_state = self._state
            self._ripple = 1.0
            color_key, _ = self._STATE_COLORS.get(state, ("accent", "#7c7cff"))
            color = self.palette.get(color_key, self.palette["accent"])
            self._rings.append(_PulseRing(color, max_r=self.height))

        self._text = text
        self._state = state
        self._kick()

    def set_progress(self, value):
        was_none = self._progress is None
        will_be_none = value is None

        if not was_none and will_be_none:
            prev = self._pre_progress_state
            if prev != self._state:
                self._prev_state = self._state
                self._ripple = 1.0
                color_key, _ = self._STATE_COLORS.get(prev, ("accent", "#7c7cff"))
                color = self.palette.get(color_key, self.palette["accent"])
                self._rings.append(_PulseRing(color, max_r=self.height))
            self._state = prev
            self._progress = None
        elif was_none and not will_be_none:
            if self._state != "busy":
                self._pre_progress_state = self._state
                self._prev_state = self._state
                self._ripple = 1.0
                color = self.palette.get("accent", "#7c7cff")
                self._rings.append(_PulseRing(color, max_r=self.height))
            self._state = "busy"
            self._progress = value
        else:
            self._progress = value
        self._kick()

    def set_metrics(self, metrics):
        self._metrics = list(metrics)
        self._kick()

    # ---------------------------------------------------- ленивый таймер
    def _counters_moving(self):
        for k, v in self._metrics:
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                continue
            if abs(self._shown.get(k, 0) - v) > 0.05:
                return True
        return False

    def _needs_frames(self):
        """Кадры нужны только когда что-то реально меняется."""
        return bool(self._running and (
            self._state == "busy" or self._ripple > 0 or self._rings
            or self._counters_moving()))

    def _kick(self):
        """Разбудить таймер (или нарисовать статичный кадр, если он не нужен)."""
        if not self._running:
            return
        if self._needs_frames():
            self._schedule_tick()
        else:
            self._redraw()

    def _advance_counters(self):
        """Числа плавно «докручиваются» до нового значения (count-up)."""
        for k, v in self._metrics:
            if not isinstance(v, (int, float)):
                continue
            cur = self._shown.get(k, 0)
            if anim.effects_enabled():
                nxt = cur + (v - cur) * 0.35
                self._shown[k] = v if abs(v - nxt) < 0.05 else nxt
            else:
                self._shown[k] = v

    def stop(self):
        self._running = False
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except Exception:
                pass
            self._job = None

    def _schedule_tick(self):
        if not self._running or self._job is not None:
            return
        try:
            self._job = self.after(50, self._tick)
        except Exception:
            self._job = None

    def _tick(self):
        self._job = None
        if not self._running:
            return

        try:
            if not self.winfo_exists():
                self.stop()
                return

            if not self.winfo_ismapped():
                # окно свёрнуто/раздел скрыт — таймер останавливаем совсем
                return

            self._phase = (self._phase + 0.035) % 1.0
            if self._state == "busy":
                self._wave_pos = (self._wave_pos + 0.018) % 1.0

            if self._ripple > 0:
                self._ripple = max(0.0, self._ripple - 0.05)

            for pt in self._particles:
                pt.step(self._width, self.height)

            for ring in self._rings:
                ring.step()
            self._rings = [r for r in self._rings if not r.dead]

            self._advance_counters()
            self._redraw()
            self._error_count = 0

        except tk.TclError:
            self.stop()
            return
        except Exception as e:
            self._error_count += 1
            if self._error_count <= 3:
                print(f"[statusbar] tick error: {e}")
            if self._error_count > 100:
                self.stop()
                return

        if self._needs_frames():
            self._schedule_tick()

    def _on_destroy(self, event):
        if event.widget is self:
            self.stop()

    def _on_resize(self, e):
        self._width = e.width
        for pt in self._particles:
            if pt.x > self._width:
                pt.x = random.uniform(0, self._width)
        self._redraw()
        self._kick()

    def _redraw(self):
        self.delete("all")
        p = self.palette
        w, h = self._width, self.height
        cy = h / 2
        if w <= 0 or h <= 0:
            return

        color_key, _ = self._STATE_COLORS.get(self._state, ("accent", "#7c7cff"))
        state_color = p.get(color_key, p["accent"])

        self.create_rectangle(0, 0, w, h, fill=p["bg"], outline="")

        if self._ripple > 0:
            ripple_alpha = self._ripple * 0.12
            steps = 32
            for i in range(steps):
                t = i / (steps - 1)
                a = ripple_alpha * (1 - t) * self._ripple
                if a <= 0.005:
                    continue
                x1 = int(t * w)
                x2 = int((t + 1/steps) * w) + 1
                mixed = _blend_hex(state_color, p["bg"], a)
                self.create_rectangle(x1, 0, x2, h,
                                      fill=mixed, outline=mixed)

        for pt in self._particles:
            if pt.x < -2 or pt.x > w + 2:
                continue
            alpha = pt.alpha * pt.twinkle
            if alpha <= 0.02:
                continue
            color = _blend_hex(state_color, p["bg"], alpha * 0.85)
            r = pt.size
            self.create_oval(pt.x - r, pt.y - r, pt.x + r, pt.y + r,
                             fill=color, outline="")

        if self._state == "busy":
            marker_w = max(110, w // 5)
            marker_x = int(self._wave_pos * (w + marker_w)) - marker_w

            for mult, height_px, _ in [(1.0, 2, 1.0), (0.5, 4, 1.4), (0.25, 6, 2.0)]:
                segments = 32
                for i in range(segments):
                    t = i / (segments - 1)
                    fall = 1 - abs(t - 0.5) * 2
                    alpha = max(0.0, min(1.0, fall * fall * 0.7 * mult))
                    if alpha <= 0.02:
                        continue
                    seg_w = marker_w / segments
                    x1 = marker_x + i * seg_w
                    x2 = x1 + seg_w + 1
                    if x2 < 0 or x1 > w:
                        continue
                    mixed = _blend_hex(p["accent"], p["bg"], alpha)
                    self.create_rectangle(x1, 0, x2, height_px,
                                          fill=mixed, outline=mixed)

            head_x = marker_x + marker_w * 0.5
            if 0 <= head_x <= w:
                glow_r = 8
                for gr in range(glow_r, 0, -2):
                    a = 0.08 + 0.06 * (glow_r - gr) / glow_r
                    g_col = _blend_hex("#ffffff", p["bg"], a)
                    self.create_oval(head_x - gr, cy - gr,
                                     head_x + gr, cy + gr,
                                     fill=g_col, outline="")
                self.create_oval(head_x - 2, cy - 2, head_x + 2, cy + 2,
                                 fill="#ffffff", outline="")

        for ring in self._rings:
            color = _blend_hex(ring.color, p["bg"], ring.alpha)
            self.create_oval(20 - ring.r, cy - ring.r,
                             20 + ring.r, cy + ring.r,
                             outline=color, width=1)

        if self._state == "ready":
            pulse = 4 + abs(math.sin(self._phase * math.pi)) * 1.0
        elif self._state == "busy":
            pulse = 4 + abs(math.sin(self._phase * math.pi)) * 2.2
        elif self._state == "error":
            pulse = 5 + abs(math.sin(self._phase * math.pi * 2)) * 1.5
        else:
            pulse = 6

        for layer, alpha in [(2.4, 0.10), (1.8, 0.18), (1.3, 0.30)]:
            glow = _blend_hex(state_color, p["bg"], alpha)
            r = pulse * layer
            self.create_oval(20 - r, cy - r, 20 + r, cy + r,
                             fill=glow, outline="")
        self.create_oval(20 - pulse, cy - pulse,
                         20 + pulse, cy + pulse,
                         fill=state_color, outline="")
        self.create_oval(20 - pulse * 0.35, cy - pulse * 0.35,
                         20 + pulse * 0.35, cy + pulse * 0.35,
                         fill=_blend_hex("#ffffff", state_color, 0.6),
                         outline="")

        text_x = 40
        self.create_text(
            text_x, cy, text=self._text, anchor="w",
            fill=p["text"], font=("Segoe UI", 9),
        )

        if self._progress is not None and self._progress > 0:
            approx_text_w = len(self._text) * 7 + 40
            bar_left = text_x + approx_text_w
            bar_right = w - 12

            if self._metrics:
                metrics_w = sum(
                    max(70, len(str(v)) * 7 + len(str(k)) * 6 + 30)
                    for k, v in self._metrics
                )
                bar_right -= metrics_w

            if bar_right - bar_left > 60:
                bar_h = 4
                bar_y = cy - bar_h / 2
                fill_w = int((bar_right - bar_left) * self._progress)

                rounded_rect(self, bar_left, bar_y,
                             bar_right, bar_y + bar_h, radius=2,
                             fill=p["surface_hi"], outline="")

                if fill_w > 0:
                    glow_color = _blend_hex(p["accent"], p["bg"], 0.3)
                    rounded_rect(self, bar_left, bar_y - 3,
                                 bar_left + fill_w, bar_y + bar_h + 3,
                                 radius=3, fill="", outline=glow_color, width=2)

                    rounded_rect(self, bar_left, bar_y,
                                 bar_left + fill_w, bar_y + bar_h,
                                 radius=2, fill=p["accent"], outline="")

                    if fill_w > 4:
                        rounded_rect(self, bar_left + 1, bar_y + 1,
                                     bar_left + fill_w - 1, bar_y + 2,
                                     radius=1,
                                     fill=_blend_hex("#ffffff", p["accent"], 0.4),
                                     outline="")

                    tip_x = bar_left + fill_w
                    self.create_oval(tip_x - 3, cy - 3, tip_x + 3, cy + 3,
                                     fill="#ffffff", outline="")

        if self._metrics:
            x = w - 16
            for label, value in reversed(self._metrics):
                shown = self._shown.get(label, value)
                moving = isinstance(value, (int, float)) and abs(shown - value) > 0.05
                text = str(int(round(shown))) if isinstance(value, (int, float)) \
                    else str(value)
                self.create_text(
                    x, cy, text=text, anchor="e",
                    fill=p["accent_hi"] if moving else p["text"],
                    font=("Segoe UI", 9, "bold"),
                )
                # запас по ширине: иначе «готовность» прилипает к «100%»
                value_w = max(24, len(str(value)) * 8 + 6)
                self.create_text(
                    x - value_w - 8, cy, text=label, anchor="e",
                    fill=p["text_faint"], font=("Segoe UI", 8),
                )
                label_w = len(label) * 6 + 8
                x -= (value_w + label_w + 22)

# ==============================================================
#  SegmentedControl — переключатель «один из N» (вместо радиокнопок)
# ==============================================================
class SegmentedControl(tk.Canvas):
    """Сегментированный переключатель с «ползунком», который плавно переезжает
    к выбранному пункту (с лёгким пружинящим эффектом).

    options — список (значение, подпись) или (значение, подпись, иконка).
    Можно связать с tk.StringVar (variable) — тогда он синхронизируется в
    обе стороны, в том числе при изменении переменной снаружи.
    """

    def __init__(self, master, palette, options, value=None, variable=None,
                 command=None, font_size=9, padx=12, pady=5, icon_size=15,
                 **kwargs):
        import tkinter.font as tkfont
        p = palette
        self.p = p
        self.command = command
        self.variable = variable
        self._opts = [tuple(o) + (None,) * (3 - len(o)) for o in options]
        self._font = ("Segoe UI", font_size)
        self._icon_size = icon_size
        self._value = None
        self._hover = None
        self._trace_id = None
        self._pad = 2

        f = tkfont.Font(font=self._font)
        self._cells = {}                 # значение → (x0, x1, подпись, иконка)
        x = self._pad
        for val, label, icon in self._opts:
            w = f.measure(label) + 2 * padx if label else 0
            if icon:
                w += icon_size + (6 if label else 0)
                w = max(w, icon_size + 2 * padx) if not label else w
            self._cells[val] = (x, x + w, label, icon)
            x += w + 2
        self._total_w = x - 2 + self._pad
        self._h = max(f.metrics("linespace"), icon_size) + 2 * pady + 2 * self._pad

        super().__init__(master, width=self._total_w, height=self._h,
                         bg=p["surface"], highlightthickness=0,
                         cursor="hand2", **kwargs)
        first = self._opts[0][0]
        self._tx, self._tw = self._cells[first][0], self._cells[first][1] - self._cells[first][0]
        self.bind("<Button-1>", self._on_click)
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", lambda e: self._set_hover(None))

        if variable is not None:
            self._trace_id = variable.trace_add(
                "write", lambda *a: self._from_variable())
            self.bind("<Destroy>", self._on_destroy, add="+")
            self._from_variable(initial=True)
        else:
            self.set(value if value is not None else first, animate=False)

    # ---- публичный API
    def get(self):
        return self._value

    def set(self, value, notify=False, animate=True):
        if value not in self._cells:
            return
        self._value = value
        x0, x1, _, _ = self._cells[value]
        self._move_thumb(x0, x1 - x0, animate)
        if notify and self.command:
            self.command(value)

    # ---- внутреннее
    def _cell_at(self, x):
        for val, (x0, x1, _, _) in self._cells.items():
            if x0 <= x <= x1 + 1:
                return val
        return None

    def _on_click(self, e):
        v = self._cell_at(e.x)
        if v is not None:
            self._choose(v)

    def _on_motion(self, e):
        self._set_hover(self._cell_at(e.x))

    def _choose(self, value):
        if value == self._value:
            return
        self.set(value)
        if self.variable is not None:
            self.variable.set(value)
        if self.command:
            self.command(value)

    def _from_variable(self, initial=False):
        try:
            v = self.variable.get()
        except Exception:
            return
        if v in self._cells and (initial or v != self._value):
            self.set(v, animate=not initial)

    def _set_hover(self, value):
        if value != self._hover:
            self._hover = value
            self._redraw()

    def _move_thumb(self, x, w, animate):
        sx, sw = self._tx, self._tw
        if not animate or (abs(sx - x) < 0.5 and abs(sw - w) < 0.5):
            self._tx, self._tw = x, w
            self._redraw()
            return

        def upd(t):
            self._tx = sx + (x - sx) * t
            self._tw = sw + (w - sw) * t
            self._redraw()

        anim.get(self).animate(210, upd, easing=anim.ease_out_cubic,
                               on_done=lambda: upd(1.0),
                               key=(id(self), "thumb"))

    def _redraw(self):
        try:
            self.delete("all")
        except tk.TclError:
            return
        p, pad, h = self.p, self._pad, self._h
        rounded_rect(self, 0, 0, self._total_w, h, radius=9,
                     fill=p["surface_alt"], outline="")
        # ползунок: мягкое свечение + сама плашка
        tx, tw = self._tx, self._tw
        # пружинный перелёт не должен вылезать за дорожку
        lo, hi = pad, self._total_w - pad
        right = min(hi, tx + tw)
        tx = max(lo, tx)
        tw = max(4, right - tx)
        rounded_rect(self, tx - 1, pad - 1, tx + tw + 1, h - pad + 1, radius=8,
                     fill=_blend_hex(p["accent"], p["surface_alt"], 0.25), outline="")
        rounded_rect(self, tx, pad, tx + tw, h - pad, radius=7,
                     fill=p["accent"], outline="")
        cy = h / 2
        for val, (x0, x1, label, icon) in self._cells.items():
            # доля ячейки, закрытая ползунком, → плавная смена цвета текста
            over = max(0.0, min(x1, tx + tw) - max(x0, tx)) / max(1.0, x1 - x0)
            idle = p["text"] if val == self._hover else p["text_dim"]
            col = _blend_hex("#ffffff", idle, min(1.0, over * 1.2))
            cx = (x0 + x1) / 2
            if icon:
                isz = self._icon_size
                if label:
                    tw_ = self._text_w(label)
                    start = cx - (isz + 6 + tw_) / 2
                    icons.draw(self, icon, start + isz / 2, cy, size=isz, color=col)
                    self.create_text(start + isz + 6, cy, text=label, anchor="w",
                                     fill=col, font=self._font)
                else:
                    icons.draw(self, icon, cx, cy, size=isz, color=col)
            else:
                self.create_text(cx, cy, text=label, fill=col, font=self._font)

    def _text_w(self, label):
        import tkinter.font as tkfont
        return tkfont.Font(font=self._font).measure(label)

    def _on_destroy(self, event):
        if event.widget is self and self._trace_id is not None:
            try:
                self.variable.trace_remove("write", self._trace_id)
            except Exception:
                pass
            self._trace_id = None


# ==============================================================
#  ChipToggle — кнопка-«чип» с состоянием вкл/выкл (Ж, К, …)
# ==============================================================
class ChipToggle(tk.Label):
    def __init__(self, master, palette, text="", value=False, command=None,
                 font=("Segoe UI", 10, "bold"), width=3, **kwargs):
        super().__init__(master, text=text, font=font, width=width, pady=4,
                         cursor="hand2", bd=0, **kwargs)
        self.p = palette
        self.command = command
        self._on = bool(value)
        self._hv = False
        self.bind("<Button-1>", lambda e: self.toggle())
        self.bind("<Enter>", lambda e: self._hover(True))
        self.bind("<Leave>", lambda e: self._hover(False))
        self._restyle(animate=False)

    def get(self):
        return self._on

    def set(self, value):
        self._on = bool(value)
        self._restyle()

    def toggle(self):
        self._on = not self._on
        self._restyle()
        if self.command:
            self.command(self._on)

    def _hover(self, v):
        self._hv = v
        self._restyle()

    def _restyle(self, animate=True):
        p = self.p
        if self._on:
            bg, fg = p["accent"], "#ffffff"
        elif self._hv:
            bg, fg = p["surface_hi"], p["text"]
        else:
            bg, fg = p["surface_alt"], p["text_dim"]
        if not animate:
            self.configure(bg=bg, fg=fg)
            return
        anim.animate_color(self, None, bg, ms=120, prop="bg",
                           key=(id(self), "chip_bg"))
        anim.animate_color(self, None, fg, ms=120, prop="fg",
                           key=(id(self), "chip_fg"))


# ==============================================================
#  CaptionEntry — поле подписи под слотом (подсказка, подсветка фокуса)
# ==============================================================
class CaptionEntry(tk.Frame):
    def __init__(self, master, palette, textvariable, placeholder="Подпись…",
                 **kwargs):
        p = palette
        super().__init__(master, bg=p["slot_border"], padx=1, pady=1, **kwargs)
        self.p = p
        self.var = textvariable
        inner = tk.Frame(self, bg=p["surface_alt"])
        inner.pack(fill=tk.BOTH, expand=True)
        self.entry = tk.Entry(
            inner, textvariable=textvariable, bg=p["surface_alt"], fg=p["text"],
            insertbackground=p["accent_hi"], relief="flat", bd=0,
            highlightthickness=0, font=("Segoe UI", 9), justify="center",
            selectbackground=p["accent"], selectforeground="#ffffff", width=1)
        self.entry.pack(fill=tk.X, padx=8, pady=6)
        self._ph = tk.Label(inner, text=placeholder, bg=p["surface_alt"],
                            fg=p["text_faint"], font=("Segoe UI", 9),
                            cursor="xterm")
        self._ph.bind("<Button-1>", lambda e: self.entry.focus_set())
        self.entry.bind("<FocusIn>", lambda e: self._focus(True), add="+")
        self.entry.bind("<FocusOut>", lambda e: self._focus(False), add="+")
        self.entry.bind("<Return>", self._next, add="+")
        self._trace_id = textvariable.trace_add(
            "write", lambda *a: self._sync_placeholder())
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._sync_placeholder()

    def _sync_placeholder(self):
        try:
            empty = not self.var.get()
            if empty:
                self._ph.place(relx=0.5, rely=0.5, anchor="center")
            else:
                self._ph.place_forget()
        except tk.TclError:
            pass

    def _focus(self, on):
        try:
            anim.animate_color(self, None,
                               self.p["accent"] if on else self.p["slot_border"],
                               ms=140, prop="bg", key=(id(self), "focus"))
        except tk.TclError:
            pass

    def _next(self, event):
        try:
            nxt = self.entry.tk_focusNext()
            if nxt is not None:
                nxt.focus_set()
        except tk.TclError:
            pass
        return "break"

    def _on_destroy(self, event):
        if event.widget is self:
            try:
                self.var.trace_remove("write", self._trace_id)
            except Exception:
                pass
