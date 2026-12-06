"""Окна «О программе» и «Горячие клавиши» в фирменном стиле."""
import os
import platform
import sys
import tempfile
import time
import tkinter as tk
import webbrowser
import zipfile
from datetime import datetime
from pathlib import Path

from .. import branding, fx, icons, integrity, legal, updater
from ..ui_widgets import LogoMark, _blend_hex
from . import ai_hud, hud_pages

# (группа, [(сочетание, описание)])
HOTKEYS = (
    ("Файл", (
        ("Ctrl+O", "Выбрать фото"),
        ("Ctrl+S", "Сохранить коллаж"),
        ("Ctrl+Shift+S", "Сохранить как…"),
        ("Ctrl+Shift+C", "Копировать в буфер"),
        ("Ctrl+V", "Вставить фото из буфера"),
    )),
    ("Правка", (
        ("Ctrl+Z", "Отменить"),
        ("Ctrl+Y", "Повторить"),
        ("Ctrl+Shift+Z", "Повторить (как Ctrl+Y)"),
        ("Ctrl+A", "Отметить все фото"),
        ("Delete", "Убрать отмеченные (или выбранное) фото"),
        ("Esc", "Снять отметки и выделение"),
        ("Ctrl+E", "Редактор фото для выбранного слота"),
    )),
    ("Вид", (
        ("F5", "Обновить предпросмотр"),
        ("Ctrl+,", "Настройки"),
    )),
    ("Мышь", (
        ("Клик", "Выбрать слот · по пустому — добавить файл"),
        ("Два клика", "Поменять два фото местами"),
        ("Ctrl/Shift+клик", "Отметить для удаления"),
        ("Двойной клик", "Заменить фото"),
        ("ПКМ", "Меню слота"),
    )),
)


