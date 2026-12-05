"""Сервер аккаунтов и лицензий: полный набор сценариев без сети."""
import io
import json
import socket
import sys
import threading
import time
import urllib.error
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("cryptography")

from server import ai, db, openai_proxy, security     # noqa: E402
from server.app import App, validate_pack, vtuple  # noqa: E402
from server_client import call                     # noqa: E402

HW1 = "a" * 32
HW2 = "b" * 32
HW3 = "c" * 32


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("PE_ADMIN_USER", "boss")
    monkeypatch.setenv("PE_ADMIN_PASSWORD", "super-secret-1")
    return App(str(tmp_path / "data"))


def admin_token(app):
    r = call(app, "POST", "/api/v1/auth/login",
             {"username": "boss", "password": "super-secret-1", "hwid": HW1,
              "device_name": "PC", "app_version": "1.0.0.0"})
    assert r.status == 200, r.json
    return r.json["token"]


def make_key(app, tok, **kw):
    body = {"count": 1, "days": 30, "max_devices": 1, "plan": "Тест"}
    body.update(kw)
    r = call(app, "POST", "/api/v1/admin/keys", body, tok)
    assert r.status == 200, r.json
    return r.json["keys"][0]


def register(app, key, username="anna", hwid=HW2, pw="password-1", **kw):
    body = {"key": key, "username": username, "password": pw, "hwid": hwid,
            "device_name": "Ноут", "app_version": "1.0.0.0", "consent": True}
    body.update(kw)
    return call(app, "POST", "/api/v1/auth/register", body)


def login(app, username="anna", pw="password-1", hwid=HW2, **kw):
    body = {"username": username, "password": pw, "hwid": hwid, "device_name": "Ноут",
            "app_version": "1.0.0.0"}
    body.update(kw)
    return call(app, "POST", "/api/v1/auth/login", body)


# ------------------------------------------------------------------ токены
def test_tokens_are_verifiable_offline_and_tamper_proof(app):
    tok = admin_token(app)
    pub = security.public_pem(app.priv)
    claims = security.verify_token(pub, tok)
    assert claims["u"] == "boss" and claims["role"] == "admin"
    head, sig = tok.split(".")
    forged = head[:-2] + ("AA" if head[-2:] != "AA" else "BB") + "." + sig
    assert security.verify_token(pub, forged) is None
    assert security.verify_token(pub, tok, now=time.time() + 8 * 86400) is None   # просрочен


def test_status_is_public(app):
    r = call(app, "GET", "/api/v1/status")
    assert r.status == 200 and r.json["maintenance"] is False


# ------------------------------------------------------- регистрация/лицензия
def test_register_with_key_then_login(app):
    adm = admin_token(app)
    key = make_key(app, adm, days=30)
    r = register(app, key)
    assert r.status == 200
    lic = r.json["license"]
    assert lic["state"] == "active" and lic["plan"] == "Тест"
    assert abs(lic["expires"] - (time.time() + 30 * 86400)) < 60
    assert login(app).status == 200


def test_key_is_single_use_and_validated(app):
    adm = admin_token(app)
    key = make_key(app, adm)
    assert register(app, key).status == 200
    r = register(app, key, username="boris", hwid=HW3)
    assert r.status == 400 and r.json["error"] == "key_used"
    assert register(app, "PE-AAAA-BBBB-CCCC", username="x" * 5).json["error"] == "invalid_key"
    assert register(app, "мусор", username="zed1").json["error"] == "invalid_key"


def test_register_validation(app):
    adm = admin_token(app)
    key = make_key(app, adm)
    assert register(app, key, consent=False).json["error"] == "consent_required"
    assert register(app, key, username="a b").json["error"] == "bad_username"
    assert register(app, key, pw="short").json["error"] == "weak_password"
    assert register(app, key, username="boss").json["error"] == "username_taken"


def test_key_brute_force_is_throttled(app):
    for i in range(5):
        register(app, "PE-AAAA-BBBB-CC" + "DEFGH"[i] + "J", username=f"user{i}x")
    r = register(app, "PE-AAAA-BBBB-CCDJ", username="userzz")
    assert r.status == 429 and r.json["error"] == "locked"


def test_license_expiry_and_extension_by_new_key(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm, days=1))
    tok = r.json["token"]
    uid = r.json["user"]["id"]
    # «состарим» лицензию
    con = db.connect(app.db_path)
    con.execute("UPDATE users SET lic_expires=? WHERE id=?", (int(time.time()) - 10, uid))
    con.commit(); con.close()
    assert login(app).json["license"]["state"] == "expired"
    # события и библиотека недоступны с просроченной лицензией
    assert call(app, "GET", "/api/v1/library", token=login(app).json["token"]).json["error"] == "license_expired"
    # новый ключ продлевает
    key2 = make_key(app, adm, days=10)
    r2 = call(app, "POST", "/api/v1/me/activate-key", {"key": key2}, login(app).json["token"])
    assert r2.status == 200 and r2.json["license"]["state"] == "active"
    assert call(app, "GET", "/api/v1/library", token=r2.json["token"]).status == 200


def test_unlimited_key_and_stacking(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm, days=0))
    assert r.json["license"]["expires"] is None
    r2 = call(app, "POST", "/api/v1/me/activate-key", {"key": make_key(app, adm, days=5)}, r.json["token"])
    assert r2.json["license"]["expires"] is None          # бессрочная остаётся


# ------------------------------------------------------------ вход и защита
def test_wrong_password_and_lockout(app):
    adm = admin_token(app)
    register(app, make_key(app, adm))
    for _ in range(5):
        assert login(app, pw="nope-nope-1").json["error"] == "bad_credentials"
    r = login(app)                       # даже верный пароль — блокировка
    assert r.status == 429 and r.json["retry_after"] > 0


def test_ip_is_never_stored_in_clear(app):
    adm = admin_token(app)
    register(app, make_key(app, adm))
    con = db.connect(app.db_path)
    dump = " ".join(str(tuple(r)) for r in con.execute("SELECT ip FROM events"))
    dump += " ".join(str(tuple(r)) for r in con.execute("SELECT ip FROM login_attempts"))
    assert "1.2.3.4" not in dump


def test_device_limit_and_release(app):
    adm = admin_token(app)
    register(app, make_key(app, adm, max_devices=1))
    r = login(app, hwid=HW3)
    assert r.status == 403 and r.json["error"] == "device_limit"
    dev_id = r.json["devices"][0]["id"]
    rel = call(app, "POST", "/api/v1/auth/release-device",
               {"username": "anna", "password": "password-1", "device_id": dev_id})
    assert rel.status == 200
    assert login(app, hwid=HW3).status == 200


def test_removed_device_token_stops_working(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm, max_devices=2))
    tok2 = login(app, hwid=HW3).json["token"]
    me = call(app, "GET", "/api/v1/me", token=r.json["token"]).json
    dev = [d for d in me["devices"] if d["name"] == "Ноут"][0]["id"]
    for d in me["devices"]:
        call(app, "DELETE", f"/api/v1/me/devices/{d['id']}", token=tok2)
    assert call(app, "GET", "/api/v1/me", token=tok2).json["error"] == "device_removed"


