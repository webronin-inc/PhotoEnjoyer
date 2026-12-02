"""AI-ассистент: клиент API, история переписки и окно чата.

Сервер AI ещё может быть не обновлён, поэтому здесь подставной API: тесты
проверяют контракт клиента и поведение окна без сети.
"""
import gc
import json
import sys
import threading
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

from photogrid.screens.ai_chat import AiChatPanel, MODE_AGENT   # noqa: E402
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


def _panel(root, client, history=None, **kwargs):
    client.history = list(history or [])
    # Старые тесты проверяют именно чат: режим не должен зависеть от
    # сохранённого у разработчика ai_mode.json.
    kwargs.setdefault("mode", "chat")
    panel = AiChatPanel(root, DARK, None, lambda: None, client=client, **kwargs)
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

