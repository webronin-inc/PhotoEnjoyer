"""Движок анимаций: один общий таймер на все твины.

Принципы:
* В простое (нет активных анимаций) таймер не работает — CPU не тратится.
* Анимации можно отключить целиком (Настройки → «Анимации интерфейса»):
  тогда каждая анимация сразу выставляет конечное значение, без ``after``.
* Повторный запуск с тем же key отменяет предыдущую анимацию, поэтому
  быстрые наведения/уводы мыши не накапливаются.
* Если передан ``target`` (виджет/ Canvas), твин сам снимается, когда цель
  уничтожена — в консоль не летят TclError, а кадры не тратятся зря.
* ``on_cancel`` позволяет аккуратно откатить промежуточное состояние
  (например, вернуть координаты элемента на место).

Уровни: ``full`` — все эффекты, ``soft`` — быстрее и без декора,
``off`` — без анимаций (сразу конечное состояние).

Публичные хелперы для других модулей:
    fade_in / fade_out, slide_in / slide_out, ripple, animate_color,
    scale_in, tween_attr.
"""
import math
import time


# ------------------------------------------------------------ функции плавности
def linear(t):
    return t


def ease_in_quad(t):
    return t * t


def ease_out_quad(t):
    return 1 - (1 - t) * (1 - t)


def ease_in_cubic(t):
    return t * t * t


def ease_out_cubic(t):
    return 1 - (1 - t) ** 3


def ease_in_out_cubic(t):
    return 4 * t * t * t if t < 0.5 else 1 - ((-2 * t + 2) ** 3) / 2


def ease_out_quart(t):
    return 1 - (1 - t) ** 4


def ease_out_quint(t):
    return 1 - (1 - t) ** 5


def ease_in_out_quad(t):
    return 2 * t * t if t < 0.5 else 1 - ((-2 * t + 2) ** 2) / 2


def ease_out_back(t, s=1.70158):
    """Небольшой «перелёт» в конце — для эффекта пружинки."""
    t -= 1
    return 1 + t * t * ((s + 1) * t + s)


def ease_out_expo(t):
    return 1.0 if t >= 1 else 1 - 2 ** (-10 * t)


def lerp(a, b, t):
    return a + (b - a) * t


def clamp01(t):
    return 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)


def pulse_curve(t):
    """0→1→0 за один период (для «дыхания»)."""
    return 0.5 - 0.5 * math.cos(2 * math.pi * t)


# ------------------------------------------------------------------- цвета
def _to_rgb(color, widget=None):
    """#rgb/#rrggbb или именованный цвет Tk → (r, g, b) 0..255."""
    if isinstance(color, (tuple, list)) and len(color) == 3:
        return tuple(max(0, min(255, int(c))) for c in color)
    s = str(color).strip()
    if s.startswith("#"):
        h = s[1:]
        if len(h) == 3:
            h = "".join(ch * 2 for ch in h)
        if len(h) >= 6:
            try:
                return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
            except ValueError:
                pass
    if widget is not None:
        try:
            r, g, b = widget.winfo_rgb(s)
            return r >> 8, g >> 8, b >> 8
        except Exception:
            pass
    return (0, 0, 0)


def blend(color_a, color_b, t, widget=None):
    """Смешивает два цвета: t=0 → color_b, t=1 → color_a."""
    t = clamp01(t)
    r1, g1, b1 = _to_rgb(color_a, widget)
    r2, g2, b2 = _to_rgb(color_b, widget)
    return "#%02x%02x%02x" % (int(round(r1 * t + r2 * (1 - t))),
                              int(round(g1 * t + g2 * (1 - t))),
                              int(round(b1 * t + b2 * (1 - t))))


