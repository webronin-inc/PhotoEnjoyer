"""Сборка DOCX КП и договора через python-docx.

Документ повторяет анатомию образцов: таблица-шапка 1×2 с логотипом и
реквизитами, строка «Исх. № … от …» с адресатом, заголовок, вступление,
вопросы, стоимость и срок полужирным, блок экспертов, приложения и подпись.
Договор — разделы 1–7 и таблица реквизитов сторон.

Модуль не импортирует Tkinter и не требует Word: только python-docx.
"""
from __future__ import annotations

import re
from pathlib import Path

from docx import Document
from docx.enum.section import WD_ORIENT
from docx.enum.table import (
    WD_ALIGN_VERTICAL, WD_ROW_HEIGHT_RULE, WD_TABLE_ALIGNMENT,
)
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import nsmap, qn
from docx.shared import Cm, Mm, Pt, RGBColor

from .models import (
    Contract, Firm, Proposal, format_date_dot, signature_asset, stamp_asset,
)
from .templates import (
    CONTRACT_SECTIONS, ELECTRONIC_ITEM, FACSIMILE_ITEM,
)


__all__ = [
    "build_proposal_docx", "build_contract_docx", "build_document",
    "proposal_preview_text", "contract_preview_text",
]

FONT = "Times New Roman"
KP_FONT_SIZE = {"ooo": 13.5, "ano": 12.5, "ip": 14.0}
CONTRACT_FONT_SIZE = 12.0
KP_LINE_SPACING = {"ooo": 1.15, "ano": 1.15, "ip": 1.15}

# Ширины картинок в месте подписи (мм). Подпись лежит на линии
# «____________», печать стоит поверх подписи и закрывает её
# левую/центральную часть; справа остаётся читаемый хвост росчерка,
# ФИО справа не перекрывается. Для договора размеры крупнее.
SIGNATURE_WIDTH_MM = 36
STAMP_WIDTH_MM = 37
KP_SIGNATURE_WIDTH_MM = 27
KP_STAMP_WIDTH_MM = 31
# Длина линии «____________» в подписи (мм): как в образцах заказчика.
SIGNATURE_LINE_MM = 42.0
# Доля росчерка, остающаяся справа от печати (хвост подписи).
SIGNATURE_TAIL = 0.30
# Сдвиг подписи к середине линии: доля её длины, на которую отступает левый
# край росчерка. 0,22 — «чуть отцентровать»: не у края, но и не по центру.
SIGNATURE_START_RATIO = 0.22
# Минимальный зазор (мм) от правого края подписи до ФИО. В договоре росчерк
# почти во всю линию, поэтому сдвиг упирается в этот зазор, а не в 20–25 %.
SIGNATURE_NAME_CLEARANCE_MM = 2.0
# Высота блока подписи: строка у нижнего края, над ней подпись и печать.
KP_SIGNATURE_BLOCK_MM = 28
CONTRACT_SIGNATURE_BLOCK_MM = 34
# Зазор между линией «____________» и ФИО (мм): хватает печати, но имя
# не отрывается от линии.
SIGNATURE_NAME_GAP_MM = 3.5


# ------------------------------------------------------------------ низкий уровень
def _set_run_font(run, size, bold=None, italic=None, color=None, underline=None):
    run.font.name = FONT
    run.font.size = Pt(size)
    if bold is not None:
        run.bold = bold
    if italic is not None:
        run.italic = italic
    if underline is not None:
        run.underline = underline
    if color:
        run.font.color.rgb = RGBColor.from_string(color.replace("#", "").upper())
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        rfonts.set(qn(attr), FONT)
    return run


def _add_run(paragraph, text, size, bold=False, italic=False, underline=False,
             color=None, caps=False):
    run = paragraph.add_run(str(text))
    _set_run_font(run, size, bold=bold, italic=italic, color=color, underline=underline)
    if caps:
        run.font.all_caps = True
    return run


def _set_char_spacing(run, points):
    """Разрядка в пунктах (w:spacing задаётся в twips)."""
    rpr = run._element.get_or_add_rPr()
    spacing = OxmlElement("w:spacing")
    spacing.set(qn("w:val"), str(int(points * 20)))
    rpr.append(spacing)


def _para(container, text="", size=None, bold=False, italic=False, align=None,
          first_line=None, space_before=0, space_after=0, line=1.0,
          color=None, keep_with_next=False):
    paragraph = container.add_paragraph()
    fmt = paragraph.paragraph_format
    if align is not None:
        paragraph.alignment = align
    if first_line is not None:
        fmt.first_line_indent = Cm(first_line)
    fmt.space_before = Pt(space_before)
    fmt.space_after = Pt(space_after)
    fmt.line_spacing = line
    if keep_with_next:
        fmt.keep_with_next = True
    if text:
        _add_run(paragraph, text, size or 12, bold=bold, italic=italic, color=color)
    return paragraph


def _cell_paragraph(cell, first=True):
    if first:
        paragraph = cell.paragraphs[0]
        for child in list(paragraph._p):
            paragraph._p.remove(child)
        return paragraph
    return cell.add_paragraph()


def _no_borders(table):
    tbl_pr = table._tbl.tblPr
    borders = tbl_pr.find(qn("w:tblBorders"))
    if borders is None:
        borders = OxmlElement("w:tblBorders")
        tbl_pr.append(borders)
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        element = OxmlElement(f"w:{edge}")
        element.set(qn("w:val"), "nil")
        borders.append(element)


