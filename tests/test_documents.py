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
from photogrid.documents import pdf_export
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
    assert "экспертами" in proposal.experts_header
    credentials = proposal.effective_credentials
    assert len(credentials) == 2
    assert "Щавелевым Сергеем Викторовичем" in credentials[0]
    assert "Мунько Артемом Сергеевичем" in credentials[1]
    assert "16.2" in credentials[1]          # подтянулся сертификат «Стройтех»

    path = build_proposal_docx(proposal, tmp_path / "kp_two.docx")
    text = _document_text(path)
    assert "экспертами" in text
    assert "Щавелевым Сергеем Викторовичем" in text
    assert "Мунько Артемом Сергеевичем" in text
    expert_paragraphs = [p for p in Document(path).paragraphs
                         if p.text.startswith("- Щавелевым")
                         or p.text.startswith("- Мунько")]
    assert len(expert_paragraphs) == 2      # каждый эксперт — свой абзац


# ---------------------------------------------------------------- выбор документов
def _doc(expert_key: str, title: str):
    """Ссылка на документ эксперта по названию — как галочка в панели."""
    expert = models.get_expert(expert_key)
    doc = next(doc for doc in expert.documents if doc.title == title)
    return expert, models.DocumentRef.from_doc(expert, doc)


def _selected_proposal(**kwargs):
    """КП по стройтехнике, где у каждого эксперта отмечен один сертификат."""
    shchavelev, stroy_shch = _doc("щавелев", "Стройтех")
    munko, stroy_munko = _doc("мунько", "Стройтех")
    values = dict(
        firm="ano", out_no="1714", out_date="2026-12-01",
        addressee_lines=["Соломиной Ангелине Владимировне"],
        exam_area="stroytech", price=135000, term_range="10-15",
        experts=[shchavelev, munko],
        selected_documents=[stroy_shch, stroy_munko],
    )
    values.update(kwargs)
    return models.Proposal(**values)


def test_selected_documents_drive_expert_text_and_appendix_order(tmp_path):
    """Снятые галочки убирают документы из текста и из приложений."""
    proposal = _selected_proposal()
    credentials = proposal.effective_credentials
    assert len(credentials) == 2
    # Щавелев: только сертификат «Стройтех» с номером и сроком
    assert "сертификат соответствия № 260346.91" in credentials[0].lower()
    assert "25.08.2027" in credentials[0]
    assert "диплом ДВС 0571905" not in credentials[0]
    assert "Пожар" not in credentials[0]
    # Мунько: его сертификат 16.2, дипломы сняты
    assert "сертификат соответствия № 250353.91" in credentials[1].lower()
    assert "31.08.2028" in credentials[1]

    path = build_proposal_docx(proposal, tmp_path / "kp_selected.docx")
    text = _document_text(path)
    assert "260346.91" in text and "250353.91" in text
    assert "диплом ДВС 0571905" not in text   # цитата из образца не подмешалась
    assert "ПГС" not in text

    files = proposal.appendix_files()
    assert len(files) == 2
    assert all(Path(item).is_absolute() for item in files)
    assert Path(files[0]).name.startswith("Щавелев_Стройтех")
    assert Path(files[1]).name.startswith("Мунько_Стройтех")


def test_empty_selection_means_no_documents():
    """«Снять всё» — явный пустой список, а не «выбор не задавали»."""
    shchavelev, _only = _doc("щавелев", "Стройтех")
    proposal = models.Proposal(
        firm="ano", exam_area="stroytech", experts=[shchavelev],
        selected_documents=[],
    )
    assert proposal.selected_documents == []
    assert "№" not in proposal.effective_credentials[0]
    assert proposal.appendix_files() == []
    assert "Сертификат" not in proposal.effective_credentials[0]


