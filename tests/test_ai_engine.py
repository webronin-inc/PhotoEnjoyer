"""Тесты агентского движка DSH (``photogrid.ai_engine``) без реального рантайма.

Подменяем ``DeepSeekHarness`` фейком: проверяем конфиг SDK, нормализацию
событий, поток-дренажер одобрений, кэш «на сегодня», остановку и отображение
ошибок прокси в человеческие коды.
"""
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from photogrid import ai_engine


# ------------------------------------------------------------------ фейки
class FakeResult:
    def __init__(self, final_response="", finish_reason="completed"):
        self.final_response = final_response
        self.finish_reason = finish_reason


class FakeClient:
    """Подставной HarnessClient: очередь запросов и запись ответов."""

    def __init__(self):
        self.requests = queue.Queue()
        self.responses = []
        self.errors = []
        self._lock = threading.Lock()
        self._closed = False

    def next_request(self):
        item = self.requests.get()
        if isinstance(item, BaseException):
            raise item
        return item

    def respond(self, request_id, result):
        with self._lock:
            self.responses.append((request_id, result))

    def respond_error(self, request_id, *, code, message, data=None):
        with self._lock:
            self.errors.append((request_id, code, message))

    def push(self, request):
        self.requests.put(request)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self.requests.put(RuntimeError("runtime closed"))


class FakeSession:
    def __init__(self, harness):
        self.harness = harness
        self.prompts = []

    def run(self, prompt, *, on_notification=None, time_zone=None):
        self.prompts.append(prompt)
        self.harness.prompt_started.set()
        for notification in self.harness.notifications:
            if on_notification is not None:
                on_notification(notification)
        if self.harness.block_gate is not None:
            self.harness.block_gate.wait(5)
            if self.harness.run_error is not None:
                raise self.harness.run_error
            raise RuntimeError("runtime closed during test")
        if self.harness.run_error is not None:
            raise self.harness.run_error
        if FakeHarness.run_error_all is not None:
            raise FakeHarness.run_error_all
        return FakeResult(self.harness.final_response,
                          self.harness.finish_reason)


class _SlowSession:
    """Сессия, которая «думает», пока тест не отпустит событие."""

    def __init__(self, release, text="готово"):
        self.release = release
        self.text = text
        self.prompts = []

    def run(self, prompt, *, on_notification=None, time_zone=None):
        self.prompts.append(prompt)
        self.release.wait(5)
        return FakeResult(self.text)


class FakeHarness:
    """Подставной DeepSeekHarness: запоминает kwargs и отдаёт FakeSession."""

    instances = []
    start_error = None
    # Ошибка, которую кидает ЛЮБАЯ сессия: нужна, чтобы проверить вторую
    # неудачную попытку авто-повтора (новый harness создаётся заново).
    run_error_all = None
    # Ответ для любого созданного рантайма (удобно для fallback-повтора).
    final_response_all = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.client = FakeClient()
        # Приватное поле настоящего SDK: хвост stderr дочернего процесса.
        # ``ai_engine._runtime_stderr_tail`` читает именно его.
        self.client._stderr_lines = []
        self.session = None
        self.session_id = None
        self.started = 0
        self.closed = 0
        self.notifications = []
        self.final_response = (FakeHarness.final_response_all
                               if FakeHarness.final_response_all is not None
                               else "")
        self.finish_reason = "completed"
        self.run_error = None
        self.block_gate = None
        self.prompt_started = threading.Event()
        FakeHarness.instances.append(self)

    def start(self):
        self.started += 1
        if FakeHarness.start_error is not None:
            raise FakeHarness.start_error

    def start_session(self, session_id):
        self.session_id = session_id
        self.session = FakeSession(self)
        return self.session

    def close(self):
        self.closed += 1
        self.client.close()
        if self.block_gate is not None:
            self.block_gate.set()


def _note(method, payload):
    return SimpleNamespace(method=method, payload=payload)


def _event(event_type, data, session_id="sess-1"):
    return _note("session.event", {
        "sessionId": session_id,
        "event": {"type": event_type, "data": data, "seq": 1, "time": 0},
    })


def _approval(request_id, tool, reason="", session="sess-1"):
    return SimpleNamespace(id=request_id, method="approval/request", payload={
        "sessionId": session, "toolName": tool, "callId": "call-1",
        "reason": reason,
    })


def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def make_engine(tmp_path, monkeypatch):
    """Фабрика движка с фейковым SDK; в конце гасит все рантаймы."""
    FakeHarness.instances.clear()
    FakeHarness.start_error = None
    FakeHarness.run_error_all = None
    FakeHarness.final_response_all = None
    monkeypatch.setattr(ai_engine, "DeepSeekHarness", FakeHarness)
    # Не сканируем настоящий runtime/dsh: путь к бинарю проверяется отдельно.
    monkeypatch.setattr(ai_engine, "_find_dsh_bin", lambda directory: None)
    # Журнал движка (engine.log) — во временной папке, а не в runtime/dsh.
    dsh_dir = tmp_path / "dsh"
    monkeypatch.setattr(ai_engine, "_dsh_dir", lambda: dsh_dir)

    engines = []

    def factory(*, decision="once", on_approval=None, on_done=None,
                session="sess-1", **engine_kwargs):
        events = []
        approvals = []
        dones = []
        errors = []

        def default_approval(request):
            approvals.append(request)
            if callable(decision):
                return decision(request)
            return decision

        engine = ai_engine.AgentEngine(
            session,
            tmp_path / "workspace",
            tmp_path / "home",
            base_url="https://proxy.example/v1",
            api_key="session-token",
            on_event=events.append,
            on_approval=on_approval or default_approval,
            on_done=dones.append if on_done is None else on_done,
            on_error=errors.append,
            **engine_kwargs,
        )
        engines.append(engine)
        return SimpleNamespace(engine=engine, events=events, approvals=approvals,
                               dones=dones, errors=errors,
                               workspace=tmp_path / "workspace",
                               home=tmp_path / "home", dsh_dir=dsh_dir)

    yield factory

    for engine in engines:
        engine.stop()