def _fixed_table(table, widths):
    """Жёсткие ширины колонок — иначе Word пересчитывает шапку по контенту."""
    table.autofit = False
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl_pr = table._tbl.tblPr
    if tbl_pr.find(qn("w:tblLayout")) is None:
        layout = OxmlElement("w:tblLayout")
        layout.set(qn("w:type"), "fixed")
        tbl_pr.append(layout)
    for row in table.rows:
        for index, cell in enumerate(row.cells):
            if index < len(widths):
                cell.width = Cm(widths[index])
    for index, column in enumerate(table.columns):
        if index < len(widths):
            column.width = Cm(widths[index])


def _cell_margins(table, top=0, bottom=0, left=0, right=0):
    tbl_pr = table._tbl.tblPr
    mar = OxmlElement("w:tblCellMar")
    for name, value in (("top", top), ("left", left), ("bottom", bottom), ("right", right)):
        node = OxmlElement(f"w:{name}")
        node.set(qn("w:w"), str(int(Cm(value).twips)))
        node.set(qn("w:type"), "dxa")
        mar.append(node)
    tbl_pr.append(mar)


def _doc_defaults(document, size):
    style = document.styles["Normal"]
    style.font.name = FONT
    style.font.size = Pt(size)
    rpr = style.element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        rfonts.set(qn(attr), FONT)
    fmt = style.paragraph_format
    fmt.space_before = Pt(0)
    fmt.space_after = Pt(0)
    fmt.line_spacing = 1.0


def _setup_section(document, firm: Firm, contract=False):
    section = document.sections[0]
    section.orientation = WD_ORIENT.PORTRAIT
    section.page_width = Cm(21.0)
    section.page_height = Cm(29.7)
    margins = {
        "ooo": (2.75, 1.5, 1.5, 1.5),
        "ano": (2.75, 1.25, 2.0, 1.5),
        "ip": (3.0, 1.75, 2.0, 2.0),
    }.get(firm.key, (2.5, 1.5, 1.5, 1.5))
    if contract:
        margins = (2.0, 1.5, 1.5, 1.5)
    section.left_margin = Cm(margins[0])
    section.right_margin = Cm(margins[1])
    section.top_margin = Cm(margins[2])
    section.bottom_margin = Cm(margins[3])
    section.header_distance = Cm(0.5)
    section.footer_distance = Cm(0.5)
    return 21.0 - margins[0] - margins[1]


def _text_width(firm: Firm, contract=False) -> float:
    margins = {
        "ooo": (2.75, 1.5),
        "ano": (2.75, 1.25),
        "ip": (3.0, 1.75),
    }.get(firm.key, (2.5, 1.5))
    if contract:
        margins = (2.0, 1.5)
    return 21.0 - margins[0] - margins[1]


def _wrap_words(text, max_len=34):
    words = text.split()
    lines, current = [], ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if len(candidate) > max_len and current:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


# ------------------------------------------------------------------ подпись и печать
def _add_inline_picture(paragraph, path, width_mm):
    """Встроенная картинка; возвращает её ``wp:inline`` (размер + картинка)."""
    run = paragraph.add_run()
    shape = run.add_picture(str(path), width=Mm(width_mm))
    return shape._inline


_WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"


