"""AI-ассистент: клиент API, история переписки и окно чата.

Сервер AI ещё может быть не обновлён, поэтому здесь подставной API: тесты
проверяют контракт клиента и поведение окна без сети.
"""
import gc
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from photogrid.account import ai                                  # noqa: E402
from photogrid.account import ai_store                            # noqa: E402
from photogrid.account.api import ApiError, NetworkError          # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_appdata(tmp_path, monkeypatch):
    """Все тесты модуля — со своим %APPDATA%: реальная история не мигрирует."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    return tmp_path / "appdata"

STATE = {
    "enabled": True,
    "balance": 42000,
    "model": "deepseek-flash",
    "thinking_allowed": True,
    "thinking_default": False,
    "models": [{"id": "deepseek-flash", "price_per_million": 150}],
    "min_charge": 500,
    "rub_per_million": 150,
    "pay": {"details": "Сбербанк: 2202 2000 0000 0000", "contact": "@buro"},
    "requests": [],
}


class FakeApi:
    """Подставной ApiClient: запоминает вызовы и отдаёт заданные ответы."""

    def __init__(self):
        self.calls = []
        self.state_data = json.loads(json.dumps(STATE))
        self.chat_data = {"reply": "Ответ модели",
                          "usage": {"in": 850, "out": 420, "charged": 2530},
                          "balance": 39470}
        self.topup_data = {"id": 3, "amount_rub": 300, "tokens": 2000000,
                           "status": "pending", "ts": time.time(),
                           "note": "", "user_id": 1}
        self.status_data = {"ok": True, "version": "9.9.9"}
        self.error = None
        # Очередь ошибок для /ai/chat: позволяет проверить fallback-повтор.
        self.error_queue = []
        self.topup_request = None

    def request(self, method, path, data=None, query=None, timeout=None, **kwargs):
        self.calls.append({"method": method, "path": path, "data": data,
                           "timeout": timeout})
        if path == "/status":
            return json.loads(json.dumps(self.status_data))
        if path == "/ai/state":
            return json.loads(json.dumps(self.state_data))
        if path == "/ai/chat":
            if self.error_queue:
                raise self.error_queue.pop(0)
            if self.error is not None:
                raise self.error
            return dict(self.chat_data)
        if path == "/ai/topup":
            self.topup_request = data
            return dict(self.topup_data)
        raise ApiError(404, "http_404", "Not found")


class FakeSession:
    def __init__(self, api):
        self.api = api
        self.token = "test-token"

    def track(self, *args, **kwargs):
        pass


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Клиент с подставным API и историей во временной папке APPDATA."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    api = FakeApi()
    return ai.AiClient(FakeSession(api)), api, tmp_path


# ------------------------------------------------------------------ клиент
def test_history_path_is_appdata_photoenjoyer(client):
    client, _api, tmp = client
    assert client.history_path() == (tmp / "appdata" / "PhotoEnjoyer"
                                     / "ai_history.json")


def test_successful_chat_sends_context_and_returns_reply(client):
    client, api, _ = client
    data = client.chat([{"role": "user", "content": "Привет"}], max_tokens=300)
    assert data["reply"] == "Ответ модели"
    assert data["balance"] == 39470
    call = api.calls[-1]
    assert call["method"] == "POST" and call["path"] == "/ai/chat"
    assert call["data"]["messages"] == [{"role": "user", "content": "Привет"}]
    assert call["data"]["max_tokens"] == 300
    assert call["timeout"] >= 30            # модели нужно время подумать


def test_chat_trims_context_to_last_20_messages(client):
    client, api, _ = client
    messages = []
    for index in range(15):
        messages.append({"role": "user", "content": f"вопрос {index}"})
        messages.append({"role": "assistant", "content": f"ответ {index}"})
    messages.append({"role": "user", "content": "последний"})
    client.chat(messages)
    sent = api.calls[-1]["data"]["messages"]
    assert len(sent) == 20 and sent[-1]["content"] == "последний"
    assert sent[0]["content"] == "ответ 5"


def test_chat_rejects_empty_or_too_long_message(client):
    client, _api, _ = client
    with pytest.raises(ai.AiError) as err:
        client.chat([])
    assert err.value.code == "bad_messages"
    with pytest.raises(ai.AiError):
        client.chat([{"role": "user", "content": "x" * 8001}])


@pytest.mark.parametrize("error,code,needle", [
    (ApiError(402, "no_balance", "нет баланса"), "no_balance", "Пополнить"),
    (ApiError(503, "ai_disabled", "выкл"), "ai_disabled", "отключён"),
    (ApiError(429, "rate_limited", "часто"), "rate_limited", "Подождите"),
    (ApiError(502, "upstream_error", "upstream"), "upstream_error", "DeepSeek"),
    (ApiError(404, "http_404", "Not found"), "not_updated",
     "после обновления сервера"),
    (NetworkError("нет сети"), "network", "Нет связи"),
])
def test_server_errors_become_human_messages(client, error, code, needle):
    client, api, _ = client
    api.error = error
    with pytest.raises(ai.AiError) as err:
        client.chat([{"role": "user", "content": "вопрос"}])
    assert err.value.code == code
    assert needle in err.value.message
    assert err.value.blocking == (code in ai.BLOCKING_CODES)


def test_stream_break_detection_is_narrow():
    """Обрыв потока отличается от «нет сети», 402 и 429."""
    assert ai.is_stream_break(NetworkError("Connection reset by peer"))
    assert ai.is_stream_break(NetworkError("timed out reading"))
    assert ai.is_stream_break(ApiError(502, "upstream_error", "upstream"))
    assert not ai.is_stream_break(NetworkError("нет сети"))
    assert not ai.is_stream_break(ApiError(402, "no_balance", "нет баланса"))
    assert not ai.is_stream_break(ApiError(429, "rate_limited", "часто"))
    assert not ai.is_stream_break(None)


def test_chat_retries_without_stream_after_connection_reset(client):
    """Обрыв: тот же запрос повторяется с stream=False, лента узнаёт об этом."""
    client, api, _ = client
    api.error_queue = [NetworkError("Connection reset by peer")]
    notes = []
    data = client.chat([{"role": "user", "content": "Вопрос"}],
                       on_fallback=notes.append)
    assert data["reply"] == "Ответ модели"
    assert data["stream_fallback"] is True
    assert notes and "повторяю без потока" in notes[0].lower()
    assert len(api.calls) == 2
    assert api.calls[0]["data"].get("stream") is None
    assert api.calls[1]["data"]["stream"] is False
    assert api.calls[1]["data"]["messages"] == api.calls[0]["data"]["messages"]


def test_chat_fallback_failure_adds_vpn_advice_and_flag(client):
    """Повтор тоже оборвался: один повтор и понятная ошибка с VPN."""
    client, api, _ = client
    api.error_queue = [NetworkError("timed out reading"),
                       NetworkError("connection aborted")]
    with pytest.raises(ai.AiError) as err:
        client.chat([{"role": "user", "content": "Вопрос"}])
    assert len(api.calls) == 2
    assert "VPN" in err.value.message
    assert err.value.data.get("stream_fallback_failed") is True


def test_chat_upstream_502_is_retried_once(client):
    client, api, _ = client
    api.error_queue = [ApiError(502, "upstream_error", "DeepSeek недоступен"),
                       ApiError(502, "upstream_error", "DeepSeek недоступен")]
    with pytest.raises(ai.AiError) as err:
        client.chat([{"role": "user", "content": "Вопрос"}])
    assert err.value.code == "upstream_error"
    assert "DeepSeek" in err.value.message and "VPN" in err.value.message
    assert err.value.data.get("stream_fallback_failed") is True


def test_chat_generic_network_and_client_errors_are_not_retried(client):
    """«Нет сети» и 400 не считаются обрывом потока — повтора нет."""
    for error in (NetworkError("нет сети"),
                  ApiError(400, "bad_messages", "плохой запрос")):
        ai_client, api, _ = client
        api.calls.clear()
        api.error_queue = [error]
        with pytest.raises(ai.AiError):
            ai_client.chat([{"role": "user", "content": "Вопрос"}])
        assert len(api.calls) == 1


def test_diagnostics_returns_all_steps_and_ok_verdict():
    """Диагностика: DNS → TCP → HTTPS → AI → поток, все шаги с временем."""
    calls = []

    class Api:
        base = "https://api.example"
        token = "t"
        _ctx = None

        def request(self, method, path, data=None, timeout=None):
            calls.append(path)
            if path == "/status":
                return {"ok": True, "version": "9.9.9"}
            if path == "/ai/state":
                return {"balance": 12345, "model": "deepseek-flash"}
            raise AssertionError(path)

    report = ai.diagnose_network(
        Api(), model="deepseek-flash",
        dns_resolver=lambda host, port, timeout: ["1.2.3.4"],
        tcp_connector=lambda host, port, timeout: "ok",
        stream_probe=lambda api, host, port, timeout, model: {
            "ok": True, "detail": "первый байт потока"})
    assert [step["id"] for step in report["steps"]] == list(ai.DIAG_STEP_ORDER)
    assert all(step["ok"] and not step["skipped"] for step in report["steps"])
    assert report["verdict"] == "network_ok"
    assert report["verdict_text"] == "Сеть в порядке"
    assert calls == ["/status", "/ai/state"]
    assert all(isinstance(step["ms"], int) for step in report["steps"])


def test_diagnostics_server_down_skips_later_steps():
    """DNS не прошёл: остальные шаги пропущены, вердикт «сервер недоступен»."""
    def broken_dns(host, port, timeout):
        raise OSError("Name or service not known")

    tcp_calls = []
    report = ai.diagnose_network(
        SimpleNamespace(base="https://api.example", token="t"),
        dns_resolver=broken_dns,
        tcp_connector=lambda *args: tcp_calls.append(args),
        stream_probe=lambda *args: {"ok": True})
    steps = {step["id"]: step for step in report["steps"]}
    assert report["verdict"] == "server_down"
    assert report["verdict_text"] == "Сервер недоступен"
    assert steps["dns"]["ok"] is False
    for step_id in ("tcp", "status", "state", "stream"):
        assert steps[step_id]["skipped"] is True
    assert tcp_calls == []


def test_diagnostics_stream_break_verdict():
    """Короткие запросы прошли, поток оборвался — вердикт про поток."""
    class Api:
        base = "https://api.example"
        token = "t"
        _ctx = None

        def request(self, method, path, data=None, timeout=None):
            if path == "/status":
                return {"ok": True, "version": "9.9.9"}
            return {"balance": 1000, "model": "deepseek-flash"}

    report = ai.diagnose_network(
        Api(),
        dns_resolver=lambda *args: ["1.2.3.4"],
        tcp_connector=lambda *args: "ok",
        stream_probe=lambda *args: {"ok": False,
                                    "detail": "TimeoutError: timed out"})
    assert report["verdict"] == "stream_broken"
    assert "Поток обрывается" in report["verdict_text"]
    assert report["steps"][-1]["ok"] is False


def test_diagnostics_without_server_address_is_safe():
    report = ai.diagnose_network(None)
    assert report["verdict"] == "server_down"
    assert report["steps"][0]["id"] == "dns"
    assert report["steps"][0]["skipped"] is False


def test_topup_creates_request_with_amount_and_note(client):
    client, api, _ = client
    result = client.topup(300, "оплатил переводом")
    # сервер возвращает саму заявку (status=pending), а не обёртку
    assert result["status"] == "pending" and result["tokens"] == 2_000_000
    assert api.topup_request == {"amount_rub": 300, "note": "оплатил переводом"}
    with pytest.raises(ai.AiError) as err:
        client.topup(0)
    assert err.value.code == "bad_amount"


def test_topup_server_bad_amount_keeps_server_text():
    """400 bad_amount от сервера — про сумму, а не про сообщения чата."""
    err = ai.human_error(ApiError(400, "bad_amount",
                                  "Сумма пополнения — от 1 до 100000 ₽"))
    assert err.code == "bad_amount" and "100000" in err.message
    plain = ai.human_error(ApiError(400, "bad_request", ""))
    assert plain.code == "bad_messages" and "длинное" in plain.message


def test_formatting_helpers():
    assert ai.format_number(1234567) == "1 234 567"
    assert ai.format_balance(42000, 150) == "42 000 токенов · ≈ 6,3 ₽"
    assert ai.tokens_for_rub(300, 150) == 2_000_000
    assert ai.tokens_for_rub(0, 150) == 0


# ----------------------------------------------------------------- история
def test_history_saved_loaded_and_trimmed_to_30(client):
    client, _api, _ = client
    for index in range(20):
        client.remember(f"вопрос {index}", f"ответ {index}")
    path = client.history_path()
    assert path.exists()
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert len(raw) == ai.HISTORY_LIMIT == 30
    assert raw[-1] == {"role": "assistant", "content": "ответ 19"}
    loaded = client.load_history()
    assert len(loaded) == 30 and loaded[0]["role"] == "user"
    # атомарная запись не оставляет временных файлов рядом
    assert [p.name for p in path.parent.iterdir()] == [ai.HISTORY_NAME]


def test_broken_history_is_ignored(client):
    client, _api, _ = client
    path = client.history_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{это не json", encoding="utf-8")
    assert client.load_history() == []
    client.remember("вопрос", "ответ")
    assert client.load_history() == [
        {"role": "user", "content": "вопрос"},
        {"role": "assistant", "content": "ответ"},
    ]


# -------------------------------------------------------------------- окно
tk = pytest.importorskip("tkinter")

from photogrid.screens import ai_chat                              # noqa: E402
from photogrid.screens.ai_chat import (                             # noqa: E402
    MODE_AGENT, MODE_CHAT, AiChatPanel, AttachmentError,
    agent_content_blocks, agent_prompt, append_attachment,
    attachment_chip_text, compose_chat_text, expand_dropped_paths,
    load_attachment,
)
from photogrid.screens import ai_hud                                # noqa: E402
from photogrid.screens.ai_hud import HUD                            # noqa: E402
from photogrid.theme import DARK                                   # noqa: E402


def pump(root, seconds=0.2):
    end = time.time() + seconds
    while time.time() < end:
        root.update()
        time.sleep(0.005)


def pump_until(root, condition, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        root.update()
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class FakeConfig(dict):
    """Конфиг приложения для тестов: помнит, сколько раз сохраняли."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.saved = 0

    def save(self):
        self.saved += 1


class FakeAiClient:
    """Подставной клиент для панели: без сети и без записи истории на диск."""

    def __init__(self, state, history=None, reply="Ответ модели",
                 chat_error=None, balance_after=None):
        self.state_data = json.loads(json.dumps(state))
        self.history = list(history or [])
        self.reply = reply
        self.chat_error = chat_error
        self.balance_after = (state.get("balance") if balance_after is None
                              else balance_after)
        self.sent = []
        self.saved = []
        self.topup_calls = []
        self.diag_report = None

    def state(self):
        return json.loads(json.dumps(self.state_data))

    def chat(self, messages, max_tokens=None, on_fallback=None):
        self.sent = list(messages)
        if self.chat_error is not None:
            raise self.chat_error
        return {"reply": self.reply, "usage": {"in": 10, "out": 20, "charged": 90},
                "balance": self.balance_after}

    def diagnostics(self, model=None):
        # Тесты UI подменяют отчёт: реальная сеть здесь не нужна.
        return self.diag_report or {
            "ok": True, "verdict": "network_ok",
            "verdict_text": "Сеть в порядке",
            "steps": [
                {"id": "dns", "title": "DNS", "ok": True, "skipped": False,
                 "ms": 4, "detail": "api.ecoburo.ru → 1.2.3.4"},
                {"id": "tcp", "title": "TCP 443", "ok": True, "skipped": False,
                 "ms": 11, "detail": "соединение установлено"},
            ],
        }

    def topup(self, amount_rub, note=""):
        self.topup_calls.append((amount_rub, note))
        # как настоящий сервер: ответ — сама заявка, без обёртки request
        return {"id": 9, "amount_rub": amount_rub,
                "tokens": ai.tokens_for_rub(amount_rub, 150),
                "status": "pending", "ts": time.time(), "note": note}

    def load_history(self):
        return list(self.history)

    def save_history(self, messages):
        self.saved = list(messages)
        return True


class FakeAgentEngine:
    """Подставной движок агента: сценарий задаётся функцией run_hook(engine).

    Колбэки приходят от панели теми же словами, что у настоящего AgentEngine,
    поэтому тест проверяет именно проводку «поток → очередь → Tk».
    """

    def __init__(self, run_hook=None):
        self.run_hook = run_hook
        self.started = 0
        self.stops = 0
        self.closed = 0
        self.forgotten = 0
        self.runs = []
        self.answers = []
        self.kwargs = {}
        self.on_event = None
        self.on_approval = None
        self.on_done = None
        self.on_error = None

    def start(self):
        self.started += 1

    def run(self, prompt):
        self.runs.append(prompt)
        if self.run_hook is not None:
            self.run_hook(self)

    def stop(self):
        self.stops += 1

    def close(self):
        self.closed += 1

    def forget_approvals(self):
        self.forgotten += 1


def bind_engine(engine):
    """Фабрика движка: панель передаёт колбэки, тест держит сам движок."""
    def factory(**kwargs):
        engine.kwargs = dict(kwargs)
        engine.on_event = kwargs["on_event"]
        engine.on_approval = kwargs["on_approval"]
        engine.on_done = kwargs["on_done"]
        engine.on_error = kwargs["on_error"]
        return engine
    return factory


class EngineFactory:
    """Фабрика, создающая новый FakeAgentEngine на каждый чат/запрос."""

    def __init__(self, reply="Готово"):
        self.reply = reply
        self.engines = []

    def __call__(self, **kwargs):
        engine = FakeAgentEngine(
            lambda e, text=self.reply: e.on_done({"text": text}))
        engine.kwargs = dict(kwargs)
        engine.on_event = kwargs["on_event"]
        engine.on_approval = kwargs["on_approval"]
        engine.on_done = kwargs["on_done"]
        engine.on_error = kwargs["on_error"]
        self.engines.append(engine)
        return engine


def agent_panel(root, engine, tmp_path, **kwargs):
    """Панель сразу в режиме «Агент» с временными папками и без сети."""
    kwargs.setdefault("mode", MODE_AGENT)
    kwargs.setdefault("mode_file", tmp_path / "ai_mode.json")
    kwargs.setdefault("workspace", tmp_path / "workspace")
    kwargs.setdefault("home_dir", tmp_path / "agent-home")
    kwargs.setdefault("engine_factory", bind_engine(engine))
    return _panel(root, FakeAiClient(STATE), **kwargs)


@pytest.fixture(scope="module")
def root():
    """Один Tk-корень на весь модуль: частая пересборка Tk на Windows хрупкая."""
    try:
        window = tk.Tk()
    except tk.TclError:
        pytest.skip("нет дисплея")
    window.withdraw()
    yield window
    try:
        window.destroy()
    except tk.TclError:
        pass
    # Собираем циклы виджетов в главном потоке: иначе сборщик может дойти до
    # них из фонового потока и удалить Tk-интерпретатор не в том потоке.
    gc.collect()


def _panel(root, client, history=None, session=None, **kwargs):
    client.history = list(history or [])
    # Старые тесты проверяют именно чат: режим не должен зависеть от
    # сохранённого у разработчика ai_mode.json.
    kwargs.setdefault("mode", "chat")
    panel = AiChatPanel(root, DARK, session, lambda: None, client=client, **kwargs)
    panel.pack()
    return panel