# ------------------------------------------------------------------- движок
class Animator:
    FRAME_MS = 16          # ~60 кадров/с

    def __init__(self, root, clock=time.monotonic):
        self.root = root
        self.enabled = True
        self._clock = clock
        self._tweens = []
        self._job = None
        self._errors = 0

    # ---------------------------------------------------------------- API
    def animate(self, duration_ms, on_update, on_done=None,
                easing=ease_out_cubic, key=None, delay_ms=0,
                target=None, on_cancel=None):
        """Запускает анимацию: on_update(p) вызывается с p от 0 до 1
        (уже со сглаживанием). Возвращает объект-ручку или None.

        target — виджет/Canvas для проверки жизни; on_cancel — откат при
        отмене (не вызывается, если анимация дошла до конца)."""
        if key is not None:
            self.cancel(key)

        speed = _SPEED.get(LEVEL, 1.0)
        duration_ms = max(0.0, float(duration_ms)) * speed
        if not self.enabled or duration_ms <= 0:
            # без анимации — сразу в конечное состояние (и тоже без after)
            ok = self._safe_call(on_update, 1.0)
            if ok and on_done:
                self._safe_call(on_done)
            return None

        tw = {
            "start": self._clock() + max(0, delay_ms) / 1000.0,
            "dur": duration_ms / 1000.0,
            "update": on_update,
            "done": on_done,
            "cancel": on_cancel,
            "easing": easing,
            "key": key,
            "target": target,
        }
        self._tweens.append(tw)
        self._ensure_running()
        return tw

    def cancel(self, key):
        """Отменяет анимацию(и) с этим key (без вызова on_done)."""
        if key is None:
            return
        keep, cancelled = [], []
        for t in self._tweens:
            (cancelled if t["key"] == key else keep).append(t)
        if not cancelled:
            return
        self._tweens = keep
        for t in cancelled:
            if t["cancel"]:
                self._safe_call(t["cancel"])
        if not self._tweens:
            self._cancel_job()

    def stop_all(self, finish=False):
        """Останавливает все анимации. finish=True — выставить конечные значения."""
        tweens, self._tweens = self._tweens, []
        for t in tweens:
            if finish:
                ok = self._safe_call(t["update"], 1.0)
                if ok and t["done"]:
                    self._safe_call(t["done"])
            elif t["cancel"]:
                self._safe_call(t["cancel"])
        self._cancel_job()

    def set_enabled(self, enabled):
        enabled = bool(enabled)
        if self.enabled == enabled:
            return
        self.enabled = enabled
        if not self.enabled:
            self.stop_all(finish=True)

    @property
    def active(self):
        return bool(self._tweens)

    # ---------------------------------------------------------- внутренности
    def _ensure_running(self):
        if self._job is None and self._tweens:
            try:
                self._job = self.root.after(self.FRAME_MS, self._tick)
            except Exception:
                self._job = None

    def _cancel_job(self):
        if self._job is not None:
            try:
                self.root.after_cancel(self._job)
            except Exception:
                pass
            self._job = None

    def _safe_call(self, fn, *args):
        try:
            fn(*args)
            return True
        except Exception as e:
            # виджет мог быть уничтожен (смена темы, закрытие окна) — это норма
            if type(e).__name__ != "TclError":
                self._errors += 1
                if self._errors <= 5:
                    print(f"[anim] ошибка в анимации: {e!r}")
            return False

    @staticmethod
    def _alive(target):
        """Жив ли виджет/Canvas (для item-анимаций передаётся сам Canvas)."""
        if target is None:
            return True
        try:
            exists = getattr(target, "winfo_exists", None)
            if exists is not None:
                return bool(exists())
        except Exception:
            return False
        return True

    def _tick(self):
        self._job = None
        now = self._clock()
        alive, finished = [], []
        for tw in self._tweens:
            target = tw["target"]
            if target is not None and not self._alive(target):
                if tw["cancel"]:                       # цель умерла — тихо снимаем
                    self._safe_call(tw["cancel"])
                continue
            if now < tw["start"]:
                alive.append(tw)
                continue
            t = min(1.0, (now - tw["start"]) / tw["dur"])
            try:
                p = tw["easing"](t)
            except Exception:
                p = t
            ok = self._safe_call(tw["update"], p)
            if not ok:
                if tw["cancel"]:                       # виджет умер — снимаем твин
                    self._safe_call(tw["cancel"])
                continue
            if t >= 1.0:
                finished.append(tw)
            else:
                alive.append(tw)
        self._tweens = alive
        for tw in finished:
            if tw["done"]:
                self._safe_call(tw["done"])
        self._ensure_running()


