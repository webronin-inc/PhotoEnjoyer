"""Окно входа перед запуском программы.

Слева — неоновая «витрина» с плавающим светом, справа — карточка со вкладками
«Вход» и «Регистрация по ключу». После отправки формы идёт видимая цепочка
проверок (связь → версия → аккаунт → лицензия → устройство → часы). Ошибки
показываются понятно и с действием: повторить, скачать обновление, отключить
старое устройство, продлить ключом, работать без сети.
"""
import math
import queue
import random
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from tkinter import ttk

from PIL import Image, ImageDraw, ImageFilter, ImageTk

from .. import anim, branding, fx, hotkeys, icons, legal
from ..account import gate, store
from ..account.api import ApiError, NetworkError
from ..theme import apply_theme
from ..ui_widgets import GradientButton, _blend_hex, rounded_rect
from . import ai_hud

W, H = 960, 620
HERO_W = 480

# Поля карточки и «воздух» вокруг. После правок компоновки карточка — это
# фиксированная шапка сверху, прокручиваемая середина и закреплённый низ,
# поэтому кнопки не могут уехать за край окна ни в одном состоянии.
CARD_PAD_X = 40
CARD_PAD_TOP = 22
CARD_PAD_BOTTOM = 12
CONTENT_MIN_H = 286          # столько места просит середина; при нехватке — скролл
BANNER_LINES = 2             # высота плашки фиксирована, чтобы блок не «прыгал»
MAINT_FALLBACK = ("Сервер обновляется. Скоро снова будет доступен — попробуйте чуть позже.")
ADMIN_DENIED = "Только администратор может войти во время технических работ"
NETWORK_HINT = ("Нет связи с сервером. Проверьте интернет — или продолжите без сети, "
                "если вход уже выполнялся на этом компьютере.")


# ============================================================== HUD-кнопки/ссылки
class _HudAction(tk.Canvas):
    """Кнопка входа в HUD-стиле: градиент/контур, клавиатурный фокус, hover.

    Небольшой локальный компонент: ``ai_hud.HudButton`` рисует кнопку, но не
    умеет показывать фокус с клавиатуры, а экран входа должен проходить по Tab.
    API совместим с прежним GradientButton в тех местах, которые читают тесты:
    ``is_enabled``/``set_enabled``/``invoke``/``cget("text")``.
    """

    def __init__(self, master, p, text="", command=None, *, variant="primary",
                 height=42, accent=None):
        self.p = p
        self.text = str(text or "")
        self.variant = variant
        self._command = command
        self._enabled = True
        self._hover = False
        self._focus = False
        self._accent = accent or (ai_hud.CYAN if variant == "primary"
                                  else ai_hud.MAGENTA)
        self._h = max(24, int(height))
        self._font = ai_hud.font_mono(max(9, int(round(10 * self._scale()))), True)
        super().__init__(master, height=self._h, bg=p["surface"],
                         highlightthickness=0, bd=0, cursor="hand2",
                         takefocus=1)
        self.bind("<Configure>", lambda _e: self._draw(), add="+")
        self.bind("<Enter>", lambda _e: self._set_hover(True), add="+")
        self.bind("<Leave>", lambda _e: self._set_hover(False), add="+")
        self.bind("<FocusIn>", lambda _e: self._set_focus(True), add="+")
        self.bind("<FocusOut>", lambda _e: self._set_focus(False), add="+")
        self.bind("<ButtonPress-1>", self._on_press, add="+")
        self.bind("<ButtonRelease-1>", self._on_release, add="+")
        self.bind("<Return>", lambda _e: (self._invoke(), "break")[1], add="+")
        self.bind("<space>", lambda _e: (self._invoke(), "break")[1], add="+")
        self._draw()

    def _scale(self):
        try:
            return max(0.8, min(1.6, float(self.winfo_toplevel().tk.call(
                "tk", "scaling")) / 1.3346))
        except Exception:
            return 1.0

    def _palette_for_state(self):
        hover = (self._hover or self._focus) and self._enabled
        if not self._enabled:
            return (ai_hud.mix(self.p["surface"], ai_hud.BORDER, 0.35),
                    ai_hud.DIM)
        if self.variant == "primary":
            return (ai_hud.mix(self._accent, "#ffffff", 0.18 if hover else 0.0),
                    "#04141A")
        if self.variant == "danger":
            return (ai_hud.mix(self.p["surface"], ai_hud.RED, 0.18 if hover else 0.08),
                    ai_hud.RED)
        return (ai_hud.mix(self.p["surface"], self._accent, 0.10 if hover else 0.0),
                ai_hud.TEXT if hover else ai_hud.MUTED)

    def _draw(self, _event=None):
        try:
            w = max(1, self.winfo_width())
            h = max(1, self.winfo_height())
        except tk.TclError:
            return
        fill, fg = self._palette_for_state()
        self.delete("all")
        if self.variant == "primary" and self._enabled:
            top = ai_hud.mix(self._accent, "#ffffff", 0.22)
            bottom = ai_hud.mix(self._accent, "#000000", 0.42)
            steps = max(2, h - 2)
            for i in range(steps):
                shade = ai_hud.mix(top, bottom, i / max(1, steps - 1))
                self.create_line(1, i + 1, w - 1, i + 1, fill=shade)
        else:
            self.create_rectangle(1, 1, w - 1, h - 1, fill=fill, outline="")
        border = (ai_hud.mix(self._accent, "#ffffff", 0.55) if self.variant == "primary"
                  else (ai_hud.BORDER_HI if self._enabled else ai_hud.BORDER))
        if self._focus and self._enabled:
            # Видимый фокус: вторая тонкая рамка внутри — как у HUD-панелей.
            self.create_rectangle(2, 2, w - 2, h - 2,
                                  outline=ai_hud.mix(self._accent, "#ffffff", 0.35))
        self.create_rectangle(1, 1, w - 1, h - 1, outline=border)
        self.create_text(w / 2, h / 2 - 1, text=self.text, fill=fg,
                         font=self._font)

    def _set_hover(self, on):
        self._hover = bool(on)
        if self._enabled:
            self.configure(cursor="hand2")
        self._draw()

    def _set_focus(self, on):
        self._focus = bool(on)
        self._draw()

    def _on_press(self, _event=None):
        if self._enabled:
            try:
                self.move("all", 0, 1)
            except tk.TclError:
                pass

    def _on_release(self, event=None):
        if not self._enabled:
            return
        self._draw()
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
            self.configure(cursor="hand2" if self._enabled else "arrow")
        except tk.TclError:
            pass
        self._draw()

    def is_enabled(self):
        return self._enabled

    def set_text(self, text):
        self.text = str(text or "")
        self._draw()

    def _invoke(self):
        if self._enabled and callable(self._command):
            try:
                self._command()
            except Exception:
                pass

    invoke = _invoke

    def cget(self, key):
        if str(key).lower() == "text":
            return self.text
        if str(key).lower() == "state":
            return "normal" if self._enabled else "disabled"
        return super().cget(key)


class _HudLink(tk.Label):
    """Ссылка HUD: приглушённая, с hover/Focus и Enter/space; без скачков."""

    def __init__(self, master, p, text, command=None, *, accent=None, size=9):
        self.p = p
        self._command = command
        self._accent = accent or ai_hud.CYAN
        self._normal_fg = p["text_faint"]
        self._hover = False
        super().__init__(master, text=text, bg=p["surface"],
                         fg=self._normal_fg, font=ai_hud.font_text(size),
                         anchor="w", cursor="hand2", takefocus=1, bd=0)
        self.bind("<Enter>", lambda _e: self._paint(True), add="+")
        self.bind("<Leave>", lambda _e: self._paint(False), add="+")
        self.bind("<FocusIn>", lambda _e: self._paint(True), add="+")
        self.bind("<FocusOut>", lambda _e: self._paint(False), add="+")
        self.bind("<Button-1>", self._invoke, add="+")
        self.bind("<Return>", lambda _e: (self._invoke(), "break")[1], add="+")
        self.bind("<space>", lambda _e: (self._invoke(), "break")[1], add="+")

    def _paint(self, on):
        self._hover = bool(on)
        try:
            self.configure(fg=self._accent if on else self._normal_fg)
        except tk.TclError:
            pass

    def _invoke(self, _event=None):
        if callable(self._command):
            try:
                self._command()
            except Exception:
                pass
        return "break"


