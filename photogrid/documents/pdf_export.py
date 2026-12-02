"""Экспорт DOCX → PDF через Microsoft Word (COM) и сборка приложений.

Word запускается в отдельном потоке: pythoncom.CoInitialize() вызывается
именно в этом потоке, документ и приложение закрываются в finally, а на
зависание Word есть таймаут. Если Word не установлен, вызывающий код
получает WordUnavailableError и предлагает пользователю только DOCX.

``build_pdf_with_appendix()`` добавляет к готовому PDF сканы документов
экспертов (PDF, картинки и DOCX/DOC) и возвращает отчёт о страницах.
"""
from __future__ import annotations

import io
import os
import shutil
import tempfile
import threading
from pathlib import Path


__all__ = [
    "WordUnavailableError", "PdfExportError", "word_available", "word_exe",
    "docx_to_pdf", "build_pdf_with_appendix",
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


# ---------------------------------------------------------------- приложения
# A4 в типографских пунктах и поля 15 мм: к этим размерам приводим картинки,
# чтобы сканы не «прыгали» по размеру от страницы к странице.
_A4_POINTS = (595.28, 841.89)
_APPENDIX_MARGIN_MM = 15.0
_APPENDIX_DPI = 150
# Качество JPEG внутри PDF: скан уже сжат в JPEG, повторное сжатие q75
# добавляет «москитный» шум вокруг букв. q92 сохраняет края читаемыми.
_APPENDIX_JPEG_QUALITY = 92
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png"}


class _SkipAppendix(Exception):
    """Файл приложения пропускаем, но сборку PDF не прекращаем."""


def _pypdf_module():
    """Импортировать pypdf по требованию: панель без приложений живёт и так."""
    try:
        import pypdf  # noqa: PLC0415 — ленивый импорт тяжёлой зависимости
    except ImportError as exc:
        raise PdfExportError(
            "Для сборки PDF с приложениями нужен пакет pypdf. "
            "Установите его: pip install pypdf"
        ) from exc
    return pypdf


def _open_pdf(path):
    """PdfReader по файлу; читаем в память, чтобы не держать файловый дескриптор."""
    pypdf = _pypdf_module()
    data = Path(path).read_bytes()
    if not data.startswith(b"%PDF"):
        raise PdfExportError("файл не является PDF")
    reader = pypdf.PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        # Сканы иногда приходят с пустым паролем-защитой: пробуем открыть.
        try:
            reader.decrypt("")
        except Exception as exc:  # noqa: BLE001 — причина уйдёт в skipped
            raise PdfExportError(f"PDF защищён паролем: {exc}") from exc
    return reader


def _append_pdf_pages(writer, source, readers):
    """Добавить все страницы PDF-файла в общий документ (по порядку)."""
    reader = _open_pdf(source)
    readers.append(reader)  # writer может обращаться к исходному потоку при записи
    pages = list(reader.pages)
    if not pages:
        raise _SkipAppendix("PDF без страниц")
    for page in pages:
        writer.add_page(page)
    return len(pages)


def _image_to_a4_pdf(source, target: Path) -> None:
    """Вписать картинку в A4 (поля 15 мм, по центру, без обрезки) и сохранить PDF."""
    from PIL import Image, ImageOps  # noqa: PLC0415 — нужен только для приложений

    with Image.open(source) as opened:
        image = ImageOps.exif_transpose(opened)  # учитываем поворот камеры/сканера
        image.load()
        if image.mode in ("RGBA", "LA") or (
                image.mode == "P" and "transparency" in image.info):
            rgba = image.convert("RGBA")
            background = Image.new("RGB", rgba.size, "white")
            background.paste(rgba, mask=rgba.getchannel("A"))
            image = background
        else:
            image = image.convert("RGB")
        width, height = image.size
        if width <= 0 or height <= 0:
            raise ValueError("пустое изображение")

        page_w = int(round(_A4_POINTS[0] / 72.0 * _APPENDIX_DPI))
        page_h = int(round(_A4_POINTS[1] / 72.0 * _APPENDIX_DPI))
        margin = int(round(_APPENDIX_MARGIN_MM / 25.4 * _APPENDIX_DPI))
        max_w = max(1, page_w - 2 * margin)
        max_h = max(1, page_h - 2 * margin)
        # Один и тот же коэффициент по обеим осям — пропорции не искажаются.
        # Коэффициент не больше 1: маленький скан не растягиваем и не мылим,
        # он просто останется по центру с увеличенными полями.
        scale = min(max_w / width, max_h / height, 1.0)
        new_w = max(1, int(round(width * scale)))
        new_h = max(1, int(round(height * scale)))
        resampling = getattr(Image, "Resampling", Image)
        resized = image.resize((new_w, new_h), resampling.LANCZOS)
        canvas = Image.new("RGB", (page_w, page_h), "white")
        canvas.paste(resized, ((page_w - new_w) // 2, (page_h - new_h) // 2))
        canvas.save(target, "PDF", resolution=float(_APPENDIX_DPI),
                    quality=_APPENDIX_JPEG_QUALITY)


def _appendix_entry(entry, index: int) -> tuple[Path, str]:
    """Путь и подпись приложения: строка, Path, DocumentRef, dict или (path, caption)."""
    caption = ""
    value = entry
    if isinstance(entry, dict):
        value = entry.get("path") or entry.get("file") or ""
        caption = str(entry.get("caption") or entry.get("label") or "")
    elif isinstance(entry, (tuple, list)) and len(entry) == 2:
        value, caption = entry
        caption = str(caption or "")
    else:
        path_attr = getattr(entry, "path", None)
        if path_attr is not None:
            value = path_attr
            caption = str(getattr(entry, "caption", "") or "")
    if not value:
        raise _SkipAppendix("не указан путь к файлу")
    return Path(str(value)), caption


def _outline_group(path: Path) -> str:
    """Группа закладки — фамилия эксперта из имени файла («Щавелев_Стройтех.png»)."""
    stem = path.stem
    if "_" not in stem:
        return ""
    prefix = stem.split("_", 1)[0].strip()
    return prefix if 0 < len(prefix) <= 40 else ""


def _add_outline_items(writer, items) -> None:
    """Закладки «эксперт → файл»; если pypdf не умеет — молча пропускаем."""
    roots: dict[str, object] = {}
    for label, group, page_index in items:
        parent = None
        if group:
            parent = roots.get(group)
            if parent is None:
                try:
                    parent = writer.add_outline_item(
                        title=group, page_number=page_index)
                except Exception:  # noqa: BLE001 — закладки не критичны для PDF
                    parent = None
                roots[group] = parent
        try:
            writer.add_outline_item(
                title=label, page_number=page_index, parent=parent)
        except TypeError:
            try:
                writer.add_outline_item(label, page_index)
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            pass


def _notify(on_progress, done: int, total: int, message: str) -> None:
    """Сообщить о ходе сборки; ошибки колбэка не должны ломать экспорт."""
    if on_progress is None:
        return
    try:
        on_progress(done, total, message)
        return
    except TypeError:
        pass
    except Exception:  # noqa: BLE001 — пользовательский колбэк
        return
    try:
        on_progress(message)
    except Exception:  # noqa: BLE001
        pass


def build_pdf_with_appendix(
    docx_path, pdf_path, appendix_files, *, on_progress=None,
    timeout: float = 180.0,
) -> dict:
    """DOCX → PDF через Word, затем приложения в порядке выбора.

    Принимает ``appendix_files`` — список абсолютных путей (строки/DocumentRef/
    dict/пары «путь, подпись»). Поддерживаются PDF (страницы подряд), JPG/JPEG/
    PNG (каждая картинка — отдельная страница A4 с полями 15 мм) и DOCX/DOC
    (конвертация через Word). Отсутствующий или битый файл не роняет сборку:
    он попадает в ``skipped``.

    Вся работа идёт в отдельном потоке; по истечении ``timeout`` секунд
    поднимается PdfExportError. ``on_progress(done, total, message)`` —
    необязательный колбэк (можно передать функцию с одним аргументом).

    Возвращает ``{"pages": N, "appended": M, "skipped": [(path, reason), ...]}``.
    """
    pypdf = _pypdf_module()
    docx_path = Path(docx_path).resolve()
    pdf_path = Path(pdf_path).resolve()
    if not docx_path.is_file():
        raise PdfExportError(f"не найден DOCX: {docx_path}")
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    entries = list(appendix_files or ())

    result: dict = {}
    cancel = threading.Event()
    done = threading.Event()

    def worker():
        tmp_dir = Path(tempfile.mkdtemp(prefix="photoenjoyer_appendix_"))
        readers: list = []
        try:
            _notify(on_progress, 0, len(entries), "Конвертируем документ в PDF…")
            base_pdf = tmp_dir / "base.pdf"
            docx_to_pdf(docx_path, base_pdf)

            writer = pypdf.PdfWriter()
            base_reader = _open_pdf(base_pdf)
            readers.append(base_reader)
            for page in base_reader.pages:
                writer.add_page(page)

            outline_items = []
            appended = 0
            skipped: list[tuple[str, str]] = []
            for index, entry in enumerate(entries, 1):
                if cancel.is_set():
                    raise PdfExportError("Сборка PDF с приложениями отменена.")
                try:
                    path, caption = _appendix_entry(entry, index)
                except _SkipAppendix as exc:
                    skipped.append((str(entry), str(exc)))
                    continue
                label = caption or path.stem or path.name
                _notify(on_progress, index, len(entries),
                        f"Приложение {index}/{len(entries)}: {label}")
                try:
                    if not path.exists():
                        raise _SkipAppendix("файл не найден")
                    if not path.is_file():
                        raise _SkipAppendix("это папка, а не файл")
                    suffix = path.suffix.lower()
                    pages_before = len(writer.pages)
                    start_index = pages_before
                    if suffix == ".pdf":
                        _append_pdf_pages(writer, path, readers)
                    elif suffix in _IMAGE_SUFFIXES:
                        page_pdf = tmp_dir / f"image_{index:03d}.pdf"
                        _image_to_a4_pdf(path, page_pdf)
                        _append_pdf_pages(writer, page_pdf, readers)
                    elif suffix in (".docx", ".doc"):
                        if not word_available():
                            raise _SkipAppendix("Microsoft Word недоступен")
                        page_pdf = tmp_dir / f"word_{index:03d}.pdf"
                        docx_to_pdf(path, page_pdf, timeout=110.0)
                        _append_pdf_pages(writer, page_pdf, readers)
                    else:
                        raise _SkipAppendix(
                            f"формат «{suffix or 'без расширения'}» не поддерживается")
                    if len(writer.pages) == pages_before:
                        raise _SkipAppendix("PDF без страниц")
                    appended += 1
                    outline_items.append((label, _outline_group(path), start_index))
                except _SkipAppendix as exc:
                    skipped.append((str(path), str(exc)))
                except Exception as exc:  # noqa: BLE001 — битый файл не должен ронять всё
                    skipped.append((str(path), f"{type(exc).__name__}: {exc}"))

            if cancel.is_set():
                raise PdfExportError("Сборка PDF с приложениями отменена.")
            _add_outline_items(writer, outline_items)
            try:
                if pdf_path.exists():
                    pdf_path.unlink()
                with open(pdf_path, "wb") as stream:
                    writer.write(stream)
            except Exception as exc:
                try:
                    pdf_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise PdfExportError(f"не удалось сохранить PDF: {exc}") from exc

            result.update({
                "pages": len(writer.pages),
                "appended": appended,
                "skipped": skipped,
            })
            _notify(on_progress, len(entries), len(entries),
                    f"PDF готов: {len(writer.pages)} стр.")
        except BaseException as exc:  # noqa: BLE001 — исключение ждёт основной поток
            result["error"] = exc
        finally:
            for reader in readers:
                try:
                    reader.close()
                except Exception:  # noqa: BLE001
                    pass
            shutil.rmtree(tmp_dir, ignore_errors=True)
            done.set()

    thread = threading.Thread(target=worker, name="pdf-with-appendix", daemon=True)
    thread.start()
    finished = done.wait(timeout)
    if not finished:
        cancel.set()
        raise PdfExportError(
            f"Сборка PDF с приложениями не завершилась за {int(timeout)} секунд. "
            "Закройте зависшие окна Word и попробуйте снова."
        )
    thread.join(5.0)
    error = result.get("error")
    if error is not None:
        if isinstance(error, (PdfExportError, WordUnavailableError)):
            raise error
        raise PdfExportError(f"не удалось собрать PDF с приложениями: {error}")
    if "pages" not in result:
        raise PdfExportError("PDF не создан: сборщик завершился без результата.")
    return result
