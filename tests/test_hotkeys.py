"""Горячие клавиши на любой раскладке."""
import sys
import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace

import pytest

from photogrid import hotkeys


# ======================================================================
#  Определение физической клавиши
# ======================================================================
@pytest.mark.parametrize("keysym,keycode,expect", [
    ("Cyrillic_yeru", 83, "s"),        # Ctrl+Ы → Ctrl+S
    ("Cyrillic_YERU", 83, "s"),        # с Caps Lock / Shift
    ("Cyrillic_es", 67, "c"),
    ("Cyrillic_em", 86, "v"),
    ("Cyrillic_ef", 65, "a"),
    ("Cyrillic_ya", 90, "z"),
    ("Cyrillic_en", 89, "y"),
    ("Cyrillic_u", 69, "e"),
    ("Cyrillic_shcha", 79, "o"),
    ("Cyrillic_be", 188, "comma"),     # Ctrl+Б → Ctrl+,
])
def test_cyrillic_keys_map_to_latin_on_windows(keysym, keycode, expect):
    assert hotkeys.latin_for(keysym, keycode, platform="win32") == expect


@pytest.mark.parametrize("keysym,expect", [
    ("Cyrillic_yeru", "s"), ("Cyrillic_es", "c"), ("Cyrillic_be", "comma"),
    ("Cyrillic_zhe", "semicolon"),
])
def test_table_fallback_for_other_platforms(keysym, expect):
    assert hotkeys.latin_for(keysym, 0, platform="linux") == expect


def test_char_fallback_when_keysym_is_uninformative():
    assert hotkeys.latin_for("Cyrillic_unknown", 0, "ы", platform="linux") == "s"
    assert hotkeys.latin_for("??", 0, "ы", platform="linux") == "s"


def test_windows_unknown_keysym_uses_virtual_key_code():
    # Tk на Windows с Ctrl иногда отдаёт «??» — тогда решает код клавиши
    assert hotkeys.latin_for("??", 83, platform="win32") == "s"
    assert hotkeys.latin_for("Greek_sigma", 83, platform="win32") == "s"
    assert hotkeys.latin_for("??", 190, platform="win32") == "period"


def test_other_latin_layouts_are_not_remapped():
    # QWERTZ/AZERTY: keysym уже латинский — код клавиши игнорируем
    assert hotkeys.latin_for("z", 89, platform="win32") is None
    assert hotkeys.latin_for("comma", 188, platform="win32") is None


@pytest.mark.parametrize("keysym", ["s", "S", "comma", "Delete", "F5", "Return",
                                    "1", "Escape", "Insert", "BackSpace"])
def test_latin_and_special_keys_are_left_alone(keysym):
    assert hotkeys.latin_for(keysym, 83, platform="win32") is None


def test_windows_vk_wins_over_keysym():
    # любая кириллическая клавиша на VK 'S' — это Ctrl+S
    assert hotkeys.latin_for("Cyrillic_yeru", 83, platform="win32") == "s"


# ======================================================================
#  Общая обвязка тестов
# ======================================================================
@pytest.fixture(scope="module")
def tk_root():
    """Один Tk-корень на файл.

    Создавать и уничтожать десятки Tcl-интерпретаторов подряд в этом окружении
    ненадёжно (Tk изредка не успевает инициализироваться). Один корень на все
    тесты стабильнее и быстрее; состояние между тестами очищается.
    """
    try:
        r = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"нет дисплея для Tk: {exc}")
    hotkeys.install(r)
    yield r
    try:
        r.clipboard_clear()
    except tk.TclError:
        pass
    r.destroy()


@pytest.fixture
def root(tk_root):
    # Снимаем привязки, которые тесты вешают на корень, и убираем виджеты.
    for sequence in list(tk_root.bind()):
        try:
            tk_root.unbind(sequence)
        except tk.TclError:
            pass
    for child in list(tk_root.winfo_children()):
        try:
            child.destroy()
        except tk.TclError:
            pass
    try:
        tk_root.clipboard_clear()
    except tk.TclError:
        pass
    tk_root.update()
    yield tk_root


