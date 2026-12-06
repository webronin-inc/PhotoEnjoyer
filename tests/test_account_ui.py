"""Интерфейс аккаунтов целиком: окно входа, кабинет, библиотека, админка."""
import io
import json
import sys
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest
import tkinter as tk

sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("cryptography")

from server import security                              # noqa: E402
from server.app import App as Server                      # noqa: E402
from photogrid import anim, icons                         # noqa: E402
from photogrid.account import gate, store                  # noqa: E402
from photogrid.account.api import ApiClient, ApiError      # noqa: E402
from photogrid.screens import ai_hud                       # noqa: E402


class _Quiet(WSGIRequestHandler):
    def log_message(self, *a):
        pass


def pump(root, sec=0.2):
    end = time.time() + sec
    while time.time() < end:
        root.update()
        time.sleep(0.005)


def pump_until(root, cond, timeout=6.0):
    end = time.time() + timeout
    while time.time() < end:
        root.update()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _stop_httpd(httpd):
    """Попросить тестовый WSGI-сервер остановиться, не дожидаясь его.

    ``BaseServer.shutdown()`` блокируется до выхода ``serve_forever()`` и на
    загруженной машине иногда ждёт бесконечно. Поток сервера — демон: ему
    достаточно выставить флаг остановки, цикл сам выйдет через poll (~0.5 с),
    а сокет закроется при сборке объекта. Тест не должен ждать сеть.
    """
    try:
        httpd._BaseServer__shutdown_request = True
    except Exception:
        pass


@pytest.fixture
def world(tmp_path, monkeypatch):
    if tk.TkVersion >= 9.0:
        pytest.skip("tkinterdnd2 не поддерживает Tk 9")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("PE_ADMIN_USER", "boss")
    monkeypatch.setenv("PE_ADMIN_PASSWORD", "super-secret-1")
    server = Server(str(tmp_path / "data"))
    httpd = make_server("127.0.0.1", 0, server, handler_class=_Quiet)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    pem = tmp_path / "pub.pem"
    pem.write_bytes(security.public_pem(server.priv))
    monkeypatch.setenv("PE_SERVER_URL", f"http://127.0.0.1:{httpd.server_port}")
    monkeypatch.setenv("PE_LICENSE_PUB", str(pem))
    dnd = False
    # Специально обычный tk.Tk, а не TkinterDnD.Tk: tkdnd грузит Tcl-пакет
    # один раз на процесс, и на повторных корнях создание интерпретатора
    # иногда зависает (а на Tk 9 пакет вообще не поддерживается). Тесты DnD
    # живут в test_ai_client и создают свой корень; здесь drag & drop не нужен.
    # Tcl изредка не успевает прочитать init.tcl с первого раза (антивирус,
    # кириллица в пути) — повторяем создание, чтобы тест не пропускался зря.
    root, last_error = None, None
    for _attempt in range(3):
        try:
            root = tk.Tk()
            break
        except Exception as exc:
            last_error = exc
            time.sleep(0.25)
    if root is None:
        _stop_httpd(httpd)
        pytest.skip(f"нет дисплея: {last_error!r}")
    errors = []
    root.report_callback_exception = lambda *a: errors.append(a)
    root.geometry("1316x872+0+0")
    # PhotoImage привязан к конкретному Tk-интерпретатору. Если tkinterdnd2
    # не смог перезагрузить tkdnd и мы откатились на обычный tk.Tk(), прежний
    # (сломанный) корень мог остаться tkinter._default_root. Тогда icons._epoch()
    # возьмёт чужую «эпоху», кэш отдаст мёртвую картинку и следующее окно
    # упадёт с «image pyimageN doesn't exist». Возвращаем актуальный корень.
    if getattr(tk, "_default_root", None) is not root:
        tk._default_root = root

    class W:
        pass
    w = W()
    w.server, w.root, w.errors, w.dnd = server, root, errors, dnd
    w.admin_api = ApiClient(f"http://127.0.0.1:{httpd.server_port}", timeout=30, app_version="1.0.0.0")
    w.admin_api.token = w.admin_api.login("boss", "super-secret-1", "e" * 32, "adm")["token"]
    w.key = lambda **kw: w.admin_api.admin("POST", "/keys", {"count": 1, "days": 30, "max_devices": 1,
                                                             "plan": "T", **kw})["keys"][0]
    yield w
    anim.set_level("full")
    try:
        try:
            root.destroy()
        finally:
            # корень уничтожен — не оставляем его default root для следующего
            # теста (иначе кэш иконок снова перепутает интерпретаторы)
            if getattr(tk, "_default_root", None) is root:
                tk._default_root = None
    finally:
        _stop_httpd(httpd)


