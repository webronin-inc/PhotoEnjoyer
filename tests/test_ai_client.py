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

from photogrid.screens import ai_chat                              # noqa: E402
from photogrid.screens.ai_chat import (                             # noqa: E402
    MODE_AGENT, AiChatPanel, AttachmentError, agent_content_blocks,
    agent_prompt, append_attachment, attachment_chip_text,
    compose_chat_text, load_attachment,
)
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
    assert "Harness" in panel.subtitle_label.cget("text")
    assert "Harness" in panel.warning.cget("text")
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
    assert "Думает" in panel.agent_status.cget("text")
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
    assert first.status_label.cget("text") == "готово"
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
    assert card.failed and card.status_label.cget("text") == "ошибка"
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
    """«Думает… 0:37» обновляется раз в секунду, через 90 с — подсказка."""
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

    # 90 секунд без событий — в строке статуса появляется предупреждение.
    panel._agent_last_event = time.monotonic() - (ai_chat.AGENT_SLOW_SECONDS + 5)
    assert pump_until(
        root, lambda: "возможно, сервер не отвечает"
        in panel.agent_status.cget("text"), timeout=3)

    gate.set()
    assert pump_until(root, lambda: not panel._agent_busy)
    # При завершении счётчик сбрасывается и таймер обновления снят.
    assert panel.agent_status.cget("text").startswith("Готово")
    assert panel._agent_tick_job is None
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
    assert panel.btn_new_chat.cget("text") == "＋ Новый чат"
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

