"""Экспорт DOCX → PDF через Microsoft Word (COM).

Word запускается в отдельном потоке: pythoncom.CoInitialize() вызывается
именно в этом потоке, документ и приложение закрываются в finally, а на
зависание Word есть таймаут. Если Word не установлен, вызывающий код
получает WordUnavailableError и предлагает пользователю только DOCX.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path


__all__ = [
    "WordUnavailableError", "PdfExportError", "word_available", "word_exe",
    "docx_to_pdf",
]


class WordUnavailableError(RuntimeError):
    """Microsoft Word не найден или COM недоступен."""


class PdfExportError(RuntimeError):
    """Word не смог создать PDF."""


_WORD_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft Office\root\Office16\WINWORD.EXE",
    r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
    r"C:\Program Files (x86)\Microsoft Office\Office16\WINWORD.EXE",
    r"C:\Program Files\Microsoft Office\Office16\WINWORD.EXE",
    r"C:\Program Files (x86)\Microsoft Office\Office15\WINWORD.EXE",
    r"C:\Program Files\Microsoft Office\Office15\WINWORD.EXE",
)


def word_exe() -> str:
    """Путь к WINWORD.EXE, если Word установлен в стандартное место."""
    env = os.environ.get("PHOTOENJOYER_WORD_EXE")
    if env and Path(env).exists():
        return env
    for path in _WORD_CANDIDATES:
        if Path(path).exists():
            return path
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Winword.exe"):
            value, _ = winreg.QueryValueEx(winreg, "")
            if value and Path(value).exists():
                return value
    except OSError:
        pass
    return ""


def word_available() -> bool:
    """Можно ли пытаться конвертировать через Word COM."""
    try:
        import win32com.client  # noqa: F401
    except ImportError:
        return False
    if word_exe():
        return True
    try:
        import winreg
        winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"Word.Application\CLSID")
        return True
    except OSError:
        return False


def docx_to_pdf(docx_path, pdf_path, timeout: float = 120.0) -> Path:
    """Конвертировать .docx в .pdf; блокируется до готовности или таймаута."""
    if not word_available():
        raise WordUnavailableError(
            "Microsoft Word не найден. Сохраните документ в Word (.docx) "
            "или установите Word для экспорта в PDF."
        )
    docx_path = Path(docx_path).resolve()
    pdf_path = Path(pdf_path).resolve()
    if not docx_path.exists():
        raise PdfExportError(f"не найден DOCX: {docx_path}")
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    if pdf_path.exists():
        try:
            pdf_path.unlink()
        except OSError:
            pass

    result: dict = {"error": None}
    done = threading.Event()

    def worker():
        word = None
        document = None
        pythoncom = None
        com_ready = False
        try:
            import pythoncom as _pythoncom
            import win32com.client
            pythoncom = _pythoncom
            pythoncom.CoInitialize()
            com_ready = True
            # DispatchEx — отдельный процесс Word, не мешает открытому Word
            word = win32com.client.DispatchEx("Word.Application")
            word.Visible = False
            try:
                word.DisplayAlerts = 0
            except Exception:
                pass
            document = word.Documents.Open(
                str(docx_path), ReadOnly=True, AddToRecentFiles=False,
                ConfirmConversions=False,
            )
            document.ExportAsFixedFormat(
                OutputFileName=str(pdf_path),
                ExportFormat=17,       # wdExportFormatPDF
                OpenAfterExport=False,
                OptimizeFor=0,
                Range=0,               # wdExportAllDocument
                Item=0,                # wdExportDocumentContent
                IncludeDocProps=True,
                KeepIRM=True,
                CreateBookmarks=1,     # wdExportCreateHeadingBookmarks
                DocStructureTags=True,
                BitmapMissingFonts=True,
                UseISO19005_1=False,
            )
        except Exception as exc:       # noqa: BLE001 — текст уйдёт в статус панели
            result["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            try:
                if document is not None:
                    document.Close(SaveChanges=0)
            except Exception:
                pass
            document = None
            try:
                if word is not None:
                    word.Quit()
            except Exception:
                pass
            word = None
            # Ссылки на COM-объекты должны умереть до CoUninitialize, иначе
            # release происходит уже вне инициализированного apartment.
            try:
                import gc
                gc.collect()
            except Exception:
                pass
            if com_ready and pythoncom is not None:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass
            done.set()

    thread = threading.Thread(target=worker, name="docx-to-pdf", daemon=True)
    thread.start()
    if not done.wait(timeout):
        raise PdfExportError(
            f"Word не ответил за {int(timeout)} секунд. Закройте зависшие окна Word "
            "и попробуйте снова."
        )
    thread.join(5.0)
    if result["error"]:
        raise PdfExportError(f"Word не смог создать PDF: {result['error']}")
    if not pdf_path.exists():
        raise PdfExportError("Word завершил работу, но PDF-файл не появился.")
    return pdf_path
