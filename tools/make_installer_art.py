"""Генерация фирменного арта для мастера Inno Setup.

Рисует тёмную неоновую панель «Eco Buro System» (большая картинка мастера)
и марку-монограмму «E» (маленькая картинка). Логотип берётся из
``photogrid.icons`` — того же кода, что рисует иконку приложения, поэтому
установщик и программа выглядят одинаково. Фон, сетка, свечение и текст
рисуются здесь, без внешних ассетов:

    python tools/make_installer_art.py

Результат — installer/assets/:
    wizard-large.png        164x314   (100 % DPI)
    wizard-large@1.5x.png   246x471   (150 % DPI)
    wizard-large@2x.png     328x628   (200 % DPI)
    wizard-small.png         55x55
    wizard-small@2x.png     110x110

Inno Setup принимает список файлов через запятую и сам выбирает нужный
размер под текущий DPI. Рисуем в 8x и уменьшаем LANCZOS — так края и
текст остаются чистыми на всех масштабах.
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DEFAULT_OUT = ROOT / "installer" / "assets"

try:  # фирменная марка: «E» с листом на тёмной плитке
    from photogrid.icons import app_icon_pil, logo_pil
except Exception:  # pragma: no cover - запасной путь без приложения
    app_icon_pil = logo_pil = None

# ── палитра (docs/BRAND.md) ─────────────────────────────────────────
BG_TOP = (15, 18, 32)          # #0f1220 — фон, заданный для установщика
BG_BOTTOM = (8, 12, 20)        # #080c14 — глубина бренда
PANEL = (26, 35, 51)           # #1a2333 — плитка логотипа
MINT = (62, 230, 168)          # #3ee6a8 — Eco Mint
MINT_HI = (198, 255, 231)      # #c6ffe7
LIME = (168, 255, 96)          # #a8ff60
CYAN = (50, 214, 255)          # #32d6ff — вторичный неон
TEXT = (234, 246, 241)         # #eaf6f1
MUTED = (143, 163, 160)        # #8fa3a0

SUPERSAMPLE = 8                # 8x мастер → LANCZOS в целевой размер


# ── шрифты ──────────────────────────────────────────────────────────
def _font(candidates: list[str], size: int) -> ImageFont.FreeTypeFont:
    """Первый найденный системный шрифт; иначе встроенный."""
    for name in candidates:
        for base in (Path(r"C:\Windows\Fonts"), Path("/usr/share/fonts/truetype")):
            path = base / name
            if path.exists():
                try:
                    return ImageFont.truetype(str(path), size)
                except OSError:
                    pass
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default(size=size)


def font_bold(size: int) -> ImageFont.FreeTypeFont:
    return _font(["segoeuib.ttf", "seguisb.ttf", "DejaVuSans-Bold.ttf", "arialbd.ttf"], size)


def font_semibold(size: int) -> ImageFont.FreeTypeFont:
    return _font(["seguisb.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf", "arialbd.ttf"], size)


def font_regular(size: int) -> ImageFont.FreeTypeFont:
    return _font(["segoeui.ttf", "DejaVuSans.ttf", "arial.ttf"], size)


# ── рисование ───────────────────────────────────────────────────────
def lerp(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def vertical_gradient(size: tuple[int, int], top, bottom) -> Image.Image:
    w, h = size
    img = Image.new("RGB", size, top)
    draw = ImageDraw.Draw(img)
    for y in range(h):
        draw.line([(0, y), (w, y)], fill=lerp(top, bottom, y / max(1, h - 1)))
    return img


def radial_glow(size, center, radius, color, alpha=120) -> Image.Image:
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    cx, cy = center
    draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=(*color, alpha))
    return layer.filter(ImageFilter.GaussianBlur(radius * 0.55))


def tracked_text(draw, cx, y, text, font, tracking, fill) -> None:
    """Текст с межбуквенным интервалом, выровненный по центру."""
    widths = [draw.textlength(ch, font=font) for ch in text]
    total = sum(widths) + tracking * max(0, len(text) - 1)
    x = cx - total / 2
    for ch, width in zip(text, widths):
        draw.text((x, y), ch, font=font, fill=fill, anchor="lm")
        x += width + tracking


def tracked_width(draw, text, font, tracking) -> float:
    return sum(draw.textlength(ch, font=font) for ch in text) + tracking * max(0, len(text) - 1)


def gradient_stroke(size, points, width, c1, c2) -> Image.Image:
    """Линия с градиентом c1→c2 (по горизонтали)."""
    w, _ = size
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).line(points, fill=255, width=width, joint="curve")
    grad = Image.new("RGBA", size)
    pix = grad.load()
    for x in range(w):
        color = lerp(c1, c2, x / max(1, w - 1))
        for y in range(size[1]):
            pix[x, y] = (*color, 255)
    out = Image.new("RGBA", size, (0, 0, 0, 0))
    out.paste(grad, (0, 0), mask)
    return out


def glow_text(size, xy, text, font, fill, radius, alpha=170):
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(layer).text(xy, text, font=font, fill=(*fill, alpha), anchor="lm")
    return layer.filter(ImageFilter.GaussianBlur(radius))


# ── марка ───────────────────────────────────────────────────────────
def brand_logo(pixel_size: int) -> Image.Image:
    """Фирменная марка с полем под свечение (или запасная «E»)."""
    if logo_pil is not None:
        return logo_pil(size=pixel_size).convert("RGBA")
    # запасной вариант, если скрипт запускают вне репозитория приложения
    img = Image.new("RGBA", (pixel_size, pixel_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        (0, 0, pixel_size - 1, pixel_size - 1),
        radius=round(pixel_size * 0.26),
        fill=(*PANEL, 255),
        outline=(*MINT, 180),
        width=max(1, pixel_size // 32),
    )
    font = font_bold(round(pixel_size * 0.62))
    draw.text((pixel_size / 2, pixel_size / 2), "E", font=font, fill=(*MINT, 255), anchor="mm")
    return img


def brand_tile(pixel_size: int) -> Image.Image:
    """Иконка приложения — монограмма «E» с листом, без поля."""
    if app_icon_pil is not None:
        return app_icon_pil(size=pixel_size).convert("RGBA")
    return brand_logo(pixel_size)


# ── большая панель мастера ──────────────────────────────────────────
def render_large(base_w: int = 164, base_h: int = 314) -> Image.Image:
    s = SUPERSAMPLE
    w, h = base_w * s, base_h * s
    size = (w, h)

    def X(v): return round(v * s)
    def Y(v): return round(v * s)

    img = vertical_gradient(size, BG_TOP, BG_BOTTOM).convert("RGBA")

    # неоновые пятна: мята сверху, циан снизу
    img = Image.alpha_composite(img, radial_glow(size, (X(16), Y(44)), X(112), MINT, 70))
    img = Image.alpha_composite(img, radial_glow(size, (X(154), Y(272)), X(100), CYAN, 55))
    img = Image.alpha_composite(img, radial_glow(size, (X(126), Y(18)), X(62), LIME, 28))

    draw = ImageDraw.Draw(img, "RGBA")

    # техно-сетка
    step = X(16)
    for x in range(0, w, step):
        draw.line([(x, 0), (x, h)], fill=(143, 200, 195, 9), width=1)
    for y in range(0, h, step):
        draw.line([(0, y), (w, y)], fill=(143, 200, 195, 9), width=1)

    # угловые скобки
    for (ax, ay, dx, dy) in ((12, 12, 1, 1), (152, 302, -1, -1)):
        draw.line([(X(ax), Y(ay)), (X(ax + 13 * dx), Y(ay))], fill=(*MINT, 140), width=max(1, s))
        draw.line([(X(ax), Y(ay)), (X(ax), Y(ay + 13 * dy))], fill=(*MINT, 140), width=max(1, s))

    # марка «E» с листом
    logo = brand_logo(X(76))
    img.alpha_composite(logo, (X(82) - logo.width // 2, Y(27)))

    draw = ImageDraw.Draw(img, "RGBA")

    # надзаголовок
    eyebrow_font = font_semibold(X(6.2))
    tracked_text(draw, X(82), Y(20), "EXPERTISE PLATFORM", eyebrow_font, X(1.15), (*MUTED, 235))

    # название — три слова, как в бренде
    title_font = font_bold(X(19.5))
    img = Image.alpha_composite(
        img, glow_text(size, (X(82), Y(152)), "ECO BURO", title_font, MINT, X(5), 55)
    )
    draw = ImageDraw.Draw(img, "RGBA")
    tracked_text(draw, X(82), Y(152), "ECO BURO", title_font, X(1.0), (*TEXT, 255))

    sub_font = font_bold(X(12.5))
    tracked_text(draw, X(82), Y(176), "SYSTEM", sub_font, X(4.6), (*MINT, 255))

    # разделитель
    line = gradient_stroke(
        size, [(X(43), Y(198)), (X(121), Y(198))], max(1, X(1)), MINT, CYAN
    )
    img = Image.alpha_composite(img, line)
    draw = ImageDraw.Draw(img, "RGBA")
    draw.polygon(
        [(X(82), Y(194.6)), (X(85.4), Y(198)), (X(82), Y(201.4)), (X(78.6), Y(198))],
        fill=(*MINT_HI, 245),
    )

    # подпись
    tag_font = font_regular(X(5.8))
    tracked_text(draw, X(82), Y(216), "ЭКСПЕРТИЗА · ДОКУМЕНТЫ", tag_font, X(0.45), (181, 205, 198, 230))

    # чипы-возможности
    chip_font = font_semibold(X(5.4))
    chip_y = Y(241)
    chip_h = Y(16)
    labels = ["КП", "ДОГОВОР", "PDF"]
    widths = [tracked_width(draw, t, chip_font, X(0.35)) + X(9) for t in labels]
    gap = X(4)
    total = sum(widths) + gap * (len(labels) - 1)
    x = X(82) - total / 2
    for label, cw in zip(labels, widths):
        draw.rounded_rectangle(
            (x, chip_y, x + cw, chip_y + chip_h),
            radius=chip_h / 2,
            fill=(*PANEL, 205),
            outline=(64, 96, 88, 210),
            width=max(1, X(0.6)),
        )
        tracked_text(draw, x + cw / 2, chip_y + chip_h / 2, label, chip_font, X(0.35),
                     (196, 222, 213, 240))
        x += cw + gap

    # нижняя «схема»
    trace_y = Y(287)
    for a, b in ((10, 35), (35, 52), (52, 70)):
        draw.line([(X(a), trace_y), (X(b), trace_y)], fill=(*MINT, 55), width=max(1, X(0.6)))
    for px in (35, 52):
        draw.ellipse((X(px) - X(1.4), trace_y - X(1.4), X(px) + X(1.4), trace_y + X(1.4)),
                     fill=(*CYAN, 170))
    for a, b in ((94, 112), (112, 131), (131, 154)):
        draw.line([(X(a), trace_y), (X(b), trace_y)], fill=(*CYAN, 48), width=max(1, X(0.6)))
    draw.ellipse((X(131) - X(1.4), trace_y - X(1.4), X(131) + X(1.4), trace_y + X(1.4)),
                 fill=(*MINT, 190))

    # подвал
    footer_font = font_regular(X(5.1))
    tracked_text(draw, X(82), Y(299), "EXPERTISE & VALUATION", footer_font, X(0.8), (*MUTED, 200))

    # тонкая внутренняя рамка
    draw.rectangle((0, 0, w - 1, h - 1), outline=(48, 76, 70, 110), width=1)

    return img.resize((base_w, base_h), Image.LANCZOS)


# ── маленькая картинка (монограмма) ─────────────────────────────────
def render_small(base: int = 55) -> Image.Image:
    s = SUPERSAMPLE
    size = (base * s, base * s)

    icon = brand_tile(size[0])
    if icon.size != size:
        icon = icon.resize(size, Image.LANCZOS)

    canvas = Image.new("RGBA", size, (0, 0, 0, 0))
    canvas = Image.alpha_composite(
        canvas,
        radial_glow(size, (size[0] // 2, size[1] // 2), round(size[0] * 0.52), MINT, 70),
    )
    canvas.alpha_composite(icon, (0, 0))
    return canvas.resize((base, base), Image.LANCZOS)


# ── предпросмотр ────────────────────────────────────────────────────
def write_preview(large: Image.Image, small: Image.Image, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    canvas = Image.new("RGB", (760, 720), (37, 42, 62))
    d = ImageDraw.Draw(canvas)
    label = font_semibold(15)
    d.text((30, 18), "Wizard image 2x  ·  328×628", font=label, fill=(220, 230, 255))
    canvas.paste(large, (30, 50), large)
    d.text((410, 18), "Small image 2x  ·  110×110", font=label, fill=(220, 230, 255))
    canvas.paste(small, (410, 50), small)
    d.text((410, 180), "Small image 1x  ·  55×55", font=label, fill=(220, 230, 255))
    small_1x = small.resize((55, 55), Image.LANCZOS)
    canvas.paste(small_1x, (410, 212), small_1x)
    d.text((410, 300), "Large image 1x  ·  164×314", font=label, fill=(220, 230, 255))
    large_1x = large.resize((164, 314), Image.LANCZOS)
    canvas.paste(large_1x, (410, 332), large_1x)
    canvas.save(path, "PNG", optimize=True)


# ── CLI ─────────────────────────────────────────────────────────────
def main() -> None:
    parser = argparse.ArgumentParser(description="Фирменный арт для мастера Inno Setup")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT,
                        help="папка для PNG (по умолчанию installer/assets)")
    parser.add_argument("--preview", type=Path, default=None,
                        help="сохранить сводный предпросмотр в PNG")
    args = parser.parse_args()

    out: Path = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)

    large = render_large()
    small = render_small()

    targets = {
        "wizard-large.png": large,
        "wizard-large@1.5x.png": large.resize((246, 471), Image.LANCZOS),
        "wizard-large@2x.png": large.resize((328, 628), Image.LANCZOS),
        "wizard-small.png": small,
        "wizard-small@2x.png": small.resize((110, 110), Image.LANCZOS),
    }
    for name, image in targets.items():
        target = out / name
        image.save(target, "PNG", optimize=True)
        print(f"✓ {target.relative_to(ROOT)}  {image.width}×{image.height}  "
              f"{target.stat().st_size / 1024:.1f} КБ")

    if args.preview:
        write_preview(large.resize((328, 628), Image.LANCZOS),
                      small.resize((110, 110), Image.LANCZOS), args.preview)
        print(f"✓ предпросмотр: {args.preview}")


if __name__ == "__main__":
    main()
