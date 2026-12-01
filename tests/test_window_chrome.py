"""Тёмный заголовок и DPI-awareness: проверки без реального окна.

Главное требование к модулю — на любой платформе и при любой ошибке он
не должен ронять приложение: максимум тихо вернуть False.
"""
import pytest

from photogrid import window_chrome
from photogrid.launcher import hub


def test_ui_scale_counts_96_dpi_as_one():
    class Root:
        def winfo_fpixels(self, spec):
            assert spec == "1i"
            return 96.0

    assert window_chrome.ui_scale(Root()) == 1.0


@pytest.mark.parametrize("dpi, scale", [(120.0, 1.25), (144.0, 1.5), (192.0, 2.0)])
def test_ui_scale_scales_with_dpi(dpi, scale):
    class Root:
        def winfo_fpixels(self, spec):
            return dpi

    assert window_chrome.ui_scale(Root()) == scale


def test_ui_scale_survives_broken_root():
    class Root:
        def winfo_fpixels(self, spec):
            raise RuntimeError("окно уже уничтожено")

    assert window_chrome.ui_scale(Root()) == 1.0


def test_colorref_is_colorref():
    # COLORREF = 0x00BBGGRR
    assert window_chrome._colorref("#0f0f17") == 0x00170F0F
    assert window_chrome._colorref("#ffffff") == 0x00FFFFFF


def test_apply_dark_titlebar_never_raises():
    class Root:
        def winfo_id(self):
            raise RuntimeError("нет окна")

    assert window_chrome.apply_dark_titlebar(Root()) is False


def test_non_windows_short_circuit(monkeypatch):
    monkeypatch.setattr(window_chrome, "_is_windows", lambda: False)
    assert window_chrome.enable_dpi_awareness() is False
    assert window_chrome.apply_dark_titlebar(object()) is False


@pytest.mark.parametrize("n, shape", [
    (1, (1, 1)), (2, (1, 2)),
    (3, (2, 2)), (4, (2, 2)), (5, (2, 3)), (6, (2, 3)),
])
def test_grid_shape_keeps_two_rows_from_three_cards(n, shape):
    assert hub._grid_shape(n) == shape
