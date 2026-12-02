"""Общее меню и панель модуля Word (с подставными сценариями)."""
import gc
import sys
import time
import tkinter as tk
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("cryptography")

from test_account_ui import _session, _walk, pump, pump_until, world   # noqa: E402,F401
from photogrid.launcher import registry                               # noqa: E402
from photogrid.launcher.hub import HubScreen                          # noqa: E402
from photogrid.word import flow as wflow                              # noqa: E402

_ORIGINAL_UPDATE_FETCH = HubScreen._fetch_update_info


@pytest.fixture(autouse=True)
def _collect_tk_cycles():
    """Собираем циклы Tk-виджетов в главном потоке после каждого теста.

    Иначе сборщик может освободить Tk-интерпретатор из фонового потока
    (например, когда сценарий Word пишет ошибку) — процесс падает на
    ``Tcl_AsyncDelete: async handler deleted by the wrong thread``.
    """
    yield
    gc.collect()


class _FakeTelemetry:
    def start(self):
        pass


class _FakeSession:
    """Минимальная сессия для меню: без сервера, только поля для шапки."""

    def __init__(self, admin=False):
        self.username = "boss" if admin else "ivan"
        self.offline = False
        self.license_active = True
        self.is_admin = admin
        self.telemetry = _FakeTelemetry()

    def days_left(self):
        return None

    def track(self, *args, **kwargs):
        pass

    def close(self):
        pass


@pytest.fixture(autouse=True)
def _offline_update_check(monkeypatch):
    """В тестах не ходим в сеть: фоновая проверка обновлений — заглушка.

    Отдельные тесты переопределяют её, если им нужен результат проверки.
    """
    monkeypatch.setattr(HubScreen, "_fetch_update_info", lambda self: None)


class Script:
    """Подставной сценарий Word: проигрывает заранее заданные шаги."""

    def __init__(self, steps, outcome, ask=None):
        self.steps, self.outcome, self.ask_ctx = steps, outcome, ask

    def __call__(self, session, ask, report, progress, cancel, log=None):
        script = self

        class F:
            def run(self_inner):
                for st in script.steps:
                    if st[0] == "ask":
                        script.answer = ask(script.ask_ctx)
                        if not script.answer:
                            return wflow.Outcome("declined", "Установка отменена по вашему желанию.")
                    elif st[0] == "progress":
                        progress("download", st[1], st[2])
                        time.sleep(0.15)
                    elif st[0] == "wait_cancel":
                        for _ in range(100):
                            if cancel.is_set():
                                return wflow.Outcome("cancelled", "Загрузка отменена.")
                            time.sleep(0.02)
                    else:
                        report(*st)
                return script.outcome
        return F()


CTX = {"target": "Word 2021", "current": "Word 2019 (сборка 16.0.1)", "installed": True,
       "size_text": "3.2 ГБ", "host": "files.example.com", "notes": ""}


def _run_hub(world, session=None, action=None, delay=0.4):
    h = HubScreen(world.root, session)
    world.root.after(int(delay * 1000), lambda: action(h))
    return h, h.run()


def _open_panel(world, script, session=None):
    h = HubScreen(world.root, session)
    h.flow_factory = script
    pump(world.root, 0.3)
    h._show_word()
    return h


def test_registry_has_photo_and_word():
    assert [m.id for m in registry.MODULES] == ["photo", "word", "kp", "dogovor",
                                                "events", "ai"]
    assert registry.by_id("word").windows_only and registry.by_id("photo").available
    assert registry.by_id("kp").available and registry.by_id("events").available
    ai = registry.by_id("ai")
    assert ai.available and ai.icon == "wand" and ai.hue == "cyan"


def test_hub_returns_photo_when_photo_card_clicked(world):
    h, res = _run_hub(world, None, lambda h: h.cards[0].on_click())
    assert res == "photo"


def test_hub_logout_and_close(world):
    s = _session(world, "ivan")
    h, res = _run_hub(world, s, lambda h: h.btn_logout.invoke())
    assert res == "logout"
    h2, res2 = _run_hub(world, None, lambda h: h._close())
    assert res2 is None