def _press(root, widget, keysym, keycode, state=4):
    """Глобальный обработчик так, как его вызвал бы bind_all."""
    ev = SimpleNamespace(keysym=keysym, keycode=keycode, char="", state=state,
                         widget=widget)
    return root._hotkey_handler(ev)


def _text_press(root, widget, keysym, keycode, state=4):
    """Class-обработчик полей ввода (Entry/Text/TEntry)."""
    ev = SimpleNamespace(keysym=keysym, keycode=keycode, char="", state=state,
                         widget=widget)
    return root._hotkey_text_handler(ev)


def _dispatch(root, widget, keysym, keycode, state=4):
    """Как Tk: сначала class-привязка поля, при «не наше» — глобальная."""
    ev = SimpleNamespace(keysym=keysym, keycode=keycode, char="", state=state,
                         widget=widget)
    result = root._hotkey_text_handler(ev)
    if result == "break":
        return result
    return root._hotkey_handler(ev)


def _focus(widget):
    widget.focus_force()
    widget.update()


def _clipload(root, text):
    try:
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update()
    except tk.TclError:
        pytest.skip("буфер обмена недоступен")


def _clipget(root):
    try:
        return root.clipboard_get()
    except tk.TclError:
        pytest.skip("буфер обмена недоступен")


def _entry(root, text=""):
    ent = tk.Entry(root)
    ent.pack()
    ent.insert(0, text)
    root.update()
    _focus(ent)
    return ent


def _ttk_entry(root, text=""):
    ent = ttk.Entry(root)
    ent.pack()
    ent.insert(0, text)
    root.update()
    _focus(ent)
    return ent


def _text(root, text="", undo=True):
    widget = tk.Text(root, height=4, undo=undo)
    widget.pack()
    widget.insert("1.0", text)
    root.update()
    _focus(widget)
    return widget


# ======================================================================
#  Существующие глобальные сочетания приложения
# ======================================================================
def test_cyrillic_ctrl_triggers_existing_latin_binding(root):
    hits = []
    root.bind("<Control-s>", lambda e: hits.append("s"))
    root.bind("<Control-S>", lambda e: hits.append("S"))
    root.update()
    root.focus_force(); root.update()
    keycode = 83 if sys.platform == "win32" else 0
    r = _press(root, root, "Cyrillic_yeru", keycode)
    root.update()
    assert r == "break" and hits == ["s"]
    r = _press(root, root, "Cyrillic_YERU", keycode, state=4 | 1)   # +Shift
    root.update()
    assert hits == ["s", "S"]


def test_ctrl_v_in_entry_works_on_russian_layout(root):
    ent = _entry(root)
    got = []
    ent.bind("<<Paste>>", lambda e: got.append(1))
    _press(root, ent, "Cyrillic_em", 86 if sys.platform == "win32" else 0)
    root.update()
    assert got, "Ctrl+М должен вызывать вставку"


def test_app_shortcut_wins_over_text_binding(root):
    """Ctrl+S из поля ввода должен сохранять, а не «съедаться» полем."""
    hits = []
    root.bind("<Control-s>", lambda e: hits.append("save"))
    ent = _entry(root, "hi")
    r = _dispatch(root, ent, "Cyrillic_yeru", 83)
    root.update()
    assert r == "break" and hits == ["save"]


def test_shifted_app_shortcut_has_priority_over_editing(root):
    """Ctrl+Shift+C — копирование коллажа, а не текста: приоритет приложения."""
    hits = []
    root.bind("<Control-Shift-C>", lambda e: hits.append("collage"))
    ent = _entry(root, "hello")
    ent.selection_range(0, tk.END)
    _clipload(root, "")
    assert _text_press(root, ent, "Cyrillic_es", 67, state=4 | 1) is None
    r = _press(root, ent, "Cyrillic_es", 67, state=4 | 1)
    root.update()
    assert r == "break" and hits == ["collage"]
    assert _clipget(root) == ""          # текст не копировался


def test_altgr_and_latin_are_not_translated(root):
    alt = 0x20000 if sys.platform == "win32" else 0x8
    assert _press(root, root, "Cyrillic_yeru", 83, state=4 | alt) is None
    assert _press(root, root, "s", 83) is None


