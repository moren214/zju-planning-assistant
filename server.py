#!/usr/bin/env python3
"""Lightweight local server for the ZJU Freshman Study Planner & AI Exam Room.

Python standard library. PyMuPDF is optional for PDF page references.
Provides:
  - Static serving for ZJU学习规划看板.html and uploaded PDF/image files
  - Local persistence for papers, AI config, and mistake book under ./data/
  - Isolated local Python code execution for Python mock exam questions
  - OpenAI-compatible proxy for AI exam generation & multimodal step grading
"""

from __future__ import annotations

import argparse
import ast
from email.utils import parsedate_to_datetime
import base64
import hashlib
import importlib.util
import io
import html as html_mod
import json
import math
import mimetypes
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
import zipfile
from collections import OrderedDict
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from datetime import date, timedelta

_PYMUPDF_UNLOADED = object()
_PYMUPDF_MOD: Any = _PYMUPDF_UNLOADED
_PYMUPDF_LOCK = threading.Lock()
_PYMUPDF_AVAILABLE: bool | None = None


def has_pymupdf() -> bool:
    """Check PyMuPDF availability via find_spec without paying import cost at startup."""
    global _PYMUPDF_AVAILABLE
    if _PYMUPDF_AVAILABLE is not None:
        return _PYMUPDF_AVAILABLE
    with _PYMUPDF_LOCK:
        if _PYMUPDF_AVAILABLE is None:
            if _PYMUPDF_MOD is not _PYMUPDF_UNLOADED:
                _PYMUPDF_AVAILABLE = _PYMUPDF_MOD is not None
            else:
                _PYMUPDF_AVAILABLE = importlib.util.find_spec("pymupdf") is not None
    return _PYMUPDF_AVAILABLE


def get_pymupdf() -> Any:
    """Lazily import pymupdf only when PDF rendering/inspection is actually needed."""
    global _PYMUPDF_MOD, _PYMUPDF_AVAILABLE
    if _PYMUPDF_MOD is not _PYMUPDF_UNLOADED:
        return _PYMUPDF_MOD
    with _PYMUPDF_LOCK:
        if _PYMUPDF_MOD is _PYMUPDF_UNLOADED:
            try:
                import pymupdf as _mod
                _PYMUPDF_MOD = _mod
                _PYMUPDF_AVAILABLE = True
            except ImportError:
                _PYMUPDF_MOD = None
                _PYMUPDF_AVAILABLE = False
    return _PYMUPDF_MOD

BASE_DIR = Path(__file__).resolve().parent
HTML_PATH = BASE_DIR / "ZJU学习规划看板.html"


def resolve_html_path() -> Path | None:
    if HTML_PATH.is_file():
        return HTML_PATH
    candidates = sorted(p for p in BASE_DIR.glob("*.html") if p.is_file())
    for p in candidates:
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
            if 'id="tab-weekly"' in text or 'id="examPaperList"' in text or "STORAGE_KEY" in text:
                return p
        except OSError:
            continue
    if candidates:
        return max(candidates, key=lambda p: p.stat().st_size)
    return None


def resolve_ico_path() -> Path | None:
    preferred = BASE_DIR / "app.ico"
    if preferred.is_file():
        return preferred
    for p in sorted(BASE_DIR.glob("*.ico")):
        if p.is_file():
            return p
    return None
DATA_DIR = Path(os.environ.get("ZJU_DATA_DIR") or (BASE_DIR / "data"))
PAPERS_DIR = DATA_DIR / "papers"
FILES_DIR = DATA_DIR / "files"
THEMES_DIR = DATA_DIR / "themes"
THEME_COLORS_DIR = THEMES_DIR / "colors"
THEME_LAYOUTS_DIR = THEMES_DIR / "layouts"
CONFIG_PATH = DATA_DIR / "ai_config.json"
MISTAKES_PATH = DATA_DIR / "mistakes.json"
STATE_PATH = DATA_DIR / "planner_state.json"
DRAFTS_PATH = DATA_DIR / "drafts.json"
ATTEMPTS_PATH = DATA_DIR / "attempts.json"
SNAP_HISTORY_PATH = DATA_DIR / "snap_history.json"
AUTO_BACKUPS_DIR = DATA_DIR / "auto_backups"
APP_VERSION = "1.3.4"
GITHUB_REPO = "moren214/zju-planning-assistant"
MAX_SNAP_HISTORY = 20
MAX_UPDATE_ZIP_BYTES = 20 * 1024 * 1024
MAX_THEME_CSS_BYTES = 128 * 1024
THEME_KINDS = ("colors", "layouts")
THEME_WIN_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


_STD_LOG_FILE: Any = None
_STD_LOG_STREAMS: list[str] = []


def ensure_std_streams() -> None:
    """Redirect None stdio streams when running under pythonw.exe on Windows."""
    global _STD_LOG_FILE
    if sys.stdout is None or sys.stderr is None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if _STD_LOG_FILE is None or getattr(_STD_LOG_FILE, "closed", False):
            _STD_LOG_FILE = (DATA_DIR / "server.log").open("a", encoding="utf-8", errors="replace", buffering=1)
        if sys.stdout is None:
            sys.stdout = _STD_LOG_FILE
            if "stdout" not in _STD_LOG_STREAMS:
                _STD_LOG_STREAMS.append("stdout")
        if sys.stderr is None:
            sys.stderr = _STD_LOG_FILE
            if "stderr" not in _STD_LOG_STREAMS:
                _STD_LOG_STREAMS.append("stderr")


def release_std_log() -> None:
    """Temporarily close server.log handle so DATA_DIR can be renamed during Windows backup restore."""
    global _STD_LOG_FILE
    if not _STD_LOG_STREAMS and _STD_LOG_FILE is None:
        return
    for name in _STD_LOG_STREAMS:
        try:
            setattr(sys, name, io.StringIO())
        except Exception:
            pass
    if _STD_LOG_FILE is not None:
        try:
            _STD_LOG_FILE.flush()
        except Exception:
            pass
        try:
            _STD_LOG_FILE.close()
        except Exception:
            pass
        _STD_LOG_FILE = None


def reopen_std_log() -> None:
    """Reopen server.log for any streams originally redirected by ensure_std_streams."""
    global _STD_LOG_FILE
    if not _STD_LOG_STREAMS:
        return
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _STD_LOG_FILE = (DATA_DIR / "server.log").open("a", encoding="utf-8", errors="replace", buffering=1)
        for name in _STD_LOG_STREAMS:
            setattr(sys, name, _STD_LOG_FILE)
    except Exception:
        pass

MAX_BODY_BYTES = 35 * 1024 * 1024  # 35 MB for PDF / multi-photo uploads
MAX_BACKUP_BYTES = 128 * 1024 * 1024
BACKUP_FORMAT = "zju-study-backup"
BACKUP_ARCHIVE_FORMAT = "zju-study-archive"
MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
DEFAULT_TERM_ID = "2026-autumn"
RECORD_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
ATTACHMENT_NAME = re.compile(r"[0-9a-f]{16,64}\.(?:pdf|png|jpe?g|webp|gif)")
SESSION_TOKEN = secrets.token_urlsafe(24)

DATA_LOCK = threading.Lock()
PAPER_GENERATION_JOBS: dict[str, tuple[str, float]] = {}
ACTIVE_SERVER: ThreadingHTTPServer | None = None


