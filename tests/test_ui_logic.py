"""Тесты логики UI-виджетов и публичных хелперов анимаций.

Часть тестов поднимает настоящее окно Tk (на headless-машине — skip);
тайминги короткие, чтобы не зависеть от скорости CI."""
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
pytest.importorskip("tkinter")


@pytest.fixture
def root():
    import tkinter as tk
    try:
        r = tk.Tk()
    except tk.TclError:
        pytest.skip("нет дисплея для Tk")
    from photogrid import anim
    anim.set_level("full")
    yield r
    r.destroy()


def pump(root, sec=0.35):
    end = time.time() + sec
    while time.time() < end:
        root.update()
        time.sleep(0.004)


def test_particles_spread_over_whole_bar():
    """Раньше частицы возрождались через ~1–2 с и кучковались у левого края."""
    import random
    from photogrid.ui_widgets import _Particle

    random.seed(1)
    w, h = 1200, 34
    ps = [_Particle(w, h) for _ in range(14)]
    for _ in range(3000):                       # ~2.5 минуты работы
        for p in ps:
            p.step(w, h)
    xs = sorted(p.x for p in ps)
    assert xs[-1] > w * 0.6, xs                 # дальняя частица далеко от левого края
    assert sum(1 for x in xs if x > w * 0.25) >= 7, xs   # не кучкуются слева
    assert all(h * 0.1 <= p.y <= h * 0.9 for p in ps)


def test_particles_respawn_only_after_leaving_right_edge():
    from photogrid.ui_widgets import _Particle

    p = _Particle(100, 34, spread=False)
    assert p.x < 0
    start_x = p.x
    for _ in range(20):
        p.step(100, 34)
        assert p.x >= start_x                   # не «возрождается» посреди панели


def test_blend_hex_bounds():
    from photogrid.ui_widgets import _blend_hex
    assert _blend_hex("#ffffff", "#000000", 0) == "#000000"
    assert _blend_hex("#ffffff", "#000000", 1) == "#ffffff"
    assert _blend_hex("#ffffff", "#000000", 7) == "#ffffff"   # alpha зажимается


# ------------------------------------------------- публичные хелперы anim
def test_slide_in_item_returns_to_base_and_cancels(root):
    import tkinter as tk
    from photogrid import anim

    c = tk.Canvas(root, width=120, height=80)
    c.pack()
    item = c.create_rectangle(20, 20, 60, 40, fill="#fff")
    base = tuple(c.coords(item))

    anim.slide_in(item, dx=12, dy=8, ms=90, canvas=c, key="slide")
    pump(root, 0.3)
    assert tuple(c.coords(item)) == base

    # отмена на середине — координаты обязаны вернуться на место
    anim.slide_in(item, dx=12, dy=8, ms=400, canvas=c, key="slide")
    pump(root, 0.05)
    anim.get(c).cancel("slide")
    assert tuple(c.coords(item)) == base


def test_slide_in_widget_restores_asymmetric_padding(root):
    import tkinter as tk
    from photogrid import anim

    fr = tk.Frame(root, width=60, height=30, bg="#222222")
    fr.pack(pady=(4, 10))
    root.update()
    def pady_now():
        v = fr.pack_info()["pady"]
        return tuple(v) if isinstance(v, (tuple, list)) else (int(v),)

    anim.slide_in(fr, dy=12, ms=70, key="wslide")
    pump(root, 0.25)
    assert pady_now() == (4, 10)

    anim.slide_in(fr, dy=12, ms=400, key="wslide")
    pump(root, 0.05)
    anim.get(fr).cancel("wslide")
    assert pady_now() == (4, 10)


def test_ripple_cleans_up_and_cancel_removes_items(root):
    import tkinter as tk
    from photogrid import anim

    c = tk.Canvas(root, width=160, height=60)
    c.pack()
    root.update()
    anim.set_level("full")
    handle = anim.ripple(c, 30, 20, "#ffffff", ms=90, key="rip")
    assert handle is not None and c.find_all()
    pump(root, 0.3)
    assert not c.find_all()                    # волна убрала свои items

    anim.ripple(c, 30, 20, "#ffffff", ms=400, key="rip")
    anim.get(c).cancel("rip")
    assert not c.find_all()                    # отмена чистит Canvas


