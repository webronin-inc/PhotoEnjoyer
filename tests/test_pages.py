"""Страницы-модули «Аккаунт», «Настройки», «О программе» и HUD-меню (10.4/10.5).

Проверяем главное, что обещает план:

* три страницы открываются механизмом хаба ``_open_module_window``: хаб
  уходит с экрана, «← Назад» возвращает его;
* «Сервис» — единая точка входа вместо отдельных иконок, закрытие страницы
  возвращает меню «Сервис», закрытие «Сервиса» — хаб;
* «О программе» содержит все блоки, собирает диагностику в zip и показывает
  справку по горячим клавишам;
* настройки применяют тему на лету, а «Сбросить» возвращает значения;
* меню админки — HUD-вкладки с магентовой активной полосой.
"""
import gc
import re
import sys
import tkinter as tk
import zipfile
from pathlib import Path

import pytest

from photogrid.version import __version__

sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("cryptography")

from test_account_ui import _session, _walk, pump, pump_until, world  # noqa: E402,F401

from photogrid import anim                                          # noqa: E402
from photogrid.config import Config                                 # noqa: E402
from photogrid.launcher.hub import HubScreen                        # noqa: E402
from photogrid.screens import about as about_mod                    # noqa: E402
from photogrid.screens import ai_hud                                # noqa: E402
from photogrid.screens import hud_pages, settings_page              # noqa: E402
from photogrid.screens.account import AccountPage                   # noqa: E402
from photogrid.screens.about import AboutPage                       # noqa: E402
from photogrid.screens.hud_pages import HudPage, HudTabs            # noqa: E402
from photogrid.screens.settings_page import SettingsPage            # noqa: E402
from photogrid.theme import DARK, LIGHT                             # noqa: E402


@pytest.fixture(autouse=True)
def _collect_tk_cycles():
    """Tk-виджеты собираем в главном потоке — как в test_launcher."""
    yield
    gc.collect()


@pytest.fixture(autouse=True)
def _offline_update_check(monkeypatch):
    monkeypatch.setattr(HubScreen, "_fetch_update_info", lambda self: None)


@pytest.fixture(autouse=True)
def _fast_probes(monkeypatch):
    """Страницы не ходят в сеть в тестах: проверки сервера — заглушки.

    Отдельные тесты переопределяют их, если им нужен конкретный результат
    («доступен, 34 мс»).
    """
    monkeypatch.setattr(
        about_mod, "probe_server",
        lambda timeout=2.0: {"ok": False, "ms": None, "detail": "offline"})
    monkeypatch.setattr(
        settings_page, "probe_network",
        lambda timeout=3.0: {"ok": False, "ms": None, "detail": "offline"})


class _FakeApi:
    """Мини-API сессии: профиль и баланс без сети."""

    def __init__(self, username="ivan", balance=1_952_130):
        self.username = username
        self.balance = balance

    def me(self):
        return {
            "user": {"username": self.username, "role": "user"},
            "license": {"state": "active", "expires": None,
                        "plan": "Стандарт", "max_devices": 2},
            "devices": [],
        }

    def request(self, method, path, data=None, timeout=None):
        if path == "/ai/state":
            return {"balance": self.balance, "rub_per_million": 30,
                    "min_charge": 1000}
        raise RuntimeError(f"нет маршрута {path}")


class _FakeSession:
    """Минимальная сессия для страниц: профиль, лицензия, баланс."""

    def __init__(self, username="ivan", admin=False, balance=1_952_130):
        self.username = username
        self.offline = False
        self.is_admin = admin
        self.role = "admin" if admin else "user"
        self.license = {"state": "active", "expires": None,
                        "plan": "Стандарт", "max_devices": 2}
        self.info = {"user": {"username": username, "role": self.role},
                     "license": self.license, "devices": []}
        self.api = _FakeApi(username, balance)
        self.telemetry = _NoTelemetry()

    @property
    def license_state(self):
        return self.license.get("state", "none")

    @property
    def license_active(self):
        return self.license_state == "active"

    def days_left(self):
        return None

    def apply(self, response):
        for key in ("user", "license", "devices"):
            if key in response:
                self.info[key] = response[key]

    def track(self, *args, **kwargs):
        pass

    def close(self):
        pass


