"""Системный заголовок окна и DPI-awareness для Windows.

Tkinter рисует только клиентскую область, а нативную полосу заголовка
(заголовок + «— □ ✕») рисует Windows — по умолчанию светлой, даже если само
приложение тёмное. Функция :func:`apply_dark_titlebar` переключает её в тёмный
режим через DWM: атрибут ``DWMWA_USE_IMMERSIVE_DARK_MODE``. В Windows 10 1809+
он называется 20, в более старых сборках — 19, поэтому пробуем оба.

Здесь же живёт :func:`enable_dpi_awareness`: без неё при масштабе Windows
125–150 % система растягивает готовый кадр окна битмапом (мыло и несовпадение
координат с мышью). Функцию нужно вызывать ДО создания Tk-корня.

Модуль намеренно не импортирует tkinter: его можно вызывать из точки входа
до загрузки GUI. На не-Windows все функции тихо ничего не делают.
"""
import ctypes
import sys

# ------------------------------------------------------------------ константы
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19
DWMWA_BORDER_COLOR = 34
DWMWA_CAPTION_COLOR = 35
DWMWA_TEXT_COLOR = 36

GWL_STYLE = -16
WS_CAPTION = 0x00C00000

# DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
_DPI_PER_MONITOR_V2 = -4
# PROCESS_PER_MONITOR_DPI_AWARE
_DPI_PER_MONITOR = 2


def _is_windows():
    return sys.platform == "win32"


def _colorref(hex_color):
    """#RRGGBB → COLORREF (0x00BBGGRR), как его ждёт DWM."""
    h = str(hex_color).lstrip("#")
    if len(h) != 6:
        raise ValueError(f"ожидался цвет #RRGGBB, получено {hex_color!r}")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return r | (g << 8) | (b << 16)


# ------------------------------------------------------------------ DPI
def enable_dpi_awareness():
    """Включает per-monitor v2 DPI-awareness (с фолбэками).

    Вызывать до создания Tk-корня. Возвращает True, если режим удалось
    выставить этим вызовом. Если процесс уже был DPI-aware (например, его
    объявил манифест или загрузчик), Windows вернёт ошибку — это нормально,
    просто возвращаем False и не мешаем приложению работать.
    """
    if not _is_windows():
        return False
    try:
        user32 = ctypes.windll.user32
    except Exception:
        return False

    # Windows 10 1703+: per-monitor v2
    try:
        ok = user32.SetProcessDpiAwarenessContext(
            ctypes.c_void_p(_DPI_PER_MONITOR_V2))
        if ok:
            return True
    except Exception:
        pass

    # Windows 8.1+: per-monitor (shcore)
    try:
        shcore = ctypes.windll.shcore
        if shcore.SetProcessDpiAwareness(_DPI_PER_MONITOR) == 0:   # S_OK
            return True
    except Exception:
        pass

    # Windows 7+: system-aware — хуже, но лучше, чем совсем без awareness
    try:
        return bool(user32.SetProcessDPIAware())
    except Exception:
        return False


def ui_scale(root):
    """Масштаб интерфейса от фактического DPI: 1.0 при 96 dpi, 1.5 при 150 %.

    Tk сообщает DPI через ``winfo_fpixels('1i')`` и учитывает ``tk scaling``,
    поэтому этим же способом удобно эмулировать масштаб в тестах/скриншотах.
    """
    try:
        dpi = float(root.winfo_fpixels("1i"))
    except Exception:
        return 1.0
    if dpi <= 0:
        return 1.0
    # округляем до процентов: при 96 dpi получаем ровно 1.0, а не 1.00098
    return round(dpi / 96.0, 2)


