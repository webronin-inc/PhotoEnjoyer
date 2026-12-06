"""Общее меню и панель модуля Word (с подставными сценариями)."""
import gc
import re
import sys
import time
import tkinter as tk
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("cryptography")

from test_account_ui import _session, _walk, pump, pump_until, world   # noqa: E402,F401
from photogrid import updater                                         # noqa: E402
from photogrid.config import Config                                   # noqa: E402
from photogrid.launcher import hub as hubmod                          # noqa: E402
from photogrid.launcher import registry                               # noqa: E402
from photogrid.launcher import word_panel as word_panel_mod           # noqa: E402
from photogrid.launcher.hub import HubScreen                          # noqa: E402
from photogrid.screens import ai_hud                                  # noqa: E402
from photogrid.theme import DARK, LIGHT                               # noqa: E402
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


class _RecordingSession(_FakeSession):
    """Сессия, запоминающая события track — для проверки фоновых ошибок."""

    def __init__(self, admin=False):
        super().__init__(admin)
        self.events = []

    def track(self, event, **data):
        self.events.append((event, data))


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
                    elif st[0] == "sleep":
                        time.sleep(st[1])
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


def _action_texts(widget):
    """Тексты кнопок HUD (Canvas) и обычных tk.Button в панели действий."""
    texts = []
    for w in _walk(widget):
        try:
            if w.winfo_class() not in ("Button", "Canvas"):
                continue
            text = w.cget("text")
        except tk.TclError:
            continue
        if text:
            texts.append(str(text))
    return texts


def test_panel_error_has_retry_log_and_back(world):
    h = _open_panel(world, Script([("package", "fail", "нет связи")],
                                  wflow.Outcome("error", "Нет связи с сервером.", "package:network")))
    assert pump_until(world.root, lambda: h._panel.outcome is not None, 5)
    texts = _action_texts(h._panel.actions)
    assert "ОТКРЫТЬ ЖУРНАЛ" in texts and "НАЗАД" in texts
    assert "ПРОВЕРИТЬ" in texts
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


# ------------------------------------------------- 12. Word: HUD-сценарий
def test_word_panel_has_three_hud_steps_and_status_time(world):
    """Три шага HUD: проверка → установка → проверка после установки.

    Текущий шаг — магента, выполненный — lime; у статусов есть время.
    """
    script = Script([
        ("check", "running"),
        ("sleep", 0.6),
        ("check", "ok", "Word 2021 (сборка 16.0.17328)"),
        ("launch", "running"),
        ("sleep", 0.5),
        ("launch", "ok"),
    ], wflow.Outcome("launched", "Word запущен."))
    h = _open_panel(world, script)
    p = h._panel

    assert [title for _key, title in word_panel_mod.STORY_STEPS] == [
        "ПРОВЕРКА WORD", "УСТАНОВКА", "ПРОВЕРКА ПОСЛЕ УСТАНОВКИ"]
    assert pump_until(world.root, lambda: p.story.state["check"] == "running", 5)
    assert p.story.status_text("check").startswith("ИДЁТ")
    assert not p.buttons["check"].is_enabled()
    assert p._tips["check"].text == "Дождитесь завершения текущего шага"
    assert p.story.itemcget(p.story.find_withtag("label_check")[0],
                            "fill").lower() == ai_hud.MAGENTA.lower()
    assert p.story.itemcget(p.story.find_withtag("state_check")[0],
                            "fill").lower() == ai_hud.MAGENTA.lower()

    assert pump_until(world.root, lambda: p.story.state["postcheck"] == "running", 5)
    # Word уже подходит: установка пропущена, проверка после установки идёт.
    assert p.story.state["check"] == "ok" and p.story.state["install"] == "skip"
    assert pump_until(world.root, lambda: p.outcome is not None, 6)
    assert p.story.state["postcheck"] == "ok"
    assert p.story.itemcget(p.story.find_withtag("label_check")[0],
                            "fill").lower() == ai_hud.LIME.lower()
    assert re.match(r"ГОТОВО \d+:\d{2}", p.story.status_text("check"))
    assert p.msg.cget("text") == "Word запущен."
    assert not world.errors
    h._close()