def _login_screen(w, **kw):
    from photogrid.screens.login import LoginScreen
    ls = LoginScreen(w.root, **kw)
    return ls


def test_login_screen_register_flow_and_gate_steps(world):
    ls = _login_screen(world, resume=False)
    pump(world.root, 0.4)
    ls.tab_var.set("register")
    pump(world.root, 0.3)
    ls.rg_key.var.set(world.key().replace("-", "").lower())      # ввод «как попало» → формат
    pump(world.root, 0.1)
    assert ls.rg_key.get().startswith("PE-") and ls.rg_key.get().count("-") == 3
    ls.rg_user.var.set("anna"); ls.rg_pass.var.set("password-1")
    ls._submit()                                                  # без согласия — не отправляет
    assert ls.view == "register" and not ls._busy
    ls.consent.set(True)
    ls._submit()
    assert ls._busy
    assert pump_until(world.root, lambda: ls._done.get(), 8.0), "вход не завершился"
    assert ls.result.username == "anna" and ls.result.license_active
    assert not world.errors


def test_login_motd_banner_reads_as_announcement(world):
    """MOTD с сервера — объявление, а не «поломка»: значок, подпись, обычный регистр."""
    world.admin_api.admin("POST", "/settings", {"motd": "НЕ РАБОТАЕТ"})
    ls = _login_screen(world, resume=False)
    assert pump_until(world.root, lambda: "Сообщение" in ls.banner.cget("text"), 8)
    pump(world.root, 0.2)
    shown = ls.banner.cget("text")
    assert "Сообщение" in shown
    assert "Не работает" in shown
    assert "НЕ РАБОТАЕТ" not in shown          # КАПС смягчён только на экране
    # данные на сервере не тронуты — это отображение
    assert world.admin_api.admin("GET", "/settings")["settings"]["motd"] == "НЕ РАБОТАЕТ"
    # нейтральная плашка: не красная и не оранжевая, видна рамка бренда
    assert str(ls.banner.cget("fg")) not in (icons.NEON["red"], icons.NEON["orange"])
    assert ls.banner_card.winfo_ismapped()
    assert str(ls.banner_card.cget("highlightbackground")) == icons.NEON["cyan"]
    height_with_motd = ls.banner_box.winfo_height()
    y_with_motd = ls.in_user.winfo_rooty()
    assert height_with_motd > 0
    # настоящая ошибка по-прежнему красная и честно подписана «Ошибка»
    ls._shake("Введите логин и пароль")
    assert "Ошибка" in ls.banner.cget("text")
    assert str(ls.banner.cget("fg")) == icons.NEON["red"]
    # возврат к форме сбрасывает плашку, но место под неё не меняется
    ls._back()
    pump(world.root, 0.2)
    assert ls.banner.cget("text") == ""
    assert ls.banner_box.winfo_height() == height_with_motd
    assert abs(ls.in_user.winfo_rooty() - y_with_motd) <= 2   # форма не «прыгнула»
    # и при новом входе сообщение тоже не висит над проверками
    ls._apply_status({"motd": "НЕ РАБОТАЕТ"})
    assert "Сообщение" in ls.banner.cget("text")
    ls._run = lambda job: None                 # проверки не запускаем — только сброс
    ls.in_user.var.set("someone")
    ls.in_pass.var.set("password-1")
    ls._submit()
    assert ls.banner.cget("text") == ""
    assert ls.view == "steps"


def test_login_banner_hidden_when_motd_empty(world):
    """Пустой MOTD — плашки не видно, место под неё сохранено (форма как раньше)."""
    ls = _login_screen(world, resume=False)
    pump(world.root, 0.6)
    assert ls.banner.cget("text") == ""
    assert not ls.banner_card.winfo_ismapped()
    assert ls.banner_box.winfo_height() > 0   # высота зарезервирована, вёрстка не дёргается
    assert ls.in_user.winfo_ismapped() and ls.submit.winfo_ismapped()


