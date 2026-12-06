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
import os
import re
import shutil
import subprocess
import time
import urllib.request
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

from photogrid import branding
from photogrid.version import __version__, compare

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

# Агентский режим: сюда tools/prepare_dsh_runtime.py ставит Python-SDK
# DeepSeek Harness и нативный runtime (Node SEA exe). Внутрь exe/onedir эти
# ~157 МБ не попадают — установщик кладёт папку рядом с exe как runtime\dsh.
DSH_RUNTIME = HERE / "runtime" / "dsh"
DSH_PREPARE = HERE / "tools" / "prepare_dsh_runtime.py"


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


# ---------------------------------------------------------------- DSH-рантайм
def _dsh_check() -> subprocess.CompletedProcess:
    """`prepare_dsh_runtime.py --check`: проверяет и наличие, и версию SDK."""
    return subprocess.run(
        [sys.executable, str(DSH_PREPARE), "--check"],
        cwd=HERE, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )


def dsh_runtime_ready() -> bool:
    """Готов ли runtime/dsh (версия сверяется с requirements-dsh.txt)."""
    if DSH_PREPARE.is_file():
        return _dsh_check().returncode == 0
    # без скрипта проверки остаётся только наличие файлов
    return (DSH_RUNTIME / "deepseek_harness" / "__init__.py").is_file()