def test_word_panel_buttons_hints_and_disabled_states(world):
    """Четыре кнопки с HUD-подписями; неактивные объясняют причину."""
    h = _open_panel(world, Script([("check", "ok", "Word 2021"), ("launch", "ok")],
                                  wflow.Outcome("launched", "Word запущен.")))
    p = h._panel
    assert pump_until(world.root, lambda: p.outcome is not None, 5)
    assert [p.buttons[key].cget("text") for key in
            ("check", "install", "open", "back")] == [
        "ПРОВЕРИТЬ", "УСТАНОВИТЬ", "ОТКРЫТЬ WORD", "НАЗАД"]

    assert p.buttons["check"].is_enabled()
    assert p.buttons["back"].is_enabled()
    assert p.buttons["open"].is_enabled()
    assert not p.buttons["install"].is_enabled()
    assert p.hint.cget("text") == "Word уже установлен — можно открыть"
    assert p._tips["install"].text == "Word уже установлен — установка не требуется"
    assert p._tips["open"].text == "Word уже установлен — можно открыть"

    # «НАЗАД» возвращает в хаб (окно модуля закрывается).
    p.buttons["back"]._invoke()
    assert pump_until(world.root, lambda: h._panel is None, 5)
    h._close()


def test_word_panel_admin_rights_error_is_inline(world):
    """Ошибка прав администратора — красная строка и подсказка, без диалогов."""
    outcome = wflow.Outcome(
        "error", "Установка отменена: не получено разрешение на запуск "
                 "от имени администратора.", "install:1223")
    h = _open_panel(world, Script(
        [("check", "warn", "Word 2019"), ("package", "ok", "setup.exe"),
         ("install", "fail", "Нет прав")], outcome))
    p = h._panel
    assert pump_until(world.root, lambda: p.outcome is not None, 5)
    assert p.story.state["install"] == "fail"
    assert p.story.itemcget(p.story.find_withtag("label_install")[0],
                            "fill").lower() == ai_hud.RED.lower()
    assert "права администратора" in p.hint.cget("text")
    assert p.msg.cget("fg").lower() == ai_hud.RED.lower()
    # Проверку и установку можно повторить, журнал доступен.
    assert p.buttons["check"].is_enabled() and p.buttons["install"].is_enabled()
    assert "ОТКРЫТЬ ЖУРНАЛ" in _action_texts(p.actions)
    assert not world.errors
    h._close()


def test_word_panel_network_error_hint(world):
    """Нет интернета для загрузки установщика — отдельная подсказка."""
    outcome = wflow.Outcome("error", "Нет связи с сервером. Проверьте интернет.",
                            "package:network")
    h = _open_panel(world, Script([("check", "warn", "Word 2019"),
                                   ("package", "fail", "нет связи")], outcome))
    p = h._panel
    assert pump_until(world.root, lambda: p.outcome is not None, 5)
    assert p.story.state["install"] == "fail"
    assert p.hint.cget("text") == "Нет интернета для загрузки установщика"
    h._close()


def test_word_panel_install_button_confirms_consent_and_shows_progress(world):
    """«УСТАНОВИТЬ» подтверждает согласие; загрузка показывает прогресс."""
    script = Script([
        ("check", "warn", "Word 2019"),
        ("ask",),
        ("download", "running"),
        ("progress", 160 * 1024 ** 2, 3 * 1024 ** 3),
        ("sleep", 0.5),
        ("download", "ok"),
        ("install", "running"),
        ("sleep", 0.3),
        ("install", "ok"),
        ("launch", "ok"),
    ], wflow.Outcome("launched", "Word запущен."), ask=CTX)
    h = _open_panel(world, script)
    p = h._panel
    assert pump_until(world.root, lambda: p.consent.winfo_ismapped(), 5)
    assert p.buttons["install"].is_enabled()
    assert p._tips["install"].text == "Подтвердить установку Word 2021"

    p.buttons["install"]._invoke()
    assert pump_until(world.root,
                      lambda: p.story.state["install"] == "running"
                      and p.prog.winfo_ismapped(), 5)
    assert p.bar.winfo_ismapped()
    assert "из" in p.prog_text.cget("text")
    assert script.answer is True
    assert pump_until(world.root, lambda: p.outcome is not None, 7)
    assert p.outcome.kind == "launched"
    assert not p.prog.winfo_ismapped()
    h._close()


