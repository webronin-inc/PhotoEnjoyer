"""Неоновый фон окон-«витрин»: градиент, плавающие светящиеся пятна, искры."""
import math
import random
import tkinter as tk

from PIL import Image, ImageDraw, ImageFilter, ImageTk

from .. import anim, icons
from ..ui_widgets import _blend_hex


class NeonBackdrop:
    """Фон витрины: градиент, плавающие пятна и искры.

    Цвета берутся из палитры темы, поэтому фон одинаково уместен и в тёмном
    киберпанк-хабе, и в светлом HUD: в светлой теме градиент идёт от ``bg`` к
    ``border``, пятна полупрозрачнее, а искры — приглушённые, а не белые.
    """

    def __init__(self, canvas, width, height, palette):
        self.cv, self.w, self.h, self.p = canvas, width, height, palette
        self._dark = palette.get("scheme", "dark") != "light"
        self._phase = 0.0
        self._job = None
        self._closed = False
        bg = Image.new("RGB", (width, height))
        d = ImageDraw.Draw(bg)
        top = self._rgb(palette["bg"])
        bottom = self._rgb(_blend_hex(palette["bg"], palette["border"],
                                      0.70 if self._dark else 0.55))
        for y in range(height):
            t = y / max(1, height - 1)
            d.line([(0, y), (width, y)],
                   fill=tuple(int(round(a + (b - a) * t))
                              for a, b in zip(top, bottom)))
        self._bg = ImageTk.PhotoImage(bg)
        canvas.create_image(0, 0, image=self._bg, anchor="nw", tags="backdrop")
        self.blobs = []
        # в светлой теме берём затемнённые оттенки палитры (palette["neon"]),
        # иначе неоновые пятна «выжигают» светлый фон
        hues = palette.get("neon") or icons.NEON
        for i, hue in enumerate(("violet", "cyan", "pink")):
            size = 420
            img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            col = self._rgb(hues[hue])
            alpha = 105 if self._dark else 42
            ImageDraw.Draw(img).ellipse((70, 70, size - 70, size - 70),
                                        fill=col + (alpha,))
            ph = ImageTk.PhotoImage(img.filter(ImageFilter.GaussianBlur(62)))
            item = canvas.create_image(width * (0.2 + 0.3 * i), height * 0.5,
                                       image=ph, tags="backdrop")
            self.blobs.append([ph, item, random.uniform(0, 6.28),
                               0.55 + i * 0.22])
        self._particle = (palette["text"] if self._dark
                          else palette["text_faint"])
        self.parts = [[random.uniform(0, width), random.uniform(0, height),
                       random.uniform(0.15, 0.5), random.uniform(1.1, 2.4),
                       canvas.create_oval(0, 0, 0, 0, fill=self._particle,
                                          outline="", tags="backdrop")]
                      for _ in range(34)]

    @staticmethod
    def _rgb(hex_color):
        h = str(hex_color).lstrip("#")
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))

    def start(self):
        if self._job is None and not self._closed:
            self._job = self.cv.after(40, self._tick)

    def stop(self):
        self._closed = True
        if self._job is not None:
            try:
                self.cv.after_cancel(self._job)
            except Exception:
                pass
            self._job = None

    def _tick(self):
        self._job = None
        if self._closed:
            return
        try:
            if self.cv.winfo_exists() and anim.effects_enabled():
                self._phase += 0.012
                for ph, item, off, speed in self.blobs:
                    t = self._phase * speed + off
                    self.cv.coords(item, self.w / 2 + math.sin(t) * self.w * 0.34,
                                   self.h / 2 + math.cos(t * 0.8) * self.h * 0.30)
                for pt in self.parts:
                    pt[1] -= pt[2]
                    if pt[1] < -4:
                        pt[0], pt[1] = random.uniform(0, self.w), self.h + 4
                    r = pt[3]
                    self.cv.coords(pt[4], pt[0] - r, pt[1] - r, pt[0] + r, pt[1] + r)
                    # в тёмной теме искры почти белые, в светлой — серые
                    base = 0.30 if self._dark else 0.42
                    swing = 0.22 if self._dark else 0.18
                    self.cv.itemconfigure(pt[4], fill=_blend_hex(
                        self._particle, self.p["bg"],
                        base + swing * math.sin(pt[1] / 40)))
            self._job = self.cv.after(40, self._tick)
        except tk.TclError:
            pass
