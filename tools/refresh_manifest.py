"""Обновить manifest.json по готовому установщику и подписать его.

Нужен, когда релиз опубликован, а CI-шаг публикации манифеста не доехал
(например, гонка с push в main). В обычном релизе это делает workflow.

Запуск:
    python tools/refresh_manifest.py --version 1.1.2.0 \
        --installer .tmp/rel1120.exe \
        --asset-name EcoBuroSystem-Setup-1.1.2.0.exe
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
DEFAULT_REPO = "webronin-inc/PhotoEnjoyer"

# Скрипт запускают из корня репозитория и из tools/ — photogrid должен
# импортироваться в обоих случаях.
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def changelog_notes(version: str) -> str:
    try:
        text = (HERE / "CHANGELOG.md").read_text(encoding="utf-8")
    except FileNotFoundError:
        return "Обновление"
    match = re.search(
        rf"^##\s*{re.escape(version)}\b[^\n]*\n(.*?)(?=\n##\s|\Z)",
        text, re.DOTALL | re.MULTILINE,
    )
    return match.group(1).strip() if match else "Обновление"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", required=True)
    parser.add_argument("--installer", required=True)
    parser.add_argument("--asset-name", default="")
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--tag", default="")
    args = parser.parse_args()

    installer = Path(args.installer)
    if not installer.is_file():
        print(f"нет файла установщика: {installer}", file=sys.stderr)
        return 1

    version = args.version.lstrip("v")
    tag = args.tag or f"v{version}"
    asset = args.asset_name or installer.name
    path = HERE / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["version"] = version
    data["release_date"] = date.today().isoformat()
    data["download_url"] = (
        f"https://github.com/{args.repo}/releases/download/{tag}/{asset}")
    data["sha256"] = hashlib.sha256(installer.read_bytes()).hexdigest()
    data["notes"] = changelog_notes(version)
    data.pop("signature", None)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"manifest: {version} -> {data['download_url']}")
    print(f"sha256: {data['sha256']}")

    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    result = subprocess.run(
        [sys.executable, str(HERE / "tools" / "sign_manifest.py"), str(path)],
        cwd=str(HERE), capture_output=True, text=True, env=env,
    )
    print((result.stdout or result.stderr).strip())
    if result.returncode != 0:
        print("не удалось подписать манифест", file=sys.stderr)
        return result.returncode

    from photogrid import updater  # noqa: WPS433 - проверка после записи
    signed = json.loads(path.read_text(encoding="utf-8"))
    print("signature valid:", updater.verify_manifest_signature(signed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

