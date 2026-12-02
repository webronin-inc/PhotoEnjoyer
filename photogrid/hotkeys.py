"""Горячие клавиши, не зависящие от раскладки клавиатуры.

Зачем это нужно
---------------
Tk сопоставляет сочетания клавиш по ``keysym``. На русской раскладке Ctrl+S
приходит как «Ctrl + Cyrillic_yeru», а Ctrl+М — как «Ctrl + Cyrillic_em»,
поэтому стандартные привязки ``<Control-s>`` / ``<Control-v>`` и штатные
действия полей ввода (копировать/вставить/вырезать) не срабатывают.

Решение состоит из двух частей:

1. **Поля ввода.** :func:`install_text_bindings` навешивает на классы
   ``Entry``, ``Text``, ``TEntry`` (а также ``Spinbox``/``Combobox`` и, при
   необходимости, конкретные виджеты и их потомков) обработчик
   ``<Control-KeyPress>``. Для «чужих» (не латинских) keysym обработчик
   определяет физическую клавишу и выполняет стандартное действие через
   виртуальные события Tk (``<<Copy>>``, ``<<Paste>>``, ``<<Cut>>``,
   ``<<SelectAll>>``, ``<<Undo>>``, ``<<Redo>>``) — поэтому действие выполняется
   ровно один раз, без «двойной вставки». Ctrl+Backspace (удалить слово) и
   Ctrl+Insert / Shift+Insert (копировать / вставить) поддерживаются отдельно.

2. **Сочетания приложения.** Один глобальный обработчик ловит Ctrl+клавишу,
   определяет, какую латинскую клавишу нажал пользователь, и пересылает в то
   же окно обычное латинское событие — так работают существующие привязки
   ``<Control-s>``, ``<Control-o>``, ``<Control-z>`` и т. п. Если Tk в текущей
   раскладке не умеет синтезировать латинский keysym (``event_generate``
   отвечает «no keycode for keysym»), используется запасной путь: Tcl-скрипт
   найденной привязки выполняется под временным виртуальным событием. Поэтому
   сочетания приложения работают и на старых сборках Tk.

Как определяется клавиша при русской раскладке
----------------------------------------------
На Windows Tk присылает ``event.keycode``, равный виртуальному коду клавиши
(VK), который **не зависит от раскладки**: Ctrl+Ы → ``keycode=83`` (VK_S),
Ctrl+М → 86 (VK_V), Ctrl+С → 67 (VK_C), Ctrl+Ф → 65 (VK_A), Ctrl+Я → 90
(VK_Z), Ctrl+Н → 89 (VK_Y). Поэтому при ``sys.platform == "win32"`` сначала
используется ``keycode``; ``keysym``/``char`` — запасной путь (например, для
X11, где VK нет, а есть таблица ЙЦУКЕН → QWERTY).
"""
import sys
import tkinter as tk

# ЙЦУКЕН → QWERTY по keysym и по символу (на случай, когда keysym неинформативен)
_KEYSYM_TO_LATIN = {
    "cyrillic_shorti": "q", "cyrillic_tse": "w", "cyrillic_u": "e",
    "cyrillic_ka": "r", "cyrillic_ie": "t", "cyrillic_en": "y",
    "cyrillic_ghe": "u", "cyrillic_sha": "i", "cyrillic_shcha": "o",
    "cyrillic_ze": "p", "cyrillic_ha": "bracketleft",
    "cyrillic_hardsign": "bracketright",
    "cyrillic_ef": "a", "cyrillic_yeru": "s", "cyrillic_ve": "d",
    "cyrillic_a": "f", "cyrillic_pe": "g", "cyrillic_er": "h",
    "cyrillic_o": "j", "cyrillic_el": "k", "cyrillic_de": "l",
    "cyrillic_zhe": "semicolon", "cyrillic_e": "apostrophe",
    "cyrillic_ya": "z", "cyrillic_che": "x", "cyrillic_es": "c",
    "cyrillic_em": "v", "cyrillic_i": "b", "cyrillic_te": "n",
    "cyrillic_softsign": "m", "cyrillic_be": "comma", "cyrillic_yu": "period",
    "cyrillic_io": "grave",
}
_CHAR_TO_LATIN = {c: v for c, v in zip(
    "йцукенгшщзхъфывапролджэячсмитьбюё",
    ["q", "w", "e", "r", "t", "y", "u", "i", "o", "p", "bracketleft",
     "bracketright", "a", "s", "d", "f", "g", "h", "j", "k", "l", "semicolon",
     "apostrophe", "z", "x", "c", "v", "b", "n", "m", "comma", "period",
     "grave"])}