def test_install_is_idempotent(root):
    first = root._hotkey_handler
    hotkeys.install(root)
    assert root._hotkey_handler is first


# ======================================================================
#  Поля ввода: copy / paste / cut / select all / undo
# ======================================================================
def test_cyrillic_copy_and_paste_in_entry(root):
    ent = _entry(root, "привет")
    ent.selection_range(0, tk.END)
    _clipload(root, "")
    assert _text_press(root, ent, "Cyrillic_es", 67) == "break"   # Ctrl+С
    root.update()
    assert _clipget(root) == "привет"

    ent.delete(0, tk.END)
    ent.icursor(0)
    assert _text_press(root, ent, "Cyrillic_em", 86) == "break"   # Ctrl+М
    root.update()
    assert ent.get() == "привет"


def test_cyrillic_cut_in_entry(root):
    ent = _entry(root, "abcdef")
    ent.selection_range(0, 3)
    _clipload(root, "")
    assert _text_press(root, ent, "Cyrillic_che", 88) == "break"  # Ctrl+Ч
    root.update()
    assert ent.get() == "def"
    assert _clipget(root) == "abc"


def test_cyrillic_copy_and_paste_in_text(root):
    widget = _text(root, "текст")
    widget.tag_add("sel", "1.0", "end-1c")
    _clipload(root, "")
    assert _text_press(root, widget, "Cyrillic_es", 67) == "break"
    root.update()
    assert _clipget(root) == "текст"

    widget.delete("1.0", tk.END)
    widget.mark_set(tk.INSERT, "1.0")
    assert _text_press(root, widget, "Cyrillic_em", 86) == "break"
    root.update()
    assert widget.get("1.0", "end-1c") == "текст"


def test_cyrillic_cut_in_text(root):
    widget = _text(root, "abcdef")
    widget.tag_add("sel", "1.0", "1.3")
    _clipload(root, "")
    assert _text_press(root, widget, "Cyrillic_che", 88) == "break"
    root.update()
    assert widget.get("1.0", "end-1c") == "def"
    assert _clipget(root) == "abc"


@pytest.mark.parametrize("factory", [_entry, _ttk_entry, _text])
def test_ctrl_a_selects_all(root, factory):
    widget = factory(root, "выделить всё")
    assert _text_press(root, widget, "Cyrillic_ef", 65) == "break"  # Ctrl+Ф
    root.update()
    if isinstance(widget, tk.Text):
        ranges = widget.tag_ranges("sel")
        assert len(ranges) == 2
        assert widget.get(ranges[0], ranges[1]) == "выделить всё"
    else:
        assert widget.selection_present()
        assert widget.selection_get() == "выделить всё"


def test_cyrillic_undo_redo_in_text(root):
    widget = _text(root, "один", undo=True)
    widget.edit_separator()
    widget.insert("end", " два")
    root.update()
    assert widget.get("1.0", "end-1c") == "один два"

    assert _text_press(root, widget, "Cyrillic_ya", 90) == "break"   # Ctrl+Я
    root.update()
    assert widget.get("1.0", "end-1c") == "один"

    assert _text_press(root, widget, "Cyrillic_en", 89) == "break"   # Ctrl+Н
    root.update()
    assert widget.get("1.0", "end-1c") == "один два"


def test_entry_ctrl_z_falls_through_to_app(root):
    """В Entry отмены текста нет — Ctrl+Z должен дойти до приложения."""
    hits = []
    root.bind("<Control-z>", lambda e: hits.append("undo"))
    ent = _entry(root, "text")
    assert _text_press(root, ent, "Cyrillic_ya", 90) is None
    assert _dispatch(root, ent, "Cyrillic_ya", 90) == "break"
    root.update()
    assert hits == ["undo"]


def test_no_double_paste_on_cyrillic_event(root):
    ent = _entry(root)
    _clipload(root, "X")
    pastes = []
    ent.bind("<<Paste>>", lambda e: pastes.append(1), add="+")
    assert _dispatch(root, ent, "Cyrillic_em", 86) == "break"
    root.update()
    assert pastes == [1]
    assert ent.get() == "X"


