"""Всплывающие уведомления («тосты») в правом нижнем углу окна.

Выезжают сбоку и снизу, мягко проявляются (цвет плавно уходит от фона окна
к цветам тоста), складываются стопкой и растворяются при авто-скрытии.
У тоста может быть кнопка действия (например, «Вернуть» после удаления).

Кадр меняет только цвета нескольких виджетов и их позицию — без пересборки
интерфейса. В простое таймеров нет: анимация живёт ровно столько, сколько
длится показ/скрытие.
"""
import tkinter as tk

from . import anim

_KIND_COLOR = {
    "info": "accent",
    "success": "success",
    "error": "danger",
    "warn": "warning",
}


class _Toast:
    def __init__(self, frame, inner, height, accent):
        self.frame = frame
        self.inner = inner
        self.height = height
        self.accent = accent
        self.x_off = 36.0        # смещение вправо (выезд)
        self.y_off = 0.0         # смещение вверх от нижнего края
        self.fade = 0.0          # 0 — цвета фона окна, 1 — обычные
        self.job = None
        self.dead = False
        self.dismissing = False
        self.text = None
        self.action = None


class ToastManager:
    MAX = 4
    GAP = 8
    MARGIN_X = 18
    MARGIN_Y = 44            # над статус-баром

    def __init__(self, root, palette):
        self.root = root
        self.palette = palette
        self._toasts = []

    # ------------------------------------------------------------------ API
    def show(self, text, kind="info", action=None, duration=3800):
        """action = ("Вернуть", callback)."""
        p = self.palette
        accent = p.get(_KIND_COLOR.get(kind, "accent"), p["accent"])
        base = p["bg"]

        outer = tk.Frame(self.root, bg=base, bd=0)
        inner = tk.Frame(outer, bg=base, bd=0)
        inner.pack(padx=(3, 1), pady=1)
        label = tk.Label(inner, text=text, bg=base, fg=base,
                         font=("Segoe UI", 10), justify="left", wraplength=320,
                         padx=14, pady=10)
        label.pack(side=tk.LEFT)

        toast_ref = []
        action_label = None

        if action:
            caption, cb = action

            def _run():
                try:
                    cb()
                finally:
                    if toast_ref:
                        self._dismiss(toast_ref[0])

            action_label = tk.Label(inner, text=caption, bg=base, fg=base,
                                    font=("Segoe UI", 10, "bold"), cursor="hand2",
                                    padx=12, pady=10)
            action_label.pack(side=tk.LEFT)
            action_label.bind("<Button-1>", lambda e: _run())
            action_label.bind(
                "<Enter>", lambda e: anim.animate_color(
                    action_label, None, p["text"], ms=110, prop="fg",
                    key=(id(action_label), "hover")))
            action_label.bind(
                "<Leave>", lambda e: anim.animate_color(
                    action_label, None, accent, ms=140, prop="fg",
                    key=(id(action_label), "hover")))
        else:
            for w in (outer, inner):
                w.bind("<Button-1>", lambda e: self._dismiss(toast_ref[0]))

        outer.update_idletasks()
        t = _Toast(outer, inner, outer.winfo_reqheight(), accent)
        t.text = label
        t.action = action_label
        toast_ref.append(t)
        self._toasts.append(t)

        # лишние старые убираем сразу
        while len(self._toasts) > self.MAX:
            self._dismiss(self._toasts[0], animate=False)

        self._layout(immediate_for=t)
        target_y = t.y_off
        t.y_off = target_y - 10.0        # «подъезжает» снизу
        t.x_off = 36.0                   # и сбоку
        self._apply_fade(t, 0.0)
        self._place(t)

        def upd(p):
            t.x_off = 36.0 * (1.0 - p)
            t.y_off = (target_y - 10.0) + 10.0 * p
            self._apply_fade(t, p)
            self._place(t)

        def done():
            t.x_off = 0.0
            t.y_off = target_y
            self._apply_fade(t, 1.0)
            self._place(t)

        anim.get(self.root).animate(230, upd, on_done=done,
                                    key=(id(t), "in"),
                                    easing=anim.ease_out_cubic)

        if duration:
            t.job = self.root.after(duration, lambda: self._dismiss(t))
        return t

    def clear(self):
        for t in list(self._toasts):
            self._dismiss(t, animate=False)

    # ------------------------------------------------------------ внутреннее
    def _target_y(self, index):
        """Смещение i-го тоста от нижнего края (0 — самый старый, внизу)."""
        y = float(self.MARGIN_Y)
        for t in self._toasts[:index]:
            y += t.height + self.GAP
        return y

    def _layout(self, immediate_for=None):
        for i, t in enumerate(self._toasts):
            if t.dead:
                continue
            target = self._target_y(i)
            if t is immediate_for:
                t.y_off = target
                self._place(t)
                continue
            start = t.y_off
            if abs(start - target) < 0.5:
                t.y_off = target
                self._place(t)
                continue
            anim.get(self.root).animate(
                200,
                lambda v, tt=t, a=start, b=target: self._set_y(tt, a + (b - a) * v),
                key=(id(t), "y"), easing=anim.ease_out_cubic)

    def _set_y(self, t, y):
        t.y_off = y
        self._place(t)

    def _place(self, t):
        if t.dead:
            return
        try:
            t.frame.place(relx=1.0, rely=1.0, anchor="se",
                          x=-self.MARGIN_X + int(round(t.x_off)),
                          y=-int(round(t.y_off)))
            t.frame.lift()
        except tk.TclError:
            pass

    def _apply_fade(self, t, f):
        """Проявление цветов от фона окна к финальным (fade без -alpha)."""
        f = max(0.0, min(1.0, f))
        if abs(t.fade - f) < 0.001:
            return
        t.fade = f
        p = self.palette
        base = p["bg"]
        outer_bg = anim.blend(t.accent, base, f)
        inner_bg = anim.blend(p["surface"], base, f)
        try:
            t.frame.configure(bg=outer_bg)
            t.inner.configure(bg=inner_bg)
            t.text.configure(bg=inner_bg, fg=anim.blend(p["text"], base, f))
            if t.action is not None:
                t.action.configure(bg=inner_bg,
                                   fg=anim.blend(t.accent, base, f))
        except tk.TclError:
            pass

    def _finish(self, t):
        if t.dead:
            return
        t.dead = True
        try:
            t.frame.destroy()
        except Exception:
            pass
        if t in self._toasts:
            self._toasts.remove(t)
            self._layout()

    def _dismiss(self, t, animate=True):
        if t.dead or t.dismissing:
            return
        t.dismissing = True
        if t.job is not None:
            try:
                self.root.after_cancel(t.job)
            except Exception:
                pass
            t.job = None

        a = anim.get(self.root)
        a.cancel((id(t), "in"))
        a.cancel((id(t), "y"))
        if not animate or not anim.is_enabled():
            self._finish(t)
            return

        start_x, start_fade = t.x_off, t.fade

        def upd(p):
            t.x_off = start_x + (28.0 - start_x) * p
            self._apply_fade(t, start_fade * (1.0 - p))
            self._place(t)

        a.animate(160, upd, on_done=lambda: self._finish(t),
                  key=(id(t), "out"), easing=anim.ease_in_cubic)