def _bubble_texts(panel):
    out = []
    for widget in panel._bubbles:
        try:
            out.append(widget.get("1.0", "end-1c"))
        except tk.TclError:
            continue
    return out


def _widget_texts(widget):
    """Все подписи внутри контейнера (для отчёта диагностики)."""
    out = []
    try:
        if widget.winfo_class() == "Label":
            out.append(str(widget.cget("text")))
        for child in widget.winfo_children():
            out.extend(_widget_texts(child))
    except tk.TclError:
        pass
    return out


def test_panel_draws_balance_and_greeting(root):
    client = FakeAiClient(STATE)
    panel = _panel(root, client)
    assert pump_until(root, lambda: panel.balance == 42000)
    assert "42 000 t" in panel.balance_label.cget("text")
    assert "6,3 ₽" in panel.balance_label.cget("text")
    assert panel.input.cget("state") == "normal"
    assert not panel.blocked
    assert panel.title_label.cget("text") == "ECO BURO"
    assert panel.wordmark.ai_canvas is not None
    assert any("Здравствуйте" in text for text in _bubble_texts(panel))
    # пузырь получил реальную высоту после переноса, а не схлопнулся в строку
    assert panel._bubbles[0].winfo_height() > 20
    panel.destroy()


def test_panel_zero_balance_blocks_input_and_shows_banner(root):
    zero = dict(STATE, balance=0)
    panel = _panel(root, FakeAiClient(zero))
    assert pump_until(root, lambda: panel.blocked)
    assert panel.input.cget("state") == "disabled"
    assert panel.banner.winfo_manager() != ""          # баннер показан
    assert "Закончились токены" in panel.banner_title.cget("text")
    assert panel.banner_topup.winfo_manager() != ""     # кнопка пополнения есть
    assert not panel.btn_send.is_enabled()
    panel.destroy()


def test_panel_402_blocks_input_with_banner(root):
    err = ai.AiError("no_balance", ai.MESSAGES["no_balance"], status=402)
    client = FakeAiClient(STATE, chat_error=err)
    panel = _panel(root, client)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Вопрос")
    panel.send()
    assert pump_until(root, lambda: panel.blocked)
    assert panel.input.cget("state") == "disabled"
    assert "Закончились токены" in panel.banner_title.cget("text")
    assert any(ai.MESSAGES["no_balance"] in text for text in _bubble_texts(panel))
    panel.destroy()


def test_panel_503_and_404_show_human_text_and_block(root):
    for error, needle in (
            (ai.AiError("ai_disabled", ai.MESSAGES["ai_disabled"], status=503),
             "отключён"),
            (ai.AiError("not_updated", ai.MESSAGES["not_updated"], status=404),
             "после обновления сервера")):
        client = FakeAiClient(STATE, chat_error=error)
        panel = _panel(root, client)
        assert pump_until(root, lambda p=panel: p.balance == 42000)
        panel.input.insert("1.0", "Вопрос")
        panel.send()
        assert pump_until(root, lambda p=panel: p.blocked)
        assert panel.banner.winfo_manager() != ""
        assert any(needle in text for text in _bubble_texts(panel))
        assert panel.input.cget("state") == "disabled"
        # при отключённом AI и старом сервере пополнение не предлагается
        assert panel.banner_topup.winfo_manager() == ""
        panel.destroy()


def test_panel_successful_reply_adds_bubbles_and_updates_balance(root):
    client = FakeAiClient(STATE, balance_after=39470)
    panel = _panel(root, client)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Сколько стоит экспертиза?")
    panel.send()
    assert pump_until(root, lambda: "Ответ модели" in _bubble_texts(panel))
    assert panel.balance == 39470
    assert "39 470 t" in panel.balance_label.cget("text")
    assert "5,9 ₽" in panel.balance_label.cget("text")
    assert client.sent[-1] == {"role": "user",
                               "content": "Сколько стоит экспертиза?"}
    # оба сообщения сохранены в истории активного чата и на диске
    chat = panel._active_chat()
    assert [m["role"] for m in chat["messages"]] == ["user", "assistant"]
    assert chat["messages"][0]["text"] == "Сколько стоит экспертиза?"
    saved = ai_store.load("guest")
    assert [m["role"] for m in saved["chats"][0]["messages"]] == ["user", "assistant"]
    assert panel.input.cget("state") == "normal"
    panel.destroy()


def test_panel_restores_history_from_store(root):
    data = ai_store.empty_data()
    chat = ai_store.new_chat(data, "chat")
    ai_store.append_message(data, chat["id"],
                            {"role": "user", "text": "Старый вопрос"})
    ai_store.append_message(data, chat["id"],
                            {"role": "assistant", "text": "Старый ответ"})
    ai_store.save("guest", data)
    panel = _panel(root, FakeAiClient(STATE))
    pump(root, 0.2)
    assert _bubble_texts(panel) == ["Старый вопрос", "Старый ответ"]
    assert panel._active_chat()["title"] == "Старый вопрос"
    panel.destroy()


def test_topup_dialog_shows_details_preview_and_creates_request(root):
    client = FakeAiClient(dict(STATE, requests=[
        {"id": 1, "amount_rub": 100, "tokens": 666666, "status": "pending",
         "ts": time.time()},
        {"id": 2, "amount_rub": 200, "tokens": 1333333, "status": "approved",
         "ts": time.time()},
    ]))
    panel = _panel(root, client)
    assert pump_until(root, lambda: panel.balance == 42000)
    dialog = panel.open_topup()
    pump(root, 0.2)
    assert dialog is not None and dialog.winfo_exists()
    assert dialog.get_amount_text() == "300"
    assert "2 000 000" in dialog.preview.cget("text")
    assert "Сбербанк" in dialog.details_label.cget("text")
    dialog.set_amount("150")
    pump(root, 0.1)
    assert "1 000 000" in dialog.preview.cget("text")
    dialog.btn_paid._invoke()
    assert pump_until(root, lambda: bool(client.topup_calls))
    assert client.topup_calls == [(150, "")]
    assert pump_until(root, lambda: "создана" in dialog.status.cget("text"))
    dialog.close()
    pump(root, 0.1)
    assert panel._topup_dialog is None
    panel.destroy()


def test_topup_dialog_fallback_without_details(root):
    state = dict(STATE, pay={})
    panel = _panel(root, FakeAiClient(state))
    assert pump_until(root, lambda: panel.balance == 42000)
    dialog = panel.open_topup()
    pump(root, 0.1)
    assert "Реквизиты уточняйте у администратора" in dialog.details_label.cget("text")
    dialog.close()
    panel.destroy()


# ------------------------------------------------------------- режим «Агент»
def test_mode_switch_is_persisted_and_swaps_agent_bar(root, tmp_path):
    mode_file = tmp_path / "ai_mode.json"
    panel = _panel(root, FakeAiClient(STATE), mode="chat", mode_file=mode_file,
                   workspace=tmp_path / "ws", home_dir=tmp_path / "home")
    pump(root, 0.1)
    assert panel.mode == "chat"
    assert panel.agent_bar.winfo_manager() == ""        # строка агента скрыта
    assert panel.typing.winfo_manager() == ""

    panel.set_mode("chat")                              # повторный клик — no-op
    assert panel.mode == "chat"

    panel.set_mode(MODE_AGENT)
    pump(root, 0.2)
    assert panel.mode == MODE_AGENT
    assert panel.agent_bar.winfo_manager() != ""        # строка агента показана
    # Подписи под вордмарком и композером убраны; вместо второй — строка в «Пульте».
    assert getattr(panel, "subtitle_label", None) is None
    assert getattr(panel, "warning", None) is None
    assert "этом ПК" in panel.insp_local_note.cget("text")
    assert "Рабочая папка" in panel.workspace_label.cget("text")
    saved = json.loads(mode_file.read_text(encoding="utf-8"))
    assert saved["mode"] == MODE_AGENT
    assert saved["workspace"] == str(tmp_path / "ws")
    # приветствие агента добавилось в ту же ленту
    assert any("Режим «Агент»" in text for text in _bubble_texts(panel))
    panel.destroy()

    # новый экземпляр без явного mode читает сохранённый режим
    again = _panel(root, FakeAiClient(STATE), mode=None, mode_file=mode_file,
                   workspace=tmp_path / "ws", home_dir=tmp_path / "home")
    pump(root, 0.15)
    assert again.mode == MODE_AGENT
    assert again.agent_bar.winfo_manager() != ""
    again.set_mode("chat")
    pump(root, 0.1)
    assert again.mode == "chat"
    assert again.agent_bar.winfo_manager() == ""
    assert json.loads(mode_file.read_text(encoding="utf-8"))["mode"] == "chat"
    again.destroy()


def test_agent_streams_text_into_single_bubble(root, tmp_path):
    gate = threading.Event()

    def run(engine):
        engine.on_event({"type": "status", "state": "thinking"})
        engine.on_event({"type": "text", "text": "Сначала "})
        gate.wait(5)
        engine.on_event({"type": "text", "text": "потом"})
        engine.on_done({"text": "Сначала потом"})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Проверь папку")
    panel.send()

    # первый кусок уже в пузыре, второй ещё нет — текст именно дописывается
    assert pump_until(root, lambda: any("Сначала" in t for t in _bubble_texts(panel)))
    assert panel._agent_busy
    assert panel.btn_stop.winfo_manager() != ""
    # Текст уже пошёл — фаза «Отвечает…»; таймер ответа пошёл с первого
    # текста, а не с отправки.
    assert "Отвечает" in panel.agent_status.cget("text")
    assert [t for t in _bubble_texts(panel) if "Сначала" in t] == ["Сначала "]
    assert not any("потом" in t for t in _bubble_texts(panel))

    gate.set()
    assert pump_until(root, lambda: any("Сначала потом" in t
                                        for t in _bubble_texts(panel)))
    assert pump_until(root, lambda: not panel._agent_busy)
    assert panel.agent_status.cget("text").startswith("Готово")
    assert panel.btn_stop.winfo_manager() == ""
    assert engine.runs == ["Проверь папку"] and engine.started == 1

    kwargs = engine.kwargs
    assert kwargs["workspace"] == tmp_path / "workspace"
    assert kwargs["home"] == tmp_path / "agent-home"
    assert kwargs["max_tokens"] == 8192
    assert kwargs["model"] == "deepseek-flash"
    assert kwargs["session"] is None
    assert (tmp_path / "workspace").is_dir()
    panel.destroy()


def test_agent_tool_events_create_cards_with_status_and_short_args(root, tmp_path):
    long_path = "C:/очень/длинный/путь/" + "x" * 120

    def run(engine):
        engine.on_event({"type": "tool", "phase": "start", "name": "read_file",
                         "args": {"path": long_path, "offset": 1}})
        engine.on_event({"type": "tool", "phase": "end", "name": "read_file",
                         "args": {"path": long_path},
                         "result": "строка 1\nстрока 2"})
        engine.on_event({"type": "tool", "phase": "start", "name": "write_file",
                         "args": {"path": "out.txt"}})
        engine.on_event({"type": "tool", "phase": "end", "name": "write_file",
                         "args": {"path": "out.txt"}, "result": "готово"})
        engine.on_done({})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Прочитай и запиши")
    panel.send()
    assert pump_until(root, lambda: len(panel._tool_cards) == 2
                      and not panel._agent_busy)

    first, second = panel._tool_cards
    assert first.name == "read_file" and second.name == "write_file"
    assert first.title_label.cget("text") == "Прочитал файл"
    assert first.status_label.cget("text") == "ГОТОВО"
    assert first.args_label.cget("text").startswith("Аргументы: ")
    assert "\n" not in first.args_label.cget("text")
    assert "…" in first.args_label.cget("text")          # длинный путь обрезан
    assert "Результат:" in first.result_label.cget("text")
    assert "строка 1 строка 2" in first.result_label.cget("text")
    assert "Результат:" in second.result_label.cget("text")
    # карточки действительно лежат в ленте
    assert first.frame.winfo_ismapped() or first.frame.winfo_exists()
    panel.destroy()


def test_agent_tool_error_marks_card_failed(root, tmp_path):
    def run(engine):
        engine.on_event({"type": "tool", "phase": "start", "name": "write_file"})
        engine.on_event({"type": "tool", "phase": "end", "name": "write_file",
                         "error": "нет доступа", "result": "Ошибка: нет доступа"})
        engine.on_done({})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Запиши")
    panel.send()
    assert pump_until(root, lambda: bool(panel._tool_cards)
                      and not panel._agent_busy)
    card = panel._tool_cards[0]
    assert card.failed and card.status_label.cget("text") == "ОШИБКА"
    panel.destroy()


@pytest.mark.parametrize("answer,needle", [
    ("once", "Разрешено:"),
    ("today", "Разрешено на сегодня:"),
    ("reject", "Запрещено:"),
])
def test_agent_approval_dialog_returns_choice(root, tmp_path, answer, needle):
    def run(engine):
        value = engine.on_approval({
            "tool": "write_file",
            "reason": "Нужно сохранить отчёт вне рабочей папки",
        })
        engine.answers.append(value)
        engine.on_done({"text": "Готово"})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Сохрани отчёт")
    panel.send()

    assert pump_until(root, lambda: panel._approval_dialog is not None)
    dialog = panel._approval_dialog
    assert dialog.title().startswith("Разрешить действие?")
    assert dialog.tool_label.cget("text") == "write_file"
    assert "DeepSeek Harness" not in dialog.tool_label.cget("text")
    assert "сохранить отчёт" in dialog.reason_label.cget("text")
    assert "Доступ к файлам вне рабочей папки" in dialog.scope_label.cget("text")
    assert dialog.outside is True
    assert dialog.btn_allow is not None and dialog.btn_today is not None
    assert dialog.btn_reject is not None

    dialog.choose(answer)
    assert pump_until(root, lambda: engine.answers == [answer])
    assert pump_until(root, lambda: any(needle in text
                                        for text in _bubble_texts(panel)))
    assert panel._approval_dialog is None
    assert pump_until(root, lambda: not panel._agent_busy)
    panel.destroy()


def test_agent_stop_button_calls_engine_stop(root, tmp_path):
    release = threading.Event()

    def run(engine):
        release.wait(5)

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Долгая задача")
    panel.send()
    assert pump_until(root, lambda: engine.runs == ["Долгая задача"])
    assert panel.btn_stop.winfo_manager() != ""

    panel.btn_stop.invoke()
    pump(root, 0.15)
    assert engine.stops == 1
    assert not panel._agent_busy
    assert "Останов" in panel.agent_status.cget("text")
    assert panel.btn_stop.winfo_manager() == ""
    release.set()
    panel.destroy()


def test_agent_stop_rejects_open_approval(root, tmp_path):
    def run(engine):
        engine.answers.append(engine.on_approval(
            {"tool": "run_shell", "reason": "Нужно выполнить команду"}))

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Выполни команду")
    panel.send()
    assert pump_until(root, lambda: panel._approval_dialog is not None)

    panel.stop_agent()
    assert pump_until(root, lambda: engine.answers == ["reject"])
    assert panel._approval_dialog is None
    assert panel.agent_status.cget("text") == "Остановлено"
    assert engine.stops == 1
    assert any("Запрещено: run_shell" in text for text in _bubble_texts(panel))
    panel.destroy()


# ------------------------------------- блокировка ввода на время хода агента
def test_agent_locks_input_and_ignores_repeated_send(root, tmp_path):
    """Пока идёт ход, поле выключено: Enter и кнопка не шлют «Привет!» снова."""
    gate = threading.Event()

    def run(engine):
        gate.wait(5)
        engine.on_done({"text": "Готово"})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Привет!")
    panel.send()
    assert pump_until(root, lambda: engine.runs == ["Привет!"])
    assert panel._agent_busy
    # поле и кнопки действительно заблокированы
    assert panel.input.cget("state") == "disabled"
    assert not panel.btn_send.is_enabled()
    assert panel.btn_attach.cget("state") == "disabled"

    # Enter и повторная отправка игнорируются — сообщение одно
    assert panel._on_return() == "break"
    panel.send()
    panel.btn_send._invoke()            # кнопка disabled — команда не вызывается
    pump(root, 0.15)
    assert engine.runs == ["Привет!"]
    assert [t for t in _bubble_texts(panel) if t == "Привет!"] == ["Привет!"]

    gate.set()
    assert pump_until(root, lambda: not panel._agent_busy)
    assert panel.input.cget("state") == "normal"
    assert panel.btn_send.is_enabled()
    panel.destroy()


def test_agent_stop_restores_input_state(root, tmp_path):
    release = threading.Event()

    def run(engine):
        release.wait(5)

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Долгая задача")
    panel.send()
    assert pump_until(root, lambda: panel._agent_busy)
    assert panel.input.cget("state") == "disabled"

    panel.btn_stop.invoke()
    pump(root, 0.2)
    assert not panel._agent_busy
    assert panel.input.cget("state") == "normal"
    assert panel.btn_send.is_enabled()
    release.set()
    panel.destroy()


def test_agent_status_shows_elapsed_seconds_and_slow_hint(root, tmp_path):
    """«Думает… 0:37» обновляется раз в секунду, через 3 минуты — подсказка."""
    gate = threading.Event()

    def run(engine):
        engine.on_event({"type": "status", "state": "thinking"})
        gate.wait(5)
        engine.on_done({"text": "Готово"})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Долгая задача")
    panel.send()
    assert pump_until(root, lambda: engine.runs == ["Долгая задача"])
    assert panel._agent_busy

    # «Как будто прошло 37 секунд»: не ждём полминуты в реальном времени.
    panel._agent_started_at = time.monotonic() - 37
    panel._agent_last_event = time.monotonic()
    assert pump_until(root, lambda: "0:37" in panel.agent_status.cget("text"),
                      timeout=3)
    assert panel._agent_tick_job is not None

    # Движок присылает status/slow через 3 минуты — появляется приписка,
    # но ход продолжается (ошибки нет).
    engine.on_event({"type": "status", "state": "slow", "seconds": 181})
    assert pump_until(
        root, lambda: "модель размышляет — это может занять время"
        in panel.agent_status.cget("text"), timeout=3)
    assert panel._agent_busy and panel._agent_phase == "thinking"

    gate.set()
    assert pump_until(root, lambda: not panel._agent_busy)
    # При завершении счётчик сбрасывается и таймер обновления снят.
    assert panel.agent_status.cget("text").startswith("Готово")
    assert panel._agent_tick_job is None
    panel.destroy()


def test_agent_status_switches_to_answering_on_first_text(root, tmp_path):
    """Первый текст: «Думает…» → «Отвечает… 0:12» со своим таймером."""
    gate = threading.Event()

    def run(engine):
        engine.on_event({"type": "status", "state": "thinking"})
        engine.on_event({"type": "text", "text": "Начинаю отвечать"})
        gate.wait(5)
        engine.on_done({"text": "Начинаю отвечать"})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Вопрос")
    panel.send()
    assert pump_until(root, lambda: any("Начинаю отвечать" in text
                                        for text in _bubble_texts(panel)))
    assert panel._agent_phase == "answering"
    assert panel.agent_status.cget("text").startswith("Отвечает")
    # Таймер ответа считается от первого текста, а не от отправки. Рендерим
    # статус сразу: ждать тика — гонка на границе 12→13 секунд.
    panel._agent_started_at = time.monotonic() - 12
    panel._agent_status_render()
    assert "0:12" in panel.agent_status.cget("text")
    assert pump_until(root, lambda: "0:12" in panel.agent_status.cget("text"),
                      timeout=3)

    gate.set()
    assert pump_until(root, lambda: not panel._agent_busy)
    panel.destroy()