def test_word_card_is_disabled_off_windows(world):
    h = HubScreen(world.root, None)
    pump(world.root, 0.4)
    word = h.cards[1]
    assert word.module.id == "word"
    if sys.platform != "win32":
        assert not word.module.available and word.cursor == "arrow"
        called = []
        word.on_click = lambda: called.append(1)
        word._click(None)
        assert called == []
    h._close()


def test_panel_already_installed_flow_then_back(world):
    out = wflow.Outcome("launched", "Word запущен.")
    h = _open_panel(world, Script([("check", "ok", "Word 2021"), ("launch", "ok")], out))
    assert pump_until(world.root, lambda: h._panel.outcome is not None, 5)
    assert h._panel.msg.cget("text") == "Word запущен."
    h._back_from_word()
    assert h._panel is None
    h._close()


def test_panel_consent_yes_then_progress_and_success(world):
    script = Script([("check", "warn", "Word 2019"), ("ask",), ("download", "running"),
                     ("progress", 100 * 1024 ** 2, 3 * 1024 ** 3), ("download", "ok"),
                     ("install", "running"), ("install", "ok")],
                    wflow.Outcome("launched", "Word запущен."), ask=CTX)
    h = _open_panel(world, script)
    assert pump_until(world.root, lambda: h._panel.consent.winfo_ismapped(), 5)
    assert "3.2 ГБ" in h._panel.consent_body.cget("text")
    assert script.__dict__.get("answer") is None
    h._panel.btn_yes._invoke()
    assert pump_until(world.root, lambda: h._panel.outcome is not None, 6)
    assert script.answer is True and h._panel.outcome.kind == "launched"
    h._close()


def test_panel_consent_no_returns_without_installing(world):
    script = Script([("check", "warn", "нет"), ("ask",)], None, ask={**CTX, "installed": False})
    h = _open_panel(world, script)
    assert pump_until(world.root, lambda: h._panel.consent.winfo_ismapped(), 5)
    h._panel.btn_no.invoke()
    assert pump_until(world.root, lambda: h._panel.outcome is not None, 5)
    assert h._panel.outcome.kind == "declined" and script.answer is False
    h._close()


def test_panel_error_has_retry_log_and_back(world):
    h = _open_panel(world, Script([("package", "fail", "нет связи")],
                                  wflow.Outcome("error", "Нет связи с сервером.", "package:network")))
    assert pump_until(world.root, lambda: h._panel.outcome is not None, 5)
    texts = [w.cget("text") for w in _walk(h._panel.actions) if w.winfo_class() == "Button"]
    assert "Открыть журнал" in texts and "Назад в меню" in texts
    h._close()


def test_panel_survives_crashing_flow(world):
    def factory(*a, **k):
        class F:
            def run(self):
                raise RuntimeError("взрыв")
        return F()
    h = _open_panel(world, factory)
    assert pump_until(world.root, lambda: h._panel.outcome is not None, 5)
    assert h._panel.outcome.kind == "error" and "журнал" in h._panel.msg.cget("text")
    h._close()


def test_hub_opens_events_panel_in_window_and_back(world):
    h = HubScreen(world.root, None)
    pump(world.root, 0.3)
    top = h._show_events()
    assert pump_until(world.root, lambda: "events" in h.module_windows, 5)
    assert isinstance(top, tk.Toplevel)
    assert type(h._panel).__name__ == "EventsPanel"
    # меню убрано с экрана, пока открыто окно модуля
    assert world.root.state() == "withdrawn"
    h._back_from_word()
    assert h._panel is None and "events" not in h.module_windows
    world.root.update_idletasks()
    assert world.root.state() == "normal"
    h._close()


def test_hub_opens_kp_and_dogovor_in_separate_windows(world):
    pytest.importorskip("docx")
    for kind in ("kp", "dogovor"):
        h = HubScreen(world.root, None)
        pump(world.root, 0.3)
        top = h._show_documents(kind)
        assert pump_until(world.root, lambda: kind in h.module_windows, 5)
        assert isinstance(top, tk.Toplevel)
        panels = [w for w in _walk(top) if type(w).__name__ == "DocumentsPanel"]
        assert panels and getattr(panels[0], "kind", kind) == kind
        assert world.root.state() == "withdrawn"
        h._back_from_word()
        assert h._panel is None and kind not in h.module_windows
        assert world.root.state() == "normal"
        h._close()