# ------------------------------------------------------------------ конфиг
def test_start_configures_sdk_and_creates_directories(make_engine):
    case = make_engine()
    assert case.engine.start() is True

    harness = FakeHarness.instances[-1]
    kwargs = harness.kwargs
    assert kwargs["provider"] == "deepseek-official"
    assert kwargs["model"] == "deepseek-flash"
    assert kwargs["max_tokens"] == 8192
    assert kwargs["cwd"] == str(case.workspace.resolve())
    assert kwargs["dsh_home"] == str(case.home.resolve())
    assert kwargs["profile"] == "sdk"
    assert kwargs["approval_requests"] is True
    assert kwargs["base_url"] == "https://proxy.example/v1"
    assert kwargs["api_key"] == "session-token"
    assert kwargs["dsh_bin"] is None
    # Секреты не дублируются в env: SDK сам кладёт base_url/api_key.
    assert kwargs["env"] == {}
    assert "DEEPSEEK_API_KEY" not in kwargs["env"]

    assert harness.session_id == "sess-1"
    assert case.workspace.is_dir()
    assert case.home.is_dir()
    assert case.engine.is_running is False


def test_thinking_passes_high_reasoning_effort(make_engine):
    """Тумблер включён — SDK получает reasoning_effort="high"."""
    case = make_engine(thinking=True)
    assert case.engine.start() is True
    kwargs = FakeHarness.instances[-1].kwargs
    assert kwargs["reasoning_effort"] == "high"
    # Модель по умолчанию не меняется: выбор приходит из UI.
    assert kwargs["model"] == "deepseek-flash"


def test_thinking_off_passes_none_reasoning_effort(make_engine):
    """По умолчанию мышление выключено — reasoning_effort=None."""
    case = make_engine()
    assert case.engine.start() is True
    assert FakeHarness.instances[-1].kwargs["reasoning_effort"] is None


def test_thinking_requires_new_engine_instance(make_engine):
    """Смена мышления — это новый AgentEngine (reasoning_effort только
    передаётся при инициализации), поэтому UI пересоздаёт движок."""
    off = make_engine(thinking=False)
    on = make_engine(thinking=True)
    assert off.engine.start() and on.engine.start()
    assert FakeHarness.instances[0].kwargs["reasoning_effort"] is None
    assert FakeHarness.instances[1].kwargs["reasoning_effort"] == "high"


def test_model_choice_is_passed_to_sdk(make_engine):
    case = make_engine(model="deepseek-pro")
    assert case.engine.start() is True
    assert FakeHarness.instances[-1].kwargs["model"] == "deepseek-pro"


def test_start_is_idempotent(make_engine):
    case = make_engine()
    assert case.engine.start() is True
    assert case.engine.start() is True
    assert len(FakeHarness.instances) == 1
    assert FakeHarness.instances[0].started == 1


def test_start_passes_found_dsh_bin(make_engine, monkeypatch, tmp_path):
    exe = tmp_path / "runtime" / "dsh" / "deepseek-harness-sdk-runtime-win-x64.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    monkeypatch.setattr(ai_engine, "_find_dsh_bin", lambda directory: exe)
    case = make_engine()
    assert case.engine.start() is True
    assert FakeHarness.instances[-1].kwargs["dsh_bin"] == str(exe)


# ------------------------------------------------- персона Eco Buro System
def test_start_passes_ecoburo_persona_patch(make_engine):
    """Патч профиля реально доезжает до SDK: путь есть и файл существует."""
    case = make_engine()
    assert case.engine.start() is True
    patches = FakeHarness.instances[-1].kwargs["patches"]
    assert isinstance(patches, tuple) and len(patches) == 1
    patch = Path(patches[0])
    assert patch.is_file()
    assert patch.name == "ecoburo.yml"
    # файл лежит рядом с движком: photogrid/dsh/ecoburo.yml
    assert patch.parent.name == "dsh"
    assert patch.parent.parent.name == "photogrid"
    text = patch.read_text(encoding="utf-8")
    assert "Eco Buro System" in text
    assert "system-prompt" in text             # правится строка персоны профиля
    assert "personaPrefix" in text
    # Действующая персона — не кодинг-агент из профиля sdk (в комментариях
    # файла старая формулировка упоминается как объяснение, поэтому смотрим
    # только значение personaPrefix).
    persona = text.split("personaPrefix:", 1)[1]
    assert "coding agent" not in persona
    assert "coding agent" not in persona.lower()


def test_patch_path_resolves_near_the_module():
    path = ai_engine._patch_path()
    assert path is not None and path.is_file()
    assert path == (Path(ai_engine.__file__).resolve().parent
                    / "dsh" / "ecoburo.yml")


def test_profile_patches_is_empty_without_file(monkeypatch, tmp_path):
    monkeypatch.setattr(ai_engine, "_patch_path", lambda: None)
    assert ai_engine._profile_patches() == ()


# ------------------------------------- Windows: консоль рантайма не вылезает
@pytest.mark.skipif(os.name != "nt", reason="патч консоли только для Windows")
def test_popen_patch_hides_only_the_dsh_runtime(monkeypatch):
    """CREATE_NO_WINDOW + SW_HIDE — для рантайма DSH и ни для кого больше."""
    calls = []

    class RecordingPopen:
        def __init__(self, *args, **kwargs):
            calls.append((args, kwargs))

    monkeypatch.setattr(ai_engine.subprocess, "Popen", RecordingPopen)
    monkeypatch.setattr(ai_engine, "_popen_patched", False)

    assert ai_engine._patch_popen_for_runtime() is True
    patched = ai_engine.subprocess.Popen
    # повторный вызов идемпотентен: второй обёртки не появляется
    assert ai_engine._patch_popen_for_runtime() is True
    assert ai_engine.subprocess.Popen is patched

    runtime = (r"C:\Program Files\Eco Buro System\runtime\dsh"
               r"\deepseek_harness_runtime\runtime"
               r"\deepseek-harness-sdk-runtime-win-x64.exe")
    patched([runtime, "--profile", "sdk", "--patch", "x.yml"])
    args, kwargs = calls[-1]
    assert isinstance(kwargs["startupinfo"], subprocess.STARTUPINFO)
    assert kwargs["creationflags"] & ai_engine.CREATE_NO_WINDOW
    assert kwargs["startupinfo"].dwFlags & ai_engine.STARTF_USESHOWWINDOW
    assert kwargs["startupinfo"].wShowWindow == ai_engine.SW_HIDE

    # Чужой процесс (Word, updater, консольный лаунчер) не трогаем.
    patched(["notepad.exe"])
    _args, kwargs = calls[-1]
    assert "creationflags" not in kwargs
    assert "startupinfo" not in kwargs
    assert ai_engine._is_runtime_command(["bin\\dsh.exe"]) is False
    assert ai_engine._is_runtime_command([runtime]) is True