def test_agent_ui_watchdog_does_not_fire_before_silence_limit(root, tmp_path,
                                                             monkeypatch):
    """UI-страховка не должна рубить ход раньше 20-минутного лимита движка."""
    # Страховка окна по умолчанию больше жёсткого лимита тишины движка.
    assert ai_chat.AGENT_UI_WATCHDOG_MS > 20 * 60 * 1000
    monkeypatch.setattr(ai_chat, "AGENT_UI_WATCHDOG_MS", 250)
    gate = threading.Event()

    def run(engine):
        engine.on_event({"type": "status", "state": "thinking"})
        gate.wait(5)
        engine.on_done({"text": "Готово"})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Долгая задача")
    panel.send()
    assert pump_until(root, lambda: engine.runs)
    pump(root, 0.15)                     # меньше порога страховки
    assert panel._agent_busy
    assert panel.agent_status.cget("text") != "Ошибка"
    gate.set()
    assert pump_until(root, lambda: not panel._agent_busy)
    panel.destroy()


def test_agent_retrying_shows_engine_restart(root, tmp_path):
    """Событие retrying: «Перезапускаю движок…» и строка в ленте."""
    gate = threading.Event()

    def run(engine):
        engine.on_event({"type": "status", "state": "thinking"})
        engine.on_event({"type": "status", "state": "retrying", "attempt": 1})
        gate.wait(5)
        engine.on_done({"text": "Готово"})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Проверь папку")
    panel.send()

    assert pump_until(root, lambda: "Перезапускаю движок"
                      in panel.agent_status.cget("text"))
    assert any("Рантайм перезапущен, повторяю запрос" in text
               for text in _bubble_texts(panel))

    # После перезапуска движок снова прислал thinking — счётчик вернулся.
    engine.on_event({"type": "status", "state": "thinking"})
    assert pump_until(root, lambda: "Думает" in panel.agent_status.cget("text"))

    gate.set()
    assert pump_until(root, lambda: not panel._agent_busy)
    assert panel.agent_status.cget("text").startswith("Готово")
    panel.destroy()


def test_agent_timeout_error_unblocks_input(root, tmp_path):
    def run(engine):
        engine.on_error({"code": "timeout",
                         "message": "Агент не ответил за 180 секунд."})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Вопрос")
    panel.send()
    assert pump_until(root, lambda: any("не ответил" in text
                                        for text in _bubble_texts(panel)))
    assert panel.agent_status.cget("text") == "Ошибка"
    assert not panel._agent_busy
    assert panel.input.cget("state") == "normal"
    assert panel.btn_send.is_enabled()
    assert panel.btn_retry.winfo_manager() != ""
    panel.destroy()


def test_agent_ui_watchdog_unblocks_hung_run(root, tmp_path, monkeypatch):
    """Движок молчит дольше лимита — окно само снимает «Думает…»."""
    monkeypatch.setattr(ai_chat, "AGENT_UI_WATCHDOG_MS", 120)
    release = threading.Event()

    def run(engine):
        release.wait(5)

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Зависший вопрос")
    panel.send()
    assert pump_until(root, lambda: panel._agent_busy)
    assert pump_until(root, lambda: not panel._agent_busy, timeout=3)
    assert panel.agent_status.cget("text") == "Ошибка"
    assert panel.input.cget("state") == "normal"
    assert panel.btn_retry.winfo_manager() != ""
    assert pump_until(root, lambda: engine.stops >= 1)
    release.set()
    panel.destroy()


def test_agent_ui_watchdog_waits_for_approval(root, tmp_path, monkeypatch):
    """Пока открыт диалог подтверждения, страховка UI не рубит ход."""
    monkeypatch.setattr(ai_chat, "AGENT_UI_WATCHDOG_MS", 400)

    def run(engine):
        engine.answers.append(engine.on_approval({"tool": "write_file"}))
        engine.on_done({"text": "Готово"})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Сохрани отчёт")
    panel.send()
    assert pump_until(root, lambda: panel._approval_dialog is not None)
    pump(root, 0.9)                         # несколько порогов страховки
    assert panel._agent_busy                # человек ещё думает — не таймаут
    assert panel.agent_status.cget("text") != "Ошибка"
    assert panel.btn_stop.winfo_manager() != ""

    panel._approval_dialog.choose("once")
    assert pump_until(root, lambda: engine.answers == ["once"])
    assert pump_until(root, lambda: not panel._agent_busy)
    assert panel.agent_status.cget("text").startswith("Готово")
    panel.destroy()


def test_agent_error_shows_human_text_and_retry(root, tmp_path):
    def run(engine):
        raise RuntimeError("DeepSeek API timed out")

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Вопрос")
    panel.send()
    assert pump_until(root, lambda: any("не ответил вовремя" in text
                                        for text in _bubble_texts(panel)))
    assert panel.agent_status.cget("text") == "Ошибка"
    assert panel.btn_retry.winfo_manager() != ""
    assert not panel._agent_busy
    assert panel.btn_send.is_enabled()

    panel.retry_agent()                       # тот же движок, второй запуск
    assert pump_until(root, lambda: len(engine.runs) == 2)
    panel.destroy()


def test_agent_401_blocks_and_hides_retry(root, tmp_path):
    def run(engine):
        raise RuntimeError("HTTP 401 unauthorized")

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Вопрос")
    panel.send()
    assert pump_until(root, lambda: panel.blocked)
    assert any("Войдите в аккаунт" in text for text in _bubble_texts(panel))
    assert panel.agent_status.cget("text") == "Ошибка"
    # кнопка «Повторить» показывается у любой ошибки, но при блокировке
    # нажатие ничего не отправит (сначала вход/пополнение)
    assert panel.btn_retry.winfo_manager() != ""
    panel.destroy()


def test_agent_missing_engine_shows_message_and_retry(root, tmp_path):
    def factory(**_kwargs):
        raise ImportError("No module named 'photogrid.ai_engine'")

    panel = _panel(root, FakeAiClient(STATE), mode=MODE_AGENT,
                   mode_file=tmp_path / "ai_mode.json",
                   workspace=tmp_path / "ws", home_dir=tmp_path / "home",
                   engine_factory=factory)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Вопрос")
    panel.send()
    assert pump_until(root, lambda: any("Не найден движок DeepSeek Harness" in text
                                        for text in _bubble_texts(panel)))
    assert panel.agent_status.cget("text") == "Ошибка"
    assert panel.btn_retry.winfo_manager() != ""
    panel.destroy()


def test_agent_is_blocked_when_balance_below_minimum(root, tmp_path):
    zero = dict(STATE, balance=0)
    engine = FakeAgentEngine(lambda _engine: None)
    panel = _panel(root, FakeAiClient(zero), mode=MODE_AGENT,
                   mode_file=tmp_path / "ai_mode.json",
                   workspace=tmp_path / "ws", home_dir=tmp_path / "home",
                   engine_factory=bind_engine(engine))
    assert pump_until(root, lambda: panel.blocked)
    assert panel.input.cget("state") == "disabled"
    assert panel.banner.winfo_manager() != ""
    panel.input.insert("1.0", "Вопрос")        # поле disabled — insert no-op
    panel.send()
    pump(root, 0.2)
    assert engine.runs == []                   # движок даже не создавался
    assert engine.started == 0
    panel.destroy()


def test_mode_uses_config_when_available(root, tmp_path):
    class FakeConfig(dict):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.saved = 0

        def save(self):
            self.saved += 1

    config = FakeConfig(ai_mode=MODE_AGENT,
                        ai_workspace=str(tmp_path / "cfg-ws"))
    panel = _panel(root, FakeAiClient(STATE), mode=None, config=config)
    pump(root, 0.15)
    assert panel.mode == MODE_AGENT
    assert panel._workspace == tmp_path / "cfg-ws"
    panel.set_mode("chat")
    pump(root, 0.1)
    assert config["ai_mode"] == "chat"
    assert config["ai_workspace"] == str(tmp_path / "cfg-ws")
    assert config.saved >= 1
    panel.destroy()


# ------------------------------------ тумблер мышления и выбор модели (п. 8)
def test_thinking_toggle_allowed_saves_and_recreates_engine(root, tmp_path):
    """Включение мышления: сохраняется, движок закрывается и создаётся заново
    с тем же dsh_session_id, а SDK получает thinking=True."""
    engine = FakeAgentEngine(lambda e: e.on_done({"text": "Готово"}))
    config = FakeConfig(ai_mode=MODE_AGENT, ai_thinking=False,
                        ai_model="deepseek-flash")
    panel = _panel(root, FakeAiClient(STATE), mode=MODE_AGENT,
                   config=config, engine_factory=bind_engine(engine),
                   workspace=tmp_path / "ws", home_dir=tmp_path / "home")

    assert pump_until(root, lambda: panel._thinking_allowed)
    assert panel.btn_thinking_on.is_enabled()
    assert panel.btn_thinking_off.is_enabled()
    assert panel._thinking is False

    panel.input.insert("1.0", "Первый")
    panel.send()
    assert pump_until(root, lambda: engine.runs == ["Первый"]
                      and not panel._agent_busy)
    session_id = panel._active_chat().get("dsh_session_id")
    assert session_id
    assert engine.kwargs["thinking"] is False

    # Переключение: старый движок закрыт, следующий ход — новый экземпляр.
    assert panel.set_thinking(True) is True
    assert pump_until(root, lambda: engine.closed >= 1)
    assert panel._engine is None
    assert panel._thinking is True
    assert config["ai_thinking"] is True and config.saved >= 1

    panel.input.insert("1.0", "Второй")
    panel.send()
    assert pump_until(root, lambda: engine.runs == ["Первый", "Второй"])
    assert engine.kwargs["thinking"] is True
    assert panel._active_chat().get("dsh_session_id") == session_id
    panel.destroy()


def test_thinking_locked_by_admin_disables_toggle(root, tmp_path, monkeypatch):
    """Админ запретил: тумблер выключен/disabled, подпись и warning в логе."""
    user_state = dict(STATE, thinking_allowed=False, thinking_default=False)
    config = FakeConfig(ai_mode=MODE_AGENT, ai_thinking=True)
    logged = []
    monkeypatch.setattr(ai_chat.AiChatPanel, "_log_thinking_locked",
                        lambda self: logged.append(True))
    engine = FakeAgentEngine(lambda e: e.on_done({}))
    panel = _panel(root, FakeAiClient(user_state), mode=MODE_AGENT,
                   config=config, engine_factory=bind_engine(engine),
                   workspace=tmp_path / "ws", home_dir=tmp_path / "home")

    assert pump_until(root, lambda: panel.balance == 42000
                      and panel._thinking_allowed is False)
    assert panel._thinking is False
    assert not panel.btn_thinking_on.is_enabled()
    assert not panel.btn_thinking_off.is_enabled()
    assert "Отключено администратором" in panel.insp_thinking_hint.cget("text")
    assert logged == [True]
    # Клик по disabled ничего не включает и не пишет конфиг.
    saved_before = config.saved
    assert panel.set_thinking(True) is False
    assert panel._thinking is False
    assert config.saved == saved_before
    panel.destroy()


def test_single_model_is_shown_with_price_and_immutable(root, tmp_path):
    """Одна модель — неизменяемая строка с ценой, без кнопок выбора."""
    engine = FakeAgentEngine(lambda e: e.on_done({}))
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: bool(panel._models))
    assert len(panel._models) == 1
    assert panel._insp_model_single is not None
    assert panel._model_buttons == []
    texts = _widget_texts(panel.insp_models_frame)
    assert any("deepseek-flash" in text for text in texts)
    assert any("150" in text and "1 млн" in text for text in texts)
    panel.input.insert("1.0", "Вопрос")
    panel.send()
    assert pump_until(root, lambda: engine.started == 1)
    assert engine.kwargs["model"] == "deepseek-flash"
    panel.destroy()


def test_model_selection_saved_and_passed_to_engine(root, tmp_path):
    """Несколько моделей: выбор сохраняется в ai_model и уходит в движок."""
    two_models = dict(STATE, models=[
        {"id": "deepseek-flash", "price_per_million": 150},
        {"id": "deepseek-pro", "price_per_million": 450},
    ])
    config = FakeConfig(ai_mode=MODE_AGENT, ai_model="deepseek-flash")
    engine = FakeAgentEngine(lambda e: e.on_done({}))
    panel = _panel(root, FakeAiClient(two_models), mode=MODE_AGENT,
                   config=config, engine_factory=bind_engine(engine),
                   workspace=tmp_path / "ws", home_dir=tmp_path / "home")
    assert pump_until(root, lambda: len(panel._model_buttons) == 2)

    # Сначала обычный ход: движок создан с flash.
    panel.input.insert("1.0", "Первый")
    panel.send()
    assert pump_until(root, lambda: engine.started == 1
                      and not panel._agent_busy)
    assert engine.kwargs["model"] == "deepseek-flash"

    buttons = dict(panel._model_buttons)
    assert buttons["deepseek-pro"].is_enabled()
    assert panel.set_model("deepseek-pro") is True
    assert config["ai_model"] == "deepseek-pro"
    assert panel._agent_model() == "deepseek-pro"
    assert pump_until(root, lambda: engine.closed >= 1)

    panel.input.insert("1.0", "Второй")
    panel.send()
    assert pump_until(root, lambda: engine.runs == ["Первый", "Второй"])
    assert engine.kwargs["model"] == "deepseek-pro"
    panel.destroy()


# ------------------------------------ диагностика сети и fallback (п. 2)
def test_network_diagnostics_button_renders_steps_and_verdict(root, tmp_path):
    report = {
        "ok": False, "verdict": "stream_broken",
        "verdict_text": "Поток обрывается — попробуйте без VPN/с VPN",
        "steps": [
            {"id": "dns", "title": "DNS", "ok": True, "skipped": False,
             "ms": 4, "detail": "api.ecoburo.ru → 1.2.3.4"},
            {"id": "tcp", "title": "TCP 443", "ok": True, "skipped": False,
             "ms": 22, "detail": "соединение установлено"},
            {"id": "stream", "title": "Пробный поток", "ok": False,
             "skipped": False, "ms": 20010, "detail": "TimeoutError: timed out"},
        ],
    }
    client = FakeAiClient(STATE)
    client.diag_report = report
    panel = _panel(root, client)
    assert pump_until(root, lambda: panel.balance == 42000)

    assert panel.run_network_diagnostics() is True
    assert pump_until(root, lambda: panel._diag_report is not None)
    assert panel._diag_report["verdict"] == "stream_broken"
    assert panel.btn_diag.is_enabled()
    texts = _widget_texts(panel.diag_frame)
    assert any("DNS" in text for text in texts)
    assert any("TCP 443" in text for text in texts)
    assert any("Пробный поток" in text for text in texts)
    assert any("мс" in text for text in texts)
    assert any("Поток обрывается" in text for text in texts)
    panel.destroy()


def test_chat_fallback_shows_note_and_banner_then_retries(root, tmp_path):
    """Обрыв чата: «Повторяю без потока…», баннер и ручной повтор."""
    api = FakeApi()
    client = ai.AiClient(FakeSession(api), path=tmp_path / "history.json")
    api.error_queue = [NetworkError("Connection reset by peer"),
                       NetworkError("timed out reading")]
    panel = _panel(root, client)
    assert pump_until(root, lambda: panel.balance == 42000)

    panel.input.insert("1.0", "Вопрос")
    panel.send()
    assert pump_until(root, lambda: any("Повторяю без потока" in text
                                        for text in _bubble_texts(panel)))
    assert pump_until(root, lambda: any("VPN" in text
                                        for text in _bubble_texts(panel)))
    assert panel.fallback_banner.winfo_manager() != ""
    assert panel.btn_fallback_retry.winfo_manager() != ""

    # «Повторить» после восстановления сети: ответ приходит, баннер скрыт.
    api.error_queue.clear()
    panel.btn_fallback_retry._invoke()
    assert pump_until(root, lambda: any("Ответ модели" in text
                                        for text in _bubble_texts(panel)))
    assert panel.fallback_banner.winfo_manager() == ""
    panel.destroy()


def test_agent_fallback_event_shows_banner_until_done(root, tmp_path):
    """Движок сообщил status/retrying+fallback: баннер виден до ответа."""
    gate = threading.Event()

    def run(engine):
        engine.on_event({"type": "status", "state": "retrying",
                         "attempt": 1, "fallback": "short"})
        gate.wait(5)
        engine.on_done({"text": "Коротко"})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Вопрос")
    panel.send()

    assert pump_until(root, lambda: panel.fallback_banner.winfo_manager() != "")
    assert any(ai.FALLBACK_BANNER in text for text in _bubble_texts(panel))
    assert "Повторяю без потока" in panel.agent_status.cget("text")
    gate.set()
    assert pump_until(root, lambda: not panel._agent_busy)
    assert panel.fallback_banner.winfo_manager() == ""
    panel.destroy()


def test_agent_stream_broken_error_shows_banner_with_retry(root, tmp_path):
    """Короткий повтор тоже оборвался: ошибка с VPN и баннер с «Повторить»."""
    def run(engine):
        engine.on_error({"code": "stream_broken",
                         "message": "Соединение обрывается даже при коротком "
                                    "ответе. Включите VPN и повторите запрос."})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Вопрос")
    panel.send()
    assert pump_until(root, lambda: not panel._agent_busy)
    assert any("VPN" in text for text in _bubble_texts(panel))
    assert panel.fallback_banner.winfo_manager() != ""
    assert panel.btn_fallback_retry.winfo_manager() != ""
    # Кнопка баннера переиспользует «Повторить» агента.
    panel.btn_fallback_retry._invoke()
    assert pump_until(root, lambda: engine.runs == ["Вопрос", "Вопрос"])
    panel.destroy()


def test_workspace_change_forgets_approvals_and_saves(root, tmp_path):
    engine = FakeAgentEngine(lambda e: e.on_done({}))
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Раз")
    panel.send()
    assert pump_until(root, lambda: engine.started == 1)
    pump(root, 0.2)

    new_workspace = tmp_path / "new-ws"
    panel._set_workspace(new_workspace)
    assert panel._workspace == new_workspace
    assert "new-ws" in panel.workspace_label.cget("text")
    assert pump_until(root, lambda: engine.forgotten == 1 and engine.closed >= 1)
    saved = json.loads((tmp_path / "ai_mode.json").read_text(encoding="utf-8"))
    assert saved["workspace"] == str(new_workspace)
    assert panel._engine is None
    panel.destroy()


def test_agent_start_failure_uses_engine_error_text(root, tmp_path):
    class FailingStart(FakeAgentEngine):
        def start(self):
            self.started += 1
            self.on_error({
                "code": "not_installed",
                "message": "Движок AI не установлен: не найден runtime/dsh.",
            })
            return False

    engine = FailingStart(None)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Вопрос")
    panel.send()
    assert pump_until(root, lambda: any("не установлен" in text
                                        for text in _bubble_texts(panel)))
    assert panel.agent_status.cget("text") == "Ошибка"
    assert panel.btn_retry.winfo_manager() != ""
    assert not panel._agent_busy
    assert panel._engine is None                # сломанный движок выброшен
    panel.destroy()


# =========================================================== хранилище чатов
def _appdata() -> Path:
    return Path(os.environ["APPDATA"])


def test_store_paths_per_user_and_sanitized_login():
    base = _appdata() / "PhotoEnjoyer" / "ai_chats"
    assert ai_store.store_path("anna") == base / "anna.json"
    assert ai_store.store_path(None) == base / "guest.json"
    assert ai_store.store_path("   ") == base / "guest.json"
    assert ai_store.store_path("../Bob").name == "_Bob.json"
    assert ai_store.sanitize_login("a/b:c") == "a_b_c"
    assert ai_store.sanitize_login("..") == "guest"