def test_animate_color_widget_and_item(root):
    import tkinter as tk
    from photogrid import anim

    lb = tk.Label(root, text="x", bg="#000000")
    lb.pack()
    anim.animate_color(lb, None, "#ffffff", ms=60, prop="bg", key="col")
    pump(root, 0.2)
    assert str(lb.cget("bg")).lower() == "#ffffff"

    c = tk.Canvas(root, width=50, height=40)
    c.pack()
    item = c.create_rectangle(2, 2, 40, 30, fill="#000000")
    anim.animate_color(item, "#000000", "#ff0000", ms=60, prop="fill",
                       canvas=c, key="item")
    pump(root, 0.2)
    assert c.itemcget(item, "fill").lower() == "#ff0000"


def test_anim_off_is_synchronous_and_never_starts_timer(root, monkeypatch):
    import tkinter as tk
    from photogrid import anim

    anim.set_level("off")
    starts = []
    monkeypatch.setattr(anim.Animator, "_ensure_running",
                        lambda self: starts.append(1))
    top = tk.Toplevel(root)
    top.geometry("300x200")
    root.update()

    anim.fade_in(top)
    assert float(top.attributes("-alpha")) == 1.0

    c = tk.Canvas(root, width=80, height=40)
    c.pack()
    item = c.create_rectangle(5, 5, 30, 25)
    base = tuple(c.coords(item))
    anim.slide_in(item, dx=10, dy=6, canvas=c)
    assert tuple(c.coords(item)) == base       # сразу на месте
    c2 = tk.Canvas(root, width=80, height=40)
    c2.pack()
    assert anim.ripple(c2, 20, 20, "#ffffff") is None
    assert not c2.find_all()                   # рябь не рисуется при «выкл»

    lb = tk.Label(root, text="x", bg="#000000")
    lb.pack()
    anim.animate_color(lb, None, "#ffffff", prop="bg")
    assert str(lb.cget("bg")).lower() == "#ffffff"

    assert starts == []                        # ни одного after()


def test_toast_fades_in_and_dissolves(root):
    from photogrid.theme import DARK
    from photogrid.toast import ToastManager

    tm = ToastManager(root, DARK)
    t = tm.show("Готово", kind="success", duration=0)
    pump(root, 0.4)
    assert t.fade > 0.99 and abs(t.x_off) < 0.5
    tm._dismiss(t, animate=True)
    pump(root, 0.4)
    assert t.dead
    import tkinter as tk
    try:
        exists = t.frame.winfo_exists()
    except tk.TclError:
        exists = False
    assert not exists and not tm._toasts


def test_button_animation_reuses_canvas_items(root):
    """Кадр не пересоздаёт кнопку: items те же, рябь добавляет и убирает свои."""
    from photogrid.theme import DARK
    from photogrid.ui_widgets import GradientButton

    b = GradientButton(root, DARK, text="Сохранить", icon="save", height=40)
    b.pack()
    root.update()
    base = len(b.find_all())
    b._set_hover(True)
    pump(root, 0.2)
    assert len(b.find_all()) == base          # hover только двигает/красит
    b._on_press(type("E", (), {"x": 40, "y": 12})())
    pump(root, 0.1)
    assert len(b.find_all()) > base           # волна добавила свои items
    b._on_release(type("E", (), {"x": 40, "y": 12})())
    pump(root, 0.7)
    assert len(b.find_all()) == base          # и убрала их после завершения


def test_button_disabled_has_no_animation(root):
    from photogrid import anim
    from photogrid.theme import DARK
    from photogrid.ui_widgets import GradientButton

    hits = []
    b = GradientButton(root, DARK, text="Готово", height=40,
                       command=lambda: hits.append(1))
    b.pack()
    root.update()
    b.set_enabled(False)
    b._set_hover(True)                         # disabled — hover игнорируется
    b._on_press(type("E", (), {"x": 10, "y": 10})())
    b._on_release(type("E", (), {"x": 10, "y": 10})())
    assert b._hv == 0.0 and b._press == 0.0 and hits == []