class _NoTelemetry:
    def start(self):
        pass

    def flush(self):
        pass

    def stop(self):
        pass


def _hub(world, session=None):
    hub = HubScreen(world.root, session)
    pump(world.root, 0.35)
    return hub


def _texts(widget):
    values = []
    for item in _walk(widget):
        try:
            if "text" in item.keys():
                values.append(str(item.cget("text")))
        except Exception:
            pass
        if isinstance(item, tk.Canvas):
            try:
                for node in item.find_all():
                    if item.type(node) == "text":
                        values.append(str(item.itemcget(node, "text")))
            except tk.TclError:
                pass
    return values


def _buttons(widget):
    return [w for w in _walk(widget) if hasattr(w, "text")
            and type(w).__name__ == "HudButton"]


# --------------------------------------------------------------- 10.4.1
@pytest.mark.parametrize("kind,page_type,title", [
    ("account", AccountPage, "АККАУНТ"),
    ("settings", SettingsPage, "НАСТРОЙКИ"),
    ("about", AboutPage, "О ПРОГРАММЕ"),
])
def test_page_opens_as_module_and_back_returns_hub(world, kind, page_type, title):
    """Три страницы открываются через _open_module_window и возвращают хаб."""
    session = _FakeSession()
    hub = _hub(world, session)
    top = hub._open_service_page(kind)
    assert pump_until(world.root, lambda: kind in hub.module_windows, 5)
    assert isinstance(top, tk.Toplevel) and top is not world.root
    # хаб ушёл с экрана, окно страницы — на экране
    assert world.root.state() == "withdrawn"
    page = hub._panel
    assert isinstance(page, page_type) and isinstance(page, HudPage)
    # единый каркас: HUD-палитра, версия в шапке, «← Назад»
    assert page.cget("bg").lower() == ai_hud.BG.lower()
    assert any(title in text for text in _texts(page))
    assert page.back_button is not None
    assert "НАЗАД" in page.back_button.text.upper()
    page.back_button.invoke()
    assert pump_until(world.root, lambda: kind not in hub.module_windows, 5)
    assert world.root.state() == "normal"
    assert hub.frame.winfo_ismapped() and not hub._finished
    hub._close()


def test_service_page_tiles_open_pages_and_return_to_service(world):
    """Хаб → «Сервис» → страница → назад в «Сервис» → назад в хаб."""
    hub = _hub(world, _FakeSession())
    hub.action_buttons["service"].invoke()
    assert pump_until(world.root, lambda: "service" in hub.module_windows, 5)
    service = hub.module_windows["service"]
    assert set(hub._panel.tiles) == {"account", "settings", "about"}
    hub._panel.tiles["about"].invoke()
    assert pump_until(world.root, lambda: "about" in hub.module_windows, 5)
    assert world.root.state() == "withdrawn"
    assert service.state() == "withdrawn"          # меню «Сервис» спрятано
    about_page = hub._panel
    about_page.back_button.invoke()
    assert pump_until(world.root, lambda: "about" not in hub.module_windows, 5)
    # вернулись в «Сервис», а не в хаб
    assert service.state() == "normal"
    assert world.root.state() == "withdrawn"
    service_page = [w for w in service.winfo_children()]
    assert service_page
    # закрываем «Сервис» — только теперь хаб на экране
    hub._close_module_window("service")
    pump(world.root, 0.2)
    assert not hub.module_windows
    assert world.root.state() == "normal"
    hub._close()


