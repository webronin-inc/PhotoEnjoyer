"""Страница «Настройки» как модуль хаба (пункт 10.4.5).

Отличия от старого модального ``screens/settings.py``:

* это не диалог, а страница в общем HUD-каркасе (``hud_pages.HudPage``):
  хаб уходит с экрана, по «← Назад» возвращается;
* разделы слева — Общие, Внешний вид, AI, Обновления, Сеть;
* всё применяется на лету: переключатель сразу пишет конфиг и сохраняет,
  тема хаба перерисовывается при возврате, анимации и скан-линии — сразу;
* внизу «Сбросить» (возвращает значения по умолчанию) и «Готово».

Старый диалог не тронут: им пользуется редактор и его тесты.
"""
from __future__ import annotations

import os
import time
import tkinter as tk
import urllib.request
from tkinter import messagebox

from .. import anim, branding, server_config
from ..config import DEFAULTS
from ..version import __release_date__, __version__
from . import ai_hud, hud_pages
from .hud_pages import (AMBER, BG, BORDER, CYAN, DIM, HUD, LIME, MAGENTA,
                        MUTED, PANEL, PANEL2, RED, TEXT, HudCard, HudPage,
                        HudSideNav, HudTabs, HudToggle, ScrollArea, head,
                        info_row, mix, mono, text)

SECTIONS = (
    ("general", "Общие"),
    ("appearance", "Внешний вид"),
    ("ai", "AI"),
    ("updates", "Обновления"),
    ("network", "Сеть"),
)

# Значения по умолчанию для раздела «Обновления» (их нет в config.DEFAULTS:
# это вложенный словарь, поэтому проверяем аккуратно).
UPDATE_DEFAULTS = {"auto_check": True, "auto_install_plugins": True}


def server_url() -> str:
    """Адрес сервера лицензий: переменная окружения важнее файла настроек."""
    return (os.environ.get("PE_SERVER_URL")
            or getattr(server_config, "SERVER_URL", "") or "").strip()


