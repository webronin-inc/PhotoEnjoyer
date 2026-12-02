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
from ..theme import DARK, apply_theme
from ..ui_widgets import (GradientButton, SegmentedControl, _blend_hex,
                          rounded_rect)

W, H = 960, 620
HERO_W = 480

# Поля карточки и «воздух» вокруг. После правок компоновки карточка — это
# фиксированная шапка сверху, прокручиваемая середина и закреплённый низ,
# поэтому кнопки не могут уехать за край окна ни в одном состоянии.
CARD_PAD_X = 40
CARD_PAD_TOP = 28
CARD_PAD_BOTTOM = 16
CONTENT_MIN_H = 292          # столько места просит середина; при нехватке — скролл
BANNER_LINES = 2             # высота плашки фиксирована, чтобы блок не «прыгал»
MAINT_FALLBACK = ("Сервер обновляется. Скоро снова будет доступен — попробуйте чуть позже.")
ADMIN_DENIED = "Только администратор может войти во время технических работ"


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
        label_size = max(7, int(round(9 * font_scale)))
        entry_size = max(8, int(round(11 * font_scale)))
        tk.Label(self, text=label, bg=p["surface"], fg=p["text_dim"],
                 font=("Segoe UI", label_size), anchor="w").pack(fill=tk.X)
        row = tk.Frame(self, bg=p["surface"])
        row.pack(fill=tk.X, pady=(4, 0))
        self._ic = tk.Canvas(row, width=26, height=26, bg=p["surface"], highlightthickness=0)
        self._ic.pack(side=tk.LEFT)
        self.entry = tk.Entry(row, textvariable=self.var, bg=p["surface"], fg=p["text"],
                              insertbackground=self.hue, relief="flat", bd=0,
                              highlightthickness=0, font=("Segoe UI", entry_size),
                              show="•" if secret else "",
                              selectbackground=p["accent"], selectforeground="#ffffff")
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0), ipady=5)
        self._eye = None
        if secret:
            self._eye = tk.Canvas(row, width=26, height=26, bg=p["surface"],
                                  highlightthickness=0, cursor="hand2")
            self._eye.pack(side=tk.RIGHT)
            self._eye.bind("<Button-1>", lambda e: self._toggle_eye())
        self.line = tk.Canvas(self, height=3, bg=p["surface"], highlightthickness=0)
        self.line.pack(fill=tk.X, pady=(2, 0))
        self.line.bind("<Configure>", lambda e: self._draw())
        self.entry.bind("<FocusIn>", lambda e: anim.tween_attr(self, "_fv", 1.0, 220, redraw=self._draw))
        self.entry.bind("<FocusOut>", lambda e: anim.tween_attr(self, "_fv", 0.0, 260, redraw=self._draw))
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._draw()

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
            self.line.create_rectangle(0, 1, w, 2, fill=p["border"], outline="")
            half = (w / 2) * self._fv
            if half > 0.5:
                self.line.create_rectangle(w / 2 - half, 0, w / 2 + half, 3,
                                           fill=self.hue, outline="")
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
        self.p = p = DARK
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
        root.bind("<MouseWheel>", self._on_wheel)
        root.bind("<Button-4>", self._on_wheel)
        root.bind("<Button-5>", self._on_wheel)
        if anim.effects_enabled():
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

    # ------------------------------------------------------- витрина (слева)
    def _build_hero(self):
        p = self.p
        cv = self.hero = tk.Canvas(self.frame, width=HERO_W, height=H, bg=p["bg"],
                                   highlightthickness=0)
        cv.pack(side=tk.LEFT, fill=tk.Y)
        self._hero_size = (0, 0)
        self._bg_item = cv.create_image(0, 0, anchor="nw")
        self._bg_img = None
        # неоновые «облака света»
        self._blobs = []
        for i, hue in enumerate(("violet", "cyan", "pink")):
            size = 360
            img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            col = tuple(int(icons.NEON[hue].lstrip("#")[j:j + 2], 16) for j in (0, 2, 4))
            ImageDraw.Draw(img).ellipse((60, 60, size - 60, size - 60), fill=col + (120,))
            img = img.filter(ImageFilter.GaussianBlur(55))
            ph = ImageTk.PhotoImage(img)
            item = cv.create_image(100 + i * 120, 200 + i * 130, image=ph)
            self._blobs.append([ph, item, random.uniform(0, 6.28), 0.6 + i * 0.25])
        # лёгкие частицы
        self._particles = [[random.uniform(0, HERO_W), random.uniform(0, H),
                            random.uniform(0.15, 0.55), random.uniform(1.2, 2.6),
                            cv.create_oval(0, 0, 0, 0, fill="#ffffff", outline="")]
                           for _ in range(26)]
        # логотип и заголовок (позиции пересчитываются под высоту окна)
        self._logo = ImageTk.PhotoImage(icons.logo_pil(76, p["accent"], "E", 1.0))
        self._logo_item = cv.create_image(HERO_W // 2, 150, image=self._logo)
        self._title = cv.create_text(HERO_W // 2, 262, text=branding.APP_NAME, fill=p["text"],
                                     font=self._fs(30, "bold"))
        self._tag = cv.create_text(HERO_W // 2, 306, text=branding.APP_TAGLINE,
                                   fill=p["accent_hi"], font=self._fs(12))
        self._feats = []
        hero_hues = ("cyan", "violet", "pink", "lime")
        for index, (kind, text) in enumerate(branding.LOGIN_FEATURES):
            hue = hero_hues[index % len(hero_hues)]
            img = icons.tk_neon(kind, 24, icons.NEON[hue], 1.0)
            ic = cv.create_image(70, 380, image=img)
            tx = cv.create_text(104, 380, text=text, anchor="w", fill=p["text_dim"],
                                font=self._fs(11))
            self._feats.append((img, ic, tx))
        from ..version import __version__
        self._ver = cv.create_text(HERO_W // 2, H - 26, text=f"версия {__version__}",
                                   fill=p["text_faint"], font=self._fs(9))
        cv.bind("<Configure>", self._on_hero_resize)
        self._layout_hero(HERO_W, H)

    def _on_hero_resize(self, event):
        if abs(event.width - self._hero_size[0]) >= 2 or abs(event.height - self._hero_size[1]) >= 2:
            self._layout_hero(event.width, event.height)

    def _layout_hero(self, w, h):
        """Пересчитать фон и позиции витрины под текущую высоту окна."""
        w, h = max(1, int(w)), max(1, int(h))
        if (w, h) == self._hero_size:
            return
        self._hero_size = (w, h)
        bg = Image.new("RGB", (w, h))
        d = ImageDraw.Draw(bg)
        for y in range(h):
            t = y / h
            d.line([(0, y), (w, y)],
                   fill=(int(10 + 10 * t), int(10 + 6 * t), int(24 + 22 * t)))
        self._bg_img = ImageTk.PhotoImage(bg)
        self.hero.itemconfigure(self._bg_item, image=self._bg_img)
        cy = h * 0.242
        self.hero.coords(self._logo_item, w // 2, cy)
        self.hero.coords(self._title, w // 2, h * 0.423)
        self.hero.coords(self._tag, w // 2, h * 0.494)
        y = h * 0.613
        for _, ic, tx in self._feats:
            self.hero.coords(ic, 70, y)
            self.hero.coords(tx, 104, y)
            y += 52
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
        self.card = tk.Frame(self.frame, bg=p["surface"], width=W - HERO_W)
        self.card.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        body = self.body = tk.Frame(self.card, bg=p["surface"])
        body.pack(fill=tk.BOTH, expand=True, padx=CARD_PAD_X,
                  pady=(CARD_PAD_TOP, CARD_PAD_BOTTOM))
        # Сетка карточки: шапка и низ фиксированы, середина тянется и, если
        # контент выше окна, прокручивается. Нижние кнопки поэтому всегда видны.
        body.columnconfigure(0, weight=1)
        body.rowconfigure(4, weight=1)

        self.h1 = tk.Label(body, text="Добро пожаловать", bg=p["surface"], fg=p["text"],
                           font=self._fs(22, "bold"), anchor="w")
        self.h1.grid(row=0, column=0, sticky="ew")
        self.h2 = tk.Label(body, text="Войдите, чтобы продолжить", bg=p["surface"],
                           fg=p["text_dim"], font=self._fs(10), anchor="w")
        self.h2.grid(row=1, column=0, sticky="ew", pady=(2, 10))

        self.tab_var = tk.StringVar(value="login")
        # Место под вкладки резервируем всегда — карточка не «прыгает» между
        # формой, прогрессом и техработами.
        self.tabs_holder = tk.Frame(body, bg=p["surface"], height=40)
        self.tabs_holder.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        self.tabs_holder.grid_propagate(False)
        self.tabs = SegmentedControl(self.tabs_holder, p,
                                     [("login", "Вход"), ("register", "Регистрация по ключу")],
                                     variable=self.tab_var, padx=16, pady=6,
                                     font_size=self._fs_size(9))
        self.tabs_holder.configure(height=self.tabs.winfo_reqheight() + 10)
        self.tabs.place(x=0, y=0)
        self.tab_var.trace_add("write", lambda *a: self._on_tab())

        # Плашка сообщений: высота фиксирована (две строки), чтобы блок не
        # «прыгал» на любой вёрстке. Внутри — тонкая полоса с рамкой в цвет
        # бренда: значок, подпись и текст. Саму полосу показываем только когда
        # есть что сказать: пустой MOTD выглядит как раньше — пустое место.
        banner_h = tkfont.Font(font=self._fs(9)).metrics("linespace") * BANNER_LINES + 6
        self.banner_box = tk.Frame(body, bg=p["surface"], height=banner_h)
        self.banner_box.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        self.banner_box.grid_propagate(False)
        # Высоту держим по настроенному размеру, а не по числу строк текста:
        # иначе короткое MOTD сжимает плашку и форма «прыгает».
        self.banner_box.pack_propagate(False)
        self.banner_card = tk.Frame(self.banner_box, bg=p["surface"], bd=0,
                                    highlightthickness=1,
                                    highlightbackground=p["surface"],
                                    highlightcolor=p["surface"])
        self.banner_icon = tk.Canvas(self.banner_card, width=24, height=20,
                                     bg=p["surface"], highlightthickness=0)
        self.banner_icon.pack(side=tk.LEFT, padx=(9, 6))
        self.banner = tk.Label(self.banner_card, text="", bg=p["surface"],
                               fg=p["text"], font=self._fs(9), anchor="w",
                               justify="left")
        self.banner.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 10))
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
                                height=CONTENT_MIN_H, yscrollcommand=self.vsb.set)
        self.scroll.grid(row=0, column=0, sticky="nsew")
        self.area = tk.Frame(self.scroll, bg=p["surface"])
        self._area_item = self.scroll.create_window((0, 0), window=self.area, anchor="nw")
        self.area.bind("<Configure>", self._on_area_configure)
        self.scroll.bind("<Configure>", self._on_scroll_configure)
        self._scroll_needed = False

        # --- формы (внутри прокручиваемой середины)
        self.f_login = tk.Frame(self.area, bg=p["surface"])
        self.in_user = _NeonField(self.f_login, p, "Логин", "user", hue="violet", font_scale=self._font_k)
        self.in_user.set_icon("user")
        self.in_user.pack(fill=tk.X, pady=(0, 10))
        self.in_pass = _NeonField(self.f_login, p, "Пароль", "lock", secret=True, hue="cyan", font_scale=self._font_k)
        self.in_pass.set_icon("lock")
        self.in_pass.pack(fill=tk.X, pady=(0, 10))
        self.remember = tk.BooleanVar(value=True)
        self._check_row(self.f_login, self.remember, "Запомнить меня на этом компьютере").pack(
            fill=tk.X, pady=(2, 0))

        self.f_reg = tk.Frame(self.area, bg=p["surface"])
        self.rg_key = _NeonField(self.f_reg, p, "Ключ лицензии", "key", hue="pink", font_scale=self._font_k)
        self.rg_key.set_icon("key")
        self.rg_key.pack(fill=tk.X, pady=(0, 8))
        self.rg_key.var.trace_add("write", lambda *a: self._format_key())
        self.rg_user = _NeonField(self.f_reg, p, "Придумайте логин", "user", hue="violet", font_scale=self._font_k)
        self.rg_user.set_icon("user")
        self.rg_user.pack(fill=tk.X, pady=(0, 8))
        self.rg_pass = _NeonField(self.f_reg, p, "Пароль (минимум 8 символов)", "lock",
                                  secret=True, hue="cyan", font_scale=self._font_k)
        self.rg_pass.set_icon("lock")
        self.rg_pass.pack(fill=tk.X, pady=(0, 8))
        self.consent = tk.BooleanVar(value=False)
        row = self._check_row(self.f_reg, self.consent, "Согласен с политикой")
        row.pack(fill=tk.X)
        link = tk.Label(row, text="конфиденциальности", bg=p["surface"], fg=p["accent_hi"],
                        font=self._fs(9, "underline"), cursor="hand2")
        link.pack(side=tk.LEFT, padx=(4, 0))
        link.bind("<Button-1>", lambda e: self._show_terms())

        # --- панель проверок
        self.f_steps = tk.Frame(self.area, bg=p["surface"])
        self.steps_title = tk.Label(self.f_steps, text="Проверяем…", bg=p["surface"], fg=p["text"],
                                    font=self._fs(12, "bold"), anchor="w")
        self.steps_title.pack(fill=tk.X, pady=(0, 6))
        self.steps = _Steps(self.f_steps, p, font_scale=self._font_k)
        self.steps.pack(anchor="w")
        # компактная строка проверок — включается, если при 150 % список не влезает
        self.steps_summary = tk.Label(self.f_steps, text="", bg=p["surface"],
                                      fg=p["text_dim"], font=self._fs(9), anchor="w",
                                      justify="left", wraplength=380)
        self.err = tk.Label(self.f_steps, text="", bg=p["surface"], fg=icons.NEON["red"],
                            font=self._fs(10), anchor="w", justify="left", wraplength=380)
        self.err.pack(fill=tk.X, pady=(8, 0))
        self.extra = tk.Frame(self.f_steps, bg=p["surface"])       # доп. элементы ошибки
        self.extra.pack(fill=tk.X, pady=(6, 0))

        # --- техработы: отдельный блок, проверки не рисуем
        self.f_maint = tk.Frame(self.area, bg=p["surface"])
        self.maint_title = tk.Label(self.f_maint, text="Идут технические работы",
                                    bg=p["surface"], fg=icons.NEON["orange"],
                                    font=self._fs(16, "bold"), anchor="w")
        self.maint_title.pack(fill=tk.X)
        self.maint_text = tk.Label(self.f_maint, text="", bg=p["surface"], fg=p["text"],
                                   font=self._fs(10), anchor="w", justify="left",
                                   wraplength=380)
        self.maint_text.pack(fill=tk.X, pady=(4, 10))
        self.maint_facts = tk.Label(self.f_maint, text="", bg=p["surface"], fg=p["text_faint"],
                                    font=self._fs(9), anchor="w", justify="left",
                                    wraplength=380)
        self.maint_facts.pack(fill=tk.X)
        self.maint_note = tk.Label(
            self.f_maint,
            text="Вход и регистрация временно недоступны — это не связано с вашей учётной "
                 "записью. Данные не потеряются. Кнопки станут активны, когда работы "
                 "закончатся.",
            bg=p["surface"], fg=p["text_dim"], font=self._fs(9), anchor="w",
            justify="left", wraplength=380)
        self.maint_note.pack(fill=tk.X, pady=(10, 4))
        # неброская ссылка внизу блока: обычный пользователь её не ищет,
        # а администратор знает, что вход возможен и во время техработ
        self.admin_link = tk.Label(self.f_maint, text="Вход для администратора",
                                   bg=p["surface"], fg=p["text_faint"],
                                   font=self._fs(8), anchor="w", cursor="hand2")
        self.admin_link.pack(fill=tk.X, pady=(6, 0))
        self.admin_link.bind("<Button-1>", lambda e: self._open_admin_login())
        self.admin_link.bind("<Enter>", lambda e: self.admin_link.configure(
            fg=p["text_dim"]))
        self.admin_link.bind("<Leave>", lambda e: self.admin_link.configure(
            fg=p["text_faint"]))

        # --- активация ключа
        self.f_act = tk.Frame(self.area, bg=p["surface"])
        tk.Label(self.f_act, text="Лицензия не активна", bg=p["surface"], fg=icons.NEON["orange"],
                 font=self._fs(14, "bold"), anchor="w").pack(fill=tk.X)
        self.act_msg = tk.Label(self.f_act, text="Введите новый ключ, чтобы продолжить.",
                                bg=p["surface"], fg=p["text_dim"], font=self._fs(10),
                                anchor="w", justify="left", wraplength=380)
        self.act_msg.pack(fill=tk.X, pady=(2, 12))
        self.act_key = _NeonField(self.f_act, p, "Ключ лицензии", "key", hue="pink", font_scale=self._font_k)
        self.act_key.set_icon("key")
        self.act_key.pack(fill=tk.X)
        self.act_key.var.trace_add("write", lambda *a: self._format_key(self.act_key))

        # --- закреплённый низ: действия ошибки, основная кнопка, подпись
        self.actions = tk.Frame(body, bg=p["surface"])
        self.actions.grid(row=5, column=0, sticky="ew", pady=(8, 0))
        self.actions.grid_remove()

        self.btns = tk.Frame(body, bg=p["surface"])
        self.btns.grid(row=6, column=0, sticky="ew", pady=(10, 0))
        self.submit = GradientButton(self.btns, p, text="Войти", icon="logout", height=44,
                                     command=self._submit)
        self.submit.pack(fill=tk.X)
        self.foot = tk.Label(body, text=self._support_text(), bg=p["surface"],
                             fg=p["text_faint"], font=self._fs(9), anchor="w",
                             justify="left", wraplength=380)
        self.foot.grid(row=7, column=0, sticky="ew", pady=(10, 0))

        self.mode = "login"
        self._show("login")
        self.in_user.entry.focus_set()
        if anim.effects_enabled():
            fx.stagger_rise([body], dy=24, duration=620)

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
                    self.vsb.state(["!disabled"])
                else:
                    self.vsb.state(["disabled"])
                if not need:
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
        cv = tk.Canvas(row, width=22, height=22, bg=p["surface"], highlightthickness=0, cursor="hand2")
        cv.pack(side=tk.LEFT)

        def draw(*_):
            cv.delete("all")
            on = var.get()
            rounded_rect(cv, 2, 2, 20, 20, radius=6,
                         fill=icons.NEON["cyan"] if on else p["surface_alt"],
                         outline=icons.NEON["cyan"] if on else p["border"])
            if on:
                icons.draw(cv, "check", 11, 11, size=14, color="#06121a")
        var.trace_add("write", draw)
        draw()
        lbl = tk.Label(row, text=text, bg=p["surface"], fg=p["text_dim"], font=self._fs(10),
                       cursor="hand2")
        lbl.pack(side=tk.LEFT, padx=(8, 0))
        for w in (cv, lbl):
            w.bind("<Button-1>", lambda e: var.set(not var.get()))
        return row

    def _support_text(self):
        from .. import server_config
        return server_config.SUPPORT_HINT

    # ------------------------------------------------------- плашка сообщений
    def _on_banner_resize(self, event):
        """Текст переносится по реальной ширине полосы, а не по 400 px."""
        try:
            # минус рамка, значок и внутренние отступы
            self.banner.configure(wraplength=max(120, event.width - 52))
        except tk.TclError:
            pass

    def _banner_style(self, tone):
        """Цвет, значок и подпись для тона плашки.

        Красный и оранжевый — только для настоящих проблем (нет связи,
        ошибка входа). Сообщение администратора (MOTD) нейтральное: циан на
        тёмной теме и более тёмный бирюзовый на светлой — ради контраста.
        """
        dark = self.p.get("bg") == DARK["bg"]
        info = icons.NEON["cyan"] if dark else "#0b7285"
        if tone == "error":
            return (icons.NEON["red"] if dark else self.p["danger"], "alert", "Ошибка")
        if tone == "success":
            return (icons.NEON["lime"] if dark else self.p["success"], "check", "Готово")
        if tone == "hint":
            return (info, "info", "Подсказка")
        return (info, "bell", "Сообщение")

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

    def _set_banner(self, text, tone="info", caption=None):
        """Показать плашку: значок + подпись + текст. Пустой текст — скрыть."""
        text = " ".join(str(text or "").split())
        if not text:
            self._clear_banner()
            return
        accent, icon, default_caption = self._banner_style(tone)
        bg = _blend_hex(accent, self.p["surface"], 0.11)
        self.banner_card.configure(bg=bg, highlightbackground=accent,
                                   highlightcolor=accent)
        self.banner_icon.configure(bg=bg)
        self.banner_icon.delete("all")
        icons.draw(self.banner_icon, icon, 12, 10, size=15, color=accent)
        # информация — обычным цветом текста; проблема/успех — своим цветом
        fg = accent if tone in ("error", "success") else self.p["text"]
        self.banner.configure(bg=bg, fg=fg,
                              text=f"{caption or default_caption}: {text}")
        if not self.banner_card.winfo_ismapped():
            self.banner_card.pack(fill=tk.BOTH, expand=True)

    def _clear_banner(self):
        """Сбросить плашку: пустой MOTD, возврат к форме, успешный вход."""
        try:
            self.banner.configure(text="", bg=self.p["surface"], fg=self.p["text"])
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
            self.submit = self._remake_submit("Войти" if which == "login" else "Создать аккаунт",
                                              "logout" if which == "login" else "user")
            self.h2.configure(text=("Режим администратора" if self._admin_mode
                                    else ("Войдите, чтобы продолжить" if which == "login"
                                          else "Один ключ — один аккаунт")))
            self._scroll_top()
        elif which == "activate":
            self.tabs.place_forget()
            self.btns.grid()
            try:
                self.submit.pack_forget()
            except tk.TclError:
                pass
            self.submit = self._remake_submit("Активировать ключ", "key")
            self.h2.configure(text="Осталось продлить доступ")
            self._scroll_top()
        elif which == "steps":
            self.tabs.place_forget()
            self.btns.grid_remove()
            self.h2.configure(text="Это займёт пару секунд")
            self._scroll_top()
        else:                                   # maintenance
            self.tabs.place_forget()
            self.btns.grid_remove()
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
        if anim.effects_enabled() and which != "steps":
            fx.panel_in(frame, dy=12, ms=210)

    def _remake_submit(self, text, icon):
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
        b = GradientButton(self.btns, self.p, text=text, icon=icon, height=44, command=self._submit)
        b.pack(fill=tk.X)
        return b

    def _on_tab(self):
        if self.view in ("login", "register") and self.tab_var.get() != self.mode:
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

    def _status_failed(self):
        if self._maintenance:
            self._set_maint_facts("Не удалось проверить статус. Повторим через несколько секунд.")
            self._schedule_maint_poll()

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
        if self.view == "activate":
            return self._activate()
        if self.mode == "login":
            u, pw = self.in_user.get().strip(), self.in_pass.get()
            if not u or not pw:
                return self._shake("Введите логин и пароль")
            creds = {"username": u, "password": pw}
            self._start("login", creds, self.remember.get())
        else:
            if not self.consent.get():
                return self._shake("Поставьте галочку согласия с политикой конфиденциальности")
            key = self.rg_key.get().strip()
            u, pw = self.rg_user.get().strip(), self.rg_pass.get()
            if len(key) < 17:
                return self._shake("Введите ключ полностью: PE-XXXX-XXXX-XXXX")
            if len(u) < 3 or len(pw) < 8:
                return self._shake("Логин — от 3 символов, пароль — от 8")
            self._start("register", {"key": key, "username": u, "password": pw,
                                     "consent": True}, True)

    # ------------------------------------------ вход администратора в техработы
    def _open_admin_login(self):
        """Открыть компактную форму входа администратора поверх блока техработ."""
        if not self._maintenance or self._closed:
            return
        self._admin_mode = True
        self._busy = False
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
            return self._shake("Введите логин и пароль администратора")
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
        self._admin_submit_enabled(True)

    def _shake(self, message=None):
        """Карточка «трясётся», если что-то не так."""
        if message:
            self._set_banner(message, tone="error")
        if not anim.effects_enabled():
            return

        def upd(t):
            off = int(math.sin(t * math.pi * 6) * 9 * (1 - t))
            try:
                self.body.pack_configure(padx=(46 + off, 46 - off))
            except tk.TclError:
                pass
        anim.get(self.body).animate(380, upd, easing=anim.linear,
                                    on_done=lambda: upd(1.0), key=(id(self.body), "shake"))

    def _start(self, mode, creds, remember):
        self._creds = (mode, creds, remember)
        self._clear_banner()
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
        self.err.configure(text=e.message)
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
        self._show(self.tab_var.get())
        self._clear_banner()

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
        self.api.timeout = 1.5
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
