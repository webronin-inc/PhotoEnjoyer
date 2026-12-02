"""Сборка EXE + инсталлятора + генерация manifest.json.

Запуск: python build.py
Требует: pip install pyinstaller pillow tkinterdnd2 + Inno Setup 6.
"""
import sys

# UTF-8 для Windows-раннера GitHub Actions
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import hashlib
import json
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

from photogrid import branding
from photogrid.version import __version__

sys.path.insert(0, str(HERE / "tools"))
import codesign  # noqa: E402  (подпись кода, если заданы PE_SIGN_*)

DIST      = HERE / "dist"
BUILD     = HERE / "build"
INSTALLER = HERE / "installer"
ASSETS    = INSTALLER / "assets"
WHAT_NEW  = INSTALLER / "WHATS_NEW.txt"
ART_SCRIPT = HERE / "tools" / "make_installer_art.py"
SPEC_FILE = HERE / f"{branding.APP_SLUG}.spec"
ISS_FILE  = HERE / "installer.iss"
EXE_NAME  = f"{branding.APP_EXE_NAME}.exe" if sys.platform == "win32" \
            else branding.APP_EXE_NAME


# ---------------------------------------------------------------- проверки
def check_dependencies():
    # Обязательные
    required = [
        ("PyInstaller", "pyinstaller"),
        ("PIL", "pillow"),
        ("tkinterdnd2", "tkinterdnd2"),
    ]
    # Опциональные — сборка не падает, если их нет
    optional = [
        ("win32clipboard", "pywin32"),
    ]

    missing_req = []
    for mod, pip in required:
        try:
            __import__(mod)
        except ImportError:
            missing_req.append(pip)

    missing_opt = []
    for mod, pip in optional:
        try:
            __import__(mod)
        except ImportError:
            missing_opt.append(pip)

    if missing_req:
        print("✗ Не хватает обязательных зависимостей:")
        for m in missing_req:
            print(f"    • {m}")
        print(f"\nУстановите: pip install {' '.join(missing_req)}")
        sys.exit(1)

    if missing_opt:
        print(f"⚠ Опциональные зависимости отсутствуют: {', '.join(missing_opt)}")
        print(f"  Некоторые функции (например, копирование в буфер) работать не будут.")
        print(f"  Установите: pip install {' '.join(missing_opt)}")

    print("✓ зависимости на месте")


def check_spec():
    if not SPEC_FILE.exists():
        print(f"✗ Не найден spec-файл: {SPEC_FILE.name}")
        sys.exit(1)
    print(f"✓ spec: {SPEC_FILE.name}")


def check_icon():
    icon = HERE / branding.APP_ICON
    if icon.exists():
        print(f"✓ иконка: {icon.name}")
    else:
        print(f"· иконка {branding.APP_ICON} не найдена — сборка без иконки")


def find_inno_setup():
    if sys.platform != "win32":
        return None
    for p in (
        Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
        Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
        Path(r"C:\Program Files (x86)\Inno Setup 5\ISCC.exe"),
    ):
        if p.exists():
            return p
    found = shutil.which("ISCC.exe") or shutil.which("iscc")
    return Path(found) if found else None


# ---------------------------------------------------------------- шаги
def clean():
    """Удаляет артефакты сборки, но НЕ исходники установщика.

    installer/assets и installer/WHATS_NEW.txt — это входные данные для
    ISCC (арт генерируется скриптом, «что нового» — из CHANGELOG),
    поэтому папку installer целиком больше не сносим.
    """
    for p in (DIST, BUILD):
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
    if INSTALLER.exists():
        for old in INSTALLER.glob("*-Setup-*.exe"):
            try:
                old.unlink()
            except OSError:
                pass
    print("✓ очищено")


def build_exe():
    cmd = [sys.executable, "-m", "PyInstaller",
           "--clean", "--noconfirm", SPEC_FILE.name]
    print("▶", " ".join(cmd))
    try:
        res = subprocess.run(cmd, cwd=HERE)
    except KeyboardInterrupt:
        print("\n✗ Прервано")
        sys.exit(130)
    if res.returncode != 0:
        print("✗ сборка EXE не удалась")
        sys.exit(res.returncode)
    print("✓ EXE собран")


