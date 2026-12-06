"""Сплэш-заставка старта: проверка файлов, обновлений и сервера.

Окно 420×220 в стиле HUD (палитра и ``HudPanel`` из ``screens/ai_hud``):
без системной рамки, по центру экрана, поверх всех окон. Работает на уже
созданном корневом Tk-окне — второй интерпретатор не создаётся, ``grab_set``
не ставится, поэтому сплэш не может «заблокировать» запуск.

Сценарии:

* обычный — три строки, статусы обновляются по мере готовности, через
  1,5–2 с окно само закрывается (хаб продолжает стартовать за ним);
* быстрая проверка файлов провалилась — строка краснеет, появляются кнопки
  «Починить» (заглушка с тостом) и «Продолжить»; ``wait_for_continue()``
  держит запуск до решения пользователя.

Проверку обновлений и сервера делает хаб отдельно. Сплэш показывает их
результат, только если он уже есть (``updater.get_pending()``), иначе
оставляет «…» и закрывается — специально не ждём сеть.
"""
from __future__ import annotations

import tkinter as tk

from .. import integrity, updater
from ..version import __version__
from . import ai_hud

ROWS = (
    ("files", "ПРОВЕРКА ФАЙЛОВ"),
    ("updates", "ПРОВЕРКА ОБНОВЛЕНИЙ"),
    ("server", "ПОДКЛЮЧЕНИЕ К СЕРВЕРУ"),
)

_WIDTH = 420
_HEIGHT = 220
_AUTO_CLOSE_MS = 1800