def test_default_document_selection_matches_area():
    expert = models.get_expert("щавелев")
    checked = {
        doc.title for doc in expert.documents
        if expert.doc_selected_by_default(doc, "stroytech")
    }
    assert {"ПГС", "Стройтех"} <= checked
    assert "Пожар" not in checked             # 14.1 — не наша экспертиза
    assert "Реквизиты документов" not in checked

    stat = models.get_expert("стасюк")
    sro = next(doc for doc in stat.documents if doc.is_sro)
    assert not stat.doc_selected_by_default(sro, "34.1")
    assert not stat.doc_selected_by_default(
        next(doc for doc in stat.documents if doc.kind == "полис"), "34.1")


def test_sro_toggle_adds_appendix_line(tmp_path):
    """ООО — СРО по умолчанию; тумблер добавляет строку в приложения."""
    default = models.Proposal(firm="ooo", experts=[models.get_expert("щавелев")])
    assert default.sro_enabled
    assert "Свидетельство о членстве в СРО" in default.effective_attachments

    path = build_proposal_docx(default, tmp_path / "kp_ooo_sro.docx")
    text = _document_text(path)
    assert "Свидетельство о членстве в СРО" in text
    assert "Приложения:" in text

    off = models.Proposal(firm="ooo", sro_clause=False,
                          experts=[models.get_expert("щавелев")])
    assert not off.sro_enabled
    assert "Свидетельство о членстве в СРО" not in off.effective_attachments

    # АНО без СРО: ни строки, ни файла
    ano = models.Proposal(firm="ano", experts=[models.get_expert("щавелев")])
    assert not ano.sro_enabled
    assert "Свидетельство о членстве в СРО" not in ano.effective_attachments


def test_sro_file_goes_last_in_appendix_files(tmp_path):
    sro_file = tmp_path / "svidetelstvo_sro.png"
    sro_file.write_bytes(b"png")
    proposal = _selected_proposal(
        firm="ooo", sro_clause=True, sro_file=sro_file)
    files = proposal.appendix_files()
    assert Path(files[-1]) == sro_file.resolve()
    assert len(files) == 3
    assert proposal.appendix_documents()[-1].caption == "Свидетельство о членстве в СРО"


def test_generated_documents_have_no_specialist_word(tmp_path):
    """В тексте КП и договора людей называем экспертами.

    Букреев выбран специально: в данных у его диплома официальное название
    «диплом специалиста», и без чистки оно попадало в собранный DOCX.
    """
    expert = models.get_expert("букреев")
    diploma = next(
        doc for doc in expert.documents
        if "специалист" in (doc.doc_form or "").lower())
    proposal = models.Proposal(
        firm="ano", out_no="1714", exam_area="психо", price=65000,
        term_range="15-20", experts=[expert],
        selected_documents=[models.DocumentRef.from_doc(expert, diploma)],
    )
    kp_text = _document_text(build_proposal_docx(proposal, tmp_path / "kp.docx"))
    assert "специалист" not in kp_text.lower()
    assert "диплом эксперта" in kp_text.lower()

    contract = models.Contract(
        firm="ooo", contract_no="0865К-2026", price=45000,
        term_work="10-15 рабочих дней",
        customers=[models.Customer(kind="физлицо", fio="Головкин Артём Сергеевич")],
    )
    contract_text = _document_text(
        build_contract_docx(contract, tmp_path / "dogovor.docx"))
    assert "специалист" not in contract_text.lower()
    assert "заключение эксперта" in contract_text.lower()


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
        assert "экспертами" in proposal.experts_header
        assert proposal.questions == [
            "Первый вопрос?", "Второй вопрос?", "Третий вопрос?"]

        docs_text = " ".join(_label_texts(panel.docs_inner))
        assert "Щавелев С.В." in docs_text
        assert "Мунько А.С." in docs_text
    finally:
        panel.destroy()