def test_store_roundtrip_new_chat_messages_and_atomic_write():
    data = ai_store.empty_data()
    chat = ai_store.new_chat(data, "chat")
    assert data["active"] == chat["id"] and chat["mode"] == "chat"
    assert chat["dsh_session_id"] == ""          # обычному чату сессия не нужна

    msg = ai_store.append_message(data, chat["id"],
                                  {"role": "user", "text": "Первая строка\nвторая"})
    assert msg is not None and msg["ts"] > 0
    assert chat["title"] == "Первая строка"      # авто-заголовок по первой строке
    ai_store.append_message(data, chat["id"],
                            {"role": "assistant", "text": "Ответ"})
    assert ai_store.save("anna", data)

    path = ai_store.store_path("anna")
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 1 and raw["active"] == chat["id"]
    assert raw["chats"][0]["messages"][0]["text"] == "Первая строка\nвторая"
    # атомарная запись не оставляет временных файлов рядом
    assert [p.name for p in path.parent.iterdir()] == ["anna.json"]

    loaded = ai_store.load("anna")
    assert loaded["active"] == chat["id"]
    assert [m["role"] for m in loaded["chats"][0]["messages"]] == ["user", "assistant"]


def test_store_agent_chat_has_session_id_and_mode():
    data = ai_store.empty_data()
    chat = ai_store.new_chat(data, "agent")
    assert chat["mode"] == "agent"
    assert chat["dsh_session_id"]             # id сессии DSH привязан к чату
    ai_store.save("anna", data)
    again = ai_store.load("anna")["chats"][0]
    assert again["dsh_session_id"] == chat["dsh_session_id"]


def test_store_scroll_position_and_pin_roundtrip():
    """``scroll`` и ``pinned`` сохраняются в файле и нормализуются."""
    data = ai_store.empty_data()
    chat = ai_store.new_chat(data, "chat")
    assert chat["scroll"] == 1.0 and chat["pinned"] is False

    assert ai_store.set_scroll(data, chat["id"], 0.375)
    assert ai_store.set_pinned(data, chat["id"], True)
    ai_store.save("anna", data)
    saved = ai_store.load("anna")["chats"][0]
    assert saved["scroll"] == 0.375
    assert saved["pinned"] is True

    # Мусор в поле позиции не ломает загрузку: 0..1 и «внизу» по умолчанию.
    raw = json.loads(ai_store.store_path("anna").read_text(encoding="utf-8"))
    raw["chats"][0]["scroll"] = "не число"
    ai_store.store_path("anna").write_text(
        json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    assert ai_store.load("anna")["chats"][0]["scroll"] == 1.0
    assert ai_store.toggle_pinned(data, chat["id"]) is False


def test_store_rename_delete_touch_and_active_fallback():
    data = ai_store.empty_data()
    first = ai_store.new_chat(data, "chat")
    second = ai_store.new_chat(data, "agent")
    assert data["active"] == second["id"]

    before = float(first["updated"])
    time.sleep(0.01)
    assert ai_store.touch(data, first["id"])
    assert first["updated"] > before

    assert ai_store.rename_chat(data, first["id"], "  Смета  объекта  ")
    assert first["title"] == "Смета объекта"
    assert ai_store.rename_chat(data, first["id"], "x" * 200)
    assert len(first["title"]) <= ai_store.RENAME_LIMIT

    assert ai_store.delete_chat(data, second["id"])
    assert data["active"] == first["id"]
    assert ai_store.delete_chat(data, first["id"])
    assert data["active"] == "" and data["chats"] == []


def test_store_per_user_files_are_isolated():
    for login, text in (("anna", "Вопрос Анны"), ("bob", "Вопрос Боба")):
        data = ai_store.empty_data()
        chat = ai_store.new_chat(data, "chat")
        ai_store.append_message(data, chat["id"], {"role": "user", "text": text})
        ai_store.save(login, data)
    assert ai_store.load("anna")["chats"][0]["messages"][0]["text"] == "Вопрос Анны"
    assert ai_store.load("bob")["chats"][0]["messages"][0]["text"] == "Вопрос Боба"
    assert ai_store.store_path("anna") != ai_store.store_path("bob")


def test_store_broken_json_is_backed_up_and_returns_empty():
    path = ai_store.store_path("anna")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{это не json", encoding="utf-8")
    data = ai_store.load("anna")
    assert data["chats"] == [] and data["active"] == ""
    backup = Path(str(path) + ".bak")
    assert backup.exists()
    assert not path.exists()
    # после бэкапа хранилище снова работает
    chat = ai_store.new_chat(data, "chat")
    ai_store.append_message(data, chat["id"], {"role": "user", "text": "Новое"})
    assert ai_store.save("anna", data)
    assert ai_store.load("anna")["chats"][0]["messages"][0]["text"] == "Новое"


def test_store_migrates_legacy_history_and_renames_it():
    legacy = ai_store.appdata_dir() / ai_store.LEGACY_NAME
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps([
        {"role": "user", "content": "Старый вопрос\nвторая строка"},
        {"role": "assistant", "content": "Старый ответ"},
    ], ensure_ascii=False), encoding="utf-8")

    data = ai_store.load("anna")
    assert len(data["chats"]) == 1
    chat = data["chats"][0]
    assert chat["mode"] == "chat"
    assert chat["title"] == "Старый вопрос"
    assert [m["text"] for m in chat["messages"]] == [
        "Старый вопрос\nвторая строка", "Старый ответ"]
    assert ai_store.store_path("anna").exists()
    migrated = legacy.with_name(legacy.name + ai_store.MIGRATED_SUFFIX)
    assert migrated.exists() and not legacy.exists()
    # повторная загрузка не плодит чаты
    assert len(ai_store.load("anna")["chats"]) == 1


def test_store_guest_does_not_migrate_profile_history():
    legacy = ai_store.appdata_dir() / ai_store.LEGACY_NAME
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps([
        {"role": "user", "content": "Чужая история"},
    ], ensure_ascii=False), encoding="utf-8")
    data = ai_store.load(None)
    assert data["chats"] == []
    assert legacy.exists()                       # файл не трогаем без логина


def test_store_attachment_metadata_has_no_path_or_text():
    data = ai_store.empty_data()
    chat = ai_store.new_chat(data, "chat")
    ai_store.append_message(data, chat["id"], {
        "role": "user", "text": "",
        "attachments": [{"name": "a.txt", "size": 10, "kind": "text",
                         "path": "C:/secret/a.txt", "text": "секрет"}],
    })
    ai_store.save("anna", data)
    att = ai_store.load("anna")["chats"][0]["messages"][0]["attachments"][0]
    assert att == {"name": "a.txt", "size": 10, "kind": "text"}


def test_auto_title_is_first_line_and_40_chars():
    assert ai_store.auto_title("Первая строка\nвторая") == "Первая строка"
    assert ai_store.auto_title("  \n  вторая  ") == "вторая"
    assert ai_store.auto_title("") == ai_store.DEFAULT_TITLE
    long = ai_store.auto_title("а" * 80)
    assert len(long) <= ai_store.TITLE_LIMIT and long.endswith("…")