def _add_floating_picture(paragraph, path, width_mm, x_mm, y_mm, behind=False,
                          in_textbox=False, align="top"):
    """Картинка «поверх текста» с точным смещением от абзаца.

    python-docx умеет только inline-картинки; подпись и печать должны лежать на
    строке и перекрывать друг друга, поэтому inline заменяем на ``wp:anchor`` с
    ``wrapNone``. Координаты: X — от колонки (в ячейке таблицы — от её левого
    края), Y — от верха абзаца. ``align`` говорит, что означает Y: верх картинки
    (``top``), её низ (``bottom``) или её середина (``center``).

    ``in_textbox=True`` кладёт картинку в невидимое плавающее текстовое поле: для
    Word это тот же ``wp:anchor``/``wrapNone``, но картинка остаётся
    inline-фигурой внутри поля. Так она не расширяет строку, а документ
    сохраняет прежнее число ``inline_shapes`` (на это опираются тесты).
    """
    inline = _add_inline_picture(paragraph, path, width_mm)
    drawing = inline.getparent()          # w:drawing внутри w:r
    children = {child.tag.split("}")[-1]: child for child in list(inline)}
    height_mm = int(children["extent"].get("cy")) / 36000.0
    if align == "bottom":
        y_mm -= height_mm
    elif align == "center":
        y_mm -= height_mm / 2.0

    anchor = OxmlElement("wp:anchor")
    for name, value in (
        ("distT", "0"), ("distB", "0"), ("distL", "0"), ("distR", "0"),
        ("simplePos", "0"), ("relativeHeight", "251658240"),
        ("behindDoc", "1" if behind else "0"), ("locked", "0"),
        ("layoutInCell", "1"), ("allowOverlap", "1"),
    ):
        anchor.set(name, value)

    # Word без wp:simplePos и wp:effectExtent считает документ повреждённым
    # (проверено открытием через COM) — поэтому повторяем структуру Word.
    simple_pos = OxmlElement("wp:simplePos")
    simple_pos.set("x", "0")
    simple_pos.set("y", "0")
    anchor.append(simple_pos)

    position_h = OxmlElement("wp:positionH")
    position_h.set("relativeFrom", "column")
    offset_h = OxmlElement("wp:posOffset")
    offset_h.text = str(int(Mm(x_mm).emu))
    position_h.append(offset_h)
    anchor.append(position_h)

    position_v = OxmlElement("wp:positionV")
    position_v.set("relativeFrom", "paragraph")
    offset_v = OxmlElement("wp:posOffset")
    offset_v.text = str(int(Mm(y_mm).emu))
    position_v.append(offset_v)
    anchor.append(position_v)

    if in_textbox:
        # картинка остаётся внутри wp:inline, поэтому размеры/эффекты копируем,
        # а не переносим — иначе inline останется без wp:extent и Word не откроет
        extent = OxmlElement("wp:extent")
        for attr in ("cx", "cy"):
            extent.set(attr, children["extent"].get(attr))
        anchor.append(extent)
        effect = OxmlElement("wp:effectExtent")
        for edge in ("l", "t", "r", "b"):
            effect.set(edge, "0")
        anchor.append(effect)
    else:
        anchor.append(children["extent"])
        if "effectExtent" in children:
            anchor.append(children["effectExtent"])
        else:
            effect = OxmlElement("wp:effectExtent")
            for edge in ("l", "t", "r", "b"):
                effect.set(edge, "0")
            anchor.append(effect)
    anchor.append(OxmlElement("wp:wrapNone"))

    if in_textbox:
        nsmap.setdefault("wps", _WPS_NS)
        drawing.remove(inline)
        doc_pr = OxmlElement("wp:docPr")
        doc_pr.set("id", str(paragraph.part.next_id))
        doc_pr.set("name", "Подпись")
        anchor.append(doc_pr)
        anchor.append(OxmlElement("wp:cNvGraphicFramePr"))

        graphic = OxmlElement("a:graphic")
        graphic_data = OxmlElement("a:graphicData")
        graphic_data.set("uri", _WPS_NS)
        wsp = OxmlElement("wps:wsp")
        cnv = OxmlElement("wps:cNvSpPr")
        cnv.set("txBox", "1")
        wsp.append(cnv)
        sp_pr = OxmlElement("wps:spPr")
        xfrm = OxmlElement("a:xfrm")
        off = OxmlElement("a:off")
        off.set("x", "0")
        off.set("y", "0")
        xfrm.append(off)
        ext = OxmlElement("a:ext")
        ext.set("cx", children["extent"].get("cx"))
        ext.set("cy", children["extent"].get("cy"))
        xfrm.append(ext)
        sp_pr.append(xfrm)
        geometry = OxmlElement("a:prstGeom")
        geometry.set("prst", "rect")
        geometry.append(OxmlElement("a:avLst"))
        sp_pr.append(geometry)
        sp_pr.append(OxmlElement("a:noFill"))        # без заливки
        line = OxmlElement("a:ln")
        line.append(OxmlElement("a:noFill"))         # и без рамки
        sp_pr.append(line)
        wsp.append(sp_pr)

        txbx = OxmlElement("wps:txbx")
        content = OxmlElement("w:txbxContent")
        inner_p = OxmlElement("w:p")
        inner_ppr = OxmlElement("w:pPr")
        spacing = OxmlElement("w:spacing")
        spacing.set(qn("w:before"), "0")
        spacing.set(qn("w:after"), "0")
        spacing.set(qn("w:line"), "240")
        spacing.set(qn("w:lineRule"), "auto")
        inner_ppr.append(spacing)
        inner_p.append(inner_ppr)
        inner_r = OxmlElement("w:r")
        inner_drawing = OxmlElement("w:drawing")
        inner_drawing.append(inline)
        inner_r.append(inner_drawing)
        inner_p.append(inner_r)
        content.append(inner_p)
        txbx.append(content)
        wsp.append(txbx)

        body_pr = OxmlElement("wps:bodyPr")
        for name, value in (
            ("rot", "0"), ("vert", "horz"), ("wrap", "square"),
            ("lIns", "0"), ("tIns", "0"), ("rIns", "0"), ("bIns", "0"),
            ("anchor", "t"), ("anchorCtr", "0"),
        ):
            body_pr.set(name, value)
        body_pr.append(OxmlElement("a:noAutofit"))
        wsp.append(body_pr)

        graphic_data.append(wsp)
        graphic.append(graphic_data)
        anchor.append(graphic)
    else:
        if "docPr" in children:
            anchor.append(children["docPr"])
        anchor.append(OxmlElement("wp:cNvGraphicFramePr"))
        if "graphic" in children:
            drawing.remove(inline)
            anchor.append(children["graphic"])

    # inline лежит внутри w:drawing; там же по схеме должен быть wp:anchor
    drawing.append(anchor)
    return anchor


def _signature_line_prefix(size, target_mm=SIGNATURE_LINE_MM):
    """Линия «____» нужной длины (0,5 em на знак) для данного кегля."""
    char_mm = 0.5 * size * 0.3528
    count = max(6, int(round(target_mm / char_mm)))
    return "_" * count + " "


def _signature_line_cell_mm(prefix, size):
    """Ширина ячейки под линию: «____» (0,5 em на знак) + зазор до ФИО."""
    underscores = len((prefix or "").strip())
    return 0.5 * size * 0.3528 * underscores + SIGNATURE_NAME_GAP_MM


def _signature_name_cell_mm(text, size):
    """Ширина ячейки ФИО с запасом, чтобы имя не переносилось на вторую строку."""
    return max(18.0, len(text or "") * 0.55 * size * 0.3528 + 2.0)


