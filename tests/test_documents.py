"""Тесты генератора документов: деньги, эксперты, шаблоны, DOCX и PDF."""
import subprocess
import sys
from pathlib import Path

import pytest
from docx import Document
from docx.oxml.ns import qn
from PIL import Image, ImageDraw

from photogrid.documents import money
from photogrid.documents import models
from photogrid.documents import templates
from photogrid.documents import docx_builder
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


# ---------------------------------------------------------------- вопросы построчно
def test_split_questions_line_by_line():
    assert models.split_questions(["Первый?\n\nВторой?", "  Третий?  "]) == [
        "Первый?", "Второй?", "Третий?"]
    assert models.split_questions("") == []
    assert models.split_questions(None) == []

    proposal = models.Proposal(firm="ano", questions=[
        "Первый вопрос?\n\nВторой вопрос?", "Третий вопрос?"])
    assert proposal.questions == [
        "Первый вопрос?", "Второй вопрос?", "Третий вопрос?"]
    assert proposal.question_count == 3
    assert proposal.numbered_questions() == [
        "1. Первый вопрос?", "2. Второй вопрос?", "3. Третий вопрос?"]


def test_questions_are_separate_paragraphs_in_docx(tmp_path):
    proposal = _proposal()
    proposal.questions = [
        "Какова причина образования следов влаги?\n"
        "Имеются ли признаки перепланировки?",
        "",
        "Какова рыночная стоимость восстановительного ремонта с учётом "
        "материалов и работ в ценах Калининградской области?",
    ]
    path = build_proposal_docx(proposal, tmp_path / "kp_questions.docx")
    document = Document(path)
    texts = [paragraph.text.strip() for paragraph in document.paragraphs
             if paragraph.text.strip()]
    assert "1. Какова причина образования следов влаги?" in texts
    assert "2. Имеются ли признаки перепланировки?" in texts
    assert any(text.startswith("3. Какова рыночная стоимость") for text in texts)
    # пункты не склеены в один абзац
    assert not any("\n" in text and text.startswith("1.") for text in texts)
    # у каждого вопроса свой абзац с отступом первой строки
    question_paragraphs = [p for p in document.paragraphs
                           if p.text.strip()[:2] in ("1.", "2.", "3.")]
    assert len(question_paragraphs) == 3
    assert all(p.paragraph_format.first_line_indent for p in question_paragraphs)


# ---------------------------------------------------------------- виды экспертизы
def test_area_groups_cover_subcodes_and_data():
    assert set(models.AREA_GROUPS["stroytech"]["codes"]) == {"16.1", "16.2"}
    assert set(models.AREA_GROUPS["zemleustroystvo"]["codes"]) == {"27.1", "27.2"}
    assert set(models.AREA_GROUPS["ocenka"]["codes"]) >= {"34.1", "19.1", "19.2"}
    assert set(models.AREA_GROUPS["tovaroved"]["codes"]) >= {"12.1", "12.2", "29.1"}
    assert models.AREA_GROUPS["review"]["kind"] == "review"

    labels = [group["label"] for _key, group in models.area_groups()]
    for expected in ("Строительно-техническая", "Землеустроительная", "Оценка",
                     "Финансово-экономическая", "Товароведческая",
                     "Автотехническая", "Почерковедческая", "Пожарно-техническая",
                     "Охрана труда", "Лингвистическая",
                     "Психолого-педагогическая"):
        assert expected in labels
    assert "Рецензия" not in labels          # рецензия — отдельный режим

    # все коды справочника есть в реальном experts.json
    known = {code for code, _short, _kp in models.areas()}
    for _key, group in models.area_groups():
        assert set(group["codes"]) <= known


def test_area_group_finds_expert_by_subcode():
    by_group = {expert.key for expert in
                models.experts_for_area("Строительно-техническая")}
    assert {"мунько", "матросова"} <= by_group      # сертификаты 16.2
    assert {"щавелев", "жуков"} <= by_group

    assert models.experts_for_area("stroytech") == models.experts_for_area(
        "Строительно-техническая")
    # одиночный код по-прежнему фильтрует по своему коду
    assert "мунько" in {e.key for e in models.experts_for_area("16.2")}
    assert "букреев" not in {e.key for e in models.experts_for_area("16.1")}

    proposal = models.Proposal(firm="ano", exam_area="stroytech")
    assert proposal.exam_area == "stroytech"
    assert "строительно-техническая" in proposal.exam_kind_full
    assert models.group_for_code("19.1") == "tovaroved"
    assert models.group_for_code("34.1") == "ocenka"


