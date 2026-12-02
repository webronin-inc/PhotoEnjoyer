"""Модели данных КП и договора, загрузка справочников и подбор экспертов.

Пакет не должен требовать дисплея: здесь нет ни Tkinter, ни Pillow. Все
пути к превью и логотипам разрешаются относительно ``data/`` пакета, поэтому
данные работают и из исходников, и из сборки PyInstaller.
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

from . import money


__all__ = [
    "Firm", "Expert", "ExpertDoc", "DocumentRef", "ProposalDocument",
    "Customer", "Proposal", "Contract",
    "load_firms", "firms", "get_firm", "load_experts", "experts", "get_expert",
    "areas", "area_info", "resolve_area", "experts_for_area", "docs_for_expert",
    "AREA_GROUPS", "area_group_key", "area_groups", "area_codes", "group_for_code",
    "split_questions", "sign_dir", "sign_asset", "stamp_asset", "signature_asset",
    "format_date_dot", "format_date_long", "parse_date", "MONTHS_GENITIVE",
    "INTRO_MODES", "PAYMENT_MODES", "TERM_PHRASES",
    "SRO_ATTACHMENT_LINE", "sro_document", "sro_available", "document_file_path",
]


MONTHS_GENITIVE = (
    "", "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)

INTRO_MODES = (
    ("request", "По запросу"),
    ("request_date", "По запросу с датой"),
    ("case", "По гражданскому делу"),
    ("case_framed", "В рамках дела"),
    ("appraisal", "Услуги по оценке"),
    ("price_offer", "Ценовое предложение"),
)

PAYMENT_MODES = (
    ("100", "100 % при заключении"),
    ("50/50", "50 % + 50 %"),
)

TERM_PHRASES = (
    "Срок проведения работ по всем объектам –",
    "Срок проведения –",
    "Срок предоставления заключения эксперта –",
    "Срок изготовления экспертизы –",
    "Срок проведения работ –",
)


# ------------------------------------------------------------------ виды экспертизы
# Пользовательский справочник: в панели и в КП показываем не коды Минюста, а
# понятные виды экспертизы. Один вид может включать несколько кодов, потому что
# «строительно-техническая» в данных — это 16.1 (технические исследования) и
# 16.2 (стоимостные). Из-за этого сертификат 16.2 раньше не находился в виде
# 16.1, хотя эксперт один и тот же.
#
# Наборы кодов сверены с ``direction_codes`` в data/experts.json: у «Товароведческой»
# в ТЗ были только 12.1/12.2/29.1, но товароведческие сертификаты в данных
# помечены 19.1/19.2 — добавляем их, иначе эксперты-товароведы не находятся.
AREA_GROUPS = {
    "stroytech": {
        "label": "Строительно-техническая",
        "codes": ("16.1", "16.2"),
        "kind": "area",
    },
    "zemleustroystvo": {
        "label": "Землеустроительная",
        "codes": ("27.1", "27.2"),
        "kind": "area",
    },
    "ocenka": {
        "label": "Оценка",
        "codes": ("34.1", "19.1", "19.2"),
        "kind": "area",
    },
    "finance": {
        "label": "Финансово-экономическая",
        "codes": ("17.2",),
        "kind": "area",
    },
    "tovaroved": {
        "label": "Товароведческая",
        "codes": ("19.1", "19.2", "12.1", "12.2", "29.1"),
        "kind": "area",
    },
    "avto": {
        "label": "Автотехническая",
        "codes": ("18.1",),
        "kind": "area",
    },
    "poch": {
        "label": "Почерковедческая",
        "codes": ("1.1",),
        "kind": "area",
    },
    "pozh": {
        "label": "Пожарно-техническая",
        "codes": ("14.1",),
        "kind": "area",
    },
    "ohrana": {
        "label": "Охрана труда",
        "codes": ("13.1",),
        "kind": "area",
    },
    "lingvo": {
        "label": "Лингвистическая",
        "codes": ("26.1",),
        "kind": "area",
    },
    "psycho": {
        "label": "Психолого-педагогическая",
        "codes": ("психо",),
        "kind": "area",
    },
    # рецензия — не вид экспертизы, а отдельный режим работы панели
    "review": {
        "label": "Рецензия",
        "codes": (),
        "kind": "review",
    },
}

# Основная группа для кода: по ней выбираем вид в форме при применении шаблона.
# 19.1/19.2 входят сразу в «Оценку» (по ТЗ) и в «Товароведческую» (по данным),
# поэтому для шаблона «Товароведение» важна именно товароведческая группа.
_GROUP_BY_CODE = {
    "16.1": "stroytech", "16.2": "stroytech",
    "27.1": "zemleustroystvo", "27.2": "zemleustroystvo",
    "34.1": "ocenka", "19.1": "tovaroved", "19.2": "tovaroved",
    "17.2": "finance", "12.1": "tovaroved", "12.2": "tovaroved",
    "29.1": "tovaroved", "18.1": "avto", "1.1": "poch",
    "14.1": "pozh", "13.1": "ohrana", "26.1": "lingvo", "психо": "psycho",
}


# ------------------------------------------------------------------ пути и JSON
def _package_dir() -> Path:
    return Path(__file__).resolve().parent


def data_dir() -> Path:
    """Папка с firms.json/experts.json — в исходниках или внутри EXE."""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "photogrid" / "documents" / "data")
    candidates.append(_package_dir() / "data")
    for path in candidates:
        if (path / "firms.json").exists():
            return path
    return candidates[-1]


def _read_json(name: str) -> dict:
    path = data_dir() / name
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"Не найден файл данных {name}. Ожидался: {path}"
        ) from exc


def _asset_file(raw, folders: tuple[str, ...]) -> Path | None:
    """Найти файл данных по «виртуальному» пути из JSON.

    В ``experts.json`` пути записаны в стиле исходников
    (``media/previews/Щавелев_Стройтех.jpg``), а в пакете картинки лежат в
    ``data/previews``. Поэтому ищем по имени файла в перечисленных папках:
    так один и тот же JSON работает и из исходников, и из сборки.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    path = Path(text)
    candidates: list[Path] = []
    if path.is_absolute():
        candidates.append(path)
    else:
        name = path.name
        candidates.extend(data_dir() / folder / name for folder in folders)
        candidates.append(data_dir() / name)
        candidates.append(_project_root() / path)
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def _preview_path(raw) -> Path | None:
    """Превью для плиток и окна просмотра (JPEG высокого разрешения)."""
    return _asset_file(raw, ("previews", "scans"))


def _appendix_path(raw) -> Path | None:
    """Файл для приложений PDF: отдельная папка scans, иначе превью."""
    return _asset_file(raw, ("scans", "previews"))


@lru_cache(maxsize=256)
def _thumb_file(preview: str) -> Path | None:
    """Миниатюра 240 px для плиток панели (кэш рядом с превью)."""
    if not preview:
        return None
    path = data_dir() / "thumbs" / f"{Path(preview).stem}.jpg"
    return path if path.is_file() else None


def _logo_path(raw) -> Path | None:
    if not raw:
        return None
    path = data_dir() / Path(str(raw)).name
    return path if path.exists() else None


def _project_root() -> Path:
    """Корень проекта (папка PhotoEnjoyer), рядом с пакетом ``photogrid``."""
    return _package_dir().parents[1]


def _document_candidates(raw) -> list[Path]:
    """Куда смотреть исходник документа: ``media/experts/...`` из experts.json.

    В ``experts.json`` путь записан от корня проекта (``media/experts/…``), а
    рядом с запущенным приложением медиа может лежать и внутри ``data/``.
    Порядок важен: сначала корень проекта, затем папка данных, затем сам файл
    без подпапок — так работает и исходники, и собранный EXE.
    """
    text = str(raw or "").strip()
    if not text:
        return []
    path = Path(text)
    if path.is_absolute():
        return [path]
    return [
        _project_root() / path,
        data_dir() / path,
        data_dir() / path.name,
    ]


def document_file_path(raw) -> Path | None:
    """Абсолютный путь к исходнику документа, если файл действительно есть."""
    for candidate in _document_candidates(raw):
        if candidate.is_file():
            return candidate.resolve()
    return None