# ============================================================== поле ввода
class _NeonField(tk.Frame):
    """Подпись + поле с иконкой и неоновой линией, растущей из центра при фокусе."""

    def __init__(self, parent, p, label, icon, secret=False, hue="violet", var=None,
                 font_scale=1.0):
        super().__init__(parent, bg=p["surface"])
        self.p, self.hue = p, icons.NEON[hue]
        self._icon = icon
        self.var = var or tk.StringVar()
        self._fv = 0.0
        self._secret = secret
        self._error = False
        # Панель формы может быть как HUD (panel2), так и старой тёмной темой
        # диалогов (surface_alt) — поле обязано работать в обеих.
        field_bg = p.get("panel2", p.get("surface_alt", p["surface"]))
        self._field_bg = field_bg
        label_size = max(7, int(round(9 * font_scale)))
        entry_size = max(8, int(round(11 * font_scale)))
        self.label = tk.Label(self, text=label, bg=p["surface"], fg=p["text_dim"],
                              font=ai_hud.font_mono(label_size), anchor="w")
        self.label.pack(fill=tk.X)
        # Рамка поля — HUD: фон panel2, тонкий бордер; в фокусе/ошибке
        # перекрашивается, поэтому поле видно и без неоновой линии.
        self.box = tk.Frame(self, bg=field_bg, highlightthickness=1,
                            highlightbackground=p["border"], bd=0)
        self.box.pack(fill=tk.X, pady=(4, 0))
        row = tk.Frame(self.box, bg=field_bg)
        row.pack(fill=tk.X, padx=8, pady=1)
        self._ic = tk.Canvas(row, width=26, height=26, bg=field_bg,
                             highlightthickness=0, takefocus=0)
        self._ic.pack(side=tk.LEFT)
        self.entry = tk.Entry(row, textvariable=self.var, bg=field_bg, fg=p["text"],
                              insertbackground=self.hue, relief="flat", bd=0,
                              highlightthickness=0, font=ai_hud.font_text(entry_size),
                              show="•" if secret else "", takefocus=1,
                              selectbackground=p["accent"], selectforeground="#ffffff")
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0), ipady=5)
        self._eye = None
        if secret:
            self._eye = tk.Canvas(row, width=26, height=26, bg=field_bg,
                                  highlightthickness=0, cursor="hand2", takefocus=0)
            self._eye.pack(side=tk.RIGHT)
            self._eye.bind("<Button-1>", lambda e: self._toggle_eye())
        self.line = tk.Canvas(self, height=3, bg=p["surface"], highlightthickness=0,
                              takefocus=0)
        self.line.pack(fill=tk.X, pady=(2, 0))
        self.line.bind("<Configure>", lambda e: self._draw())
        self.entry.bind("<FocusIn>", self._on_focus_in)
        self.entry.bind("<FocusOut>", self._on_focus_out)
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._draw()

    def _on_focus_in(self, _event=None):
        try:
            self.box.configure(highlightbackground=ai_hud.RED if self._error
                               else self.hue, highlightcolor=self.hue)
        except tk.TclError:
            pass
        if anim.is_enabled():
            anim.tween_attr(self, "_fv", 1.0, 190, redraw=self._draw)
        else:
            self._fv = 1.0
            self._draw()

    def _on_focus_out(self, _event=None):
        try:
            self.box.configure(highlightbackground=ai_hud.RED if self._error
                               else self.p["border"])
        except tk.TclError:
            pass
        if anim.is_enabled():
            anim.tween_attr(self, "_fv", 0.0, 230, redraw=self._draw)
        else:
            self._fv = 0.0
            self._draw()

    def set_error(self, message=None, on=True):
        """Красная рамка поля; текст ошибки показывает карточка под полем."""
        self._error = bool(on)
        try:
            self.box.configure(highlightbackground=ai_hud.RED if self._error
                               else (self.hue if self._fv > 0.15
                                     else self.p["border"]))
        except tk.TclError:
            pass
        self._draw()

    def clear_error(self):
        self.set_error(on=False)

    def _toggle_eye(self):
        self._secret = not self._secret
        self.entry.configure(show="•" if self._secret else "")
        self._draw()

    def _draw(self):
        try:
            p = self.p
            self._ic.delete("all")
            col = _blend_hex(self.hue, p["text_faint"], self._fv)
            icons.draw(self._ic, self._icon_kind(), 13, 13, size=18, color=col)
            if self._eye is not None:
                self._eye.delete("all")
                icons.draw(self._eye, "eye_off" if self._secret else "eye", 13, 13, size=18,
                           color=p["text_dim"])
            w = max(1, self.line.winfo_width())
            self.line.delete("all")
            base = ai_hud.RED if self._error else p["border"]
            self.line.create_rectangle(0, 1, w, 2, fill=base, outline="")
            half = (w / 2) * self._fv
            if half > 0.5:
                self.line.create_rectangle(w / 2 - half, 0, w / 2 + half, 3,
                                           fill=ai_hud.RED if self._error else self.hue,
                                           outline="")
        except tk.TclError:
            pass

    def _icon_kind(self):
        return self._icon

    def set_icon(self, kind):
        self._icon = kind
        self._draw()

    def _on_destroy(self, event):
        if event.widget is self:
            anim.get(self).cancel((id(self), "_fv"))

    def get(self):
        return self.var.get()

    def shake_focus(self):
        self.entry.focus_set()


# =========================================================== панель проверок
class _Steps(tk.Canvas):
    """Список проверок: ожидание → вращающийся индикатор → ✓ / ! / ✕."""

    ROW = 30

    def __init__(self, parent, p, steps=None, width=400, font_scale=1.0):
        self.steps = tuple(steps or gate.STEPS)
        super().__init__(parent, width=width, height=len(self.steps) * self.ROW + 6,
                         bg=p["surface"], highlightthickness=0)
        self.p = p
        self._cw = width                 # НЕ _w: это внутреннее имя виджета в Tk
        self.state = {k: ("pending", "") for k, _ in self.steps}
        self._t0 = {}
        self._job = None
        self._font = ("Segoe UI", max(7, int(round(10 * font_scale))))
        self._detail_font = ("Segoe UI", max(7, int(round(8 * font_scale))))
        self._label_font = tkfont.Font(font=self._font)
        self._detail_tkfont = tkfont.Font(font=self._detail_font)
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._redraw()

    def reset(self):
        self.state = {k: ("pending", "") for k, _ in self.steps}
        self._t0 = {}
        self._redraw()

    def set(self, step, state, detail=""):
        if step not in self.state:
            return
        self.state[step] = (state, detail)
        self._t0[step] = time.time()
        self._redraw()
        self._ensure_tick()

    def _ensure_tick(self):
        busy = any(s == "running" for s, _ in self.state.values()) or any(
            time.time() - t < 0.4 for t in self._t0.values())
        if busy and self._job is None:
            self._job = self.after(33, self._tick)

    def _tick(self):
        self._job = None
        try:
            if not self.winfo_exists():
                return
            self._redraw()
            self._ensure_tick()
        except tk.TclError:
            pass

    def _on_destroy(self, event):
        if event.widget is self and self._job is not None:
            try:
                self.after_cancel(self._job)
            except Exception:
                pass
            self._job = None

    def _redraw(self):
        try:
            self.delete("all")
        except tk.TclError:
            return
        p, now = self.p, time.time()
        names = dict(self.steps)
        y = self.ROW // 2 + 2
        for key, _ in self.steps:
            state, detail = self.state[key]
            cx = 16
            dt = now - self._t0.get(key, 0)
            if state == "pending":
                self.create_oval(cx - 4, y - 4, cx + 4, y + 4, outline=p["border"], width=2)
                fg = p["text_faint"]
            elif state == "running":
                a = (now * 360 * 1.4) % 360
                self.create_oval(cx - 9, y - 9, cx + 9, y + 9, outline=p["border"], width=2)
                self.create_arc(cx - 9, y - 9, cx + 9, y + 9, start=-a, extent=100,
                                style="arc", outline=icons.NEON["cyan"], width=3)
                fg = p["text"]
            else:
                kind, hue = {"ok": ("check", "lime"), "warn": ("alert", "orange"),
                             "fail": ("close", "red"), "skip": ("check", "white")}[state]
                scale = min(1.0, 0.55 + dt * 4) if dt < 0.25 else 1.0     # «выпрыгивает»
                size = int(18 * scale)
                icons.draw_neon(self, kind, cx, y, size=max(10, size),
                                color=icons.NEON[hue], glow=0.75 if state != "skip" else 0.25)
                fg = p["text"] if state != "fail" else icons.NEON["red"]
            label = names[key]
            self.create_text(40, y, text=label, anchor="w", fill=fg, font=self._font)
            if detail:
                # справа от подписи остаётся место? иначе деталь не рисуем —
                # текст не должен наезжать на название проверки
                left = 40 + self._label_font.measure(label) + 12
                avail = self._cw - 10 - left
                if avail >= 30:
                    shown = str(detail)
                    if self._detail_tkfont.measure(shown) > avail:
                        while shown and self._detail_tkfont.measure(shown + "…") > avail:
                            shown = shown[:-1]
                        shown = (shown + "…") if shown else ""
                    if shown:
                        self.create_text(left, y, text=shown, anchor="w",
                                         fill=p["text_faint"] if state != "fail"
                                         else icons.NEON["red"], font=self._detail_font)
            y += self.ROW