def test_login_screen_wrong_password_shows_error_and_recovers(world):
    key = world.key()
    gate.authenticate(ApiClient(world.admin_api.base, app_version="1"), "register",
                      {"key": key, "username": "bob", "password": "password-1", "consent": True}, False)
    ls = _login_screen(world, resume=False)
    pump(world.root, 0.3)
    ls.in_user.var.set("bob"); ls.in_pass.var.set("wrong-pass-1")
    ls._submit()
    assert pump_until(world.root, lambda: "Неверный" in ls.err.cget("text"))
    assert ls.steps.state["account"][0] == "fail" and not ls._busy
    ls._back()
    assert ls.view == "login"
    ls.in_pass.var.set("password-1")
    ls._submit()
    assert pump_until(world.root, lambda: ls._done.get(), 8.0)
    assert ls.result.username == "bob"


def test_login_screen_auto_resume_uses_saved_session(world):
    gate.authenticate(ApiClient(world.admin_api.base, app_version="1"), "register",
                      {"key": world.key(), "username": "carl", "password": "password-1",
                       "consent": True}, True)
    assert store.load()
    ls = _login_screen(world)
    assert pump_until(world.root, lambda: ls._done.get(), 8.0)
    assert ls.result.username == "carl"


def test_login_screen_expired_license_asks_for_key(world):
    s = gate.authenticate(ApiClient(world.admin_api.base, app_version="1"), "register",
                          {"key": world.key(days=1), "username": "dina", "password": "password-1",
                           "consent": True}, False)
    from server import db
    con = db.connect(world.server.db_path)
    con.execute("UPDATE users SET lic_expires=? WHERE username='dina'", (int(time.time()) - 5,))
    con.commit(); con.close()
    ls = _login_screen(world, resume=False)
    pump(world.root, 0.3)
    ls.in_user.var.set("dina"); ls.in_pass.var.set("password-1")
    ls._submit()
    assert pump_until(world.root, lambda: ls.view == "activate")
    ls.act_key.var.set(world.key(days=10))
    pump(world.root, 0.1)
    ls._submit()
    assert pump_until(world.root, lambda: ls._done.get(), 8.0)
    assert ls.result.license_active


def test_login_screen_device_limit_offers_release(world):
    gate.authenticate(ApiClient(world.admin_api.base, app_version="1"), "register",
                      {"key": world.key(), "username": "emil", "password": "password-1",
                       "consent": True}, False)
    from photogrid.account import device
    # «другой компьютер»: чужой hwid
    orig = device.hwid
    device.hwid = lambda: "9" * 32
    try:
        ls = _login_screen(world, resume=False)
        pump(world.root, 0.3)
        ls.in_user.var.set("emil"); ls.in_pass.var.set("password-1")
        ls._submit()
        assert pump_until(world.root, lambda: "лимит" in ls.err.cget("text").lower())
        radios = [w for w in ls.extra.winfo_children() if isinstance(w, tk.Radiobutton)]
        assert radios, "должен быть список устройств для отключения"
    finally:
        device.hwid = orig


def _make_app(world, session):
    from photogrid.app import App
    app = App(world.root, session=session)
    pump(world.root, 0.4)
    return app


def _session(world, user="gina", admin=False):
    api = ApiClient(world.admin_api.base, app_version="1.0.0.0")
    if admin:
        return gate.authenticate(api, "login", {"username": "boss", "password": "super-secret-1"}, False)
    return gate.authenticate(api, "register", {"key": world.key(), "username": user,
                                               "password": "password-1", "consent": True}, False)


def test_app_with_user_session_account_and_library(world):
    s = _session(world)
    app = _make_app(world, s)
    # «Личный кабинет» переехал в общее меню — в рельсе редактора его кнопки
    # больше нет; админка обычному пользователю недоступна в любом случае.
    assert "admin" not in app.rail_buttons
    app.open_account()
    pump(world.root, 0.8)
    assert app.active_section == "account"
    # публикуем пакет и ставим его через интерфейс
    from photogrid.account import library as lib
    pack = lib.build_pack("neon-night", "Неон", "Яркие", "me",
                          {"Ночной": {"layout": "2×2 — квадрат", "mode": "fill", "cell_size": 700,
                                      "border": 8, "border_color": "#111111", "bg_color": "#0b0b14"}})
    world.admin_api.admin("POST", "/library", raw=pack)
    app._set_section("library")
    assert pump_until(world.root, lambda: app.views["library"].winfo_children() and any(
        c.winfo_class() == "Canvas" and hasattr(c, "item") for c in _walk(app.views["library"])), 5)
    card = next(c for c in _walk(app.views["library"]) if hasattr(c, "item"))
    card.on_install(card.item)
    assert pump_until(world.root, lambda: card.state == "installed", 8)
    from photogrid.screens.templates import _load_user_templates
    assert "Ночной" in _load_user_templates()
    assert app.config["installed_packs"]["neon-night"] == "1"
    assert not world.errors


