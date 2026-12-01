"""PhotoGrid — точка входа. Весь код живёт в пакете photogrid."""
import sys

# DPI awareness — ДО импорта tkinter: per-monitor v2 с фолбэками.
# Без этого Windows при 125–150 % растягивает готовое окно битмапом.
from photogrid.window_chrome import enable_dpi_awareness

enable_dpi_awareness()

# UTF-8 для stdout/stderr — чтобы print с "✓"/"✗"/кириллицей
# не падал на русской Windows (cp1251/cp866)
for _stream in ("stdout", "stderr"):
    _s = getattr(sys, _stream, None)
    if _s is not None and hasattr(_s, "reconfigure"):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

from photogrid.app import run

if __name__ == "__main__":
    run()