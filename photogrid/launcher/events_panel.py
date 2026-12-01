"""Раздел «Мероприятия» в общем меню.

Карточка «Новый год» ведёт на сайт «Тайного Санты» в браузере. Запуск
браузера идёт в отдельном потоке: даже если системы не нашлось, меню
продолжает отзываться, а пользователь видит понятное сообщение и адрес
для ручного перехода.

Импорт модуля не создаёт Tk-окно: он лишь подтягивает tkinter и виджеты,
корень Tk создаёт вызывающий код (меню или тест)."""
import queue
import threading
import tkinter as tk
import webbrowser

from .. import icons
from ..ui_widgets import GradientButton

SANTA_URL = "https://santa-bureau.layero.app/"

__all__ = ["EventsPanel", "SANTA_URL"]


class EventsPanel(tk.Frame):
    """on_back() вызывается при возврате в меню.

    Результат последней попытки открытия лежит в self.outcome:
    None — ещё не открывали, "opened" — браузер запущен,
    "failed" — открыть не удалось (причина в подписи self.status)."""

    def __init__(self, parent, p, on_back):
        super().__init__(parent, bg=p["surface"], highlightthickness=1,
                         highlightbackground=p["border"])
        self.p, self.on_back = p, on_back
        self.outcome = None
        self._running = False
        self._closed = False
        self._q = queue.Queue()
        self._job = None
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._build()

    def _build(self):
        p = self.p

        head = tk.Frame(self, bg=p["surface"])
        head.pack(fill=tk.X, padx=30, pady=(24, 6))
        ic = tk.Canvas(head, width=56, height=56, bg=p["surface"], highlightthickness=0)
        ic.pack(side=tk.LEFT)
        icons.draw_neon(ic, "megaphone", 28, 28, size=30, color=icons.NEON["pink"])
        box = tk.Frame(head, bg=p["surface"])
        box.pack(side=tk.LEFT, padx=(8, 0))
        tk.Label(box, text="Мероприятия", bg=p["surface"], fg=p["text"],
                 font=("Segoe UI", 19, "bold")).pack(anchor="w")
        tk.Label(box, text="События и спецпроекты бюро", bg=p["surface"],
                 fg=p["text_dim"], font=("Segoe UI", 10)).pack(anchor="w")

        body = tk.Frame(self, bg=p["surface"])
        body.pack(fill=tk.X, padx=32, pady=(10, 0))

        card = tk.Frame(body, bg=p["surface_alt"], highlightthickness=1,
                        highlightbackground=p["border"])
        card.pack(fill=tk.X)

        row = tk.Frame(card, bg=p["surface_alt"])
        row.pack(fill=tk.X, padx=16, pady=(14, 0))
        cic = tk.Canvas(row, width=48, height=48, bg=p["surface_alt"],
                        highlightthickness=0)
        cic.pack(side=tk.LEFT)
        icons.draw_neon(cic, "wand", 24, 24, size=26, color=icons.NEON["pink"])
        cbox = tk.Frame(row, bg=p["surface_alt"])
        cbox.pack(side=tk.LEFT, padx=(6, 0))
        tk.Label(cbox, text="Новый год", bg=p["surface_alt"], fg=p["text"],
                 font=("Segoe UI", 17, "bold")).pack(anchor="w")
        tk.Label(cbox, text="Тайный Санта · секретный обмен подарками",
                 bg=p["surface_alt"], fg=p["text_dim"],
                 font=("Segoe UI", 10)).pack(anchor="w")

        tk.Label(card, text=("Регистрация по фамилии и имени, жеребьёвка и конверт "
                             "с пожеланиями. Последний проект бюро — «Тайный Санта»."),
                 bg=p["surface_alt"], fg=p["text_dim"], font=("Segoe UI", 10),
                 anchor="w", justify="left", wraplength=520).pack(
                     fill=tk.X, padx=16, pady=(10, 0))

        crow = tk.Frame(card, bg=p["surface_alt"])
        crow.pack(fill=tk.X, padx=16, pady=(14, 14))
        self.btn_open = GradientButton(crow, p, text="Открыть", icon="apps", height=40,
                                       command=self.open)
        self.btn_open.pack(side=tk.LEFT)
        tk.Label(crow, text="откроется в браузере", bg=p["surface_alt"],
                 fg=p["text_faint"], font=("Segoe UI", 9)).pack(side=tk.LEFT, padx=(12, 0))

        self.status = tk.Label(self, text="", bg=p["surface"], fg=p["text_dim"],
                               font=("Segoe UI", 9), anchor="w", justify="left",
                               wraplength=540, height=2)
        self.status.pack(fill=tk.X, padx=32, pady=(10, 0))

        actions = tk.Frame(self, bg=p["surface"])
        actions.pack(fill=tk.X, padx=32, pady=(6, 22), side=tk.BOTTOM)
        self.btn_back = tk.Button(actions, text="Назад в меню", command=self._back,
                                  bd=0, relief="flat", cursor="hand2", bg=p["surface_alt"],
                                  fg=p["text"], activebackground=p["surface_hi"],
                                  activeforeground=p["text"], font=("Segoe UI", 10),
                                  padx=16, pady=9, highlightthickness=0, takefocus=0)
        self.btn_back.pack(side=tk.LEFT)

    def start(self):
        """Подготовить панель к показу (меню вызывает её после размещения)."""
        self._closed = False
        self._running = False
        self.outcome = None
        self._set_status("", self.p["text_dim"])
        try:
            self.btn_open.focus_set()
        except tk.TclError:
            pass

    def open(self):
        """Открыть сайт Санты, не блокируя интерфейс."""
        if self._closed or self._running:
            return
        self._running = True
        self.outcome = None
        self._set_status("Открываем сайт в браузере…", self.p["text_dim"])
        threading.Thread(target=self._open_browser, daemon=True,
                         name="events-open").start()
        self._poll()

    def _open_browser(self):
        """Работает в фоновом потоке: браузер может запускаться секундами."""
        try:
            opened = webbrowser.open(SANTA_URL)
        except Exception as e:                  # падать из-за браузера нельзя
            self._q.put(("failed", f"Не удалось открыть браузер ({type(e).__name__}). "
                                   f"Откройте адрес вручную: {SANTA_URL}"))
            return
        if opened:
            self._q.put(("opened", "Сайт «Тайный Санта» открыт в браузере."))
        else:
            self._q.put(("failed", "Браузер не открылся. "
                                   "Откройте адрес вручную: " + SANTA_URL))

    def _poll(self):
        """Ждём результат потока на главном потоке Tk (безопасно для виджетов)."""
        if self._closed:
            return
        try:
            kind, text = self._q.get_nowait()
        except queue.Empty:
            self._job = self.after(60, self._poll)
            return
        self._job = None
        self._running = False
        self.outcome = kind
        self._set_status(text, icons.NEON["lime"] if kind == "opened"
                         else icons.NEON["red"])

    def _set_status(self, text, color):
        try:
            self.status.configure(text=text, fg=color)
        except tk.TclError:
            pass

    def _back(self):
        if self.on_back is not None:
            self.on_back()

    def _on_destroy(self, event):
        if event.widget is self:
            self._closed = True
            if self._job is not None:
                try:
                    self.after_cancel(self._job)
                except Exception:
                    pass
                self._job = None