# ================================================================ вложения
def _write_text(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def _make_docx(path, text):
    docx = pytest.importorskip("docx")
    document = docx.Document()
    document.add_paragraph(text)
    document.save(str(path))
    return path


def _make_pdf(path, text):
    """Минимальный PDF с текстовым слоем: pypdf умеет его прочитать."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n"
        + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    path.write_bytes(out)
    return path


def _make_png(path):
    image = pytest.importorskip("PIL.Image")
    image.new("RGB", (4, 4), (255, 0, 0)).save(str(path))
    return path


def test_attachment_reads_text_docx_pdf_and_image(tmp_path):
    text_path = _write_text(tmp_path / "письмо.txt", "Привет, файл")
    att = load_attachment(text_path)
    assert att["kind"] == "text" and att["text"] == "Привет, файл"
    assert att["name"] == "письмо.txt" and att["size"] > 0
    assert Path(att["path"]).is_absolute()

    docx_path = _make_docx(tmp_path / "смета.docx", "Смета на экспертизу")
    docx_att = load_attachment(docx_path)
    assert docx_att["kind"] == "docx" and "Смета на экспертизу" in docx_att["text"]

    pdf_path = _make_pdf(tmp_path / "report.pdf", "Hello PDF attachment")
    pdf_att = load_attachment(pdf_path)
    assert pdf_att["kind"] == "pdf" and "Hello PDF attachment" in pdf_att["text"]

    image_path = _make_png(tmp_path / "план.png")
    image_att = load_attachment(image_path)
    assert image_att["kind"] == "image"
    assert "text" not in image_att and Path(image_att["path"]).is_absolute()


def test_attachment_unsupported_and_broken_files(tmp_path):
    exe = tmp_path / "virus.exe"
    exe.write_bytes(b"MZ")
    with pytest.raises(AttachmentError) as err:
        load_attachment(exe)
    assert "не поддерживается" in str(err.value)
    with pytest.raises(AttachmentError):
        load_attachment(tmp_path / "нет-такого.txt")
    empty = _write_text(tmp_path / "пусто.txt", "   ")
    with pytest.raises(AttachmentError):
        load_attachment(empty)


def test_attachment_limits_count_size_and_extensions(tmp_path, monkeypatch):
    assert ai_chat.ATTACH_MAX_FILES == 5
    assert ai_chat.ATTACH_MAX_TOTAL == 25 * 1024 * 1024
    assert ai_chat.ATTACH_TEXT_MAX == 200 * 1024
    assert ai_chat.ATTACH_IMAGE_MAX == 10 * 1024 * 1024

    current = []
    one = _write_text(tmp_path / "one.txt", "123456")
    two = _write_text(tmp_path / "two.txt", "123456")
    monkeypatch.setattr(ai_chat, "ATTACH_MAX_FILES", 2)
    append_attachment(current, one)
    append_attachment(current, two)
    with pytest.raises(AttachmentError) as err:
        append_attachment(current, _write_text(tmp_path / "three.txt", "x"))
    assert "не больше 2" in str(err.value)

    monkeypatch.setattr(ai_chat, "ATTACH_MAX_TOTAL", 10)
    with pytest.raises(AttachmentError) as err:
        append_attachment([{"name": "занято.bin", "size": 8, "kind": "text",
                            "path": "C:/занято.bin"}], one)
    assert "25 МБ" in str(err.value)             # текст ошибки про общий лимит

    monkeypatch.setattr(ai_chat, "ATTACH_TEXT_MAX", 3)
    with pytest.raises(AttachmentError):
        load_attachment(one)
    monkeypatch.setattr(ai_chat, "ATTACH_IMAGE_MAX", 3)
    tiny_png = tmp_path / "big.png"
    tiny_png.write_bytes(b"1234")
    with pytest.raises(AttachmentError):
        load_attachment(tiny_png)

    # дубль одного и того же пути не прикрепляем дважды
    current = []
    monkeypatch.setattr(ai_chat, "ATTACH_MAX_FILES", 5)
    monkeypatch.setattr(ai_chat, "ATTACH_TEXT_MAX", 200 * 1024)
    append_attachment(current, one)
    with pytest.raises(AttachmentError) as err:
        append_attachment(current, one)
    assert "уже прикреплён" in str(err.value)


def test_attachment_chip_and_size_formatting():
    assert ai_chat.format_size(512) == "512 Б"
    assert ai_chat.format_size(1536) == "1,5 КБ"
    assert ai_chat.format_size(2 * 1024 * 1024) == "2,0 МБ"
    chip = attachment_chip_text({"name": "смета.txt", "size": 1536})
    assert chip == "📎 смета.txt (1,5 КБ)"
    assert attachment_chip_text({"name": "x" * 80, "size": 1}, 20).endswith("…")


def test_compose_chat_text_and_agent_blocks(tmp_path):
    image = _make_png(tmp_path / "план.png")
    attachments = [
        {"name": "смета.txt", "size": 5, "kind": "text", "text": "строка"},
        {"name": "план.png", "size": image.stat().st_size, "kind": "image",
         "path": str(image)},
    ]
    text = compose_chat_text("Что здесь?", attachments)
    assert text.startswith("Что здесь?")
    assert "Файл: смета.txt\nстрока" in text
    assert "[изображение: план.png]" in text

    blocks = agent_content_blocks("Что здесь?", attachments)
    assert blocks[0] == {"type": "text", "text": "Что здесь?"}
    assert blocks[1] == {"type": "text", "text": "Файл: смета.txt\nстрока"}
    assert blocks[2]["type"] == "image"
    assert blocks[2]["path"] == str(image)
    prompt = agent_prompt("Что здесь?", attachments)
    assert "Файл: смета.txt\nстрока" in prompt
    assert f"[изображение: план.png, путь: {image}]" in prompt


def test_compose_chat_text_trims_to_server_limit():
    result = compose_chat_text(
        "вопрос",
        [{"name": "big.txt", "kind": "text", "text": "a" * 9000}],
        limit=1000)
    assert len(result) <= 1000
    assert result.endswith("(сокращено)")


# ============================================================= UI: чаты
def _seed_store(path, chats):
    """Заполнить файл чатов: список (title, mode, messages, session_id)."""
    data = ai_store.empty_data()
    for title, mode, messages, session_id in chats:
        chat = ai_store.new_chat(data, mode, title)
        if session_id:
            chat["dsh_session_id"] = session_id
        for role, text in messages:
            ai_store.append_message(data, chat["id"],
                                    {"role": role, "text": text})
    ai_store.save("anna", data, path=path)
    return data


def _chat_texts(panel, chat_id):
    return [m.get("text") for m in
            (ai_store.get_chat(panel._store, chat_id) or {}).get("messages", [])]


def test_panel_sidebar_lists_chats_and_switches(root, tmp_path):
    path = tmp_path / "anna.json"
    data = _seed_store(path, [
        ("Первый чат", "chat", [("user", "Вопрос раз"),
                                ("assistant", "Ответ раз")], ""),
        ("Второй чат", "chat", [("user", "Вопрос два"),
                                ("assistant", "Ответ два")], ""),
    ])
    first, second = data["chats"]
    first["updated"] = time.time() - 100
    second["updated"] = time.time()
    ai_store.save("anna", data, path=path)

    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna")
    pump(root, 0.2)
    assert len(panel._chat_rows) == 2
    titles = [row["title"].cget("text") for row in panel._chat_rows]
    assert titles == ["Второй чат", "Первый чат"]      # свежие сверху
    assert panel.btn_new_chat.cget("text") == "＋ НОВЫЙ ЧАТ"
    assert panel.btn_rename_chat.cget("text") == "Переименовать"
    assert panel.btn_delete_chat.cget("text") == "Удалить"

    assert panel.activate_chat(first["id"])
    pump(root, 0.2)
    assert _bubble_texts(panel) == ["Вопрос раз", "Ответ раз"]
    assert panel._store["active"] == first["id"]
    assert _chat_texts(panel, second["id"]) == ["Вопрос два", "Ответ два"]
    panel.destroy()


def test_panel_new_chat_rename_and_delete_flow(root, tmp_path, monkeypatch):
    path = tmp_path / "anna.json"
    _seed_store(path, [("Первый", "chat", [("user", "Привет")], "")])
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna")
    pump(root, 0.2)

    new = panel.new_chat()
    assert new is not None and len(panel._store["chats"]) == 2
    assert panel._store["active"] == new["id"]
    assert panel._active_chat()["title"] == ai_store.DEFAULT_TITLE

    assert panel.rename_chat("Смета объекта")
    assert panel._active_chat()["title"] == "Смета объекта"
    assert ai_store.load("anna", path=path)["chats"][-1]["title"] == "Смета объекта"

    monkeypatch.setattr(ai_chat.messagebox, "askyesno", lambda *a, **k: True)
    assert panel.delete_chat_dialog()
    assert len(panel._store["chats"]) == 1
    assert panel._active_chat()["title"] == "Первый"
    panel.destroy()


def test_panel_mode_switch_is_stored_per_chat(root, tmp_path):
    path = tmp_path / "anna.json"
    _seed_store(path, [("Чат", "chat", [("user", "Вопрос")], "")])
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna",
                   mode="chat", mode_file=tmp_path / "mode.json")
    pump(root, 0.2)
    panel.set_mode(MODE_AGENT)
    pump(root, 0.1)
    chat = panel._active_chat()
    assert chat["mode"] == "agent" and chat["dsh_session_id"]
    saved = ai_store.load("anna", path=path)["chats"][0]
    assert saved["mode"] == "agent" and saved["dsh_session_id"] == chat["dsh_session_id"]
    panel.destroy()

    again = _panel(root, FakeAiClient(STATE), store_path=path, login="anna",
                   mode=None, mode_file=tmp_path / "mode.json")
    pump(root, 0.2)
    assert again.mode == MODE_AGENT
    assert again.agent_bar.winfo_manager() != ""
    assert again._active_chat()["dsh_session_id"] == chat["dsh_session_id"]
    again.destroy()


def test_panel_per_user_store_files(root, monkeypatch):
    class FakeSessionUser:
        def __init__(self, username):
            self.username = username
            self.api = None
            self.token = ""

        def track(self, *args, **kwargs):
            pass

    anna = _panel(root, FakeAiClient(STATE), session=FakeSessionUser("anna"))
    assert pump_until(root, lambda: anna.balance == 42000)
    anna.input.insert("1.0", "Вопрос Анны")
    anna.send()
    assert pump_until(root, lambda: "Ответ модели" in _bubble_texts(anna))
    pump(root, 0.1)
    assert ai_store.store_path("anna").exists()
    assert not ai_store.store_path("bob").exists()
    anna.destroy()

    bob = _panel(root, FakeAiClient(STATE), session=FakeSessionUser("bob"))
    assert pump_until(root, lambda: bob.balance == 42000)
    bob.input.insert("1.0", "Вопрос Боба")
    bob.send()
    assert pump_until(root, lambda: "Ответ модели" in _bubble_texts(bob))
    pump(root, 0.1)
    assert ai_store.load("bob")["chats"][0]["messages"][0]["text"] == "Вопрос Боба"
    assert ai_store.load("anna")["chats"][0]["messages"][0]["text"] == "Вопрос Анны"
    bob.destroy()


def test_panel_migrates_legacy_history_for_logged_in_user(root):
    class FakeSessionUser:
        username = "anna"
        api = None
        token = ""

        def track(self, *args, **kwargs):
            pass

    legacy = ai_store.appdata_dir() / ai_store.LEGACY_NAME
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps([
        {"role": "user", "content": "Старый вопрос из профиля"},
        {"role": "assistant", "content": "Старый ответ из профиля"},
    ], ensure_ascii=False), encoding="utf-8")

    panel = _panel(root, FakeAiClient(STATE), session=FakeSessionUser())
    pump(root, 0.2)
    assert _bubble_texts(panel) == ["Старый вопрос из профиля",
                                    "Старый ответ из профиля"]
    assert ai_store.store_path("anna").exists()
    assert legacy.with_name(legacy.name + ai_store.MIGRATED_SUFFIX).exists()
    assert not legacy.exists()
    panel.destroy()


# ==================================================== UI: вложения и обмен
def test_panel_attachment_chips_add_and_remove(root, tmp_path):
    text_file = _write_text(tmp_path / "смета.txt", "Строка сметы")
    image = _make_png(tmp_path / "план.png")
    panel = _panel(root, FakeAiClient(STATE))
    assert pump_until(root, lambda: panel.balance == 42000)

    added, errors = panel.add_attachments([text_file, image])
    assert len(added) == 2 and errors == []
    assert len(panel._pending_attachments) == 2
    labels = [w.cget("text") for w in panel._attachment_chip_labels]
    assert labels[0].startswith("📎 смета.txt (")
    assert labels[1].startswith("📎 план.png (")
    assert panel.attach_bar.winfo_manager() != ""

    assert panel.remove_attachment(0)
    assert len(panel._pending_attachments) == 1
    assert panel._pending_attachments[0]["kind"] == "image"
    panel.remove_attachment(0)
    assert panel._pending_attachments == []
    assert panel.attach_bar.winfo_manager() == ""

    exe = tmp_path / "bad.exe"
    exe.write_bytes(b"MZ")
    added, errors = panel.add_attachments([exe])
    assert added == [] and "не поддерживается" in errors[0]
    assert "не поддерживается" in panel.notice.cget("text")
    panel.destroy()


def test_panel_chat_sends_attachment_text_and_saves_metadata(root, tmp_path):
    text_file = _write_text(tmp_path / "смета.txt", "Строка сметы")
    panel = _panel(root, FakeAiClient(STATE))
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.add_attachments([text_file])
    panel.input.insert("1.0", "Что в файле?")
    panel.send()

    assert pump_until(root, lambda: "Ответ модели" in _bubble_texts(panel))
    sent = panel.client.sent[-1]
    assert sent["role"] == "user"
    assert sent["content"].startswith("Что в файле?")
    assert "Файл: смета.txt\nСтрока сметы" in sent["content"]

    chat = panel._active_chat()
    user = chat["messages"][0]
    assert user["text"] == "Что в файле?"
    assert user["attachments"] == [{"name": "смета.txt",
                                    "size": text_file.stat().st_size,
                                    "kind": "text"}]
    assert [m["role"] for m in chat["messages"]] == ["user", "assistant"]
    # после отправки вложения очищены, но чипы остались в пузыре истории
    assert panel._pending_attachments == []
    assert panel._attachment_chip_labels == []
    user_bubble = next(b for b in panel._bubble_objects if b.role == "user")
    assert user_bubble.attachment_labels
    assert user_bubble.attachment_labels[0].cget("text").startswith("📎")
    panel.destroy()


def test_panel_chat_sends_file_without_text(root, tmp_path):
    text_file = _write_text(tmp_path / "данные.csv", "a,b\n1,2")
    panel = _panel(root, FakeAiClient(STATE))
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.add_attachments([text_file])
    panel.send()
    assert pump_until(root, lambda: "Ответ модели" in _bubble_texts(panel))
    sent = panel.client.sent[-1]
    assert sent["content"].startswith("Файл: данные.csv")
    user = panel._active_chat()["messages"][0]
    assert user["text"] == ""
    assert user["attachments"][0]["name"] == "данные.csv"
    assert panel._active_chat()["title"] == "данные.csv"
    panel.destroy()


def test_panel_agent_sends_attachments_and_uses_chat_session(root, tmp_path):
    text_file = _write_text(tmp_path / "смета.txt", "Строка сметы")
    image = _make_png(tmp_path / "план.png")
    engine = FakeAgentEngine(lambda e: e.on_done({"text": "Готово"}))
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    chat = panel._active_chat()
    assert chat["mode"] == MODE_AGENT and chat["dsh_session_id"]

    panel.add_attachments([text_file, image])
    panel.input.insert("1.0", "Изучи файлы")
    panel.send()
    assert pump_until(root, lambda: bool(engine.runs))
    prompt = engine.runs[0]
    assert prompt.startswith("Изучи файлы")
    assert "Файл: смета.txt\nСтрока сметы" in prompt
    assert f"[изображение: план.png, путь: {image}]" in prompt

    # движок получил сохранённый id сессии этого чата
    assert engine.kwargs["dsh_session_id"] == chat["dsh_session_id"]
    assert pump_until(root, lambda: not panel._agent_busy)
    user = panel._active_chat()["messages"][0]
    assert user["text"] == "Изучи файлы"
    assert {a["name"] for a in user["attachments"]} == {"смета.txt", "план.png"}
    assert [m["role"] for m in panel._active_chat()["messages"]] == ["user", "assistant"]
    assert panel._active_chat()["messages"][1]["text"] == "Готово"
    panel.destroy()


def test_agent_switching_chats_uses_each_dsh_session(root, tmp_path):
    path = tmp_path / "anna.json"
    data = _seed_store(path, [
        ("Первый агент", "agent", [("user", "Старый раз")], "sess-1"),
        ("Второй агент", "agent", [("user", "Старый два")], "sess-2"),
    ])
    first, second = data["chats"]
    data["active"] = first["id"]
    ai_store.save("anna", data, path=path)
    factory = EngineFactory()
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna",
                   mode=MODE_AGENT, mode_file=tmp_path / "mode.json",
                   workspace=tmp_path / "ws", home_dir=tmp_path / "home",
                   engine_factory=factory)
    assert pump_until(root, lambda: panel.balance == 42000)
    assert panel._active_chat()["id"] == first["id"]

    panel.input.insert("1.0", "Первый запрос")
    panel.send()
    assert pump_until(root, lambda: len(factory.engines) == 1
                      and not panel._agent_busy)
    assert factory.engines[0].kwargs["dsh_session_id"] == "sess-1"
    assert factory.engines[0].runs == ["Первый запрос"]

    assert panel.activate_chat(second["id"])
    assert pump_until(root, lambda: factory.engines[0].closed >= 1)
    assert panel._engine is None
    assert _bubble_texts(panel)[-1] == "Старый два"

    panel.input.insert("1.0", "Второй запрос")
    panel.send()
    assert pump_until(root, lambda: len(factory.engines) == 2
                      and not panel._agent_busy)
    assert factory.engines[1].kwargs["dsh_session_id"] == "sess-2"
    assert factory.engines[1].runs == ["Второй запрос"]
    # ответы сохранились в свои чаты
    first_store = ai_store.get_chat(panel._store, first["id"])
    second_store = ai_store.get_chat(panel._store, second["id"])
    assert [m["text"] for m in first_store["messages"]][-2:] == [
        "Первый запрос", "Готово"]
    assert [m["text"] for m in second_store["messages"]][-2:] == [
        "Второй запрос", "Готово"]
    panel.destroy()


def test_agent_done_stores_real_dsh_session_id(root, tmp_path):
    def run(engine):
        engine.on_done({"text": "Итог", "session": "dsh-real-42"})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Запрос")
    panel.send()
    assert pump_until(root, lambda: not panel._agent_busy
                      and panel._active_chat()["dsh_session_id"] == "dsh-real-42")
    chat = panel._active_chat()
    assert chat["messages"][-1]["text"] == "Итог"
    saved = ai_store.load("guest")
    assert saved["chats"][0]["dsh_session_id"] == "dsh-real-42"
    panel.destroy()


def test_panel_seed_attachment_chips_in_history(root, tmp_path):
    data = ai_store.empty_data()
    chat = ai_store.new_chat(data, "chat", "Файлы")
    ai_store.append_message(data, chat["id"], {
        "role": "user", "text": "Посмотри",
        "attachments": [{"name": "смета.txt", "size": 1024, "kind": "text"}],
    })
    ai_store.save("guest", data, path=tmp_path / "guest.json")
    panel = _panel(root, FakeAiClient(STATE), store_path=tmp_path / "guest.json")
    pump(root, 0.2)
    assert _bubble_texts(panel) == ["Посмотри"]
    labels = panel._bubble_objects[0].attachment_labels
    assert labels and labels[0].cget("text") == "📎 смета.txt (1,0 КБ)"
    panel.destroy()


# ================================================= UI: прокрутка ленты
def _long_chat_store(path, count=20):
    """Файл чата с длинной лентой: гарантированно больше окна."""
    messages = []
    for index in range(count):
        role = "user" if index % 2 == 0 else "assistant"
        messages.append((role, f"Сообщение {index}: "
                               + "длинный текст для переноса " * 4))
    _seed_store(path, [("Длинный чат", "chat", messages, "")])
    return path


def _yview(panel):
    return panel.feed_canvas.yview()


def test_feed_mousewheel_and_page_keys_scroll(root, tmp_path):
    """<MouseWheel> (Windows), <Button-4/5> (X11) и PageUp/Down двигают ленту."""
    path = _long_chat_store(tmp_path / "long.json")
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna")
    assert pump_until(root, lambda: len(panel._bubbles) >= 20)
    pump(root, 0.3)
    canvas = panel.feed_canvas

    # Windows: колесо приходит как <MouseWheel> с delta и без num.
    canvas.yview_moveto(0.4)
    pump(root, 0.1)
    before = _yview(panel)
    canvas.event_generate("<MouseWheel>", delta=-120)
    pump(root, 0.1)
    assert _yview(panel)[0] > before[0]
    before = _yview(panel)
    canvas.event_generate("<MouseWheel>", delta=120)
    pump(root, 0.1)
    assert _yview(panel)[0] < before[0]

    # X11: <Button-4>/<Button-5> без delta.
    before = _yview(panel)
    canvas.event_generate("<Button-4>")
    pump(root, 0.1)
    assert _yview(panel)[0] < before[0]
    before = _yview(panel)
    canvas.event_generate("<Button-5>")
    pump(root, 0.1)
    assert _yview(panel)[0] > before[0]

    # PageDown/PageUp (в Tk — <Next>/<Prior>), Home/End. Tk шлёт клавиши
    # виджету с фокусом, поэтому ленте нужно реально отдать фокус; окно
    # делаем прозрачным, чтобы тест не мигал поверх других.
    try:
        root.attributes("-alpha", 0.0)
    except tk.TclError:
        pass
    root.deiconify()
    root.update()
    canvas.focus_force()
    root.update()
    try:
        canvas.yview_moveto(0.4)
        pump(root, 0.1)
        before = _yview(panel)
        canvas.event_generate("<Next>")
        pump(root, 0.1)
        assert _yview(panel)[0] > before[0]
        before = _yview(panel)
        canvas.event_generate("<Prior>")
        pump(root, 0.1)
        assert _yview(panel)[0] < before[0]
        canvas.event_generate("<End>")
        pump(root, 0.1)
        assert _yview(panel)[1] > 0.99
        canvas.event_generate("<Home>")
        pump(root, 0.1)
        assert _yview(panel)[0] < 0.01
    finally:
        root.withdraw()

    # Колесо в поле ввода не перехватывается лентой: там своя прокрутка.
    canvas.yview_moveto(0.5)
    pump(root, 0.1)
    before = _yview(panel)
    panel.input.event_generate("<MouseWheel>", delta=-120)
    pump(root, 0.1)
    assert _yview(panel) == before
    panel.destroy()


def test_feed_autoscroll_does_not_jump_when_user_scrolled_up(root, tmp_path):
    """Новое сообщение не выдёргивает пользователя из прочитанного выше."""
    path = _long_chat_store(tmp_path / "long.json")
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna")
    assert pump_until(root, lambda: len(panel._bubbles) >= 20)
    pump(root, 0.3)
    canvas = panel.feed_canvas

    # 1. Пользователь увёл ленту вверх — автоскролл молчит.
    canvas.yview_moveto(0.0)
    pump(root, 0.1)
    panel._add_bubble("assistant", "Новое сообщение")
    pump(root, 0.4)
    assert _yview(panel)[1] < 0.95

    # 2. Колесо вверх от низа — это тоже ручное чтение, не дёргаем.
    canvas.yview_moveto(1.0)
    pump(root, 0.1)
    canvas.event_generate("<MouseWheel>", delta=120)
    pump(root, 0.1)
    assert panel._feed_user_scrolled
    panel._add_bubble("assistant", "Ещё одно новое сообщение")
    pump(root, 0.4)
    assert _yview(panel)[1] < 0.999

    # 3. Если пользователь внизу — лента следует за новыми сообщениями.
    canvas.yview_moveto(1.0)
    pump(root, 0.1)
    panel._add_bubble("assistant", "Сообщение внизу ленты")
    pump(root, 0.4)
    assert _yview(panel)[1] > 0.99
    panel.destroy()


def test_feed_scrollbar_appears_only_on_overflow(root, tmp_path):
    """Скроллбар есть при переполнении и скрывается, когда всё влезает."""
    long_path = _long_chat_store(tmp_path / "long.json")
    panel = _panel(root, FakeAiClient(STATE), store_path=long_path, login="anna")
    assert pump_until(root, lambda: len(panel._bubbles) >= 20)
    pump(root, 0.3)
    assert panel.feed_scroll.winfo_manager() != ""      # лента не влезает
    panel.destroy()

    short_path = tmp_path / "short.json"
    _seed_store(short_path, [("Короткий", "chat", [("user", "Привет")], "")])
    panel = _panel(root, FakeAiClient(STATE), store_path=short_path, login="anna")
    pump(root, 0.4)
    assert panel.feed_scroll.winfo_manager() == ""      # всё влезло
    # Добавили много текста — скроллбар вернулся.
    for index in range(20):
        panel._add_bubble("assistant", f"Длинный ответ {index} " * 10)
    pump(root, 0.5)
    assert panel.feed_scroll.winfo_manager() != ""
    panel.destroy()


# ============================================ UI: зоны колеса и позиция ленты
def test_mousewheel_routes_to_one_zone_only(root, tmp_path):
    """Колесо над лентой/чатами/«Пультом» крутит только свою зону."""
    path = tmp_path / "anna.json"
    _seed_store(path, [("Чат", "chat", [("user", "Привет")], "")])
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna",
                   mode=MODE_CHAT, mode_file=tmp_path / "mode.json")
    pump(root, 0.3)
    calls = {"feed": [], "chats": [], "inspector": []}
    panel.feed_canvas.yview_scroll = (
        lambda *a: calls["feed"].append(a))
    panel.chat_canvas.yview_scroll = (
        lambda *a: calls["chats"].append(a))
    panel.inspector_canvas.yview_scroll = (
        lambda *a: calls["inspector"].append(a))

    panel.feed_canvas.event_generate("<MouseWheel>", delta=-120)
    pump(root, 0.05)
    assert calls["feed"] and not calls["chats"] and not calls["inspector"]

    calls = {key: [] for key in calls}
    row_title = panel._chat_rows[0]["title"]
    row_title.event_generate("<MouseWheel>", delta=-120)
    pump(root, 0.05)
    assert calls["chats"] and not calls["feed"] and not calls["inspector"]

    calls = {key: [] for key in calls}
    panel.insp_session_id.label.event_generate("<MouseWheel>", delta=-120)
    pump(root, 0.05)
    assert calls["inspector"] and not calls["feed"] and not calls["chats"]

    # Поле ввода не двигает ни одну из трёх зон (там своя прокрутка текста).
    calls = {key: [] for key in calls}
    panel.input.event_generate("<MouseWheel>", delta=-120)
    pump(root, 0.05)
    assert not calls["feed"] and not calls["chats"] and not calls["inspector"]
    panel.destroy()


def test_wheel_step_is_same_at_150_percent():
    """Windows при 150 % шлёт delta 180/240 — шаг не должен удваиваться."""
    def event(delta=0, num=None):
        return SimpleNamespace(delta=delta, num=num)

    assert AiChatPanel._wheel_steps(event(delta=120)) == -1
    assert AiChatPanel._wheel_steps(event(delta=180)) == -1
    assert AiChatPanel._wheel_steps(event(delta=240)) == -1
    assert AiChatPanel._wheel_steps(event(delta=-120)) == 1
    assert AiChatPanel._wheel_steps(event(delta=-180)) == 1
    assert AiChatPanel._wheel_steps(event(delta=0, num=4)) == -1
    assert AiChatPanel._wheel_steps(event(delta=0, num=5)) == 1


def test_feed_scroll_position_is_saved_per_chat(root, tmp_path):
    """У каждого чата своя позиция ленты: переключились — вернулись туда же."""
    messages = [(role, f"Сообщение {index}: " + "длинный текст " * 8)
                for index in range(12)
                for role in ("user", "assistant")]
    path = tmp_path / "anna.json"
    data = _seed_store(path, [
        ("Первый", "chat", messages, ""),
        ("Второй", "chat", messages, ""),
    ])
    first, second = data["chats"]
    data["active"] = second["id"]
    ai_store.save("anna", data, path=path)
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna",
                   mode=MODE_CHAT, mode_file=tmp_path / "mode.json")
    assert pump_until(root, lambda: len(panel._bubbles) >= 20)
    pump(root, 0.4)

    # Уходим в середину второго чата и фиксируем позицию.
    panel.feed_canvas.yview_moveto(0.3)
    pump(root, 0.1)
    panel._flush_scroll()
    saved = ai_store.get_chat(panel._store, second["id"])
    assert 0.25 <= float(saved["scroll"]) <= 0.35

    # Первый открывается внизу (по умолчанию), затем возвращаемся ко второму.
    assert panel.activate_chat(first["id"])
    pump(root, 0.5)
    assert panel._active_chat()["id"] == first["id"]
    assert panel.activate_chat(second["id"])
    pump(root, 1.0)
    assert 0.25 <= float(panel.feed_canvas.yview()[0]) <= 0.35
    assert ai_store.get_chat(panel._store, first["id"])["scroll"] is not None
    panel.destroy()


def test_chat_scrollbar_visible_only_on_overflow(root, tmp_path, monkeypatch):
    path = tmp_path / "anna.json"
    _seed_store(path, [("Чат", "chat", [("user", "Привет")], "")])
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna")
    pump(root, 0.2)
    monkeypatch.setattr(panel.chat_canvas, "winfo_height", lambda: 200)
    monkeypatch.setattr(panel.chat_list, "winfo_reqheight", lambda: 120)
    panel._chat_scroll_visible = True
    panel._sync_chat_scrollbar()
    assert panel.chat_scroll.winfo_manager() == ""
    monkeypatch.setattr(panel.chat_list, "winfo_reqheight", lambda: 400)
    panel._sync_chat_scrollbar()
    assert panel.chat_scroll.winfo_manager() != ""
    panel.destroy()


# ================================================= UI: контекстное меню чата
def test_chat_context_menu_closes_on_escape_and_outside_click(root, tmp_path):
    path = tmp_path / "anna.json"
    _seed_store(path, [("Чат", "chat", [("user", "Привет")], "")])
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna")
    pump(root, 0.2)
    chat_id = panel._active_chat()["id"]
    event = SimpleNamespace(x_root=40, y_root=40)

    menu = panel._show_chat_menu(event, chat_id)
    assert menu is not None and menu.winfo_exists()
    labels = [child.cget("text") for child in menu.winfo_children()
              if isinstance(child, tk.Label)]
    assert "Переименовать" in labels and "Удалить" in labels
    assert "Закрепить" in labels
    # Показываем корень и отдаём фокус панели: без этого на Windows
    # синтетическое событие Esc может не дойти до привязки окна (в реальном
    # приложении окно всегда видимо и в фокусе).
    root.deiconify()
    panel.focus_force()
    panel.update_idletasks()
    panel.event_generate("<Escape>")
    pump(root, 0.1)
    assert panel._chat_menu is None

    # Клик вне меню (по панели) тоже закрывает.
    assert panel._show_chat_menu(event, chat_id) is not None
    panel.event_generate("<Button-1>", x=2, y=2)
    pump(root, 0.1)
    assert panel._chat_menu is None
    panel.destroy()


def test_chat_context_menu_actions_rename_and_pin(root, tmp_path):
    path = tmp_path / "anna.json"
    _seed_store(path, [("Старое имя", "chat", [("user", "Привет")], "")])
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna")
    pump(root, 0.2)
    chat_id = panel._active_chat()["id"]

    assert panel.rename_chat("Новое имя", chat_id=chat_id)
    assert panel._active_chat()["title"] == "Новое имя"

    assert panel.toggle_chat_pin(chat_id) is True
    assert ai_store.get_chat(panel._store, chat_id)["pinned"] is True
    row = next(row for row in panel._chat_rows if row["id"] == chat_id)
    assert row["title"].cget("text").startswith("📌")
    assert ai_store.sorted_chats(panel._store)[0]["id"] == chat_id
    # Повторное нажатие снимает закрепление.
    assert panel.toggle_chat_pin(chat_id) is False
    panel.destroy()


def test_menu_opens_up_when_no_room_below():
    """Дропдаун/меню у нижней границы экрана раскрывается вверх."""
    x, y = AiChatPanel._fit_menu_position(100, 1000, 200, 300, 1920, 1080)
    assert (x, y) == (100, 700)
    # И не вылезает за правый/нижний край.
    x, y = AiChatPanel._fit_menu_position(1900, 1070, 200, 300, 1920, 1080)
    assert x <= 1920 - 200 and y >= 0 and y + 300 <= 1080


# =============================================== UI: +Чат/+Агент и режимы
def test_quick_create_buttons_reveal_created_chat(root, tmp_path):
    path = tmp_path / "anna.json"
    _seed_store(path, [(f"Чат {index}", "chat",
                        [("user", f"Вопрос {index}")], "")
                       for index in range(12)])
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna",
                   mode=MODE_CHAT, mode_file=tmp_path / "mode.json")
    pump(root, 0.3)
    new_agent = panel.new_chat(MODE_AGENT)
    pump(root, 0.2)
    assert new_agent["mode"] == MODE_AGENT
    assert panel.mode == MODE_AGENT
    assert panel._last_revealed_chat == new_agent["id"]
    new_chat = panel.new_chat(MODE_CHAT)
    pump(root, 0.2)
    assert new_chat["mode"] == MODE_CHAT
    assert panel._last_revealed_chat == new_chat["id"]
    panel.destroy()


def test_mode_switch_does_not_rebuild_window(root, tmp_path):
    """Сегменты ЧАТ/АГЕНТ не перерисовывают окно: те же виджеты остаются."""
    panel = _panel(root, FakeAiClient(STATE), mode=MODE_CHAT,
                   mode_file=tmp_path / "mode.json",
                   workspace=tmp_path / "ws", home_dir=tmp_path / "home")
    pump(root, 0.2)
    feed = str(panel.feed_canvas)
    topbar = str(panel.topbar)
    sidebar = str(panel.sidebar)
    panel.set_mode(MODE_AGENT)
    pump(root, 0.2)
    assert str(panel.feed_canvas) == feed and panel.feed_canvas.winfo_exists()
    assert str(panel.topbar) == topbar and panel.topbar.winfo_exists()
    assert str(panel.sidebar) == sidebar and panel.sidebar.winfo_exists()
    panel.destroy()


def test_inspector_collapsed_state_is_remembered(root, tmp_path):
    """«ПУЛЬТ» сворачивается и помнит состояние в ai_mode.json."""
    mode_file = tmp_path / "ai_mode.json"
    panel = _panel(root, FakeAiClient(STATE), mode=MODE_CHAT,
                   mode_file=mode_file, workspace=tmp_path / "ws",
                   home_dir=tmp_path / "home")
    pump(root, 0.2)
    assert panel.inspector.winfo_manager() == "grid"
    assert panel.toggle_inspector() is False
    assert panel.inspector.winfo_manager() == ""
    saved = json.loads(mode_file.read_text(encoding="utf-8"))
    assert saved["inspector_open"] is False
    panel.destroy()

    again = _panel(root, FakeAiClient(STATE), mode=MODE_CHAT,
                   mode_file=mode_file, workspace=tmp_path / "ws",
                   home_dir=tmp_path / "home")
    pump(root, 0.2)
    assert again._inspector_open is False
    assert again.inspector.winfo_manager() == ""
    assert again.btn_inspector.cget("text") == "ПУЛЬТ ◂"
    again.toggle_inspector()
    assert again.inspector.winfo_manager() == "grid"
    again.destroy()


# ============================================== UI: разделы чатов/агентов
def test_panel_chat_and_agent_sections_keep_lists_separate(root, tmp_path):
    path = tmp_path / "anna.json"
    data = _seed_store(path, [
        ("Обычный чат", "chat", [("user", "Вопрос")], ""),
        ("Агентская сессия", "agent", [("user", "Запрос")], "sess-1"),
    ])
    chat_chat, agent_chat = data["chats"]
    data["active"] = chat_chat["id"]
    ai_store.save("anna", data, path=path)

    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna",
                   mode=MODE_CHAT, mode_file=tmp_path / "mode.json")
    pump(root, 0.3)

    # Оба заголовка на месте, пустых подписей нет.
    assert panel.chat_section_headers[MODE_CHAT].cget("text") == "ЧАТЫ"
    assert panel.chat_section_headers[MODE_AGENT].cget("text") == "АГЕНТЫ"
    assert panel.chat_section_empty[MODE_CHAT].winfo_manager() == ""
    assert panel.chat_section_empty[MODE_AGENT].winfo_manager() == ""

    # Каждая строка лежит в теле своего раздела — списки не перемешаны.
    for row in panel._chat_rows:
        assert row["row"].master is panel.chat_section_bodies[row["mode"]]
    chat_rows = [row for row in panel._chat_rows if row["mode"] == MODE_CHAT]
    agent_rows = [row for row in panel._chat_rows if row["mode"] == MODE_AGENT]
    assert [row["title"].cget("text") for row in chat_rows] == ["Обычный чат"]
    assert [row["title"].cget("text") for row in agent_rows] == ["Агентская сессия"]

    # Активный чат подсвечен магентой: полоса + двухслойная рамка.
    active_row = next(row for row in chat_rows if row["id"] == chat_chat["id"])
    assert active_row["bar"].cget("bg") == HUD["magenta"]
    assert active_row["glow"].cget("highlightbackground") == HUD["magenta"]
    assert active_row["row"].cget("highlightbackground") != HUD["cyan"]

    # «Новый чат» создаёт чат в активном режиме (сейчас «Чат»).
    new_chat = panel.new_chat()
    assert new_chat["mode"] == MODE_CHAT
    pump(root, 0.2)
    assert any(row["id"] == new_chat["id"] and row["mode"] == MODE_CHAT
               for row in panel._chat_rows)

    # «+ Агент» создаёт агентский чат и переводит переключатель на «Агент».
    new_agent = panel.new_chat(MODE_AGENT)
    assert new_agent["mode"] == MODE_AGENT and panel.mode == MODE_AGENT
    pump(root, 0.2)
    assert any(row["id"] == new_agent["id"] and row["mode"] == MODE_AGENT
               for row in panel._chat_rows)
    for row in panel._chat_rows:
        assert row["row"].master is panel.chat_section_bodies[row["mode"]]
    active_row = next(row for row in panel._chat_rows
                      if row["id"] == new_agent["id"])
    assert active_row["bar"].cget("bg") == HUD["magenta"]
    assert active_row["glow"].cget("highlightbackground") == HUD["magenta"]
    # Сначала идут все чаты, затем все агенты — разделы не чередуются.
    assert [row["mode"] for row in panel._chat_rows] == [
        MODE_CHAT, MODE_CHAT, MODE_AGENT, MODE_AGENT]
    panel.destroy()


def test_panel_empty_sections_and_mode_switch(root, tmp_path):
    path = tmp_path / "anna.json"
    _seed_store(path, [("Только чат", "chat", [("user", "Привет")], "")])
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna",
                   mode=MODE_CHAT, mode_file=tmp_path / "mode.json")
    pump(root, 0.2)

    # Разделы видны всегда: пустой раздел подписан.
    assert panel.chat_section_empty[MODE_AGENT].cget("text") == "нет агентов"
    assert panel.chat_section_empty[MODE_AGENT].winfo_manager() != ""
    assert panel.chat_section_empty[MODE_CHAT].winfo_manager() == ""

    # Переключение сверху: активный чат уезжает в свой раздел, а не дублируется.
    panel.set_mode(MODE_AGENT)
    pump(root, 0.3)
    assert panel.mode == MODE_AGENT
    assert panel._active_chat()["mode"] == MODE_AGENT
    assert panel.chat_section_empty[MODE_CHAT].cget("text") == "нет чатов"
    assert panel.chat_section_empty[MODE_CHAT].winfo_manager() != ""
    assert panel.chat_section_empty[MODE_AGENT].winfo_manager() == ""
    assert [row["mode"] for row in panel._chat_rows] == [MODE_AGENT]

    panel.set_mode(MODE_CHAT)
    pump(root, 0.3)
    assert panel.mode == MODE_CHAT
    assert panel.chat_section_empty[MODE_AGENT].winfo_manager() != ""
    assert [row["mode"] for row in panel._chat_rows] == [MODE_CHAT]
    panel.destroy()

# ============================================================ HUD v2: каркас
def test_hud_shell_has_topbar_rail_inspector_statusbar(root):
    """Каркас окна: топбар 56, рейл 232, пульт 264, статус-строка 24."""
    panel = _panel(root, FakeAiClient(STATE))
    assert pump_until(root, lambda: panel.balance == 42000)
    for name in ("topbar", "sidebar", "inspector", "statusbar", "composer",
                 "feed_canvas", "mode_switch", "btn_inspector"):
        assert getattr(panel, name).winfo_exists(), name
    assert int(panel.topbar.cget("height")) == panel._px(56)
    assert int(panel.statusbar.cget("height")) == panel._px(24)
    assert panel.sidebar.winfo_reqwidth() == panel._px(232)
    assert panel.inspector.winfo_reqwidth() == panel._px(264)
    # вордмарк, режимы и подпись DSH в статус-строке
    assert panel.wordmark.eco_label.cget("text") == "ECO BURO"
    assert set(panel.mode_switch._buttons) == {MODE_CHAT, MODE_AGENT}
    assert panel.status_hint.cget("text") == ai_chat.STATUS_HINT
    # Правой части статус-строки больше нет — только состояние и подсказки.
    assert getattr(panel, "status_right", None) is None
    assert "ECO BURO SYSTEM" not in panel.status_hint.cget("text")
    assert "DSH" in panel.status_left.cget("text")
    # рейл: счётчики разделов и две маленькие кнопки
    assert panel.chat_section_headers[MODE_CHAT].cget("text") == "ЧАТЫ"
    assert panel.chat_section_headers[MODE_AGENT].cget("text") == "АГЕНТЫ"
    assert panel.chat_section_counts[MODE_CHAT].cget("text") == "1"
    assert panel.btn_new_chat_mode.cget("text") == "+ЧАТ"
    assert panel.btn_new_agent_mode.cget("text") == "+АГЕНТ"
    # инспектор: все секции на месте
    for name in ("insp_session_id", "insp_mode", "insp_model",
                 "insp_workspace", "insp_turn_in", "insp_turn_out",
                 "insp_turn_charged", "insp_session_total",
                 "insp_session_cost", "insp_balance", "insp_approvals",
                 "insp_server", "insp_latency", "insp_runtime",
                 "insp_connection"):
        assert getattr(panel, name).winfo_exists(), name
    panel.destroy()


def test_inspector_collapses_and_expands(root):
    """Кнопка «ПУЛЬТ» сворачивает правый инспектор и возвращает его."""
    panel = _panel(root, FakeAiClient(STATE))
    pump(root, 0.2)
    assert panel.inspector.winfo_manager() == "grid"
    assert panel.toggle_inspector() is False
    assert panel._inspector_open is False
    assert panel.inspector.winfo_manager() == ""
    assert panel.btn_inspector.cget("text") == "ПУЛЬТ ◂"
    assert panel.toggle_inspector() is True
    assert panel.inspector.winfo_manager() == "grid"
    assert panel.btn_inspector.cget("text") == "ПУЛЬТ ▸"
    panel.destroy()


def test_connection_indicator_follows_state_probe(root):
    """ONLINE после /ai/state, OFFLINE при сетевой ошибке."""
    class FlakyClient(FakeAiClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.fail = True

        def state(self):
            if self.fail:
                raise ai.AiError("network", ai.MESSAGES["network"])
            return super().state()

    client = FlakyClient(STATE)
    panel = _panel(root, client)
    assert pump_until(root, lambda: "OFFLINE" in panel.conn_label.cget("text"))
    assert panel.insp_connection.value_label.cget("text") == "OFFLINE"
    client.fail = False
    panel.refresh_state()
    assert pump_until(root, lambda: panel.conn_label.cget("text") == "ONLINE")
    assert panel.insp_connection.value_label.cget("text") == "ONLINE"
    panel.destroy()


def test_inspector_turn_tokens_from_balance_delta(root):
    """Токены за ход: вход/выход из usage, «списано» — разница баланса."""
    panel = _panel(root, FakeAiClient(STATE, balance_after=39470))
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Сколько стоит экспертиза?")
    panel.send()
    assert pump_until(
        root,
        lambda: panel.insp_turn_charged.value_label.cget("text") == "2 530")
    assert panel.insp_turn_in.value_label.cget("text") == "10"
    assert panel.insp_turn_out.value_label.cget("text") == "20"
    assert panel.insp_session_total.value_label.cget("text") == "30 t"
    assert "₽" in panel.insp_session_cost.value_label.cget("text")
    assert panel.insp_balance.value_label.cget("text") == "39 470 t"
    # Следующий ход копится к сессии, а не заменяет её.
    panel.input.insert("1.0", "И сроки?")
    panel.send()
    assert pump_until(
        root,
        lambda: panel.insp_session_total.value_label.cget("text") == "60 t")
    panel.destroy()


def test_agent_inspector_counts_tools_and_footer_metrics(root, tmp_path):
    """Инструменты из событий, подвал пузыря и «списано» из баланса."""
    def run(engine):
        engine.on_event({"type": "tool", "phase": "start", "name": "read_file",
                         "args": {"path": "a.txt"}})
        engine.on_event({"type": "tool", "phase": "end", "name": "read_file",
                         "args": {"path": "a.txt"}, "result": "ok"})
        engine.on_event({"type": "tool", "phase": "start",
                         "name": "list_directory", "args": {"path": "."}})
        engine.on_event({"type": "tool", "phase": "end",
                         "name": "list_directory", "args": {"path": "."},
                         "result": "2 файла"})
        engine.on_done({"text": "Готово",
                        "usage": {"in": 100, "out": 50, "charged": 150},
                        "balance": 39000})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    # state() после хода уже отдаёт новый баланс — иначе «списано» считалось
    # бы по устаревшему кэшу.
    panel.client.state_data["balance"] = 39000
    panel.input.insert("1.0", "Прочитай папку")
    panel.send()
    assert pump_until(root, lambda: panel._tool_stats
                      and panel.insp_turn_charged.value_label.cget("text") == "3 000")
    assert panel._tool_stats == {"read_file": 1, "list_directory": 1}
    assert panel.insp_tools_total.cget("text") == "2 вызовов"
    assert panel._tools_section.chip.label.cget("text") == "ИНСТРУМЕНТЫ · 2"
    bubble = panel._bubble_objects[-1]
    assert "150 t" in bubble.footer_label.cget("text")
    assert panel.insp_turn_in.value_label.cget("text") == "100"
    assert panel.insp_turn_out.value_label.cget("text") == "50"
    panel.destroy()


def test_bubble_markdown_tags_do_not_change_text(root):
    """Markdown размечается тегами, но get() возвращает исходный текст."""
    raw = "**жирный** и `код`\n- пункт\n```\nprint(1)\n```"
    panel = _panel(root, FakeAiClient(STATE))
    pump(root, 0.2)
    panel._add_bubble("assistant", raw, who="Агент")
    pump(root, 0.3)
    bubble = panel._bubble_objects[-1]
    widget = bubble.text_widget
    assert widget.get("1.0", "end-1c") == raw
    for tag in ("md_bold", "md_code", "md_block", "md_list"):
        assert widget.tag_ranges(tag), tag
    assert widget.tag_cget("md_bold", "font")
    # маркеры скрыты тегом elide, а не удалены из текста
    assert str(widget.tag_cget("md_mark", "elide")) in ("1", "true", "True")
    panel.destroy()


def test_status_hint_and_ctrl_k_creates_chat(root):
    """Ctrl+K из подсказки статус-строки действительно создаёт чат."""
    panel = _panel(root, FakeAiClient(STATE))
    pump(root, 0.2)
    assert "Ctrl+K" in panel.status_hint.cget("text")
    before = len(panel._store["chats"])
    assert panel._on_new_chat_hotkey() == "break"
    pump(root, 0.2)
    assert len(panel._store["chats"]) == before + 1
    panel.destroy()


def test_ai_hud_palette_and_icon_mapping():
    """Палитра ровно как в макете; иконки инструментов по типам."""
    assert ai_hud.BG == "#070A10" and ai_hud.PANEL == "#0C1117"
    assert ai_hud.PANEL2 == "#10161E" and ai_hud.BORDER == "#1B2733"
    assert ai_hud.BORDER_HI == "#2B3F52" and ai_hud.TEXT == "#E6EDF3"
    assert ai_hud.MUTED == "#8B98A5" and ai_hud.DIM == "#5A6673"
    assert ai_hud.CYAN == "#22D3EE" and ai_hud.MAGENTA == "#F472B6"
    assert ai_hud.LIME == "#A3E635" and ai_hud.AMBER == "#F59E0B"
    assert ai_hud.RED == "#EF4444" and ai_hud.GRID == "#111A24"
    assert ai_hud.mode_color(MODE_AGENT) == ai_hud.MAGENTA
    assert ai_hud.mode_color(MODE_CHAT) == ai_hud.CYAN
    assert ai_hud.tool_icon("list_directory") == "folder"
    assert ai_hud.tool_icon("read_file") == "text"
    assert ai_hud.tool_icon("run_shell") == "server"
    assert ai_hud.tool_icon("web_fetch") == "cloud"


# ====================================== HUD v3: вордмарк, скан-линии, диалоги
def test_wordmark_has_gradient_ai_and_no_extra_captions(root):
    """ECO BURO обычным начертанием, AI крупнее и с градиентом циан→магента."""
    panel = _panel(root, FakeAiClient(STATE))
    pump(root, 0.3)
    mark = panel.wordmark
    assert mark.eco_label.cget("text") == "ECO BURO"
    assert mark.AI_TEXT == "AI"
    assert 4 <= (mark.ai_size - mark.eco_size) <= 6
    colors = [str(color).lower() for color in mark.drawn_colors()]
    assert colors == [HUD["cyan"].lower(), HUD["magenta"].lower()]
    assert mark.ai_canvas.find_withtag("ai_glow")      # лёгкая подсветка/ореол
    # Строка под вордмарком и подпись под композером убраны, а короткая
    # строка о месте выполнения инструментов переехала в «Пульт».
    assert getattr(panel, "subtitle_label", None) is None
    assert getattr(panel, "warning", None) is None
    assert panel.insp_local_note.winfo_manager() != ""
    assert "сервер" in panel.insp_local_note.cget("text")
    panel.destroy()


def test_scanlines_toggle_default_on_and_persisted(root):
    """Скан-линии включены по умолчанию, переключаются и живут в конфиге."""
    config = FakeConfig(anim_level="full", animations=True)
    panel = _panel(root, FakeAiClient(STATE), config=config)
    pump(root, 0.4)
    assert panel._scanlines is True          # по умолчанию включены
    assert panel.btn_scanlines.cget("text") == "СКАН-ЛИНИИ: ВКЛ"
    assert panel.feed_grid.find_withtag("scanlines")     # линии нарисованы

    panel.btn_scanlines._invoke()
    pump(root, 0.3)
    assert panel._scanlines is False
    assert config["ai_scanlines"] is False and config.saved >= 1
    assert panel.feed_grid.find_withtag("scanlines") == ()
    assert panel.btn_scanlines.cget("text") == "СКАН-ЛИНИИ: ВЫКЛ"

    panel.btn_scanlines._invoke()
    pump(root, 0.3)
    assert panel._scanlines is True
    assert config["ai_scanlines"] is True
    assert panel.feed_grid.find_withtag("scanlines")
    panel.destroy()


@pytest.mark.parametrize("level,pulses", [("full", True), ("off", False)])
def test_thinking_dot_pulses_only_with_animations(root, tmp_path, level, pulses):
    release = threading.Event()

    def run(engine):
        release.wait(5)
        engine.on_done({"text": "Готово"})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path,
                        config=FakeConfig(anim_level=level, animations=True))
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Подумай")
    panel.send()
    assert pump_until(root, lambda: panel._agent_phase == "thinking"
                      and panel._pulse_active)
    pump(root, 0.2)
    if pulses:
        assert panel._animations is True
        assert panel._pulse_job is not None
    else:
        assert panel._animations is False
        assert panel._pulse_job is None
    panel.stop_agent()
    release.set()
    pump(root, 0.2)
    panel.destroy()


def test_topup_dialog_hud_status_colors_copy_and_inline_error(root):
    """Пополнение: быстрые суммы, статусы заявок, копирование, ошибка строкой."""
    state = dict(STATE, requests=[
        {"id": 1, "amount_rub": 500, "tokens": 3333333, "status": "pending",
         "ts": time.time()},
        {"id": 2, "amount_rub": 1000, "tokens": 6666666, "status": "approved",
         "ts": time.time()},
        {"id": 3, "amount_rub": 3000, "tokens": 20000000, "status": "rejected",
         "ts": time.time()},
    ])
    panel = _panel(root, FakeAiClient(state))
    assert pump_until(root, lambda: panel.balance == 42000)
    dialog = panel.open_topup()
    pump(root, 0.3)
    assert dialog.heading.cget("text") == "ПОПОЛНЕНИЕ"
    assert dialog.panel_frame.winfo_exists()
    assert dialog.amount_entry.cget("bg") == HUD["panel2"]
    assert dialog.winfo_toplevel().cget("bg") == HUD["bg"]
    assert "42 000" in dialog.balance_top.cget("text")

    # Быстрая сумма заполняет поле и пересчитывает токены на лету.
    dialog.btn_quick[3000]._invoke()
    pump(root, 0.1)
    assert dialog._amount() == 3000
    assert "20 000 000" in dialog.preview.cget("text")

    # Статусы заявок: цвет и подпись.
    assert [row["status"] for row in dialog.request_rows] == [
        "ОЖИДАЕТ", "ЗАЧИСЛЕНО", "ОТКЛОНЕНО"]
    assert [row["color"] for row in dialog.request_rows] == [
        HUD["amber"], HUD["lime"], HUD["red"]]

    # Копирование реквизитов и тост.
    assert dialog.copy_details() is True
    pump(root, 0.1)
    assert dialog.toast_label.cget("text") == "Скопировано"
    assert "Сбербанк" in dialog.clipboard_get()

    # Ошибка — строкой в диалоге, без модального окна.
    dialog.set_amount("0")
    dialog._pay()
    pump(root, 0.1)
    assert dialog.status.cget("text") == ai.MESSAGES["bad_amount"]
    assert dialog._busy is False
    dialog.close()
    panel.destroy()


def test_approval_dialog_hud_chip_args_and_enter(root, tmp_path):
    """Подтверждение: чип инструмента, обрезанные аргументы, Enter = разрешить."""
    long_arg = "C:/вне/рабочей/папки/" + "очень-длинный-путь/" * 8

    def run(engine):
        value = engine.on_approval({
            "tool": "write_file",
            "args": {"path": long_arg, "mode": "write"},
            "reason": "Нужно сохранить отчёт вне рабочей папки",
        })
        engine.answers.append(value)
        engine.on_done({"text": "Готово"})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Сохрани отчёт")
    panel.send()
    assert pump_until(root, lambda: panel._approval_dialog is not None)
    dialog = panel._approval_dialog

    assert dialog.heading.cget("text") == "РАЗРЕШИТЬ ДЕЙСТВИЕ?"
    assert dialog.tool_chip.label.cget("text") == "write_file"
    assert dialog.args_label.cget("text").startswith("Аргументы:")
    assert "…" in dialog.args_label.cget("text")       # длинный путь обрезан
    assert "вне рабочей папки" in dialog.scope_label.cget("text")
    assert dialog.outside is True
    assert dialog.btn_allow.cget("text") == "РАЗРЕШИТЬ"
    assert dialog.btn_today.cget("text") == "НА СЕГОДНЯ"
    assert dialog.btn_reject.cget("text") == "ЗАПРЕТИТЬ"
    assert dialog.btn_allow._accent == HUD["lime"]
    assert dialog.btn_today._accent == HUD["cyan"]
    assert dialog.btn_reject.variant == "danger"
    assert dialog.args_label.cget("bg") == HUD["panel2"]
    assert dialog.bind("<Return>") and dialog.bind("<Escape>")

    # Enter — разрешить. Событие шлём прямо в окно подтверждения; корень
    # на время теста показываем, иначе Toplevel не получает фокус.
    root.deiconify()
    dialog.deiconify()
    dialog.focus_force()
    pump(root, 0.2)
    dialog.event_generate("<Return>", when="now")
    assert pump_until(root, lambda: engine.answers == ["once"])
    assert panel._approval_dialog is None
    try:
        root.withdraw()
    except tk.TclError:
        pass
    panel.destroy()

# ============================================================ пункт 6: DnD
def _write_drop_file(path, text="данные"):
    """Создать маленький поддерживаемый файл для drop-тестов."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_drop_expands_folders_depth_and_caps(tmp_path):
    """Папка: рекурсивно, не глубже 3 уровней, не больше 20 файлов."""
    folder = tmp_path / "Папка с файлами"
    (folder / "sub" / "sub2" / "sub3" / "sub4").mkdir(parents=True)
    _write_drop_file(folder / "one.txt", "a")
    _write_drop_file(folder / "sub" / "two.md", "b")
    _write_drop_file(folder / "sub" / "sub2" / "sub3" / "three.py", "c")
    _write_drop_file(folder / "sub" / "sub2" / "sub3" / "sub4" / "deep.txt", "d")
    (folder / "skip.exe").write_bytes(b"x")

    files, skipped = expand_dropped_paths([folder])
    names = sorted(path.name for path in files)
    assert names == ["one.txt", "three.py", "two.md"]
    assert skipped == 1                      # .exe не поддерживается

    bulk = tmp_path / "bulk"
    for index in range(25):
        _write_drop_file(bulk / f"f{index:02d}.txt", "x")
    files, skipped = expand_dropped_paths([bulk])
    assert len(files) == 20 and skipped >= 5  # лимит 20 файлов


def test_drop_event_attaches_multiple_files_and_folder(root, tmp_path):
    """Событие drop с несколькими путями и папкой (пути в фигурных скобках)."""
    panel = _panel(root, FakeAiClient(STATE))
    assert pump_until(root, lambda: panel.balance == 42000)
    spaced = _write_drop_file(tmp_path / "имя с пробелом.txt", "текст")
    folder = tmp_path / "вложенная папка"
    _write_drop_file(folder / "вложенный.txt", "данные")
    data = "{" + str(spaced) + "} {" + str(folder) + "}"

    assert panel._on_drop(SimpleNamespace(data=data)) == "copy"
    names = [att["name"] for att in panel._pending_attachments]
    assert "имя с пробелом.txt" in names
    assert "вложенный.txt" in names
    assert panel.attach_bar.winfo_manager() != ""       # чипы появились
    assert "Прикреплено файлов: 2" in panel.notice.cget("text")
    panel.destroy()


def test_drop_respects_attachment_limits_and_toast(root, tmp_path):
    """Как у скрепки: 5 файлов и 25 МБ; ошибки — строкой, без диалогов."""
    panel = _panel(root, FakeAiClient(STATE))
    assert pump_until(root, lambda: panel.balance == 42000)
    folder = tmp_path / "много"
    for index in range(7):
        _write_drop_file(folder / f"file{index}.txt", "x")
    bad = tmp_path / "bad.exe"
    bad.write_bytes(b"x")

    added, errors = panel._attach_dropped_paths([str(folder), str(bad)])
    assert len(added) == 5
    assert len(panel._pending_attachments) == 5
    notice = panel.notice.cget("text")
    assert "не больше 5" in notice
    assert "Пропущено файлов: 1" in notice
    panel.destroy()


def test_drop_enter_highlights_and_shows_hint(root):
    """<<DropEnter>>: циановая рамка ленты/композера и подсказка."""
    panel = _panel(root, FakeAiClient(STATE))
    assert pump_until(root, lambda: panel.balance == 42000)
    assert panel._on_drop_enter(SimpleNamespace()) == "copy"
    assert panel._drop_active
    assert panel.drop_hint.winfo_manager() == "grid"
    assert panel.drop_hint.cget("text") == "Отпустите, чтобы прикрепить"
    assert panel.feed_holder.cget("highlightbackground") == panel.p["cyan"]
    assert panel.composer._glow == panel.p["cyan"]
    # <<DropLeave>> возвращает обычную рамку и прячет подсказку.
    panel._on_drop_leave(SimpleNamespace())
    assert not panel._drop_active
    assert panel.drop_hint.winfo_manager() == ""
    assert panel.feed_holder.cget("highlightbackground") == panel.p["bg"]
    panel.destroy()


def test_dnd_registers_feed_composer_and_children(root):
    """Drop-цель — не только лента, но и Label/Text внутри пузырей."""
    panel = _panel(root, FakeAiClient(STATE))
    assert pump_until(root, lambda: panel.balance == 42000)
    assert panel._dnd_installed
    assert panel._dnd_available
    bound = panel._dnd_bound
    assert str(panel.feed_holder) in bound
    assert str(panel.feed_canvas) in bound
    assert str(panel.composer) in bound
    assert str(panel.input) in bound
    # Пузырь приветствия уже нарисован — его Label/Text тоже зарегистрированы.
    bubble = panel._bubble_objects[0]
    assert str(bubble.bubble) in bound
    assert str(bubble.text_widget) in bound
    panel.destroy()


# ====================================================== пункт 7: активность
def test_activity_panel_lists_steps_and_counter(root, tmp_path):
    """Панель: текущий шаг, таймлайн времени/имени/статуса и счётчик N / 30."""
    def run(engine):
        for name, args in [
                ("read_file", {"path": "КП.docx"}),
                ("web_search", {"query": "экспертиза конструкций"}),
                ("write_file", {"path": "отчёт.md"}),
                ("list_directory", {"path": "C:/Projects"}),
                ("run_command", {"command": "python check.py"})]:
            engine.on_event({"type": "tool", "phase": "start",
                             "name": name, "args": dict(args)})
            engine.on_event({"type": "tool", "phase": "end",
                             "name": name, "args": dict(args),
                             "result": "ок"})
        engine.on_done({"text": "Готово"})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Проверь папку и сайт")
    panel.send()
    assert pump_until(root, lambda: len(panel._activity_steps) == 5
                      and not panel._agent_busy)

    assert panel.activity_counter.cget("text") == "5 / 30"
    timeline = panel.activity_timeline.get("1.0", "end-1c")
    assert "Читает файл КП.docx" in timeline
    assert "Ищет в интернете: экспертиза конструкций" in timeline
    assert "Пишет файл отчёт.md" in timeline
    assert timeline.count("готово") == 5
    # Время в каждой строке (ЧЧ:ММ:СС) — это таймлайн, а не просто список.
    assert timeline.count(":") >= 10
    assert "Сейчас:" in panel.activity_current.cget("text")
    # Лента не дублирует сводку: карточки инструментов остаются на месте.
    assert len(panel._tool_cards) == 5
    panel.destroy()


def test_activity_subagent_row_only_with_signs(root, tmp_path):
    """Подагент — отдельная строка; у обычного инструмента её нет."""
    gate = threading.Event()

    def run(engine):
        engine.on_event({"type": "tool", "phase": "start",
                         "name": "read_file", "args": {"path": "a.txt"}})
        engine.on_event({"type": "tool", "phase": "end",
                         "name": "read_file", "args": {"path": "a.txt"}})
        # Обычный инструмент строку подагента не показывает.
        engine.on_event({"type": "tool", "phase": "start",
                         "name": "subagent",
                         "args": {"task": "Проверить реквизиты",
                                  "agentId": "sa-7",
                                  "parentSession": "sess-1"}})
        gate.wait(5)
        engine.on_event({"type": "tool", "phase": "end",
                         "name": "subagent",
                         "args": {"task": "Проверить реквизиты",
                                  "agentId": "sa-7"},
                         "result": "готово"})
        engine.on_done({})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    assert panel.subagent_row.winfo_manager() == ""      # до события скрыта
    panel.input.insert("1.0", "Делегируй проверку")
    panel.send()
    assert pump_until(root, lambda: panel.subagent_row.winfo_manager() != "")
    assert "Подагент: Проверить реквизиты" in panel.subagent_label.cget("text")
    assert "работает" in panel.subagent_label.cget("text")
    assert panel._agent_steps == 1                       # подагент — не шаг
    assert "sa-7" not in panel.activity_timeline.get("1.0", "end-1c")
    gate.set()
    assert pump_until(root, lambda: "готово" in panel.subagent_label.cget("text")
                      and not panel._agent_busy)
    panel.destroy()


def test_activity_collapse_is_persisted_in_config(root, tmp_path):
    """Свёрнутость панели живёт в конфиге ``ai_activity_open``."""
    config = FakeConfig()
    panel = _panel(root, FakeAiClient(STATE), config=config,
                   mode_file=tmp_path / "activity_mode.json")
    assert pump_until(root, lambda: panel.balance == 42000)
    assert panel.activity_body.winfo_manager() == "pack"
    assert panel._activity_open is True

    assert panel.set_activity_open(False) is False
    assert panel.activity_body.winfo_manager() == ""
    assert config["ai_activity_open"] is False
    assert config["ai_step_limit"] == 30
    panel.destroy()

    restored = FakeConfig()
    restored.update(config)
    again = _panel(root, FakeAiClient(STATE), config=restored,
                   mode_file=tmp_path / "activity_mode2.json")
    assert again._activity_open is False
    assert again.activity_body.winfo_manager() == ""
    again.destroy()


# ============================================= оценка стоимости (дополнение)
def test_cost_estimate_debounce_tariff_and_thinking(root, tmp_path):
    """«≈ N t · X ₽»: 300 мс паузы, тариф из /ai/state и множитель мышления."""
    panel = _panel(root, FakeAiClient(STATE))
    assert pump_until(root, lambda: panel.balance == 42000)
    assert panel.rub_per_million == 150
    assert panel.cost_estimate.winfo_manager() == ""     # пусто — скрыто

    panel.input.insert("1.0", "x" * 4000)
    panel._on_input_key()
    assert panel._cost_job is not None                   # debounce заведён
    assert panel.cost_estimate.winfo_manager() == ""     # ещё не пересчитали
    pump(root, 0.45)
    assert panel.cost_estimate.winfo_manager() == "grid"
    assert "≈ 1 000 t" in panel.cost_estimate.cget("text")

    # Пока 300 мс не прошли, на экране прежняя оценка.
    panel.input.insert("end", "y" * 4000)
    panel._on_input_key()
    assert "≈ 1 000 t" in panel.cost_estimate.cget("text")
    pump(root, 0.45)
    assert "≈ 2 000 t" in panel.cost_estimate.cget("text")

    # Глубокое мышление: ×2,5 и пометка.
    assert panel.set_thinking(True)
    pump(root, 0.45)
    text = panel.cost_estimate.cget("text")
    assert "≈ 5 000 t" in text and "(с мышлением)" in text

    # Тариф берётся из состояния: 300 ₽ за 1 млн → другая сумма.
    panel.rub_per_million = 300
    panel._render_cost_estimate()
    assert "1,5 ₽" in panel.cost_estimate.cget("text")

    # Пустой ввод (и нет вложений) — строку прячем.
    panel.input.delete("1.0", "end")
    panel._on_input_key()
    pump(root, 0.45)
    assert panel.cost_estimate.winfo_manager() == ""
    panel.destroy()


def test_cost_estimate_counts_attachments(root, tmp_path):
    """Текст вложения входит в оценку (символы/4)."""
    panel = _panel(root, FakeAiClient(STATE))
    assert pump_until(root, lambda: panel.balance == 42000)
    path = _write_drop_file(tmp_path / "смета.txt", "a" * 800)
    added, errors = panel.add_attachments([str(path)])
    assert added and not errors
    pump(root, 0.45)
    assert panel.cost_estimate.winfo_manager() == "grid"
    assert "≈ 200 t" in panel.cost_estimate.cget("text")
    panel.destroy()


# ==================================================== лимит шагов (дополнение)
def _limit_engine(steps=3):
    """Движок: на первый ход делает N шагов, на «Продолжи…» — завершается."""
    def run(engine):
        prompt = engine.runs[-1] if engine.runs else ""
        if prompt.startswith("Продолжи"):
            engine.on_done({"text": "продолжил"})
            return
        for _index in range(steps):
            engine.on_event({"type": "tool", "phase": "start",
                             "name": "read_file", "args": {"path": "КП.docx"}})
            engine.on_event({"type": "tool", "phase": "end",
                             "name": "read_file", "args": {"path": "КП.docx"},
                             "result": "ок"})
        engine.on_done({})
    return FakeAgentEngine(run)


def test_step_limit_stops_engine_and_prompts(root, tmp_path):
    """30-й (настроенный) шаг останавливает движок и спрашивает о продолжении."""
    config = FakeConfig(ai_step_limit=3)
    engine = _limit_engine(3)
    panel = agent_panel(root, engine, tmp_path, config=config)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Проверь документы")
    panel.send()
    assert pump_until(root, lambda: panel._agent_limit_hit
                      and not panel._agent_busy)

    assert engine.stops == 1                       # движок остановлен
    assert panel._agent_steps == 3
    assert panel._agent_step_limit == 3
    assert panel.activity_counter.cget("text") == "3 / 3"
    assert panel.activity_counter.cget("fg") == panel.p["red"]
    assert panel._step_limit_row is not None
    assert "Достигнут лимит 3 шагов" in panel._step_limit_row.label.cget("text")
    assert panel.btn_limit_continue.winfo_manager() == "pack"
    assert panel.btn_limit_stop.winfo_manager() == "pack"
    assert pump_until(root, lambda: panel.input.cget("state") == "normal")
    panel.destroy()


def test_step_limit_continue_extends_and_reset_clears(root, tmp_path):
    """«ПРОДОЛЖИТЬ» — ещё N шагов и новый ход; новый чат сбрасывает счётчик."""
    config = FakeConfig(ai_step_limit=3)
    engine = _limit_engine(3)
    panel = agent_panel(root, engine, tmp_path, config=config)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Проверь документы")
    panel.send()
    assert pump_until(root, lambda: panel._agent_limit_hit
                      and not panel._agent_busy)

    panel.btn_limit_continue.invoke()
    assert pump_until(root, lambda: len(engine.runs) >= 2
                      and not panel._agent_busy)
    assert panel._agent_step_limit == 6
    assert panel._agent_steps == 3
    assert panel._agent_limit_hit is False
    assert panel.activity_counter.cget("text") == "3 / 6"
    assert engine.runs[-1].startswith("Продолжи")
    assert "Лимит увеличен до 6" in panel._step_limit_row.label.cget("text")

    # Новый чат — новая сессия: счётчик и лимит снова с нуля.
    panel.new_chat()
    assert panel._agent_steps == 0
    assert panel._agent_step_limit == 3
    assert panel._agent_limit_hit is False
    assert panel._step_limit_row is None
    assert panel.activity_counter.cget("text") == "0 / 3"
    panel.destroy()


def test_step_limit_stop_button_leaves_run_stopped(root, tmp_path):
    """«ОСТАНОВИТЬСЯ» гасит кнопки и не запускает новый ход."""
    config = FakeConfig(ai_step_limit=2)
    engine = _limit_engine(2)
    panel = agent_panel(root, engine, tmp_path, config=config)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Проверь документы")
    panel.send()
    assert pump_until(root, lambda: panel._agent_limit_hit
                      and not panel._agent_busy)
    runs_before = len(engine.runs)
    panel.btn_limit_stop.invoke()
    pump(root, 0.2)
    assert not panel.btn_limit_continue.is_enabled()
    assert "остановлен" in panel._step_limit_row.label.cget("text").lower()
    assert len(engine.runs) == runs_before
    panel.destroy()


def test_activity_warns_when_steps_over_twenty(root, tmp_path):
    """После 20 шагов (до лимита) панель показывает предупреждение."""
    config = FakeConfig(ai_step_limit=30)
    engine = _limit_engine(21)
    panel = agent_panel(root, engine, tmp_path, config=config)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Прочитай всё")
    panel.send()
    assert pump_until(root, lambda: panel._agent_steps == 21
                      and not panel._agent_busy)
    assert panel.activity_warning.winfo_manager() != ""
    assert "больше 20" in panel.activity_warning.cget("text")
    assert panel.activity_counter.cget("fg") == panel.p["amber"]
    panel.destroy()


# ======================================== п. 3: экспорт переписки (MD/TXT/PDF)
def _seed_export_chat(path):
    """Чат с вложением и markdown-ответом — общий сценарий для экспорта."""
    data = ai_store.empty_data()
    chat = ai_store.new_chat(data, "agent", "Экспертиза конструкции")
    chat["dsh_session_id"] = "sess-export-1"
    now = time.time()
    ai_store.append_message(data, chat["id"], {
        "role": "user", "text": "Нужно КП по экспертизе конструкций.",
        "ts": now - 60,
        "attachments": [{"name": "смета.txt", "size": 4096, "kind": "text"}],
    })
    ai_store.append_message(data, chat["id"], {
        "role": "assistant", "text": "**Готово**: срок — 10 рабочих дней.",
        "ts": now,
    })
    ai_store.save("anna", data, path=path)
    return data


def test_export_chat_markdown_and_txt_content(root, tmp_path):
    """Markdown: шапка/дата/режим/сообщения/вложения; TXT — без разметки."""
    path = tmp_path / "anna.json"
    _seed_export_chat(path)
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna",
                   mode=MODE_AGENT)
    pump(root, 0.2)

    md_path = tmp_path / "переписка.md"
    assert panel.export_chat("md", md_path) == md_path
    text = md_path.read_text(encoding="utf-8")
    assert text.startswith("# Экспертиза конструкции")
    assert "**Дата:**" in text
    assert "**Режим:** Агент" in text
    assert "**Сессия DSH:** `sess-export-1`" in text
    assert "## ВЫ ·" in text and "## АГЕНТ ·" in text
    assert "Нужно КП по экспертизе конструкций." in text
    # Markdown-исходник ответа не должен терять разметку.
    assert "**Готово**: срок — 10 рабочих дней." in text
    assert "**Вложения:**" in text and "смета.txt — 4,0 КБ (text)" in text
    assert "Сохранено: переписка.md" in panel.notice.cget("text")
    assert panel._last_export == md_path

    txt_path = tmp_path / "переписка.txt"
    assert panel.export_chat("txt", txt_path) == txt_path
    plain = txt_path.read_text(encoding="utf-8")
    assert "ЭКСПЕРТИЗА КОНСТРУКЦИИ" in plain
    assert "Режим: Агент" in plain
    assert "ВЫ ·" in plain and "АГЕНТ ·" in plain
    assert "**Готово**" not in plain
    assert "Готово: срок — 10 рабочих дней." in plain
    assert "Вложения:" in plain and "  - смета.txt — 4,0 КБ (text)" in plain
    panel.destroy()