def test_popen_patch_is_noop_off_windows(monkeypatch):
    monkeypatch.setattr(ai_engine, "_popen_patched", False)
    monkeypatch.setattr(ai_engine.os, "name", "posix")
    original = ai_engine.subprocess.Popen
    assert ai_engine._patch_popen_for_runtime() is False
    assert ai_engine.subprocess.Popen is original


# ------------------------------------------------ журнал движка (engine.log)
def test_engine_log_writes_start_run_and_close(make_engine):
    case = make_engine()
    assert case.engine.start() is True
    thread = case.engine.run("привет")
    thread.join(3)
    log = (case.dsh_dir / "engine.log").read_text(encoding="utf-8")
    assert "[start]" in log and "profile=sdk" in log
    assert "ecoburo.yml" in log                 # видно, какой патч передан
    assert "[run]" in log                       # старт и конец хода
    assert "завершён" in log

    case.engine.stop()
    log = (case.dsh_dir / "engine.log").read_text(encoding="utf-8")
    assert "[close]" in log


# ------------------------------------------------------- каталог рантайма
def test_log_warning_writes_engine_log(make_engine):
    """Предупреждение из UI (запрет мышления) попадает в engine.log."""
    case = make_engine()
    ai_engine.log_warning("thinking: администратор запретил мышление")
    log = (case.dsh_dir / "engine.log").read_text(encoding="utf-8")
    assert "[thinking]" in log
    assert "администратор запретил мышление" in log


def test_dsh_dir_env_override(tmp_path, monkeypatch):
    target = tmp_path / "custom-dsh"
    target.mkdir()
    monkeypatch.setenv("ECOBURO_DSH_DIR", str(target))
    assert ai_engine._dsh_dir() == target.resolve()


def test_dsh_dir_source_and_frozen(tmp_path, monkeypatch):
    monkeypatch.delenv("ECOBURO_DSH_DIR", raising=False)
    monkeypatch.delattr(ai_engine.sys, "frozen", raising=False)
    expected = Path(ai_engine.__file__).resolve().parents[1] / "runtime" / "dsh"
    assert ai_engine._dsh_dir() == expected

    monkeypatch.setattr(ai_engine.sys, "frozen", True, raising=False)
    monkeypatch.setattr(ai_engine.sys, "executable",
                        str(tmp_path / "EcoBuroSystem.exe"))
    assert ai_engine._dsh_dir() == (tmp_path / "runtime" / "dsh")


def test_runtime_dir_is_added_to_sys_path(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime" / "dsh"
    package = runtime / "deepseek_harness"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "class DeepSeekHarness:\n    pass\n", encoding="utf-8")
    (package / "errors.py").write_text(
        "class JsonRpcError(Exception):\n    pass\n\n"
        "class TransportClosedError(Exception):\n    pass\n",
        encoding="utf-8")

    monkeypatch.setenv("ECOBURO_DSH_DIR", str(runtime))
    monkeypatch.setattr(ai_engine, "DeepSeekHarness", None)
    monkeypatch.setattr(ai_engine, "JsonRpcError", None)
    monkeypatch.setattr(ai_engine, "TransportClosedError", None)
    for name in ("deepseek_harness", "deepseek_harness.errors"):
        sys.modules.pop(name, None)
    saved_path = list(sys.path)
    try:
        assert ai_engine._dsh_dir() == runtime.resolve()
        assert ai_engine._load_sdk() is True
        assert str(runtime.resolve()) in sys.path
        assert ai_engine.DeepSeekHarness.__module__ == "deepseek_harness"
    finally:
        sys.path[:] = saved_path
        for name in ("deepseek_harness", "deepseek_harness.errors"):
            sys.modules.pop(name, None)


def test_find_dsh_bin_prefers_real_runtime_over_pip_launcher(tmp_path):
    if sys.platform == "win32":
        runtime_name = "deepseek-harness-sdk-runtime-win-x64.exe"
        sidecar_name = "deepseek-harness-sdk-runtime-win-x64-rg.exe"
    elif sys.platform == "darwin":
        runtime_name = "deepseek-harness-sdk-runtime-macos-arm64"
        sidecar_name = runtime_name + "-spawn-helper"
    else:
        runtime_name = "deepseek-harness-sdk-runtime-linux-x64"
        sidecar_name = runtime_name + "-rg"

    directory = tmp_path / "dsh"
    (directory / "bin").mkdir(parents=True)
    (directory / "bin" / "dsh.exe").write_bytes(b"pip launcher")

    # Фиксированный путь официального рантайма имеет приоритет.
    fixed = (directory / "deepseek_harness_runtime" / "runtime"
             / runtime_name)
    fixed.parent.mkdir(parents=True)
    fixed.write_bytes(b"real runtime")
    (fixed.parent / sidecar_name).write_bytes(b"ripgrep sidecar")
    other = directory / "other" / runtime_name
    other.parent.mkdir(parents=True)
    other.write_bytes(b"another runtime")
    assert ai_engine._find_dsh_bin(directory) == fixed

    # Если фиксированного пути нет — маска, но не bin/dsh.exe и не -rg.exe.
    fallback = tmp_path / "fallback"
    fallback.mkdir()
    (fallback / "bin").mkdir()
    (fallback / "bin" / "dsh.exe").write_bytes(b"pip launcher")
    masked = fallback / "runtime" / runtime_name
    masked.parent.mkdir(parents=True)
    masked.write_bytes(b"real runtime")
    (masked.parent / sidecar_name).write_bytes(b"sidecar")
    assert ai_engine._find_dsh_bin(fallback) == masked

    # Только pip-лаунчер — рантайма нет.
    only_launcher = tmp_path / "launcher-only"
    (only_launcher / "bin").mkdir(parents=True)
    (only_launcher / "bin" / "dsh.exe").write_bytes(b"pip launcher")
    assert ai_engine._find_dsh_bin(only_launcher) is None


