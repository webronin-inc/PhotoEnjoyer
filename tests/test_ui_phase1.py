"""Интерфейс: боковая панель, разделы, меню, «О программе», анимации."""
import tkinter as tk
from pathlib import Path

import pytest

from photogrid import anim, icons


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    if tk.TkVersion >= 9.0:
        # tkdnd (перетаскивание файлов) собран под Tk 8.6 — на Tk 9 повторная
        # инициализация обрывает процесс; в поставке программы Tk 8.6
        pytest.skip("tkinterdnd2 не поддерживает Tk 9")
    home = tmp_path_factory.mktemp("home")
    mp = pytest.MonkeyPatch()
    mp.setattr(Path, "home", classmethod(lambda cls: home))
    try:
        from tkinterdnd2 import TkinterDnD
        root = TkinterDnD.Tk()
    except Exception:
        mp.undo()
        pytest.skip("нет дисплея/tkinterdnd2")
    from photogrid.app import App
    root.geometry("1316x872+0+0")
    a = App(root)
    pump(root, 0.3)
    yield a
    anim.set_level("full")
    try:
        root.destroy()
    finally:
        mp.undo()


def pump(root, sec=0.2):
    import time
    end = time.time() + sec
    while time.time() < end:
        root.update()
        time.sleep(0.005)


def test_rail_has_all_sections_and_neon_hues(app):
    for key in ("collage", "templates", "batch", "library", "editor", "tools",
                "plugins", "back"):
        assert key in app.rail_buttons, key
    # Служебные кнопки («Тема», «Настройки», «О программе», «Обновление»,
    # «Админка») вынесены в общее меню — в редакторе их быть не должно.
    assert not ({"theme", "settings", "about", "help", "update", "admin"}
                & set(app.rail_buttons))
    # «Личный кабинет» теперь тоже в хабе, а не в рельсе редактора.
    assert "account" not in app.rail_buttons
    assert app.rail_buttons["templates"].hue == icons.NEON["pink"]


@pytest.mark.parametrize("section", ["templates", "batch", "library", "plugins", "collage"])
def test_every_section_opens(app, section):
    app._set_section(section)
    pump(app.root, 0.25)
    assert app.active_section == section
    assert section in app.views or section == "collage"


def test_actions_do_not_become_active_sections(app):
    app._set_section("collage")
    app._set_section("tools")           # меню, а не раздел
    pump(app.root, 0.2)
    from photogrid import popup
    assert popup._current is not None
    popup.close_current()
    assert app.active_section == "collage"


def test_tools_menu_is_built_from_plugin_actions_without_templates(app):
    from photogrid import popup
    app._open_tools_menu()
    pump(app.root, 0.2)
    labels = [r[2]["label"] for r in popup._current._rows]
    popup.close_current()
    assert any("Подписи" in l for l in labels)
    assert not any("шаблон" in l.lower() for l in labels)


def test_slot_context_menu_opens(app):
    from photogrid import popup

    class E:
        x_root, y_root = 400, 300
    app.on_slot_context_menu(E, 0)
    # меню создаётся синхронно; pump нужен только чтобы окно успело отрисоваться
    assert popup._current is not None
    pump(app.root, 0.2)
    popup.close_current()


def test_about_and_hotkeys_dialogs_build(app):
    from photogrid.screens import about
    for fn in (about.show_about, about.show_hotkeys):
        top = fn(app)
        pump(app.root, 0.3)
        assert top.winfo_exists()
        top.destroy()


def test_hotkeys_table_has_no_duplicates():
    from photogrid.screens import about
    keys = [k for _, rows in about.HOTKEYS for k, _ in rows]
    assert len(keys) == len(set(keys))


def test_animation_levels_change_behaviour(app):
    anim.set_level("off")
    assert not anim.is_enabled() and not anim.effects_enabled()
    done = []
    anim.get(app.root).animate(300, lambda t: None, on_done=lambda: done.append(1))
    assert done == [1]                  # без анимаций завершается сразу
    anim.set_level("soft")
    assert anim.is_enabled() and not anim.effects_enabled()
    anim.set_level("full")
    assert anim.effects_enabled()


