"""UI для системы обновлений — окно с прогрессом."""
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from .. import branding
from .. import fx
from .. import updater
from ..version import __version__


ACCENT = "#7c5cff"


def register(app):
    _ensure_defaults(app)
    app.add_menu_item("Справка", "Проверить обновления…", lambda: _check(app))
    app.plugin_flags["updater_ui"] = True


def _ensure_defaults(app):
    u = app.config.data.setdefault("updates", {})
    u["manifest_url"] = updater.DEFAULT_MANIFEST_URL
    u.setdefault("auto_check", True)
    u.setdefault("auto_install_plugins", True)


# ---------- Проверка ----------
def _check(app, silent=False):
    def done(info, err):
        if err == "url_not_configured":
            if not silent:
                messagebox.showinfo(
                    f"Обновления — {branding.APP_NAME}",
                    "URL манифеста обновлений не настроен."
                )
            return
        if err:
            if not silent:
                messagebox.showerror(
                    f"Обновления — {branding.APP_NAME}",
                    f"Не удалось проверить обновления:\n{err}"
                )
            app.set_status("Ошибка проверки обновлений")
            return
        _show_result(app, info, silent)

    updater.perform_check(app, silent=silent, on_done=done)


def _show_result(app, info, silent):
    if not info["available"]:
        app.set_status(f"Обновлений нет (версия {info['current']})")
        if not silent:
            messagebox.showinfo(
                f"Обновления — {branding.APP_NAME}",
                f"У вас последняя версия: {info['current']}"
            )
        return

    app.set_status(f"Доступна новая версия {info['remote']}")
    if not silent:
        _UpdateDialog(app, info)


def open_update_dialog(app):
    """Публичная точка входа — для значка обновления в рельсе."""
    info = updater.get_pending()
    if info:
        _UpdateDialog(app, info)
    else:
        _check(app, silent=False)


