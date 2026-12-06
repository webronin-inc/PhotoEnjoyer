"""Версия приложения и утилиты сравнения."""
__version__ = "1.5.0.0"
__release_date__ = "2026-12-02"


def parse(v: str):
    """'5.0.1-beta' -> (5, 0, 1); префикс 'v' (тег v5.0.1) допускается."""
    v = (v or "0").strip()
    if v[:1] in ("v", "V"):
        v = v[1:]
    main = v.split("-")[0].split("+")[0]
    nums = []
    for part in main.split("."):
        try:
            nums.append(int(part))
        except ValueError:
            nums.append(0)
    return tuple(nums) or (0,)


def compare(a: str, b: str) -> int:
    """-1 если a<b, 0 если равны, 1 если a>b."""
    pa, pb = parse(a), parse(b)
    n = max(len(pa), len(pb))
    pa += (0,) * (n - len(pa))
    pb += (0,) * (n - len(pb))
    return (pa > pb) - (pa < pb)


def is_newer(candidate: str, current: str = None) -> bool:
    current = current or __version__
    return compare(candidate, current) > 0
