def _firm_sro_file(key: str, raw_file) -> Path | None:
    """Файл свидетельства СРО организации.

    В ``firms.json`` поле ``sro.file`` пока не заполнено, поэтому пробуем и
    договорённость об имени: ``sro_ooo.pdf`` / ``sro_ooo.png`` рядом с данными
    или в ``media``. Нет файла — не страшно: в КП уйдёт только текстовая строка.
    """
    names = []
    if raw_file:
        names.append(raw_file)
    names.extend((f"sro_{key}.pdf", f"sro_{key}.docx",
                  f"sro_{key}.png", f"sro_{key}.jpg"))
    for name in names:
        path = document_file_path(name)
        if path is not None:
            return path
    return None


def sign_dir() -> Path:
    """Папка с печатями и подписью: data/sign (может ещё не существовать)."""
    return data_dir() / "sign"


def sign_asset(name: str) -> Path | None:
    """Путь к картинке подписи/печати, если файл уже положили рядом с данными.

    Третий агент готовит ``data/sign/*.png`` параллельно, поэтому отсутствие
    файла — штатная ситуация: документ собирается только с текстовой подписью.
    """
    if not name:
        return None
    path = sign_dir() / Path(str(name)).name
    return path if path.exists() else None


def stamp_asset(firm) -> Path | None:
    """Печать организации: stamp_ooo.png / stamp_ano.png / stamp_ip.png."""
    key = getattr(firm, "key", firm)
    return sign_asset(f"stamp_{key}.png")


def signature_asset() -> Path | None:
    """Общая подпись руководителя: sign_common.png."""
    return sign_asset("sign_common.png")


# ------------------------------------------------------------------ даты
def parse_date(value, default=None):
    """Принять date/datetime/«01.12.2026»/«2026-12-01»; иначе default."""
    if value is None or value == "":
        return default
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return default


def format_date_dot(value) -> str:
    """01.12.2026 — формат строки «Исх. № … от …»."""
    parsed = parse_date(value)
    return f"{parsed:%d.%m.%Y}" if parsed else ""


def format_date_long(value) -> str:
    """«01» декабря 2026 года — формат даты договора."""
    parsed = parse_date(value)
    if not parsed:
        return ""
    return f"«{parsed.day:02d}» {MONTHS_GENITIVE[parsed.month]} {parsed.year} года"


# ------------------------------------------------------------------ фирмы
@dataclass(frozen=True)
class Firm:
    """Одна из трёх организаций: ООО, АНО или ИП."""

    key: str
    label: str
    kind: str
    full_name: str
    short_name: str
    name_in_sentence: str
    brand_line: str
    brand_line_caps: bool
    inn: str
    kpp: str
    ogrn: str
    ogrnip: str
    okpo: str
    addr_legal: str
    addr_postal: str
    addr_factual: str
    phone: str
    phone2: str
    email: str
    email_alt: str
    site: str
    rs: str
    bank_name: str
    bik: str
    ks: str
    signatory_title: str
    signatory_title_header: str
    signatory_name_short: str
    signatory_name_full: str
    signatory_name_genitive: str
    signatory_name_instrumental: str
    signatory_basis: str
    signatory_gender: str
    kp_signature_lines: tuple[str, ...]
    kp_signature_prefix: str
    vat: str
    vat_reason: str
    usn: bool
    sro_is_member: bool
    sro_text: str
    sro_registry: str
    sro_file: Path | None
    logo_path: Path | None
    logo_width_cm: float
    kp_template_pages: int
    dogovor_subject: str
    todo: tuple[str, ...] = ()

    # ---- производные строки шапки
    @property
    def legal_line(self) -> str:
        parts = []
        if self.inn:
            parts.append(f"ИНН {self.inn}")
        if self.kpp:
            parts.append(f"КПП {self.kpp}")
        if self.ogrn:
            parts.append(f"ОГРН {self.ogrn}")
        if self.ogrnip and self.ogrnip != "TODO":
            parts.append(f"ОГРНИП {self.ogrnip}")
        return " ".join(parts)

    @property
    def contacts_line(self) -> str:
        pieces = []
        if self.phone:
            pieces.append(f"Телефон {self.phone}")
        if self.phone2:
            pieces.append(self.phone2)
        if self.email and self.email != "TODO":
            pieces.append(f"email: {self.email}")
        return ", ".join(pieces)

    @property
    def header_name_lines(self) -> list[str]:
        if self.key == "ano":
            return [line.strip() for line in self.brand_line.splitlines() if line.strip()]
        if self.key == "ip":
            return [self.brand_line, "ИНДИВИДУАЛЬНЫЙ ПРЕДПРИНИМАТЕЛЬ ЩАВЕЛЕВА Е.Н."]
        return [line.strip() for line in self.brand_line.splitlines() if line.strip()]

    @property
    def header_requisites(self) -> list[str]:
        lines: list[str] = []
        if self.legal_line:
            lines.append(self.legal_line)
        if self.addr_legal:
            lines.append(f"Юридический адрес: {self.addr_legal}")
        if self.key == "ooo" and self.addr_postal:
            lines.append(f"Почтовый адрес: {self.addr_postal}")
        if self.contacts_line:
            lines.append(self.contacts_line)
        if self.site:
            lines.append(f"Сайт: {self.site}")
        return lines

    @property
    def signature_lines(self) -> list[str]:
        if self.kp_signature_lines:
            return list(self.kp_signature_lines)
        return [self.signatory_title_header, self.signatory_name_short]

    @property
    def has_bank(self) -> bool:
        return bool(self.rs and self.rs != "TODO" and self.bank_name != "TODO")

    @property
    def signatory_title_genitive(self) -> str:
        title = self.signatory_title
        if title.startswith("Генеральный директор"):
            return title.replace("Генеральный директор", "Генерального директора", 1)
        if title.startswith("Директор"):
            return title.replace("Директор", "Директора", 1)
        if title == "ИП":
            return "Индивидуального предпринимателя"
        return title

    @property
    def basis_genitive(self) -> str:
        """«Устав» -> «Устава», «свидетельство …» -> «свидетельства …»."""
        basis = (self.signatory_basis or "Устав").strip()
        if basis.lower().startswith("устав"):
            return "Устава"
        if basis.lower().startswith("свидетельство"):
            return "свидетельства" + basis[len("свидетельство"):]
        return basis

    @property
    def facsimile_person(self) -> str:
        if self.key == "ip":
            return f"Индивидуального предпринимателя {self.signatory_name_genitive}"
        title = self.signatory_title_genitive
        # «Директор АНО» + «АНО «…»» не должно давать «Директора АНО АНО …»
        if title.endswith(" АНО") and self.short_name.startswith("АНО"):
            title = title[:-4]
        return f"{title} {self.short_name}, {self.signatory_name_genitive}"

    @property
    def signatory_acts_female(self) -> bool:
        return self.signatory_gender == "f"

    @classmethod
    def from_dict(cls, key: str, raw: dict) -> "Firm":
        legal = raw.get("legal") or {}
        addresses = raw.get("addresses") or {}
        contacts = raw.get("contacts") or {}
        bank = raw.get("bank") or {}
        signatory = raw.get("signatory") or {}
        signature = raw.get("kp_signature_block") or {}
        tax = raw.get("tax") or {}
        sro = raw.get("sro") or {}
        branding = raw.get("branding") or {}
        templates = raw.get("templates") or {}
        logo_width = {"ooo": 2.5, "ano": 2.7, "ip": 2.8}.get(key, 2.6)
        return cls(
            key=key,
            label=raw.get("label") or key.upper(),
            kind=raw.get("kind") or key.upper(),
            full_name=raw.get("full_name") or "",
            short_name=raw.get("short_name") or "",
            name_in_sentence=raw.get("name_in_sentence") or raw.get("short_name") or "",
            brand_line=raw.get("brand_line") or "",
            brand_line_caps=bool(raw.get("brand_line_caps")),
            inn=legal.get("inn") or "",
            kpp=legal.get("kpp") or "",
            ogrn=legal.get("ogrn") or "",
            ogrnip=legal.get("ogrnip") or "",
            okpo=legal.get("okpo") or "",
            addr_legal=addresses.get("legal") or "",
            addr_postal=addresses.get("postal") or "",
            addr_factual=addresses.get("factual") or "",
            phone=contacts.get("phone") or "",
            phone2=contacts.get("phone2") or "",
            email=contacts.get("email") or "",
            email_alt=contacts.get("email_alt") or "",
            site=contacts.get("site") or "",
            rs=bank.get("rs") or "",
            bank_name=bank.get("bank_name") or "",
            bik=bank.get("bik") or "",
            ks=bank.get("ks") or "",
            signatory_title=signatory.get("title") or "",
            signatory_title_header=signatory.get("title_in_header") or "",
            signatory_name_short=signatory.get("name_short") or "",
            signatory_name_full=signatory.get("name_full") or "",
            signatory_name_genitive=signatory.get("name_genitive") or "",
            signatory_name_instrumental=signatory.get("name_instrumental") or "",
            signatory_basis=signatory.get("basis") or "Устава",
            signatory_gender=signatory.get("gender") or "f",
            kp_signature_lines=tuple(signature.get("lines") or ()),
            kp_signature_prefix=raw.get("signature_kp_prefix") or "",
            vat=tax.get("vat") or "НДС не облагается",
            vat_reason=tax.get("vat_reason") or "",
            usn=bool(tax.get("usn")),
            sro_is_member=bool(sro.get("is_member")),
            sro_text=sro.get("text") or "",
            sro_registry=sro.get("registry_number") or "",
            sro_file=_firm_sro_file(key, sro.get("file")),
            logo_path=_logo_path(branding.get("logo")),
            logo_width_cm=logo_width,
            kp_template_pages=int(templates.get("kp_pages") or 1),
            dogovor_subject=templates.get("dogovor_subject") or "на проведение работ/ услуг по экспертизе",
            todo=tuple(raw.get("todo") or ()),
        )


