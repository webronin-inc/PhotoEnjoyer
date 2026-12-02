"""Единая точка настройки бренда Eco Buro System.

Здесь меняется НАЗВАНИЕ ПРОГРАММЫ и всё, что с ним связано: отображаемое имя,
слоган, описание, публикатор, палитра и тексты для экрана входа.

ВАЖНО про технические имена:
    APP_SLUG    — «PhotoEnjoyer»: исторический идентификатор. От него зависят
                  папка настроек ``%APPDATA%\\PhotoEnjoyer``, сохранённая
                  сессия, ключи шифрования и имя spec-файла PhotoEnjoyer.spec.
                  Менять его нельзя — иначе пользователи потеряют настройки.
    APP_EXE_NAME — «EcoBuroSystem»: имя исполняемого файла (EcoBuroSystem.exe).
    APP_NAME     — «Eco Buro System»: только то, что видит пользователь.
"""

# ═══════════════════════════════════════════════════════════════════
#  ★  ГЛАВНАЯ НАСТРОЙКА — НАЗВАНИЕ ПРОГРАММЫ
# ═══════════════════════════════════════════════════════════════════
APP_NAME       = "Eco Buro System"        # ← название, которое видит пользователь
APP_TITLE      = "Eco Buro System"        # заголовки окон и диалогов
APP_TAGLINE    = "Экосистема экспертизы и оценки"
APP_DESCRIPTION = ("Экосистема экспертизы и оценки: эксперты, документы "
                   "и проекты в одном рабочем окне.")
APP_SLOGAN     = "Экспертиза, которой доверяют."
APP_PUBLISHER  = "Eco Buro System"        # для «О программе» и метаданных EXE
APP_HOMEPAGE   = "https://github.com/webronin-inc/PhotoEnjoyer"  # исторический репозиторий
APP_EMAIL      = "@disperial"             # контакт автора (показывается в «О программе»)

# URL манифеста обновлений (исторический репозиторий — менять нельзя)
APP_MANIFEST_URL = "https://raw.githubusercontent.com/webronin-inc/PhotoEnjoyer/refs/heads/main/manifest.json"

# Технические имена (для файлов и папок).
APP_SLUG       = "PhotoEnjoyer"           # НЕ менять: пути, сессия, spec, обновления
APP_EXE_NAME   = "EcoBuroSystem"          # EcoBuroSystem.exe
APP_ICON       = "icon.ico"               # иконка рядом со spec
APP_CONFIG_DIR = f".{APP_SLUG.lower()}"   # ~/.photoenjoyer — совместимость с 0.x
# ═══════════════════════════════════════════════════════════════════

# ── Палитра бренда (подробности и правила — docs/BRAND.md) ─────────
BRAND_INK       = "#0b1220"   # основной тёмный фон / поверхности
BRAND_INK_TOP   = "#1a2333"   # верхняя часть плитки логотипа
BRAND_INK_DEEP  = "#080c14"   # глубина, низ плитки
BRAND_ACCENT    = "#3ee6a8"   # Eco Mint — главный акцент марки
BRAND_ACCENT_HI = "#c6ffe7"   # светлая грань, блики
BRAND_ACCENT_LO = "#0d7a5c"   # тень и объём марки
BRAND_LIME      = "#a8ff60"   # эко-акцент: кончик листа
BRAND_CYAN      = "#32d6ff"   # вторичный неон (данные, ссылки)
BRAND_VIOLET    = "#7c7cff"   # исторический индиго темы — мост к 0.x
BRAND_TEXT      = "#eaf6f1"   # основной текст на тёмном
BRAND_MUTED     = "#8fa3a0"   # вторичный текст

# ── Тексты экрана входа ────────────────────────────────────────────
# Каждый пункт: (имя иконки из photogrid/icons.py, текст).
# Этим списком пользуется экран входа; иконки рисуются неоновыми.
LOGIN_FEATURES = [
    ("shield", "Экспертиза и оценка под ключ"),
    ("book",   "Коммерческие предложения и договоры"),
    ("users",  "База экспертов и их документов"),
    ("chart",  "Прозрачные сроки и стоимость"),
]


def window_title(extra: str = "") -> str:
    """Заголовок главного окна: имя, версия и необязательный раздел."""
    from .version import __version__
    base = f"{APP_TITLE}  v{__version__}"
    return f"{base}  ·  {extra}" if extra else base


def user_agent() -> str:
    from .version import __version__
    return f"{APP_NAME}/{__version__}"


def about_text() -> str:
    from .version import __version__, __release_date__
    head = f"{APP_NAME} v{__version__}   ({__release_date__})"
    if APP_TAGLINE:
        head += f"\n{APP_TAGLINE}"
    return (
        f"{head}\n\n"
        f"{APP_DESCRIPTION}\n"
        f"Эксперты · коммерческие предложения · договоры · документы\n"
        f"и единое рабочее место для повседневных задач бюро.\n\n"
        f"© {APP_PUBLISHER}\n"
        f"{APP_HOMEPAGE}\n"
        f"{APP_EMAIL}"
    )