def test_panel_document_checkboxes_selection_and_sro_toggle(tk_root):
    panel = _panel(tk_root, "kp")
    try:
        panel._select_expert_keys(["щавелев", "мунько"])
        total = len(panel._visible_docs())
        assert total > 0
        assert len(panel._doc_vars) == total             # чекбокс у каждого превью

        counter = panel.docs_selected_label.cget("text")
        assert counter.startswith("Выбрано: ")
        chosen = panel._make_proposal().selected_documents
        assert chosen and len(chosen) < total           # «реестр/полис» сняты
        assert all(not ref.is_sro for ref in chosen)    # СРО — отдельный тумблер

        panel._docs_select_none()
        assert panel.docs_selected_label.cget("text").endswith(f"0 из {total}")
        empty = panel._make_proposal()
        assert empty.selected_documents == []
        assert empty.appendix_files() == []

        panel._docs_select_all()
        assert len(panel._make_proposal().selected_documents) == total

        panel._docs_select_area()
        by_area = panel._make_proposal().selected_documents
        assert 0 < len(by_area) < total

        # ООО: по умолчанию включено, тумблер активен
        panel._set_org("ooo")
        assert panel.sro_check.get() is True
        assert panel.sro_check.enabled is True
        assert panel.sro_hint.cget("text") == ""
        assert "Свидетельство о членстве в СРО" in (
            panel._make_proposal().effective_attachments)

        # АНО: документа нет — тумблер неактивен с подсказкой
        panel._set_org("ano")
        assert panel.sro_check.get() is False
        assert panel.sro_check.enabled is False
        assert panel.sro_hint.cget("text") == "документ не загружен"
        assert "Свидетельство о членстве в СРО" not in (
            panel._make_proposal().effective_attachments)
    finally:
        panel.destroy()


def test_panel_default_documents_follow_expertise_kind(tk_root):
    """При смене вида экспертизы галочки пересобираются по направлению."""
    panel = _panel(tk_root, "kp")
    try:
        panel._select_expert_keys(["щавелев"])
        before = {
            ref.caption for ref in panel._make_proposal().selected_documents}
        label = next(
            (label for label, key in panel._area_options if key == "poch"), None)
        if label is not None:
            panel.area_var.set(label)
            panel._on_area()
            after = {
                ref.caption for ref in panel._make_proposal().selected_documents}
            assert before != after
            assert any("Почерковедение" in caption for caption in after)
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


# ---------------------------------------------------------------- PDF с приложениями
def _one_page_pdf(path: Path, size=(300, 200), color="white") -> Path:
    """Одностраничный PDF из картинки — без ReportLab, только Pillow."""
    Image.new("RGB", size, color).save(path, "PDF", resolution=72)
    return path


def _stub_docx_to_pdf(monkeypatch, pages: int = 1):
    """Word в CI может отсутствовать: базовый PDF подменяем страницами Pillow."""
    def fake(docx_path, pdf_path, timeout=120.0):
        images = [Image.new("RGB", (300, 200), "white") for _ in range(pages)]
        images[0].save(pdf_path, "PDF", save_all=True,
                       append_images=images[1:], resolution=72)
        return Path(pdf_path)

    monkeypatch.setattr(pdf_export, "docx_to_pdf", fake)
    return fake


def _outline_titles(outline) -> list[str]:
    """Плоский список заголовков закладок pypdf (с вложенными группами)."""
    titles = []
    for item in outline:
        if isinstance(item, list):
            titles.extend(_outline_titles(item))
        elif isinstance(item, dict):
            title = item.get("/Title")
            if title:
                titles.append(str(title))
    return titles


def test_build_pdf_with_appendix_merges_pdfs_in_order(tmp_path, monkeypatch):
    pytest.importorskip("pypdf")
    _stub_docx_to_pdf(monkeypatch)
    first = _one_page_pdf(tmp_path / "first.pdf", (400, 300), "red")
    second = _one_page_pdf(tmp_path / "second.pdf", (500, 400), "green")
    docx_path = tmp_path / "doc.docx"
    docx_path.write_bytes(b"docx")

    result = pdf_export.build_pdf_with_appendix(
        docx_path, tmp_path / "out.pdf", [first, second])
    assert result == {"pages": 3, "appended": 2, "skipped": []}

    import pypdf

    reader = pypdf.PdfReader(tmp_path / "out.pdf")
    sizes = [
        (round(float(page.mediabox.width)), round(float(page.mediabox.height)))
        for page in reader.pages
    ]
    # сначала базовый документ, затем приложения строго в порядке выбора
    assert sizes == [(300, 200), (400, 300), (500, 400)]
    assert {"first", "second"} <= set(_outline_titles(reader.outline))