@lru_cache(maxsize=1)
def load_firms() -> dict[str, Firm]:
    """Загрузить и закэшировать три организации из firms.json."""
    raw = _read_json("firms.json").get("firms") or {}
    order = ("ooo", "ano", "ip")
    result: dict[str, Firm] = {}
    for key in order:
        if key in raw:
            result[key] = Firm.from_dict(key, raw[key])
    for key, value in raw.items():
        if key not in result:
            result[key] = Firm.from_dict(key, value)
    return result


def firms() -> list[Firm]:
    """Список организаций в порядке ООО / АНО / ИП."""
    return list(load_firms().values())


def get_firm(key: str) -> Firm:
    """Найти организацию по ooo/ano/ip или по подписи ООО/АНО/ИП."""
    if isinstance(key, Firm):
        return key
    text = str(key or "").strip().lower()
    mapping = {"ооо": "ooo", "ooo": "ooo", "ано": "ano", "ano": "ano", "ип": "ip", "ip": "ip"}
    code = mapping.get(text, text)
    cached = load_firms()
    if code in cached:
        return cached[code]
    for firm in cached.values():
        if text in (firm.label.lower(), firm.short_name.lower(), firm.key):
            return firm
    raise KeyError(f"неизвестная организация: {key}")


# ------------------------------------------------------------------ эксперты
@dataclass(frozen=True)
class ExpertDoc:
    """Диплом, сертификат, СРО или полис конкретного эксперта."""

    file: str
    title: str
    kind: str
    doc_form: str
    direction_code: str
    cert_number: str
    cert_valid_until: str
    cert_system: str
    area_code: str
    pages: int | None
    preview_path: Path | None
    path: str = ""
    document_path: Path | None = None
    appendix_path: Path | None = None
    thumb_path: Path | None = None

    @property
    def has_preview(self) -> bool:
        return self.preview_path is not None

    @property
    def is_sro(self) -> bool:
        """Свидетельство о членстве в СРО — отдельный вид приложения."""
        return (self.kind or "").strip().lower() == "сро"

    @property
    def attachment_path(self) -> Path | None:
        """Файл для приложений: высокое разрешение, затем исходник, затем превью.

        В собранной программе исходников ``media/experts/…`` нет, поэтому
        главный путь — ``appendix`` из ``experts.json`` (JPEG 1100 px).
        """
        return self.appendix_path or self.document_path or self.preview_path

    @property
    def label(self) -> str:
        """Подпись плитки: «Сертификат · Стройтех»."""
        kind = (self.kind or "документ").capitalize()
        return f"{kind} · {self.title}"

    @property
    def detail(self) -> str:
        """Строка с номером сертификата и направлением, если они известны."""
        pieces = []
        if self.cert_number:
            pieces.append(f"№ {self.cert_number}")
        if self.direction_code:
            pieces.append(f"направление {self.direction_code}")
        if self.cert_valid_until:
            pieces.append(f"до {self.cert_valid_until}")
        return " · ".join(pieces)

    @classmethod
    def from_dict(cls, raw: dict) -> "ExpertDoc":
        path = raw.get("path") or ""
        preview = _preview_path(raw.get("preview"))
        appendix = _appendix_path(raw.get("appendix")) or preview
        return cls(
            file=raw.get("file") or "",
            title=raw.get("title") or "",
            kind=raw.get("kind") or "",
            doc_form=raw.get("doc_form") or "",
            direction_code=raw.get("direction_code") or "",
            cert_number=raw.get("cert_number") or "",
            cert_valid_until=raw.get("cert_valid_until") or "",
            cert_system=raw.get("cert_system") or "",
            area_code=raw.get("area_code") or "",
            pages=raw.get("pages"),
            preview_path=preview,
            path=path,
            document_path=document_file_path(path),
            appendix_path=appendix,
            thumb_path=_thumb_file(str(preview) if preview else ""),
        )


def _neutralize_specialist(text: str) -> str:
    """Приводим обозначение людей, выполняющих экспертизу, к слову «эксперт».

    Официальные названия документов в данных иногда содержат «диплом
    специалиста»; при явном выборе документов такие строки попадают в текст
    КП, поэтому заменяем только корень и сохраняем падеж
    («специалистами» → «экспертами»).
    """
    if not text:
        return text
    return (str(text)
            .replace("Специалист", "Эксперт")
            .replace("специалист", "эксперт"))


def _patronymic_is_female(name: str) -> bool:
    parts = (name or "").split()
    if len(parts) >= 3:
        patronymic = parts[2].lower()
        return patronymic.endswith(("вна", "чна", "ична"))
    surname = parts[0].lower() if parts else ""
    return surname.endswith(("ова", "ева", "ина", "ая", "яя"))