# ---------------------------------------------------------------- несколько экспертов
def test_proposal_docx_with_two_experts(tmp_path):
    proposal = models.Proposal(
        firm="ano", out_no="1714", out_date="2026-12-01",
        addressee_lines=["Соломиной Ангелине Владимировне"],
        exam_area="stroytech", price=135000, term_range="10-15",
        experts=[models.get_expert("щавелев"), models.get_expert("мунько")],
    )
    assert "специалистами" in proposal.experts_header
    credentials = proposal.effective_credentials
    assert len(credentials) == 2
    assert "Щавелевым Сергеем Викторовичем" in credentials[0]
    assert "Мунько Артемом Сергеевичем" in credentials[1]
    assert "16.2" in credentials[1]          # подтянулся сертификат «Стройтех»

    path = build_proposal_docx(proposal, tmp_path / "kp_two.docx")
    text = _document_text(path)
    assert "специалистами" in text
    assert "Щавелевым Сергеем Викторовичем" in text
    assert "Мунько Артемом Сергеевичем" in text
    expert_paragraphs = [p for p in Document(path).paragraphs
                         if p.text.startswith("- Щавелевым")
                         or p.text.startswith("- Мунько")]
    assert len(expert_paragraphs) == 2      # каждый эксперт — свой абзац


# ---------------------------------------------------------------- договор: реквизиты
def test_contract_passport_and_address_are_separate_lines(tmp_path):
    contract = models.Contract(
        firm="ano", contract_no="0870К-2026", price=80000,
        customers=[models.Customer(
            kind="физлицо", fio="Головкин Артём Сергеевич",
            passport="27 24 085618, выдан УМВД России по Калининградской области",
            address="г. Калининград, ул. 9 Апреля, д. 50, кв. 15",
        )],
    )
    text = _document_text(build_contract_docx(contract, tmp_path / "dog.docx"))
    assert "Паспорт: 27 24 085618, выдан УМВД России по Калининградской области" in text
    assert "Адрес: г. Калининград, ул. 9 Апреля, д. 50, кв. 15" in text
    # это разные строки, а не одно поле «Паспорт и адрес»
    assert "Паспорт:" in text and "Адрес:" in text


# ---------------------------------------------------------------- подпись и печать
def _fake_png(path: Path, color=(24, 62, 148, 255)) -> Path:
    image = Image.new("RGBA", (240, 240), (255, 255, 255, 0))
    ImageDraw.Draw(image).ellipse((8, 8, 232, 232), outline=color, width=8)
    image.save(path)
    return path


def test_signature_and_stamp_pictures_are_inserted(tmp_path, monkeypatch):
    signature = _fake_png(tmp_path / "sign_common.png")
    stamp = _fake_png(tmp_path / "stamp_ano.png", (180, 20, 20, 255))
    monkeypatch.setattr(docx_builder, "signature_asset", lambda: signature)
    monkeypatch.setattr(docx_builder, "stamp_asset", lambda firm: stamp)

    path = build_proposal_docx(_proposal(), tmp_path / "kp_sign.docx")
    document = Document(path)
    assert len(document.inline_shapes) >= 2          # логотип + подпись
    anchors = document.element.body.findall(".//" + qn("wp:anchor"))
    assert anchors                                   # печать поверх строки

    contract = models.Contract(
        firm="ano", contract_no="1", price=45000,
        customers=[models.Customer(kind="физлицо", fio="Головкин Артём Сергеевич")],
    )
    contract_path = build_contract_docx(contract, tmp_path / "dog_sign.docx")
    contract_doc = Document(contract_path)
    assert len(contract_doc.inline_shapes) >= 1
    assert contract_doc.element.body.findall(".//" + qn("wp:anchor"))


def test_missing_signature_files_fall_back_to_text(tmp_path, monkeypatch):
    monkeypatch.setattr(docx_builder, "signature_asset", lambda: None)
    monkeypatch.setattr(docx_builder, "stamp_asset", lambda firm: None)
    path = build_proposal_docx(_proposal(), tmp_path / "kp_no_sign.docx")
    document = Document(path)
    assert len(document.inline_shapes) >= 1          # только логотип
    assert not document.element.body.findall(".//" + qn("wp:anchor"))
    assert "Е.Н. Щавелева" in _document_text(path)   # текстовая строка подписи


# ---------------------------------------------------------------- панель
@pytest.fixture
def tk_root():
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("нет дисплея")
    root.withdraw()
    yield root
    try:
        root.destroy()
    except tk.TclError:
        pass