def _add_signature_cell(line_cell, name_cell, firm, size, line_text, *,
                        prefix="____________ ", with_line=True,
                        line_cell_mm=0.0,
                        signature_width_mm=SIGNATURE_WIDTH_MM,
                        stamp_width_mm=STAMP_WIDTH_MM,
                        line_spacing=1.0):
    """Блок «подпись + печать»: подпись лежит на линии, печать поверх подписи.

    Линия «____________» стоит в отдельной ячейке слева, ФИО — в ячейке справа.
    Левый край ячейки линии и есть начало строки, поэтому смещения картинок
    считаются от него и не зависят от ширины ФИО.

    Подпись — плавающая картинка (``wp:anchor``, ``wrapNone``): её низ лежит на
    линии, начало — ближе к середине линии, а не у её края. Печать — тоже
    плавающая, по центру росчерка; её правый край остаётся до ФИО, чтобы имя
    было читаемым.

    Если картинок ещё нет (их готовит другой модуль), печатается только
    текстовая строка — документ собирается без ошибок.

    Возвращает компенсацию (мм) высоты абзаца с плавающими картинками: её нужно
    добавить как отступ снизу последнему абзацу соседней ячейки (должность в КП),
    чтобы текст слева стоял на одной линии с подписью.
    """
    line_cell.vertical_alignment = WD_ALIGN_VERTICAL.BOTTOM
    name_cell.vertical_alignment = WD_ALIGN_VERTICAL.BOTTOM

    line_paragraph = _cell_paragraph(line_cell, True)
    line_paragraph.paragraph_format.space_before = Pt(0)
    line_paragraph.paragraph_format.space_after = Pt(0)
    line_paragraph.paragraph_format.line_spacing = line_spacing
    if with_line:
        _add_run(line_paragraph, prefix, size)

    name_paragraph = _cell_paragraph(name_cell, True)
    name_paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
    name_paragraph.paragraph_format.space_before = Pt(0)
    name_paragraph.paragraph_format.space_after = Pt(0)
    name_paragraph.paragraph_format.line_spacing = line_spacing
    _add_run(name_paragraph, line_text, size)

    signature = signature_asset()
    if not signature:
        return 0.0
    # От верха абзаца до видимой линии «____________» — примерно 0,38 мм на
    # пункт кегля (замерено по PDF Word). Прибавляем 1 мм: подпись заходит на
    # линию, а не висит над ней.
    line_mm = 0.38 * size + 1.0
    # Левый край росчерка — не у начала «____________», а ближе к её середине:
    # 20–25 % длины линии. В договоре подпись шире линии, поэтому сдвиг
    # ограничиваем зазором до ФИО, иначе росчерк почти коснётся имени.
    signature_x_mm = 0.5
    if with_line and line_cell_mm > SIGNATURE_NAME_GAP_MM:
        line_length_mm = line_cell_mm - SIGNATURE_NAME_GAP_MM
        signature_x_mm = min(
            line_length_mm * SIGNATURE_START_RATIO,
            line_cell_mm - SIGNATURE_NAME_CLEARANCE_MM - signature_width_mm)
        signature_x_mm = max(0.5, signature_x_mm)
    try:
        signature_anchor = _add_floating_picture(
            line_paragraph, signature, signature_width_mm,
            x_mm=signature_x_mm, y_mm=line_mm, align="bottom", in_textbox=True)
        signature_height_mm = int(
            signature_anchor.find(qn("wp:extent")).get("cy")) / 36000.0
    except Exception:
        # файл могли недописать/повредить — остаётся текстовая подпись
        return 0.0
    stamp = stamp_asset(firm)
    if not stamp:
        return 0.0
    try:
        # правый край печати — над средней частью росчерка: справа остаётся
        # читаемый хвост подписи, а левый край уходит за начало линии в пустое
        # поле. Страховка: правый край не заходит в ячейку ФИО.
        stamp_y_mm = line_mm - signature_height_mm / 2.0
        stamp_x_mm = min(
            signature_x_mm + signature_width_mm * (1.0 - SIGNATURE_TAIL)
            - stamp_width_mm,
            line_cell_mm - 1.5 - stamp_width_mm)
        stamp_anchor = _add_floating_picture(
            line_paragraph, stamp, stamp_width_mm,
            x_mm=stamp_x_mm, y_mm=stamp_y_mm, align="center")
        # печать рисуется поверх подписи, а не под ней
        stamp_anchor.set("relativeHeight", "251658241")
        stamp_height_mm = int(
            stamp_anchor.find(qn("wp:extent")).get("cy")) / 36000.0
    except Exception:
        return 0.0
    # Word резервирует под плавающие картинки высоту до их нижнего края, и текст
    # строки поднимается над нижним краем ячейки (а ФИО остаётся внизу). Гасим
    # это отступом снизу у ФИО — имя встаёт на одну линию с «____________».
    reserved_mm = stamp_y_mm + stamp_height_mm / 2.0
    compensation_mm = max(0.0, reserved_mm - 0.392 * size)
    name_paragraph.paragraph_format.space_after = Pt(
        compensation_mm * 72.0 / 25.4)
    return compensation_mm