def test_account_actions_change_password_and_stats_toggle(world):
    s = _session(world, "hugo")
    app = _make_app(world, s)
    app.open_account()
    pump(world.root, 0.8)
    seg = [w for w in _walk(app.views["account"]) if w.winfo_class() == "Canvas" and hasattr(w, "_cells")
           and "on" in w._cells][0]
    seg._choose("off")
    pump(world.root, 0.3)
    assert s.usage_stats is False
    me = s.api.me()
    assert me["user"]["usage_stats"] is False
    s.api.change_password("password-1", "newpass-123")
    assert gate.authenticate(ApiClient(world.admin_api.base, app_version="1"), "login",
                             {"username": "hugo", "password": "newpass-123"}, False)


def test_admin_panel_all_tabs_and_actions(world):
    world.admin_api.admin("POST", "/announcements", {"title": "Привет", "body": "Мир"})
    sess_user = _session(world, "iris")                  # есть кого показывать
    sess_user.track("app_start"); sess_user.telemetry.flush()
    s = _session(world, admin=True)
    app = _make_app(world, s)
    # Вход в админку перенесён в общее меню, а сам раздел остаётся тем же:
    # открываем его напрямую, не завязываясь на кнопку в рельсе редактора.
    app._set_section("admin")
    pump(world.root, 0.6)
    view = app.views["admin"]
    seg = [w for w in _walk(view) if hasattr(w, "_cells") and "overview" in w._cells][0]
    for tab in ("overview", "users", "keys", "logs", "library", "news", "server"):
        seg._choose(tab)
        pump(world.root, 0.7)
    # вкладка «Пользователи» показывает iris
    seg._choose("users"); pump(world.root, 0.8)
    trees = [w for w in _walk(view) if w.winfo_class() == "Treeview" and w.winfo_ismapped()]
    names = [trees[0].item(i, "values")[0] for i in trees[0].get_children()]
    assert "iris" in names
    # логи содержат событие
    seg._choose("logs"); pump(world.root, 0.8)
    tree = [w for w in _walk(view) if w.winfo_class() == "Treeview" and w.winfo_ismapped()][0]
    assert any("запуск" in str(tree.item(i, "values")) for i in tree.get_children())
    assert not world.errors, world.errors


def test_non_admin_cannot_open_admin_view(world):
    s = _session(world, "jack")
    app = _make_app(world, s)
    assert "admin" not in app.rail_buttons
    from photogrid.screens.admin import build_admin_view
    v = build_admin_view(app.content, app)
    pump(world.root, 0.2)
    assert any("только администратору" in str(w.cget("text")) for w in _walk(v)
               if w.winfo_class() == "Label")


def test_session_watch_closes_app_when_banned(world, monkeypatch):
    s = _session(world, "kate")
    app = _make_app(world, s)
    uid = s.info["user"]["id"]
    world.admin_api.admin("POST", f"/users/{uid}/ban", {"reason": "test"})
    shown, closed = [], []
    monkeypatch.setattr("photogrid.app.messagebox.showwarning", lambda *a, **k: shown.append(a))
    monkeypatch.setattr(app, "on_close", lambda: closed.append(1))
    app._session_watch()
    assert pump_until(world.root, lambda: closed, 6)
    assert shown and "заблокирован" in shown[0][1]


def test_app_without_session_still_works_and_hides_account(world, monkeypatch):
    monkeypatch.delenv("PE_SERVER_URL", raising=False)
    app = _make_app(world, None)
    assert "account" not in app.rail_buttons and "admin" not in app.rail_buttons
    app._set_section("library"); pump(world.root, 0.3)
    app._set_section("collage")
    app.track("export_save", w=1)                         # без сессии — просто ничего не делает


