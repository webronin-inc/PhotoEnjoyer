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
from docx.oxml.ns import qn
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

# Ширины картинок в месте подписи (мм). Печать чуть шире подписи и слегка
# перекрывает строку «____________»; подпись стоит над строкой ФИО.
# Для договора размеры прежние, для КП — компактные: документ должен
# укладываться на одну страницу при типичном содержимом.
SIGNATURE_WIDTH_MM = 36
STAMP_WIDTH_MM = 40
KP_SIGNATURE_WIDTH_MM = 27
KP_STAMP_WIDTH_MM = 35
# Высота блока подписи КП: подпись (≈22 мм) + строка ФИО (≈5 мм).
KP_SIGNATURE_BLOCK_MM = 28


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
    """Обычная (встроенная) картинка — занимает место в строке, ничего не кроет."""
    run = paragraph.add_run()
    run.add_picture(str(path), width=Mm(width_mm))
    return run


def _add_floating_picture(paragraph, path, width_mm, x_mm, y_mm, behind=False):
    """Картинка «поверх текста» с точным смещением от абзаца.

    python-docx умеет только inline-картинки; печать должна слегка перекрывать
    строку подписи, поэтому inline заменяем на ``wp:anchor`` с ``wrapNone``.
    Координаты: X — от колонки, Y — от верха абзаца (можно отрицательные).
    """
    run = paragraph.add_run()
    shape = run.add_picture(str(path), width=Mm(width_mm))
    inline = shape._inline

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

    children = {child.tag.split("}")[-1]: child for child in list(inline)}
    anchor.append(children["extent"])
    if "effectExtent" in children:
        anchor.append(children["effectExtent"])
    else:
        effect = OxmlElement("wp:effectExtent")
        for edge in ("l", "t", "r", "b"):
            effect.set(edge, "0")
        anchor.append(effect)
    anchor.append(OxmlElement("wp:wrapNone"))
    if "docPr" in children:
        anchor.append(children["docPr"])
    anchor.append(OxmlElement("wp:cNvGraphicFramePr"))
    if "graphic" in children:
        anchor.append(children["graphic"])
    # inline лежит внутри w:drawing; там же по схеме должен быть wp:anchor
    inline.getparent().replace(inline, anchor)
    return anchor


