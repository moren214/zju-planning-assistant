#!/usr/bin/env python3
"""Build a clean, zero-private-data release zip archive for sharing."""

from __future__ import annotations

import argparse
import pathlib
import re
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "dist" / "ZJU学习规划看板_开源分享版.zip"

INCLUDE_FILES = [
    "00_请先全部解压再双击启动.txt",
    "启动学习看板.bat",
    "start.sh",
    "server.py",
    "ZJU学习规划看板.html",
    "app.ico",
    "README.md",
    "LICENSE",
    "requirements-optional.txt",
]


def audit_zip(zip_path: pathlib.Path) -> int:
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        for info in infos:
            low = info.filename.lower()
            for blocked in ("/data/", "__pycache__", ".git/", "/tests/", "/dist/"):
                if blocked in low:
                    raise RuntimeError(f"Blocked entry in release zip: {info.filename}")
            if low.endswith((".lnk", ".log")) or "sk-" in low:
                raise RuntimeError(f"Blocked file type/name in release zip: {info.filename}")
            if low.endswith((".html", ".py", ".bat", ".sh", ".md", ".css")):
                text = zf.read(info.filename).decode("utf-8")
                if re.search(r"\bsk-[A-Za-z0-9]{8,}", text):
                    raise RuntimeError(f"Potential API key string detected in {info.filename}")
        return len(infos)


def build_release(output: pathlib.Path, folder_name: str) -> pathlib.Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        output.unlink()

    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in INCLUDE_FILES:
            src = ROOT / rel
            if not src.is_file():
                raise FileNotFoundError(f"Missing release file: {src}")
            zf.write(src, (pathlib.Path(folder_name) / rel).as_posix())

        assets_dir = ROOT / "assets"
        if not assets_dir.is_dir():
            raise FileNotFoundError(f"Missing assets directory: {assets_dir}")
        for asset in sorted(assets_dir.rglob("*")):
            if asset.is_file():
                arc = pathlib.Path(folder_name) / "assets" / asset.relative_to(assets_dir)
                zf.write(asset, arc.as_posix())

    count = audit_zip(output)
    print(f"Built {output} ({output.stat().st_size:,} bytes, {count} files) [audit OK]")
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description="Build clean ZJU Study Planner release zip")
    parser.add_argument("--output", default=str(DEFAULT_OUT), help="Output zip path")
    parser.add_argument("--folder-name", default="ZJU学习规划看板", help="Top-level folder name inside zip")
    args = parser.parse_args()
    build_release(pathlib.Path(args.output), args.folder_name)


if __name__ == "__main__":
    main()
