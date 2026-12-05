"""Агентский движок DeepSeek Harness (DSH) для AI-ассистента PhotoEnjoyer.

Модуль — единственная точка связи окна чата с официальным Python SDK
``deepseek-harness``. В установленной копии SDK лежит не в site-packages, а
рядом с exe — в ``runtime\\dsh`` (контракт упаковки — ``docs/DSH-RUNTIME.md``).
Поэтому импорт ленивый: путь добавляется в ``sys.path`` только в
``start()``, а при отсутствии рантайма приходит понятная ошибка
«Движок AI не установлен: не найден runtime/dsh», а не падение приложения.

Контракт (его использует UI)::

    engine = AgentEngine(
        session,                 # id сессии DSH (str) или объект с id
        workspace=Path(...),     # рабочая папка пользователя
        home=Path(...),          # %APPDATA%\\PhotoEnjoyer\\dsh\\<логин>
        model="deepseek-flash",
        base_url="https://host/v1",
        api_key="<токен сессии>",
        max_tokens=8192,
        on_event=fn,             # fn(dict) — события агента
        on_approval=fn,          # fn(dict) -> "once" | "today" | "reject"
        on_done=fn,              # fn(dict) или fn() — ход завершён
        on_error=fn,             # fn({"code": ..., "message": ...})
    )
    engine.start()               # ленивый идемпотентный запуск, bool
    thread = engine.run(prompt)  # один ход в отдельном потоке (не блокирует)
    engine.stop()                # прервать ход, отменить висящие одобрения
    engine.close()               # погасить рантайм

События ``on_event`` (всегда из рабочего потока, не из потока Tk):

* ``{"type": "text", "text": "..."}`` — кусок ответа ассистента. DSH в
  JSON-RPC отдаёт не поток токенов, а собранное сообщение шага вместе с
  компактной лентой дельт (``assistant/message.data.stream``); эмитим каждую
  дельту отдельно, чтобы UI мог дописывать текст.
* ``{"type": "tool", "phase": "start" | "end", "name": ..., "args": {...}|None,
  "result": "..."|None}`` — вызов инструмента.
* ``{"type": "status", "state": "thinking" | "answering" | "idle"}`` —
  фаза хода. ``thinking`` — ход начался, текста ещё нет; ``answering`` —
  пришёл первый текст/вызов инструмента; ``idle`` — ход завершён.
* ``{"type": "status", "state": "slow", "seconds": N}`` — модель молчит
  дольше ``SLOW_AFTER_SECONDS`` (3 минуты), но ход продолжается. UI может
  показать подсказку «модель размышляет»; это не ошибка.
* ``{"type": "raw", "event": {...}}`` — незнакомое событие (для отладки).

Одобрения инструментов обслуживает отдельный поток-дренажер: он читает
``client.next_request()`` (блокирующий) и отвечает ``allowed-once`` или
``rejected``. Решение «на сегодня» кэшируется в ``home/approvals.json``
(``{tool: "YYYY-MM-DD"}``); повторный запрос того же инструмента в тот же
день не беспокоит пользователя.

``stop()`` в SDK не имеет отдельного метода отмены хода, поэтому отвечает
``cancelled`` на все висящие одобрения и закрывает рантайм (``harness.close``):
заблокированный ``Session.run`` разблокируется ошибкой транспорта, которую
движок при штатной остановке не показывает пользователю. Следующий
``start()``/``run()`` создаёт рантайм заново с тем же ``session_id``.

Гарантии одного хода:

* **Ровно один терминальный колбэк.** ``on_done`` или ``on_error`` вызывается
  один раз — за это отвечает флаг ``_RunState.finished`` в ``_terminate_run``;
  любой выход рабочего потока (включая исключение) закрывает ход.
* **Watchdog.** ``Session.run`` в SDK ждёт ``session.status: idle`` без
  таймаута, поэтому зависший прокси/рантайм держал бы поток вечно, а окно —
  статус «Думает…». Но долгое размышление модели — это норма, а не сбой.
  Поэтому:
  * через ``SLOW_AFTER_SECONDS`` (3 минуты) полной тишины движок один раз
    эмитит ``{"type": "status", "state": "slow", "seconds": N}`` и продолжает
    ждать;
  * только через ``RUN_SILENCE_LIMIT`` (20 минут, переопределяется env
    ``ECOBURO_AI_SILENCE_LIMIT``) без единого байта/события от сервера ход
    считается действительно зависшим: рантайм гасится, а UI получает
    ``on_error({"code": "silence_timeout"})``;
  * запрос подтверждения у человека продлевает активность и не считается
    тишиной.
* **Диагностика stderr.** При любом исключении хода последние
  ``STDERR_TAIL_LINES`` строк stderr дочернего рантайма (SDK складывает их в
  приватное ``harness.client._stderr_lines``) пишутся в ``engine.log`` блоком
  ``[stderr] ...``, а 2–3 строки коротко добавляются к тексту ``on_error``.
* **Авто-повтор.** Если рантайм умер сам (``TransportClosedError``, а не
  «Стоп» и не таймаут), ход один раз переживает перезапуск: движок закрывает
  старый процесс, поднимает новый и повторяет тот же prompt. UI получает
  ``{"type": "status", "state": "retrying", "attempt": 1}``. Вторая неудача
  отдаётся в ``on_error`` вместе с хвостом stderr.
* **Никакой консоли.** Приложение оконное, поэтому Windows создаёт
  консольному дочернему процессу новую консоль поверх всех окон. Патч
  ``subprocess.Popen`` (``_patch_popen_for_runtime``) добавляет
  ``CREATE_NO_WINDOW``/``SW_HIDE`` только запуску рантайма DSH.
* **Персона.** ``photogrid/dsh/ecoburo.yml`` передаётся рантайму через
  ``--patch``: профиль ``sdk`` иначе оставляет персону кодинг-агента.
* **Журнал.** Запуск команды, закрытие рантайма и исключения пишутся в
  ``runtime/dsh/engine.log`` (запасной путь — ``%TEMP%/ecoburo_dsh_engine.log``).
"""
from __future__ import annotations

import datetime
import inspect
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from pathlib import Path

# ------------------------------------------------------------------ SDK
# SDK НЕ импортируется на уровне модуля: в установленной копии он лежит не в
# site-packages, а рядом с exe — в ``runtime\\dsh``. Путь добавляется в
# sys.path лениво (см. _load_sdk), чтобы ``import photogrid.ai_engine``
# работал и без рантайма (обычный чат должен запускаться).
DeepSeekHarness = None
JsonRpcError = None
TransportClosedError = None
# Последняя ошибка загрузки SDK — нужна для понятного сообщения и журнала.
_sdk_error = ""

APP_DIR = "PhotoEnjoyer"
DSH_SUBDIR = "dsh"
APPROVALS_NAME = "approvals.json"
RUNTIME_DIR_ENV = "ECOBURO_DSH_DIR"
# Патч профиля DSH с персоной ассистента (лежит рядом с модулем,
# в сборке — в ``photogrid/dsh`` внутри ``_internal``).
PATCH_NAME = "ecoburo.yml"

# Windows: флаги, которыми скрывается консоль дочернего процесса.
CREATE_NO_WINDOW = 0x08000000
STARTF_USESHOWWINDOW = 0x00000001
SW_HIDE = 0
# Часть имени бинаря нативного рантайма DSH — по ней узнаём «свой» Popen.
# Ни один другой запуск приложения (Word, PDF, updater) не должен попадать
# под патч, поэтому проверка строго по этой подстроке.
RUNTIME_EXE_MARKER = "deepseek-harness-sdk-runtime"

# Сторож одного хода. Раньше жёсткий таймаут был 180 секунд: модель может
# думать дольше, и пользователь получал ошибку, хотя работа ещё шла. Теперь
# 180 секунд — только «подсказка» (slow), а прерывание — по полной тишине.
SLOW_AFTER_SECONDS = 180.0


def _seconds_from_env(name: str, default: float) -> float:
    """Положительное число секунд из env или ``default`` (для тестов)."""
    raw = os.environ.get(name)
    if raw is None:
        return float(default)
    try:
        value = float(str(raw).strip().replace(",", "."))
    except (TypeError, ValueError):
        return float(default)
    return value if value > 0 else float(default)


# Жёсткий предел: 20 минут без единого события/байта от сервера. Это защита
# от реального зависания транспорта, а не от долгого размышления. Env нужен
# тестам и стендам: ECOBURO_AI_SILENCE_LIMIT=1.5.
RUN_SILENCE_LIMIT = _seconds_from_env("ECOBURO_AI_SILENCE_LIMIT", 20 * 60.0)
# Как часто сторож просыпается (дробим ожидание, чтобы stop() был быстрым).
RUN_WATCHDOG_POLL = 5.0
SILENCE_TIMEOUT_CODE = "silence_timeout"
SLOW_STATUS_STATE = "slow"
# Обратная совместимость для старых интеграций: 180 секунд теперь порог
# подсказки, а не завершения хода.
RUN_WATCHDOG_SECONDS = SLOW_AFTER_SECONDS
TIMEOUT_MESSAGE = (
    "Сервер не присылал событий слишком долго — ход остановлен, "
    "чтобы не держать окно. Попробуйте ещё раз.")
SILENCE_TIMEOUT_MESSAGE = TIMEOUT_MESSAGE

# ------------------------------------------------- диагностика stderr рантайма
# SDK читает stderr дочернего процесса в приватный ``client._stderr_lines``
# (deque[str]). В оконной сборке этот поток никто не видит, поэтому при любом
# сбое хода забираем хвост: целиком — в engine.log, коротко — в текст ошибки.
# Полный трейсбек в UI не отдаём: пользователю нужна причина, а не стек.
STDERR_TAIL_LINES = 10
STDERR_MESSAGE_LINES = 3
STDERR_LINE_LIMIT = 240

