"""AI-ассистент: клиент API, история переписки и окно чата.

Сервер AI ещё может быть не обновлён, поэтому здесь подставной API: тесты
проверяют контракт клиента и поведение окна без сети.
"""
import gc
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from photogrid.account import ai                                  # noqa: E402
from photogrid.account.api import ApiError, NetworkError          # noqa: E402

STATE = {
    "enabled": True,
    "balance": 42000,
    "model": "deepseek-flash",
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
        self.error = None
        self.topup_request = None

    def request(self, method, path, data=None, query=None, timeout=None, **kwargs):
        self.calls.append({"method": method, "path": path, "data": data,
                           "timeout": timeout})
        if path == "/ai/state":
            return json.loads(json.dumps(self.state_data))
        if path == "/ai/chat":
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

from photogrid.screens.ai_chat import AiChatPanel                  # noqa: E402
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

    def state(self):
        return json.loads(json.dumps(self.state_data))

    def chat(self, messages, max_tokens=None):
        self.sent = list(messages)
        if self.chat_error is not None:
            raise self.chat_error
        return {"reply": self.reply, "usage": {"in": 10, "out": 20, "charged": 90},
                "balance": self.balance_after}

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


def _panel(root, client, history=None):
    client.history = list(history or [])
    panel = AiChatPanel(root, DARK, None, lambda: None, client=client)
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


def test_panel_draws_balance_and_greeting(root):
    client = FakeAiClient(STATE)
    panel = _panel(root, client)
    assert pump_until(root, lambda: panel.balance == 42000)
    assert "42 000 токенов" in panel.balance_label.cget("text")
    assert panel.input.cget("state") == "normal"
    assert not panel.blocked
    assert panel.title_label.cget("text") == "AI-ассистент"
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
    assert "39 470 токенов" in panel.balance_label.cget("text")
    assert client.sent[-1] == {"role": "user",
                               "content": "Сколько стоит экспертиза?"}
    # оба сообщения сохранены в истории
    assert [m["role"] for m in client.saved] == ["user", "assistant"]
    assert panel.input.cget("state") == "normal"
    panel.destroy()


def test_panel_restores_history_from_client(root):
    history = [{"role": "user", "content": "Старый вопрос"},
               {"role": "assistant", "content": "Старый ответ"}]
    panel = _panel(root, FakeAiClient(STATE), history=history)
    pump(root, 0.2)
    assert _bubble_texts(panel) == ["Старый вопрос", "Старый ответ"]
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