# ------------------------------------------------------------------ шапка
def _add_header(document, firm: Firm, size, text_width):
    table = document.add_table(rows=1, cols=2)
    _no_borders(table)
    logo_width = firm.logo_width_cm
    left_width = logo_width + 1.4
    _fixed_table(table, [left_width, text_width - left_width])
    _cell_margins(table, 0, 0, 0, 0)

    left, right = table.rows[0].cells
    left.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
    right.vertical_alignment = WD_ALIGN_VERTICAL.CENTER

    paragraph = _cell_paragraph(left)
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    if firm.logo_path and Path(firm.logo_path).exists():
        run = paragraph.add_run()
        run.add_picture(str(firm.logo_path), width=Cm(logo_width))
    else:
        _add_run(paragraph, firm.label, size + 1, bold=True)

    first = True
    if firm.key == "ooo":
        brand = firm.brand_line or firm.short_name
        inner = brand.strip("«»")
        lines = _wrap_words(inner, 26)
        for index, line in enumerate(lines):
            p = _cell_paragraph(right, first)
            first = False
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p.paragraph_format.space_after = Pt(0)
            text = ("«" if index == 0 else "") + line + ("»" if index == len(lines) - 1 else "")
            run = _add_run(p, text, size, bold=False)
            run.font.all_caps = True
            _set_char_spacing(run, 1.4)
    elif firm.key == "ip":
        p = _cell_paragraph(right, True)
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _add_run(p, firm.brand_line or "Экспертиза и оценка", size + 5.5,
                 bold=True, italic=True, color="#2F5597")
        p = _cell_paragraph(right, False)
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _add_run(p, "ИНДИВИДУАЛЬНЫЙ ПРЕДПРИНИМАТЕЛЬ ЩАВЕЛЕВА Е.Н.", size - 3.5, bold=False)
        first = False
    else:
        for line in firm.header_name_lines:
            p = _cell_paragraph(right, first)
            first = False
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            _add_run(p, line, size + 0.5, bold=True, italic=True)

    for line in firm.header_requisites:
        p = _cell_paragraph(right, first)
        first = False
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_before = Pt(1)
        _add_run(p, line, 9, italic=(firm.key == "ano"))


def _add_addressee(document, proposal: Proposal, size, text_width):
    table = document.add_table(rows=1, cols=2)
    _no_borders(table)
    left_width = text_width * 0.44
    _fixed_table(table, [left_width, text_width - left_width])
    left, right = table.rows[0].cells
    left.vertical_alignment = WD_ALIGN_VERTICAL.TOP

    p = _cell_paragraph(left)
    date_text = format_date_dot(proposal.out_date)
    _add_run(p, f"Исх. № {proposal.out_no} от {date_text} г.", size)
    p.paragraph_format.space_after = Pt(0)

    first = True
    for line in proposal.addressee_lines:
        p = _cell_paragraph(right, first)
        first = False
        p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        p.paragraph_format.space_after = Pt(0)
        _add_run(p, line, size)


def _add_city_date(document, contract: Contract, size, text_width):
    table = document.add_table(rows=1, cols=2)
    _no_borders(table)
    _fixed_table(table, [text_width * 0.45, text_width * 0.55])
    left, right = table.rows[0].cells
    p = _cell_paragraph(left)
    _add_run(p, contract.city, size)
    p = _cell_paragraph(right)
    p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    _add_run(p, contract.date_long, size)


# ------------------------------------------------------------------ КП
def _add_kp_body(document, proposal: Proposal, size, line):
    justify = WD_ALIGN_PARAGRAPH.JUSTIFY

    p = _para(document, proposal.compose_intro(), size, align=justify,
              first_line=1.0, space_before=4, space_after=4, line=line)
    # каждый вопрос — отдельный абзац со своим номером и отступом;
    # длинный вопрос переносится внутри абзаца, пустые строки уже отброшены
    for line_text in proposal.numbered_questions():
        _para(document, line_text, size, align=justify, first_line=1.0,
              space_after=2, line=line)

    prefix, strong, suffix = proposal.price_parts
    p = document.add_paragraph()
    p.alignment = justify
    p.paragraph_format.first_line_indent = Cm(1.0)
    p.paragraph_format.space_before = Pt(4)
    p.paragraph_format.space_after = Pt(4)
    p.paragraph_format.line_spacing = line
    _add_run(p, prefix, size)
    _add_run(p, strong, size, bold=True)
    _add_run(p, suffix, size)

    prefix, strong = proposal.term_parts
    p = document.add_paragraph()
    p.alignment = justify
    p.paragraph_format.first_line_indent = Cm(1.0)
    p.paragraph_format.space_after = Pt(3)
    p.paragraph_format.line_spacing = line
    _add_run(p, prefix, size)
    _add_run(p, strong, size, bold=True)

    credentials = proposal.effective_credentials
    if proposal.experts or credentials:
        p = document.add_paragraph()
        p.alignment = justify
        p.paragraph_format.first_line_indent = Cm(1.0)
        p.paragraph_format.space_before = Pt(4)
        p.paragraph_format.space_after = Pt(2)
        p.paragraph_format.line_spacing = line
        _add_run(p, proposal.experts_header, size, bold=True, underline=True)
        for credential in credentials:
            _add_expert_paragraph(document, credential, size, line)

    if proposal.sro_line:
        _para(document, proposal.sro_line, size, align=justify, first_line=1.0,
              space_before=4, space_after=0, line=line)

    attachments = proposal.effective_attachments
    if attachments:
        header = _para(document, proposal.effective_attachments_header, size,
                       bold=True, align=justify, first_line=1.0,
                       space_before=4, space_after=0, line=line)
        header.paragraph_format.keep_with_next = True
        for item in attachments:
            p = _para(document, item, size, align=justify, first_line=1.0,
                      space_after=0, line=line)
            # «Приложения:» не должно остаться без подписи на пустой странице
            p.paragraph_format.keep_with_next = True

    if proposal.effective_signature_prefix:
        _add_kp_signature_with_prefix(document, proposal, size, line)
    else:
        _add_signature(document, proposal, size, line)


def _add_expert_paragraph(document, credential, size, line):
    text = (credential or "").strip()
    if not text:
        return
    p = document.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    p.paragraph_format.first_line_indent = Cm(1.0)
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(0)
    p.paragraph_format.line_spacing = line
    if text.startswith("- "):
        text = text[2:]
    if text.startswith("-"):
        text = text[1:].lstrip()
    if " - " in text:
        name, tail = text.split(" - ", 1)
        _add_run(p, "- ", size)
        _add_run(p, name, size, bold=True, underline=True)
        _add_run(p, " - " + tail, size)
    elif " – " in text:
        name, tail = text.split(" – ", 1)
        _add_run(p, "- ", size)
        _add_run(p, name, size, bold=True, underline=True)
        _add_run(p, " – " + tail, size)
    else:
        _add_run(p, "- " + text, size)