def test_hub_opens_ai_panel_in_window_and_back(world):
    """Карточка «AI-ассистент» открывает окно чата, как КП/Договор."""
    h = HubScreen(world.root, None)
    pump(world.root, 0.4)
    ai = next(c for c in h.cards if c.module.id == "ai")
    ai.on_click()
    assert pump_until(world.root, lambda: "ai" in h.module_windows, 5)
    top = h.module_windows["ai"]
    assert isinstance(top, tk.Toplevel)
    panels = [w for w in _walk(top) if type(w).__name__ == "AiChatPanel"]
    assert panels
    # окно не меньше 700×560, меню на это время убрано
    assert top.winfo_width() >= 700 and top.winfo_height() >= 560
    assert world.root.state() == "withdrawn"
    h._back_from_word()
    assert h._panel is None and "ai" not in h.module_windows
    world.root.update_idletasks()
    assert world.root.state() == "normal"
    h._close()


def test_kp_card_opens_toplevel_and_hub_stays_visible(world):
    """(а) «КП» — отдельное окно, а меню на время работы модуля скрыто."""
    pytest.importorskip("docx")
    h = HubScreen(world.root, None)
    pump(world.root, 0.4)
    kp = next(c for c in h.cards if c.module.id == "kp")
    kp.on_click()
    assert pump_until(world.root, lambda: "kp" in h.module_windows, 5)
    top = h.module_windows["kp"]
    assert isinstance(top, tk.Toplevel)
    assert top is not world.root
    assert [w for w in _walk(top) if type(w).__name__ == "DocumentsPanel"]
    # окно не меньше прежней панели 920×580, меню на это время убрано
    assert top.winfo_width() >= 920 and top.winfo_height() >= 580
    assert world.root.state() == "withdrawn"
    assert not h._finished
    h._back_from_word()
    world.root.update_idletasks()
    assert world.root.state() == "normal"
    h._close()


def test_closing_module_window_keeps_hub_working(world):
    """(б) Закрыли окно модуля — меню продолжает работать, run() не ломается."""
    pytest.importorskip("docx")
    h = HubScreen(world.root, None)
    pump(world.root, 0.4)
    kp = next(c for c in h.cards if c.module.id == "kp")
    kp.on_click()
    assert pump_until(world.root, lambda: "kp" in h.module_windows, 5)
    h.module_windows["kp"].destroy()
    pump(world.root, 0.2)
    assert "kp" not in h.module_windows
    assert world.root.state() == "normal"
    assert h.frame.winfo_ismapped() and not h._finished

    # меню по-прежнему возвращает выбор, как будто окна модуля не было
    world.root.after(200, lambda: h.cards[0].on_click())
    assert h.run() == "photo"
    assert h.frame.winfo_exists()
    h._close()


def test_hub_skip_rules(monkeypatch):
    from photogrid import app as appmod
    monkeypatch.delenv("PE_NO_HUB", raising=False)
    monkeypatch.setattr(sys, "argv", ["prog"])
    assert appmod._skip_hub() is False
    monkeypatch.setattr(sys, "argv", ["prog", "--check-updates"])
    assert appmod._skip_hub() is True
    monkeypatch.setattr(sys, "argv", ["prog"])
    monkeypatch.setenv("PE_NO_HUB", "1")
    assert appmod._skip_hub() is True


# ---------------------------------------------------------------- служебные иконки
def test_hub_has_service_buttons_and_admin_is_hidden_for_user(world):
    h = HubScreen(world.root, _FakeSession(admin=False))
    pump(world.root, 0.4)
    # обновления нет — иконки «Обновление» нет вовсе
    assert set(h.action_buttons) == {"account", "theme", "settings", "about"}
    assert "admin" not in h.action_buttons
    for btn in h.action_buttons.values():
        assert btn.winfo_exists() and btn.winfo_width() > 0
    h._close()


def test_hub_account_button_opens_action_for_session_only(world):
    """(в) «Личный кабинет» — в хабе у сессии; гостю кнопки нет."""
    h = HubScreen(world.root, _FakeSession(admin=False))
    pump(world.root, 0.3)
    assert "account" in h.action_buttons
    world.root.after(150, lambda: h.action_buttons["account"].invoke())
    assert h.run() == ("action", "account")
    assert h.action == "account"
    h._finish()

    guest = HubScreen(world.root, None)
    pump(world.root, 0.3)
    assert "account" not in guest.action_buttons
    guest._close()


