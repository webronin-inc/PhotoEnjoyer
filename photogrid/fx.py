"""Мелкие визуальные эффекты, общие для окон и панелей.

Здесь только композиция: сами кривые, таймер и отмена — в ``anim``.
"""
import tkinter as tk

from . import anim


def dialog_in(top, dy=8, duration=220):
    """Плавное появление окна: лёгкий scale-in + fade, без мигания.

    Размер окна анимируется только как имитация «выдоха» (97.5% → 100%) и
    всегда восстанавливается точно. Если окно ещё не показано, слишком мало
    или упирается в minsize — делается только fade-in."""
    def finish():
        try:
            top.attributes("-alpha", 1.0)
        except tk.TclError:
            pass

    if not anim.is_enabled():
        finish()
        return

    try:
        top.update_idletasks()
    except tk.TclError:
        return

    # масштабирование не должно упираться в minsize/невидимое окно
    try:
        min_w, min_h = top.wm_minsize()
        w, h = top.winfo_width(), top.winfo_height()
        can_scale = (top.winfo_ismapped() and w >= 160 and h >= 120
                     and w * 0.975 >= min_w + 4 and h * 0.975 >= min_h + 4)
    except tk.TclError:
        can_scale = False

    if can_scale:
        anim.scale_in(top, ms=duration, from_scale=0.975, dy=dy,
                      key=(id(top), "dialog_in"), on_done=finish)
    else:
        anim.fade_in(top, ms=duration, key=(id(top), "dialog_in"),
                     on_done=finish)

    # страховка: что бы ни случилось, окно не должно остаться невидимым
    try:
        top.after(int(duration) + 1500, finish)
    except tk.TclError:
        pass


def panel_in(widget, dy=14, ms=200):
    """Панель/вкладка мягко «въезжает» снизу на 12–18 px (ease-out-cubic)."""
    if widget is None:
        return None
    return anim.slide_in(widget, dy=dy, ms=ms, easing=anim.ease_out_cubic)


def _snapshot(host):
    """Снимок области панели (PIL Image) или None, если снять нельзя.

    Без снимка переключение всё равно произойдёт — просто без затухания."""
    try:
        from PIL import ImageGrab
    except Exception:
        return None
    try:
        host.update_idletasks()
        x, y = host.winfo_rootx(), host.winfo_rooty()
        w, h = host.winfo_width(), host.winfo_height()
        if w < 20 or h < 20:
            return None
        return ImageGrab.grab(bbox=(x, y, x + w, y + h))
    except Exception:
        return None


def crossfade_swap(host, swap, color="#0f0f17", ms=160, after=None):
    """Смена содержимого с перекрёстным затуханием.

    Пока старая панель ещё на экране, снимается её снимок и кладётся в
    прозрачный Toplevel поверх. Затем выполняется swap() (новая панель уже
    под снимком), а снимок плавно растворяется — старая картинка уходит,
    новая проявляется. Если снимок/прозрачность недоступны — обычный swap."""
    if host is None:
        swap()
        return
    # снимок экрана — только в режиме полных эффектов; в «мягких» достаточно
    # мгновенной смены и выезда новой панели
    if not anim.effects_enabled():
        swap()
        if after:
            after()
        return
    try:
        if not host.winfo_ismapped():
            swap()
            if after:
                after()
            return
    except tk.TclError:
        swap()
        return

    # предыдущий оверлей (быстрое переключение вкладок) — убрать
    old = getattr(host, "_pe_crossfade", None)
    if old is not None:
        try:
            old.destroy()
        except tk.TclError:
            pass
        host._pe_crossfade = None

    snap = _snapshot(host)
    overlay = None
    if snap is not None:
        try:
            from PIL import ImageTk
            x, y = host.winfo_rootx(), host.winfo_rooty()
            w, h = snap.size
            overlay = tk.Toplevel(host)
            overlay.overrideredirect(True)
            overlay.geometry(f"{w}x{h}+{x}+{y}")
            try:
                overlay.attributes("-topmost", True)
            except tk.TclError:
                pass
            pic = ImageTk.PhotoImage(snap)
            label = tk.Label(overlay, image=pic, bd=0, bg=color)
            label.image = pic                    # держим ссылку
            label.pack()
            overlay.update_idletasks()
            overlay.lift()
        except Exception:
            if overlay is not None:
                try:
                    overlay.destroy()
                except Exception:
                    pass
            overlay = None

    try:                                  # swap синхронный — ошибки не теряются
        swap()
    except Exception:
        if overlay is not None:
            try:
                overlay.destroy()
            finally:
                host._pe_crossfade = None
        raise
    if after:
        try:
            after()
        except Exception:
            pass

    if overlay is None:
        return

    host._pe_crossfade = overlay

    def upd(p):
        try:
            overlay.attributes("-alpha", 1.0 - p)
        except tk.TclError:
            pass

    def done():
        try:
            overlay.destroy()
        except tk.TclError:
            pass
        if getattr(host, "_pe_crossfade", None) is overlay:
            host._pe_crossfade = None

    anim.get(overlay).animate(ms, upd, on_done=done,
                              key=(id(host), "crossfade"),
                              target=overlay, easing=anim.ease_out_quad)


def _pady_of(w):
    """Исходный вертикальный отступ pack-виджета как (верх, низ)."""
    try:
        v = w.pack_info().get("pady", 0)
    except tk.TclError:
        return (0, 0)
    if isinstance(v, (tuple, list)):
        parts = [int(x) for x in v]
    elif isinstance(v, str):
        parts = [int(float(x)) for x in v.split()] or [0]
    else:
        parts = [int(v)]
    return (parts[0], parts[1] if len(parts) > 1 else parts[0])


def stagger_rise(widgets, dy=18, step=70, duration=420):
    """Каскадное появление: блоки по очереди «выезжают» снизу вверх.

    Работает для любых менеджеров (pack/place/grid): двигается только
    смещение, исходные отступы возвращаются в конце."""
    if not anim.effects_enabled():
        return
    for i, w in enumerate(widgets):
        if w is None:
            continue
        try:
            anim.slide_in(w, dy=dy, ms=duration, delay_ms=i * step,
                          easing=anim.ease_out_cubic,
                          key=(id(w), "rise"))
        except tk.TclError:
            pass


def toplevel(master, **kw):
    """tk.Toplevel, который плавно появляется, когда конструктор закончил
    строить окно (fade/scale-in запускается в idle)."""
    top = tk.Toplevel(master, **kw)
    if anim.is_enabled():
        try:
            top.attributes("-alpha", 0.0)
        except tk.TclError:
            return top
        # небольшая задержка: окно успевает получить настоящий размер, тогда
        # работает scale-in (иначе остаётся только fade)
        top.after(30, lambda: dialog_in(top))
        top.after(3000, lambda: _unhide(top))      # на случай сбоя анимации
    return top


def _unhide(top):
    try:
        if top.winfo_exists():
            top.attributes("-alpha", 1.0)
    except tk.TclError:
        pass