def test_module_import_without_runtime_is_safe(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    app = tmp_path / "EcoBuroSystem.exe"
    code = f"""
import json
import sys
sys.frozen = True
sys.executable = {str(app)!r}
import photogrid.ai_engine as m
errors = []
engine = m.AgentEngine(
    "s", {str(tmp_path / 'ws')!r}, {str(tmp_path / 'home')!r},
    base_url="http://127.0.0.1:9/v1", api_key="k",
    on_error=errors.append)
started = engine.start()
print(json.dumps({{"sdk": m.DeepSeekHarness is not None,
                   "started": started,
                   "dir": str(m._dsh_dir()),
                   "errors": errors}}, ensure_ascii=False))
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("ECOBURO_DSH_DIR", None)
    result = subprocess.run(
        [sys.executable, "-S", "-c", code], capture_output=True, text=True,
        encoding="utf-8", env=env, cwd=str(tmp_path), timeout=60)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["sdk"] is False
    assert payload["started"] is False
    assert payload["errors"][0]["code"] == "not_installed"
    assert "runtime/dsh" in payload["errors"][0]["message"]


# ---------------------------------------------------------------- события
def test_events_are_normalized(make_engine):
    case = make_engine()
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]
    harness.final_response = "Привет, мир"
    harness.notifications = [
        _note("session.status", {"sessionId": "sess-1", "status": "running"}),
        _event("assistant/message", {
            "message": {"role": "assistant", "content": [
                {"type": "text", "text": "Привет, мир"}]},
            "stream": [{"type": "text-chunks", "index": 0, "time0": 0,
                        "dt": [0, 1], "texts": ["Привет", ", мир"]}],
        }),
        _event("tool/call", {
            "turn": 1, "step": 1, "callId": "c1", "name": "read_file",
            "arguments": '{"path": "a.txt"}',
        }),
        _event("tool/result", {
            "turn": 1, "step": 1,
            "message": {"role": "tool", "toolCallId": "c1", "content": [
                {"type": "text", "text": "содержимое"}]},
        }),
        _event("mystery/thing", {"x": 1}),
        _note("session.status", {"sessionId": "sess-1", "status": "idle"}),
    ]

    thread = case.engine.run("привет")
    assert thread is not None
    thread.join(3)
    assert not thread.is_alive()

    texts = [e["text"] for e in case.events if e["type"] == "text"]
    assert texts == ["Привет", ", мир"]

    tools = [e for e in case.events if e["type"] == "tool"]
    assert tools[0] == {"type": "tool", "phase": "start",
                        "name": "read_file", "args": {"path": "a.txt"},
                        "result": None}
    assert tools[1] == {"type": "tool", "phase": "end",
                        "name": "read_file", "args": None,
                        "result": "содержимое"}

    raw = [e for e in case.events if e["type"] == "raw"]
    assert raw and raw[0]["event"]["type"] == "mystery/thing"

    statuses = [e["state"] for e in case.events if e["type"] == "status"]
    assert statuses == ["thinking", "answering", "idle"]
    assert case.dones and case.dones[0]["text"] == "Привет, мир"
    assert case.errors == []


def test_assistant_message_without_stream_uses_message_text(make_engine):
    case = make_engine()
    assert case.engine.start() is True
    FakeHarness.instances[-1].notifications = [
        _event("assistant/message", {
            "message": {"role": "assistant", "content": [
                {"type": "text", "text": "Целиком"}]},
        }),
    ]
    thread = case.engine.run("x")
    thread.join(3)
    texts = [e["text"] for e in case.events if e["type"] == "text"]
    assert texts == ["Целиком"]


def test_events_from_other_sessions_are_ignored(make_engine):
    case = make_engine()
    assert case.engine.start() is True
    FakeHarness.instances[-1].notifications = [
        _event("assistant/message", {
            "message": {"content": [{"type": "text", "text": "чужое"}]},
        }, session_id="subagent-2"),
        _note("session.status", {"sessionId": "subagent-2", "status": "idle"}),
    ]
    thread = case.engine.run("x")
    thread.join(3)
    assert [e for e in case.events if e["type"] in ("text", "tool")] == []
    assert case.dones


def test_on_done_may_take_no_arguments(make_engine):
    called = []
    case = make_engine(on_done=lambda: called.append(True))
    assert case.engine.start() is True
    thread = case.engine.run("x")
    thread.join(3)
    assert called == [True]


# --------------------------------------------------------------- одобрения
def test_approval_once_is_asked_every_time(make_engine):
    case = make_engine(decision="once")
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]

    harness.client.push(_approval("r1", "bash_windows", "нужен shell"))
    assert _wait(lambda: len(harness.client.responses) >= 1)
    assert case.approvals[-1] == {
        "tool": "bash_windows", "reason": "нужен shell", "session": "sess-1"}
    assert harness.client.responses[-1] == (
        "r1", {"outcome": "allowed-once"})

    harness.client.push(_approval("r2", "bash_windows"))
    assert _wait(lambda: len(harness.client.responses) >= 2)
    assert len(case.approvals) == 2
    assert not (case.home / "approvals.json").exists()


def test_approval_today_is_cached_and_not_asked_again(make_engine):
    case = make_engine(decision="today")
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]

    harness.client.push(_approval("r1", "write_file"))
    assert _wait(lambda: len(harness.client.responses) >= 1)
    assert len(case.approvals) == 1

    path = case.home / "approvals.json"
    assert path.is_file()
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "write_file": ai_engine._today()}

    # Второй запрос того же инструмента — без вопроса пользователю.
    harness.client.push(_approval("r2", "write_file"))
    assert _wait(lambda: len(harness.client.responses) >= 2)
    assert len(case.approvals) == 1
    assert harness.client.responses[-1] == (
        "r2", {"outcome": "allowed-once"})


def test_approval_cache_is_cleared_on_day_change(make_engine, monkeypatch):
    case = make_engine(decision="today")
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]

    harness.client.push(_approval("r1", "write_file"))
    assert _wait(lambda: len(harness.client.responses) >= 1)
    assert len(case.approvals) == 1

    monkeypatch.setattr(ai_engine, "_today", lambda: "2099-01-01")
    harness.client.push(_approval("r2", "write_file"))
    assert _wait(lambda: len(harness.client.responses) >= 2)
    assert len(case.approvals) == 2


def test_approval_reject_sends_rejected(make_engine):
    case = make_engine(decision="reject")
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]
    harness.client.push(_approval("r1", "delete_file"))
    assert _wait(lambda: len(harness.client.responses) >= 1)
    assert harness.client.responses[-1] == ("r1", {"outcome": "rejected"})


def test_approval_survives_engine_restart(make_engine):
    first = make_engine(decision="today")
    assert first.engine.start() is True
    first_harness = FakeHarness.instances[-1]
    first_harness.client.push(_approval("r1", "write_file"))
    assert _wait(lambda: len(first_harness.client.responses) >= 1)
    first.engine.stop()

    second = make_engine(decision="reject")
    assert second.engine.start() is True
    second_harness = FakeHarness.instances[-1]
    second_harness.client.push(_approval("r2", "write_file"))
    assert _wait(lambda: len(second_harness.client.responses) >= 1)
    # Кэш прочитан с диска: второй движок не спрашивал пользователя.
    assert second.approvals == []
    assert second_harness.client.responses[-1] == (
        "r2", {"outcome": "allowed-once"})


def test_forget_approvals_removes_cache(make_engine):
    case = make_engine(decision="today")
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]
    harness.client.push(_approval("r1", "write_file"))
    assert _wait(lambda: len(harness.client.responses) >= 1)
    assert (case.home / "approvals.json").is_file()

    case.engine.forget_approvals()
    assert not (case.home / "approvals.json").exists()

    harness.client.push(_approval("r2", "write_file"))
    assert _wait(lambda: len(harness.client.responses) >= 2)
    assert len(case.approvals) == 2


def test_unsupported_incoming_request_gets_error(make_engine):
    case = make_engine()
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]
    harness.client.push(SimpleNamespace(
        id="q1", method="user-question/ask", payload={}))
    assert _wait(lambda: len(harness.client.errors) >= 1)
    assert harness.client.errors[-1][1] == -32601


# ---------------------------------------------------------------- остановка
def test_stop_cancels_pending_approval(make_engine):
    gate = threading.Event()
    asked = threading.Event()

    def blocked(request):
        asked.set()
        gate.wait(3)
        return "once"

    case = make_engine(on_approval=blocked)
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]

    harness.client.push(_approval("r1", "bash_windows"))
    assert asked.wait(2)

    case.engine.stop()
    assert any(response == ("r1", {"outcome": "cancelled"})
               for response in harness.client.responses)
    assert harness.closed >= 1
    gate.set()
    assert case.errors == []


def test_stop_does_not_report_error_while_run_is_active(make_engine):
    case = make_engine()
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]
    harness.block_gate = threading.Event()

    thread = case.engine.run("долгий запрос")
    assert harness.prompt_started.wait(2)
    case.engine.stop()
    thread.join(3)
    assert not thread.is_alive()
    assert case.errors == []
    assert case.dones == []
    assert case.engine.is_running is False


def test_second_run_while_busy_is_rejected(make_engine):
    case = make_engine()
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]
    harness.block_gate = threading.Event()

    thread = case.engine.run("первый")
    assert harness.prompt_started.wait(2)
    with pytest.raises(RuntimeError):
        case.engine.run("второй")

    harness.block_gate.set()
    thread.join(3)
    assert not thread.is_alive()


def test_empty_prompt_is_rejected(make_engine):
    case = make_engine()
    with pytest.raises(ValueError):
        case.engine.run("   ")


# --------------------------------------- сторож: slow и лимит тишины
def test_status_phase_answering_starts_with_first_text(make_engine):
    """thinking → answering на первом тексте; running не откатывает фазу."""
    case = make_engine()
    assert case.engine.start() is True
    FakeHarness.instances[-1].notifications = [
        _note("session.status", {"sessionId": "sess-1", "status": "running"}),
        _event("assistant/message", {
            "message": {"content": [{"type": "text", "text": "Привет"}]},
        }),
        # Рантайм может прислать running уже во время ответа — не «Думает».
        _note("session.status", {"sessionId": "sess-1", "status": "running"}),
        _event("tool/call", {"callId": "c1", "name": "read_file",
                             "arguments": "{}"}),
        _note("session.status", {"sessionId": "sess-1", "status": "idle"}),
    ]
    thread = case.engine.run("x")
    thread.join(3)
    statuses = [e["state"] for e in case.events if e["type"] == "status"]
    assert statuses == ["thinking", "answering", "idle"]
    assert case.errors == []


def test_tool_call_without_text_switches_to_answering(make_engine):
    case = make_engine()
    assert case.engine.start() is True
    FakeHarness.instances[-1].notifications = [
        _event("tool/call", {"callId": "c1", "name": "list_directory",
                             "arguments": "{}"}),
    ]
    thread = case.engine.run("x")
    thread.join(3)
    statuses = [e["state"] for e in case.events if e["type"] == "status"]
    assert statuses[:2] == ["thinking", "answering"]


def test_slow_status_does_not_abort_the_run(make_engine, monkeypatch):
    """3 минуты тишины — только подсказка slow, ход продолжается."""
    monkeypatch.setattr(ai_engine, "SLOW_AFTER_SECONDS", 0.12)
    monkeypatch.setattr(ai_engine, "RUN_SILENCE_LIMIT", 5.0)
    monkeypatch.setattr(ai_engine, "RUN_WATCHDOG_POLL", 0.02)
    case = make_engine()
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]
    release = threading.Event()
    case.engine._sdk_session = _SlowSession(release, text="готово")

    thread = case.engine.run("модель думает долго")
    assert _wait(lambda: any(e.get("state") == "slow" for e in case.events))
    # slow — не ошибка и не остановка: поток всё ещё ждёт сервер.
    assert thread.is_alive()
    assert case.errors == []
    assert not harness.closed

    release.set()                     # сервер наконец ответил
    thread.join(3)
    assert not thread.is_alive()
    assert case.dones
    assert case.errors == []
    slow = [e for e in case.events if e.get("state") == "slow"]
    assert len(slow) == 1             # один раз на порог, не каждую секунду
    assert isinstance(slow[0]["seconds"], int)


def test_silence_limit_stops_runtime_and_reports_once(make_engine, monkeypatch):
    """20 минут полной тишины: stop() + ровно один on_error(silence_timeout)."""
    monkeypatch.setattr(ai_engine, "SLOW_AFTER_SECONDS", 0.1)
    monkeypatch.setattr(ai_engine, "RUN_SILENCE_LIMIT", 0.45)
    monkeypatch.setattr(ai_engine, "RUN_WATCHDOG_POLL", 0.02)
    case = make_engine()
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]
    # Session.run висит, пока рантайм не закроют (block_gate ставит close()).
    harness.block_gate = threading.Event()

    thread = case.engine.run("долгий запрос")
    thread.join(5)
    assert not thread.is_alive()
    assert [error["code"] for error in case.errors] == ["silence_timeout"]
    assert "остановлен" in case.errors[0]["message"]
    assert case.dones == []
    assert harness.closed >= 1                  # рантайм действительно погашен
    assert case.engine.is_running is False
    # Повторный запуск снова поднимает рантайм (следующий ход не отравлен).
    assert case.engine.start() is True


def test_silence_limit_env_value_is_parsed(monkeypatch):
    """ECOBURO_AI_SILENCE_LIMIT задаёт жёсткий лимит (для тестов/стендов)."""
    monkeypatch.setenv("ECOBURO_AI_SILENCE_LIMIT", "42.5")
    assert ai_engine._seconds_from_env("ECOBURO_AI_SILENCE_LIMIT", 1200) == 42.5
    monkeypatch.setenv("ECOBURO_AI_SILENCE_LIMIT", "0")
    assert ai_engine._seconds_from_env("ECOBURO_AI_SILENCE_LIMIT", 1200) == 1200
    monkeypatch.setenv("ECOBURO_AI_SILENCE_LIMIT", "мусор")
    assert ai_engine._seconds_from_env("ECOBURO_AI_SILENCE_LIMIT", 1200) == 1200
    # По умолчанию жёсткий предел — 20 минут, а не 180 секунд.
    assert ai_engine.RUN_SILENCE_LIMIT >= 20 * 60


def test_watchdog_waits_while_approval_is_pending(make_engine, monkeypatch):
    """Пока человек выбирает «Разрешить», лимит тишины не срабатывает."""
    monkeypatch.setattr(ai_engine, "SLOW_AFTER_SECONDS", 0.2)
    monkeypatch.setattr(ai_engine, "RUN_SILENCE_LIMIT", 0.4)
    monkeypatch.setattr(ai_engine, "RUN_WATCHDOG_POLL", 0.02)
    asked, gate, release = threading.Event(), threading.Event(), threading.Event()

    def approval(_request):
        asked.set()
        gate.wait(3)
        return "once"

    case = make_engine(on_approval=approval)
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]
    harness.client.push(_approval("r1", "bash_windows"))
    assert asked.wait(2)

    case.engine._sdk_session = _SlowSession(release)
    thread = case.engine.run("нужен shell")
    time.sleep(0.65)                     # больше порога slow и лимита тишины
    assert case.errors == []             # ждём человека, а не таймаут
    assert thread.is_alive()

    gate.set()                           # человек разрешил
    release.set()                        # модель ответила
    thread.join(3)
    assert not thread.is_alive()
    assert case.errors == [] and case.dones
    assert harness.client.responses[-1] == ("r1", {"outcome": "allowed-once"})


def test_watchdog_silent_when_run_finishes(make_engine, monkeypatch):
    monkeypatch.setattr(ai_engine, "SLOW_AFTER_SECONDS", 0.2)
    monkeypatch.setattr(ai_engine, "RUN_SILENCE_LIMIT", 0.4)
    monkeypatch.setattr(ai_engine, "RUN_WATCHDOG_POLL", 0.02)
    case = make_engine()
    assert case.engine.start() is True
    FakeHarness.instances[-1].final_response = "ответ"
    thread = case.engine.run("быстрый")
    thread.join(3)
    time.sleep(0.5)                             # даём сторожу шанс сработать
    assert case.errors == []
    assert not [e for e in case.events if e.get("state") == "silence_timeout"]
    assert case.dones and case.dones[0]["text"] == "ответ"


def test_terminal_callback_is_delivered_exactly_once(make_engine):
    """Исключение в потоке — один on_error, без повторного on_done."""
    case = make_engine()
    assert case.engine.start() is True
    FakeHarness.instances[-1].run_error = RuntimeError("boom")
    thread = case.engine.run("x")
    thread.join(3)
    assert len(case.errors) == 1
    assert case.errors[0]["code"] == "runtime_error"
    assert case.dones == []


def test_run_reports_error_when_start_fails_silently(make_engine, monkeypatch):
    """start() вернул False без on_error — ход всё равно закрывается ошибкой."""
    case = make_engine()
    monkeypatch.setattr(case.engine, "start", lambda: False)
    thread = case.engine.run("x")
    thread.join(3)
    assert len(case.errors) == 1
    assert case.errors[0]["code"] == "start_failed"
    assert case.dones == []
    assert case.engine.is_running is False


# ------------------------------------------------------------------ ошибки
def test_start_missing_sdk_maps_to_not_installed(make_engine, monkeypatch,
                                                tmp_path):
    case = make_engine()
    missing = tmp_path / "app" / "runtime" / "dsh"
    monkeypatch.setattr(ai_engine, "DeepSeekHarness", None)
    monkeypatch.setattr(ai_engine, "_load_sdk", lambda: False)
    monkeypatch.setattr(ai_engine, "_dsh_dir", lambda: missing)
    assert case.engine.start() is False
    assert case.errors and case.errors[0]["code"] == "not_installed"
    assert "не установлен" in case.errors[0]["message"]
    assert "runtime/dsh" in case.errors[0]["message"]
    assert str(missing) in case.errors[0]["message"]
    assert "Переустановите" in case.errors[0]["message"]


def test_start_timeout_maps_to_start_timeout(make_engine):
    case = make_engine()
    FakeHarness.start_error = TimeoutError("initialize timed out")
    assert case.engine.start() is False
    assert case.errors and case.errors[0]["code"] == "start_timeout"


def test_start_missing_runtime_maps_to_runtime_missing(make_engine):
    case = make_engine()
    FakeHarness.start_error = FileNotFoundError("dsh.exe")
    assert case.engine.start() is False
    assert case.errors and case.errors[0]["code"] == "runtime_missing"


@pytest.mark.parametrize("failure,expected_code", [
    ({"status": 401, "code": "invalid_api_key", "message": "Unauthorized"},
     "unauthorized"),
    ({"status": 402, "code": "no_balance",
      "message": "Закончились токены. Пополните баланс."}, "no_balance"),
    ({"status": 429, "code": "rate_limited"}, "rate_limited"),
    ({"status": 503, "code": "ai_disabled",
      "message": "AI-ассистент отключён администратором."}, "ai_disabled"),
    ({"status": 503, "code": "service_unavailable"}, "unavailable"),
    ({"status": 500, "code": "server_error"}, "upstream_error"),
])
def test_turn_end_error_maps_to_human_error(make_engine, failure,
                                            expected_code):
    case = make_engine()
    assert case.engine.start() is True
    FakeHarness.instances[-1].notifications = [
        _event("turn/end", {"turn": 1, "reason": {
            "kind": "error", "error": failure}}),
    ]
    thread = case.engine.run("x")
    thread.join(3)
    assert case.errors and case.errors[0]["code"] == expected_code
    assert case.errors[0]["message"]
    assert case.dones == []
    statuses = [e["state"] for e in case.events if e["type"] == "status"]
    assert statuses[-1] == "idle"


def test_finish_reason_error_without_event_maps_upstream(make_engine):
    case = make_engine()
    assert case.engine.start() is True
    FakeHarness.instances[-1].finish_reason = "error"
    thread = case.engine.run("x")
    thread.join(3)
    assert case.errors and case.errors[0]["code"] == "upstream_error"


def test_session_run_exception_maps_to_runtime_error(make_engine):
    case = make_engine()
    assert case.engine.start() is True
    FakeHarness.instances[-1].run_error = RuntimeError("boom")
    thread = case.engine.run("x")
    thread.join(3)
    assert case.errors and case.errors[0]["code"] == "runtime_error"
    assert case.dones == []


# ------------------------------------- stderr рантайма и авто-retry хода
class _TransportClosed(Exception):
    """Аналог ``deepseek_harness.errors.TransportClosedError``."""


def test_runtime_stderr_tail_reads_private_sdk_field():
    """Хвост читается из приватного поля SDK и не падает без него."""
    assert ai_engine._runtime_stderr_tail(None) == []
    assert ai_engine._runtime_stderr_tail(SimpleNamespace()) == []
    lines = [f"line {index}" for index in range(15)]
    harness = SimpleNamespace(client=SimpleNamespace(_stderr_lines=lines))
    tail = ai_engine._runtime_stderr_tail(harness)
    assert tail == [f"line {index}" for index in range(5, 15)]


def test_run_error_includes_runtime_stderr_and_writes_log(make_engine):
    """Любое исключение хода: stderr — в engine.log, 2–3 строки — в on_error."""
    case = make_engine()
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]
    harness.client._stderr_lines = [
        "node:internal/modules/cjs/loader:1210",
        "Error: Cannot find module './broken.js'",
        "    at Module._resolveFilename (node:internal/modules/cjs/loader:1210:19)",
        "runtime: exit code 1",
    ]
    harness.run_error = RuntimeError("boom")

    thread = case.engine.run("x")
    thread.join(3)

    assert len(case.errors) == 1
    message = case.errors[0]["message"]
    assert "Cannot find module" in message
    assert "node:internal/modules/cjs/loader:1210" in message
    # Полный трейсбек и четвёртая строка в UI не уходят.
    assert "runtime: exit code 1" not in message

    log = (case.dsh_dir / "engine.log").read_text(encoding="utf-8")
    assert "[stderr]" in log
    assert "runtime: exit code 1" in log


def test_transport_closed_is_retried_once_with_short_answer(make_engine,
                                                            monkeypatch):
    """Обрыв потока: новый процесс и повтор того же prompt, но кратко."""
    monkeypatch.setattr(ai_engine, "TransportClosedError", _TransportClosed)
    FakeHarness.final_response_all = "Короткий ответ"
    case = make_engine()
    assert case.engine.start() is True
    first = FakeHarness.instances[-1]
    first.client._stderr_lines = ["runtime: connection lost", "exit code 1"]
    first.run_error = _TransportClosed(
        "DeepSeek Harness runtime stdout closed")

    thread = case.engine.run("повтори меня")
    thread.join(5)
    assert not thread.is_alive()

    assert case.errors == []
    assert case.dones                       # ход завершился успешно
    assert case.dones[0]["text"] == "Короткий ответ"
    assert len(FakeHarness.instances) == 2  # ровно один перезапуск
    second = FakeHarness.instances[-1]
    assert first.closed >= 1
    assert second.started == 1
    # Промпт тот же плюс явная просьба ответить кратко.
    prompt = second.session.prompts[0]
    assert prompt.startswith("повтори меня")
    assert "Ответь кратко" in prompt
    # Короткий лимит ответа у fallback-рантайма.
    assert second.kwargs["max_tokens"] == ai_engine.SHORT_FALLBACK_MAX_TOKENS
    statuses = [event for event in case.events
                if event["type"] == "status"
                and event.get("state") == "retrying"]
    assert statuses == [{"type": "status", "state": "retrying", "attempt": 1,
                         "fallback": "short",
                         "message": ai_engine.STREAM_FALLBACK_MESSAGE}]
    log = (case.dsh_dir / "engine.log").read_text(encoding="utf-8")
    assert "[fallback]" in log and "повторяю запрос кратко" in log
    assert "[stderr]" in log


def test_next_run_restores_full_max_tokens_after_fallback(make_engine,
                                                          monkeypatch):
    """После короткого повтора следующий обычный ход — с полным лимитом."""
    monkeypatch.setattr(ai_engine, "TransportClosedError", _TransportClosed)
    FakeHarness.final_response_all = "Ответ"
    case = make_engine()
    assert case.engine.start() is True
    FakeHarness.instances[-1].run_error = _TransportClosed("stdout closed")

    thread = case.engine.run("первый")
    thread.join(5)
    assert case.dones and len(FakeHarness.instances) == 2

    thread = case.engine.run("второй")
    thread.join(5)
    assert not thread.is_alive()
    assert case.errors == []
    # Третий рантайм: восстановление полного max_tokens перед обычным ходом.
    assert len(FakeHarness.instances) == 3
    assert FakeHarness.instances[-1].kwargs["max_tokens"] == 8192
    assert FakeHarness.instances[-1].session.prompts == ["второй"]


def test_retry_gives_up_after_second_transport_failure(make_engine, monkeypatch):
    """Вторая неудача: on_error с советом включить VPN, без третьей попытки."""
    monkeypatch.setattr(ai_engine, "TransportClosedError", _TransportClosed)
    FakeHarness.run_error_all = _TransportClosed("stdout closed")
    case = make_engine()
    assert case.engine.start() is True
    first = FakeHarness.instances[-1]
    first.client._stderr_lines = ["Error: spawn failed", "exit code 1"]

    thread = case.engine.run("x")
    thread.join(5)
    assert not thread.is_alive()

    assert len(FakeHarness.instances) == 2
    assert len(case.errors) == 1
    assert case.errors[0]["code"] == ai_engine.STREAM_BROKEN_CODE
    assert "VPN" in case.errors[0]["message"]
    assert "Error: spawn failed" in case.errors[0]["message"]
    assert case.dones == []


def test_upstream_stream_error_triggers_short_fallback(make_engine):
    """turn/end с upstream_error (502) — тоже обрыв: один короткий повтор."""
    FakeHarness.final_response_all = "Коротко"
    case = make_engine()
    assert case.engine.start() is True
    FakeHarness.instances[-1].notifications = [
        _event("turn/end", {"turn": 1, "reason": {
            "kind": "error",
            "error": {"status": 502, "code": "upstream_error",
                      "message": "DeepSeek недоступен. Попробуйте позже."},
        }}),
    ]
    thread = case.engine.run("длинный запрос")
    thread.join(5)
    assert not thread.is_alive()

    assert case.errors == []
    assert case.dones and case.dones[0]["text"] == "Коротко"
    assert len(FakeHarness.instances) == 2
    assert "Ответь кратко" in FakeHarness.instances[-1].session.prompts[0]
    log = (case.dsh_dir / "engine.log").read_text(encoding="utf-8")
    assert "[fallback]" in log


def test_plain_upstream_error_is_not_retried(make_engine):
    """500 без признаков обрыва — это отказ модели, fallback не нужен."""
    case = make_engine()
    assert case.engine.start() is True
    FakeHarness.instances[-1].notifications = [
        _event("turn/end", {"turn": 1, "reason": {
            "kind": "error",
            "error": {"status": 500, "code": "server_error",
                      "message": "Модель вернула ошибку 500."},
        }}),
    ]
    thread = case.engine.run("x")
    thread.join(5)

    assert len(FakeHarness.instances) == 1
    assert case.errors and case.errors[0]["code"] == "upstream_error"
    assert case.dones == []


def test_fallback_only_once(make_engine, monkeypatch):
    """Fallback ровно один: после второй неудачи ход закрывается ошибкой."""
    monkeypatch.setattr(ai_engine, "TransportClosedError", _TransportClosed)
    FakeHarness.run_error_all = _TransportClosed("stdout closed")
    case = make_engine()
    assert case.engine.start() is True
    thread = case.engine.run("x")
    thread.join(5)
    assert len(case.errors) == 1
    assert len(FakeHarness.instances) == 2       # старт + один fallback
    assert case.errors[0]["code"] == ai_engine.STREAM_BROKEN_CODE


def test_stop_does_not_trigger_auto_retry(make_engine, monkeypatch):
    """«Стоп» закрывает рантайм сам — авто-retry не должен воскрешать ход."""
    monkeypatch.setattr(ai_engine, "TransportClosedError", _TransportClosed)
    case = make_engine()
    assert case.engine.start() is True
    harness = FakeHarness.instances[-1]
    harness.block_gate = threading.Event()
    harness.run_error = _TransportClosed("stdout closed after stop")

    thread = case.engine.run("долгий запрос")
    assert harness.prompt_started.wait(2)
    case.engine.stop()
    thread.join(3)

    assert not thread.is_alive()
    assert len(FakeHarness.instances) == 1   # новый рантайм не поднимался
    assert case.errors == []
    assert case.dones == []