# --------------------------------------------------------- общий экземпляр
_instances = {}
_default_enabled = True


def get(widget):
    """Возвращает Animator для окна, которому принадлежит виджет."""
    try:
        root = widget._root()
    except Exception:
        root = widget
    an = _instances.get(root)
    if an is None:
        an = Animator(root)
        an.enabled = _default_enabled
        _instances[root] = an
    return an


def set_enabled(enabled):
    """Включает/выключает анимации во всём приложении."""
    global _default_enabled
    _default_enabled = bool(enabled)
    for an in list(_instances.values()):
        an.set_enabled(enabled)


def is_enabled():
    return _default_enabled and LEVEL != "off"


# Уровни анимации: full — всё, soft — быстрее и без «эффектов» (частицы,
# рябь, конфетти), off — без анимаций (для слабых ПК и тех, кому мешает).
LEVELS = ("full", "soft", "off")
LEVEL = "full"
_SPEED = {"full": 1.0, "soft": 0.7, "off": 0.0}


def set_level(level):
    global LEVEL
    LEVEL = level if level in _SPEED else "full"
    set_enabled(LEVEL != "off")


def level():
    return LEVEL


def effects_enabled():
    """Декоративные эффекты (частицы, рябь, конфетти, неоновое мерцание)."""
    return LEVEL == "full" and _default_enabled


# ------------------------------------------------------------------ утилиты
def _is_item(target):
    return isinstance(target, (int, str)) and not isinstance(target, bool)


def _pad_pair(value):
    """pack/grid padx/pady → (a, b) целыми."""
    if isinstance(value, (tuple, list)):
        parts = [int(float(x)) for x in value]
    elif isinstance(value, str):
        parts = [int(float(x)) for x in value.split()] or [0]
    else:
        parts = [int(float(value or 0))]
    return parts[0], (parts[1] if len(parts) > 1 else parts[0])


def _alpha_capable(widget):
    try:
        return widget.winfo_class() in ("Toplevel", "Tk")
    except Exception:
        return False


def _set_alpha(widget, value):
    try:
        widget.attributes("-alpha", max(0.0, min(1.0, float(value))))
        return True
    except Exception:
        return False


def _widget_bg(widget, fallback="#000000"):
    try:
        return widget.cget("bg")
    except Exception:
        return fallback


# -------------------------------------------------------- публичные хелперы
def fade_in(widget, ms=180, delay_ms=0, key=None, on_done=None):
    """Плавно проявляет окно (Toplevel/Tk) через ``-alpha``.

    Для Canvas рисует дешёвую «вуаль» из одного прямоугольника
    (смена stipple, без перерисовки полотна). Для остальных виджетов
    анимация не поддерживается — сразу финальное состояние."""
    key = key or ("fade_in", id(widget))
    if _alpha_capable(widget):
        if not _set_alpha(widget, 0.0):
            if on_done:
                on_done()
            return None

        def upd(p):
            _set_alpha(widget, p)

        def done():
            _set_alpha(widget, 1.0)
            if on_done:
                on_done()

        return get(widget).animate(ms, upd, on_done=done, key=key,
                                   delay_ms=delay_ms, target=widget,
                                   on_cancel=lambda: _set_alpha(widget, 1.0))
    try:
        is_canvas = widget.winfo_class() == "Canvas"
    except Exception:
        is_canvas = False
    if not is_canvas:
        if on_done:
            on_done()
        return None

    # Canvas: вуаль-прямоугольник, 6 ступеней stipple — без перерисовки items
    try:
        w = max(1, widget.winfo_width())
        h = max(1, widget.winfo_height())
        veil = widget.create_rectangle(0, 0, w, h, fill=_widget_bg(widget),
                                       outline="", stipple="gray75")
        widget.tag_raise(veil)
    except Exception:
        if on_done:
            on_done()
        return None
    steps = ("gray75", "gray50", "gray25", "gray12", "")

    def upd(p):
        idx = min(len(steps) - 1, int(p * len(steps)))
        try:
            if idx >= len(steps) - 1:
                widget.delete(veil)
            else:
                widget.itemconfigure(veil, stipple=steps[idx])
        except Exception:
            pass

    def cleanup():
        try:
            widget.delete(veil)
        except Exception:
            pass

    def done():
        cleanup()
        if on_done:
            on_done()

    return get(widget).animate(ms, upd, on_done=done, key=key,
                               delay_ms=delay_ms, target=widget,
                               on_cancel=cleanup)