def cleanup_build_dir():
    if BUILD.exists():
        shutil.rmtree(BUILD, ignore_errors=True)
        print("✓ промежуточная build/ удалена")


# ---------------------------------------------------------------- installer
def _changelog_bullets(limit: int = 12) -> list[str]:
    """Первый раздел CHANGELOG.md → список пунктов «что нового»."""
    path = HERE / "CHANGELOG.md"
    if not path.exists():
        return []
    bullets: list[str] = []
    in_section = False
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        if line.startswith("## "):
            if in_section:
                break
            in_section = True
            continue
        if not in_section:
            continue
        text = line.strip()
        if text.startswith("- "):
            bullets.append(text[2:].strip())
            if len(bullets) >= limit:
                break
    return bullets


def _wrap(text: str, width: int = 64, first: str = "• ", rest: str = "   ") -> list[str]:
    """Перенос длинного пункта с висячим отступом (для просмотрщика Inno)."""
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    prefix = first
    line = ""
    for word in words:
        candidate = f"{line} {word}".strip() if line else word
        if line and len(prefix) + len(candidate) > width:
            lines.append(prefix + line)
            prefix = rest
            line = word
        else:
            line = candidate
    if line:
        lines.append(prefix + line)
    return lines


def _plain(text: str) -> str:
    """Убирает markdown-разметку — InfoBeforeFile показывает обычный текст."""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"`(.+?)`", r"\1", text)
    text = re.sub(r"\[(.+?)\]\([^)]+\)", r"\1", text)
    return text.replace("**", "").replace("`", "")


def write_whats_new() -> bool:
    """Собирает installer/WHATS_NEW.txt из первых пунктов CHANGELOG.

    Inno Setup читает InfoBeforeFile как UTF-8 только при наличии BOM,
    поэтому пишем utf-8-sig и с CRLF.
    """
    bullets = [_plain(b) for b in _changelog_bullets()]
    if not bullets:
        bullets = [
            "Улучшена стабильность и скорость работы.",
            "Обновлены фирменный стиль, иконки и оформление мастера установки.",
        ]

    lines = [
        f"{branding.APP_NAME} {__version__}",
        "─" * 46,
        "",
    ]
    for bullet in bullets:
        lines.extend(_wrap(bullet))
    lines += [
        "",
        "─" * 46,
        f"Спасибо, что пользуетесь {branding.APP_NAME}.",
        "Полный список изменений — в CHANGELOG.md рядом с программой.",
        "",
    ]

    INSTALLER.mkdir(parents=True, exist_ok=True)
    try:
        with open(WHAT_NEW, "w", encoding="utf-8-sig", newline="\r\n") as fh:
            fh.write("\n".join(lines))
    except OSError as exc:
        print(f"⚠ не удалось записать {WHAT_NEW.name}: {exc}")
        return WHAT_NEW.exists()
    print(f"✓ «что нового»: {WHAT_NEW.relative_to(HERE)} "
          f"({len(bullets)} пунктов из CHANGELOG)")
    return True


def prepare_installer_assets() -> bool:
    """Генерирует арт мастера и «что нового» перед вызовом ISCC."""
    write_whats_new()
    ASSETS.mkdir(parents=True, exist_ok=True)

    if ART_SCRIPT.exists():
        cmd = [sys.executable, str(ART_SCRIPT), "--out", str(ASSETS)]
        print("▶", " ".join(cmd))
        res = subprocess.run(cmd, cwd=HERE)
        if res.returncode != 0:
            print("⚠ скрипт арта завершился с ошибкой — использую готовые PNG")
    else:
        print(f"⚠ не найден {ART_SCRIPT.relative_to(HERE)}")

    required = [
        "wizard-large.png",
        "wizard-large@1.5x.png",
        "wizard-large@2x.png",
        "wizard-small.png",
        "wizard-small@2x.png",
    ]
    missing = [name for name in required if not (ASSETS / name).exists()]
    if missing:
        print("✗ не хватает арта мастера: " + ", ".join(missing))
        print("  Запустите: python tools/make_installer_art.py")
        return False
    return True


