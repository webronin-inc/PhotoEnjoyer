"""Генератор документов PhotoEnjoyer: КП и договор.

Публичные подмодули:

* :mod:`photogrid.documents.models` — dataclass'ы и справочники;
* :mod:`photogrid.documents.money` — сумма прописью;
* :mod:`photogrid.documents.templates` — текстовые шаблоны;
* :mod:`photogrid.documents.docx_builder` — сборка DOCX;
* :mod:`photogrid.documents.pdf_export` — DOCX → PDF через Word;
* :mod:`photogrid.documents.panel` — Tkinter-панель.

Тяжёлые зависимости (python-docx, Tkinter, Pillow) подгружаются лениво,
поэтому ``import photogrid.documents`` не требует дисплея.
"""
from __future__ import annotations

__version__ = "1.0"


def __getattr__(name):
    if name in ("docx_builder", "pdf_export", "panel"):
        import importlib
        return importlib.import_module(f"{__name__}.{name}")
    raise AttributeError(name)