def prepare_dsh_runtime() -> bool:
    """Готовит runtime/dsh перед PyInstaller. Возвращает True, если рантайм есть.

    Отсутствие SDK/сети не должно ломать сборку: обычный чат работает и без
    агентского режима, поэтому здесь только предупреждаем.
    """
    if dsh_runtime_ready():
        print("✓ агентский рантайм DSH уже подготовлен (runtime/dsh)")
        return True
    if not DSH_PREPARE.is_file():
        print(f"⚠ нет {DSH_PREPARE.relative_to(HERE)} — агентский режим будет недоступен")
        return False

    # Причина: нет установки, неполная или версия не совпадает с пиннингом.
    reason = next((line.strip() for line in _dsh_check().stdout.splitlines()
                   if line.strip()), "")
    if reason:
        print(f"· {reason}")
    print("▶ подготовка агентского рантайма DSH (SDK + нативный бинарь, ~157 МБ)")
    try:
        res = subprocess.run([sys.executable, str(DSH_PREPARE)], cwd=HERE)
    except OSError as exc:
        print(f"⚠ не удалось запустить подготовку рантайма: {exc}")
        return dsh_runtime_ready()

    if res.returncode != 0 or not dsh_runtime_ready():
        print("⚠ рантайм DSH не готов — сборка продолжится без агентского режима.")
        print("  Обычный чат работает; подробности: docs/DSH-RUNTIME.md")
        return False
    return True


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

    Патч и files.json — тоже генерируемые артефакты: старые версии не
    должны случайно попасть в новый релиз.
    """
    for p in (DIST, BUILD):
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
    if INSTALLER.exists():
        for pattern in ("*-Setup-*.exe", "patch-*.zip", "patch.json",
                        "files.json"):
            for old in INSTALLER.glob(pattern):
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


def build_installer(has_dsh: bool = False):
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
        # 1 = упаковать runtime\dsh рядом с exe, 0 = собрать установщик без
        # агентского режима (installer.iss в этом случае не трогает runtime).
        # ISCC подставляет значение /D строкой, поэтому installer.iss смотрит
        # только на факт определения макроса (#ifdef), а не на его значение.
        "/DHasDshRuntime=1" if has_dsh else "/DNoDshRuntime=1",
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


def write_files_index(app_dir: Path | None = None) -> Path | None:
    """Сгенерировать ``files.json`` рядом с EXE для проверки целостности.

    Индексируются все файлы ``dist/<AppExeName>/**`` (включая сам EXE и
    ``_internal``), кроме изменяемых ``*.log``/``*.tmp``. Хэши считаются
    потоково, поэтому 120+ МБ сборки не поднимают память.

    Вызывать ПОСЛЕ подписи кода: подпись меняет байты EXE, и хэш, снятый до
    неё, ругался бы на каждой установке. Пути в индексе — POSIX-строки
    относительно папки приложения, чтобы ``photogrid.integrity`` одинаково
    работал на Windows и в тестах.
    """
    target_dir = Path(app_dir) if app_dir is not None else DIST / branding.APP_EXE_NAME
    if not target_dir.is_dir():
        print(f"✗ files.json: нет папки {target_dir}")
        return None

    started = time.perf_counter()
    files: dict[str, dict] = {}
    total_bytes = 0
    skipped = 0
    for path in sorted(target_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.name == "files.json" or path.name.lower().endswith((".log", ".tmp")):
            skipped += 1
            continue
        rel = path.relative_to(target_dir).as_posix()
        try:
            size = path.stat().st_size
            digest = _sha256(path)
        except OSError as exc:
            print(f"✗ files.json: не прочитать {rel}: {exc}")
            return None
        files[rel] = {"size": size, "sha256": digest}
        total_bytes += size

    payload = {
        "version": __version__,
        "generated": datetime.now(timezone.utc).isoformat(
            timespec="seconds").replace("+00:00", "Z"),
        "files": files,
    }
    target = target_dir / "files.json"
    # Пишем через *.tmp и подменяем: оборванная генерация не оставит
    # полувалидный JSON, который потом «молча» пропустит проверку.
    tmp = target.with_name(target.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False,
                                  separators=(",", ":")),
                       encoding="utf-8")
        tmp.replace(target)
    except OSError as exc:
        print(f"✗ files.json не записан: {exc}")
        try:
            tmp.unlink()
        except OSError:
            pass
        return None

    elapsed = time.perf_counter() - started
    size_kb = target.stat().st_size / 1024
    print(f"✓ files.json: {len(files)} файлов, {total_bytes / 1024 / 1024:.1f} МБ, "
          f"{size_kb:.0f} КБ индекс, {elapsed:.1f} с"
          + (f" (пропущено {skipped})" if skipped else ""))
    return target


# ---------------------------------------------------------------- патч
# Дельта-обновление: архив только с новыми/изменёнными файлами относительно
# предыдущего релиза. Схема и клиентская часть — photogrid/patch_update.py.
PATCH_CACHE = HERE / ".tmp" / "patch"
PATCH_TIMEOUT = 20                     # секунд на скачивание базового files.json


def _git_output(*args: str) -> str | None:
    """Вывод git-команды или None (git может отсутствовать/быть без тегов)."""
    try:
        res = subprocess.run(
            ["git", *args], cwd=HERE, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"· git {' '.join(args)}: {exc}")
        return None
    if res.returncode != 0:
        return None
    return res.stdout.strip()


def previous_release_tag(current: str | None = None) -> tuple[str, str] | None:
    """Найти предыдущий релизный тег: ``(tag, version)`` или None.

    Сначала перебираем все теги ``v*`` и берём максимальный, который
    МЕНЬШЕ текущей версии, — это надёжнее ``git describe`` на CI, где
    checkout сделан на ветку, а не на сам тег. Если тегов нет, пробуем
    ``git describe --tags --abbrev=0 HEAD^``.
    """
    current = current or __version__
    out = _git_output("tag", "--list", "v*", "--sort=-v:refname")
    best = None
    for raw in (out or "").splitlines():
        tag = raw.strip()
        version = tag.lstrip("vV")
        if not version or not version[:1].isdigit():
            continue
        try:
            if compare(version, current) >= 0:
                continue
            if best is None or compare(version, best[1]) > 0:
                best = (tag, version)
        except Exception:
            continue
    if best is not None:
        return best

    described = _git_output("describe", "--tags", "--abbrev=0", "HEAD^")
    if described:
        version = described.lstrip("vV")
        if version[:1].isdigit() and compare(version, current) < 0:
            return described, version
    return None


def _repo_slug() -> str:
    """``owner/repo`` для ссылки на релизные ассеты (из branding или env)."""
    explicit = (os.environ.get("PATCH_REPO") or "").strip()
    if explicit:
        return explicit
    match = re.search(r"github\.com[/:]([^/]+)/([^/#?\s]+)",
                      branding.APP_HOMEPAGE or "")
    if not match:
        return ""
    return f"{match.group(1)}/{match.group(2)}"


def _download_base_index(tag: str) -> dict | None:
    """Скачать ``files.json`` из GitHub-релиза тега (публичный репозиторий).

    Кэш в ``.tmp/patch/<tag>-files.json``: повторная сборка не дёргает сеть,
    а офлайн-сборка может заранее положить файл руками.
    """
    cache = PATCH_CACHE / f"{tag}-files.json"
    if cache.is_file():
        try:
            payload = json.loads(cache.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("files"), dict):
                print(f"✓ базовый files.json из кэша: {cache.relative_to(HERE)}")
                return payload
        except (OSError, json.JSONDecodeError) as exc:
            print(f"· кэш {cache.name} не читается: {exc}")

    repo = _repo_slug()
    if not repo:
        print("⚠ не удалось определить репозиторий GitHub (PATCH_REPO/branding)")
        return None
    url = f"https://github.com/{repo}/releases/download/{tag}/files.json"
    req = urllib.request.Request(
        url, headers={"User-Agent": branding.user_agent()})
    try:
        with urllib.request.urlopen(req, timeout=PATCH_TIMEOUT) as resp:
            raw = resp.read()
    except Exception as exc:          # noqa: BLE001 — сеть не должна ронять сборку
        print(f"⚠ базовый files.json не скачан ({url}): {exc}")
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"⚠ базовый files.json повреждён: {exc}")
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("files"), dict):
        print("⚠ базовый files.json без поля files — патч пропущен")
        return None
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(raw)
    except OSError:
        pass
    print(f"✓ базовый files.json: {tag} ({len(payload['files'])} файлов)")
    return payload


def _load_previous_release() -> tuple[str, str, dict] | None:
    """Версия, тег и индекс предыдущего релиза.

    Переопределения (полезны локально и в тестах):

    * ``PATCH_BASE_FILES`` — путь к готовому ``files.json`` предыдущей версии;
    * ``PATCH_FROM_TAG`` — тег, с которым сравнивать (иначе ищется сам).
    """
    override = (os.environ.get("PATCH_BASE_FILES") or "").strip()
    if override:
        path = Path(override)
        if not path.is_absolute():
            path = HERE / path
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"⚠ PATCH_BASE_FILES не читается ({path}): {exc}")
            return None
        version = str(payload.get("version") or "").strip()
        if not version or not isinstance(payload.get("files"), dict):
            print(f"⚠ PATCH_BASE_FILES без version/files: {path}")
            return None
        tag = (os.environ.get("PATCH_FROM_TAG") or f"v{version}").strip()
        print(f"· база патча задана вручную: {version} ({path})")
        return version, tag, payload

    tag_override = (os.environ.get("PATCH_FROM_TAG") or "").strip()
    if tag_override:
        version = tag_override.lstrip("vV")
        payload = _download_base_index(tag_override)
        if payload is None:
            return None
        version = str(payload.get("version") or version).strip() or version
        return version, tag_override, payload

    found = previous_release_tag()
    if found is None:
        print("⚠ предыдущий релиз не найден — патч пропущен")
        return None
    tag, version = found
    payload = _download_base_index(tag)
    if payload is None:
        return None
    version = str(payload.get("version") or version).strip() or version
    return version, tag, payload


def _index_files(index: dict | None) -> dict:
    """Достать словарь ``path -> {size, sha256}`` из payload'а files.json."""
    if not isinstance(index, dict):
        return {}
    files = index.get("files")
    return dict(files) if isinstance(files, dict) else {}


def _write_zip_entry(zf: zipfile.ZipFile, arcname: str, source: Path | None,
                     data: bytes | None = None) -> None:
    """Детерминированная запись в zip (фиксированная дата, DEFLATE).

    Одинаковые исходники дают одинаковый архив — это упрощает сверку
    хэшей и повторные сборки.
    """
    info = zipfile.ZipInfo(arcname, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 0
    info.external_attr = (0o644 & 0xFFFF) << 16
    if data is not None:
        zf.writestr(info, data)
        return
    if source is None:
        raise ValueError(f"нет источника для {arcname}")
    with open(source, "rb") as src, zf.open(info, "w") as dst:
        shutil.copyfileobj(src, dst, 1 << 20)


def _entry_sig(entry: dict | None) -> tuple:
    """Сравнимый «отпечаток» записи files.json (размер + sha256).

    Сравниваем только эти поля: ``mtime`` (если появится) не должен
    превращать неизменённые файлы в «изменённые» и раздувать патч.
    """
    if not isinstance(entry, dict):
        return (None, "")
    return (entry.get("size"), str(entry.get("sha256") or "").lower())


def build_patch_archive(app_dir: Path, current_index: dict, base_index: dict,
                        out_dir: Path, from_version: str,
                        to_version: str) -> dict:
    """Собрать ``patch-<from>-to-<to>.zip`` и ``patch.json``.

    В архив попадают только новые и изменённые файлы; удалённые
    перечисляются в метаданных. ``files.json`` всегда входит в патч: без
    нового индекса проверка целостности после обновления ругалась бы на
    старые хэши.

    Возвращает словарь релизной информации (он же пишется в
    ``patch.json`` рядом с архивом):

        {"from_version", "to_version", "sha256", "size",
         "files": {path: {size, sha256}}, "removed": [path], "zip": name}
    """
    app_dir = Path(app_dir)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    current = _index_files(current_index)
    base = _index_files(base_index)

    # files.json не входит сам в себя — добавляем его вручную в обе карты,
    # иначе новый индекс не доедет до клиента (а старый не будет удалён).
    index_path = app_dir / "files.json"
    if index_path.is_file():
        current["files.json"] = {
            "size": index_path.stat().st_size,
            "sha256": _sha256(index_path),
        }

    changed = sorted(
        rel for rel, entry in current.items()
        if _entry_sig(base.get(rel)) != _entry_sig(entry)
    )
    removed = sorted(rel for rel in base if rel not in current)

    # Проверяем, что индекс не устарел: файл на диске должен совпадать с
    # записью, иначе патч привезёт клиенту не то, что обещает files.json.
    for rel in changed:
        source = app_dir / Path(*rel.split("/"))
        if not source.is_file():
            raise FileNotFoundError(f"в индексе есть, на диске нет: {rel}")
        entry = current[rel]
        if entry.get("size") != source.stat().st_size \
                or str(entry.get("sha256", "")).lower() != _sha256(source).lower():
            raise ValueError(f"files.json устарел: {rel}")

    zip_name = f"patch-{from_version}-to-{to_version}.zip"
    zip_path = out_dir / zip_name
    meta = {
        "from_version": str(from_version),
        "to_version": str(to_version),
        "zip": zip_name,
        "files": {rel: current[rel] for rel in changed},
        "removed": removed,
    }
    meta_bytes = json.dumps(meta, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":")).encode("utf-8")

    tmp_zip = zip_path.with_name(zip_path.name + ".tmp")
    try:
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED,
                             compresslevel=9) as zf:
            # patch.json первым: helper читает метаданные до распаковки тел.
            _write_zip_entry(zf, "patch.json", None, data=meta_bytes)
            for rel in changed:
                _write_zip_entry(zf, rel, app_dir / Path(*rel.split("/")))
        tmp_zip.replace(zip_path)
    except BaseException:
        try:
            tmp_zip.unlink()
        except OSError:
            pass
        raise

    info = dict(meta)
    info["sha256"] = _sha256(zip_path)
    info["size"] = zip_path.stat().st_size
    patch_json = out_dir / "patch.json"
    tmp_json = patch_json.with_name(patch_json.name + ".tmp")
    try:
        tmp_json.write_text(json.dumps(info, ensure_ascii=False, indent=2),
                            encoding="utf-8")
        tmp_json.replace(patch_json)
    except OSError:
        try:
            tmp_json.unlink()
        except OSError:
            pass
        raise
    return info


def stage_release_files() -> Path | None:
    """Положить текущий ``files.json`` в installer/ — его публикуют ассетом.

    Клиент следующей версии скачает именно этот файл, чтобы построить
    патч относительно текущего релиза. Без ассета следующая дельта просто
    пропустится с предупреждением.
    """
    source = DIST / branding.APP_EXE_NAME / "files.json"
    if not source.is_file():
        print(f"⚠ files.json нет в {source} — ассет релиза не подготовлен")
        return None
    INSTALLER.mkdir(parents=True, exist_ok=True)
    target = INSTALLER / "files.json"
    try:
        shutil.copy2(source, target)
    except OSError as exc:
        print(f"⚠ не удалось скопировать files.json в installer/: {exc}")
        return None
    print(f"✓ files.json для релиза: {target.relative_to(HERE)}")
    return target


def create_release_patch() -> dict | None:
    """Создать патч относительно предыдущего релиза. Не роняет сборку.

    Любая проблема (нет тега, релиз без files.json, сеть, устаревший
    индекс) — предупреждение и возврат None: полноценный установщик
    собирается дальше, а обновление у пользователей идёт полным путём.
    """
    print("\n▶ дельта-обновление: патч относительно предыдущего релиза")
    index_path = DIST / branding.APP_EXE_NAME / "files.json"
    if not index_path.is_file():
        print(f"· нет {index_path.relative_to(HERE)} — патч пропущен")
        return None
    try:
        current = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"⚠ текущий files.json не читается: {exc}")
        return None

    try:
        found = _load_previous_release()
    except Exception as exc:          # noqa: BLE001 — патч не критичен
        print(f"⚠ не удалось определить предыдущий релиз: {exc}")
        return None
    if found is None:
        return None
    from_version, tag, base = found

    if compare(from_version, __version__) >= 0:
        print(f"· предыдущий релиз {from_version} не старше текущего "
              f"{__version__} — патч не нужен")
        return None

    try:
        info = build_patch_archive(
            DIST / branding.APP_EXE_NAME, current, base, INSTALLER,
            from_version, __version__)
    except Exception as exc:          # noqa: BLE001 — сборка продолжается
        print(f"⚠ патч не создан: {exc}")
        return None

    size_mb = info["size"] / (1024 * 1024)
    print(f"✓ патч: installer/{info['zip']} — {size_mb:.1f} МБ "
          f"({len(info['files'])} файлов, {len(info['removed'])} удалено; "
          f"из {tag})")
    print(f"✓ patch.json: sha256={info['sha256'][:12]}…")
    return info


def read_patch_release_info() -> dict | None:
    """Прочитать ``installer/patch.json`` для фрагмента манифеста.

    Возвращает готовый блок ``"patch"`` манифеста или None, если патча
    текущей версии нет.
    """
    path = INSTALLER / "patch.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if str(data.get("to_version") or "") != __version__:
        return None
    zip_name = str(data.get("zip") or
                   f"patch-{data.get('from_version')}-to-{__version__}.zip")
    zip_path = INSTALLER / Path(zip_name).name
    if not zip_path.is_file():
        return None
    home = (branding.APP_HOMEPAGE or "").rstrip("/")
    if not home.startswith("http"):
        home = "https://github.com/USER/REPO"
    return {
        "from_version": str(data.get("from_version") or ""),
        "url": f"{home}/releases/download/v{__version__}/{zip_path.name}",
        "sha256": str(data.get("sha256") or ""),
        "size": int(data.get("size") or 0),
    }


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
    patch_info = read_patch_release_info()
    if patch_info:
        snippet["patch"] = patch_info

    print()
    print("─" * 68)
    print("  📄 Фрагмент для manifest.json — вставьте в GitHub:")
    print("─" * 68)
    print(json.dumps(snippet, ensure_ascii=False, indent=2))
    print("─" * 68)


def final_report(has_installer, has_dsh=False):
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

        # рантайм DSH лежит не в dist, а отдельно — его забирает Inno
        if has_dsh and DSH_RUNTIME.exists():
            dsh_size = sum(f.stat().st_size for f in DSH_RUNTIME.rglob("*")
                           if f.is_file())
            print(f"  DSH-рантайм:       runtime\\dsh ({dsh_size / (1024*1024):.1f} МБ, рядом с exe)")
        elif not has_dsh:
            print("  DSH-рантайм:       нет — установщик без агентского режима")

    if has_installer:
        setup = INSTALLER / f"{branding.APP_EXE_NAME}-Setup-{__version__}.exe"
        if setup.exists():
            print(f"  Установщик:        {setup}")
            print(f"  Размер:            {setup.stat().st_size / (1024*1024):.1f} МБ")
            print()
            print(f"  👉 Отдавайте людям: {setup.name}")
    patch_json = INSTALLER / "patch.json"
    if patch_json.exists():
        try:
            patch = json.loads(patch_json.read_text(encoding="utf-8"))
            print(f"  Патч:              installer/{patch.get('zip')} "
                  f"({patch.get('size', 0) / (1024*1024):.1f} МБ, "
                  f"из {patch.get('from_version')})")
        except (OSError, json.JSONDecodeError):
            pass
    print("═" * 64)


# ---------------------------------------------------------------- main
def main():
    print(f"▶ Сборка {branding.APP_NAME} v{__version__}\n")
    check_dependencies()
    check_spec()
    check_icon()
    print()
    # Рантайм DSH готовим ДО PyInstaller: в exe он не попадает, но установщик
    # должен забрать готовую папку runtime/dsh. Ошибка здесь не критична.
    dsh_ready = prepare_dsh_runtime()
    print()
    clean()
    build_exe()
    cleanup_build_dir()
    # сначала подписываем сам exe (он упаковывается в установщик), затем установщик
    codesign.sign_files([DIST / EXE_NAME], description=branding.APP_NAME)
    # Индекс целостности — после подписи EXE и до Inno: иначе хэш exe устареет
    # от подписи, а файл должен попасть в установщик вместе с остальными.
    if write_files_index() is None:
        print("✗ сборка без files.json не имеет смысла — остановлено")
        sys.exit(1)
    # files.json публикуется ассетом релиза: по нему следующая сборка
    # построит патч, а клиент — сверит целостность после обновления.
    stage_release_files()
    # Патч — до Inno и без права ронять сборку: нет сети/прошлого релиза —
    # просто предупреждение, пользователи обновятся установщиком.
    create_release_patch()
    has_installer = build_installer(dsh_ready)
    if has_installer:
        codesign.sign_files([INSTALLER / f"{branding.APP_EXE_NAME}-Setup-{__version__}.exe"],
                            description=f"{branding.APP_NAME} Setup")
    final_report(has_installer, dsh_ready)
    print_manifest_snippet(has_installer)


if __name__ == "__main__":
    main()