def _signature_table_height(table, height_mm):
    """Зафиксировать высоту строки подписи и запретить её разрыв."""
    row = table.rows[0]
    row.height = Mm(height_mm)
    row.height_rule = WD_ROW_HEIGHT_RULE.EXACTLY
    tr_pr = row._tr.get_or_add_trPr()
    if tr_pr.find(qn("w:cantSplit")) is None:
        tr_pr.append(OxmlElement("w:cantSplit"))


def _add_signature(document, proposal: Proposal, size, line):
    """Компактная подпись КП: должность слева, подпись/печать справа.

    Строка «____________» и ФИО стоят в отдельных ячейках невидимой таблицы:
    линия всегда начинается от левого края своей ячейки, поэтому подпись лежит
    на линии, а печать — по центру росчерка и не заходит на ФИО. Блок занимает
    около 28 мм: КП с 2 экспертами и 3 вопросами укладывается на одну страницу.
    """
    lines = proposal.firm.signature_lines
    if not lines:
        return
    # Печать выше блока подписи и «выглядывает» над строкой — оставляем запас,
    # чтобы она не заходила на «Приложения».
    spacer = _para(document, "", 2, space_after=0, line=1.0)
    spacer.paragraph_format.space_before = Pt(4)
    spacer.paragraph_format.keep_with_next = True

    prefix = _signature_line_prefix(size)
    name = lines[-1]
    text_width = _text_width(proposal.firm) * 10.0          # мм
    line_cell_mm = _signature_line_cell_mm(prefix, size)
    name_cell_mm = _signature_name_cell_mm(name, size)
    title_cell_mm = text_width - line_cell_mm - name_cell_mm

    table = document.add_table(rows=1, cols=3)
    _no_borders(table)
    _fixed_table(table, [title_cell_mm / 10.0, line_cell_mm / 10.0,
                         name_cell_mm / 10.0])
    _cell_margins(table, 0, 0, 0, 0)
    title_cell, line_cell, name_cell = table.rows[0].cells
    title_cell.vertical_alignment = WD_ALIGN_VERTICAL.BOTTOM

    first = True
    title_last = None
    for text in lines[:-1]:
        p = _cell_paragraph(title_cell, first)
        first = False
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.line_spacing = 1.0
        p.paragraph_format.keep_with_next = True
        _add_run(p, text, size)
        title_last = p

    compensation = _add_signature_cell(
        line_cell, name_cell, proposal.firm, size, name,
        prefix=prefix,
        line_cell_mm=line_cell_mm,
        signature_width_mm=KP_SIGNATURE_WIDTH_MM,
        stamp_width_mm=KP_STAMP_WIDTH_MM,
        line_spacing=1.0)
    if compensation and title_last is not None:
        # должность слева должна стоять на одной линии с подписью
        title_last.paragraph_format.space_after = Pt(
            compensation * 72.0 / 25.4)

    if signature_asset():
        _signature_table_height(table, KP_SIGNATURE_BLOCK_MM)


def _add_kp_signature_with_prefix(document, proposal: Proposal, size, line):
    """Компактная подпись КП для ИП: «С уважением,» и имя.

    Линии «____________» в этом варианте нет: подпись лежит на строке имени
    (низ — на базовой линии ФИО), печать — поверх подписи, имя справа.
    """
    firm = proposal.firm
    prefix = proposal.effective_signature_prefix
    if prefix:
        _para(document, prefix, size, align=WD_ALIGN_PARAGRAPH.LEFT,
              space_before=12, space_after=0, line=1.0)
    lines = firm.signature_lines
    if not lines:
        return
    # запас под верх печати, как и в обычном КП
    spacer = _para(document, "", 2, space_after=0, line=1.0)
    spacer.paragraph_format.space_before = Pt(4)
    spacer.paragraph_format.keep_with_next = True

    name = lines[-1]
    text_width = _text_width(firm) * 10.0                   # мм
    line_cell_mm = 30.0
    name_cell_mm = _signature_name_cell_mm(name, size)
    title_cell_mm = text_width - line_cell_mm - name_cell_mm

    table = document.add_table(rows=1, cols=3)
    _no_borders(table)
    _fixed_table(table, [title_cell_mm / 10.0, line_cell_mm / 10.0,
                         name_cell_mm / 10.0])
    _cell_margins(table, 0, 0, 0, 0)
    _empty, line_cell, name_cell = table.rows[0].cells
    _add_signature_cell(
        line_cell, name_cell, firm, size, name,
        with_line=False,
        line_cell_mm=line_cell_mm,
        signature_width_mm=KP_SIGNATURE_WIDTH_MM,
        stamp_width_mm=KP_STAMP_WIDTH_MM,
        line_spacing=1.0)
    if signature_asset():
        _signature_table_height(table, KP_SIGNATURE_BLOCK_MM)