def fade_out(widget, ms=140, delay_ms=0, key=None, on_done=None):
    """Плавно скрывает окно через ``-alpha`` (для Canvas — вуаль)."""
    key = key or ("fade_out", id(widget))
    if not _alpha_capable(widget):
        if on_done:
            on_done()
        return None
    try:
        start = float(widget.attributes("-alpha"))
    except Exception:
        start = 1.0
    if not _set_alpha(widget, start):
        if on_done:
            on_done()
        return None

    def upd(p):
        _set_alpha(widget, start * (1.0 - p))

    def done():
        _set_alpha(widget, 0.0)
        if on_done:
            on_done()

    return get(widget).animate(ms, upd, on_done=done, key=key,
                               delay_ms=delay_ms, target=widget,
                               on_cancel=lambda: _set_alpha(widget, start))


def slide_in(target, dx=0, dy=12, ms=200, canvas=None, key=None,
             easing=ease_out_cubic, delay_ms=0, on_done=None):
    """Выезд элемента/панели из смещения (dx, dy) в штатное положение.

    target — Canvas-item (тогда обязателен canvas) или виджет. Для виджета
    поддерживаются place/pack/grid и Toplevel (анимируется только смещение,
    размер не меняется). При отмене позиция возвращается на место."""
    is_item = _is_item(target) and canvas is not None
    if is_item:
        key = key or ("slide_in", id(canvas), target)
        get(canvas).cancel(key)          # недоигранный выезд вернёт базу
        try:
            base = list(canvas.coords(target))
        except Exception:
            base = []
        if not base:
            if on_done:
                on_done()
            return None

        def shifted(k):
            out = []
            for i, v in enumerate(base):
                out.append(v + (dx if i % 2 == 0 else dy) * k)
            return out

        try:
            canvas.coords(target, *shifted(1.0))
        except Exception:
            pass

        def upd(p):
            canvas.coords(target, *shifted(1.0 - p))

        def restore():
            try:
                canvas.coords(target, *base)
            except Exception:
                pass

        def done():
            restore()
            if on_done:
                on_done()

        return get(canvas).animate(ms, upd, on_done=done, key=key,
                                   delay_ms=delay_ms, target=canvas,
                                   on_cancel=restore, easing=easing)

    # ---- виджет
    key = key or ("slide_in", id(target))
    get(target).cancel(key)              # недоигранный выезд вернёт отступы
    try:
        cls = target.winfo_class()
    except Exception:
        if on_done:
            on_done()
        return None

    if cls in ("Toplevel", "Tk"):
        return _slide_window(target, dx, dy, ms, key, easing, delay_ms, on_done)

    try:
        manager = target.winfo_manager()
    except Exception:
        manager = ""
    if manager not in ("place", "pack", "grid"):
        if on_done:
            on_done()
        return None

    restore, base = _make_pad_restorer(target, manager)

    def upd(p):
        _apply_pad_offset(target, manager, base, (dx, dy), 1.0 - p)

    def done():
        restore()
        if on_done:
            on_done()

    return get(target).animate(ms, upd, on_done=done, key=key,
                               delay_ms=delay_ms, target=target,
                               on_cancel=restore, easing=easing)