def probe_network(timeout: float = 3.0) -> dict:
    """Короткая проверка сервера: доступен ли и сколько миллисекунд.

    Возвращает ``{"ok": bool, "ms": int|None, "detail": str}``. Вызывается
    только из фонового потока (``PageHost.run_task``), поэтому может
    блокироваться на таймаут.
    """
    url = server_url()
    if not url:
        return {"ok": False, "ms": None, "detail": "адрес сервера не задан"}
    started = time.perf_counter()
    try:
        request = urllib.request.Request(
            url.rstrip("/") + "/api/v1/status",
            headers={"User-Agent": branding.user_agent(),
                     "Cache-Control": "no-cache"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(512)
        return {"ok": True,
                "ms": int(round((time.perf_counter() - started) * 1000)),
                "detail": ""}
    except Exception as exc:                    # сеть, DNS, TLS, 4xx/5xx
        return {"ok": False, "ms": None,
                "detail": f"{type(exc).__name__}: {exc}"[:160]}


class SettingsPage(HudPage):
    """Страница настроек: разделы слева, содержимое справа, действия внизу."""

    def __init__(self, parent, host, *, on_back=None, on_open_ai=None):
        super().__init__(parent, host, title="Настройки",
                         subtitle="Применяются на лету и сохраняются сразу",
                         icon="settings", hue="violet", on_back=on_back)
        self.on_open_ai = on_open_ai
        self._frames = {}
        self.controls = {}
        self.current_section = None

        main = tk.Frame(self.body, bg=BG)
        main.pack(fill=tk.BOTH, expand=True)
        left = tk.Frame(main, bg=BG, width=190)
        left.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        left.pack_propagate(False)
        tk.Label(left, text="РАЗДЕЛЫ", bg=BG, fg=DIM, font=mono(8, True),
                 anchor="w").pack(fill=tk.X, padx=2, pady=(0, 6))
        self.nav = HudSideNav(left, SECTIONS, value="general",
                              command=self.show_section)
        self.nav.pack(anchor="nw")
        tk.Label(left, text="Ctrl+,  ·  был старый диалог", bg=BG, fg=DIM,
                 font=mono(7), anchor="w", justify="left",
                 wraplength=180).pack(fill=tk.X, padx=2, pady=(10, 0))
        self.content = tk.Frame(main, bg=BG)
        self.content.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.add_action("СБРОСИТЬ", self.reset_settings, variant="danger")
        self.add_action("ГОТОВО", self._back, side="right")
        self.set_hint("Настройки сохраняются в "
                      "~/.photoenjoyer.json")
        self.show_section("general")

    # ------------------------------------------------------------ разделы
    def show_section(self, key):
        key = str(key)
        if key not in dict(SECTIONS):
            return
        for frame in self._frames.values():
            frame.pack_forget()
        area = self._frames.get(key)
        if area is None:
            area = ScrollArea(self.content, bg=BG)
            self._frames[key] = area
            self._build_section(key, area.content)
        area.pack(fill=tk.BOTH, expand=True)
        self.current_section = key
        try:
            if self.nav.get() != key:
                self.nav.set(key)
        except Exception:
            pass

    def _build_section(self, key, body):
        builder = getattr(self, f"_section_{key}", None)
        if builder is None:
            return
        controls = {}
        self.controls[key] = controls
        builder(body, controls)

    def _card(self, body, title, color=CYAN, pady=(0, 10)):
        card = HudCard(body, title, color=color)
        card.pack(fill=tk.X, padx=2, pady=pady)
        return card.body

    # ------------------------------------------------------------ Общие
    def _section_general(self, body, controls):
        from .. import updater
        card = self._card(body, "ДАННЫЕ И ПАПКА ПРИЛОЖЕНИЯ")
        info_row(card, "папка данных", str(updater.user_data_dir()),
                 value_color=CYAN, wrap=520)
        info_row(card, "версия", f"{__version__} · {__release_date__}")
        info_row(card, "плагинов активно", str(len(self.host.plugin_flags)))
        info_row(card, "файл настроек", str(self.host.config.path),
                 value_color=MUTED, wrap=520)
        row = tk.Frame(card, bg=BG)
        row.pack(fill=tk.X, pady=(8, 0))
        ai_hud.HudButton(row, 1.0, text="ОТКРЫТЬ ПАПКУ ДАННЫХ",
                         command=self._open_data_dir,
                         variant="ghost", height=28, padx=12).pack(side=tk.LEFT)
        ai_hud.HudButton(row, 1.0, text="ОЧИСТИТЬ КЭШ",
                         command=self._clear_cache,
                         variant="ghost", height=28, padx=12
                         ).pack(side=tk.LEFT, padx=(8, 0))

        reset = self._card(body, "СБРОС НАСТРОЕК", color=RED)
        tk.Label(reset, text="Вернуть тёмную тему, полные анимации, скан-линии "
                             "AI и остальные значения по умолчанию.",
                 bg=BG, fg=MUTED, font=text(9), anchor="w", justify="left",
                 wraplength=520).pack(anchor="w")
        ai_hud.HudButton(reset, 1.0, text="СБРОСИТЬ ВСЁ",
                         command=self.reset_settings, variant="danger",
                         height=28, padx=12).pack(anchor="w", pady=(8, 0))

    # ------------------------------------------------------- Внешний вид
    def _section_appearance(self, body, controls):
        config = self.host.config
        card = self._card(body, "ТЕМА ХАБА")
        row = tk.Frame(card, bg=BG)
        row.pack(fill=tk.X)
        tk.Label(row, text="ТЕМА", bg=BG, fg=MUTED, font=mono(8)
                 ).pack(side=tk.LEFT)
        theme = HudTabs(row, [("dark", "Тёмная"), ("light", "Светлая")],
                        value=str(config.get("theme", "dark")),
                        command=self._set_theme)
        theme.pack(side=tk.RIGHT)
        controls["theme"] = theme
        tk.Label(card, text="Хаб перерисуется при возврате из настроек. "
                            "Окно AI и HUD-страницы остаются тёмными.",
                 bg=BG, fg=DIM, font=mono(7), anchor="w", justify="left",
                 wraplength=520).pack(anchor="w", pady=(6, 0))

        card = self._card(body, "АНИМАЦИИ")
        row = tk.Frame(card, bg=BG)
        row.pack(fill=tk.X)
        tk.Label(row, text="УРОВЕНЬ", bg=BG, fg=MUTED, font=mono(8)
                 ).pack(side=tk.LEFT)
        level = str(config.get("anim_level", "full"))
        anim_tabs = HudTabs(row, [("full", "Полные"), ("soft", "Мягкие"),
                                  ("off", "Выкл")],
                            value=level, command=self._set_anim)
        anim_tabs.pack(side=tk.RIGHT)
        controls["anim"] = anim_tabs
        tk.Label(card, text="Полные — неон и частицы; мягкие — быстрее; "
                            "выкл — для слабого компьютера.",
                 bg=BG, fg=DIM, font=mono(7), anchor="w", justify="left",
                 wraplength=520).pack(anchor="w", pady=(6, 0))

        card = self._card(body, "СКАН-ЛИНИИ AI")
        scan = HudToggle(card, "Скан-линии в ленте AI",
                         variable=tk.BooleanVar(
                             value=bool(config.get("ai_scanlines", True))),
                         command=self._set_scanlines)
        scan.pack(anchor="w")
        controls["scanlines"] = scan

    # --------------------------------------------------------------- AI
    def _section_ai(self, body, controls):
        config = self.host.config
        card = self._card(body, "МОДЕЛЬ И МЫШЛЕНИЕ")
        info_row(card, "режим", str(config.get("ai_mode", "chat")))
        model_row = info_row(card, "модель",
                             str(config.get("ai_model", "deepseek-flash")),
                             value_color=CYAN)
        controls["model"] = model_row
        thinking = info_row(
            card, "глубокое мышление",
            "включено" if config.get("ai_thinking") else "выключено",
            value_color=MAGENTA if config.get("ai_thinking") else MUTED)
        controls["thinking"] = thinking
        tk.Label(card, text="Эти параметры меняются в AI-ассистенте "
                            "(«Пульт» и шапка окна). Здесь — только "
                            "отображение текущего состояния.",
                 bg=BG, fg=MUTED, font=text(9), anchor="w", justify="left",
                 wraplength=520).pack(anchor="w", pady=(8, 0))
        ai_hud.HudButton(card, 1.0, text="ОТКРЫТЬ AI-АССИСТЕНТ",
                         command=self._open_ai, variant="ghost",
                         height=28, padx=12).pack(anchor="w", pady=(8, 0))
        controls["open_ai"] = True

    # ------------------------------------------------------- Обновления
    def _section_updates(self, body, controls):
        updates = self.host.config.data.setdefault("updates", {})
        card = self._card(body, "КАНАЛ ОБНОВЛЕНИЙ")
        info_row(card, "канал", "stable", value_color=LIME)
        from .. import updater
        info_row(card, "манифест",
                 str(updates.get("manifest_url")
                     or updater.DEFAULT_MANIFEST_URL),
                 value_color=MUTED, wrap=520)

        card = self._card(body, "АВТОПРОВЕРКА")
        auto_check = HudToggle(
            card, "Проверять обновления при запуске",
            variable=tk.BooleanVar(
                value=bool(updates.get("auto_check",
                                       UPDATE_DEFAULTS["auto_check"]))),
            command=self._set_auto_check)
        auto_check.pack(anchor="w", pady=(0, 6))
        controls["auto_check"] = auto_check
        auto_plugins = HudToggle(
            card, "Автоматически устанавливать плагины",
            variable=tk.BooleanVar(
                value=bool(updates.get(
                    "auto_install_plugins",
                    UPDATE_DEFAULTS["auto_install_plugins"]))),
            command=self._set_auto_plugins)
        auto_plugins.pack(anchor="w")
        controls["auto_plugins"] = auto_plugins
        ai_hud.HudButton(card, 1.0, text="ПРОВЕРИТЬ ОБНОВЛЕНИЯ",
                         command=self.check_updates, variant="ghost",
                         height=28, padx=12).pack(anchor="w", pady=(10, 0))
        tk.Label(card, text="Канал stable: только проверенные сборки. "
                            "Дельта-обновление появится позже.",
                 bg=BG, fg=DIM, font=mono(7), anchor="w", justify="left",
                 wraplength=520).pack(anchor="w", pady=(6, 0))

    # --------------------------------------------------------------- Сеть
    def _section_network(self, body, controls):
        card = self._card(body, "СЕРВЕР ЛИЦЕНЗИЙ")
        url = server_url()
        info_row(card, "адрес", url or "не настроен",
                 value_color=CYAN if url else RED, wrap=520)
        info_row(card, "источник", "PE_SERVER_URL / photogrid/server_config.py",
                 value_color=MUTED, wrap=520)
        self.network_label = info_row(card, "состояние", "—",
                                      value_color=MUTED, wrap=520)
        controls["network"] = self.network_label
        row = tk.Frame(card, bg=BG)
        row.pack(fill=tk.X, pady=(8, 0))
        ai_hud.HudButton(row, 1.0, text="ПРОВЕРИТЬ СЕТЬ",
                         command=self.check_network, variant="ghost",
                         height=28, padx=12).pack(side=tk.LEFT)
        ai_hud.HudButton(row, 1.0, text="ДИАГНОСТИКА",
                         command=self._network_hint, variant="ghost",
                         height=28, padx=12).pack(side=tk.LEFT, padx=(8, 0))
        self.network_detail = tk.Label(
            card, text="Адрес только для чтения: он задан при сборке или "
                       "переменной окружения.",
            bg=BG, fg=DIM, font=mono(7), anchor="w", justify="left",
            wraplength=520)
        self.network_detail.pack(anchor="w", pady=(6, 0))
        controls["network_detail"] = self.network_detail

    # ------------------------------------------------------------ действия
    def _set_theme(self, value):
        value = "light" if str(value) == "light" else "dark"
        self.host.config["theme"] = value
        self.host.config.save()
        self.host.reload_ui()
        self.toast("Тема хаба: " + ("светлая" if value == "light" else "тёмная"),
                   kind="info", duration=2200)

    def _set_anim(self, value):
        value = str(value) if str(value) in ("full", "soft", "off") else "full"
        self.host.config["anim_level"] = value
        self.host.config["animations"] = value != "off"
        self.host.config.save()
        try:
            anim.set_level(value)
        except Exception:
            pass

    def _set_scanlines(self, value):
        self.host.config["ai_scanlines"] = bool(value)
        self.host.config.save()

    def _set_auto_check(self, value):
        updates = self.host.config.data.setdefault("updates", {})
        updates["auto_check"] = bool(value)
        self.host.config.save()

    def _set_auto_plugins(self, value):
        updates = self.host.config.data.setdefault("updates", {})
        updates["auto_install_plugins"] = bool(value)
        self.host.config.save()

    def _open_data_dir(self):
        from .. import updater
        folder = updater.user_data_dir()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        if hud_pages.open_path(folder):
            self.toast("Открыта папка данных", kind="info", duration=2200)
        else:
            self.toast(f"Папка данных: {folder}", kind="error", duration=5200)

    def _clear_cache(self):
        """Удалить скачанные установщики и логи из временных папок."""
        if not messagebox.askyesno(
                "Очистить кэш",
                "Удалить временные файлы обновлений и журналы запуска?",
                parent=self.top):
            return
        import tempfile
        from pathlib import Path
        removed = 0
        pattern = f"{branding.APP_NAME}-Setup-*.exe"
        folders = [Path(tempfile.gettempdir())]
        if os.name == "nt":
            folders.append(Path(os.environ.get("ProgramData",
                                              r"C:\ProgramData"))
                           / branding.APP_SLUG)
        for folder in folders:
            if not folder.exists():
                continue
            targets = list(folder.glob(pattern))
            if folder.name == branding.APP_SLUG:
                targets += [folder / "launch.log", folder / "install.log"]
            for target in targets:
                try:
                    if target.exists():
                        target.unlink()
                        removed += 1
                except Exception:
                    pass
        self.toast(f"Кэш очищен: удалено {removed} файлов", kind="success")

    def _open_ai(self):
        if callable(self.on_open_ai):
            try:
                self.on_open_ai()
                return
            except Exception:
                pass
        self.toast("Откройте AI-ассистент в меню приложений", kind="info")

    def check_network(self):
        """Проверка сервера в фоне: кнопка не подвешивает окно."""
        label = getattr(self, "network_label", None)
        if label is not None:
            try:
                label.configure(text="ПРОВЕРЯЮ…", fg=AMBER)
            except tk.TclError:
                pass

        def done(result):
            self._show_network_result(result)

        def failed(exc):
            self._show_network_result({"ok": False, "ms": None,
                                       "detail": str(exc)})

        self.host.run_task(probe_network, done, failed)

    def _show_network_result(self, result):
        label = getattr(self, "network_label", None)
        if label is None:
            return
        try:
            if result.get("ok"):
                label.configure(
                    text=f"доступен · {result.get('ms')} мс", fg=LIME)
            else:
                label.configure(text="недоступен", fg=RED)
            detail = getattr(self, "network_detail", None)
            if detail is not None:
                if result.get("ok"):
                    detail.configure(text="Сервер ответил на /api/v1/status.",
                                     fg=DIM)
                else:
                    detail.configure(
                        text="Причина: " + str(result.get("detail")
                                               or "нет связи"), fg=DIM)
        except tk.TclError:
            pass

    def _network_hint(self):
        self.toast("Подробная диагностика — в «О программе» → «Диагностика»",
                   kind="info", duration=4200)

    def check_updates(self):
        """Проверить манифест и показать результат тостом (без нового окна)."""
        from .. import updater

        def work():
            updates = self.host.config.data.get("updates") or {}
            url = updates.get("manifest_url") or updater.DEFAULT_MANIFEST_URL
            return updater.analyze(updater.fetch_manifest(url, timeout=8))

        def done(info):
            if info.get("available"):
                self.toast(f"Доступна версия {info.get('remote')}",
                           kind="info", duration=6000)
            else:
                self.toast(f"Обновлений нет (версия {info.get('current')})",
                           kind="success", duration=3600)

        def failed(exc):
            self.toast("Не удалось проверить обновления: "
                       + (str(exc)[:80] or "нет связи"),
                       kind="error", duration=5200)

        self.set_hint("Проверяю обновления…")
        self.host.run_task(work, done, failed)

    # --------------------------------------------------------------- сброс
    def reset_settings(self):
        if not messagebox.askyesno(
                "Сброс настроек",
                "Вернуть все настройки к значениям по умолчанию?\n"
                "Тема станет тёмной, анимации — полными.",
                parent=self.top):
            return False
        self.host.reset_settings(confirm=False)
        # пересобрать разделы, чтобы все переключатели показали новые значения
        for area in list(self._frames.values()):
            try:
                area.destroy()
            except tk.TclError:
                pass
        self._frames.clear()
        self.controls.clear()
        self.show_section(self.current_section or "general")
        self.toast("Настройки сброшены", kind="success")
        self.set_hint("Значения по умолчанию восстановлены")
        return True


def build_settings_page(parent, host, *, on_back=None, on_open_ai=None):
    """Фабрика страницы для ``HubScreen._open_module_window``."""
    return SettingsPage(parent, host, on_back=on_back, on_open_ai=on_open_ai)


__all__ = ["SECTIONS", "SettingsPage", "build_settings_page",
           "server_url", "probe_network", "UPDATE_DEFAULTS"]