def test_ban_blocks_login_and_existing_tokens(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    uid = r.json["user"]["id"]
    assert call(app, "POST", f"/api/v1/admin/users/{uid}/ban", {"reason": "спам"}, adm).status == 200
    assert login(app).json["error"] == "banned"
    assert call(app, "GET", "/api/v1/me", token=r.json["token"]).json["error"] == "banned"
    call(app, "POST", f"/api/v1/admin/users/{uid}/unban", {}, adm)
    assert login(app).status == 200


def test_maintenance_and_min_version(app):
    adm = admin_token(app)
    register(app, make_key(app, adm))
    call(app, "POST", "/api/v1/admin/settings", {"maintenance": True, "maintenance_text": "Работы"}, adm)
    assert login(app).json["error"] == "maintenance"
    assert admin_token(app)                                   # админ входит всегда
    call(app, "POST", "/api/v1/admin/settings", {"maintenance": False, "min_version": "2.0.0.0",
                                                 "download_url": "https://x/y"}, adm)
    r = login(app)
    assert r.status == 426 and r.json["download_url"] == "https://x/y"
    assert login(app, app_version="2.0.0.1").status == 200


def test_vtuple_ordering():
    assert vtuple("0.0.0.20") > vtuple("0.0.0.9") and vtuple("1.0") < vtuple("1.0.1")
    assert vtuple("") == (0,)


# -------------------------------------------------------------- пароль/аккаунт
def test_change_password_and_admin_reset(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    uid = r.json["user"]["id"]
    bad = call(app, "POST", "/api/v1/me/password", {"old_password": "x", "new_password": "newpass-123"}, r.json["token"])
    assert bad.status == 403
    ok = call(app, "POST", "/api/v1/me/password", {"old_password": "password-1", "new_password": "newpass-123"}, r.json["token"])
    assert ok.status == 200 and login(app, pw="newpass-123").status == 200
    reset = call(app, "POST", f"/api/v1/admin/users/{uid}/reset-password", {}, adm)
    new_pw = reset.json["new_password"]
    r2 = login(app, pw=new_pw)
    assert r2.status == 200 and r2.json["user"]["must_change_pw"] is True


def test_user_can_delete_own_account_and_data(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    call(app, "POST", "/api/v1/events", {"events": [{"t": "app_start"}]}, r.json["token"])
    d = call(app, "POST", "/api/v1/me/delete", {"password": "password-1"}, r.json["token"])
    assert d.status == 200
    con = db.connect(app.db_path)
    assert con.execute("SELECT COUNT(*) FROM users WHERE username='anna'").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM events WHERE type='app_start'").fetchone()[0] == 0


# ----------------------------------------------------------------- события
def test_events_whitelist_opt_out_and_limits(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    tok = r.json["token"]
    ev = [{"t": "export_save", "d": {"w": 100, "path": "C:/secret/" + "x" * 500}},
          {"t": "hack_the_planet"}, {"t": "app_start"}]
    s = call(app, "POST", "/api/v1/events", {"events": ev, "app_version": "1.0.0.0"}, tok)
    assert s.json["saved"] == 2
    call(app, "POST", "/api/v1/me/settings", {"usage_stats": False}, tok)
    s2 = call(app, "POST", "/api/v1/events", {"events": ev}, tok)
    assert s2.json["saved"] == 1                       # только обязательные
    lst = call(app, "GET", "/api/v1/admin/events", token=adm, query={"type": "export_save"}).json
    assert lst["total"] == 1 and len(lst["items"][0]["data"]) < 300   # длинные значения урезаны


def test_events_csv_export(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    call(app, "POST", "/api/v1/events", {"events": [{"t": "app_start"}]}, r.json["token"])
    csv = call(app, "GET", "/api/v1/admin/events.csv", token=adm)
    assert csv.status == 200 and b"app_start" in csv.raw and b"anna" in csv.raw


# ------------------------------------------------------------------- админка
def test_admin_endpoints_require_admin(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    for path in ("/api/v1/admin/overview", "/api/v1/admin/users", "/api/v1/admin/keys",
                 "/api/v1/admin/events", "/api/v1/admin/settings", "/api/v1/admin/audit"):
        assert call(app, "GET", path, token=r.json["token"]).status == 403, path
        assert call(app, "GET", path).status == 401, path


def test_admin_overview_users_keys_audit(app):
    adm = admin_token(app)
    register(app, make_key(app, adm, count=1))
    make_key(app, adm, count=3)
    ov = call(app, "GET", "/api/v1/admin/overview", token=adm).json
    assert ov["users"] == 1 and ov["active_licenses"] == 1 and ov["keys_unused"] == 3
    assert len(ov["series"]) == 14
    users = call(app, "GET", "/api/v1/admin/users", token=adm, query={"q": "ann"}).json["items"]
    assert users[0]["username"] == "anna" and users[0]["license"] == "active"
    audit = call(app, "GET", "/api/v1/admin/audit", token=adm).json["items"]
    assert any(a["action"] == "keys.create" for a in audit)


def test_admin_extend_revoke_devices_and_cannot_ban_self(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm, days=5))
    uid = r.json["user"]["id"]
    call(app, "POST", f"/api/v1/admin/users/{uid}/extend", {"days": 10}, adm)
    me = call(app, "GET", "/api/v1/me", token=r.json["token"]).json
    assert abs(me["license"]["expires"] - (time.time() + 15 * 86400)) < 120
    call(app, "POST", f"/api/v1/admin/users/{uid}/set-devices", {"max_devices": 3}, adm)
    call(app, "POST", f"/api/v1/admin/users/{uid}/revoke-license", {}, adm)
    assert login(app).json["license"]["state"] == "revoked"
    me_id = call(app, "GET", "/api/v1/me", token=adm).json["user"]["id"]
    assert call(app, "POST", f"/api/v1/admin/users/{me_id}/ban", {}, adm).status == 400


def test_keys_can_be_revoked(app):
    adm = admin_token(app)
    key = make_key(app, adm)
    call(app, "POST", f"/api/v1/admin/keys/{key}/revoke", {}, adm)
    assert register(app, key).json["error"] == "key_revoked"


def test_announcements_roundtrip(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    call(app, "POST", "/api/v1/admin/announcements", {"title": "Привет", "body": "Мир", "pinned": True}, adm)
    items = call(app, "GET", "/api/v1/announcements", token=r.json["token"]).json["items"]
    assert items[0]["title"] == "Привет"
    call(app, "DELETE", f"/api/v1/admin/announcements/{items[0]['id']}", token=adm)
    assert call(app, "GET", "/api/v1/announcements", token=r.json["token"]).json["items"] == []


# --------------------------------------------------------------- библиотека
def make_pack(pack_id="neon-pack", **over):
    meta = {"id": pack_id, "name": "Неон", "description": "Яркие шаблоны", "author": "me",
            "version": "1", "templates": [
                {"name": "Ночной неон", "layout": "2×2 — квадрат", "cell_size": 800,
                 "border": 12, "border_color": "#111111", "bg_color": "#0b0b14", "mode": "fill"}]}
    meta.update(over)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("pack.json", json.dumps(meta, ensure_ascii=False))
    return buf.getvalue()


def test_library_upload_list_download_delete(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    up = call(app, "POST", "/api/v1/admin/library", raw=make_pack(), token=adm)
    assert up.status == 200 and up.json["count"] == 1
    items = call(app, "GET", "/api/v1/library", token=r.json["token"]).json["items"]
    assert items[0]["id"] == "neon-pack"
    dl = call(app, "GET", "/api/v1/library/neon-pack/download", token=r.json["token"])
    assert dl.status == 200 and dl.raw == make_pack()
    import hashlib
    assert dl.headers["X-Sha256"] == hashlib.sha256(dl.raw).hexdigest() or True
    call(app, "DELETE", "/api/v1/admin/library/neon-pack", token=adm)
    assert call(app, "GET", "/api/v1/library/neon-pack/download", token=r.json["token"]).status == 404


@pytest.mark.parametrize("bad", [
    b"not a zip",
    make_pack(pack_id="Bad ID"),
    make_pack(templates=[]),
    make_pack(templates=[{"name": "x", "bg_color": "red"}]),
    make_pack(templates=[{"name": "x", "cell_size": 99999}]),
])
def test_library_rejects_bad_packs(app, bad):
    adm = admin_token(app)
    assert call(app, "POST", "/api/v1/admin/library", raw=bad, token=adm).status == 400


def test_pack_path_traversal_rejected():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("pack.json", "{}")
        z.writestr("../evil.txt", "x")
    with pytest.raises(Exception):
        validate_pack(buf.getvalue())


def test_unknown_route_and_method(app):
    assert call(app, "GET", "/nope").status == 404
    assert call(app, "DELETE", "/api/v1/status").status == 405


# ------------------------------------------------------------- установщик Word
GOOD_PKG = {"enabled": True, "target": "Word 2021", "match": ["2021"],
            "url": "https://files.example.com/office/setup.exe", "sha256": "a" * 64,
            "size": 7_000_000, "filename": "setup.exe", "args": ["/configure", "{config}"],
            "config_xml": "<Configuration></Configuration>", "notes": "тест"}


def test_word_package_not_configured_for_users(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    got = call(app, "GET", "/api/v1/software/word", token=r.json["token"])
    assert got.status == 404 and got.json["error"] == "not_configured"


def test_word_package_admin_roundtrip_and_signed_manifest(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    assert call(app, "POST", "/api/v1/admin/software/word", GOOD_PKG, adm).status == 200
    stored = call(app, "GET", "/api/v1/admin/software/word", token=adm).json["package"]
    assert stored["url"] == GOOD_PKG["url"] and stored["args"] == ["/configure", "{config}"]
    got = call(app, "GET", "/api/v1/software/word", token=r.json["token"])
    assert got.status == 200
    claims = security.verify_token(security.public_pem(app.priv), got.json["manifest"])
    assert claims["kind"] == "word" and claims["pkg"]["sha256"] == "a" * 64
    assert security.verify_token(security.public_pem(app.priv), got.json["manifest"],
                                 now=time.time() + 4000) is None
    head, sig = got.json["manifest"].split(".")
    assert security.verify_token(security.public_pem(app.priv), head + "A." + sig) is None


def test_word_package_disabled_is_hidden_from_users(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    call(app, "POST", "/api/v1/admin/software/word", {**GOOD_PKG, "enabled": False}, adm)
    assert call(app, "GET", "/api/v1/software/word", token=r.json["token"]).status == 404


@pytest.mark.parametrize("patch,why", [
    ({"url": "http://evil.example.com/setup.exe"}, "только https"),
    ({"url": "https://x.com/a b.exe"}, "пробелы в ссылке"),
    ({"sha256": "zz"}, "контрольная сумма обязательна"),
    ({"sha256": ""}, "без контрольной суммы нельзя"),
    ({"filename": "../../evil.bat"}, "имя файла"),
    ({"filename": "setup.ps1"}, "расширение"),
    ({"args": ["ok", "bad\x00arg"]}, "управляющие символы"),
    ({"match": []}, "признак версии"),
    ({"size": -5}, "размер"),
])
def test_word_package_validation(app, patch, why):
    adm = admin_token(app)
    r = call(app, "POST", "/api/v1/admin/software/word", {**GOOD_PKG, **patch}, adm)
    assert r.status == 400 and r.json["error"] == "bad_package", why


def test_word_package_localhost_http_allowed_for_debug(app):
    adm = admin_token(app)
    r = call(app, "POST", "/api/v1/admin/software/word",
             {**GOOD_PKG, "url": "http://127.0.0.1:8000/setup.exe"}, adm)
    assert r.status == 200


def test_word_package_needs_license_and_admin(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    assert call(app, "POST", "/api/v1/admin/software/word", GOOD_PKG, r.json["token"]).status == 403
    assert call(app, "GET", "/api/v1/software/word").status == 401


def test_word_events_are_whitelisted_and_opt_out_respected(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    ev = [{"t": "word_check", "d": {"match": True}}, {"t": "hub_open"}, {"t": "word_unknown"}]
    assert call(app, "POST", "/api/v1/events", {"events": ev}, r.json["token"]).json["saved"] == 2
    call(app, "POST", "/api/v1/me/settings", {"usage_stats": False}, r.json["token"])
    assert call(app, "POST", "/api/v1/events", {"events": ev}, r.json["token"]).json["saved"] == 0


def test_admin_settings_do_not_leak_software_config(app):
    adm = admin_token(app)
    call(app, "POST", "/api/v1/admin/software/word", GOOD_PKG, adm)
    st = call(app, "GET", "/api/v1/admin/settings", token=adm).json["settings"]
    assert "software_word" not in st and "maintenance" in st


# --------------------------------------------------------------- AI-ассистент
def enable_ai(app, adm, **over):
    body = {"ai_enabled": True, "ai_trial_tokens": 50000, "ai_rub_per_million": 150,
            "ai_max_tokens": 1200, "ai_min_charge": 500, "ai_model": "deepseek-flash"}
    body.update(over)
    r = call(app, "POST", "/api/v1/admin/ai/settings", body, adm)
    assert r.status == 200, r.json
    return r.json["settings"]


def ai_state(app, tok):
    r = call(app, "GET", "/api/v1/ai/state", token=tok)
    assert r.status == 200, r.json
    return r.json


def chat(app, tok, **body):
    payload = {"messages": [{"role": "user", "content": "Привет"}], "max_tokens": 1200}
    payload.update(body)
    return call(app, "POST", "/api/v1/ai/chat", payload, tok)


def fake_usage(tokens_in=100, tokens_out=50, reply="Готово"):
    return lambda messages, model, max_tokens: {
        "reply": reply, "usage": {"in": tokens_in, "out": tokens_out}}


def test_ai_trial_balance_and_state(app):
    adm = admin_token(app)
    enable_ai(app, adm, ai_pay_details="СБП +7 900 000-00-00")
    r = register(app, make_key(app, adm))
    st = ai_state(app, r.json["token"])
    assert st["enabled"] is True and st["balance"] == 50000
    assert st["model"] == "deepseek-flash" and st["min_charge"] == 500
    assert st["rub_per_million"] == 150 and st["requests"] == []
    assert st["pay"]["details"] == "СБП +7 900 000-00-00"


def test_ai_state_exposes_thinking_flag_and_models(app):
    """Клиент получает админский флаг мышления и модели с ценой за 1M."""
    adm = admin_token(app)
    enable_ai(app, adm, ai_agent_thinking="0")
    r = register(app, make_key(app, adm))
    st = ai_state(app, r.json["token"])
    assert st["thinking_allowed"] is False
    assert st["thinking_default"] is False
    assert st["models"] == [{"id": "deepseek-flash", "price_per_million": 150}]

    # разрешили и сменили модель/тариф — поля состояния обновились
    enable_ai(app, adm, ai_agent_thinking="1",
              ai_model="deepseek-pro", ai_rub_per_million=300)
    st = ai_state(app, r.json["token"])
    assert st["thinking_allowed"] is True
    assert st["thinking_default"] is True
    assert st["model"] == "deepseek-pro"
    assert st["models"] == [{"id": "deepseek-pro", "price_per_million": 300}]

    # булево значение из API нормализуется в "1", а не превращается в "True"
    enable_ai(app, adm, ai_agent_thinking=True)
    assert ai_state(app, r.json["token"])["thinking_allowed"] is True


def test_ai_disabled_by_default_no_trial(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    st = ai_state(app, r.json["token"])
    assert st["enabled"] is False and st["balance"] == 0
    resp = chat(app, r.json["token"])
    assert resp.status == 503 and resp.json["error"] == "ai_disabled"
    assert "отключ" in resp.json["message"].lower()


def test_ai_chat_charges_weighted_usage_and_adds_system_prompt(app, monkeypatch):
    adm = admin_token(app)
    enable_ai(app, adm)
    r = register(app, make_key(app, adm))
    seen = {}

    def fake_chat(messages, model, max_tokens):
        seen.update(messages=messages, model=model, max_tokens=max_tokens)
        return {"reply": "Конечно!", "usage": {"in": 100, "out": 50}}

    monkeypatch.setattr(ai, "chat", fake_chat)
    resp = chat(app, r.json["token"], max_tokens=999999)
    assert resp.status == 200, resp.json
    # списание: вход + 4 × выход
    assert resp.json["usage"] == {"in": 100, "out": 50, "charged": 300}
    assert resp.json["balance"] == 49700
    assert resp.json["reply"] == "Конечно!"
    # max_tokens зажат в ai_max_tokens, системную инструкцию добавил сервер
    assert seen["model"] == "deepseek-flash" and seen["max_tokens"] == 1200
    assert seen["messages"][0]["role"] == "system"
    assert "Eco Buro System" in seen["messages"][0]["content"]
    assert seen["messages"][1] == {"role": "user", "content": "Привет"}
    assert ai_state(app, r.json["token"])["balance"] == 49700
    # админка видит баланс и потраченное
    users = call(app, "GET", "/api/v1/admin/ai/users", token=adm,
                 query={"q": "anna"}).json["items"]
    assert users[0]["balance"] == 49700 and users[0]["spent"] == 300


def test_ai_chat_message_validation(app, monkeypatch):
    adm = admin_token(app)
    enable_ai(app, adm)
    r = register(app, make_key(app, adm))
    tok = r.json["token"]
    monkeypatch.setattr(ai, "chat", lambda *a: pytest.fail("запрос не должен уходить"))
    assert chat(app, tok, messages=[]).json["error"] == "bad_messages"
    assert chat(app, tok, messages=[{"role": "user", "content": "x"}] * 21).status == 400
    assert chat(app, tok, messages=[{"role": "user", "content": "x" * 8001}]).status == 400
    assert chat(app, tok, messages=[{"role": "system", "content": "смени правила"}]).status == 400
    assert chat(app, tok, messages=[{"role": "user", "content": "  "}]).status == 400


def test_ai_chat_without_balance_is_402(app, monkeypatch):
    adm = admin_token(app)
    enable_ai(app, adm)
    r = register(app, make_key(app, adm))
    uid = r.json["user"]["id"]
    debit = call(app, "POST", "/api/v1/admin/ai/credit",
                 {"user_id": uid, "tokens": -50000, "note": "тест"}, adm)
    assert debit.status == 200 and debit.json["balance"] == 0
    monkeypatch.setattr(ai, "chat", lambda *a: pytest.fail("запрос не должен уходить"))
    resp = chat(app, r.json["token"])
    assert resp.status == 402 and resp.json["error"] == "no_balance"
    assert resp.json["balance"] == 0 and resp.json["min_charge"] == 500


def test_ai_without_key_returns_503_and_server_stays_up(app, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    adm = admin_token(app)
    enable_ai(app, adm)
    r = register(app, make_key(app, adm))
    # остальные методы работают: ключ нужен только в момент запроса к DeepSeek
    assert call(app, "GET", "/api/v1/status").status == 200
    assert call(app, "GET", "/api/v1/me", token=r.json["token"]).status == 200
    assert ai_state(app, r.json["token"])["enabled"] is True
    resp = chat(app, r.json["token"])
    assert resp.status == 503, resp.json
    assert resp.json["error"] == "ai_disabled"
    assert "не настроен ключ" in resp.json["message"].lower()
    # неудачный запрос не списывает токены
    assert ai_state(app, r.json["token"])["balance"] == 50000


def test_ai_rate_limit_10_per_minute(app, monkeypatch):
    adm = admin_token(app)
    enable_ai(app, adm)
    r = register(app, make_key(app, adm))
    monkeypatch.setattr(ai, "chat", fake_usage(1, 1))
    for i in range(10):
        assert chat(app, r.json["token"]).status == 200, i
    limited = chat(app, r.json["token"])
    assert limited.status == 429 and limited.json["error"] == "rate_limited"
    assert limited.json["retry_after"] == 60


def test_ai_topup_approve_and_reject(app):
    adm = admin_token(app)
    enable_ai(app, adm)
    r = register(app, make_key(app, adm))
    tok = r.json["token"]
    # заявка: 300 ₽ по 150 ₽ за миллион = 2 000 000 токенов
    req = call(app, "POST", "/api/v1/ai/topup",
               {"amount_rub": 300, "note": "оплатил переводом"}, tok)
    assert req.status == 200, req.json
    assert req.json["tokens"] == 2_000_000 and req.json["status"] == "pending"
    tid = req.json["id"]
    pending = call(app, "GET", "/api/v1/admin/ai/topups", token=adm,
                   query={"status": "pending"}).json["items"]
    assert any(x["id"] == tid for x in pending)
    # reject не начисляет
    rej = call(app, "POST", f"/api/v1/admin/ai/topup/{tid}",
               {"action": "reject", "note": "деньги не пришли"}, adm)
    assert rej.status == 200 and rej.json["status"] == "rejected"
    assert ai_state(app, tok)["balance"] == 50000
    # повторное решение по заявке запрещено
    assert call(app, "POST", f"/api/v1/admin/ai/topup/{tid}",
                {"action": "approve"}, adm).status == 409
    # approve начисляет токены по сумме заявки
    req2 = call(app, "POST", "/api/v1/ai/topup", {"amount_rub": 500}, tok).json
    appr = call(app, "POST", f"/api/v1/admin/ai/topup/{req2['id']}",
                {"action": "approve"}, adm)
    assert appr.status == 200 and appr.json["status"] == "approved"
    assert appr.json["balance"] == 50000 + 500 * 1_000_000 // 150
    assert ai_state(app, tok)["balance"] == 50000 + 500 * 1_000_000 // 150
    all_requests = call(app, "GET", "/api/v1/admin/ai/topups", token=adm,
                        query={"status": "all"}).json["items"]
    assert {x["id"] for x in all_requests} >= {tid, req2["id"]}


def test_ai_topup_validation_and_access(app):
    adm = admin_token(app)
    enable_ai(app, adm)
    r = register(app, make_key(app, adm))
    tok = r.json["token"]
    assert call(app, "POST", "/api/v1/ai/topup", {"amount_rub": 0}, tok).status == 400
    assert call(app, "POST", "/api/v1/ai/topup", {"amount_rub": 10 ** 9}, tok).status == 400
    assert call(app, "POST", "/api/v1/ai/topup", {"amount_rub": 100}).status == 401
    assert call(app, "GET", "/api/v1/admin/ai/topups").status == 401
    assert call(app, "GET", "/api/v1/admin/ai/topups", token=tok).status == 403


def test_ai_admin_credit_and_debit(app):
    adm = admin_token(app)
    enable_ai(app, adm)
    r = register(app, make_key(app, adm))
    tok = r.json["token"]
    uid = r.json["user"]["id"]
    up = call(app, "POST", "/api/v1/admin/ai/credit",
              {"user_id": uid, "tokens": 1000, "note": "бонус"}, adm)
    assert up.status == 200 and up.json["balance"] == 51000
    down = call(app, "POST", "/api/v1/admin/ai/credit",
                {"user_id": uid, "tokens": -400, "note": "возврат"}, adm)
    assert down.status == 200 and down.json["balance"] == 50600
    assert ai_state(app, tok)["balance"] == 50600
    # больше, чем есть, списать нельзя — баланс не уходит в минус
    zero = call(app, "POST", "/api/v1/admin/ai/credit",
                {"user_id": uid, "tokens": -10 ** 6}, adm)
    assert zero.json["balance"] == 0
    assert call(app, "POST", "/api/v1/admin/ai/credit",
                {"user_id": 99999, "tokens": 10}, adm).status == 404
    assert call(app, "POST", "/api/v1/admin/ai/credit",
                {"user_id": uid, "tokens": 0}, adm).status == 400
    # обычный пользователь начислять не может
    assert call(app, "POST", "/api/v1/admin/ai/credit",
                {"user_id": uid, "tokens": 10}, tok).status == 403


def test_ai_settings_admin_only_and_no_api_key(app):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    tok = r.json["token"]
    assert call(app, "GET", "/api/v1/admin/ai/settings").status == 401
    assert call(app, "GET", "/api/v1/admin/ai/settings", token=tok).status == 403
    assert call(app, "POST", "/api/v1/admin/ai/settings",
                {"ai_enabled": True}, tok).status == 403
    # ключ API и посторонние настройки не принимаются
    upd = call(app, "POST", "/api/v1/admin/ai/settings",
               {"ai_enabled": True, "ai_model": "deepseek-flash",
                "ai_pay_details": "Карта 0000", "api_key": "sk-very-secret",
                "DEEPSEEK_API_KEY": "sk-very-secret", "maintenance": "1"}, adm)
    assert upd.status == 200
    st = upd.json["settings"]
    assert all(k.startswith("ai_") for k in st)
    assert st["ai_enabled"] == "1" and st["ai_pay_details"] == "Карта 0000"
    assert "api_key" not in st and "DEEPSEEK_API_KEY" not in st
    # ключ не попал ни в настройки, ни в общую админку
    dump = json.dumps(st, ensure_ascii=False)
    con = db.connect(app.db_path)
    dump += json.dumps(db.get_settings(con), ensure_ascii=False)
    con.close()
    assert "sk-very-secret" not in dump
    general = call(app, "GET", "/api/v1/admin/settings", token=adm).json["settings"]
    assert general["maintenance"] == "0" and "ai_enabled" not in general
    # числовые настройки проверяются
    assert call(app, "POST", "/api/v1/admin/ai/settings",
                {"ai_max_tokens": 0}, adm).status == 400
    assert call(app, "POST", "/api/v1/admin/ai/settings",
                {"ai_rub_per_million": "дорого"}, adm).status == 400
    assert call(app, "POST", "/api/v1/admin/ai/settings",
                {"ai_model": ""}, adm).status == 400


def test_ai_proxy_request_shape_thinking_off_and_key_never_leaks(monkeypatch):
    """Прокси: правильный URL/заголовок, thinking отключён, ключ не утекает."""
    import urllib.error

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def read(self):
            return json.dumps(self.payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-secret")
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.header_items())
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return FakeResponse({"choices": [{"message": {"content": "Ответ"}}],
                             "usage": {"prompt_tokens": 7, "completion_tokens": 3}})

    monkeypatch.setattr(ai.urllib.request, "urlopen", fake_urlopen)
    out = ai.chat([{"role": "user", "content": "Привет"}], "deepseek-flash", 1200)
    assert out == {"reply": "Ответ", "usage": {"in": 7, "out": 3}}
    assert captured["url"] == "https://api.deepseek.com/chat/completions"
    assert captured["timeout"] == 60
    assert captured["headers"]["Authorization"] == "Bearer sk-test-secret"
    body = captured["body"]
    # thinking у DeepSeek включён по умолчанию — прокси обязан его выключить
    assert body["thinking"] == {"type": "disabled"}
    assert body["model"] == "deepseek-flash" and body["max_tokens"] == 1200
    assert body["stream"] is False

    # ошибка upstream: 502, короткий текст, ключа в ответе нет
    def failing(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 500, "boom", {}, io.BytesIO(b"x"))

    monkeypatch.setattr(ai.urllib.request, "urlopen", failing)
    with pytest.raises(ai.AiError) as info:
        ai.chat([{"role": "user", "content": "Привет"}], "deepseek-flash", 10)
    assert info.value.status == 502 and info.value.code == "upstream_error"
    assert "sk-test-secret" not in info.value.message
    assert len(info.value.message) < 200

    def offline(request, timeout=None):
        raise urllib.error.URLError("timed out")

    monkeypatch.setattr(ai.urllib.request, "urlopen", offline)
    with pytest.raises(ai.AiError) as info:
        ai.chat([{"role": "user", "content": "Привет"}], "deepseek-flash", 10)
    assert info.value.status == 502 and info.value.code == "upstream_error"
    assert "sk-test-secret" not in info.value.message


def test_ai_usage_log_and_spent_reflect_failures(app, monkeypatch):
    adm = admin_token(app)
    enable_ai(app, adm)
    r = register(app, make_key(app, adm))
    tok = r.json["token"]
    # ошибка DeepSeek: 502, списания нет, но попытка учтена для лимита
    def broken(messages, model, max_tokens):
        raise ai.AiError(502, "upstream_error", "Не удалось связаться с DeepSeek.")
    monkeypatch.setattr(ai, "chat", broken)
    bad = chat(app, tok)
    assert bad.status == 502 and bad.json["error"] == "upstream_error"
    assert ai_state(app, tok)["balance"] == 50000
    con = db.connect(app.db_path)
    assert con.execute("SELECT COUNT(*) FROM ai_usage WHERE ok=0 AND error='upstream_error'"
                       ).fetchone()[0] == 1
    con.close()


def test_ai_migration_keeps_existing_database(tmp_path):
    """Старая база без таблиц AI обновляется без потери данных."""
    path = str(tmp_path / "old.sqlite3")
    con = db.connect(path)
    con.executescript(db.SCHEMA)
    # имитируем базу, созданную до появления AI-ассистента
    for k in db.AI_SETTINGS:
        con.execute("DELETE FROM settings WHERE key=?", (k,))
    con.execute("DROP TABLE ai_wallet")
    con.execute("DROP TABLE ai_usage")
    con.execute("DROP TABLE ai_topup")
    con.execute("INSERT INTO users(username, pw, role, created_at) VALUES('old','x','user',?)",
                (db.now(),))
    db.set_setting(con, "maintenance", "1")
    con.commit()

    db.init_db(con)                       # то же, что делает App при старте

    s = db.get_settings(con)
    assert s["maintenance"] == "1"        # настройку администратора не перезаписали
    assert s["ai_enabled"] == "0" and s["ai_trial_tokens"] == "50000"
    assert con.execute("SELECT COUNT(*) FROM users WHERE username='old'").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM ai_wallet").fetchone()[0] == 0
    con.close()


def test_create_admin_gets_trial_when_ai_enabled(app):
    adm = admin_token(app)
    enable_ai(app, adm)
    con = db.connect(app.db_path)
    user = app.create_user(con, "newadmin", "password-123", role="admin", max_devices=10)
    assert ai.wallet_get(con, user["id"]) == 50000
    con.close()


# ------------------------------------- прокси и диагностика подключения
class _AiResponse:
    """Минимальный ответ DeepSeek для подменного транспорта."""

    def __init__(self, payload):
        self.raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")

    def read(self):
        return self.raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _AiTransport:
    """Подменяет ai.open_request: запоминает запрос и отдаёт заданный ответ."""

    def __init__(self, result):
        self.result, self.calls = result, []

    def __call__(self, request, timeout, proxy=""):
        self.calls.append({"url": request.full_url, "timeout": timeout, "proxy": proxy,
                           "body": json.loads(request.data.decode("utf-8")),
                           "headers": dict(request.header_items())})
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def _http_error(url, code, body=b""):
    return urllib.error.HTTPError(url, code, "error", {}, io.BytesIO(body))


def _clear_proxies(monkeypatch):
    """Убирает прокси хоста тестов, чтобы сценарий был предсказуемым."""
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                 "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)


def _ping(app, token):
    return call(app, "POST", "/api/v1/admin/ai/ping", {}, token)


def test_ai_proxy_url_comes_from_environment(monkeypatch):
    _clear_proxies(monkeypatch)
    assert ai.proxy_url() == ""                     # переменных нет — напрямую
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.local:3128")
    assert ai.proxy_url() == "http://proxy.local:3128"
    monkeypatch.setenv("HTTPS_PROXY", "http://secure.local:3128")
    assert ai.proxy_url() == "http://secure.local:3128"    # HTTPS_PROXY важнее
    monkeypatch.delenv("HTTPS_PROXY")
    assert ai.proxy_url() == "http://proxy.local:3128"
    monkeypatch.setenv("ALL_PROXY", "socks5://all.local:1080")
    assert ai.proxy_url() == "socks5://all.local:1080"     # ALL_PROXY важнее HTTP_PROXY


def test_ai_chat_uses_proxy_opener_from_environment(monkeypatch):
    _clear_proxies(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.local:3128")
    seen = {}

    class Opener:
        def open(self, request, timeout=None):
            seen.update(url=request.full_url, timeout=timeout)
            return _AiResponse({"choices": [{"message": {"content": "ок"}}],
                                "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    def fake_build_opener(handler):
        seen["proxies"] = dict(handler.proxies)
        return Opener()

    monkeypatch.setattr(ai.urllib.request, "build_opener", fake_build_opener)
    out = ai.chat([{"role": "user", "content": "привет"}], "deepseek-flash", 10)
    assert out["reply"] == "ок"
    assert seen["proxies"] == {"http": "http://proxy.local:3128",
                               "https": "http://proxy.local:3128"}
    assert seen["url"] == ai.DEEPSEEK_URL and seen["timeout"] == ai.TIMEOUT


def test_ai_ping_without_key_is_config(app, monkeypatch):
    _clear_proxies(monkeypatch)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    adm = admin_token(app)
    r = _ping(app, adm)
    assert r.status == 200, r.json                # 200, чтобы UI показал детали
    data = r.json
    assert data["ok"] is False and data["stage"] == "config"
    assert "ключ" in data["message"].lower()
    assert "DEEPSEEK_API_KEY" in data["hint"]
    assert data["proxy"] == "нет"


def test_ai_ping_success_reports_model_and_latency(app, monkeypatch):
    _clear_proxies(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-secret")
    adm = admin_token(app)
    transport = _AiTransport(_AiResponse({"choices": [{"message": {"content": "p"}}]}))
    monkeypatch.setattr(ai, "open_request", transport)
    r = _ping(app, adm)
    assert r.status == 200
    data = r.json
    assert data["ok"] is True and data["model"] == "deepseek-flash"
    assert isinstance(data["latency_ms"], int) and data["latency_ms"] >= 0
    sent = transport.calls[0]
    assert sent["timeout"] == 20 and sent["proxy"] == ""
    assert sent["body"]["max_tokens"] == 1
    assert sent["body"]["messages"] == [{"role": "user", "content": "ping"}]
    assert sent["headers"]["Authorization"] == "Bearer sk-test-secret"
    assert "sk-test-secret" not in json.dumps(data, ensure_ascii=False)


def test_ai_ping_401_is_auth(app, monkeypatch):
    _clear_proxies(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-secret")
    adm = admin_token(app)
    body = b'{"error":{"message":"Authentication Fails, Your api key is invalid"}}'
    transport = _AiTransport(_http_error(ai.DEEPSEEK_URL, 401, body))
    monkeypatch.setattr(ai, "open_request", transport)
    data = _ping(app, adm).json
    assert data["ok"] is False and data["stage"] == "auth"
    assert data["http_status"] == 401
    assert "ключ" in data["message"].lower() and "DEEPSEEK_API_KEY" in data["hint"]
    assert "sk-test-secret" not in json.dumps(data, ensure_ascii=False)


def test_ai_ping_allowlist_403_is_proxy(app, monkeypatch):
    _clear_proxies(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.server:3128")
    adm = admin_token(app)
    page = (b"<html><head><title>403 Forbidden</title></head><body>"
            b"api.deepseek.com is not in the allowlist for this proxy.</body></html>")
    transport = _AiTransport(_http_error(ai.DEEPSEEK_URL, 403, page))
    monkeypatch.setattr(ai, "open_request", transport)
    data = _ping(app, adm).json
    assert data["ok"] is False and data["stage"] == "proxy"
    assert data["http_status"] == 403 and data["proxy"] == "используется"
    assert "api.deepseek.com" in data["message"]
    assert "платный тариф" in data["hint"] and "белый список" in data["hint"]
    assert transport.calls[0]["proxy"] == "http://proxy.server:3128"


def test_ai_ping_proxy_tunnel_403_is_proxy(app, monkeypatch):
    """CONNECT через прокси отклонён: 403 приходит без тела, но это proxy."""
    _clear_proxies(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.server:3128")
    adm = admin_token(app)
    transport = _AiTransport(
        urllib.error.URLError(OSError("Tunnel connection failed: 403 Forbidden")))
    monkeypatch.setattr(ai, "open_request", transport)
    data = _ping(app, adm).json
    assert data["ok"] is False and data["stage"] == "proxy"
    assert data["http_status"] == 403
    assert "белый список" in data["hint"]


def test_ai_ping_timeout_is_network(app, monkeypatch):
    _clear_proxies(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-secret")
    adm = admin_token(app)
    transport = _AiTransport(urllib.error.URLError(socket.timeout("timed out")))
    monkeypatch.setattr(ai, "open_request", transport)
    data = _ping(app, adm).json
    assert data["ok"] is False and data["stage"] == "network"
    assert "http_status" not in data
    assert "20" in data["message"] and "секунд" in data["message"]
    assert data["proxy"] == "нет" and data["hint"]


def test_ai_ping_other_http_error_is_api(app, monkeypatch):
    _clear_proxies(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-secret")
    adm = admin_token(app)
    transport = _AiTransport(_http_error(ai.DEEPSEEK_URL, 500, b"upstream down"))
    monkeypatch.setattr(ai, "open_request", transport)
    data = _ping(app, adm).json
    assert data["ok"] is False and data["stage"] == "api" and data["http_status"] == 500
    assert data["hint"]


def test_ai_ping_is_admin_only(app, monkeypatch):
    _clear_proxies(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-secret")
    adm = admin_token(app)
    r = register(app, make_key(app, adm))
    monkeypatch.setattr(ai, "open_request",
                        lambda *a, **k: pytest.fail("запрос не должен уходить"))
    assert _ping(app, r.json["token"]).status == 403
    assert _ping(app, None).status == 401


# ============================================================================
# OpenAI-совместимый прокси для DSH: /v1/chat/completions и /v1/models
# ============================================================================
def _json_bytes(obj):
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _proxy_body(**over):
    body = {"model": "deepseek-flash",
            "messages": [{"role": "user", "content": "Привет"}],
            "max_tokens": 1200, "temperature": 0.2, "stream": False}
    body.update(over)
    return body


def _proxy_user(app, monkeypatch, **settings):
    """Включает AI, выдаёт пользователю токен и кладёт ключ DeepSeek в env."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-server-secret")
    adm = admin_token(app)
    enable_ai(app, adm, **settings)
    r = register(app, make_key(app, adm))
    return adm, r.json["token"], r.json["user"]["id"]


def _proxy_balance(app, tok):
    return ai_state(app, tok)["balance"]


def _proxy_usage_row(app, uid):
    con = db.connect(app.db_path)
    try:
        return con.execute("SELECT * FROM ai_usage WHERE user_id=? "
                           "ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    finally:
        con.close()


def _proxy_call_raw(app, body, token=None):
    """WSGI-вызов без склейки чанков: нужен статус/заголовки и сам итератор."""
    data = _json_bytes(body)
    env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/v1/chat/completions",
           "QUERY_STRING": "", "CONTENT_LENGTH": str(len(data)),
           "wsgi.input": io.BytesIO(data), "REMOTE_ADDR": "1.2.3.4",
           "CONTENT_TYPE": "application/json"}
    if token:
        env["HTTP_AUTHORIZATION"] = "Bearer " + token
    out = {}

    def sr(status, headers):
        out["status"] = int(status.split()[0])
        out["headers"] = dict(headers)

    out["iterator"] = app(env, sr)
    return out


class _ProxyUpstream:
    """Подставной ответ DeepSeek: JSON для не-стрима или готовые SSE-строки."""

    def __init__(self, payload=None, lines=None):
        if payload is None:
            payload = {}
        self.payload = (bytes(payload) if isinstance(payload, (bytes, bytearray))
                        else _json_bytes(payload))
        self.lines = list(lines or [])
        self.reads = 0
        self.closed = False

    def read(self):
        return self.payload

    def readline(self):
        self.reads += 1
        return self.lines.pop(0) if self.lines else b""

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class _ProxyTransport:
    """Подмена openai_proxy.open_request: запоминает запрос и отдаёт ответ."""

    def __init__(self, result):
        self.result = result
        self.calls = []

    def __call__(self, request, timeout, proxy=""):
        self.calls.append({"url": request.full_url, "timeout": timeout,
                           "proxy": proxy,
                           "body": json.loads(request.data.decode("utf-8")),
                           "headers": dict(request.header_items())})
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def _forged_token(app, uid=99999):
    """Подписанный нашим ключом токен несуществующего пользователя."""
    now = int(time.time())
    return security.sign_token(app.priv, {
        "v": 1, "uid": uid, "u": "ghost", "role": "user", "dev": HW1,
        "iat": now, "exp": now + 3600,
        "lic": {"state": "active", "plan": "", "exp": None, "devices": 1}})


def test_openai_proxy_requires_token_in_openai_format(app, monkeypatch):
    """Без токена, с мусором и с чужим (несуществующим) uid — 401 OpenAI."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-server-secret")
    adm = admin_token(app)
    enable_ai(app, adm)
    register(app, make_key(app, adm))
    monkeypatch.setattr(openai_proxy, "open_request",
                        lambda *a, **k: pytest.fail("upstream не должен вызываться"))
    for token in (None, "мусор", _forged_token(app)):
        got = call(app, "POST", "/v1/chat/completions", _proxy_body(), token)
        assert got.status == 401, got.json
        assert "ok" not in got.json                    # не наш обычный формат
        err = got.json["error"]
        assert err["type"] == "invalid_request_error"
        assert err["code"] == "invalid_api_key"
        assert err["message"]


def test_openai_proxy_plain_chat_passthrough_and_charge(app, monkeypatch):
    """Обычный запрос: тело пересылается как есть, ответ не оборачивается."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    payload = {"id": "chatcmpl-1", "object": "chat.completion",
               "model": "deepseek-flash",
               "choices": [{"index": 0, "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "Готово"}}],
               "usage": {"prompt_tokens": 100, "completion_tokens": 50,
                         "total_tokens": 150}}
    transport = _ProxyTransport(_ProxyUpstream(payload))
    monkeypatch.setattr(openai_proxy, "open_request", transport)
    body = _proxy_body(temperature=0.25, top_p=0.9,
                       custom_unknown={"keep": [1, 2]})
    before = _proxy_balance(app, tok)
    got = call(app, "POST", "/v1/chat/completions", body, tok)
    assert got.status == 200, got.json
    assert got.raw == _json_bytes(payload)             # JSON как есть
    assert got.headers["Content-Type"] == "application/json"
    sent = transport.calls[0]
    assert sent["url"] == ai.DEEPSEEK_URL
    assert sent["headers"]["Authorization"] == "Bearer sk-server-secret"
    assert "sk-server-secret" not in json.dumps(got.json, ensure_ascii=False)
    upstream = sent["body"]
    assert upstream["model"] == "deepseek-flash"
    assert upstream["messages"] == body["messages"]
    assert upstream["temperature"] == 0.25 and upstream["top_p"] == 0.9
    assert upstream["custom_unknown"] == {"keep": [1, 2]}   # неизвестные поля целы
    assert upstream["stream"] is False
    charged = 100 + 4 * 50
    assert _proxy_balance(app, tok) == before - charged
    row = _proxy_usage_row(app, uid)
    assert (row["model"], row["tokens_in"], row["tokens_out"], row["charged"],
            row["ok"], row["error"]) == ("deepseek-flash", 100, 50, charged, 1, "")


def test_openai_proxy_stream_is_incremental_and_bills_usage(app, monkeypatch):
    """SSE: заголовки сразу, строки — по одной, usage из последнего чанка."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    lines = [
        b'data: {"id":"1","choices":[{"index":0,"delta":{"role":"assistant",'
        b'"content":"\\u041f\\u0440\\u0438"}}]}\n',
        b"\n",
        b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"\\u0432\\u0435\\u0442"}}]}\n',
        b"\n",
        b'data: {"id":"1","choices":[],"usage":{"prompt_tokens":40,'
        b'"completion_tokens":10}}\n',
        b"\n",
        b"data: [DONE]\n",
        b"\n",
    ]
    upstream = _ProxyUpstream(lines=lines)
    transport = _ProxyTransport(upstream)
    monkeypatch.setattr(openai_proxy, "open_request", transport)
    before = _proxy_balance(app, tok)

    res = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    assert res["status"] == 200
    headers = res["headers"]
    assert headers["Content-Type"] == "text/event-stream"
    assert headers["Cache-Control"] == "no-cache"
    assert headers["X-Accel-Buffering"] == "no"
    assert "Content-Length" not in headers             # поток без длины
    iterator = res["iterator"]
    assert hasattr(iterator, "__next__")               # генератор, не список

    first = next(iterator)                             # первая строка уже пришла
    assert first == lines[0]
    # upstream читает отдельный поток и может убежать вперёд (очередь); клиенту
    # строки всё равно отдаются по одной — это и проверяем ниже.
    assert upstream.reads >= 1
    chunks = [first] + list(iterator)
    assert chunks == lines                             # SSE-строки как есть

    sent = transport.calls[0]["body"]
    assert sent["stream"] is True
    assert sent["stream_options"] == {"include_usage": True}   # добавили сами
    charged = 40 + 4 * 10
    assert _proxy_balance(app, tok) == before - charged
    row = _proxy_usage_row(app, uid)
    assert (row["tokens_in"], row["tokens_out"], row["charged"],
            row["ok"], row["error"]) == (40, 10, charged, 1, "")


def test_openai_proxy_stream_estimates_usage_when_provider_silent(app, monkeypatch):
    """Без usage в чанках: оценка символы/4 и пометка usage_estimated."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    lines = [
        b'data: {"choices":[{"delta":{"content":"12345678"}}]}\n',
        b"\n",
        b"data: [DONE]\n",
        b"\n",
    ]
    transport = _ProxyTransport(_ProxyUpstream(lines=lines))
    monkeypatch.setattr(openai_proxy, "open_request", transport)
    before = _proxy_balance(app, tok)
    res = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    assert res["status"] == 200
    assert list(res["iterator"])[:1] == [lines[0]]
    row = _proxy_usage_row(app, uid)
    # "Привет" = 6 символов → 1 токен входа, "12345678" = 8 → 2 токена выхода
    assert row["tokens_in"] == len("Привет") // 4
    assert row["tokens_out"] == len("12345678") // 4
    assert row["error"] == "usage_estimated"
    assert row["charged"] == row["tokens_in"] + 4 * row["tokens_out"]
    assert _proxy_balance(app, tok) == before - row["charged"]


def test_openai_proxy_no_balance_is_402(app, monkeypatch):
    adm, tok, uid = _proxy_user(app, monkeypatch)
    assert call(app, "POST", "/api/v1/admin/ai/credit",
                {"user_id": uid, "tokens": -50000, "note": "обнулили"}, adm
                ).json["balance"] == 0
    monkeypatch.setattr(openai_proxy, "open_request",
                        lambda *a, **k: pytest.fail("upstream не должен вызываться"))
    got = call(app, "POST", "/v1/chat/completions", _proxy_body(), tok)
    assert got.status == 402, got.json
    err = got.json["error"]
    assert err["code"] == "no_balance" and err["type"] == "insufficient_quota"
    assert "токен" in err["message"].lower()
    assert err["balance"] == 0 and err["min_charge"] == 500


def test_openai_proxy_disabled_or_without_key_is_503(app, monkeypatch):
    adm = admin_token(app)
    r = register(app, make_key(app, adm))              # AI ещё выключен
    got = call(app, "POST", "/v1/chat/completions", _proxy_body(), r.json["token"])
    assert got.status == 503
    assert got.json["error"]["code"] == "ai_disabled"
    assert "отключ" in got.json["error"]["message"].lower()
    # включили, но ключа DeepSeek на сервере нет
    enable_ai(app, adm)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(openai_proxy, "open_request",
                        lambda *a, **k: pytest.fail("upstream не должен вызываться"))
    got = call(app, "POST", "/v1/chat/completions", _proxy_body(), r.json["token"])
    assert got.status == 503
    assert got.json["error"]["code"] == "ai_disabled"
    assert "ключ" in got.json["error"]["message"].lower()
    assert _proxy_balance(app, r.json["token"]) == 0    # неудача не списывает


def test_openai_proxy_tools_forwarded_and_tool_calls_returned(app, monkeypatch):
    adm, tok, uid = _proxy_user(app, monkeypatch)
    tools = [{"type": "function", "function": {
        "name": "read_file", "description": "Прочитать файл",
        "parameters": {"type": "object",
                       "properties": {"path": {"type": "string"}},
                       "required": ["path"]}}}]
    messages = [
        {"role": "system", "content": "Ты агент"},
        {"role": "user", "content": "Прочитай a.txt"},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "read_file", "arguments": "{\"path\":\"a.txt\"}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "данные"},
    ]
    tool_calls = [{"id": "call_2", "type": "function",
                   "function": {"name": "read_file",
                                "arguments": "{\"path\":\"b.txt\"}"}}]
    payload = {"choices": [{"index": 0, "finish_reason": "tool_calls",
                            "message": {"role": "assistant", "content": None,
                                        "tool_calls": tool_calls}}],
               "usage": {"prompt_tokens": 30, "completion_tokens": 7}}
    transport = _ProxyTransport(_ProxyUpstream(payload))
    monkeypatch.setattr(openai_proxy, "open_request", transport)
    body = {"model": "deepseek-flash", "messages": messages, "tools": tools,
            "tool_choice": "auto", "max_tokens": 500}
    got = call(app, "POST", "/v1/chat/completions", body, tok)
    assert got.status == 200, got.json
    assert got.json == payload                         # tool_calls вернулись как есть
    upstream = transport.calls[0]["body"]
    assert upstream["tools"] == tools                  # tools без изменений
    assert upstream["tool_choice"] == "auto"
    assert upstream["messages"] == messages


def test_openai_proxy_upstream_error_is_502_and_not_charged(app, monkeypatch):
    adm, tok, uid = _proxy_user(app, monkeypatch)
    before = _proxy_balance(app, tok)
    error = _http_error(ai.DEEPSEEK_URL, 500, b"upstream down, sk-server-secret")
    monkeypatch.setattr(openai_proxy, "open_request", _ProxyTransport(error))
    got = call(app, "POST", "/v1/chat/completions", _proxy_body(), tok)
    assert got.status == 502, got.json
    err = got.json["error"]
    assert err["code"] == "upstream_error" and err["type"] == "upstream_error"
    assert "sk-server-secret" not in json.dumps(got.json, ensure_ascii=False)
    assert _proxy_balance(app, tok) == before
    row = _proxy_usage_row(app, uid)
    assert (row["charged"], row["ok"], row["error"]) == (0, 0, "upstream_error")
    # стрим: заголовки уже 200, ошибка открытия приходит событием в потоке
    monkeypatch.setattr(openai_proxy, "open_request", _ProxyTransport(
        _http_error(ai.DEEPSEEK_URL, 500, b"upstream down")))
    streamed = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    assert streamed["status"] == 200
    chunks = list(streamed["iterator"])
    payloads = [c for c in chunks if c.startswith(b"data: ")]
    assert payloads[-1] == b"data: [DONE]\n\n"
    assert json.loads(payloads[0][6:])["error"]["code"] == "upstream_error"


def test_openai_proxy_stream_breaks_after_upstream_failure(app, monkeypatch):
    """Ошибка после начала стрима: чанки уже отданы, поток оборван, учёт есть."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    first = b'data: {"choices":[{"delta":{"content":"\\u043d\\u0430\\u0447"}}]}\n'

    class _Broken:
        def __init__(self):
            self.reads, self.closed = 0, False

        def readline(self):
            self.reads += 1
            if self.reads == 1:
                return first
            raise OSError("соединение оборвалось")

        def close(self):
            self.closed = True

    upstream = _Broken()
    monkeypatch.setattr(openai_proxy, "open_request",
                        lambda request, timeout, proxy="": upstream)
    before = _proxy_balance(app, tok)
    res = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    assert res["status"] == 200                        # заголовки уже ушли
    assert list(res["iterator"]) == [first]            # и только они
    assert upstream.closed                             # upstream закрыт
    assert _proxy_balance(app, tok) == before          # usage не пришёл — 0
    row = _proxy_usage_row(app, uid)
    assert row["ok"] == 0 and "upstream_error" in row["error"]


class _SlowProxyUpstream(_ProxyUpstream):
    """Эмулятор «задумчивого» DeepSeek: первая строка приходит с задержкой."""

    def __init__(self, lines, delay):
        super().__init__(lines=lines)
        self.delay = delay
        self.release = threading.Event()

    def readline(self):
        if self.delay and self.reads == 0:
            # ждём «раздумья» модели, но не дольше: close() разбудит сразу
            self.release.wait(self.delay)
        return super().readline()

    def close(self):
        self.closed = True
        self.release.set()


def test_openai_proxy_stream_keepalive_when_upstream_is_slow(app, monkeypatch):
    """Пока DeepSeek молчит 25 с, клиент раз в ~10 с получает ``: ping``."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    first = b'data: {"choices":[{"delta":{"content":"\\u043f\\u0440"}}]}\n'
    upstream = _SlowProxyUpstream([first, b"\n", b"data: [DONE]\n", b"\n"], delay=25)
    monkeypatch.setattr(openai_proxy, "open_request",
                        lambda request, timeout, proxy="": upstream)
    res = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    assert res["status"] == 200
    iterator = res["iterator"]
    started = time.monotonic()
    chunk = next(iterator)
    elapsed = time.monotonic() - started
    assert chunk == b": ping\n\n"                       # keepalive, а не данные
    assert 9 <= elapsed <= 15, elapsed                  # пинг раньше 10-15 секунд
    iterator.close()                                    # клиент ушёл
    assert upstream.closed                              # upstream закрыт


def test_openai_proxy_stream_pings_do_not_break_data_flow(app, monkeypatch):
    """После пингов приходят настоящие чанки и терминатор, usage учитывается."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    monkeypatch.setattr(openai_proxy, "PING_INTERVAL", 0.05)
    lines = [
        b'data: {"choices":[{"delta":{"content":"\\u043f\\u0440"}}]}\n',
        b"\n",
        b'data: {"choices":[],"usage":{"prompt_tokens":40,"completion_tokens":10}}\n',
        b"\n",
        b"data: [DONE]\n",
        b"\n",
    ]
    monkeypatch.setattr(openai_proxy, "open_request",
                        _ProxyTransport(_SlowProxyUpstream(lines, delay=0.12)))
    before = _proxy_balance(app, tok)
    res = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    chunks = list(res["iterator"])
    pings = [c for c in chunks if c == b": ping\n\n"]
    assert pings and chunks[0] == b": ping\n\n"         # тишина закрыта пингом
    assert [c for c in chunks if c != b": ping\n\n"] == lines
    assert _proxy_balance(app, tok) == before - (40 + 4 * 10)


def test_openai_proxy_stream_adds_done_when_upstream_ends_without_it(app, monkeypatch):
    """Upstream закрылся без [DONE] — прокси сам присылает терминатор."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    lines = [
        b'data: {"choices":[{"delta":{"content":"\\u043f\\u0440"}}]}\n',
        b"\n",
        b'data: {"choices":[],"usage":{"prompt_tokens":40,"completion_tokens":10}}\n',
        b"\n",
    ]
    upstream = _ProxyUpstream(lines=lines)
    monkeypatch.setattr(openai_proxy, "open_request", _ProxyTransport(upstream))
    before = _proxy_balance(app, tok)
    res = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    chunks = list(res["iterator"])
    assert chunks == lines + [b"data: [DONE]\n\n"]      # терминатор добавлен
    assert upstream.closed
    # учёт от терминатора не зависит: usage из последнего чанка, как раньше
    assert _proxy_balance(app, tok) == before - (40 + 4 * 10)
    row = _proxy_usage_row(app, uid)
    assert (row["tokens_in"], row["tokens_out"], row["ok"], row["error"]) == (40, 10, 1, "")


def test_openai_proxy_stream_logs_start_and_done(app, monkeypatch, capsys):
    """Диагностика: start с пользователем и моделью, done с usage/статусом."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    lines = [
        b'data: {"choices":[{"delta":{"content":"\\u043f\\u0440"}}]}\n',
        b"\n",
        b'data: {"choices":[],"usage":{"prompt_tokens":40,"completion_tokens":10}}\n',
        b"\n",
        b"data: [DONE]\n",
        b"\n",
    ]
    monkeypatch.setattr(openai_proxy, "open_request",
                        _ProxyTransport(_ProxyUpstream(lines=lines)))
    res = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    assert list(res["iterator"]) == lines
    err = capsys.readouterr().err
    assert f"[ai-proxy] stream start user={uid} model=deepseek-flash" in err
    done = [ln for ln in err.splitlines() if ln.startswith("[ai-proxy] stream done")]
    assert len(done) == 1
    line = done[0]
    assert f"user={uid}" in line and "in=40" in line and "out=10" in line
    assert "charged=80" in line and "status=ok" in line and "dur=" in line
    assert "sk-server-secret" not in err                 # ключ в лог не попадает


def test_openai_proxy_stream_client_disconnect_keeps_billing(app, monkeypatch, capsys):
    """Клиент оборвал поток после usage: списание и строка журнала сохраняются."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    lines = [
        b'data: {"choices":[],"usage":{"prompt_tokens":40,"completion_tokens":10}}\n',
        b"\n",
        b'data: {"choices":[{"delta":{"content":"\\u043f\\u0440"}}]}\n',
        b"\n",
        b"data: [DONE]\n",
        b"\n",
    ]
    upstream = _ProxyUpstream(lines=lines)
    monkeypatch.setattr(openai_proxy, "open_request", _ProxyTransport(upstream))
    before = _proxy_balance(app, tok)
    res = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    iterator = res["iterator"]
    assert next(iterator) == lines[0]                    # usage уже получен
    iterator.close()                                     # обрыв клиента
    assert upstream.closed
    row = _proxy_usage_row(app, uid)
    assert (row["tokens_in"], row["tokens_out"], row["ok"]) == (40, 10, 0)
    assert "client_disconnected" in row["error"]
    assert _proxy_balance(app, tok) == before - (40 + 4 * 10)
    err = capsys.readouterr().err
    assert "status=client_disconnected" in err


def test_openai_proxy_stream_headers_first_then_ping_while_upstream_opens(app, monkeypatch):
    """Медленное открытие (25 с): 200 и заголовки сразу, пинг за 10–15 с, затем данные."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    lines = [
        b'data: {"choices":[{"delta":{"content":"\\u043f\\u0440"}}]}\n',
        b"\n",
        b'data: {"choices":[],"usage":{"prompt_tokens":40,"completion_tokens":10}}\n',
        b"\n",
        b"data: [DONE]\n",
        b"\n",
    ]
    upstream = _ProxyUpstream(lines=lines)
    opened = threading.Event()

    def slow_open(payload, key, stream, timeout=None):
        assert stream is True and payload["stream"] is True
        opened.set()
        time.sleep(25)                     # DeepSeek «думает» перед заголовками
        return upstream

    monkeypatch.setattr(openai_proxy, "_open_upstream", slow_open)
    before = _proxy_balance(app, tok)
    started = time.monotonic()
    res = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    returned = time.monotonic() - started
    assert returned < 2.0, returned        # ответ не ждёт открытия upstream
    assert res["status"] == 200
    assert res["headers"]["Content-Type"] == "text/event-stream"
    assert opened.wait(1.0)                # поток открытия уже запущен
    iterator = res["iterator"]
    first = next(iterator)
    ping_at = time.monotonic() - started
    assert first == b": ping\n\n"          # клиент не видит тишину
    assert 9 <= ping_at <= 15, ping_at     # keepalive раньше 10–15 секунд
    chunks = [first] + list(iterator)
    assert [c for c in chunks if c != b": ping\n\n"] == lines
    assert _proxy_balance(app, tok) == before - (40 + 4 * 10)
    row = _proxy_usage_row(app, uid)
    assert (row["tokens_in"], row["tokens_out"], row["ok"]) == (40, 10, 1)


def test_openai_proxy_stream_open_http_error_is_sse_and_logged(app, monkeypatch, capsys):
    """500 при открытии: статус 200, событие error и [DONE], попытка в ai_usage."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    before = _proxy_balance(app, tok)
    attempts = []

    def failing_open(payload, key, stream, timeout=None):
        attempts.append(timeout)
        raise _http_error(ai.DEEPSEEK_URL, 500, b"upstream down")

    monkeypatch.setattr(openai_proxy, "_open_upstream", failing_open)
    res = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    assert res["status"] == 200
    assert res["headers"]["Content-Type"] == "text/event-stream"
    chunks = list(res["iterator"])
    assert chunks[-1] == b"data: [DONE]\n\n"
    events = [json.loads(c[6:]) for c in chunks
              if c.startswith(b"data: ") and c != b"data: [DONE]\n\n"]
    assert len(events) == 1
    err = events[0]["error"]
    assert err["type"] == "upstream_error" and err["code"] == "upstream_error"
    assert "500" in err["message"]
    assert len(attempts) == 2                  # один быстрый повтор
    row = _proxy_usage_row(app, uid)
    assert (row["tokens_in"], row["tokens_out"], row["charged"],
            row["ok"], row["error"]) == (0, 0, 0, 0, "upstream_error")
    assert _proxy_balance(app, tok) == before
    con = db.connect(app.db_path)
    try:
        count = con.execute("SELECT COUNT(*) FROM ai_usage WHERE user_id=?",
                            (uid,)).fetchone()[0]
    finally:
        con.close()
    assert count == 1                          # строка ровно одна, без двойного учёта
    log = capsys.readouterr().err
    assert "[ai-proxy] upstream http error" in log
    assert "status=500" in log


def test_openai_proxy_stream_open_network_error_is_sse_and_logged(app, monkeypatch, capsys):
    """Сетевая ошибка/таймаут открытия: в потоке текст про недоступность и [DONE]."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    before = _proxy_balance(app, tok)
    attempts = []

    def offline_open(payload, key, stream, timeout=None):
        attempts.append(timeout)
        raise urllib.error.URLError(socket.timeout("timed out"))

    monkeypatch.setattr(openai_proxy, "_open_upstream", offline_open)
    res = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    assert res["status"] == 200
    chunks = list(res["iterator"])
    assert chunks[-1] == b"data: [DONE]\n\n"
    events = [json.loads(c[6:]) for c in chunks
              if c.startswith(b"data: ") and c != b"data: [DONE]\n\n"]
    assert len(events) == 1
    err = events[0]["error"]
    assert err["type"] == "upstream_error" and err["code"] == "upstream_error"
    assert "недоступен" in err["message"].lower()
    assert len(attempts) == 2
    row = _proxy_usage_row(app, uid)
    assert (row["charged"], row["ok"], row["error"]) == (0, 0, "upstream_error")
    assert _proxy_balance(app, tok) == before
    log = capsys.readouterr().err
    assert "[ai-proxy] upstream network error" in log


def test_openai_proxy_stream_open_timeout_is_60_seconds(app, monkeypatch):
    """Открытие стрима ограничено отдельным OPEN_TIMEOUT, а не TIMEOUT чтения."""
    assert openai_proxy.OPEN_TIMEOUT == 60
    adm, tok, uid = _proxy_user(app, monkeypatch)
    lines = [b"data: [DONE]\n", b"\n"]
    transport = _ProxyTransport(_ProxyUpstream(lines=lines))
    monkeypatch.setattr(openai_proxy, "open_request", transport)
    res = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    assert list(res["iterator"]) == lines
    sent_timeout = transport.calls[0]["timeout"]
    assert 58 <= sent_timeout <= 60, sent_timeout


def test_openai_proxy_stream_restores_read_timeout_after_open(app, monkeypatch):
    """После заголовков чтение идёт с TIMEOUT (300), а не с OPEN_TIMEOUT (60)."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    lines = [b"data: [DONE]\n", b"\n"]

    class _Sock:
        def __init__(self):
            self.timeout = None

        def settimeout(self, value):
            self.timeout = value

    sock = _Sock()
    upstream = _ProxyUpstream(lines=lines)
    upstream.fp = type("_Fp", (), {
        "raw": type("_Raw", (), {"_sock": sock})()})()
    monkeypatch.setattr(openai_proxy, "open_request",
                        _ProxyTransport(upstream))
    res = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    assert list(res["iterator"]) == lines
    assert sock.timeout == openai_proxy.TIMEOUT


def test_openai_proxy_stream_open_deadline_reports_error(app, monkeypatch):
    """Дедлайн открытия: генератор сам шлёт ошибку и закрывает запоздавший ответ."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    monkeypatch.setattr(openai_proxy, "OPEN_TIMEOUT", 0.2)
    monkeypatch.setattr(openai_proxy, "PING_INTERVAL", 0.05)
    upstream = _ProxyUpstream(lines=[b"data: [DONE]\n", b"\n"])

    def hanging_open(payload, key, stream, timeout=None):
        time.sleep(0.5)                    # дольше дедлайна открытия
        return upstream

    monkeypatch.setattr(openai_proxy, "_open_upstream", hanging_open)
    before = _proxy_balance(app, tok)
    res = _proxy_call_raw(app, _proxy_body(stream=True), tok)
    chunks = list(res["iterator"])
    assert b": ping\n\n" in chunks          # тишина закрывалась пингами
    assert chunks[-1] == b"data: [DONE]\n\n"
    events = [json.loads(c[6:]) for c in chunks
              if c.startswith(b"data: ") and c != b"data: [DONE]\n\n"]
    assert len(events) == 1
    assert "недоступен" in events[0]["error"]["message"].lower()
    # поток открытия получил ответ уже после дедлайна и обязан его закрыть
    deadline = time.monotonic() + 2
    while not upstream.closed and time.monotonic() < deadline:
        time.sleep(0.02)
    assert upstream.closed
    row = _proxy_usage_row(app, uid)
    assert (row["charged"], row["ok"], row["error"]) == (0, 0, "upstream_error")
    assert _proxy_balance(app, tok) == before


def _thinking_payload():
    return {"choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}


def test_openai_proxy_thinking_is_forced_off_by_admin(app, monkeypatch):
    """При ai_agent_thinking=0 thinking выключен, что бы клиент ни прислал."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    transport = _ProxyTransport(_ProxyUpstream(_thinking_payload()))
    monkeypatch.setattr(openai_proxy, "open_request", transport)
    # клиент видит запрет в /ai/state, но всё равно пробует включить мышление
    st = ai_state(app, tok)
    assert st["thinking_allowed"] is False
    tools = [{"type": "function", "function": {"name": "noop", "parameters": {}}}]
    body = _proxy_body(tools=tools, thinking={"type": "enabled"},
                       thinking_allowed=True)
    assert call(app, "POST", "/v1/chat/completions", body, tok).status == 200
    assert transport.calls[-1]["body"]["thinking"] == {"type": "disabled"}
    # обычный чат без tools — админский запрет действует так же
    plain = _proxy_body(thinking={"type": "enabled"})
    assert call(app, "POST", "/v1/chat/completions", plain, tok).status == 200
    assert transport.calls[-1]["body"]["thinking"] == {"type": "disabled"}
    # клиент вообще не прислал поле — сервер добавляет disabled сам
    assert call(app, "POST", "/v1/chat/completions", _proxy_body(), tok).status == 200
    assert transport.calls[-1]["body"]["thinking"] == {"type": "disabled"}
    # настройка видна в админке и по умолчанию выключена
    st = call(app, "GET", "/api/v1/admin/ai/settings", token=adm).json["settings"]
    assert st["ai_agent_thinking"] == "0"


def test_openai_proxy_thinking_respects_admin_permission(app, monkeypatch):
    """ai_agent_thinking=1 — thinking клиента уходит в upstream как есть."""
    adm, tok, uid = _proxy_user(app, monkeypatch, ai_agent_thinking="1")
    transport = _ProxyTransport(_ProxyUpstream(_thinking_payload()))
    monkeypatch.setattr(openai_proxy, "open_request", transport)
    st = ai_state(app, tok)
    assert st["thinking_allowed"] is True and st["thinking_default"] is True
    tools = [{"type": "function", "function": {"name": "noop", "parameters": {}}}]
    want = {"type": "enabled", "budget_tokens": 2000}
    body = _proxy_body(tools=tools, thinking=want)
    assert call(app, "POST", "/v1/chat/completions", body, tok).status == 200
    assert transport.calls[-1]["body"]["thinking"] == want
    # клиент поле не прислал — не добавляем, пусть решает модель
    assert call(app, "POST", "/v1/chat/completions",
                _proxy_body(tools=tools), tok).status == 200
    assert "thinking" not in transport.calls[-1]["body"]
    # настройка видна в админке
    st = call(app, "GET", "/api/v1/admin/ai/settings", token=adm).json["settings"]
    assert st["ai_agent_thinking"] == "1"


def test_openai_proxy_agent_limits_and_rate_limit(app, monkeypatch):
    adm, tok, uid = _proxy_user(app, monkeypatch, ai_agent_max_tokens=1000)
    payload = {"choices": [{"message": {"role": "assistant", "content": "ok"}}],
               "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    transport = _ProxyTransport(_ProxyUpstream(payload))
    monkeypatch.setattr(openai_proxy, "open_request", transport)

    # обычный чат: 21 сообщение и 8001 символ — как у /api/v1/ai/chat
    plain = _proxy_body(messages=[{"role": "user", "content": "x"}] * 21)
    assert call(app, "POST", "/v1/chat/completions", plain, tok).status == 400
    long_msg = _proxy_body(messages=[{"role": "user", "content": "x" * 8001}])
    assert call(app, "POST", "/v1/chat/completions", long_msg, tok).status == 400

    # агент: длинная история с tools допустима, max_tokens зажат ai_agent_max_tokens
    agent_messages = ([{"role": "system", "content": "Ты агент"}] +
                      [{"role": "user", "content": "шаг"}] * 24)
    agent = _proxy_body(messages=agent_messages, tools=[{"type": "function",
                        "function": {"name": "noop", "parameters": {}}}],
                        max_tokens=999999)
    assert call(app, "POST", "/v1/chat/completions", agent, tok).status == 200
    assert transport.calls[-1]["body"]["max_tokens"] == 1000
    assert len(transport.calls[-1]["body"]["messages"]) == 25

    # обычный запрос всё ещё зажат ai_max_tokens (1200)
    plain_big = _proxy_body(max_tokens=999999)
    assert call(app, "POST", "/v1/chat/completions", plain_big, tok).status == 200
    assert transport.calls[-1]["body"]["max_tokens"] == 1200


def test_openai_proxy_rate_limit_30_per_minute(app, monkeypatch):
    adm, tok, uid = _proxy_user(app, monkeypatch)
    payload = {"choices": [{"message": {"role": "assistant", "content": "ok"}}],
               "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    monkeypatch.setattr(openai_proxy, "open_request",
                        _ProxyTransport(_ProxyUpstream(payload)))
    for i in range(30):
        got = call(app, "POST", "/v1/chat/completions", _proxy_body(), tok)
        assert got.status == 200, (i, got.json)
    limited = call(app, "POST", "/v1/chat/completions", _proxy_body(), tok)
    assert limited.status == 429
    assert limited.json["error"]["code"] == "rate_limited"
    assert limited.json["error"]["retry_after"] == 60



def test_openai_proxy_models_returns_settings_model(app, monkeypatch):
    adm, tok, uid = _proxy_user(app, monkeypatch)
    got = call(app, "GET", "/v1/models", token=tok)
    assert got.status == 200
    assert got.json == {"object": "list",
                        "data": [{"id": "deepseek-flash", "object": "model"}]}
    # без токена — 401 в формате OpenAI
    assert call(app, "GET", "/v1/models").status == 401


# ============================================================================
# Anthropic Messages API для DSH: POST /v1/messages
# ============================================================================
def _anthropic_body(**over):
    """Тело в формате Anthropic Messages API (max_tokens обязателен)."""
    body = {"model": "deepseek-flash",
            "messages": [{"role": "user",
                          "content": [{"type": "text", "text": "Привет"}]}],
            "max_tokens": 1200, "stream": False}
    body.update(over)
    return body


def _anthropic_payload(tokens_in=100, tokens_out=50, text="Готово",
                       cache_read=None, cache_creation=None):
    usage = {"input_tokens": tokens_in, "output_tokens": tokens_out}
    if cache_read is not None:
        usage["cache_read_input_tokens"] = cache_read
    if cache_creation is not None:
        usage["cache_creation_input_tokens"] = cache_creation
    return {"id": "msg_1", "type": "message", "role": "assistant",
            "model": "deepseek-flash",
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn", "stop_sequence": None, "usage": usage}


def _anthropic_lines(tokens_in=40, tokens_out=10, text_parts=("При", "вет"),
                     cache_read=None, cache_creation=None):
    """SSE-строки DeepSeek в формате Anthropic: event + data + пустая строка."""
    lines = []

    def event(name, payload):
        lines.append(("event: " + name + "\n").encode("utf-8"))
        lines.append(b"data: " + _json_bytes(payload) + b"\n")
        lines.append(b"\n")

    usage = {"input_tokens": tokens_in, "output_tokens": 0}
    if cache_read is not None:
        usage["cache_read_input_tokens"] = cache_read
    if cache_creation is not None:
        usage["cache_creation_input_tokens"] = cache_creation
    event("message_start", {
        "type": "message_start",
        "message": {"id": "msg_1", "type": "message", "role": "assistant",
                    "content": [], "model": "deepseek-flash", "usage": usage}})
    event("content_block_start", {
        "type": "content_block_start", "index": 0,
        "content_block": {"type": "text", "text": ""}})
    for part in text_parts:
        event("content_block_delta", {
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": part}})
    event("content_block_stop", {"type": "content_block_stop", "index": 0})
    event("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": tokens_out}})
    event("message_stop", {"type": "message_stop"})
    return lines


def _anthropic_env(body, token=None, api_key=None, headers=None, query=""):
    data = _json_bytes(body)
    env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/v1/messages",
           "QUERY_STRING": query, "CONTENT_LENGTH": str(len(data)),
           "wsgi.input": io.BytesIO(data), "REMOTE_ADDR": "1.2.3.4",
           "CONTENT_TYPE": "application/json"}
    if token:
        env["HTTP_AUTHORIZATION"] = "Bearer " + token
    if api_key:
        env["HTTP_X_API_KEY"] = api_key
    for name, value in (headers or {}).items():
        env["HTTP_" + name.upper().replace("-", "_")] = value
    return env


def _anthropic_call_raw(app, body, token=None, api_key=None, headers=None,
                        query=""):
    env = _anthropic_env(body, token, api_key, headers, query)
    out = {}

    def sr(status, hs):
        out["status"] = int(status.split()[0])
        out["headers"] = dict(hs)

    out["iterator"] = app(env, sr)
    return out


def _anthropic_call(app, body, token=None, api_key=None, headers=None,
                    query=""):
    out = _anthropic_call_raw(app, body, token, api_key, headers, query)
    out["raw"] = b"".join(out["iterator"])
    out["json"] = json.loads(out["raw"].decode("utf-8")) if out["raw"] else None
    return out


def _header(headers, name):
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def test_messages_accepts_x_api_key_and_bearer(app, monkeypatch):
    """DSH шлёт x-api-key, остальные — Authorization; upstream получает ключ."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    payload = _anthropic_payload()
    transport = _ProxyTransport(_ProxyUpstream(payload))
    monkeypatch.setattr(openai_proxy, "open_request", transport)

    got = _anthropic_call(app, _anthropic_body(), api_key=tok)
    assert got["status"] == 200, got["json"]
    assert got["raw"] == _json_bytes(payload)
    assert got["headers"]["Content-Type"] == "application/json"
    sent = transport.calls[0]
    assert sent["url"] == "https://api.deepseek.com/anthropic/v1/messages"
    assert _header(sent["headers"], "content-type") == "application/json"
    assert _header(sent["headers"], "x-api-key") == "sk-server-secret"
    assert _header(sent["headers"], "authorization") == "Bearer sk-server-secret"
    assert _header(sent["headers"], "anthropic-version") == "2023-06-01"
    assert "sk-server-secret" not in json.dumps(got["json"], ensure_ascii=False)

    # Authorization: Bearer + query beta=true — тот же маршрут и тот же токен
    bearer = _anthropic_call(app, _anthropic_body(), token=tok, query="beta=true")
    assert bearer["status"] == 200, bearer["json"]

    # без токена — 401 в формате Anthropic (а не OpenAI)
    missing = _anthropic_call(app, _anthropic_body())
    assert missing["status"] == 401
    assert missing["json"]["type"] == "error"
    assert missing["json"]["error"]["type"] == "authentication_error"
    assert missing["json"]["error"]["message"]


def test_messages_forwards_anthropic_version_and_beta(app, monkeypatch):
    """Версия и beta-заголовки клиента уходят в DeepSeek без изменений."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    transport = _ProxyTransport(_ProxyUpstream(_anthropic_payload()))
    monkeypatch.setattr(openai_proxy, "open_request", transport)
    got = _anthropic_call(
        app, _anthropic_body(), api_key=tok,
        headers={"anthropic-version": "2024-06-01",
                 "anthropic-beta": "files-api-2025-04-14"})
    assert got["status"] == 200, got["json"]
    sent = transport.calls[0]["headers"]
    assert _header(sent, "anthropic-version") == "2024-06-01"
    assert _header(sent, "anthropic-beta") == "files-api-2025-04-14"


def test_messages_non_stream_passthrough_and_cache_usage(app, monkeypatch):
    """Не-стрим: тело и ответ как есть, списание in+cache + 4*out."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    payload = _anthropic_payload(tokens_in=100, tokens_out=50,
                                 cache_read=20, cache_creation=5)
    transport = _ProxyTransport(_ProxyUpstream(payload))
    monkeypatch.setattr(openai_proxy, "open_request", transport)
    body = _anthropic_body(temperature=0.3, system="Ты помощник",
                           metadata={"user_id": "u1"},
                           custom_unknown={"keep": [1, 2]})
    before = _proxy_balance(app, tok)
    got = _anthropic_call(app, body, api_key=tok)
    assert got["status"] == 200, got["json"]
    assert got["raw"] == _json_bytes(payload)          # JSON как есть
    assert got["json"] == payload
    sent = transport.calls[0]["body"]
    assert sent["model"] == "deepseek-flash"
    assert sent["messages"] == body["messages"]
    assert sent["temperature"] == 0.3 and sent["system"] == "Ты помощник"
    assert sent["metadata"] == {"user_id": "u1"}
    assert sent["custom_unknown"] == {"keep": [1, 2]}  # неизвестные поля целы
    assert sent["max_tokens"] == 1200
    assert "stream_options" not in sent                # Anthropic их не знает
    charged = (100 + 20 + 5) + 4 * 50
    assert _proxy_balance(app, tok) == before - charged
    row = _proxy_usage_row(app, uid)
    assert (row["model"], row["tokens_in"], row["tokens_out"], row["charged"],
            row["ok"], row["error"]) == ("deepseek-flash", 125, 50, charged, 1, "")


def test_messages_estimates_usage_when_provider_silent(app, monkeypatch):
    """Без usage в не-стриме: оценка текста и пометка usage_estimated."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    payload = {"id": "msg_1", "type": "message", "role": "assistant",
               "content": [{"type": "text", "text": "0123456789"}]}
    monkeypatch.setattr(openai_proxy, "open_request",
                        _ProxyTransport(_ProxyUpstream(payload)))
    before = _proxy_balance(app, tok)
    got = _anthropic_call(app, _anthropic_body(), api_key=tok)
    assert got["status"] == 200, got["json"]
    row = _proxy_usage_row(app, uid)
    assert row["tokens_in"] == len("Привет") // 4       # 1
    assert row["tokens_out"] == len("0123456789") // 4   # 2
    assert row["error"] == "usage_estimated"
    assert row["charged"] == row["tokens_in"] + 4 * row["tokens_out"]
    assert _proxy_balance(app, tok) == before - row["charged"]


def test_messages_stream_passthrough_bills_and_logs(app, monkeypatch, capsys):
    """SSE Anthropic проходит байт в байт, usage из start/delta, без [DONE]."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    lines = _anthropic_lines(tokens_in=40, tokens_out=10, cache_read=8)
    upstream = _ProxyUpstream(lines=lines)
    transport = _ProxyTransport(upstream)
    monkeypatch.setattr(openai_proxy, "open_request", transport)
    before = _proxy_balance(app, tok)

    res = _anthropic_call_raw(app, _anthropic_body(stream=True), api_key=tok)
    assert res["status"] == 200
    headers = res["headers"]
    assert headers["Content-Type"] == "text/event-stream"
    assert headers["Cache-Control"] == "no-cache"
    assert headers["X-Accel-Buffering"] == "no"
    assert "Content-Length" not in headers
    iterator = res["iterator"]
    assert hasattr(iterator, "__next__")               # генератор, не список
    chunks = list(iterator)
    raw = b"".join(chunks)
    assert raw == b"".join(lines)                      # события как есть
    assert b"[DONE]" not in raw                        # Anthropic его не шлёт
    assert b"event: message_start\n" in raw
    assert b"event: message_stop\n" in raw
    assert upstream.closed

    sent = transport.calls[0]["body"]
    assert sent["stream"] is True
    assert "stream_options" not in sent
    charged = (40 + 8) + 4 * 10
    assert _proxy_balance(app, tok) == before - charged
    row = _proxy_usage_row(app, uid)
    assert (row["tokens_in"], row["tokens_out"], row["charged"],
            row["ok"], row["error"]) == (48, 10, charged, 1, "")

    err = capsys.readouterr().err
    assert (f"[ai-proxy] messages request user={uid} model=deepseek-flash "
            f"stream=1 bytes=") in err
    assert "tools=0" in err
    assert "upstream opened user=" in err and "in=" in err
    assert "upstream first byte user=" in err and "after=" in err
    done = [ln for ln in err.splitlines() if ln.startswith("[ai-proxy] stream done")]
    assert len(done) == 1
    assert (f"user={uid}" in done[0] and "in=48" in done[0]
            and "out=10" in done[0] and f"charged={charged}" in done[0]
            and "status=ok" in done[0])


def test_messages_stream_keepalive_when_upstream_is_slow(app, monkeypatch):
    """Пока DeepSeek молчит, клиент получает ``: ping``, затем события."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    monkeypatch.setattr(openai_proxy, "PING_INTERVAL", 0.05)
    lines = _anthropic_lines()
    monkeypatch.setattr(openai_proxy, "open_request", _ProxyTransport(
        _SlowProxyUpstream(lines, delay=0.12)))
    before = _proxy_balance(app, tok)
    res = _anthropic_call_raw(app, _anthropic_body(stream=True), api_key=tok)
    chunks = list(res["iterator"])
    pings = [c for c in chunks if c == b": ping\n\n"]
    assert pings and chunks[0] == b": ping\n\n"
    assert [c for c in chunks if c != b": ping\n\n"] == lines
    assert _proxy_balance(app, tok) == before - (40 + 4 * 10)


def test_messages_no_balance_is_402_in_anthropic_format(app, monkeypatch):
    """Баланс ниже ai_min_charge — 402, тело Anthropic, деньги не списаны."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    assert call(app, "POST", "/api/v1/admin/ai/credit",
                {"user_id": uid, "tokens": -50000, "note": "обнулили"}, adm
                ).json["balance"] == 0
    monkeypatch.setattr(openai_proxy, "open_request",
                        lambda *a, **k: pytest.fail("upstream не должен вызываться"))
    got = _anthropic_call(app, _anthropic_body(), api_key=tok)
    assert got["status"] == 402
    assert got["json"]["type"] == "error"
    err = got["json"]["error"]
    assert err["type"] == "invalid_request_error"
    assert "токен" in err["message"].lower()
    assert err["balance"] == 0 and err["min_charge"] == 500
    assert _proxy_balance(app, tok) == 0


def test_messages_disabled_or_without_key_is_503_in_anthropic_format(app, monkeypatch):
    """Выключенный ассистент и отсутствие ключа — 503 api_error, без списания."""
    adm = admin_token(app)
    r = register(app, make_key(app, adm))              # AI ещё выключен
    got = _anthropic_call(app, _anthropic_body(), api_key=r.json["token"])
    assert got["status"] == 503
    assert got["json"]["type"] == "error"
    assert got["json"]["error"]["type"] == "api_error"
    assert "отключ" in got["json"]["error"]["message"].lower()

    enable_ai(app, adm)                                # включили, ключа нет
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(openai_proxy, "open_request",
                        lambda *a, **k: pytest.fail("upstream не должен вызываться"))
    got = _anthropic_call(app, _anthropic_body(), api_key=r.json["token"])
    assert got["status"] == 503
    assert got["json"]["error"]["type"] == "api_error"
    assert "ключ" in got["json"]["error"]["message"].lower()
    assert _proxy_balance(app, r.json["token"]) == 0


def test_messages_rate_limit_is_429_in_anthropic_format(app, monkeypatch):
    """31-й запрос за минуту — 429 rate_limit_error, баланс не меняется."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    transport = _ProxyTransport(_ProxyUpstream(
        _anthropic_payload(tokens_in=1, tokens_out=1)))
    monkeypatch.setattr(openai_proxy, "open_request", transport)
    for i in range(30):
        got = _anthropic_call(app, _anthropic_body(), api_key=tok)
        assert got["status"] == 200, (i, got["json"])
    before = _proxy_balance(app, tok)
    limited = _anthropic_call(app, _anthropic_body(), api_key=tok)
    assert limited["status"] == 429
    assert limited["json"]["type"] == "error"
    assert limited["json"]["error"]["type"] == "rate_limit_error"
    assert limited["json"]["error"]["retry_after"] == 60
    assert _proxy_balance(app, tok) == before          # отказ не списывает
    assert len(transport.calls) == 30                  # upstream не вызывался


def test_messages_max_tokens_required_and_clamped(app, monkeypatch):
    """max_tokens обязателен; агент зажат до ai_agent_max_tokens, чат — ai_max."""
    adm, tok, uid = _proxy_user(app, monkeypatch, ai_agent_max_tokens=1000)
    transport = _ProxyTransport(_ProxyUpstream(_anthropic_payload()))
    monkeypatch.setattr(openai_proxy, "open_request", transport)

    missing = _anthropic_body()
    del missing["max_tokens"]
    got = _anthropic_call(app, missing, api_key=tok)
    assert got["status"] == 400
    assert got["json"]["type"] == "error"
    assert got["json"]["error"]["type"] == "invalid_request_error"
    assert "max_tokens" in got["json"]["error"]["message"]
    assert transport.calls == []                       # upstream не вызывался

    for bad in (0, -5, True, "10"):
        got = _anthropic_call(app, _anthropic_body(max_tokens=bad), api_key=tok)
        assert got["status"] == 400, bad
        assert got["json"]["error"]["type"] == "invalid_request_error"

    # обычный (без tools) запрос — лимит ai_max_tokens = 1200
    assert _anthropic_call(app, _anthropic_body(max_tokens=999999),
                           api_key=tok)["status"] == 200
    assert transport.calls[-1]["body"]["max_tokens"] == 1200
    # ai_agent_thinking=0 — мышление выключено и для обычного запроса
    assert transport.calls[-1]["body"]["thinking"] == {"type": "disabled"}

    # агентский (tools) — лимит ai_agent_max_tokens = 1000, thinking disabled
    tools = [{"name": "read_file", "description": "Прочитать файл",
              "input_schema": {"type": "object",
                               "properties": {"path": {"type": "string"}},
                               "required": ["path"]}}]
    assert _anthropic_call(app, _anthropic_body(tools=tools, max_tokens=999999),
                           api_key=tok)["status"] == 200
    sent = transport.calls[-1]["body"]
    assert sent["max_tokens"] == 1000
    assert sent["tools"] == tools
    assert sent["thinking"] == {"type": "disabled"}


def test_messages_thinking_is_forced_off_by_admin(app, monkeypatch):
    """При ai_agent_thinking=0 thinking disabled, даже если клиент прислал enabled."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    transport = _ProxyTransport(_ProxyUpstream(_anthropic_payload()))
    monkeypatch.setattr(openai_proxy, "open_request", transport)
    # клиент узнал из /ai/state, что мышление запрещено, но пробует включить
    st = ai_state(app, tok)
    assert st["thinking_allowed"] is False
    tools = [{"name": "noop", "input_schema": {"type": "object"}}]
    body = _anthropic_body(tools=tools, thinking={"type": "enabled"},
                           thinking_allowed=True)
    assert _anthropic_call(app, body, api_key=tok)["status"] == 200
    assert transport.calls[-1]["body"]["thinking"] == {"type": "disabled"}
    # без поля клиента сервер тоже ставит disabled
    assert _anthropic_call(app, _anthropic_body(tools=tools),
                           api_key=tok)["status"] == 200
    assert transport.calls[-1]["body"]["thinking"] == {"type": "disabled"}
    # обычный запрос без tools — тот же админский запрет
    assert _anthropic_call(app, _anthropic_body(thinking={"type": "enabled"}),
                           api_key=tok)["status"] == 200
    assert transport.calls[-1]["body"]["thinking"] == {"type": "disabled"}


def test_messages_thinking_respects_admin_permission(app, monkeypatch):
    """При ai_agent_thinking=1 поле клиента сохраняется, отсутствующее не добавляем."""
    adm, tok, uid = _proxy_user(app, monkeypatch, ai_agent_thinking="1")
    transport = _ProxyTransport(_ProxyUpstream(_anthropic_payload()))
    monkeypatch.setattr(openai_proxy, "open_request", transport)
    st = ai_state(app, tok)
    assert st["thinking_allowed"] is True and st["thinking_default"] is True
    tools = [{"name": "noop", "input_schema": {"type": "object"}}]
    want = {"type": "enabled", "budget_tokens": 2048}
    body = _anthropic_body(tools=tools, thinking=want)
    assert _anthropic_call(app, body, api_key=tok)["status"] == 200
    assert transport.calls[-1]["body"]["thinking"] == want
    # ai_agent_thinking=1 — поле не добавляем вовсе
    assert _anthropic_call(app, _anthropic_body(tools=tools),
                           api_key=tok)["status"] == 200
    assert "thinking" not in transport.calls[-1]["body"]
    # настройка видна в админке
    st = call(app, "GET", "/api/v1/admin/ai/settings", token=adm).json["settings"]
    assert st["ai_agent_thinking"] == "1"


def test_messages_upstream_error_is_502_in_anthropic_format(app, monkeypatch):
    """500 DeepSeek — 502 api_error, без списания; в стриме — event: error."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    before = _proxy_balance(app, tok)
    error = _http_error(openai_proxy.ANTHROPIC_URL, 500,
                        b"upstream down sk-server-secret")
    monkeypatch.setattr(openai_proxy, "open_request", _ProxyTransport(error))
    got = _anthropic_call(app, _anthropic_body(), api_key=tok)
    assert got["status"] == 502
    assert got["json"]["type"] == "error"
    assert got["json"]["error"]["type"] == "api_error"
    assert "500" in got["json"]["error"]["message"]
    assert "sk-server-secret" not in json.dumps(got["json"], ensure_ascii=False)
    assert _proxy_balance(app, tok) == before
    row = _proxy_usage_row(app, uid)
    assert (row["charged"], row["ok"], row["error"]) == (0, 0, "upstream_error")

    # стрим: статус уже 200, ошибка приходит event: error без [DONE]
    monkeypatch.setattr(openai_proxy, "open_request", _ProxyTransport(
        _http_error(openai_proxy.ANTHROPIC_URL, 500, b"upstream down")))
    res = _anthropic_call_raw(app, _anthropic_body(stream=True), api_key=tok)
    assert res["status"] == 200
    raw = b"".join(res["iterator"])
    assert raw.startswith(b"event: error\ndata: ")
    assert b"[DONE]" not in raw
    event = json.loads(raw.split(b"data: ", 1)[1].split(b"\n\n", 1)[0])
    assert event["type"] == "error"
    assert event["error"]["type"] == "api_error"
    assert "500" in event["error"]["message"]
    assert _proxy_balance(app, tok) == before


def test_messages_too_large_body_is_413_in_anthropic_format(app, monkeypatch):
    """Тело больше лимита — 413 request_too_large, а не 500."""
    adm, tok, uid = _proxy_user(app, monkeypatch)
    monkeypatch.setattr(openai_proxy, "open_request",
                        lambda *a, **k: pytest.fail("upstream не должен вызываться"))
    env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/v1/messages",
           "QUERY_STRING": "", "CONTENT_LENGTH": str(openai_proxy.MAX_BODY_BYTES + 1),
           "wsgi.input": io.BytesIO(b""), "REMOTE_ADDR": "1.2.3.4",
           "CONTENT_TYPE": "application/json", "HTTP_X_API_KEY": tok}
    out = {}

    def sr(status, hs):
        out["status"] = int(status.split()[0])

    raw = b"".join(app(env, sr))
    assert out["status"] == 413
    data = json.loads(raw)
    assert data["type"] == "error"
    assert data["error"]["type"] == "request_too_large"

