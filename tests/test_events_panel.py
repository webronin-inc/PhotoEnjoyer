"""Раздел «Мероприятия»: HUD-карточки, статусы, сортировка и открытие ссылки.

Браузер не открываем: ``webbrowser.open`` всегда подменяется. Статусы
считаем от фиксированного «сейчас», поэтому тесты не зависят от даты."""
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from photogrid.screens import events as events_module   # noqa: E402
from photogrid.screens.events import (                  # noqa: E402
    Event, EventsPanel, SANTA_URL, event_status, sort_events,
    status_color, status_label,
)
from photogrid.theme import DARK                        # noqa: E402

NOW = datetime(2026, 12, 6, 12, 0)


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


def sample_events():
    """Событие «идёт», «скоро» и «прошло» — по одному на каждый статус."""
    return [
        Event(key="past", title="Итоги года",
              starts_at=datetime(2025, 12, 26, 19, 0),
              ends_at=datetime(2025, 12, 26, 22, 0),
              place="офис бюро", url=SANTA_URL),
        Event(key="soon", title="Новый год",
              starts_at=datetime(2026, 12, 31, 23, 0),
              ends_at=datetime(2027, 1, 1, 3, 0),
              place="santa-bureau.layero.app", url=SANTA_URL),
        Event(key="now", title="День эксперта",
              starts_at=datetime(2026, 12, 6, 9, 0),
              ends_at=datetime(2026, 12, 6, 18, 0),
              place="офис бюро", url=SANTA_URL),
    ]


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
    widget = EventsPanel(root, DARK, lambda: calls.append("back"))
    widget.pack()
    widget.start()
    root.update()
    yield widget, calls
    if widget.winfo_exists():
        widget.destroy()


# --------------------------------------------------------------- чистые функции
def test_module_imports_without_tk_window():
    """Импорт модуля в чистом процессе не создаёт Tk-корень."""
    code = ("import tkinter, photogrid.screens.events as ep\n"
            "print(ep.SANTA_URL)\n"
            "print(tkinter._default_root is None)\n")
    res = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT),
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == [SANTA_URL, "True"]


def test_santa_url_is_correct():
    assert SANTA_URL == "https://santa-bureau.layero.app/"
    assert SANTA_URL.startswith("https://")


@pytest.mark.parametrize("event, expected", [
    (sample_events()[2], "ongoing"),
    (sample_events()[1], "soon"),
    (sample_events()[0], "past"),
])
def test_event_status(event, expected):
    assert event_status(event, NOW) == expected
    assert status_label(expected) in ("скоро", "идёт", "прошло")


def test_status_colors_and_labels():
    assert status_label("soon") == "скоро"
    assert status_label("ongoing") == "идёт"
    assert status_label("past") == "прошло"
    assert status_color("soon") != status_color("ongoing")
    assert status_color("ongoing") != status_color("past")


def test_sort_events_upcoming_first_and_past_last():
    ordered = sort_events(sample_events(), NOW)
    assert [event.key for event in ordered] == ["now", "soon", "past"]
    # два будущих события сортируются по дате, а прошедшие — свежие сверху
    extra = Event(key="later", title="Позже",
                  starts_at=datetime(2027, 5, 1, 10, 0))
    assert [e.key for e in sort_events([extra, *sample_events()], NOW)][0] == "now"


# --------------------------------------------------------------------- панель
def test_panel_shows_default_event_card(panel):
    widget, _ = panel
    found = texts(widget)
    assert "Мероприятия" in found
    assert "Новый год" in found
    assert "скоро" in found
    assert widget.btn_back.text == "←  НАЗАД"
    assert widget.btn_open.text == "ОТКРЫТЬ"


def test_panel_empty_state(root):
    widget = EventsPanel(root, DARK, lambda: None, events=[])
    widget.pack()
    widget.start()
    root.update()
    try:
        found = texts(widget)
        assert "Пока нет мероприятий" in found
        assert "СОБЫТИЙ: 0" in found
        assert widget.cards == []
        assert widget.btn_open is None
    finally:
        widget.destroy()


def test_panel_statuses_and_past_disabled(root):
    widget = EventsPanel(root, DARK, lambda: None,
                         events=sample_events(), now=NOW)
    widget.pack()
    widget.start()
    root.update()
    try:
        assert [card["status"] for card in widget.cards] == [
            "ongoing", "soon", "past"]
        assert [card["event"].key for card in widget.cards] == [
            "now", "soon", "past"]
        past = widget.cards[-1]
        assert past["button"].is_enabled() is False
        assert "прошло" in texts(past["frame"])
        assert "событие прошло" in texts(past["frame"])
        assert widget.cards[0]["button"].is_enabled() is True
    finally:
        widget.destroy()


def test_open_calls_webbrowser_with_event_url(panel, monkeypatch):
    widget, _ = panel
    opened = []

    def fake_open(url):
        opened.append(url)
        return True

    monkeypatch.setattr(events_module.webbrowser, "open", fake_open)
    widget.btn_open._invoke()
    assert pump_until(widget, lambda: widget.outcome is not None)
    assert opened == [SANTA_URL]
    assert widget.outcome == "opened"
    assert "открыт" in widget.status.cget("text")
    assert widget.winfo_exists()


def test_card_click_opens_event(panel, monkeypatch):
    widget, _ = panel
    opened = []
    monkeypatch.setattr(events_module.webbrowser, "open",
                        lambda url: opened.append(url) or True)
    first = widget.cards[0]["frame"]
    first.event_generate("<Button-1>")
    assert pump_until(widget, lambda: widget.outcome is not None)
    assert opened == [SANTA_URL]


def test_browser_exception_does_not_crash_panel(panel, monkeypatch):
    widget, _ = panel

    def boom(url):
        raise RuntimeError("браузера нет")

    monkeypatch.setattr(events_module.webbrowser, "open", boom)
    widget.open_event()
    assert pump_until(widget, lambda: widget.outcome is not None)
    assert widget.outcome == "failed"
    status = widget.status.cget("text")
    assert "вручную" in status and SANTA_URL in status
    assert widget.winfo_exists()
    widget.update()                                    # панель продолжает жить


def test_browser_refusal_is_reported(panel, monkeypatch):
    widget, _ = panel
    monkeypatch.setattr(events_module.webbrowser, "open", lambda url: False)
    widget.open_event()
    assert pump_until(widget, lambda: widget.outcome is not None)
    assert widget.outcome == "failed"
    assert "не открылся" in widget.status.cget("text")


def test_back_button_returns_to_menu(panel):
    widget, calls = panel
    widget.btn_back.invoke()
    assert calls == ["back"]