def test_word_panel_open_word_launches_detected_version(world, monkeypatch):
    """«ОТКРЫТЬ WORD» открывает найденную установленную версию."""
    class Info:
        installed = True
        exe_path = r"C:\Office\WINWORD.EXE"

    calls = []
    monkeypatch.setattr(word_panel_mod.wdetect, "detect_word", lambda: Info())
    monkeypatch.setattr(word_panel_mod.service, "launch_word",
                        lambda info: calls.append(info))
    h = _open_panel(world, Script([("check", "ok", "Word 2021"), ("launch", "ok")],
                                  wflow.Outcome("launched", "Word запущен.")))
    p = h._panel
    assert pump_until(world.root, lambda: p.outcome is not None, 5)
    p.open_word()
    assert calls and calls[0].exe_path.endswith("WINWORD.EXE")
    assert p.msg.cget("text") == "Word запущен."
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
    # обновления нет — иконки «Обновление» нет вовсе; отдельных иконок
    # «аккаунт/настройки/о программе» больше нет — они внутри «Сервиса»
    assert set(h.action_buttons) == {"service", "theme"}
    assert "admin" not in h.action_buttons
    for btn in h.action_buttons.values():
        assert btn.winfo_exists() and btn.winfo_width() > 0
    # ряд иконок оформлен как HUD-меню: рамка, скобки, моно-лейбл «СЕРВИС»
    assert h.cv.find_withtag("hub_menu_strip")
    assert h.cv.find_withtag("hub_menu_corner")
    labels = [h.cv.itemcget(i, "text") for i in h.cv.find_withtag("hub_menu_label")]
    assert labels and any("СЕРВИС" in str(t) for t in labels)
    h._close()


def test_hub_service_icon_opens_service_page_and_returns_hub(world):
    """«Сервис» — страница-меню: хаб уходит, «Назад» возвращает его."""
    h = HubScreen(world.root, _FakeSession(admin=False))
    pump(world.root, 0.4)
    h.action_buttons["service"].invoke()
    assert pump_until(world.root, lambda: "service" in h.module_windows, 5)
    top = h.module_windows["service"]
    assert isinstance(top, tk.Toplevel) and top is not world.root
    assert world.root.state() == "withdrawn"
    page = h._panel
    assert type(page).__name__ == "HudPage"
    assert set(page.tiles) == {"account", "settings", "about"}
    assert page.back_button is not None
    # хаб не получает результат действия: страница живёт как окно модуля
    assert h.result is None and h.action is None
    page.back_button.invoke()
    assert pump_until(world.root, lambda: "service" not in h.module_windows, 5)
    assert world.root.state() == "normal"
    h._close()


def test_hub_guest_also_has_service_page(world):
    """Гостю «Сервис» доступен: настройки и «О программе» не требуют входа."""
    guest = HubScreen(world.root, None)
    pump(world.root, 0.3)
    assert "service" in guest.action_buttons
    assert "account" not in guest.action_buttons
    assert "settings" not in guest.action_buttons
    assert "about" not in guest.action_buttons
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


def test_hub_account_page_opens_in_module_window_and_returns_hub(world):
    """«Аккаунт» открывается тем же механизмом, что КП/Договор."""
    from photogrid.screens.account import AccountPage

    s = _session(world, "olga")
    h = HubScreen(world.root, s)
    pump(world.root, 0.4)
    top = h._open_service_page("account")
    assert pump_until(world.root, lambda: "account" in h.module_windows, 5)
    assert isinstance(top, tk.Toplevel)
    assert world.root.state() == "withdrawn"
    page = h._panel
    assert isinstance(page, AccountPage)
    texts = [w.cget("text") for w in _walk(top) if w.winfo_class() == "Label"]
    assert any("АККАУНТ" in str(t) for t in texts)
    assert any("olga" in str(t) for t in texts)
    assert page.back_button is not None
    page.back_button.invoke()
    assert pump_until(world.root, lambda: "account" not in h.module_windows, 5)
    assert world.root.state() == "normal"
    h._close()