def test_telemetry_hooks_fire_from_app(world):
    s = _session(world, "lena")
    app = _make_app(world, s)
    app.track("export_save", w=10, h=10)
    s.telemetry.flush()
    ev = world.admin_api.admin("GET", "/events", query={"user": "lena"})["items"]
    assert {"app_start", "export_save"} <= {e["type"] for e in ev}


def _walk(w):
    yield w
    for c in w.winfo_children():
        yield from _walk(c)


def test_privacy_text_is_human_and_complete():
    """Политика: что храним, зачем, где, сколько и как удалить — без канцелярита."""
    from photogrid import legal
    text = legal.PRIVACY_TEXT.lower()
    for part in ("логин", "хеш пароля", "устройств", "запуск", "ошиб",
                 "фотографии", "где хранится", "сколько живёт", "удалить аккаунт"):
        assert part in text, f"в политике нет пункта: {part}"
    assert "то собирается" not in text
    assert "мы собираем о вас всё" not in text
    assert legal.PRIVACY_TITLE.lower().startswith("политика")


def test_plural_forms_for_pack_cards():
    from photogrid.screens.library import _plural
    f = ("шаблон", "шаблона", "шаблонов")
    assert [_plural(n, f) for n in (1, 2, 4, 5, 11, 12, 21, 22, 25, 101, 111)] == [
        "шаблон", "шаблона", "шаблона", "шаблонов", "шаблонов", "шаблонов",
        "шаблон", "шаблона", "шаблонов", "шаблон", "шаблонов"]


def test_network_error_offers_recovery_download_page(world):
    ls = _login_screen(world, resume=False)
    pump(world.root, 0.3)
    ls.api = ApiClient("http://127.0.0.1:9", timeout=1, app_version="1")   # «сервер недоступен»
    ls.in_user.var.set("nobody"); ls.in_pass.var.set("password-1")
    ls._submit()
    assert pump_until(world.root, lambda: ls.steps.state["network"][0] == "fail", 8)
    pump(world.root, 0.3)
    texts = [w.cget("text") for w in _walk(ls.actions) if w.winfo_class() == "Button"]
    assert "Повторить" in texts and "Страница загрузки" in texts and "Назад" in texts


def test_login_error_buttons_visible_at_960x620(world):
    """Нижняя панель (кнопки ошибки) целиком в окне 960×620, а не за краем."""
    world.root.geometry("960x620+0+0")
    ls = _login_screen(world, resume=False)
    pump(world.root, 0.3)
    ls._begin_checks("Входим…")
    pump(world.root, 0.1)
    ls._on_gate_error(gate.GateError(
        "network", "Нет связи с сервером. Проверьте интернет.", "network", "retry"))
    pump(world.root, 0.3)
    assert world.root.winfo_height() == 620
    buttons = [w for w in _walk(ls.actions) if w.winfo_class() == "Button"]
    assert buttons, "кнопки нижней панели должны существовать"
    win_bottom = world.root.winfo_rooty() + world.root.winfo_height()
    win_right = world.root.winfo_rootx() + world.root.winfo_width()
    for b in buttons:
        assert b.winfo_ismapped(), f"кнопка {b.cget('text')!r} не показана"
        bottom = b.winfo_rooty() + b.winfo_height()
        right = b.winfo_rootx() + b.winfo_width()
        assert bottom <= win_bottom, f"кнопка {b.cget('text')!r} обрезана снизу"
        assert right <= win_right, f"кнопка {b.cget('text')!r} обрезана справа"
        assert b.winfo_width() > 40, f"кнопка {b.cget('text')!r} сжата до нечитаемой"
    # и основная кнопка формы тоже на месте
    ls._back()
    pump(world.root, 0.2)
    assert ls.submit.winfo_ismapped()
    assert ls.submit.winfo_rooty() + ls.submit.winfo_height() <= win_bottom