def test_export_menu_hides_pdf_without_word_and_saves_with_it(
        root, tmp_path, monkeypatch):
    """PDF-пункт неактивен без Word с подсказкой; с Word — сохраняет файл."""
    path = tmp_path / "anna.json"
    _seed_export_chat(path)
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna",
                   mode=MODE_AGENT)
    pump(root, 0.2)

    monkeypatch.setattr(ai_chat, "pdf_available", lambda: False)
    menu = panel._show_export_menu()
    pump(root, 0.1)
    assert menu is not None and menu.winfo_exists()
    assert panel._export_menu_items["md"]["enabled"] is True
    assert panel._export_menu_items["txt"]["enabled"] is True
    pdf_item = panel._export_menu_items["pdf"]
    assert pdf_item["enabled"] is False
    assert "Word" in pdf_item["hint"]
    assert pdf_item["label"].cget("text") == "PDF (.pdf)"
    # Прямой экспорт в PDF тоже честно отказывает, файла не появляется.
    target = tmp_path / "переписка.pdf"
    assert panel.export_chat("pdf", target) is None
    assert not target.exists()
    assert "PDF" in panel.notice.cget("text")
    panel._close_export_menu()

    # Word «появился»: пункт активен, конвертер подставной.
    monkeypatch.setattr(ai_chat, "pdf_available", lambda: True)
    monkeypatch.setattr(
        ai_chat, "export_chat_pdf",
        lambda chat, out: (Path(out).write_bytes(b"%PDF-1.4\n"),
                           Path(out))[1])
    menu = panel._show_export_menu()
    pump(root, 0.1)
    assert panel._export_menu_items["pdf"]["enabled"] is True
    assert panel.export_chat("pdf", target) == target
    assert target.exists() and target.read_bytes().startswith(b"%PDF")
    assert "Сохранено: переписка.pdf" in panel.notice.cget("text")
    panel._close_export_menu()
    panel.destroy()