# Windows: код клавиши (VK) не зависит от раскладки
_VK_PUNCT = {186: "semicolon", 188: "comma", 190: "period", 191: "slash",
             192: "grave", 219: "bracketleft", 221: "bracketright",
             222: "apostrophe", 189: "minus", 187: "equal", 220: "backslash"}

_SHIFT = 0x0001
_ALT_WIN = 0x20000          # Alt (и AltGr = Ctrl+Alt) на Windows
_ALT_X11 = 0x0008

_FOREIGN_PREFIXES = ("cyrillic", "ukrainian", "serbian", "macedonia", "byelorussian",
                     "greek", "hebrew", "arabic", "thai", "armenian", "georgian",
                     "kana", "hangul", "farsi")

# Классы Tk, у которых есть стандартные виртуальные события правки.
# Entry/Text/TEntry — обязательный минимум; Spinbox/Combobox тоже редактируемые
# поля, и у них есть <<Copy>>/<<Paste>>/<<Cut>>/<<SelectAll>>.
_TEXT_CLASS_TAGS = ("Entry", "Text", "TEntry", "Spinbox", "TCombobox", "TSpinbox")

# «Чужая» Ctrl+<клавиша> → действие в поле ввода.
_EDITING_ACTIONS = {
    "c": "copy",
    "v": "paste",
    "x": "cut",
    "a": "select_all",
    "z": "undo",
    "y": "redo",
}

# Последовательности, которые Tk на Windows и так умеет (через <<Copy>>/
# <<Paste>>/<<SelectAll>>). На других системах их нужно добавить самим.
_INSERT_PASTE_SEQ = "<Shift-Key-Insert>"
_INSERT_COPY_SEQ = "<Control-Key-Insert>"


def _platform():
    return sys.platform


def _is_foreign(keysym):
    """keysym не латинский: «Cyrillic_es», «Greek_sigma», «??» (Tk не распознал)."""
    ks = str(keysym or "")
    if ks in ("", "??") or not ks.isascii():
        return True
    return ks.split("_", 1)[0].lower() in _FOREIGN_PREFIXES


def latin_for(keysym, keycode=0, char="", platform=None):
    """Латинский keysym клавиши или None, если перевод не нужен/невозможен.

    None возвращается и для обычных латинских клавиш — их трогать не надо.
    """
    platform = platform or _platform()
    ks = str(keysym or "")
    if len(ks) == 1 and ks.isascii():
        return None                       # уже латиница (или цифра/знак)
    if not _is_foreign(ks):
        return None                       # Delete, F5, comma, Return, …
    if platform == "win32":               # код клавиши не зависит от раскладки
        if 65 <= keycode <= 90:
            return chr(keycode).lower()
        if keycode in _VK_PUNCT:
            return _VK_PUNCT[keycode]
    got = _KEYSYM_TO_LATIN.get(ks.lower())
    if got:
        return got
    return _CHAR_TO_LATIN.get(str(char or "").lower())


def _alt_down(state):
    mask = _ALT_WIN if _platform() == "win32" else _ALT_X11
    return bool(int(state) & mask)


# ======================================================================
#  Действия в полях ввода
# ======================================================================
def _tags(widget):
    try:
        return tuple(widget.bindtags())
    except (tk.TclError, AttributeError):
        return ()


def _is_text_widget(widget):
    """Виджет (включая ttk.Entry) с текстовой правкой."""
    return any(tag in _TEXT_CLASS_TAGS for tag in _tags(widget))