def maybe_auto_backup() -> Path | None:
    """Create a rolling lightweight JSON snapshot at most once every 3 days."""
    force = os.environ.get("ZJU_FORCE_AUTO_BACKUP") == "1"
    AUTO_BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    existing = sorted(AUTO_BACKUPS_DIR.glob("snapshot_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not force and existing:
        try:
            if time.time() - existing[0].stat().st_mtime < 3 * 86400:
                return None
        except OSError:
            pass
    papers = list_papers()
    mistakes = read_json_file(MISTAKES_PATH, [])
    state = read_json_file(STATE_PATH, None)
    if not force and not papers and not mistakes and not state:
        return None
    attempts = {k: summarize_attempt(v) for k, v in read_attempts().items()}
    snap = {
        "format": BACKUP_FORMAT,
        "kind": "auto_snapshot",
        "createdAt": int(time.time() * 1000),
        "state": state,
        "mistakes": mistakes,
        "papers": papers,
        "attempts": attempts,
    }
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out_path = AUTO_BACKUPS_DIR / f"snapshot_{stamp}_{uuid.uuid4().hex[:4]}.json"
    write_json_file(out_path, snap)
    all_snaps = sorted(AUTO_BACKUPS_DIR.glob("snapshot_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in all_snaps[5:]:
        old.unlink(missing_ok=True)
    return out_path


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PAPERS_DIR.mkdir(parents=True, exist_ok=True)
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    THEME_COLORS_DIR.mkdir(parents=True, exist_ok=True)
    THEME_LAYOUTS_DIR.mkdir(parents=True, exist_ok=True)
    if not MISTAKES_PATH.exists():
        MISTAKES_PATH.write_text("[]", encoding="utf-8")
    if not DRAFTS_PATH.exists():
        DRAFTS_PATH.write_text("{}", encoding="utf-8")
    recover_result_transaction()
    migrate_completed_drafts()
    attempts = read_attempts()
    unfinished = [attempt for attempt in attempts.values() if attempt.get("gradeState") == "grading"]
    if unfinished:
        for attempt in unfinished:
            attempt.update(gradeState="failed", gradeError="本机服务已重启。作答已保存，可重新批改。")
        write_json_file(ATTEMPTS_PATH, attempts)


def read_json_file(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        try:
            backup = path.with_name(f"{path.name}.corrupt.{int(time.time())}")
            shutil.copy2(path, backup)
        except Exception:
            pass
        return default


def read_json_file_strict(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        try:
            backup = path.with_name(f"{path.name}.corrupt.{int(time.time())}")
            shutil.copy2(path, backup)
        except Exception:
            pass
        raise ValueError(f"索引文件 {path.name} 读取失败，已中止操作以保护附件数据。") from exc


def write_json_file(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return key[:4] + "*" * (len(key) - 8) + key[-4:]


def get_ai_config() -> dict[str, Any]:
    cfg = read_json_file(CONFIG_PATH, {})
    if not isinstance(cfg, dict):
        cfg = {}
    cached = cfg.get("cachedModels")
    if not isinstance(cached, list):
        cached = []
    vcached = cfg.get("visionCachedModels")
    if not isinstance(vcached, list):
        vcached = []
    return {
        "baseUrl": str(cfg.get("baseUrl", "")).strip(),
        "apiKey": str(cfg.get("apiKey", "")).strip(),
        "textModel": str(cfg.get("textModel", "")).strip(),
        "visionModel": str(cfg.get("visionModel", "")).strip(),
        "visionBaseUrl": str(cfg.get("visionBaseUrl", "")).strip(),
        "visionApiKey": str(cfg.get("visionApiKey", "")).strip(),
        "cachedModels": [str(m).strip() for m in cached if str(m).strip()],
        "visionCachedModels": [str(m).strip() for m in vcached if str(m).strip()],
        "textTested": bool(cfg.get("textTested")),
        "visionTested": bool(cfg.get("visionTested")),
    }


def effective_vision_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    vbase = str(cfg.get("visionBaseUrl") or "").strip()
    if vbase:
        return {
            **cfg,
            "baseUrl": vbase,
            "apiKey": str(cfg.get("visionApiKey") or "").strip(),
        }
    return cfg


def instance_id() -> str:
    return hashlib.sha256(os.path.normcase(str(BASE_DIR)).encode()).hexdigest()[:16]


def _compute_server_fingerprint() -> str:
    try:
        return hashlib.sha256(Path(__file__).resolve().read_bytes()).hexdigest()[:16]
    except OSError:
        return ""


SERVER_FINGERPRINT = _compute_server_fingerprint()
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_UPDATE_WHITELIST_FILES = {
    "00_请先全部解压再双击启动.txt",
    "启动学习看板.bat",
    "start.sh",
    "server.py",
    "app.ico",
    "README.md",
    "LICENSE",
    "CHANGELOG.md",
    "requirements-optional.txt",
}


def _parse_semver(tag: str) -> tuple[int, ...]:
    core = str(tag or "").strip().lstrip("vV").split("-", 1)[0]
    nums: list[int] = []
    for part in core.split(".")[:4]:
        m = re.match(r"(\d+)", part.strip())
        if not m:
            break
        nums.append(int(m.group(1)))
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def check_github_update(timeout: float = 8.0) -> dict[str, Any]:
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    repo_releases_url = f"https://github.com/{GITHUB_REPO}/releases"
    req = urllib.request.Request(
        api_url,
        headers={
            "User-Agent": f"ZJU-Study-Planner/{APP_VERSION}",
            "Accept": "application/vnd.github+json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            rel = json.loads(resp.read(512 * 1024).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        code = exc.code
        headers = exc.headers
        try:
            exc.read(4096)
        except Exception:
            pass
        finally:
            try:
                exc.close()
            except Exception:
                pass
        if code == 404:
            return {
                "ok": True,
                "currentVersion": APP_VERSION,
                "latestVersion": "",
                "hasUpdate": False,
                "noRelease": True,
                "releaseUrl": repo_releases_url,
                "message": "GitHub 仓库暂未发布正式 Release。",
            }
        if code in (403, 429):
            mins = 0
            try:
                reset_raw = str(headers.get("X-RateLimit-Reset") or "").strip() if headers else ""
                if reset_raw.isdigit():
                    diff = int(reset_raw) - time.time()
                    if diff > 0:
                        mins = max(1, min(60, math.ceil(diff / 60)))
            except Exception:
                mins = 0
            wait_hint = f"（约 {mins} 分钟后可重试）" if mins > 0 else "（可稍后重试）"
            return {
                "ok": True,
                "currentVersion": APP_VERSION,
                "latestVersion": "",
                "hasUpdate": False,
                "noRelease": False,
                "rateLimited": True,
                "retryAfterMinutes": mins,
                "releaseUrl": repo_releases_url,
                "message": f"当前网络出口访问 GitHub 匿名接口已达限流上限{wait_hint}，可直接打开 GitHub Releases 页面查看最新版本并下载安装包。",
            }
        return {
            "ok": True,
            "currentVersion": APP_VERSION,
            "latestVersion": "",
            "hasUpdate": False,
            "noRelease": False,
            "checkFailed": True,
            "releaseUrl": repo_releases_url,
            "message": f"GitHub 暂时返回 HTTP {code}，可稍后重试或直接前往 Releases 页面查看。",
        }
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None) or str(exc) or "网络或响应格式异常"
        return {
            "ok": True,
            "currentVersion": APP_VERSION,
            "latestVersion": "",
            "hasUpdate": False,
            "noRelease": False,
            "networkError": True,
            "releaseUrl": repo_releases_url,
            "message": f"暂时无法直连 GitHub（{reason}），可稍后重试或手动打开 Releases 页面查看。",
        }

    tag = str(rel.get("tag_name") or "").strip()
    latest_ver = tag.lstrip("vV")
    assets = rel.get("assets") if isinstance(rel.get("assets"), list) else []
    zip_asset = next(
        (a for a in assets if isinstance(a, dict) and str(a.get("name") or "").lower().endswith(".zip")),
        None,
    )
    has_update = bool(latest_ver) and _parse_semver(latest_ver) > _parse_semver(APP_VERSION)
    return {
        "ok": True,
        "currentVersion": APP_VERSION,
        "latestVersion": latest_ver,
        "tagName": tag,
        "hasUpdate": has_update,
        "noRelease": False,
        "releaseUrl": str(rel.get("html_url") or repo_releases_url),
        "publishedAt": str(rel.get("published_at") or ""),
        "notes": str(rel.get("body") or "").strip()[:1500],
        "zipName": str(zip_asset.get("name") or "") if zip_asset else "",
        "zipDownloadUrl": str(zip_asset.get("browser_download_url") or "") if zip_asset else "",
    }


def _strip_single_zip_prefix(names: list[str]) -> str:
    clean = [n for n in names if n and not n.endswith("/")]
    if not clean:
        return ""
    first_parts = [n.split("/", 1)[0] for n in clean]
    if len(set(first_parts)) == 1 and "/" in clean[0]:
        candidate = first_parts[0]
        if candidate.lower() != "data" and all(n.startswith(candidate + "/") for n in clean):
            return candidate + "/"
    return ""


def _allowed_update_rel(rel: str) -> bool:
    if not rel or rel.endswith("/") or rel.startswith("/"):
        return False
    parts = [p for p in rel.split("/") if p]
    if not parts or any(p in ("..", ".") for p in parts):
        return False
    low_first = parts[0].lower()
    if low_first in ("data", ".git", "__pycache__", "tests", "dist", "build"):
        return False
    if "\\" in rel:
        return False
    if len(parts) == 1:
        return parts[0] in _UPDATE_WHITELIST_FILES or parts[0].lower().endswith(".html")
    return parts[0] in ("assets", "docs")


def apply_update_zip(archive: zipfile.ZipFile) -> int:
    infos = archive.infolist()
    if not infos:
        raise ValueError("压缩包为空。")
    total_size = 0
    raw_names: list[str] = []
    for info in infos:
        if "\\" in info.filename or info.filename.startswith("/"):
            raise ValueError(f"压缩包包含非法路径：{info.filename}")
        parts = [p for p in info.filename.split("/") if p]
        if ".." in parts:
            raise ValueError(f"压缩包包含不安全路径：{info.filename}")
        total_size += max(0, int(info.file_size))
        if total_size > 128 * 1024 * 1024:
            raise ValueError("压缩包解压后体积异常过大。")
        raw_names.append(info.filename)

    prefix = _strip_single_zip_prefix(raw_names)
    staged_files: list[tuple[str, bytes]] = []
    for info in infos:
        if info.is_dir():
            continue
        rel = info.filename[len(prefix):] if prefix and info.filename.startswith(prefix) else info.filename
        if not _allowed_update_rel(rel):
            continue
        staged_files.append((rel, archive.read(info.filename)))

    by_rel = {rel: raw for rel, raw in staged_files}
    if "server.py" not in by_rel:
        raise ValueError("压缩包中缺少 server.py，请确认选择了正确的发布版 .zip。")
    if not any("/" not in rel and rel.lower().endswith(".html") for rel in by_rel):
        raise ValueError("压缩包中缺少看板 HTML 文件。")
    try:
        ast.parse(by_rel["server.py"].decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"新版 server.py 语法校验失败，已取消更新：{exc}") from exc

    base_resolved = BASE_DIR.resolve()
    for rel, raw in staged_files:
        target = (base_resolved / rel).resolve()
        if not target.is_relative_to(base_resolved):
            raise ValueError(f"目标路径越界：{rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False, prefix=".upd-") as tmp:
                tmp.write(raw)
                tmp_path = Path(tmp.name)
            tmp_path.replace(target)
        except Exception:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise
        if os.name != "nt":
            try:
                os.chmod(target, 0o755 if rel == "start.sh" else 0o644)
            except OSError:
                pass
    return len(staged_files)


def normalize_snap_history_entry(body: dict[str, Any], existing_created_at: int | None = None) -> dict[str, Any]:
    raw_id = str(body.get("id") or "").strip()
    hid = raw_id if RECORD_ID.fullmatch(raw_id) else f"snap_{uuid.uuid4().hex[:10]}"
    now_ms = int(time.time() * 1000)
    created_at = int(existing_created_at or body.get("createdAt") or now_ms)
    ans_imgs = _save_image_list(body.get("answerImages"))[:30]
    q_imgs = _save_image_list(body.get("questionImages"))[:30]
    ref_imgs = _save_image_list(body.get("refAnswerImages"))[:30]
    raw_items = body.get("items") if isinstance(body.get("items"), list) else []
    items = [it for it in raw_items[:60] if isinstance(it, dict)]
    raw_results = body.get("results") if isinstance(body.get("results"), dict) else {}
    results = {str(k)[:40]: v for k, v in raw_results.items() if isinstance(v, dict)}
    raw_imported = body.get("importedIds") if isinstance(body.get("importedIds"), list) else []
    imported_ids = [str(x)[:40] for x in raw_imported[:80] if str(x)]
    return {
        "id": hid,
        "createdAt": created_at,
        "updatedAt": now_ms,
        "subject": str(body.get("subject") or "").strip()[:80],
        "note": str(body.get("note") or "").strip()[:120],
        "summaryHint": str(body.get("summaryHint") or "").strip()[:240],
        "answerImages": ans_imgs,
        "questionImages": q_imgs,
        "refAnswerImages": ref_imgs,
        "items": items,
        "results": results,
        "importedIds": imported_ids,
        "loggedScoreId": str(body.get("loggedScoreId") or "").strip()[:60],
    }


_FORBIDDEN_THEME_CSS_RE = re.compile(
    r"<\s*script|</\s*style|javascript\s*:|expression\s*\(|@import\s+(?:url\s*\(\s*)?['\"]?\s*(?:https?:)?//",
    flags=re.IGNORECASE,
)
_HEX_SWATCH_RE = re.compile(r"#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b")


def theme_dir_for(kind: str) -> Path:
    if kind == "colors":
        return THEME_COLORS_DIR
    if kind == "layouts":
        return THEME_LAYOUTS_DIR
    raise ValueError("不支持的主题分类，仅支持 colors 或 layouts。")


def validate_theme_filename(raw_name: str) -> str:
    name = str(raw_name or "").strip()
    if not name or "/" in name or "\\" in name or ".." in name or name.startswith("."):
        raise ValueError("主题文件名不合法。")
    if len(name) > 80:
        raise ValueError("主题文件名过长（最多 80 个字符）。")
    if any(ord(ch) < 32 or ch in '<>:"|?*' for ch in name):
        raise ValueError("主题文件名包含非法字符。")
    if not name.lower().endswith(".css"):
        raise ValueError("仅支持 .css 主题文件。")
    stem = Path(name).stem.strip()
    if not stem or stem.lower() in THEME_WIN_RESERVED:
        raise ValueError("主题文件名不能为空或系统保留名称。")
    return f"{stem}.css"


def validate_theme_css(raw_text: str) -> str:
    if not isinstance(raw_text, str):
        raise ValueError("主题 CSS 内容必须是文本。")
    text = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        raise ValueError("主题 CSS 内容不能为空。")
    raw_bytes = text.encode("utf-8")
    if len(raw_bytes) > MAX_THEME_CSS_BYTES:
        raise ValueError("主题 CSS 超过 128 KB 体积上限。")
    if _FORBIDDEN_THEME_CSS_RE.search(text):
        raise ValueError("主题文件仅允许纯 CSS，禁止包含 script、表达式或远程 @import。")
    return text


def parse_theme_meta(
    css_text: str, filename: str, kind: str, size: int = 0, mtime: float = 0.0
) -> dict[str, Any]:
    head_text = "\n".join(css_text.splitlines()[:50])
    meta_vals: dict[str, str] = {}
    for comment_match in re.finditer(r"/\*([\s\S]*?)\*/", head_text):
        for raw_line in comment_match.group(1).splitlines():
            line = re.sub(r"^\s*\*+\s?", "", raw_line).strip()
            m = re.match(r"@(name|desc|author|base|swatches)\b[:\s]*(.+)$", line, flags=re.IGNORECASE)
            if m:
                key = m.group(1).lower()
                val = m.group(2).strip()
                if key not in meta_vals and val:
                    meta_vals[key] = val
    name = (meta_vals.get("name") or Path(filename).stem).strip()[:40] or Path(filename).stem
    desc = meta_vals.get("desc", "").strip()[:100]
    author = meta_vals.get("author", "").strip()[:40]
    base = "dark" if meta_vals.get("base", "").strip().lower() == "dark" else "light"
    swatches = [s.lower() for s in _HEX_SWATCH_RE.findall(meta_vals.get("swatches", ""))[:4]]
    return {
        "id": f"custom:{kind}:{filename}",
        "kind": kind,
        "filename": filename,
        "name": name,
        "desc": desc,
        "author": author,
        "base": base,
        "swatches": swatches,
        "size": int(size),
        "mtime": int(mtime * 1000),
    }


def list_custom_themes() -> dict[str, Any]:
    result: dict[str, list[dict[str, Any]]] = {"colors": [], "layouts": []}
    for kind in THEME_KINDS:
        tdir = theme_dir_for(kind)
        tdir.mkdir(parents=True, exist_ok=True)
        rows: list[dict[str, Any]] = []
        for entry in sorted(tdir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_file():
                continue
            try:
                clean_name = validate_theme_filename(entry.name)
                if clean_name != entry.name:
                    continue
                stat = entry.stat()
                if stat.st_size <= 0 or stat.st_size > MAX_THEME_CSS_BYTES:
                    continue
                css_text = entry.read_text(encoding="utf-8")
                validate_theme_css(css_text)
                rows.append(parse_theme_meta(css_text, clean_name, kind, size=stat.st_size, mtime=stat.st_mtime))
            except Exception:
                continue
        result[kind] = rows
    return {"ok": True, "colors": result["colors"], "layouts": result["layouts"], "dir": str(THEMES_DIR)}


def read_custom_theme_css(kind: str, filename: str) -> tuple[str, Path]:
    tdir = theme_dir_for(kind).resolve()
    clean_name = validate_theme_filename(filename)
    target = (tdir / clean_name).resolve()
    if target.parent != tdir:
        raise ValueError("主题文件路径越界。")
    if not target.is_file():
        raise FileNotFoundError(f"找不到主题文件：{clean_name}")
    css_text = validate_theme_css(target.read_text(encoding="utf-8"))
    return css_text, target


def save_custom_theme_css(kind: str, filename: str, css_text: str) -> dict[str, Any]:
    tdir = theme_dir_for(kind)
    tdir.mkdir(parents=True, exist_ok=True)
    clean_name = validate_theme_filename(filename)
    clean_css = validate_theme_css(css_text)
    target = (tdir.resolve() / clean_name)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=tdir, delete=False, prefix=".theme-", suffix=".tmp"
        ) as tmp:
            tmp.write(clean_css.encode("utf-8"))
            tmp_path = Path(tmp.name)
        tmp_path.replace(target)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    stat = target.stat()
    return parse_theme_meta(clean_css, clean_name, kind, size=stat.st_size, mtime=stat.st_mtime)


def delete_custom_theme_css(kind: str, filename: str) -> bool:
    tdir = theme_dir_for(kind).resolve()
    clean_name = validate_theme_filename(filename)
    target = (tdir / clean_name).resolve()
    if target.parent != tdir:
        raise ValueError("主题文件路径越界。")
    if not target.is_file():
        return False
    target.unlink()
    return True


ALLOWED_MAGIC_EXTS = {
    ".pdf": ("application/pdf", lambda b: b.startswith(b"%PDF-")),
    ".png": ("image/png", lambda b: b.startswith(b"\x89PNG\r\n\x1a\n")),
    ".jpg": ("image/jpeg", lambda b: b.startswith(b"\xff\xd8\xff")),
    ".jpeg": ("image/jpeg", lambda b: b.startswith(b"\xff\xd8\xff")),
    ".webp": ("image/webp", lambda b: len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP"),
    ".gif": ("image/gif", lambda b: b.startswith((b"GIF87a", b"GIF89a"))),
}


def detect_magic_type(raw_bytes: bytes) -> tuple[str, str] | None:
    for ext in (".pdf", ".png", ".jpg", ".webp", ".gif"):
        mime, checker = ALLOWED_MAGIC_EXTS[ext]
        if checker(raw_bytes):
            return ext, mime
    return None


def save_data_url_to_file(
    data_url: str, orig_name: str = "", allow_pdf: bool = True, reuse: bool = False
) -> tuple[str, str]:
    """Decode a base64 data URL, verify magic bytes, and save safely into FILES_DIR."""
    m = re.match(r"^data:([^;]+);base64,(.+)$", data_url, flags=re.DOTALL)
    if not m:
        raise ValueError("Invalid data URL format")
    raw_bytes = base64.b64decode(m.group(2), validate=True)
    detected = detect_magic_type(raw_bytes)
    if not detected or (not allow_pdf and detected[0] == ".pdf"):
        msg = "仅支持上传有效的 PDF 或常见图片文件（PNG/JPG/WEBP/GIF）" if allow_pdf else "仅支持上传有效图片文件（PNG/JPG/WEBP/GIF）"
        raise ValueError(msg)
    det_ext, det_mime = detected

    req_ext = Path(orig_name).suffix.lower() if orig_name else ""
    if req_ext in ALLOWED_MAGIC_EXTS:
        if ALLOWED_MAGIC_EXTS[req_ext][0] != det_mime:
            raise ValueError("文件内容与扩展名不匹配，已拒绝保存")
        ext = req_ext
    else:
        ext = det_ext

    digest = hashlib.sha256(raw_bytes).hexdigest() if reuse else uuid.uuid4().hex[:16]
    safe_name = f"{digest}{ext}"
    out_path = FILES_DIR / safe_name
    if not out_path.exists():
        out_path.write_bytes(raw_bytes)
    return safe_name, det_mime


def uploaded_file(file_url: str) -> Path | None:
    if not file_url or not file_url.startswith("/files/"):
        return None
    name = file_url[len("/files/"):]
    if not ATTACHMENT_NAME.fullmatch(name):
        return None
    target = (FILES_DIR / name).resolve()
    return target if target.parent == FILES_DIR.resolve() and target.is_file() else None


def file_to_data_url(file_url: str) -> str | None:
    """Read an uploaded image inside FILES_DIR back as a base64 data URL."""
    target = uploaded_file(file_url)
    if target is None:
        return None
    mime, _ = mimetypes.guess_type(str(target))
    if not mime or not mime.startswith("image/"):
        return None
    b64 = base64.b64encode(target.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def pdf_info(file_url: str) -> tuple[int, list[dict[str, Any]]]:
    target = uploaded_file(file_url)
    if target is None or target.suffix != ".pdf":
        return 0, []
    fitz = get_pymupdf()
    if fitz is None:
        return 0, []
    try:
        with fitz.open(target) as document:
            if document.needs_pass:
                return 0, []
            suggestions = []
            for page in document:
                for line in page.get_text().splitlines():
                    match = re.match(r"^\s*(?:第\s*(\d+)\s*题|(\d+)[.、．)）])\s*(\S.*)$", line)
                    if match:
                        suggestions.append({"number": match[1] or match[2], "sourcePage": page.number + 1})
            numbers = [row["number"] for row in suggestions]
            if len(numbers) != len(set(numbers)):
                counts: dict[str, int] = {}
                for row in suggestions:
                    raw_num = row["number"]
                    counts[raw_num] = counts.get(raw_num, 0) + 1
                    if counts[raw_num] > 1:
                        row["number"] = f"{counts[raw_num]}-{raw_num}"
            if len(suggestions) > 60:
                suggestions = []
            return len(document), suggestions
    except (RuntimeError, ValueError, OSError):
        return 0, []


def pdf_page_images(file_url: str, page_numbers: set[int]) -> dict[int, str]:
    target = uploaded_file(file_url)
    fitz = get_pymupdf()
    if fitz is None:
        raise ValueError("本机缺少 PDF 转页组件。请安装 PyMuPDF，或在题面设置里粘贴原题截图。")
    if target is None or target.suffix != ".pdf":
        raise ValueError("原卷 PDF 文件找不到，请重新导入或给题目补图。")
    images = {}
    with fitz.open(target) as document:
        if document.needs_pass:
            raise ValueError("原卷 PDF 已加密，请导入可阅读的副本或给题目补图。")
        for number in sorted(page_numbers):
            if number < 1 or number > len(document):
                raise ValueError(f"PDF 没有第 {number} 页，请修正题面页码。")
            page = document[number - 1]
            scale = min(3, 1800 / max(page.rect.width, page.rect.height))
            image = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csRGB, alpha=False)
            encoded = base64.b64encode(image.tobytes("jpeg", jpg_quality=86)).decode("ascii")
            images[number] = f"data:image/jpeg;base64,{encoded}"
    return images


PDF_PAGE_FILENAME_RE = re.compile(r"[0-9a-f]{16,64}\.pdf")
_PDF_PAGE_CACHE: OrderedDict[tuple[str, int, int], tuple[bytes, int]] = OrderedDict()
_PDF_CROP_CACHE: OrderedDict[tuple[str, int, int, str, str], bytes] = OrderedDict()
_PDF_PAGE_CACHE_LOCK = threading.Lock()
MAX_PDF_PAGE_CACHE = 24
MAX_PDF_CROP_CACHE = 48

_PDF_YEAR_OR_SCORE_RE = re.compile(r"^\s*(?:\d{4}\s*[-—~～年]|\d{1,3}\s*分(?:\s|$|[，,。])|\d+\.\d+)")
_PDF_第N题_RE = re.compile(r"^\s*第\s*(\d{1,2})\s*题(?:\s|$|[：:．.\)）])")
_PDF_OUTER_Q_RE = re.compile(r"^\s*(\d{1,2})\s*(?:[\.．、\)\）](?!\d)|\s+(?=\S))")
_PDF_PAREN_Q_RE = re.compile(r"^\s*[\(\（]\s*(\d{1,2})\s*[\)\）]")
_PDF_SECTION_RE = re.compile(
    r"^\s*(?:[一二三四五六七八九十]+\s*[、\.．\s]|第[一二三四五六七八九十]+大?题|"
    r"(?:填空题|选择题|单项选择题|多项选择题|判断题|计算题|解答题|证明题|综合题|应用题)\b)"
)
_PDF_FOOTER_RE = re.compile(r"^\s*(?:第\s*\d+\s*页(?:\s*/\s*共\s*\d+\s*页)?|-\s*\d+\s*-|\d+\s*/\s*\d+|\d{1,3})\s*$")


def _hint_tokens(text: str) -> set[str]:
    clean = re.sub(r"[\s\$\\\{\}\^_`.,，。；;：:！!？?\(\)（）\[\]]+", "", str(text or "").lower())
    if not clean:
        return set()
    tokens: set[str] = set()
    for ch_seq in re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+", clean):
        if len(ch_seq) == 1:
            tokens.add(ch_seq)
        else:
            for i in range(len(ch_seq) - 1):
                tokens.add(ch_seq[i : i + 2])
    return tokens


def _parse_question_number(raw: str) -> int | None:
    m = re.search(r"(\d{1,2})", str(raw or ""))
    if not m:
        return None
    val = int(m.group(1))
    return val if 1 <= val <= 99 else None


def locate_pdf_question_rect(page: Any, question_num: str, hint: str = "") -> Any | None:
    """Locate the tight ink rectangle of a single question on a PDF page."""
    fitz = get_pymupdf()
    if fitz is None:
        return None
    pw = float(page.rect.width or 0)
    ph = float(page.rect.height or 0)
    if pw <= 0 or ph <= 0:
        return None

    text_dict = page.get_text("dict") or {}
    raw_lines: list[dict[str, Any]] = []
    for block in text_dict.get("blocks") or []:
        if block.get("type") != 0:
            continue
        for line in block.get("lines") or []:
            spans = line.get("spans") or []
            txt = "".join(str(sp.get("text") or "") for sp in spans).strip()
            if not txt:
                continue
            bbox = line.get("bbox")
            if not bbox or len(bbox) != 4:
                continue
            x0, y0, x1, y1 = (float(v) for v in bbox)
            if x1 <= x0 or y1 <= y0:
                continue
            raw_lines.append({"x0": x0, "y0": y0, "x1": x1, "y1": y1, "yc": 0.5 * (y0 + y1), "text": txt})

    if len(raw_lines) < 2:
        return None

    # Detect 2-column layout only when clear left/right columns exist with minimal center crossing.
    mid_x = pw * 0.5
    left_only = sum(1 for ln in raw_lines if ln["x1"] <= mid_x + 4)
    right_only = sum(1 for ln in raw_lines if ln["x0"] >= mid_x - 4)
    crossing = sum(1 for ln in raw_lines if ln["x0"] < mid_x - 18 and ln["x1"] > mid_x + 18)
    two_col = left_only >= 4 and right_only >= 4 and (crossing / max(len(raw_lines), 1)) < 0.12

    col_ranges = [(0.0, mid_x + 8.0), (mid_x - 8.0, pw)] if two_col else [(0.0, pw)]
    col_buckets: list[list[dict[str, Any]]] = [[] for _ in col_ranges]
    for ln in raw_lines:
        xc = 0.5 * (ln["x0"] + ln["x1"])
        idx = 0 if (not two_col or xc < mid_x) else 1
        col_buckets[idx].append(ln)

    # Merge lines sharing the same visual row inside each column (e.g., "6." + prompt text).
    col_rows: list[list[dict[str, Any]]] = []
    for bucket in col_buckets:
        bucket.sort(key=lambda r: (r["yc"], r["x0"]))
        merged: list[dict[str, Any]] = []
        for ln in bucket:
            if merged and abs(ln["yc"] - merged[-1]["yc"]) <= 5.5:
                prev = merged[-1]
                prev_items = prev["items"]
                prev_items.append(ln)
                prev_items.sort(key=lambda it: it["x0"])
                prev["x0"] = min(prev["x0"], ln["x0"])
                prev["y0"] = min(prev["y0"], ln["y0"])
                prev["x1"] = max(prev["x1"], ln["x1"])
                prev["y1"] = max(prev["y1"], ln["y1"])
                prev["yc"] = 0.5 * (prev["y0"] + prev["y1"])
                prev["text"] = " ".join(it["text"] for it in prev_items).strip()
            else:
                merged.append(
                    {
                        "x0": ln["x0"],
                        "y0": ln["y0"],
                        "x1": ln["x1"],
                        "y1": ln["y1"],
                        "yc": ln["yc"],
                        "text": ln["text"],
                        "items": [ln],
                    }
                )
        col_rows.append(merged)

    def _classify_row(row: dict[str, Any]) -> tuple[str, int | None]:
        t = row["text"]
        if row["y0"] > ph - 45 and _PDF_FOOTER_RE.match(t):
            return ("footer", None)
        if _PDF_SECTION_RE.match(t):
            return ("section", None)
        if _PDF_YEAR_OR_SCORE_RE.match(t):
            return ("text", None)
        m_zh = _PDF_第N题_RE.match(t)
        if m_zh:
            return ("outer", int(m_zh.group(1)))
        m_out = _PDF_OUTER_Q_RE.match(t)
        if m_out:
            return ("outer", int(m_out.group(1)))
        m_par = _PDF_PAREN_Q_RE.match(t)
        if m_par:
            return ("paren", int(m_par.group(1)))
        return ("text", None)

    target_n = _parse_question_number(question_num)
    hint_toks = _hint_tokens(hint)
    candidates: list[tuple[int, int, str]] = []  # (col_idx, row_idx, kind)
    all_q_starts: list[tuple[int, int, str]] = []
    tagged_cols: list[list[tuple[str, int | None]]] = []

    for c_idx, rows in enumerate(col_rows):
        tags = [_classify_row(r) for r in rows]
        tagged_cols.append(tags)
        for r_idx, (kind, num) in enumerate(tags):
            if kind in ("outer", "paren"):
                all_q_starts.append((c_idx, r_idx, kind))
                if target_n is not None and num == target_n:
                    candidates.append((c_idx, r_idx, kind))

    def _window_end_y(c_idx: int, r_idx: int, start_kind: str) -> float:
        rows = col_rows[c_idx]
        tags = tagged_cols[c_idx]
        for j in range(r_idx + 1, len(rows)):
            k, _ = tags[j]
            if k in ("section", "footer"):
                return float(rows[j]["y0"])
            if k == "outer":
                return float(rows[j]["y0"])
            if k == "paren" and start_kind == "paren":
                return float(rows[j]["y0"])
        return ph - 20.0

    def _score_candidate(c_idx: int, r_idx: int, start_kind: str) -> tuple[int, float]:
        if not hint_toks:
            return (1 if start_kind == "outer" else 0, 0.0)
        y_end = _window_end_y(c_idx, r_idx, start_kind)
        y_start = col_rows[c_idx][r_idx]["y0"]
        snippet = " ".join(
            r["text"] for r in col_rows[c_idx] if r["y0"] >= y_start - 2 and r["y0"] < y_end - 1
        )
        win_toks = _hint_tokens(snippet)
        overlap = len(hint_toks & win_toks)
        ratio = overlap / max(len(hint_toks), 1)
        return (overlap, ratio)

    chosen: tuple[int, int, str] | None = None
    if len(candidates) == 1:
        chosen = candidates[0]
    elif len(candidates) > 1:
        # Prefer outer numbers over parenthesized numbers on tie, and highest hint overlap.
        chosen = max(
            candidates,
            key=lambda cand: (*_score_candidate(*cand), 1 if cand[2] == "outer" else 0),
        )
    elif all_q_starts and len(hint_toks) >= 4:
        best = max(all_q_starts, key=lambda cand: _score_candidate(*cand))
        overlap, ratio = _score_candidate(*best)
        if overlap >= 3 or ratio >= 0.28:
            chosen = best

    if chosen is None:
        return None

    c_idx, r_idx, start_kind = chosen
    col_x_min, col_x_max = col_ranges[c_idx]
    rows = col_rows[c_idx]
    y_start = float(rows[r_idx]["y0"])
    y_limit = _window_end_y(c_idx, r_idx, start_kind)
    if y_limit <= y_start + 6:
        return None

    ink_boxes: list[tuple[float, float, float, float]] = [
        (r["x0"], r["y0"], r["x1"], r["y1"])
        for r in rows
        if r["y0"] >= y_start - 3.0 and r["y1"] <= y_limit - 1.5
    ]

    try:
        for drw in page.get_drawings() or []:
            rect = drw.get("rect")
            if not rect:
                continue
            dx0, dy0, dx1, dy1 = float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)
            dw, dh = dx1 - dx0, dy1 - dy0
            if dw > 0.85 * pw and dh > 0.80 * ph:
                continue
            if dx1 < col_x_min or dx0 > col_x_max:
                continue
            if dy0 >= y_start - 4.0 and dy1 <= y_limit - 1.5 and (dw >= 4.0 or dh >= 4.0):
                ink_boxes.append((max(dx0, col_x_min), dy0, min(dx1, col_x_max), dy1))
    except Exception:
        pass

    try:
        for im in page.get_image_info(xrefs=False) or []:
            bbox = im.get("bbox")
            if not bbox or len(bbox) != 4:
                continue
            ix0, iy0, ix1, iy1 = (float(v) for v in bbox)
            iw, ih = ix1 - ix0, iy1 - iy0
            if iw > 0.88 * pw and ih > 0.85 * ph:
                continue
            if ix1 < col_x_min or ix0 > col_x_max:
                continue
            if iy0 >= y_start - 4.0 and iy1 <= y_limit - 1.5 and iw >= 12.0 and ih >= 12.0:
                ink_boxes.append((max(ix0, col_x_min), iy0, min(ix1, col_x_max), iy1))
    except Exception:
        pass

    if not ink_boxes:
        return None

    min_x0 = min(b[0] for b in ink_boxes)
    min_y0 = min(b[1] for b in ink_boxes)
    max_x1 = max(b[2] for b in ink_boxes)
    max_y1 = max(b[3] for b in ink_boxes)
    x0 = max(col_x_min, min_x0 - 18.0)
    y0 = max(0.0, min_y0 - 12.0)
    x1 = min(col_x_max, max_x1 + 18.0)
    y1 = min(y_limit - 1.0, max_y1 + 16.0)
    w, h = x1 - x0, y1 - y0
    if w < 40.0 or h < 18.0:
        return None
    if len(all_q_starts) >= 2 and h > 0.88 * ph:
        return None
    return fitz.Rect(x0, y0, x1, y1)


def render_pdf_question_crop_png(filename: str, page_num: int, question_num: str, hint: str = "") -> bytes:
    """Auto-locate and render a single question from a PDF page into PNG bytes."""
    if not PDF_PAGE_FILENAME_RE.fullmatch(filename):
        raise PermissionError("Invalid PDF filename")
    target = uploaded_file(f"/files/{filename}")
    if target is None or not target.is_file():
        raise FileNotFoundError("PDF file not found")
    fitz = get_pymupdf()
    if fitz is None:
        raise RuntimeError("PyMuPDF unavailable")
    mtime_ns = target.stat().st_mtime_ns
    clean_num = str(question_num or "").strip()[:24]
    clean_hint = str(hint or "").strip()[:80]
    cache_key = (filename, mtime_ns, page_num, clean_num, clean_hint)
    with _PDF_PAGE_CACHE_LOCK:
        cached = _PDF_CROP_CACHE.get(cache_key)
        if cached is not None:
            _PDF_CROP_CACHE.move_to_end(cache_key)
            return cached
    with fitz.open(target) as document:
        if document.needs_pass:
            raise ValueError("PDF is encrypted")
        total_pages = len(document)
        if page_num < 1 or page_num > total_pages:
            raise IndexError(f"Page {page_num} out of range (1..{total_pages})")
        page = document[page_num - 1]
        rect = locate_pdf_question_rect(page, clean_num, clean_hint)
        if rect is None:
            raise LookupError("Question region not found")
        scale = min(3.0, max(2.2, 1400.0 / max(rect.width, 1.0)))
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=rect, colorspace=fitz.csRGB, alpha=False)
        png_bytes = pix.tobytes("png")
    with _PDF_PAGE_CACHE_LOCK:
        _PDF_CROP_CACHE[cache_key] = png_bytes
        _PDF_CROP_CACHE.move_to_end(cache_key)
        while len(_PDF_CROP_CACHE) > MAX_PDF_CROP_CACHE:
            _PDF_CROP_CACHE.popitem(last=False)
    return png_bytes


def render_pdf_rect_crop_png(filename: str, page_num: int, norm_rect: list[float]) -> bytes:
    """Render a normalized [x0, y0, x1, y1] box on a PDF page to crisp PNG bytes."""
    if not PDF_PAGE_FILENAME_RE.fullmatch(filename):
        raise PermissionError("Invalid PDF filename")
    target = uploaded_file(f"/files/{filename}")
    if target is None or not target.is_file():
        raise FileNotFoundError("PDF file not found")
    fitz = get_pymupdf()
    if fitz is None:
        raise RuntimeError("PyMuPDF unavailable")
    if not isinstance(norm_rect, list) or len(norm_rect) != 4:
        raise ValueError("框选区域格式无效")
    try:
        rx0, ry0, rx1, ry1 = (float(v) for v in norm_rect)
    except (TypeError, ValueError):
        raise ValueError("框选坐标无效")
    if not (0.0 <= rx0 < rx1 <= 1.0 and 0.0 <= ry0 < ry1 <= 1.0):
        raise ValueError("框选范围越界")
    if (rx1 - rx0) < 0.02 or (ry1 - ry0) < 0.02:
        raise ValueError("框选区域过小，请拉大框选范围")
    with fitz.open(target) as document:
        if document.needs_pass:
            raise ValueError("PDF 已加密")
        if page_num < 1 or page_num > len(document):
            raise ValueError(f"PDF 没有第 {page_num} 页")
        page = document[page_num - 1]
        pw, ph = float(page.rect.width), float(page.rect.height)
        rect = fitz.Rect(rx0 * pw, ry0 * ph, rx1 * pw, ry1 * ph)
        scale = min(3.2, max(2.2, 1500.0 / max(rect.width, 1.0)))
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=rect, colorspace=fitz.csRGB, alpha=False)
        return pix.tobytes("png")


def render_pdf_page_png(filename: str, page_num: int) -> tuple[bytes, int]:
    """Render a single uploaded PDF page to PNG bytes with a bounded in-memory LRU cache."""
    if not PDF_PAGE_FILENAME_RE.fullmatch(filename):
        raise PermissionError("Invalid PDF filename")
    target = uploaded_file(f"/files/{filename}")
    if target is None or not target.is_file():
        raise FileNotFoundError("PDF file not found")
    fitz = get_pymupdf()
    if fitz is None:
        raise RuntimeError("PyMuPDF unavailable")
    mtime_ns = target.stat().st_mtime_ns
    cache_key = (filename, mtime_ns, page_num)
    with _PDF_PAGE_CACHE_LOCK:
        cached = _PDF_PAGE_CACHE.get(cache_key)
        if cached is not None:
            _PDF_PAGE_CACHE.move_to_end(cache_key)
            return cached
    with fitz.open(target) as document:
        if document.needs_pass:
            raise ValueError("PDF is encrypted")
        total_pages = len(document)
        if page_num < 1 or page_num > total_pages:
            raise IndexError(f"Page {page_num} out of range (1..{total_pages})")
        page = document[page_num - 1]
        scale = min(2.4, 1600 / max(page.rect.width, page.rect.height, 1.0))
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csRGB, alpha=False)
        png_bytes = pix.tobytes("png")
    entry = (png_bytes, total_pages)
    with _PDF_PAGE_CACHE_LOCK:
        _PDF_PAGE_CACHE[cache_key] = entry
        _PDF_PAGE_CACHE.move_to_end(cache_key)
        while len(_PDF_PAGE_CACHE) > MAX_PDF_PAGE_CACHE:
            _PDF_PAGE_CACHE.popitem(last=False)
    return entry


def is_placeholder_prompt(prompt: Any) -> bool:
    text = str(prompt or "").strip()
    return not text or bool(re.match(r"^(?:请对照(?:左侧)?导入|第\s*\d+\s*题(?:作答区|$))", text))


def validate_paper_sources(body: dict[str, Any]) -> None:
    questions = body["questions"]
    file_url = str(body.get("paperFileUrl", ""))
    source_type = str(body.get("sourceType") or ("pdf" if file_url.endswith(".pdf") else "image" if file_url else ""))
    if body.get("wholePdf"):
        if source_type == "image" and file_to_data_url(file_url):
            return
        if file_url.endswith(".pdf") and has_pymupdf() and uploaded_file(file_url) is not None:
            return
        raise ValueError("原卷直考模式需要有效的原卷图片或已安装 PyMuPDF 的 PDF 文件。")
    if not file_url and source_type not in ("pdf", "image"):
        return
    if body.get("paperPrepared") is False:
        raise ValueError("本卷题号、分值或原题位置尚未确认。请先完成题面设置。")
    full = sum(float(q.get("score", 0)) for q in questions)
    if not math.isclose(full, float(body["totalScore"])):
        raise ValueError("题目分值之和与试卷满分不同，请先核对题面。")
    for index, question in enumerate(questions, 1):
        has_ref = any(
            isinstance(url, str) and (url.startswith("data:image/") or uploaded_file(url) is not None)
            for url in question.get("refImages") or []
        )
        if is_placeholder_prompt(question.get("prompt")) and not (
            has_ref
            or (source_type == "image" and file_to_data_url(file_url))
            or (has_pymupdf() and int(question.get("sourcePage") or 0) > 0)
        ):
            raise ValueError(f"第 {question.get('number') or index} 题缺少原题。请绑定 PDF 页码、粘贴截图或填写题干。")


def delete_file_by_url(file_url: str) -> None:
    if not file_url or not file_url.startswith("/files/"):
        return
    name = file_url[len("/files/"):]
    if Path(name).name != name:
        return
    target = (FILES_DIR / name).resolve()
    if target.parent == FILES_DIR.resolve() and target.exists():
        try:
            target.unlink()
        except OSError:
            pass


LATEX_ESCAPE_COLLISIONS = re.compile(
    r'(?<!\\)((?:\\\\)*\\)(?=(?:bar|begin|beta|bf|big|bigg|bigl|bigr|binom|bmod|boldsymbol|bot|boxed|'
    r'flat|forall|frac|nabla|ne|neg|neq|nexists|nless|ngtr|notin|nu|'
    r'rangle|rceil|rfloor|rho|right|rightarrow|rightleftharpoons|rm|'
    r'tan|tanh|tau|text|textbf|textit|textrm|textstyle|tfrac|therefore|theta|tilde|times|to|top|triangle|triangleq|'
    r'underbrace|underline)(?![A-Za-z]))'
)
STRAY_JSON_BACKSLASH = re.compile(r'(?<!\\)(?:\\\\)*\\(?!["\\/bfnrt]|u[0-9a-fA-F]{4})')


def strip_thinking_and_extract_json(text: str) -> Any:
    """Remove <think>...</think> tags, safely strip only outer code fences, repair LaTeX escapes, and parse dict JSON."""
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.IGNORECASE).strip()

    candidates: list[str] = []
    if cleaned.startswith("{"):
        candidates.append(cleaned)

    if cleaned.startswith("```"):
        stripped_outer = re.sub(r"^```[^\n]*\r?\n", "", cleaned)
        stripped_outer = re.sub(r"\r?\n?```\s*$", "", stripped_outer).strip()
        if stripped_outer:
            candidates.append(stripped_outer)

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        sliced = cleaned[start : end + 1]
        if sliced not in candidates:
            candidates.append(sliced)

    if cleaned not in candidates:
        candidates.append(cleaned)

    last_err: Exception | None = None
    for cand in candidates:
        latex_fixed = LATEX_ESCAPE_COLLISIONS.sub(r"\1\\", cand)
        # Try LaTeX-collision-repaired variant first when LaTeX sequences are detected,
        # otherwise valid JSON \f / \t escapes would swallow \frac / \theta silently.
        variants = [latex_fixed, STRAY_JSON_BACKSLASH.sub(lambda m: m[0] + "\\", latex_fixed)]
        if latex_fixed != cand:
            variants.append(cand)
        for v in dict.fromkeys(variants):
            for strict_mode in (True, False):
                try:
                    obj = json.loads(v, strict=strict_mode)
                    if isinstance(obj, dict):
                        return obj
                except json.JSONDecodeError as exc:
                    last_err = exc
            if v.lstrip().startswith("{"):
                try:
                    obj, _ = json.JSONDecoder(strict=False).raw_decode(v.lstrip())
                    if isinstance(obj, dict):
                        return obj
                except json.JSONDecodeError as exc:
                    last_err = exc

    if last_err is not None:
        raise last_err
    raise ValueError("AI 未返回有效 JSON 对象")


def normalize_openai_base(base_url: str) -> str:
    url = base_url.strip().rstrip("/")
    if url.endswith("/chat/completions"):
        url = url[: -len("/chat/completions")]
    return url.rstrip("/")


def _is_local_ai_url(url: str) -> bool:
    return bool(re.match(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?(/|$)", str(url or "").strip(), re.I))


def _resolve_req_key(raw_key: str, target_url: str, ref_url: str, ref_key: str, label: str = "接口地址") -> str:
    """Resolve an incoming key without ever reusing a stored key across different hosts or local endpoints."""
    same_host = bool(target_url and ref_url and normalize_openai_base(target_url) == normalize_openai_base(ref_url))
    if raw_key == "__KEEP__":
        if not same_host and ref_url and not _is_local_ai_url(target_url):
            raise ValueError(f"已切换新的{label}，请重新输入新接口的 API Key")
        return ref_key if same_host else ""
    if not raw_key:
        if not same_host and ref_url and not _is_local_ai_url(target_url):
            raise ValueError(f"已切换新的{label}，请填入新接口的 API Key 后再继续")
        return ""
    return raw_key


def fetch_openai_models(cfg: dict[str, Any]) -> list[str]:
    base_url = normalize_openai_base(str(cfg.get("baseUrl", "")))
    api_key = str(cfg.get("apiKey", "")).strip()
    if not base_url:
        raise ValueError("尚未配置 API Base URL，请先填写后再拉取模型列表")

    endpoint = f"{base_url}/models"
    headers = {"User-Agent": "ZJU-Study-Planner/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(endpoint, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"拉取模型列表失败 HTTP {exc.code}: {err_body[:300]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"无法连接到 {endpoint}: {exc.reason}") from exc

    parsed = json.loads(raw)
    items: list[Any] = []
    if isinstance(parsed, dict):
        if isinstance(parsed.get("data"), list):
            items = parsed["data"]
        elif isinstance(parsed.get("models"), list):
            items = parsed["models"]
    elif isinstance(parsed, list):
        items = parsed

    seen: set[str] = set()
    models: list[str] = []
    for it in items:
        mid = str(it.get("id") or it.get("name") or "") if isinstance(it, dict) else str(it)
        mid = mid.strip()
        if mid and mid not in seen:
            seen.add(mid)
            models.append(mid)
    models.sort(key=str.lower)
    return models


class AIUpstreamError(RuntimeError):
    def __init__(self, message: str, retry_after: int = 0):
        super().__init__(message)
        self.retry_after = retry_after


def _upstream_retry_after(value: str) -> int:
    try:
        delay = int(value.strip())
    except (TypeError, ValueError):
        try:
            delay = int(parsedate_to_datetime(value).timestamp() - time.time() + 1)
        except (TypeError, ValueError, OverflowError):
            return 0
    return max(0, delay)


def call_openai_compat(
    cfg: dict[str, Any],
    model: str,
    messages: list[dict[str, Any]],
    temperature: float = 0.3,
    max_tokens: int | None = None,
) -> str:
    base_url = str(cfg.get("baseUrl", "")).rstrip("/")
    api_key = str(cfg.get("apiKey", ""))
    if not base_url:
        raise ValueError("尚未配置 API Base URL，请先在「AI 接口设置」中填写")
    if not model:
        raise ValueError("尚未配置模型名称，请先在「AI 接口设置」中填写")

    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "ZJU-Study-Planner/1.0",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=240) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 429:
            delay = _upstream_retry_after(exc.headers.get("Retry-After", "") if exc.headers else "")
            raise AIUpstreamError("AI 接口限流（HTTP 429）", delay) from exc
        raise AIUpstreamError(f"AI 接口返回 HTTP {exc.code}：{err_body[:400]}") from exc
    except (TimeoutError, urllib.error.URLError) as exc:
        reason = getattr(exc, "reason", exc)
        message = "AI 接口响应超时。" if isinstance(reason, TimeoutError) else f"无法连接到 AI 接口：{reason}"
        raise AIUpstreamError(message) from exc

    parsed = json.loads(raw)
    choices = parsed.get("choices") or []
    if not choices:
        raise RuntimeError(f"AI 接口返回异常（无 choices）: {raw[:300]}")
    choice0 = choices[0]
    finish_reason = choice0.get("finish_reason")
    msg = choice0.get("message") or {}
    content = msg.get("content", "")
    if isinstance(content, list):
        content = "\n".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    text = str(content or "")
    if finish_reason == "length":
        raise RuntimeError("AI 输出达到长度上限被截断，请减少单次题量或切换模型后重试")
    if not text.strip():
        if msg.get("reasoning_content"):
            raise RuntimeError("模型仅返回了思考过程而未输出最终结果，请重试或换一个非思考/更高配额模型")
        raise RuntimeError("AI 接口返回内容为空，请重试")
    return text


def call_openai_compat_stream(
    cfg: dict[str, Any],
    model: str,
    messages: list[dict[str, Any]],
    temperature: float = 0.3,
    max_tokens: int | None = None,
    on_delta: Callable[[str, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> str:
    """Stream OpenAI-compatible chat completions (SSE) with transparent JSON fallback."""
    base_url = str(cfg.get("baseUrl", "")).rstrip("/")
    api_key = str(cfg.get("apiKey", ""))
    if not base_url:
        raise ValueError("尚未配置 API Base URL，请先在「AI 接口设置」中填写")
    if not model:
        raise ValueError("尚未配置模型名称，请先在「AI 接口设置」中填写")

    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "stream": True,
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": "ZJU-Study-Planner/1.0",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        resp_cm = urllib.request.urlopen(req, timeout=240)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 429:
            delay = _upstream_retry_after(exc.headers.get("Retry-After", "") if exc.headers else "")
            raise AIUpstreamError("AI 接口限流（HTTP 429）", delay) from exc
        raise AIUpstreamError(f"AI 接口返回 HTTP {exc.code}：{err_body[:400]}") from exc
    except (TimeoutError, urllib.error.URLError) as exc:
        reason = getattr(exc, "reason", exc)
        message = "AI 接口响应超时。" if isinstance(reason, TimeoutError) else f"无法连接到 AI 接口：{reason}"
        raise AIUpstreamError(message) from exc

    def _parse_json_reply(raw: str) -> str:
        parsed = json.loads(raw)
        choices = parsed.get("choices") or []
        if not choices:
            raise RuntimeError(f"AI 接口返回异常（无 choices）: {raw[:300]}")
        choice0 = choices[0]
        finish_reason = choice0.get("finish_reason")
        msg = choice0.get("message") or {}
        content = msg.get("content", "")
        if isinstance(content, list):
            content = "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
        text = str(content or "")
        if finish_reason == "length":
            raise RuntimeError("AI 输出达到长度上限被截断，请减少单次题量或切换模型后重试")
        if not text.strip():
            if msg.get("reasoning_content"):
                raise RuntimeError("模型仅返回了思考过程而未输出最终结果，请重试或换一个非思考/更高配额模型")
            raise RuntimeError("AI 接口返回内容为空，请重试")
        if on_delta:
            on_delta("content", text)
        return text

    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    finish_reason: str | None = None

    with resp_cm as resp:
        ctype = str(resp.headers.get("Content-Type", "")).lower()
        if "application/json" in ctype:
            return _parse_json_reply(resp.read().decode("utf-8", errors="replace"))

        for raw_line in resp:
            if should_cancel and should_cancel():
                raise RuntimeError("已手动取消批改")
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                continue
            if line.startswith("{") and not content_parts and not reasoning_parts:
                rest = resp.read().decode("utf-8", errors="replace")
                return _parse_json_reply(line + rest)
            if not line.startswith("data:"):
                continue
            payload_str = line[5:].strip()
            if not payload_str:
                continue
            if payload_str == "[DONE]":
                break
            try:
                chunk = json.loads(payload_str)
            except json.JSONDecodeError:
                continue
            if not isinstance(chunk, dict):
                continue
            if chunk.get("error"):
                raise RuntimeError(f"AI 接口返回错误: {chunk['error']}")
            choices = chunk.get("choices") or []
            if not choices:
                continue
            ch0 = choices[0]
            if isinstance(ch0, dict):
                if ch0.get("finish_reason"):
                    finish_reason = ch0.get("finish_reason")
                delta = ch0.get("delta") or ch0.get("message") or {}
                if isinstance(delta, dict):
                    r_txt = delta.get("reasoning_content") or delta.get("reasoning") or ""
                    if isinstance(r_txt, list):
                        r_txt = "".join(p.get("text", "") for p in r_txt if isinstance(p, dict))
                    if r_txt:
                        r_str = str(r_txt)
                        reasoning_parts.append(r_str)
                        if on_delta:
                            on_delta("reasoning", r_str)

                    c_raw = delta.get("content")
                    if isinstance(c_raw, list):
                        c_txt = "".join(p.get("text", "") for p in c_raw if isinstance(p, dict))
                    elif c_raw is None:
                        c_txt = ""
                    else:
                        c_txt = str(c_raw)
                    if c_txt:
                        content_parts.append(c_txt)
                        if on_delta:
                            on_delta("content", c_txt)

    text = "".join(content_parts)
    if finish_reason == "length":
        raise RuntimeError("AI 输出达到长度上限被截断，请减少单次题量或切换模型后重试")
    if not text.strip():
        if reasoning_parts:
            raise RuntimeError("模型仅返回了思考过程而未输出最终结果，请重试或换一个非思考/更高配额模型")
        raise RuntimeError("AI 接口返回内容为空，请重试")
    return text


MAX_PY_CASES = 15
MAX_PY_OUTPUT_CHARS = 16384
MAX_PY_TOTAL_WALL_SEC = 12.0


def _compare_outputs(actual: str, expected: str, tolerance: float = 0) -> bool:
    norm_a = actual.replace("\r\n", "\n").removesuffix("\n")
    norm_e = expected.replace("\r\n", "\n").removesuffix("\n")
    if norm_a == norm_e:
        return True
    if not tolerance:
        return False
    if [len(line.split()) for line in norm_a.split("\n")] != [len(line.split()) for line in norm_e.split("\n")]:
        return False
    toks_a = norm_a.split()
    toks_e = norm_e.split()
    if not toks_a or len(toks_a) != len(toks_e):
        return False
    try:
        for ta, te in zip(toks_a, toks_e):
            fa = float(ta)
            fe = float(te)
            if not (math.isfinite(fa) and math.isfinite(fe)):
                return False
            if abs(fa - fe) > tolerance * max(1.0, abs(fe)):
                return False
        return True
    except ValueError:
        return False


def _kill_process_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=3,
        )
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _truncate_text(text: str, limit: int = MAX_PY_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[输出已截断]"


def _sanitize_extra_files(extra_files: Any) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if not isinstance(extra_files, list):
        return out
    for item in extra_files[:5]:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("name") or "").strip()
        name = Path(raw_name).name
        if not name or name in (".", "..") or "/" in raw_name or "\\" in raw_name or len(name) > 64:
            continue
        content = str(item.get("content") or "")[:262144]
        out.append((name, content))
    return out


def _splice_judge_code(code: str, judge_code: str, language: str) -> str:
    if not judge_code.strip():
        return code
    marker = "# STUDENT_CODE" if language == "python" else "/* STUDENT_CODE */"
    if marker in judge_code:
        return judge_code.replace(marker, code, 1)
    return code + "\n\n" + judge_code


def run_code(
    code: str,
    language: str = "python",
    test_cases: list[dict[str, Any]] | None = None,
    custom_input: str = "",
    judge_code: str = "",
    extra_files: Any = None,
) -> dict[str, Any]:
    """Execute user Python/C/C++ code in isolated temp cwd with per-case timeout and tree cleanup."""
    if not code.strip():
        return {"ok": False, "error": "代码为空"}

    lang = language if language in ("python", "c", "cpp") else "python"
    full_source = _splice_judge_code(code, judge_code, lang)
    files_to_write = _sanitize_extra_files(extra_files)
    cases = list(test_cases[:MAX_PY_CASES]) if test_cases else [{"input": custom_input, "expectedOutput": None}]
    results: list[dict[str, Any]] = []
    passed_count = 0
    total_deadline = time.perf_counter() + MAX_PY_TOTAL_WALL_SEC

    py_env = os.environ.copy()
    py_env["PYTHONUTF8"] = "1"
    py_env["PYTHONIOENCODING"] = "utf-8"

    build_dir = tempfile.mkdtemp(prefix="zju_build_")
    exec_cmd: list[str]
    try:
        if lang == "python":
            src_path = Path(build_dir) / "zju_py_main.py"
            src_path.write_text(full_source, encoding="utf-8")
            exec_cmd = [sys.executable, "-I", "-X", "utf8", str(src_path)]
        else:
            compiler_name = "gcc" if lang == "c" else "g++"
            compiler = shutil.which(compiler_name)
            if not compiler:
                return {"ok": False, "error": f"本机未检测到 {compiler_name} 编译器。"}
            src_path = Path(build_dir) / ("zju_c_main.c" if lang == "c" else "zju_cpp_main.cpp")
            exe_path = Path(build_dir) / ("main.exe" if os.name == "nt" else "main")
            src_path.write_text(full_source, encoding="utf-8")
            std_flag = "-std=c11" if lang == "c" else "-std=c++17"
            t_comp = time.perf_counter()
            try:
                comp = subprocess.run(
                    [compiler, std_flag, "-O2", str(src_path), "-o", str(exe_path), "-lm"],
                    cwd=build_dir,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )
            except subprocess.TimeoutExpired:
                return {"ok": False, "error": "编译超时（超过 10 秒）"}
            comp_ms = round((time.perf_counter() - t_comp) * 1000)
            if comp.returncode != 0:
                return {
                    "ok": True,
                    "results": [{
                        "index": 1, "status": "CE", "passed": False,
                        "input": "", "expected": None, "actual": "",
                        "stderr": _truncate_text((comp.stderr or comp.stdout or "编译失败").strip()),
                        "timedOut": False, "ms": comp_ms,
                    }],
                    "passedCount": 0,
                    "totalCount": 1,
                    "hasExpected": False,
                }
            exec_cmd = [str(exe_path)]

        for idx, tc in enumerate(cases, start=1):
            remaining = total_deadline - time.perf_counter()
            if remaining <= 0.05:
                results.append(
                    {
                        "index": idx,
                        "status": "TLE",
                        "passed": False,
                        "input": str(tc.get("input", "")),
                        "expected": tc.get("expectedOutput"),
                        "actual": "",
                        "stderr": "整次提交运行总耗时超过 12 秒上限",
                        "timedOut": True,
                        "ms": 0,
                    }
                )
                break

            stdin_val = str(tc.get("input", ""))
            expected = tc.get("expectedOutput")
            case_dir = tempfile.mkdtemp(prefix="zju_case_")
            t0 = time.perf_counter()
            timed_out = False
            actual = ""
            stderr = ""
            returncode = -1
            proc: subprocess.Popen[str] | None = None
            try:
                for fname, fcontent in files_to_write:
                    (Path(case_dir) / fname).write_text(fcontent, encoding="utf-8")
                proc = subprocess.Popen(
                    exec_cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=case_dir,
                    env=py_env,
                    start_new_session=(os.name != "nt"),
                )
                try:
                    actual, stderr = proc.communicate(input=stdin_val, timeout=min(3.0, remaining))
                    returncode = proc.returncode
                except subprocess.TimeoutExpired:
                    timed_out = True
                    _kill_process_tree(proc.pid)
                    try:
                        partial_out, partial_err = proc.communicate(timeout=1)
                        actual = partial_out or ""
                        stderr = partial_err or ""
                    except Exception:
                        pass
                    stderr = (stderr + "\n运行超时（单用例超过 3 秒，请检查死循环或多余 input()）").strip()
            finally:
                if proc and proc.poll() is None:
                    _kill_process_tree(proc.pid)
                shutil.rmtree(case_dir, ignore_errors=True)

            matched_output = False
            if expected is not None:
                try:
                    tolerance = float(tc.get("tolerance") or 0)
                except (TypeError, ValueError):
                    tolerance = 0
                if not math.isfinite(tolerance) or not 0 < tolerance <= 0.01:
                    tolerance = 0
                matched_output = _compare_outputs(actual, str(expected), tolerance)
            actual = _truncate_text(actual)
            stderr = _truncate_text(stderr)
            if not timed_out and returncode != 0 and not stdin_val and "EOFError" in stderr:
                stderr = (stderr + "\n（提示：代码调用了 input() 但输入为空，请在下方「自定义输入」填入测试数据后再运行）").strip()
            ms = round((time.perf_counter() - t0) * 1000)

            if timed_out:
                status = "TLE"
                passed = False
            elif returncode != 0:
                status = "RE"
                passed = False
            elif expected is None:
                status = "RUN_OK"
                passed = False
            else:
                passed = matched_output
                status = "PASS" if passed else "WA"

            if passed:
                passed_count += 1
            results.append(
                {
                    "index": idx,
                    "status": status,
                    "passed": passed,
                    "input": stdin_val,
                    "expected": expected,
                    "actual": actual,
                    "stderr": stderr,
                    "timedOut": timed_out,
                    "ms": ms,
                }
            )
    finally:
        shutil.rmtree(build_dir, ignore_errors=True)

    judged_count = sum(1 for r in results if r["expected"] is not None)
    return {
        "ok": True,
        "results": results,
        "passedCount": passed_count,
        "totalCount": judged_count if judged_count > 0 else len(results),
        "hasExpected": judged_count > 0,
    }


def run_python_code(
    code: str,
    test_cases: list[dict[str, Any]] | None = None,
    custom_input: str = "",
) -> dict[str, Any]:
    return run_code(code=code, language="python", test_cases=test_cases, custom_input=custom_input)


def list_papers() -> list[dict[str, Any]]:
    papers: list[dict[str, Any]] = []
    for p in PAPERS_DIR.glob("*.json"):
        obj = read_json_file(p, None)
        if isinstance(obj, dict) and obj.get("id"):
            papers.append(obj)
    papers.sort(key=lambda x: x.get("createdAt", 0), reverse=True)
    return papers


def paper_by_id(paper_id: Any) -> tuple[Path, dict[str, Any]]:
    if not isinstance(paper_id, str) or not RECORD_ID.fullmatch(paper_id):
        raise ValueError("无效的试卷 ID")
    path = PAPERS_DIR / f"{paper_id}.json"
    paper = read_json_file(path, None)
    if not isinstance(paper, dict):
        raise ValueError("试卷不存在")
    return path, paper


def normalize_test_cases(rows: Any) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        return []
    cases = []
    for row in rows[:MAX_PY_CASES]:
        if not isinstance(row, dict):
            continue
        cases.append({
            "input": str(row.get("input", "")),
            "expectedOutput": None if row.get("expectedOutput") is None else str(row["expectedOutput"]),
            "tolerance": row.get("tolerance", 0),
        })
    return cases


def update_paper_questions(paper: dict[str, Any], rows: Any, meta: dict[str, Any] | None = None) -> None:
    if not isinstance(rows, list) or not 1 <= len(rows) <= 60 or any(not isinstance(row, dict) for row in rows):
        raise ValueError("每份卷至少需要 1 道题，最多 60 道。")
    if meta:
        if meta.get("title") and str(meta["title"]).strip():
            paper["title"] = str(meta["title"]).strip()[:150]
        if "year" in meta:
            paper["year"] = str(meta.get("year") or "").strip()[:16]
        if meta.get("durationMins") is not None:
            dur = int(meta["durationMins"])
            if dur > 0:
                paper["durationMins"] = min(360, dur)
        if meta.get("totalScore") is not None and not meta.get("syncTotal"):
            ts = float(meta["totalScore"])
            if math.isfinite(ts) and ts > 0:
                paper["totalScore"] = round(ts, 1)
    old_questions = {question["id"]: question for question in paper["questions"]}
    numbers, ids, questions = set(), set(), []
    kind = paper.get("courseKind") or ("python" if paper.get("subject") == "python" else "math")
    for index, row in enumerate(rows, 1):
        number = str(row.get("number") or index).strip()
        if not number or number in numbers or len(number) > 24:
            raise ValueError("每道题需使用不同的题号，最长 24 字。")
        numbers.add(number)
        submitted_id = row.get("id")
        qid = submitted_id if isinstance(submitted_id, str) and RECORD_ID.fullmatch(submitted_id) else f"q_{uuid.uuid4().hex[:10]}"
        if qid in ids:
            raise ValueError("有重复的题目记录，请重新载入题面。")
        ids.add(qid)
        score = float(row.get("score", 0))
        if not math.isfinite(score) or score <= 0 or score != round(score, 1):
            raise ValueError(f"第 {number} 题分值需大于零，最多一位小数。")
        question = {
            **old_questions.get(qid, {}),
            "id": qid, "number": number, "score": score,
            "type": str(row.get("type") or old_questions.get(qid, {}).get("type") or
                        ("code" if kind in ("python", "c") else ("math" if kind == "math" else "short"))),
            "language": str(row.get("language") or old_questions.get(qid, {}).get("language") or ("c" if kind == "c" else "python")),
            "judgeCode": str(row.get("judgeCode") if "judgeCode" in row else old_questions.get(qid, {}).get("judgeCode") or ""),
            "extraFiles": [
                {"name": name, "content": content}
                for name, content in _sanitize_extra_files(row.get("extraFiles") if "extraFiles" in row else old_questions.get(qid, {}).get("extraFiles"))
            ],
            "prompt": str(row.get("prompt") or "").strip(),
            "sourcePage": int(row.get("sourcePage") or 0),
            "refImages": row.get("refImages") or [],
            "topic": str(row.get("topic") or "").strip(),
            "testCases": normalize_test_cases(row.get("testCases")),
            "testsVerified": bool(row.get("testsVerified")),
        }
        if not isinstance(question["refImages"], list):
            raise ValueError("原题截图格式无效。")
        questions.append(question)
    full = round(sum(question["score"] for question in questions), 1)
    if meta and meta.get("syncTotal"):
        paper["totalScore"] = full
    elif not math.isclose(full, float(paper["totalScore"])):
        raise ValueError(f"题目合计 {full:g} 分，试卷满分 {paper['totalScore']:g} 分，请调整各题分值或勾选同步更新满分。")
    if paper.get("sourceType") == "pdf":
        page_count, _ = pdf_info(str(paper.get("fileUrl", "")))
        for question in questions:
            if question["sourcePage"] < 0 or question["sourcePage"] > page_count:
                raise ValueError(f"第 {question['number']} 题的 PDF 页码无效。")
    validate_paper_sources({
        "questions": questions, "totalScore": paper["totalScore"], "paperPrepared": True,
        "paperFileUrl": paper.get("fileUrl", ""), "sourceType": paper.get("sourceType", ""),
    })
    _save_record_images({"paper": {"questions": questions}})
    paper.update(questions=questions, prepared=True, questionsVersion=int(paper.get("questionsVersion") or 0) + 1)


def _media_fields(record: Any):
    """Yield uploaded photos in a draft or archived attempt."""
    if not isinstance(record, dict):
        return
    yield record, "answerSheetImages"
    yield record, "removedPhotoUrls"
    answers = record.get("answers")
    if isinstance(answers, dict):
        for answer in answers.values():
            if isinstance(answer, dict):
                yield answer, "images"
    paper = record.get("paper")
    questions = paper.get("questions") if isinstance(paper, dict) else record.get("extraQuestions")
    if isinstance(questions, list):
        for question in questions:
            if isinstance(question, dict):
                yield question, "refImages"
    snap = record.get("gradedSnapshot")
    if isinstance(snap, dict):
        yield from _media_fields(snap)


def _save_record_images(record: dict[str, Any]) -> None:
    for owner, key in _media_fields(record):
        if not isinstance(owner.get(key), list):
            continue
        saved = []
        for url in owner[key]:
            if isinstance(url, str) and url.startswith("data:image/"):
                name, _ = save_data_url_to_file(url, allow_pdf=False, reuse=True)
                saved.append(f"/files/{name}")
            elif isinstance(url, str) and url.startswith("/files/"):
                saved.append(url)
        owner[key] = saved


def _collect_draft_images(record: Any) -> list[str]:
    urls = [
        url for owner, key in _media_fields(record)
        for url in (owner[key] if isinstance(owner.get(key), list) else [])
        if isinstance(url, str) and url.startswith("/files/")
    ]
    if isinstance(record, dict):
        seen_containers: list[dict[str, Any]] = []
        for cand in (record, record.get("gradedSnapshot")):
            if isinstance(cand, dict) and not any(cand is prev for prev in seen_containers):
                seen_containers.append(cand)
        for snapshot in seen_containers:
            paper = snapshot.get("paper")
            if isinstance(paper, dict) and str(paper.get("fileUrl", "")).startswith("/files/"):
                urls.append(paper["fileUrl"])
            qs = paper.get("questions") if isinstance(paper, dict) else snapshot.get("extraQuestions")
            if isinstance(qs, list):
                for q in qs:
                    if isinstance(q, dict) and str(q.get("paperFileUrl", "")).startswith("/files/"):
                        urls.append(q["paperFileUrl"])
    return urls


def read_attempts() -> dict[str, Any]:
    attempts = read_json_file(ATTEMPTS_PATH, {})
    return attempts if isinstance(attempts, dict) else {}


def migrate_completed_drafts() -> None:
    drafts = read_json_file(DRAFTS_PATH, {})
    if not isinstance(drafts, dict):
        return
    attempts = read_attempts()
    changed = False
    for draft in drafts.values():
        if not isinstance(draft, dict) or not isinstance(draft.get("grading"), dict):
            continue
        snap = draft.get("gradedSnapshot")
        if not isinstance(snap, dict) or not isinstance(snap.get("paper"), dict):
            continue
        aid = snap.get("attemptId") or draft.get("attemptId")
        if not isinstance(aid, str) or not aid or aid in attempts:
            continue
        attempts[aid] = {
            **snap,
            "attemptId": aid,
            "grading": draft["grading"],
            "submittedAt": draft.get("updatedAt") or draft.get("startedAt") or 0,
        }
        try:
            _save_record_images(attempts[aid])
        except (ValueError, OSError) as exc:
            # Keep the original snapshot readable even if an older photo cannot be converted.
            print(f"旧作答 {aid} 的附件保留原格式：{exc}", file=sys.stderr)
        changed = True
    if changed:
        write_json_file(ATTEMPTS_PATH, attempts)


def summarize_attempt(attempt: dict[str, Any]) -> dict[str, Any]:
    paper = attempt.get("paper") if isinstance(attempt.get("paper"), dict) else {}
    light_qs = []
    for q in paper.get("questions") or []:
        if not isinstance(q, dict):
            continue
        light_qs.append({
            "id": q.get("id", ""),
            "number": q.get("number", ""),
            "score": q.get("score", 0),
            "type": q.get("type", ""),
            "language": q.get("language", ""),
            "sourcePage": q.get("sourcePage", 0),
            "topic": q.get("topic", ""),
            "prompt": str(q.get("prompt") or "")[:600],
            "refImages": [u for u in (q.get("refImages") or []) if isinstance(u, str) and u.startswith("/files/")],
            "testCases": q.get("testCases") if isinstance(q.get("testCases"), list) else [],
        })
    gr = attempt.get("grading") if isinstance(attempt.get("grading"), dict) else {}
    return {
        "attemptId": attempt.get("attemptId", ""),
        "kind": attempt.get("kind", "practice"),
        "wholePdf": bool(attempt.get("wholePdf")),
        "selectedSpec": attempt.get("selectedSpec", ""),
        "startedAt": attempt.get("startedAt", 0),
        "submittedAt": attempt.get("submittedAt", 0),
        "usedMins": attempt.get("usedMins", 0),
        "updatedAt": attempt.get("updatedAt", 0),
        "gradeState": attempt.get("gradeState", ""),
        "gradeStartedAt": attempt.get("gradeStartedAt", 0),
        "gradeError": attempt.get("gradeError", ""),
        "confirmedAt": attempt.get("confirmedAt", 0),
        "summary": True,
        "paper": {
            "id": paper.get("id", ""),
            "title": paper.get("title", ""),
            "subject": paper.get("subject", ""),
            "termId": paper.get("termId", DEFAULT_TERM_ID),
            "courseKind": paper.get("courseKind", ""),
            "year": paper.get("year", ""),
            "durationMins": paper.get("durationMins", 60),
            "totalScore": paper.get("totalScore", 100),
            "sourceType": paper.get("sourceType", "text"),
            "fileUrl": paper.get("fileUrl", ""),
            "prepared": paper.get("prepared", True),
            "questions": light_qs,
        },
        "grading": {
            "totalScore": gr.get("totalScore", 0),
            "maxScore": gr.get("maxScore", paper.get("totalScore", 100)),
            "hasPending": bool(gr.get("hasPending", True)),
            "summary": str(gr.get("summary") or "")[:300],
            "weakPoints": [str(w) for w in (gr.get("weakPoints") or [])[:8]],
        },
    }


def _collect_all_referenced_files(mistakes: Any = None, drafts: Any = None, *, strict: bool = False) -> set[str]:
    loader = read_json_file_strict if strict else read_json_file
    used: set[str] = set()
    if mistakes is None:
        mistakes = loader(MISTAKES_PATH, [])
    if strict and MISTAKES_PATH.exists() and not isinstance(mistakes, list):
        raise ValueError("索引文件 mistakes.json 格式异常，已中止操作以保护附件数据。")
    if isinstance(mistakes, list):
        for m in mistakes:
            if isinstance(m, dict):
                review_imgs = [
                    img
                    for rev in (m.get("reviews") or [])
                    if isinstance(rev, dict)
                    for img in (rev.get("reviewImages") or [])
                ]
                for img in [*(m.get("images") or []), *(m.get("refImages") or []), *review_imgs, m.get("paperFileUrl")]:
                    if isinstance(img, str) and img.startswith("/files/"):
                        used.add(img)
    if drafts is None:
        drafts = loader(DRAFTS_PATH, {})
    if strict and DRAFTS_PATH.exists() and not isinstance(drafts, dict):
        raise ValueError("索引文件 drafts.json 格式异常，已中止操作以保护附件数据。")
    if isinstance(drafts, dict):
        for dr in drafts.values():
            used.update(_collect_draft_images(dr))
    attempts = loader(ATTEMPTS_PATH, {})
    if strict and ATTEMPTS_PATH.exists() and not isinstance(attempts, dict):
        raise ValueError("索引文件 attempts.json 格式异常，已中止操作以保护附件数据。")
    if isinstance(attempts, dict):
        for attempt in attempts.values():
            used.update(_collect_draft_images(attempt))
    papers: list[dict[str, Any]] = []
    if PAPERS_DIR.exists():
        for pf in PAPERS_DIR.glob("*.json"):
            p_obj = loader(pf, None)
            if strict and not isinstance(p_obj, dict):
                raise ValueError(f"试卷索引文件 {pf.name} 格式异常，已中止操作以保护附件数据。")
            if isinstance(p_obj, dict) and p_obj.get("id"):
                papers.append(p_obj)
    for p in papers:
        furl = p.get("fileUrl")
        if isinstance(furl, str) and furl.startswith("/files/"):
            used.add(furl)
        used.update(_collect_draft_images({"paper": p}))
    snap_history = loader(SNAP_HISTORY_PATH, [])
    if strict and SNAP_HISTORY_PATH.exists() and not isinstance(snap_history, list):
        raise ValueError("索引文件 snap_history.json 格式异常，已中止操作以保护附件数据。")
    if isinstance(snap_history, list):
        for rec in snap_history:
            if isinstance(rec, dict):
                for key in ("answerImages", "questionImages", "refAnswerImages"):
                    for img in (rec.get(key) or []):
                        if isinstance(img, str) and img.startswith("/files/"):
                            used.add(img)
    return used


def _cleanup_unreferenced_files(candidates: list[str], mistakes: Any = None, drafts: Any = None) -> None:
    if not candidates:
        return
    try:
        still_used = _collect_all_referenced_files(mistakes=mistakes, drafts=drafts, strict=True)
    except ValueError as exc:
        print(f"跳过附件自动清理：{exc}", file=sys.stderr)
        return
    for url in set(candidates):
        if isinstance(url, str) and url.startswith("/files/") and url not in still_used:
            delete_file_by_url(url)


def build_backup() -> dict[str, Any]:
    papers = list_papers()
    drafts = read_json_file(DRAFTS_PATH, {})
    mistakes = read_json_file(MISTAKES_PATH, [])
    files = {}
    missing = []
    size = 0
    for url in sorted(_collect_all_referenced_files(mistakes=mistakes, drafts=drafts)):
        name = url.removeprefix("/files/")
        path = FILES_DIR / name
        if not re.fullmatch(r"[0-9a-f]{16,64}\.(?:pdf|png|jpe?g|webp|gif)", name) or not path.is_file():
            missing.append(name)
            continue
        raw = path.read_bytes()
        size += len(raw)
        if size > MAX_BACKUP_BYTES * 3 // 4:
            raise ValueError("本地附件超过此版本单个备份的上限")
        files[name] = base64.b64encode(raw).decode("ascii")
    backup = {
        "format": BACKUP_FORMAT,
        "version": 1,
        "createdAt": int(time.time() * 1000),
        "state": read_json_file(STATE_PATH, None),
        "papers": papers,
        "drafts": drafts,
        "attempts": read_attempts(),
        "mistakes": mistakes,
        "snapHistory": read_json_file(SNAP_HISTORY_PATH, []),
        "files": files,
        "missingFiles": missing,
    }
    if len(json.dumps(backup, ensure_ascii=False).encode("utf-8")) > MAX_BACKUP_BYTES:
        raise ValueError("完整备份超过 128 MiB 上限")
    return backup


def validate_planner_state(state: Any) -> None:
    if not isinstance(state, dict):
        raise ValueError("看板记录格式错误")
    for name, required in (
        ("tasks", ("id", "title", "week")),
        ("courses", ("id", "name", "type")),
        ("scores", ("id", "week", "subject")),
    ):
        rows = state.get(name)
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or any(not isinstance(row.get(key), str) for key in required)
            for row in rows
        ):
            raise ValueError(f"看板 {name} 记录格式错误")
    if "goals" in state and (
        not isinstance(state["goals"], list) or any(
            not isinstance(goal, dict)
            or any(not isinstance(goal.get(key), str) for key in ("id", "title"))
            or any(not isinstance(goal.get(key, ""), str) for key in ("dueDate", "reviewDate"))
            for goal in state["goals"]
        )
    ):
        raise ValueError("看板 goals 记录格式错误")


def planner_conflict(current: Any, revision: Any) -> bool:
    return int((current or {}).get("revision") or 0) != revision


def transaction_path() -> Path:
    return DATA_DIR / "pending_result.json"


def recover_result_transaction() -> None:
    pending = transaction_path()
    if not pending.is_file():
        return
    transaction = json.loads(pending.read_text(encoding="utf-8"))
    write_json_file(ATTEMPTS_PATH, transaction["attempts"])
    write_json_file(MISTAKES_PATH, transaction["mistakes"])
    write_json_file(STATE_PATH, transaction["state"])
    pending.unlink()


def _save_image_list(urls: Any) -> list[str]:
    saved: list[str] = []
    if not isinstance(urls, list):
        return saved
    for img in urls:
        if isinstance(img, str) and img.startswith("data:image/"):
            fname, _ = save_data_url_to_file(img, allow_pdf=False, reuse=True)
            saved.append(f"/files/{fname}")
        elif isinstance(img, str) and img.startswith("/files/"):
            saved.append(img)
    return saved


def apply_review(
    mistake: dict[str, Any],
    action: str,
    review_date: date,
    answer: Any = None,
    change_outcome: bool = False,
    review_images: Any = None,
) -> None:
    if action == "queue":
        if not mistake.get("dueDate") and not mistake.get("mastered"):
            mistake["dueDate"] = (review_date + timedelta(days=1)).isoformat()
        return
    history = mistake.get("reviews")
    if not isinstance(history, list):
        history = mistake["reviews"] = []
    if action == "later":
        mistake["dueDate"] = (review_date + timedelta(days=1)).isoformat()
        return
    saved_imgs = _save_image_list(review_images)
    if change_outcome and history:
        latest = history[-1]
        base_streak = int(latest.get("prevStreak") or 0)
        if action == "correct":
            streak = base_streak + 1
            due = (review_date + timedelta(days=(1, 3, 7)[streak])).isoformat() if streak < 3 else ""
        else:
            streak = max(0, base_streak - 1)
            due = (review_date + timedelta(days=1)).isoformat()
        mistake.update(reviewStreak=streak, mastered=streak >= 3, dueDate=due)
        latest["date"] = review_date.isoformat()
        latest["outcome"] = action
        if answer is not None:
            latest["answer"] = str(answer or "")[:30000]
        if saved_imgs:
            latest["reviewImages"] = saved_imgs
        return
    prev_streak = int(mistake.get("reviewStreak") or 0)
    prev_due = mistake.get("dueDate") or ""
    prev_mastered = bool(mistake.get("mastered"))
    if action == "correct":
        streak = prev_streak + 1
        due = (review_date + timedelta(days=(1, 3, 7)[streak])).isoformat() if streak < 3 else ""
    else:
        streak = max(0, prev_streak - 1)
        due = (review_date + timedelta(days=1)).isoformat()
    mistake.update(reviewStreak=streak, mastered=streak >= 3, dueDate=due)
    history.append({
        "date": review_date.isoformat(),
        "outcome": action,
        "answer": str(answer or "")[:30000],
        "reviewImages": saved_imgs,
        "prevStreak": prev_streak,
        "prevDueDate": prev_due,
        "prevMastered": prev_mastered,
    })


def confirm_result(body: dict[str, Any], planner: dict[str, Any]) -> dict[str, Any]:
    attempts = read_attempts()
    attempt_id = str(body.get("attemptId") or "")
    attempt = attempts.get(attempt_id)
    if not attempt or not isinstance(attempt.get("grading"), dict):
        raise ValueError("这场作答还没有可确认的核分记录。")
    if attempt.get("gradeState") == "grading" or int(body.get("attemptVersion") or 0) != int(attempt.get("updatedAt") or 0):
        raise ValueError("作答记录刚刚更新，请重新打开报告后确认。")
    grading = attempt["grading"]
    questions = {str(q["id"]): q for q in attempt["paper"]["questions"]}
    marked = {str(it["qId"]): it for it in grading.get("items", [])}
    if not questions or set(questions) != set(marked):
        raise ValueError("核分记录和题目不一致，请重新核分。")
    exam_date = date.fromisoformat(str(body.get("examDate") or ""))
    review_date = date.fromisoformat(str(body.get("reviewDate") or date.today()))
    week = str(body.get("week") or "")
    kind = str(body.get("kind") or "")
    if not week or len(week) > 40 or kind not in ("mock", "practice", "redo"):
        raise ValueError("成绩日期、周次或类型无效。")
    paper = attempt["paper"]
    term_id = str(paper.get("termId") or DEFAULT_TERM_ID)
    mistakes = read_json_file(MISTAKES_PATH, [])
    if not isinstance(mistakes, list):
        mistakes = []
    previous = {(m.get("attemptId"), m.get("qId")): m for m in mistakes if isinstance(m, dict)}
    total, maximum = 0.0, 0.0
    for qid, question in questions.items():
        item = marked[qid]
        full = float(question["score"])
        if item.get("got") is None:
            raise ValueError("还有题目待核分，请填写各题得分后确认。")
        got = float(item["got"])
        if not math.isfinite(got) or not 0 <= got <= full:
            raise ValueError("有题目的得分超出分值范围。")
        total += got
        maximum += full
        existing = previous.get((attempt_id, qid))
        if got >= full:
            if existing is not None:
                existing.update(resolved=True, dueDate="", lostScore=0)
            continue
        answer = (attempt.get("answers") or {}).get(qid) or {}
        pages = attempt.get("answerSheetImages") or []
        sheet_images = [pages[p - 1] for p in (item.get("answerSheetPages") or []) if type(p) is int and 1 <= p <= len(pages)]
        if existing is None:
            existing = {"id": "m_" + uuid.uuid4().hex[:10], "createdAt": int(time.time() * 1000)}
            mistakes.insert(0, existing)
        if existing.get("resolved"):
            existing.update(mastered=False, reviewStreak=0)
        existing.update(
            attemptId=attempt_id, paperId=paper["id"], qId=qid, subject=paper["subject"], termId=term_id,
            paperTitle=paper["title"], paperFileUrl=paper.get("fileUrl", ""),
            number=question.get("number") or list(questions).index(qid) + 1,
            sourcePage=question.get("sourcePage") or 0, refImages=question.get("refImages") or [],
            prompt=question.get("prompt") or "", userAnswer=answer.get("text") or "",
            topic=item.get("topic") or question.get("topic") or next(iter(grading.get("weakPoints") or []), ""),
            errorType=_normalize_error_type(item.get("errorType")),
            lostScore=round(full - got, 1), feedback=item.get("feedback") or "",
            standardSolution=item.get("standardSolution") or question.get("answerKey") or "",
            images=list(dict.fromkeys([*(answer.get("images") or []), *sheet_images])),
            resolved=False, runOut=answer.get("runOut") or "",
            testCases=question.get("testCases") or [], testsVerified=bool(question.get("testsVerified")),
            questionType=question.get("type"),
        )
        apply_review(existing, "queue", review_date)
    if not math.isclose(maximum, float(paper["totalScore"])):
        raise ValueError("本次核分的题目分值与试卷满分不同，请先重新核对题面。")
    grading.update(totalScore=round(total, 1), maxScore=round(maximum, 1), hasPending=False)
    now = int(time.time() * 1000)
    index = next((i for i, score in enumerate(planner["scores"]) if score.get("attemptId") == attempt_id), None)
    old_score = planner["scores"][index] if index is not None else {}
    entry = {
        **old_score, "id": old_score.get("id") or f"s_{attempt_id}", "attemptId": attempt_id,
        "paperId": paper["id"], "subject": paper["subject"], "termId": term_id,
        "week": week, "examDate": exam_date.isoformat(), "kind": kind, "paper": paper["title"],
        "got": grading["totalScore"], "full": grading["maxScore"], "mins": attempt.get("usedMins") or 0,
        "note": "、".join(str(topic) for topic in (grading.get("weakPoints") or [])),
        "createdAt": old_score.get("createdAt") or now,
    }
    if index is not None:
        planner["scores"][index] = entry
    else:
        planner["scores"].append(entry)
    planner.update(revision=int(planner.get("revision") or 0) + 1, updatedAt=max(int(planner.get("updatedAt") or 0) + 1, now))
    attempt.update(
        gradeState="confirmed", gradeError="", confirmedAt=now, kind=kind, examDate=entry["examDate"], week=week,
        updatedAt=max(int(attempt.get("updatedAt") or 0) + 1, now),
    )
    write_json_file(transaction_path(), {"state": planner, "attempts": attempts, "mistakes": mistakes})
    recover_result_transaction()
    return {"ok": True, "state": planner, "attempt": attempt, "mistakes": mistakes}


ERROR_TYPES_MATH = (
    "审题偏差",
    "概念不清",
    "公式/定理记错",
    "思路卡壳",
    "方法选错",
    "规范",
    "计算/笔误",
)
ERROR_TYPES_CODE = (
    "审题偏差",
    "语法/API 记错",
    "算法/思路卡壳",
    "边界条件出错",
    "代码逻辑 Bug",
    "输入输出格式错（PE）",
)


def _normalize_error_type(val: Any) -> str:
    return str(val or "").strip()[:60]


def _read_mistake_image_bytes(img_url: Any) -> tuple[bytes, str] | None:
    if not isinstance(img_url, str) or not img_url.strip():
        return None
    s = img_url.strip()
    if s.startswith("/files/"):
        p = uploaded_file(s)
        if p is not None and p.is_file():
            ext = p.suffix.lstrip(".").lower() or "png"
            if ext == "jpeg":
                ext = "jpg"
            return p.read_bytes(), ext
        return None
    m = re.match(r"^data:image/(png|jpeg|jpg|webp|gif);base64,([A-Za-z0-9+/=]+)$", s, re.I)
    if m:
        ext = m.group(1).lower()
        if ext == "jpeg":
            ext = "jpg"
        try:
            return base64.b64decode(m.group(2)), ext
        except Exception:
            return None
    return None


def _md_code_fence(text: str, lang: str = "") -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    if "```" in s:
        return s
    return f"```{lang}\n{s}\n```"


def _mistake_prompt_and_meta(item: dict[str, Any], attempts: dict[str, Any]) -> dict[str, Any]:
    archive = attempts.get(item.get("attemptId") or "") if isinstance(attempts, dict) else None
    questions = ((archive or {}).get("paper") or {}).get("questions") or []
    qid = item.get("qId") or ""
    idx, q = next(((i, row) for i, row in enumerate(questions) if isinstance(row, dict) and row.get("id") == qid), (-1, {}))
    prompt = str(item.get("prompt") or "").strip()
    if not prompt or prompt in ("见原卷", "见题目图"):
        q_prompt = str(q.get("prompt") or "").strip()
        if q_prompt and q_prompt not in ("见原卷", "见题目图"):
            prompt = q_prompt
    ref_images = item.get("refImages") or q.get("refImages") or []
    q_type = str(item.get("questionType") or q.get("type") or "").strip()
    lang = str(item.get("language") or q.get("language") or ("python" if q_type == "code" else "")).strip().lower()
    if lang == "c":
        lang = "c"
    elif lang in ("cpp", "c++"):
        lang = "cpp"
    number = item.get("number") or q.get("number") or (idx + 1 if idx >= 0 else "")
    return {
        "prompt": prompt,
        "refImages": ref_images if isinstance(ref_images, list) else [],
        "isCode": q_type == "code",
        "language": lang or "python",
        "number": str(number or "").strip(),
    }


def build_mistakes_markdown_export(
    mistakes: list[Any],
    attempts: dict[str, Any],
    ids: list[str] | None,
    options: dict[str, Any] | None,
    subject_labels: dict[str, str] | None = None,
    title: str = "错题本导出",
) -> tuple[bytes, str, str]:
    opts = options or {}
    mode = "practice" if opts.get("mode") == "practice" else "review"
    inc_ref = bool(opts.get("includeRefImages", True))
    inc_sol = bool(opts.get("includeSolution", True))
    inc_fb = bool(opts.get("includeFeedback", True))
    inc_note = bool(opts.get("includeNote", True))
    inc_ans = bool(opts.get("includeUserAnswer", False))
    inc_rev = bool(opts.get("includeReviews", False))
    group_chapter = bool(opts.get("groupByChapter", True))
    labels = subject_labels if isinstance(subject_labels, dict) else {}

    visible = [m for m in mistakes if isinstance(m, dict) and not m.get("hidden")]
    by_id = {str(m.get("id")): m for m in visible if m.get("id")}
    if isinstance(ids, list) and ids:
        selected = [by_id[str(mid)] for mid in ids if str(mid) in by_id]
    else:
        selected = visible
    if not selected:
        raise ValueError("当前没有可导出的错题。")

    if group_chapter:
        buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for m in selected:
            subj = str(m.get("subject") or "other")
            subj_name = str(labels.get(subj) or subj).strip() or "其他课程"
            topic_name = str(m.get("topic") or "").strip() or "未归类考点"
            buckets.setdefault((subj_name, topic_name), []).append(m)
        ordered_groups: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for (subj_name, topic_name), rows in buckets.items():
            ordered_groups.setdefault(subj_name, {})[topic_name] = rows
    else:
        ordered_groups = {"全部错题": {"": selected}}

    collected_images: list[tuple[str, bytes]] = []

    def add_images_md(urls: Any, q_idx: int, kind: str, label_prefix: str) -> list[str]:
        out_lines: list[str] = []
        if not isinstance(urls, list):
            return out_lines
        k = 0
        for u in urls:
            loaded = _read_mistake_image_bytes(u)
            if not loaded:
                if isinstance(u, str) and u.strip():
                    out_lines.append(f"> （{label_prefix}附件缺失）")
                continue
            raw_bytes, ext = loaded
            k += 1
            fname = f"q{q_idx:02d}_{kind}_{k}.{ext}"
            collected_images.append((f"images/{fname}", raw_bytes))
            out_lines.append(f"![{label_prefix} {k}](images/{fname})")
        return out_lines

    mode_label = "纯题重刷版（答案置底）" if mode == "practice" else "完整复盘版"
    lines: list[str] = [
        f"# {str(title or '错题本导出').strip()}",
        "",
        f"> 导出日期：{date.today().isoformat()} · 共 {len(selected)} 题 · 模式：{mode_label}",
        "",
    ]
    appendix_blocks: list[list[str]] = []
    q_counter = 0

    for subj_name, topics_map in ordered_groups.items():
        if group_chapter:
            lines.append(f"## {subj_name}")
            lines.append("")
        for topic_name, rows in topics_map.items():
            if group_chapter and topic_name:
                lines.append(f"### {topic_name}")
                lines.append("")
            for item in rows:
                q_counter += 1
                meta = _mistake_prompt_and_meta(item, attempts)
                source_title = str(item.get("paperTitle") or "错题记录").strip()
                num_label = f" 第 {meta['number']} 题" if meta["number"] else ""
                heading_title = f"#### {q_counter}. {source_title}{num_label}"
                lines.append(heading_title)
                lines.append("")

                tags: list[str] = []
                if item.get("topic"):
                    tags.append(f"考点：{item['topic']}")
                if item.get("errorType"):
                    tags.append(f"错因：{item['errorType']}")
                if item.get("lostScore") not in (None, "", 0):
                    tags.append(f"曾扣 {item['lostScore']} 分")
                tags.append("已掌握" if (item.get("mastered") or item.get("resolved")) else "待复习")
                if tags:
                    lines.append("- " + " | ".join(tags))
                    lines.append("")

                if meta["prompt"]:
                    lines.append(meta["prompt"])
                    lines.append("")
                elif not (inc_ref and meta["refImages"]):
                    lines.append("*（本题无文字题干）*")
                    lines.append("")

                if inc_ref and meta["refImages"]:
                    img_md = add_images_md(meta["refImages"], q_counter, "ref", "原题截图")
                    if img_md:
                        lines.extend(img_md)
                        lines.append("")

                ans_parts: list[str] = []
                if inc_ans:
                    u_ans = str(item.get("userAnswer") or "").strip()
                    u_imgs = add_images_md(item.get("images") or [], q_counter, "ans", "我的作答照") if item.get("images") else []
                    if u_ans or u_imgs:
                        ans_parts.append("**我的原错答：**")
                        if u_ans:
                            ans_parts.append(_md_code_fence(u_ans, meta["language"]) if meta["isCode"] else u_ans)
                        ans_parts.extend(u_imgs)
                        ans_parts.append("")
                if inc_fb and str(item.get("feedback") or "").strip():
                    ans_parts.append("**批改要点：**")
                    ans_parts.append(str(item.get("feedback") or "").strip())
                    ans_parts.append("")
                if inc_sol and str(item.get("standardSolution") or "").strip():
                    ans_parts.append("**标准解答：**")
                    sol_txt = str(item.get("standardSolution") or "").strip()
                    ans_parts.append(_md_code_fence(sol_txt, meta["language"]) if meta["isCode"] and "```" not in sol_txt and "\n" in sol_txt else sol_txt)
                    ans_parts.append("")
                if inc_note and str(item.get("note") or "").strip():
                    ans_parts.append(f"**避坑笔记：** {str(item.get('note') or '').strip()}")
                    ans_parts.append("")
                if inc_rev and isinstance(item.get("reviews"), list) and item["reviews"]:
                    ans_parts.append(f"**历次复习记录（{len(item['reviews'])} 次）：**")
                    for r_idx, rev in enumerate(reversed(item["reviews"]), start=1):
                        if not isinstance(rev, dict):
                            continue
                        r_date = str(rev.get("date") or "")
                        r_out = "独立做对" if rev.get("outcome") == "correct" else ("算错/卡住" if rev.get("outcome") == "retry" else str(rev.get("outcome") or ""))
                        r_ans = str(rev.get("answer") or "").strip()
                        ans_parts.append(f"- {r_date} · {r_out}" + (f"：{r_ans[:200]}" if r_ans and not meta["isCode"] else ""))
                        if r_ans and meta["isCode"]:
                            ans_parts.append(_md_code_fence(r_ans, meta["language"]))
                        r_imgs = add_images_md(rev.get("reviewImages") or [], q_counter, f"rev{r_idx}", "重做照")
                        ans_parts.extend(r_imgs)
                    ans_parts.append("")

                if ans_parts:
                    if mode == "review":
                        lines.extend(ans_parts)
                    else:
                        block = [f"### 第 {q_counter} 题 · {source_title}{num_label}（{subj_name}）", ""] + ans_parts
                        appendix_blocks.append(block)

                lines.append("---")
                lines.append("")

    if mode == "practice" and appendix_blocks:
        lines.append("## 参考答案与复盘附录")
        lines.append("")
        for block in appendix_blocks:
            lines.extend(block)
            lines.append("---")
            lines.append("")

    md_bytes = ("\n".join(lines).rstrip() + "\n").encode("utf-8")
    if not collected_images:
        return md_bytes, "text/markdown; charset=utf-8", "md"

    safe_root = re.sub(r'[\\/:*?"<>|]+', "_", str(title or "错题本导出").strip())[:48] or "错题本导出"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as zf:
        zf.writestr(f"{safe_root}/错题本.md", md_bytes)
        for rel_path, raw_bytes in collected_images:
            zf.writestr(f"{safe_root}/{rel_path}", raw_bytes)
    return buf.getvalue(), "application/zip", "zip"


def build_backup_archive(output: Path) -> dict[str, Any]:
    papers = list_papers()
    drafts = read_json_file(DRAFTS_PATH, {})
    mistakes = read_json_file(MISTAKES_PATH, [])
    files, missing = [], []
    theme_files: list[str] = []
    size = 0
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        for url in sorted(_collect_all_referenced_files(mistakes=mistakes, drafts=drafts)):
            target = uploaded_file(url)
            if target is None:
                missing.append(str(url).removeprefix("/files/"))
                continue
            files.append(target.name)
            size += target.stat().st_size
            if size > MAX_ARCHIVE_BYTES:
                raise ValueError("附件超过 1 GiB。可直接备份本机 data 目录。")
            archive.write(target, arcname=f"files/{target.name}", compress_type=zipfile.ZIP_STORED)
        for kind in THEME_KINDS:
            tdir = theme_dir_for(kind)
            if not tdir.is_dir():
                continue
            for tf in sorted(tdir.iterdir(), key=lambda p: p.name.lower()):
                if not tf.is_file():
                    continue
                try:
                    fname = validate_theme_filename(tf.name)
                    raw_css = tf.read_bytes()
                    if not raw_css or len(raw_css) > MAX_THEME_CSS_BYTES:
                        continue
                except Exception:
                    continue
                size += len(raw_css)
                if size > MAX_ARCHIVE_BYTES:
                    raise ValueError("归档数据超过 1 GiB。可直接备份本机 data 目录。")
                rel_theme = f"{kind}/{fname}"
                theme_files.append(rel_theme)
                archive.writestr(f"themes/{rel_theme}", raw_css, compress_type=zipfile.ZIP_DEFLATED)
        manifest = {
            "format": BACKUP_ARCHIVE_FORMAT, "version": 1, "createdAt": int(time.time() * 1000),
            "state": read_json_file(STATE_PATH, None), "papers": papers, "drafts": drafts,
            "attempts": read_attempts(), "mistakes": mistakes,
            "snapHistory": read_json_file(SNAP_HISTORY_PATH, []),
            "files": files, "missingFiles": missing,
            "themeFiles": theme_files,
        }
        encoded = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
        if size + len(encoded) > MAX_ARCHIVE_BYTES:
            raise ValueError("归档数据超过 1 GiB。可直接备份本机 data 目录。")
        archive.writestr("manifest.json", encoded)
    return {"filesCount": len(files), "missingFiles": missing}


def restore_backup(backup: dict[str, Any], archive: zipfile.ZipFile | None = None) -> str:
    expected_format = BACKUP_ARCHIVE_FORMAT if archive else BACKUP_FORMAT
    if backup.get("format") != expected_format or backup.get("version") != 1:
        raise ValueError("不支持的备份格式或版本")
    state = backup.get("state")
    if state is not None:
        validate_planner_state(state)
    papers, drafts, attempts, mistakes, files = (
        backup.get("papers"), backup.get("drafts"), backup.get("attempts"),
        backup.get("mistakes"), backup.get("files"),
    )
    if (
        not isinstance(papers, list) or not isinstance(drafts, dict) or not isinstance(attempts, dict)
        or not isinstance(mistakes, list) or not isinstance(files, list if archive else dict)
        or any(not isinstance(row, dict) for row in [*papers, *drafts.values(), *attempts.values(), *mistakes])
    ):
        raise ValueError("备份缺少试卷、作答、错题或附件")
    has_theme_manifest = archive is not None and ("themeFiles" in backup)
    raw_theme_files = backup.get("themeFiles") if has_theme_manifest else []
    validated_theme_files: list[tuple[str, str]] = []
    if has_theme_manifest:
        if not isinstance(raw_theme_files, list):
            raise ValueError("备份内的主题清单格式无效")
        for item in raw_theme_files:
            if not isinstance(item, str) or "/" not in item:
                raise ValueError("备份包含无效主题路径")
            kind_part, fname_part = item.split("/", 1)
            if kind_part not in THEME_KINDS:
                raise ValueError("备份包含未知主题分类")
            clean_fname = validate_theme_filename(fname_part)
            if clean_fname != fname_part:
                raise ValueError("备份包含无效主题文件名")
            validated_theme_files.append((kind_part, clean_fname))
    previous = DATA_DIR.with_name(f"{DATA_DIR.name}.before-restore-{uuid.uuid4().hex[:10]}")
    with tempfile.TemporaryDirectory(prefix=".zju-restore-", dir=DATA_DIR.parent) as tmp:
        staged = Path(tmp) / DATA_DIR.name
        (staged / PAPERS_DIR.name).mkdir(parents=True)
        (staged / FILES_DIR.name).mkdir()
        (staged / "themes" / "colors").mkdir(parents=True, exist_ok=True)
        (staged / "themes" / "layouts").mkdir(parents=True, exist_ok=True)
        for paper in papers:
            pid = paper.get("id")
            if (
                not isinstance(pid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", pid)
                or not isinstance(paper.get("questions"), list)
                or any(not isinstance(question, dict) for question in paper["questions"])
            ):
                raise ValueError("备份包含无效试卷 ID")
            target = staged / PAPERS_DIR.name / f"{pid}.json"
            if target.exists():
                raise ValueError("备份包含重复试卷 ID")
            write_json_file(target, paper)
        if any(not isinstance(name, str) or not ATTACHMENT_NAME.fullmatch(name) for name in files):
            raise ValueError("备份包含无效附件名称")
        if archive is not None:
            archive_names = archive.namelist()
            expected_names = {
                "manifest.json",
                *(f"files/{name}" for name in files),
                *(f"themes/{k}/{fn}" for k, fn in validated_theme_files),
            }
            if len(archive_names) != len(expected_names) or set(archive_names) != expected_names:
                raise ValueError("备份内的附件清单与实际文件不一致")
        for name in files:
            target = staged / FILES_DIR.name / name
            if archive is not None:
                with archive.open(f"files/{name}") as stream, target.open("wb") as handle:
                    header = stream.read(24)
                    detected = detect_magic_type(header)
                    if not detected or ALLOWED_MAGIC_EXTS[Path(name).suffix][0] != detected[1]:
                        raise ValueError(f"备份附件内容与扩展名不匹配：{name}")
                    handle.write(header)
                    shutil.copyfileobj(stream, handle)
                continue
            encoded = files[name]
            if not isinstance(encoded, str):
                raise ValueError("备份包含无效附件名称")
            raw = base64.b64decode(encoded, validate=True)
            detected = detect_magic_type(raw)
            if not detected or ALLOWED_MAGIC_EXTS[Path(name).suffix][0] != detected[1]:
                raise ValueError(f"备份附件内容与扩展名不匹配：{name}")
            target.write_bytes(raw)
        if archive is not None and has_theme_manifest:
            for k, fn in validated_theme_files:
                with archive.open(f"themes/{k}/{fn}") as stream:
                    raw_theme = stream.read(MAX_THEME_CSS_BYTES + 1)
                if len(raw_theme) > MAX_THEME_CSS_BYTES:
                    raise ValueError(f"备份主题文件超过体积上限：{k}/{fn}")
                clean_css = validate_theme_css(raw_theme.decode("utf-8"))
                (staged / "themes" / k / fn).write_bytes(clean_css.encode("utf-8"))
        elif THEMES_DIR.is_dir():
            shutil.copytree(THEMES_DIR, staged / "themes", dirs_exist_ok=True)
        if state is not None:
            old_state = read_json_file(STATE_PATH, None)
            state["revision"] = max(int(state.get("revision") or 0), int((old_state or {}).get("revision") or 0)) + 1
            write_json_file(staged / STATE_PATH.name, state)
        write_json_file(staged / DRAFTS_PATH.name, drafts)
        write_json_file(staged / ATTEMPTS_PATH.name, attempts)
        write_json_file(staged / MISTAKES_PATH.name, mistakes)
        snap_hist = backup.get("snapHistory")
        if isinstance(snap_hist, list):
            write_json_file(staged / SNAP_HISTORY_PATH.name, [r for r in snap_hist if isinstance(r, dict)][:MAX_SNAP_HISTORY])
        if CONFIG_PATH.is_file():
            shutil.copy2(CONFIG_PATH, staged / CONFIG_PATH.name)
        release_std_log()
        try:
            DATA_DIR.rename(previous)
            try:
                staged.rename(DATA_DIR)
            except OSError:
                previous.rename(DATA_DIR)
                raise
        finally:
            reopen_std_log()
    return previous.name


MATH_LATEX_FORMAT = (
    r"中文说明用普通文本，分式、上下标、积分、极限、不等式等数学表达式用 LaTeX。"
    r"行内公式用 \(...\)，独立公式用 \[...\]；不要用 Markdown 代码块包裹公式。"
    r"JSON 字符串中的每个反斜杠都要写成两个，包括公式定界符。"
    r'例如 "prompt": "计算 \\[\\int_0^1 \\frac{x}{1+x^2}\\,\\mathrm{d}x\\]。"'
)


def build_generate_prompt(body: dict[str, Any]) -> list[dict[str, Any]]:
    subject = str(body.get("subject", "calc"))
    kind = str(body.get("courseKind", ""))
    topics = str(body.get("topics", "")).strip() or "综合核心考点"
    difficulty = str(body.get("difficulty", "浙大期末标准"))
    q_count = max(1, min(12, int(body.get("questionCount", 5))))
    duration = max(15, min(180, int(body.get("durationMins", 60))))
    hint = str(body.get("customHint", "")).strip()
    sample_ref = str(body.get("sampleRef", "")).strip()

    subj_desc = {
        "calc": "浙江大学《微积分(甲) I》（5学分，校内理工大类微积分期中/期末风格，注重极限、导数、不定积分/定积分计算与中值定理/不等式证明）",
        "python": "浙江大学《Python 程序设计》（3学分，校内 PTA 与期末真题风格，覆盖基础语法与复合数据类型、函数、类与对象、文件读写与异常处理；贴合大一课堂，非算法竞赛风）",
        "chem": "浙江大学《普化实验(乙)》期末理论考（包含实验原理判断、操作规范、误差偏大/偏小分析、试剂配制与安全处理）",
        "cet4": "大学英语四级 CET-4（包含段落翻译、选词填空或仔细阅读理解训练）",
    }.get(subject, str(body.get("courseName") or subject))

    schema_note = """请严格只输出一个合法 JSON 对象（不要任何多余解释），格式如下：
{
  "title": "试卷标题",
  "subject": "%s",
  "durationMins": %d,
  "totalScore": 100,
  "questions": [
    {
      "id": "q1",
      "type": "math|code|short",
      "score": 20,
      "prompt": "完整题目描述",
      "answerKey": "标准答案与核心推导/代码",
      "rubric": "分步给分标准",
      "starterCode": "",
      "testCases": [{"input": "输入样例", "expectedOutput": "精确输出样例"}]
    }
  ]
}""" % (subject, duration)

    if subject == "python" or kind in ("python", "c"):
        is_c = kind == "c"
        mix_note = (
            f"本次共 {q_count} 题："
            + (
                f"前 1–2 题可设为 \"short\"（{'C/C++ 程序阅读、指针/数组/复杂度辨析' if is_c else '读程序写结果、切片/深浅拷贝、可变与不可变对象参数传递/可变默认参数/LEGB 作用域、lambda/map/filter 与内置函数(enumerate/sorted/zip/all/any/isinstance)、简单递归追踪、类属性与实例属性易错辨析（严格限定在学生指定考点内，不得超纲）'}），其余设为 \"code\"（PTA 编程题），总分严格 100；除非补充说明要求纯编程。"
                if q_count >= 3
                else "可全部设为 \"code\"（PTA 编程题），或 1 题 \"short\" + 1 题 \"code\"，总分严格 100。"
            )
        )
        lang_rule = (
            "    2. C 语言用标准 <stdio.h>，C++ 用 <iostream>（可在 question 对象加上 \"language\": \"c\" 或 \"cpp\"）；若为函数接口题可提供 starterCode 与 judgeCode（用 /* STUDENT_CODE */ 占位）；\n"
            if is_c
            else (
                "    2. 禁止出现 import sys / sys.stdin.read() / if __name__ == '__main__': main() 这类竞赛样板，直接用普通 input() 和 print()，starterCode 必须留空字符串 \"\"（除非题目明确是函数补全题）；\n"
                "    3. 严格按学生指定的「重点考察考点」命题，禁止超纲：若考点仅限基础语法与复合数据类型，则不要出自定义类、文件读写或复杂函数接口；若考点包含函数（含 4 类参数、return 多值、lambda/map/filter、enumerate/sorted/zip/all/any/isinstance、简单递归）或类与对象，可命制对应的函数接口/调用题、简单递归题或 class 实现与对象操作题（如 __init__、方法、对象列表排序/统计），且均通过标准 input()/print() 验证；\n"
            )
        )
        tc_num = 3 if is_c else 4
        extra = (
            f"{mix_note}\n"
            "  * 对于 \"code\" 编程题：\n"
            "    1. prompt 必须按【题目描述】【输入格式】【输出格式】【输入样例】【输出样例】五段清晰写出，绝不能写“输入输出示例见 testCases”；\n"
            f"{lang_rule}"
            f"    {tc_num}. 给出 2–3 组精确 testCases（字符串），且第 1 组必须与 prompt 中的【输入样例】【输出样例】完全一致。\n"
            "  * 对于 \"short\" 题：testCases 设为空数组 []，starterCode 设为 \"\"。"
        )
    elif subject == "calc" or kind == "math":
        paper_style = "浙大《微积分(甲) I》" if subject == "calc" else subj_desc
        extra = (
            f"共 {q_count} 题，所有题目 type 设为 \"math\"，starterCode 为 \"\"，testCases 为 []。\n"
            f"  * 按 {paper_style} 所学考点命题。题干直接给出条件和问题，考点以学生指定的范围为准。\n"
            "  * 包含基本概念、计算或推导、适当的综合题，覆盖范围与指定强度一致。\n"
            "  * rubric 必须写明分步给分点（如：关键步骤 5 分、中间推导 8 分、结果 7 分），方便按步骤批改。"
        )
    elif subject == "chem":
        extra = (
            "所有题目 type 设为 \"short\"，starterCode 为 \"\"，testCases 为 []。\n"
            "  * 覆盖判断改错、实验操作原因、误差偏大/偏小分析与数据计算，rubric 写清采分关键词。"
        )
    else:
        extra = "所有题目 type 设为 \"short\"，starterCode 为 \"\"，testCases 为 []，rubric 写清采分标准。"

    sample_block = (
        f"\n- 【高优先级参考样题（请严格模仿其命题口吻、题干长度、难度与设问方式，但必须重新命制新题，禁止照抄原文）】：\n{sample_ref}\n"
        if sample_ref
        else ""
    )

    if subject == "python" or kind in ("python", "c"):
        format_note = (
            "程序代码、输入输出样例和测试用例保留原始格式（禁用 LaTeX 包裹代码或 IO）；"
            "仅在题目文字描述需要表达时间复杂度或数学约束时可用 \\\\(...\\\\) 书写公式。"
        )
    elif subject == "cet4":
        format_note = "正文、答案与评分标准保持规范中英文纯文本排版。"
    else:
        format_note = f"题干、标准解答和评分标准统一排版。{MATH_LATEX_FORMAT}"
    user_prompt = (
        f"请为浙江大学本科生命制一份真实校内考场风格的限时模拟试卷：\n"
        f"- 学科：{subj_desc}\n"
        f"- 重点考察考点：{topics}\n"
        f"- 难度要求：{difficulty}\n"
        f"- 题量：恰好 {q_count} 题，各题 score 之和严格等于 100\n"
        f"- 补充说明：{hint or '紧扣浙大校内考试与历年卷高频陷阱'}\n"
        f"- 题型与命题规范：\n  {extra}"
        f"{sample_block}\n"
        f"- 格式要求：{format_note} answerKey 与 rubric 简明扼要，写清关键步骤与最终答案，确保输出完整合法 JSON。\n\n"
        f"{schema_note}"
    )

    return [
        {"role": "system", "content": "你是严谨的浙江大学课程命题助教，熟悉浙大本科理工、农医及通识课程校内真题与 PTA 编程风格，严禁出成脱离课堂的竞赛题，只输出合法 JSON。"},
        {"role": "user", "content": user_prompt},
    ]


def build_grade_messages(body: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    paper_title = str(body.get("paperTitle", "模拟测验"))
    subject = str(body.get("subject", "calc"))
    total_score = body.get("totalScore", 100)
    questions = body.get("questions") or []
    answers = body.get("answers") or {}
    paper_file_url = str(body.get("paperFileUrl", ""))
    sheet_pages = body.get("answerSheetImages") or []
    whole_pdf = bool(body.get("wholePdf"))
    pdf_pages_arg = body.get("pdfPages") or []
    selected_spec = str(body.get("selectedSpec") or "").strip()
    if not isinstance(sheet_pages, list):
        raise ValueError("答题卡页必须按顺序提供")

    has_images = False
    content_parts: list[dict[str, Any]] = []
    format_note = f"  公式、推导与参考解答使用同一排版。{MATH_LATEX_FORMAT}\n" if subject not in ("python", "cet4") and body.get("courseKind") not in ("python", "c") else ""

    if whole_pdf:
        spec_line = f"  * 学生本次指定只做题目范围：{selected_spec}（如答题卡只写了其中部分题，仅就学生作答或指定的题逐题评分，不要给未指定且未做的题记 0 分）。\n" if selected_spec else "  * 请对照原卷图片与学生答题卡/文字作答，识别学生实际作答的每一道题并逐题按步骤评分。\n"
        intro = (
            f"请批改这份浙江大学学生的【原卷直考】模拟测验（未预先拆题，请直接从原卷图读取题干与原卷分值）：\n"
            f"- 试卷：{paper_title}（学科：{subject}）\n"
            f"- 批改要求：\n"
            f"{spec_line}"
            f"  1. 按原卷标注的题号（如 一.1、二.3、1、2）和原卷分值（若原卷未标分值，按常规题型估分，如填空/选择 4-5 分，大题 10-12 分）逐题分步批改；\n"
            f"  2. 每个 items 条目必须包含：qId（如 q1, q2...）、number（原卷题号）、full（该题满分）、got（得分或 null）、sourcePage（该题在原卷的第几页，从 1 开始）、promptSummary（用中文和 LaTeX 简明抄录原题题干，方便录入错题本）、answerSheetPages（作答所在答题卡页码数组）、topic、errorType（错因标签：correct 时填 \"\"; 编程类从 {ERROR_TYPES_CODE} 选，数理/通用类从 {ERROR_TYPES_MATH} 选）、steps、feedback、standardSolution、isMistake；\n"
            f"{format_note}"
            f"  3. 严格只输出一个合法 JSON 对象：\n"
            f'{{"totalScore": 数字, "maxScore": 数字, "summary": "总体评价与提分建议", "weakPoints": ["薄弱点1", "薄弱点2"], '
            f'"items": [{{"qId": "q1", "number": "一.1", "sourcePage": 1, "promptSummary": "原题题干", "got": 数字或null, "full": 数字, "status": "correct|partial|wrong|pending", "feedback": "具体扣分点", "standardSolution": "清晰标准解答", "topic": "一个短考点名称", "errorType": "", "answerSheetPages": [1], "steps": [{{"label": "关键步骤", "got": 3, "full": 5, "reason": "依据"}}], "isMistake": true}}]}}'
        )
    else:
        sheet_note = (
            "  整张答题卡是学生的作答。先对应试卷题号和 qId，再逐题评分。同一道题写在不同页时要合起来读；"
            "该题单独上传的图片或文字是补充材料。答题卡页码和题号是两回事。"
            "无法辨认题号或笔迹、缺失答题页、无法对应到题目或看不到原题而无法判断时，got 填 null，status 填 pending，"
            "在反馈里说明需核对的内容。已确认留白的题计 0 分，能看清的答案按评分标准给分。"
            "每个 items 条目都填写准确的 qId 和 answerSheetPages（本题作答所在页码数组，从 1 开始，没用到答题卡时填 []）。\n"
            if sheet_pages else ""
        )
        sheet_item_fields = ', "answerSheetPages": [1]' if sheet_pages else ""
        intro = (
            f"请批改这份浙江大学学生的模拟测验：\n"
            f"- 试卷：{paper_title}（学科：{subject}，满分：{total_score}）\n"
            f"- 批改要求：\n"
            f"  1. 数学与公式推导类题务必**按步骤给分**，如果学生上传了手写推导图片，请仔细识别图片中的每一步计算与符号，指出具体错在哪一步；\n"
            f"  2. 编程题请结合本地测试用例运行结果与代码逻辑、边界条件（空输入/0/负数/复杂度）给出综合得分与改进建议；非满分题请填写 errorType（编程题从 {ERROR_TYPES_CODE} 选，数理/通用题从 {ERROR_TYPES_MATH} 选，满分填 \"\"）；\n"
            f"{format_note}"
            f"{sheet_note}"
            f"  3. 严格只输出一个合法 JSON 对象：\n"
            f'{{"totalScore": 数字, "maxScore": {total_score}, "summary": "总体评价与提分建议", "weakPoints": ["薄弱点1", "薄弱点2"], '
            f'"items": [{{"qId": "q1", "got": 数字或null, "full": 数字, "status": "correct|partial|wrong|pending", "feedback": "具体扣分点", "standardSolution": "清晰标准解答", "topic": "一个短考点名称", "errorType": "", "steps": [{{"label": "关键步骤", "got": 3, "full": 5, "reason": "可与作答对照的依据"}}], "isMistake": true{sheet_item_fields}}}]}}'
        )
    content_parts.append({"type": "text", "text": intro})

    # If the imported paper itself is an image, attach it first
    paper_img_data = file_to_data_url(paper_file_url)
    if paper_img_data:
        has_images = True
        content_parts.append({"type": "text", "text": "【参考原卷图片】"})
        content_parts.append({"type": "image_url", "image_url": {"url": paper_img_data}})
    if paper_file_url.endswith(".pdf"):
        if whole_pdf:
            total_pages, _ = pdf_info(paper_file_url)
            chosen_pages = {int(p) for p in pdf_pages_arg if str(p).isdigit() and 1 <= int(p) <= total_pages}
            page_numbers = chosen_pages or set(range(1, min(total_pages, 12) + 1))
        else:
            page_numbers = {int(q.get("sourcePage") or 0) for q in questions} - {0}
        if page_numbers:
            for number, url in pdf_page_images(paper_file_url, page_numbers).items():
                has_images = True
                content_parts.append({"type": "text", "text": f"【参考原卷 PDF 第 {number} 页】"})
                content_parts.append({"type": "image_url", "image_url": {"url": url}})

    for page_no, url in enumerate(sheet_pages, start=1):
        image = url if isinstance(url, str) and url.startswith("data:image/") else file_to_data_url(str(url))
        if not image:
            raise ValueError(f"答题卡第 {page_no} 页无法读取，请重新上传该页")
        has_images = True
        content_parts.append({"type": "text", "text": f"【学生答题卡，第 {page_no} / {len(sheet_pages)} 页】"})
        content_parts.append({"type": "image_url", "image_url": {"url": image}})

    attached_q_paper_imgs: set[str] = {paper_file_url} if paper_file_url else set()
    attached_q_pdf_pages: set[tuple[str, int]] = set()
    for idx, q in enumerate(questions, start=1):
        qid = str(q.get("id", f"q{idx}"))
        ans_obj = answers.get(qid) or {}
        ans_text = str(ans_obj.get("text", "")).strip()
        py_summary = str(ans_obj.get("pythonRunSummary", "")).strip()
        imgs = ans_obj.get("images") or []
        ref_imgs = q.get("refImages") or []

        source_note = f"对应原卷 PDF 第 {q['sourcePage']} 页\n" if q.get("sourcePage") else ""
        q_block = (
            f"\n--- 第 {q.get('number') or idx} 题（ID: {qid}，满分: {q.get('score', 20)}） ---\n"
            f"{source_note}"
            f"题目：{q.get('prompt', '')}\n"
            f"参考答案/评分标准：{q.get('answerKey', '')} | {q.get('rubric', '')}\n"
            f"学生文字/代码作答：\n{ans_text or ('（请按题号查看整张答题卡及本题附图）' if sheet_pages else '（未填写文字，请查看附图或视为未作答）')}\n"
        )
        if py_summary:
            q_block += f"本地 Python 测试运行结果：{py_summary}\n"
        content_parts.append({"type": "text", "text": q_block})

        q_paper_url = str(q.get("paperFileUrl") or "").strip()
        q_source_page = int(q.get("sourcePage") or 0)
        if q_paper_url and q_paper_url != paper_file_url:
            if q_paper_url.endswith(".pdf") and q_source_page > 0 and has_pymupdf():
                if (q_paper_url, q_source_page) not in attached_q_pdf_pages:
                    attached_q_pdf_pages.add((q_paper_url, q_source_page))
                    for num, url in pdf_page_images(q_paper_url, {q_source_page}).items():
                        has_images = True
                        content_parts.append({"type": "text", "text": f"[第 {idx} 题原卷 PDF 第 {num} 页]"})
                        content_parts.append({"type": "image_url", "image_url": {"url": url}})
            elif q_paper_url not in attached_q_paper_imgs:
                q_paper_img = file_to_data_url(q_paper_url)
                if q_paper_img:
                    attached_q_paper_imgs.add(q_paper_url)
                    has_images = True
                    content_parts.append({"type": "text", "text": f"[第 {idx} 题原卷图片]"})
                    content_parts.append({"type": "image_url", "image_url": {"url": q_paper_img}})

        for ref_idx, ref_url in enumerate(ref_imgs, start=1):
            resolved_ref = ref_url if (isinstance(ref_url, str) and ref_url.startswith("data:image/")) else file_to_data_url(str(ref_url))
            if resolved_ref:
                has_images = True
                content_parts.append({"type": "text", "text": f"[第 {idx} 题原题截图 #{ref_idx}]"})
                content_parts.append({"type": "image_url", "image_url": {"url": resolved_ref}})

        for img_idx, img_url in enumerate(imgs, start=1):
            resolved_img = img_url if (isinstance(img_url, str) and img_url.startswith("data:image/")) else file_to_data_url(str(img_url))
            if resolved_img:
                has_images = True
                content_parts.append({"type": "text", "text": f"[第 {idx} 题学生手写/截图作答 #{img_idx}]"})
                content_parts.append({"type": "image_url", "image_url": {"url": resolved_img}})

    messages = [
        {"role": "system", "content": "你是严谨细心的浙江大学课程阅卷助教，擅长数学与理工推导按步骤给分（含识别手写图片）、Python/C/C++ 代码边界审查及实验简答采分核对。请只输出合法 JSON。"},
        {"role": "user", "content": content_parts if has_images else "\n".join(p["text"] for p in content_parts)},
    ]
    return messages, has_images


def _is_rate_limit_error(msg: str) -> bool:
    low = str(msg or "").lower()
    return (
        "http 429" in low
        or "rate limit" in low
        or "too many requests" in low
        or ("429" in low and ("limit" in low or "quota" in low or "频" in low or "限流" in low))
    )


def _normalize_snap_images(raw_list: Any, max_pages: int = 30) -> list[str]:
    if not isinstance(raw_list, list):
        return []
    saved: list[str] = []
    for raw in raw_list[:max_pages]:
        if not isinstance(raw, str):
            continue
        url = raw.strip()
        if url.startswith("data:image/"):
            fname, _ = save_data_url_to_file(url, allow_pdf=False, reuse=True)
            saved.append(f"/files/{fname}")
        elif url.startswith("/files/") and file_to_data_url(url):
            saved.append(url)
    return saved


def _clean_page_list(raw: Any, total: int) -> list[int]:
    if total <= 0 or not isinstance(raw, list):
        return []
    seen: set[int] = set()
    out: list[int] = []
    for val in raw:
        try:
            num = int(val)
        except (TypeError, ValueError):
            continue
        if 1 <= num <= total and num not in seen:
            seen.add(num)
            out.append(num)
    out.sort()
    return out


def build_snap_index_messages(
    body: dict[str, Any],
    answer_urls: list[str],
    question_urls: list[str],
    ref_urls: list[str],
) -> list[dict[str, Any]]:
    subject = str(body.get("subject") or "calc").strip()
    course_name = str(body.get("courseName") or subject).strip()
    note = str(body.get("note") or "").strip()[:120]
    note_line = f"- 作业备注：{note}\n" if note else ""

    intro = (
        f"你正在执行【拍照批改 · 阶段 1/2：快速建索引】任务（学科：{course_name}）。\n"
        f"{note_line}"
        f"当前共提供：原题图 {len(question_urls)} 页、学生作答图 {len(answer_urls)} 页、参考答案图 {len(ref_urls)} 页。\n"
        "请只完成「识别题号与页码映射」，【不要】在这一步详细解题或批改，以保持输出紧凑快速：\n"
        "1. 扫描所有学生作答图（及可选的原题图/参考答案图），识别学生作答的每一道题（支持 1 到 40+ 题，支持同页手抄题干+过程，也支持题答分离）。\n"
        "2. 若同一道证明题或计算题跨越多页，请务必把所有相关页码都放进该题的 answerPages 数组（如 [2, 3]）。\n"
        "3. 若上传了原题图或参考答案图，请尽量对应填好每题所在的 questionPages 和 refPages（1 开始的页码数组，未上传则填 []）。\n"
        "4. 为每道题标注 isProof（是否为证明/推导/大题）与 10-25 字的 brief（简明题意或题型，便于后续核对）。\n"
        "5. 严格只输出一个合法 JSON 对象，不要包含任何额外文字：\n"
        '{"summaryHint": "简要概括作业内容与题量", "items": [{"qId": "s1", "number": "1", "answerPages": [1], "questionPages": [1], "refPages": [], "isProof": true, "brief": "用中值定理证明不等式"}]}'
    )
    parts: list[dict[str, Any]] = [{"type": "text", "text": intro}]
    for i, url in enumerate(question_urls, start=1):
        data_url = file_to_data_url(url)
        if data_url:
            parts.append({"type": "text", "text": f"【原题图 · 第 {i} / {len(question_urls)} 页】"})
            parts.append({"type": "image_url", "image_url": {"url": data_url}})
    for i, url in enumerate(answer_urls, start=1):
        data_url = file_to_data_url(url)
        if data_url:
            parts.append({"type": "text", "text": f"【学生作答图 · 第 {i} / {len(answer_urls)} 页】"})
            parts.append({"type": "image_url", "image_url": {"url": data_url}})
    for i, url in enumerate(ref_urls, start=1):
        data_url = file_to_data_url(url)
        if data_url:
            parts.append({"type": "text", "text": f"【参考答案图 · 第 {i} / {len(ref_urls)} 页】"})
            parts.append({"type": "image_url", "image_url": {"url": data_url}})

    return [
        {"role": "system", "content": "你是严谨高效的高校理工科作业索引助手，擅长快速辨认多页手写作业的题号、跨页衔接关系与题答页码对应。只输出合法 JSON。"},
        {"role": "user", "content": parts},
    ]


def build_snap_batch_messages(
    body: dict[str, Any],
    batch_items: list[dict[str, Any]],
    answer_urls: list[str],
    question_urls: list[str],
    ref_urls: list[str],
) -> tuple[list[dict[str, Any]], dict[str, list[int]]]:
    subject = str(body.get("subject") or "calc").strip()
    course_name = str(body.get("courseName") or subject).strip()
    note = str(body.get("note") or "").strip()[:120]
    correction_note = str(body.get("correctionNote") or "").strip()[:1500]
    is_code_snap = subject in ("python", "c") or str(body.get("courseKind") or "") in ("python", "c") or bool(re.search(r"python|c语言|c\\+\\+|程序设计|编程", course_name, re.I))
    err_choices = "、".join(ERROR_TYPES_CODE if is_code_snap else ERROR_TYPES_MATH)
    format_note = f"- 公式排版：{MATH_LATEX_FORMAT}\n" if subject not in ("python", "cet4") else ""

    ans_set: set[int] = set()
    q_set: set[int] = set()
    ref_set: set[int] = set()
    missing_ans = False
    missing_q = False
    missing_ref = False

    for it in batch_items:
        ap = _clean_page_list(it.get("answerPages"), len(answer_urls))
        qp = _clean_page_list(it.get("questionPages"), len(question_urls))
        rp = _clean_page_list(it.get("refPages"), len(ref_urls))
        if ap:
            ans_set.update(ap)
        else:
            missing_ans = True
        if qp:
            q_set.update(qp)
        elif question_urls:
            missing_q = True
        if rp:
            ref_set.update(rp)
        elif ref_urls:
            missing_ref = True

    if not ans_set or missing_ans:
        ans_set.update(range(1, min(len(answer_urls), 6) + 1))
    if question_urls and (not q_set or (missing_q and len(question_urls) <= 3)):
        q_set.update(range(1, min(len(question_urls), 3) + 1))
    if ref_urls and (not ref_set or (missing_ref and len(ref_urls) <= 3)):
        ref_set.update(range(1, min(len(ref_urls), 3) + 1))

    used_ans = sorted(ans_set)
    used_q = sorted(q_set)
    used_ref = sorted(ref_set)

    item_lines = []
    for it in batch_items:
        qid = str(it.get("qId") or "")
        num = str(it.get("number") or qid)
        ap = _clean_page_list(it.get("answerPages"), len(answer_urls))
        qp = _clean_page_list(it.get("questionPages"), len(question_urls))
        rp = _clean_page_list(it.get("refPages"), len(ref_urls))
        brief = str(it.get("brief") or "").strip()
        kind_tag = "证明/大题" if it.get("isProof") else "计算/常规题"
        item_lines.append(
            f"  - qId={qid}，题号={num}（{kind_tag}），作答页={ap or used_ans}，原题页={qp}，参考答案页={rp}，摘要={brief or '见图'}"
        )

    corr_block = (
        f"\n【学生补充纠偏说明】\n{correction_note}\n"
        "请优先采信学生指出的手写字迹或题干条件，重新严密审查本题逻辑与每一步推导。\n"
        if correction_note
        else ""
    )
    note_line = f"- 作业备注：{note}\n" if note else ""

    intro = (
        f"请严谨批改以下这批浙江大学课程手写作业（学科：{course_name}，本批共 {len(batch_items)} 题）：\n"
        f"{note_line}"
        f"{corr_block}"
        "本批需要批改的题目清单：\n"
        + "\n".join(item_lines)
        + "\n\n批改要求：\n"
        "1. 仅批改上述清单中的题目，并保持每个条目的 qId、number 与清单一致。\n"
        "2. status 只能取以下四值之一：\n"
        '   - "correct"：最终结论与关键推导/证明逻辑完全正确无漏洞；此时请保持精炼——feedback 用 1-2 句话肯定思路与结论，errorStep 留空 ""，standardSolution 留空 ""（节省篇幅）。\n'
        '   - "partial"：主干思路基本对，但有小计算失误、漏边界讨论或遗漏定理前提条件。\n'
        '   - "wrong"：核心推导有逻辑错误、循环论证、充分必要方向颠倒或关键计算错误。\n'
        '   - "uncertain"：笔迹模糊/被裁切或缺少原题关键条件导致无法确定对错；请在 feedback 明确指出哪处需要学生补充确认。\n'
        "3. 对于证明题与多步推导题，务必逐步骤严格审查：定理前提条件（连续/可微/单调/定义域/分母非零/归纳奠基）、逻辑方向、放缩方向与边界情形。\n"
        f"4. 对于 partial / wrong / uncertain 题目，必须填写清晰的 promptSummary（含 LaTeX 的完整题干，方便一键入错题本）、errorStep（精确指出错在哪一步或漏了什么条件）、errorType（从 [{err_choices}] 中选最贴切的一项，correct 时留空）、feedback（改进建议）、standardSolution（严谨完整的标准证明/解答）、topic（简短考点标签，如“中值定理”）。\n"
        f"{format_note}"
        "5. 严格只输出一个合法 JSON 对象：\n"
        '{"items": [{"qId": "s1", "number": "1", "status": "correct|partial|wrong|uncertain", "promptSummary": "简明完整题干", "errorStep": "出错步骤（correct 时留空）", "errorType": "", "feedback": "批改结论与提示", "standardSolution": "完整标准证明/解答（correct 时留空）", "topic": "短考点标签", "answerPages": [1], "questionPages": [1]}]}'
    )

    parts: list[dict[str, Any]] = [{"type": "text", "text": intro}]
    for p in used_q:
        data_url = file_to_data_url(question_urls[p - 1])
        if data_url:
            parts.append({"type": "text", "text": f"【原题图 · 第 {p} 页】"})
            parts.append({"type": "image_url", "image_url": {"url": data_url}})
    for p in used_ans:
        data_url = file_to_data_url(answer_urls[p - 1])
        if data_url:
            parts.append({"type": "text", "text": f"【学生作答图 · 第 {p} 页】"})
            parts.append({"type": "image_url", "image_url": {"url": data_url}})
    for p in used_ref:
        data_url = file_to_data_url(ref_urls[p - 1])
        if data_url:
            parts.append({"type": "text", "text": f"【参考答案图 · 第 {p} 页】"})
            parts.append({"type": "image_url", "image_url": {"url": data_url}})

    messages = [
        {"role": "system", "content": "你是极其严谨的浙江大学数学与理工科阅卷教授，擅长逐步骤审查手写证明题与多步推导，精准捕捉隐蔽前提漏洞与符号失误。请严格只输出合法 JSON。"},
        {"role": "user", "content": parts},
    ]
    return messages, {"answerPages": used_ans, "questionPages": used_q, "refPages": used_ref}


def _normalize_snap_batch_result(
    raw_reply: str,
    batch_items: list[dict[str, Any]],
    ans_count: int,
    q_count: int,
) -> list[dict[str, Any]]:
    parsed = strip_thinking_and_extract_json(raw_reply)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("items"), list):
        raise RuntimeError("AI 返回的批次批改 JSON 格式异常，请重试该批")
    raw_items = [it for it in parsed["items"] if isinstance(it, dict)]
    by_qid = {str(it.get("qId")): it for it in raw_items if it.get("qId")}
    by_num = {str(it.get("number")).strip(): it for it in raw_items if str(it.get("number") or "").strip()}

    out: list[dict[str, Any]] = []
    for idx, req_item in enumerate(batch_items):
        qid = str(req_item.get("qId") or f"s{idx + 1}")
        num = str(req_item.get("number") or qid).strip()
        matched = by_qid.get(qid) or by_num.get(num)
        if matched is None and len(raw_items) == len(batch_items):
            matched = raw_items[idx]
        if not matched:
            out.append({
                "qId": qid,
                "number": num,
                "status": "uncertain",
                "promptSummary": str(req_item.get("brief") or "").strip(),
                "errorStep": "",
                "feedback": "AI 本批次未返回该题批改结论，请点击「纠偏重批本题」重试。",
                "standardSolution": "",
                "topic": "",
                "errorType": "",
                "answerPages": _clean_page_list(req_item.get("answerPages"), ans_count),
                "questionPages": _clean_page_list(req_item.get("questionPages"), q_count),
            })
            continue
        status = str(matched.get("status") or "uncertain").strip().lower()
        if status not in ("correct", "partial", "wrong", "uncertain"):
            status = "uncertain"
        ans_pages = _clean_page_list(matched.get("answerPages"), ans_count) or _clean_page_list(req_item.get("answerPages"), ans_count)
        q_pages = _clean_page_list(matched.get("questionPages"), q_count) or _clean_page_list(req_item.get("questionPages"), q_count)
        out.append({
            "qId": qid,
            "number": str(matched.get("number") or num).strip()[:24],
            "status": status,
            "promptSummary": str(matched.get("promptSummary") or matched.get("prompt") or req_item.get("brief") or "").strip()[:3000],
            "errorStep": "" if status == "correct" else str(matched.get("errorStep") or "").strip()[:1500],
            "feedback": str(matched.get("feedback") or "").strip()[:4000],
            "standardSolution": "" if status == "correct" else str(matched.get("standardSolution") or "").strip()[:8000],
            "topic": str(matched.get("topic") or "").strip()[:100],
            "errorType": "" if status == "correct" else _normalize_error_type(matched.get("errorType")),
            "answerPages": ans_pages,
            "questionPages": q_pages,
        })
    return out


class MobileUploadManager:
    """Ephemeral LAN upload-only server for transferring handwritten answer photos from a phone."""

    TTL_SEC = 900
    MAX_PHOTOS = 25
    MAX_PHOTO_BYTES = 20 * 1024 * 1024

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.server: ThreadingHTTPServer | None = None
        self.port: int = 0
        self.token: str = ""
        self.expires_at: float = 0.0
        self.paper_title: str = ""
        self.targets: list[dict[str, str]] = []
        self.photos: list[dict[str, Any]] = []
        self.acknowledged = 0

    @staticmethod
    def lan_ips() -> list[str]:
        ips: list[str] = []
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("10.255.255.255", 1))
                ip = s.getsockname()[0]
                if ip and not ip.startswith(("127.", "169.254.")):
                    ips.append(ip)
        except OSError:
            pass
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if ip and not ip.startswith(("127.", "169.254.")) and ip not in ips:
                    ips.append(ip)
        except OSError:
            pass
        return ips

    def _stop_locked(self) -> None:
        srv = self.server
        self.server = None
        self.port = 0
        self.token = ""
        self.expires_at = 0.0
        if srv is not None:
            threading.Thread(target=lambda: (srv.shutdown(), srv.server_close()), daemon=True).start()

    def stop(self, token: str | None = None) -> None:
        with self.lock:
            if token and self.token and not secrets.compare_digest(token, self.token):
                return
            self._stop_locked()

    def _active_locked(self, token: str) -> bool:
        return bool(self.server and self.token and time.time() <= self.expires_at and secrets.compare_digest(token, self.token))

    def receipt(self, token: str, through: int | None = None) -> dict[str, Any]:
        with self.lock:
            active = self._active_locked(token)
            if active and through is not None:
                self.acknowledged = max(self.acknowledged, min(len(self.photos), through))
            return {"ok": True, "active": active, "received": self.acknowledged if active else 0}

    def finish(self, token: str) -> bool:
        with self.lock:
            if not self._active_locked(token):
                return True
            if self.acknowledged < len(self.photos):
                return False
            self._stop_locked()
            return True

    def start(self, paper_title: str, targets: list[dict[str, str]]) -> dict[str, Any]:
        manager = self

        class MobileHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def _send(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _valid_token(self, req_token: str) -> bool:
                with manager.lock:
                    return manager._active_locked(req_token)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if not parsed.path.startswith("/u/"):
                    self._send(404, b"Not found", "text/plain; charset=utf-8")
                    return
                req_token = parsed.path[3:].strip("/")
                if "receipt" in urllib.parse.parse_qs(parsed.query):
                    data = json.dumps(manager.receipt(req_token)).encode("utf-8")
                    self._send(200, data, "application/json; charset=utf-8")
                    return
                if not self._valid_token(req_token):
                    self._send(404, "传图通道已过期或已关闭，请在电脑端重新打开二维码。".encode("utf-8"), "text/plain; charset=utf-8")
                    return
                with manager.lock:
                    title_esc = html_mod.escape(manager.paper_title or "模拟考场答题卡")
                    opts = "".join(
                        f'<option value="{html_mod.escape(str(t.get("id", "sheet")))}">{html_mod.escape(str(t.get("label", "整张答题卡")))}</option>'
                        for t in (manager.targets or [{"id": "sheet", "label": "整张答题卡"}])
                    )
                page = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>手机传答题照 · ZJU 学习工作台</title>
<style>[hidden]{{display:none!important}}body{{font-family:system-ui,-apple-system,sans-serif;max-width:520px;margin:0 auto;padding:18px;background:#f7f8fa;color:#111827}}
.card{{background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:16px}}h1{{font-size:17px;margin:0 0 6px}}
.sub{{font-size:13px;color:#6b7280;margin:0 0 14px}}select,label.btn,button.send{{display:block;width:100%;box-sizing:border-box;padding:12px;border-radius:10px;font-size:15px;border:none}}
select{{border:1px solid #d1d5db;background:#fff;margin-bottom:10px}}label.btn{{background:#eef2ff;color:#1d4ed8;text-align:center;font-weight:600;cursor:pointer;border:1px solid #c7d2fe}}
button.send{{position:sticky;bottom:env(safe-area-inset-bottom,0px);z-index:2;min-height:44px;background:#2557d6;color:#fff;font-weight:600;margin-top:12px;cursor:pointer}}button.send:disabled{{opacity:.5;cursor:not-allowed}}
#log{{margin-top:12px;font-size:13px;line-height:1.6}}#thumbs{{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}}
.item{{box-sizing:border-box;flex:1 1 140px;min-width:0;max-width:100%;border:1px solid #e5e7eb;border-radius:8px;padding:7px;background:#f9fafb;text-align:center}}
.item img{{width:94px;height:94px;object-fit:contain;display:block;margin:0 auto 4px;background:#fff;border-radius:4px}}
.mtag{{font-size:11px;color:#1d4ed8;margin-bottom:3px;font-weight:600}}
.mini{{min-height:44px;min-width:44px;font-size:13px;padding:6px;border:1px solid #d1d5db;background:#fff;border-radius:7px;margin:0;cursor:pointer}}
.mini:disabled{{opacity:.5}}
.phone-photo-actions{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:4px}}
.phone-photo-actions button{{min-width:0}}
.crop-controls{{display:flex;align-items:center;gap:5px;flex-wrap:wrap}}
#cropScanMode{{width:auto;min-height:44px;margin:0;padding:5px 7px}}
html:has(#cropModal[open]){{overflow:hidden;overscroll-behavior:none}}
#cropModal{{position:fixed;inset:0;width:100%;max-width:100%;height:100vh;height:100dvh;max-height:100%;margin:0;border:0;background:#152033;display:none;flex-direction:column;padding:12px;box-sizing:border-box}}
#cropModal[open]{{display:flex}}#cropModal::backdrop{{background:#142033}}.crop-head{{display:flex;justify-content:space-between;align-items:center;color:#fff;margin-bottom:8px;gap:8px;flex-wrap:wrap}}
.crop-stage{{position:relative;flex:1;min-height:0;display:flex;align-items:center;justify-content:center;overflow:hidden;touch-action:none;user-select:none}}
#cropCanvas{{max-width:100%;max-height:100%;display:block;border-radius:4px}}#cropSvg{{position:absolute;inset:0;width:100%;height:100%;touch-action:none}}
.crop-bar{{display:flex;gap:8px;margin-top:10px}}.crop-bar button{{flex:1;padding:11px;border-radius:9px;border:none;font-size:14px;font-weight:600;cursor:pointer}}
.c-sec{{background:#334155;color:#fff}}.c-pri{{background:#2563eb;color:#fff}}
:root{{color-scheme:light;--phone-bg:#f7f8fa;--phone-surface:#fff;--phone-panel:#f2f4f7;--phone-text:#111827;--phone-secondary:#4b5563;--phone-border:#818c9c;--phone-accent:#2557d6}}
@media(prefers-color-scheme:dark){{
  :root{{color-scheme:dark;--phone-bg:#0d1117;--phone-surface:#131922;--phone-panel:#19212c;--phone-text:#e6edf3;--phone-secondary:#a7b2c3;--phone-border:#697b93;--phone-accent:#60a5fa}}
}}
body{{background:var(--phone-bg);color:var(--phone-text)}}
.card,.item img{{background:var(--phone-surface)}}
.card,.item,.mini,select,label.btn{{border-color:var(--phone-border)}}
.item{{background:var(--phone-panel)}}
.sub,#log,#receiptStatus{{color:var(--phone-secondary)}}
#receiptStatus{{font-size:13px;line-height:1.6;margin-top:6px}}
.mtag{{color:var(--phone-accent);overflow-wrap:anywhere}}
.mini,select,label.btn{{background:var(--phone-surface);color:var(--phone-text)}}
button.send,.c-pri{{background:var(--phone-text);color:var(--phone-bg)}}
button:focus-visible,select:focus-visible,label.btn:focus-within{{outline:2px solid var(--phone-accent);outline-offset:2px}}
</style></head>
<body><div class="card"><h1>传答题照片到电脑</h1><p class="sub">{title_esc}</p>
<label style="font-size:13px;color:var(--phone-secondary);display:block;margin-bottom:4px">上传位置</label><select id="t">{opts}</select>
<label style="font-size:13px;color:var(--phone-secondary);display:block;margin-bottom:4px">扫描增强</label>
<select id="scanMode"><option value="color" selected>彩色扫描（自动减淡阴影）</option><option value="bw">黑白扫描</option><option value="original">保留原片色彩</option></select>
<label class="btn">拍照或从相册选图（可多选）<input id="f" type="file" accept="image/*" multiple hidden disabled></label>
<p class="sub" id="phoneLimit">每次扫码最多传 25 张。选图时会记录该组的上传位置。</p>
<div id="thumbs"></div>
<button id="sendBtn" class="send" type="button" hidden>确认上传到电脑</button>
<div id="log" role="status">正在初始化传图…</div><div id="receiptStatus" role="status"></div></div>
<dialog id="cropModal" aria-labelledby="cropHeadTitle"><div class="crop-head"><strong id="cropHeadTitle">拖动四角框选答题纸并拉正</strong><div class="crop-controls"><button id="cropAuto" type="button" class="mini">一键找边</button><button id="cropReset" type="button" class="mini">重置四角</button><button id="cropRotateLeft" type="button" class="mini">左转</button><button id="cropRotateRight" type="button" class="mini">右转</button><button id="cropOriginal" type="button" class="mini">查看原片</button><button id="cropUseOriginal" type="button" class="mini">恢复原片</button><select id="cropScanMode" aria-label="扫描模式"><option value="original">保留色彩</option><option value="color">彩色扫描</option><option value="bw">黑白扫描</option></select></div></div>
<div class="crop-stage" id="cropStage"><canvas id="cropCanvas"></canvas><svg id="cropSvg"></svg></div>
<div class="crop-bar"><button id="cropCancel" type="button" class="c-sec">取消</button><button id="cropApply" type="button" class="c-pri">应用照片编辑</button></div></dialog>
<script>
const f=document.getElementById('f'),t=document.getElementById('t'),scanSel=document.getElementById('scanMode'),log=document.getElementById('log'),thumbs=document.getElementById('thumbs'),sendBtn=document.getElementById('sendBtn');
const cropModal=document.getElementById('cropModal'),cropCanvas=document.getElementById('cropCanvas'),cropSvg=document.getElementById('cropSvg'),cropStage=document.getElementById('cropStage'),cropHeadTitle=document.getElementById('cropHeadTitle');
const MODE_NAMES={{color:'彩色扫描',bw:'黑白扫描',original:'原片色彩'}};
let staged=[],sending=false,processing=false,photoSequence=0,cropIdx=-1,cropRot=0,cropCompare=false,cropRenderVersion=0,cropQuad=[[0,0],[1,0],[1,1],[0,1]],dragCorner=-1,cropBase=null;
function defQuad(){{return [[0,0],[1,0],[1,1],[0,1]];}}
function isFullQuad(q){{return !q||q.every((p,i)=>Math.abs(p[0]-[0,1,1,0][i])<0.005&&Math.abs(p[1]-[0,0,1,1][i])<0.005);}}
function solveHomography(dw,dh,sq){{
  const dq=[[0,0],[dw,0],[dw,dh],[0,dh]],A=[];
  for(let i=0;i<4;i++){{
    const [dx,dy]=dq[i],[sx,sy]=sq[i];
    A.push([dx,dy,1,0,0,0,-dx*sx,-dy*sx,sx]);
    A.push([0,0,0,dx,dy,1,-dx*sy,-dy*sy,sy]);
  }}
  for(let c=0;c<8;c++){{
    let mx=c;for(let r=c+1;r<8;r++)if(Math.abs(A[r][c])>Math.abs(A[mx][c]))mx=r;
    [A[c],A[mx]]=[A[mx],A[c]];
    const pv=A[c][c]||1e-9;
    for(let r=c+1;r<8;r++){{const k=A[r][c]/pv;for(let j=c;j<=8;j++)A[r][j]-=k*A[c][j];}}
  }}
  const h=new Array(8).fill(0);
  for(let r=7;r>=0;r--){{let s=A[r][8];for(let j=r+1;j<8;j++)s-=A[r][j]*h[j];h[r]=s/(A[r][r]||1e-9);}}
  return h;
}}
function __createScanCore(){{
  const clamp=(v,lo,hi)=>v<lo?lo:v>hi?hi:v;
  function dilH(src,w,h,r){{
    const dst=new Float32Array(w*h);
    for(let y=0;y<h;y++){{const row=y*w;for(let x=0;x<w;x++){{
      const x0=x>r?x-r:0,x1=x+r<w?x+r:w-1;let mx=src[row+x0];
      for(let k=x0+1;k<=x1;k++){{const v=src[row+k];if(v>mx)mx=v;}}dst[row+x]=mx;
    }}}}return dst;
  }}
  function dilV(src,w,h,r){{
    const dst=new Float32Array(w*h);
    for(let y=0;y<h;y++){{const y0=y>r?y-r:0,y1=y+r<h?y+r:h-1,row=y*w;for(let x=0;x<w;x++){{
      let mx=src[y0*w+x];for(let k=y0+1;k<=y1;k++){{const v=src[k*w+x];if(v>mx)mx=v;}}dst[row+x]=mx;
    }}}}return dst;
  }}
  function blur(src,w,h,r){{
    const tmp=new Float32Array(w*h),dst=new Float32Array(w*h);
    for(let y=0;y<h;y++){{const row=y*w;for(let x=0;x<w;x++){{
      const x0=x>r?x-r:0,x1=x+r<w?x+r:w-1;let s=0;for(let k=x0;k<=x1;k++)s+=src[row+k];tmp[row+x]=s/(x1-x0+1);
    }}}}
    for(let y=0;y<h;y++){{const y0=y>r?y-r:0,y1=y+r<h?y+r:h-1,cnt=y1-y0+1,row=y*w;for(let x=0;x<w;x++){{
      let s=0;for(let k=y0;k<=y1;k++)s+=tmp[k*w+x];dst[row+x]=s/cnt;
    }}}}return dst;
  }}
  function dilBin(src,w,h,r){{
    const tmp=new Uint8Array(w*h),dst=new Uint8Array(w*h),rp=new Int32Array(w+1),cp=new Int32Array(h+1);
    for(let y=0;y<h;y++){{const row=y*w;rp[0]=0;for(let x=0;x<w;x++)rp[x+1]=rp[x]+src[row+x];
      for(let x=0;x<w;x++){{const x0=x>r?x-r:0,x1=x+r<w?x+r:w-1;tmp[row+x]=rp[x1+1]>rp[x0]?1:0;}}
    }}
    for(let x=0;x<w;x++){{cp[0]=0;for(let y=0;y<h;y++)cp[y+1]=cp[y]+tmp[y*w+x];
      for(let y=0;y<h;y++){{const y0=y>r?y-r:0,y1=y+r<h?y+r:h-1;dst[y*w+x]=cp[y1+1]>cp[y0]?1:0;}}
    }}return dst;
  }}
  function morph3(src,w,h,dil){{
    const dst=new Uint8Array(w*h);
    for(let y=0;y<h;y++){{const y0=y>0?y-1:0,y1=y+1<h?y+1:h-1;for(let x=0;x<w;x++){{
      const x0=x>0?x-1:0,x1=x+1<w?x+1:w-1;let val=dil?0:1;
      outer:for(let yy=y0;yy<=y1;yy++){{const rr=yy*w;for(let xx=x0;xx<=x1;xx++){{
        const v=src[rr+xx];if(dil?v===1:v===0){{val=dil?1:0;break outer;}}
      }}}}dst[y*w+x]=val;
    }}}}return dst;
  }}
  function applyScanRGBA(rgba,w,h,mode){{
    if(mode==='original')return {{strength:1.0,label:'原图'}};
    const n=w*h,maxDim=Math.max(w,h),scale=maxDim>180?180/maxDim:1,dw=Math.max(8,Math.round(w*scale)),dh=Math.max(8,Math.round(h*scale)),dn=dw*dh;
    let dsR=new Float32Array(dn),dsG=new Float32Array(dn),dsB=new Float32Array(dn),dsC=new Float32Array(dn);
    for(let y=0;y<h;y++){{const dy=Math.min(dh-1,Math.floor(y*dh/h)),row=y*w,dr=dy*dw;for(let x=0;x<w;x++){{
      const dx=Math.min(dw-1,Math.floor(x*dw/w)),p=(row+x)*4,q=dr+dx;
      dsR[q]+=rgba[p];dsG[q]+=rgba[p+1];dsB[q]+=rgba[p+2];dsC[q]+=1;
    }}}}
    for(let i=0;i<dn;i++){{const c=dsC[i]||1;dsR[i]/=c;dsG[i]/=c;dsB[i]/=c;}}
    const rMax=Math.max(2,Math.round(Math.max(dw,dh)*0.025)),rBlur=Math.max(2,Math.round(Math.max(dw,dh)*0.018));
    dsR=blur(blur(dilV(dilH(dsR,dw,dh,rMax),dw,dh,rMax),dw,dh,rBlur),dw,dh,rBlur);
    dsG=blur(blur(dilV(dilH(dsG,dw,dh,rMax),dw,dh,rMax),dw,dh,rBlur),dw,dh,rBlur);
    dsB=blur(blur(dilV(dilH(dsB,dw,dh,rMax),dw,dh,rMax),dw,dh,rBlur),dw,dh,rBlur);
    const histBg=new Int32Array(256);
    for(let i=0;i<dn;i++)histBg[clamp(Math.round(0.299*dsR[i]+0.587*dsG[i]+0.114*dsB[i]),0,255)]++;
    const pct=(hArr,tot,p)=>{{const tg=Math.max(1,Math.floor(tot*p));let a=0;for(let b=0;b<256;b++){{a+=hArr[b];if(a>=tg)return b;}}return 255;}};
    const bgSpan=pct(histBg,dn,0.90)-pct(histBg,dn,0.10),bgP50=pct(histBg,dn,0.50);
    const normR=new Uint8Array(n),normG=new Uint8Array(n),normB=new Uint8Array(n),inkL=new Float32Array(n),histInk=new Int32Array(256);
    let colInk=0;
    for(let y=0;y<h;y++){{
      const fy=(y+0.5)*dh/h-0.5,y0=clamp(Math.floor(fy),0,dh-1),y1=Math.min(dh-1,y0+1),wy=clamp(fy-y0,0,1),r0=y0*dw,r1=y1*dw,row=y*w;
      for(let x=0;x<w;x++){{
        const fx=(x+0.5)*dw/w-0.5,x0=clamp(Math.floor(fx),0,dw-1),x1=Math.min(dw-1,x0+1),wx=clamp(fx-x0,0,1);
        const w00=(1-wx)*(1-wy),w10=wx*(1-wy),w01=(1-wx)*wy,w11=wx*wy,i00=r0+x0,i10=r0+x1,i01=r1+x0,i11=r1+x1;
        const br=Math.max(24,dsR[i00]*w00+dsR[i10]*w10+dsR[i01]*w01+dsR[i11]*w11);
        const bgc=Math.max(24,dsG[i00]*w00+dsG[i10]*w10+dsG[i01]*w01+dsG[i11]*w11);
        const bb=Math.max(24,dsB[i00]*w00+dsB[i10]*w10+dsB[i01]*w01+dsB[i11]*w11);
        const idx=row+x,p=idx*4,nr=clamp(rgba[p]*255/br,0,255),ng=clamp(rgba[p+1]*255/bgc,0,255),nb=clamp(rgba[p+2]*255/bb,0,255);
        normR[idx]=Math.round(nr);normG[idx]=Math.round(ng);normB[idx]=Math.round(nb);
        const nl=0.299*nr+0.587*ng+0.114*nb,mx=nr>ng?(nr>nb?nr:nb):(ng>nb?ng:nb),mn=nr<ng?(nr<nb?nr:nb):(ng<nb?ng:nb),ch=mx-mn;
        const il=Math.max(0,nl-Math.max(0,ch-26)*0.55);if(ch>38&&il<185)colInk++;inkL[idx]=il;histInk[clamp(Math.round(il),0,255)]++;
      }}
    }}
    const M=clamp(pct(histInk,n,0.005),0,150),colPct=colInk/n*100;
    let kStr=1.0,label='标准去背透';
    if(bgSpan>=22||bgP50<155){{kStr=1.45;label='强阴影文档';}}else if(M>=115){{kStr=1.12;label='浅铅笔文档';}}else if(colPct>=0.4){{label='彩笔笔记';}}
    const W1=w+1,S1=new Float64Array(W1*(h+1)),S2=new Float64Array(W1*(h+1));
    for(let y=0;y<h;y++){{let s1=0,s2=0;const sr=y*w,pr=y*W1,cr=(y+1)*W1;for(let x=0;x<w;x++){{
      const v=inkL[sr+x];s1+=v;s2+=v*v;S1[cr+x+1]=S1[pr+x+1]+s1;S2[cr+x+1]=S2[pr+x+1]+s2;
    }}}}
    const half=clamp(Math.round(Math.min(w,h)*0.024),10,28),meanArr=new Float32Array(n),stdArr=new Float32Array(n),histStd=new Int32Array(256);
    for(let y=0;y<h;y++){{const y0=y>half?y-half:0,y1=y+half<h-1?y+half:h-1,r0=y0*W1,r1=(y1+1)*W1,row=y*w;for(let x=0;x<w;x++){{
      const x0=x>half?x-half:0,x1=x+half<w-1?x+half:w-1,area=(y1-y0+1)*(x1-x0+1);
      const sum1=S1[r1+x1+1]-S1[r0+x1+1]-S1[r1+x0]+S1[r0+x0],sum2=S2[r1+x1+1]-S2[r0+x1+1]-S2[r1+x0]+S2[r0+x0];
      const m=sum1/area,s=Math.sqrt(Math.max(0,sum2/area-m*m)),idx=row+x;meanArr[idx]=m;stdArr[idx]=s;histStd[Math.min(255,Math.round(s))]++;
    }}}}
    const Smax=Math.max(18,pct(histStd,n,0.995)),kStrong=clamp(0.36/kStr,0.20,0.56),kWeak=kStrong*0.50,dipG=Math.max(10,(255-M)*0.10);
    const strong=new Uint8Array(n),weak=new Uint8Array(n),tWeakArr=new Float32Array(n);
    for(let i=0;i<n;i++){{
      const m=meanArr[i],s=stdArr[i],v=inkL[i],ratio=s/Smax,mm=m-M;
      const tS=(1-kStrong)*m+kStrong*M+kStrong*ratio*mm,tW=(1-kWeak)*m+kWeak*M+kWeak*ratio*mm;tWeakArr[i]=tW;
      const drop=m-v;if(v<tS&&drop>(m>218?dipG:2))strong[i]=1;if(v<tW&&(m<=218||drop>dipG*0.45))weak[i]=1;
    }}
    const seed=new Uint8Array(n);
    for(let y=0;y<h;y++){{const y0=y>0?y-1:0,y1=y+1<h?y+1:h-1,row=y*w;for(let x=0;x<w;x++){{
      const idx=row+x;if(!strong[idx])continue;const x0=x>0?x-1:0,x1=x+1<w?x+1:w-1;let sc=0,wc=0;
      for(let yy=y0;yy<=y1;yy++){{const rr=yy*w;for(let xx=x0;xx<=x1;xx++){{sc+=strong[rr+xx];wc+=weak[rr+xx];}}}}
      if(sc>=2||wc>=4)seed[idx]=1;
    }}}}
    const keep=dilBin(seed,w,h,clamp(Math.round(Math.min(w,h)*0.004),2,5)),isBw=mode==='bw',gam=isBw?0.58:0.65,bp=clamp(M*0.9,0,120);
    for(let i=0;i<n;i++){{
      const p=i*4;if(!keep[i]||inkL[i]>=tWeakArr[i]){{rgba[p]=rgba[p+1]=rgba[p+2]=255;continue;}}
      const tW=tWeakArr[i],a=Math.pow(clamp((tW-inkL[i])/Math.max(18,(tW-bp)*0.62),0,1),gam);
      if(isBw){{rgba[p]=rgba[p+1]=rgba[p+2]=Math.round(255*(1-a));}}
      else{{
        const nr=normR[i],ng=normG[i],nb=normB[i],nl=0.299*nr+0.587*ng+0.114*nb;
        const mx=nr>ng?(nr>nb?nr:nb):(ng>nb?ng:nb),mn=nr<ng?(nr<nb?nr:nb):(ng<nb?ng:nb),ch=mx-mn;
        const cL=ch>24?Math.min(110,ch*0.95):0,sb=ch>24?1.35:1.0;
        rgba[p]=Math.round(255-a*(255-clamp(cL+(nr-nl)*sb,0,245)));
        rgba[p+1]=Math.round(255-a*(255-clamp(cL+(ng-nl)*sb,0,245)));
        rgba[p+2]=Math.round(255-a*(255-clamp(cL+(nb-nl)*sb,0,245)));
      }}
    }}
    const ls=new Uint8Array(n);for(let i=0;i<n;i++){{const p=i*4;ls[i]=Math.round(0.299*rgba[p]+0.587*rgba[p+1]+0.114*rgba[p+2]);}}
    for(let y=0;y<h;y++){{const y0=y>0?y-1:0,y1=y+1<h?y+1:h-1,row=y*w;for(let x=0;x<w;x++){{
      const idx=row+x;if(ls[idx]>=255)continue;const x0=x>0?x-1:0,x1=x+1<w?x+1:w-1;let dc=0;
      for(let yy=y0;yy<=y1;yy++){{const rr=yy*w;for(let xx=x0;xx<=x1;xx++)if(ls[rr+xx]<215)dc++;}}
      if(dc<=1){{const p=idx*4;rgba[p]=rgba[p+1]=rgba[p+2]=255;}}
    }}}}
    return {{strength:kStr,label}};
  }}
  function autoDetectQuadRGBA(rgba,w,h){{
    const full={{quad:[[0,0],[1,0],[1,1],[0,1]],found:false}};if(w<32||h<32)return full;
    const sc=Math.max(w,h)>240?240/Math.max(w,h):1;
    const dw=Math.max(24,Math.round(w*sc)),dh=Math.max(24,Math.round(h*sc)),dn=dw*dh;
    const sL=new Float32Array(dn),sC=new Float32Array(dn),cnt=new Int32Array(dn);
    for(let y=0;y<h;y++){{const dy=Math.min(dh-1,Math.floor(y*dh/h)),row=y*w,dr=dy*dw;for(let x=0;x<w;x++){{
      const dx=Math.min(dw-1,Math.floor(x*dw/w)),p=(row+x)*4,q=dr+dx,r=rgba[p],g=rgba[p+1],b=rgba[p+2];
      sL[q]+=0.299*r+0.587*g+0.114*b;const mx=r>g?(r>b?r:b):(g>b?g:b),mn=r<g?(r<b?r:b):(g<b?g:b);sC[q]+=mx-mn;cnt[q]++;
    }}}}
    const dL=new Uint8Array(dn),dC=new Uint8Array(dn);for(let i=0;i<dn;i++){{const c=cnt[i]||1;dL[i]=Math.round(sL[i]/c);dC[i]=Math.round(sC[i]/c);}}
    const bx=Math.max(1,Math.round(dw*0.04)),by=Math.max(1,Math.round(dh*0.04)),cx0=Math.floor(dw*0.25),cx1=Math.ceil(dw*0.75),cy0=Math.floor(dh*0.25),cy1=Math.ceil(dh*0.75);
    const hB=new Int32Array(256),hC=new Int32Array(256),hCC=new Int32Array(256);let cB=0,cC=0;
    for(let y=0;y<dh;y++){{const row=y*dw;for(let x=0;x<dw;x++){{const i=row+x;
      if(x<bx||x>=dw-bx||y<by||y>=dh-by){{hB[dL[i]]++;cB++;}}
      if(x>=cx0&&x<cx1&&y>=cy0&&y<cy1){{hC[dL[i]]++;hCC[dC[i]]++;cC++;}}
    }}}}
    const pct=(hA,tot,p)=>{{const tg=Math.max(1,Math.floor(tot*p));let a=0;for(let b=0;b<256;b++){{a+=hA[b];if(a>=tg)return b;}}return 255;}};
    const b25=pct(hB,cB,0.25),c60=pct(hC,cC,0.60),cc50=pct(hCC,cC,0.50);if(b25>=c60-22||c60<90)return full;
    const pT=b25*0.45+c60*0.55,chk=cc50<35;let mask=new Uint8Array(dn);
    for(let i=0;i<dn;i++)if(dL[i]>=pT&&(!chk||dC[i]<75))mask[i]=1;
    mask=morph3(morph3(morph3(morph3(mask,dw,dh,false),dw,dh,true),dw,dh,true),dw,dh,false);
    const vis=new Uint8Array(dn),q=new Int32Array(dn);let best=null,bArea=0;
    for(let sy=cy0;sy<cy1;sy++)for(let sx=cx0;sx<cx1;sx++){{
      const st=sy*dw+sx;if(!mask[st]||vis[st])continue;let hd=0,tl=0;q[tl++]=st;vis[st]=1;
      while(hd<tl){{const c=q[hd++],x=c%dw,y=(c-x)/dw;
        if(x>0&&mask[c-1]&&!vis[c-1]){{vis[c-1]=1;q[tl++]=c-1;}}
        if(x+1<dw&&mask[c+1]&&!vis[c+1]){{vis[c+1]=1;q[tl++]=c+1;}}
        if(y>0&&mask[c-dw]&&!vis[c-dw]){{vis[c-dw]=1;q[tl++]=c-dw;}}
        if(y+1<dh&&mask[c+dw]&&!vis[c+dw]){{vis[c+dw]=1;q[tl++]=c+dw;}}
      }}
      if(tl>bArea){{bArea=tl;best=q.slice(0,tl);}}
    }}
    const ar=bArea/dn;if(!best||ar<0.18||ar>0.95)return full;
    let tl=[0,0],mS=1e9,tr=[0,0],xD=-1e9,br=[0,0],xS=-1e9,bl=[0,0],mD=1e9;
    for(let i=0;i<best.length;i++){{const idx=best[i],x=idx%dw,y=(idx-x)/dw,s=x+y,df=x-y;
      if(s<mS){{mS=s;tl=[x,y];}}if(df>xD){{xD=df;tr=[x,y];}}if(s>xS){{xS=s;br=[x,y];}}if(df<mD){{mD=df;bl=[x,y];}}
    }}
    const rq=[tl,tr,br,bl].map(([px,py])=>[px/(dw-1),py/(dh-1)]),mcx=(rq[0][0]+rq[1][0]+rq[2][0]+rq[3][0])/4,mcy=(rq[0][1]+rq[1][1]+rq[2][1]+rq[3][1])/4;
    const quad=rq.map(([px,py])=>[clamp(px+(px>=mcx?0.008:-0.008),0,1),clamp(py+(py>=mcy?0.008:-0.008),0,1)]);
    for(let i=0;i<4;i++){{const p1=quad[i],p2=quad[(i+1)%4],p3=quad[(i+2)%4];if((p2[0]-p1[0])*(p3[1]-p2[1])-(p2[1]-p1[1])*(p3[0]-p2[0])<=0.002)return full;}}
    let qa=0;for(let i=0;i<4;i++){{const p1=quad[i],p2=quad[(i+1)%4];qa+=p1[0]*p2[1]-p2[0]*p1[1];}}qa=Math.abs(qa)*0.5;
    if(qa<0.18||qa>0.96||quad.every((p,i)=>Math.abs(p[0]-[0,1,1,0][i])<0.018&&Math.abs(p[1]-[0,0,1,1][i])<0.018))return full;
    return {{quad,found:true}};
  }}
  return {{applyScanRGBA,autoDetectQuadRGBA}};
}}
const __syncScan=__createScanCore();
let __scanWorker=null,__scanWorkerSeq=0;const __scanWorkerPending=new Map();
function __getScanWorker(){{
  if(__scanWorker||typeof Worker==='undefined'||typeof Blob==='undefined')return __scanWorker;
  try{{
    const code='const __core=('+__createScanCore.toString()+')();\\n'+
      'self.onmessage=function(e){{\\n'+
      '  const d=e.data;\\n'+
      '  try{{\\n'+
      '    const rgba=new Uint8ClampedArray(d.buf);\\n'+
      '    if(d.op===\"quad\"){{const res=__core.autoDetectQuadRGBA(rgba,d.w,d.h);self.postMessage({{id:d.id,ok:true,quad:res.quad,found:res.found}});}}\\n'+
      '    else{{const prof=__core.applyScanRGBA(rgba,d.w,d.h,d.mode);self.postMessage({{id:d.id,ok:true,buf:d.buf,prof}},[d.buf]);}}\\n'+
      '  }}catch(err){{self.postMessage({{id:d.id,ok:false,err:String(err)}});}}\\n'+
      '}};';
    __scanWorker=new Worker(URL.createObjectURL(new Blob([code],{{type:'application/javascript'}})));
    __scanWorker.onmessage=e=>{{const h=__scanWorkerPending.get(e.data.id);if(!h)return;__scanWorkerPending.delete(e.data.id);if(e.data.ok)h.res(e.data);else h.rej(new Error(e.data.err||'Worker failed'));}};
    __scanWorker.onerror=err=>{{for(const h of __scanWorkerPending.values())h.rej(err);__scanWorkerPending.clear();__scanWorker=null;}};
  }}catch(_e){{__scanWorker=null;}}
  return __scanWorker;
}}
function applyScan(canvas,mode){{
  if(mode==='original')return {{strength:1.0,label:'原图'}};
  const ctx=canvas.getContext('2d'),im=ctx.getImageData(0,0,canvas.width,canvas.height);
  const prof=__syncScan.applyScanRGBA(im.data,canvas.width,canvas.height,mode);
  ctx.putImageData(im,0,0);return prof;
}}
function autoDetectDocQuad(canvas){{
  if(canvas.width<32||canvas.height<32)return {{quad:defQuad(),found:false}};
  const im=canvas.getContext('2d').getImageData(0,0,canvas.width,canvas.height);
  return __syncScan.autoDetectQuadRGBA(im.data,canvas.width,canvas.height);
}}
async function applyScanAsync(canvas,mode){{
  if(mode==='original')return {{strength:1.0,label:'原图'}};
  const wk=__getScanWorker();if(!wk)return applyScan(canvas,mode);
  const w=canvas.width,h=canvas.height,ctx=canvas.getContext('2d'),im=ctx.getImageData(0,0,w,h),buf=im.data.buffer;
  const id=++__scanWorkerSeq;
  try{{
    const res=await new Promise((res,rej)=>{{__scanWorkerPending.set(id,{{res,rej}});wk.postMessage({{id,op:'scan',w,h,mode,buf}},[buf]);}});
    ctx.putImageData(new ImageData(new Uint8ClampedArray(res.buf),w,h),0,0);
    return res.prof;
  }}catch(_e){{return applyScan(canvas,mode);}}
}}
async function autoDetectDocQuadAsync(canvas){{
  const w=canvas.width,h=canvas.height;if(w<32||h<32)return {{quad:defQuad(),found:false}};
  const wk=__getScanWorker();if(!wk)return autoDetectDocQuad(canvas);
  const buf=canvas.getContext('2d').getImageData(0,0,w,h).data.buffer,id=++__scanWorkerSeq;
  try{{
    const res=await new Promise((res,rej)=>{{__scanWorkerPending.set(id,{{res,rej}});wk.postMessage({{id,op:'quad',w,h,buf}},[buf]);}});
    return {{quad:res.quad,found:res.found}};
  }}catch(_e){{return autoDetectDocQuad(canvas);}}
}}
async function renderRotBase(src,rot){{
  const img=new Image();img.src=src;await img.decode();
  const s=Math.max(img.naturalWidth,img.naturalHeight),k=Math.min(1,2200/s);
  const w=Math.round(img.naturalWidth*k),h=Math.round(img.naturalHeight*k);
  const c=document.createElement('canvas'),swap=rot%2===1;
  c.width=swap?h:w;c.height=swap?w:h;
  const ctx=c.getContext('2d');ctx.fillStyle='#fff';ctx.fillRect(0,0,c.width,c.height);
  ctx.translate(c.width/2,c.height/2);ctx.rotate(rot*Math.PI/2);
  ctx.drawImage(img,-w/2,-h/2,w,h);
  return c;
}}
async function warpAndEnhance(src,rot,quad,mode){{
  const base=await renderRotBase(src,rot);let out=base;
  if(!isFullQuad(quad)){{
    const sw=base.width,sh=base.height,sq=quad.map(p=>[p[0]*sw,p[1]*sh]);
    const wA=Math.hypot(sq[1][0]-sq[0][0],sq[1][1]-sq[0][1]),wB=Math.hypot(sq[2][0]-sq[3][0],sq[2][1]-sq[3][1]);
    const hA=Math.hypot(sq[3][0]-sq[0][0],sq[3][1]-sq[0][1]),hB=Math.hypot(sq[2][0]-sq[1][0],sq[2][1]-sq[1][1]);
    let dw=Math.max(64,Math.round(Math.max(wA,wB))),dh=Math.max(64,Math.round(Math.max(hA,hB)));
    const sc=Math.min(1,2200/Math.max(dw,dh));dw=Math.round(dw*sc);dh=Math.round(dh*sc);
    const H=solveHomography(dw,dh,sq),sd=base.getContext('2d').getImageData(0,0,sw,sh).data;
    out=document.createElement('canvas');out.width=dw;out.height=dh;
    const octx=out.getContext('2d'),od=octx.createImageData(dw,dh),dst=od.data;
    for(let y=0;y<dh;y++){{for(let x=0;x<dw;x++){{
      const denom=H[6]*x+H[7]*y+1,sx=(H[0]*x+H[1]*y+H[2])/denom,sy=(H[3]*x+H[4]*y+H[5])/denom;
      const dp=(y*dw+x)*4;
      if(sx<0||sx>=sw-1||sy<0||sy>=sh-1){{dst[dp]=dst[dp+1]=dst[dp+2]=255;dst[dp+3]=255;continue;}}
      const x0=sx|0,y0=sy|0,fx=sx-x0,fy=sy-y0,p00=(y0*sw+x0)*4,p10=p00+4,p01=p00+sw*4,p11=p01+4;
      const w00=(1-fx)*(1-fy),w10=fx*(1-fy),w01=(1-fx)*fy,w11=fx*fy;
      dst[dp]=sd[p00]*w00+sd[p10]*w10+sd[p01]*w01+sd[p11]*w11;
      dst[dp+1]=sd[p00+1]*w00+sd[p10+1]*w10+sd[p01+1]*w01+sd[p11+1]*w11;
      dst[dp+2]=sd[p00+2]*w00+sd[p10+2]*w10+sd[p01+2]*w01+sd[p11+2]*w11;
      dst[dp+3]=255;
    }}}}
    octx.putImageData(od,0,0);
  }}
  const prof=await applyScanAsync(out,mode);
  const blob=await new Promise(r=>out.toBlob(r,'image/jpeg',0.86));
  return {{blob,label:prof.label}};
}}
async function rerenderItem(it,autoQuad=false){{
  if(autoQuad){{const base=await renderRotBase(it.origUrl,it.rot);const det=await autoDetectDocQuadAsync(base);it.quad=det.quad;}}
  const res=await warpAndEnhance(it.origUrl,it.rot,it.quad,it.mode);
  if(it.url)URL.revokeObjectURL(it.url);
  it.blob=res.blob;it.label=res.label;it.url=URL.createObjectURL(res.blob);
}}
function rotatePhoneQuad(quad,steps){{
  let points=quad;
  for(let turn=(steps+4)%4;turn>0;turn--){{
    const [tl,tr,br,bl]=points.map(([x,y])=>[1-y,x]);
    points=[bl,tl,tr,br];
  }}
  return points;
}}
function drawCropSvg(){{
  if(cropCompare){{cropSvg.replaceChildren();return;}}
  const rect=cropCanvas.getBoundingClientRect(),st=cropStage.getBoundingClientRect();
  const ox=rect.left-st.left,oy=rect.top-st.top,rw=rect.width,rh=rect.height;
  const pts=cropQuad.map(p=>[ox+p[0]*rw,oy+p[1]*rh]);
  cropSvg.innerHTML='<polygon points="'+pts.map(p=>p.join(',')).join(' ')+'" fill="rgba(37,99,235,0.12)" stroke="#3b82f6" stroke-width="2.5" />'+
    pts.map((p,i)=>'<circle data-c="'+i+'" cx="'+p[0]+'" cy="'+p[1]+'" r="15" fill="#2563eb" stroke="#fff" stroke-width="3" style="cursor:grab" />').join('');
}}
const cropScanMode=document.getElementById('cropScanMode');
async function paintCrop(){{
  const item=staged[cropIdx];
  if(!item)return;
  const version=++cropRenderVersion;
  const caption=cropCompare?'正在读取相机原片…':'正在生成裁切预览…';
  cropHeadTitle.textContent=caption;
  try{{
    const base=await renderRotBase(item.origUrl,cropCompare?0:cropRot);
    if(version!==cropRenderVersion||staged[cropIdx]!==item)return;
    cropBase=base;
    cropCanvas.width=base.width;cropCanvas.height=base.height;
    cropCanvas.getContext('2d').drawImage(base,0,0);
    cropHeadTitle.textContent=cropCompare?'相机原片':'拖动四角框选答题纸';
    requestAnimationFrame(drawCropSvg);
  }}catch(_error){{cropHeadTitle.textContent='预览未能生成，之前照片仍可使用。';}}
}}
async function openCrop(idx){{
  const item=staged[idx];
  if(!item)return;
  cropIdx=idx;cropRot=item.rot;cropCompare=false;cropQuad=item.quad.map(point=>[...point]);cropScanMode.value=item.mode;
  document.getElementById('cropOriginal').textContent='查看原片';
  if(!cropModal.open)cropModal.showModal();
  await paintCrop();
}}
function rotateCrop(steps){{
  cropRot=(cropRot+steps+4)%4;cropQuad=rotatePhoneQuad(cropQuad,steps);
  cropCompare=false;document.getElementById('cropOriginal').textContent='查看原片';
  paintCrop();
}}
document.getElementById('cropRotateLeft').onclick=()=>rotateCrop(-1);
document.getElementById('cropRotateRight').onclick=()=>rotateCrop(1);
document.getElementById('cropOriginal').onclick=()=>{{
  cropCompare=!cropCompare;
  document.getElementById('cropOriginal').textContent=cropCompare?'返回裁切':'查看原片';
  paintCrop();
}};
document.getElementById('cropUseOriginal').onclick=()=>{{
  cropRot=0;cropQuad=defQuad();cropScanMode.value='original';cropCompare=false;
  document.getElementById('cropOriginal').textContent='查看原片';
  paintCrop();
}};
cropModal.addEventListener('close',()=>{{
  if(cropModal.open)return;
  cropIdx=-1;cropBase=null;cropRenderVersion++;
}});
cropSvg.addEventListener('pointerdown',e=>{{
  const c=e.target.closest('[data-c]');if(!c)return;
  dragCorner=Number(c.dataset.c);cropSvg.setPointerCapture(e.pointerId);e.preventDefault();
}});
cropSvg.addEventListener('pointermove',e=>{{
  if(dragCorner<0)return;
  const r=cropCanvas.getBoundingClientRect();
  cropQuad[dragCorner]=[Math.max(0,Math.min(1,(e.clientX-r.left)/r.width)),Math.max(0,Math.min(1,(e.clientY-r.top)/r.height))];
  drawCropSvg();
}});
cropSvg.addEventListener('pointerup',()=>{{dragCorner=-1;}});
cropSvg.addEventListener('pointercancel',()=>{{dragCorner=-1;}});
document.getElementById('cropAuto').onclick=async()=>{{
  if(!cropBase||cropCompare)return;cropHeadTitle.textContent='正在识别纸张边缘…';const det=await autoDetectDocQuadAsync(cropBase);cropQuad=det.quad.map(p=>[...p]);drawCropSvg();
  cropHeadTitle.textContent=det.found?'已自动定位纸张四角，可微调后确认':'画面已贴边，保持全图范围';
}};
document.getElementById('cropReset').onclick=()=>{{cropQuad=defQuad();drawCropSvg();cropHeadTitle.textContent='已重置为全图范围';}};
document.getElementById('cropCancel').onclick=()=>cropModal.close();
document.getElementById('cropApply').onclick=async()=>{{
  if(cropIdx<0)return;
  const it=staged[cropIdx];
  const before={{rot:it.rot,quad:it.quad,mode:it.mode}};
  it.quad=cropQuad.map(p=>[...p]);it.rot=cropRot;it.mode=cropScanMode.value;
  cropModal.close();cropIdx=-1;log.textContent='正在裁切与扫描…';
  processing=true;f.disabled=true;draw();
  try{{await rerenderItem(it,false);log.textContent='已应用照片编辑。';}}
  catch(_error){{Object.assign(it,before);log.textContent='处理失败，之前版本已保留。可以重试。';}}
  finally{{
    processing=false;f.disabled=false;draw();
    thumbs.querySelector('[data-edit-photo="'+it.photoId+'"]')?.focus();
  }}
}};
function draw(){{
  thumbs.innerHTML='';
  staged.forEach((it,idx)=>{{
    const box=document.createElement('div');box.className='item';
    const im=document.createElement('img');im.src=it.url;box.appendChild(im);
    const position=document.createElement('div');position.className='mtag';
    position.textContent='第 '+(idx+1)+' 张 · '+it.targetLabel;
    box.appendChild(position);
    const tg=document.createElement('div');tg.className='mtag';tg.textContent=(it.mode==='original'?'原片色彩':(it.label||MODE_NAMES[it.mode]))+(isFullQuad(it.quad)?'':' · 已裁');box.appendChild(tg);
    const cb=document.createElement('button');cb.type='button';cb.className='mini';cb.textContent='编辑';cb.title='裁切与旋转照片';
    cb.dataset.editPhoto=it.photoId;
    cb.onclick=()=>openCrop(idx);
    const db=document.createElement('button');db.type='button';db.className='mini';db.textContent='移除';
    db.onclick=()=>{{URL.revokeObjectURL(it.url);URL.revokeObjectURL(it.origUrl);staged.splice(idx,1);draw();}};
    const move=(step,label)=>{{
      const button=document.createElement('button');
      button.type='button';button.className='mini';button.textContent=label;
      button.disabled=sending||processing||!staged[idx+step];
      button.onclick=()=>{{
        [staged[idx],staged[idx+step]]=[staged[idx+step],staged[idx]];
        draw();
      }};
      return button;
    }};
    db.setAttribute('aria-label','移除第 '+(idx+1)+' 张');
    for(const button of [cb,db])button.disabled=sending||processing;
    const status=document.createElement('div');status.className='mtag';
    status.textContent=it.status==='uploaded'?'本机服务已接收':it.status==='sending'?'上传中':it.error||'待上传';
    const actions=document.createElement('div');actions.className='phone-photo-actions';
    actions.append(cb,db,move(-1,'前移'),move(1,'后移'));
    box.append(status,actions);thumbs.appendChild(box);
  }});
  const remaining=staged.filter(it=>it.status!=='uploaded');
  sendBtn.hidden=!remaining.length&&!sending;
  sendBtn.disabled=sending||processing||!remaining.length;
  sendBtn.textContent=sending?'正在上传…':remaining.some(it=>it.error)
    ?'重试剩余 '+remaining.length+' 张'
    :'上传 '+remaining.length+' 张';
}}
f.addEventListener('change',async()=>{{
  const files=[...f.files];f.value='';
  if(!files.length||sending||processing)return;
  const room=Math.max(0,25-highestSent-staged.length);
  if(!room){{log.textContent='本次扫码已达到 25 张上限。';return;}}
  const picked=files.slice(0,room);
  const excess=files.length-picked.length;
  const failures=[];
  const m=scanSel.value||'color',target=t.value,targetLabel=t.selectedOptions[0]?.textContent||'作答照片';
  processing=true;f.disabled=true;
  draw();
  try{{
    for(const [index,file] of picked.entries()){{
      log.textContent='正在处理第 '+(index+1)+' / '+picked.length+' 张照片…';
      const origUrl=URL.createObjectURL(file);
      const photoId='shot_'+Date.now().toString(36)+'_'+(++photoSequence)+'_'+Math.random().toString(36).slice(2,12);
      const it={{origUrl,photoId,target,targetLabel,status:'pending',error:'',rot:0,mode:m,quad:defQuad(),blob:null,url:'',label:''}};
      try{{await rerenderItem(it,m!=='original');staged.push(it);}}
      catch(_error){{URL.revokeObjectURL(origUrl);failures.push(file.name||'第 '+(index+1)+' 张');}}
    }}
    log.textContent='已备好 '+staged.length+' 张待上传照片。'
      +(failures.length?' '+failures.length+' 张无法读取（'+failures.slice(0,4).join('、')+'），请重选。':'')
      +(excess?' '+excess+' 张超过本次容量。':'');
  }}finally{{
    processing=false;f.disabled=false;draw();
  }}
}});
const receiptStatus=document.getElementById('receiptStatus');
let highestSent=0,confirmedThrough=0,receiptTimer=0,checkingReceipt=false;
function noteUploaded(photoIndex){{
  highestSent=Math.max(highestSent,Number(photoIndex)||0);
  if(highestSent>confirmedThrough){{
    receiptStatus.textContent='已上传到本机服务，正在等待电脑接收…';
    checkReceipt();
  }}
}}
async function checkReceipt(){{
  if(checkingReceipt||confirmedThrough>=highestSent)return;
  clearTimeout(receiptTimer);
  checkingReceipt=true;
  let active=true;
  try{{
    const res=await fetch(location.pathname+'?receipt=1',{{cache:'no-store'}});
    const receipt=await res.json();
    active=receipt.active;
    if(!active){{
      receiptStatus.textContent='接收通道已结束。请在电脑查看已接收照片。';
      return;
    }}
    confirmedThrough=Number(receipt.received)||0;
    receiptStatus.textContent=confirmedThrough>=highestSent
      ? '电脑已接收本次上传的照片。'
      : '已上传到本机服务，正在等待电脑接收…';
  }}catch(_error){{
    receiptStatus.textContent='正在重新连接电脑，上传确认可能延迟。';
  }}finally{{
    checkingReceipt=false;
    if(active&&confirmedThrough<highestSent)receiptTimer=setTimeout(checkReceipt,1600);
  }}
}}
sendBtn.addEventListener('click',async()=>{{
  if(!staged.length||sending||processing)return;
  sending=true;
  t.disabled=true;f.disabled=true;scanSel.disabled=true;
  const batch=[...staged];
  let okCount=0,failed=false;
  try{{
    for(const [index,it] of batch.entries()){{
      it.status='sending';it.error='';
      draw();
      log.textContent='正在上传第 '+(index+1)+' / '+batch.length+' 张…';
      try{{
        const params=new URLSearchParams({{target:it.target,photoId:it.photoId}});
        const res=await fetch(location.pathname+'?'+params,{{method:'POST',headers:{{'Content-Type':'image/jpeg'}},body:it.blob}});
        const result=await res.json();
        if(!res.ok||!result.ok)throw new Error(result.error||'上传失败');
        it.status='uploaded';
        okCount++;
        noteUploaded(result.index);
      }}catch(error){{
        it.status='failed';
        it.error=error instanceof TypeError?'连接中断，等待重试':error.message;
        failed=true;
        break;
      }}
    }}
  }}finally{{
    for(const it of staged.filter(it=>it.status==='uploaded')){{
      URL.revokeObjectURL(it.url);
      URL.revokeObjectURL(it.origUrl);
    }}
    staged=staged.filter(it=>it.status!=='uploaded');
    sending=false;
    t.disabled=false;f.disabled=false;scanSel.disabled=false;
    draw();
    log.textContent=failed?'已上传 '+okCount+' 张，剩余 '+staged.length+' 张可重试。'
      :'已上传 '+okCount+' 张。可以继续选择照片。';
  }}
}});
f.disabled=false;
log.textContent='选择照片后会自动扫描。可点「编辑」裁切或旋转，再确认上传。';
</script></body></html>"""
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if not parsed.path.startswith("/u/"):
                    self._send(404, b'{"ok":false,"error":"Not found"}', "application/json; charset=utf-8")
                    return
                req_token = parsed.path[3:].strip("/")
                if not self._valid_token(req_token):
                    self._send(404, '{"ok":false,"error":"传图通道已关闭或过期"}'.encode("utf-8"), "application/json; charset=utf-8")
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    if length <= 0 or length > manager.MAX_PHOTO_BYTES:
                        raise ValueError("单张图片大小无效或超过 20 MB")
                    raw = self.rfile.read(length)
                    detected = detect_magic_type(raw)
                    if not detected or detected[0] == ".pdf":
                        raise ValueError("仅支持上传有效图片（PNG/JPG/WEBP/GIF）")
                    ext, _ = detected
                    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                    target = str((qs.get("target") or ["sheet"])[0])[:80] or "sheet"
                    client_id = str((qs.get("photoId") or [""])[0])
                    if client_id and not RECORD_ID.fullmatch(client_id):
                        raise ValueError("照片编号无效，请重新选择该图")
                    with manager.lock:
                        if not manager._active_locked(req_token):
                            raise ValueError("传图通道已关闭或过期")
                        existing = next(((i, item) for i, item in enumerate(manager.photos, 1)
                                         if client_id and item.get("clientId") == client_id), None)
                        if existing:
                            index, previous = existing
                            url = previous["url"]
                        else:
                            if len(manager.photos) >= manager.MAX_PHOTOS:
                                raise ValueError("单次扫码最多上传 25 张图片")
                            digest = hashlib.sha256(raw).hexdigest()
                            safe_name = f"{digest}{ext}"
                            with DATA_LOCK:
                                FILES_DIR.mkdir(parents=True, exist_ok=True)
                                out_path = FILES_DIR / safe_name
                                if not out_path.exists():
                                    out_path.write_bytes(raw)
                            url = f"/files/{safe_name}"
                            manager.photos.append({"url": url, "target": target, "clientId": client_id,
                                                   "at": int(time.time() * 1000)})
                            index = len(manager.photos)
                    self._send(200, json.dumps({"ok": True, "url": url, "index": index}).encode("utf-8"), "application/json; charset=utf-8")
                except Exception as exc:
                    self._send(400, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        with self.lock:
            self._stop_locked()
            srv = ThreadingHTTPServer(("0.0.0.0", 0), MobileHandler)
            self.server = srv
            self.port = int(srv.server_address[1])
            self.token = secrets.token_urlsafe(18)
            self.expires_at = time.time() + self.TTL_SEC
            self.paper_title = paper_title
            self.targets = targets or [{"id": "sheet", "label": "整张答题卡"}]
            self.photos = []
            self.acknowledged = 0
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            token_snap = self.token
            threading.Timer(self.TTL_SEC + 2, lambda: self.stop(token_snap)).start()
            return {
                "ok": True,
                "token": self.token,
                "port": self.port,
                "ips": self.lan_ips(),
                "expiresIn": self.TTL_SEC,
            }

    def poll(self, token: str, since: int) -> dict[str, Any]:
        with self.lock:
            active = self._active_locked(token)
            if not active:
                return {"ok": True, "active": False, "photos": [], "total": 0}
            return {
                "ok": True,
                "active": True,
                "photos": self.photos[max(0, since):],
                "total": len(self.photos),
            }


MOBILE_UPLOAD = MobileUploadManager()


class StudyPlannerHandler(BaseHTTPRequestHandler):
    server_version = "ZJUStudyPlanner/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        # Keep console output clean and readable
        if sys.stderr is not None:
            sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {format % args}\n")

    def _send_json(self, code: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self, max_bytes: int = MAX_BODY_BYTES) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        if length > max_bytes:
            raise ValueError(f"请求体超过 {max_bytes // (1024 * 1024)} MiB 上限")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON 顶层必须是对象")
        return data

    def _verify_host(self) -> bool:
        host = (self.headers.get("Host") or "").split(":", 1)[0].lower()
        if host not in ("127.0.0.1", "localhost"):
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "拒绝非本机 Host 访问"})
            return False
        return True

    def _verify_api_request(self) -> bool:
        if not self._verify_host():
            return False

        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin:
            srv_port = self.server.server_address[1]
            allowed = {f"http://127.0.0.1:{srv_port}", f"http://localhost:{srv_port}"}
            if origin not in allowed:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "非法请求来源 Origin"})
                return False

        token = (self.headers.get("X-ZJU-Token") or "").strip()
        if not secrets.compare_digest(token, SESSION_TOKEN):
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "会话令牌无效，请刷新页面后重试"})
            return False
        return True

    def _finish_grading(
        self,
        attempt_id: str,
        job_id: str,
        grading: dict[str, Any] | None,
        error: str = "",
        paper_override: dict[str, Any] | None = None,
    ) -> None:
        if not attempt_id or not job_id:
            return
        with DATA_LOCK:
            attempts = read_attempts()
            attempt = attempts.get(attempt_id)
            if not attempt or attempt.get("gradeJob") != job_id:
                return
            attempt.update(
                gradeState="failed" if error else "review",
                gradeError=error,
                updatedAt=max(int(time.time() * 1000), int(attempt.get("updatedAt") or 0) + 1),
            )
            if grading is not None:
                attempt["grading"] = grading
            if paper_override is not None:
                attempt["paper"] = paper_override
            write_json_file(ATTEMPTS_PATH, attempts)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]

        if path == "/" or path == "/index.html":
            html_path = resolve_html_path()
            if html_path is None:
                self.send_error(HTTPStatus.NOT_FOUND, "HTML file missing")
                return
            html_text = html_path.read_text(encoding="utf-8")
            meta_tag = f'<meta name="zju-token" content="{SESSION_TOKEN}" />'
            if "</head>" in html_text:
                html_text = html_text.replace("</head>", f"  {meta_tag}\n</head>", 1)
            else:
                html_text = meta_tag + html_text
            data = html_text.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/favicon.ico":
            ico_path = resolve_ico_path()
            if ico_path is None:
                self.send_error(HTTPStatus.NOT_FOUND, "Icon not found")
                return
            data = ico_path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/x-icon")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(data)
            return

        if path.startswith("/assets/"):
            rel = urllib.parse.unquote(path[len("/assets/"):]).lstrip("/")
            if not rel or ".." in Path(rel).parts:
                self.send_error(HTTPStatus.FORBIDDEN, "Invalid asset path")
                return
            assets_root = (BASE_DIR / "assets").resolve()
            target = (assets_root / rel).resolve()
            if not target.is_relative_to(assets_root) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Asset not found")
                return
            ext = target.suffix.lower()
            mime_map = {
                ".css": "text/css; charset=utf-8",
                ".woff2": "font/woff2",
                ".woff": "font/woff",
                ".ttf": "font/ttf",
                ".js": "application/javascript; charset=utf-8",
            }
            ctype = mime_map.get(ext) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=604800")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)
            return

        if path.startswith("/files/pdf-crop/"):
            if not self._verify_host():
                return
            name = path[len("/files/pdf-crop/"):]
            if not PDF_PAGE_FILENAME_RE.fullmatch(name):
                self.send_error(HTTPStatus.FORBIDDEN, "Invalid file path")
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            raw_page = (qs.get("page") or ["1"])[0]
            try:
                page_num = int(raw_page)
                if page_num < 1:
                    raise ValueError
            except ValueError:
                self.send_error(HTTPStatus.BAD_REQUEST, "Invalid page number")
                return
            q_num = str((qs.get("num") or [""])[0])[:24]
            q_hint = str((qs.get("q") or [""])[0])[:80]
            try:
                png_bytes = render_pdf_question_crop_png(name, page_num, q_num, q_hint)
            except RuntimeError:
                self.send_error(HTTPStatus.SERVICE_UNAVAILABLE, "PDF renderer unavailable")
                return
            except (FileNotFoundError, IndexError, LookupError):
                self.send_error(HTTPStatus.NOT_FOUND, "Question crop not found")
                return
            except ValueError as exc:
                self.send_error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png_bytes)))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self'")
            self.end_headers()
            self.wfile.write(png_bytes)
            return

        if path.startswith("/files/pdf-page/"):
            if not self._verify_host():
                return
            name = path[len("/files/pdf-page/"):]
            if not PDF_PAGE_FILENAME_RE.fullmatch(name):
                self.send_error(HTTPStatus.FORBIDDEN, "Invalid file path")
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            raw_page = (qs.get("page") or ["1"])[0]
            try:
                page_num = int(raw_page)
                if page_num < 1:
                    raise ValueError
            except ValueError:
                self.send_error(HTTPStatus.BAD_REQUEST, "Invalid page number")
                return
            try:
                png_bytes, total_pages = render_pdf_page_png(name, page_num)
            except RuntimeError:
                self.send_error(HTTPStatus.SERVICE_UNAVAILABLE, "PDF renderer unavailable")
                return
            except (FileNotFoundError, IndexError):
                self.send_error(HTTPStatus.NOT_FOUND, "PDF page not found")
                return
            except ValueError as exc:
                self.send_error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png_bytes)))
            self.send_header("X-PDF-Page-Count", str(total_pages))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self'")
            self.end_headers()
            self.wfile.write(png_bytes)
            return

        if path.startswith("/files/"):
            name = path[len("/files/"):]
            if not name or Path(name).name != name:
                self.send_error(HTTPStatus.FORBIDDEN, "Invalid file path")
                return
            target = (FILES_DIR / name).resolve()
            if target.parent != FILES_DIR.resolve() or not target.exists():
                self.send_error(HTTPStatus.NOT_FOUND, "File not found")
                return
            mime, _ = mimetypes.guess_type(str(target))
            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self'; object-src 'self'")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/health":
            if not self._verify_host():
                return
            cfg = get_ai_config()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "python": sys.version.split()[0],
                    "hasAiKey": bool(cfg.get("apiKey")),
                    "baseUrl": cfg.get("baseUrl", ""),
                    "textModel": cfg.get("textModel", ""),
                    "visionModel": cfg.get("visionModel", ""),
                    "visionBaseUrl": cfg.get("visionBaseUrl", ""),
                    "hasVisionKey": bool(cfg.get("visionApiKey")),
                    "cachedModels": cfg.get("cachedModels", []),
                    "visionCachedModels": cfg.get("visionCachedModels", []),
                    "textTested": cfg.get("textTested", False),
                    "visionTested": cfg.get("visionTested", False),
                    "pdfRaster": has_pymupdf(),
                    "compilers": {"c": bool(shutil.which("gcc")), "cpp": bool(shutil.which("g++"))},
                    "protocol": 2,
                    "version": APP_VERSION,
                    "repo": GITHUB_REPO,
                    "instance": instance_id(),
                    "serverHash": SERVER_FINGERPRINT,
                },
            )
            return

        if path.startswith("/api/"):
            if not self._verify_api_request():
                return
            if transaction_path().is_file():
                with DATA_LOCK:
                    recover_result_transaction()

        if path == "/api/config":
            cfg = get_ai_config()
            self._send_json(
                HTTPStatus.OK,
                {
                    "baseUrl": cfg["baseUrl"],
                    "textModel": cfg["textModel"],
                    "visionModel": cfg["visionModel"],
                    "visionBaseUrl": cfg["visionBaseUrl"],
                    "hasKey": bool(cfg["apiKey"]),
                    "maskedKey": mask_key(cfg["apiKey"]),
                    "hasVisionKey": bool(cfg["visionApiKey"]),
                    "maskedVisionKey": mask_key(cfg["visionApiKey"]),
                    "cachedModels": cfg["cachedModels"],
                    "visionCachedModels": cfg["visionCachedModels"],
                    "textTested": cfg["textTested"],
                    "visionTested": cfg["visionTested"],
                },
            )
            return

        if path == "/api/state":
            with DATA_LOCK:
                st = read_json_file(STATE_PATH, None)
            self._send_json(HTTPStatus.OK, {"ok": True, "state": st})
            return

        if path == "/api/drafts":
            with DATA_LOCK:
                drafts = read_json_file(DRAFTS_PATH, {})
                if not isinstance(drafts, dict):
                    drafts = {}
            self._send_json(HTTPStatus.OK, {"ok": True, "drafts": drafts})
            return

        if path == "/api/papers":
            with DATA_LOCK:
                papers = list_papers()
            self._send_json(HTTPStatus.OK, {"ok": True, "papers": papers})
            return

        if path == "/api/attempts":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            want_summary = str((qs.get("summary") or [""])[0]).lower() in ("1", "true", "yes")
            with DATA_LOCK:
                attempts = read_attempts()
                if want_summary:
                    attempts = {k: summarize_attempt(v) for k, v in attempts.items()}
            self._send_json(HTTPStatus.OK, {"ok": True, "attempts": attempts, "summary": want_summary})
            return

        if path.startswith("/api/attempts/"):
            aid = urllib.parse.unquote(path[len("/api/attempts/"):]).strip("/")
            with DATA_LOCK:
                attempts = read_attempts()
                found = attempts.get(aid)
            if not found:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "找不到该作答记录"})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "attempt": found})
            return

        if path == "/api/backup":
            try:
                with DATA_LOCK:
                    backup = build_backup()
            except (OSError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "backup": backup})
            return

        if path == "/api/backup-archive":
            with tempfile.TemporaryDirectory(prefix="zju-export-") as directory:
                bundle = Path(directory) / "backup.zip"
                try:
                    with DATA_LOCK:
                        archive_info = build_backup_archive(bundle)
                except (OSError, ValueError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(bundle.stat().st_size))
                self.send_header("X-Backup-Missing-Count", str(len(archive_info["missingFiles"])))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with bundle.open("rb") as stream:
                    shutil.copyfileobj(stream, self.wfile)
            return

        if path == "/api/mistakes":
            with DATA_LOCK:
                mistakes = read_json_file(MISTAKES_PATH, [])
                if not isinstance(mistakes, list):
                    mistakes = []
            self._send_json(HTTPStatus.OK, {"ok": True, "mistakes": mistakes})
            return

        if path == "/api/snap/history":
            with DATA_LOCK:
                history = read_json_file(SNAP_HISTORY_PATH, [])
                if not isinstance(history, list):
                    history = []
            self._send_json(HTTPStatus.OK, {"ok": True, "history": history})
            return

        if path == "/api/update/check":
            try:
                info = check_github_update()
                self._send_json(HTTPStatus.OK, info)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        if path == "/api/themes":
            with DATA_LOCK:
                listing = list_custom_themes()
            self._send_json(HTTPStatus.OK, listing)
            return

        if path.startswith("/api/themes/"):
            rest = path[len("/api/themes/"):]
            parts = rest.split("/")
            if len(parts) != 2:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "主题路径格式错误"})
                return
            kind, raw_name = parts[0], urllib.parse.unquote(parts[1])
            try:
                with DATA_LOCK:
                    css_text, clean_target = read_custom_theme_css(kind, raw_name)
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            want_dl = str((qs.get("download") or [""])[0]).lower() in ("1", "true", "yes")
            encoded = css_text.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/css; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if want_dl:
                ascii_fallback = re.sub(r"[^A-Za-z0-9._-]+", "_", clean_target.name) or "theme.css"
                quoted_utf8 = urllib.parse.quote(clean_target.name, safe="")
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{quoted_utf8}',
                )
            self.end_headers()
            self.wfile.write(encoded)
            return

        if path == "/api/mobile-upload/poll":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            token = str((qs.get("token") or [""])[0])
            since = int((qs.get("since") or ["0"])[0] or 0)
            self._send_json(HTTPStatus.OK, MOBILE_UPLOAD.poll(token, since))
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        if not self._verify_api_request():
            return
        path = self.path.split("?", 1)[0]
        attempt_id = ""
        grade_job = ""
        sse_started = False
        if path == "/api/backup-archive":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > MAX_ARCHIVE_BYTES + MAX_BACKUP_BYTES:
                    raise ValueError("备份文件为空或超过 ZIP 恢复上限。")
                with tempfile.TemporaryFile() as stream:
                    remaining = length
                    while remaining:
                        chunk = self.rfile.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise ValueError("备份上传中断，请重新选择文件。")
                        stream.write(chunk)
                        remaining -= len(chunk)
                    stream.seek(0)
                    with zipfile.ZipFile(stream) as archive:
                        if sum(info.file_size for info in archive.infolist()) > MAX_ARCHIVE_BYTES:
                            raise ValueError("备份展开后超过 1 GiB。")
                        if archive.getinfo("manifest.json").file_size > MAX_BACKUP_BYTES:
                            raise ValueError("备份索引过大。")
                        manifest = json.loads(archive.read("manifest.json"))
                        if not isinstance(manifest, dict):
                            raise ValueError("备份索引格式无效。")
                        with DATA_LOCK:
                            recover_result_transaction()
                            previous_dir = restore_backup(manifest, archive)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "previousDataDir": previous_dir, "missingFiles": len(manifest.get("missingFiles") or [])},
                )
            except (KeyError, OSError, ValueError, RuntimeError, zipfile.BadZipFile) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return
        if path == "/api/update/apply-zip":
            try:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                no_restart = (qs.get("no_restart") or [""])[0] == "1"
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > MAX_UPDATE_ZIP_BYTES:
                    raise ValueError("更新包为空或超过 20 MiB 上限。")
                with tempfile.TemporaryFile() as stream:
                    remaining = length
                    while remaining:
                        chunk = self.rfile.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise ValueError("更新包上传中断，请重新选择文件。")
                        stream.write(chunk)
                        remaining -= len(chunk)
                    stream.seek(0)
                    with zipfile.ZipFile(stream) as archive:
                        updated_files = apply_update_zip(archive)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "updatedFiles": updated_files, "restarting": not no_restart},
                )
                if not no_restart:
                    port_now = int(self.server.server_address[1])
                    script_path = str((BASE_DIR / "server.py").resolve())

                    def _spawn_updated() -> None:
                        kwargs: dict[str, Any] = {"cwd": str(BASE_DIR), "close_fds": True}
                        if os.name == "nt":
                            kwargs["creationflags"] = (
                                getattr(subprocess, "DETACHED_PROCESS", 0)
                                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                            )
                        subprocess.Popen(
                            [sys.executable, script_path, "--port", str(port_now), "--no-browser"],
                            **kwargs,
                        )

                    threading.Timer(0.25, _spawn_updated).start()
            except (KeyError, OSError, ValueError, RuntimeError, zipfile.BadZipFile) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return
        try:
            body = self._read_json_body(MAX_BACKUP_BYTES if path == "/api/backup" else MAX_BODY_BYTES)
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        try:
            if transaction_path().is_file():
                with DATA_LOCK:
                    recover_result_transaction()
            if path == "/api/pdf-crop":
                file_url = str(body.get("fileUrl") or "").strip()
                if not file_url.startswith("/files/"):
                    raise ValueError("缺少有效的原卷 PDF 地址")
                fname = file_url[len("/files/"):]
                if not PDF_PAGE_FILENAME_RE.fullmatch(fname):
                    raise PermissionError("无效的 PDF 文件名")
                try:
                    page_num = int(body.get("page") or 1)
                except (TypeError, ValueError):
                    raise ValueError("页码无效")
                png_bytes = render_pdf_rect_crop_png(fname, page_num, body.get("rect"))
                digest = hashlib.sha256(png_bytes).hexdigest()
                out_name = f"{digest}.png"
                with DATA_LOCK:
                    FILES_DIR.mkdir(parents=True, exist_ok=True)
                    out_path = FILES_DIR / out_name
                    if not out_path.exists():
                        out_path.write_bytes(png_bytes)
                self._send_json(HTTPStatus.OK, {"ok": True, "url": f"/files/{out_name}"})
                return
            if path == "/api/state":
                st = body.get("state")
                validate_planner_state(st)
                with DATA_LOCK:
                    previous = read_json_file(STATE_PATH, {})
                    previous = previous if isinstance(previous, dict) else {}
                    expected = body.get("baseRevision")
                    if expected is not None:
                        if type(expected) is not int or planner_conflict(previous, expected):
                            self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "另一页已保存更新。当前更改仍在本页，请核对保存版本。"})
                            return
                    elif previous.get("revision") or int(st.get("updatedAt") or 0) < int(previous.get("updatedAt") or 0):
                        self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "看板已更新，请刷新页面后再保存。"})
                        return
                    st["revision"] = int(previous.get("revision") or 0) + 1
                    write_json_file(STATE_PATH, st)
                self._send_json(HTTPStatus.OK, {"ok": True, "revision": st["revision"]})
                return

            if path == "/api/attempts":
                attempt = body.get("attempt")
                if not isinstance(attempt, dict) or not isinstance(attempt.get("paper"), dict):
                    raise ValueError("作答记录缺少试卷")
                attempt_id = attempt.get("attemptId")
                if not isinstance(attempt_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", attempt_id):
                    raise ValueError("无效的作答 ID")
                with DATA_LOCK:
                    attempts = read_attempts()
                    old = attempts.get(attempt_id, {})
                    expected = body.get("baseVersion")
                    if expected is not None and (int(expected) != int(old.get("updatedAt") or 0) or old.get("gradeState") == "grading"):
                        self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "作答已更新或正在批改，请重新打开报告。"})
                        return
                    if int(attempt.get("updatedAt") or 0) >= int(old.get("updatedAt") or 0):
                        if old.get("confirmedAt") and not attempt.get("confirmedAt"):
                            attempt["confirmedAt"] = old["confirmedAt"]
                        _save_record_images(attempt)
                        attempts[attempt_id] = attempt
                        write_json_file(ATTEMPTS_PATH, attempts)
                        _cleanup_unreferenced_files(_collect_draft_images(old))
                self._send_json(HTTPStatus.OK, {"ok": True, "attempt": attempts[attempt_id]})
                return

            if path == "/api/attempts/confirm":
                with DATA_LOCK:
                    planner = read_json_file(STATE_PATH, None)
                    if planner_conflict(planner, body.get("baseRevision")):
                        self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "看板已有更新，请先加载最新保存版本。"})
                        return
                    if planner is None:
                        planner = body.get("initialState")
                        validate_planner_state(planner)
                    result = confirm_result(body, planner)
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/backup":
                with DATA_LOCK:
                    previous_dir = restore_backup(body)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "previousDataDir": previous_dir, "missingFiles": len(body.get("missingFiles") or [])},
                )
                return

            if path == "/api/drafts":
                paper_id = body.get("paperId")
                if not isinstance(paper_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", paper_id):
                    raise ValueError("无效的试卷 ID")
                draft = body.get("draft")
                if not isinstance(draft, dict):
                    raise ValueError("无效的草稿内容")
                with DATA_LOCK:
                    if not (PAPERS_DIR / f"{paper_id}.json").exists():
                        raise ValueError("试卷不存在")
                    drafts = read_json_file(DRAFTS_PATH, {})
                    if not isinstance(drafts, dict):
                        drafts = {}
                    previous = drafts.get(paper_id) or {}
                    expected = body.get("baseVersion")
                    if expected is not None and int(expected) != int(previous.get("updatedAt") or 0):
                        self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "该试卷草稿刚在另一页更新，请导出本页作答后重新打开。"})
                        return
                    if int(draft.get("updatedAt") or 0) >= int(previous.get("updatedAt") or 0):
                        _save_record_images(draft)
                        drafts[paper_id] = draft
                        write_json_file(DRAFTS_PATH, drafts)
                        _cleanup_unreferenced_files(_collect_draft_images(previous), drafts=drafts)
                self._send_json(HTTPStatus.OK, {"ok": True, "draft": drafts[paper_id]})
                return

            if path == "/api/config":
                with DATA_LOCK:
                    old = get_ai_config()
                    new_base = str(body.get("baseUrl", "")).strip()
                    raw_key = str(body.get("apiKey", "")).strip()
                    if raw_key == "__KEEP__":
                        if old["baseUrl"] and normalize_openai_base(new_base) != normalize_openai_base(old["baseUrl"]):
                            raise ValueError("更换了 API Base URL，请重新输入该新接口的 API Key")
                        new_key = old["apiKey"]
                    else:
                        new_key = raw_key
                    if "visionBaseUrl" in body:
                        new_vbase = str(body.get("visionBaseUrl") or "").strip()
                    else:
                        new_vbase = old["visionBaseUrl"]
                    if "visionApiKey" in body:
                        raw_vkey = str(body.get("visionApiKey") or "").strip()
                        if raw_vkey == "__KEEP__":
                            if (
                                new_vbase
                                and old["visionBaseUrl"]
                                and normalize_openai_base(new_vbase) != normalize_openai_base(old["visionBaseUrl"])
                            ):
                                raise ValueError("更换了视觉接口地址，请重新输入视觉接口的 API Key")
                            new_vkey = old["visionApiKey"] if new_vbase else ""
                        else:
                            new_vkey = raw_vkey if new_vbase else ""
                    else:
                        same_vbase = (
                            bool(new_vbase)
                            and bool(old["visionBaseUrl"])
                            and normalize_openai_base(new_vbase) == normalize_openai_base(old["visionBaseUrl"])
                        )
                        new_vkey = old["visionApiKey"] if same_vbase else ""
                    incoming_models = body.get("cachedModels")
                    cached_models = (
                        [str(m).strip() for m in incoming_models if str(m).strip()]
                        if isinstance(incoming_models, list)
                        else old["cachedModels"]
                    )
                    incoming_vmodels = body.get("visionCachedModels")
                    vision_cached_models = (
                        [str(m).strip() for m in incoming_vmodels if str(m).strip()]
                        if isinstance(incoming_vmodels, list)
                        else (old["visionCachedModels"] if new_vbase else [])
                    )
                    updated = {
                        "baseUrl": new_base,
                        "apiKey": new_key,
                        "textModel": str(body.get("textModel", "")).strip(),
                        "visionModel": str(body.get("visionModel", "")).strip(),
                        "visionBaseUrl": new_vbase,
                        "visionApiKey": new_vkey,
                        "cachedModels": cached_models,
                        "visionCachedModels": vision_cached_models,
                    }
                    same_provider = normalize_openai_base(new_base) == normalize_openai_base(old["baseUrl"]) and new_key == old["apiKey"]
                    old_eff_v = effective_vision_cfg(old)
                    new_eff_v = effective_vision_cfg(updated)
                    same_vision_provider = (
                        normalize_openai_base(new_eff_v["baseUrl"]) == normalize_openai_base(old_eff_v["baseUrl"])
                        and new_eff_v["apiKey"] == old_eff_v["apiKey"]
                    )
                    updated["textTested"] = same_provider and updated["textModel"] == old["textModel"] and old["textTested"]
                    updated["visionTested"] = same_vision_provider and (
                        updated["visionModel"] or updated["textModel"]
                    ) == (old["visionModel"] or old["textModel"]) and old["visionTested"]
                    write_json_file(CONFIG_PATH, updated)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "hasKey": bool(updated["apiKey"]),
                        "maskedKey": mask_key(updated["apiKey"]),
                        "visionBaseUrl": updated["visionBaseUrl"],
                        "hasVisionKey": bool(updated["visionApiKey"]),
                        "maskedVisionKey": mask_key(updated["visionApiKey"]),
                        "textModel": updated["textModel"],
                        "visionModel": updated["visionModel"],
                        "cachedModels": updated["cachedModels"],
                        "visionCachedModels": updated["visionCachedModels"],
                        "textTested": updated["textTested"],
                        "visionTested": updated["visionTested"],
                    },
                )
                return

            if path == "/api/ai/models":
                stored = get_ai_config()
                target_kind = str(body.get("target") or "text").strip()
                if target_kind == "vision":
                    raw_key = str(body.get("visionApiKey") if "visionApiKey" in body else body.get("apiKey", "")).strip()
                    target_url = str(body.get("visionBaseUrl") or body.get("baseUrl") or stored["visionBaseUrl"] or stored["baseUrl"]).strip()
                    ref_url = stored["visionBaseUrl"] if stored["visionBaseUrl"] else stored["baseUrl"]
                    ref_key = stored["visionApiKey"] if stored["visionBaseUrl"] else stored["apiKey"]
                    label = "视觉接口地址"
                else:
                    raw_key = str(body.get("apiKey", "")).strip()
                    target_url = str(body.get("baseUrl") or stored["baseUrl"]).strip()
                    ref_url = stored["baseUrl"]
                    ref_key = stored["apiKey"]
                    label = "Base URL"
                resolved_key = _resolve_req_key(raw_key, target_url, ref_url, ref_key, label)
                cfg = {
                    "baseUrl": target_url,
                    "apiKey": resolved_key,
                }
                models = fetch_openai_models(cfg)
                if models and ref_url and normalize_openai_base(target_url) == normalize_openai_base(ref_url):
                    with DATA_LOCK:
                        cur = get_ai_config()
                        if target_kind == "vision" and cur["visionBaseUrl"]:
                            cur["visionCachedModels"] = models
                        else:
                            cur["cachedModels"] = models
                        write_json_file(CONFIG_PATH, cur)
                self._send_json(HTTPStatus.OK, {"ok": True, "models": models, "target": target_kind})
                return

            if path in ("/api/run-python", "/api/run-code"):
                res = run_code(
                    code=str(body.get("code", "")),
                    language=str(body.get("language") or "python"),
                    test_cases=body.get("testCases"),
                    custom_input=str(body.get("customInput", "")),
                    judge_code=str(body.get("judgeCode", "")),
                    extra_files=body.get("extraFiles"),
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/papers/upload":
                title = str(body.get("title", "")).strip()
                if not title:
                    raise ValueError("试卷名称不能为空")
                duration_mins = int(body.get("durationMins", 90) or 90)
                total_score = int(body.get("totalScore", 100) or 100)
                if duration_mins <= 0 or total_score <= 0:
                    raise ValueError("考试时长和满分必须大于 0")

                questions = body.get("questions")
                if not isinstance(questions, list) or not questions:
                    text_content = str(body.get("textContent", "")).strip()
                    if text_content:
                        questions = [
                            {
                                "id": "q1",
                                "type": "code" if body.get("subject") == "python" else "short",
                                "score": total_score,
                                "prompt": text_content,
                                "answerKey": "",
                                "rubric": "",
                                "starterCode": "",
                                "testCases": [],
                            }
                        ]
                    else:
                        questions = [
                            {
                                "id": "q1",
                                "type": "code" if body.get("subject") == "python" else "math",
                                "score": total_score,
                                "prompt": "请对照左侧导入的原卷作答（可直接输入文字、写代码、贴原题截图或 Ctrl+V 粘贴手写解答照片）。",
                                "answerKey": "",
                                "rubric": "",
                                "starterCode": "",
                                "testCases": [],
                            }
                        ]
                else:
                    norm_qs = []
                    for i, q in enumerate(questions, start=1):
                        if not isinstance(q, dict):
                            continue
                        norm_qs.append({
                            "id": f"q{i}",
                            "type": str(q.get("type") or ("code" if body.get("subject") == "python" or body.get("courseKind") in ("python", "c") else "math")),
                            "score": max(1, int(q.get("score", 20) or 20)),
                            "prompt": str(q.get("prompt") or "").strip() or f"第 {i} 题",
                            "answerKey": str(q.get("answerKey") or ""),
                            "rubric": str(q.get("rubric") or ""),
                            "starterCode": str(q.get("starterCode") or ""),
                            "language": str(q.get("language") or ("c" if body.get("courseKind") == "c" else "python")),
                            "judgeCode": str(q.get("judgeCode") or ""),
                            "extraFiles": [
                                {"name": name, "content": content}
                                for name, content in _sanitize_extra_files(q.get("extraFiles"))
                            ],
                            "testCases": q.get("testCases") if isinstance(q.get("testCases"), list) else [],
                        })
                    questions = norm_qs

                paper_id = "paper_" + uuid.uuid4().hex[:10]
                paper = {
                    "id": paper_id,
                    "title": title,
                    "subject": str(body.get("subject", "calc")),
                    "termId": str(body.get("termId") or DEFAULT_TERM_ID),
                    "courseKind": str(body.get("courseKind") or ""),
                    "year": str(body.get("year") or "").strip(),
                    "durationMins": duration_mins,
                    "totalScore": total_score,
                    "sourceType": str(body.get("sourceType", "text")),
                    "fileName": str(body.get("fileName", "")),
                    "fileUrl": "",
                    "mimeType": "",
                    "questions": questions,
                    "createdAt": int(time.time() * 1000),
                }
                with DATA_LOCK:
                    if body.get("fileDataUrl"):
                        saved_name, mime_type = save_data_url_to_file(
                            str(body["fileDataUrl"]), paper["fileName"]
                        )
                        paper["fileUrl"] = f"/files/{saved_name}"
                        paper["mimeType"] = mime_type
                    paper["prepared"] = paper["sourceType"] not in ("pdf", "image") and all(
                        not is_placeholder_prompt(question["prompt"]) for question in questions
                    ) and sum(question["score"] for question in questions) == total_score
                    write_json_file(PAPERS_DIR / f"{paper_id}.json", paper)
                self._send_json(HTTPStatus.OK, {"ok": True, "paper": paper})
                return

            if path == "/api/papers/questions":
                with DATA_LOCK:
                    paper_path, paper = paper_by_id(body.get("paperId"))
                    if int(body.get("baseVersion") or 0) != int(paper.get("questionsVersion") or 0):
                        raise ValueError("这份卷的题面已在别处修改，请重新打开后再编辑。")
                    update_paper_questions(paper, body.get("questions"), meta=body.get("meta"))
                    write_json_file(paper_path, paper)
                self._send_json(HTTPStatus.OK, {"ok": True, "paper": paper})
                return

            if path == "/api/papers/inspect":
                _, paper = paper_by_id(body.get("paperId"))
                count, questions = pdf_info(str(paper.get("fileUrl") or ""))
                self._send_json(HTTPStatus.OK, {"ok": True, "pageCount": count, "suggestedQuestions": questions})
                return

            if path == "/api/papers/visibility":
                with DATA_LOCK:
                    paper_path, paper = paper_by_id(body.get("paperId"))
                    paper["hidden"] = bool(body.get("hidden"))
                    write_json_file(paper_path, paper)
                self._send_json(HTTPStatus.OK, {"ok": True, "paper": paper})
                return

            if path == "/api/mistakes/export":
                with DATA_LOCK:
                    mistakes = read_json_file(MISTAKES_PATH, [])
                    attempts = read_attempts()
                try:
                    raw_bytes, mime_type, ext = build_mistakes_markdown_export(
                        mistakes if isinstance(mistakes, list) else [],
                        attempts if isinstance(attempts, dict) else {},
                        body.get("ids"),
                        body.get("options"),
                        body.get("subjectLabels"),
                        str(body.get("title") or "错题本导出"),
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                fname = f"错题本_{date.today().isoformat()}.{ext}"
                encoded_name = urllib.parse.quote(fname)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", mime_type)
                self.send_header("Content-Length", str(len(raw_bytes)))
                self.send_header("X-Export-Ext", ext)
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{encoded_name}")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw_bytes)
                return

            if path == "/api/mistakes":
                added_count = 0
                updated_count = 0
                saved_ids: list[str] = []
                with DATA_LOCK:
                    mistakes = read_json_file(MISTAKES_PATH, [])
                    if not isinstance(mistakes, list):
                        mistakes = []
                    action = body.get("action")
                    purge_imgs: list[str] = []
                    if action in ("toggle", "review", "visibility", "update") and body.get("id"):
                        for m in mistakes:
                            if m.get("id") == body["id"]:
                                if action == "visibility":
                                    m["hidden"] = bool(body.get("hidden"))
                                elif action == "toggle":
                                    m["mastered"] = bool(body.get("mastered", not m.get("mastered")))
                                    if m["mastered"]:
                                        m["dueDate"] = ""
                                    else:
                                        apply_review(m, "queue", date.today())
                                elif action == "update":
                                    if "subject" in body and str(body.get("subject") or "").strip():
                                        m["subject"] = str(body.get("subject")).strip()[:80]
                                    if "questionType" in body:
                                        qt = str(body.get("questionType") or "").strip()
                                        if qt in ("math", "code", "short"):
                                            m["questionType"] = qt
                                    if "paperTitle" in body:
                                        m["paperTitle"] = str(body.get("paperTitle") or "").strip()[:120] or m.get("paperTitle") or "错题记录"
                                    if "topic" in body:
                                        m["topic"] = str(body.get("topic") or "").strip()[:100]
                                    if "errorType" in body:
                                        m["errorType"] = _normalize_error_type(body.get("errorType"))
                                    if "note" in body:
                                        m["note"] = str(body.get("note") or "").strip()[:4000]
                                    if "prompt" in body:
                                        m["prompt"] = str(body.get("prompt") or "").strip()
                                    if "standardSolution" in body:
                                        m["standardSolution"] = str(body.get("standardSolution") or "").strip()
                                    if "refImages" in body:
                                        m["refImages"] = _save_image_list(body.get("refImages"))
                                    if "mastered" in body:
                                        is_m = bool(body.get("mastered"))
                                        m["mastered"] = is_m
                                        if is_m:
                                            m["dueDate"] = ""
                                        elif not m.get("dueDate"):
                                            m["dueDate"] = (date.today() + timedelta(days=1)).isoformat()
                                else:
                                    outcome = str(body.get("outcome"))
                                    if outcome not in ("correct", "retry", "later", "queue") or m.get("resolved"):
                                        raise ValueError("此错题无法记录这次复习。")
                                    apply_review(
                                        m,
                                        outcome,
                                        date.fromisoformat(str(body.get("date"))),
                                        body.get("answer"),
                                        change_outcome=bool(body.get("changeOutcome")),
                                        review_images=body.get("reviewImages"),
                                    )
                                updated_count += 1
                    elif action == "manual_add":
                        prompt_text = str(body.get("prompt") or "").strip()
                        ref_imgs = _save_image_list(body.get("refImages"))
                        if not prompt_text and not ref_imgs:
                            raise ValueError("请至少填写题干或粘贴原题截图。")
                        due_str = str(body.get("dueDate") or "").strip()
                        if due_str:
                            due_val = date.fromisoformat(due_str).isoformat()
                        else:
                            due_val = (date.today() + timedelta(days=1)).isoformat()
                        q_type = str(body.get("questionType") or "math")
                        if q_type not in ("math", "code", "short"):
                            q_type = "short"
                        mistakes.insert(
                            0,
                            {
                                "id": "m_" + uuid.uuid4().hex[:10],
                                "attemptId": "",
                                "qId": "",
                                "subject": str(body.get("subject") or "calc"),
                                "termId": str(body.get("termId") or DEFAULT_TERM_ID),
                                "topic": str(body.get("topic") or "").strip()[:100],
                                "errorType": _normalize_error_type(body.get("errorType")),
                                "paperTitle": str(body.get("paperTitle") or "手动录入").strip()[:120] or "手动录入",
                                "prompt": prompt_text,
                                "refImages": ref_imgs,
                                "userAnswer": str(body.get("userAnswer") or ""),
                                "lostScore": body.get("lostScore"),
                                "feedback": str(body.get("feedback") or "").strip(),
                                "standardSolution": str(body.get("standardSolution") or "").strip(),
                                "note": str(body.get("note") or "").strip()[:4000],
                                "images": [],
                                "questionType": q_type,
                                "testCases": normalize_test_cases(body.get("testCases")),
                                "mastered": False,
                                "resolved": False,
                                "dueDate": due_val,
                                "createdAt": int(time.time() * 1000),
                            },
                        )
                        added_count += 1
                    elif action == "rename_topic":
                        raw_from = body.get("fromTopics") or []
                        from_set = {str(t).strip() for t in raw_from if str(t).strip()}
                        to_topic = str(body.get("toTopic") or "").strip()[:100]
                        subj_filter = str(body.get("subject") or "").strip()
                        term_filter = str(body.get("termId") or "").strip()
                        if not from_set or not to_topic:
                            raise ValueError("请选择原考点并填写目标考点名称。")
                        for m in mistakes:
                            if not isinstance(m, dict) or m.get("hidden"):
                                continue
                            if subj_filter and m.get("subject") != subj_filter:
                                continue
                            if term_filter and (m.get("termId") or DEFAULT_TERM_ID) != term_filter:
                                continue
                            if str(m.get("topic") or "").strip() in from_set:
                                m["topic"] = to_topic
                                updated_count += 1
                    elif action == "batch_update":
                        id_set = {str(x) for x in (body.get("ids") or []) if str(x)}
                        op = str(body.get("op") or "").strip()
                        if not id_set:
                            raise ValueError("请先勾选要操作的错题。")
                        if op == "purge":
                            kept_m: list[dict[str, Any]] = []
                            for m in mistakes:
                                if isinstance(m, dict) and str(m.get("id") or "") in id_set:
                                    updated_count += 1
                                    purge_imgs.extend(str(img) for img in (m.get("images") or []))
                                    purge_imgs.extend(str(img) for img in (m.get("refImages") or []))
                                    for rev in (m.get("reviews") or []):
                                        if isinstance(rev, dict):
                                            purge_imgs.extend(str(img) for img in (rev.get("reviewImages") or []))
                                else:
                                    kept_m.append(m)
                            mistakes = kept_m
                        else:
                            for m in mistakes:
                                if not isinstance(m, dict) or str(m.get("id") or "") not in id_set:
                                    continue
                                if op == "meta":
                                    if body.get("setTopic"):
                                        m["topic"] = str(body.get("topic") or "").strip()[:100]
                                    if body.get("setErrorType"):
                                        m["errorType"] = _normalize_error_type(body.get("errorType"))
                                    updated_count += 1
                                elif op == "mastered":
                                    flag = bool(body.get("mastered", True))
                                    m["mastered"] = flag
                                    if flag:
                                        m["dueDate"] = ""
                                    else:
                                        m["resolved"] = False
                                        m["reviewStreak"] = 0
                                        m["dueDate"] = (date.today() + timedelta(days=1)).isoformat()
                                    updated_count += 1
                                elif op == "visibility":
                                    m["hidden"] = bool(body.get("hidden", True))
                                    updated_count += 1
                                else:
                                    raise ValueError(f"不支持的批量错题操作：{op}")
                    elif action:
                        raise ValueError(f"不支持的错题操作：{action}")
                    else:
                        incoming = body.get("items") or ([body.get("item")] if body.get("item") else [])
                        for item in incoming:
                            if not isinstance(item, dict):
                                continue
                            saved_imgs: list[str] = []
                            for img in item.get("images") or []:
                                if isinstance(img, str) and img.startswith("data:image/"):
                                    fname, _ = save_data_url_to_file(img, allow_pdf=False)
                                    saved_imgs.append(f"/files/{fname}")
                                elif isinstance(img, str) and img.startswith("/files/"):
                                    saved_imgs.append(img)
                            ref_imgs = _save_image_list(item.get("refImages"))
                            q_type = str(item.get("questionType") or "").strip()
                            if q_type not in ("math", "code", "short"):
                                q_type = "math" if item.get("subject", "calc") in ("calc",) else "short"
                            due_raw = str(item.get("dueDate") or "").strip()
                            try:
                                due_val = date.fromisoformat(due_raw).isoformat() if due_raw else (date.today() + timedelta(days=1)).isoformat()
                            except ValueError:
                                due_val = (date.today() + timedelta(days=1)).isoformat()
                            attempt_id = str(item.get("attemptId", "")).strip()
                            q_id = str(item.get("qId", "")).strip()
                            existing = None
                            if attempt_id and q_id:
                                existing = next(
                                    (m for m in mistakes if isinstance(m, dict) and str(m.get("attemptId", "")).strip() == attempt_id and str(m.get("qId", "")).strip() == q_id),
                                    None,
                                )
                            if existing is not None:
                                existing["subject"] = item.get("subject", existing.get("subject", "calc"))
                                existing["termId"] = item.get("termId") or existing.get("termId") or DEFAULT_TERM_ID
                                existing["topic"] = item.get("topic", existing.get("topic", ""))
                                if "errorType" in item:
                                    existing["errorType"] = _normalize_error_type(item.get("errorType"))
                                existing["paperTitle"] = item.get("paperTitle", existing.get("paperTitle", ""))
                                existing["prompt"] = item.get("prompt", existing.get("prompt", ""))
                                existing["userAnswer"] = str(item.get("userAnswer", ""))
                                existing["lostScore"] = item.get("lostScore")
                                existing["feedback"] = item.get("feedback", "")
                                existing["standardSolution"] = item.get("standardSolution", "")
                                existing["images"] = saved_imgs
                                if ref_imgs:
                                    existing["refImages"] = ref_imgs
                                if "note" in item:
                                    existing["note"] = str(item.get("note") or "").strip()[:4000]
                                updated_count += 1
                                saved_ids.append(existing["id"])
                            else:
                                mistakes.insert(
                                    0,
                                    {
                                        "id": item.get("id") or ("m_" + uuid.uuid4().hex[:10]),
                                        "attemptId": attempt_id,
                                        "qId": q_id,
                                        "subject": item.get("subject", "calc"),
                                        "termId": str(item.get("termId") or DEFAULT_TERM_ID),
                                        "topic": str(item.get("topic") or ""),
                                        "errorType": _normalize_error_type(item.get("errorType")),
                                        "paperTitle": item.get("paperTitle", ""),
                                        "prompt": item.get("prompt", ""),
                                        "refImages": ref_imgs,
                                        "userAnswer": str(item.get("userAnswer", "")),
                                        "lostScore": item.get("lostScore"),
                                        "feedback": item.get("feedback", ""),
                                        "standardSolution": item.get("standardSolution", ""),
                                        "note": str(item.get("note") or "").strip()[:4000],
                                        "images": saved_imgs,
                                        "questionType": q_type,
                                        "mastered": False,
                                        "resolved": False,
                                        "dueDate": due_val,
                                        "createdAt": int(time.time() * 1000),
                                    },
                                )
                                added_count += 1
                                saved_ids.append(mistakes[0]["id"])
                    write_json_file(MISTAKES_PATH, mistakes)
                    if purge_imgs:
                        _cleanup_unreferenced_files(purge_imgs, mistakes=mistakes)
                self._send_json(HTTPStatus.OK, {"ok": True, "mistakes": mistakes, "addedCount": added_count,
                                                "updatedCount": updated_count, "savedIds": list(dict.fromkeys(saved_ids))})
                return

            if path == "/api/mobile-upload/start":
                targets = body.get("targets") if isinstance(body.get("targets"), list) else []
                clean_targets = [
                    {"id": str(t.get("id") or "sheet")[:80], "label": str(t.get("label") or "整张答题卡")[:80]}
                    for t in targets[:62] if isinstance(t, dict)
                ]
                res = MOBILE_UPLOAD.start(str(body.get("paperTitle") or ""), clean_targets)
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/mobile-upload/ack":
                result = MOBILE_UPLOAD.receipt(str(body.get("token") or ""), int(body.get("through") or 0))
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/mobile-upload/stop":
                token = str(body.get("token") or "")
                if body.get("drain"):
                    finished = MOBILE_UPLOAD.finish(token)
                    self._send_json(HTTPStatus.OK, {"ok": True, "finished": finished})
                else:
                    MOBILE_UPLOAD.stop(token or None)
                    self._send_json(HTTPStatus.OK, {"ok": True})
                return

            if path == "/api/papers/from-mistakes":
                ids = body.get("mistakeIds") or []
                if not isinstance(ids, list) or not ids:
                    raise ValueError("请先筛选出要组卷的错题。")
                id_set = [str(x) for x in ids[:60]]
                with DATA_LOCK:
                    mistakes = read_json_file(MISTAKES_PATH, [])
                    attempts = read_attempts()
                by_id = {str(m.get("id")): m for m in mistakes if isinstance(m, dict) and not m.get("hidden")}
                selected = [by_id[mid] for mid in id_set if mid in by_id]
                if not selected:
                    raise ValueError("没有找到可用于组卷的错题。")
                subj = str(body.get("subject") or selected[0].get("subject") or "calc")
                term_id = str(body.get("termId") or selected[0].get("termId") or DEFAULT_TERM_ID)
                questions = []
                for idx, m in enumerate(selected, 1):
                    att = attempts.get(m.get("attemptId") or "") or {}
                    orig_qs = (att.get("paper") or {}).get("questions") or []
                    orig_q = next((q for q in orig_qs if q.get("id") == m.get("qId")), None) or {}
                    q_type = m.get("questionType") or orig_q.get("type") or "math"
                    m_subj = str(m.get("subject") or subj)
                    prompt = m.get("prompt") or orig_q.get("prompt") or ""
                    if is_placeholder_prompt(prompt):
                        prompt = ""
                    ref_imgs = m.get("refImages") or orig_q.get("refImages") or []
                    src_page = int(m.get("sourcePage") or orig_q.get("sourcePage") or 0)
                    paper_url = m.get("paperFileUrl") or (att.get("paper") or {}).get("fileUrl") or ""
                    score_val = 10
                    if m.get("lostScore"):
                        try:
                            score_val = max(5, min(30, int(round(float(m["lostScore"])))))
                        except (TypeError, ValueError):
                            score_val = 10
                    questions.append({
                        "id": f"q{idx}",
                        "number": str(idx),
                        "type": q_type,
                        "score": score_val,
                        "prompt": prompt or f"来源：{m.get('paperTitle', '错题')} 第 {m.get('number') or orig_q.get('number') or idx} 题",
                        "answerKey": str(m.get("standardSolution") or orig_q.get("answerKey") or ""),
                        "rubric": str(m.get("feedback") or orig_q.get("rubric") or ""),
                        "topic": str(m.get("topic") or orig_q.get("topic") or ""),
                        "sourcePage": src_page,
                        "paperFileUrl": paper_url,
                        "refImages": list(ref_imgs),
                        "starterCode": str(orig_q.get("starterCode") or ""),
                        "language": str(orig_q.get("language") or ("c" if m_subj == "c" else "python")),
                        "judgeCode": str(orig_q.get("judgeCode") or ""),
                        "extraFiles": orig_q.get("extraFiles") if isinstance(orig_q.get("extraFiles"), list) else [],
                        "testCases": list(m.get("testCases") or orig_q.get("testCases") or []),
                        "testsVerified": bool(m.get("testsVerified") or orig_q.get("testsVerified")),
                    })
                paper_id = "paper_" + uuid.uuid4().hex[:10]
                paper = {
                    "id": paper_id,
                    "title": str(body.get("title") or f"错题重练卷（{len(questions)} 题）").strip()[:120],
                    "subject": subj,
                    "termId": term_id,
                    "courseKind": str(body.get("courseKind") or ("python" if subj == "python" else "math" if subj == "calc" else "")),
                    "prepared": True,
                    "durationMins": max(10, min(180, int(body.get("durationMins") or max(20, len(questions) * 8)))),
                    "totalScore": sum(q["score"] for q in questions),
                    "sourceType": "text",
                    "fileName": "",
                    "fileUrl": "",
                    "mimeType": "",
                    "questions": questions,
                    "createdAt": int(time.time() * 1000),
                }
                with DATA_LOCK:
                    write_json_file(PAPERS_DIR / f"{paper_id}.json", paper)
                self._send_json(HTTPStatus.OK, {"ok": True, "paper": paper})
                return

            if path == "/api/ai/check-mistake":
                cfg = get_ai_config()
                mid = str(body.get("mistakeId") or "")
                if not mid:
                    raise ValueError("缺少错题 ID。")
                with DATA_LOCK:
                    mistakes = read_json_file(MISTAKES_PATH, [])
                    attempts = read_attempts()
                m = next((row for row in mistakes if isinstance(row, dict) and row.get("id") == mid), None)
                if not m:
                    raise ValueError("找不到这道错题。")
                att = attempts.get(m.get("attemptId") or "") or {}
                orig_qs = (att.get("paper") or {}).get("questions") or []
                orig_q = next((q for q in orig_qs if q.get("id") == m.get("qId")), None) or {}
                ans_text = str(body.get("answerText") or "").strip()
                ans_imgs = _save_image_list(body.get("answerImages"))
                if not ans_text and not ans_imgs:
                    raise ValueError("请先输入这次重做的文字/代码，或粘贴手写照片。")
                parts: list[dict[str, Any]] = []
                has_images = False
                q_prompt = m.get("prompt") or orig_q.get("prompt") or ""
                sol = m.get("standardSolution") or orig_q.get("answerKey") or ""
                parts.append({
                    "type": "text",
                    "text": (
                        f"请核对学生对这道错题的【本次重做】是否正确。\n"
                        f"学科：{m.get('subject', '')}，考点：{m.get('topic', '')}\n"
                        f"原题：{q_prompt or '见所附原题图/原卷页'}\n"
                        f"参考答案：{sol}\n"
                        f"学生本次文字/代码作答：{ans_text or '（见所附重做照片）'}\n"
                        f"{MATH_LATEX_FORMAT}\n"
                        f'请严格只输出一个合法 JSON 对象：{{"verdict": "correct|partial|wrong", "feedback": "指出对错与具体步骤问题", "standardSolution": "简明标准解答"}}'
                    ),
                })
                paper_url = m.get("paperFileUrl") or (att.get("paper") or {}).get("fileUrl") or ""
                src_page = int(m.get("sourcePage") or orig_q.get("sourcePage") or 0)
                if paper_url.endswith(".pdf") and src_page > 0 and has_pymupdf():
                    for num, img_data in pdf_page_images(paper_url, {src_page}).items():
                        has_images = True
                        parts.append({"type": "text", "text": f"[原卷 PDF 第 {num} 页]"})
                        parts.append({"type": "image_url", "image_url": {"url": img_data}})
                elif paper_url:
                    img_data = file_to_data_url(paper_url)
                    if img_data:
                        has_images = True
                        parts.append({"type": "text", "text": "[原卷图片]"})
                        parts.append({"type": "image_url", "image_url": {"url": img_data}})
                for ref_url in (m.get("refImages") or orig_q.get("refImages") or []):
                    data_u = file_to_data_url(str(ref_url))
                    if data_u:
                        has_images = True
                        parts.append({"type": "text", "text": "[原题截图]"})
                        parts.append({"type": "image_url", "image_url": {"url": data_u}})
                for idx_img, ans_u in enumerate(ans_imgs, 1):
                    data_u = file_to_data_url(ans_u)
                    if data_u:
                        has_images = True
                        parts.append({"type": "text", "text": f"[学生本次重做照片 #{idx_img}]"})
                        parts.append({"type": "image_url", "image_url": {"url": data_u}})
                if has_images and not cfg["visionTested"]:
                    raise ValueError("包含图片，请先在 AI 设置中通过图片能力测试。")
                model = cfg["visionModel"] if (has_images and cfg["visionModel"]) else cfg["textModel"]
                ai_cfg = effective_vision_cfg(cfg) if has_images else cfg
                msgs = [
                    {"role": "system", "content": "你是严谨的浙江大学课程助教，请只输出合法 JSON。"},
                    {"role": "user", "content": parts if has_images else parts[0]["text"]},
                ]
                reply = call_openai_compat(ai_cfg, model, msgs, temperature=0.2)
                parsed = strip_thinking_and_extract_json(reply)
                verdict = str(parsed.get("verdict") or "partial")
                if verdict not in ("correct", "partial", "wrong"):
                    verdict = "partial"
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "verdict": verdict,
                    "feedback": str(parsed.get("feedback") or ""),
                    "standardSolution": str(parsed.get("standardSolution") or sol),
                    "reviewImages": ans_imgs,
                })
                return

            if path == "/api/ai/test":
                stored = get_ai_config()
                modality = str(body.get("modality", "text"))
                raw_key = str(body.get("apiKey", "")).strip()
                target_url = str(body.get("baseUrl") or stored["baseUrl"]).strip()
                if "visionBaseUrl" in body:
                    target_vurl = str(body.get("visionBaseUrl") or "").strip()
                else:
                    target_vurl = stored["visionBaseUrl"] if not body.get("baseUrl") else ""
                raw_vkey = str(body.get("visionApiKey", "")).strip()

                text_mismatch_unfilled = (
                    raw_key in ("", "__KEEP__")
                    and not _is_local_ai_url(target_url)
                    and stored["baseUrl"]
                    and normalize_openai_base(target_url) != normalize_openai_base(stored["baseUrl"])
                )
                if modality == "image" and target_vurl:
                    resolved_text_key = (
                        stored["apiKey"]
                        if text_mismatch_unfilled
                        else _resolve_req_key(raw_key, target_url, stored["baseUrl"], stored["apiKey"], "Base URL")
                    )
                    resolved_vkey = _resolve_req_key(
                        raw_vkey, target_vurl, stored["visionBaseUrl"], stored["visionApiKey"], "视觉接口地址"
                    )
                else:
                    resolved_text_key = _resolve_req_key(raw_key, target_url, stored["baseUrl"], stored["apiKey"], "Base URL")
                    resolved_vkey = (
                        _resolve_req_key(raw_vkey, target_vurl, stored["visionBaseUrl"], stored["visionApiKey"], "视觉接口地址")
                        if target_vurl else ""
                    )

                cfg = {
                    "baseUrl": stored["baseUrl"] if (modality == "image" and target_vurl and text_mismatch_unfilled) else target_url,
                    "apiKey": resolved_text_key,
                    "visionBaseUrl": target_vurl,
                    "visionApiKey": resolved_vkey,
                    "textModel": str(body.get("textModel") or stored["textModel"]).strip(),
                    "visionModel": str(body.get("visionModel", stored["visionModel"])).strip(),
                }
                if modality == "image":
                    # Fixed 2×2 red PNG. Connection testing never reads student attachments.
                    red_png = "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGP8z8DAwMDAxMDAwMDAAAANHQEDasKb6QAAAABJRU5ErkJggg=="
                    message = [
                        {"type": "text", "text": "图片是纯色。判断颜色并只用英文答 RED、GREEN 或 BLUE。"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + red_png}},
                    ]
                    model = cfg["visionModel"] or cfg["textModel"]
                    call_cfg = effective_vision_cfg(cfg)
                else:
                    message = "请只回复 OK"
                    model = cfg["textModel"]
                    call_cfg = cfg
                reply = call_openai_compat(
                    call_cfg,
                    model,
                    [{"role": "user", "content": message}],
                    temperature=0,
                    max_tokens=2048,
                )
                clean_reply = re.sub(r"<think>[\s\S]*?</think>", "", reply, flags=re.I).strip() or reply.strip()
                if modality == "image" and ("红" not in clean_reply and not re.search(r"\bred\b", clean_reply, re.I)):
                    raise ValueError("接口有回复，但没有识别出测试图片的颜色，请检查选择的图片模型。")
                auto_save = bool(body.get("autoSave"))
                saved_ok = False
                incoming_models = body.get("cachedModels")
                incoming_vmodels = body.get("visionCachedModels")
                with DATA_LOCK:
                    current = get_ai_config()
                    if auto_save:
                        same_provider = normalize_openai_base(current["baseUrl"]) == normalize_openai_base(cfg["baseUrl"]) and current["apiKey"] == cfg["apiKey"]
                        cur_eff_v = effective_vision_cfg(current)
                        new_eff_v = effective_vision_cfg(cfg)
                        same_vision_provider = (
                            normalize_openai_base(cur_eff_v["baseUrl"]) == normalize_openai_base(new_eff_v["baseUrl"])
                            and cur_eff_v["apiKey"] == new_eff_v["apiKey"]
                        )
                        cached_models = (
                            [str(m).strip() for m in incoming_models if str(m).strip()]
                            if isinstance(incoming_models, list) and incoming_models
                            else current["cachedModels"]
                        )
                        vision_cached_models = (
                            [str(m).strip() for m in incoming_vmodels if str(m).strip()]
                            if isinstance(incoming_vmodels, list) and incoming_vmodels
                            else (current["visionCachedModels"] if cfg["visionBaseUrl"] else [])
                        )
                        updated = {
                            "baseUrl": cfg["baseUrl"],
                            "apiKey": cfg["apiKey"],
                            "textModel": cfg["textModel"],
                            "visionModel": cfg["visionModel"],
                            "visionBaseUrl": cfg["visionBaseUrl"],
                            "visionApiKey": cfg["visionApiKey"],
                            "cachedModels": cached_models,
                            "visionCachedModels": vision_cached_models,
                            "textTested": True if modality == "text" else (same_provider and cfg["textModel"] == current["textModel"] and current["textTested"]),
                            "visionTested": True if modality == "image" else (same_vision_provider and (cfg["visionModel"] or cfg["textModel"]) == (current["visionModel"] or current["textModel"]) and current["visionTested"]),
                        }
                        write_json_file(CONFIG_PATH, updated)
                        current = updated
                        saved_ok = True
                    else:
                        if modality == "image":
                            cur_eff_v = effective_vision_cfg(current)
                            new_eff_v = effective_vision_cfg(cfg)
                            same_p = normalize_openai_base(cur_eff_v["baseUrl"]) == normalize_openai_base(new_eff_v["baseUrl"]) and cur_eff_v["apiKey"] == new_eff_v["apiKey"]
                            expected = current["visionModel"] or current["textModel"]
                        else:
                            same_p = normalize_openai_base(current["baseUrl"]) == normalize_openai_base(cfg["baseUrl"]) and current["apiKey"] == cfg["apiKey"]
                            expected = current["textModel"]
                        if same_p and model == expected:
                            current["visionTested" if modality == "image" else "textTested"] = True
                            write_json_file(CONFIG_PATH, current)
                            saved_ok = True
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "reply": clean_reply,
                        "model": model,
                        "saved": saved_ok,
                        "textTested": bool(current.get("textTested")),
                        "visionTested": bool(current.get("visionTested")),
                    },
                )
                return

            if path == "/api/ai/generate-paper/cancel":
                job_id = str(body.get("jobId") or "")
                if not RECORD_ID.fullmatch(job_id):
                    raise ValueError("缺少有效的出卷任务 ID")
                with DATA_LOCK:
                    state = PAPER_GENERATION_JOBS.get(job_id, ("pending", 0))[0]
                    if state != "completed":
                        state = "cancelled"
                        PAPER_GENERATION_JOBS[job_id] = (state, time.monotonic())
                self._send_json(HTTPStatus.OK, {"ok": True, "state": state})
                return

            if path == "/api/ai/generate-paper":
                job_id = str(body.get("jobId") or "")
                if job_id:
                    if not RECORD_ID.fullmatch(job_id):
                        raise ValueError("无效的出卷任务 ID")
                    with DATA_LOCK:
                        now = time.monotonic()
                        expired = [key for key, (_, started) in PAPER_GENERATION_JOBS.items() if now - started > 900]
                        for key in expired:
                            del PAPER_GENERATION_JOBS[key]
                        if job_id in PAPER_GENERATION_JOBS:
                            raise ValueError("该出卷任务已经提交或取消。")
                        PAPER_GENERATION_JOBS[job_id] = ("running", now)
                cfg = get_ai_config()
                messages = build_generate_prompt(body)
                raw_reply = call_openai_compat(cfg, cfg["textModel"], messages, temperature=0.4)
                paper_data = strip_thinking_and_extract_json(raw_reply)
                if not isinstance(paper_data, dict) or not isinstance(paper_data.get("questions"), list) or not paper_data["questions"]:
                    raise RuntimeError("AI 返回的试卷 JSON 结构不完整，请重试")

                subj = str(body.get("subject", paper_data.get("subject", "calc")))
                kind = str(body.get("courseKind") or "")
                norm_qs = []
                for idx, q in enumerate(paper_data["questions"], start=1):
                    if not isinstance(q, dict):
                        continue
                    prompt_txt = str(q.get("prompt") or "").strip()
                    if not prompt_txt:
                        continue
                    q_type = str(q.get("type") or ("code" if subj == "python" or kind in ("python", "c") else ("math" if subj == "calc" or kind == "math" else "short")))
                    if q_type not in ("math", "code", "short"):
                        q_type = "short"
                    try:
                        q_score = max(1, min(200, int(round(float(q.get("score", 20))))))
                    except Exception:
                        q_score = 20
                    raw_tcs = q.get("testCases") if isinstance(q.get("testCases"), list) else []
                    tcs = []
                    for tc in raw_tcs:
                        if isinstance(tc, dict) and ("input" in tc or "expectedOutput" in tc):
                            tcs.append({
                                "input": str(tc.get("input", "")),
                                "expectedOutput": None if tc.get("expectedOutput") is None else str(tc.get("expectedOutput")),
                            })
                    norm_qs.append({
                        "id": f"q{len(norm_qs) + 1}",
                        "number": str(len(norm_qs) + 1),
                        "type": q_type,
                        "score": q_score,
                        "prompt": prompt_txt,
                        "answerKey": str(q.get("answerKey") or ""),
                        "rubric": str(q.get("rubric") or ""),
                        "starterCode": str(q.get("starterCode") or ""),
                        "language": str(q.get("language") or ("c" if kind == "c" else "python")),
                        "judgeCode": str(q.get("judgeCode") or ""),
                        "extraFiles": _sanitize_extra_files(q.get("extraFiles")),
                        "testCases": tcs,
                        "testsVerified": False,
                    })
                if not norm_qs:
                    raise RuntimeError("AI 未生成有效题目，请重试")

                paper_id = "paper_" + uuid.uuid4().hex[:10]
                paper = {
                    "id": paper_id,
                    "title": str(paper_data.get("title") or f"AI模拟卷·{body.get('topics', '综合')}"),
                    "subject": subj,
                    "termId": str(body.get("termId") or DEFAULT_TERM_ID),
                    "courseKind": kind,
                    "prepared": True,
                    "durationMins": max(5, int(body.get("durationMins", paper_data.get("durationMins", 60)) or 60)),
                    "totalScore": sum(q["score"] for q in norm_qs),
                    "sourceType": "ai",
                    "fileName": "",
                    "fileUrl": "",
                    "mimeType": "",
                    "questions": norm_qs,
                    "createdAt": int(time.time() * 1000),
                }
                with DATA_LOCK:
                    cancelled = bool(job_id and PAPER_GENERATION_JOBS.get(job_id, ("cancelled", 0))[0] != "running")
                    if not cancelled:
                        write_json_file(PAPERS_DIR / f"{paper_id}.json", paper)
                        if job_id:
                            PAPER_GENERATION_JOBS[job_id] = ("completed", time.monotonic())
                if cancelled:
                    try:
                        self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "已取消出卷。"})
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        pass
                else:
                    self._send_json(HTTPStatus.OK, {"ok": True, "paper": paper})
                return

            if path == "/api/ai/grade":
                cfg = get_ai_config()
                questions = body.get("questions") or []
                if not isinstance(questions, list) or not questions:
                    raise ValueError("试卷缺少题目，无法批改")
                attempt_id = str(body.get("attemptId") or "")
                snapshot_paper: dict[str, Any] | None = None
                only_q_ids = [str(x) for x in (body.get("onlyQuestionIds") or []) if str(x).strip()]
                existing_grading: dict[str, Any] = {}
                if attempt_id:
                    with DATA_LOCK:
                        attempts = read_attempts()
                        attempt = attempts.get(attempt_id)
                        if not attempt:
                            raise ValueError("请先保存作答记录，再发起批改。")
                        if attempt.get("gradeState") == "grading" and time.time() * 1000 - int(attempt.get("gradeStartedAt") or 0) < 250000:
                            raise ValueError("这场作答正在批改，请先等待当前请求完成。")
                        grade_job = uuid.uuid4().hex
                        attempt.update(gradeState="grading", gradeError="", gradeJob=grade_job, gradeStartedAt=int(time.time() * 1000))
                        write_json_file(ATTEMPTS_PATH, attempts)
                        snapshot_paper = attempt["paper"]
                        existing_grading = attempt.get("grading") or {}
                        all_qs = snapshot_paper["questions"]
                        unparsed_whole = bool(attempt.get("wholePdf")) and len(all_qs) == 1 and is_placeholder_prompt(all_qs[0].get("prompt") or "")
                        if only_q_ids and not unparsed_whole:
                            only_set = set(only_q_ids)
                            target_qs = [q for q in all_qs if str(q.get("id")) in only_set]
                            if not target_qs:
                                raise ValueError("找不到要重批的题目。")
                            use_whole_pdf = False
                            eff_total = round(sum(float(q.get("score", 0)) for q in target_qs), 1)
                        else:
                            only_q_ids = []
                            target_qs = all_qs
                            use_whole_pdf = bool(attempt.get("wholePdf"))
                            eff_total = snapshot_paper["totalScore"]
                        body.update(
                            questions=target_qs, answers=attempt.get("answers", {}),
                            answerSheetImages=attempt.get("answerSheetImages", []),
                            paperTitle=snapshot_paper["title"], subject=snapshot_paper["subject"],
                            totalScore=eff_total, paperPrepared=snapshot_paper.get("prepared"),
                            sourceType=snapshot_paper.get("sourceType"), courseKind=snapshot_paper.get("courseKind"),
                            paperFileUrl=snapshot_paper.get("fileUrl", ""),
                            wholePdf=use_whole_pdf,
                            pdfPages=attempt.get("pdfPages") or [],
                            selectedSpec=attempt.get("selectedSpec") or "",
                        )
                        questions = body["questions"]
                validate_paper_sources(body)
                messages, has_images = build_grade_messages(body)
                if has_images and not cfg["visionTested"]:
                    raise ValueError("请先在 AI 设置中保存配置并通过图片批改测试。")
                sheet_page_count = len(body.get("answerSheetImages") or [])
                model = cfg["visionModel"] if (has_images and cfg["visionModel"]) else cfg["textModel"]
                want_stream = bool(body.get("stream"))

                def send_sse(event_name: str, data_obj: dict[str, Any]) -> bool:
                    try:
                        msg = f"event: {event_name}\ndata: {json.dumps(data_obj, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(msg)
                        self.wfile.flush()
                        return True
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return False

                def _extract_stream_preview(joined: str, whole_pdf_mode: bool) -> tuple[int, int, list[str]]:
                    key_pat = r'"(?:number|qId)"\s*:\s*"?([^",}\s]{1,24})"?' if whole_pdf_mode else r'"qId"\s*:\s*"([^"]{1,32})"'
                    ids = re.findall(key_pat, joined)
                    gots = re.findall(r'"got"\s*:\s*([0-9]+(?:\.[0-9]+)?|null)', joined)
                    fulls = re.findall(r'"full"\s*:\s*([0-9]+(?:\.[0-9]+)?)', joined)
                    fbs = re.findall(r'"feedback"\s*:\s*"((?:\\.|[^"\\]){0,240})', joined)
                    lines: list[str] = []
                    sum_m = re.search(r'"summary"\s*:\s*"((?:\\.|[^"\\]){1,180})', joined)
                    if sum_m:
                        s_txt = sum_m.group(1).replace("\\n", " ").replace('\\"', '"').replace("\\\\", "\\").strip()
                        if s_txt:
                            lines.append(f"总评：{s_txt}")
                    n_items = max(len(ids), len(gots))
                    for idx in range(max(0, n_items - 5), n_items):
                        qid_lbl = ids[idx] if idx < len(ids) else str(idx + 1)
                        got_lbl = gots[idx] if idx < len(gots) else "…"
                        full_lbl = fulls[idx] if idx < len(fulls) else ""
                        fb_raw = fbs[idx] if idx < len(fbs) else ""
                        fb_txt = fb_raw.replace("\\n", " ").replace('\\"', '"').replace("\\\\", "\\").strip()
                        score_str = f"{got_lbl}/{full_lbl}" if full_lbl else str(got_lbl)
                        lines.append(f"第 {qid_lbl} 题 · {score_str} 分" + (f"：{fb_txt[:90]}" if fb_txt else ""))
                    return len(ids), len(gots), lines

                try:
                    if want_stream:
                        self.send_response(HTTPStatus.OK)
                        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                        self.send_header("Cache-Control", "no-cache, no-store")
                        self.send_header("Connection", "close")
                        self.send_header("X-Accel-Buffering", "no")
                        self.end_headers()
                        sse_started = True
                        client_alive = send_sse(
                            "start",
                            {
                                "model": model,
                                "questionCount": len(questions),
                                "wholePdf": bool(body.get("wholePdf")),
                                "hasImages": has_images,
                            },
                        )
                        content_buf: list[str] = []
                        reason_tail: list[str] = []
                        state_s: dict[str, Any] = {
                            "chars": 0,
                            "rchars": 0,
                            "last_emit": 0.0,
                            "last_chars": 0,
                            "last_kind": "",
                            "last_cancel_check": 0.0,
                            "alive": client_alive,
                        }

                        def _on_delta(kind: str, txt: str) -> None:
                            if not state_s["alive"]:
                                return
                            if kind == "reasoning":
                                state_s["rchars"] += len(txt)
                                reason_tail.append(txt)
                                if len(reason_tail) > 40:
                                    del reason_tail[: len(reason_tail) - 20]
                            else:
                                state_s["chars"] += len(txt)
                                content_buf.append(txt)
                            now_t = time.monotonic()
                            kind_changed = state_s["last_kind"] != kind
                            delta_sz = (state_s["chars"] + state_s["rchars"]) - state_s["last_chars"]
                            if not kind_changed and (now_t - state_s["last_emit"] < 0.14) and delta_sz < 80:
                                return
                            state_s["last_emit"] = now_t
                            state_s["last_chars"] = state_s["chars"] + state_s["rchars"]
                            state_s["last_kind"] = kind
                            if kind == "reasoning":
                                snip = "".join(reason_tail)[-300:].strip()
                                det_n, sc_n, p_lines = 0, 0, []
                            else:
                                joined_c = "".join(content_buf)
                                det_n, sc_n, p_lines = _extract_stream_preview(joined_c, bool(body.get("wholePdf")))
                                snip = ""
                            state_s["alive"] = send_sse(
                                "delta",
                                {
                                    "kind": kind,
                                    "chars": state_s["chars"],
                                    "reasoningChars": state_s["rchars"],
                                    "detectedItems": det_n,
                                    "scoredItems": sc_n,
                                    "totalItems": len(questions),
                                    "snippet": snip,
                                    "previewLines": p_lines,
                                },
                            )

                        def _should_cancel() -> bool:
                            if not state_s["alive"]:
                                return True
                            if attempt_id and grade_job:
                                now_t = time.monotonic()
                                if now_t - state_s["last_cancel_check"] >= 0.8:
                                    state_s["last_cancel_check"] = now_t
                                    with DATA_LOCK:
                                        att_cur = read_attempts().get(attempt_id)
                                        if att_cur and att_cur.get("gradeJob") != grade_job:
                                            return True
                            return False

                        raw_reply = call_openai_compat_stream(
                            effective_vision_cfg(cfg) if has_images else cfg,
                            model,
                            messages,
                            temperature=0.2,
                            on_delta=_on_delta,
                            should_cancel=_should_cancel,
                        )
                    else:
                        raw_reply = call_openai_compat(
                            effective_vision_cfg(cfg) if has_images else cfg,
                            model,
                            messages,
                            temperature=0.2,
                        )
                except RuntimeError as exc:
                    err_low = str(exc).lower()
                    if has_images and not cfg["visionModel"] and any(
                        kw in err_low for kw in ("400", "image_url", "vision", "multimodal", "unknown variant", "not support")
                    ):
                        raise RuntimeError(
                            f"当前模型（{model}）不支持直接识别图片，且尚未配置「视觉模型」。"
                            "请点左下角「AI 设置」填入支持读图的视觉模型（如 Qwen-VL / GPT-4o / Gemini），"
                            "或先点「复制题目与作答」交给网页版 AI 批改。"
                        ) from exc
                    raise
                raw_grading = strip_thinking_and_extract_json(raw_reply)
                if not isinstance(raw_grading, dict) or not isinstance(raw_grading.get("items"), list) or not raw_grading["items"]:
                    raise RuntimeError("AI 批改返回格式异常，请重试")

                norm_items = []
                total_got = 0.0
                max_total = 0.0
                pending_count = 0
                paper_override: dict[str, Any] | None = None

                if body.get("wholePdf"):
                    dyn_questions = []
                    seen_qids: set[str] = set()
                    for idx, matched in enumerate(raw_grading["items"], 1):
                        if not isinstance(matched, dict):
                            continue
                        qid = str(matched.get("qId") or f"q{idx}")
                        if qid in seen_qids:
                            qid = f"q{idx}_{uuid.uuid4().hex[:4]}"
                        seen_qids.add(qid)
                        try:
                            full_score = max(0.5, round(float(matched.get("full") or 10), 1))
                        except (TypeError, ValueError):
                            full_score = 10.0
                        max_total += full_score
                        try:
                            got_val = float(matched.get("got"))
                            if not math.isfinite(got_val):
                                raise ValueError("NaN")
                            got_val = round(max(0.0, min(full_score, got_val)), 1)
                        except Exception:
                            got_val = None
                        if got_val is None:
                            pending_count += 1
                            status = "pending"
                            is_mistake = False
                        else:
                            total_got += got_val
                            status = "correct" if got_val >= full_score else ("partial" if got_val > 0 else "wrong")
                            is_mistake = got_val < full_score
                        number = str(matched.get("number") or idx).strip()[:24]
                        src_page = int(matched.get("sourcePage") or 0) if str(matched.get("sourcePage") or "").isdigit() else 0
                        topic = str(matched.get("topic") or "")[:100]
                        sol = str(matched.get("standardSolution") or "")
                        prompt_sum = str(matched.get("promptSummary") or matched.get("prompt") or f"原卷第 {number} 题").strip()
                        dyn_questions.append({
                            "id": qid, "number": number, "type": "math", "score": full_score,
                            "prompt": prompt_sum, "answerKey": sol, "rubric": "", "topic": topic,
                            "sourcePage": src_page, "refImages": [], "starterCode": "", "testCases": [],
                        })
                        item = {
                            "qId": qid, "got": got_val, "full": full_score, "status": status,
                            "feedback": str(matched.get("feedback") or ""), "standardSolution": sol,
                            "isMistake": is_mistake, "topic": topic,
                            "errorType": "" if status == "correct" else _normalize_error_type(matched.get("errorType")),
                            "steps": [
                                {"label": str(step.get("label") or ""), "reason": str(step.get("reason") or ""),
                                 "got": step.get("got"), "full": step.get("full")}
                                for step in (matched.get("steps") if isinstance(matched.get("steps"), list) else [])[:16]
                                if isinstance(step, dict)
                            ],
                        }
                        if sheet_page_count:
                            pages = matched.get("answerSheetPages")
                            item["answerSheetPages"] = sorted({
                                page for page in (pages if isinstance(pages, list) else [])
                                if type(page) is int and 1 <= page <= sheet_page_count
                            })
                        norm_items.append(item)
                    if not dyn_questions:
                        raise RuntimeError("AI 未从原卷识别出有效题目，请重试或改用题面设置拆题。")
                    if snapshot_paper is not None:
                        paper_override = {**snapshot_paper, "questions": dyn_questions, "totalScore": round(max_total, 1), "prepared": True}
                else:
                    raw_by_id: dict[str, dict[str, Any]] = {}
                    for it in raw_grading["items"]:
                        if isinstance(it, dict) and it.get("qId"):
                            raw_by_id[str(it["qId"])] = it

                    for idx, q in enumerate(questions):
                        qid = str(q.get("id", f"q{idx + 1}"))
                        full_score = max(1.0, float(q.get("score", 20) or 20))
                        max_total += full_score
                        matched = raw_by_id.get(qid)
                        if not matched and not sheet_page_count and idx < len(raw_grading["items"]) and isinstance(raw_grading["items"][idx], dict):
                            if not raw_grading["items"][idx].get("qId"):
                                matched = raw_grading["items"][idx]

                        if not matched:
                            pending_count += 1
                            norm_items.append({
                                "qId": qid,
                                "got": None,
                                "full": full_score,
                                "status": "pending",
                                "feedback": "AI 未返回该题评分，请手动核分",
                                "standardSolution": str(q.get("answerKey") or ""),
                                "isMistake": False,
                            })
                            continue

                        try:
                            if sheet_page_count and matched.get("status") == "pending":
                                raise ValueError("待核分")
                            got_val = float(matched.get("got"))
                            if not math.isfinite(got_val):
                                raise ValueError("NaN")
                            got_val = round(max(0.0, min(full_score, got_val)), 1)
                        except Exception:
                            got_val = None

                        if got_val is None:
                            pending_count += 1
                            status = "pending"
                            is_mistake = False
                        else:
                            total_got += got_val
                            if got_val >= full_score:
                                status = "correct"
                                is_mistake = False
                            elif got_val > 0:
                                status = "partial"
                                is_mistake = True
                            else:
                                status = "wrong"
                                is_mistake = True

                        item = {
                            "qId": qid,
                            "got": got_val,
                            "full": full_score,
                            "status": status,
                            "feedback": str(matched.get("feedback") or ""),
                            "standardSolution": str(matched.get("standardSolution") or q.get("answerKey") or ""),
                            "isMistake": is_mistake,
                            "topic": str(matched.get("topic") or q.get("topic") or "")[:100],
                            "errorType": "" if status == "correct" else _normalize_error_type(matched.get("errorType")),
                            "steps": [
                                {"label": str(step.get("label") or ""), "reason": str(step.get("reason") or ""),
                                 "got": step.get("got"), "full": step.get("full")}
                                for step in (matched.get("steps") if isinstance(matched.get("steps"), list) else [])[:16]
                                if isinstance(step, dict)
                            ],
                        }
                        if sheet_page_count:
                            pages = matched.get("answerSheetPages")
                            item["answerSheetPages"] = sorted({
                                page for page in (pages if isinstance(pages, list) else [])
                                if type(page) is int and 1 <= page <= sheet_page_count
                            })
                        norm_items.append(item)

                weak_points = raw_grading.get("weakPoints")
                if not isinstance(weak_points, list):
                    weak_points = []
                if only_q_ids and snapshot_paper is not None:
                    merged_by_id = {
                        str(it.get("qId")): it
                        for it in (existing_grading.get("items") or [])
                        if isinstance(it, dict) and it.get("qId")
                    }
                    for it in norm_items:
                        merged_by_id[str(it.get("qId"))] = it
                    final_items = []
                    total_got = 0.0
                    max_total = 0.0
                    pending_count = 0
                    for idx, q in enumerate(snapshot_paper["questions"]):
                        qid = str(q.get("id", f"q{idx + 1}"))
                        q_full = max(1.0, float(q.get("score", 20) or 20))
                        it = merged_by_id.get(qid)
                        if not it:
                            it = {
                                "qId": qid,
                                "got": None,
                                "full": q_full,
                                "status": "pending",
                                "feedback": "",
                                "standardSolution": str(q.get("answerKey") or ""),
                                "isMistake": False,
                            }
                        max_total += float(it.get("full") or q_full)
                        if it.get("got") is None:
                            pending_count += 1
                        else:
                            total_got += float(it["got"])
                        final_items.append(it)
                    norm_items = final_items
                    old_wps = [str(w) for w in (existing_grading.get("weakPoints") or []) if str(w).strip()]
                    new_wps = [str(w) for w in weak_points if str(w).strip()]
                    weak_points = list(dict.fromkeys([*old_wps, *new_wps]))[:12]
                    summary_text = str(existing_grading.get("summary") or raw_grading.get("summary") or "")
                else:
                    summary_text = str(raw_grading.get("summary") or "")

                grading = {
                    "totalScore": round(total_got, 1),
                    "maxScore": round(max_total, 1),
                    "hasPending": pending_count > 0,
                    "summary": summary_text,
                    "weakPoints": [str(w) for w in weak_points if str(w).strip()],
                    "items": norm_items,
                }
                self._finish_grading(attempt_id, grade_job, grading, paper_override=paper_override)
                done_payload = {"ok": True, "grading": grading, "usedModel": model, "paper": paper_override}
                if want_stream:
                    send_sse("done", done_payload)
                else:
                    self._send_json(HTTPStatus.OK, done_payload)
                return

            if path == "/api/ai/grade-cancel":
                aid = str(body.get("attemptId") or "")
                if not aid:
                    raise ValueError("缺少作答记录 ID")
                updated_att = None
                with DATA_LOCK:
                    attempts = read_attempts()
                    att = attempts.get(aid)
                    if att and att.get("gradeState") == "grading":
                        att.update(
                            gradeState="failed",
                            gradeJob="",
                            gradeError="已手动取消批改，可点击重试 AI 批改或手动核分。",
                            updatedAt=max(int(time.time() * 1000), int(att.get("updatedAt") or 0) + 1),
                        )
                        write_json_file(ATTEMPTS_PATH, attempts)
                    updated_att = att
                self._send_json(HTTPStatus.OK, {"ok": True, "attempt": updated_att})
                return

            if path == "/api/ai/snap-index":
                cfg = get_ai_config()
                if not cfg["visionTested"]:
                    raise ValueError("请先在 AI 设置中保存配置并通过图片批改测试。")
                with DATA_LOCK:
                    ans_urls = _normalize_snap_images(body.get("answerImages"), max_pages=30)
                    q_urls = _normalize_snap_images(body.get("questionImages"), max_pages=30)
                    ref_urls = _normalize_snap_images(body.get("refAnswerImages"), max_pages=30)
                if not ans_urls:
                    raise ValueError("请至少上传 1 张「我的作答 / 手抄题与过程」图片。")
                if len(ans_urls) + len(q_urls) + len(ref_urls) > 50:
                    raise ValueError("单次拍照批改图片总数请控制在 50 张以内。")
                model = cfg["visionModel"] or cfg["textModel"]
                messages = build_snap_index_messages(body, ans_urls, q_urls, ref_urls)
                try:
                    raw_reply = call_openai_compat(effective_vision_cfg(cfg), model, messages, temperature=0.1)
                except Exception as exc:
                    if _is_rate_limit_error(str(exc)):
                        self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": str(exc), "rateLimited": True,
                                                                         "retryAfter": getattr(exc, "retry_after", 0)})
                        return
                    raise
                parsed = strip_thinking_and_extract_json(raw_reply)
                if not isinstance(parsed, dict) or not isinstance(parsed.get("items"), list):
                    raise RuntimeError("AI 题目索引返回格式异常，请重试。")
                seen_ids: set[str] = set()
                items: list[dict[str, Any]] = []
                for idx, raw_it in enumerate(parsed["items"][:60], start=1):
                    if not isinstance(raw_it, dict):
                        continue
                    qid = str(raw_it.get("qId") or f"s{idx}").strip()[:24]
                    if not qid or qid in seen_ids:
                        qid = f"s{idx}_{uuid.uuid4().hex[:4]}"
                    seen_ids.add(qid)
                    num = str(raw_it.get("number") or idx).strip()[:24]
                    ap = _clean_page_list(raw_it.get("answerPages"), len(ans_urls))
                    if not ap:
                        ap = [min(idx, len(ans_urls))] if len(ans_urls) == 1 else list(range(1, min(len(ans_urls), 4) + 1))
                    qp = _clean_page_list(raw_it.get("questionPages"), len(q_urls))
                    rp = _clean_page_list(raw_it.get("refPages"), len(ref_urls))
                    items.append({
                        "qId": qid,
                        "number": num,
                        "answerPages": ap,
                        "questionPages": qp,
                        "refPages": rp,
                        "isProof": bool(raw_it.get("isProof")),
                        "brief": str(raw_it.get("brief") or "").strip()[:120],
                    })
                if not items:
                    raise RuntimeError("未在作答图中识别出有效题号，请检查图片清晰度后重试。")
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "model": model,
                        "summaryHint": str(parsed.get("summaryHint") or "").strip()[:200],
                        "normalizedImages": {
                            "answerImages": ans_urls,
                            "questionImages": q_urls,
                            "refAnswerImages": ref_urls,
                        },
                        "items": items,
                    },
                )
                return

            if path == "/api/ai/snap-grade-batch":
                cfg = get_ai_config()
                if not cfg["visionTested"]:
                    raise ValueError("请先在 AI 设置中保存配置并通过图片批改测试。")
                raw_batch = body.get("batchItems")
                if not isinstance(raw_batch, list) or not (1 <= len(raw_batch) <= 8):
                    raise ValueError("每批题目数量需在 1–8 题之间。")
                batch_items = [it for it in raw_batch if isinstance(it, dict)]
                if not batch_items:
                    raise ValueError("批次题目清单不能为空。")
                with DATA_LOCK:
                    ans_urls = _normalize_snap_images(body.get("answerImages"), max_pages=30)
                    q_urls = _normalize_snap_images(body.get("questionImages"), max_pages=30)
                    ref_urls = _normalize_snap_images(body.get("refAnswerImages"), max_pages=30)
                if not ans_urls:
                    raise ValueError("缺少学生作答图片，无法批改。")
                messages, used_pages = build_snap_batch_messages(body, batch_items, ans_urls, q_urls, ref_urls)
                model = cfg["visionModel"] or cfg["textModel"]
                want_stream = bool(body.get("stream"))

                def send_snap_sse(event_name: str, data_obj: dict[str, Any]) -> bool:
                    try:
                        msg = f"event: {event_name}\ndata: {json.dumps(data_obj, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(msg)
                        self.wfile.flush()
                        return True
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return False

                if want_stream:
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache, no-store")
                    self.send_header("Connection", "close")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()
                    sse_started = True
                    client_alive = send_snap_sse(
                        "start",
                        {"model": model, "batchCount": len(batch_items), "usedPages": used_pages},
                    )
                    content_buf: list[str] = []
                    state_s: dict[str, Any] = {
                        "chars": 0,
                        "rchars": 0,
                        "last_emit": 0.0,
                        "last_chars": 0,
                        "last_kind": "",
                        "alive": client_alive,
                    }

                    def _on_snap_delta(kind: str, txt: str) -> None:
                        if not state_s["alive"]:
                            return
                        if kind == "reasoning":
                            state_s["rchars"] += len(txt)
                        else:
                            state_s["chars"] += len(txt)
                            content_buf.append(txt)
                        now_t = time.monotonic()
                        kind_changed = state_s["last_kind"] != kind
                        delta_sz = (state_s["chars"] + state_s["rchars"]) - state_s["last_chars"]
                        if not kind_changed and (now_t - state_s["last_emit"] < 0.16) and delta_sz < 80:
                            return
                        state_s["last_emit"] = now_t
                        state_s["last_chars"] = state_s["chars"] + state_s["rchars"]
                        state_s["last_kind"] = kind
                        det_n = len(re.findall(r'"qId"\s*:\s*"[^"]{1,24}"', "".join(content_buf))) if content_buf else 0
                        state_s["alive"] = send_snap_sse(
                            "delta",
                            {
                                "kind": kind,
                                "chars": state_s["chars"],
                                "reasoningChars": state_s["rchars"],
                                "detectedItems": min(det_n, len(batch_items)),
                                "totalItems": len(batch_items),
                            },
                        )

                    try:
                        raw_reply = call_openai_compat_stream(
                            effective_vision_cfg(cfg),
                            model,
                            messages,
                            temperature=0.15,
                            on_delta=_on_snap_delta,
                            should_cancel=lambda: not state_s["alive"],
                        )
                        norm_items = _normalize_snap_batch_result(raw_reply, batch_items, len(ans_urls), len(q_urls))
                        send_snap_sse(
                            "done",
                            {"ok": True, "model": model, "usedPages": used_pages, "items": norm_items},
                        )
                    except Exception as exc:
                        send_snap_sse(
                            "error",
                            {"ok": False, "error": str(exc), "rateLimited": _is_rate_limit_error(str(exc)),
                             "retryAfter": getattr(exc, "retry_after", 0)},
                        )
                    return

                try:
                    raw_reply = call_openai_compat(effective_vision_cfg(cfg), model, messages, temperature=0.15)
                except Exception as exc:
                    if _is_rate_limit_error(str(exc)):
                        self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": str(exc), "rateLimited": True,
                                                                         "retryAfter": getattr(exc, "retry_after", 0)})
                        return
                    raise
                norm_items = _normalize_snap_batch_result(raw_reply, batch_items, len(ans_urls), len(q_urls))
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "model": model, "usedPages": used_pages, "items": norm_items},
                )
                return

            if path == "/api/snap/history":
                with DATA_LOCK:
                    history = read_json_file(SNAP_HISTORY_PATH, [])
                    if not isinstance(history, list):
                        history = []
                    raw_id = str(body.get("id") or "").strip()
                    existing_idx = next(
                        (i for i, row in enumerate(history) if isinstance(row, dict) and row.get("id") == raw_id),
                        -1,
                    )
                    existing_created = history[existing_idx].get("createdAt") if existing_idx >= 0 else None
                    entry = normalize_snap_history_entry(body, existing_created)
                    if existing_idx >= 0:
                        history.pop(existing_idx)
                    history.insert(0, entry)
                    evicted_imgs: list[str] = []
                    if len(history) > MAX_SNAP_HISTORY:
                        for old_row in history[MAX_SNAP_HISTORY:]:
                            if isinstance(old_row, dict):
                                for k in ("answerImages", "questionImages", "refAnswerImages"):
                                    evicted_imgs.extend(str(u) for u in (old_row.get(k) or []))
                        history = history[:MAX_SNAP_HISTORY]
                    write_json_file(SNAP_HISTORY_PATH, history)
                    if evicted_imgs:
                        _cleanup_unreferenced_files(evicted_imgs)
                self._send_json(HTTPStatus.OK, {"ok": True, "entry": entry, "history": history})
                return

            if path == "/api/themes/import":
                kind = str(body.get("kind") or "").strip()
                filename = str(body.get("filename") or "").strip()
                css_text = body.get("css")
                if not isinstance(css_text, str):
                    raise ValueError("缺少 CSS 文本内容")
                with DATA_LOCK:
                    meta = save_custom_theme_css(kind, filename, css_text)
                self._send_json(HTTPStatus.OK, {"ok": True, "theme": meta})
                return

            if path == "/api/cleanup":
                removed_papers = 0
                removed_mistakes = 0
                removed_scores = 0
                removed_files = 0
                freed_bytes = 0
                with MOBILE_UPLOAD.lock:
                    active_mobile_urls = {
                        str(ph.get("url")) for ph in MOBILE_UPLOAD.photos if isinstance(ph, dict) and ph.get("url")
                    }
                with DATA_LOCK:
                    paper_objs: list[tuple[Path, dict[str, Any]]] = []
                    if PAPERS_DIR.exists():
                        for pf in list(PAPERS_DIR.glob("*.json")):
                            p_obj = read_json_file_strict(pf, None)
                            if not isinstance(p_obj, dict):
                                raise ValueError(f"试卷索引文件 {pf.name} 格式异常，已中止清理以保护附件数据。")
                            paper_objs.append((pf, p_obj))
                    drafts = read_json_file_strict(DRAFTS_PATH, {})
                    if not isinstance(drafts, dict):
                        raise ValueError("索引文件 drafts.json 格式异常，已中止清理以保护附件数据。")
                    mistakes = read_json_file_strict(MISTAKES_PATH, [])
                    if not isinstance(mistakes, list):
                        raise ValueError("索引文件 mistakes.json 格式异常，已中止清理以保护附件数据。")
                    st = read_json_file_strict(STATE_PATH, None)
                    if STATE_PATH.exists() and not isinstance(st, dict):
                        raise ValueError("索引文件 planner_state.json 格式异常，已中止清理以保护附件数据。")
                    _collect_all_referenced_files(mistakes=mistakes, drafts=drafts, strict=True)

                    removed_paper_ids: set[str] = set()
                    for pf, p_obj in paper_objs:
                        if p_obj.get("hidden"):
                            if p_obj.get("id"):
                                removed_paper_ids.add(str(p_obj["id"]))
                            removed_paper_ids.add(pf.stem)
                            pf.unlink(missing_ok=True)
                            removed_papers += 1
                    if removed_paper_ids:
                        draft_changed = False
                        for pid_rm in removed_paper_ids:
                            if pid_rm in drafts:
                                drafts.pop(pid_rm, None)
                                draft_changed = True
                        if draft_changed:
                            write_json_file(DRAFTS_PATH, drafts)
                    kept_m = [m for m in mistakes if not (isinstance(m, dict) and m.get("hidden"))]
                    removed_mistakes = len(mistakes) - len(kept_m)
                    if removed_mistakes:
                        write_json_file(MISTAKES_PATH, kept_m)
                    mistakes = kept_m
                    if isinstance(st, dict) and isinstance(st.get("scores"), list):
                        old_scores = st["scores"]
                        kept_scores = [s for s in old_scores if not (isinstance(s, dict) and s.get("hidden"))]
                        removed_scores = len(old_scores) - len(kept_scores)
                        if removed_scores:
                            st["scores"] = kept_scores
                            st["revision"] = int(st.get("revision") or 0) + 1
                            write_json_file(STATE_PATH, st)
                    still_used = _collect_all_referenced_files(mistakes=mistakes, drafts=drafts, strict=True) | active_mobile_urls
                    now_ts = time.time()
                    if FILES_DIR.exists():
                        for fp in list(FILES_DIR.iterdir()):
                            if not fp.is_file():
                                continue
                            url_ref = f"/files/{fp.name}"
                            if url_ref in still_used:
                                continue
                            try:
                                stat = fp.stat()
                                if now_ts - stat.st_mtime < 60:
                                    continue
                                sz = stat.st_size
                                fp.unlink()
                                removed_files += 1
                                freed_bytes += sz
                            except OSError:
                                pass
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "removedPapers": removed_papers,
                        "removedMistakes": removed_mistakes,
                        "removedScores": removed_scores,
                        "removedFiles": removed_files,
                        "freedBytes": freed_bytes,
                    },
                )
                return

            if path == "/api/shutdown":
                MOBILE_UPLOAD.stop()
                self._send_json(HTTPStatus.OK, {"ok": True})
                srv = ACTIVE_SERVER
                if srv is not None:
                    threading.Timer(0.15, srv.shutdown).start()
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
        except Exception as exc:
            if grade_job:
                self._finish_grading(attempt_id, grade_job, None, str(exc))
            if sse_started:
                try:
                    err_msg = f"event: error\ndata: {json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False)}\n\n".encode("utf-8")
                    self.wfile.write(err_msg)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
            else:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

    def do_DELETE(self) -> None:
        if not self._verify_api_request():
            return
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/drafts/"):
            pid = path[len("/api/drafts/"):]
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            base_ver_raw = (qs.get("baseVersion") or [""])[0].strip()
            base_ver: int | None = None
            if base_ver_raw:
                try:
                    base_ver = int(base_ver_raw)
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "baseVersion 格式无效"})
                    return
            with DATA_LOCK:
                drafts = read_json_file(DRAFTS_PATH, {})
                if isinstance(drafts, dict) and pid in drafts:
                    current_ver = int((drafts[pid] or {}).get("updatedAt") or 0) if isinstance(drafts[pid], dict) else 0
                    if base_ver is not None and current_ver and base_ver != current_ver:
                        self._send_json(
                            HTTPStatus.CONFLICT,
                            {"ok": False, "error": "这份试卷的草稿已在另一个标签页更新，请刷新后再取消。"},
                        )
                        return
                    removed = drafts.pop(pid, None)
                    write_json_file(DRAFTS_PATH, drafts)
                    _cleanup_unreferenced_files(_collect_draft_images(removed), drafts=drafts)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if path.startswith("/api/papers/"):
            pid = path[len("/api/papers/"):]
            if not pid or Path(pid).name != pid:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid paper id"})
                return
            pfile = PAPERS_DIR / f"{pid}.json"
            with DATA_LOCK:
                obj = read_json_file(pfile, None)
                if pfile.exists():
                    pfile.unlink()
                candidates = _collect_draft_images({"paper": obj}) if isinstance(obj, dict) else []
                drafts = read_json_file(DRAFTS_PATH, {})
                if isinstance(drafts, dict) and pid in drafts:
                    removed = drafts.pop(pid, None)
                    write_json_file(DRAFTS_PATH, drafts)
                    candidates.extend(_collect_draft_images(removed))
                _cleanup_unreferenced_files(candidates, drafts=drafts)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if path.startswith("/api/mistakes/"):
            mid = path[len("/api/mistakes/"):]
            with DATA_LOCK:
                mistakes = read_json_file(MISTAKES_PATH, [])
                if not isinstance(mistakes, list):
                    mistakes = []
                kept = []
                removed_imgs: list[str] = []
                for m in mistakes:
                    if m.get("id") == mid:
                        removed_imgs.extend(str(img) for img in (m.get("images") or []))
                        removed_imgs.extend(str(img) for img in (m.get("refImages") or []))
                        for rev in (m.get("reviews") or []):
                            if isinstance(rev, dict):
                                removed_imgs.extend(str(img) for img in (rev.get("reviewImages") or []))
                    else:
                        kept.append(m)
                write_json_file(MISTAKES_PATH, kept)
                _cleanup_unreferenced_files(removed_imgs, mistakes=kept)
            self._send_json(HTTPStatus.OK, {"ok": True, "mistakes": kept})
            return

        if path.startswith("/api/snap/history/"):
            hid = path[len("/api/snap/history/"):]
            with DATA_LOCK:
                history = read_json_file(SNAP_HISTORY_PATH, [])
                if not isinstance(history, list):
                    history = []
                kept_h = []
                removed_imgs_h: list[str] = []
                for row in history:
                    if isinstance(row, dict) and row.get("id") == hid:
                        for k in ("answerImages", "questionImages", "refAnswerImages"):
                            removed_imgs_h.extend(str(u) for u in (row.get(k) or []))
                    else:
                        kept_h.append(row)
                write_json_file(SNAP_HISTORY_PATH, kept_h)
                if removed_imgs_h:
                    _cleanup_unreferenced_files(removed_imgs_h)
            self._send_json(HTTPStatus.OK, {"ok": True, "history": kept_h})
            return

        if path.startswith("/api/themes/"):
            rest = path[len("/api/themes/"):]
            parts = rest.split("/")
            if len(parts) != 2:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "主题路径格式错误"})
                return
            kind, raw_name = parts[0], urllib.parse.unquote(parts[1])
            try:
                with DATA_LOCK:
                    deleted = delete_custom_theme_css(kind, raw_name)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "deleted": deleted})
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")


def find_free_port(preferred: int) -> int:
    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("未找到可用本地端口")


@contextmanager
def acquire_startup_lock():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with (DATA_DIR / ".startup").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            if not lock.read(1):
                lock.write(b"\0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True


def find_running_service(preferred: int) -> tuple[str, int, dict[str, Any]] | None:
    for port in range(preferred, preferred + 20):
        if not _port_in_use(port):
            continue
        url = f"http://127.0.0.1:{port}/"
        try:
            req = urllib.request.Request(url + "api/health", headers={"Connection": "close"})
            with _LOCAL_OPENER.open(req, timeout=0.35) as response:
                health = json.loads(response.read(65536))
            if isinstance(health, dict) and health.get("instance") == instance_id():
                return url, port, health
        except (OSError, ValueError, urllib.error.URLError):
            continue
    return None


def shutdown_running_service(url: str, port: int, timeout: float = 5.0) -> bool:
    try:
        page_req = urllib.request.Request(url, headers={"Connection": "close"})
        with _LOCAL_OPENER.open(page_req, timeout=1.5) as response:
            html_text = response.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
        m = re.search(
            r'<meta\b(?=[^>]*\bname\s*=\s*["\']zju-token["\'])(?=[^>]*\bcontent\s*=\s*["\']([^"\']+)["\'])',
            html_text,
            re.IGNORECASE,
        )
        if not m:
            return False
        token = m.group(1).strip()
        req = urllib.request.Request(
            url + "api/shutdown",
            data=b"{}",
            headers={"Content-Type": "application/json", "X-ZJU-Token": token, "Connection": "close"},
            method="POST",
        )
        with _LOCAL_OPENER.open(req, timeout=2.0) as response:
            response.read(4096)
    except (OSError, ValueError, urllib.error.URLError):
        return False

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _port_in_use(port):
            return True
        time.sleep(0.1)
    return not _port_in_use(port)


def main() -> None:
    ensure_std_streams()
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="ZJU 学习规划看板本地服务")
    parser.add_argument("--port", type=int, default=8765, help="Preferred localhost port")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser automatically")
    args = parser.parse_args()

    no_browser = args.no_browser or (os.environ.get("ZJU_NO_BROWSER") == "1")
    with acquire_startup_lock():
        running = find_running_service(args.port)
        if running:
            url, running_port, health = running
            running_hash = str(health.get("serverHash") or "")
            if SERVER_FINGERPRINT and running_hash != SERVER_FINGERPRINT:
                print(f"检测到后台运行的是旧版服务（{url}），正在自动切换为新版...")
                if shutdown_running_service(url, running_port):
                    print("旧版服务已停止，正在启动新版服务...")
                else:
                    print("未能自动停止旧版服务，将在新端口启动新版服务...")
            else:
                print(f"已打开正在使用的学习看板：{url}")
                if not no_browser:
                    webbrowser.open(url)
                return
        ensure_dirs()
        port = find_free_port(args.port)
        url = f"http://127.0.0.1:{port}/"
        httpd = ThreadingHTTPServer(("127.0.0.1", port), StudyPlannerHandler)
        global ACTIVE_SERVER
        ACTIVE_SERVER = httpd
        serving = threading.Thread(target=httpd.serve_forever, daemon=True)
        serving.start()

    def _bg_auto_backup() -> None:
        try:
            with DATA_LOCK:
                maybe_auto_backup()
        except Exception as exc:
            print(f"自动备份跳过：{exc}", file=sys.stderr)

    threading.Thread(target=_bg_auto_backup, daemon=True).start()
    print("======================================================")
    print("  ZJU 大一学习规划看板 · AI 模拟考场本地服务")
    print("======================================================")
    print(f"访问地址: {url}")
    print(f"数据目录: {DATA_DIR}")
    print("使用期间请保持本窗口开启；按 Ctrl+C 可停止服务。")

    if not no_browser:
        threading.Timer(0.05, lambda: webbrowser.open(url)).start()

    try:
        serving.join()
    except KeyboardInterrupt:
        print("\n服务已停止。")
    finally:
        ACTIVE_SERVER = None
        httpd.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    main()