def test_login_maintenance_blocks_auth_and_shows_server_text(world):
    text = "Обновляем сервер до новой версии. Вернёмся через 20 минут."
    world.admin_api.admin("POST", "/settings",
                          {"maintenance": True, "maintenance_text": text,
                           "support_contact": "help@eco-buro.ru"})
    ls = _login_screen(world, resume=False)
    assert pump_until(world.root, lambda: ls.view == "maintenance", 8)
    pump(world.root, 0.2)
    # отдельный блок техработ, а не список проверок
    assert ls.f_maint.winfo_ismapped()
    assert "технические работы" in ls.maint_title.cget("text").lower()
    assert text in ls.maint_text.cget("text")
    assert "help@eco-buro.ru" in ls.maint_facts.cget("text")
    # вход и регистрация заблокированы
    assert len(ls.auth_buttons) == 2
    for b in ls.auth_buttons:
        assert str(b.cget("state")) == "disabled"
        assert b.winfo_ismapped()
    assert str(ls.maint_retry.cget("state")) == "normal"
    assert ls.maint_retry.winfo_ismapped()
    # главная кнопка на время работ — заблокированная «Войти», а не форма
    assert str(ls.submit.cget("state")) == "disabled"
    assert ls.submit.winfo_ismapped()
    assert ls.view == "maintenance" and not ls.steps.winfo_ismapped()
    # «Повторить» после окончания работ возвращает форму
    world.admin_api.admin("POST", "/settings", {"maintenance": False})
    ls._retry_status()
    assert pump_until(world.root, lambda: not ls._maintenance and ls.view == "login", 8)
    pump(world.root, 0.2)
    assert ls.submit.winfo_ismapped() and ls.tabs.winfo_ismapped()


def _set_maintenance(world, text="Обновляем сервер. Вернёмся через 20 минут."):
    """Включить техработы через подставной сервер (как это делает админка)."""
    world.admin_api.admin("POST", "/settings", {
        "maintenance": True, "maintenance_text": text,
        "support_contact": "help@eco-buro.ru"})


def _open_admin_login(ls, root):
    ls.admin_link.event_generate("<Button-1>")
    pump(root, 0.3)


def test_login_maintenance_has_admin_link_and_locked_buttons(world):
    """(а) При техработах обычные кнопки заблокированы, есть ссылка админа."""
    text = "Обновляем сервер. Вернёмся через 20 минут."
    _set_maintenance(world, text)
    ls = _login_screen(world, resume=False)
    assert pump_until(world.root, lambda: ls.view == "maintenance", 8)
    pump(world.root, 0.2)
    # ссылка внизу блока есть и подписана по-человечески
    assert ls.admin_link.winfo_ismapped()
    assert "администратор" in str(ls.admin_link.cget("text")).lower()
    assert str(ls.admin_link.cget("fg")) != str(ls.p["accent_hi"])
    # обычные вход и регистрация недоступны и это видно прямо на кнопках
    assert len(ls.auth_buttons) == 2
    assert "Войти (недоступно)" == str(ls.login_locked.cget("text"))
    assert "Зарегистрироваться по ключу (недоступно)" == str(
        ls.register_locked.cget("text"))
    for b in ls.auth_buttons:
        assert str(b.cget("state")) == "disabled"
    assert str(ls.submit.cget("state")) == "disabled"
    assert "технические работы" in ls.maint_title.cget("text").lower()


def test_login_maintenance_admin_link_opens_allowed_form(world):
    """(б) По клику открывается форма, отправка разрешена."""
    _set_maintenance(world)
    ls = _login_screen(world, resume=False)
    assert pump_until(world.root, lambda: ls.view == "maintenance", 8)
    pump(world.root, 0.2)
    _open_admin_login(ls, world.root)
    assert ls._admin_mode and ls.view == "login"
    assert ls.in_user.winfo_ismapped() and ls.in_pass.winfo_ismapped()
    assert not ls.tabs.winfo_ismapped()
    assert "Режим администратора" in ls.h2.cget("text")
    assert ls.submit.is_enabled()
    assert ls.submit.winfo_ismapped()
    assert not ls.foot.winfo_ismapped()


def test_login_maintenance_admin_success_creates_session(world):
    """(в) Администратор входит во время техработ и получает обычную сессию."""
    _set_maintenance(world)
    ls = _login_screen(world, resume=False)
    assert pump_until(world.root, lambda: ls.view == "maintenance", 8)
    pump(world.root, 0.2)
    _open_admin_login(ls, world.root)
    ls.in_user.var.set("boss")
    ls.in_pass.var.set("super-secret-1")
    ls._submit()
    assert ls._busy
    assert pump_until(world.root, lambda: ls._done.get(), 8), "админ не вошёл"
    assert ls.result is not None
    assert ls.result.is_admin and ls.result.username == "boss"
    assert not world.errors, world.errors


