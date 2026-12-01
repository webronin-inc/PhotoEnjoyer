"""Раздел «Мероприятия»: карточка «Новый год» и переход на сайт Санты.

Тесты не открывают настоящий браузер: webbrowser.open всегда подменяется."""
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from photogrid.launcher import events_panel   # noqa: E402
from photogrid.theme import DARK              # noqa: E402


def pump_until(widget, cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        widget.update()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from walk(child)


def texts(widget):
    """Тексты всех виджетов панели — так проверяем карточку без привязки к вёрстке."""
    out = []
    for w in walk(widget):
        try:
            if "text" in w.keys():
                out.append(str(w.cget("text")))
        except Exception:
            continue
    return out


@pytest.fixture
def root():
    tk = pytest.importorskip("tkinter")
    try:
        win = tk.Tk()
    except tk.TclError:
        pytest.skip("нет дисплея")
    win.withdraw()
    yield win
    try:
        win.destroy()
    except tk.TclError:
        pass


@pytest.fixture
def panel(root):
    calls = []
    widget = events_panel.EventsPanel(root, DARK, lambda: calls.append("back"))
    widget.pack()
    widget.start()
    root.update()
    yield widget, calls
    if widget.winfo_exists():
        widget.destroy()


def test_module_imports_without_tk_window():
    """Импорт модуля в чистом процессе не создаёт Tk-корень."""
    code = ("import tkinter, photogrid.launcher.events_panel as ep\n"
            "print(ep.SANTA_URL)\n"
            "print(tkinter._default_root is None)\n")
    res = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT),
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == [events_panel.SANTA_URL, "True"]


def test_santa_url_is_correct():
    assert events_panel.SANTA_URL == "https://santa-bureau.layero.app/"
    assert events_panel.SANTA_URL.startswith("https://")


def test_panel_shows_events_card(panel):
    widget, _ = panel
    found = texts(widget)
    assert "Мероприятия" in found
    assert "Новый год" in found
    assert "откроется в браузере" in found
    assert "Назад в меню" in found
    assert widget.btn_open.text == "Открыть"


def test_open_calls_webbrowser_with_santa_url(panel, monkeypatch):
    widget, _ = panel
    opened = []

    def fake_open(url):
        opened.append(url)
        return True

    monkeypatch.setattr(events_panel.webbrowser, "open", fake_open)
    widget.btn_open._invoke()
    assert pump_until(widget, lambda: widget.outcome is not None)
    assert opened == [events_panel.SANTA_URL]
    assert widget.outcome == "opened"
    assert "открыт" in widget.status.cget("text")
    assert widget.winfo_exists()


def test_browser_exception_does_not_crash_panel(panel, monkeypatch):
    widget, _ = panel

    def boom(url):
        raise RuntimeError("браузера нет")

    monkeypatch.setattr(events_panel.webbrowser, "open", boom)
    widget.open()
    assert pump_until(widget, lambda: widget.outcome is not None)
    assert widget.outcome == "failed"
    status = widget.status.cget("text")
    assert "вручную" in status and events_panel.SANTA_URL in status
    assert widget.winfo_exists()
    widget.update()                                    # панель продолжает жить


def test_browser_refusal_is_reported(panel, monkeypatch):
    widget, _ = panel
    monkeypatch.setattr(events_panel.webbrowser, "open", lambda url: False)
    widget.open()
    assert pump_until(widget, lambda: widget.outcome is not None)
    assert widget.outcome == "failed"
    assert "не открылся" in widget.status.cget("text")


def test_back_button_returns_to_menu(panel):
    widget, calls = panel
    widget.btn_back.invoke()
    assert calls == ["back"]