def test_hub_admin_button_only_for_admin_session(world):
    h = HubScreen(world.root, _FakeSession(admin=True))
    pump(world.root, 0.4)
    assert "admin" in h.action_buttons
    h.action_buttons["admin"].invoke()
    assert h.result == ("action", "admin")
    assert h.action == "admin"
    h._finish()


def test_hub_service_pages_open_inside_hub_not_as_external_action(world):
    """Страницы сервиса хаб открывает сам — результат run() не меняется."""
    h = HubScreen(world.root, None)
    pump(world.root, 0.3)
    # у гостя страница настроек тоже доступна
    h._service_action("settings")
    assert h.result is None and h.action is None
    assert pump_until(world.root, lambda: "settings" in h.module_windows, 5)
    assert world.root.state() == "withdrawn"
    h._close()


def test_hub_admin_and_update_still_return_action_outside(world):
    """Админка и обновление по-прежнему уходят в app.py как действие."""
    h = HubScreen(world.root, _FakeSession(admin=True))
    pump(world.root, 0.3)
    h.action_buttons["admin"].invoke()
    assert h.result == ("action", "admin")
    assert h.action == "admin"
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
    h = HubScreen(world.root, _FakeSession(admin=True))
    pump(world.root, 0.4)
    widget_id = id(h.frame)
    window_id = id(h)
    world.root.update_idletasks()
    pos = (world.root.winfo_x(), world.root.winfo_y())

    world.root.after(200, lambda: h.action_buttons["admin"].invoke())
    assert h.run() == ("action", "admin")
    assert not h._finished and h.frame.winfo_exists()
    assert h.resume() is True
    assert id(h) == window_id and id(h.frame) == widget_id
    assert (world.root.winfo_x(), world.root.winfo_y()) == pos
    assert not h._busy and h.result is None and h.action is None

    # второе действие — в том же окне, без новой HubScreen
    h._apply_update_info({"available": True, "remote": "9.9.9",
                          "current": "1.4.0.0"})
    pump(world.root, 0.2)
    world.root.after(200, lambda: h.action_buttons["update"].invoke())
    assert h.run() == ("action", "update")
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
    assert not h.cv.find_withtag("hub_update_line")

    h._apply_update_info({"available": True, "remote": "9.9.9",
                          "current": "1.0.0"})
    pump(world.root, 0.2)
    btn = h.action_buttons["update"]
    assert btn.badge is True
    assert "Доступно обновление 9.9.9" in btn.tooltip
    assert h.cv.find_withtag("hub_update_line")
    # данные для диалога уже в шине — клик не пойдёт в сеть заново
    assert updater.get_pending()["remote"] == "9.9.9"

    h._apply_update_info(None)
    pump(world.root, 0.2)
    assert "update" not in h.action_buttons
    assert not h.cv.find_withtag("hub_update_line")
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
    """Без сети проверка тихо завершается: иконки нет, ошибок Tk нет.

    Ошибка сети не показывается пользователю, но уходит в track — так её
    видно в журнале/телеметрии, не тревожа модальными окнами.
    """
    monkeypatch.setattr(HubScreen, "_fetch_update_info", _ORIGINAL_UPDATE_FETCH)
    timeouts = []

    def no_network(url, timeout=10):
        timeouts.append(timeout)
        raise OSError("нет сети")

    monkeypatch.setattr(updater, "fetch_manifest", no_network)
    session = _RecordingSession()
    h = HubScreen(world.root, session)
    assert pump_until(world.root, lambda: not h._update_checking, 4)
    assert timeouts and max(timeouts) <= hubmod.UPDATE_CHECK_TIMEOUT
    assert hubmod.UPDATE_CHECK_TIMEOUT == 10       # по плану — 10 секунд
    assert "update" not in h.action_buttons
    assert not world.errors
    assert any(ev == "update_check_error" for ev, _ in session.events)
    h._close()