# --------------------------------------------------------------- 10.5.2
def test_about_page_contains_all_blocks(world, monkeypatch):
    monkeypatch.setattr(about_mod, "probe_server",
                        lambda timeout=2.0: {"ok": True, "ms": 34,
                                             "detail": ""})
    monkeypatch.setattr(
        about_mod.integrity, "check_fast",
        lambda *a, **k: {"ok": True, "checked": 2047, "failed": [],
                         "skipped": False, "elapsed": 0.02})
    hub = _hub(world, _FakeSession())
    hub._open_service_page("about")
    assert pump_until(world.root, lambda: "about" in hub.module_windows, 5)
    page = hub._panel
    assert isinstance(page, AboutPage)
    assert pump_until(
        world.root,
        lambda: "В ПОРЯДКЕ" in page.status["files"].cget("text"), 5)
    assert pump_until(
        world.root,
        lambda: "ДОСТУПЕН" in page.status["server"].cget("text"), 5)
    texts = _texts(page)
    for block in ("СОСТОЯНИЕ", "ЧТО НОВОГО", "СИСТЕМА", "КОМПОНЕНТЫ",
                  "ДЕЙСТВИЯ", "ДИАГНОСТИКА", "ГОРЯЧИЕ КЛАВИШИ", "КОНТАКТЫ"):
        assert block in texts, f"нет блока {block}"
    joined = "\n".join(texts)
    assert "ECO BURO SYSTEM" in joined
    assert "КАНАЛ STABLE" in joined
    assert __version__ in joined and "2026-12-02" in joined
    assert "В ПОРЯДКЕ" in joined and "34" in joined
    # последние три версии из CHANGELOG.md
    assert __version__ in joined and "1.4.0.0" in joined and "1.3.2.0" in joined
    # система и компоненты с лицензиями
    assert "Windows" in joined and "DPI" in joined
    assert "DEEPSEEK HARNESS" in joined and "MIT" in joined
    for component in ("PYTHON-DOCX", "PYPDF", "PILLOW", "TKINTERDND2"):
        assert component in joined, f"нет компонента {component}"
    assert "BSD-3-Clause" in joined and "MIT-CMU" in joined
    # действия и контакты
    for action in ("ПРОВЕРИТЬ ОБНОВЛЕНИЯ", "ПРОВЕРИТЬ ФАЙЛЫ",
                   "ОТКРЫТЬ ПАПКУ ДАННЫХ", "ОТКРЫТЬ ЖУРНАЛ",
                   "СБРОСИТЬ НАСТРОЙКИ", "СОБРАТЬ ОТЧЁТ"):
        assert action in joined, f"нет действия {action}"
    assert "GITHUB" in joined and "ПОЛИТИКА КОНФИДЕНЦИАЛЬНОСТИ" in joined
    hub._close()


def test_about_changelog_and_hotkeys_dialogs(world):
    hub = _hub(world, _FakeSession())
    hub._open_service_page("about")
    assert pump_until(world.root, lambda: "about" in hub.module_windows, 5)
    page = hub._panel
    hotkeys = page.open_hotkeys()
    pump(world.root, 0.2)
    keys_text = "\n".join(_texts(hotkeys))
    assert "Ctrl+K" in keys_text and "Ctrl+Shift+P" in keys_text
    hotkeys.destroy()
    changes = page.show_changelog()
    pump(world.root, 0.2)
    text_widgets = [w for w in _walk(changes) if w.winfo_class() == "Text"]
    assert text_widgets
    body = text_widgets[0].get("1.0", "end")
    assert __version__ in body and "1.3.2.0" in body
    changes.destroy()
    hub._close()