# ------------------------------------------------------------------ заголовок
def _window_handle(root):
    """HWND окна, у которого есть системный заголовок.

    У Tk на Windows ``winfo_id()`` может вернуть вложенное окно клиентской
    области, а заголовок рисует родительская обёртка. Поэтому поднимаемся по
    цепочке родителей до окна со стилем WS_CAPTION.
    """
    user32 = ctypes.windll.user32
    hwnd = int(root.winfo_id())
    best = hwnd
    for _ in range(8):
        try:
            style = user32.GetWindowLongW(hwnd, GWL_STYLE)
        except Exception:
            break
        if style & WS_CAPTION:
            best = hwnd
        parent = user32.GetParent(hwnd)
        if not parent or parent == hwnd:
            break
        hwnd = parent
    return best


def _dwm_set(hwnd, attribute, value):
    """Ставит один атрибут DWM. True — Windows приняла значение."""
    try:
        dwmapi = ctypes.windll.dwmapi
        data = ctypes.c_int(int(value))
        res = dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(int(hwnd)), ctypes.c_uint(attribute),
            ctypes.byref(data), ctypes.sizeof(data))
    except Exception:
        return False
    return res == 0


def schedule_dark_titlebar(widget, dark=True, caption_color=None, text_color=None,
                           border_color=None, retries=(60, 250, 700)):
    """Красит титул сейчас и повторяет попытку после того, как окно показалось.

    DWM не принимает атрибут, пока окно ещё не создано и не отрисовано, поэтому
    вызов из конструктора Tk-окна иногда «пролетает» вхолостую: пользователь
    видит светлую полосу. Здесь атрибут ставится немедленно, затем несколько раз
    по таймеру и ещё раз на ``<Map>`` — к этому моменту окно уже существует.
    Возвращает функцию повторного применения.
    """
    options = dict(dark=dark, caption_color=caption_color, text_color=text_color,
                   border_color=border_color)
    pending = []

    def again(*_args):
        try:
            if not widget.winfo_exists():      # окно уже закрыли — молча выходим
                return
        except Exception:
            return
        try:
            apply_dark_titlebar(widget, **options)
        except Exception:
            pass

    def cancel():
        """Снимает ещё не сработавшие повторы (вызывать при закрытии окна)."""
        while pending:
            try:
                widget.after_cancel(pending.pop())
            except Exception:
                pass
        try:
            widget.unbind("<Map>")
        except Exception:
            pass

    again()

    def bind_map():
        again()
        try:
            widget.bind("<Map>", lambda e: again(), add="+")
        except Exception:
            pass

    try:
        widget.after_idle(bind_map)
        for delay in retries:
            pending.append(widget.after(int(delay), again))
    except Exception:
        pass
    return cancel


def apply_dark_titlebar(root, dark=True, caption_color=None, text_color=None,
                        border_color=None):
    """Красит нативную полосу заголовка в тёмный (или обратно в светлый) цвет.

    * ``dark`` — включить тёмный режим DWM (атрибут 20, фолбэк 19).
    * ``caption_color`` / ``text_color`` / ``border_color`` — необязательные
      цвета ``#RRGGBB`` для точного попадания в палитру приложения. Их
      понимает только Windows 11 (атрибуты 35/36/34); на Windows 10 DWM
      просто вернёт ошибку, и это не считается проблемой.

    Возвращает True, если тёмный режим (или запрошенные цвета) применились.
    На не-Windows и при любой ошибке тихо возвращает False — приложение
    продолжает работать со стандартной полосой.
    """
    if not _is_windows():
        return False
    try:
        hwnd = _window_handle(root)
    except Exception:
        return False
    if not hwnd:
        return False

    value = 1 if dark else 0
    applied = False
    for attribute in (DWMWA_USE_IMMERSIVE_DARK_MODE,
                      DWMWA_USE_IMMERSIVE_DARK_MODE_OLD):
        if _dwm_set(hwnd, attribute, value):
            applied = True
            break

    for attribute, color in ((DWMWA_CAPTION_COLOR, caption_color),
                             (DWMWA_TEXT_COLOR, text_color),
                             (DWMWA_BORDER_COLOR, border_color)):
        if color is None:
            continue
        try:
            ref = _colorref(color)
        except ValueError:
            continue
        if _dwm_set(hwnd, attribute, ref):
            applied = True
    return applied