def build_proposal_docx(proposal: Proposal, path) -> Path:
    """Собрать .docx КП и вернуть путь к файлу."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    size = KP_FONT_SIZE.get(proposal.firm.key, 12.5)
    line = KP_LINE_SPACING.get(proposal.firm.key, 1.0)
    document = Document()
    _doc_defaults(document, size)
    text_width = _setup_section(document, proposal.firm, contract=False)
    _add_header(document, proposal.firm, size, text_width)
    _para(document, "", size, space_after=2, line=line)
    _add_addressee(document, proposal, size, text_width)
    _para(document, "", size, space_after=2, line=line)

    p = _para(document, proposal.effective_title, size + 0.5, bold=True,
              align=WD_ALIGN_PARAGRAPH.CENTER, space_before=4, space_after=6,
              line=line)
    p.paragraph_format.keep_with_next = True
    _add_kp_body(document, proposal, size, line)

    props = document.core_properties
    props.title = proposal.effective_title
    props.author = proposal.firm.short_name
    props.subject = f"Исх. № {proposal.out_no} от {format_date_dot(proposal.out_date)}"
    document.save(str(path))
    return path


# ------------------------------------------------------------------ договор
def _section_items(contract: Contract):
    """Разделы 1–6 с подставленными полями; раздел 5 — с факсимиле."""
    term = (contract.term_work or "").strip()
    if term:
        term_sentence = (
            f"Исполнитель организует проведение независимой {contract.work_type_genitive} "
            f"в течение {term} и выдаёт письменное заключение эксперта по её результатам, "
            "а Заказчик оплачивает эти работы в соответствии с условиями настоящего Договора."
        )
    else:
        term_sentence = (
            f"Исполнитель организует проведение независимой {contract.work_type_genitive} "
            "и выдаёт письменное заключение эксперта по её результатам, а Заказчик "
            "оплачивает эти работы в соответствии с условиями настоящего Договора."
        )
    result_form = (
        "рецензии" if contract.work_type == "рецензия"
        else "Экспертного заключения (справки эксперта)"
    )
    prefix, strong, suffix = contract.price_parts
    price_clause = prefix + strong + suffix
    price_clause = re.sub(r"^2\.1\.\s*", "", price_clause)
    payment_clause = re.sub(r"^2\.2\.\s*", "", contract.payment_clause)
    context = {
        "work_type_acc": contract.work_type_accusative,
        "work_type_gen": contract.work_type_genitive,
        "term_work_sentence": term_sentence,
        "price_clause": price_clause,
        "payment_clause": payment_clause,
        "result_form": result_form,
    }

    for section in CONTRACT_SECTIONS:
        items = []
        for row in section["items"]:
            number, text = row[0], row[1]
            lead = len(row) > 2 and row[2] == "lead"
            text = text.format_map(_ContractContext(context))
            items.append((number, text, lead))
        if section["no"] == "5":
            number = "5.9."
            if contract.facsimile:
                facsimile_number, facsimile_text = FACSIMILE_ITEM
                items.append((facsimile_number, facsimile_text.format_map(_ContractContext({
                    **context, "facsimile_person": contract.facsimile_person,
                })), False))
                number = "5.10."
            _electronic_number, electronic_text = ELECTRONIC_ITEM
            items.append((number, electronic_text, False))
        yield section["no"], section["title"], items


class _ContractContext(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def _add_contract_body(document, contract: Contract, size, text_width):
    justify = WD_ALIGN_PARAGRAPH.JUSTIFY
    _para(document, contract.preamble, size, align=justify, first_line=1.0,
          space_before=8, space_after=4, line=1.0)

    for number, title, items in _section_items(contract):
        p = _para(document, f"{number}. {title}", size, bold=True,
                  align=WD_ALIGN_PARAGRAPH.CENTER, space_before=10, space_after=4,
                  line=1.0, keep_with_next=True)
        for item_no, text, lead in items:
            paragraph = document.add_paragraph()
            paragraph.alignment = justify
            paragraph.paragraph_format.first_line_indent = Cm(0)
            paragraph.paragraph_format.space_after = Pt(0)
            paragraph.paragraph_format.line_spacing = 1.0
            if item_no:
                _add_run(paragraph, f"{item_no} ", size, bold=lead)
            _add_run(paragraph, text, size, bold=lead)

    p = _para(document, "7. АДРЕСА, БАНКОВСКИЕ РЕКВИЗИТЫ, ПОДПИСИ И ПЕЧАТИ СТОРОН",
              size, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER, space_before=12,
              space_after=6, line=1.0, keep_with_next=True)
    _add_contract_requisites(document, contract, size, text_width)


def _add_contract_requisites(document, contract: Contract, size, text_width):
    table = document.add_table(rows=1, cols=2)
    _no_borders(table)
    _fixed_table(table, [text_width / 2, text_width / 2])
    _cell_margins(table, 0, 0, 0, 0.3)
    left, right = table.rows[0].cells
    left.vertical_alignment = WD_ALIGN_VERTICAL.TOP
    right.vertical_alignment = WD_ALIGN_VERTICAL.TOP

    first = True
    for line in contract.executor_requisites:
        if line.strip().startswith("_____"):
            # последняя строка реквизитов — место подписи. Вложенная таблица
            # «линия | ФИО»: линия начинается от левого края ячейки, поэтому
            # подпись ложится на линию, а печать — поверх подписи.
            prefix = _signature_line_prefix(size - 1.5)
            line_cell_mm = _signature_line_cell_mm(prefix, size - 1.5)
            cell_mm = (text_width / 2 - 0.3) * 10.0    # ширина ячейки без отступа
            # небольшой отступ слева: печать уходит за начало линии, но остаётся
            # в текстовом поле, а не в поле страницы
            pad_mm = 11.0
            # запас под верх печати: она выше блока и выходит над строкой
            gap = _cell_paragraph(left, first)
            gap.paragraph_format.space_before = Pt(0)
            gap.paragraph_format.space_after = Pt(
                (STAMP_WIDTH_MM - CONTRACT_SIGNATURE_BLOCK_MM + 6.0) * 72.0 / 25.4)
            gap.paragraph_format.line_spacing = Pt(1)
            _add_run(gap, "", 1.0)
            nested = left.add_table(rows=1, cols=3)
            _no_borders(nested)
            _cell_margins(nested, 0, 0, 0, 0)
            _fixed_table(nested, [pad_mm / 10.0, line_cell_mm / 10.0,
                                  (cell_mm - pad_mm - line_cell_mm) / 10.0])
            _add_signature_cell(
                nested.rows[0].cells[1], nested.rows[0].cells[2],
                contract.firm, size - 1.5,
                contract.firm.signatory_name_short,
                prefix=prefix, line_cell_mm=line_cell_mm,
                signature_width_mm=SIGNATURE_WIDTH_MM,
                stamp_width_mm=STAMP_WIDTH_MM)
            if signature_asset():
                _signature_table_height(nested, CONTRACT_SIGNATURE_BLOCK_MM)
            # Word требует абзац после таблицы в ячейке — оставляем его тонким
            tail = left.paragraphs[-1]
            tail.paragraph_format.space_before = Pt(0)
            tail.paragraph_format.space_after = Pt(0)
            tail.paragraph_format.line_spacing = Pt(1)
            first = False
            continue
        p = _cell_paragraph(left, first)
        first = False
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.line_spacing = 1.0
        _add_run(p, line, size - 1.5, bold=line.strip() == "Исполнитель:")

    blocks = contract.customer_requisites_blocks or [["Заказчик:", "_____________________"]]
    first = True
    for block in blocks:
        for line in block:
            p = _cell_paragraph(right, first)
            first = False
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.line_spacing = 1.0
            _add_run(p, line, size - 1.5, bold=line.strip().startswith("Заказчик"))
        p = _cell_paragraph(right, False)
        p.paragraph_format.space_after = Pt(2)


def build_contract_docx(contract: Contract, path) -> Path:
    """Собрать .docx договора и вернуть путь к файлу."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    size = CONTRACT_FONT_SIZE
    document = Document()
    _doc_defaults(document, size)
    text_width = _setup_section(document, contract.firm, contract=True)

    p = _para(document, f"ДОГОВОР № {contract.contract_no}", size + 2, bold=True,
              align=WD_ALIGN_PARAGRAPH.CENTER, space_after=2, line=1.0)
    p.paragraph_format.keep_with_next = True
    p = _para(document, contract.subject, size, bold=True,
              align=WD_ALIGN_PARAGRAPH.CENTER, space_after=6, line=1.0)
    p.paragraph_format.keep_with_next = True
    _add_city_date(document, contract, size, text_width)
    _add_contract_body(document, contract, size, text_width)

    props = document.core_properties
    props.title = f"Договор № {contract.contract_no}"
    props.author = contract.firm.short_name
    document.save(str(path))
    return path