def test_login_maintenance_non_admin_denied_with_form_kept(world):
    """(г) Обычный пользователь не проходит, форма остаётся с понятным текстом."""
    gate.authenticate(ApiClient(world.admin_api.base, app_version="1"), "register",
                      {"key": world.key(), "username": "olga", "password": "password-1",
                       "consent": True}, False)
    text = "Обновляем сервер до новой версии. Вернёмся через 20 минут."
    _set_maintenance(world, text)
    ls = _login_screen(world, resume=False)
    assert pump_until(world.root, lambda: ls.view == "maintenance", 8)
    pump(world.root, 0.2)
    _open_admin_login(ls, world.root)
    ls.in_user.var.set("olga")
    ls.in_pass.var.set("password-1")
    ls._submit()
    assert pump_until(world.root, lambda: "Только администратор" in
                      ls.banner.cget("text"), 8)
    assert ls.view == "login" and ls._admin_mode
    assert ls.in_user.winfo_ismapped() and ls.submit.is_enabled()
    # серверная часть: обычному пользователю — 503 с текстом техработ,
    # администратору — обычный вход
    api = ApiClient(world.admin_api.base, timeout=5, app_version="1")
    with pytest.raises(ApiError) as ei:
        api.login("olga", "password-1", "f" * 32, "PC")
    err = ei.value
    assert err.status == 503 and err.code == "maintenance"
    assert err.message == text
    admin = ApiClient(world.admin_api.base, timeout=5, app_version="1")
    assert admin.login("boss", "super-secret-1", "e" * 32, "PC")["token"]


def test_login_fields_support_cyrillic_ctrl_shortcuts(world):
    """Ctrl+М (V), Ctrl+С (C), Ctrl+Ф (A) работают с русской раскладкой."""
    ls = _login_screen(world, resume=False)
    pump(world.root, 0.3)
    ent = ls.in_user.entry
    ent.focus_force()
    world.root.update()
    world.root.clipboard_clear()
    world.root.clipboard_append("вставлено")
    assert world.root._hotkey_handler(SimpleNamespace(
        keysym="Cyrillic_em", keycode=86 if sys.platform == "win32" else 0,
        char="м", state=4, widget=ent)) == "break"
    pump(world.root, 0.1)
    assert ent.get() == "вставлено", "Ctrl+М должен вставлять текст"
    # Ctrl+Ф — выделить всё (латинский Ctrl+A)
    assert world.root._hotkey_handler(SimpleNamespace(
        keysym="Cyrillic_ef", keycode=65 if sys.platform == "win32" else 0,
        char="ф", state=4, widget=ent)) == "break"
    pump(world.root, 0.1)
    assert ent.selection_present() and ent.index("sel.first") == 0
    # Ctrl+С — копировать (латинский Ctrl+C)
    world.root.clipboard_clear()
    assert world.root._hotkey_handler(SimpleNamespace(
        keysym="Cyrillic_es", keycode=67 if sys.platform == "win32" else 0,
        char="с", state=4, widget=ent)) == "break"
    pump(world.root, 0.1)
    assert world.root.clipboard_get() == "вставлено"
    # На латинской раскладке обработчик ничего не переводит: Ctrl+V — штатный Tk
    world.root.clipboard_clear()
    world.root.clipboard_append("latin")
    ent.delete(0, tk.END)
    assert world.root._hotkey_handler(SimpleNamespace(
        keysym="v", keycode=86 if sys.platform == "win32" else 0,
        char="v", state=4, widget=ent)) is None
    ent.event_generate("<<Paste>>")
    pump(world.root, 0.1)
    assert ent.get() == "latin"
    # Ctrl+Ы — это физическая Ctrl+S (сохранение), а не вставка: проверяем,
    # что латинская привязка <Control-s> действительно срабатывает
    hits = []
    ent.bind("<Control-s>", lambda e: hits.append("s"))
    assert world.root._hotkey_handler(SimpleNamespace(
        keysym="Cyrillic_yeru", keycode=83 if sys.platform == "win32" else 0,
        char="ы", state=4, widget=ent)) == "break"
    pump(world.root, 0.1)
    assert hits == ["s"], "Ctrl+Ы должен работать как Ctrl+S"