# ================================================================== экран
class LoginScreen:
    def __init__(self, root, resume=True):
        self.root = root
        # Экран входа — самостоятельная HUD-страница: палитра не зависит от
        # темы хаба, поэтому и в светлой теме окно входа остаётся киберпанком.
        self.p = p = ai_hud.HUD
        apply_theme(root, "dark")
        # Окно входа — фиксированные 960×620 пикселей. При 150 % Tk увеличивает
        # шрифты в 1.5 раза, и текст перестаёт влезать. Держим физический размер
        # текста примерно как при 100 %, иначе карточку не спасти никакой сеткой.
        try:
            scaling = float(root.tk.call("tk", "scaling"))
        except (tk.TclError, ValueError):
            scaling = 1.334646962233169
        self._font_k = min(1.0, 1.334646962233169 / max(1.0, scaling))
        self.api = gate.make_api()
        self.result = None
        self._done = tk.BooleanVar(value=False)
        self._q = None
        self._after = {}
        self._creds = None
        self._countdown = None
        self._closed = False
        self._bg_phase = 0.0
        self._particles = []
        self._busy = False
        self._uiq = queue.Queue()       # безопасная передача из потоков в интерфейс
        self._maintenance = False       # техработы: вход и регистрация заблокированы
        self._maint_state = {}          # последний ответ /api/status
        self._admin_mode = False        # админ открыл форму входа во время техработ
        self.auth_buttons = []          # неактивные кнопки входа/регистрации при техработах
        self._network_lost = False      # последняя проверка статуса не удалась
        self._last_error = ""           # текст последней ошибки формы (строка под полем)
        self._tab_focus = []            # явный Tab-порядок текущего вида
        self._toasts_open = []          # Toplevel'ы входа (политика/смена пароля)

        root.title(f"{branding.APP_NAME} — вход")
        root.configure(bg=p["bg"])
        # Окно можно растянуть (в т.ч. на 1280×800 и при 100–150 %): карточка
        # подстраивается, а не обрезается.
        root.resizable(True, True)
        root.minsize(860, 560)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry(f"{W}x{H}+{max(0, (sw - W) // 2)}+{max(0, (sh - H) // 3)}")
        root.protocol("WM_DELETE_WINDOW", self._cancel)
        # тёмная полоса заголовка и здесь: вход можно открыть и без app.run()
        try:
            from ..window_chrome import schedule_dark_titlebar
            self._cancel_titlebar = schedule_dark_titlebar(
                root, dark=True, caption_color=p["bg"], text_color=p["text"],
                border_color=p["border"])
        except Exception:
            self._cancel_titlebar = None
        try:
            root.attributes("-alpha", 1.0)
        except tk.TclError:
            pass

        # Ctrl+C/V/X/A/Z в полях входа — на любой раскладке (общий обработчик
        # приложения; здесь включаем его раньше, чем создаётся App).
        hotkeys.install(root)

        self.frame = tk.Frame(root, bg=p["bg"])
        self.frame.pack(fill=tk.BOTH, expand=True)
        self._build_hero()
        self._build_card()
        # поля входа/регистрации: Ctrl+C/V/X/A/Z на любой раскладке
        hotkeys.install_text_bindings(root)
        self._pump_ui()
        self._probe_status()
        root.bind("<Return>", self._on_enter)
        root.bind("<Escape>", self._on_escape)
        root.bind("<Tab>", self._on_tab_key)
        root.bind("<Shift-Tab>", lambda e: self._on_tab_key(e, back=True))
        root.bind("<MouseWheel>", self._on_wheel)
        root.bind("<Button-4>", self._on_wheel)
        root.bind("<Button-5>", self._on_wheel)
        # Появление — при любом уровне анимации, кроме off (в soft тоже).
        if anim.level() != "off":
            self._intro()
            self._bg_tick()
        if resume and store.load():
            self._later("resume", 600, self._auto_resume)

    # ------------------------------------------------------- служебное
    def run(self):
        """Блокирует до входа/закрытия окна; возвращает Session или None."""
        self.root.wait_variable(self._done)
        return self.result

    def _later(self, key, ms, fn):
        old = self._after.pop(key, None)
        if old:
            try:
                self.root.after_cancel(old)
            except Exception:
                pass
        self._after[key] = self.root.after(ms, fn)

    def _cancel(self):
        self.result = None
        self._teardown()
        self._done.set(True)

    def _teardown(self):
        self._closed = True
        for k, j in list(self._after.items()):
            try:
                self.root.after_cancel(j)
            except Exception:
                pass
        self._after.clear()
        try:
            self.root.unbind("<Return>")
            self.root.unbind("<Escape>")
            self.root.unbind("<Tab>")
            self.root.unbind("<Shift-Tab>")
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                self.root.unbind(seq)
        except Exception:
            pass

    # ------------------------------------------------------- шрифты под масштаб
    def _fs_size(self, size, minimum=7):
        return max(minimum, int(round(size * self._font_k)))

    def _fs(self, size, style=None, minimum=7):
        n = self._fs_size(size, minimum)
        return ("Segoe UI", n, style) if style else ("Segoe UI", n)

    def _fm(self, size, bold=False, minimum=7):
        """Моно-шрифт HUD для лейблов, заголовков и ссылок."""
        return ai_hud.font_mono(self._fs_size(size, minimum), bold)

    # ------------------------------------------------------- витрина (слева)
    def _build_hero(self):
        p = self.p
        # Витрина — HUD-панель с уголками: тёмная подложка, сетка, щит-логотип.
        self.hero_panel = ai_hud.HudPanel(self.frame, bg=p["bg"],
                                          border=p["border"], brackets=True)
        self.hero_panel.pack(side=tk.LEFT, fill=tk.BOTH, padx=(10, 4), pady=10)
        cv = self.hero = tk.Canvas(self.hero_panel.content, width=HERO_W - 14,
                                   height=H - 20, bg=p["bg"], highlightthickness=0,
                                   takefocus=0)
        cv.pack(fill=tk.BOTH, expand=True)
        self._hero_size = (0, 0)
        self._bg_item = cv.create_image(0, 0, anchor="nw")
        self._bg_img = None
        # неоновые «облака света» — приглушённые, чтобы не спорить с панелью
        self._blobs = []
        for i, hue in enumerate(("cyan", "pink", "lime")):
            size = 340
            img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            col = tuple(int(icons.NEON[hue].lstrip("#")[j:j + 2], 16) for j in (0, 2, 4))
            ImageDraw.Draw(img).ellipse((70, 70, size - 70, size - 70),
                                        fill=col + (74,))
            img = img.filter(ImageFilter.GaussianBlur(60))
            ph = ImageTk.PhotoImage(img)
            item = cv.create_image(100 + i * 120, 200 + i * 130, image=ph)
            self._blobs.append([ph, item, random.uniform(0, 6.28), 0.55 + i * 0.22])
        # лёгкие частицы
        self._particles = [[random.uniform(0, HERO_W), random.uniform(0, H),
                            random.uniform(0.15, 0.5), random.uniform(1.0, 2.2),
                            cv.create_oval(0, 0, 0, 0, fill="#ffffff", outline="")]
                           for _ in range(22)]
        # Логотип-щит и вордмарк: рисуются прямо на Canvas (без PhotoImage).
        self._logo_item = None
        self._title = cv.create_text(HERO_W // 2, 262, text="ECO BURO SYSTEM",
                                     fill=p["text"], font=self._fm(20, True))
        self._tag = cv.create_text(HERO_W // 2, 306, text=branding.APP_TAGLINE,
                                   fill=ai_hud.CYAN, font=self._fm(10))
        self._tag2 = cv.create_text(HERO_W // 2, 330,
                                    text="// SECURE ACCESS TERMINAL",
                                    fill=p["dim"], font=self._fm(7))
        self._feats = []
        hero_hues = ("cyan", "pink", "lime", "orange")
        for index, (kind, text) in enumerate(branding.LOGIN_FEATURES):
            hue = hero_hues[index % len(hero_hues)]
            img = icons.tk_neon(kind, 22, icons.NEON[hue], 0.9)
            ic = cv.create_image(70, 380, image=img)
            tx = cv.create_text(102, 380, text=text, anchor="w", fill=p["muted"],
                                font=self._fs(10))
            self._feats.append((img, ic, tx))
        from ..version import __version__
        self._ver = cv.create_text(HERO_W // 2, H - 30,
                                   text=f"ECO BURO // v{__version__}",
                                   fill=p["dim"], font=self._fm(7))
        cv.bind("<Configure>", self._on_hero_resize)
        self._layout_hero(HERO_W - 14, H - 20)

    def _on_hero_resize(self, event):
        if abs(event.width - self._hero_size[0]) >= 2 or abs(event.height - self._hero_size[1]) >= 2:
            self._layout_hero(event.width, event.height)

    def _layout_hero(self, w, h):
        """Пересчитать фон и позиции витрины под текущую высоту окна."""
        w, h = max(1, int(w)), max(1, int(h))
        if (w, h) == self._hero_size:
            return
        self._hero_size = (w, h)
        p = self.p
        bg = Image.new("RGB", (w, h))
        d = ImageDraw.Draw(bg)
        top = tuple(int(p["bg"].lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
        bottom = tuple(int(p["panel2"].lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
        for y in range(h):
            t = y / max(1, h)
            d.line([(0, y), (w, y)],
                   fill=tuple(int(a + (b - a) * t) for a, b in zip(top, bottom)))
        # Сетка HUD прямо на фоне: линии едва заметны, зато панель читается
        # как «терминал», а не как пустой градиент.
        grid = int(p["grid"].lstrip("#"), 16)
        grid_col = ((grid >> 16) & 255, (grid >> 8) & 255, grid & 255)
        for x in range(0, w, 32):
            d.line([(x, 0), (x, h)], fill=grid_col)
        for y in range(0, h, 32):
            d.line([(0, y), (w, y)], fill=grid_col)
        self._bg_img = ImageTk.PhotoImage(bg)
        self.hero.itemconfigure(self._bg_item, image=self._bg_img)
        self.hero.delete("logo")
        cy = h * 0.242
        icons.draw_neon(self.hero, "shield", w // 2, cy, size=58,
                        color=icons.NEON["cyan"], glow=0.95, tags="logo")
        self.hero.coords(self._title, w // 2, h * 0.423)
        self.hero.coords(self._tag, w // 2, h * 0.492)
        self.hero.coords(self._tag2, w // 2, h * 0.518)
        y = h * 0.62
        for _, ic, tx in self._feats:
            self.hero.coords(ic, 62, y)
            self.hero.coords(tx, 96, y)
            y += 48
        self.hero.coords(self._ver, w // 2, h - 26)

    def _intro(self):
        """Заголовок и пункты «проявляются» по очереди."""
        p, cv = self.p, self.hero
        items = [(self._title, p["text"]), (self._tag, p["accent_hi"])] + [
            (tx, p["text_dim"]) for _, _, tx in self._feats]
        for i, (item, final) in enumerate(items):
            cv.itemconfigure(item, fill=p["bg"])

            def upd(t, item=item, final=final):
                try:
                    cv.itemconfigure(item, fill=_blend_hex(final, p["bg"], t))
                except tk.TclError:
                    pass
            anim.get(cv).animate(520, upd, delay_ms=250 + i * 140, key=(id(cv), "intro", i))

    def _bg_tick(self):
        if self._closed:
            return
        try:
            if self.hero.winfo_exists() and anim.effects_enabled():
                self._bg_phase += 0.012
                hw = max(1, self.hero.winfo_width())
                hh = max(1, self.hero.winfo_height())
                for ph, item, off, speed in self._blobs:
                    t = self._bg_phase * speed + off
                    self.hero.coords(item, hw / 2 + math.sin(t) * 150,
                                     hh / 2 + math.cos(t * 0.8) * 190)
                for pt in self._particles:
                    pt[1] -= pt[2]
                    if pt[1] < -4:
                        pt[1], pt[0] = hh + 4, random.uniform(0, hw)
                    r = pt[3]
                    self.hero.coords(pt[4], pt[0] - r, pt[1] - r, pt[0] + r, pt[1] + r)
                    self.hero.itemconfigure(pt[4], fill=_blend_hex("#ffffff", self.p["bg"], 0.35 + 0.25 * math.sin(pt[1] / 40)))
            self._later("bg", 40, self._bg_tick)
        except tk.TclError:
            pass

    # ------------------------------------------------------- карточка (справа)
    def _build_card(self):
        p = self.p
        # Карточка — вторая HUD-панель: тёмная, с уголками и тонкой рамкой.
        self.card_panel = ai_hud.HudPanel(self.frame, bg=p["surface"],
                                          border=p["border"], brackets=True)
        self.card_panel.pack(side=tk.LEFT, fill=tk.BOTH, expand=True,
                             padx=(4, 10), pady=10)
        self.card = tk.Frame(self.card_panel.content, bg=p["surface"],
                             width=W - HERO_W)
        self.card.pack(fill=tk.BOTH, expand=True)
        body = self.body = tk.Frame(self.card, bg=p["surface"])
        body.pack(fill=tk.BOTH, expand=True, padx=CARD_PAD_X,
                  pady=(CARD_PAD_TOP, CARD_PAD_BOTTOM))
        # Сетка карточки: шапка и низ фиксированы, середина тянется и, если
        # контент выше окна, прокручивается. Нижние кнопки поэтому всегда видны.
        body.columnconfigure(0, weight=1)
        body.rowconfigure(4, weight=1)

        # --- шапка формы в HUD-стиле
        top = tk.Frame(body, bg=p["surface"])
        top.grid(row=0, column=0, sticky="ew")
        self.h1 = tk.Label(top, text="ВХОД В СИСТЕМУ", bg=p["surface"],
                           fg=p["text"], font=self._fm(18, True), anchor="w")
        self.h1.pack(side=tk.LEFT)
        ai_hud.Chip(top, 1.0, "SECURE", fg=ai_hud.CYAN, bg=p["panel2"],
                    border=ai_hud.mix(ai_hud.CYAN, p["panel2"], 0.4),
                    padx=7, pady=1).pack(side=tk.RIGHT, pady=(4, 0))
        self.h2 = tk.Label(body, text="Войдите, чтобы продолжить", bg=p["surface"],
                           fg=p["muted"], font=self._fs(10), anchor="w")
        self.h2.grid(row=1, column=0, sticky="ew", pady=(2, 8))

        self.tab_var = tk.StringVar(value="login")
        # Место под вкладки резервируем всегда — карточка не «прыгает» между
        # формой, прогрессом и техработами.
        self.tabs_holder = tk.Frame(body, bg=p["surface"], height=36)
        self.tabs_holder.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        self.tabs_holder.grid_propagate(False)
        from .hud_pages import HudTabs
        self.tabs = HudTabs(self.tabs_holder,
                            [("login", "Вход"),
                             ("register", "Регистрация по ключу")],
                            variable=self.tab_var)
        self.tabs_holder.configure(height=self.tabs._h + 4)
        self.tabs.place(x=0, y=0)
        self.tab_var.trace_add("write", lambda *a: self._on_tab())

        # Плашка сообщений: высота фиксирована (две строки), чтобы блок не
        # «прыгал» на любой вёрстке. Внутри — тонкая полоса с рамкой в цвет
        # бренда: значок, подпись и текст. Саму полосу показываем только когда
        # есть что сказать: пустой MOTD выглядит как раньше — пустое место.
        banner_h = tkfont.Font(font=self._fs(9)).metrics("linespace") * BANNER_LINES + 6
        self.banner_box = tk.Frame(body, bg=p["surface"], height=banner_h)
        self.banner_box.grid(row=3, column=0, sticky="ew", pady=(0, 6))
        self.banner_box.grid_propagate(False)
        self.banner_box.pack_propagate(False)
        self.banner_card = tk.Frame(self.banner_box, bg=p["surface"], bd=0,
                                    highlightthickness=1,
                                    highlightbackground=p["surface"],
                                    highlightcolor=p["surface"])
        self.banner_icon = tk.Canvas(self.banner_card, width=24, height=20,
                                     bg=p["surface"], highlightthickness=0,
                                     takefocus=0)
        self.banner_icon.pack(side=tk.LEFT, padx=(9, 6))
        self.banner = tk.Label(self.banner_card, text="", bg=p["surface"],
                               fg=p["text"], font=self._fs(9), anchor="w",
                               justify="left")
        self.banner.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8))
        # «Повторить» внутри мягкой плашки «нет сети»: ссылка, а не вторая
        # строка — высота блока от неё не меняется.
        self.banner_retry = _HudLink(self.banner_card, p, "Повторить",
                                     self._retry_probe, size=8)
        self.banner_retry.configure(bg=p["surface"])
        self.banner_card.bind("<Configure>", self._on_banner_resize)

        # --- прокручиваемая середина
        self.viewport = tk.Frame(body, bg=p["surface"])
        self.viewport.grid(row=4, column=0, sticky="nsew")
        self.viewport.rowconfigure(0, weight=1)
        self.viewport.columnconfigure(0, weight=1)
        self.vsb = ttk.Scrollbar(self.viewport, orient="vertical",
                                 command=self._on_scroll, style="Vertical.TScrollbar")
        self.vsb.grid(row=0, column=1, sticky="ns")
        self.scroll = tk.Canvas(self.viewport, bg=p["surface"], highlightthickness=0,
                                height=CONTENT_MIN_H, yscrollcommand=self.vsb.set,
                                takefocus=0)
        self.scroll.grid(row=0, column=0, sticky="nsew")
        self.area = tk.Frame(self.scroll, bg=p["surface"])
        self._area_item = self.scroll.create_window((0, 0), window=self.area, anchor="nw")
        self.area.bind("<Configure>", self._on_area_configure)
        self.scroll.bind("<Configure>", self._on_scroll_configure)
        self._scroll_needed = None

        # --- формы (внутри прокручиваемой середины)
        self.f_login = tk.Frame(self.area, bg=p["surface"])
        self.in_user = _NeonField(self.f_login, p, "Логин", "user", hue="violet",
                                  font_scale=self._font_k)
        self.in_user.set_icon("user")
        self.in_user.pack(fill=tk.X, pady=(0, 8))
        self.in_pass = _NeonField(self.f_login, p, "Пароль", "lock", secret=True,
                                  hue="cyan", font_scale=self._font_k)
        self.in_pass.set_icon("lock")
        self.in_pass.pack(fill=tk.X, pady=(0, 4))
        # Строка ошибки под полями: фиксированная высота, поэтому появление
        # текста не сдвигает кнопку входа и ссылки.
        self.form_error_holder = tk.Frame(self.f_login, bg=p["surface"], height=19)
        self.form_error_holder.pack(fill=tk.X)
        self.form_error_holder.pack_propagate(False)
        self.form_error = tk.Label(self.form_error_holder, text="",
                                   bg=p["surface"], fg=ai_hud.RED,
                                   font=self._fs(9), anchor="w", justify="left")
        self.form_error.pack(fill=tk.BOTH, expand=True)
        self.remember = tk.BooleanVar(value=True)
        self.remember_row = self._check_row(
            self.f_login, self.remember, "Запомнить меня на этом компьютере")
        self.remember_row.pack(fill=tk.X, pady=(0, 0))

        self.f_reg = tk.Frame(self.area, bg=p["surface"])
        self.rg_key = _NeonField(self.f_reg, p, "Ключ лицензии", "key",
                                 hue="pink", font_scale=self._font_k)
        self.rg_key.set_icon("key")
        self.rg_key.pack(fill=tk.X, pady=(0, 8))
        self.rg_key.var.trace_add("write", lambda *a: self._format_key())
        self.rg_user = _NeonField(self.f_reg, p, "Придумайте логин", "user",
                                  hue="violet", font_scale=self._font_k)
        self.rg_user.set_icon("user")
        self.rg_user.pack(fill=tk.X, pady=(0, 8))
        self.rg_pass = _NeonField(self.f_reg, p, "Пароль (минимум 8 символов)", "lock",
                                  secret=True, hue="cyan", font_scale=self._font_k)
        self.rg_pass.set_icon("lock")
        self.rg_pass.pack(fill=tk.X, pady=(0, 4))
        self.reg_error_holder = tk.Frame(self.f_reg, bg=p["surface"], height=19)
        self.reg_error_holder.pack(fill=tk.X)
        self.reg_error_holder.pack_propagate(False)
        self.reg_error = tk.Label(self.reg_error_holder, text="", bg=p["surface"],
                                  fg=ai_hud.RED, font=self._fs(9), anchor="w",
                                  justify="left")
        self.reg_error.pack(fill=tk.BOTH, expand=True)
        self.consent = tk.BooleanVar(value=False)
        self.consent_row = self._check_row(self.f_reg, self.consent,
                                           "Согласен с политикой")
        self.consent_row.pack(fill=tk.X)
        self.terms_link = _HudLink(self.consent_row, p, "конфиденциальности",
                                   self._show_terms, accent=ai_hud.CYAN, size=9)
        self.terms_link.pack(side=tk.LEFT, padx=(4, 0))

        # --- панель проверок
        self.f_steps = tk.Frame(self.area, bg=p["surface"])
        self.steps_title = tk.Label(self.f_steps, text="Проверяем…", bg=p["surface"],
                                    fg=p["text"], font=self._fm(12, True), anchor="w")
        self.steps_title.pack(fill=tk.X, pady=(0, 6))
        self.steps = _Steps(self.f_steps, p, font_scale=self._font_k)
        self.steps.pack(anchor="w")
        # компактная строка проверок — включается, если при 150 % список не влезает
        self.steps_summary = tk.Label(self.f_steps, text="", bg=p["surface"],
                                      fg=p["muted"], font=self._fs(9), anchor="w",
                                      justify="left", wraplength=380)
        self.err = tk.Label(self.f_steps, text="", bg=p["surface"], fg=ai_hud.RED,
                            font=self._fs(10), anchor="w", justify="left",
                            wraplength=380)
        self.err.pack(fill=tk.X, pady=(8, 0))
        self.extra = tk.Frame(self.f_steps, bg=p["surface"])       # доп. элементы ошибки
        self.extra.pack(fill=tk.X, pady=(6, 0))

        # --- техработы: отдельный янтарный блок, проверки не рисуем
        maint_bg = ai_hud.mix(p["surface"], ai_hud.AMBER, 0.06)
        self.f_maint = tk.Frame(self.area, bg=maint_bg, highlightthickness=1,
                                highlightbackground=ai_hud.mix(
                                    p["surface"], ai_hud.AMBER, 0.55))
        self.maint_title = tk.Label(self.f_maint, text="Идут технические работы",
                                    bg=maint_bg, fg=ai_hud.AMBER,
                                    font=self._fm(14, True), anchor="w")
        self.maint_title.pack(fill=tk.X, padx=12, pady=(12, 0))
        self.maint_text = tk.Label(self.f_maint, text="", bg=maint_bg, fg=p["text"],
                                   font=self._fs(10), anchor="w", justify="left",
                                   wraplength=330)
        self.maint_text.pack(fill=tk.X, padx=12, pady=(4, 8))
        self.maint_facts = tk.Label(self.f_maint, text="", bg=maint_bg,
                                    fg=p["muted"], font=self._fs(9), anchor="w",
                                    justify="left", wraplength=330)
        self.maint_facts.pack(fill=tk.X, padx=12)
        self.maint_note = tk.Label(
            self.f_maint,
            text="Вход и регистрация временно недоступны — это не связано с вашей учётной "
                 "записью. Данные не потеряются. Кнопки станут активны, когда работы "
                 "закончатся.",
            bg=maint_bg, fg=p["muted"], font=self._fs(9), anchor="w",
            justify="left", wraplength=330)
        self.maint_note.pack(fill=tk.X, padx=12, pady=(8, 4))
        # неброская ссылка внизу блока: обычный пользователь её не ищет,
        # а администратор знает, что вход возможен и во время техработ
        self.admin_link = _HudLink(self.f_maint, p, "Вход для администратора",
                                   self._open_admin_login, size=8)
        self.admin_link.configure(bg=maint_bg)
        self.admin_link.pack(fill=tk.X, padx=12, pady=(2, 10))

        # --- активация ключа
        self.f_act = tk.Frame(self.area, bg=p["surface"])
        tk.Label(self.f_act, text="Лицензия не активна", bg=p["surface"],
                 fg=ai_hud.AMBER, font=self._fm(13, True), anchor="w").pack(fill=tk.X)
        self.act_msg = tk.Label(self.f_act, text="Введите новый ключ, чтобы продолжить.",
                                bg=p["surface"], fg=p["muted"], font=self._fs(10),
                                anchor="w", justify="left", wraplength=380)
        self.act_msg.pack(fill=tk.X, pady=(2, 10))
        self.act_key = _NeonField(self.f_act, p, "Ключ лицензии", "key",
                                  hue="pink", font_scale=self._font_k)
        self.act_key.set_icon("key")
        self.act_key.pack(fill=tk.X)
        self.act_key.var.trace_add("write", lambda *a: self._format_key(self.act_key))

        # --- закреплённый низ: действия ошибки, основная кнопка, подпись
        self.actions = tk.Frame(body, bg=p["surface"])
        self.actions.grid(row=5, column=0, sticky="ew", pady=(6, 0))
        self.actions.grid_remove()

        self.btns = tk.Frame(body, bg=p["surface"])
        self.btns.grid(row=6, column=0, sticky="ew", pady=(8, 0))
        self.submit = _HudAction(self.btns, p, text="ВОЙТИ", command=self._submit,
                                 variant="primary", height=40)
        self.submit.pack(fill=tk.X)

        # Ссылки под кнопкой: фиксированная строка, поэтому «Вход для
        # администратора» не переезжает между состояниями.
        self.secondary_row = tk.Frame(body, bg=p["surface"], height=22)
        self.secondary_row.grid(row=7, column=0, sticky="ew", pady=(4, 0))
        self.secondary_row.grid_propagate(False)
        self.offline_link = _HudLink(self.secondary_row, p, "Продолжить без сети",
                                     self._offline, size=9)
        self.offline_link.pack(side=tk.LEFT)
        self.admin_login_link = _HudLink(self.secondary_row, p,
                                         "Вход для администратора",
                                         self._open_admin_login, size=9)
        self.admin_login_link.pack(side=tk.RIGHT)

        self.foot = tk.Label(body, text=self._support_text(), bg=p["surface"],
                             fg=p["dim"], font=self._fs(8), anchor="w",
                             justify="left", wraplength=380)
        self.foot.grid(row=8, column=0, sticky="ew", pady=(6, 0))

        self.mode = "login"
        self._show("login")
        self.in_user.entry.focus_set()
        # Появление формы: панели «выезжают» при full/soft, при off — сразу.
        if anim.is_enabled():
            fx.panel_in(self.hero_panel, dy=14, ms=260)
            fx.panel_in(self.card_panel, dy=18, ms=320)

    # ---------------------------------------------------- прокрутка середины
    def _on_area_configure(self, _event=None):
        """Контент середины изменился — обновляем область прокрутки."""
        try:
            box = self.scroll.bbox("all")
            if box:
                self.scroll.configure(scrollregion=box)
            need = (self.area.winfo_reqheight() > self.scroll.winfo_height() + 1)
            if need != self._scroll_needed:
                self._scroll_needed = need
                if need:
                    self.vsb.grid()
                    self.vsb.state(["!disabled"])
                else:
                    self.vsb.state(["disabled"])
                    self.vsb.grid_remove()
                    self.scroll.yview_moveto(0)
        except tk.TclError:
            pass

    def _on_scroll_configure(self, event):
        try:
            self.scroll.itemconfigure(self._area_item, width=event.width)
        except tk.TclError:
            pass
        self._on_area_configure()

    def _on_scroll(self, *args):
        try:
            self.scroll.yview(*args)
        except tk.TclError:
            pass

    def _on_wheel(self, event):
        if self._closed or not getattr(self, "scroll", None) or not self._scroll_needed:
            return None
        delta = getattr(event, "delta", 0)
        if delta:
            self.scroll.yview_scroll(-int(delta / 120), "units")
        elif getattr(event, "num", None) == 4:
            self.scroll.yview_scroll(-1, "units")
        elif getattr(event, "num", None) == 5:
            self.scroll.yview_scroll(1, "units")
        return "break"

    def _scroll_top(self):
        try:
            self.scroll.yview_moveto(0)
        except tk.TclError:
            pass

    def _scroll_to_bottom(self):
        try:
            self.scroll.update_idletasks()
            self.scroll.yview_moveto(1.0)
        except tk.TclError:
            pass

    # --------------------------------------------------- маленькие кнопки
    def _flat_button(self, parent, text, command, primary=False, state="normal",
                     bold=False, font_size=None):
        font_size = font_size or self._fs_size(10)
        p = self.p
        if state == "disabled":
            bg, fg = p["surface_alt"], p["text_faint"]
        else:
            bg, fg = (p["accent"], "#ffffff") if primary else (p["surface_alt"], p["text"])
        b = tk.Button(parent, text=text, command=command, bd=0, relief="flat",
                      cursor="hand2" if state != "disabled" else "arrow",
                      bg=bg, fg=fg, activebackground=p["accent_hi"] if primary else p["surface_hi"],
                      activeforeground="#ffffff" if primary else p["text"],
                      disabledforeground=p["text_faint"],
                      font=("Segoe UI", font_size, "bold" if bold else "normal"),
                      padx=14, pady=8, highlightthickness=0,
                      takefocus=0, state=state)
        return b

    def _fill_actions(self, specs):
        """Кнопки ошибки — в закреплённом низу, с переносом по строкам.

        Ширина строки считается по реальному размеру шрифта, поэтому при 150 %
        длинные подписи не сжимаются в нечитаемые огрызки, а переносятся.
        """
        for w in list(self.actions.winfo_children()):
            w.destroy()
        wrap = max(280, self.body.winfo_width() or 400)
        row = tk.Frame(self.actions, bg=self.p["surface"])
        row.pack(fill=tk.X, pady=(0, 6))
        used = 0
        font = tkfont.Font(font=self._fs(10))
        for text, cmd, primary in specs:
            width = font.measure(text) + 2 * 14 + 6
            if used and used + width > wrap:
                row = tk.Frame(self.actions, bg=self.p["surface"])
                row.pack(fill=tk.X, pady=(0, 6))
                used = 0
            b = self._flat_button(row, text, cmd, primary=primary, bold=True)
            b.pack(side=tk.LEFT, padx=(0, 8))
            used += width + 8
        if self.actions.winfo_children():
            self.actions.grid()
            self.actions.update_idletasks()

    def _fit_error_view(self):
        """Если список из шести проверок не влезает (например, 150 %), сворачиваем
        его в одну строку — заголовок, причина и кнопки остаются читаемыми."""
        try:
            self.root.update_idletasks()
            if not self.steps.winfo_ismapped():
                self.steps.pack(anchor="w", before=self.err)
            self.steps_summary.pack_forget()
            self.root.update_idletasks()
            need = self.area.winfo_reqheight()
            avail = max(1, self.scroll.winfo_height())
            if need <= avail + 2:
                return
            self.steps.pack_forget()
            names = dict(self.steps.steps)
            done = [k for k, (s, _) in self.steps.state.items() if s not in ("pending", "running")]
            failed = next((k for k, (s, _) in self.steps.state.items() if s == "fail"), None)
            txt = f"Проверки: {len(done)} из {len(self.steps.steps)} пройдено"
            if failed:
                txt += f" · остановились на «{names.get(failed, failed)}»"
            self.steps_summary.configure(text=txt)
            self.steps_summary.pack(fill=tk.X, pady=(0, 4), before=self.err)
        except tk.TclError:
            pass

    def _hide_actions(self):
        self.actions.grid_remove()
        for w in list(self.actions.winfo_children()):
            w.destroy()

    def _fill_maint_actions(self):
        """Заблокированные вход/регистрация и «Повторить» — всегда на виду."""
        for w in list(self.actions.winfo_children()):
            w.destroy()
        self._admin_mode = False
        row = tk.Frame(self.actions, bg=self.p["surface"])
        row.pack(fill=tk.X)
        # Подпись прямо на кнопке объясняет, почему она не нажимается:
        # серый «Войти» без пояснения легко прочитать как «не работает».
        self.login_locked = self._flat_button(row, "Войти (недоступно)", None,
                                              primary=True, state="disabled", bold=True)
        self.login_locked.pack(fill=tk.X)
        self.register_locked = self._flat_button(row, "Зарегистрироваться по ключу (недоступно)",
                                                 None, state="disabled")
        self.register_locked.pack(fill=tk.X, pady=(6, 0))
        self.auth_buttons = [self.login_locked, self.register_locked]
        # «Главная» кнопка на время техработ — та же заблокированная «Войти»,
        # чтобы состояние было видно и программно (state=disabled).
        self.submit = self.login_locked
        self.maint_retry = self._flat_button(self.actions, "Повторить", self._retry_status,
                                             primary=True, bold=True)
        self.maint_retry.pack(fill=tk.X, pady=(8, 0))
        self.actions.grid()

    def _check_row(self, parent, var, text):
        p = self.p
        row = tk.Frame(parent, bg=p["surface"])
        cv = tk.Canvas(row, width=22, height=22, bg=p["surface"],
                       highlightthickness=0, cursor="hand2", takefocus=1)
        cv.pack(side=tk.LEFT)

        def draw(*_):
            cv.delete("all")
            on = var.get()
            focus = cv.focus_get() is cv
            rounded_rect(cv, 2, 2, 20, 20, radius=4,
                         fill=ai_hud.CYAN if on else p["panel2"],
                         outline=ai_hud.mix(ai_hud.CYAN, p["panel2"], 0.5)
                         if focus else (ai_hud.CYAN if on else p["border"]))
            if on:
                icons.draw(cv, "check", 11, 11, size=14, color="#06121a")
        var.trace_add("write", draw)
        cv.bind("<FocusIn>", lambda e: draw(), add="+")
        cv.bind("<FocusOut>", lambda e: draw(), add="+")
        draw()
        lbl = tk.Label(row, text=text, bg=p["surface"], fg=p["muted"],
                       font=self._fs(10), cursor="hand2")
        lbl.pack(side=tk.LEFT, padx=(8, 0))
        for w in (cv, lbl):
            w.bind("<Button-1>", lambda e: var.set(not var.get()))
        cv.bind("<space>", lambda e: (var.set(not var.get()), "break")[1])
        cv.bind("<Return>", lambda e: (var.set(not var.get()), "break")[1])
        row.canvas = cv
        row.label = lbl
        return row

    def _support_text(self):
        from .. import server_config
        return server_config.SUPPORT_HINT

    # ------------------------------------------------------- плашка сообщений
    def _on_banner_resize(self, event):
        """Текст переносится по реальной ширине полосы, а не по 400 px."""
        try:
            reserve = 118 if self.banner_retry.winfo_ismapped() else 52
            self.banner.configure(wraplength=max(120, event.width - reserve))
        except tk.TclError:
            pass

    def _banner_style(self, tone):
        """Цвет, значок и подпись для тона плашки.

        Красный — ошибка, янтарный — нет сети, циан — сообщение администратора
        (MOTD) и подсказки. Так состояние читается с одного взгляда.
        """
        if tone == "error":
            return (icons.NEON["red"], "alert", "Ошибка")
        if tone == "success":
            return (icons.NEON["lime"], "check", "Готово")
        if tone in ("network", "warn"):
            return (icons.NEON["orange"], "cloud" if tone == "network" else "alert",
                    "Нет сети" if tone == "network" else "Внимание")
        if tone == "hint":
            return (icons.NEON["cyan"], "info", "Подсказка")
        return (icons.NEON["cyan"], "bell", "Сообщение")

    @staticmethod
    def _human_motd(text):
        """Смягчает КАПС из админки: «НЕ РАБОТАЕТ» → «Не работает».

        Данные сервера не меняем — только отображение. Строку в смешанном
        регистре оставляем как есть.
        """
        text = " ".join(str(text or "").split())
        letters = [ch for ch in text if ch.isalpha()]
        if letters and all(ch.isupper() for ch in letters):
            low = text.lower()
            for i, ch in enumerate(low):
                if ch.isalpha():
                    return low[:i] + ch.upper() + low[i + 1:]
        return text

    def _set_banner(self, text, tone="info", caption=None, retry=None):
        """Показать плашку: значок + подпись + текст. Пустой текст — скрыть."""
        text = " ".join(str(text or "").split())
        if not text:
            self._clear_banner()
            return
        accent, icon, default_caption = self._banner_style(tone)
        bg = ai_hud.mix(self.p["surface"], accent, 0.12)
        self.banner_card.configure(bg=bg, highlightbackground=accent,
                                   highlightcolor=accent)
        self.banner_icon.configure(bg=bg)
        self.banner_icon.delete("all")
        icons.draw(self.banner_icon, icon, 12, 10, size=15, color=accent)
        # информация — обычным цветом текста; проблема/успех — своим цветом
        fg = accent if tone in ("error", "success", "network", "warn") else self.p["text"]
        self.banner.configure(bg=bg, fg=fg,
                              text=f"{caption or default_caption}: {text}")
        if retry is not None:
            self.banner_retry._command = retry
            self.banner_retry.configure(bg=bg, fg=accent)
            if not self.banner_retry.winfo_ismapped():
                self.banner_retry.pack(side=tk.RIGHT, padx=(0, 8))
        elif self.banner_retry.winfo_ismapped():
            self.banner_retry.pack_forget()
        if not self.banner_card.winfo_ismapped():
            self.banner_card.pack(fill=tk.BOTH, expand=True)
        self._on_banner_resize(type("_E", (), {"width": self.banner_card.winfo_width()})())

    def _clear_banner(self):
        """Сбросить плашку: пустой MOTD, возврат к форме, успешный вход."""
        try:
            self.banner.configure(text="", bg=self.p["surface"], fg=self.p["text"])
            self.banner_retry.pack_forget()
            self.banner_card.pack_forget()
        except tk.TclError:
            pass

    # ------------------------------------------------------- переключение видов
    def _show(self, which):
        # Во время техработ единственное разрешённое исключение — форма входа
        # администратора, открытая по ссылке из блока техработ.
        if (self._maintenance and which != "maintenance"
                and not (self._admin_mode and which == "login")):
            which = "maintenance"
        for f in (self.f_login, self.f_reg, self.f_steps, self.f_act, self.f_maint):
            f.pack_forget()
        frames = {"login": self.f_login, "register": self.f_reg, "steps": self.f_steps,
                  "activate": self.f_act, "maintenance": self.f_maint}
        frame = frames[which]
        frame.pack(fill=tk.BOTH, expand=True)
        self.view = which
        self._hide_actions()
        if which in ("login", "register"):
            self.mode = which
            if self._admin_mode and which == "login":
                self.tabs.place_forget()      # вкладки в режиме админа не нужны
            else:
                self.tabs.place(x=0, y=0)
            self.btns.grid()
            try:
                self.submit.pack_forget()
            except tk.TclError:
                pass
            self.submit = self._remake_submit(
                "ВОЙТИ" if which == "login" else "СОЗДАТЬ АККАУНТ")
            self.h2.configure(text=("Режим администратора" if self._admin_mode
                                    else ("Войдите, чтобы продолжить" if which == "login"
                                          else "Один ключ — один аккаунт")))
            self.secondary_row.grid()
            self._scroll_top()
        elif which == "activate":
            self.tabs.place_forget()
            self.btns.grid()
            try:
                self.submit.pack_forget()
            except tk.TclError:
                pass
            self.submit = self._remake_submit("АКТИВИРОВАТЬ КЛЮЧ")
            self.h2.configure(text="Осталось продлить доступ")
            self.secondary_row.grid()
            self._scroll_top()
        elif which == "steps":
            self.tabs.place_forget()
            self.btns.grid_remove()
            self.secondary_row.grid_remove()
            self.h2.configure(text="Это займёт пару секунд")
            self._scroll_top()
        else:                                   # maintenance
            self.tabs.place_forget()
            self.btns.grid_remove()
            self.secondary_row.grid_remove()
            self.h2.configure(text="Вход временно недоступен")
            self._scroll_top()
            self._fill_maint_actions()
        # в техработах подпись поддержки уже есть в блоке — не дублируем и
        # освобождаем место под кнопки; в режиме админа тоже не нужна
        if which in ("maintenance", "steps") or self._admin_mode:
            self.foot.grid_remove()
        else:
            self.foot.grid()
        self._on_area_configure()
        if anim.is_enabled() and which != "steps":
            fx.panel_in(frame, dy=12, ms=210)

    def _remake_submit(self, text):
        try:
            self.submit.destroy()
        except tk.TclError:
            pass
        # В btns могла остаться кнопка предыдущего состояния (например, после
        # техработ): убираем всех детей, иначе на форме окажутся две «Войти».
        for w in list(self.btns.winfo_children()):
            try:
                w.destroy()
            except tk.TclError:
                pass
        b = _HudAction(self.btns, self.p, text=text, command=self._submit,
                       variant="primary", height=40)
        b.pack(fill=tk.X)
        return b

    def _on_tab(self):
        if self.view in ("login", "register") and self.tab_var.get() != self.mode:
            self._clear_form_error()
            self._show(self.tab_var.get())
            (self.in_user if self.mode == "login" else self.rg_key).entry.focus_set()

    def _format_key(self, field=None):
        field = field or self.rg_key
        raw = "".join(ch for ch in field.var.get().upper() if ch.isalnum())
        if raw.startswith("PE"):
            raw = raw[2:]
        raw = raw[:12]
        parts = [raw[i:i + 4] for i in range(0, len(raw), 4)]
        text = ("PE-" + "-".join(parts)) if parts else ""
        if text != field.var.get():
            field.var.set(text)
            field.entry.icursor(tk.END)

    def _on_enter(self, event=None):
        if self._maintenance and not (self._admin_mode and self.view == "login"):
            return
        if self.view in ("login", "register", "activate") and not self._busy:
            self._submit()

    def _on_escape(self, event=None):
        """Esc — назад/закрыть. Никаких модальных подтверждений."""
        # Сначала закрываем собственные Toplevel'ы, если они открыты.
        for top in list(self._toasts_open):
            try:
                if top.winfo_exists():
                    top.destroy()
                    return "break"
            except tk.TclError:
                pass
        if self.view in ("steps", "activate"):
            self._back()
            return "break"
        if self._admin_mode and self._maintenance:
            self._admin_mode = False
            self._show("maintenance")
            return "break"
        self._cancel()
        return "break"

    def _tab_order(self):
        """Явный Tab-порядок текущего вида (без скрытых элементов)."""
        if self.view == "login":
            order = [self.in_user.entry, self.in_pass.entry,
                     getattr(self.remember_row, "canvas", None), self.submit,
                     self.offline_link, self.admin_login_link]
        elif self.view == "register":
            order = [self.rg_key.entry, self.rg_user.entry, self.rg_pass.entry,
                     getattr(self.consent_row, "canvas", None), self.terms_link,
                     self.submit, self.offline_link, self.admin_login_link]
        elif self.view == "activate":
            order = [self.act_key.entry, self.submit]
        elif self.view == "maintenance":
            order = [self.maint_retry] + list(self.auth_buttons or [])
        else:
            order = []
        return [w for w in order if w is not None and self._widget_alive(w)]

    @staticmethod
    def _widget_alive(widget):
        try:
            return bool(widget.winfo_exists()) and bool(widget.winfo_ismapped())
        except tk.TclError:
            return False

    def _on_tab_key(self, event=None, back=False):
        order = self._tab_order()
        if not order:
            return None
        try:
            current = self.root.focus_get()
        except tk.TclError:
            current = None
        try:
            index = order.index(current)
        except ValueError:
            index = len(order) - 1 if back else -1
        step = -1 if back else 1
        target = order[(index + step) % len(order)]
        try:
            target.focus_set()
        except tk.TclError:
            return None
        return "break"

    def _show_form_error(self, text, field=None):
        """Ошибка строкой под полями: красная рамка + текст, без модалок."""
        self._last_error = " ".join(str(text or "").split())
        target = self.reg_error if self.view == "register" else self.form_error
        holder = self.reg_error_holder if self.view == "register" else self.form_error_holder
        try:
            target.configure(text=self._last_error, fg=ai_hud.RED)
            holder.configure(bg=self.p["surface"])
        except tk.TclError:
            pass
        for item in (self.in_user, self.in_pass, self.rg_key, self.rg_user, self.rg_pass):
            try:
                item.clear_error()
            except Exception:
                pass
        if field is not None:
            try:
                field.set_error()
            except Exception:
                pass
        elif self.view == "login":
            if not self.in_user.get().strip():
                self.in_user.set_error()
            elif not self.in_pass.get():
                self.in_pass.set_error()
        elif self.view == "register":
            if not self.rg_key.get().strip():
                self.rg_key.set_error()
            elif not self.rg_user.get().strip():
                self.rg_user.set_error()
            elif len(self.rg_pass.get()) < 8:
                self.rg_pass.set_error()

    def _clear_form_error(self):
        self._last_error = ""
        for target in (getattr(self, "form_error", None),
                       getattr(self, "reg_error", None)):
            try:
                target.configure(text="")
            except (tk.TclError, AttributeError):
                pass
        for item in (self.in_user, self.in_pass, self.rg_key, self.rg_user,
                     self.rg_pass, self.act_key):
            try:
                item.clear_error()
            except Exception:
                pass

    # ------------------------------------------------------- фон: статус сервера
    def _probe_status(self):
        if self._closed:
            return

        def work():
            try:
                st = self.api.status()
            except Exception:
                self._ui(self._status_failed)
                return
            self._ui(lambda: self._apply_status(st))
        threading.Thread(target=work, daemon=True).start()

    def _retry_probe(self):
        """«Повторить» в мягкой плашке «нет сети»."""
        self.banner_retry.configure(text="Проверяем…")
        self._probe_status()

    def _status_failed(self):
        self._network_lost = True
        if self._maintenance:
            self._set_maint_facts("Не удалось проверить статус. Повторим через несколько секунд.")
            self._schedule_maint_poll()
            return
        # Мягкое состояние «нет сети»: не блокируем форму, даём повтор и
        # оффлайн-вход, если сессия уже сохранена.
        if self.view in ("login", "register"):
            self._set_banner(NETWORK_HINT, tone="network",
                             retry=self._retry_probe)
        try:
            self.banner_retry.configure(text="Повторить")
        except tk.TclError:
            pass

    def _schedule_maint_poll(self):
        if self._maintenance and not self._closed:
            self._later("maint", 20000, self._probe_status)

    def _set_maint_facts(self, text):
        try:
            self.maint_facts.configure(text=text)
        except tk.TclError:
            pass

    def _apply_status(self, st):
        st = dict(st or {})
        self._maint_state = st
        if st.get("maintenance"):
            self._enter_maintenance(st)
            return
        was_maint = self._maintenance
        self._network_lost = False
        try:
            self.banner_retry.configure(text="Повторить")
        except tk.TclError:
            pass
        if was_maint:
            self._leave_maintenance()
        motd = self._human_motd(st.get("motd"))
        if was_maint:
            text = "Технические работы закончились — можно войти."
            if motd:
                text += " " + motd
            self._set_banner(text, tone="success")
        else:
            self._set_banner(motd, tone="info")
        sup = st.get("support_contact")
        self.foot.configure(text=f"{self._support_text()} Связь: {sup}" if sup
                            else self._support_text())

    # --------------------------------------------------------- техработы
    def _enter_maintenance(self, st=None):
        """Отдельный блок техработ: проверки не рисуем, вход заблокирован."""
        st = dict(st or self._maint_state or {})
        self._maint_state = st
        text = str(st.get("maintenance_text") or "").strip() or MAINT_FALLBACK
        already = self._maintenance and self.view == "maintenance"
        self._maintenance = True
        self._busy = False
        self.maint_text.configure(text=text)
        checked = st.get("server_time") or time.time()
        when = time.strftime("%H:%M", time.localtime(checked))
        sup = str(st.get("support_contact") or "").strip()
        self._set_maint_facts(
            f"Последняя проверка: {when}   ·   " +
            (f"Поддержка: {sup}" if sup else "Ключ и доступ выдаёт администратор."))
        # Администратор уже открыл форму входа: не выкидываем его обратно в
        # блок техработ и не затираем сообщение об ошибке.
        if self._admin_mode:
            self._schedule_maint_poll()
            return
        self._clear_banner()
        if not already or not self.actions.winfo_children():
            self._show("maintenance")
        self.maint_retry.configure(state="normal", text="Повторить")
        self._schedule_maint_poll()

    def _leave_maintenance(self):
        self._maintenance = False
        self._admin_mode = False
        self.auth_buttons = []
        self._set_banner("Технические работы закончились — можно войти.",
                         tone="success")
        self._show(self.tab_var.get())

    def _retry_status(self):
        self.maint_retry.configure(state="disabled", text="Проверяем…")
        self._set_maint_facts("Спрашиваем сервер…")

        def done(*_):
            if self._maintenance:
                self.maint_retry.configure(state="normal", text="Повторить")
        self._later("maint_btn", 2500, done)
        self._probe_status()

    def _ui(self, fn):
        """Вызывать из рабочих потоков: функция выполнится в потоке интерфейса."""
        self._uiq.put(fn)

    def _pump_ui(self):
        if self._closed:
            return
        try:
            while True:
                self._uiq.get_nowait()()
        except queue.Empty:
            pass
        except tk.TclError:
            return
        self._later("ui", 50, self._pump_ui)

    # ------------------------------------------------------- отправка формы
    def _submit(self):
        if self._maintenance:
            if self._admin_mode and self.view == "login":
                return self._submit_admin()
            self._show("maintenance")
            return
        if self._busy:
            return
        self._clear_form_error()
        if self.view == "activate":
            return self._activate()
        if self.view == "register":
            if not self.consent.get():
                return self._show_form_error(
                    "Поставьте галочку согласия с политикой конфиденциальности")
            key = self.rg_key.get().strip()
            u, pw = self.rg_user.get().strip(), self.rg_pass.get()
            if len(key) < 17:
                return self._show_form_error(
                    "Введите ключ полностью: PE-XXXX-XXXX-XXXX", self.rg_key)
            if len(u) < 3:
                return self._show_form_error("Логин — от 3 символов", self.rg_user)
            if len(pw) < 8:
                return self._show_form_error("Пароль — от 8 символов", self.rg_pass)
            self._start("register", {"key": key, "username": u, "password": pw,
                                     "consent": True}, True)
            return
        u, pw = self.in_user.get().strip(), self.in_pass.get()
        if not u:
            return self._show_form_error("Введите логин", self.in_user)
        if not pw:
            return self._show_form_error("Введите пароль", self.in_pass)
        creds = {"username": u, "password": pw}
        self._start("login", creds, self.remember.get())

    # ------------------------------------------ вход администратора в техработы
    def _open_admin_login(self):
        """Открыть компактную форму входа администратора поверх блока техработ."""
        if self._closed:
            return
        if not self._maintenance:
            # Обычный режим: отдельная форма не нужна — подсказываем, что
            # администратор входит теми же логином и паролем. Вёрстка стоит.
            self._set_banner("Вход для администратора — те же логин и пароль. "
                             "Отдельная форма нужна только во время техработ.",
                             tone="hint")
            self._clear_form_error()
            self.in_user.entry.focus_set()
            return
        self._admin_mode = True
        self._busy = False
        self._clear_form_error()
        self._show("login")
        self.tabs.place_forget()
        self.foot.grid_remove()
        self._set_banner(
            "Введите данные администратора. Обычные пользователи смогут войти "
            "после окончания работ.", tone="hint")
        self.in_user.entry.focus_set()

    def _admin_submit_enabled(self, on):
        """Разрешить/запретить кнопку формы администратора на время запроса."""
        try:
            if hasattr(self.submit, "set_enabled"):
                self.submit.set_enabled(bool(on))
            elif isinstance(self.submit, tk.Button):
                self.submit.configure(state="normal" if on else "disabled")
        except tk.TclError:
            pass

    def _submit_admin(self):
        if self._busy:
            return
        u, pw = self.in_user.get().strip(), self.in_pass.get()
        if not u or not pw:
            self._show_form_error("Введите логин и пароль администратора",
                                  self.in_user if not u else self.in_pass)
            return self._shake("Введите логин и пароль администратора")
        self._clear_form_error()
        remember = self.remember.get()
        self._creds = ("login", {"username": u, "password": pw}, remember)
        self._busy = True
        self._admin_submit_enabled(False)
        self._set_banner("Проверяем данные администратора…", tone="hint")

        def work():
            try:
                session = gate.authenticate(self.api, "login",
                                            {"username": u, "password": pw}, remember)
            except gate.GateError as e:
                self._ui(lambda e=e: self._admin_login_failed(e))
                return
            except Exception as e:          # непредвиденное — тоже не роняем окно
                self._ui(lambda e=e: self._admin_login_failed(gate.GateError(
                    "crash", f"Что-то пошло не так: {e}", "account", "retry")))
                return
            self._ui(lambda: self._admin_login_ok(session))
        threading.Thread(target=work, daemon=True).start()

    def _admin_login_ok(self, session):
        self._busy = False
        self._admin_submit_enabled(True)
        if session is None or not session.is_admin:
            # Клиентская страховка: даже если сервер ошибся с ролью, обычного
            # пользователя во время техработ в приложение не пускаем, а его
            # сохранённый токен не оставляем для автовхода.
            store.clear()
            self._admin_login_failed(gate.GateError("forbidden", ADMIN_DENIED, "account"))
            return
        self._clear_banner()
        self._on_session(session)

    def _admin_login_failed(self, e):
        if self._closed:
            return
        self._busy = False
        self._admin_submit_enabled(True)
        text = ADMIN_DENIED
        if e.code == "bad_credentials":
            text += ". Проверьте логин и пароль."
        elif e.code == "locked":
            text += ". Слишком много попыток — подождите несколько минут."
        elif e.code == "network":
            text += ". Нет связи с сервером — проверьте интернет."
        elif e.code not in ("maintenance", "forbidden"):
            detail = str(e.message or "").strip()
            if detail:
                text += f". {detail}"
        # Форма остаётся на месте: администратор может исправить пароль и
        # попробовать снова, не возвращаясь в блок техработ.
        if not self._admin_mode or self.view != "login":
            self._admin_mode = True
            self._show("login")
            self.tabs.place_forget()
            self.foot.grid_remove()
        self._set_banner(text, tone="error")
        self._show_form_error(text)
        self._admin_submit_enabled(True)

    def _shake(self, message=None):
        """Карточка «трясётся», если что-то не так; текст — строкой под полем."""
        if message:
            self._set_banner(message, tone="error")
            self._show_form_error(message)
        if not anim.is_enabled():
            return

        def upd(t):
            off = int(math.sin(t * math.pi * 6) * 7 * (1 - t))
            try:
                self.body.pack_configure(padx=(CARD_PAD_X + off, CARD_PAD_X - off))
            except tk.TclError:
                pass
        anim.get(self.body).animate(360, upd, easing=anim.linear,
                                    on_done=lambda: upd(1.0), key=(id(self.body), "shake"))

    def _start(self, mode, creds, remember):
        self._creds = (mode, creds, remember)
        self._clear_banner()
        self._clear_form_error()
        self._begin_checks("Входим…" if mode == "login" else "Создаём аккаунт…")
        self._run(lambda prog: gate.authenticate(self.api, mode, creds, remember, prog))

    def _auto_resume(self):
        if self._closed or self._busy or self._maintenance:
            return
        self._creds = None
        self._begin_checks("С возвращением! Проверяем сессию…")
        self._run(lambda prog: gate.resume(self.api, prog))

    def _begin_checks(self, title):
        if self._maintenance:
            return
        self._busy = True
        self._show("steps")
        self.steps.reset()
        self.steps_title.configure(text=title)
        self.err.configure(text="")
        self.steps_summary.pack_forget()
        if not self.steps.winfo_ismapped():
            self.steps.pack(anchor="w", before=self.err)
        for w in self.extra.winfo_children():
            w.destroy()
        self._hide_actions()
        self.h2.configure(text="Это займёт пару секунд")

    def _run(self, job):
        q = self._q = queue.Queue()

        def prog(step, state, detail=""):
            q.put(("step", step, state, detail))

        def work():
            try:
                q.put(("ok", job(prog)))
            except gate.GateError as e:
                q.put(("gate", e))
            except Exception as e:      # непредвиденное — тоже показываем, а не падаем
                q.put(("crash", e))
        threading.Thread(target=work, daemon=True).start()
        self._poll()

    def _poll(self):
        if self._closed:
            return
        try:
            while True:
                kind, *rest = self._q.get_nowait()
                if kind == "step":
                    self.steps.set(*rest)
                elif kind == "ok":
                    return self._on_session(rest[0])
                elif kind == "gate":
                    return self._on_gate_error(rest[0])
                elif kind == "crash":
                    return self._on_gate_error(gate.GateError(
                        "crash", f"Что-то пошло не так: {rest[0]}", "account", "retry"))
        except queue.Empty:
            pass
        self._later("poll", 40, self._poll)

    # ------------------------------------------------------- результат
    def _on_session(self, session):
        self._busy = False
        if session is None:             # сохранённой сессии нет → обычная форма
            self._show(self.tab_var.get())
            return
        if session.must_change_pw:
            self._force_password(session)
            return
        if not session.license_active and not session.is_admin:
            self._need_activation(session)
            return
        self._complete(session)

    def _complete(self, session):
        self._clear_banner()          # после успешного входа сообщение не тянем
        self.steps_title.configure(text="Готово! Запускаем…" if not session.offline
                                   else "Запускаем без сети…")
        self.h2.configure(text="")
        self.result = session

        def go():
            self._teardown()
            self.root.resizable(True, True)
            self.frame.destroy()
            self._done.set(True)
        self._later("go", 650 if anim.effects_enabled() else 50, go)

    def _on_gate_error(self, e):
        self._busy = False
        # Сервер на техработах: не показываем «Войти не удалось» поверх проверок,
        # а уходим в отдельный понятный блок.
        if e.code == "maintenance" or (e.action == "wait" and e.step == "version"
                                       and "технические" in str(e.message).lower()):
            self._enter_maintenance({
                "maintenance_text": str(e.message or "").strip() or MAINT_FALLBACK,
                "support_contact": self._maint_state.get("support_contact", ""),
                "server_time": time.time()})
            return
        self.steps_title.configure(text="Войти не удалось")
        self.h2.configure(text=e.step == "network" and "Проверьте подключение"
                          or "Ниже — причина и что делать")
        self._last_error = " ".join(str(e.message or "").split())
        self.err.configure(text=e.message)

        if e.step == "network" or e.code == "network":
            self._network_lost = True
            self._set_banner(e.message or NETWORK_HINT, tone="network",
                             retry=self._retry)
        self._shake()
        for w in self.extra.winfo_children():
            w.destroy()
        specs = []
        if e.action == "update":
            url = e.data.get("download_url")
            if url:
                specs.append(("Скачать обновление", lambda: webbrowser.open(url), True))
        if e.action == "devices":
            self._devices_ui(e)
        if e.action == "retry":
            specs.append(("Повторить", self._retry, True))
            if store.load():
                specs.append(("Продолжить без сети", self._offline, False))
            # запасной выход: если с сервером беда, свежую версию можно скачать вручную
            specs.append(("Страница загрузки", lambda: webbrowser.open(
                branding.APP_HOMEPAGE + "/releases/latest"), False))
        elif e.action == "activate":
            specs.append(("Ввести ключ", lambda: self._need_activation(None), True))
        elif e.action == "wait" and e.code == "locked":
            self._lock_countdown(int(e.data.get("retry_after", 60)))
        specs.append(("Назад", self._back, False))
        self._fill_actions(specs)
        self._fit_error_view()
        self._scroll_to_bottom()
        if e.code in ("token_invalid", "device_removed", "banned", "clock_rollback"):
            pass

    def _back(self):
        if self._maintenance:
            self._show("maintenance")
            return
        self._busy = False
        last = self._last_error
        self._show(self.tab_var.get())
        self._clear_banner()
        self._clear_form_error()
        if last:
            # Серверная причина остаётся строкой под полями, а не всплывает
            # модальным окном: форму можно сразу исправить и отправить снова.
            self._show_form_error(last)

    def _retry(self):
        if self._maintenance:
            return
        if self._creds:
            mode, creds, remember = self._creds
            self._start(mode, creds, remember)
        else:
            self._auto_resume()

    def _offline(self):
        """Принудительно без сети: быстрый таймаут → ветка офлайн в resume()."""
        if not store.load():
            self._set_banner("Сохранённой сессии нет — сначала войдите по сети.",
                             tone="hint")
            self._show_form_error("Нет сохранённой сессии для входа без сети")
            return
        self.api.timeout = 1.5
        self._clear_banner()
        self._clear_form_error()
        self._begin_checks("Проверяем сохранённую сессию…")
        self._run(lambda prog: gate.resume(self.api, prog))

    def _lock_countdown(self, seconds):
        end = time.time() + seconds
        lbl = tk.Label(self.extra, text="", bg=self.p["surface"], fg=self.p["text_dim"],
                       font=self._fs(10))
        lbl.pack(anchor="w")

        def tick():
            left = int(end - time.time())
            try:
                if left <= 0:
                    lbl.configure(text="Можно пробовать снова")
                    return
                lbl.configure(text=f"Повторить можно через {left // 60}:{left % 60:02d}")
                self._later("lock", 500, tick)
            except tk.TclError:
                pass
        tick()

    # ---- лимит устройств: выбрать, какое отключить
    def _devices_ui(self, e):
        p = self.p
        devices = e.data.get("devices", [])
        tk.Label(self.extra, text="Отключите одно из устройств:", bg=p["surface"], fg=p["text_dim"],
                 font=self._fs(9), anchor="w").pack(fill=tk.X)
        sel = tk.IntVar(value=devices[0]["id"] if devices else 0)
        for d in devices[:5]:
            when = time.strftime("%d.%m.%Y", time.localtime(d.get("last_seen", 0)))
            tk.Radiobutton(self.extra, text=f"{d['name']}  ·  был {when}", variable=sel,
                           value=d["id"], bg=p["surface"], fg=p["text"], selectcolor=p["surface_alt"],
                           activebackground=p["surface"], activeforeground=p["text"],
                           font=self._fs(10), anchor="w", highlightthickness=0,
                           bd=0).pack(fill=tk.X)

        def release():
            if not self._creds:
                return
            _, creds, _ = self._creds
            try:
                self.api.release_device(creds["username"], creds["password"], sel.get())
            except (ApiError, NetworkError) as ex:
                self.err.configure(text=str(ex))
                return
            self._retry()
        tk.Button(self.extra, text="Отключить и войти", command=release, bd=0, relief="flat",
                  cursor="hand2", bg=p["accent"], fg="#ffffff", activebackground=p["accent_hi"],
                  activeforeground="#ffffff", font=self._fs(10, "bold"), padx=14, pady=8,
                  highlightthickness=0, takefocus=0).pack(anchor="w", pady=(8, 0))

    # ---- лицензия не активна
    def _need_activation(self, session):
        if session is not None:
            self._pending = session
        self._busy = False
        self._show("activate")
        state = self._pending.license_state if getattr(self, "_pending", None) else "expired"
        self.act_msg.configure(text={
            "expired": "Срок лицензии истёк. Введите новый ключ — доступ продлится.",
            "revoked": "Лицензия отозвана администратором. Если это ошибка — напишите ему "
                       "или введите новый ключ.",
        }.get(state, "К аккаунту не привязана лицензия. Введите ключ."))
        self.act_key.entry.focus_set()

    def _activate(self):
        key = self.act_key.get().strip()
        if len(key) < 17:
            return self._shake("Введите ключ полностью: PE-XXXX-XXXX-XXXX")
        s = self._pending
        self._busy = True

        def work():
            try:
                resp = s.api.activate_key(key)
                self._ui(lambda: self._activated(s, resp))
            except ApiError as e:
                self._ui(lambda: self._act_fail(e.message))
            except NetworkError:
                self._ui(lambda: self._act_fail("Нет связи с сервером"))
        threading.Thread(target=work, daemon=True).start()

    def _act_fail(self, msg):
        self._busy = False
        self._shake(msg)
        self.act_msg.configure(text=msg, fg=icons.NEON["red"])

    def _activated(self, session, resp):
        self._busy = False
        session.apply(resp)
        if session.license_active:
            store.save(session.token, session.username, True)
            self._show("steps")
            self.submit.pack_forget()
            self._complete(session)
        else:
            self._act_fail("Ключ принят, но лицензия не стала активной")

    # ---- временный пароль → обязательная смена
    def _force_password(self, session):
        p = self.p
        top = tk.Toplevel(self.root)
        top.title("Смена пароля")
        top.configure(bg=p["surface"])
        top.transient(self.root)
        top.grab_set()
        top.resizable(False, False)
        top.protocol("WM_DELETE_WINDOW", lambda: None)
        wrap = tk.Frame(top, bg=p["surface"])
        wrap.pack(padx=30, pady=24)
        tk.Label(wrap, text="Задайте новый пароль", bg=p["surface"], fg=p["text"],
                 font=self._fs(15, "bold")).pack(anchor="w")
        tk.Label(wrap, text="Администратор выдал временный пароль — замените его своим.",
                 bg=p["surface"], fg=p["text_dim"], font=self._fs(9),
                 wraplength=320, justify="left").pack(anchor="w", pady=(2, 12))
        old = _NeonField(wrap, p, "Временный пароль", "lock", secret=True, font_scale=self._font_k); old.set_icon("lock")
        old.pack(fill=tk.X, pady=(0, 8))
        new = _NeonField(wrap, p, "Новый пароль (от 8 символов)", "lock", secret=True, hue="cyan", font_scale=self._font_k)
        new.set_icon("lock"); new.pack(fill=tk.X, pady=(0, 8))
        msg = tk.Label(wrap, text="", bg=p["surface"], fg=icons.NEON["red"], font=self._fs(9),
                       wraplength=320, justify="left")
        msg.pack(fill=tk.X)

        def save():
            try:
                session.api.change_password(old.get(), new.get())
            except ApiError as e:
                msg.configure(text=e.message)
                return
            except NetworkError:
                msg.configure(text="Нет связи с сервером")
                return
            top.destroy()
            session.info["user"]["must_change_pw"] = False
            self._on_session(session)
        GradientButton(wrap, p, text="Сохранить пароль", icon="check", height=42,
                       command=save).pack(fill=tk.X, pady=(12, 0))
        fx.dialog_in(top)
        old.entry.focus_set()

    def _show_terms(self):
        p = self.p
        top = tk.Toplevel(self.root)
        top.title(legal.PRIVACY_TITLE)
        top.configure(bg=p["surface"])
        top.transient(self.root)
        top.bind("<Escape>", lambda e: top.destroy())
        sw, sh = top.winfo_screenwidth(), top.winfo_screenheight()
        w = min(580, max(380, sw - 100))
        h = min(580, max(380, sh - 180))
        top.geometry(f"{w}x{h}")
        top.minsize(360, 340)
        tk.Label(top, text=legal.PRIVACY_TITLE, bg=p["surface"], fg=p["text"],
                 font=self._fs(15, "bold"), anchor="w").pack(
            fill=tk.X, padx=26, pady=(20, 8))
        box = tk.Frame(top, bg=p["surface"])
        box.pack(fill=tk.BOTH, expand=True, padx=26)
        sb = tk.Scrollbar(box, orient="vertical", width=12, bg=p["surface"],
                          troughcolor=p["surface"], activebackground=p["surface_hi"],
                          bd=0, relief="flat", highlightthickness=0)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        txt = tk.Text(box, wrap="word", bg=p["surface"], fg=p["text_dim"], bd=0,
                      relief="flat", font=self._fs(10), padx=2, pady=2,
                      height=18, insertbackground=p["text"],
                      selectbackground=p["accent"], selectforeground="#ffffff",
                      yscrollcommand=sb.set)
        txt.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.configure(command=txt.yview)
        txt.insert("1.0", legal.PRIVACY_TEXT)
        txt.configure(state="disabled")
        GradientButton(top, p, text="Понятно", icon="check", height=40,
                       command=top.destroy).pack(padx=26, pady=(12, 18), anchor="e")
        top.update_idletasks()
        need = top.winfo_reqheight()
        top.geometry(f"{w}x{min(need + 4, sh - 120)}")
        fx.dialog_in(top)
