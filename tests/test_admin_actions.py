"""Админка: настоящие нажатия кнопок → диалоги → результат на сервере."""
import json
import threading
import time
import tkinter as tk
from urllib.parse import parse_qs
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest

from test_account_ui import (_make_app, _session, _walk, pump, pump_until,  # noqa: F401
                             world)
from photogrid import icons
from photogrid.account import gate
from photogrid.account.api import ApiClient, ApiError
from photogrid.ui_widgets import GradientButton


class _Quiet(WSGIRequestHandler):
    def log_message(self, *a):
        pass


class _AiStub:
    """Подставной сервер только для /admin/ai/* — остальное отдаём настоящему.

    Вкладка AI проверяется на ответах, описанных в docs/AI-ASSISTANT.md:
    так тесты не зависят от того, обновлён ли сервер в этой сборке. Флаг
    legacy эмулирует старый сервер, который на /admin/ai/* отвечает 404.
    """

    def __init__(self, server_app):
        self.server = server_app
        self.legacy = False             # True — эмулируем старый сервер без /ai/*
        self.calls = []
        self.users = [{"id": 1, "username": "anna", "role": "user",
                       "balance": 42000, "spent": 120000},
                      {"id": 2, "username": "boris", "role": "admin", "balance": 0}]
        self.topups = [{"id": 7, "ts": 1796220000, "username": "anna", "amount_rub": 300,
                        "tokens": 2000000, "note": "оплатил переводом", "status": "pending"}]
        self.settings = {"ai_enabled": "1", "ai_model": "deepseek-flash",
                         "ai_trial_tokens": "50000", "ai_rub_per_million": "150",
                         "ai_max_tokens": "1200", "ai_min_charge": "500",
                         "ai_agent_thinking": "0",
                         "ai_pay_details": "СБП: 8 900 000-00-00", "ai_system_prompt": "Ты — ассистент."}
        # ответ /admin/ai/ping: тесты подменяют его на ошибку прокси
        self.ping_result = {"ok": True, "model": "deepseek-flash", "latency_ms": 42}

    # ---- WSGI
    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if not path.startswith("/api/v1/admin/ai"):
            return self.server(environ, start_response)
        method = environ.get("REQUEST_METHOD", "GET").upper()
        if self.legacy:
            return self._json(start_response, 404, {"error": "not_found",
                                                    "message": "Не найдено"})
        length = int(environ.get("CONTENT_LENGTH") or 0)
        body = json.loads(environ["wsgi.input"].read(length).decode("utf-8") or "{}") \
            if length else {}
        query = parse_qs(environ.get("QUERY_STRING", ""))
        self.calls.append((method, path, body))
        if path == "/api/v1/admin/ai/ping":
            return self._json(start_response, 200, dict(self.ping_result))
        if path == "/api/v1/admin/ai/users":
            needle = (query.get("q", [""])[0] or "").lower()
            return self._json(start_response, 200, {"items": [
                u for u in self.users if needle in u["username"].lower()]})
        if path == "/api/v1/admin/ai/topups":
            want = query.get("status", ["pending"])[0]
            items = self.topups if want == "all" else [
                t for t in self.topups if t["status"] == want]
            return self._json(start_response, 200, {"items": items})
        if path == "/api/v1/admin/ai/settings" and method == "GET":
            return self._json(start_response, 200, {"settings": dict(self.settings)})
        if path == "/api/v1/admin/ai/settings" and method == "POST":
            self.settings.update({k: str(v) for k, v in body.items() if k.startswith("ai_")})
            return self._json(start_response, 200, {"settings": dict(self.settings)})
        if path == "/api/v1/admin/ai/credit":
            for u in self.users:
                if u["id"] == body.get("user_id"):
                    u["balance"] += int(body.get("tokens") or 0)
            return self._json(start_response, 200, {"ok": True})
        if path.startswith("/api/v1/admin/ai/topup/"):
            tid = int(path.rsplit("/", 1)[1])
            item = [t for t in self.topups if t["id"] == tid][0]
            item["status"] = "approved" if body.get("action") == "approve" else "rejected"
            if item["status"] == "approved":
                for u in self.users:
                    if u["username"] == item["username"]:
                        u["balance"] += item["tokens"]
            return self._json(start_response, 200, {"ok": True})
        return self._json(start_response, 404, {"error": "not_found", "message": "Не найдено"})

    @staticmethod
    def _json(start_response, code, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        start_response(f"{code} {'OK' if code == 200 else 'Not Found'}",
                       [("Content-Type", "application/json; charset=utf-8"),
                        ("Content-Length", str(len(data)))])
        return [data]


def _serve(world, legacy=False):
    """Поднять подставной сервер AI поверх настоящего; вернуть (stub, httpd)."""
    stub = _AiStub(world.server)
    stub.legacy = legacy
    httpd = make_server("127.0.0.1", 0, stub, handler_class=_Quiet)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    stub.base = f"http://127.0.0.1:{httpd.server_port}"
    return stub, httpd


@pytest.fixture
def ai_server(world):
    """Подставной сервер с /admin/ai/* поверх настоящего сервера."""
    stub, httpd = _serve(world)
    try:
        yield stub
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def old_server(world):
    """Старый сервер: /admin/ai/* отвечает 404, остальное работает как обычно."""
    stub, httpd = _serve(world, legacy=True)
    try:
        yield stub
    finally:
        httpd.shutdown()
        httpd.server_close()


def _toplevels(root):
    return [w for w in root.winfo_children() if w.winfo_class() == "Toplevel"]


def _admin_view(world):
    s = _session(world, admin=True)
    app = _make_app(world, s)
    app._set_section("admin")
    pump(world.root, 0.8)
    view = app.views["admin"]
    seg = [w for w in _walk(view) if hasattr(w, "_cells") and "overview" in w._cells][0]
    return app, view, seg


def _admin_view_at(world, base):
    """Админка с сессией, которая ходит на подставной сервер (base)."""
    api = ApiClient(base, timeout=20, app_version="1.0.0.0")
    s = gate.authenticate(api, "login", {"username": "boss", "password": "super-secret-1"}, False)
    app = _make_app(world, s)
    app._set_section("admin")
    pump(world.root, 0.8)
    view = app.views["admin"]
    seg = [w for w in _walk(view) if hasattr(w, "_cells") and "overview" in w._cells][0]
    return app, view, seg


def _ai_tab(world, seg, view):
    """Открыть вкладку AI и вернуть (таблица пользователей, таблица заявок)."""
    seg._choose("ai")
    pump(world.root, 1.2)
    trees = [w for w in _walk(view) if w.winfo_class() == "Treeview" and w.winfo_ismapped()]
    assert len(trees) >= 2, "на вкладке AI должны быть две таблицы"
    return trees[0], trees[1]


def _ai_page(widget):
    """Страница AI — ближайший предок с ссылками на поля формы."""
    w = widget
    while w is not None and not hasattr(w, "ai_vars"):
        w = w.master
    assert w is not None, "страница AI не найдена"
    return w


def _tab(world, seg, name, view):
    seg._choose(name)
    pump(world.root, 1.0)
    return [w for w in _walk(view) if w.winfo_class() == "Treeview" and w.winfo_ismapped()][0]


def _select(tree, username):
    for iid in tree.get_children():
        if tree.item(iid, "values")[0] == username:
            tree.selection_set(iid)
            tree.event_generate("<<TreeviewSelect>>")
            return
    raise AssertionError(f"{username} нет в таблице")


def _button(view, text):
    for w in _walk(view):
        if w.winfo_class() == "Button" and w.cget("text") == text and w.winfo_ismapped():
            return w
    raise AssertionError(f"нет кнопки «{text}»")


def _new_dialog(world, before):
    assert pump_until(world.root, lambda: [w for w in _toplevels(world.root) if w not in before], 4)
    top = [w for w in _toplevels(world.root) if w not in before][-1]
    pump(world.root, 0.6)                        # дождаться конца анимации появления
    top.update_idletasks()
    assert top.winfo_width() >= 200 and top.winfo_height() >= 100, top.geometry()
    return top


def _submit(top):
    for w in _walk(top):
        if isinstance(w, GradientButton):
            w._invoke()
            return
    raise AssertionError("в диалоге нет кнопки подтверждения")


def _fill(top, *values):
    from photogrid.screens.login import _NeonField
    fields = [w for w in _walk(top) if isinstance(w, _NeonField)]
    for f, v in zip(fields, values):
        f.var.set(v)


def _click_text(top, text):
    for w in _walk(top):
        if w.winfo_class() == "Button" and w.cget("text") == text:
            w.invoke()
            return
    raise AssertionError(f"нет кнопки «{text}»")


def _user(world, name):
    api = ApiClient(world.admin_api.base, app_version="1")
    gate.authenticate(api, "register", {"key": world.key(days=5), "username": name,
                                        "password": "password-1", "consent": True}, False)
    items = world.admin_api.admin("GET", "/users", query={"q": name})["items"]
    return [u for u in items if u["username"] == name][0]


def test_ban_and_unban_from_the_users_tab(world):
    _user(world, "anna")
    app, view, seg = _admin_view(world)
    tree = _tab(world, seg, "users", view)
    _select(tree, "anna")
    before = set(_toplevels(world.root))
    _button(view, "Заблокировать / разблокировать").invoke()
    top = _new_dialog(world, before)
    _fill(top, "спам")
    _submit(top)
    assert pump_until(world.root, lambda: [u for u in world.admin_api.admin("GET", "/users")["items"]
                                           if u["username"] == "anna"][0]["banned"], 5)
    pump(world.root, 0.8)                         # таблица обновилась
    _select(tree, "anna")
    _button(view, "Заблокировать / разблокировать").invoke()      # теперь — разблокировка без диалога
    assert pump_until(world.root, lambda: not [u for u in world.admin_api.admin("GET", "/users")["items"]
                                               if u["username"] == "anna"][0]["banned"], 5)
    assert not world.errors, world.errors


def test_extend_devices_unlimited_revoke_reset_note_from_ui(world):
    u = _user(world, "boris")
    app, view, seg = _admin_view(world)
    tree = _tab(world, seg, "users", view)

    def fresh():
        return [x for x in world.admin_api.admin("GET", "/users")["items"] if x["username"] == "boris"][0]

    # продлить на 10 дней
    _select(tree, "boris")
    exp0 = fresh()["expires"]
    before = set(_toplevels(world.root))
    _button(view, "Продлить…").invoke()
    top = _new_dialog(world, before)
    _fill(top, "10")
    _submit(top)
    assert pump_until(world.root, lambda: fresh()["expires"] == exp0 + 10 * 86400 or
                      abs(fresh()["expires"] - exp0 - 10 * 86400) < 5, 5)
    # неверное число — диалог остаётся с сообщением, на сервер ничего не уходит
    pump(world.root, 0.8); _select(tree, "boris")
    before = set(_toplevels(world.root))
    _button(view, "Продлить…").invoke()
    top = _new_dialog(world, before)
    _fill(top, "abc")
    _submit(top)
    pump(world.root, 0.3)
    assert top.winfo_exists() and any("число" in str(w.cget("text")) for w in _walk(top)
                                      if w.winfo_class() == "Label")
    top.destroy()
    # лимит устройств
    pump(world.root, 0.5); _select(tree, "boris")
    before = set(_toplevels(world.root))
    _button(view, "Лимит устройств…").invoke()
    top = _new_dialog(world, before)
    _fill(top, "4")
    _submit(top)
    assert pump_until(world.root, lambda: fresh()["max_devices"] == 4, 5)
    # заметка
    pump(world.root, 0.8); _select(tree, "boris")
    before = set(_toplevels(world.root))
    _button(view, "Заметка").invoke()
    top = _new_dialog(world, before)
    _fill(top, "друг семьи")
    _submit(top)
    assert pump_until(world.root, lambda: fresh()["note"] == "друг семьи", 5)
    # бессрочно (без диалога) и отзыв лицензии (без диалога)
    pump(world.root, 0.8); _select(tree, "boris")
    _button(view, "Бессрочно").invoke()
    assert pump_until(world.root, lambda: fresh()["expires"] is None and fresh()["license"] == "active", 5)
    pump(world.root, 0.8); _select(tree, "boris")
    _button(view, "Отозвать лицензию").invoke()
    assert pump_until(world.root, lambda: fresh()["license"] == "revoked", 5)
    # сброс устройств
    pump(world.root, 0.8); _select(tree, "boris")
    _button(view, "Сбросить устройства").invoke()
    assert pump_until(world.root, lambda: fresh()["devices"] == 0, 5)
    assert not world.errors, world.errors


def test_reset_password_shows_temporary_password_that_works(world):
    _user(world, "vera")
    app, view, seg = _admin_view(world)
    tree = _tab(world, seg, "users", view)
    _select(tree, "vera")
    before = set(_toplevels(world.root))
    _button(view, "Новый пароль").invoke()
    confirm = _new_dialog(world, before)
    before2 = set(_toplevels(world.root))
    _click_text(confirm, "Да")
    shown = _new_dialog(world, before2)
    box = [w for w in _walk(shown) if w.winfo_class() == "Text"][0]
    new_pw = box.get("1.0", "end").strip()
    assert len(new_pw) >= 10
    from photogrid.account import device
    r = ApiClient(world.admin_api.base, app_version="1").login("vera", new_pw, device.hwid(), "x")
    assert r["user"]["must_change_pw"] is True


def test_delete_user_and_role_change_from_ui(world):
    _user(world, "gleb")
    _user(world, "dasha")
    app, view, seg = _admin_view(world)
    tree = _tab(world, seg, "users", view)
    names = lambda: {x["username"] for x in world.admin_api.admin("GET", "/users")["items"]}
    _select(tree, "gleb")
    before = set(_toplevels(world.root))
    _button(view, "Удалить").invoke()
    d = _new_dialog(world, before)
    _click_text(d, "Удалить")
    assert pump_until(world.root, lambda: "gleb" not in names(), 5)
    pump(world.root, 0.8); _select(tree, "dasha")
    before = set(_toplevels(world.root))
    _button(view, "Роль").invoke()
    d = _new_dialog(world, before)
    _click_text(d, "Да")
    assert pump_until(world.root, lambda: [x for x in world.admin_api.admin("GET", "/users")["items"]
                                           if x["username"] == "dasha"][0]["role"] == "admin", 5)
    assert not world.errors, world.errors


def test_search_and_actions_without_selection_are_harmless(world):
    _user(world, "egor")
    app, view, seg = _admin_view(world)
    tree = _tab(world, seg, "users", view)
    _button(view, "Продлить…").invoke()                  # ничего не выбрано
    pump(world.root, 0.3)
    assert not [w for w in _toplevels(world.root) if w.winfo_viewable()]
    entry = [w for w in _walk(view) if w.winfo_class() == "Entry" and w.winfo_ismapped()][0]
    entry.insert(0, "egor"); _button(view, "Найти").invoke()
    assert pump_until(world.root, lambda: [tree.item(i, "values")[0] for i in tree.get_children()] == ["egor"], 5)


def test_issue_keys_from_the_keys_tab(world):
    app, view, seg = _admin_view(world)
    tree = _tab(world, seg, "keys", view)
    total0 = len(world.admin_api.admin("GET", "/keys")["items"])
    before = set(_toplevels(world.root))
    _button(view, "Выпустить").invoke()
    top = _new_dialog(world, before)
    text = [w for w in _walk(top) if w.winfo_class() == "Text"][0].get("1.0", "end").strip()
    assert text.startswith("PE-") and len(text.splitlines()) == 1
    assert len(world.admin_api.admin("GET", "/keys")["items"]) == total0 + 1
    assert pump_until(world.root, lambda: len(tree.get_children()) == total0 + 1, 5)


def test_news_publish_and_delete_from_ui(world):
    app, view, seg = _admin_view(world)
    tree = _tab(world, seg, "news", view)
    entries = [w for w in _walk(view) if w.winfo_class() == "Entry" and w.winfo_ismapped()]
    entries[0].insert(0, "Заголовок новости"); entries[1].insert(0, "Текст")
    _button(view, "Опубликовать").invoke()
    assert pump_until(world.root, lambda: any(a["title"] == "Заголовок новости"
                                              for a in world.admin_api.announcements()), 5)
    assert pump_until(world.root, lambda: len(tree.get_children()) == 1, 5)
    tree.selection_set(tree.get_children()[0])
    _button(view, "Удалить выбранную").invoke()
    assert pump_until(world.root, lambda: world.admin_api.announcements() == [], 5)


def test_account_dialogs_work_from_ui(world):
    s = _session(world, "hugo")
    app = _make_app(world, s)
    app.open_account()
    pump(world.root, 1.0)
    view = app.views["account"]
    before = set(_toplevels(world.root))
    _button(view, "Сменить пароль").invoke()
    top = _new_dialog(world, before)
    _fill(top, "password-1", "brand-new-pass", "brand-new-pass")
    _submit(top)
    assert pump_until(world.root, lambda: _can_login(world, "hugo", "brand-new-pass"), 5)


def _can_login(world, user, pw):
    from photogrid.account import device
    try:
        ApiClient(world.admin_api.base, app_version="1").login(user, pw, device.hwid(), "x")
        return True
    except ApiError:
        return False


# ======================================================================
#  Вкладка «AI»: балансы, заявки на пополнение, настройки
# ======================================================================
def test_ai_tab_shows_users_balances_topups_and_settings(world, ai_server):
    app, view, seg = _admin_view_at(world, ai_server.base)
    users, topups = _ai_tab(world, seg, view)
    # пользователи и балансы
    assert pump_until(world.root, lambda: len(users.get_children()) == 2, 6)
    row = [users.item(i, "values") for i in users.get_children()
           if users.item(i, "values")[0] == "anna"][0]
    assert row[1] == "user"
    assert row[2] == "42 000"                    # баланс читается по разрядам
    assert row[3] == "120 000"                   # потрачено за всё время
    # заявки: только ожидающие по умолчанию
    assert pump_until(world.root, lambda: len(topups.get_children()) == 1, 6)
    values = topups.item(topups.get_children()[0], "values")
    assert values[1] == "anna" and values[2] == "300"
    assert values[3] == "2 000 000" and values[5] == "ожидает"
    # настройки подтянулись с сервера
    page = _ai_page(users)
    assert pump_until(world.root, lambda: page.ai_vars["ai_model"].get() == "deepseek-flash", 6)
    assert page.ai_vars["ai_rub_per_million"].get() == "150"
    assert "СБП" in page.ai_pay.get("1.0", "end")
    assert not world.errors, world.errors


def test_ai_tab_search_by_login(world, ai_server):
    app, view, seg = _admin_view_at(world, ai_server.base)
    users, topups = _ai_tab(world, seg, view)
    assert pump_until(world.root, lambda: len(users.get_children()) == 2, 6)
    entry = [w for w in _walk(view) if w.winfo_class() == "Entry" and w.winfo_ismapped()][0]
    entry.insert(0, "bor")
    _button(view, "Найти").invoke()
    assert pump_until(world.root, lambda: [users.item(i, "values")[0]
                                           for i in users.get_children()] == ["boris"], 6)
    assert not world.errors, world.errors


def test_ai_approve_topup_sends_approve_and_refreshes(world, ai_server):
    app, view, seg = _admin_view_at(world, ai_server.base)
    users, topups = _ai_tab(world, seg, view)
    assert pump_until(world.root, lambda: topups.get_children(), 6)
    topups.selection_set(topups.get_children()[0])
    before = set(_toplevels(world.root))
    _button(view, "Подтвердить").invoke()
    dialog = _new_dialog(world, before)
    _click_text(dialog, "Подтвердить")          # подтверждение начисления
    path = "/api/v1/admin/ai/topup/7"
    assert pump_until(world.root, lambda: any(c[0] == "POST" and c[1] == path
                                              for c in ai_server.calls), 6)
    post = [c for c in ai_server.calls if c[0] == "POST" and c[1] == path][-1]
    assert post[2]["action"] == "approve"
    # сервер начислил токены, а из списка ожидающих заявка ушла
    assert pump_until(world.root, lambda: ai_server.topups[0]["status"] == "approved", 6)
    assert pump_until(world.root, lambda: not topups.get_children(), 6)
    page = _ai_page(users)
    page.ai_filter.set("all")                    # фильтр «все» показывает статус
    assert pump_until(world.root, lambda: topups.get_children(), 6)
    assert pump_until(world.root, lambda: "подтверждена" == topups.item(
        topups.get_children()[0], "values")[5], 6)
    assert pump_until(world.root, lambda: users.item(
        [i for i in users.get_children() if users.item(i, "values")[0] == "anna"][0],
        "values")[2] == "2 042 000", 6)
    assert not world.errors, world.errors


def test_ai_reject_topup_sends_reject(world, ai_server):
    app, view, seg = _admin_view_at(world, ai_server.base)
    users, topups = _ai_tab(world, seg, view)
    assert pump_until(world.root, lambda: topups.get_children(), 6)
    topups.selection_set(topups.get_children()[0])
    before = set(_toplevels(world.root))
    _button(view, "Отклонить").invoke()
    dialog = _new_dialog(world, before)
    _click_text(dialog, "Отклонить")
    path = "/api/v1/admin/ai/topup/7"
    assert pump_until(world.root, lambda: any(c[0] == "POST" and c[1] == path
                                              for c in ai_server.calls), 6)
    post = [c for c in ai_server.calls if c[0] == "POST" and c[1] == path][-1]
    assert post[2]["action"] == "reject"
    assert pump_until(world.root, lambda: ai_server.topups[0]["status"] == "rejected", 6)
    assert not world.errors, world.errors


def test_ai_credit_and_debit_users(world, ai_server):
    app, view, seg = _admin_view_at(world, ai_server.base)
    users, topups = _ai_tab(world, seg, view)
    assert pump_until(world.root, lambda: len(users.get_children()) == 2, 6)
    credit_path = "/api/v1/admin/ai/credit"

    def credit_calls():
        return [c for c in ai_server.calls if c[0] == "POST" and c[1] == credit_path]

    _select(users, "anna")
    before = set(_toplevels(world.root))
    _button(view, "Начислить").invoke()
    dialog = _new_dialog(world, before)
    _fill(dialog, "1000", "бонус")
    _submit(dialog)
    assert pump_until(world.root, lambda: credit_calls(), 6)
    assert credit_calls()[-1][2] == {"user_id": 1, "tokens": 1000, "note": "бонус"}
    assert pump_until(world.root, lambda: ai_server.users[0]["balance"] == 43000, 6)

    def anna_balance_text():
        iid = [i for i in users.get_children() if users.item(i, "values")[0] == "anna"][0]
        return users.item(iid, "values")[2]

    assert pump_until(world.root, lambda: anna_balance_text() == "43 000", 6)
    # «Списать» отправляет отрицательное число токенов
    _select(users, "anna")
    before = set(_toplevels(world.root))
    _button(view, "Списать").invoke()
    dialog = _new_dialog(world, before)
    _fill(dialog, "500", "штраф")
    _submit(dialog)
    assert pump_until(world.root, lambda: len(credit_calls()) == 2, 6)
    assert credit_calls()[-1][2] == {"user_id": 1, "tokens": -500, "note": "штраф"}
    assert pump_until(world.root, lambda: ai_server.users[0]["balance"] == 42500, 6)
    assert not world.errors, world.errors


def test_ai_settings_reject_negative_rate_and_save_valid(world, ai_server):
    app, view, seg = _admin_view_at(world, ai_server.base)
    users, topups = _ai_tab(world, seg, view)
    page = _ai_page(users)
    assert pump_until(world.root, lambda: page.ai_vars["ai_rub_per_million"].get() == "150", 6)

    def settings_posts():
        return [c for c in ai_server.calls if c[0] == "POST"
                and c[1] == "/api/v1/admin/ai/settings"]

    # отрицательный тариф не сохраняется и объясняет почему
    page.ai_vars["ai_rub_per_million"].set("-5")
    _button(view, "Сохранить").invoke()
    pump(world.root, 0.5)
    assert settings_posts() == []
    text = str(page.ai_status.cget("text"))
    assert "не меньше" in text and "тариф" in text
    assert ai_server.settings["ai_rub_per_million"] == "150"
    # нормальное значение уходит на сервер
    page.ai_vars["ai_rub_per_million"].set("200")
    _button(view, "Сохранить").invoke()
    assert pump_until(world.root, lambda: settings_posts(), 6)
    body = settings_posts()[-1][2]
    assert body["ai_rub_per_million"] == "200"
    assert body["ai_enabled"] == "1" and body["ai_model"] == "deepseek-flash"
    assert pump_until(world.root, lambda: ai_server.settings["ai_rub_per_million"] == "200", 6)
    assert pump_until(world.root, lambda: "Сохранено" in str(page.ai_status.cget("text")), 6)
    assert not world.errors, world.errors


def test_ai_thinking_toggle_reflects_state_and_saves(world, ai_server):
    """Тумблер мышления: показывает админскую настройку, шлёт её и перечитывает."""
    ai_server.settings["ai_agent_thinking"] = "1"      # администратор разрешил
    app, view, seg = _admin_view_at(world, ai_server.base)
    users, _topups = _ai_tab(world, seg, view)
    page = _ai_page(users)
    assert pump_until(world.root, lambda: page.ai_thinking.get() == "on", 6)
    hint = str(page.ai_thinking_hint.cget("text"))
    assert "Дороже в 2–3 раза" in hint
    assert "не смогут включить" in hint

    # выключаем и сохраняем: на сервер уходит ai_agent_thinking="0"
    page.ai_thinking.set("off")
    _button(view, "Сохранить").invoke()
    settings_path = "/api/v1/admin/ai/settings"

    def settings_posts():
        return [c for c in ai_server.calls if c[0] == "POST" and c[1] == settings_path]

    assert pump_until(world.root, lambda: settings_posts(), 6)
    post = settings_posts()[-1]
    assert post[2]["ai_agent_thinking"] == "0"
    assert ai_server.settings["ai_agent_thinking"] == "0"
    # после сохранения вкладка перечитывает настройки, а не верит форме
    position = ai_server.calls.index(post)
    assert pump_until(world.root, lambda: any(
        c[0] == "GET" and c[1] == settings_path
        for c in ai_server.calls[position + 1:]), 6)
    assert pump_until(world.root, lambda: page.ai_thinking.get() == "off", 6)
    assert pump_until(world.root, lambda: "Сохранено" in str(page.ai_status.cget("text")), 6)
    assert not world.errors, world.errors


def test_ai_tab_old_server_shows_update_notice(world, old_server):
    """Старый сервер (без /admin/ai/*) — понятное сообщение вместо падения."""
    app, view, seg = _admin_view_at(world, old_server.base)
    seg._choose("ai")
    pump(world.root, 1.6)
    shown = [w for w in _walk(view) if w.winfo_class() == "Label" and w.winfo_ismapped()
             and "Функция появится после обновления сервера" in str(w.cget("text"))]
    assert shown, "нет сообщения про обновление сервера"
    # обычные таблицы вкладки спрятаны, а не мигают пустыми
    assert not [w for w in _walk(view) if w.winfo_class() == "Treeview" and w.winfo_ismapped()]
    assert not world.errors, world.errors
    # остальные вкладки по-прежнему работают
    seg._choose("users")
    pump(world.root, 0.8)
    assert [w for w in _walk(view) if w.winfo_class() == "Treeview" and w.winfo_ismapped()]


def test_ai_tab_works_with_real_server_and_approves_topup(world):
    """Настоящий сервер: вкладка показывает реальные балансы и заявку,
    подтверждение начисляет токены (аудит пишет ai.topup.approve)."""
    world.admin_api.admin("POST", "/ai/settings", {"ai_enabled": "1"})
    _user(world, "anna")                       # приветственные 50 000 токенов
    from photogrid.account import device
    anna_api = ApiClient(world.admin_api.base, timeout=20, app_version="1")
    anna_api.token = anna_api.login("anna", "password-1", device.hwid(),
                                    device.device_name())["token"]
    made = anna_api.request("POST", "/ai/topup", {"amount_rub": 300, "note": "перевод"})
    assert made["tokens"] == 2_000_000 and made["status"] == "pending"

    app, view, seg = _admin_view(world)
    users, topups = _ai_tab(world, seg, view)

    def user_row(name):
        for iid in users.get_children():
            values = users.item(iid, "values")
            if values[0] == name:
                return values
        return ()

    assert pump_until(world.root, lambda: topups.get_children(), 8)
    assert pump_until(world.root, lambda: bool(user_row("anna")), 8)
    assert user_row("anna")[2] == "50 000"     # приветственный баланс с сервера
    page = _ai_page(users)
    assert pump_until(world.root, lambda: page.ai_vars["ai_trial_tokens"].get() == "50000", 8)
    assert page.ai_vars["ai_model"].get() == "deepseek-flash"
    # сохранение настроек через вкладку реально меняет их на сервере
    page.ai_vars["ai_min_charge"].set("700")
    _button(view, "Сохранить").invoke()
    assert pump_until(world.root, lambda: world.admin_api.admin(
        "GET", "/ai/settings")["settings"]["ai_min_charge"] == "700", 8)
    topups.selection_set(topups.get_children()[0])
    before = set(_toplevels(world.root))
    _button(view, "Подтвердить").invoke()
    dialog = _new_dialog(world, before)
    _click_text(dialog, "Подтвердить")

    def balance():
        items = world.admin_api.admin("GET", "/ai/users", query={"q": "anna"})["items"]
        return next(u["balance"] for u in items if u["username"] == "anna")

    assert pump_until(world.root, lambda: balance() == 2_050_000, 8)
    statuses = world.admin_api.admin("GET", "/ai/topups", query={"status": "all"})["items"]
    assert statuses[0]["status"] == "approved"
    audit = world.admin_api.admin("GET", "/audit")["items"]
    assert any(a["action"] == "ai.topup.approve" for a in audit)
    assert not world.errors, world.errors


def test_ai_ping_button_reports_success(world, ai_server):
    """Кнопка «Проверить подключение» показывает модель и задержку."""
    app, view, seg = _admin_view_at(world, ai_server.base)
    users, _topups = _ai_tab(world, seg, view)
    page = _ai_page(users)
    _button(view, "Проверить подключение").invoke()
    ping_path = "/api/v1/admin/ai/ping"
    assert pump_until(world.root, lambda: any(
        c[0] == "POST" and c[1] == ping_path for c in ai_server.calls), 6)
    assert pump_until(world.root, lambda: "DeepSeek отвечает" in
                      str(page.ai_ping_status.cget("text")), 6)
    text = str(page.ai_ping_status.cget("text"))
    assert "deepseek-flash" in text and "42" in text
    assert page.ai_ping_status.cget("fg") == icons.NEON["lime"]
    post = [c for c in ai_server.calls if c[0] == "POST" and c[1] == ping_path][-1]
    assert post[2] == {}
    assert not world.errors, world.errors


def test_ai_ping_button_shows_proxy_error_and_hint(world, ai_server):
    """Ошибка прокси видна в админке целиком: stage, код, текст и подсказка."""
    ai_server.ping_result = {
        "ok": False, "stage": "proxy", "http_status": 403,
        "message": "Прокси хостинга заблокировал запрос к api.deepseek.com (403).",
        "hint": "Хостинг блокирует api.deepseek.com: нужен платный тариф, "
                "VPS или белый список прокси.",
        "proxy": "используется",
    }
    app, view, seg = _admin_view_at(world, ai_server.base)
    users, _topups = _ai_tab(world, seg, view)
    page = _ai_page(users)
    _button(view, "Проверить подключение").invoke()
    assert pump_until(world.root, lambda: "proxy" in
                      str(page.ai_ping_status.cget("text")), 6)
    text = str(page.ai_ping_status.cget("text"))
    assert "proxy" in text and "HTTP 403" in text
    assert "Прокси хостинга заблокировал" in text
    assert "Подсказка:" in text and "белый список" in text
    assert page.ai_ping_status.cget("fg") == icons.NEON["red"]
    assert not world.errors, world.errors

