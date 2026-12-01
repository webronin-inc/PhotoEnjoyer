"""Тесты генератора документов: деньги, эксперты, шаблоны, DOCX и PDF."""
import subprocess
import sys
from pathlib import Path

import pytest
from docx import Document

from photogrid.documents import money
from photogrid.documents import models
from photogrid.documents import templates
from photogrid.documents.docx_builder import (
    build_contract_docx, build_proposal_docx, contract_preview_text,
    proposal_preview_text,
)
from photogrid.documents.pdf_export import word_available


def _document_text(path) -> str:
    """Весь текст DOCX, включая таблицы (python-docx их не смешивает)."""
    document = Document(path)
    parts = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                parts.extend(paragraph.text for paragraph in cell.paragraphs)
    return "\n".join(parts)


@pytest.mark.parametrize("amount, expected", [
    (0, "ноль рублей 00 копеек"),
    (1, "один рубль 00 копеек"),
    (21, "двадцать один рубль 00 копеек"),
    (2000, "две тысячи рублей 00 копеек"),
    (30000, "тридцать тысяч рублей 00 копеек"),
    (135000, "сто тридцать пять тысяч рублей 00 копеек"),
    (1000000, "один миллион рублей 00 копеек"),
    (1500.50, "одна тысяча пятьсот рублей 50 копеек"),
])
def test_money_words(amount, expected):
    assert money.money_words(amount) == expected


def test_money_amount_words_and_digits():
    assert money.amount_words(135000) == "сто тридцать пять тысяч"
    assert money.amount_words(1000000) == "один миллион"
    assert money.format_digits(135000) == "135\u00a0000"
    assert money.format_digits(135000, nbsp=False) == "135 000"
    assert money.format_amount(45000) == "45\u00a0000,00"


def test_money_rejects_garbage():
    with pytest.raises(ValueError):
        money.amount_words("не сумма")


def test_experts_for_area_uses_direction_codes():
    stroy = {expert.key for expert in models.experts_for_area("16.1")}
    assert {"щавелев", "жуков", "сергеева"} <= stroy
    assert "букреев" not in stroy

    psycho = [expert.key for expert in models.experts_for_area("психо")]
    assert psycho == ["букреев"]

    # короткое имя и формулировка КП тоже распознаются
    assert "кулагина" in {e.key for e in models.experts_for_area("землеустроительная")}
    assert models.resolve_area("судебная лингвистическая экспертиза") == "26.1"


def test_docs_for_expert_and_credentials():
    docs = models.docs_for_expert("щавелев")
    assert len(docs) == 9
    assert any(doc.preview_path for doc in docs)
    text = models.get_expert("щавелев").credential_text("16.1")
    assert "Щавелевым Сергеем Викторовичем" in text
    assert "16.1" in text


def test_templates_cover_main_exam_kinds():
    kp = templates.templates_for("kp")
    assert len(kp) >= 10
    cards = {item["card"] for item in kp}
    for expected in ("Стройтех", "Землеустройство", "Оценка", "Финансы",
                     "Товароведение", "Автотехника", "Почерковедение",
                     "Лингвистика", "Психология", "Рецензия"):
        assert expected in cards

    filled = templates.fill_template(templates.get_template("stroytech"), models.get_firm("ano"))
    assert filled["area"] == "16.1"
    assert filled["price"] == 135000
    assert filled["price_words"] == "сто тридцать пять тысяч"
    assert len(filled["questions"]) == 3
    assert "квартиры" in filled["object_name"]

    review = templates.fill_template(templates.get_template("recenziya_kp"), models.get_firm("ano"))
    assert review["work_type"] == "рецензия"
    review_proposal = models.Proposal(firm="ano", work_type="рецензия")
    assert "проведение рецензии" in review_proposal.compose_intro()


def _proposal():
    return models.Proposal(
        firm="ano",
        out_no="1714",
        out_date="2026-12-01",
        addressee_lines=["Соломиной Ангелине Владимировне"],
        exam_area="16.1",
        object_name="квартиры № 4 в многоквартирном доме по адресу: г. Советск, ул. Искры, д. 46",
        questions=[
            "Какова причина образования следов влаги в помещениях кухни и лоджии?",
            "Имеются ли признаки несанкционированной перепланировки?",
        ],
        price=135000,
        term_range="10-15",
        term_condition="после осмотра объекта",
        experts=[models.get_expert("щавелев")],
    )


def test_proposal_docx_contains_expected_fields(tmp_path):
    path = build_proposal_docx(_proposal(), tmp_path / "kp_ano.docx")
    assert path.exists()
    document = Document(path)
    text = _document_text(path)

    assert len(document.inline_shapes) >= 1          # логотип в шапке
    assert "1714" in text
    assert "01.12.2026" in text
    assert "Соломиной Ангелине Владимировне" in text
    assert "сто тридцать пять тысяч" in text
    assert "135\u00a0000" in text
    assert "Щавелевым Сергеем Викторовичем" in text
    assert "3906991518" in text                       # реквизиты АНО
    assert "Коммерческое предложение" in text
    assert "Документы экспертов." in text
    assert "10-15" in text
    assert _proposal().default_filename() == "КП АНО 1714 от 01.12.2026.docx"