def _add_signature_cell(cell, firm, size, line_text, first=True,
                        prefix="____________ ", with_line=True,
                        align=WD_ALIGN_PARAGRAPH.RIGHT, reserve_pt=0,
                        signature_width_mm=SIGNATURE_WIDTH_MM,
                        stamp_width_mm=STAMP_WIDTH_MM,
                        stamp_y_mm=-27, stamp_x_mm=None,
                        line_spacing=None):
    """Блок «подпись + печать»: подпись над строкой, печать поверх строки.

    Если картинок ещё нет (их готовит другой модуль), печатается только
    текстовая строка — документ собирается без ошибок.
    """
    signature = signature_asset()
    if reserve_pt:
        spacer = _cell_paragraph(cell, first)
        first = False
        spacer.paragraph_format.space_before = Pt(0)
        spacer.paragraph_format.space_after = Pt(reserve_pt)
        _add_run(spacer, "", max(1.0, size - 4))

    if signature:
        p = _cell_paragraph(cell, first)
        first = False
        p.alignment = align
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        if line_spacing is not None:
            p.paragraph_format.line_spacing = line_spacing
        try:
            _add_inline_picture(p, signature, signature_width_mm)
        except Exception:
            # файл могли недописать/повредить — остаётся текстовая подпись
            pass

    if with_line:
        p = _cell_paragraph(cell, first)
        first = False
        p.alignment = align
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        if line_spacing is not None:
            p.paragraph_format.line_spacing = line_spacing
        _add_run(p, prefix, size)
        _add_run(p, line_text, size)
    else:
        p = _cell_paragraph(cell, first)
        first = False
        p.alignment = align
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        if line_spacing is not None:
            p.paragraph_format.line_spacing = line_spacing
        _add_run(p, line_text, size)

    stamp = stamp_asset(firm)
    if stamp:
        # печать стоит рядом с подписью и заходит на строку «____________»;
        # имя справа остаётся открытым
        try:
            _add_floating_picture(
                p, stamp, stamp_width_mm,
                x_mm=(0 if align != WD_ALIGN_PARAGRAPH.LEFT else 32)
                if stamp_x_mm is None else stamp_x_mm,
                y_mm=stamp_y_mm,
            )
        except Exception:
            pass
    return first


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

    Блок занимает около 28 мм: подпись 27 мм над строкой ФИО, печать 35 мм
    стоит рядом и слегка заходит на строку. Так КП с 2 экспертами и 3
    вопросами укладывается на одну страницу.
    """
    lines = proposal.firm.signature_lines
    if not lines:
        return
    # минимальный зазор: печать не должна заходить на «Приложения»
    spacer = _para(document, "", 2, space_after=0, line=1.0)
    spacer.paragraph_format.space_before = Pt(2)
    spacer.paragraph_format.keep_with_next = True

    table = document.add_table(rows=1, cols=2)
    _no_borders(table)
    text_width = _text_width(proposal.firm)
    _fixed_table(table, [text_width * 0.54, text_width * 0.46])
    _cell_margins(table, 0, 0, 0, 0)
    left, right = table.rows[0].cells
    left.vertical_alignment = WD_ALIGN_VERTICAL.BOTTOM
    right.vertical_alignment = WD_ALIGN_VERTICAL.BOTTOM

    first = True
    for text in lines[:-1]:
        p = _cell_paragraph(left, first)
        first = False
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.line_spacing = 1.0
        p.paragraph_format.keep_with_next = True
        _add_run(p, text, size)

    _add_signature_cell(
        right, proposal.firm, size, lines[-1], first=True,
        signature_width_mm=KP_SIGNATURE_WIDTH_MM,
        stamp_width_mm=KP_STAMP_WIDTH_MM,
        stamp_y_mm=-22, stamp_x_mm=0, line_spacing=1.0)

    if signature_asset():
        _signature_table_height(table, KP_SIGNATURE_BLOCK_MM)


def _add_kp_signature_with_prefix(document, proposal: Proposal, size, line):
    """Компактная подпись КП для ИП: «С уважением,» и имя."""
    firm = proposal.firm
    prefix = proposal.effective_signature_prefix
    if prefix:
        _para(document, prefix, size, align=WD_ALIGN_PARAGRAPH.LEFT,
              space_before=12, space_after=0, line=1.0)
    lines = firm.signature_lines
    if not lines:
        return
    spacer = _para(document, "", 2, space_after=0, line=1.0)
    spacer.paragraph_format.space_before = Pt(2)
    spacer.paragraph_format.keep_with_next = True

    text_width = _text_width(firm)
    table = document.add_table(rows=1, cols=1)
    _no_borders(table)
    _fixed_table(table, [text_width])
    _cell_margins(table, 0, 0, 0, 0)
    cell = table.rows[0].cells[0]
    _add_signature_cell(
        cell, firm, size, lines[-1], first=True,
        with_line=False, align=WD_ALIGN_PARAGRAPH.LEFT,
        signature_width_mm=KP_SIGNATURE_WIDTH_MM,
        stamp_width_mm=KP_STAMP_WIDTH_MM,
        stamp_y_mm=-22, stamp_x_mm=32, line_spacing=1.0)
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
            f"в течение {term} и выдаёт письменное заключение специалиста по её результатам, "
            "а Заказчик оплачивает эти работы в соответствии с условиями настоящего Договора."
        )
    else:
        term_sentence = (
            f"Исполнитель организует проведение независимой {contract.work_type_genitive} "
            "и выдаёт письменное заключение специалиста по её результатам, а Заказчик "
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
            # последняя строка реквизитов — место подписи: подпись и печать
            first = _add_signature_cell(
                left, contract.firm, size - 1.5,
                contract.firm.signatory_name_short, first=first,
                prefix="_____________________ ", reserve_pt=70)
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