def test_build_pdf_with_appendix_fits_jpg_into_a4(tmp_path, monkeypatch):
    pytest.importorskip("pypdf")
    pymupdf = pytest.importorskip("pymupdf")
    _stub_docx_to_pdf(monkeypatch)
    jpg = tmp_path / "scan.jpg"
    Image.new("RGB", (700, 300), "black").save(jpg, quality=95)
    docx_path = tmp_path / "doc.docx"
    docx_path.write_bytes(b"docx")

    result = pdf_export.build_pdf_with_appendix(
        docx_path, tmp_path / "out.pdf", [jpg])
    assert result["pages"] == 2
    assert result["appended"] == 1

    with pymupdf.open(tmp_path / "out.pdf") as document:
        page = document[1]
        page_width, page_height = page.rect.width, page.rect.height
        assert abs(page_width - 595.28) < 1.5   # A4
        assert abs(page_height - 841.89) < 1.5
        pix = page.get_pixmap(dpi=72, colorspace=pymupdf.csRGB, alpha=False)
        rendered = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)

    # Чёрная картинка целиком: по её границам видно поля и сохранение пропорций.
    dark = rendered.convert("L").point(lambda value: 255 if value < 128 else 0)
    box = dark.getbbox()
    assert box is not None
    left, top, right, bottom = box
    width, height = right - left, bottom - top
    assert abs(width / height - 700 / 300) < 0.06   # не растянута
    assert left >= 38 and right <= page_width - 38    # поля ~15 мм
    assert top >= 38 and bottom <= page_height - 38   # не обрезана


def test_build_pdf_with_appendix_skips_missing_and_broken(tmp_path, monkeypatch):
    pytest.importorskip("pypdf")
    _stub_docx_to_pdf(monkeypatch)
    valid = _one_page_pdf(tmp_path / "valid.pdf", (350, 250), "blue")
    missing = tmp_path / "missing.pdf"
    broken = tmp_path / "broken.png"
    broken.write_bytes(b"not a png at all")
    docx_path = tmp_path / "doc.docx"
    docx_path.write_bytes(b"docx")

    result = pdf_export.build_pdf_with_appendix(
        docx_path, tmp_path / "out.pdf", [valid, missing, broken])
    assert result["pages"] == 2                 # база + единственный валидный
    assert result["appended"] == 1
    skipped = dict(result["skipped"])
    assert str(missing) in skipped
    assert "не найден" in skipped[str(missing)]
    assert str(broken) in skipped


def test_build_pdf_with_appendix_without_files_keeps_base(tmp_path, monkeypatch):
    pytest.importorskip("pypdf")
    _stub_docx_to_pdf(monkeypatch, pages=2)
    docx_path = tmp_path / "doc.docx"
    docx_path.write_bytes(b"docx")

    result = pdf_export.build_pdf_with_appendix(
        docx_path, tmp_path / "out.pdf", [])
    assert result == {"pages": 2, "appended": 0, "skipped": []}

    import pypdf

    assert len(pypdf.PdfReader(tmp_path / "out.pdf").pages) == 2


def test_docx_appendix_is_converted_by_word_function(tmp_path, monkeypatch):
    """DOCX-приложение уходит в конвертер Word отдельным временным PDF."""
    pytest.importorskip("pypdf")
    calls = []

    def fake(docx_path, pdf_path, timeout=120.0):
        calls.append((Path(docx_path), Path(pdf_path)))
        pages = 1 if len(calls) == 1 else 2
        images = [Image.new("RGB", (300, 200), "white") for _ in range(pages)]
        images[0].save(pdf_path, "PDF", save_all=True,
                       append_images=images[1:], resolution=72)
        return Path(pdf_path)

    monkeypatch.setattr(pdf_export, "docx_to_pdf", fake)
    base_docx = tmp_path / "doc.docx"
    base_docx.write_bytes(b"docx")
    appendix_docx = tmp_path / "diplom.docx"
    appendix_docx.write_bytes(b"docx")

    result = pdf_export.build_pdf_with_appendix(
        base_docx, tmp_path / "out.pdf", [appendix_docx])
    assert result["pages"] == 3
    assert result["skipped"] == []
    assert len(calls) == 2
    assert calls[0][0] == base_docx.resolve()
    assert calls[1][0] == appendix_docx
    assert calls[1][1].name.startswith("word_")