def test_proposal_docx_empty_fields_do_not_crash(tmp_path):
    proposal = models.Proposal(firm="ip")
    path = build_proposal_docx(proposal, tmp_path / "kp_empty.docx")
    assert path.exists()
    text = _document_text(path)
    assert "КОММЕРЧЕСКОЕ ПРЕДЛОЖЕНИЕ" in text
    assert "ноль" in text


@pytest.mark.parametrize("firm_key", ["ooo", "ano", "ip"])
def test_proposal_docx_for_every_firm(tmp_path, firm_key):
    proposal = models.Proposal(
        firm=firm_key, out_no="1", exam_area="34.1", price=30000,
        addressee_lines=["Заказчику"],
    )
    path = build_proposal_docx(proposal, tmp_path / f"kp_{firm_key}.docx")
    document = Document(path)
    text = _document_text(path)
    assert len(document.inline_shapes) >= 1
    assert models.get_firm(firm_key).legal_line.split()[1] in text


def test_contract_docx_contains_sections_and_requisites(tmp_path):
    contract = models.Contract(
        firm="ano",
        contract_no="0870К-2026",
        contract_date="2026-11-16",
        customers=[models.Customer(
            kind="физлицо",
            fio="Головкин Артём Сергеевич",
            passport="27 24 085618",
            address="г. Калининград, ул. 9 Апреля, д. 50",
            phone="8 921 008 52 52",
        )],
        price=80000,
        payment_mode="100",
        term_work="10-15 рабочих дней",
    )
    path = build_contract_docx(contract, tmp_path / "dogovor_ano.docx")
    assert path.exists()
    text = _document_text(path)

    assert "ДОГОВОР № 0870К-2026" in text
    assert "«16» ноября 2026 года" in text
    assert "80\u00a0000,00" in text
    assert "восемьдесят тысяч" in text
    assert "без НДС" in text
    assert "3.3. Исполнитель имеет право" in text
    assert "5.9. Стороны договорились" in text
    assert "7. АДРЕСА, БАНКОВСКИЕ РЕКВИЗИТЫ" in text
    assert "Головкин Артём Сергеевич" in text
    assert "40703810232690000044" in text


def test_contract_docx_empty_customer_does_not_crash(tmp_path):
    contract = models.Contract(firm="ip", contract_no="1", price=0)
    path = build_contract_docx(contract, tmp_path / "dogovor_empty.docx")
    assert path.exists()
    text = _document_text(path)
    assert "ДОГОВОР № 1" in text
    assert "7. АДРЕСА" in text


def test_contract_two_customers(tmp_path):
    contract = models.Contract(
        firm="ooo",
        contract_no="0865К-2026",
        price=45000,
        customers=[
            models.Customer(kind="физлицо", fio="Головкин Артём Сергеевич"),
            models.Customer(
                kind="организация",
                name="СПК «Колхоз имени Калинина»",
                representative="Васильевой Светланы Викторовны",
                inn="3918009482",
                ogrn="1023902055870",
            ),
        ],
    )
    path = build_contract_docx(contract, tmp_path / "dogovor_two.docx")
    text = _document_text(path)
    assert "«Заказчик 1»" in text
    assert "«Заказчик 2»" in text
    assert "СПК «Колхоз имени Калинина»" in text
    assert "3918009482" in text


def test_preview_text_has_no_exceptions():
    proposal_text = proposal_preview_text(_proposal())
    assert "Исх. № 1714" in proposal_text
    assert "сто тридцать пять тысяч" in proposal_text

    contract = models.Contract(firm="ooo", contract_no="0865К-2026", price=45000)
    contract_text = contract_preview_text(contract)
    assert "ДОГОВОР № 0865К-2026" in contract_text
    assert "2.1. Фиксированная плата" in contract_text


def test_panel_import_does_not_create_tk():
    import photogrid.documents.panel as panel

    assert "DocumentsPanel" not in panel.__dict__   # класс собирается лениво
    assert panel._PANEL_CLS is None


@pytest.mark.skipif(not word_available(), reason="Microsoft Word недоступен")
def test_pdf_export_via_word(tmp_path):
    """PDF проверяем в отдельном процессе: COM Word нестабилен под pytest."""
    script = r"""
import sys
from pathlib import Path
from photogrid.documents.docx_builder import build_proposal_docx
from photogrid.documents.models import Proposal, get_expert
from photogrid.documents.pdf_export import docx_to_pdf

out = Path(sys.argv[1])
proposal = Proposal(
    firm="ano", out_no="1714", out_date="2026-12-01",
    addressee_lines=["Соломиной Ангелине Владимировне"],
    exam_area="16.1", price=135000, term_range="10-15",
    experts=[get_expert("щавелев")],
)
docx_path = build_proposal_docx(proposal, out / "kp_pdf.docx")
pdf_path = docx_to_pdf(docx_path, out / "kp_pdf.pdf", timeout=120)
assert pdf_path.exists() and pdf_path.stat().st_size > 1000
assert pdf_path.read_bytes().startswith(b"%PDF")
print("ok")
"""
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert (tmp_path / "kp_pdf.pdf").exists()