# --------------------------------------------------------------- 10.5.3
def test_about_diagnostics_creates_zip_with_logs(world, tmp_path, monkeypatch):
    monkeypatch.setattr(hud_pages, "desktop_dir", lambda: tmp_path)
    monkeypatch.setattr(about_mod, "probe_server",
                        lambda timeout=2.0: {"ok": True, "ms": 34,
                                             "detail": ""})
    ui_log = tmp_path / "ui_errors.log"
    engine_log = tmp_path / "engine.log"
    ui_log.write_text("\n".join(f"ui_errors {i}" for i in range(1, 26)),
                      encoding="utf-8")
    engine_log.write_text("\n".join(f"engine {i}" for i in range(1, 26)),
                          encoding="utf-8")
    monkeypatch.setattr(about_mod, "_ui_errors_path", lambda: ui_log)
    monkeypatch.setattr(about_mod, "_available_engine_log", lambda: engine_log)

    hub = _hub(world, _FakeSession())
    hub._open_service_page("about")
    assert pump_until(world.root, lambda: "about" in hub.module_windows, 5)
    page = hub._panel
    path = page.make_diagnostics()
    assert path is not None and Path(path).is_file()
    assert re.search(r"diagnostics-\d{4}-\d{2}-\d{2}\.zip$", Path(path).name)
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        assert {"report.txt", "ui_errors_tail.txt",
                "engine_tail.txt"} <= names
        report = archive.read("report.txt").decode("utf-8")
        ui_tail = archive.read("ui_errors_tail.txt").decode("utf-8")
        engine_tail = archive.read("engine_tail.txt").decode("utf-8")
    assert "диагностика" in report.lower()
    assert f"версия: {__version__}" in report
    assert "Windows" in report and "DPI:" in report
    assert "сервер: доступен, 34 мс" in report
    # в отчёте именно последние 20 строк, а не весь журнал
    assert "ui_errors 25" in ui_tail and "ui_errors 5" not in ui_tail
    assert "engine 25" in engine_tail and "engine 5" not in engine_tail
    assert page.last_diagnostics == Path(path)
    hub._close()


def test_about_diagnostics_button_shows_toast_with_path(world, tmp_path,
                                                        monkeypatch):
    monkeypatch.setattr(hud_pages, "desktop_dir", lambda: tmp_path)
    monkeypatch.setattr(about_mod, "probe_server",
                        lambda timeout=2.0: {"ok": False, "ms": None,
                                             "detail": "offline"})
    hub = _hub(world, _FakeSession())
    hub._open_service_page("about")
    assert pump_until(world.root, lambda: "about" in hub.module_windows, 5)
    page = hub._panel
    page.collect_diagnostics()
    assert pump_until(world.root,
                      lambda: page.last_diagnostics is not None, 8)
    # done-колбэк выполняется в главном потоке чуть позже самой записи файла
    pump(world.root, 0.4)
    toasts = [t.text.cget("text") for t in page.toasts._toasts]
    assert any("Диагностика" in str(text) and ".zip" in str(text)
               for text in toasts)
    hub._close()


# --------------------------------------------------------------- 10.4.5
def test_settings_sections_apply_theme_live_and_reset(world, monkeypatch):
    hub = _hub(world, _FakeSession())
    hub._open_service_page("settings")
    assert pump_until(world.root, lambda: "settings" in hub.module_windows, 5)
    page = hub._panel
    assert isinstance(page, SettingsPage)
    # разделы слева — ровно те, что в плане
    assert set(page.nav._cells) == {"general", "appearance", "ai",
                                    "updates", "network"}
    page.show_section("appearance")
    assert page.controls["appearance"]["theme"].get() == "dark"
    page.controls["appearance"]["theme"]._choose("light")
    assert Config()["theme"] == "light"
    # сама страница остаётся тёмной HUD независимо от темы хаба
    assert page.cget("bg").lower() == ai_hud.BG.lower()
    page.controls["appearance"]["anim"]._choose("soft")
    assert Config()["anim_level"] == "soft" and Config()["animations"] is True
    page.controls["appearance"]["scanlines"].invoke()
    assert Config()["ai_scanlines"] is False
    # возврат в хаб применяет светлую тему без перезапуска
    page.back_button.invoke()
    assert pump_until(world.root, lambda: hub.theme == "light", 5)
    assert hub.p is LIGHT
    assert world.root.state() == "normal"

    # «Сбросить» возвращает значения и тёмную тему
    hub._open_service_page("settings")
    assert pump_until(world.root, lambda: "settings" in hub.module_windows, 5)
    page = hub._panel
    monkeypatch.setattr(settings_page.messagebox, "askyesno",
                        lambda *a, **k: True)
    page.show_section("updates")
    page.controls["updates"]["auto_check"].invoke()
    assert Config().data["updates"]["auto_check"] is False
    page.show_section("appearance")
    assert page.reset_settings() is True
    assert Config()["theme"] == "dark"
    assert Config()["anim_level"] == "full"
    assert Config()["ai_scanlines"] is True
    assert Config().data["updates"]["auto_check"] is True
    assert page.controls["appearance"]["theme"].get() == "dark"
    assert page.controls["appearance"]["anim"].get() == "full"
    page.back_button.invoke()
    assert pump_until(world.root, lambda: hub.theme == "dark", 5)
    assert hub.p is DARK
    hub._close()