def _fit(top, app, w, min_h=0):
    """Высота окна — по содержимому, окно по центру главного."""
    top.update_idletasks()
    h = max(min_h, top.winfo_reqheight())
    app.root.update_idletasks()
    rx, ry = app.root.winfo_rootx(), app.root.winfo_rooty()
    rw, rh = app.root.winfo_width(), app.root.winfo_height()
    x = max(0, rx + (rw - w) // 2)
    y = max(0, ry + (rh - h) // 3)
    top.geometry(f"{w}x{h}+{x}+{y}")


def _shell(app, title, w, h):
    p = app.palette
    top = tk.Toplevel(app.root)
    top.title(title)
    top.configure(bg=p["bg"])
    top.transient(app.root)
    top.resizable(False, False)
    top.bind("<Escape>", lambda e: top.destroy())
    wrap = tk.Frame(top, bg=p["surface"], highlightthickness=1,
                    highlightbackground=p["border"])
    wrap.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
    return top, wrap


def _changelog_latest():
    """Последний блок CHANGELOG.md (если файл есть рядом с программой)."""
    here = Path(__file__).resolve()
    for base in (here.parents[2], here.parents[1], Path.cwd()):
        f = base / "CHANGELOG.md"
        if f.exists():
            try:
                text = f.read_text(encoding="utf-8")
            except Exception:
                return []
            blocks = [b for b in text.split("\n## ") if b.strip()]
            if not blocks:
                return []
            lines = [ln[2:].strip() for ln in blocks[0].splitlines()[1:]
                     if ln.startswith("- ")]
            short = []
            for ln in lines[:4]:                 # в окне — только суть
                ln = ln.split(". ")[0]
                short.append(ln if len(ln) <= 92 else ln[:89].rstrip(" ,;:—-") + "…")
            return short
    return []


def show_about(app):
    p = app.palette
    from ..version import __release_date__, __version__
    top, wrap = _shell(app, f"О программе — {branding.APP_NAME}", 560, 600)

    hero = tk.Frame(wrap, bg=p["surface"])
    hero.pack(pady=(26, 4))
    LogoMark(hero, {**p, "bg": p["surface"]}, size=84).pack()
    tk.Label(hero, text=branding.APP_NAME, bg=p["surface"], fg=p["text"],
             font=("Segoe UI", 22, "bold")).pack(pady=(6, 0))
    tk.Label(hero, text=f"версия {__version__} · {__release_date__}",
             bg=p["surface"], fg=p["text_dim"], font=("Segoe UI", 10)).pack()
    tk.Label(hero, text=branding.APP_TAGLINE,
             bg=p["surface"], fg=p["accent_hi"],
             font=("Segoe UI", 10, "bold")).pack(pady=(8, 0))

    news = _changelog_latest()
    if news:
        tk.Label(wrap, text="ЧТО НОВОГО", bg=p["surface"], fg=p["text_faint"],
                 font=("Segoe UI", 8, "bold"), anchor="w"
                 ).pack(fill=tk.X, padx=30, pady=(18, 4))
        card = tk.Frame(wrap, bg=p["surface_alt"])
        card.pack(fill=tk.X, padx=28)
        for line in news:
            tk.Label(card, text="•  " + line, bg=p["surface_alt"], fg=p["text"],
                     font=("Segoe UI", 9), anchor="w", justify="left",
                     wraplength=440).pack(fill=tk.X, padx=14, pady=3)
        tk.Frame(card, bg=p["surface_alt"], height=4).pack()

    plugins = [k for k in app.plugin_flags]
    if plugins:
        tk.Label(wrap, text=f"ПЛАГИНЫ  ·  {len(plugins)}", bg=p["surface"],
                 fg=p["text_faint"], font=("Segoe UI", 8, "bold"), anchor="w"
                 ).pack(fill=tk.X, padx=30, pady=(16, 4))
        chips = tk.Frame(wrap, bg=p["surface"])
        chips.pack(fill=tk.X, padx=28)
        for i, name in enumerate(plugins):
            tk.Label(chips, text=name.replace("_", " "),
                     bg=_blend_hex(p["accent"], p["surface"], 0.16),
                     fg=p["accent_hi"], font=("Segoe UI", 8), padx=8, pady=3
                     ).grid(row=i // 5, column=i % 5, padx=3, pady=3, sticky="w")

    bar = tk.Frame(wrap, bg=p["surface"])
    bar.pack(fill=tk.X, padx=26, pady=(22, 14))
    # Кнопки проверки обновлений здесь больше нет: обновление живёт в хабе
    # (иконка с точкой) и в меню «Справка». Первая кнопка встаёт вплотную к
    # краю, чтобы на её месте не оставалось пустого отступа.
    for i, (text, cmd) in enumerate((
            ("Горячие клавиши", lambda: (top.destroy(), show_hotkeys(app))),
            ("GitHub", lambda: webbrowser.open(branding.APP_HOMEPAGE)),
            ("Проверить файлы",
             lambda: integrity.show_check_dialog(app, parent=top)))):
        b = tk.Button(bar, text=text, command=cmd, bg=p["surface_alt"],
                      fg=p["text"], activebackground=p["surface_hi"],
                      activeforeground=p["text"], bd=0, relief="flat",
                      cursor="hand2", font=("Segoe UI", 9), padx=14, pady=10,
                      highlightthickness=0, takefocus=0)
        b.pack(side=tk.LEFT, padx=(0 if i == 0 else 8, 0))
    tk.Label(wrap, text=f"© {branding.APP_PUBLISHER}", bg=p["surface"],
             fg=p["text_faint"], font=("Segoe UI", 8)).pack(pady=(0, 12))
    _fit(top, app, 560)
    fx.dialog_in(top)
    return top


def show_hotkeys(app):
    p = app.palette
    top, wrap = _shell(app, "Горячие клавиши", 760, 560)

    head = tk.Frame(wrap, bg=p["surface"])
    head.pack(fill=tk.X, padx=28, pady=(22, 6))
    ic = tk.Canvas(head, width=48, height=48, bg=p["surface"], highlightthickness=0)
    ic.pack(side=tk.LEFT)
    icons.draw_neon(ic, "wand", 24, 24, size=26, color=icons.NEON["cyan"])
    box = tk.Frame(head, bg=p["surface"])
    box.pack(side=tk.LEFT, padx=(10, 0))
    tk.Label(box, text="Горячие клавиши", bg=p["surface"], fg=p["text"],
             font=("Segoe UI", 17, "bold")).pack(anchor="w")
    tk.Label(box, text="Работают на любой раскладке — русской тоже",
             bg=p["surface"], fg=p["text_dim"], font=("Segoe UI", 10)
             ).pack(anchor="w")

    cols = tk.Frame(wrap, bg=p["surface"])
    cols.pack(fill=tk.BOTH, expand=True, padx=24, pady=(10, 18))
    cols.columnconfigure((0, 1), weight=1, uniform="c")
    for gi, (group, rows) in enumerate(HOTKEYS):
        col = tk.Frame(cols, bg=p["surface"])
        col.grid(row=gi // 2, column=gi % 2, sticky="nsew", padx=8, pady=6)
        tk.Label(col, text=group.upper(), bg=p["surface"], fg=p["text_faint"],
                 font=("Segoe UI", 8, "bold"), anchor="w").pack(fill=tk.X, pady=(0, 4))
        for keys, text in rows:
            row = tk.Frame(col, bg=p["surface"])
            row.pack(fill=tk.X, pady=3)
            kc = tk.Frame(row, bg=p["surface"])
            kc.pack(side=tk.LEFT)
            for j, part in enumerate(keys.split("+")):
                if j:
                    tk.Label(kc, text="+", bg=p["surface"], fg=p["text_faint"],
                             font=("Segoe UI", 8)).pack(side=tk.LEFT, padx=2)
                tk.Label(kc, text=part, bg=p["surface_hi"], fg=p["text"],
                         font=("Segoe UI", 9, "bold"), padx=7, pady=2,
                         highlightthickness=1, highlightbackground=p["border"]
                         ).pack(side=tk.LEFT)
            tk.Label(row, text=text, bg=p["surface"], fg=p["text_dim"],
                     font=("Segoe UI", 9), anchor="w", wraplength=170,
                     justify="left").pack(side=tk.LEFT, padx=(12, 0))
    _fit(top, app, 760)
    fx.dialog_in(top)
    return top


# =====================================================================
#  Страница-модуль «О программе» (пункт 10.5)
# =====================================================================
CHANNEL = "stable"
BUILD_DATE = None                  # заполняется из version.__release_date__ лениво

# Компоненты: (название, лицензия, имя пакета для importlib.metadata).
COMPONENTS = (
    ("DeepSeek Harness", "MIT", "deepseek-harness"),
    ("python-docx", "MIT", "python-docx"),
    ("pypdf", "BSD-3-Clause", "pypdf"),
    ("Pillow", "MIT-CMU", "Pillow"),
    ("tkinterdnd2", "MIT", "tkinterdnd2"),
)

# Горячие клавиши AI-ассистента: в старом HOTKEYS их нет (он про редактор),
# а в справке страницы они нужны. Дубликаты не добавляем — проверка в
# tests/test_ui_phase1.py смотрит только HOTKEYS.
AI_HOTKEYS = (
    ("AI-ассистент", (
        ("Ctrl+K", "Новый чат"),
        ("Ctrl+F", "Поиск по чатам"),
        ("Ctrl+Enter", "Отправить сообщение"),
        ("Ctrl+Shift+P", "Открыть «Пульт»"),
    )),
)


def page_hotkeys():
    """Все сочетания для справки на странице «О программе»."""
    return tuple(HOTKEYS) + AI_HOTKEYS


# ------------------------------------------------------------------ данные
def _project_roots():
    """Где искать CHANGELOG.md: корень проекта, папка EXE, текущий каталог."""
    here = Path(__file__).resolve()
    roots = [here.parents[2], here.parents[1], Path.cwd()]
    try:
        roots.append(updater.app_dir())
    except Exception:
        pass
    return roots


def _changelog_text():
    """Полный текст CHANGELOG.md или пустая строка."""
    seen = set()
    for root in _project_roots():
        path = Path(root) / "CHANGELOG.md"
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            if path.is_file():
                return path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
    return ""


def _plain_md(text):
    """Убрать markdown-разметку из строки CHANGELOG для подписи в HUD."""
    return (str(text or "").replace("**", "").replace("`", "")
            .replace("##", "").strip())


def _changelog_blocks(limit=None):
    """Разобрать CHANGELOG на версии: [{'version', 'date', 'items'}]."""
    text = _changelog_text()
    if not text:
        return []
    chunks = [chunk for chunk in text.split("\n## ") if chunk.strip()]
    blocks = []
    for chunk in chunks:
        lines = chunk.splitlines()
        head = lines[0].strip().lstrip("#").strip()
        if not head:
            continue
        title = head.split("—", 1)[0].strip()
        date = head.split("—", 1)[1].strip() if "—" in head else ""
        items = [line[2:].strip() for line in lines[1:]
                 if line.startswith("- ") and line[2:].strip()]
        blocks.append({"version": title, "date": date, "items": items})
        if limit is not None and len(blocks) >= limit:
            break
    return blocks


def _version_of(distribution):
    try:
        import importlib.metadata as metadata
        return metadata.version(distribution)
    except Exception:
        return "—"


def _dsh_version():
    """Версия Python-SDK DeepSeek Harness из runtime/dsh (dist-info)."""
    try:
        from .. import ai_engine
        folder = ai_engine._dsh_dir()
    except Exception:
        return "не установлен"
    try:
        for path in folder.glob("deepseek_harness_sdk-*.dist-info"):
            name = path.name
            return name.split("deepseek_harness_sdk-", 1)[1].rsplit(
                ".dist-info", 1)[0]
        for path in folder.glob("deepseek_harness-*.dist-info"):
            name = path.name
            return name.split("deepseek_harness-", 1)[1].rsplit(
                ".dist-info", 1)[0]
    except OSError:
        pass
    return "не установлен"


def _ui_errors_path():
    """Путь журнала ошибок интерфейса (как в app._write_ui_error)."""
    try:
        import os as _os
        base = Path(_os.environ.get("APPDATA") or Path.home())
        return base / branding.APP_SLUG / "ui_errors.log"
    except Exception:
        return Path.home() / "ui_errors.log"


def _engine_log_paths():
    paths = []
    try:
        from .. import ai_engine
        paths.append(ai_engine._dsh_dir() / "engine.log")
    except Exception:
        pass
    try:
        paths.append(Path(tempfile.gettempdir()) / "ecoburo_dsh_engine.log")
    except Exception:
        pass
    return paths


def _tail(path, limit=20):
    """Последние ``limit`` строк файла; ошибка чтения — строкой, не исключением."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"(журнал недоступен: {exc})"
    lines = text.splitlines()
    if not lines:
        return "(пусто)"
    return "\n".join(lines[-max(1, int(limit)):])


def _available_engine_log():
    for path in _engine_log_paths():
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return _engine_log_paths()[0]


def _dir_size(path):
    total = 0
    try:
        for item in Path(path).rglob("*"):
            try:
                if item.is_file():
                    total += item.stat().st_size
            except OSError:
                continue
    except OSError:
        return 0
    return total


def _cache_size_text():
    """Размер кэша: скачанные обновления и установщики во временной папке."""
    total = 0
    try:
        total += _dir_size(updater.user_data_dir() / "updates")
    except Exception:
        pass
    try:
        import tempfile as _tempfile
        for path in Path(_tempfile.gettempdir()).glob(
                f"{branding.APP_NAME}-Setup-*.exe"):
            try:
                total += path.stat().st_size
            except OSError:
                pass
    except Exception:
        pass
    return hud_pages.human_size(total)


def probe_server(timeout=2.0):
    """Доступность сервера лицензий: общий код со страницей настроек."""
    from .settings_page import probe_network
    return probe_network(timeout=timeout)


def _license_text(session):
    if session is None:
        return "нет данных", hud_pages.MUTED
    state = getattr(session, "license_state", None)
    if state is None:
        state = "active" if getattr(session, "license_active", False) else "none"
    data = getattr(session, "license", {}) or {}
    expires = data.get("expires")
    if state == "active" and expires is None:
        return "бессрочная", hud_pages.LIME
    if state == "active":
        return f"до {time.strftime('%d.%m.%Y', time.localtime(expires))}", \
            hud_pages.LIME
    if state == "expired":
        return "истекла", hud_pages.RED
    if state == "revoked":
        return "отозвана", hud_pages.RED
    return "не активна", hud_pages.MUTED


class AboutPage(hud_pages.HudPage):
    """Новая «О программе»: состояние, что нового, система, компоненты,
    действия, диагностика, горячие клавиши и контакты.
    """

    def __init__(self, parent, host, *, on_back=None):
        super().__init__(parent, host, title="О программе",
                         subtitle="Сборка, состояние и поддержка",
                         icon="shield", hue="cyan", on_back=on_back)
        self.session = getattr(host, "session", None)
        self.status = {}
        self._status_text = {}
        self.last_diagnostics = None
        self.network_report = None
        self._build_body()
        self.add_action("ДИАГНОСТИКА", self.collect_diagnostics, side="left")
        self.add_action("ГОРЯЧИЕ КЛАВИШИ", self.open_hotkeys, side="left")
        self.add_action("ЗАКРЫТЬ", self._back, side="right")
        self.set_hint("ECO BURO SYSTEM · " + CHANNEL)

    # ------------------------------------------------------------ вёрстка
    def _build_body(self):
        area = self.make_scroll()
        body = area.content
        self._build_hero(body)
        self._build_status(body)
        self._build_news(body)
        self._build_system(body)
        self._build_components(body)
        self._build_actions(body)
        self._build_diagnostics(body)
        self._build_hotkeys(body)
        self._build_contacts(body)

    def _build_hero(self, body):
        from ..version import __release_date__, __version__
        global BUILD_DATE
        BUILD_DATE = __release_date__
        panel = ai_hud.HudPanel(body, bg=hud_pages.BG,
                                border=hud_pages.BORDER, brackets=True)
        panel.pack(fill=tk.X, padx=2, pady=(0, 10))
        row = tk.Frame(panel.content, bg=hud_pages.BG)
        row.pack(fill=tk.X, padx=16, pady=14)
        shield = tk.Canvas(row, width=74, height=74, bg=hud_pages.BG,
                           highlightthickness=0, bd=0, takefocus=0)
        shield.pack(side=tk.LEFT)
        icons.draw_neon(shield, "shield", 37, 37, size=40,
                        color=ai_hud.CYAN, glow=1.0)
        box = tk.Frame(row, bg=hud_pages.BG)
        box.pack(side=tk.LEFT, padx=(14, 0))
        tk.Label(box, text="ECO BURO SYSTEM", bg=hud_pages.BG,
                 fg=hud_pages.TEXT, font=hud_pages.head(20),
                 anchor="w").pack(anchor="w")
        tk.Label(box, text=branding.APP_TAGLINE or branding.APP_DESCRIPTION,
                 bg=hud_pages.BG, fg=hud_pages.MUTED, font=hud_pages.text(10),
                 anchor="w").pack(anchor="w", pady=(2, 4))
        build_line = (f"ВЕРСИЯ {__version__}  ·  СБОРКА {__release_date__}  ·  "
                      f"КАНАЛ {CHANNEL.upper()}")
        tk.Label(box, text=build_line, bg=hud_pages.BG, fg=hud_pages.CYAN,
                 font=hud_pages.mono(8, True), anchor="w").pack(anchor="w")
        tk.Label(box, text=f"© {branding.APP_PUBLISHER}  ·  "
                           f"{branding.APP_HOMEPAGE}",
                 bg=hud_pages.BG, fg=hud_pages.DIM, font=hud_pages.mono(7),
                 anchor="w").pack(anchor="w", pady=(3, 0))

    def _build_status(self, body):
        card = hud_pages.HudCard(body, "СОСТОЯНИЕ", color=hud_pages.LIME)
        card.pack(fill=tk.X, padx=2, pady=(0, 10))
        grid = tk.Frame(card.body, bg=hud_pages.BG)
        grid.pack(fill=tk.X)
        grid.columnconfigure((0, 1), weight=1, uniform="st")
        specs = (
            ("files", "ФАЙЛЫ", "…", hud_pages.MUTED),
            ("server", "СЕРВЕР", "…", hud_pages.MUTED),
            ("license", "ЛИЦЕНЗИЯ", "…", hud_pages.MUTED),
            ("tokens", "ТОКЕНЫ", "…", hud_pages.MUTED),
        )
        for index, (key, title, value, color) in enumerate(specs):
            cell = tk.Frame(grid, bg=hud_pages.PANEL2,
                            highlightthickness=1,
                            highlightbackground=hud_pages.BORDER)
            cell.grid(row=index // 2, column=index % 2, sticky="nsew",
                      padx=3, pady=3)
            tk.Label(cell, text=title, bg=hud_pages.PANEL2,
                     fg=hud_pages.DIM, font=hud_pages.mono(7, True),
                     anchor="w").pack(fill=tk.X, padx=10, pady=(7, 0))
            label = tk.Label(cell, text=value, bg=hud_pages.PANEL2, fg=color,
                             font=hud_pages.mono(10, True), anchor="w",
                             justify="left", wraplength=320)
            label.pack(fill=tk.X, padx=10, pady=(1, 7))
            self.status[key] = label
        self._license_value, color = _license_text(self.session)
        self._set_status("license", self._license_value, color)

    def _set_status(self, key, text, color=None):
        label = self.status.get(key)
        if label is None:
            return
        self._status_text[key] = str(text)
        try:
            label.configure(text=str(text))
            if color is not None:
                label.configure(fg=color)
        except tk.TclError:
            pass

    def _build_news(self, body):
        card = hud_pages.HudCard(body, "ЧТО НОВОГО", color=hud_pages.MAGENTA)
        card.pack(fill=tk.X, padx=2, pady=(0, 10))
        self.news_body = card.body
        blocks = _changelog_blocks(limit=3)
        if not blocks:
            tk.Label(card.body, text="CHANGELOG.md не найден рядом с программой.",
                     bg=hud_pages.BG, fg=hud_pages.MUTED,
                     font=hud_pages.text(9), anchor="w").pack(anchor="w")
        for block in blocks:
            head_row = tk.Frame(card.body, bg=hud_pages.BG)
            head_row.pack(fill=tk.X, pady=(4, 1))
            tk.Label(head_row, text="v" + block["version"], bg=hud_pages.BG,
                     fg=hud_pages.CYAN, font=hud_pages.mono(9, True),
                     anchor="w").pack(side=tk.LEFT)
            if block["date"]:
                tk.Label(head_row, text=block["date"], bg=hud_pages.BG,
                         fg=hud_pages.DIM, font=hud_pages.mono(7),
                         anchor="w").pack(side=tk.LEFT, padx=(10, 0))
            for item in block["items"][:3]:
                short = _plain_md(item).split(". ")[0]
                if len(short) > 110:
                    short = short[:107].rstrip(" ,;:—-") + "…"
                hud_pages.bullet(card.body, short, wrap=640)
        ai_hud.HudButton(card.body, 1.0, text="ВСЕ ИЗМЕНЕНИЯ",
                         command=self.show_changelog, variant="ghost",
                         height=28, padx=12).pack(anchor="w", pady=(8, 0))

    def _collect_system(self):
        """Системные данные: считаются в главном потоке (Tk), затем только текст."""
        from ..window_chrome import ui_scale
        root = self.top
        try:
            scale = ui_scale(root)
            dpi = int(round(scale * 96))
        except Exception:
            scale, dpi = 1.0, 96
        try:
            width = root.winfo_screenwidth()
            height = root.winfo_screenheight()
        except Exception:
            width = height = 0
        return {
            "os": f"{platform.system()} {platform.release()} "
                  f"({platform.version()})",
            "dpi": f"{int(round(scale * 100))} % · {dpi} dpi",
            "resolution": f"{width}×{height}",
            "data_dir": str(updater.user_data_dir()),
            "dsh": _dsh_version(),
            "cache": _cache_size_text(),
            "python": sys.version.split()[0],
        }

    def _build_system(self, body):
        card = hud_pages.HudCard(body, "СИСТЕМА", color=hud_pages.CYAN)
        card.pack(fill=tk.X, padx=2, pady=(0, 10))
        self._system = self._collect_system()
        self.system_labels = {}
        specs = (
            ("os", "Windows / ОС"),
            ("dpi", "DPI"),
            ("resolution", "Разрешение"),
            ("data_dir", "Папка данных"),
            ("dsh", "Рантайм DSH"),
            ("cache", "Размер кэша"),
        )
        for key, title in specs:
            self.system_labels[key] = hud_pages.info_row(
                card.body, title, self._system.get(key, "—"),
                value_color=(hud_pages.CYAN if key in ("dsh", "cache")
                             else hud_pages.TEXT),
                wrap=560)

    def _build_components(self, body):
        card = hud_pages.HudCard(body, "КОМПОНЕНТЫ", color=hud_pages.AMBER)
        card.pack(fill=tk.X, padx=2, pady=(0, 10))
        tk.Label(card.body,
                 text="Сторонние библиотеки и их лицензии. Полные тексты — "
                      "в разделе «Лицензии» и в поставке программы.",
                 bg=hud_pages.BG, fg=hud_pages.MUTED, font=hud_pages.text(9),
                 anchor="w", justify="left", wraplength=640
                 ).pack(anchor="w", pady=(0, 6))
        for name, license_name, distribution in COMPONENTS:
            if name == "DeepSeek Harness":
                version = _dsh_version()
            else:
                version = _version_of(distribution)
            hud_pages.info_row(
                card.body, name, f"{license_name}  ·  {version}",
                value_color=hud_pages.MUTED, wrap=560)

    def _build_actions(self, body):
        card = hud_pages.HudCard(body, "ДЕЙСТВИЯ", color=hud_pages.LIME)
        card.pack(fill=tk.X, padx=2, pady=(0, 10))
        grid = tk.Frame(card.body, bg=hud_pages.BG)
        grid.pack(fill=tk.X)
        actions = (
            ("ПРОВЕРИТЬ ОБНОВЛЕНИЯ", self.check_updates),
            ("ПРОВЕРИТЬ ФАЙЛЫ", self.check_files),
            ("ОТКРЫТЬ ПАПКУ ДАННЫХ", self.open_data_dir),
            ("ОТКРЫТЬ ЖУРНАЛ", self.open_log),
            ("СБРОСИТЬ НАСТРОЙКИ", self.reset_settings),
        )
        for index, (label, command) in enumerate(actions):
            button = ai_hud.HudButton(
                grid, 1.0, text=label, command=command,
                variant=("danger" if "СБРОСИТЬ" in label else "ghost"),
                height=30, padx=12)
            button.grid(row=index // 2, column=index % 2, sticky="w",
                        padx=3, pady=3)

    def _build_diagnostics(self, body):
        card = hud_pages.HudCard(body, "ДИАГНОСТИКА", color=hud_pages.RED)
        card.pack(fill=tk.X, padx=2, pady=(0, 10))
        tk.Label(card.body,
                 text="Собирает версию, ОС, DPI и разрешение, состояние сети, "
                      "лицензию и последние 20 строк ui_errors.log и "
                      "engine.log в один zip на рабочий стол.",
                 bg=hud_pages.BG, fg=hud_pages.MUTED, font=hud_pages.text(9),
                 anchor="w", justify="left", wraplength=640).pack(anchor="w")
        row = tk.Frame(card.body, bg=hud_pages.BG)
        row.pack(fill=tk.X, pady=(8, 0))
        ai_hud.HudButton(row, 1.0, text="СОБРАТЬ ОТЧЁТ",
                         command=self.collect_diagnostics, variant="ghost",
                         height=30, padx=14).pack(side=tk.LEFT)
        self.diagnostics_label = tk.Label(
            row, text="", bg=hud_pages.BG, fg=hud_pages.DIM,
            font=hud_pages.mono(7), anchor="w", justify="left",
            wraplength=470)
        self.diagnostics_label.pack(side=tk.LEFT, padx=(12, 0))

    def _build_hotkeys(self, body):
        card = hud_pages.HudCard(body, "ГОРЯЧИЕ КЛАВИШИ", color=hud_pages.CYAN)
        card.pack(fill=tk.X, padx=2, pady=(0, 10))
        groups = page_hotkeys()
        preview = groups[0][1][:4] if groups else ()
        for keys, description in preview:
            row = tk.Frame(card.body, bg=hud_pages.BG)
            row.pack(fill=tk.X, pady=1)
            tk.Label(row, text=keys, bg=hud_pages.PANEL2, fg=hud_pages.CYAN,
                     font=hud_pages.mono(8, True), padx=7, pady=1,
                     highlightthickness=1,
                     highlightbackground=hud_pages.BORDER
                     ).pack(side=tk.LEFT)
            tk.Label(row, text=description, bg=hud_pages.BG, fg=hud_pages.MUTED,
                     font=hud_pages.text(9), anchor="w").pack(
                side=tk.LEFT, padx=(10, 0))
        ai_hud.HudButton(card.body, 1.0, text="ВСЕ СОЧЕТАНИЯ",
                         command=self.open_hotkeys, variant="ghost",
                         height=28, padx=12).pack(anchor="w", pady=(8, 0))

    def _build_contacts(self, body):
        card = hud_pages.HudCard(body, "КОНТАКТЫ", color=hud_pages.AMBER)
        card.pack(fill=tk.X, padx=2, pady=(0, 4))
        hud_pages.info_row(card.body, "поддержка",
                           branding.APP_EMAIL or "—",
                           value_color=hud_pages.CYAN)
        hud_pages.info_row(card.body, "документация",
                           branding.APP_HOMEPAGE,
                           value_color=hud_pages.MUTED, wrap=560)
        row = tk.Frame(card.body, bg=hud_pages.BG)
        row.pack(fill=tk.X, pady=(8, 0))
        ai_hud.HudButton(row, 1.0, text="GITHUB", variant="ghost",
                         command=lambda: hud_pages.open_url(
                             branding.APP_HOMEPAGE),
                         height=28, padx=12).pack(side=tk.LEFT)
        ai_hud.HudButton(row, 1.0, text="ПОЛИТИКА КОНФИДЕНЦИАЛЬНОСТИ",
                         variant="ghost", command=self.show_privacy,
                         height=28, padx=12).pack(side=tk.LEFT, padx=(8, 0))
        tk.Label(card.body, text=f"© {branding.APP_PUBLISHER}",
                 bg=hud_pages.BG, fg=hud_pages.DIM, font=hud_pages.mono(7),
                 anchor="w").pack(anchor="w", pady=(8, 0))

    # ------------------------------------------------------------ состояние
    def on_start(self):
        """При показе страницы тихо проверяем файлы, сервер и баланс."""
        self.refresh_status()

    def refresh_status(self):
        self._check_files()
        self._check_server()
        if self.session is not None:
            self._check_tokens()

    def _check_files(self):
        self._set_status("files", "ПРОВЕРКА…", hud_pages.AMBER)

        def work():
            return integrity.check_fast()

        def done(result):
            if not isinstance(result, dict):
                self._set_status("files", "НЕТ ДАННЫХ", hud_pages.RED)
                return
            if result.get("skipped"):
                self._set_status("files", "ПРОВЕРКА ПРОПУЩЕНА "
                                          "(DEV)", hud_pages.AMBER)
            elif result.get("ok"):
                checked = int(result.get("checked") or 0)
                self._set_status(
                    "files", f"В ПОРЯДКЕ · {checked} "
                             f"{hud_pages.plural(checked, 'файл', 'файла', 'файлов')}",
                    hud_pages.LIME)
            else:
                failed = result.get("failed") or []
                self._set_status("files", f"ОШИБОК: {len(failed)}",
                                 hud_pages.RED)

        self.host.run_task(work, done,
                           lambda _exc: self._set_status(
                               "files", "ОШИБКА ПРОВЕРКИ", hud_pages.RED))

    def _check_server(self):
        self._set_status("server", "ПРОВЕРКА…", hud_pages.AMBER)

        def done(result):
            self.network_report = result
            if result.get("ok"):
                self._set_status(
                    "server", f"ДОСТУПЕН · {result.get('ms')} мс",
                    hud_pages.LIME)
            else:
                self._set_status("server", "НЕДОСТУПЕН", hud_pages.RED)

        self.host.run_task(probe_server, done,
                           lambda _exc: self._set_status(
                               "server", "НЕДОСТУПЕН", hud_pages.RED))

    def _check_tokens(self):
        self._set_status("tokens", "ЗАГРУЗКА…", hud_pages.MUTED)
        session = self.session

        def work():
            from ..account.ai import AiClient
            return AiClient(session=session).state()

        def done(state):
            try:
                from ..account.ai import format_number
                balance = int(state.get("balance") or 0)
                self._set_status("tokens", f"{format_number(balance)} t",
                                 hud_pages.CYAN)
            except Exception:
                self._set_status("tokens", "НЕТ ДАННЫХ", hud_pages.RED)

        self.host.run_task(
            work, done,
            lambda _exc: self._set_status("tokens", "НЕТ СВЯЗИ",
                                          hud_pages.RED))

    # ------------------------------------------------------------ действия
    def show_changelog(self):
        text = _changelog_text()
        if not text.strip():
            text = ("CHANGELOG.md не найден рядом с программой.\n\n"
                    "История изменений доступна на странице проекта:\n"
                    + branding.APP_HOMEPAGE)
        return hud_pages.show_text_dialog(self.top, "Все изменения", text)

    def open_hotkeys(self):
        return hud_pages.show_hotkeys_dialog(self.top, page_hotkeys())

    def show_privacy(self):
        return hud_pages.show_text_dialog(
            self.top, legal.PRIVACY_TITLE, legal.PRIVACY_TEXT, height=540)

    def check_files(self):
        try:
            integrity.show_check_dialog(self.host, parent=self.top)
        except Exception as exc:
            self.toast(f"Проверка файлов недоступна: {exc}", kind="error")

    def open_data_dir(self):
        folder = updater.user_data_dir()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        if not hud_pages.open_path(folder):
            self.toast(f"Папка данных: {folder}", kind="error", duration=5200)
            return
        self.toast("Открыта папка данных", kind="info", duration=2200)

    def open_log(self):
        log = _ui_errors_path()
        try:
            exists = log.is_file()
        except OSError:
            exists = False
        if exists and hud_pages.open_path(log):
            self.toast("Открыт ui_errors.log", kind="info", duration=2600)
            return
        folder = updater.user_data_dir()
        if hud_pages.open_path(folder):
            self.toast("Журнал пуст — открыта папка данных", kind="info",
                       duration=3600)
        else:
            self.toast(f"Журнал: {log}", kind="error", duration=5200)

    def reset_settings(self):
        if not hud_pages.messagebox.askyesno(
                "Сбросить настройки?",
                "Вернуть все настройки к значениям по умолчанию "
                "(тема станет тёмной).",
                parent=self.top):
            return False
        self.host.reset_settings(confirm=False)
        self.toast("Настройки сброшены", kind="success")
        return True

    def check_updates(self):
        """Проверка манифеста без окна установки: результат — тостом."""
        self.set_hint("Проверяю обновления…")

        def work():
            url = ((self.host.config.data.get("updates") or {})
                   .get("manifest_url") or updater.DEFAULT_MANIFEST_URL)
            return updater.analyze(updater.fetch_manifest(url, timeout=8))

        def done(info):
            self.set_hint("ECO BURO SYSTEM · " + CHANNEL)
            if info.get("available"):
                self.toast(f"Доступна версия {info.get('remote')}",
                           kind="info", duration=6000)
            else:
                self.toast(f"Обновлений нет (версия {info.get('current')})",
                           kind="success", duration=3600)

        def failed(exc):
            self.set_hint("ECO BURO SYSTEM · " + CHANNEL)
            self.toast("Не удалось проверить обновления: "
                       + (str(exc)[:90] or "нет связи"),
                       kind="error", duration=5200)

        self.host.run_task(work, done, failed)

    # ------------------------------------------------------------ диагностика
    def _report_text(self, network, files_text, ui_tail, engine_tail):
        from ..version import __release_date__, __version__
        lines = [
            f"{branding.APP_NAME} — диагностика",
            f"сформировано: {datetime.now():%d.%m.%Y %H:%M:%S}",
            f"версия: {__version__} (сборка {__release_date__})",
            f"канал: {CHANNEL}",
            "",
            "== СИСТЕМА ==",
            f"ОС: {self._system.get('os', '—')}",
            f"Python: {self._system.get('python', '—')}",
            f"DPI: {self._system.get('dpi', '—')}",
            f"разрешение: {self._system.get('resolution', '—')}",
            f"папка данных: {self._system.get('data_dir', '—')}",
            f"рантайм DSH: {self._system.get('dsh', '—')}",
            f"размер кэша: {self._system.get('cache', '—')}",
            "",
            "== СЕТЬ ==",
            f"адрес сервера: {_server_address() or 'не настроен'}",
        ]
        if network and network.get("ok"):
            lines.append(f"сервер: доступен, {network.get('ms')} мс")
        else:
            detail = (network or {}).get("detail") or "недоступен"
            lines.append(f"сервер: недоступен ({detail})")
        lines += [
            "",
            "== ЛИЦЕНЗИЯ ==",
            f"пользователь: {getattr(self.session, 'username', '') or '—'}",
            f"лицензия: {self._license_value if hasattr(self, '_license_value') else '—'}",
            f"состояние файлов: {files_text}",
            "",
            "== UI_ERRORS.LOG (последние 20 строк) ==",
            ui_tail,
            "",
            "== ENGINE.LOG (последние 20 строк) ==",
            engine_tail,
            "",
        ]
        return "\n".join(lines)

    def make_diagnostics(self, network=None):
        """Собрать zip с отчётом. Не трогает Tk — можно звать из потока.

        Возвращает путь к файлу. Имя — ``diagnostics-<дата>.zip`` на рабочем
        столе (или в домашней папке, если рабочего стола нет).
        """
        desktop = hud_pages.desktop_dir()
        try:
            desktop.mkdir(parents=True, exist_ok=True)
        except OSError:
            desktop = Path.home()
        target = Path(desktop) / f"diagnostics-{datetime.now():%Y-%m-%d}.zip"
        if network is None:
            network = probe_server()
        ui_tail = _tail(_ui_errors_path(), 20)
        engine_log = _available_engine_log()
        engine_tail = _tail(engine_log, 20)
        # только текст, без обращений к Tk: метод может работать в потоке
        files_text = self._status_text.get("files", "—")
        report = self._report_text(network or {}, files_text, ui_tail,
                                   engine_tail)
        try:
            with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("report.txt", report)
                archive.writestr("ui_errors_tail.txt", ui_tail)
                archive.writestr("engine_tail.txt", engine_tail)
        except (OSError, zipfile.BadZipFile) as exc:
            print(f"[about] диагностика не сохранена: {exc!r}")
            return None
        self.last_diagnostics = target
        self.network_report = network
        return target

    def collect_diagnostics(self):
        """Кнопка «Собрать отчёт»: zip в фоне, тост с путём — в главном."""
        self.set_hint("Собираю диагностику…")
        try:
            self.diagnostics_label.configure(text="собираю…",
                                            fg=hud_pages.AMBER)
        except tk.TclError:
            pass

        def done(path):
            self.set_hint("ECO BURO SYSTEM · " + CHANNEL)
            try:
                if path:
                    self.diagnostics_label.configure(
                        text=str(path), fg=hud_pages.LIME)
                    self.toast(f"Диагностика: {path}", kind="success",
                               duration=6500)
                else:
                    self.diagnostics_label.configure(
                        text="не удалось сохранить", fg=hud_pages.RED)
                    self.toast("Диагностику не удалось сохранить",
                               kind="error")
            except tk.TclError:
                pass

        def failed(exc):
            self.set_hint("ECO BURO SYSTEM · " + CHANNEL)
            try:
                self.diagnostics_label.configure(text="ошибка",
                                                fg=hud_pages.RED)
            except tk.TclError:
                pass
            self.toast(f"Диагностика: {exc}", kind="error")

        self.host.run_task(self.make_diagnostics, done, failed)


def _server_address():
    try:
        from .settings_page import server_url
        return server_url()
    except Exception:
        return ""


def build_about_page(parent, host, *, on_back=None):
    """Фабрика страницы для ``HubScreen._open_module_window``."""
    return AboutPage(parent, host, on_back=on_back)


__all__ = ["HOTKEYS", "AI_HOTKEYS", "page_hotkeys", "show_about", "show_hotkeys",
           "AboutPage", "build_about_page", "probe_server", "CHANNEL"]