# Сколько раз повторяем ход после обрыва потока. Ровно одна попытка лечит
# разовый сбой (антивирус/обновление/DPI), но не превращает ошибку в
# бесконечный цикл перезапусков. При «Стоп»/лимите тишины повтора нет.
# Значение оставлено публичным: по нему тесты/интеграции понимают политику.
AUTO_RETRY_ATTEMPTS = 1

# ---------------------------------------------------- fallback без потока
# DPI/провайдер иногда рвут длинное потоковое соединение. Второй (и последний)
# заход делаем «коротким»: меньше max_tokens и явная просьба ответить кратко.
# Это не лечит сеть, но часто укладывает ответ в короткое соединение.
SHORT_FALLBACK_MAX_TOKENS = 2048
SHORT_FALLBACK_INSTRUCTION = (
    "\n\n[Системная пометка: соединение нестабильно. Ответь кратко — "
    "только по существу, без длинных вступлений и повторов.]")
STREAM_BROKEN_CODE = "stream_broken"
STREAM_FALLBACK_MESSAGE = (
    "Соединение прервано. Возможно, провайдер ограничивает длинные "
    "соединения — повторяю без потока, коротким ответом.")
STREAM_FALLBACK_VPN_MESSAGE = (
    "Соединение с сервером обрывается даже при коротком ответе. "
    "Включите VPN и повторите запрос.")
# Признаки обрыва потока в тексте ошибки. Специально узкие: обычная ошибка
# сети/авторизации не должна запускать «короткий» повтор.
_STREAM_BREAK_HINTS = (
    "transport", "stream", "sse", "connection", "connect", "reset",
    "aborted", "abort", "broken pipe", "eof", "hang up", "timed out",
    "timeout", "closed", "unreachable", "обрыв", "соедин", "поток",
    "таймаут", "закрыт", "разорван",
)
# Коды ошибок прокси/SDK, которые означают именно обрыв, а не отказ модели.
_STREAM_BREAK_CODES = frozenset({
    "transport_error", "transport_closed", "stream_closed", "stream_error",
    "connection_error", "connection_reset", "timeout", "read_timeout",
    "upstream_error",
})

# Органичение на текст результата инструмента: diff/вывод shell бывают
# огромными, а Tk-виджет не должен получать мегабайты.
MAX_TOOL_RESULT = 8000

# События сессии, которые сознательно не показываем в чате. Всё, что не
# попало ни сюда, ни в обработчики, уходит в on_event как raw.
_QUIET_EVENTS = frozenset({
    "agent-preset/selected", "agent/inbox/spliced",
    "approval/asked", "approval/decided", "approval/policy",
    "command/done", "command/run",
    "compaction/end", "compaction/prune", "compaction/start",
    "compaction/summary",
    "deliverables/presented", "developer/message",
    "feedback/message-delete", "feedback/message-put", "feedback/record",
    "goal/change", "hook/invoked", "hook/result", "image/offload",
    "job/registered", "job/settled",
    "llm/retry", "llm/retry-started",
    "model/selection", "permission/preset", "plan/mode",
    "request/context", "request/header", "sandbox/mode",
    "schedule/change", "session-log-deepseek/delivery-accepted",
    "session/end-seed", "session/title", "session/title-llm-request",
    "step/end", "step/start",
    "subagent/catalog", "subagent/descriptor",
    "subagent/model-selection-policy",
    "system/message", "team/member", "team/message/delivered",
    "team/message/queued", "team/mode", "team/task",
    "todo/write", "tool/ptc-dispatch", "tool/ptc-dispatch-start",
    "tool-workflow/agent-end", "tool-workflow/agent-start",
    "tool-workflow/run-end", "tool-workflow/run-start",
    "turn/end", "turn/start", "user/message",
    "web/deepseek-search-llm-request",
    "working-directory/change", "workspace/changes",
})

_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")


# ------------------------------------------------------------- утилиты
def default_home(login: str) -> Path:
    """``%APPDATA%\\PhotoEnjoyer\\dsh\\<логин>`` с безопасным именем папки."""
    base = os.environ.get("APPDATA") or str(Path.home())
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(login or "")).strip(" .")
    return Path(base) / APP_DIR / DSH_SUBDIR / (safe or "default")


def _today() -> str:
    """Сегодняшняя дата в локальном часовом поясе (ключ кэша одобрений)."""
    return datetime.date.today().isoformat()


# ------------------------------------------------- журнал движка (engine.log)
def _log_engine(text: str, tag: str = "engine") -> Path | None:
    """Дописать строку в ``runtime/dsh/engine.log`` (иначе — в ``%TEMP%``).

    Журнал нужен для разбора «зависших» ходов на машине пользователя: в
    оконной сборке stdout/stderr рантайма никто не видит, поэтому запуск
    команды, закрытие канала и исключения пишем в файл рядом с рантаймом.
    Любая ошибка записи игнорируется — журнал не должен ломать агента.
    """
    line = f"{datetime.datetime.now().isoformat(timespec='seconds')} [{tag}] {text}\n"
    for path in _log_paths():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line)
            return path
        except Exception:  # noqa: BLE001 - журнал не критичен
            continue
    return None


def _log_paths() -> list[Path]:
    """Куда пробуем писать журнал: рядом с рантаймом, затем %TEMP%."""
    paths: list[Path] = []
    try:
        paths.append(_dsh_dir() / "engine.log")
    except Exception:  # noqa: BLE001 - путь может быть недоступен
        pass
    try:
        paths.append(Path(tempfile.gettempdir()) / "ecoburo_dsh_engine.log")
    except Exception:  # noqa: BLE001
        pass
    return paths


# ------------------------------------- диагностика stderr дочернего рантайма
def _runtime_stderr_tail(harness, limit: int = STDERR_TAIL_LINES) -> list[str]:
    """Последние непустые строки stderr дочернего рантайма DSH.

    SDK складывает их в приватное поле ``client._stderr_lines`` (``deque``
    строк, не больше 400). Поле приватное, поэтому:

    * доступ только через ``getattr`` и в ``try/except`` — смена внутренностей
      SDK не должна ронять ход;
    * длинные строки обрезаем, пустые выбрасываем: в UI уходит короткий текст.

    Возвращает список строк (возможно, пустой), никогда не бросает.
    """
    try:
        client = getattr(harness, "client", None)
        lines = getattr(client, "_stderr_lines", None)
        if not lines:
            return []
        raw = list(lines)
        count = max(1, int(limit))
    except Exception:  # noqa: BLE001 - приватное поле может отсутствовать
        return []
    tail: list[str] = []
    for line in raw[-count:]:
        try:
            text = str(line).replace("\x00", "").strip()
        except Exception:  # noqa: BLE001
            continue
        if not text:
            continue
        if len(text) > STDERR_LINE_LIMIT:
            text = text[:STDERR_LINE_LIMIT - 1].rstrip() + "…"
        tail.append(text)
    return tail


def _log_runtime_stderr(harness, tag: str = "run") -> list[str]:
    """Дописать хвост stderr рантайма в engine.log блоком ``[stderr] ...``.

    Возвращает прочитанные строки, чтобы вызывающий мог добавить короткий
    фрагмент в текст ошибки. Пустой список — stderr недоступен или пуст.
    """
    tail = _runtime_stderr_tail(harness)
    if not tail:
        return []
    block = "\n".join(f"[stderr] {line}" for line in tail)
    _log_engine(block, tag)
    return tail


def _with_stderr_hint(message: str, tail: list[str]) -> str:
    """Коротко (2–3 строки) добавить stderr к тексту ошибки для пользователя."""
    if not tail:
        return message
    lines = [line for line in tail[:STDERR_MESSAGE_LINES] if line]
    if not lines:
        return message
    # Без полного трейсбека: только начало хвоста, по строке на строку.
    excerpt = "\n".join(f"  {line}" for line in lines)
    return f"{message}\nДвижок сообщил (stderr):\n{excerpt}"


def _is_transport_closed(exc: BaseException) -> bool:
    """Рантайм умер сам (транспорт закрыт), а не таймаут и не «Стоп»?"""
    return (TransportClosedError is not None
            and isinstance(exc, TransportClosedError))


def _looks_like_stream_break(*texts) -> bool:
    """Текст похож на обрыв потока/соединения, а не на отказ модели."""
    low = " ".join(str(item or "").lower() for item in texts)
    return bool(low) and any(hint in low for hint in _STREAM_BREAK_HINTS)


def _is_stream_break_exception(exc: BaseException) -> bool:
    """Исключение хода — признак оборванного соединения?

    ``TransportClosedError`` — прямой сигнал SDK. Таймауты и ошибки сокета
    тоже считаем обрывом, а вот ``JsonRpcError`` — только если в его тексте
    есть явный признак транспорта: иначе это отказ рантайма, и повторять
    «коротко» бессмысленно.
    """
    if exc is None:
        return False
    if _is_transport_closed(exc):
        return True
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    if isinstance(exc, OSError):
        errno = getattr(exc, "errno", None)
        if errno in (10053, 10054, 104, 110, 111, 32):   # reset/refused/pipe
            return True
        return _looks_like_stream_break(exc)
    return _looks_like_stream_break(type(exc).__name__, exc)