# ================================================= п. 4: поиск (Ctrl+F)
def test_search_highlights_navigates_and_esc_clears(root, tmp_path):
    """Поиск находит сообщения и заголовки, листает и снимает подсветку."""
    path = tmp_path / "anna.json"
    data = _seed_store(path, [
        ("Смета по объекту", "chat",
         [("user", "Посчитай смету."),
          ("assistant", "Смета готова: 85 000 ₽. Вторая смета ниже.")], ""),
        ("Письмо заказчику", "chat", [("user", "Напиши письмо.")], ""),
    ])
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna")
    pump(root, 0.3)
    # Активным после сева становится последний чат — открываем нужный.
    assert panel.activate_chat(data["chats"][0]["id"])
    pump(root, 0.2)

    assert panel.open_search() is not None
    panel.search_input.insert(0, "смет")
    panel._search_refresh()
    pump(root, 0.2)
    results = panel._search_results
    messages = [item for item in results if item["kind"] == "message"]
    titles = [item for item in results if item["kind"] == "title"]
    assert len(messages) == 3               # 1 в вопросе + 2 в ответе
    assert len(titles) == 1                 # заголовок первого чата
    assert panel.search_counter.cget("text") == f"1 из {len(results)}"
    widget = messages[0]["widget"]
    assert widget.tag_ranges(ai_chat.SEARCH_TAG)
    assert widget.tag_ranges(ai_chat.SEARCH_CURRENT_TAG)
    assert str(widget.tag_cget(ai_chat.SEARCH_TAG, "background")) == \
        HUD["search_hit"]

    # Enter: следующее совпадение, Shift+Enter (search_prev) — назад.
    assert panel.search_next() == "break"
    pump(root, 0.1)
    assert panel._search_index == 1
    assert panel.search_counter.cget("text") == f"2 из {len(results)}"
    assert panel.search_prev() == "break"
    pump(root, 0.1)
    assert panel._search_index == 0

    # Последний результат — заголовок: строка рейла подсвечена янтарным.
    panel._search_goto(len(results) - 1)
    pump(root, 0.1)
    row = next(item for item in panel._chat_rows
               if item["id"] == panel._store["active"])
    assert row["title"].cget("fg") == HUD["amber"]

    # Esc: закрывает поиск и снимает подсветку со всех сообщений.
    assert panel._on_escape_hotkey() == "break"
    pump(root, 0.1)
    assert panel._search_open is False
    assert panel._search_results == []
    assert panel.search_counter.cget("text") == ai_chat.SEARCH_EMPTY_TEXT
    for bubble in panel._bubble_objects:
        assert bubble.text_widget.tag_ranges(ai_chat.SEARCH_TAG) == ()
    assert row["title"].cget("fg") != HUD["amber"]
    panel.destroy()


