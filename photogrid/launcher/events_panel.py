"""Совместимость: раздел «Мероприятия» переехал в ``screens/events.py``.

Реализация теперь живёт в :mod:`photogrid.screens.events` (HUD-карточки,
статусы, сортировка). Здесь остаётся прежняя точка входа для ``hub.py`` и
старых тестов: ``EventsPanel``, ``SANTA_URL`` и данные событий.
"""
from ..screens import events as _events
from ..screens.events import (  # noqa: F401 — реэкспорт публичного API
    DEFAULT_EVENTS,
    EVENTS,
    SANTA_URL,
    Event,
    EventsPanel,
    event_status,
    format_event_date,
    format_event_time,
    sort_events,
    status_color,
    status_label,
)

__all__ = [
    "EventsPanel", "SANTA_URL", "Event", "EVENTS", "DEFAULT_EVENTS",
    "event_status", "sort_events", "status_label", "status_color",
    "format_event_date", "format_event_time",
]

# Модуль-источник оставляем доступным: тестам бывает нужен monkeypatch
# ``events_panel.webbrowser.open`` — правки должны попадать в реализацию.
webbrowser = _events.webbrowser