def slide_out(target, dx=0, dy=12, ms=180, canvas=None, key=None,
              easing=ease_out_cubic, on_done=None):
    """Обратный выезд: элемент уходит в смещение (dx, dy)."""
    is_item = _is_item(target) and canvas is not None
    if is_item:
        key = key or ("slide_out", id(canvas), target)
        try:
            base = list(canvas.coords(target))
        except Exception:
            base = []
        if not base:
            if on_done:
                on_done()
            return None

        def shifted(k):
            out = []
            for i, v in enumerate(base):
                out.append(v + (dx if i % 2 == 0 else dy) * k)
            return out

        def upd(p):
            canvas.coords(target, *shifted(p))

        def restore():
            try:
                canvas.coords(target, *base)
            except Exception:
                pass

        def done():
            if on_done:
                on_done()

        return get(canvas).animate(ms, upd, on_done=done, key=key,
                                   target=canvas, on_cancel=restore, easing=easing)

    key = key or ("slide_out", id(target))
    try:
        cls = target.winfo_class()
    except Exception:
        if on_done:
            on_done()
        return None
    if cls in ("Toplevel", "Tk"):
        return _slide_window(target, dx, dy, ms, key, easing, 0, on_done)
    try:
        manager = target.winfo_manager()
    except Exception:
        manager = ""
    if manager not in ("place", "pack", "grid"):
        if on_done:
            on_done()
        return None
    restore, base = _make_pad_restorer(target, manager)

    def upd(p):
        _apply_pad_offset(target, manager, base, (dx, dy), p)

    return get(target).animate(ms, upd, on_done=on_done, key=key,
                               target=target, on_cancel=restore, easing=easing)


def _slide_window(top, dx, dy, ms, key, easing, delay_ms, on_done):
    """Смещение Toplevel без изменения размера (никаких 1×1!)."""
    try:
        top.update_idletasks()
        x, y = top.winfo_x(), top.winfo_y()
        visible = bool(top.winfo_ismapped()) and top.winfo_width() > 50
    except Exception:
        if on_done:
            on_done()
        return None

    def apply(off_x, off_y):
        try:
            top.geometry(f"+{int(x + off_x)}+{int(y + off_y)}")
        except Exception:
            pass

    if not visible:
        if on_done:
            on_done()
        return None
    apply(dx, dy)

    def upd(p):
        apply(dx * (1.0 - p), dy * (1.0 - p))

    def restore():
        apply(0, 0)

    def done():
        restore()
        if on_done:
            on_done()

    return get(top).animate(ms, upd, on_done=done, key=key,
                            delay_ms=delay_ms, target=top,
                            on_cancel=restore, easing=easing)


def _make_pad_restorer(widget, manager):
    """Запоминает штатные отступы → (восстановить, base).

    Для pack/grid храним пары (левый/верхний, правый/нижний) целиком, чтобы
    после анимации не потерять асимметричные отступы (pady=(0, 8) и т.п.)."""
    base = ((0, 0), (0, 0))
    try:
        if manager == "place":
            info = widget.place_info()
            base = ((int(float(info.get("x") or 0)),
                     int(float(info.get("y") or 0))), (0, 0))
        elif manager == "pack":
            info = widget.pack_info()
            base = (_pad_pair(info.get("padx", 0)),
                    _pad_pair(info.get("pady", 0)))
        else:
            info = widget.grid_info()
            base = (_pad_pair(info.get("padx", 0)),
                    _pad_pair(info.get("pady", 0)))
    except Exception:
        pass

    def restore():
        _apply_pad_offset(widget, manager, base, (0, 0), 1.0)

    return restore, base


def _apply_pad_offset(widget, manager, base, offset, k):
    """k=1 — штатное положение, k=0 — смещение на offset от base."""
    try:
        if manager == "place":
            bx, by = base[0]
            widget.place_configure(
                x=int(round(bx + offset[0] * k)),
                y=int(round(by + offset[1] * k)))
        elif manager == "pack":
            px, py = base
            widget.pack_configure(
                padx=(int(round(px[0] + offset[0] * k)), px[1]),
                pady=(int(round(py[0] + offset[1] * k)), py[1]))
        else:
            gx, gy = base
            widget.grid_configure(
                padx=(int(round(gx[0] + offset[0] * k)), gx[1]),
                pady=(int(round(gy[0] + offset[1] * k)), gy[1]))
    except Exception:
        pass