# --------------------------------------------------------------- раздел 12: вход
def test_login_hud_style_three_states_and_tab_order(world):
    """HUD-каркас входа и три состояния: форма, техработы, нет сети."""
    from photogrid.screens.login import LoginScreen
    store.clear()
    ls = _login_screen(world, resume=False)
    pump(world.root, 0.4)
    # HUD-палитра и две панели с уголками; щит-логотип на витрине
    assert ls.p is ai_hud.HUD
    assert isinstance(ls.hero_panel, ai_hud.HudPanel)
    assert isinstance(ls.card_panel, ai_hud.HudPanel)
    texts = [ls.hero.itemcget(i, "text") for i in ls.hero.find_all()
             if ls.hero.type(i) == "text"]
    assert any("ECO BURO SYSTEM" in t for t in texts)
    # обычный вход: форма, кнопка «ВОЙТИ», оффлайн и админ-ссылка на месте
    assert ls.view == "login" and ls.in_user.winfo_ismapped()
    assert ls.submit.is_enabled() and "ВОЙТИ" in str(ls.submit.cget("text"))
    assert ls.offline_link.winfo_ismapped() and ls.admin_login_link.winfo_ismapped()
    # Tab-порядок: логин → пароль → чекбокс → основная кнопка → ссылки
    order = ls._tab_order()
    assert order[:4] == [ls.in_user.entry, ls.in_pass.entry,
                         ls.remember_row.canvas, ls.submit]
    assert order[4:] == [ls.offline_link, ls.admin_login_link]
    hits = []
    ls._submit = lambda: hits.append("enter")
    ls._on_enter()
    assert hits == ["enter"]
    # техработы: отдельный янтарный блок, обычные кнопки недоступны
    ls._apply_status({"maintenance": True, "maintenance_text": "Обновляем.",
                      "support_contact": "help@eco-buro.ru"})
    pump(world.root, 0.2)
    assert ls.view == "maintenance" and ls.f_maint.winfo_ismapped()
    assert str(ls.f_maint.cget("highlightbackground")).lower() not in (
        "", "none")
    assert ls.maint_retry.winfo_ismapped()
    assert len(ls.auth_buttons) == 2
    ls._apply_status({"maintenance": False, "motd": ""})
    pump(world.root, 0.2)
    # нет сети: мягкая плашка с «Повторить», форма остаётся доступной
    calls = []
    ls._probe_status = lambda: calls.append(1)
    ls._status_failed()
    pump(world.root, 0.2)
    assert "Нет связи" in ls.banner.cget("text")
    assert str(ls.banner_card.cget("highlightbackground")) == icons.NEON["orange"]
    assert ls.banner_retry.winfo_ismapped()
    assert ls.form_error.cget("text") != "" or ls.in_user.winfo_ismapped()
    ls.banner_retry._invoke()
    assert calls == [1]
    # Esc на форме закрывает окно входа, а не показывает модальное окно
    ls._on_escape()
    assert ls._done.get()
    assert not [w for w in world.root.winfo_children()
                if w.winfo_class() == "Toplevel"]


def test_login_inline_errors_under_field_without_modal(world):
    """Ошибки формы — строкой под полем и красной рамкой, без Toplevel."""
    from photogrid.screens.login import LoginScreen
    store.clear()
    ls = _login_screen(world, resume=False)
    pump(world.root, 0.3)
    ls.in_user.var.set("")
    ls.in_pass.var.set("")
    ls._submit()
    pump(world.root, 0.2)
    assert "Введите логин" in ls.form_error.cget("text")
    assert str(ls.in_user.box.cget("highlightbackground")).lower() == ai_hud.RED.lower()
    assert not [w for w in world.root.winfo_children()
                if w.winfo_class() == "Toplevel"]
    # ошибка сервера возвращается под поля после «Назад»
    ls._on_gate_error(gate.GateError("bad_credentials", "Неверный пароль",
                                     "account", "retry"))
    pump(world.root, 0.2)
    ls._back()
    pump(world.root, 0.2)
    assert "Неверный пароль" in ls.form_error.cget("text")


def test_login_offline_link_without_saved_session_explains_itself(world):
    """«Продолжить без сети» без сохранённой сессии — подсказка, не падение."""
    from photogrid.screens.login import LoginScreen
    store.clear()
    ls = _login_screen(world, resume=False)
    pump(world.root, 0.3)
    ls.offline_link._invoke()
    pump(world.root, 0.2)
    assert "сохранённой сессии" in ls.form_error.cget("text").lower()
    assert ls.view == "login" and not ls._busy