def test_latin_keys_are_not_double_handled_by_text_binding(root):
    # Латиницу обрабатывают штатные привязки Tk — наш обработчик её не трогает.
    ent = _entry(root, "abc")
    assert _text_press(root, ent, "v", 86) is None
    assert _text_press(root, ent, "c", 67) is None
    assert _text_press(root, ent, "a", 65) is None


# ======================================================================
#  Insert / Backspace (раскладка на них не влияет)
# ======================================================================
def test_shift_insert_pastes(root):
    ent = _entry(root, "abc")
    _clipload(root, "INS")
    ent.event_generate("<KeyPress>", keysym="Insert", state=1)   # Shift
    root.update()
    assert ent.get() == "abcINS"


def test_ctrl_insert_copies(root):
    ent = _entry(root, "abc")
    ent.selection_range(0, tk.END)
    _clipload(root, "")
    ent.event_generate("<KeyPress>", keysym="Insert", state=4)   # Ctrl
    root.update()
    assert _clipget(root) == "abc"


def test_ctrl_backspace_deletes_word(root):
    ent = _entry(root, "hello world")
    ent.icursor(tk.END)
    ent.event_generate("<KeyPress>", keysym="BackSpace", state=4)  # Ctrl
    root.update()
    assert ent.get() == "hello "


def test_ctrl_backspace_deletes_word_in_text(root):
    widget = _text(root, "hello world")
    widget.mark_set(tk.INSERT, "end-1c")
    widget.event_generate("<KeyPress>", keysym="BackSpace", state=4)  # Ctrl
    root.update()
    assert widget.get("1.0", "end-1c") == "hello "


# ======================================================================
#  Реальная доставка событий (keycode, как присылает Windows)
# ======================================================================
@pytest.mark.skipif(sys.platform != "win32", reason="keycode = VK, только Windows")
@pytest.mark.parametrize("keycode,expect_paste", [(86, True)])
def test_keycode_event_pastes_in_entry(root, keycode, expect_paste):
    """VK не зависит от раскладки: Ctrl + keycode=86 — это Ctrl+V."""
    ent = _entry(root, "abc")
    _clipload(root, "VK")
    ent.icursor(tk.END)
    ent.event_generate("<KeyPress>", keycode=keycode, state=4)
    root.update()
    assert (ent.get() == "abcVK") is expect_paste


@pytest.mark.skipif(sys.platform != "win32", reason="keycode = VK, только Windows")
def test_keycode_event_select_all_in_text(root):
    widget = _text(root, "всё")
    widget.event_generate("<KeyPress>", keycode=65, state=4)   # VK_A
    root.update()
    ranges = widget.tag_ranges("sel")
    assert len(ranges) == 2
    selected = widget.get(ranges[0], ranges[1])
    # Наша привязка выделяет «1.0..end-1c», штатная <<SelectAll>> для Text —
    # «1.0..end» (с завершающим переводом строки). Оба варианта — «выделить всё».
    assert "всё" in selected
    assert selected.strip() == "всё"


# ======================================================================
#  Установка привязок
# ======================================================================
@pytest.mark.parametrize("tag", ["Entry", "Text", "TEntry"])
def test_text_class_bindings_installed(root, tag):
    assert root.tk.call("bind", tag, "<Control-KeyPress>")
    assert root.tk.call("bind", tag, "<Control-BackSpace>")


def test_install_text_bindings_on_tree_and_idempotent(root):
    frame = tk.Frame(root)
    frame.pack()
    _entry(frame)
    _text(frame)
    hotkeys.install_text_bindings(frame)
    before = root.tk.call("bind", "Entry", "<Control-KeyPress>")
    hotkeys.install_text_bindings(frame)
    assert root.tk.call("bind", "Entry", "<Control-KeyPress>") == before
    # поля, созданные после установки, тоже покрыты (привязки на классе)
    late = ttk.Entry(frame)
    late.pack()
    late.insert(0, "late")
    root.update()
    _focus(late)
    _clipload(root, "!")
    assert _text_press(root, late, "Cyrillic_em", 86) == "break"
    root.update()
    assert late.get() == "late!"
