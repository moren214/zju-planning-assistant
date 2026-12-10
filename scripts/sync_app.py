#!/usr/bin/env python3
"""Safely sync program files from zju-study-planner to a target directory (preserving data/)."""

from __future__ import annotations

import argparse
import hashlib
import pathlib
import shutil

ROOT = pathlib.Path(__file__).resolve().parent.parent

SYNC_FILES = [
    "00_请先全部解压再双击启动.txt",
    "启动学习看板.bat",
    "start.sh",
    "server.py",
    "ZJU学习规划看板.html",
    "app.ico",
    "README.md",
    "CHANGELOG.md",
    "LICENSE",
    "requirements-optional.txt",
    "docs/THEME_GUIDE.md",
]


def _sha256_prefix(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def sync_app(target_dir: pathlib.Path) -> list[str]:
    resolved_root = ROOT.resolve()
    resolved_target = target_dir.resolve()
    if not resolved_target.is_dir():
        raise FileNotFoundError(f"目标目录不存在：{resolved_target}")
    if resolved_target == resolved_root:
        raise ValueError("目标目录不能是当前开源仓库自身。")
    if any(part.lower() == "data" for part in resolved_target.parts):
        raise ValueError("拒绝同步到 data 目录或其子目录。")

    updated: list[str] = []
    for rel in SYNC_FILES:
        src = resolved_root / rel
        if not src.is_file():
            raise FileNotFoundError(f"缺少源文件：{src}")
        dst = resolved_target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        updated.append(rel)

    src_assets = resolved_root / "assets"
    if not src_assets.is_dir():
        raise FileNotFoundError(f"缺少资源目录：{src_assets}")
    for asset in sorted(src_assets.rglob("*")):
        if not asset.is_file():
            continue
        rel_asset = asset.relative_to(resolved_root)
        if any(part == "data" for part in rel_asset.parts):
            continue
        dst = resolved_target / rel_asset
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(asset, dst)
        updated.append(rel_asset.as_posix())

    return updated


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync program files without touching target data/")
    parser.add_argument("--target", required=True, help="Target ZJU Study Planner directory")
    args = parser.parse_args()

    target_path = pathlib.Path(args.target)
    synced = sync_app(target_path)
    print(f"Synced {len(synced)} files -> {target_path.resolve()} (data/ untouched)")
    for key_file in ("server.py", "ZJU学习规划看板.html", "启动学习看板.bat"):
        p = target_path / key_file
        if p.is_file():
            print(f"  {key_file}: sha256={_sha256_prefix(p)}")


if __name__ == "__main__":
    main()