def test_settings_sections_show_model_and_readonly_server(world):
    s = _session(world, "olga")
    hub = _hub(world, s)
    hub._open_service_page("settings")
    assert pump_until(world.root, lambda: "settings" in hub.module_windows, 5)
    page = hub._panel
    for key in ("general", "appearance", "ai", "updates", "network"):
        page.nav._choose(key)
        pump(world.root, 0.1)
        assert page.current_section == key
    ai_text = "\n".join(_texts(page.controls.get("ai", {}).get("model", page)))
    page.nav._choose("ai")
    pump(world.root, 0.1)
    ai_text = "\n".join(_texts(page._frames["ai"]))
    assert "deepseek-flash" in ai_text
    page.nav._choose("network")
    pump(world.root, 0.1)
    net_text = "\n".join(_texts(page._frames["network"]))
    assert settings_page.server_url() in net_text
    # тумблеры обновлений присутствуют и меняют конфиг
    page.nav._choose("updates")
    pump(world.root, 0.1)
    controls = page.controls["updates"]
    before = Config().data.get("updates", {}).get("auto_check", True)
    controls["auto_check"].invoke()
    after = Config().data.get("updates", {}).get("auto_check")
    assert after is (not before)
    controls["auto_check"].invoke()
    assert Config().data["updates"]["auto_check"] is before
    hub._close()


def test_account_page_profile_balance_and_actions(world):
    hub = _hub(world, _FakeSession(balance=1_952_130))
    hub._open_service_page("account")
    assert pump_until(world.root, lambda: "account" in hub.module_windows, 5)
    page = hub._panel
    assert isinstance(page, AccountPage)
    assert pump_until(
        world.root,
        lambda: "1 952 130" in page.balance_value.cget("text"), 5)
    texts = _texts(page)
    joined = "\n".join(texts)
    assert "ivan" in joined and "пользователь" in joined
    assert "бессрочная" in joined
    assert "1 952 130" in joined
    labels = [button.text for button in _buttons(page)]
    assert "ПОПОЛНИТЬ" in labels and "ПРОДЛИТЬ" in labels
    assert "ВЫЙТИ" in labels
    page.topup()
    pump(world.root, 0.05)
    assert any("AI-ассистент" in t.text.cget("text")
               for t in page.toasts._toasts)
    hub._close()