def test_editor_back_returns_to_hub_without_relaunch(world, monkeypatch):
    """(г) «Назад» из редактора возвращает в меню без _relaunch_process."""
    from photogrid import app as appmod
    from photogrid.app import App

    h = HubScreen(world.root, _FakeSession(admin=False))
    pump(world.root, 0.5)
    frame_id, menu_geometry = id(h.frame), world.root.geometry()
    assert h.suspend()
    assert not h.frame.winfo_ismapped()

    calls = []

    def resume():
        calls.append("hub")
        return h.resume()

    monkeypatch.setattr(appmod, "_relaunch_process",
                        lambda: calls.append("relaunch"))
    app = App(world.root, session=_FakeSession(admin=False),
              on_back_to_hub=resume)
    pump(world.root, 0.6)

    # в рельсе редактора личного кабинета больше нет, зато есть «Назад»
    assert "account" not in app.rail_buttons
    assert "back" in app.rail_buttons
    assert app.rail_buttons["back"].winfo_ismapped()
    labels = [w.cget("text") for w in _walk(app.rail) if w.winfo_class() == "Label"]
    assert "Назад" in labels

    app.back_to_hub()
    pump(world.root, 0.3)
    assert calls == ["hub"]                  # перезапуска процесса не было
    assert app.returned_to_hub and world.root.winfo_exists()
    # вернулось то же окно меню: тот же frame, прежний размер и позиция
    assert id(h.frame) == frame_id
    assert h.frame.winfo_ismapped() and not h._finished
    assert world.root.geometry() == menu_geometry
    # и оно снова работает: следующий run() ждёт и принимает закрытие
    world.root.after(200, h._close)
    assert h.run() is None


def test_hub_account_action_opens_account_window(world):
    """Нажатие «Личный кабинет» в хабе открывает тот же экран, что и раньше."""
    from photogrid.app import _HubServiceHost

    s = _session(world, "olga")
    h = HubScreen(world.root, s)
    pump(world.root, 0.4)
    h.action_buttons["account"].invoke()
    assert h.result == ("action", "account")
    h._finish()

    host = _HubServiceHost(world.root, s)
    top = host.show_account()
    assert isinstance(top, tk.Toplevel)
    pump(world.root, 0.8)
    texts = [w.cget("text") for w in _walk(top) if w.winfo_class() == "Label"]
    assert any("Личный кабинет" in str(t) for t in texts)
    assert top.winfo_width() >= 760 and top.winfo_height() >= 560
    top.destroy()
    host.close()


def test_hub_admin_button_only_for_admin_session(world):
    h = HubScreen(world.root, _FakeSession(admin=True))
    pump(world.root, 0.4)
    assert "admin" in h.action_buttons
    h.action_buttons["admin"].invoke()
    assert h.result == ("action", "admin")
    assert h.action == "admin"
    h._finish()


def test_hub_service_action_returns_action_outside(world):
    """Нажатие «Настройки» не открывает окно само — результат уходит в app.py."""
    h = HubScreen(world.root, None)
    pump(world.root, 0.3)
    world.root.after(250, lambda: h.action_buttons["settings"].invoke())
    result = h.run()
    assert result == ("action", "settings")
    assert h.action == "settings"
    h._finish()


def test_hub_theme_button_toggles_editor_theme(world):
    from photogrid.config import Config
    before = Config()["theme"]
    h = HubScreen(world.root, None)
    pump(world.root, 0.3)
    h.action_buttons["theme"].invoke()
    after = Config()["theme"]
    assert after != before and after in ("dark", "light")
    assert h.result is None                  # меню остаётся на экране
    h._close()
    cfg = Config()
    cfg["theme"] = before
    cfg.save()