def test_panel_pdf_button_builds_with_appendix(tk_root, tmp_path, monkeypatch):
    """Кнопка «Скачать PDF» передаёт в сборщик галочки документов и СРО."""
    from tkinter import filedialog

    from photogrid.documents import panel as panel_module

    panel = _panel(tk_root, "kp")
    try:
        panel.out_no_var.set("1714")
        panel._set_text(panel.addr_text, "Соломиной Ангелине Владимировне")
        panel._set_text(panel.questions_text, "Какова причина образования следов влаги?")
        panel.price_var.set("135000")
        panel.term_var.set("10-15")
        panel._select_expert_keys(["щавелев"])
        selected = panel._make_proposal().appendix_files()
        assert selected

        capture: dict = {"initial": []}

        def fake_build(docx_path, pdf_path, appendix_files, **kwargs):
            capture["files"] = list(appendix_files)
            Path(pdf_path).write_bytes(b"%PDF-1.4 fake")
            return {"pages": 5, "appended": len(appendix_files), "skipped": []}

        def fake_save(**kwargs):
            capture["initial"].append(kwargs.get("initialfile"))
            return str(tmp_path / "out.pdf")

        def fake_run_task(label, worker):
            panel._set_status(worker())

        monkeypatch.setattr(pdf_export, "word_available", lambda: True)
        monkeypatch.setattr(pdf_export, "build_pdf_with_appendix", fake_build)
        monkeypatch.setattr(
            panel_module, "build_proposal_docx",
            lambda model, path: Path(path).write_bytes(b"docx"))
        monkeypatch.setattr(filedialog, "asksaveasfilename", fake_save)
        monkeypatch.setattr(panel, "_run_task", fake_run_task)

        panel._save_pdf()
        assert capture["files"] == selected
        assert capture["initial"][-1].endswith(" (с приложениями).pdf")
        assert panel._status_full == "PDF с приложениями: 5 стр."

        # Без галочек и без СРО — прежнее имя файла и честный статус.
        panel._docs_select_none()
        panel._set_org("ano")
        panel._save_pdf()
        assert capture["files"] == []
        assert " (с приложениями)" not in capture["initial"][-1]
        assert panel._status_full == "PDF: 5 стр. (приложения не выбраны)"
    finally:
        panel.destroy()


# ======================================================== HUD-раздел 12: КП/Договор
def _fill_required(panel, *, object_name="квартиры, расположенной по адресу: г. Калининград"):
    """Заполнить обязательные поля КП (кнопка «СФОРМИРОВАТЬ» станет активной)."""
    panel.out_no_var.set("1714")
    panel._set_text(panel.addr_text, "Соломиной Ангелине Владимировне")
    panel.object_var.set(object_name)
    panel.price_var.set("135000")
    panel._update_words()
    panel._select_expert_keys(["щавелев"])