# =====================================================================
#  Диалог обновления
# =====================================================================
class _UpdateDialog:
    """Окно обновления.

    Всё, что касается Tk (статус, прогресс, кнопки, закрытие окон), делается
    только в главном потоке. Фоновый поток кладёт события в
    ``self._events``, а главный забирает их по таймеру
    ``root.after(POLL_MS, self._drain)``. Прямые вызовы ``config``/``after``
    из воркера запрещены: в меню главный поток ждёт в ``wait_variable`` (а не
    в ``mainloop``), и любой ``after()`` из чужого потока падает с
    ``RuntimeError: main thread is not in main loop``. Именно из-за этого
    «Обновить сейчас» навсегда оставляло окно с выключенной кнопкой и grab,
    а установщик ждал закрытия приложения.
    """

    POLL_MS = 50                 # как часто главный поток разбирает очередь
    DOWNLOAD_TIMEOUT = 300.0     # 5 минут: дольше — понятная ошибка, а не вечное ожидание
    EXIT_DELAY_MS = 800          # 0,3–1 с: Inno успевает стартовать до выхода

    def __init__(self, app, info):
        self.app = app
        self.info = info
        self.p = app.palette
        self._installing = False
        self._alive = True
        # Быстрый путь выбирается один раз: патч — только если манифест
        # подтверждает совпадение from_version с текущей версией.
        self._mode = updater.update_method(info)
        # события воркера -> (вид, номер запуска, данные); читает только main
        self._events = queue.Queue()
        self._run_id = 0
        self._deadline = 0.0
        self._cancel = threading.Event()
        self._drain_job = None

        self.top = fx.toplevel(app.root)
        self.top.title(f"Обновление — {branding.APP_NAME}")
        self.top.configure(bg=self.p["surface"])
        self.top.geometry("680x740")
        self.top.minsize(620, 620)
        self.top.resizable(True, True)
        self.top.transient(app.root)
        self.top.protocol("WM_DELETE_WINDOW", self._on_close_request)

        try:
            self._build_ui()
        except Exception as e:
            import traceback
            traceback.print_exc()
            messagebox.showerror("Ошибка",
                                 f"Не удалось построить окно обновления:\n{e}")
            self.top.destroy()
            self._alive = False
            return

        # Grab — в самом конце, когда всё построено
        try:
            self.top.update_idletasks()
            self.top.grab_set()
            self.top.lift()
            self.top.focus_force()
        except Exception:
            pass

        # очередь событий разбирает главный поток
        self._schedule_drain()

    # -----------------------------------------------------------------
    #  Построение
    # -----------------------------------------------------------------
    def _build_ui(self):
        p = self.p

        # ---- 1. HEADER ----
        head = tk.Frame(self.top, bg=p["surface"])
        head.pack(fill=tk.X, padx=24, pady=(20, 6), side=tk.TOP)

        icon = tk.Canvas(head, width=54, height=54,
                         bg=p["surface"], highlightthickness=0)
        icon.pack(side=tk.LEFT, padx=(0, 14))
        icon.create_oval(2, 2, 52, 52, fill=ACCENT, outline="")
        icon.create_text(27, 27, text="↑", fill="#ffffff",
                         font=("Segoe UI", 22, "bold"))

        texts = tk.Frame(head, bg=p["surface"])
        texts.pack(side=tk.LEFT, fill=tk.X, expand=True)

        tk.Label(texts, text=f"{branding.APP_NAME}: доступно обновление",
                 bg=p["surface"], fg=p["text"],
                 font=("Segoe UI", 15, "bold"),
                 anchor="w").pack(fill=tk.X)
        tk.Label(texts,
                 text=f"Версия {self.info['remote']}  ·  "
                      f"дата выхода: {self.info.get('release_date') or '—'}",
                 bg=p["surface"], fg=p["text_dim"],
                 font=("Segoe UI", 10), anchor="w").pack(fill=tk.X)

        # ---- 2. ЧИПЫ ВЕРСИЙ ----
        chips = tk.Frame(self.top, bg=p["surface"])
        chips.pack(fill=tk.X, padx=24, pady=(10, 4), side=tk.TOP)

        self._chip(chips, "Сейчас", self.info["current"], muted=True)
        tk.Label(chips, text="→", bg=p["surface"], fg=p["text_dim"],
                 font=("Segoe UI", 16, "bold")).pack(side=tk.LEFT, padx=14)
        self._chip(chips, "Новая", self.info["remote"], muted=False)

        # ---- 2b. ПОДСКАЗКА О БЫСТРОМ ОБНОВЛЕНИИ ----
        if self._mode == "patch":
            size = updater.format_size((self.info.get("patch") or {}).get("size"))
            tk.Label(
                self.top,
                text=f"Быстрое обновление: {size} вместо установщика (~121 МБ)",
                bg=p["surface"], fg=p["text_dim"],
                font=("Segoe UI", 9), anchor="w",
            ).pack(fill=tk.X, padx=24, pady=(4, 0), side=tk.TOP)

        # ---- 3. FOOTER (прижат к низу, ПОСТРОЕН ДО NOTES) ----
        self._build_footer()

        # ---- 4. BODY (растягивается между шапкой и футером) ----
        self._build_body()

    # -----------------------------------------------------------------
    def _build_footer(self):
        p = self.p

        # Внешний фрейм прижат к низу окна
        wrap = tk.Frame(self.top, bg=p["surface"])
        wrap.pack(side=tk.BOTTOM, fill=tk.X)

        # Разделитель сверху
        tk.Frame(wrap, bg=p["border_soft"], height=1).pack(fill=tk.X)

        footer = tk.Frame(wrap, bg=p["surface"])
        footer.pack(fill=tk.X, padx=24, pady=16)

        # Правая группа — основные действия
        right = tk.Frame(footer, bg=p["surface"])
        right.pack(side=tk.RIGHT)

        if self._mode == "patch":
            size = updater.format_size((self.info.get("patch") or {}).get("size"))
            install_text = f"Быстрое обновление ({size})"
        else:
            install_text = "Обновить сейчас"

        self.install_btn = ttk.Button(right, text=install_text,
                                      style="Accent.TButton",
                                      command=self._install)
        self.install_btn.pack(side=tk.RIGHT)

        # Полный путь остаётся доступен всегда: если патч почему-то не
        # встанет, пользователь может скачать установщик как раньше.
        self.full_btn = None
        if self._mode == "patch":
            self.full_btn = ttk.Button(
                right, text="Полное обновление (установщик)",
                command=self._install_full)
            self.full_btn.pack(side=tk.RIGHT, padx=(0, 10))

        self.later_btn = ttk.Button(right, text="Позже",
                                    command=self._on_later_click)
        self.later_btn.pack(side=tk.RIGHT, padx=(0, 10))

        # Левая группа — ссылка
        homepage = self.info.get("homepage") or branding.APP_HOMEPAGE
        if homepage:
            ttk.Button(footer, text="Открыть страницу проекта",
                       command=lambda: _open_url(homepage)
                       ).pack(side=tk.LEFT)

    # -----------------------------------------------------------------
    def _build_body(self):
        """Notes + прогресс + статус — в центре, растягивается."""
        p = self.p

        body = tk.Frame(self.top, bg=p["surface"])
        body.pack(side=tk.TOP, fill=tk.BOTH, expand=True,
                  padx=24, pady=(16, 8))

        # ---- Заголовок notes ----
        tk.Label(body, text="Что нового",
                 bg=p["surface"], fg=p["text"],
                 font=("Segoe UI", 11, "bold"),
                 anchor="w").pack(fill=tk.X, pady=(0, 6), side=tk.TOP)

        # ---- Прогресс (фиксирован внизу body) ----
        prog_wrap = tk.Frame(body, bg=p["surface"])
        prog_wrap.pack(side=tk.BOTTOM, fill=tk.X, pady=(14, 4))

        self.progress = ttk.Progressbar(
            prog_wrap, mode="determinate",
            style="Update.Horizontal.TProgressbar")
        self.progress.pack(fill=tk.X)

        try:
            style = ttk.Style()
            style.configure("Update.Horizontal.TProgressbar",
                            troughcolor=p["surface_alt"],
                            background=ACCENT,
                            bordercolor=p["surface_alt"],
                            lightcolor=ACCENT,
                            darkcolor=ACCENT)
        except Exception:
            pass

        self.status = tk.Label(body, text="", bg=p["surface"],
                               fg=p["text_dim"], font=("Segoe UI", 9),
                               anchor="w")
        self.status.pack(side=tk.BOTTOM, fill=tk.X, pady=(0, 2))

        if not updater.is_frozen():
            self.status.config(
                text="Запущено из исходников: будет обновлён только manifest.")

        # ---- Notes (заполняет оставшееся место) ----
        notes_wrap = tk.Frame(body, bg=p["surface_alt"], bd=0)
        notes_wrap.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        scroll = tk.Scrollbar(notes_wrap, orient="vertical")
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.notes_text = tk.Text(
            notes_wrap,
            wrap="word", bd=0,
            bg=p["surface_alt"], fg=p["text"],
            font=("Segoe UI", 10),
            padx=14, pady=12,
            highlightthickness=0,
            yscrollcommand=scroll.set,
        )
        self.notes_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.config(command=self.notes_text.yview)

        self.notes_text.insert("1.0",
                               self.info.get("notes") or "Обновление без описания.")
        self.notes_text.config(state="disabled")

    # -----------------------------------------------------------------
    def _chip(self, parent, label, version, muted):
        p = self.p
        box = tk.Frame(parent, bg=p["surface_alt"])
        box.pack(side=tk.LEFT)

        # NB: у самого виджета pady — одно число; кортеж (a, b) допустим только
        # в pack()/grid(). Раньше здесь был pady=(6, 0) в конструкторе Label →
        # TclError "bad screen distance", и окно обновления не открывалось.
        tk.Label(box, text=label, bg=p["surface_alt"], fg=p["text_dim"],
                 font=("Segoe UI", 8), padx=12, anchor="w"
                 ).pack(fill=tk.X, pady=(6, 0))

        tk.Label(box, text=version, bg=p["surface_alt"],
                 fg=p["text_dim"] if muted else ACCENT,
                 font=("Segoe UI", 13, "bold"), padx=12, anchor="w"
                 ).pack(fill=tk.X, pady=(0, 6))

    # -----------------------------------------------------------------
    #  Очередь событий «воркер → главный поток»
    # -----------------------------------------------------------------
    def _post(self, run_id, kind, payload=None):
        """Единственный потокобезопасный канал из фонового потока в UI.

        Здесь нельзя трогать Tk (даже ``after``): очередь потокобезопасна,
        а разбирает её главный поток в ``_drain``.
        """
        self._events.put((kind, run_id, payload))

    def _schedule_drain(self):
        try:
            self._drain_job = self.app.root.after(self.POLL_MS, self._drain)
        except (tk.TclError, RuntimeError):
            self._drain_job = None
            self._alive = False

    def _drain(self):
        """Главный поток: выполняет накопленные события и следит за таймаутом."""
        self._drain_job = None
        if not self._alive:
            return
        try:
            if not self.top.winfo_exists():
                self._alive = False
                return
        except tk.TclError:
            self._alive = False
            return
        try:
            while True:
                kind, run_id, payload = self._events.get_nowait()
                # события «отменённого» запуска (таймаут/повторное нажатие)
                # уже не должны менять окно
                if run_id is not None and run_id != self._run_id:
                    continue
                self._handle(kind, payload)
                if not self._alive:
                    return
        except queue.Empty:
            pass
        self._check_timeout()
        if self._alive:
            self._schedule_drain()

    def _handle(self, kind, payload):
        try:
            if kind == "status":
                self._set_status(str(payload))
            elif kind == "progress":
                pct, text = payload
                self._set_progress(pct, text)
            elif kind == "error":
                self._fail(payload)
            elif kind == "cancelled":
                self._on_cancelled()
            elif kind == "launched":
                self._on_installer_launched(patch=(payload == "patch"))
            elif kind == "manual":
                self._on_manual_update()
        except tk.TclError:
            self._alive = False

    def _set_status(self, text):
        """Статус. Только главный поток."""
        self.status.config(text=str(text))

    def _set_progress(self, pct, text=None):
        """Прогресс (0–100) и, если задан, текст статуса. Только главный поток."""
        try:
            self.progress["value"] = max(0, min(100, int(pct or 0)))
        except (tk.TclError, ValueError):
            pass
        if text is not None:
            self._set_status(text)

    # -----------------------------------------------------------------
    #  Ошибки и завершение
    # -----------------------------------------------------------------
    def _fail(self, message):
        """Понятная ошибка в статусе + кнопки снова активны."""
        self._installing = False
        self._deadline = 0.0
        self._cancel.set()                 # опоздавший воркер не запустит установщик
        self._set_status(f"Ошибка: {message}")
        self._set_buttons_idle()

    def _on_cancelled(self):
        """Пользователь отменил скачивание — окно остаётся открытым."""
        self._installing = False
        self._deadline = 0.0
        self._set_progress(0, "Обновление отменено")
        self._set_buttons_idle()

    def _set_buttons_idle(self):
        """Вернуть кнопки в исходное состояние (без исключений при destroy)."""
        try:
            self.install_btn.config(state="normal")
            if self.full_btn is not None:
                self.full_btn.config(state="normal")
            self.later_btn.config(text="Позже", state="normal")
        except tk.TclError:
            pass

    def _check_timeout(self):
        """Страховка от вечного ожидания: загрузка/установка дольше 5 минут."""
        if not self._installing or not self._deadline:
            return
        if time.monotonic() < self._deadline:
            return
        # номер запуска меняем до _fail: события старого потока уже не применяем
        self._run_id += 1
        self._fail("превышено время ожидания (5 минут). "
                   "Проверьте соединение и попробуйте снова")

    def _on_installer_launched(self, patch=False):
        """Установщик/helper стартовал: закрываем приложение из главного потока."""
        self._deadline = 0.0
        self._set_progress(100)
        if patch:
            self._set_status(
                "Обновление запущено. Приложение закроется, файлы заменятся "
                "и программа перезапустится автоматически…")
        else:
            self._set_status("Установщик запущен. Приложение закроется автоматически…")
        try:
            self.app.root.after(self.EXIT_DELAY_MS, self._request_app_exit)
        except tk.TclError:
            self._request_app_exit()

    def _on_manual_update(self):
        """Сборка из исходников: установщик не запускаем, окно закрываем само."""
        self._deadline = 0.0
        self._set_progress(100)
        self._set_status("Готово. Перезапустите приложение вручную.")
        try:
            self.top.after(1500, self._close_dialog)
        except tk.TclError:
            self._close_dialog()

    def _request_app_exit(self):
        """Главный поток: снять grab, закрыть диалог, попросить приложение выйти.

        Выход — через ``request_exit_for_update()``: у App он снимает grab,
        останавливает mainloop и уничтожает корень; у лёгкого хоста меню —
        будит ``HubScreen.run()``, а корень закрывает app.py. ``app.on_close``
        напрямую не зовём — у хоста меню его может не быть (именно так раньше
        и терялся выход).
        """
        self._close_dialog()
        request = getattr(self.app, "request_exit_for_update", None)
        if callable(request):
            try:
                request()
                return
            except Exception as exc:       # noqa: BLE001 — диалог уже закрыт
                print(f"[update] не удалось закрыть приложение: {exc!r}")
        # запасной путь для старого хоста без request_exit_for_update
        root = getattr(self.app, "root", None)
        if root is None:
            return
        try:
            holder = root.grab_current()
            if holder is not None:
                holder.grab_release()
        except tk.TclError:
            pass
        on_close = getattr(self.app, "on_close", None)
        if callable(on_close):
            try:
                on_close()
                return
            except tk.TclError:
                pass
        try:
            root.quit()
        except tk.TclError:
            pass
        try:
            root.destroy()
        except tk.TclError:
            pass

    def _close_dialog(self):
        """Закрывает окно и снимает с него grab (идемпотентно)."""
        self._alive = False
        if self._drain_job is not None:
            try:
                self.app.root.after_cancel(self._drain_job)
            except (tk.TclError, ValueError, AttributeError):
                pass
            self._drain_job = None
        try:
            holder = self.app.root.grab_current()
            if holder is not None:
                holder.grab_release()
        except tk.TclError:
            pass
        try:
            self.top.destroy()
        except tk.TclError:
            pass

    def _on_close_request(self):
        if self._installing:
            return
        self._close_dialog()

    # -----------------------------------------------------------------
    #  Установка
    # -----------------------------------------------------------------
    def _install(self, mode=None):
        """«Обновить сейчас»: блокируем кнопки и уходим в фоновый поток.

        ``mode`` — ``"patch"`` (быстрое) или ``"installer"`` (полное).
        Без аргумента используется путь, выбранный при открытии окна: Tk
        вызывает команду кнопки без параметров.
        """
        if self._installing or not self._alive:
            return
        if mode:
            self._mode = mode
        self._installing = True
        self._cancel.clear()
        self._run_id += 1
        self._deadline = time.monotonic() + self.DOWNLOAD_TIMEOUT
        try:
            self.install_btn.config(state="disabled")
            if self.full_btn is not None:
                self.full_btn.config(state="disabled")
            # На время загрузки «Позже» превращается в «Отмена».
            self.later_btn.config(text="Отмена", state="normal")
        except tk.TclError:
            pass
        self._set_progress(0, "Подготовка…")
        threading.Thread(target=self._run, args=(self._run_id,),
                         name="update-install", daemon=True).start()

    def _install_full(self):
        """Явно выбрать полный установщик, даже если доступен патч."""
        self._install("installer")

    def _on_later_click(self):
        """Кнопка «Позже» во время загрузки работает как «Отмена»."""
        if self._installing:
            self._cancel_install()
            return
        self._close_dialog()

    def _cancel_install(self):
        """Попросить воркер остановиться; окно закроется после его ответа."""
        if not self._installing:
            return
        self._cancel.set()
        self._set_status("Отмена…")
        try:
            self.later_btn.config(state="disabled")
        except tk.TclError:
            pass

    def _run(self, run_id):
        """Фоновый поток: сеть, sha256, запуск установщика. Tk не трогает."""
        info = self.info
        try:
            if run_id != self._run_id:
                return
            plugins = info.get("plugins") or []
            try:
                auto_plugins = bool(
                    self.app.config.data.get("updates", {}).get(
                        "auto_install_plugins", True))
            except Exception:
                auto_plugins = False
            if plugins and auto_plugins:
                self._post(run_id, "status", "Обновление плагинов…")
                reports = updater.apply_plugin_updates(
                    plugins,
                    progress_cb=lambda got, total: self._post_progress(
                        run_id, got, total))
                ok = sum(1 for r in reports if r["ok"])
                self._post(run_id, "status",
                           f"Плагины обновлены: {ok}/{len(reports)}")

            # Дельта-путь: только изменившиеся файлы (обычно единицы МБ),
            # затем helper сам заменит их после нашего выхода. Ссылка на
            # установщик для него не нужна — только патч из манифеста.
            if (updater.is_frozen() and self._mode == "patch"
                    and info.get("patch_available")):
                self._run_patch(run_id)
                return

            if updater.is_frozen() and info.get("download_url"):
                import tempfile
                from pathlib import Path

                tmp_dir = Path(tempfile.gettempdir())
                # имя своё у каждого запуска: после таймаута старый поток
                # может ещё дописывать файл, а пользователь уже нажал снова
                setup_name = (f"{branding.APP_NAME}-Setup-"
                              f"{info['remote']}-{run_id}.exe")
                tmp_setup = tmp_dir / setup_name

                self._post(run_id, "status", "Подключение к серверу…")
                self._download_with_ui(run_id, info["download_url"], tmp_setup)
                if self._stop_if_cancelled(run_id):
                    return

                if info.get("sha256"):
                    self._post(run_id, "status", "Проверка целостности…")
                    if not updater.verify_sha256(tmp_setup, info["sha256"]):
                        raise ValueError("sha256 не совпадает — файл повреждён")
                if self._stop_if_cancelled(run_id):
                    return

                self._post(run_id, "status", "Запуск установщика…")
                time.sleep(0.3)        # окно успевает перерисовать статус
                if self._stop_if_cancelled(run_id):
                    return
                # отдельный процесс: не блокирует поток и переживёт наш выход
                updater.launch_installer(tmp_setup)
                self._post(run_id, "launched", None)
                return

            # не frozen (или нет download_url): установщик не запускаем
            self._post(run_id, "manual", None)
        except updater.DownloadCancelled:
            self._post(run_id, "cancelled", None)
        except Exception as e:         # noqa: BLE001 — ошибка видна в статусе
            self._post(run_id, "error", str(e) or e.__class__.__name__)

    def _run_patch(self, run_id):
        """Фоновый поток: скачать патч, проверить sha256, запустить helper.

        Применение файлов выполняет не этот процесс: helper ждёт наш pid и
        меняет файлы после выхода приложения (на живом процессе Windows их
        не заменить).
        """
        info = self.info
        patch = info.get("patch") or {}
        self._post(run_id, "status", "Скачивание быстрого обновления…")
        dest = updater.patch_zip_path(info["remote"])
        updater.download_patch(
            info,
            progress_cb=self._progress_cb(run_id),
            cancel_cb=self._cancel.is_set,
            dest=dest,
        )
        if self._stop_if_cancelled(run_id):
            return
        self._post(run_id, "status", "Запуск установки обновления…")
        time.sleep(0.3)
        if self._stop_if_cancelled(run_id):
            return
        if not updater.launch_patch_helper(
                dest, str(info.get("remote") or ""),
                sha256=str(patch.get("sha256") or "")):
            raise RuntimeError(
                "не удалось запустить помощник обновления — "
                "попробуйте полное обновление установщиком")
        self._post(run_id, "launched", "patch")

    def _cancelled(self, run_id):
        """Отменён ли запуск (таймаут или повторное нажатие «Обновить»)."""
        return self._cancel.is_set() or run_id != self._run_id

    def _stop_if_cancelled(self, run_id) -> bool:
        """Если загрузку отменили — сообщить UI и остановить воркер.

        Проверка нужна после каждого сетевого шага: «Отмена» может прийти
        ровно между завершением скачивания и запуском helper'а.
        """
        if not self._cancelled(run_id):
            return False
        self._post(run_id, "cancelled", None)
        return True

    def _download_with_ui(self, run_id, url, dest):
        """Скачивание с прогрессом; сам прогресс уходит только в очередь."""
        from pathlib import Path
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)

        updater.download_file(url, dest, progress_cb=self._progress_cb(run_id))
        self._post(run_id, "progress", (100, "Загрузка завершена"))

    def _progress_cb(self, run_id):
        """Функция прогресса для любого скачивания (общая для патча/установщика)."""
        start = time.monotonic()
        last_update = [0.0]

        def progress(got, total):
            now = time.monotonic()
            if now - last_update[0] < 0.1:
                return
            last_update[0] = now

            elapsed = now - start
            speed = got / elapsed if elapsed > 0 else 0

            if total:
                pct = int(got / total * 100)
                text = (f"{pct}%  ·  {got / 1048576:.1f} МБ / "
                        f"{total / 1048576:.1f} МБ  ·  {speed / 1048576:.1f} МБ/с")
            else:
                pct = 0
                text = f"{got / 1048576:.1f} МБ  ·  {speed / 1048576:.1f} МБ/с"

            self._post(run_id, "progress", (pct, text))

        return progress

    def _post_progress(self, run_id, got, total):
        """Прогресс обновления плагинов (вызывается из фонового потока)."""
        if not total:
            return
        pct = int(got / total * 100)
        self._post(run_id, "progress", (pct, None))


def _open_url(url):
    import webbrowser
    webbrowser.open(url)