def _is_stream_break_failure(failure: dict) -> bool:
    """LlmFailure из ``turn/end`` — обрыв потока или обычная ошибка модели?

    Сервер отдаёт ``upstream_error`` (502) и когда DeepSeek перегружен, и
    когда DPI порвал SSE. Различаем по коду/статусу и тексту: 502 и явные
    транспортные слова — обрыв; 400/429 — нет.
    """
    failure = failure if isinstance(failure, dict) else {}
    code = str(failure.get("code") or "").lower()
    status = failure.get("status")
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    message = str(failure.get("message") or "")
    if code in _STREAM_BREAK_CODES:
        return True
    if status in (502, 504):
        return True
    if status in (400, 401, 402, 403, 404, 413, 429):
        return False
    return _looks_like_stream_break(code, message)


def _short_prompt(prompt: str) -> str:
    """Тот же запрос + короткая инструкция для fallback-попытки."""
    text = str(prompt or "")
    if SHORT_FALLBACK_INSTRUCTION.strip() in text:
        return text
    return text + SHORT_FALLBACK_INSTRUCTION


def log_warning(message: str, tag: str = "thinking") -> None:
    """Публичная запись предупреждения в ``engine.log`` (для UI-слоя)."""
    try:
        _log_engine(str(message), tag)
    except Exception:  # noqa: BLE001 - журнал не должен ломать окно
        pass


# ------------------------------------ Windows: консоль рантайма DSH → скрыть
_popen_patched = False
_popen_lock = threading.Lock()


def _is_runtime_command(command) -> bool:
    """Это запуск нативного рантайма DSH? Проверяем только имя исполняемого.

    ``command`` — то, что SDK передал в ``Popen`` (список/кортеж/строка).
    Ни один другой Popen приложения не должен попадать под патч консоли.
    """
    if isinstance(command, (str, bytes, os.PathLike)):
        parts = [command]
    else:
        try:
            parts = list(command)
        except TypeError:
            return False
    for part in parts:
        try:
            text = os.fsdecode(part) if isinstance(part, bytes) else str(part)
        except Exception:  # noqa: BLE001
            continue
        if RUNTIME_EXE_MARKER in text.lower():
            return True
    return False


def _patch_popen_for_runtime() -> bool:
    """Скрыть консольное окно дочернего рантайма DSH на Windows.

    Приложение — оконное (PyInstaller ``console=False``), поэтому Windows
    создаёт консольному дочернему процессу **новую консоль**, и она вылезает
    поверх всех окон. ``subprocess.Popen`` из SDK вызывается без
    ``creationflags``, поэтому оборачиваем его и подставляем
    ``CREATE_NO_WINDOW`` + ``STARTUPINFO`` с ``SW_HIDE`` — и только для
    команды, в пути которой есть ``deepseek-harness-sdk-runtime``.

    Идемпотентно (повторный вызов ничего не делает), только ``os.name == "nt"``,
    никогда не бросает: отсутствие/странность платформы не должна мешать
    запуску движка.
    """
    global _popen_patched
    if os.name != "nt":
        return False
    with _popen_lock:
        if _popen_patched:
            return True
        try:
            original = subprocess.Popen
            if getattr(original, "_ecoburo_no_window", False):
                _popen_patched = True
                return True

            def patched_popen(*args, **kwargs):
                """Тот же Popen, но консоль рантайма DSH спрятана."""
                try:
                    command = args[0] if args else kwargs.get("args")
                    if _is_runtime_command(command):
                        flags = int(kwargs.get("creationflags") or 0)
                        kwargs["creationflags"] = flags | CREATE_NO_WINDOW
                        startupinfo = kwargs.get("startupinfo")
                        if startupinfo is None:
                            startupinfo = subprocess.STARTUPINFO()
                            kwargs["startupinfo"] = startupinfo
                        startupinfo.dwFlags |= STARTF_USESHOWWINDOW
                        startupinfo.wShowWindow = SW_HIDE
                        _log_engine("popen: консоль рантайма DSH скрыта "
                                    "(CREATE_NO_WINDOW | SW_HIDE)", "popen")
                except Exception as exc:  # noqa: BLE001 - патч не должен мешать
                    _log_engine(f"popen: не удалось скрыть консоль: {exc}", "popen")
                return original(*args, **kwargs)

            patched_popen._ecoburo_no_window = True       # type: ignore[attr-defined]
            patched_popen._ecoburo_original = original    # type: ignore[attr-defined]
            subprocess.Popen = patched_popen              # type: ignore[assignment]
        except Exception as exc:  # noqa: BLE001
            _log_engine(f"popen: патч не установлен: {exc}", "popen")
            return False
        _popen_patched = True
        _log_engine("popen: патч консоли установлен", "popen")
        return True


def _patch_path() -> Path | None:
    """Путь к ``photogrid/dsh/ecoburo.yml`` (рядом с модулем или в ``_MEIPASS``)."""
    relative = Path("photogrid") / DSH_SUBDIR / PATCH_NAME
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidates.append(Path(meipass) / relative)
        base = Path(sys.executable).resolve().parent
        candidates.append(base / relative)
        candidates.append(base / "_internal" / relative)
    candidates.append(Path(__file__).resolve().parent / DSH_SUBDIR / PATCH_NAME)
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate.resolve()
        except OSError:
            continue
    return None


def _profile_patches() -> tuple[str, ...]:
    """Патчи профиля DSH: персона Eco Buro System (пусто, если файла нет)."""
    path = _patch_path()
    if path is None:
        _log_engine("patch: экобюро-персона не найдена, профиль без патча")
        return ()
    return (str(path),)