def test_hub_resume_keeps_same_menu_window(world):
    """После действия меню не пересоздаётся: run() → resume() → снова run()."""
    h = HubScreen(world.root, None)
    pump(world.root, 0.4)
    widget_id = id(h.frame)
    window_id = id(h)
    world.root.update_idletasks()
    pos = (world.root.winfo_x(), world.root.winfo_y())

    world.root.after(200, lambda: h.action_buttons["settings"].invoke())
    assert h.run() == ("action", "settings")
    assert not h._finished and h.frame.winfo_exists()
    assert h.resume() is True
    assert id(h) == window_id and id(h.frame) == widget_id
    assert (world.root.winfo_x(), world.root.winfo_y()) == pos
    assert not h._busy and h.result is None and h.action is None

    # второе действие — в том же окне, без новой HubScreen
    world.root.after(200, lambda: h.action_buttons["about"].invoke())
    assert h.run() == ("action", "about")
    assert id(h) == window_id and id(h.frame) == widget_id
    assert h.resume() is True
    assert id(h.frame) == widget_id
    h._close()


def test_hub_update_icon_only_when_update_available(world):
    """Без обновления иконки нет; с обновлением — точка и версия в тултипе."""
    from photogrid import updater
    h = HubScreen(world.root, None)
    pump(world.root, 0.4)
    assert "update" not in h.action_buttons

    h._apply_update_info({"available": True, "remote": "9.9.9",
                          "current": "1.0.0"})
    pump(world.root, 0.2)
    btn = h.action_buttons["update"]
    assert btn.badge is True
    assert "Доступно обновление 9.9.9" in btn.tooltip
    # данные для диалога уже в шине — клик не пойдёт в сеть заново
    assert updater.get_pending()["remote"] == "9.9.9"

    h._apply_update_info(None)
    pump(world.root, 0.2)
    assert "update" not in h.action_buttons
    assert updater.get_pending() is None
    h._close()


def test_hub_update_appears_after_background_check(world, monkeypatch):
    """Проверка идёт в фоне и сама добавляет иконку, когда версия новее."""
    monkeypatch.setattr(
        HubScreen, "_fetch_update_info",
        lambda self: {"available": True, "remote": "2.0.0", "current": "1.0.0"})
    h = HubScreen(world.root, None)
    assert pump_until(world.root, lambda: "update" in h.action_buttons, 3)
    assert h.action_buttons["update"].badge is True
    h._close()


def test_hub_update_check_offline_is_silent(world, monkeypatch):
    """Без сети проверка завершается по таймауту и просто не даёт иконки."""
    from photogrid import updater
    monkeypatch.setattr(HubScreen, "_fetch_update_info", _ORIGINAL_UPDATE_FETCH)

    def no_network(url, timeout=10):
        assert timeout <= 5                  # интерфейс не должен ждать сеть
        raise OSError("нет сети")

    monkeypatch.setattr(updater, "fetch_manifest", no_network)
    h = HubScreen(world.root, None)
    pump(world.root, 0.6)
    assert "update" not in h.action_buttons
    assert not world.errors
    h._close()


def test_editor_rail_has_no_service_buttons(world):
    """В фоторедакторе (App) служебных кнопок нет — они только в хабе."""
    from photogrid.app import App
    app = App(world.root, session=None)
    pump(world.root, 0.8)

    service = {"theme", "settings", "about", "help", "update", "admin"}
    assert not (service & set(app.rail_buttons))
    assert "account" not in app.rail_buttons      # кабинет переехал в хаб
    assert "back" in app.rail_buttons             # из редактора — «Назад» в меню
    assert {"collage", "templates", "batch", "library",
            "editor", "tools", "plugins"} <= set(app.rail_buttons)
    for key, btn in app.rail_buttons.items():
        assert btn.winfo_ismapped(), f"кнопка {key} потерялась"


@pytest.mark.skipif(sys.platform != "win32", reason="DWM есть только в Windows")
def test_new_toplevel_gets_dark_titlebar_automatically(world, monkeypatch):
    from photogrid import window_chrome
    calls = []
    monkeypatch.setattr(window_chrome, "apply_dark_titlebar",
                        lambda widget, **kwargs: calls.append(widget) or True)
    window_chrome.apply_dark_titlebar_to_toplevels(world.root)
    top = tk.Toplevel(world.root)
    top.title("Проверка титула")
    top.geometry("320x200+80+80")
    pump(world.root, 0.3)
    assert top in calls
    top.destroy()