def test_config_migrates_old_animations_flag(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    from photogrid import branding
    from photogrid.config import Config
    (tmp_path / f"{branding.APP_CONFIG_DIR}.json").write_text(
        json.dumps({"animations": False}), encoding="utf-8")
    assert Config().data["anim_level"] == "off"
    (tmp_path / f"{branding.APP_CONFIG_DIR}.json").write_text(
        json.dumps({"animations": True, "anim_level": "bogus"}), encoding="utf-8")
    assert Config().data["anim_level"] == "full"


def test_segmented_thumb_reaches_target_and_stays_in_track(app):
    from photogrid.ui_widgets import SegmentedControl
    var = tk.StringVar(value="a")
    seg = SegmentedControl(app.root, app.palette,
                           [("a", "Раз"), ("b", "Два"), ("c", "Три")], variable=var)
    seg.pack()
    pump(app.root, 0.1)
    var.set("c")
    pump(app.root, 0.5)
    x0, x1, _, _ = seg._cells["c"]
    assert abs(seg._tx - x0) < 0.6 and abs(seg._tw - (x1 - x0)) < 0.6
    seg.destroy()


def test_gradient_button_ripple_and_burst_finish_cleanly(app):
    from photogrid.ui_widgets import GradientButton
    hits = []
    b = GradientButton(app.root, app.palette, text="Тест", icon="save",
                       height=40, command=lambda: hits.append(1))
    b.pack()
    pump(app.root, 0.1)
    b.event_generate("<ButtonPress-1>", x=20, y=10)
    pump(app.root, 0.15)
    assert b._ripple is not None or not anim.effects_enabled()
    b.event_generate("<ButtonRelease-1>", x=20, y=10)
    b.burst()
    pump(app.root, 1.0)
    assert b._ripple is None and b._burst_t is None and hits == [1]
    b.destroy()


def test_status_counters_count_up(app):
    bar = app.status_bar
    bar.set_metrics([("отмены", 0), ("плагины", 0)])
    pump(app.root, 0.3)
    bar.set_metrics([("отмены", 0), ("плагины", 40)])
    pump(app.root, 0.15)
    mid = bar._shown.get("плагины", 0)
    assert 0 < mid < 40, mid            # число «накручивается», а не прыгает
    pump(app.root, 1.2)
    assert bar._shown["плагины"] == 40


def test_rail_power_on_returns_to_rest(app):
    btn = app.rail_buttons["library"]
    btn.power_on(0)
    pump(app.root, 1.2)
    assert btn._boost == 0.0


def test_templates_screen_cards_follow_layout(app):
    from photogrid.screens.templates import BUILTIN, _TemplateCard
    app._set_section("templates")
    pump(app.root, 0.3)
    grid_cards = [w for w in _walk(app.views["templates"]) if isinstance(w, _TemplateCard)]
    assert len(grid_cards) >= len(BUILTIN)
    app._set_section("collage")


def _walk(w):
    yield w
    for c in w.winfo_children():
        yield from _walk(c)


# ======================================================================
#  Раздел 12 плана: HUD-каркас редактора фото, сетка, зум, прогресс
# ======================================================================
def _labels(widget):
    return [w.cget("text") for w in _walk(widget)
            if w.winfo_class() == "Label"]


def _reset_photos(app):
    """Вернуть пустой редактор и убрать тосты — чтобы тесты не влияли друг на друга."""
    try:
        app.clear_marks()
    except Exception:
        pass
    if any(app.photos):
        app.photos = [None] * len(app.photos)
        app.captions = [""] * len(app.photos)
        app.selected_slot = None
        app._build_slots()
        app.update_status()
    try:
        app.toasts.clear()
    except Exception:
        pass


def test_editor_uses_ai_hud_shell(app):
    """Шапка «ФОТО», три панели, магентовый активный инструмент, статус."""
    from photogrid.screens import ai_hud as hud

    app._set_section("collage")
    app._set_active_tool("grid")
    pump(app.root, 0.3)

    # палитра редактора — тёмный ai_hud, а не тема хаба
    assert app.palette["bg"] == hud.BG
    assert app.palette["panel"] == hud.PANEL
    assert "ФОТО" in _labels(app.header_panel)
    assert app.header_back_btn.is_enabled()
    assert app.tools_panel.winfo_ismapped()
    assert app.grid_panel.winfo_ismapped()
    assert app.right_panel.winfo_ismapped()

    # активный инструмент — сетка, сегмент и рамка панели магентовые
    assert app.active_tool == "grid"
    assert app.tool_segment.get() == "grid"
    assert app.grid_panel.cget("highlightbackground") == hud.MAGENTA

    app.update_status()
    assert any(key == "готовность" for key, _ in app.status_bar._metrics)
    assert any(key == "фото" for key in _status_texts(app)) or \
        "фото" in app.status_bar._text


def _status_texts(app):
    """Ключи и подписи, которые реально нарисованы в статус-строке."""
    keys = [key for key, _ in app.status_bar._metrics]
    keys.append(app.status_bar._text)
    return keys


def test_editor_keeps_mode_layout_and_quality_settings(app):
    """Режим fit/fill, раскладка и качество по-прежнему пишутся в config."""
    app._set_section("collage")
    old_mode = app.config["mode"]
    old_layout = app.config["layout"]
    old_quality = app.config["quality"]
    try:
        app.mode_var.set("fill")
        pump(app.root, 0.1)
        assert app.config["mode"] == "fill"
        app.mode_var.set(old_mode)
        assert app.config["mode"] == old_mode

        app.layout_var.set("1×1 — одно фото")
        pump(app.root, 0.3)
        assert app.config["layout"] == "1×1 — одно фото"
        assert len(app.photos) == 1 and len(app.slot_widgets) == 1

        app._on_quality_slider(85)
        assert app.config["quality"] == 85
        assert "85" in app.quality_label.cget("text")
    finally:
        app._on_quality_slider(old_quality)
        app.layout_var.set(old_layout)
        pump(app.root, 0.4)
        _reset_photos(app)


def test_grid_drop_highlights_and_places_files(app, tmp_path):
    """DnD прямо в сетку: подсветка ячеек/баннер и раскладка по слотам."""
    from PIL import Image

    paths = []
    for i in range(2):
        path = tmp_path / f"drop_{i}.png"
        Image.new("RGB", (48, 48), (i * 80 + 40, 90, 150)).save(path)
        paths.append(str(path))

    app._set_section("collage")
    app._set_grid_zoom(168)
    _reset_photos(app)
    pump(app.root, 0.2)

    app._on_grid_drop_enter(None)
    assert app._drop_active
    assert all(slot.drop_hint for slot in app.slot_widgets)
    assert app._drop_banner.winfo_manager() == "pack"
    assert app.grid_panel.cget("highlightbackground") == app.palette["magenta"]

    class E:
        data = "{" + paths[0] + "}"

    result = app._on_grid_drop(E())
    pump(app.root, 0.2)
    assert result.lower() == "copy"
    assert app.photos[0] == paths[0]
    assert not app._drop_active
    assert not any(slot.drop_hint for slot in app.slot_widgets)
    assert app._drop_banner.winfo_manager() == ""

    # второй файл — в свободную ячейку (сетка принимает и несколько файлов)
    app.fill_slots([paths[1]], start=None)
    assert paths[1] in app.photos
    _reset_photos(app)


def test_grid_zoom_changes_cell_size_and_label(app):
    """Кнопки «−/+» меняют размер миниатюр и подписи зума."""
    app._set_section("collage")
    app._set_grid_zoom(168)
    assert app.grid_thumb == 168
    assert app.slot_widgets[0].size_px == 168
    assert app.zoom_label.cget("text") == "168 px"

    app._step_zoom(1)
    pump(app.root, 0.15)
    assert app.grid_thumb == 184
    assert app.slot_widgets[0].size_px == 184
    assert app.zoom_chip.label.cget("text") == "184 px"

    for _ in range(20):
        app._step_zoom(-1)
    assert app.grid_thumb == 112                # нижний предел
    for _ in range(20):
        app._step_zoom(1)
    assert app.grid_thumb == 240                # верхний предел
    app._set_grid_zoom(168)
    pump(app.root, 0.2)


def test_export_progress_percent_time_and_open_folder(app, tmp_path, monkeypatch):
    """Индикатор экспорта: проценты, время, «Открыть папку» после финиша."""
    app._set_section("collage")
    out = tmp_path / "collage.jpg"
    app._export_start("Сборка коллажа…")
    assert app._export_active
    app._export_set(40, "Запись файла…")
    assert app.export_percent.cget("text") == "40%"
    assert abs(app.export_bar.get() - 0.4) < 0.01
    assert ":" in app.export_time.cget("text")
    assert not app.open_folder_btn.is_enabled()

    app._export_finish(str(out), "Сохранено: collage.jpg")
    assert app.export_percent.cget("text") == "100%"
    assert app.open_folder_btn.is_enabled()
    assert not app._export_active

    opened = []
    import sys
    import photogrid.app as appmod
    if sys.platform == "win32":
        monkeypatch.setattr(appmod.os, "startfile", opened.append,
                            raising=False)
    else:
        monkeypatch.setattr(appmod.subprocess, "Popen",
                            lambda args, **kw: opened.append(args[1]))
    app.open_export_folder()
    assert opened and opened[0] == str(tmp_path)
    app._export_reset()


def test_selection_counter_and_readiness(app, tmp_path):
    """Чип «выделено N из M» и готовность в статус-строке."""
    from PIL import Image

    app._set_section("collage")
    _reset_photos(app)
    paths = []
    for i in range(len(app.photos)):
        path = tmp_path / f"sel_{i}.png"
        Image.new("RGB", (40, 40), (50, 60 + i * 20, 120)).save(path)
        paths.append(str(path))
    app.photos = list(paths)
    app.captions = [""] * len(paths)
    app._build_slots()
    app.update_status()

    assert app.grid_count_chip.label.cget("text") == \
        f"{len(paths)} / {len(paths)}"
    assert app.readiness_chip.label.cget("text") == "ГОТОВО"
    assert "готовность" in [k for k, _ in app.status_bar._metrics]

    app._mark_click(0)
    assert "выделено 1 из" in app.selection_chip.label.cget("text")
    app._mark_click(1)
    assert "выделено 2 из" in app.selection_chip.label.cget("text")
    app.clear_marks()
    assert "выделено 0 из" in app.selection_chip.label.cget("text")
    _reset_photos(app)


def test_grid_scroll_is_smooth_and_scrollbar_autohides(app):
    """Колесо/клавиши двигают сетку, полоса появляется только при переполнении."""
    app._set_section("collage")
    old_layout = app.config["layout"]
    try:
        app.layout_var.set("3×3 — сетка")
        pump(app.root, 0.4)
        app.root.update_idletasks()
        canvas = app.grid_scroll.canvas
        first, last = canvas.yview()
        assert last - first < 0.999          # 9 ячеек не влезают в высоту
        assert app.grid_scroll.vbar.winfo_ismapped()

        app.grid_scroll.scroll_units(4)
        pump(app.root, 0.3)
        assert canvas.yview()[0] > first     # плавный сдвиг вниз

        app.grid_scroll.scroll_end()
        pump(app.root, 0.2)
        assert canvas.yview()[1] > 0.98
        app.grid_scroll.scroll_home()
        pump(app.root, 0.2)
        assert canvas.yview()[0] < 0.01
    finally:
        app.layout_var.set(old_layout)
        pump(app.root, 0.4)
        _reset_photos(app)


def test_editor_stays_dark_hud_when_hub_theme_is_light(app):
    """Светлая тема хаба не перекрашивает редактор — он всегда ai_hud."""
    from photogrid.screens import ai_hud as hud

    old_theme = app.config["theme"]
    try:
        app.config["theme"] = "light"
        app.reload_ui()
        pump(app.root, 0.5)
        assert app.palette["bg"] == hud.BG
        assert app.palette["surface"] == hud.PANEL
        assert app.header_panel.winfo_exists()
        assert app.grid_panel.winfo_exists() and app.slot_widgets
        assert app.grid_panel.cget("highlightbackground") == hud.MAGENTA
    finally:
        app.config["theme"] = old_theme
        app.reload_ui()
        pump(app.root, 0.4)