def _panel(root, kind):
    from photogrid.documents.panel import DocumentsPanel
    from photogrid.theme import DARK

    widget = DocumentsPanel(root, DARK, kind, lambda: None)
    widget.pack()
    widget.start()
    root.update()
    return widget


def _walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from _walk(child)


def _label_texts(widget):
    texts = []
    for item in _walk(widget):
        try:
            if "text" in item.keys():
                texts.append(str(item.cget("text")))
        except Exception:
            continue
    return texts


def test_panel_questions_counter_and_multi_experts(tk_root):
    panel = _panel(tk_root, "kp")
    try:
        panel._set_text(panel.questions_text,
                        "Первый вопрос?\n\nВторой вопрос?\nТретий вопрос?")
        panel._update_question_count()
        assert panel.questions_count.cget("text") == "Вопросов: 3"

        panel._select_expert_keys(["щавелев", "мунько"])
        assert set(panel._selected_expert_keys()) == {"щавелев", "мунько"}
        assert len(panel._selected_experts()) == 2
        assert "Выбрано:" in panel.selected_label.cget("text")

        proposal = panel._make_proposal()
        assert len(proposal.experts) == 2
        assert "специалистами" in proposal.experts_header
        assert proposal.questions == [
            "Первый вопрос?", "Второй вопрос?", "Третий вопрос?"]

        docs_text = " ".join(_label_texts(panel.docs_inner))
        assert "Щавелев С.В." in docs_text
        assert "Мунько А.С." in docs_text
    finally:
        panel.destroy()


def test_panel_dogovor_has_no_removed_fields_and_separate_passport(tk_root):
    panel = _panel(tk_root, "dogovor")
    try:
        texts = _label_texts(panel)
        assert "Вид работ" not in texts
        assert "Объект" not in texts
        assert "Эксперт" not in texts
        assert "Паспорт" in texts
        assert "Адрес" in texts

        panel._set_text(panel.passport_text, "27 24 085618, выдан УМВД")
        panel._set_text(panel.address_text, "г. Калининград, ул. 9 Апреля, д. 50")
        panel.out_no_var.set("0870К-2026")
        panel.price_var.set("80 000")
        contract = panel._make_contract()
        customer = contract.customers[0]
        assert customer.passport == "27 24 085618, выдан УМВД"
        assert customer.address == "г. Калининград, ул. 9 Апреля, д. 50"
        assert contract.work_type == "экспертиза"   # поле больше не задаётся
        assert contract.object_name == ""
    finally:
        panel.destroy()


def test_panel_import_does_not_create_tk():
    """Ленивая сборка класса проверяется в чистом процессе: тесты панели
    (если есть дисплей) могли уже собрать класс в этом интерпретаторе."""
    code = (
        "import photogrid.documents.panel as p\n"
        "print(p._PANEL_CLS is None)\n"
        "print('DocumentsPanel' in p.__dict__)\n"
    )
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=str(root),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["True", "False"]


@pytest.mark.skipif(not word_available(), reason="Microsoft Word недоступен")
def test_kp_two_experts_three_questions_fits_one_page(tmp_path):
    """Типичное КП (2 эксперта, 3 вопроса) должно уложиться в одну страницу.

    Считаем страницы по PDF, который делает сам Word: только так проверяется
    настоящая вёрстка. Тест идёт отдельным процессом — COM Word нестабилен
    внутри pytest.
    """
    pytest.importorskip("pymupdf")
    proposal = _proposal()
    proposal.exam_area = "stroytech"
    proposal.experts = [
        models.get_expert("щавелев"), models.get_expert("мунько")]
    proposal.questions = [
        "Какова причина образования следов влаги в помещениях кухни и лоджии?",
        "Имеются ли признаки несанкционированной перепланировки?",
        "Соответствует ли рыночная стоимость восстановительного ремонта "
        "действительной стоимости работ с учётом материалов и трудозатрат "
        "в ценах Калининградской области на дату проведения исследования?",
    ]
    docx_path = build_proposal_docx(proposal, tmp_path / "kp_one_page.docx")

    script = r"""
import sys
import pymupdf
from pathlib import Path
from photogrid.documents.pdf_export import docx_to_pdf

docx_path = Path(sys.argv[1])
pdf_path = docx_path.with_suffix(".pdf")
docx_to_pdf(docx_path, pdf_path, timeout=120)
with pymupdf.open(pdf_path) as document:
    print(document.page_count)
"""
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", script, str(docx_path)],
        cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stdout.strip() == "1", (result.stdout, result.stderr)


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