def build_document(document_data, path) -> Path:
    """Универсальная точка входа: Proposal -> КП, Contract -> договор."""
    if isinstance(document_data, Proposal):
        return build_proposal_docx(document_data, path)
    if isinstance(document_data, Contract):
        return build_contract_docx(document_data, path)
    raise TypeError(f"ожидался Proposal или Contract, получено {type(document_data).__name__}")


# ------------------------------------------------------------------ текстовый предпросмотр
def proposal_preview_text(proposal: Proposal) -> str:
    """Текст КП для окна «Предпросмотр» (без форматирования Word)."""
    lines = [
        proposal.firm.short_name,
        " ".join(proposal.firm.header_requisites),
        "",
        f"Исх. № {proposal.out_no} от {format_date_dot(proposal.out_date)} г.",
        "Кому: " + ("; ".join(proposal.addressee_lines) if proposal.addressee_lines else "—"),
        "",
        proposal.effective_title,
        "",
        proposal.compose_intro(),
    ]
    for question in proposal.numbered_questions():
        lines.append(question)
    lines.extend([
        "",
        proposal.price_line,
        proposal.term_line,
    ])
    if proposal.experts or proposal.effective_credentials:
        lines.extend(["", proposal.experts_header])
        lines.extend(proposal.effective_credentials)
    if proposal.sro_line:
        lines.extend(["", proposal.sro_line])
    attachments = proposal.effective_attachments
    if attachments:
        lines.extend(["", proposal.effective_attachments_header])
        lines.extend(attachments)
    prefix = proposal.effective_signature_prefix
    if prefix:
        lines.extend(["", prefix, "", proposal.firm.signature_lines[-1]])
    else:
        lines.extend(["", *proposal.firm.signature_lines])
    return "\n".join(lines).strip()


def contract_preview_text(contract: Contract) -> str:
    """Текст договора для окна «Предпросмотр»."""
    lines = [
        f"ДОГОВОР № {contract.contract_no}",
        contract.subject,
        f"{contract.city}                    {contract.date_long}",
        "",
        contract.preamble,
        "",
    ]
    for number, title, items in _section_items(contract):
        lines.extend([f"{number}. {title}", ""])
        for item_no, text, _lead in items:
            lines.append(f"{item_no} {text}".strip())
        lines.append("")
    lines.append("7. АДРЕСА, БАНКОВСКИЕ РЕКВИЗИТЫ, ПОДПИСИ И ПЕЧАТИ СТОРОН")
    lines.append("")
    left = contract.executor_requisites
    right_blocks = contract.customer_requisites_blocks
    lines.extend(left)
    for block in right_blocks:
        lines.extend(["", *block])
    return "\n".join(lines).strip()