# --------------------------------------------------------------- 10.5.1
def test_admin_menu_is_hud_tabs(world):
    from photogrid.app import _HubServiceHost
    from photogrid.screens.admin import build_admin_view

    session = _session(world, admin=True)
    host = _HubServiceHost(world.root, session)
    holder = tk.Frame(world.root, bg=host.palette["bg"])
    holder.pack(fill=tk.BOTH, expand=True)
    view = build_admin_view(holder, host)
    view.pack(fill=tk.BOTH, expand=True)
    pump(world.root, 0.6)
    try:
        tabs = [w for w in _walk(view) if isinstance(w, HudTabs)]
        assert tabs, "вкладки админки не найдены"
        tabs = tabs[0]
        assert tabs.cget("bg").lower() == ai_hud.BG.lower()
        assert set(tabs._cells) >= {"overview", "users", "ai", "keys", "logs",
                                    "library", "word", "news", "server"}
        assert tabs.find_withtag("active_bar"), "нет магентовой активной полосы"
        for tab in ("users", "overview", "server"):
            tabs._choose(tab)
            pump(world.root, 0.35)
        assert not world.errors, world.errors
    finally:
        view.destroy()
        holder.destroy()
        host.close()


def test_hud_page_header_uses_version_chip_and_mono_title(world):
    """Шапка страницы: моно-лейбл, версия и магентовые акценты меню."""
    hub = _hub(world, _FakeSession())
    hub._open_service_page("settings")
    assert pump_until(world.root, lambda: "settings" in hub.module_windows, 5)
    page = hub._panel
    labels = [w for w in _walk(page) if w.winfo_class() == "Label"]
    title = [w for w in labels if str(w.cget("text")) == "НАСТРОЙКИ"]
    assert title
    font = str(title[0].cget("font")).lower()
    assert any(name in font for name in ("consolas", "mono", "courier"))
    chips = []
    for widget in _walk(page):
        if widget.winfo_class() != "Frame":
            continue
        try:
            if str(widget.cget("highlightbackground")).lower() == \
                    ai_hud.BORDER.lower():
                chips.append(widget)
        except tk.TclError:
            continue
    assert chips
    hub._close()


# --------------------------------------------------------------- раздел 12: админка
def _admin_view_for_tests(world, session=None):
    from photogrid.app import _HubServiceHost
    from photogrid.screens.admin import build_admin_view
    session = session or _session(world, admin=True)
    host = _HubServiceHost(world.root, session)
    holder = tk.Frame(world.root, bg=host.palette["bg"])
    holder.pack(fill=tk.BOTH, expand=True)
    view = build_admin_view(holder, host)
    view.pack(fill=tk.BOTH, expand=True)
    pump(world.root, 0.6)
    return host, holder, view


def _admin_page(view, marker):
    for widget in _walk(view):
        if hasattr(widget, marker):
            return widget
    raise AssertionError(f"страница с {marker} не найдена")


def test_admin_tables_sort_filter_and_empty_state(world):
    """Клик по заголовку сортирует, фильтр в шапке ищет, пусто — «ничего»."""
    _session(world, "anna")
    _session(world, "boris")
    host, holder, view = _admin_view_for_tests(world)
    try:
        seg = [w for w in _walk(view) if hasattr(w, "_cells")
               and "users" in w._cells][0]
        seg._choose("users")
        page = _admin_page(view, "table")
        table = page.table
        assert pump_until(world.root, lambda: len(table.tree.get_children()) >= 2, 8)

        def names():
            return [table.tree.item(i, "values")[0]
                    for i in table.tree.get_children()]

        table._sort_by("u")
        pump(world.root, 0.15)
        assert names() == sorted(names())
        table._sort_by("u")
        pump(world.root, 0.15)
        assert names() == sorted(names(), reverse=True)
        table.filter_var.set("ann")
        pump(world.root, 0.2)
        assert names() == ["anna"]
        table.filter_var.set("совсем-нет-такого")
        pump(world.root, 0.2)
        assert not table.tree.get_children()
        assert "ничего не найдено" in table.empty.cget("text").lower()
        table.filter_var.set("")
        pump(world.root, 0.2)
        assert table.tree.get_children()
        assert not world.errors, world.errors
    finally:
        view.destroy()
        holder.destroy()
        host.close()


