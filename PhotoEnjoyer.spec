# -*- mode: python ; coding: utf-8 -*-
import sys
from pathlib import Path

HERE = Path(SPECPATH).resolve()
sys.path.insert(0, str(HERE))

import photogrid               # noqa: F401
import photogrid.app           # noqa: F401

from photogrid import branding
from PyInstaller.utils.hooks import collect_all, collect_submodules

# ---- нативный рантайм DeepSeek Harness ----
# runtime/dsh (~157 МБ: Python-SDK + Node SEA exe) НЕ вшивается в onedir.
# Его готовит tools/prepare_dsh_runtime.py, а installer.iss кладёт папку
# рядом с exe как runtime\dsh. Не добавляйте её в datas/binaries: PyInstaller
# начнёт анализировать 143-МБ exe и раздувать _internal. См. docs/DSH-RUNTIME.md.

# ---- tkinterdnd2 ----
dnd_datas, dnd_bins, dnd_hidden = collect_all("tkinterdnd2")

# ---- python-docx (генератор КП и договоров) ----
# Без него разделы «КП» и «Договор» падают с «No module named docx», поэтому
# отсутствие пакета — ошибка сборки, а не тихое предупреждение.
import importlib.util
if importlib.util.find_spec("docx") is None:
    raise SystemExit(
        "[spec] ✗ python-docx не установлен: соберите окружение по requirements.txt "
        "(pip install -r requirements.txt). Иначе КП и Договор не заработают.")
docx_datas, docx_bins, docx_hidden = collect_all("docx")
print(f"[spec] ✓ python-docx: {len(docx_datas)} файлов, {len(docx_hidden)} скрытых импортов")

# ---- pypdf (склейка КП/договора с приложениями) ----
# Приложения к PDF собираются pypdf, поэтому пакет должен попасть в сборку
# целиком: у него есть подмодули, которые PyInstaller не видит по импортам.
if importlib.util.find_spec("pypdf") is None:
    raise SystemExit(
        "[spec] ✗ pypdf не установлен: соберите окружение по requirements.txt "
        "(pip install -r requirements.txt). Иначе PDF с приложениями не соберётся.")
pypdf_hidden = collect_submodules("pypdf")
print(f"[spec] ✓ pypdf: {len(pypdf_hidden)} скрытых импортов")

# ---- данные генератора документов (firms.json, experts.json, превью, логотипы) ----
documents_datas = []
documents_data_dir = HERE / "photogrid" / "documents" / "data"
if documents_data_dir.exists():
    for item in documents_data_dir.rglob("*"):
        if item.is_file():
            rel_parent = item.parent.relative_to(documents_data_dir)
            dest = Path("photogrid") / "documents" / "data" / rel_parent
            documents_datas.append((str(item), str(dest)))
    print(f"[spec] ✓ documents data: {len(documents_datas)} файлов")
else:
    print(f"[spec] ⚠ нет данных документов: {documents_data_dir}")

# ---- дополнительные ресурсы ----
extra_datas = []

# Патч профиля DSH с персоной ассистента Eco Buro System. Движок ищет его
# как ``photogrid/dsh/ecoburo.yml`` (в сборке — ``_internal/photogrid/dsh``)
# и передаёт рантайму аргументом ``--patch``. Без файла агент останется
# «кодинг-агентом» из профиля sdk, поэтому отсутствие — предупреждение
# сборки, а движок в этом случае просто запустится без своей персоны.
dsh_patch = HERE / "photogrid" / "dsh" / "ecoburo.yml"
if dsh_patch.exists():
    extra_datas.append((str(dsh_patch), "photogrid/dsh"))
    print(f"[spec] ✓ патч персоны DSH вшит: {dsh_patch.name}")
else:
    print(f"[spec] ⚠ нет патча персоны DSH: {dsh_patch}")

# Фирменная марка (логотип в интерфейсе) и иконка приложения: без них icons.py
# рисует запасной вариант, поэтому вшиваем оба PNG.
for _name in ("brand_mark.png", "brand_logo.png"):
    _p = HERE / "photogrid" / _name
    if _p.exists():
        extra_datas.append((str(_p), "photogrid"))
        print(f"[spec] ✓ {_name} вшит")
    else:
        print(f"[spec] ⚠ нет {_name}: {_p}")

# Публичный ключ Ed25519
key_path = HERE / "photogrid" / "public_key.pem"
if key_path.exists():
    extra_datas.append((str(key_path), "photogrid"))
    print(f"[spec] ✓ public_key.pem вшит")
else:
    print(f"[spec] ⚠ public_key.pem не найден: {key_path}")

# список изменений нужен окну «О программе» (блок «Что нового»)
changelog_path = HERE / "CHANGELOG.md"
if changelog_path.exists():
    extra_datas.append((str(changelog_path), "."))

# открытый ключ сервера лицензий (если уже настроен) — проверка токенов без сети
pub_path = HERE / "photogrid" / "license_pub.pem"
if pub_path.exists():
    extra_datas.append((str(pub_path), "photogrid"))
    print("[spec] ✓ license_pub.pem вшит")

# Иконка окна
icon_path = HERE / "photogrid" / "icon.ico"
if icon_path.exists():
    extra_datas.append((str(icon_path), "photogrid"))
    print(f"[spec] ✓ icon.ico вшит")
else:
    print(f"[spec] ⚠ icon.ico не найден: {icon_path}")

# ---- весь пакет photogrid целиком ----
photogrid_submodules = collect_submodules("photogrid")
print(f"[spec] photogrid submodules: {len(photogrid_submodules)}")

a = Analysis(
    ["sikisiki.py"],
    pathex=[str(HERE)],
    binaries=dnd_bins + docx_bins,
    datas=dnd_datas + docx_datas + documents_datas + extra_datas,
    hiddenimports=dnd_hidden + docx_hidden + pypdf_hidden + photogrid_submodules + [
        "win32clipboard",
        "win32con",
        "win32api",
        "win32com",
        "win32com.client",
        "pythoncom",
        # Рантайм DeepSeek Harness лежит рядом с exe и импортируется в рантайме;
        # PyInstaller не видит его зависимостей, поэтому stdlib-модули, которые
        # тянет pydantic (zoneinfo), перечисляем явно. Без них агент в
        # установленной копии падал с «No module named 'zoneinfo'».
        "zoneinfo",
        "_zoneinfo",
        "tzdata",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

# ВАЖНО для onedir: exclude_binaries=True
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=branding.APP_EXE_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(HERE / branding.APP_ICON)
        if (HERE / branding.APP_ICON).exists() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name=branding.APP_EXE_NAME,
)