@dataclass(frozen=True)
class Expert:
    """Карточка эксперта с документами и готовыми формулировками."""

    key: str
    folder: str
    name: str
    name_instrumental: str
    name_source: str
    direction_codes: tuple[str, ...]
    documents: tuple[ExpertDoc, ...]
    kp_credential_quotes: tuple[str, ...]

    @property
    def is_female(self) -> bool:
        return _patronymic_is_female(self.name)

    @property
    def has_documents(self) -> bool:
        return bool(self.documents)

    @property
    def previews_count(self) -> int:
        return sum(1 for doc in self.documents if doc.has_preview)

    def doc_matches_area(self, doc: ExpertDoc, area) -> bool:
        if not area:
            return True
        codes = area_codes(area)
        return (
            any(code in (doc.direction_code, doc.area_code) for code in codes)
            or any(code in self.direction_codes for code in codes)
        )

    def docs_for_area(self, area: str = "") -> list[ExpertDoc]:
        """Документы, относящиеся к виду экспертизы (дипломы — всегда)."""
        if not area:
            return list(self.documents)
        codes = area_codes(area)
        result = [
            doc for doc in self.documents
            if doc.kind == "диплом"
            or any(code in (doc.direction_code, doc.area_code) for code in codes)
            or not doc.direction_code and not doc.area_code
        ]
        return result or list(self.documents)

    def doc_selected_by_default(self, doc: ExpertDoc, area="") -> bool:
        """Отмечать ли документ галочкой при выборе вида экспертизы.

        По умолчанию включены дипломы и сертификаты по направлению; реестр,
        полис и СРО — выключены (СРО включается отдельным тумблером).
        """
        kind = (doc.kind or "").strip().lower()
        if kind in ("реестр", "полис", "сро"):
            return False
        if kind == "диплом":
            return True
        codes = area_codes(area) if area else ()
        if not codes:
            return True
        if not doc.direction_code and not doc.area_code:
            return True
        return any(
            code in (doc.direction_code, doc.area_code) for code in codes)

    def credential_text(self, area: str = "", documents=None) -> str:
        """Абзац «- ФИО - имеющим(ей) …» для блока экспертов КП.

        ``documents`` — явный выбор пользователя: тогда цитаты из образцов не
        используем (они упоминают документы, которые могли снять) и собираем
        абзац только из отмеченных дипломов и сертификатов.
        """
        if documents is not None:
            codes = area_codes(area) if area else ()
            return self._build_credential(codes, list(documents))
        name = self.name_instrumental or self.name
        codes = area_codes(area) if area else ()
        fallback = ""
        for quote in self.kp_credential_quotes:
            text = (quote or "").strip()
            if not text.startswith(f"- {name}"):
                continue
            if not codes or any(code in text for code in codes):
                return _neutralize_specialist(
                    _normalize_spaces(text.rstrip(".")) + ".")
            if any(code in self.direction_codes for code in codes) and not fallback:
                fallback = text
        if fallback:
            return _neutralize_specialist(
                _normalize_spaces(fallback.rstrip(".")) + ".")
        return self._build_credential(codes)

    def _build_credential(self, codes=(), documents=None) -> str:
        """Собрать абзац об образовании и сертификатах.

        ``documents`` = None — берём все документы эксперта (прежнее поведение
        с ограничением длины). Список (в том числе пустой) — это выбор
        пользователя: перечисляем ровно отмеченные документы.
        """
        document_list = list(self.documents if documents is None else documents)
        explicit = documents is not None
        female = self.is_female
        having = "имеющей" if female else "имеющим"
        bits: list[str] = [
            f"- {self.name_instrumental or self.name} - {having} высшее образование"]

        diplomas = [doc for doc in document_list if doc.kind == "диплом"]
        diploma_bits = []
        for doc in (diplomas if explicit else diplomas[:2]):
            form = (doc.doc_form or "").strip()
            form = re.sub(r"\s*\(\d{4}\)\s*$", "", form)
            if not form or form.lower() in ("диплом", "диплом о профессиональной переподготовке"):
                form = f"диплом «{doc.title}»"
            if "№" not in form:
                form = re.sub(r"(\d[\d\s\-]*)", r"№ \1", form, count=1)
            diploma_bits.append(form)
        if diploma_bits:
            bits.append(", " + "; ".join(diploma_bits))

        certs = [
            doc for doc in document_list
            if doc.kind == "сертификат"
            and (
                not codes
                or any(code in (doc.direction_code, doc.area_code) for code in codes)
            )
        ]
        cert_bits = []
        for doc in (certs if explicit else certs[:3]):
            if doc.cert_number:
                text = f"Сертификат соответствия № {doc.cert_number}"
                if doc.direction_code:
                    text += f" по направлению {doc.direction_code}"
                if doc.cert_valid_until:
                    text += f", сроком по {doc.cert_valid_until}"
                cert_bits.append(text)
            else:
                text = f"Сертификат «{doc.title}»"
                if doc.cert_valid_until:
                    text += f", сроком по {doc.cert_valid_until}"
                cert_bits.append(text)
        if cert_bits:
            if diploma_bits:
                bits.append("; " + "; ".join(cert_bits))
            else:
                # без дипломов «имеющим высшее образование; Сертификат…»
                # читается плохо — продолжаем фразу строчной буквой
                first = cert_bits[0][:1].lower() + cert_bits[0][1:]
                bits.append(", " + "; ".join([first, *cert_bits[1:]]))
        return _neutralize_specialist(
            _normalize_spaces("".join(bits)) + ".")

    def to_dict(self) -> dict:
        return {
            "id": self.key,
            "name": self.name,
            "name_instrumental": self.name_instrumental,
            "direction_codes": list(self.direction_codes),
            "documents_count": len(self.documents),
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Expert":
        return cls(
            key=raw.get("id") or raw.get("folder") or "",
            folder=raw.get("folder") or "",
            name=raw.get("name") or "",
            name_instrumental=raw.get("name_instrumental") or raw.get("name") or "",
            name_source=raw.get("name_source") or "",
            direction_codes=tuple(raw.get("direction_codes") or ()),
            documents=tuple(ExpertDoc.from_dict(d) for d in raw.get("documents") or ()),
            kp_credential_quotes=tuple(
                (q.get("text") if isinstance(q, dict) else str(q))
                for q in raw.get("kp_credential_quotes") or ()
            ),
        )


@lru_cache(maxsize=1)
def load_experts() -> tuple[Expert, ...]:
    """Все эксперты из experts.json (13 карточек)."""
    raw = _read_json("experts.json").get("experts") or []
    return tuple(Expert.from_dict(item) for item in raw)


def experts() -> list[Expert]:
    return list(load_experts())


def get_expert(key: str) -> Expert:
    """Эксперт по id/folder/ФИО; KeyError с понятным текстом."""
    if isinstance(key, Expert):
        return key
    text = str(key or "").strip().lower()
    for expert in load_experts():
        if text in (expert.key.lower(), expert.folder.lower(), expert.name.lower()):
            return expert
    raise KeyError(f"неизвестный эксперт: {key}")


def docs_for_expert(key: str) -> list[ExpertDoc]:
    """Документы эксперта для правой панели (с превью и без)."""
    return list(get_expert(key).documents)


# ------------------------------------------------------------------ выбор документов
SRO_ATTACHMENT_LINE = "Свидетельство о членстве в СРО"


@dataclass(frozen=True)
class DocumentRef:
    """Документ из выбора пользователя для текста КП и приложений.

    Хранится отдельно от ``Expert``: PDF-модулю нужен готовый список файлов,
    а панели — стабильный ключ выбора. ``path`` — абсолютный путь к файлу
    (высококачественный appendix из ``data/previews`` или ``data/scans``),
    ``include_in_appendix`` позволяет упомянуть документ в тексте, но не
    прикладывать файл.
    """

    path: Path | None = None
    expert_id: str = ""
    kind: str = ""
    caption: str = ""
    file: str = ""
    include_in_appendix: bool = True

    @classmethod
    def from_doc(cls, expert, doc: ExpertDoc,
                 include_in_appendix: bool = True) -> "DocumentRef":
        """Ссылка на документ эксперта; путь берём существующий."""
        expert_id = getattr(expert, "key", str(expert or ""))
        return cls(
            path=doc.attachment_path,
            expert_id=expert_id,
            kind=doc.kind,
            caption=doc.label,
            file=doc.file,
            include_in_appendix=include_in_appendix,
        )

    @property
    def is_sro(self) -> bool:
        return (self.kind or "").strip().lower() == "сро"

    def matches(self, doc: ExpertDoc) -> bool:
        """Тот ли это документ эксперта (по файлу, иначе по виду и подписи)."""
        if self.file and doc.file:
            return self.file == doc.file
        return self.kind == doc.kind and self.caption == doc.label

    def to_dict(self) -> dict:
        return {
            "path": str(self.path) if self.path else "",
            "expert_id": self.expert_id,
            "kind": self.kind,
            "caption": self.caption,
            "file": self.file,
            "include_in_appendix": bool(self.include_in_appendix),
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "DocumentRef":
        path = str(raw.get("path") or "").strip()
        return cls(
            path=Path(path) if path else None,
            expert_id=raw.get("expert_id") or "",
            kind=raw.get("kind") or "",
            caption=raw.get("caption") or "",
            file=raw.get("file") or "",
            include_in_appendix=bool(raw.get("include_in_appendix", True)),
        )


# удобное имя из ТЗ: модель выбранного документа для приложений
ProposalDocument = DocumentRef


def _organization_sro_file() -> Path | None:
    """Свидетельство СРО организации в медиа-папке (имя содержит «СРО»).

    В ``media/experts/_Организация`` лежит скан «ВЫПИСКА СРО инженерные
    изыскания.pdf» — он относится к ООО. В репозитории медиа может не быть,
    тогда функция вернёт None.
    """
    folders = (
        _project_root() / "media" / "experts" / "_Организация",
        data_dir() / "experts" / "_Организация",
        data_dir() / "sro",
    )
    for folder in folders:
        if not folder.is_dir():
            continue
        for item in sorted(folder.iterdir()):
            if not item.is_file():
                continue
            low = item.name.lower()
            if "сро" in low or "sro" in low:
                return item.resolve()
    return None


def sro_document(firm, experts=()) -> Path | None:
    """Файл свидетельства СРО: firms.json → медиа организации → эксперт.

    У ООО свидетельство есть только текстом в ``firms.json`` (реквизиты
    членства), у Стасюка — отдельный файл ``kind: "СРО"``. Если ни файла, ни
    блока нет, возвращаем None: панель покажет «документ не загружен».
    """
    if not isinstance(firm, Firm):
        firm = get_firm(firm)
    if firm.sro_file is not None:
        return firm.sro_file
    # свидетельство конкретной организации: data/sro/sro_ooo.jpg и т.п.
    for ext in ("jpg", "jpeg", "png", "pdf"):
        candidate = data_dir() / "sro" / f"sro_{firm.key}.{ext}"
        if candidate.exists():
            return candidate.resolve()
    text = (firm.sro_text or "").strip()
    if firm.sro_is_member and text and text != "TODO":
        organisation = _organization_sro_file()
        if organisation is not None:
            return organisation
    for expert in experts or ():
        for doc in expert.documents:
            if doc.is_sro and doc.attachment_path is not None:
                return doc.attachment_path
    return None


def sro_available(firm, experts=()) -> bool:
    """Можно ли включить «Приложить СРО» для этой организации и экспертов.

    Блок ``sro`` в ``firms.json`` (членство + формулировка) сам по себе
    считается подтверждением: текст КП берётся оттуда, а файл свидетельства
    PDF-модуль может положить рядом (``sro_<ключ>.pdf``) или получить отдельно.
    """
    if not isinstance(firm, Firm):
        firm = get_firm(firm)
    text = (firm.sro_text or "").strip()
    if firm.sro_is_member and text and text != "TODO":
        return True
    return sro_document(firm, experts) is not None


# ------------------------------------------------------------------ направления
@lru_cache(maxsize=1)
def _areas_raw() -> dict:
    return _read_json("experts.json").get("areas") or {}


def area_group_key(value) -> str:
    """Ключ вида экспертизы по ключу, русской подписи или коду направления."""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if text in AREA_GROUPS:
        return text
    for key, group in AREA_GROUPS.items():
        if text == group["label"].lower():
            return key
    code = resolve_area(value)
    return _GROUP_BY_CODE.get(code, "") if code else ""


def area_groups(kind: str = "area") -> list[tuple[str, dict]]:
    """Виды экспертизы для выпадающего списка (по умолчанию без «Рецензии»)."""
    return [
        (key, group) for key, group in AREA_GROUPS.items()
        if not kind or group.get("kind") == kind
    ]


def group_for_code(code: str) -> str:
    """Основной вид экспертизы для кода направления (для шаблонов панели)."""
    return _GROUP_BY_CODE.get(resolve_area(code), "")


def areas() -> list[tuple[str, str, str]]:
    """Справочник: [(код, короткое имя, формулировка КП), …]."""
    return [
        (code, info.get("short") or code, info.get("kp") or info.get("name") or code)
        for code, info in _areas_raw().items()
    ]


@lru_cache(maxsize=64)
def resolve_area(value: str) -> str:
    """Привести код/короткое имя/формулировку КП к коду направления."""
    text = (value or "").strip().lower()
    if not text:
        return ""
    raw = _areas_raw()
    if text in raw:
        return text
    for code, info in raw.items():
        choices = {
            code.lower(),
            (info.get("short") or "").lower(),
            (info.get("kp") or "").lower(),
            (info.get("name") or "").lower(),
        }
        if text in choices:
            return code
    # «строительно-техническая (стоимость)» и прочие свободные подписи
    for code, info in raw.items():
        short = (info.get("short") or "").lower()
        if short and (short in text or text in short):
            return code
    return ""


def area_codes(value) -> tuple[str, ...]:
    """Коды направления: для вида экспертизы — все его коды, для кода — он сам."""
    text = str(value or "").strip().lower()
    raw = _areas_raw()
    if text in raw:
        return (text,)
    key = area_group_key(value)
    if key:
        return tuple(AREA_GROUPS[key]["codes"])
    code = resolve_area(value)
    return (code,) if code else ()


def area_info(value) -> dict:
    """Словарь направления: name / short / kp; пустой dict, если не найдено.

    Для вида экспертизы берём формулировки первого (основного) кода, а
    короткое имя — русскую подпись вида: «Строительно-техническая».
    """
    key = area_group_key(value)
    if key:
        group = AREA_GROUPS[key]
        codes = group["codes"]
        info = dict(_areas_raw().get(codes[0]) or {}) if codes else {}
        info["name"] = group["label"]
        info["short"] = group["label"].lower()
        return info
    code = resolve_area(value)
    return dict(_areas_raw().get(code) or {})


def experts_for_area(area) -> list[Expert]:
    """Эксперты, у которых есть документы по виду экспертизы или коду.

    Принимает и ключ/подпись вида («Строительно-техническая», ``stroytech``),
    и одиночный код («16.2»). Сортировка: сначала те, у кого больше документов
    по этим кодам, затем по числу документов всего и по ФИО.
    """
    codes = area_codes(area)
    scored = []
    for expert in load_experts():
        own = 0
        for code in codes:
            if code in expert.direction_codes:
                own += 2
            own += sum(
                1 for doc in expert.documents
                if code in (doc.direction_code, doc.area_code)
            )
        if not codes or own:
            scored.append((own, len(expert.documents), expert))
    scored.sort(key=lambda item: (-item[0], -item[1], item[2].name))
    return [item[2] for item in scored]


# ------------------------------------------------------------------ КП
def _as_str_list(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [line.strip() for line in value.splitlines() if line.strip()]
    return [str(item).strip() for item in value if str(item).strip()]


def _as_document_refs(value) -> list[DocumentRef] | None:
    """Привести выбор документов к списку DocumentRef (None — выбора нет)."""
    if value is None:
        return None
    if isinstance(value, (DocumentRef, dict)):
        value = [value]
    result: list[DocumentRef] = []
    for item in value:
        if isinstance(item, DocumentRef):
            result.append(item)
        elif isinstance(item, dict):
            result.append(DocumentRef.from_dict(item))
        elif isinstance(item, ExpertDoc):
            result.append(DocumentRef(
                path=item.attachment_path, kind=item.kind,
                caption=item.label, file=item.file))
    return result


def _normalize_spaces(text) -> str:
    """Схлопнуть переводы строк и длинные пробелы в цитатах экспертов."""
    return " ".join(str(text or "").split())


def split_questions(value) -> list[str]:
    """Разбить вопросы построчно: каждая непустая строка — отдельный вопрос.

    В поле панели и в шаблонах вопросы пишут с новой строки, но в модель
    иногда приходит список строк, каждая из которых сама содержит переводы
    строк (из JSON или шаблона). Раньше такой «пакет» считался одним вопросом
    и склеивался в DOCX — теперь режем всегда, пустые строки игнорируем.
    """
    if not value:
        return []
    chunks = [value] if isinstance(value, str) else [str(item) for item in value]
    result: list[str] = []
    for chunk in chunks:
        for line in chunk.splitlines():
            line = " ".join(line.split())
            if line:
                result.append(line)
    return result


# Морфология ограничена справочником направлений: для «судебная
# строительно-техническая экспертиза» нужно «судебной … экспертизы» /
# «судебную … экспертизу». Склонять ФИО и адресатов нельзя — только эти
# шаблонные формулировки.
_WORD_FORMS = {
    "экспертиза": ("экспертизы", "экспертизу"),
    "исследование": ("исследования", "исследование"),
    "услуга": ("услуги", "услугу"),
    "оценка": ("оценки", "оценку"),
    "деятельность": ("деятельности", "деятельность"),
    "документов": ("документов", "документов"),
}


def _inflect_word(word: str, case: str) -> str:
    low = word.lower()
    if low in _WORD_FORMS:
        return _WORD_FORMS[low][0 if case == "gen" else 1]
    if low.endswith("ая"):
        return word[:-2] + ("ой" if case == "gen" else "ую")
    if low.endswith("яя"):
        return word[:-2] + ("ей" if case == "gen" else "юю")
    if low.endswith("ое"):
        return word[:-2] + ("ого" if case == "gen" else "ое")
    if low.endswith("ее"):
        return word[:-2] + ("его" if case == "gen" else "ее")
    if low.endswith("ий"):
        return word[:-2] + ("его" if case == "gen" else "ий")
    if low.endswith("ия"):
        return word[:-1] + ("и" if case == "gen" else "ю")
    return word


def inflect_phrase(text: str, case: str = "gen") -> str:
    """Склонить шаблонную формулировку вида экспертизы (gen/acc)."""
    words = (text or "").split()
    if not words:
        return text
    return " ".join(_inflect_word(word, case) for word in words)


@dataclass
class Proposal:
    """Коммерческое предложение: все поля из SPEC §6.2."""

    firm: Firm
    kp_title: str = ""
    out_no: str = ""
    out_date: date = field(default_factory=date.today)
    addressee_lines: list[str] = field(default_factory=list)
    exam_area: str = "16.1"
    exam_kind: str = ""
    exam_kind_full: str = ""
    exam_is_repeat: bool = False
    work_type: str = "экспертиза"
    intro_mode: str = "request"
    intro_text: str = ""
    request_date: date | None = None
    request_number: str = ""
    case_number: str = ""
    court: str = ""
    judge: str = ""
    object_name: str = ""
    questions: list[str] = field(default_factory=list)
    questions_numbering: str = "1."
    question_blocks: list[dict] = field(default_factory=list)
    price: float = 0
    price_words: str = ""
    price_currency_word: str = "рублей"
    vat_note: str = ""
    term_phrase: str = TERM_PHRASES[0]
    term_range: str = ""
    term_condition: str = ""
    experts: list[Expert] = field(default_factory=list)
    expert_credentials: list[str] = field(default_factory=list)
    # None — выбор не задавали (берём цитаты/все документы, как раньше);
    # список (даже пустой) — явный выбор галочек в панели.
    selected_documents: list[DocumentRef] | None = None
    sro_clause: bool | None = None
    sro_file: Path | None = None
    attachments_header: str = ""
    attachments: list[str] = field(default_factory=list)
    signature_prefix: str = ""
    city: str = "г. Калининград"
    price_table_rows: list[dict] = field(default_factory=list)
    price_valid_until: str = ""
    doc_type: str = "kp"

    def __post_init__(self):
        if isinstance(self.firm, str):
            self.firm = get_firm(self.firm)
        self.out_date = parse_date(self.out_date, date.today())
        self.request_date = parse_date(self.request_date)
        # явный код направления оставляем кодом, вид экспертизы — ключом вида
        area_text = str(self.exam_area or "").strip().lower()
        if area_text in _areas_raw():
            self.exam_area = resolve_area(area_text)
        else:
            self.exam_area = area_group_key(area_text) or (
                resolve_area(area_text) or self.exam_area)
        self.addressee_lines = _as_str_list(self.addressee_lines)
        # каждая непустая строка — отдельный вопрос (не склеиваем в один)
        self.questions = split_questions(self.questions)
        self.attachments = _as_str_list(self.attachments)
        self.expert_credentials = _as_str_list(self.expert_credentials)
        self.selected_documents = _as_document_refs(self.selected_documents)
        if self.sro_file:
            self.sro_file = Path(self.sro_file).expanduser().resolve()
        if not self.exam_kind:
            self.exam_kind = area_info(self.exam_area).get("short") or self.exam_area
        if not self.exam_kind_full:
            self.exam_kind_full = area_info(self.exam_area).get("kp") or (
                f"судебная {self.exam_kind} экспертиза"
            )

    # ---- вычисляемые значения
    @property
    def effective_title(self) -> str:
        if self.kp_title:
            return self.kp_title
        return "Коммерческое предложение" if self.firm.key == "ano" else "КОММЕРЧЕСКОЕ ПРЕДЛОЖЕНИЕ"

    @property
    def effective_price_words(self) -> str:
        return self.price_words.strip() or money.amount_words(self.price)

    @property
    def price_parts(self) -> tuple[str, str, str]:
        """(обычный префикс, полужирная часть, обычный хвост) для DOCX."""
        digits = money.format_digits(self.price)
        words = self.effective_price_words
        strong = f"{digits} ({words}) {self.price_currency_word or 'рублей'}"
        suffix = "."
        if self.vat_note:
            suffix += f" {self.vat_note}."
        return "Стоимость работ составит – ", strong, suffix

    @property
    def price_line(self) -> str:
        prefix, strong, suffix = self.price_parts
        return prefix + strong + suffix

    @property
    def term_parts(self) -> tuple[str, str]:
        phrase = (self.term_phrase or TERM_PHRASES[0]).rstrip()
        if not phrase.endswith("–"):
            phrase += " –"
        strong = f"{self.term_range} рабочих дней".strip()
        condition = (self.term_condition or "").strip()
        if condition:
            strong += f" {condition}"
        return phrase + " ", strong + "."

    @property
    def term_line(self) -> str:
        prefix, strong = self.term_parts
        return prefix + strong

    @property
    def experts_header(self) -> str:
        if len(self.experts) == 1:
            return "Экспертиза может быть проведена следующим экспертом:"
        return "Экспертиза может быть проведена следующими экспертами:"

    @property
    def effective_credentials(self) -> list[str]:
        if self.expert_credentials:
            return list(self.expert_credentials)
        if self.selected_documents is not None:
            # явный выбор галочек: цитаты из образцов не подходят — они
            # упоминают документы, которые пользователь мог снять
            return [
                expert.credential_text(
                    self.exam_area, documents=self.selected_docs_for(expert))
                for expert in self.experts
            ]
        return [expert.credential_text(self.exam_area) for expert in self.experts]

    def selected_docs_for(self, expert) -> list[ExpertDoc]:
        """Отмеченные документы конкретного эксперта (для текста КП)."""
        if not self.selected_documents:
            return []
        refs = [
            ref for ref in self.selected_documents
            if ref.expert_id == expert.key and not ref.is_sro
        ]
        if not refs:
            return []
        return [doc for doc in expert.documents
                if any(ref.matches(doc) for ref in refs)]

    @property
    def effective_attachments_header(self) -> str:
        if self.attachments_header:
            return self.attachments_header
        return "Приложение:" if self.firm.key == "ip" else "Приложения:"

    @property
    def effective_attachments(self) -> list[str]:
        if self.attachments:
            items = list(self.attachments)
        elif not self.experts:
            items = []
        elif self.firm.key == "ip":
            items = ["1. Документы об образовании"]
        else:
            items = ["Документы экспертов."]
        # включённый тумблер СРО добавляет строку в приложения; явно
        # переданный список приложений тоже уважаем и не дублируем строку
        if self.sro_enabled and not any("СРО" in item.upper() for item in items):
            numbered = bool(items) and items[0][:1].isdigit()
            items.append(
                f"{len(items) + 1}. {SRO_ATTACHMENT_LINE}" if numbered
                else SRO_ATTACHMENT_LINE)
        return items

    @property
    def effective_signature_prefix(self) -> str:
        return self.signature_prefix or self.firm.kp_signature_prefix

    @property
    def sro_enabled(self) -> bool:
        if self.sro_clause is not None:
            return bool(self.sro_clause)
        return bool(self.firm.sro_is_member and self.firm.sro_text
                    and self.firm.sro_text.strip() != "TODO")

    @property
    def sro_available(self) -> bool:
        """Есть ли чем подтвердить СРО (блок в firms.json или файл)."""
        return sro_available(self.firm, self.experts)

    @property
    def sro_path(self) -> Path | None:
        """Файл свидетельства СРО для приложений (если он есть)."""
        if not self.sro_enabled:
            return None
        if self.sro_file is not None:
            return self.sro_file
        return sro_document(self.firm, self.experts)

    @property
    def sro_line(self) -> str:
        if not self.sro_enabled:
            return ""
        text = (self.firm.sro_text or "").strip()
        if not text or text == "TODO":
            return ""
        # в образце была опечатка «оценки»» — чистим двойную кавычку
        return re.sub(r"»»", "»", text)

    def appendix_documents(self) -> list[DocumentRef]:
        """Документы приложений: выбор пользователя, затем свидетельство СРО.

        Порядок — как эксперты в КП (и как документы внутри карточки эксперта),
        чтобы PDF-модуль прикладывал файлы в том же порядке, что и текст.
        """
        refs: list[DocumentRef] = []
        if self.selected_documents:
            order = {expert.key: index for index, expert in enumerate(self.experts)}
            refs = sorted(
                [ref for ref in self.selected_documents if ref.include_in_appendix],
                key=lambda ref: order.get(ref.expert_id, len(order)),
            )
        if self.sro_enabled and self.sro_path is not None:
            path = self.sro_path
            refs.append(DocumentRef(
                path=path, kind="СРО", caption=SRO_ATTACHMENT_LINE,
                file=path.name))
        return refs

    def appendix_files(self) -> list[str]:
        """Абсолютные пути файлов приложений в порядке экспертов.

        PDF-модулю достаточно этого списка; документы без файла (нет ни
        исходника, ни превью) пропускаются.
        """
        return [str(ref.path) for ref in self.appendix_documents()
                if ref.path is not None]

    # ---- вступление
    def _kind_with_repeat(self) -> str:
        kind = self.exam_kind_full or f"судебная {self.exam_kind} экспертиза"
        return f"повторная {kind}" if self.exam_is_repeat else kind

    def compose_intro(self) -> str:
        """Абзац вступления по одной из формул SPEC §7.5."""
        if self.intro_text.strip():
            return self.intro_text.strip()
        kind_base = self._kind_with_repeat()
        firm_name = self.firm.name_in_sentence
        where = firm_name if self.firm.key == "ip" else f"в {firm_name}"
        verb = "провести" if self.firm.key == "ooo" else "проведение"
        if self.work_type == "рецензия":
            kind = "рецензию" if verb == "провести" else "рецензии"
        else:
            kind = inflect_phrase(kind_base, "acc" if verb == "провести" else "gen")
        obj = f" в отношении {self.object_name.strip()}" if self.object_name.strip() else ""
        one = len(self.questions) == 1
        tail = (
            "согласно поставленного Вами вопроса:"
            if one else "согласно поставленных Вами вопросов:"
        )
        mode = self.intro_mode

        if mode == "request_date":
            date_text = format_date_dot(self.request_date)
            date_part = f" от {date_text} года" if date_text else ""
            return (
                f"На Ваш запрос{date_part} сообщаем, что {where} возможно {verb} "
                f"{kind}{obj} в целях разрешения следующего вопроса:"
            )
        if mode in ("case", "case_framed"):
            if mode == "case":
                case_part = f" по гражданскому делу № {self.case_number}" if self.case_number else ""
            else:
                case_part = f" в рамках дела № {self.case_number}" if self.case_number else ""
            court_part = f", в производстве {self.court}" if self.court else ""
            judge_part = f" (судья {self.judge})" if self.judge else ""
            return (
                f"На Ваш запрос сообщаем, что {where} возможно {verb} "
                f"{kind}{case_part}{court_part}{judge_part}, {tail}"
            )
        if mode == "appraisal":
            obj_text = self.object_name.strip() or "объекта оценки"
            return (
                f"На Ваш запрос сообщаем, что {where} возможно {verb} услуг "
                f"по определению рыночной стоимости {obj_text}:"
            )
        if mode == "price_offer":
            addressee = self.addressee_lines[0] if self.addressee_lines else "заказчика"
            date_text = format_date_dot(self.request_date)
            date_part = f" от {date_text} года" if date_text else ""
            number_part = f" № {self.request_number}" if self.request_number else ""
            return (
                f"В соответствии с запросом {addressee}{date_part}{number_part} направляем "
                f"ценовое предложение для организации закупки услуг по проведению "
                f"{inflect_phrase(self.exam_kind, 'gen')} экспертизы на условиях, указанных в запросе:"
            )
        return f"На Ваш запрос сообщаем, что {where} возможно {verb} {kind}{obj}, {tail}"

    # ---- вопросы
    @property
    def question_count(self) -> int:
        """Сколько вопросов реально уйдёт в документ."""
        return len(split_questions(self.questions))

    def numbered_questions(self) -> list[str]:
        """Готовые строки вопросов: одна строка — один вопрос."""
        result = []
        for index, question in enumerate(split_questions(self.questions), 1):
            if self.questions_numbering == "1)":
                result.append(f"{index}) {question}")
            elif self.questions_numbering == "1":
                result.append(f"{index} {question}")
            elif self.questions_numbering == "-":
                result.append(f"- {question}")
            else:
                result.append(f"{index}. {question}")
        return result

    # ---- служебное
    def validate(self) -> list[str]:
        errors = []
        if not str(self.out_no).strip():
            errors.append("не заполнен исходящий номер")
        if not self.out_date:
            errors.append("не заполнена дата")
        if not self.addressee_lines:
            errors.append("не заполнен адресат")
        if not self.exam_area and not self.exam_kind:
            errors.append("не выбран вид экспертизы")
        try:
            if float(self.price) <= 0:
                errors.append("стоимость должна быть больше нуля")
        except (TypeError, ValueError):
            errors.append("стоимость должна быть числом")
        if not self.term_range:
            errors.append("не заполнен срок")
        return errors

    def default_filename(self) -> str:
        label = self.firm.label
        number = str(self.out_no or "без номера").strip()
        date_text = format_date_dot(self.out_date)
        return _safe_filename(f"КП {label} {number} от {date_text}.docx")

    def to_dict(self) -> dict:
        return {
            "firm": self.firm.key,
            "out_no": self.out_no,
            "out_date": format_date_dot(self.out_date),
            "addressee_lines": list(self.addressee_lines),
            "exam_area": self.exam_area,
            "work_type": self.work_type,
            "price": self.price,
            "questions": list(self.questions),
            "experts": [expert.key for expert in self.experts],
            "selected_documents": [
                ref.to_dict() for ref in self.selected_documents or ()],
            "sro_enabled": self.sro_enabled,
            "sro_file": str(self.sro_path) if self.sro_path else "",
            "appendix_files": self.appendix_files(),
        }


# ------------------------------------------------------------------ договор
@dataclass
class Customer:
    """Заказчик договора: физлицо, организация или орган."""

    kind: str = "физлицо"          # физлицо / организация / орган
    name: str = ""                 # организация или ФИО одной строкой
    fio: str = ""
    passport: str = ""
    address: str = ""
    inn: str = ""
    ogrn: str = ""
    representative: str = ""
    phone: str = ""

    def __post_init__(self):
        if not self.fio and self.kind != "организация":
            self.fio = self.name
        if not self.name:
            self.name = self.fio

    @property
    def is_org(self) -> bool:
        return self.kind in ("организация", "орган")

    @property
    def display_name(self) -> str:
        return self.name or self.fio

    @property
    def short_name(self) -> str:
        text = self.display_name
        return text[:40].strip()

    @property
    def signature_name(self) -> str:
        """Короткая подпись: «Головкин А.С.» или название организации."""
        if self.is_org:
            return self.display_name
        parts = (self.fio or self.name).replace(".", " ").split()
        if len(parts) >= 3:
            return f"{parts[0]} {parts[1][0]}.{parts[2][0]}."
        if len(parts) == 2:
            return f"{parts[0]} {parts[1][0]}."
        return self.fio or self.name

    @property
    def is_female(self) -> bool:
        if self.is_org:
            return False
        return _patronymic_is_female(self.fio or self.name)

    @property
    def pronoun(self) -> str:
        return "именуемая" if self.is_female else "именуемый"

    @classmethod
    def from_lines(cls, lines, inn: str = "") -> "Customer":
        """Собрать заказчика из строки формы: ФИО или «ООО «…»»."""
        values = _as_str_list(lines)
        text = ", ".join(values)
        org = any(token in text.upper() for token in ("ООО", "АНО", "ИП", "КООПЕРАТИВ", "ПРЕДПРИЯТИЕ"))
        return cls(kind="организация" if org else "физлицо", name=text, inn=inn)


@dataclass
class Contract:
    """Договор: поля из SPEC §6.3 и текстовые блоки разделов 1–7."""

    firm: Firm
    contract_no: str = ""
    contract_date: date = field(default_factory=date.today)
    city: str = "г. Калининград"
    subject: str = ""
    work_type: str = "экспертиза"
    customers: list[Customer] = field(default_factory=list)
    customer_form: str = ""
    price: float = 0
    price_words: str = ""
    payment_mode: str = "100"
    term_work: str = ""
    vat_note: str = ""
    facsimile: bool = True
    object_name: str = ""

    def __post_init__(self):
        if isinstance(self.firm, str):
            self.firm = get_firm(self.firm)
        self.contract_date = parse_date(self.contract_date, date.today())
        self.customers = [
            item if isinstance(item, Customer) else Customer.from_lines(item)
            for item in (self.customers or [])
        ]
        if not self.subject:
            self.subject = self.default_subject

    @property
    def default_subject(self) -> str:
        if self.work_type == "рецензия":
            return "на проведение услуги по проведению рецензии"
        return "на проведение работ/ услуг по экспертизе"

    @property
    def work_type_genitive(self) -> str:
        return {"экспертиза": "экспертизы", "рецензия": "рецензии", "исследование": "исследования"}.get(
            self.work_type, "экспертизы"
        )

    @property
    def work_type_accusative(self) -> str:
        return {"экспертиза": "экспертизу", "рецензия": "рецензию", "исследование": "исследование"}.get(
            self.work_type, "экспертизу"
        )

    @property
    def date_long(self) -> str:
        return format_date_long(self.contract_date)

    @property
    def effective_price_words(self) -> str:
        return self.price_words.strip() or money.amount_words(self.price)

    @property
    def price_parts(self) -> tuple[str, str, str]:
        """(префикс, сумма полужирным, оговорка про НДС)."""
        amount = money.format_amount(self.price)
        strong = f"{amount} ({self.effective_price_words}) руб."
        if self.price_words:
            strong = f"{amount} ({self.effective_price_words}) руб."
        suffix = ""
        vat = self.vat_note or (
            f"без НДС {self.firm.vat_reason}" if self.firm.vat_reason else "без НДС"
        )
        if vat:
            suffix = f" {vat}."
        return "2.1. Фиксированная плата за услуги Исполнителя по настоящему Договору составляет ", strong, suffix

    @property
    def price_clause(self) -> str:
        prefix, strong, suffix = self.price_parts
        return prefix + strong + suffix

    @property
    def payment_clause(self) -> str:
        start = "2.2. Оплата услуг по проведению экспертизы осуществляется "
        if self.payment_mode == "50/50":
            return start + (
                "двумя платежами: предоплата 50% в момент заключения настоящего договора, "
                "50% до окончания срока действия настоящего договора."
            )
        return start + "в полном объеме 100% в момент заключения договора."

    @property
    def executor_clause(self) -> str:
        firm = self.firm
        acts = "действующей" if firm.signatory_acts_female else "действующего"
        basis = firm.basis_genitive or "Устава"
        if firm.key == "ip":
            return (
                f"Индивидуальный предприниматель {firm.signatory_name_full}, "
                f"именуемая в дальнейшем «Исполнитель, Эксперт», в лице "
                f"{firm.signatory_name_genitive}, {acts} на основании {basis}"
            )
        if firm.key == "ooo":
            person = f"генерального директора {firm.signatory_name_genitive}"
        else:
            person = f"директора {firm.signatory_name_genitive}"
        return (
            f"{firm.full_name}, именуемое в дальнейшем «Исполнитель, Эксперт», "
            f"в лице {person}, {acts} на основании {basis}"
        )

    def customer_clause(self, customer: Customer, index: int, total: int) -> str:
        role = "Заказчик" if total == 1 else f"Заказчик {index + 1}"
        if customer.is_org:
            text = f"{customer.display_name}, именуемое в дальнейшем «{role}»"
            if customer.representative:
                text += f", в лице {customer.representative}, действующего на основании Устава"
            return text
        return f"{customer.display_name}, {customer.pronoun} в дальнейшем «{role}»"

    @property
    def customers_clause(self) -> str:
        if not self.customers:
            return "Заказчик, именуемый в дальнейшем «Заказчик»"
        total = len(self.customers)
        parts = [self.customer_clause(c, i, total) for i, c in enumerate(self.customers)]
        if total == 1:
            return parts[0]
        return ", а также ".join(parts)

    @property
    def preamble(self) -> str:
        return (
            f"{self.executor_clause}, с одной стороны, и {self.customers_clause}, "
            "а, совместно именуемые «Стороны», заключили настоящий Договор о нижеследующем."
        )

    @property
    def facsimile_person(self) -> str:
        return self.firm.facsimile_person

    @property
    def executor_requisites(self) -> list[str]:
        firm = self.firm
        lines = ["Исполнитель:", firm.full_name, firm.legal_line]
        if firm.addr_legal:
            lines.append(f"Юридический адрес: {firm.addr_legal}")
        if firm.has_bank:
            lines.extend([
                f"Расчётный счёт: {firm.rs}",
                firm.bank_name,
                f"БИК: {firm.bik}",
                f"к/с: {firm.ks}",
            ])
        else:
            lines.append("Банковские реквизиты: уточняются.")
        if firm.email and firm.email != "TODO":
            lines.append(f"Email: {firm.email}")
        lines.extend([firm.signatory_title_header, f"_____________________ {firm.signatory_name_short}"])
        return lines

    def customer_requisites(self, customer: Customer, index: int, total: int) -> list[str]:
        role = "Заказчик" if total == 1 else f"Заказчик {index + 1}"
        lines = [f"{role}:", customer.display_name]
        if customer.passport:
            lines.append(f"Паспорт: {customer.passport}")
        if customer.address:
            lines.append(f"Адрес: {customer.address}")
        if customer.inn:
            lines.append(f"ИНН: {customer.inn}")
        if customer.ogrn:
            lines.append(f"ОГРН: {customer.ogrn}")
        if customer.phone:
            lines.append(f"Телефон: {customer.phone}")
        lines.append(f"_____________________ / {customer.signature_name}")
        return lines

    @property
    def customer_requisites_blocks(self) -> list[list[str]]:
        total = len(self.customers)
        return [self.customer_requisites(c, i, total) for i, c in enumerate(self.customers)]

    def validate(self) -> list[str]:
        errors = []
        if not str(self.contract_no).strip():
            errors.append("не заполнен номер договора")
        if not self.contract_date:
            errors.append("не заполнена дата договора")
        if not self.customers or not self.customers[0].display_name.strip():
            errors.append("не заполнен заказчик")
        try:
            if float(self.price) <= 0:
                errors.append("стоимость должна быть больше нуля")
        except (TypeError, ValueError):
            errors.append("стоимость должна быть числом")
        return errors

    def default_filename(self) -> str:
        customer = self.customers[0].short_name if self.customers else "Заказчик"
        return _safe_filename(f"Договор {self.contract_no or 'без номера'} {customer}.docx")


def _safe_filename(text: str) -> str:
    text = re.sub(r'[\\/:*?"<>|]+', " ", str(text))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:180]