def _pump_until(root, cond, timeout=5.0):
    import time
    end = time.time() + timeout
    while time.time() < end:
        root.update()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def test_panel_hud_frame_and_kind_switch(tk_root):
    panel = _panel(tk_root, "kp")
    try:
        assert panel.title_label.cget("text") == "Коммерческое предложение"
        assert panel._kind_tabs.get() == "kp"
        assert panel._org_tabs.get() in ("ooo", "ano", "ip")
        assert "ИТОГО:" in panel.sum_label.cget("text")

        panel.out_no_var.set("42")
        panel.price_var.set("100000")
        panel._set_text(panel.addr_text, "Иванову Ивану Ивановичу")
        panel._switch_kind("dogovor")
        tk_root.update()
        assert panel.kind == "dogovor"
        assert panel.title_label.cget("text") == "Договор"
        assert panel._kind_tabs.get() == "dogovor"
        assert panel.out_no_var.get() == "42"
        assert panel.price_var.get() == "100000"
        texts = _label_texts(panel)
        assert "Объект" not in texts and "Вид экспертизы" not in texts
        assert "Паспорт" in texts

        panel._switch_kind("kp")
        tk_root.update()
        assert panel.kind == "kp"
        assert panel.title_label.cget("text") == "Коммерческое предложение"
        assert panel.price_var.get() == "100000"
    finally:
        panel.destroy()


def test_panel_form_button_disabled_until_required_fields(tk_root):
    panel = _panel(tk_root, "kp")
    try:
        assert panel.btn_form.text == "СФОРМИРОВАТЬ"
        assert panel.btn_form.is_enabled() is False
        hint = panel.validation_hint.cget("text")
        for word in ("заказчик", "объект", "стоимость"):
            assert word in hint

        panel.out_no_var.set("1714")
        panel._set_text(panel.addr_text, "Соломиной Ангелине Владимировне")
        assert panel.btn_form.is_enabled() is False       # объекта и цены нет
        panel.object_var.set("квартиры")
        panel.price_var.set("135000")
        panel._update_words()
        assert panel.btn_form.is_enabled() is True
        assert "СФОРМИРОВАТЬ" in panel.validation_hint.cget("text")

        panel.object_var.set("")
        panel._refresh_validation()
        assert panel.btn_form.is_enabled() is False
        assert "объект" in panel.validation_hint.cget("text")

        panel.expert_picker.select_keys([], notify=False)
        panel._on_expert_selection()
        assert panel.btn_form.is_enabled() is False
        assert "эксперт" in panel.validation_hint.cget("text")
    finally:
        panel.destroy()


def test_panel_inline_validation_red_frames_and_captions(tk_root):
    panel = _panel(tk_root, "kp")
    try:
        panel._set_text(panel.addr_text, "")
        panel.object_var.set("")
        panel.price_var.set("0")
        panel._touched.update({"customer", "object", "price"})
        panel._refresh_validation(show_all=True)
        tk_root.update()
        red = "#EF4444"
        for key in ("customer", "object", "price"):
            assert panel._field_frames[key].cget("highlightbackground") == red
            assert panel._error_labels[key].cget("text")
        assert "Укажите заказчика" in panel._error_labels["customer"].cget("text")
        assert panel.btn_form.is_enabled() is False

        # заполнили — рамка снова обычная, подписи исчезли
        panel._set_text(panel.addr_text, "Соломиной Ангелине Владимировне")
        panel.object_var.set("квартиры")
        panel.price_var.set("1200")
        panel._update_words()
        panel._refresh_validation()
        tk_root.update()
        assert panel._field_frames["customer"].cget("highlightbackground") != red
        assert panel._error_labels["customer"].cget("text") == ""
        assert panel.btn_form.is_enabled() is True
    finally:
        panel.destroy()


def test_panel_form_action_blocks_until_valid(tk_root):
    panel = _panel(tk_root, "kp")
    try:
        calls = []
        panel._save_word = lambda: calls.append("save")
        panel._form_action()
        assert calls == []
        assert panel._status_error is True

        _fill_required(panel)
        panel._form_action()
        assert calls == ["save"]
    finally:
        panel.destroy()