def _looks_like_text(widget):
    """Запасная проверка для нестандартных «текстовых» классов.

    Отличаем поле ввода от Listbox/Canvas: у них тоже есть get/insert/delete,
    но нет ни selection_range (Entry-подобные), ни тега sel (Text).
    """
    if _is_text_widget(widget):
        return True
    if not all(hasattr(widget, name)
               for name in ("get", "insert", "delete", "index")):
        return False
    return hasattr(widget, "selection_range") or hasattr(widget, "tag_add")


def _virtual_sequences(widget, virtual):
    """Физические последовательности, привязанные к виртуальному событию."""
    try:
        return set(widget.tk.splitlist(widget.tk.call("event", "info", virtual)))
    except tk.TclError:
        return set()


def _has_virtual(widget, virtual):
    for tag in _tags(widget):
        try:
            if str(widget.tk.call("bind", tag, virtual) or "").strip():
                return True
        except tk.TclError:
            pass
    return False


def _fire_virtual(widget, virtual):
    """Выполняет стандартное действие Tk. True, если привязка нашлась."""
    if not _has_virtual(widget, virtual):
        return False
    try:
        widget.event_generate(virtual)
        return True
    except tk.TclError:
        return False


def _delete_selection(widget):
    """Удаляет выделение (для Entry/Text/ttk.Entry). True, если было что удалять."""
    try:
        if widget.selection_present():
            widget.delete(tk.SEL_FIRST, tk.SEL_LAST)
            return True
    except (tk.TclError, AttributeError):
        pass
    try:                                  # Text: выделение — это тег sel
        if widget.tag_ranges("sel"):
            widget.delete(tk.SEL_FIRST, tk.SEL_LAST)
            return True
    except (tk.TclError, AttributeError):
        pass
    return False


def _copy(widget):
    if _fire_virtual(widget, "<<Copy>>"):
        return "break"
    try:
        text = widget.selection_get()
    except (tk.TclError, AttributeError):
        return "break"                    # нечего копировать — всё равно поглощаем
    try:
        widget.clipboard_clear()
        widget.clipboard_append(text)
    except tk.TclError:
        pass
    return "break"


def _paste(widget):
    if _fire_virtual(widget, "<<Paste>>"):
        return "break"
    try:
        text = widget.clipboard_get()
    except tk.TclError:
        return "break"
    _delete_selection(widget)
    try:
        widget.insert(tk.INSERT, text)
    except (tk.TclError, AttributeError):
        pass
    return "break"


def _cut(widget):
    if _fire_virtual(widget, "<<Cut>>"):
        return "break"
    try:
        text = widget.selection_get()
    except (tk.TclError, AttributeError):
        return "break"
    try:
        widget.clipboard_clear()
        widget.clipboard_append(text)
    except tk.TclError:
        pass
    _delete_selection(widget)
    return "break"


def _select_all(widget):
    try:
        widget.selection_range(0, tk.END)     # Entry / ttk.Entry / Spinbox
        return "break"
    except (tk.TclError, AttributeError):
        pass
    try:
        widget.tag_remove("sel", "1.0", tk.END)     # Text
        widget.tag_add("sel", "1.0", "end-1c")
        widget.mark_set(tk.INSERT, "1.0")
        return "break"
    except (tk.TclError, AttributeError):
        _fire_virtual(widget, "<<SelectAll>>")
        return "break"


def _undo(widget):
    """Отмена: у Text есть <<Undo>>; у Entry в Tk 8.6 отмены нет — не мешаем
    приложению обработать Ctrl+Z."""
    if "Text" not in _tags(widget):
        return None
    _fire_virtual(widget, "<<Undo>>")
    return "break"


def _redo(widget):
    if "Text" not in _tags(widget):
        return None
    _fire_virtual(widget, "<<Redo>>")
    return "break"


def _word_span(text):
    """Сколько символов слева от курсора удаляет Ctrl+Backspace."""
    i = len(text)
    while i > 0 and text[i - 1].isspace():
        i -= 1
    while i > 0 and not text[i - 1].isspace():
        i -= 1
    return len(text) - i