def test_admin_tabs_scroll_when_narrow(world):
    """Вкладки не влезают — появляется горизонтальная прокрутка."""
    from photogrid.screens.admin import _TabsStrip
    holder = tk.Frame(world.root, width=280, height=80)
    holder.pack_propagate(False)
    holder.pack()
    try:
        var = tk.StringVar(value="t0")
        strip = _TabsStrip(holder,
                           [(f"t{i}", f"ВКЛАДКА {i}") for i in range(10)],
                           var, ai_hud.HUD)
        strip.pack(fill=tk.X)
        pump(world.root, 0.3)
        assert strip._overflow
        assert strip.right_btn.winfo_ismapped()
        start = strip.canvas.xview()[0]
        strip.right_btn.invoke()
        pump(world.root, 0.2)
        assert strip.canvas.xview()[0] > start
    finally:
        holder.destroy()


def test_admin_server_form_inline_validation_and_save(world):
    """Форма сервера: ошибка под полем + красная рамка, затем сохранение."""
    host, holder, view = _admin_view_for_tests(world)
    try:
        seg = [w for w in _walk(view) if hasattr(w, "_cells")
               and "server" in w._cells][0]
        seg._choose("server")
        page = _admin_page(view, "audit_table")
        assert pump_until(world.root,
                          lambda: getattr(page, "settings_loaded", False), 8)
        page.fields["min_version"].var.set("не-версия")
        page.save_button.invoke()
        pump(world.root, 0.2)
        assert page.fields["min_version"]._error_shown
        assert "Формат" in page.fields["min_version"].error.cget("text")
        assert str(page.fields["min_version"].entry.cget("highlightbackground")).lower() == \
            ai_hud.RED.lower()
        assert "Проверьте" in page.status.cget("text")
        # исправленное значение уходит на сервер, статус — «Сохранено»
        page.fields["min_version"].var.set("1.4.1.0")
        page.fields["latest_version"].var.set("1.4.1.0")
        page.save_button.invoke()
        assert pump_until(world.root, lambda: world.admin_api.admin(
            "GET", "/settings")["settings"].get("min_version") == "1.4.1.0", 8)
        assert pump_until(world.root, lambda: "Сохранено" in page.status.cget("text"), 8)
        assert not world.errors, world.errors
    finally:
        view.destroy()
        holder.destroy()
        host.close()


def test_admin_old_server_ai_404_keeps_other_tabs(world):
    """Старый сервер: AI показывает «обновите сервер», остальные вкладки живы."""
    from photogrid.account.api import ApiError
    from photogrid.screens.admin import build_admin_view
    session = _session(world, admin=True)
    original = session.api.admin

    def fake_admin(method, path, **kwargs):
        if str(path).startswith("/ai/"):
            raise ApiError(404, "not_found", "Не найдено")
        return original(method, path, **kwargs)

    session.api.admin = fake_admin
    from photogrid.app import _HubServiceHost
    host = _HubServiceHost(world.root, session)
    holder = tk.Frame(world.root, bg=host.palette["bg"])
    holder.pack(fill=tk.BOTH, expand=True)
    view = build_admin_view(holder, host)
    view.pack(fill=tk.BOTH, expand=True)
    pump(world.root, 0.6)
    try:
        seg = [w for w in _walk(view) if hasattr(w, "_cells")
               and "ai" in w._cells][0]
        seg._choose("ai")
        pump(world.root, 1.4)
        page = _admin_page(view, "notice")
        assert page.notice.winfo_ismapped()
        assert any("Функция появится после обновления сервера"
                   in str(w.cget("text")) for w in _walk(page)
                   if w.winfo_class() == "Label" and w.winfo_ismapped())
        assert not [w for w in _walk(page)
                    if w.winfo_class() == "Treeview" and w.winfo_ismapped()]
        # остальные вкладки работают: «Пользователи» показывает таблицу
        seg._choose("users")
        pump(world.root, 0.9)
        assert [w for w in _walk(view)
                if w.winfo_class() == "Treeview" and w.winfo_ismapped()]
        assert not world.errors, world.errors
    finally:
        view.destroy()
        holder.destroy()
        host.close()