def _plural_files(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "файл"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "файла"
    return "файлов"


def _seconds(value: float) -> str:
    """0.4 → «0,4 с» (русская запятая)."""
    return f"{value:.1f}".replace(".", ",") + " с"


class Splash:
    """Окно сплэша. Все методы — только из главного потока Tk."""

    def __init__(self, root, *, version: str | None = None,
                 updates=None, server=None, auto_close_ms: int = _AUTO_CLOSE_MS):
        self.root = root
        self._version = version or __version__
        self._closed = False
        self._continue_requested = False
        self._done_var = None
        self._jobs: list[str] = []
        self._failed: list[dict] = []
        self._buttons_visible = False
        self._auto_close_ms = max(0, int(auto_close_ms))

        self.win = tk.Toplevel(root)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.configure(bg=ai_hud.BG, bd=0)
        try:
            self.win.attributes("-topmost", True)
        except tk.TclError:
            pass

        self.toasts = None                 # создаём лениво, только для «Починить»
        self._rows: dict[str, tk.Label] = {}
        self._colors: dict[str, str] = {}
        self._build()
        self._place()
        self.win.deiconify()
        self.win.update_idletasks()
        try:
            self.win.update()
        except tk.TclError:
            pass

        self.set_status("updates", self._update_text(updates), ok=None)
        if server is not None:
            self._set_server(server)
        if updates is not None:
            self._apply_update_info(updates)

        # хаб начнёт проверку уже после сплэша — подхватываем результат,
        # если он успел появиться, пока окно открыто
        self._schedule(140, self._poll_external)
        self.finish(self._auto_close_ms)

    # ------------------------------------------------------------------ вид
    def _build(self):
        p = ai_hud.HUD
        self.panel = ai_hud.HudPanel(self.win, bg=p["bg"], border=p["border"],
                                     brackets=True)
        self.panel.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)
        content = self.panel.content

        head = tk.Frame(content, bg=p["bg"])
        head.pack(fill=tk.X, padx=18, pady=(13, 0))
        tk.Label(head, text="ECO BURO SYSTEM", bg=p["bg"], fg=p["text"],
                 font=ai_hud.font_head(10), anchor="w").pack(side=tk.LEFT)
        tk.Label(head, text="СТАРТ", bg=p["bg"], fg=p["dim"],
                 font=ai_hud.font_mono(7, True), anchor="e").pack(side=tk.RIGHT)
        tk.Frame(content, bg=p["borderHi"], height=1).pack(
            fill=tk.X, padx=18, pady=(7, 8))

        for key, label in ROWS:
            row = tk.Frame(content, bg=p["bg"])
            row.pack(fill=tk.X, padx=18, pady=1)
            tk.Label(row, text=label, bg=p["bg"], fg=p["muted"],
                     font=ai_hud.font_mono(8), anchor="w").pack(side=tk.LEFT)
            value = tk.Label(row, text="…", bg=p["bg"], fg=p["dim"],
                             font=ai_hud.font_mono(8, True), anchor="e")
            value.pack(side=tk.RIGHT)
            self._rows[key] = value

        self.detail = tk.Label(content, text="files.json · sha256",
                               bg=p["bg"], fg=p["dim"],
                               font=ai_hud.font_mono(7), anchor="w")
        self.detail.pack(fill=tk.X, padx=18, pady=(2, 0))

        self.bar = tk.Canvas(content, height=4, bg=p["border"],
                             highlightthickness=0, bd=0)
        self.bar.pack(fill=tk.X, padx=18, pady=(7, 9))
        self._fill = self.bar.create_rectangle(0, 0, 0, 4,
                                               fill=p["cyan"], outline="")

        footer = tk.Frame(content, bg=p["bg"])
        footer.pack(fill=tk.X, padx=18, pady=(0, 12))
        tk.Label(footer, text=f"v{self._version}", bg=p["bg"], fg=p["dim"],
                 font=ai_hud.font_mono(7), anchor="w").pack(side=tk.LEFT)

        self._actions = tk.Frame(footer, bg=p["bg"])
        self.repair_btn = ai_hud.HudButton(
            self._actions, 1.0, text="ПОЧИНИТЬ", command=self._on_repair,
            variant="danger", height=26, padx=10)
        self.repair_btn.pack(side=tk.LEFT)
        self.continue_btn = ai_hud.HudButton(
            self._actions, 1.0, text="ПРОДОЛЖИТЬ", command=self._on_continue,
            variant="primary", height=26, padx=10)
        self.continue_btn.pack(side=tk.LEFT, padx=(6, 0))

        self.win.bind("<Escape>", lambda _e: self._on_continue())
        self.set_progress(0.12)

    def _place(self):
        try:
            self.win.update_idletasks()
            sw = self.win.winfo_screenwidth()
            sh = self.win.winfo_screenheight()
            x = max(0, (sw - _WIDTH) // 2)
            y = max(0, (sh - _HEIGHT) // 2)
            self.win.geometry(f"{_WIDTH}x{_HEIGHT}+{x}+{y}")
        except tk.TclError:
            pass

    # --------------------------------------------------------------- статусы
    def _schedule(self, ms: int, callback):
        try:
            job = self.win.after(int(ms), callback)
        except tk.TclError:
            return None
        self._jobs.append(job)
        return job

    def _cancel(self, job):
        if job is None:
            return
        try:
            self.win.after_cancel(job)
        except (tk.TclError, ValueError):
            pass
        if job in self._jobs:
            self._jobs.remove(job)

    def set_progress(self, fraction: float):
        try:
            width = max(1, self.bar.winfo_width())
            if width <= 1:                     # окно ещё не отрисовано
                width = _WIDTH - 38
            fraction = max(0.0, min(1.0, float(fraction)))
            self.bar.coords(self._fill, 0, 0, int(width * fraction), 4)
        except (tk.TclError, ValueError):
            pass

    def set_status(self, key: str, text: str, ok: bool | None = True,
                   color: str | None = None):
        """Поставить статус строки. ``ok=None`` — нейтральный «…»."""
        label = self._rows.get(key)
        if label is None:
            return
        if color is None:
            if ok is True:
                color = ai_hud.LIME
            elif ok is False:
                color = ai_hud.RED
            else:
                color = ai_hud.DIM
        try:
            label.configure(text=text, fg=color)
        except tk.TclError:
            pass
        self._colors[key] = color

    def set_files_result(self, result: dict, elapsed: float | None = None):
        """Результат быстрой проверки: «✓ 0,4 с» или «✗ 3 файла»."""
        if not result:
            self.set_status("files", "—", ok=None)
            return
        if result.get("skipped"):
            self.set_status("files", "—", ok=None)
            return
        if result.get("ok"):
            seconds = elapsed if elapsed is not None else result.get("elapsed")
            self.set_status("files", "✓ " + _seconds(float(seconds or 0.0)),
                            ok=True)
            self.set_progress(1.0)
            return
        failed = result.get("failed") or []
        self.set_status("files", f"✗ {len(failed)} {_plural_files(len(failed))}",
                        ok=False)
        self.set_progress(1.0)
        self._failed = list(failed)

    def _update_text(self, info) -> str:
        if info is None:
            return "…"
        try:
            text = updater.startup_status_text()
        except Exception:
            text = None
        if text:
            return text
        return "…"

    def _apply_update_info(self, info):
        if not isinstance(info, dict):
            self.set_status("updates", "…", ok=None)
            return
        if info.get("available"):
            remote = info.get("remote") or "новая версия"
            self.set_status("updates", f"✓ {remote} — доступна", ok=True)
        else:
            self.set_status("updates", "✓ актуальна", ok=True)

    def _set_server(self, server):
        """``server``: True/False/строка с деталью/словарь."""
        if isinstance(server, dict):
            ok = bool(server.get("ok"))
            text = str(server.get("text") or ("✓ доступен" if ok else "✗ нет связи"))
        elif isinstance(server, str):
            ok = True
            text = server
        else:
            ok = bool(server)
            text = "✓ доступен" if ok else "✗ нет связи"
        self.set_status("server", text, ok=ok)

    def _poll_external(self):
        """Подхватить результат проверки обновлений, если хаб успел его дать."""
        if self._closed:
            return
        if self._colors.get("updates") == ai_hud.DIM:
            pending = None
            try:
                pending = updater.get_pending()
            except Exception:
                pending = None
            if pending is not None:
                self._apply_update_info(pending)
            else:
                text = None
                try:
                    text = updater.startup_status_text()
                except Exception:
                    text = None
                if text:
                    self.set_status("updates", text, ok=True)
        self._schedule(140, self._poll_external)

    # -------------------------------------------------------------- провал
    def show_failure(self, failed: list[dict]):
        """Красная строка + кнопки «Починить» / «Продолжить»."""
        self._failed = list(failed or [])
        self._cancel_auto_close()
        self.set_status("files", f"✗ {len(self._failed)} "
                                 f"{_plural_files(len(self._failed))}", ok=False)
        self.set_progress(1.0)
        try:
            self.panel.set_border(ai_hud.RED)
            self.bar.itemconfigure(self._fill, fill=ai_hud.RED)
        except tk.TclError:
            pass
        first = ""
        if self._failed:
            first = str(self._failed[0].get("path") or "")
        if first:
            try:
                self.detail.configure(text=f"первый: {first[:52]}",
                                      fg=ai_hud.mix(ai_hud.RED, ai_hud.TEXT, 0.35))
            except tk.TclError:
                pass
        if not self._buttons_visible:
            self._buttons_visible = True
            try:
                self._actions.pack(side=tk.RIGHT)
            except tk.TclError:
                pass
        self.win.lift()
        try:
            self.win.attributes("-topmost", True)
        except tk.TclError:
            pass

    def wait_for_continue(self) -> bool:
        """Блокировать запуск до «Продолжить» (только при провале)."""
        if self._closed or self._continue_requested:
            return True
        if self._done_var is None:
            self._done_var = tk.BooleanVar(master=self.win, value=False)
        if not self._continue_requested:
            try:
                self.win.wait_variable(self._done_var)
            except tk.TclError:
                pass
        self.close()
        return True

    def _on_repair(self):
        """Заглушка ремонта: настоящая докачка — шаг 10.2, пока честно говорим."""
        self._cancel_auto_close()
        try:
            integrity.log("repair requested: stub, "
                          "«скачайте обновление заново»", integrity.find_exe_dir())
        except Exception:
            pass
        try:
            if self.toasts is None:
                from ..toast import ToastManager
                self.toasts = ToastManager(self.win, ai_hud.HUD)
            self.toasts.show("Скачайте обновление заново", kind="error",
                             duration=4500)
        except Exception as exc:
            print(f"[splash] toast failed: {exc!r}")

    def _on_continue(self):
        self._continue_requested = True
        if self._done_var is not None:
            try:
                self._done_var.set(True)
            except tk.TclError:
                pass
        if self._done_var is None:
            self.close()

    # -------------------------------------------------------------- закрытие
    def _cancel_auto_close(self):
        job = getattr(self, "_auto_job", None)
        if job is not None:
            self._cancel(job)
            self._auto_job = None

    def finish(self, auto_close_ms: int | None = None):
        """Закрыть окно через ``auto_close_ms`` (по умолчанию 1,8 с)."""
        self._cancel_auto_close()
        timeout = _AUTO_CLOSE_MS if auto_close_ms is None else int(auto_close_ms)
        self._auto_job = self._schedule(max(0, timeout), self.close)

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._cancel_auto_close()
        for job in list(self._jobs):
            self._cancel(job)
        if self.toasts is not None:
            try:
                self.toasts.clear()
            except Exception:
                pass
        try:
            self.win.destroy()
        except tk.TclError:
            pass


def show_splash(root, *, version: str | None = None, updates=None,
                server=None, auto_close_ms: int = _AUTO_CLOSE_MS) -> Splash:
    """Создать сплэш на существующем root и сразу вернуть управление."""
    return Splash(root, version=version, updates=updates, server=server,
                  auto_close_ms=auto_close_ms)