def test_panel_expert_search_and_specialization(tk_root):
    from photogrid.documents import panel as panel_module

    panel = _panel(tk_root, "kp")
    try:
        total = len(panel.expert_picker.all_experts)
        assert total > 1
        panel.expert_search_var.set("мунько")
        tk_root.update()
        assert len(panel.expert_picker.experts) == 1
        assert panel.expert_picker.experts[0].key == "мунько"
        assert panel._selected_experts()                   # выбор не сбросился
        assert panel.selected_label.cget("text").startswith("Выбрано: 1")
        assert "Найдено: 1" in panel.expert_found_label.cget("text")

        panel.expert_search_var.set("такого-нет")
        tk_root.update()
        assert panel.expert_picker.experts == []
        assert "Выбрано:" in panel.selected_label.cget("text")

        panel.expert_search_var.set("")
        tk_root.update()
        assert len(panel.expert_picker.experts) == total

        expert = panel.expert_picker.all_experts[0]
        assert panel_module._expert_specialization(expert)
        assert panel_module._doc_kind_counts(expert)
    finally:
        panel.destroy()


def test_panel_expert_cards_selected_highlight(tk_root):
    panel = _panel(tk_root, "kp")
    try:
        panel._select_expert_keys(["щавелев", "мунько"])
        tk_root.update()
        assert set(panel.expert_picker.selected_keys()) == {"щавелев", "мунько"}
        assert panel.selected_label.cget("text") == "Выбрано: 2"
        assert "Выбрано: 2" in panel.selected_label.cget("text")
    finally:
        panel.destroy()


def test_panel_sum_in_bottom_bar(tk_root):
    panel = _panel(tk_root, "kp")
    try:
        panel.price_var.set("135000")
        panel._update_words()
        assert panel.sum_label.cget("text") == "ИТОГО: 135 000 руб."
        panel.price_var.set("")
        panel._update_words()
        assert panel.sum_label.cget("text") == "ИТОГО: —"
    finally:
        panel.destroy()


def test_panel_progress_success_and_open_actions(tk_root, tmp_path):
    import time

    panel = _panel(tk_root, "kp")
    try:
        target = tmp_path / "КП.docx"
        target.write_bytes(b"docx")
        panel._pending_path = str(target)

        def work():
            time.sleep(0.35)                 # успеваем увидеть индикатор
            return "Word сохранён: КП.docx"

        panel._run_task("Собираю документ…", work)
        assert panel._busy is True
        assert panel._progress_shown is True
        assert panel.progress.winfo_manager() == "grid"
        assert panel._status_full == "Собираю документ…"
        assert panel.btn_form.is_enabled() is False

        assert _pump_until(tk_root, lambda: not panel._busy)
        assert panel._status_full == "Word сохранён: КП.docx"
        assert panel._progress_shown is False
        assert panel.btn_open_file.winfo_manager() == "grid"
        assert panel.btn_open_folder.winfo_manager() == "grid"
        assert panel._last_saved == str(target)
    finally:
        panel.destroy()


def test_panel_progress_error_is_a_line_not_a_dialog(tk_root):
    panel = _panel(tk_root, "kp")
    try:
        def boom():
            raise RuntimeError("Word не отвечает")
        panel._run_task("Собираю документ…", boom)
        assert _pump_until(tk_root, lambda: not panel._busy)
        assert "Word не отвечает" in panel._status_full
        assert panel._status_error is True
        assert panel.status.cget("fg") == "#EF4444"
        assert panel._progress_shown is False
        assert panel.btn_open_file.winfo_manager() == ""
        assert panel.winfo_exists()
    finally:
        panel.destroy()


def test_panel_open_file_and_folder_actions(tk_root, tmp_path, monkeypatch):
    from photogrid.documents import panel as panel_module

    panel = _panel(tk_root, "kp")
    try:
        target = tmp_path / "out.docx"
        target.write_bytes(b"docx")
        panel._last_saved = str(target)
        started = []
        monkeypatch.setattr(panel_module.os, "startfile",
                            lambda path: started.append(path), raising=False)
        panel._open_saved_file()
        assert started == [str(target)]
        assert "Открыт файл" in panel._status_full

        launched = []
        monkeypatch.setattr(panel_module.subprocess, "Popen",
                            lambda args, **kwargs: launched.append(args))
        panel._open_saved_folder()
        assert launched and "explorer" in launched[-1][0]
        assert "Открыта папка" in panel._status_full
    finally:
        panel.destroy()