# ------------------------------------------------------- 10.1 авто-проверка
def test_hub_update_check_on_start_and_periodic_timer(world, monkeypatch):
    """Проверка идёт при открытии хаба и повторяется по таймеру 15 минут."""
    calls = []

    def fetch(_self):
        calls.append(1)
        return {"available": True, "remote": "9.9.9", "current": "1.0.0"}

    monkeypatch.setattr(HubScreen, "_fetch_update_info", fetch)
    h = HubScreen(world.root, None)
    assert pump_until(world.root, lambda: "update" in h.action_buttons, 3)
    assert len(calls) == 1
    assert hubmod.UPDATE_INTERVAL_MS == 15 * 60 * 1000
    assert h._update_timer_job is not None

    # не ждём 15 минут: снимаем старый after и «щёлкаем» таймером вручную
    old_job = h._update_timer_job
    world.root.after_cancel(old_job)
    h._update_timer_job = None
    h._periodic_update_check()
    assert h._update_timer_job is not None
    assert h._update_timer_job != old_job
    assert pump_until(world.root, lambda: len(calls) >= 2, 3)

    # закрытие хаба снимает все отложенные вызовы, привязка фокуса тоже снята
    jobs = [j for j in (h._update_timer_job, h._update_poll_job) if j]
    h._close()
    assert h._update_timer_job is None and h._update_poll_job is None
    assert h._focus_bind_id is None
    for job in jobs:
        try:
            info = world.root.tk.call("after", "info", job)
        except tk.TclError:
            info = ()          # after уже снят и Tk о нём не знает
        assert info == ()


def test_hub_update_focus_rechecks_but_not_more_than_once_per_two_minutes(
        world, monkeypatch):
    """<FocusIn> проверяет обновление, но не чаще раза в 2 минуты."""
    calls = []

    def fetch(_self):
        calls.append(1)
        return None

    monkeypatch.setattr(HubScreen, "_fetch_update_info", fetch)
    assert hubmod.FOCUS_MIN_INTERVAL >= 120
    h = HubScreen(world.root, None)
    assert pump_until(world.root, lambda: not h._update_checking, 3)
    assert len(calls) == 1                      # проверка при открытии

    # сразу после старта фокус не должен запускать вторую проверку
    world.root.event_generate("<FocusIn>")
    pump(world.root, 0.25)
    assert len(calls) == 1

    # «прошло больше двух минут» — фокус снова проверяет
    h._last_update_check -= hubmod.FOCUS_MIN_INTERVAL + 1
    world.root.event_generate("<FocusIn>")
    assert pump_until(world.root, lambda: len(calls) >= 2, 3)

    # и следующий фокус тут же — уже нет (защита от частых срабатываний)
    world.root.event_generate("<FocusIn>")
    pump(world.root, 0.25)
    assert len(calls) == 2
    h._close()


def test_hub_update_toast_once_per_version(world, monkeypatch):
    """Тост «Вышла <версия>» показывается один раз и запоминается в конфиге."""
    monkeypatch.setattr(HubScreen, "_fetch_update_info", lambda _self: None)
    h = HubScreen(world.root, None)
    assert pump_until(world.root, lambda: not h._update_checking, 3)
    before = len(h.toasts._toasts)
    info = {"available": True, "remote": "3.0.0", "current": "1.0.0",
            "notes": "что нового", "download_url": "https://example/release"}
    h._apply_update_info(info)
    pump(world.root, 0.05)
    texts = [t.text.cget("text") for t in h.toasts._toasts]
    assert "Вышла 3.0.0" in texts
    assert len(h.toasts._toasts) == before + 1
    assert Config().get("update_seen_version") == "3.0.0"

    # повторно та же версия (например, следом пришёл фокус) — без нового тоста
    h._apply_update_info(None)
    h._apply_update_info(dict(info))
    pump(world.root, 0.05)
    all_texts = [t.text.cget("text") for t in h.toasts._toasts]
    assert all_texts.count("Вышла 3.0.0") == 1

    # пока хаб скрыт модулем — тост откладывается и появляется при возврате
    world.root.withdraw()
    h._hub_withdrawn = True
    h._apply_update_info({"available": True, "remote": "3.0.1",
                          "current": "1.0.0"})
    pump(world.root, 0.05)
    assert not [t for t in h.toasts._toasts
                if t.text.cget("text") == "Вышла 3.0.1"]
    h._hub_withdrawn = False
    h._focus_hub()
    pump(world.root, 0.1)
    assert [t for t in h.toasts._toasts
            if t.text.cget("text") == "Вышла 3.0.1"]
    h._close()