def test_search_finds_other_chat_titles_only(root, tmp_path):
    """Заголовок неактивного чата — тоже результат поиска."""
    path = tmp_path / "anna.json"
    data = _seed_store(path, [
        ("Обычный чат", "chat", [("user", "Ничего особенного.")], ""),
        ("Договор подряда", "chat", [("user", "Проверь договор.")], ""),
    ])
    panel = _panel(root, FakeAiClient(STATE), store_path=path, login="anna")
    pump(root, 0.3)
    assert panel.activate_chat(data["chats"][0]["id"])
    pump(root, 0.2)
    panel.open_search()
    panel.search_input.insert(0, "подряда")
    assert panel._search_refresh() == 1
    item = panel._search_results[0]
    assert item["kind"] == "title"
    other = next(chat for chat in panel._store["chats"]
                 if chat["title"] == "Договор подряда")
    assert item["chat_id"] == other["id"]
    assert item["chat_id"] != panel._store["active"]
    panel.close_search()
    panel.destroy()


# ========================================== п. 7: превью картинок в сообщении
def test_image_attachment_shows_thumbnail_and_click_opens_file(
        root, tmp_path, monkeypatch):
    """Картинка — миниатюра до 220×160 с открытием файла по клику."""
    image_path = _make_png(tmp_path / "план.png")
    panel = _panel(root, FakeAiClient(STATE))
    pump(root, 0.2)
    added, errors = panel.add_attachments([str(image_path)])
    assert added and not errors
    panel.input.insert("1.0", "Приложил план")
    panel.send()
    assert pump_until(
        root, lambda: any(bubble.image_labels for bubble in panel._bubble_objects))

    bubble = next(b for b in panel._bubble_objects if b.image_labels)
    label = bubble.image_labels[0]
    assert label.image.width() <= panel._px(ai_chat.THUMB_SIZE[0])
    assert label.image.height() <= panel._px(ai_chat.THUMB_SIZE[1])
    assert str(image_path.resolve()) in panel._thumb_cache
    # Превью — вместо строки-чипа, а не вместе с ней.
    assert not bubble.attachment_labels

    opened = []
    monkeypatch.setattr(ai_chat.os, "startfile",
                        lambda path: opened.append(str(path)), raising=False)
    label.event_generate("<Button-1>")
    pump(root, 0.1)
    assert opened and opened[0].endswith("план.png")

    # Текстовые вложения остаются чипами — превью их не ломает.
    text_path = _write_text(tmp_path / "смета.txt", "Итого: 85 000 ₽")
    added, _errors = panel.add_attachments([str(text_path)])
    assert added
    panel._add_bubble("user", "Файл", attachments=list(panel._pending_attachments))
    pump(root, 0.2)
    chip_bubble = panel._bubble_objects[-1]
    assert chip_bubble.attachment_labels and not chip_bubble.image_labels
    assert "смета.txt" in chip_bubble.attachment_labels[0].cget("text")
    panel.destroy()


# ======================================== п. 11: копирование ответа кнопками
def test_copy_buttons_copy_plain_text_and_markdown(root):
    """«КОПИРОВАТЬ» — без разметки, «КОПИРОВАТЬ MD» — исходник в буфер."""
    panel = _panel(root, FakeAiClient(STATE))
    pump(root, 0.2)
    raw = "**Готово**: срок — 10 дней.\n- пункт `код`"
    panel._add_bubble("assistant", raw, who="Агент")
    pump(root, 0.3)
    bubble = panel._bubble_objects[-1]
    assert bubble.btn_copy is not None
    assert bubble.btn_copy.cget("text") == "КОПИРОВАТЬ"
    assert bubble.btn_copy_md.cget("text") == "КОПИРОВАТЬ MD"

    bubble.btn_copy.invoke()
    pump(root, 0.1)
    assert panel.clipboard_get() == "Готово: срок — 10 дней.\n- пункт код"
    assert "Скопировано" in panel.notice.cget("text")

    bubble.btn_copy_md.invoke()
    pump(root, 0.1)
    assert panel.clipboard_get() == raw

    # У сообщения пользователя кнопок копирования нет.
    panel._add_bubble("user", "Вопрос")
    pump(root, 0.2)
    assert panel._bubble_objects[-1].btn_copy is None
    panel.destroy()


# ============================================ п. 12: регенерация последнего
def test_regenerate_chat_resends_last_question_and_keeps_old_answer(
        root, tmp_path):
    """Повтор не дублирует вопрос, старый ответ остаётся с пометкой «(повтор)»."""
    path = tmp_path / "anna.json"
    _seed_store(path, [
        ("Диалог", "chat",
         [("user", "Первый вопрос"), ("assistant", "Первый ответ")], ""),
    ])
    client = FakeAiClient(STATE, reply="Второй ответ")
    panel = _panel(root, client, store_path=path, login="anna")
    pump(root, 0.3)
    before = len(panel._bubble_objects)

    assert panel.regenerate() is not None
    assert pump_until(root, lambda: not panel.busy
                      and len(panel._bubble_objects) == before + 1)
    # В модель ушёл только вопрос: собственный ответ не подмешивается.
    assert client.sent == [{"role": "user", "content": "Первый вопрос"}]
    texts = _bubble_texts(panel)
    assert "Первый ответ" in texts and "Второй ответ" in texts
    old = next(bubble for bubble in panel._bubble_objects
               if bubble.get_text() == "Первый ответ")
    assert old.repeat_marked is True
    assert old.repeat_note.cget("text") == "(повтор)"
    # В истории: вопрос + два ответа, без второго вопроса.
    roles = [m["role"] for m in panel._active_chat()["messages"]]
    assert roles == ["user", "assistant", "assistant"]
    # «ПОВТОРИТЬ» теперь у нового ответа.
    assert panel._bubble_objects[-1].btn_repeat.winfo_manager() == "pack"
    panel.destroy()


def test_regenerate_agent_reruns_engine_without_new_user_bubble(root, tmp_path):
    """Повтор в режиме агента: engine.run с тем же запросом, без нового пузыря."""
    engine = FakeAgentEngine(
        lambda e: e.on_done({"text": "Ответ агента"}))
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Проверь папку проекта")
    panel.send()
    assert pump_until(root, lambda: not panel._agent_busy
                      and len(engine.runs) == 1)
    user_bubbles = len([b for b in panel._bubble_objects if b.role == "user"])

    assert panel.regenerate() is not None
    assert pump_until(root, lambda: not panel._agent_busy
                      and len(engine.runs) == 2)
    assert engine.runs[1] == engine.runs[0]
    assert len([b for b in panel._bubble_objects
                if b.role == "user"]) == user_bubbles
    old = next(b for b in panel._bubble_objects
               if b.get_text() == "Ответ агента" and b.repeat_marked)
    assert old.repeat_note.cget("text") == "(повтор)"
    panel.destroy()


# ===================================== п. 10: горячие клавиши и справка «?»
def test_hotkeys_search_inspector_settings_stub_and_help(root, tmp_path):
    """Ctrl+F, Esc, Ctrl+Shift+P, Ctrl+, и справка «?» со списком сочетаний."""
    panel = _panel(root, FakeAiClient(STATE),
                   mode_file=tmp_path / "ai_mode.json")
    pump(root, 0.3)
    assert "Ctrl+F" in panel.status_hint.cget("text")

    # Ctrl+F открывает поиск, Esc — закрывает его, а не окно.
    assert panel._on_search_hotkey() == "break"
    pump(root, 0.1)
    assert panel._search_open is True
    assert panel._on_escape_hotkey() == "break"
    pump(root, 0.1)
    assert panel._search_open is False

    # Ctrl+Shift+P сворачивает/разворачивает «Пульт».
    before = panel._inspector_open
    assert panel._on_inspector_hotkey() == "break"
    pump(root, 0.2)
    assert panel._inspector_open is (not before)

    # Ctrl+, — заглушка с тостом про «Пульт».
    assert panel._on_settings_hotkey() == "break"
    pump(root, 0.1)
    assert "Пульт" in panel.notice.cget("text")

    # «?» — HUD-справка со всеми сочетаниями.
    dialog = panel.open_hotkeys()
    pump(root, 0.2)
    assert dialog is not None and dialog.winfo_exists()
    keys = [row["key"] for row in dialog.rows]
    for sequence, _action in ai_chat.HOTKEYS:
        assert sequence in keys, sequence
    assert dialog.heading.cget("text") == ai_chat.HOTKEYS_TITLE
    assert dialog.bind("<Escape>")
    assert panel._on_escape_hotkey() == "break"
    pump(root, 0.1)
    assert panel._hotkeys_dialog is None
    assert not dialog.winfo_exists()
    panel.destroy()


def test_ctrl_enter_sends_message(root):
    """Ctrl+Enter отправляет из поля ввода (клавиша Enter работает как раньше)."""
    client = FakeAiClient(STATE)
    panel = _panel(root, client)
    pump(root, 0.2)
    panel.input.insert("1.0", "Через горячую клавишу")
    assert panel._on_send_hotkey() == "break"
    assert pump_until(root, lambda: "Ответ модели" in _bubble_texts(panel))
    assert client.sent[-1]["content"] == "Через горячую клавишу"
    panel.destroy()


def test_escape_closes_search_before_stopping_agent(root, tmp_path):
    """Esc сначала закрывает поиск и только потом останавливает ход агента."""
    release = threading.Event()

    def run(engine):
        release.wait(5)
        engine.on_done({"text": "Готово"})

    engine = FakeAgentEngine(run)
    panel = agent_panel(root, engine, tmp_path)
    assert pump_until(root, lambda: panel.balance == 42000)
    panel.input.insert("1.0", "Долгий ход")
    panel.send()
    assert pump_until(root, lambda: panel._agent_busy)

    panel.open_search()
    pump(root, 0.1)
    assert panel._search_open is True
    assert panel._on_escape_hotkey() == "break"
    pump(root, 0.1)
    assert panel._search_open is False
    assert panel._agent_busy is True          # поиск закрыт, ход не тронут

    assert panel._on_escape_hotkey() == "break"
    assert pump_until(root, lambda: not panel._agent_busy)
    assert pump_until(root, lambda: engine.stops >= 1)
    assert "Остановлено" in panel.agent_status.cget("text")
    release.set()
    pump(root, 0.2)
    panel.destroy()

