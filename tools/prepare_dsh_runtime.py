"""Подготовка нативного рантайма DeepSeek Harness для установщика.

Кладёт Python SDK ``deepseek_harness`` и платформенный
``deepseek_harness_runtime`` (нативный бинарь dsh) в ``runtime/dsh`` рядом с
исходниками. Установщик переносит эту папку в ``{app}\\runtime\\dsh`` — то есть
рядом с exe приложения, а не внутрь ``_internal`` PyInstaller.

Зачем отдельная папка:
  * wheel рантайма весит ~85 МБ и распаковывается в ~150-МБ exe, гонять его
    через PyInstaller (Analysis/COLLECT) бессмысленно и долго;
  * папку можно обновлять целиком (installer.iss делает InstallDelete), не
    пересобирая exe;
  * пользователю не нужны ни Python, ни Node — внутри уже есть Node SEA exe.

Примеры:
    python tools/prepare_dsh_runtime.py                 # автоопределение wheelhouse
    python tools/prepare_dsh_runtime.py --clean         # поставить с нуля
    python tools/prepare_dsh_runtime.py --wheelhouse X  # явный офлайн-набор wheel
    python tools/prepare_dsh_runtime.py --check         # только проверить готовность

Офлайн-установка: если рядом есть wheelhouse (по умолчанию ``.tmp/sdkwheel``),
pip вызывается с ``--no-index --find-links`` и в сеть не ходит. Если набора
нет — обычная установка из PyPI.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# UTF-8 для Windows-консоли (cp1251 в cmd/runners ломает русский текст)
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = Path(__file__).resolve().parent.parent          # корень репозитория
DEST = HERE / "runtime" / "dsh"                        # сюда ставим SDK
REQ_FILE = HERE / "requirements-dsh.txt"
SDK_PACKAGE = "deepseek-harness-sdk"
FALLBACK_VERSION = "0.2.3a3"

# Где искать офлайн-набор wheel-файлов (первое существующее совпадение).
# .tmp/sdkwheel в репозитории, рядом с репозиторием и на уровень выше —
# разные клоны раскладывают его по-разному.
WHEELHOUSE_CANDIDATES = (
    HERE / ".tmp" / "sdkwheel",
    HERE.parent / ".tmp" / "sdkwheel",
    HERE.parent.parent / ".tmp" / "sdkwheel",
    HERE / "wheelhouse",
)


# ---------------------------------------------------------------- версия
def pinned_version() -> str:
    """Версия SDK из requirements-dsh.txt (единственный источник правды)."""
    if REQ_FILE.is_file():
        try:
            for line in REQ_FILE.read_text(encoding="utf-8").splitlines():
                line = line.split("#", 1)[0].strip()
                m = re.match(rf"^{re.escape(SDK_PACKAGE)}\s*==\s*([0-9A-Za-z.\-+]+)$", line)
                if m:
                    return m.group(1)
        except OSError:
            pass
    return FALLBACK_VERSION


def installed_version() -> str | None:
    """Версия уже распакованного SDK в runtime/dsh (None, если пусто/бито)."""
    for dist_info in sorted(DEST.glob("deepseek_harness_sdk-*.dist-info")):
        metadata = dist_info / "METADATA"
        try:
            for line in metadata.read_text(encoding="utf-8").splitlines():
                if line.startswith("Version:"):
                    return line.split(":", 1)[1].strip()
        except OSError:
            continue
    return None


# ---------------------------------------------------------------- проверка
def runtime_executable() -> Path | None:
    """Нативный exe рантайма (не ripgrep-сайдкар) внутри runtime/dsh."""
    base = DEST / "deepseek_harness_runtime" / "runtime"
    if not base.is_dir():
        return None
    for path in sorted(base.glob("deepseek-harness-sdk-runtime-*.exe")):
        if path.name.endswith("-rg.exe"):
            continue
        try:
            if path.stat().st_size > 1_000_000:
                return path
        except OSError:
            continue
    return None


def check_ready(version: str) -> list[str]:
    """Список проблем; пустой список = рантайм готов к упаковке."""
    problems: list[str] = []
    if not (DEST / "deepseek_harness" / "__init__.py").is_file():
        problems.append("нет deepseek_harness/__init__.py")
    if not (DEST / "deepseek_harness_runtime" / "__init__.py").is_file():
        problems.append("нет deepseek_harness_runtime/__init__.py")
    if not any(DEST.glob("pydantic-*.dist-info")):
        problems.append("нет pydantic (зависимость SDK)")

    current = installed_version()
    if current is None:
        problems.append("SDK не установлен")
    elif current != version:
        problems.append(f"версия SDK {current} != закреплённой {version}")

    exe = runtime_executable()
    if exe is None:
        problems.append("нет нативного exe рантайма")
    else:
        ripgrep = exe.with_name(f"{exe.stem}-rg.exe")
        if not ripgrep.is_file():
            problems.append(f"нет ripgrep-сайдкара {ripgrep.name}")
        downloads = exe.parent / "win-x64" / "downloads.json"
        if not downloads.is_file():
            problems.append("нет runtime/win-x64/downloads.json")
    return problems


# ---------------------------------------------------------------- wheelhouse
def resolve_wheelhouse(explicit: Path | None) -> Path | None:
    """Явный --wheelhouse, затем DSH_WHEELHOUSE, затем автопоиск."""
    if explicit is not None:
        if not explicit.is_dir():
            print(f"✗ Каталог wheelhouse не найден: {explicit}")
            raise SystemExit(2)
        if not any(explicit.glob(f"{SDK_PACKAGE.replace('-', '_')}-*.whl")):
            print(f"✗ В {explicit} нет wheel-файла {SDK_PACKAGE}")
            raise SystemExit(2)
        return explicit

    env = os.environ.get("DSH_WHEELHOUSE")
    if env:
        candidate = Path(env)
        if candidate.is_dir() and any(candidate.glob("deepseek_harness_sdk-*.whl")):
            return candidate
        print(f"⚠ DSH_WHEELHOUSE={env} не подходит — ищу дальше")

    for candidate in WHEELHOUSE_CANDIDATES:
        if candidate.is_dir() and any(candidate.glob("deepseek_harness_sdk-*.whl")):
            return candidate
    return None


def wheelhouse_wheels(path: Path) -> list[Path]:
    return sorted(path.glob("*.whl"))


# ---------------------------------------------------------------- установка
def _pip_install(version: str, wheelhouse: Path | None) -> int:
    cmd = [sys.executable, "-m", "pip", "install"]
    if wheelhouse is not None:
        cmd += ["--no-index", "--find-links", str(wheelhouse)]
    cmd += [
        "--target", str(DEST),
        "--upgrade",
        "--no-compile",              # не плодим __pycache__ в поставке
        "--no-warn-script-location",
        "--no-input",
        "--disable-pip-version-check",
        f"{SDK_PACKAGE}=={version}",
    ]

    print("▶", " ".join(cmd))
    return subprocess.run(cmd, cwd=HERE).returncode


def _purge_bytecode() -> int:
    """Удаляет __pycache__/*.pyc. RECORD в *.dist-info не трогаем."""
    removed = 0
    for cache in list(DEST.rglob("__pycache__")):
        if cache.is_dir():
            shutil.rmtree(cache, ignore_errors=True)
            removed += 1
    for bytecode in list(DEST.rglob("*.pyc")):
        try:
            bytecode.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def _verify_import() -> tuple[bool, str]:
    """Импортирует SDK из runtime/dsh отдельным процессом — как это сделает app."""
    code = (
        "import deepseek_harness, deepseek_harness_runtime as rt, pydantic\n"
        "print('SDK:', deepseek_harness.__file__)\n"
        "print('pydantic:', pydantic.VERSION)\n"
        "print('runtime:', rt.bundled_runtime_path())\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(DEST) + os.pathsep + env.get("PYTHONPATH", "")
    # сборщик мусора не должен писать pyc в готовую поставку
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # дочерний python иначе печатает пути в cp1251 и ломает кириллицу в логе
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=HERE, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    if result.returncode != 0:
        return False, (result.stdout + result.stderr).strip()
    return True, result.stdout.strip()


# ---------------------------------------------------------------- отчёт
def dir_size(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def print_report(version: str, wheelhouse: Path | None, purged: int) -> None:
    total = dir_size(DEST)
    files = sum(1 for p in DEST.rglob("*") if p.is_file())
    exe = runtime_executable()

    print()
    print("═" * 68)
    print("  ✅  Рантайм DeepSeek Harness готов")
    print("═" * 68)
    print(f"  Каталог:        {DEST}")
    print(f"  Версия SDK:     {version}")
    print(f"  Файлов:         {files}")
    print(f"  Размер:         {total / (1024 * 1024):.1f} МБ (на диске, без сжатия)")
    if exe is not None:
        print(f"  Бинарь:         {exe.relative_to(DEST)} "
              f"({exe.stat().st_size / (1024 * 1024):.1f} МБ)")
    print(f"  Источник:       {'wheelhouse ' + str(wheelhouse) if wheelhouse else 'PyPI'}")
    if purged:
        print(f"  Почищено:       {purged} файлов/каталогов байткода")
    print()

    # состав по верхнему уровню — чтобы видеть, что именно занимает место
    print("  Состав:")
    children = []
    for child in DEST.iterdir():
        if child.is_dir():
            children.append((dir_size(child), child.name + "/"))
        else:
            children.append((child.stat().st_size, child.name))
    for size, name in sorted(children, reverse=True)[:8]:
        print(f"    {name:<42} {size / (1024 * 1024):>7.1f} МБ")
    print("═" * 68)
    print("  Проверка:  python tools/prepare_dsh_runtime.py --check")
    print("  Подробности: docs/DSH-RUNTIME.md")


# ---------------------------------------------------------------- main
def main() -> int:
    parser = argparse.ArgumentParser(
        description="Ставит SDK DeepSeek Harness + нативный runtime в runtime/dsh",
    )
    parser.add_argument("--wheelhouse", type=Path, default=None,
                        help="каталог с wheel-файлами для офлайн-установки")
    parser.add_argument("--clean", action="store_true",
                        help="удалить runtime/dsh и поставить SDK заново")
    parser.add_argument("--check", action="store_true",
                        help="только проверить готовность рантайма (без установки)")
    args = parser.parse_args()

    version = pinned_version()
    problems = check_ready(version)

    if args.check:
        if not problems:
            exe = runtime_executable()
            print(f"✓ рантайм DSH {version} готов: {DEST}")
            print(f"  бинарь: {exe}")
            return 0
        print(f"✗ рантайм DSH не готов ({DEST}):")
        for problem in problems:
            print(f"    • {problem}")
        return 1

    if DEST.exists() and not problems and not args.clean:
        print(f"✓ рантайм DSH {version} уже на месте: {DEST}")
        print("  переустановить: python tools/prepare_dsh_runtime.py --clean")
        return 0

    wheelhouse = resolve_wheelhouse(args.wheelhouse)
    if wheelhouse is not None:
        wheels = wheelhouse_wheels(wheelhouse)
        print(f"· офлайн-установка из {wheelhouse} ({len(wheels)} wheel-файлов)")
        if not any(w.name.startswith("pydantic-") for w in wheels):
            print("⚠ в wheelhouse нет pydantic — офлайн-установка может не найти зависимость")
    else:
        print("· wheelhouse не найден — установка из PyPI (нужен интернет)")

    # Битую/частичную или чужую версию ставим с нуля: pip --target не умеет
    # аккуратно удалять файлы прошлой версии, и в папке остался бы мусор.
    if DEST.exists():
        reason = "--clean" if args.clean else "старая/неполная установка"
        print(f"· очищаю {DEST} ({reason})")
        shutil.rmtree(DEST, ignore_errors=True)
    DEST.mkdir(parents=True, exist_ok=True)

    code = _pip_install(version, wheelhouse)
    if code != 0:
        print()
        print("✗ pip не смог установить SDK.")
        if wheelhouse is not None:
            print("  Похоже, в wheelhouse не хватает зависимостей (pydantic и др.).")
            print("  Соберите полный офлайн-набор:")
            print(f"    {sys.executable} -m pip download -r requirements-dsh.txt -d {wheelhouse}")
        return code

    purged = _purge_bytecode()

    problems = check_ready(version)
    if problems:
        print("✗ после установки рантайм неполный:")
        for problem in problems:
            print(f"    • {problem}")
        return 1

    ok, detail = _verify_import()
    if not ok:
        print("✗ SDK не импортируется из runtime/dsh:")
        print(detail)
        return 3
    print("✓ импорт deepseek_harness из runtime/dsh работает")
    for line in detail.splitlines():
        print("  " + line)

    print_report(version, wheelhouse, purged)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