def _corner_mask(canvas, w, h, r, bg):
    """Маски-уголки: обрезают рябь по скруглённому прямоугольнику."""
    r = max(0, min(int(r), w // 2, h // 2))
    if r <= 0:
        return []
    steps = 10
    out = []

    def arc(cx, cy, a0, a1):
        pts = []
        for i in range(steps + 1):
            a = math.radians(a0 + (a1 - a0) * i / steps)
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
        return pts

    # (0,0): верх-лево; (w-r,0): верх-право; (0,h-r): низ-лево; (w-r,h-r): низ-право
    corners = [
        [(0, 0), (r, 0)] + arc(r, r, -90, -180) + [(0, r)],
        [(w - r, 0)] + arc(w - r, r, -90, 0) + [(w, r), (w, 0)],
        [(0, h - r)] + arc(r, h - r, 180, 90) + [(r, h), (0, h)],
        [(w - r, h)] + arc(w - r, h - r, 90, 0) + [(w, h - r), (w, h)],
    ]
    for pts in corners:
        flat = []
        for x, y in pts:
            flat.extend((x, y))
        try:
            out.append(canvas.create_polygon(flat, fill=bg, outline=""))
        except Exception:
            pass
    return out


def ripple(canvas, x, y, color, ms=420, bg=None, radius=12, key=None,
           keep_above=(), on_frame=None, on_done=None):
    """Волна от точки клика: 2 кольца, маски углов, без перерисовки полотна.

    Возвращает твин или None (если декоративные эффекты выключены)."""
    if not effects_enabled():
        return None
    an = get(canvas)
    key = key or ("ripple", id(canvas), int(x), int(y))
    an.cancel(key)
    try:
        w = max(2, canvas.winfo_width())
        h = max(2, canvas.winfo_height())
        if w <= 2 or h <= 2:
            w = max(2, int(canvas.cget("width") or 2))
            h = max(2, int(canvas.cget("height") or 2))
        bg = bg or _widget_bg(canvas, "#000000")
        r0 = max(3.0, min(w, h) * 0.10)
        max_r = math.hypot(max(x, w - x), max(y, h - y)) + 2
        # «волна»: светлый диск + два кольца; всё живёт на одном наборе items
        disk = canvas.create_oval(x - r0, y - r0, x + r0, y + r0,
                                  fill=blend(color, bg, 0.14), outline="")
        outer = canvas.create_oval(x - r0, y - r0, x + r0, y + r0,
                                   outline=color, width=3)
        inner = canvas.create_oval(x - r0, y - r0, x + r0, y + r0,
                                   outline=color, width=1)
        masks = _corner_mask(canvas, w, h, radius, bg)
        for item in keep_above:
            try:
                canvas.tag_raise(item)
            except Exception:
                pass
    except Exception:
        return None

    items = [disk, outer, inner] + masks

    def cleanup():
        for it in items:
            try:
                canvas.delete(it)
            except Exception:
                pass

    def upd(p):
        try:
            r = r0 + (max_r - r0) * p
            canvas.coords(disk, x - r, y - r, x + r, y + r)
            canvas.itemconfigure(disk, fill=blend(color, bg, 0.14 * (1.0 - p)))
            canvas.coords(outer, x - r, y - r, x + r, y + r)
            canvas.itemconfigure(
                outer, outline=blend(color, bg, 0.62 * (1.0 - p)),
                width=max(1, int(round(3 - 2.2 * p))))
            r2 = r * 0.66
            canvas.coords(inner, x - r2, y - r2, x + r2, y + r2)
            canvas.itemconfigure(inner, outline=blend(color, bg, 0.38 * (1.0 - p)),
                                 width=1)
        except Exception:
            pass
        if on_frame:
            on_frame(p)

    def done():
        cleanup()
        if on_done:
            on_done()

    return an.animate(ms, upd, on_done=done, key=key, target=canvas,
                      easing=ease_out_cubic, on_cancel=cleanup)


def animate_color(target, start, end, ms=160, prop="bg", canvas=None,
                  key=None, easing=ease_out_cubic, delay_ms=0, on_done=None):
    """Плавно меняет цвет виджета (bg/fg) или Canvas-item (fill/outline).

    start/end — цвета (можно None, тогда берётся текущий)."""
    is_item = _is_item(target) and canvas is not None
    if is_item:
        key = key or ("color", id(canvas), target, prop)
        try:
            if start is None:
                start = canvas.itemcget(target, prop)
            canvas.itemconfigure(target, **{prop: start})
        except Exception:
            if on_done:
                on_done()
            return None

        def upd(p):
            canvas.itemconfigure(target, **{prop: blend(end, start, p)})

        def done():
            try:
                canvas.itemconfigure(target, **{prop: end})
            except Exception:
                pass
            if on_done:
                on_done()

        return get(canvas).animate(ms, upd, on_done=done, key=key,
                                   delay_ms=delay_ms, target=canvas,
                                   easing=easing)

    key = key or ("color", id(target), prop)
    try:
        if start is None:
            start = target.cget(prop)
        target.configure(**{prop: start})
    except Exception:
        if on_done:
            on_done()
        return None

    def upd(p):
        try:
            target.configure(**{prop: blend(end, start, p)})
        except Exception:
            pass

    def done():
        try:
            target.configure(**{prop: end})
        except Exception:
            pass
        if on_done:
            on_done()

    return get(target).animate(ms, upd, on_done=done, key=key,
                               delay_ms=delay_ms, target=target, easing=easing)


def scale_in(widget, ms=200, from_scale=0.975, dy=0, fade=True,
             delay_ms=0, key=None, on_done=None):
    """Лёгкий scale-in окна (Toplevel/Tk): масштаб + прозрачность.

    Размер и положение всегда восстанавливаются точно — окно не может
    «схлопнуться» в точку. Если окно ещё не показано/слишком мало,
    выполняется только fade-in."""
    key = key or ("scale_in", id(widget))
    if not _alpha_capable(widget):
        return fade_in(widget, ms=ms, delay_ms=delay_ms, key=key, on_done=on_done)
    try:
        widget.update_idletasks()
        w, h = widget.winfo_width(), widget.winfo_height()
        x, y = widget.winfo_x(), widget.winfo_y()
        visible = bool(widget.winfo_ismapped()) and w >= 160 and h >= 120
        min_w, min_h = widget.wm_minsize()
        # не упираемся в minsize — иначе окно «дёргается» на каждом кадре
        if w * from_scale < min_w + 4 or h * from_scale < min_h + 4:
            visible = False
    except Exception:
        return fade_in(widget, ms=ms, delay_ms=delay_ms, key=key, on_done=on_done)

    if not visible or from_scale >= 0.999:
        return fade_in(widget, ms=ms, delay_ms=delay_ms, key=key, on_done=on_done)
    if not _set_alpha(widget, 0.0 if fade else 1.0):
        return fade_in(widget, ms=ms, delay_ms=delay_ms, key=key, on_done=on_done)

    cx, cy = x + w / 2.0, y + h / 2.0

    def restore():
        try:
            widget.geometry(f"{w}x{h}+{x}+{y}")
            if fade:
                widget.attributes("-alpha", 1.0)
        except Exception:
            pass

    def upd(p):
        try:
            s = from_scale + (1.0 - from_scale) * p
            nw, nh = max(1, int(round(w * s))), max(1, int(round(h * s)))
            nx = int(round(cx - nw / 2.0))
            ny = int(round(cy - nh / 2.0 + dy * (1.0 - p)))
            widget.geometry(f"{nw}x{nh}+{nx}+{ny}")
            if fade:
                widget.attributes("-alpha", p)
        except Exception:
            pass

    def done():
        restore()
        if on_done:
            on_done()

    return get(widget).animate(ms, upd, on_done=done, key=key,
                               delay_ms=delay_ms, target=widget,
                               on_cancel=restore, easing=ease_out_cubic)


def tween_attr(widget, attr, target, duration=140, easing=ease_out_cubic,
               redraw=None):
    """Плавно меняет число widget.<attr> до target и вызывает redraw()."""
    start = float(getattr(widget, attr))
    redraw = redraw or getattr(widget, "_redraw", None)
    key = (id(widget), attr)
    if abs(start - target) < 1e-3:
        # Значение уже у цели, но может висеть ещё не начавшаяся анимация в
        # обратную сторону (быстрое Enter→Leave до первого тика): без отмены
        # она дойдёт до конца и подсветка «залипнет».
        get(widget).cancel(key)
        setattr(widget, attr, float(target))
        return

    def upd(p):
        setattr(widget, attr, start + (target - start) * p)
        if redraw:
            redraw()

    return get(widget).animate(duration, upd, easing=easing, key=key,
                               target=widget)