def _session_id(session) -> str:
    """Стабильный id сессии DSH из строки или объекта сессии приложения."""
    if isinstance(session, str) and session.strip():
        return session.strip()
    if isinstance(session, dict):
        for key in ("dsh_session_id", "session_id", "id"):
            value = session.get(key)
            if isinstance(value, str) and value.strip():
                return f"photogrid-{value.strip()}"
    for attr in ("dsh_session_id", "session_id", "id"):
        try:
            value = getattr(session, attr, None)
        except Exception:  # noqa: BLE001 - чужой объект может кидать в property
            value = None
        if isinstance(value, str) and value.strip():
            return f"photogrid-{value.strip()}"
    return f"photogrid-{uuid.uuid4().hex}"


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def _content_text(content) -> str:
    """Текст из ContentBlock[]/строки; изображения и файлы пропускаем."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts)


def _message_text(message) -> str:
    if not isinstance(message, dict):
        return ""
    return _content_text(message.get("content"))


def _parse_arguments(arguments):
    """Аргументы tool/call: строка JSON от модели -> dict или None."""
    if isinstance(arguments, dict):
        return arguments
    if not isinstance(arguments, str) or not arguments.strip():
        return None
    try:
        value = json.loads(arguments)
    except (ValueError, TypeError):
        return None
    if isinstance(value, dict):
        return value
    return {"value": value}


def _truncate(text: str) -> str:
    if len(text) <= MAX_TOOL_RESULT:
        return text
    return text[:MAX_TOOL_RESULT] + "\n… (результат сокращён)"


def _human_message(failure: dict, default: str) -> str:
    """Сообщение прокси по-русски, иначе — наш готовый текст."""
    text = failure.get("message")
    if isinstance(text, str) and _CYRILLIC_RE.search(text):
        return text.strip()
    return default


def _map_llm_failure(failure: dict) -> tuple[str, str]:
    """LlmFailure из turn/end -> (код, человеческий текст)."""
    failure = _as_dict(failure)
    status = failure.get("status")
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    code = str(failure.get("code") or "").lower()

    if status == 401 or "auth" in code or "api_key" in code or "unauthorized" in code:
        return ("unauthorized",
                "Сессия истекла или токен недействителен. Войдите заново.")
    if status == 402 or code in {"no_balance", "insufficient_quota",
                                 "insufficient_balance", "payment_required"}:
        return ("no_balance", _human_message(
            failure, "Закончились токены. Пополните баланс, чтобы продолжить."))
    if status == 429 or "rate" in code:
        return ("rate_limited",
                "Слишком много запросов подряд. Подождите минуту и повторите.")
    if code == "ai_disabled":
        return ("ai_disabled", _human_message(
            failure, "AI-ассистент отключён администратором. Попробуйте позже."))
    if status == 503 or code in {"service_unavailable", "unavailable",
                                 "overloaded"}:
        return ("unavailable", _human_message(
            failure, "Движок AI временно недоступен. Попробуйте через минуту."))
    if status == 400:
        return ("bad_request", _human_message(
            failure, "Запрос не принят моделью. Сократите сообщение и повторите."))
    return ("upstream_error", _human_message(
        failure, "Не удалось получить ответ модели. Попробуйте ещё раз."))


def _map_start_error(exc: BaseException) -> tuple[str, str]:
    """Ошибка запуска SDK -> (код, текст для пользователя)."""
    if isinstance(exc, ImportError):
        return ("not_installed",
                "Движок AI не установлен: не найден runtime/dsh. "
                "Переустановите приложение.")
    if isinstance(exc, FileNotFoundError):
        return ("runtime_missing",
                "Не найден исполняемый файл движка AI (DSH). "
                "Переустановите приложение.")
    if isinstance(exc, TimeoutError):
        return ("start_timeout",
                "Движок AI не запустился за отведённое время. Попробуйте ещё раз.")
    if JsonRpcError is not None and isinstance(exc, JsonRpcError):
        return ("start_failed",
                "Движок AI не смог запуститься. Перезапустите приложение.")
    if isinstance(exc, OSError):
        return ("runtime_missing",
                "Не удалось запустить движок AI. Переустановите приложение.")
    return ("start_failed",
            "Движок AI не смог запуститься. Попробуйте перезапустить приложение.")


def _map_run_error(exc: BaseException) -> tuple[str, str]:
    """Исключение Session.run -> (код, текст для пользователя)."""
    if isinstance(exc, TimeoutError):
        return ("timeout", "Модель не ответила за отведённое время. "
                           "Попробуйте ещё раз.")
    if TransportClosedError is not None and isinstance(exc, TransportClosedError):
        return ("runtime_stopped",
                "Движок AI неожиданно остановился. Попробуйте ещё раз.")
    if JsonRpcError is not None and isinstance(exc, JsonRpcError):
        return ("runtime_error",
                "Движок AI не смог выполнить запрос. Попробуйте ещё раз.")
    return ("runtime_error", "Не удалось выполнить запрос. Попробуйте ещё раз.")


def _run_error_with_stderr(exc: BaseException, tail: list[str],
                           retried: bool = False) -> tuple[str, str]:
    """Пара для on_error: человеческий текст + короткий хвост stderr.

    ``retried`` — ход уже переживал авто-перезапуск. Для ``TransportClosed``
    это важно: пользователь должен понять, что рантайм упал повторно, а не
    что запрос просто не выполнился.
    """
    code, message = _map_run_error(exc)
    if retried and _is_transport_closed(exc):
        message = ("Движок AI остановился даже после перезапуска. "
                   "Попробуйте ещё раз.")
    return code, _with_stderr_hint(message, tail)


class _RunState:
    """Состояние одного хода: имя инструмента по callId, ошибка, флаги."""

    __slots__ = ("prompt", "tool_names", "error", "text", "final_text",
                 "finish_reason", "last_status", "phase", "slow_sent",
                 "stream_broken", "short_retry_done",
                 "cancelled", "finished", "timed_out", "last_activity",
                 "watchdog", "stderr_tail")

    def __init__(self, prompt: str) -> None:
        self.prompt = prompt
        self.tool_names: dict[str, str] = {}
        self.error: tuple[str, str] | None = None
        self.text: list[str] = []
        self.final_text = ""
        self.finish_reason = None
        self.last_status = None
        # Фаза хода для UI: thinking -> answering -> idle. Статус ``slow``
        # фазу не меняет: модель всё ещё думает/отвечает.
        self.phase = "thinking"
        # Подсказку о долгом размышлении шлём один раз за ход.
        self.slow_sent = False
        # Ошибка хода похожа на обрыв потока (DPI/провайдер) — тогда один раз
        # пробуем «короткий» fallback без длинного ответа.
        self.stream_broken = False
        self.short_retry_done = False
        self.cancelled = False
        # Ровно один терминальный колбэк на ход: кто первый — тот и отдал.
        self.finished = False
        # Сработал жёсткий лимит полной тишины: ход считается зависшим,
        # даже если stop() уже пометил его отменённым.
        self.timed_out = False
        # Время последнего события от сервера (monotonic) — для сторожа.
        # События, которые движок эмитит сам (slow/фазы), его НЕ двигают.
        self.last_activity = time.monotonic()
        self.watchdog: threading.Thread | None = None
        # Объединённый хвост stderr за все попытки хода: если первый рантайм
        # умер с понятной причиной, а второй — уже без вывода, причина не
        # теряется при отдаче on_error.
        self.stderr_tail: list[str] = []

    def touch(self) -> None:
        """Отметить активность хода (любое уведомление рантайма)."""
        self.last_activity = time.monotonic()


class AgentEngine:
    """Один агент DSH на окно чата. Потокобезопасен для UI-вызовов."""

    def __init__(
        self,
        session,
        workspace: Path,
        home: Path,
        *,
        model: str = "deepseek-flash",
        base_url: str,
        api_key: str,
        max_tokens: int = 8192,
        thinking: bool = False,
        dsh_session_id: str | None = None,
        on_event=None,
        on_approval=None,
        on_done=None,
        on_error=None,
    ) -> None:
        self.session = session
        self.workspace = Path(workspace).expanduser().resolve()
        self.home = Path(home).expanduser().resolve()
        self.model = model
        self.base_url = base_url
        self.api_key = api_key
        self.max_tokens = int(max_tokens)
        # Глубокое мышление — стартовый параметр SDK, поэтому его смена
        # требует нового экземпляра движка (UI пересоздаёт движок).
        self.thinking = bool(thinking)
        # Временный лимит для fallback-попытки: SDK принимает max_tokens
        # только при инициализации, поэтому на повтор поднимаем новый рантайм.
        self._max_tokens_override: int | None = None
        # После fallback следующий обычный ход должен вернуть полный лимит.
        self._pending_full_restore = False

        self.on_event = on_event
        self.on_approval = on_approval
        self.on_done = on_done
        self.on_error = on_error

        self.session_id = (dsh_session_id or "").strip() or _session_id(session)
        # Явно заданный id — это продолжение сохранённой сессии (история чата),
        # поэтому сначала пробуем resume, и только потом создаём новую.
        self._resume = bool((dsh_session_id or "").strip())

        self._harness = None
        self._sdk_session = None
        self._started = False
        self._epoch = 0
        self._start_lock = threading.Lock()
        self._stop_lock = threading.Lock()

        self._state_lock = threading.Lock()
        self._running = False
        self._stopping = False
        self._active_run: _RunState | None = None
        self._run_thread: threading.Thread | None = None
        self._drain_thread: threading.Thread | None = None
        # Счётчик ошибок: рабочий поток по нему отличает «start() уже сообщил
        # причину через on_error» от «вернул False молча».
        self._error_seq = 0

        # Одобрения: висящие запросы, уже отвеченные id и кэш «на сегодня».
        self._approval_lock = threading.Lock()
        self._pending: dict[object, object] = {}
        self._answered: set[object] = set()
        self._approvals: dict[str, str] = {}
        self._approvals_loaded = False

    # ---------------------------------------------------------- свойства
    @property
    def is_running(self) -> bool:
        with self._state_lock:
            return self._running

    @property
    def started(self) -> bool:
        return self._started and self._harness is not None

    # ------------------------------------------------------------- запуск
    def start(self) -> bool:
        """Лениво поднять рантайм и сессию. Идемпотентно, ошибки — в on_error."""
        if self.started:
            return True
        with self._start_lock:
            if self.started:
                return True
            with self._state_lock:
                epoch = self._epoch

            harness_cls = DeepSeekHarness
            if harness_cls is None:
                _load_sdk()
                harness_cls = DeepSeekHarness
            if harness_cls is None:
                self._report_error(*_runtime_missing_error())
                return False

            # Консоль рантайма надо прятать ДО первого Popen: SDK запускает
            # дочерний процесс в harness.start(), а сам Popen вызывается без
            # creationflags. Идемпотентно и только на Windows.
            _patch_popen_for_runtime()

            try:
                self.workspace.mkdir(parents=True, exist_ok=True)
                self.home.mkdir(parents=True, exist_ok=True)
                self._load_approvals()
            except OSError:
                self._report_error(
                    "workspace_error",
                    "Не удалось создать рабочую папку AI-ассистента. "
                    "Проверьте права доступа.")
                return False

            # env намеренно пустой: base_url/api_key SDK подставляет сам
            # (DEEPSEEK_BASE_URL/DEEPSEEK_API_KEY), а свои токены в окружение
            # дочернего процесса мы не копируем.
            dsh_bin = _find_dsh_bin(_dsh_dir())
            patches = _profile_patches()
            _log_engine(
                f"start: dsh_bin={dsh_bin} profile=sdk patches={list(patches)} "
                f"base_url={self.base_url} thinking={self.thinking} "
                f"workspace={self.workspace} home={self.home}", "start")
            try:
                harness = harness_cls(
                    provider="deepseek-official",
                    model=self.model,
                    # «Высокое» мышление — только по явному выбору пользователя
                    # и с разрешения администратора (проверяется в UI/сервере).
                    reasoning_effort=("high" if self.thinking else None),
                    max_tokens=(self._max_tokens_override or self.max_tokens),
                    cwd=str(self.workspace),
                    dsh_home=str(self.home),
                    profile="sdk",
                    patches=patches,
                    env={},
                    dsh_bin=None if dsh_bin is None else str(dsh_bin),
                    base_url=self.base_url,
                    api_key=self.api_key,
                    approval_requests=True,
                )
            except Exception as exc:  # noqa: BLE001 - SDK может кидать что угодно
                _log_engine("start: HarnessClient не создан\n"
                            + traceback.format_exc(), "start")
                self._report_error(*_map_start_error(exc))
                return False

            with self._state_lock:
                self._harness = harness
            try:
                harness.start()
                if self._is_stopping():
                    self._close_harness(harness)
                    return False
                self._probe_proxy()
                sdk_session = None
                if self._resume:
                    try:
                        sdk_session = harness.resume_session(self.session_id)
                    except Exception:      # сохранённой сессии нет — начинаем новую
                        sdk_session = None
                if sdk_session is None:
                    sdk_session = harness.start_session(self.session_id)
            except Exception as exc:  # noqa: BLE001
                _log_engine(f"start: рантайм не поднялся ({self.session_id})\n"
                            + traceback.format_exc(), "start")
                self._close_harness(harness)
                with self._state_lock:
                    if self._harness is harness:
                        self._harness = None
                if not self._is_stopping():
                    self._report_error(*_map_start_error(exc))
                return False

            with self._state_lock:
                if self._epoch != epoch or self._stopping:
                    stale = True
                else:
                    stale = False
                    self._sdk_session = sdk_session
                    self._started = True
                    self._stopping = False
            if stale:
                # stop() успел во время initialize — не воскрешаем рантайм.
                self._close_harness(harness)
                with self._state_lock:
                    if self._harness is harness:
                        self._harness = None
                return False

            self._start_approval_drain(harness.client, epoch)
            return True

    # --------------------------------------------------------------- ход
    def run(self, prompt: str) -> threading.Thread:
        """Запустить один ход в отдельном потоке; вернуть поток.

        Повторный вызов, пока ход выполняется, — ошибка ``RuntimeError``:
        UI должен блокировать кнопку отправки, а не ставить ходы в очередь.
        """
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Пустой запрос к AI-ассистенту")
        with self._state_lock:
            if self._running:
                raise RuntimeError("Ход агента уже выполняется")
            self._running = True
            run = _RunState(prompt)
            self._active_run = run

        thread = threading.Thread(
            target=self._run_worker, args=(run,), name="dsh-agent-run",
            daemon=True)
        with self._state_lock:
            self._run_thread = thread
        try:
            thread.start()
        except Exception:
            with self._state_lock:
                self._running = False
                if self._active_run is run:
                    self._active_run = None
                self._run_thread = None
            raise
        self._start_watchdog(run)
        return thread

    def wait(self, timeout: float | None = None) -> bool:
        """Дождаться текущего хода (для тестов и аккуратного закрытия окна)."""
        with self._state_lock:
            thread = self._run_thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    # ----------------------------------------------------------- watchdog
    def _start_watchdog(self, run: _RunState) -> None:
        """Сторож хода: slow-подсказка через 3 минуты, обрыв — по 20 минутам."""
        thread = threading.Thread(
            target=self._watchdog, args=(run,), name="dsh-agent-watchdog",
            daemon=True)
        with self._state_lock:
            run.watchdog = thread
        try:
            thread.start()
        except Exception:  # noqa: BLE001 - без сторожа ход всё равно выполнится
            _log_engine("watchdog: не удалось запустить поток", "watchdog")

    def _watchdog(self, run: _RunState) -> None:
        """Следить за тишиной, не обрывая долгое размышление модели.

        ``Session.run`` в SDK ждёт ``session.status: idle`` без таймаута, поэтому
        мёртвый/зависший рантайм или прокси держит поток вечно. При этом
        модель может законно думать 5–10 минут, и раньше мы рвали такой ход.
        Теперь:

        * через ``SLOW_AFTER_SECONDS`` один раз эмитим ``status/slow`` — UI
          показывает «модель размышляет», но ход продолжается;
        * ход завершаем только если за ``RUN_SILENCE_LIMIT`` не пришло ни
          одного события/байта от сервера: закрываем рантайм (это
          разблокирует ``Session.run``) и отдаём ``silence_timeout``.

        Запрос подтверждения у человека продлевает активность: это ожидание
        ответа, а не зависание движка.
        """
        try:
            while True:
                if run.finished:
                    return
                # Пока висит запрос подтверждения, тишина — это ожидание
                # человека, а не зависание: продлеваем активность хода.
                if self._has_pending_approval():
                    run.touch()
                now = time.monotonic()
                silence = now - run.last_activity
                # Порог подсказки: ровно один раз за ход и без сброса
                # last_activity (иначе событие само себя «продлевало» бы).
                if not run.slow_sent and silence >= SLOW_AFTER_SECONDS:
                    run.slow_sent = True
                    self._emit(
                        run,
                        {"type": "status", "state": SLOW_STATUS_STATE,
                         "seconds": int(silence)},
                        touch=False)
                if silence >= RUN_SILENCE_LIMIT:
                    break
                # Просыпаемся не позже ближайшего порога, чтобы тесты с
                # маленькими лимитами не ждали полный RUN_WATCHDOG_POLL.
                wait = RUN_WATCHDOG_POLL
                if not run.slow_sent:
                    wait = min(wait, max(0.01, SLOW_AFTER_SECONDS - silence))
                wait = min(wait, max(0.01, RUN_SILENCE_LIMIT - silence))
                time.sleep(wait)
            with self._state_lock:
                if run.finished:
                    return
                run.timed_out = True
            _log_engine(
                f"watchdog: за {RUN_SILENCE_LIMIT:.0f} с не пришло ни одного "
                f"события от сервера — останавливаю рантайм "
                f"(session={self.session_id})", "watchdog")
            try:
                self.stop()
            except Exception:  # noqa: BLE001 - остановка не должна падать
                _log_engine("watchdog: ошибка stop()\n"
                            + traceback.format_exc(), "watchdog")
            # Обычно рабочий поток успевает выйти и сам отдать timeout через
            # finally (флаг finished не даст задвоить колбэк). Если поток
            # завис намертво — терминальный колбэк отдаём отсюда.
            self._terminate_run(run, error=self._silence_error())
        except Exception:  # noqa: BLE001 - сторож не должен ронять процесс
            _log_engine("watchdog: непредвиденная ошибка\n"
                        + traceback.format_exc(), "watchdog")

    @staticmethod
    def _silence_error() -> tuple[str, str]:
        """Пара для on_error по жёсткому лимиту тишины (с учётом env)."""
        minutes = max(1, int(round(RUN_SILENCE_LIMIT / 60.0)))
        message = (
            f"Сервер не присылал событий {minutes} мин. Ход остановлен, чтобы "
            "не держать окно. Попробуйте ещё раз.")
        return SILENCE_TIMEOUT_CODE, message

    def _terminate_run(self, run: _RunState, payload: dict | None = None,
                       error: tuple[str, str] | None = None) -> bool:
        """Отдать ровно один терминальный колбэк для хода.

        Первый вызов помечает ход завершённым и вызывает ``on_done``/
        ``on_error``; все последующие (гонка потока, сторожа, ``stop()``)
        ничего не делают. Сработавший лимит тишины важнее флага ``cancelled``:
        пользователь должен увидеть ``silence_timeout``, а не тихую остановку.
        """
        with self._state_lock:
            if run.finished:
                return False
            run.finished = True
        if error is None and run.timed_out:
            error = self._silence_error()
        if error is not None:
            _log_engine(f"run: ошибка {error[0]} (session={self.session_id})",
                        "run")
            self._report_error(*error)
            return True
        if payload is not None:
            _log_engine(
                f"run: завершён session={self.session_id} "
                f"finish_reason={run.finish_reason}", "run")
            self._call_done(payload)
            return True
        return False

    def _finish_quietly(self, run: _RunState) -> None:
        """Закрыть ход без колбэков (штатный stop() пользователя)."""
        with self._state_lock:
            run.finished = True

    def _restart_runtime(self) -> bool:
        """Перезапустить умерший рантайм, не отменяя текущий ход.

        ``stop()`` здесь не годится: он помечает ход отменённым и снимает
        блокировку UI. Поэтому гасим только процесс/сессию, увеличиваем epoch
        (старый поток-дренажер одобрений завершится сам) и зовём ``start()``,
        который создаст новый рантайм с тем же ``session_id``.
        """
        with self._state_lock:
            harness = self._harness
            self._harness = None
            self._sdk_session = None
            self._started = False
            self._epoch += 1
            self._drain_thread = None
        # Висящие подтверждения старого процесса больше не актуальны: отвечаем
        # «cancelled», чтобы не оставить поток-дренажер ждать вечно.
        client = getattr(harness, "client", None) if harness is not None else None
        if client is not None:
            with self._approval_lock:
                pending = list(self._pending)
                self._pending.clear()
            for request_id in pending:
                self._send_approval(client, request_id, "cancelled")
        if harness is not None:
            self._close_harness(harness)
        return self.start()

    def _start_short_fallback(self, run: _RunState) -> bool:
        """Одна короткая повторная попытка после обрыва потока.

        DPI/провайдер рвут длинное потоковое соединение. Повторяем тот же
        запрос, но: (1) с явной просьбой ответить кратко, (2) с меньшим
        ``max_tokens``. SDK принимает ``max_tokens`` только при инициализации,
        поэтому рантайм поднимается заново. Возвращает True, если можно
        выполнять повтор; при False ход уже закрыт терминальным колбэком.
        """
        run.short_retry_done = True
        # Флаг относится к конкретной попытке: перед повтором сбрасываем,
        # чтобы ошибка авторизации/баланса во второй попытке не выдавалась
        # за обрыв потока.
        run.stream_broken = False
        run.error = None
        # Первая попытка могла успеть отдать часть текста. Итоговый ответ
        # считаем по второй попытке, чтобы не склеить два разных ответа.
        run.text = []
        run.final_text = ""
        # Короткий лимит — только на этот заход. После него следующий обычный
        # ход вернёт полный лимит (см. _pending_full_restore).
        self._max_tokens_override = min(self.max_tokens,
                                        SHORT_FALLBACK_MAX_TOKENS)
        self._pending_full_restore = True
        _log_engine(
            f"fallback: обрыв потока (session={self.session_id}) — "
            f"перезапускаю рантайм и повторяю запрос кратко "
            f"(max_tokens={self._max_tokens_override})", "fallback")
        self._emit(run, {"type": "status", "state": "retrying",
                         "attempt": 1, "fallback": "short",
                         "message": STREAM_FALLBACK_MESSAGE}, touch=False)
        errors_before_retry = self._error_seq
        restarted = self._restart_runtime()
        # Дальше рантайм живёт со «своим» лимитом, заданным при создании;
        # override нужен только на время start().
        self._max_tokens_override = None
        if not restarted:
            self._pending_full_restore = False
            if run.cancelled or self._is_stopping():
                self._finish_quietly(run)
            elif self._error_seq != errors_before_retry:
                # start() уже отдал on_error — второй не нужен.
                self._finish_quietly(run)
            else:
                self._emit_status(run, "idle")
                self._terminate_run(
                    run, error=(STREAM_BROKEN_CODE,
                                _with_stderr_hint(
                                    STREAM_FALLBACK_VPN_MESSAGE,
                                    run.stderr_tail)))
            return False
        if run.cancelled or self._is_stopping():
            self._finish_quietly(run)
            return False
        if self._sdk_session is None:
            self._emit_status(run, "idle")
            self._terminate_run(
                run, error=(STREAM_BROKEN_CODE,
                            _with_stderr_hint(STREAM_FALLBACK_VPN_MESSAGE,
                                              run.stderr_tail)))
            return False
        run.touch()
        # Повторная попытка снова начинается с «Думает…».
        self._begin_thinking(run, force=True)
        return True

    def _run_worker(self, run: _RunState) -> None:
        try:
            if run.cancelled:
                self._finish_quietly(run)
                return
            # Предыдущий ход закончился fallback-попыткой с коротким лимитом:
            # перед обычным ходом возвращаем полный max_tokens.
            if self._pending_full_restore and self.started:
                self._pending_full_restore = False
                errors_before_restore = self._error_seq
                if not self._restart_runtime():
                    if run.timed_out:
                        self._terminate_run(run)
                    elif run.cancelled or self._is_stopping():
                        self._finish_quietly(run)
                    elif self._error_seq == errors_before_restore:
                        self._terminate_run(
                            run, error=("start_failed",
                                        "Движок AI не смог запуститься. "
                                        "Попробуйте ещё раз."))
                    else:
                        self._finish_quietly(run)
                    return
            errors_before = self._error_seq
            if not self.start():
                # start() обычно уже сообщил причину через on_error; если нет —
                # отдаём общую ошибку, чтобы UI не остался в «Думает…».
                if run.timed_out:
                    self._terminate_run(run)
                elif run.cancelled or self._is_stopping():
                    self._finish_quietly(run)
                elif self._error_seq == errors_before:
                    self._terminate_run(
                        run, error=("start_failed",
                                    "Движок AI не смог запуститься. "
                                    "Попробуйте перезапустить приложение."))
                else:
                    self._finish_quietly(run)
                return
            with self._state_lock:
                sdk_session = self._sdk_session
            if sdk_session is None:
                self._terminate_run(
                    run, error=("start_failed",
                                "Движок AI не смог запуститься. "
                                "Попробуйте перезапустить приложение."))
                return

            # Новый ход начинается с фазы «Думает…»: текста от модели ещё нет.
            self._begin_thinking(run, force=True)
            _log_engine(
                f"run: старт session={self.session_id} "
                f"prompt_chars={len(run.prompt)}", "run")

            # Один ход переживает обрыв потока: повторяем его ровно один раз
            # «коротким» ответом (fallback без длинного соединения).
            prompt = run.prompt
            short_retry_used = False
            result = None
            while True:
                try:
                    result = sdk_session.run(
                        prompt,
                        on_notification=lambda notification: self._on_notification(
                            notification, run),
                    )
                    # turn/end мог выставить ошибку ещё до возврата run().
                    if (run.error is not None and run.stream_broken
                            and not short_retry_used):
                        short_retry_used = True
                        if not self._start_short_fallback(run):
                            return
                        prompt = _short_prompt(run.prompt)
                        with self._state_lock:
                            sdk_session = self._sdk_session
                        continue
                    break
                except Exception as exc:  # noqa: BLE001
                    _log_engine(
                        f"run: исключение session={self.session_id} "
                        f"attempt={1 + (1 if short_retry_used else 0)}\n"
                        + traceback.format_exc(), "run")
                    # stderr читаем при ЛЮБОМ исключении хода: в оконной
                    # сборке это единственный след настоящей причины.
                    tail = _log_runtime_stderr(self._harness, "run")
                    if tail:
                        run.stderr_tail = (run.stderr_tail + tail)[-STDERR_TAIL_LINES:]
                    if run.timed_out:
                        self._terminate_run(run)
                        return
                    if run.cancelled or self._is_stopping():
                        self._finish_quietly(run)
                        return
                    if run.stream_broken or _is_stream_break_exception(exc):
                        if not short_retry_used:
                            short_retry_used = True
                            if not self._start_short_fallback(run):
                                return
                            prompt = _short_prompt(run.prompt)
                            with self._state_lock:
                                sdk_session = self._sdk_session
                            if sdk_session is None:
                                self._emit_status(run, "idle")
                                self._terminate_run(
                                    run, error=(STREAM_BROKEN_CODE,
                                                STREAM_FALLBACK_VPN_MESSAGE))
                                return
                            continue
                        # Короткая попытка тоже оборвалась — дальше только VPN.
                        self._emit_status(run, "idle")
                        self._terminate_run(
                            run, error=(STREAM_BROKEN_CODE,
                                        _with_stderr_hint(
                                            STREAM_FALLBACK_VPN_MESSAGE,
                                            run.stderr_tail)))
                        return
                    self._emit_status(run, "idle")
                    self._terminate_run(
                        run, error=_run_error_with_stderr(
                            exc, run.stderr_tail, retried=short_retry_used))
                    return

            run.touch()
            run.finish_reason = getattr(result, "finish_reason", None)
            run.final_text = (getattr(result, "final_response", "") or
                              "".join(run.text))

            if run.timed_out:
                self._terminate_run(run)
                return
            if run.cancelled or self._is_stopping():
                self._finish_quietly(run)
                return
            if run.error is None and run.finish_reason == "error":
                # Пустой «error» без текста после fallback — тоже обрыв.
                if short_retry_used and run.stream_broken:
                    run.error = (STREAM_BROKEN_CODE,
                                 STREAM_FALLBACK_VPN_MESSAGE)
                else:
                    run.error = ("upstream_error",
                                 "Модель не смогла ответить. Попробуйте ещё раз.")
            if run.error is not None:
                if short_retry_used and run.stream_broken:
                    # Повтор «коротко» уже был — обрыв остался, советуем VPN.
                    run.error = (STREAM_BROKEN_CODE,
                                 _with_stderr_hint(STREAM_FALLBACK_VPN_MESSAGE,
                                                   run.stderr_tail))
                self._emit_status(run, "idle")
                self._terminate_run(run, error=run.error)
                return

            self._emit_status(run, "idle")
            self._terminate_run(run, payload={
                "session": self.session_id,
                "text": run.final_text,
                "finish_reason": run.finish_reason,
            })
        except Exception as exc:  # noqa: BLE001 - движок не должен ронять UI
            _log_engine(
                f"run: исключение session={self.session_id}\n"
                + traceback.format_exc(), "run")
            tail = _log_runtime_stderr(self._harness, "run")
            if tail:
                run.stderr_tail = (run.stderr_tail + tail)[-STDERR_TAIL_LINES:]
            if run.timed_out:
                self._terminate_run(run)
            elif run.cancelled or self._is_stopping():
                self._finish_quietly(run)
            else:
                self._emit_status(run, "idle")
                self._terminate_run(
                    run, error=_run_error_with_stderr(exc, run.stderr_tail))
        finally:
            # Страховка: любой выход из потока обязан закрыть ход, иначе UI
            # навсегда останется в состоянии «Думает…».
            if not run.finished:
                if run.timed_out:
                    self._terminate_run(run)
                elif run.cancelled or self._is_stopping():
                    self._finish_quietly(run)
                else:
                    self._terminate_run(
                        run, error=("runtime_error",
                                    "Не удалось выполнить запрос. "
                                    "Попробуйте ещё раз."))
            with self._state_lock:
                if self._active_run is run:
                    self._running = False
                    self._active_run = None

    # ---------------------------------------------------------- события
    def _on_notification(self, notification, run: _RunState) -> None:
        """Нормализовать уведомление SDK в словари для UI."""
        run.touch()             # любое событие = ход живой (см. watchdog)
        try:
            method = getattr(notification, "method", "")
            payload = _as_dict(getattr(notification, "payload", None))

            if method == "session.event":
                if payload.get("sessionId") != self.session_id:
                    return
                event = payload.get("event")
                if isinstance(event, dict):
                    self._handle_event(event, run)
                return
            if method == "session.status":
                if payload.get("sessionId") != self.session_id:
                    return
                status = payload.get("status")
                if status == "running":
                    # ``running`` приходит и во время ответа: не откатываем
                    # фазу answering назад в thinking.
                    self._begin_thinking(run)
                elif status == "idle":
                    self._emit_status(run, "idle")
                return
            if method == "session.query.completed":
                return
            # Неизвестный метод протокола — отдаём как есть для отладки.
            self._emit(run, {"type": "raw",
                             "event": {"method": method, "payload": payload}})
        except Exception:  # noqa: BLE001 - кривое уведомление не рвёт ход
            return

    def _handle_event(self, event: dict, run: _RunState) -> None:
        etype = event.get("type")
        data = _as_dict(event.get("data"))

        if etype == "assistant/message":
            self._emit_assistant_text(data, run)
            return
        if etype == "tool/call":
            self._handle_tool_call(data, run)
            return
        if etype == "tool/result":
            self._handle_tool_result(data, run)
            return
        if etype == "turn/end":
            self._handle_turn_end(data, run)
            return
        if etype in _QUIET_EVENTS:
            return
        # assistant/attempt и всё незнакомое — в raw, как просит контракт.
        self._emit(run, {"type": "raw", "event": event})

    def _emit_assistant_text(self, data: dict, run: _RunState) -> None:
        """Текст шага: сначала дельты из stream, иначе собранное сообщение."""
        deltas: list[str] = []
        stream = data.get("stream")
        if isinstance(stream, list):
            for record in stream:
                if not isinstance(record, dict):
                    continue
                rtype = record.get("type")
                if rtype == "text-chunks":
                    texts = record.get("texts")
                    if isinstance(texts, list):
                        deltas.extend(t for t in texts if isinstance(t, str) and t)
                elif rtype == "chunk":
                    chunk = record.get("chunk")
                    if (isinstance(chunk, dict)
                            and chunk.get("type") == "text-delta"
                            and isinstance(chunk.get("text"), str)
                            and chunk["text"]):
                        deltas.append(chunk["text"])
        if deltas:
            for chunk in deltas:
                self._emit_text(run, chunk)
            return
        text = _message_text(data.get("message"))
        if not text:
            text = _content_text(data.get("content"))
        if text:
            self._emit_text(run, text)

    def _handle_tool_call(self, data: dict, run: _RunState) -> None:
        call_id = data.get("callId")
        name = data.get("name")
        if not isinstance(name, str) or not name:
            name = "tool"
        if isinstance(call_id, str):
            run.tool_names[call_id] = name
        # Первый инструмент — тоже начало ответа, а не «Думает…».
        self._begin_answering(run)
        self._emit(run, {
            "type": "tool", "phase": "start", "name": name,
            "args": _parse_arguments(data.get("arguments")),
            "result": None,
        })

    def _handle_tool_result(self, data: dict, run: _RunState) -> None:
        message = _as_dict(data.get("message"))
        call_id = message.get("toolCallId")
        name = run.tool_names.pop(call_id, None) if isinstance(call_id, str) else None
        if not name:
            name = "tool"
        result = _message_text(message)
        error = _as_dict(data.get("error"))
        if not result and error:
            result = str(error.get("reason") or "")
        if not result and message.get("isError"):
            result = "Ошибка инструмента"
        if result:
            result = _truncate(result)
        self._emit(run, {
            "type": "tool", "phase": "end", "name": name,
            "args": None, "result": result or None,
        })

    def _handle_turn_end(self, data: dict, run: _RunState) -> None:
        reason = _as_dict(data.get("reason"))
        kind = reason.get("kind")
        if kind == "error":
            failure = _as_dict(reason.get("error"))
            try:
                _log_engine("llm failure: " + json.dumps(failure, ensure_ascii=False)[:1200], "llm")
            except Exception:           # noqa: BLE001 — журнал не должен ломать ход
                pass
            run.error = _map_llm_failure(failure)
            # Запоминаем природу ошибки: обрыв потока лечится одним
            # «коротким» повтором, отказ модели — нет.
            if _is_stream_break_failure(failure):
                run.stream_broken = True
        # aborted/interrupted при штатном stop() не считаем ошибкой;
        # max-tokens/completed завершают ход обычно.

    # ---------------------------------------------------------- эмиссия
    def _emit(self, run: _RunState, event: dict, *, touch: bool = True) -> None:
        """Отдать событие в UI. ``touch=False`` — событие движка, не сервера.

        Сторож считает тишину по ``last_activity``; собственные события
        (slow, смена фазы) не должны продлевать ему жизнь, иначе жёсткий
        лимит никогда бы не сработал.
        """
        if run.cancelled:
            return
        if touch:
            run.touch()         # эмиссия по событию сервера = активность хода
        callback = self.on_event
        if callback is None:
            return
        try:
            callback(event)
        except Exception:  # noqa: BLE001 - ошибка UI не должна ломать агента
            return

    def _emit_text(self, run: _RunState, text: str) -> None:
        # Первый текст — переход «Думает…» → «Отвечает…».
        self._begin_answering(run)
        run.text.append(text)
        self._emit(run, {"type": "text", "text": text})

    def _begin_thinking(self, run: _RunState, force: bool = False) -> None:
        """Фаза «Думает…»: ход начат, ответа ещё нет.

        ``force`` — новый ход или повтор после падения рантайма, когда фазу
        нужно вернуть даже из ``answering``. Обычный ``session.status:
        running`` во время ответа фазу не откатывает.
        """
        if run.cancelled or run.finished:
            return
        if run.phase == "answering" and not force:
            return
        run.phase = "thinking"
        self._emit_status(run, "thinking")

    def _begin_answering(self, run: _RunState) -> None:
        """Фаза «Отвечает…»: пришёл первый text/tool."""
        if run.cancelled or run.finished or run.phase == "answering":
            return
        run.phase = "answering"
        self._emit_status(run, "answering")

    def _emit_status(self, run: _RunState, state: str) -> None:
        if run.cancelled or run.last_status == state:
            return
        run.last_status = state
        if state == "idle":
            run.phase = "idle"
        # Статус — событие движка, а не сервера: не продлеваем тишину.
        self._emit(run, {"type": "status", "state": state}, touch=False)

    def _call_done(self, payload: dict) -> None:
        """on_done может принимать payload или не принимать аргументов."""
        callback = self.on_done
        if callback is None:
            return
        try:
            parameters = inspect.signature(callback).parameters.values()
            accepts = any(p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
                          for p in parameters) or any(
                p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
                for p in parameters)
        except (TypeError, ValueError):
            accepts = True
        try:
            if accepts:
                callback(payload)
            else:
                callback()
        except TypeError:
            # Подстраховка на случай callable-объекта без читаемой подписи.
            try:
                callback()
            except Exception:  # noqa: BLE001
                return
        except Exception:  # noqa: BLE001
            return

    def _probe_proxy(self) -> None:
        """Проверить наш прокси из клиента: GET {base}/models с токеном.

        Это единственный способ отличить «запрос не дошёл до сервера»
        от «сервер ответил ошибкой»: результат уходит в engine.log.
        """
        base = (self.base_url or "").rstrip("/")
        if not base:
            _log_engine("probe: base_url не задан", "probe")
            return
        url = base + "/models"
        request = urllib.request.Request(url, method="GET")
        request.add_header("Authorization", "Bearer " + (self.api_key or ""))
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                status = response.status
        except urllib.error.HTTPError as exc:
            status = exc.code
        except Exception as exc:        # noqa: BLE001 — сеть, DNS, TLS
            _log_engine(f"probe: {url} -> {type(exc).__name__}: {exc}", "probe")
            return
        _log_engine(f"probe: {url} -> {status}", "probe")

    def _report_error(self, code: str, message: str) -> None:
        with self._state_lock:
            self._error_seq += 1
        callback = self.on_error
        if callback is None:
            return
        try:
            callback({"code": str(code), "message": str(message)})
        except Exception:  # noqa: BLE001
            return

    # ------------------------------------------------------- одобрения
    def _start_approval_drain(self, client, epoch: int) -> None:
        old = self._drain_thread
        if old is not None and old.is_alive():
            return
        thread = threading.Thread(
            target=self._approval_loop, args=(client, epoch),
            name="dsh-approvals", daemon=True)
        self._drain_thread = thread
        thread.start()

    def _epoch_is(self, epoch: int) -> bool:
        with self._state_lock:
            return self._epoch == epoch

    def _approval_loop(self, client, epoch: int) -> None:
        while True:
            if not self._epoch_is(epoch):
                return
            try:
                request = client.next_request()
            except Exception:  # noqa: BLE001 - рантайм закрыт/сломан
                return
            try:
                if not self._epoch_is(epoch):
                    return
                if getattr(request, "method", "") != "approval/request":
                    # user-question и прочие запросы мы не объявляли в
                    # initialize.capabilities, поэтому вежливо отказываем.
                    self._respond_error(client, request, -32601,
                                        "unsupported by PhotoEnjoyer")
                    continue
                self._handle_approval(client, request, epoch)
            except Exception:  # noqa: BLE001 - один запрос не должен убить дренаж
                continue

    def _handle_approval(self, client, request, epoch: int) -> None:
        request_id = getattr(request, "id", None)
        payload = _as_dict(getattr(request, "payload", None))
        tool = payload.get("toolName")
        tool = tool.strip() if isinstance(tool, str) else ""
        reason = payload.get("reason")
        reason = reason if isinstance(reason, str) else ""
        session = payload.get("sessionId")
        session = str(session) if session is not None else ""

        with self._approval_lock:
            self._pending[request_id] = request

        try:
            # stop() мог начаться между проверкой в цикле и регистрацией.
            if not self._epoch_is(epoch) or self._is_stopping():
                self._send_approval(client, request_id, "cancelled")
                return
            if not tool:
                # Без имени инструмента разрешать нечего — fail closed.
                self._send_approval(client, request_id, "rejected")
                return
            if self._allowed_today(tool):
                # Уже разрешали этот инструмент сегодня — не спрашиваем.
                self._send_approval(client, request_id, "allowed-once")
                return

            decision = self._ask_approval(tool, reason, session)
            if decision == "today":
                self._remember_today(tool)
                outcome = "allowed-once"
            elif decision == "once":
                outcome = "allowed-once"
            else:
                outcome = "rejected"
            if self._is_stopping():
                outcome = "cancelled"
            self._send_approval(client, request_id, outcome)
        finally:
            with self._approval_lock:
                self._pending.pop(request_id, None)

    def _ask_approval(self, tool: str, reason: str, session: str) -> str:
        callback = self.on_approval
        if callback is None:
            return "reject"
        try:
            decision = callback({"tool": tool, "reason": reason,
                                 "session": session})
        except Exception:  # noqa: BLE001 - ошибка UI = отказ (fail closed)
            return "reject"
        if isinstance(decision, str) and decision.strip().lower() in (
                "once", "today", "reject"):
            return decision.strip().lower()
        return "reject"

    def _send_approval(self, client, request_id, outcome: str) -> None:
        """Ответить на approval один раз; stop мог уже ответить cancelled."""
        with self._approval_lock:
            if request_id in self._answered:
                return
            self._answered.add(request_id)
            if len(self._answered) > 512:  # id уникальны, старые не нужны
                self._answered.clear()
                self._answered.add(request_id)
        try:
            client.respond(request_id, {"outcome": outcome})
        except Exception:  # noqa: BLE001 - транспорт уже закрыт
            return

    def _respond_error(self, client, request, code: int, message: str) -> None:
        request_id = getattr(request, "id", None)
        try:
            client.respond_error(request_id, code=code, message=message)
        except Exception:  # noqa: BLE001
            return

    # ------------------------------------------------------ кэш одобрений
    @property
    def approvals_path(self) -> Path:
        return self.home / APPROVALS_NAME

    def _load_approvals(self) -> None:
        with self._approval_lock:
            if self._approvals_loaded:
                return
            today = _today()
            data = {}
            try:
                with open(self.approvals_path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict):
                    data = {str(k): str(v) for k, v in raw.items()
                            if isinstance(k, str) and isinstance(v, str)}
            except (OSError, ValueError):
                data = {}
            self._approvals = {tool: date for tool, date in data.items()
                               if date == today}
            self._approvals_loaded = True

    def _allowed_today(self, tool: str) -> bool:
        with self._approval_lock:
            return self._approvals.get(tool) == _today()

    def _has_pending_approval(self) -> bool:
        """Есть ли запрос подтверждения, на который ждём ответа пользователя."""
        with self._approval_lock:
            return bool(self._pending)

    def _remember_today(self, tool: str) -> None:
        with self._approval_lock:
            self._approvals[tool] = _today()
            snapshot = dict(self._approvals)
        self._save_approvals(snapshot)

    def _save_approvals(self, data: dict) -> None:
        """Атомарная запись кэша: временный файл рядом + os.replace."""
        tmp_name = None
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".approvals-", suffix=".tmp", dir=str(self.home))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            os.replace(tmp_name, self.approvals_path)
            tmp_name = None
        except OSError:
            return
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def forget_approvals(self) -> None:
        """Забыть все разрешения «на сегодня» (например, при выходе из аккаунта)."""
        with self._approval_lock:
            self._approvals.clear()
            self._approvals_loaded = True
        try:
            self.approvals_path.unlink()
        except OSError:
            pass

    # ---------------------------------------------------------- остановка
    def stop(self) -> None:
        """Прервать текущий ход и погасить рантайм.

        SDK не умеет отменять один ход, поэтому подход такой: ответить
        ``cancelled`` на висящие одобрения, закрыть рантайм (``close``
        разблокирует ``Session.run``) и дождаться рабочего потока. Ошибка
        транспорта при штатной остановке пользователю не показывается.
        """
        with self._stop_lock:
            with self._state_lock:
                self._stopping = True
                self._epoch += 1
                run = self._active_run
                if run is not None:
                    run.cancelled = True
                run_thread = self._run_thread
                drain_thread = self._drain_thread
                harness = self._harness
            with self._approval_lock:
                pending = list(self._pending)

            for request_id in pending:
                client = getattr(harness, "client", None)
                if client is not None:
                    self._send_approval(client, request_id, "cancelled")

            if harness is not None:
                self._close_harness(harness)

            current = threading.current_thread()
            if (run_thread is not None and run_thread is not current
                    and run_thread.is_alive()):
                run_thread.join(timeout=5.0)
            if (drain_thread is not None and drain_thread is not current
                    and drain_thread.is_alive()):
                drain_thread.join(timeout=1.0)

            with self._state_lock:
                self._harness = None
                self._sdk_session = None
                self._started = False
                self._active_run = None
                self._run_thread = None
                self._drain_thread = None
                self._running = False
                self._stopping = False

    def close(self) -> None:
        """Погасить рантайм; повторный start() снова поднимет его."""
        self.stop()

    # ----------------------------------------------------------- служебное
    def _is_stopping(self) -> bool:
        with self._state_lock:
            return self._stopping

    def _close_harness(self, harness) -> None:
        """Закрыть рантайм: SDK закрывает stdout и stdio процесса DSH."""
        _log_engine("close: закрываю рантайм DSH (stdout/stdin процесса)",
                    "close")
        try:
            harness.close()
        except Exception:  # noqa: BLE001 - закрытие не должно кидать в UI
            _log_engine("close: рантайм закрылся с ошибкой\n"
                        + traceback.format_exc(), "close")
            return


def _dsh_dir() -> Path:
    """Каталог нативного рантайма DSH по контракту упаковки.

    Порядок: ``ECOBURO_DSH_DIR`` (если задан и существует), затем
    ``{папка exe}/runtime/dsh`` для frozen-сборки PyInstaller, затем
    ``<repo>/runtime/dsh`` для запуска из исходников.
    """
    override = os.environ.get(RUNTIME_DIR_ENV, "").strip()
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_dir():
            return candidate.resolve()
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
        return base / "runtime" / DSH_SUBDIR
    return Path(__file__).resolve().parents[1] / "runtime" / DSH_SUBDIR


def _ensure_dsh_path() -> tuple[Path, bool]:
    """Добавить ``runtime/dsh`` в sys.path, если там лежит Python-SDK."""
    directory = _dsh_dir()
    package = directory / "deepseek_harness" / "__init__.py"
    if not package.is_file():
        return directory, False
    path = str(directory)
    if path not in sys.path:
        sys.path.insert(0, path)
        # В замороженном приложении каталог появляется уже после старта
        # импортера — без сброса кэша новые пакеты могут не найтись.
        try:
            import importlib
            importlib.invalidate_caches()
        except Exception:
            pass
    return directory, True


def _log_sdk_failure(text: str) -> Path | None:
    """Записать трейсбек загрузки SDK рядом с рантаймом (или в %TEMP%)."""
    return _log_engine(f"load_sdk: SDK не загрузился\n{text}", "load_sdk")


def _load_sdk() -> bool:
    """Лениво импортировать SDK (сначала из runtime/dsh, потом обычно).

    Возвращает True, если ``DeepSeekHarness`` доступен. Не кидает: отсутствие
    рантайма — штатная ситуация, о ней сообщит start() через on_error.
    """
    global DeepSeekHarness, JsonRpcError, TransportClosedError, _sdk_error
    if DeepSeekHarness is not None:
        return True
    # Патч консоли ставим до первого вызова Popen внутри SDK: импорт сам по
    # себе процесс не запускает, но так патч точно уже стоит к harness.start().
    _patch_popen_for_runtime()
    _ensure_dsh_path()
    try:
        from deepseek_harness import DeepSeekHarness as harness_cls
        from deepseek_harness.errors import (
            JsonRpcError as json_rpc_error,
            TransportClosedError as transport_closed_error,
        )
    except Exception as exc:  # noqa: BLE001 - битая нативная зависимость и пр.
        _sdk_error = f"{type(exc).__name__}: {exc}"
        _log_sdk_failure(traceback.format_exc())
        return False
    DeepSeekHarness = harness_cls
    JsonRpcError = json_rpc_error
    TransportClosedError = transport_closed_error
    return True


def _runtime_missing_error() -> tuple[str, str]:
    """Понятная ошибка, когда SDK/рантайм не найден."""
    directory = _dsh_dir()
    package = directory / "deepseek_harness" / "__init__.py"
    if package.is_file():
        reason = f" Причина: {_sdk_error}." if _sdk_error else ""
        return ("not_installed",
                f"Движок AI не установлен: не удалось загрузить runtime/dsh "
                f"({directory}).{reason} Переустановите приложение.")
    return ("not_installed",
            f"Движок AI не установлен: не найден runtime/dsh ({directory}). "
            f"Переустановите приложение.")


def _find_dsh_bin(directory: Path) -> Path | None:
    """Найти исполняемый файл настоящего рантайма DSH в ``runtime/dsh``.

    Внутри каталога лежат ДВА exe: ``bin/dsh.exe`` — pip-лаунчер, вшивший
    Python сборочной машины (у пользователя не работает), и Node SEA-рантайм
    ``deepseek_harness_runtime/runtime/deepseek-harness-sdk-runtime-win-x64.exe``.
    Берём только второй: сначала фиксированный путь, потом маску, потом общий
    поиск; ``bin/dsh.exe`` и сайдкар ripgrep (``*-rg.exe``) исключаем всегда.
    """
    if not directory.is_dir():
        return None

    if sys.platform == "win32":
        names = ("deepseek-harness-sdk-runtime-win-x64.exe",)
    elif sys.platform == "darwin":
        names = ("deepseek-harness-sdk-runtime-macos-arm64",
                 "deepseek-harness-sdk-runtime-macos-x64")
    else:
        names = ("deepseek-harness-sdk-runtime-linux-x64",
                 "deepseek-harness-sdk-runtime-linux-arm64")
    for name in names:
        fixed = directory / "deepseek_harness_runtime" / "runtime" / name
        if fixed.is_file():
            return fixed

    def is_launcher_or_sidecar(path: Path) -> bool:
        lower = path.name.lower()
        if lower == "dsh.exe" or lower == "dsh":
            return True
        if path.parent.name.lower() == "bin":
            return True
        # Рядом с exe лежит ripgrep-сайдкар (...-rg[.exe]): маска его тоже
        # ловит, поэтому отсекаем явно.
        return (lower.endswith("-rg.exe") or lower.endswith("-rg")
                or lower.endswith("-spawn-helper"))

    pattern = ("deepseek-harness-sdk-runtime-*.exe"
               if sys.platform == "win32"
               else "deepseek-harness-sdk-runtime-*")
    candidates = [p for p in directory.rglob(pattern)
                  if p.is_file() and not is_launcher_or_sidecar(p)]
    if candidates:
        return sorted(candidates)[0]

    # Запасной вариант: имя рантайма могло измениться. Любой exe, кроме
    # лаунчера и сайдкаров; отсортированный порядок делает выбор стабильным.
    candidates = [p for p in directory.rglob("*.exe")
                  if p.is_file() and not is_launcher_or_sidecar(p)]
    if candidates:
        return sorted(candidates)[0]
    return None
