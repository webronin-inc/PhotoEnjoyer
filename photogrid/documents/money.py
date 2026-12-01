"""Сумма прописью по-русски для документов.

Модуль намеренно не зависит ни от Tkinter, ни от python-docx: его можно
проверять и использовать в консольных сценариях. Формулировки повторяют
образцы КП и договоров: «сто тридцать пять тысяч рублей 00 копеек»,
«двадцать один рубль», «две тысячи рублей».
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


__all__ = [
    "amount_words",
    "rubles_words",
    "money_words",
    "price_words",
    "format_digits",
    "format_amount",
    "rubles_word",
    "kopeks_word",
]


_UNITS_MALE = (
    "", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять",
)
_UNITS_FEMALE = (
    "", "одна", "две", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять",
)
_TEENS = (
    "десять", "одиннадцать", "двенадцать", "тринадцать", "четырнадцать",
    "пятнадцать", "шестнадцать", "семнадцать", "восемнадцать", "девятнадцать",
)
_TENS = (
    "", "", "двадцать", "тридцать", "сорок", "пятьдесят",
    "шестьдесят", "семьдесят", "восемьдесят", "девяносто",
)
_HUNDREDS = (
    "", "сто", "двести", "триста", "четыреста", "пятьсот",
    "шестьсот", "семьсот", "восемьсот", "девятьсот",
)

# Разряды от старшего к младшему: (1, 2-4, 5-20, женский род единиц)
_GROUPS = (
    ("миллиард", "миллиарда", "миллиардов", False),
    ("миллион", "миллиона", "миллионов", False),
    ("тысяча", "тысячи", "тысяч", True),
    ("", "", "", False),
)


def _plural(n: int, one: str, few: str, many: str) -> str:
    """Выбрать форму существительного для числа n (1 / 2-4 / 5-20)."""
    n = abs(int(n)) % 100
    if 11 <= n <= 19:
        return many
    n %= 10
    if n == 1:
        return one
    if 2 <= n <= 4:
        return few
    return many


def _triad(n: int, female: bool) -> list[str]:
    """Слова для одного трёхзначного разряда (1..999)."""
    if n <= 0:
        return []
    words: list[str] = []
    hundreds, rest = divmod(n, 100)
    if hundreds:
        words.append(_HUNDREDS[hundreds])
    if 10 <= rest <= 19:
        words.append(_TEENS[rest - 10])
        return words
    tens, units = divmod(rest, 10)
    if tens:
        words.append(_TENS[tens])
    if units:
        words.append((_UNITS_FEMALE if female else _UNITS_MALE)[units])
    return words


def _cardinal(n: int) -> list[str]:
    """Целое число словами в именительном падеже (список слов)."""
    if n == 0:
        return ["ноль"]
    if n >= 10 ** 12:
        raise ValueError("сумма слишком велика для записи прописью")

    groups: list[int] = []
    rest = n
    while rest:
        groups.append(rest % 1000)
        rest //= 1000

    words: list[str] = []
    for index in range(len(groups) - 1, -1, -1):
        group = groups[index]
        if not group:
            continue
        name_one, name_few, name_many, female = _GROUPS[3 - index]
        words.extend(_triad(group, female))
        if index:
            words.append(_plural(group, name_one, name_few, name_many))
    return words


def _as_decimal(amount) -> Decimal:
    try:
        text = str(amount).replace(",", ".").replace("\u00a0", "").replace(" ", "")
        value = Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"не число: {amount!r}") from exc
    if value < 0:
        raise ValueError("сумма не может быть отрицательной")
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def amount_words(amount) -> str:
    """Только сумма прописью без валюты: 135000 -> «сто тридцать пять тысяч»."""
    return " ".join(_cardinal(int(_as_decimal(amount))))


def rubles_word(n: int) -> str:
    """«рубль» / «рубля» / «рублей» для числа рублей."""
    return _plural(int(n), "рубль", "рубля", "рублей")


def kopeks_word(n: int) -> str:
    """«копейка» / «копейки» / «копеек» для числа копеек."""
    return _plural(int(n), "копейка", "копейки", "копеек")


def rubles_words(amount) -> str:
    """«тридцать тысяч рублей» — сумма с валютой, без копеек."""
    whole = int(_as_decimal(amount))
    return f"{amount_words(whole)} {rubles_word(whole)}"


def money_words(amount) -> str:
    """Сумма с рублями и копейками: «тридцать тысяч рублей 00 копеек»."""
    value = _as_decimal(amount)
    whole = int(value)
    kopeks = int((value - whole) * 100)
    return f"{amount_words(whole)} {rubles_word(whole)} {kopeks:02d} {kopeks_word(kopeks)}"


def price_words(amount) -> str:
    """Синоним :func:`amount_words` для шаблонов КП."""
    return amount_words(amount)


def format_digits(amount, nbsp: bool = True) -> str:
    """Сумма цифрами с разделителями тысяч: 135000 -> «135 000»."""
    whole = int(_as_decimal(amount))
    sep = "\u00a0" if nbsp else " "
    return f"{whole:,}".replace(",", sep)


def format_amount(amount, nbsp: bool = True) -> str:
    """Сумма цифрами с копейками: 45000 -> «45 000,00»."""
    value = _as_decimal(amount)
    whole = int(value)
    kopeks = int((value - whole) * 100)
    sep = "\u00a0" if nbsp else " "
    return f"{whole:,}".replace(",", sep) + f",{kopeks:02d}"