def _delete_word(widget):
    if _delete_selection(widget):
        return "break"
    try:
        if "Text" in _tags(widget):
            n = _word_span(widget.get("1.0", tk.INSERT))
            if n:
                widget.delete("insert-%dc" % n, tk.INSERT)
        else:
            idx = int(widget.index(tk.INSERT))
            n = _word_span(widget.get()[:idx])
            if n:
                widget.delete(idx - n, idx)
    except (tk.TclError, AttributeError, ValueError):
        pass
    return "break"


_ACTIONS = {
    "copy": _copy,
    "paste": _paste,
    "cut": _cut,
    "select_all": _select_all,
    "undo": _undo,
    "redo": _redo,
}


def _perform(widget, action):
    fn = _ACTIONS.get(action)
    return fn(widget) if fn is not None else None


def _text_action_for(event):
    """Действие для Ctrl+<клавиша> в поле ввода (или None, если не наше)."""
    state = int(getattr(event, "state", 0) or 0)
    if _alt_down(state):
        return None
    lat = latin_for(getattr(event, "keysym", ""), getattr(event, "keycode", 0),
                    getattr(event, "char", ""))
    if lat is None:
        return None
    action = _EDITING_ACTIONS.get(lat.lower())
    if action is None:
        return None
    if state & _SHIFT:
        # Ctrl+Shift+C/Ctrl+Shift+… в приложении заняты (например, копирование
        # коллажа) — при конфликте приоритет у приложения.
        if lat.lower() in ("c", "v", "x", "a"):
            return None
        if lat.lower() == "z":
            return "redo"
    return action


# ======================================================================
#  Обработчики
# ======================================================================
def _on_text_key(event):
    """Обработчик <Control-KeyPress> на классах/виджетах полей ввода."""
    action = _text_action_for(event)
    if action is None:
        return None
    return _perform(event.widget, action)


def _on_copy_key(event):
    return _copy(event.widget)


def _on_paste_key(event):
    return _paste(event.widget)


def _on_delete_word_key(event):
    return _delete_word(event.widget)


def _on_global_key(event):
    """Глобальный обработчик: переводит Ctrl+<кириллица> в латинское событие."""
    state = int(getattr(event, "state", 0) or 0)
    if _alt_down(state):
        return None
    widget = event.widget
    lat = latin_for(getattr(event, "keysym", ""), getattr(event, "keycode", 0),
                    getattr(event, "char", ""))
    if lat is None:
        return None

    # Поле ввода: правка важнее глобальных сочетаний (если class-привязки
    # почему-то не установлены — например, виджет создан после install()).
    if _is_text_widget(widget):
        action = _text_action_for(event)
        if action is not None:
            acted = _perform(widget, action)
            if acted is not None:
                return acted
            # Entry не умеет отмену — отдаём Ctrl+Z приложению.

    # С Shift Tk присылает заглавный keysym (<Control-S>, <Control-Shift-C>)
    if len(lat) == 1 and state & _SHIFT:
        lat = lat.upper()
    if _dispatch(widget, lat, state):
        return "break"
    return None


def _dispatch(widget, keysym, state):
    """Передаёт латинское событие обычным привязкам Tk."""
    try:
        widget.event_generate("<KeyPress>", keysym=keysym, state=state)
        return True
    except tk.TclError:
        # Tk на Windows в нелатинской раскладке не всегда умеет keysym→keycode
        # («no keycode for keysym "s"»). Тогда выполняем найденный Tcl-скрипт
        # привязки через временное виртуальное событие — подстановки %… сделает
        # сам Tk, как при обычной доставке.
        for sequence in _sequences(keysym, state):
            if _dispatch_via_binding(widget, sequence):
                return True
        return False


def _sequences(keysym, state):
    """Варианты записи привязки: приложение пишет и <Control-S>, и
    <Control-Shift-C>, а Tk хранит их по-разному."""
    if state & _SHIFT:
        return ["<Control-Shift-%s>" % keysym, "<Control-%s>" % keysym]
    return ["<Control-%s>" % keysym]


_alias_counter = 0