def test_hub_update_line_shows_version_and_opens_update_action(world, monkeypatch):
    """Подпись «Доступна <версия> — что нового» кликабельна, как иконка."""
    monkeypatch.setattr(
        HubScreen, "_fetch_update_info",
        lambda _self: {"available": True, "remote": "9.9.9", "current": "1.0.0"})
    h = HubScreen(world.root, None)
    assert pump_until(world.root, lambda: "update" in h.action_buttons, 3)
    items = h.cv.find_withtag("hub_update_line")
    assert items, "подписи об обновлении нет"
    text = h.cv.itemcget(items[0], "text")
    assert "9.9.9" in text and "что нового" in text
    x0, y0, x1, y1 = h.cv.bbox(items[0])
    h.cv.event_generate("<Button-1>", x=(x0 + x1) // 2, y=(y0 + y1) // 2)
    pump(world.root, 0.15)
    assert h.result == ("action", "update")
    h._finish()

    # если во время работы вышла ещё более новая версия, подпись обновляется
    h2 = HubScreen(world.root, None)
    h2._apply_update_info({"available": True, "remote": "9.9.9",
                           "current": "1.0.0"})
    pump(world.root, 0.1)
    h2._apply_update_info({"available": True, "remote": "9.9.10",
                           "current": "1.0.0"})
    pump(world.root, 0.1)
    line = h2.cv.find_withtag("hub_update_line")
    assert line and "9.9.10" in h2.cv.itemcget(line[0], "text")
    assert "9.9.10" in h2.action_buttons["update"].tooltip
    h2._close()


# ------------------------------------------------------- 10.6 тема хаба
def _contrast(fg, bg):
    """Коэффициент контраста WCAG 2.x для двух цветов #RRGGBB."""
    def channel(value):
        value = value / 255.0
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    def luminance(hex_color):
        h = hex_color.lstrip("#")
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
        return (0.2126 * channel(r) + 0.7152 * channel(g)
                + 0.0722 * channel(b))

    hi, lo = sorted((luminance(fg), luminance(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_palettes_meet_wcag_contrast():
    """Основной текст ≥ 4,5:1, вторичный ≥ 3:1 — в обеих темах.

    Отдельно проверяем светлые оттенки карточек: неоновые цвета тёмной темы
    на белом не читаются, поэтому у светлой палитры свой набор ``neon``.
    И подписи кнопок «Открыть →» — цветом карточки на её полупрозрачной
    подложке (заливка 6 % в светлой теме и 12 % в тёмной).
    """
    def blend(c1, c2, alpha):
        h1, h2 = c1.lstrip("#"), c2.lstrip("#")
        out = ""
        for i in (0, 2, 4):
            value = round(int(h1[i:i + 2], 16) * alpha
                          + int(h2[i:i + 2], 16) * (1 - alpha))
            out += f"{value:02x}"
        return "#" + out

    for palette in (DARK, LIGHT):
        for fg, bg in ((palette["text"], palette["bg"]),
                       (palette["text"], palette["surface"]),
                       (palette["text"], palette["surface_alt"]),
                       (palette["text_dim"], palette["bg"]),
                       (palette["text_dim"], palette["surface"])):
            assert _contrast(fg, bg) >= 4.5, (palette["scheme"], fg, bg)
        for fg, bg in ((palette["text_faint"], palette["bg"]),
                       (palette["text_faint"], palette["surface"]),
                       (palette["text_faint"], palette["surface_alt"])):
            ratio = _contrast(fg, bg)
            assert ratio >= 3.0, (palette["scheme"], fg, bg, ratio)
        for hue in palette["neon"].values():
            assert _contrast(hue, palette["bg"]) >= 4.5, (palette["scheme"], hue)
        alpha = 0.06 if palette["scheme"] == "light" else 0.12
        for hue in palette["neon"].values():
            fill = blend(hue, palette["surface"], alpha)
            assert _contrast(hue, fill) >= 4.5, (palette["scheme"], hue, fill)
    # акценты светлой темы — темнее, чем в тёмной, и читаются на фоне
    assert _contrast(LIGHT["accent"], LIGHT["bg"]) >= 4.5
    assert _contrast(LIGHT["accent2"], LIGHT["bg"]) >= 4.5
    assert LIGHT["bg"] == "#F5F7FA" and LIGHT["surface"] == "#FFFFFF"
    assert LIGHT["border"] == "#D6DEE8" and LIGHT["text"] == "#10161E"
    assert LIGHT["accent"] == "#0E7490" and LIGHT["accent2"] == "#BE185D"


def test_hub_starts_in_light_theme_from_config(world):
    """Выбор ``theme`` в конфиге применяется сразу при открытии хаба."""
    cfg = Config()
    cfg["theme"] = "light"
    cfg.save()
    h = HubScreen(world.root, None)
    assert h.theme == "light" and h.p is LIGHT
    pump(world.root, 0.3)
    assert world.root.cget("bg").lower() == LIGHT["bg"].lower()
    assert h.cv.cget("bg").lower() == LIGHT["bg"].lower()
    assert h.btn_theme.kind == "moon"          # клик вернёт тёмную
    h._close()


def test_hub_theme_switch_repaints_and_keeps_state(world, monkeypatch):
    """Переключение темы без перезапуска: цвета меняются, состояние цело."""
    monkeypatch.setattr(
        HubScreen, "_fetch_update_info",
        lambda _self: {"available": True, "remote": "5.5.5", "current": "1.0.0"})
    h = HubScreen(world.root, None)
    assert pump_until(world.root, lambda: "update" in h.action_buttons, 3)

    def title_fill():
        texts = [i for i in h.cv.find_withtag("card_photo")
                 if h.cv.type(i) == "text"]
        return h.cv.itemcget(texts[0], "fill").lower() if texts else None

    assert pump_until(world.root, lambda: title_fill() == DARK["text"].lower(), 3)
    frame_id, geo = id(h.frame), world.root.geometry()
    assert h.btn_theme.kind == "sun"           # сейчас тёмная

    h.btn_theme.invoke()
    assert Config()["theme"] == "light"
    assert h.theme == "light" and h.p is LIGHT
    assert pump_until(world.root,
                      lambda: title_fill() == LIGHT["text"].lower(), 3)
    assert world.root.cget("bg").lower() == LIGHT["bg"].lower()
    assert h.cv.cget("bg").lower() == LIGHT["bg"].lower()
    assert h.btn_theme.kind == "moon"
    # окно не пересоздано, размер и позиция сохранены
    assert id(h.frame) == frame_id
    assert world.root.geometry() == geo
    # состояние обновления пережило перерисовку
    assert h._update_info and h._update_info["remote"] == "5.5.5"
    assert h.action_buttons["update"].badge is True
    line = h.cv.find_withtag("hub_update_line")
    assert line and "5.5.5" in h.cv.itemcget(line[0], "text")
    assert len(h.cards) == len(registry.MODULES)

    # и обратно, тем же переключателем
    h.btn_theme.invoke()
    assert h.theme == "dark" and h.p is DARK
    assert pump_until(world.root,
                      lambda: title_fill() == DARK["text"].lower(), 3)
    assert world.root.geometry() == geo
    assert h.action_buttons["update"].badge is True
    h._close()


def test_hub_theme_from_settings_applied_on_resume(world):
    """Смена темы в «Настройках» подхватывается при возврате в хаб."""
    h = HubScreen(world.root, None)
    pump(world.root, 0.3)
    assert h.theme == "dark"
    cfg = Config()
    cfg["theme"] = "light"
    cfg.save()
    assert h.resume() is True
    pump(world.root, 0.3)
    assert h.theme == "light" and h.p is LIGHT
    assert h.cv.cget("bg").lower() == LIGHT["bg"].lower()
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