def build_installer():
    if sys.platform != "win32":
        print("· инсталлятор пропущен (только Windows)")
        return False
    if not ISS_FILE.exists():
        print(f"· {ISS_FILE.name} не найден")
        return False
    iscc = find_inno_setup()
    if not iscc:
        print("· Inno Setup не найден → https://jrsoftware.org/isdl.php")
        return False
    if not prepare_installer_assets():
        return False

    cmd = [
        str(iscc), "/Qp",
        f"/DAppVersion={__version__}",
        f"/DAppName={branding.APP_NAME}",
        f"/DAppPublisher={branding.APP_PUBLISHER}",
        f"/DAppExeName={branding.APP_EXE_NAME}",
        f"/DAppIcon={HERE / branding.APP_ICON}",
        f"/DAppUrl={branding.APP_HOMEPAGE}",
    ]
    cmd.append(str(ISS_FILE))

    print("▶", " ".join(cmd))
    res = subprocess.run(cmd, cwd=HERE)
    if res.returncode != 0:
        print("✗ сборка инсталлятора не удалась")
        return False
    print("✓ инсталлятор собран")
    return True


# ---------------------------------------------------------------- manifest
def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def print_manifest_snippet(has_installer):
    if not has_installer:
        return
    setup = INSTALLER / f"{branding.APP_EXE_NAME}-Setup-{__version__}.exe"
    if not setup.exists():
        return

    sha = _sha256(setup)
    home = (branding.APP_HOMEPAGE or "").rstrip("/")
    if not home.startswith("http"):
        home = "https://github.com/USER/REPO"     # заполните вручную
    download = f"{home}/releases/download/v{__version__}/{setup.name}"

    snippet = {
        "version": __version__,
        "release_date": str(date.today()),
        "homepage": branding.APP_HOMEPAGE,
        "download_url": download,
        "sha256": sha,
        "notes": ("Что нового:\n"
                  "• …\n"
                  "• …"),
        "plugins": [],
    }

    print()
    print("─" * 68)
    print("  📄 Фрагмент для manifest.json — вставьте в GitHub:")
    print("─" * 68)
    print(json.dumps(snippet, ensure_ascii=False, indent=2))
    print("─" * 68)


def final_report(has_installer):
    print()
    print("═" * 64)
    print(f"  ✅  {branding.APP_NAME} v{__version__}")
    print("═" * 64)

    # onedir: EXE внутри папки
    app_dir = DIST / branding.APP_EXE_NAME
    exe = app_dir / EXE_NAME

    if app_dir.exists():
        print(f"  Папка приложения:  {app_dir}")
        if exe.exists():
            size_mb = exe.stat().st_size / (1024 * 1024)
            print(f"  EXE:               {exe.name} ({size_mb:.1f} МБ)")

        # размер всей папки
        total = sum(f.stat().st_size for f in app_dir.rglob("*") if f.is_file())
        print(f"  Вся папка:         {total / (1024*1024):.1f} МБ")

    if has_installer:
        setup = INSTALLER / f"{branding.APP_EXE_NAME}-Setup-{__version__}.exe"
        if setup.exists():
            print(f"  Установщик:        {setup}")
            print(f"  Размер:            {setup.stat().st_size / (1024*1024):.1f} МБ")
            print()
            print(f"  👉 Отдавайте людям: {setup.name}")
    print("═" * 64)


# ---------------------------------------------------------------- main
def main():
    print(f"▶ Сборка {branding.APP_NAME} v{__version__}\n")
    check_dependencies()
    check_spec()
    check_icon()
    print()
    clean()
    build_exe()
    cleanup_build_dir()
    # сначала подписываем сам exe (он упаковывается в установщик), затем установщик
    codesign.sign_files([DIST / EXE_NAME], description=branding.APP_NAME)
    has_installer = build_installer()
    if has_installer:
        codesign.sign_files([INSTALLER / f"{branding.APP_EXE_NAME}-Setup-{__version__}.exe"],
                            description=f"{branding.APP_NAME} Setup")
    final_report(has_installer)
    print_manifest_snippet(has_installer)


if __name__ == "__main__":
    main()