def _dispatch_via_binding(widget, sequence):
    """Запасной путь: выполняет существующие привязки для sequence."""
    global _alias_counter
    tags = list(_tags(widget))
    scripts = []
    for tag in tags:
        try:
            script = widget.tk.call("bind", tag, sequence)
        except tk.TclError:
            continue
        if script and str(script).strip():
            scripts.append((tag, script))
    if not scripts:
        return False
    _alias_counter += 1
    alias = "<<HotkeysDispatch%d>>" % _alias_counter
    for tag, script in scripts:
        try:
            widget.tk.call("bind", tag, alias, script)
        except tk.TclError:
            pass
    try:
        widget.event_generate(alias)
    except tk.TclError:
        pass
    finally:
        for tag, _script in scripts:
            try:
                widget.tk.call("bind", tag, alias, "")
            except tk.TclError:
                pass
    return True


# ======================================================================
#  Установка
# ======================================================================
def _bind_text_keys(root, tag):
    """Общие привязки для класса tag (без дублей: вызывается один раз)."""
    root.bind_class(tag, "<Control-KeyPress>", _on_text_key, add="+")
    root.bind_class(tag, "<Control-BackSpace>", _on_delete_word_key, add="+")
    if _INSERT_COPY_SEQ not in _virtual_sequences(root, "<<Copy>>"):
        root.bind_class(tag, "<Control-Insert>", _on_copy_key, add="+")
    if _INSERT_PASTE_SEQ not in _virtual_sequences(root, "<<Paste>>"):
        root.bind_class(tag, "<Shift-Insert>", _on_paste_key, add="+")


def _install_class_bindings(root):
    if getattr(root, "_hotkeys_text_class_installed", False):
        return
    root._hotkeys_text_class_installed = True
    for tag in _TEXT_CLASS_TAGS:
        _bind_text_keys(root, tag)


def _bind_direct(widget):
    if getattr(widget, "_hotkeys_text_bound", False):
        return False
    widget._hotkeys_text_bound = True
    widget.bind("<Control-KeyPress>", _on_text_key, add="+")
    widget.bind("<Control-BackSpace>", _on_delete_word_key, add="+")
    if _INSERT_COPY_SEQ not in _virtual_sequences(widget, "<<Copy>>"):
        widget.bind("<Control-Insert>", _on_copy_key, add="+")
    if _INSERT_PASTE_SEQ not in _virtual_sequences(widget, "<<Paste>>"):
        widget.bind("<Shift-Insert>", _on_paste_key, add="+")
    return True


def _walk(widget):
    yield widget
    try:
        children = widget.winfo_children()
    except (tk.TclError, AttributeError):
        return
    for child in children:
        yield from _walk(child)


def install_text_bindings(widget):
    """Включает копирование/вставку/выделение/отмену в полях ввода.

    Виджет может быть как самим полем (``Entry``/``Text``), так и контейнером
    или корнем окна — тогда обходятся все его потомки. Для стандартных классов
    Tk привязки ставятся на класс (``Entry``/``Text``/``TEntry``), поэтому
    работают и для полей, созданных позже; для нестандартных текстовых классов
    привязки добавляются прямо на виджет. Повторный вызов безопасен.

    Возвращает число найденных текстовых виджетов (для тестов/диагностики).
    """
    root = widget._root() if hasattr(widget, "_root") else widget
    _install_class_bindings(root)
    found = 0
    for w in _walk(widget):
        if not _looks_like_text(w):
            continue
        found += 1
        if not any(tag in _TEXT_CLASS_TAGS for tag in _tags(w)):
            _bind_direct(w)
    return found


def install(root):
    """Включает горячие клавиши на любой раскладке для всего приложения."""
    if getattr(root, "_hotkeys_installed", False):
        return
    root._hotkeys_installed = True
    # Сначала поля ввода: тогда Ctrl+Ы/М/Ч/… не доходят до глобального
    # обработчика и выполняются ровно один раз.
    install_text_bindings(root)
    root._hotkey_handler = _on_global_key        # для тестов
    root._hotkey_text_handler = _on_text_key     # для тестов
    root.bind_all("<Control-KeyPress>", _on_global_key, add="+")
