#!/usr/bin/env python3
"""MUSE asset server v2.

Serves the static web UI, manages local configuration (library-config.json),
performs NAS directory scanning (including shared visual reference library),
supports strictly append-only (never delete/overwrite) directory creation and
image uploads, extracts color palettes, runs OpenAI-compatible Vision AI
auto-tagging / prompt generation, and serves cached WebP thumbnails over
localhost.

NAS safety policy: strictly APPEND-ONLY (create missing dirs / upload new
files with automatic _1/_2 suffix on conflict). Never deletes, overwrites,
moves, or renames existing NAS files or folders.

Usage:
    python serve.py
    python serve.py --port 8765
    python serve.py --root "\\\\188.188.188.188\\share"

Requires Pillow:  pip install pillow
"""

import argparse
import base64
import colorsys
import copy
import datetime
import hashlib
import io
import json
import math
import os
import posixpath
import re
import secrets
import socket
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import webbrowser
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote


def _configure_console_utf8():
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            kernel32.SetConsoleOutputCP(65001)
            kernel32.SetConsoleCP(65001)
        except Exception:
            pass
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:
            continue
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
            elif hasattr(stream, "buffer"):
                setattr(
                    sys,
                    stream_name,
                    io.TextIOWrapper(stream.buffer, encoding="utf-8", errors="replace", line_buffering=True),
                )
        except Exception:
            pass


_configure_console_utf8()

try:
    from PIL import Image, ImageChops, ImageOps
except ImportError:
    print("Pillow is required:  pip install pillow", file=sys.stderr)
    raise SystemExit(1)

IS_FROZEN = bool(getattr(sys, "frozen", False))
BUNDLE_DIR = (
    Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)).resolve()
    if IS_FROZEN
    else Path(__file__).resolve().parent
)
APP_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent


def _is_dir_writable(folder: Path) -> bool:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe = folder / f".muse-write-test.{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def init_data_dir() -> Path:
    candidates = [APP_DIR, Path(tempfile.gettempdir()) / "muse-asset-library"]
    for folder in candidates:
        if _is_dir_writable(folder):
            return folder
    raise RuntimeError("No writable data directory")


DATA_DIR = init_data_dir()
BASE_DIR = DATA_DIR
CONFIG_FILE = DATA_DIR / "library-config.json"
DEFAULT_CONFIG_FILE = BUNDLE_DIR / "default-config.json"
ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
PROMPT_EXT = {".md", ".txt"}
MAX_PROMPT_BYTES = 64 * 1024
MAX_JSON_BODY_BYTES = 5 * 1024 * 1024
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
ALLOW_ROOTS = []

CONFIG_LOCK = threading.Lock()
UPLOAD_LOCK = threading.Lock()
THUMB_LOCKS_GUARD = threading.Lock()
THUMB_LOCKS = {}

STANDARD_PRODUCT_SUBDIRS = (
    "01-white-bg",
    "02-palette",
    "03-models",
    "04-poses",
    "05-hair",
    "06-scenes",
    "07-prompts",
)
PRODUCT_SECTION_DIRS = {
    "white": "01-white-bg",
    "palette": "02-palette",
    "models": "03-models",
    "poses": "04-poses",
    "hair": "05-hair",
    "scenes": "06-scenes",
    "prompts": "07-prompts",
}
PRODUCT_UPLOAD_SECTIONS = {"white", "palette", "models", "poses", "hair", "scenes"}
VISUAL_REF_SECTIONS = {
    "poses": "04-poses",
    "hair": "05-hair",
    "scenes": "06-scenes",
}
INVALID_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

COVER_KEYWORDS = ("封面", "cover", "主图", "正视图", "正面", "front")

DEFAULT_VISION_AI = {
    "baseUrl": "http://127.0.0.1:11434/v1",
    "apiKey": "",
    "model": "",
}

DEFAULT_CONFIG = {
    "version": 1,
    "categories": [
        {
            "id": "cat-ejiao",
            "name": "阿胶糕",
            "nasPath": r"\\188.188.188.188\固本堂-市场中心-2023新（市场部唯一公开文件夹，勿删减）\产品详情\测试素材库",
        }
    ],
    "visionAi": copy.deepcopy(DEFAULT_VISION_AI),
    "visualRef": {
        "nasPath": "",
        "imageMeta": {},
    },
    "products": {},
    "copyLibrary": {
        "brand": [
            {
                "id": "brand-sample-1",
                "title": "品牌主张（示例）",
                "text": "固本堂，以本味养本元。",
                "createdAt": "2026-12-10",
                "sample": True,
            },
            {
                "id": "brand-sample-2",
                "title": "品牌定位（示例）",
                "text": "专注中式滋补，把传统方子做成日常可以坚持的滋养。",
                "createdAt": "2026-12-10",
                "sample": True,
            },
            {
                "id": "brand-sample-3",
                "title": "品牌语气（示例）",
                "text": "克制、可信、有温度。不神化功效，不制造焦虑。",
                "createdAt": "2026-12-10",
                "sample": True,
            },
        ],
        "secondary": [
            {
                "id": "secondary-sample-1",
                "title": "日常滋养（示例）",
                "text": "每天两片，把滋补放进通勤包里。",
                "createdAt": "2026-12-10",
                "sample": True,
            },
            {
                "id": "secondary-sample-2",
                "title": "配料表达（示例）",
                "text": "配料表干净，甜度来自红枣与枸杞。",
                "createdAt": "2026-12-10",
                "sample": True,
            },
            {
                "id": "secondary-sample-3",
                "title": "礼赠场景（示例）",
                "text": "送长辈的，不只是心意，是每天都能吃到的照顾。",
                "createdAt": "2026-12-10",
                "sample": True,
            },
        ],
    },
}


def init_cache() -> Path:
    candidates = [
        DATA_DIR / ".thumb-cache",
        Path(tempfile.gettempdir()) / "muse-asset-library" / ".thumb-cache",
        Path(tempfile.gettempdir()) / "muse-thumb-cache",
    ]
    for folder in candidates:
        if _is_dir_writable(folder):
            return folder
    raise RuntimeError("No writable thumbnail cache directory")


CACHE_DIR = init_cache()


def make_probe_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (1, 1), (0, 0, 0, 0)).save(buf, "PNG")
    return buf.getvalue()


PROBE_PNG = make_probe_png()


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def natural_key(name: str):
    return [int(tok) if tok.isdigit() else tok for tok in re.split(r"(\d+)", name.lower())]


def is_hidden_name(name: str) -> bool:
    return not name or name[0] in (".", "@", "$")


def normalize_path(raw: str) -> Path:
    raw = str(raw or "").strip().strip('"')
    if raw.lower().startswith("file://"):
        parsed = urlparse(raw)
        path = unquote(parsed.path)
        if parsed.netloc:
            return Path(f"//{parsed.netloc}{path}")
        if re.match(r"^/[A-Za-z]:/", path):
            path = path[1:]
        return Path(path)
    return Path(raw)


def is_allowed_path(path: Path) -> bool:
    if not ALLOW_ROOTS:
        return True
    target = os.path.normcase(os.path.abspath(str(path)))
    for root in ALLOW_ROOTS:
        base = os.path.normcase(os.path.abspath(str(root)))
        try:
            if os.path.commonpath([target, base]) == base:
                return True
        except ValueError:
            continue
    return False


def _atomic_write_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def is_subpath_of(target: Path, base: Path) -> bool:
    norm_target = os.path.normcase(os.path.abspath(str(target)))
    norm_base = os.path.normcase(os.path.abspath(str(base)))
    try:
        return os.path.commonpath([norm_target, norm_base]) == norm_base
    except ValueError:
        return False


def ensure_path_within_root(target: Path, root: Path):
    if not is_allowed_path(root) or not is_allowed_path(target):
        raise PermissionError("路径不在允许的根目录范围内")
    if not is_subpath_of(target, root):
        raise PermissionError("目标路径超出已配置的根目录范围")


def has_parent_traversal(raw_path: str) -> bool:
    parts = [p for p in re.split(r"[\\/]+", str(raw_path or "").strip()) if p]
    return any(p == ".." for p in parts)


def validate_single_name(raw_name: str, field_label: str = "名称") -> str:
    name = str(raw_name or "").strip()
    if not name:
        raise ValueError(f"{field_label}不能为空")
    if name in (".", "..") or ".." in name.split("/"):
        raise ValueError(f"{field_label}不能包含相对路径符号")
    if INVALID_NAME_RE.search(name):
        raise ValueError(f'{field_label}不能包含非法字符 \\ / : * ? " < > | 或控制字符')
    if name.endswith(".") or name.endswith(" "):
        raise ValueError(f"{field_label}不能以点号或空格结尾")
    stem = os.path.splitext(name)[0].upper()
    if stem in WINDOWS_RESERVED_NAMES:
        raise ValueError(f"{field_label}不能使用系统保留名 {stem}")
    if len(name) > 120:
        raise ValueError(f"{field_label}长度不能超过 120 个字符")
    return name


def _sanitize_visual_ref(raw) -> dict:
    out = {"nasPath": "", "imageMeta": {}}
    if isinstance(raw, dict):
        out["nasPath"] = str(raw.get("nasPath") or "").strip()
        im = raw.get("imageMeta")
        if isinstance(im, dict):
            out["imageMeta"] = {
                str(k): v for k, v in im.items() if isinstance(v, dict)
            }
    return out


def _sanitize_vision_ai(raw) -> dict:
    out = copy.deepcopy(DEFAULT_VISION_AI)
    if isinstance(raw, dict):
        if "baseUrl" in raw:
            out["baseUrl"] = str(raw.get("baseUrl") or "").strip()
        if "apiKey" in raw:
            out["apiKey"] = str(raw.get("apiKey") or "").strip()
        if "model" in raw:
            out["model"] = str(raw.get("model") or "").strip()
    return out


def _sanitize_config(raw: dict) -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return cfg

    if isinstance(raw.get("version"), int):
        cfg["version"] = raw["version"]

    if isinstance(raw.get("categories"), list):
        cats = []
        seen_ids = set()
        for idx, item in enumerate(raw["categories"]):
            if not isinstance(item, dict):
                continue
            cid = str(item.get("id") or "").strip() or f"cat-{idx + 1}"
            if cid in seen_ids:
                cid = f"{cid}-{idx + 1}"
            seen_ids.add(cid)
            cats.append({
                "id": cid,
                "name": str(item.get("name") or "").strip() or f"未命名分类 {idx + 1}",
                "nasPath": str(item.get("nasPath") or "").strip(),
            })
        cfg["categories"] = cats

    if "visionAi" in raw:
        cfg["visionAi"] = _sanitize_vision_ai(raw.get("visionAi"))

    if "visualRef" in raw:
        cfg["visualRef"] = _sanitize_visual_ref(raw.get("visualRef"))

    if isinstance(raw.get("products"), dict):
        cfg["products"] = {
            str(k): v for k, v in raw["products"].items() if isinstance(v, dict)
        }

    cl = raw.get("copyLibrary")
    if isinstance(cl, dict):
        brand = cl.get("brand")
        secondary = cl.get("secondary")
        if isinstance(brand, list):
            cfg["copyLibrary"]["brand"] = [
                item for item in brand if isinstance(item, dict) and isinstance(item.get("text"), str)
            ]
        if isinstance(secondary, list):
            cfg["copyLibrary"]["secondary"] = [
                item for item in secondary if isinstance(item, dict) and isinstance(item.get("text"), str)
            ]

    return cfg


normalize_config = _sanitize_config


def _load_initial_config() -> dict:
    if DEFAULT_CONFIG_FILE.exists() and DEFAULT_CONFIG_FILE.is_file():
        try:
            with open(DEFAULT_CONFIG_FILE, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            cfg = _sanitize_config(raw)
            cfg["visionAi"] = _sanitize_vision_ai(cfg.get("visionAi"))
            cfg["visionAi"]["apiKey"] = ""
            return cfg
        except Exception:
            pass
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["visionAi"]["apiKey"] = ""
    return cfg


def load_config() -> dict:
    with CONFIG_LOCK:
        if not CONFIG_FILE.exists():
            cfg = _load_initial_config()
            _atomic_write_json(CONFIG_FILE, cfg)
            return cfg
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            return _sanitize_config(raw)
        except Exception:
            return _load_initial_config()


def update_config(payload: dict) -> dict:
    with CONFIG_LOCK:
        if CONFIG_FILE.exists():
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                    cfg = _sanitize_config(json.load(fh))
            except Exception:
                cfg = _load_initial_config()
        else:
            cfg = _load_initial_config()

        if "categories" in payload and isinstance(payload["categories"], list):
            cats = []
            seen = set()
            for idx, item in enumerate(payload["categories"]):
                if not isinstance(item, dict):
                    continue
                cid = str(item.get("id") or "").strip()
                if not cid:
                    raw_seed = f"{idx}-{item.get('name', '')}-{now_iso()}"
                    cid = "cat-" + hashlib.sha1(raw_seed.encode("utf-8")).hexdigest()[:8]
                while cid in seen:
                    cid = f"{cid}-{idx + 1}"
                seen.add(cid)
                cats.append({
                    "id": cid,
                    "name": str(item.get("name") or "").strip() or f"未命名分类 {idx + 1}",
                    "nasPath": str(item.get("nasPath") or "").strip(),
                })
            cfg["categories"] = cats

        if "visionAi" in payload and isinstance(payload["visionAi"], dict):
            cur = _sanitize_vision_ai(cfg.get("visionAi"))
            patch_ai = payload["visionAi"]
            if "baseUrl" in patch_ai:
                cur["baseUrl"] = str(patch_ai.get("baseUrl") or "").strip()
            if "apiKey" in patch_ai:
                cur["apiKey"] = str(patch_ai.get("apiKey") or "").strip()
            if "model" in patch_ai:
                cur["model"] = str(patch_ai.get("model") or "").strip()
            cfg["visionAi"] = cur

        if "visualRef" in payload and isinstance(payload["visualRef"], dict):
            cur_vr = _sanitize_visual_ref(cfg.get("visualRef"))
            patch_vr = payload["visualRef"]
            if "nasPath" in patch_vr:
                cur_vr["nasPath"] = str(patch_vr.get("nasPath") or "").strip()
            if isinstance(patch_vr.get("imageMeta"), dict):
                merged_im = dict(cur_vr["imageMeta"])
                for k, v in patch_vr["imageMeta"].items():
                    if v is None:
                        merged_im.pop(str(k), None)
                    elif isinstance(v, dict):
                        merged_im[str(k)] = v
                cur_vr["imageMeta"] = merged_im
            cfg["visualRef"] = cur_vr

        if "copyLibrary" in payload and isinstance(payload["copyLibrary"], dict):
            cl = payload["copyLibrary"]
            for level in ("brand", "secondary"):
                if isinstance(cl.get(level), list):
                    cleaned = []
                    for item in cl[level]:
                        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                            continue
                        cleaned.append({
                            "id": str(item.get("id") or f"{level}-{len(cleaned) + 1}"),
                            "title": str(item.get("title") or "").strip(),
                            "text": item["text"],
                            "createdAt": str(item.get("createdAt") or now_iso()[:10]),
                            **({"sample": True} if item.get("sample") else {}),
                        })
                    cfg["copyLibrary"][level] = cleaned

        _atomic_write_json(CONFIG_FILE, cfg)
        return cfg


def update_product_meta(key: str, patch: dict) -> dict:
    allowed_keys = {
        "displayName",
        "coverRelPath",
        "note",
        "palette",
        "imageMeta",
        "modelGroupsMeta",
        "prompts",
    }
    with CONFIG_LOCK:
        if CONFIG_FILE.exists():
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                    cfg = _sanitize_config(json.load(fh))
            except Exception:
                cfg = _load_initial_config()
        else:
            cfg = _load_initial_config()

        meta = dict(cfg["products"].get(key) or {})
        for field, value in patch.items():
            if field not in allowed_keys:
                continue
            if field in ("imageMeta", "modelGroupsMeta"):
                if value is None:
                    meta.pop(field, None)
                elif isinstance(value, dict):
                    existing = dict(meta.get(field) or {})
                    for sub_k, sub_v in value.items():
                        if sub_v is None:
                            existing.pop(sub_k, None)
                        elif isinstance(sub_v, dict):
                            existing[str(sub_k)] = sub_v
                    meta[field] = existing
            elif field in ("displayName", "coverRelPath", "note"):
                if value is None or (isinstance(value, str) and value.strip() == "" and field != "note"):
                    meta.pop(field, None)
                else:
                    meta[field] = str(value).strip() if field != "note" else str(value)
            elif field in ("palette", "prompts"):
                if value is None:
                    meta.pop(field, None)
                elif isinstance(value, list):
                    meta[field] = value

        cfg["products"][key] = meta
        _atomic_write_json(CONFIG_FILE, cfg)
        return meta


def update_visual_ref_meta(rel_path: str, patch) -> dict:
    clean_rel = str(rel_path or "").strip().replace("\\", "/").lstrip("/")
    if not clean_rel or has_parent_traversal(clean_rel):
        raise ValueError("非法的 relPath")
    allowed_fields = {"label", "tags", "desc", "light", "props", "aiTagged", "updatedAt"}
    with CONFIG_LOCK:
        if CONFIG_FILE.exists():
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                    cfg = _sanitize_config(json.load(fh))
            except Exception:
                cfg = _load_initial_config()
        else:
            cfg = _load_initial_config()

        vr = _sanitize_visual_ref(cfg.get("visualRef"))
        im = dict(vr["imageMeta"])
        if patch is None:
            im.pop(clean_rel, None)
            saved = None
        elif isinstance(patch, dict):
            cur = dict(im.get(clean_rel) or {})
            for field, val in patch.items():
                if field not in allowed_fields:
                    continue
                if field == "tags":
                    cur["tags"] = _normalize_tags(val)
                elif field == "aiTagged":
                    cur["aiTagged"] = bool(val)
                elif field == "updatedAt":
                    cur["updatedAt"] = str(val or "").strip() or now_iso()
                else:
                    sval = str(val or "").strip()
                    if sval:
                        cur[field] = sval
                    else:
                        cur.pop(field, None)
            cur["updatedAt"] = now_iso()
            has_content = bool(
                cur.get("label") or cur.get("tags") or cur.get("desc") or cur.get("light") or cur.get("props")
            )
            if has_content:
                im[clean_rel] = cur
                saved = cur
            else:
                im.pop(clean_rel, None)
                saved = None
        else:
            raise ValueError("patch 必须是对象或 null")

        vr["imageMeta"] = im
        cfg["visualRef"] = vr
        _atomic_write_json(CONFIG_FILE, cfg)
        return {"relPath": clean_rel, "meta": saved, "imageMeta": im}


def cache_stats():
    count = 0
    total_bytes = 0
    try:
        with os.scandir(CACHE_DIR) as it:
            for entry in it:
                if entry.is_file() and entry.name.lower().endswith(".webp"):
                    try:
                        total_bytes += entry.stat().st_size
                        count += 1
                    except OSError:
                        pass
    except OSError:
        pass
    return count, total_bytes


def clear_cache():
    removed = 0
    freed = 0
    try:
        with os.scandir(CACHE_DIR) as it:
            for entry in it:
                if entry.is_file() and entry.name.lower().endswith(".webp"):
                    try:
                        size = entry.stat().st_size
                        os.unlink(entry.path)
                        removed += 1
                        freed += size
                    except OSError:
                        pass
    except OSError:
        pass
    return removed, freed


def get_thumb_lock(key: str) -> threading.Lock:
    with THUMB_LOCKS_GUARD:
        lock = THUMB_LOCKS.get(key)
        if lock is None:
            if len(THUMB_LOCKS) > 4096:
                THUMB_LOCKS.clear()
            lock = threading.Lock()
            THUMB_LOCKS[key] = lock
        return lock


def trim_white(img: Image.Image) -> Image.Image:
    if img.mode in ("RGBA", "LA"):
        bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, img.convert("RGBA")).convert("RGB")
    rgb = img.convert("RGB")
    white = Image.new("RGB", rgb.size, (255, 255, 255))
    diff = ImageChops.difference(rgb, white)
    mask = diff.point(lambda v: 255 if v > 7 else 0)
    bbox = mask.getbbox()
    if not bbox:
        return img
    pad = 12
    left = max(0, bbox[0] - pad)
    top = max(0, bbox[1] - pad)
    right = min(img.width, bbox[2] + pad)
    bottom = min(img.height, bbox[3] + pad)
    if right - left < 8 or bottom - top < 8:
        return img
    return img.crop((left, top, right, bottom))


def build_thumb(src: Path, width: int, trim: bool):
    stat = src.stat()
    norm_src = os.path.normcase(os.path.abspath(str(src)))
    key = hashlib.sha1(
        f"{norm_src}|{stat.st_mtime_ns}|{stat.st_size}|{width}|{trim}".encode("utf-8")
    ).hexdigest()
    out = CACHE_DIR / f"{key}.webp"
    if out.exists():
        return out, True

    lock = get_thumb_lock(key)
    with lock:
        if out.exists():
            return out, True
        with Image.open(src) as opened:
            img = ImageOps.exif_transpose(opened)
            if trim:
                img = trim_white(img)
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
            img.thumbnail((width, width), Image.LANCZOS)
            tmp = CACHE_DIR / f"{key}.{threading.get_ident()}.tmp"
            img.save(tmp, "WEBP", quality=82, method=4)
            tmp.replace(out)
        return out, False


def _scan_images_in_dir(folder: Path, rel_prefix: str) -> list:
    items = []
    if not folder.exists() or not folder.is_dir():
        return items
    try:
        entries = []
        with os.scandir(folder) as it:
            for entry in it:
                if is_hidden_name(entry.name):
                    continue
                if entry.is_file():
                    ext = os.path.splitext(entry.name)[1].lower()
                    if ext in ALLOWED_EXT:
                        entries.append(entry)
        entries.sort(key=lambda e: natural_key(e.name))
        for entry in entries:
            try:
                st = entry.stat()
            except OSError:
                continue
            items.append({
                "name": entry.name,
                "stem": os.path.splitext(entry.name)[0],
                "relPath": f"{rel_prefix}/{entry.name}",
                "absPath": str(Path(entry.path)),
                "size": st.st_size,
                "mtime": int(st.st_mtime),
            })
    except OSError:
        pass
    return items


def _read_palette_json(folder: Path) -> list:
    pfile = folder / "palette.json"
    if not pfile.exists() or not pfile.is_file():
        return []
    try:
        if pfile.stat().st_size > 256 * 1024:
            return []
        raw = json.loads(pfile.read_text(encoding="utf-8"))
        arr = raw if isinstance(raw, list) else (
            raw.get("colors") if isinstance(raw, dict) and isinstance(raw.get("colors"), list) else (
                raw.get("palette") if isinstance(raw, dict) and isinstance(raw.get("palette"), list) else []
            )
        )
        out = []
        for item in arr:
            if not isinstance(item, dict):
                continue
            hx = str(item.get("hex") or "").strip()
            if not re.match(r"^#[0-9a-fA-F]{3,8}$", hx):
                continue
            out.append({
                "name": str(item.get("name") or hx).strip(),
                "hex": hx.upper(),
                "ratio": int(item.get("ratio") or 0),
                "use": str(item.get("use") or "").strip(),
            })
        return out
    except Exception:
        return []


def _scan_models_dir(folder: Path) -> dict:
    groups = []
    images = []
    if not folder.exists() or not folder.is_dir():
        return {"groups": groups, "images": images}
    try:
        subdirs = []
        files = []
        with os.scandir(folder) as it:
            for entry in it:
                if is_hidden_name(entry.name):
                    continue
                if entry.is_dir():
                    subdirs.append(entry)
                elif entry.is_file():
                    if os.path.splitext(entry.name)[1].lower() in ALLOWED_EXT:
                        files.append(entry)
        subdirs.sort(key=lambda e: natural_key(e.name))
        files.sort(key=lambda e: natural_key(e.name))

        for entry in files:
            try:
                st = entry.stat()
            except OSError:
                continue
            images.append({
                "name": entry.name,
                "stem": os.path.splitext(entry.name)[0],
                "relPath": f"03-models/{entry.name}",
                "absPath": str(Path(entry.path)),
                "size": st.st_size,
                "mtime": int(st.st_mtime),
            })

        for sd in subdirs:
            sub_imgs = _scan_images_in_dir(Path(sd.path), f"03-models/{sd.name}")
            groups.append({
                "name": sd.name,
                "absPath": str(Path(sd.path)),
                "images": sub_imgs,
            })
    except OSError:
        pass
    return {"groups": groups, "images": images}


def _scan_prompts_dir(folder: Path) -> list:
    items = []
    if not folder.exists() or not folder.is_dir():
        return items
    try:
        entries = []
        with os.scandir(folder) as it:
            for entry in it:
                if is_hidden_name(entry.name):
                    continue
                if entry.is_file() and os.path.splitext(entry.name)[1].lower() in PROMPT_EXT:
                    entries.append(entry)
        entries.sort(key=lambda e: natural_key(e.name))
        for entry in entries:
            try:
                st = entry.stat()
                with open(entry.path, "rb") as fh:
                    raw = fh.read(MAX_PROMPT_BYTES)
                text = raw.decode("utf-8", errors="replace").strip()
                truncated = st.st_size > MAX_PROMPT_BYTES
            except OSError:
                continue
            items.append({
                "name": entry.name,
                "stem": os.path.splitext(entry.name)[0],
                "relPath": f"07-prompts/{entry.name}",
                "absPath": str(Path(entry.path)),
                "text": text,
                "size": st.st_size,
                "mtime": int(st.st_mtime),
                "truncated": truncated,
                "source": "nas",
            })
    except OSError:
        pass
    return items


def _pick_cover(sections: dict, preferred_rel: str):
    all_imgs = []
    all_imgs.extend(sections["white"])
    all_imgs.extend(sections["models"]["images"])
    for g in sections["models"]["groups"]:
        all_imgs.extend(g["images"])
    all_imgs.extend(sections["scenes"])
    all_imgs.extend(sections["poses"])
    all_imgs.extend(sections["hair"])
    all_imgs.extend(sections["palette"]["images"])

    by_rel = {img["relPath"]: img for img in all_imgs}
    if preferred_rel and preferred_rel in by_rel:
        return by_rel[preferred_rel]

    for img in sections["white"]:
        low = img["name"].lower()
        if any(kw in low for kw in COVER_KEYWORDS):
            return img

    if sections["white"]:
        return sections["white"][0]

    if all_imgs:
        return all_imgs[0]

    return None


def _empty_vr_section(dir_name: str, dir_path: str = "") -> dict:
    return {
        "dirName": dir_name,
        "dirPath": dir_path,
        "exists": False,
        "topics": [],
        "rootImages": [],
        "totalCount": 0,
    }


def _attach_vr_meta(img: dict, image_meta: dict, topic: str = "") -> dict:
    item = dict(img)
    item["topic"] = topic
    m = image_meta.get(item["relPath"])
    if isinstance(m, dict):
        item["meta"] = dict(m)
        for k in ("label", "tags", "desc", "light", "props", "aiTagged", "updatedAt"):
            if k in m:
                item[k] = m[k]
    else:
        item["meta"] = {}
    return item


def scan_visual_ref(cfg: dict = None) -> dict:
    if cfg is None:
        cfg = load_config()
    vr_cfg = _sanitize_visual_ref(cfg.get("visualRef"))
    nas_raw = vr_cfg["nasPath"]
    image_meta = vr_cfg["imageMeta"]

    sections = {
        sec_key: _empty_vr_section(dir_name)
        for sec_key, dir_name in VISUAL_REF_SECTIONS.items()
    }

    if not nas_raw:
        return {
            "configured": False,
            "nasPath": "",
            "reachable": False,
            "error": "",
            "totalImages": 0,
            "sections": sections,
            "imageMeta": image_meta,
        }

    root = normalize_path(nas_raw)
    for sec_key, dir_name in VISUAL_REF_SECTIONS.items():
        sections[sec_key]["dirPath"] = str(root / dir_name)

    if not is_allowed_path(root):
        return {
            "configured": True,
            "nasPath": nas_raw,
            "reachable": False,
            "error": "路径不在允许的根目录范围内",
            "totalImages": 0,
            "sections": sections,
            "imageMeta": image_meta,
        }

    try:
        if not root.exists() or not root.is_dir():
            return {
                "configured": True,
                "nasPath": nas_raw,
                "reachable": False,
                "error": "路径不存在或无法访问",
                "totalImages": 0,
                "sections": sections,
                "imageMeta": image_meta,
            }
    except OSError as exc:
        return {
            "configured": True,
            "nasPath": nas_raw,
            "reachable": False,
            "error": f"无法访问目录: {exc}",
            "totalImages": 0,
            "sections": sections,
            "imageMeta": image_meta,
        }

    total_images = 0
    for sec_key, dir_name in VISUAL_REF_SECTIONS.items():
        sec_dir = root / dir_name
        sec_obj = sections[sec_key]
        sec_obj["dirPath"] = str(sec_dir)
        try:
            if not sec_dir.exists() or not sec_dir.is_dir():
                continue
            sec_obj["exists"] = True
            subdirs = []
            files = []
            with os.scandir(sec_dir) as it:
                for entry in it:
                    if is_hidden_name(entry.name):
                        continue
                    if entry.is_dir():
                        subdirs.append(entry)
                    elif entry.is_file():
                        if os.path.splitext(entry.name)[1].lower() in ALLOWED_EXT:
                            files.append(entry)
            subdirs.sort(key=lambda e: natural_key(e.name))
            files.sort(key=lambda e: natural_key(e.name))

            root_imgs = []
            for entry in files:
                try:
                    st = entry.stat()
                except OSError:
                    continue
                raw_img = {
                    "name": entry.name,
                    "stem": os.path.splitext(entry.name)[0],
                    "relPath": f"{dir_name}/{entry.name}",
                    "absPath": str(Path(entry.path)),
                    "size": st.st_size,
                    "mtime": int(st.st_mtime),
                }
                root_imgs.append(_attach_vr_meta(raw_img, image_meta, topic=""))

            topics = []
            for sd in subdirs:
                rel_dir = f"{dir_name}/{sd.name}"
                sub_raw = _scan_images_in_dir(Path(sd.path), rel_dir)
                sub_imgs = [_attach_vr_meta(im, image_meta, topic=sd.name) for im in sub_raw]
                topics.append({
                    "name": sd.name,
                    "relDir": rel_dir,
                    "absDir": str(Path(sd.path)),
                    "images": sub_imgs,
                })

            sec_total = len(root_imgs) + sum(len(t["images"]) for t in topics)
            sec_obj["topics"] = topics
            sec_obj["rootImages"] = root_imgs
            sec_obj["totalCount"] = sec_total
            total_images += sec_total
        except OSError:
            continue

    return {
        "configured": True,
        "nasPath": nas_raw,
        "reachable": True,
        "error": "",
        "totalImages": total_images,
        "sections": sections,
        "imageMeta": image_meta,
    }


def _find_category(cfg: dict, cat_id: str) -> dict:
    cid = str(cat_id or "").strip()
    if not cid:
        raise ValueError("缺少 catId 参数")
    for cat in cfg.get("categories") or []:
        if cat.get("id") == cid:
            return cat
    raise FileNotFoundError(f"未找到分类：{cid}")


def mkdir_product(cat_id: str, product_name: str) -> dict:
    cfg = load_config()
    cat = _find_category(cfg, cat_id)
    pname = validate_single_name(product_name, "产品名称")
    nas_raw = str(cat.get("nasPath") or "").strip()
    if not nas_raw:
        raise ValueError("该分类尚未配置 NAS 路径")
    cat_root = normalize_path(nas_raw)
    ensure_path_within_root(cat_root, cat_root)
    if not cat_root.exists() or not cat_root.is_dir():
        raise FileNotFoundError("分类 NAS 目录不存在或无法访问")

    prod_dir = cat_root / pname
    ensure_path_within_root(prod_dir, cat_root)

    created_dirs = []
    if not prod_dir.exists():
        prod_dir.mkdir(parents=True, exist_ok=True)
    for sub in STANDARD_PRODUCT_SUBDIRS:
        sub_dir = prod_dir / sub
        ensure_path_within_root(sub_dir, cat_root)
        if not sub_dir.exists():
            sub_dir.mkdir(parents=True, exist_ok=True)
            created_dirs.append(sub)
        else:
            sub_dir.mkdir(parents=True, exist_ok=True)

    return {
        "ok": True,
        "productPath": str(prod_dir),
        "createdDirs": created_dirs,
        "ensuredDirs": list(STANDARD_PRODUCT_SUBDIRS),
        "key": f"{cat['id']}::{pname}",
        "catId": cat["id"],
        "folderName": pname,
    }


def mkdir_model(cat_id: str, folder_name: str, model_name: str) -> dict:
    cfg = load_config()
    cat = _find_category(cfg, cat_id)
    fname = validate_single_name(folder_name, "产品文件夹名")
    mname = validate_single_name(model_name, "模特名称")
    nas_raw = str(cat.get("nasPath") or "").strip()
    if not nas_raw:
        raise ValueError("该分类尚未配置 NAS 路径")
    cat_root = normalize_path(nas_raw)
    ensure_path_within_root(cat_root, cat_root)
    if not cat_root.exists() or not cat_root.is_dir():
        raise FileNotFoundError("分类 NAS 目录不存在或无法访问")

    prod_dir = cat_root / fname
    ensure_path_within_root(prod_dir, cat_root)
    if not prod_dir.exists() or not prod_dir.is_dir():
        raise FileNotFoundError("目标产品目录不存在")

    model_dir = prod_dir / "03-models" / mname
    ensure_path_within_root(model_dir, prod_dir)
    model_dir.mkdir(parents=True, exist_ok=True)
    return {
        "ok": True,
        "modelPath": str(model_dir),
        "modelName": mname,
    }


def mkdir_visual_ref(nas_path_in: str = "", section: str = "", topic_name: str = "", save_path: bool = False) -> dict:
    cfg = load_config()
    vr_cfg = _sanitize_visual_ref(cfg.get("visualRef"))
    configured_raw = vr_cfg["nasPath"]
    passed_raw = str(nas_path_in or "").strip()

    if passed_raw:
        if has_parent_traversal(passed_raw):
            raise ValueError("视觉参考库路径不能包含 .. 相对路径")
        root = normalize_path(passed_raw)
        if not is_allowed_path(root):
            raise PermissionError("路径不在允许的根目录范围内")
        if configured_raw:
            norm_passed = os.path.normcase(os.path.abspath(str(root)))
            norm_conf = os.path.normcase(os.path.abspath(str(normalize_path(configured_raw))))
            if norm_passed != norm_conf:
                if not save_path:
                    raise PermissionError("传入的 nasPath 与已配置的视觉参考库路径不一致")
                if not root.exists() and not root.parent.exists():
                    raise ValueError("上级目录不存在或无法访问，请检查路径是否正确")
                update_config({"visualRef": {"nasPath": passed_raw}})
        else:
            if not root.exists() and not root.parent.exists():
                raise ValueError("上级目录不存在或无法访问，请检查路径是否正确")
            update_config({"visualRef": {"nasPath": passed_raw}})
        effective_raw = passed_raw
    else:
        if not configured_raw:
            raise ValueError("尚未配置视觉参考库 NAS 路径")
        effective_raw = configured_raw
        root = normalize_path(effective_raw)
        if not is_allowed_path(root):
            raise PermissionError("路径不在允许的根目录范围内")

    if not root.exists() and not root.parent.exists():
        raise ValueError("上级目录不存在或无法访问，请检查路径是否正确")

    created_dirs = []
    if not root.exists():
        root.mkdir(parents=True, exist_ok=True)

    for dir_name in VISUAL_REF_SECTIONS.values():
        sec_dir = root / dir_name
        ensure_path_within_root(sec_dir, root)
        if not sec_dir.exists():
            sec_dir.mkdir(parents=True, exist_ok=True)
            created_dirs.append(dir_name)
        else:
            sec_dir.mkdir(parents=True, exist_ok=True)

    sec_clean = str(section or "").strip().lower()
    topic_clean = str(topic_name or "").strip()
    if sec_clean or topic_clean:
        if sec_clean not in VISUAL_REF_SECTIONS:
            raise ValueError("无效的视觉参考分区（仅支持 poses / hair / scenes）")
        valid_topic = validate_single_name(topic_clean, "主题名称")
        dir_name = VISUAL_REF_SECTIONS[sec_clean]
        topic_dir = root / dir_name / valid_topic
        ensure_path_within_root(topic_dir, root)
        if not topic_dir.exists():
            topic_dir.mkdir(parents=True, exist_ok=True)
            created_dirs.append(f"{dir_name}/{valid_topic}")
        else:
            topic_dir.mkdir(parents=True, exist_ok=True)

    return {
        "ok": True,
        "nasPath": effective_raw,
        "createdDirs": created_dirs,
    }


def resolve_upload_target(qs: dict) -> tuple:
    """Validate upload query params and return (allowed_root, target_dir, rel_prefix, filename)."""
    scope = str(qs.get("scope", [""])[0] or "").strip()
    raw_filename = str(qs.get("filename", [""])[0] or "").strip()
    filename = validate_single_name(raw_filename, "文件名")
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_EXT:
        raise ValueError(f"不支持的图片格式：{ext or '(无后缀)'}")

    cfg = load_config()
    if scope == "product":
        cat_id = str(qs.get("catId", [""])[0] or "").strip()
        folder_name = validate_single_name(qs.get("folderName", [""])[0], "产品文件夹名")
        section = str(qs.get("section", [""])[0] or "").strip().lower()
        subgroup_raw = str(qs.get("subgroup", [""])[0] or "").strip()
        if section not in PRODUCT_UPLOAD_SECTIONS:
            raise ValueError("不支持上传到该板块")
        cat = _find_category(cfg, cat_id)
        nas_raw = str(cat.get("nasPath") or "").strip()
        if not nas_raw:
            raise ValueError("该分类尚未配置 NAS 路径")
        cat_root = normalize_path(nas_raw)
        ensure_path_within_root(cat_root, cat_root)
        if not cat_root.exists() or not cat_root.is_dir():
            raise FileNotFoundError("分类 NAS 目录不存在或无法访问")

        prod_dir = cat_root / folder_name
        ensure_path_within_root(prod_dir, cat_root)
        if not prod_dir.exists() or not prod_dir.is_dir():
            raise FileNotFoundError("目标产品目录不存在")

        sec_dir_name = PRODUCT_SECTION_DIRS[section]
        if section == "models" and subgroup_raw:
            subgroup = validate_single_name(subgroup_raw, "模特分组名")
            target_dir = prod_dir / sec_dir_name / subgroup
            rel_prefix = f"{sec_dir_name}/{subgroup}"
        else:
            target_dir = prod_dir / sec_dir_name
            rel_prefix = sec_dir_name
        ensure_path_within_root(target_dir, cat_root)
        return cat_root, target_dir, rel_prefix, filename

    if scope == "visualRef":
        section = str(qs.get("section", [""])[0] or "").strip().lower()
        topic_raw = str(qs.get("topic", [""])[0] or "").strip()
        if section not in VISUAL_REF_SECTIONS:
            raise ValueError("无效的视觉参考分区（仅支持 poses / hair / scenes）")
        vr_cfg = _sanitize_visual_ref(cfg.get("visualRef"))
        nas_raw = vr_cfg["nasPath"]
        if not nas_raw:
            raise ValueError("尚未配置视觉参考库 NAS 路径")
        vr_root = normalize_path(nas_raw)
        ensure_path_within_root(vr_root, vr_root)
        if not vr_root.exists() or not vr_root.is_dir():
            raise FileNotFoundError("视觉参考库 NAS 目录不存在或无法访问")

        sec_dir_name = VISUAL_REF_SECTIONS[section]
        if topic_raw:
            topic = validate_single_name(topic_raw, "主题名称")
            target_dir = vr_root / sec_dir_name / topic
            rel_prefix = f"{sec_dir_name}/{topic}"
        else:
            target_dir = vr_root / sec_dir_name
            rel_prefix = sec_dir_name
        ensure_path_within_root(target_dir, vr_root)
        return vr_root, target_dir, rel_prefix, filename

    raise ValueError("无效的 scope 参数（仅支持 product 或 visualRef）")


def scan_library(cat_filter: str = None) -> dict:
    cfg = load_config()
    categories_out = []
    products_out = []

    for cat in cfg["categories"]:
        cid = cat["id"]
        if cat_filter and cid != cat_filter:
            continue
        cname = cat["name"]
        nas_raw = cat.get("nasPath", "").strip()
        cat_summary = {
            "id": cid,
            "name": cname,
            "nasPath": nas_raw,
            "reachable": False,
            "error": "",
            "productCount": 0,
            "imageCount": 0,
        }

        if not nas_raw:
            cat_summary["error"] = "未配置 NAS 路径"
            categories_out.append(cat_summary)
            continue

        root = normalize_path(nas_raw)
        if not is_allowed_path(root):
            cat_summary["error"] = "路径不在允许的根目录范围内"
            categories_out.append(cat_summary)
            continue

        try:
            if not root.exists() or not root.is_dir():
                cat_summary["error"] = "路径不存在或无法访问"
                categories_out.append(cat_summary)
                continue
            prod_entries = []
            with os.scandir(root) as it:
                for entry in it:
                    if is_hidden_name(entry.name):
                        continue
                    if entry.is_dir():
                        prod_entries.append(entry)
        except OSError as exc:
            cat_summary["error"] = f"无法读取目录: {exc}"
            categories_out.append(cat_summary)
            continue

        cat_summary["reachable"] = True
        prod_entries.sort(key=lambda e: natural_key(e.name))

        for entry in prod_entries:
            folder_name = entry.name
            prod_path = Path(entry.path)
            prod_key = f"{cid}::{folder_name}"
            meta = cfg["products"].get(prod_key) or {}

            white_imgs = _scan_images_in_dir(prod_path / "01-white-bg", "01-white-bg")
            palette_dir = prod_path / "02-palette"
            palette_imgs = _scan_images_in_dir(palette_dir, "02-palette")
            palette_json = _read_palette_json(palette_dir)
            models_data = _scan_models_dir(prod_path / "03-models")
            poses_imgs = _scan_images_in_dir(prod_path / "04-poses", "04-poses")
            hair_imgs = _scan_images_in_dir(prod_path / "05-hair", "05-hair")
            scenes_imgs = _scan_images_in_dir(prod_path / "06-scenes", "06-scenes")
            prompt_files = _scan_prompts_dir(prod_path / "07-prompts")

            sections = {
                "white": white_imgs,
                "palette": {
                    "images": palette_imgs,
                    "jsonColors": palette_json,
                },
                "models": models_data,
                "poses": poses_imgs,
                "hair": hair_imgs,
                "scenes": scenes_imgs,
                "prompts": prompt_files,
            }

            models_img_count = len(models_data["images"]) + sum(
                len(g["images"]) for g in models_data["groups"]
            )
            section_counts = {
                "white": len(white_imgs),
                "palette": len(palette_imgs),
                "models": models_img_count,
                "poses": len(poses_imgs),
                "hair": len(hair_imgs),
                "scenes": len(scenes_imgs),
                "prompts": len(prompt_files),
            }
            image_count = (
                section_counts["white"]
                + section_counts["palette"]
                + section_counts["models"]
                + section_counts["poses"]
                + section_counts["hair"]
                + section_counts["scenes"]
            )

            cover = _pick_cover(sections, meta.get("coverRelPath") or "")

            products_out.append({
                "key": prod_key,
                "catId": cid,
                "catName": cname,
                "folderName": folder_name,
                "displayName": meta.get("displayName") or folder_name,
                "nasPath": str(prod_path),
                "cover": cover,
                "sections": sections,
                "sectionCounts": section_counts,
                "meta": meta,
                "assetCount": image_count,
            })
            cat_summary["productCount"] += 1
            cat_summary["imageCount"] += image_count

        categories_out.append(cat_summary)

    return {
        "categories": categories_out,
        "products": products_out,
        "visualRef": scan_visual_ref(cfg),
        "scannedAt": now_iso(),
    }


def _name_color_zh(r: int, g: int, b: int) -> str:
    h, l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    deg = h * 360.0
    if l < 0.14:
        return "墨黑"
    if l > 0.88 and s < 0.25:
        return "米白"
    if s < 0.12:
        if l < 0.35:
            return "炭灰"
        if l < 0.65:
            return "雾灰"
        return "浅银"
    if deg < 15 or deg >= 342:
        return "深绛红" if l < 0.42 else ("胭脂红" if s > 0.45 else "豆沙红")
    if deg < 38:
        return "深咖" if l < 0.36 else ("焦糖" if s > 0.38 else "浅驼")
    if deg < 62:
        return "古铜金" if l < 0.42 else ("鎏金" if s > 0.35 else "燕麦金")
    if deg < 100:
        return "苔绿" if l < 0.38 else "青玉"
    if deg < 165:
        return "墨绿" if l < 0.32 else "松石绿"
    if deg < 200:
        return "孔雀绿" if l < 0.45 else "天青"
    if deg < 250:
        return "藏青" if l < 0.35 else "雾蓝"
    if deg < 300:
        return "深靛紫" if l < 0.38 else "鸢尾紫"
    return "梅子红" if l < 0.45 else "浅粉"


def extract_palette(src: Path, k: int = 4) -> list:
    with Image.open(src) as opened:
        img = ImageOps.exif_transpose(opened)
        img = img.convert("RGBA")
        img.thumbnail((160, 160), Image.LANCZOS)
        pixels = list(img.getdata())

    fg = []
    opaque = []
    for r, g, b, a in pixels:
        if a < 128:
            continue
        opaque.append((r, g, b))
        if not (r > 242 and g > 242 and b > 242):
            fg.append((r, g, b))

    use_pixels = fg if len(fg) >= 20 else opaque
    if not use_pixels:
        return []

    sample_img = Image.new("RGB", (len(use_pixels), 1))
    sample_img.putdata(use_pixels)
    quant_method = getattr(getattr(Image, "Quantize", Image), "MEDIANCUT", 0)
    q = sample_img.quantize(colors=min(12, len(use_pixels)), method=quant_method)
    pal = q.getpalette() or []
    counts = q.getcolors(maxcolors=256) or []
    counts.sort(key=lambda pair: pair[0], reverse=True)

    candidates = []
    for cnt, idx in counts:
        base = idx * 3
        if base + 2 >= len(pal):
            continue
        rgb = (pal[base], pal[base + 1], pal[base + 2])
        candidates.append((cnt, rgb))

    merged = []
    for cnt, rgb in candidates:
        placed = False
        for m in merged:
            dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(rgb, m["rgb"])))
            if dist < 38:
                m["cnt"] += cnt
                placed = True
                break
        if not placed:
            merged.append({"cnt": cnt, "rgb": rgb})

    top = merged[:k]
    if not top:
        return []

    total = sum(m["cnt"] for m in top) or 1
    roles = ["主色", "辅色", "点缀", "平衡"]
    ratios = [max(1, round(m["cnt"] * 100 / total)) for m in top]
    diff = 100 - sum(ratios)
    if ratios:
        ratios[0] = max(1, ratios[0] + diff)

    used_names = {}
    colors = []
    for idx, m in enumerate(top):
        r, g, b = m["rgb"]
        hx = f"#{r:02X}{g:02X}{b:02X}"
        cname = _name_color_zh(r, g, b)
        if cname in used_names:
            used_names[cname] += 1
            cname = f"{cname} {used_names[cname]}"
        else:
            used_names[cname] = 1
        role = roles[idx] if idx < len(roles) else "扩展"
        ratio = ratios[idx]
        colors.append({
            "name": cname,
            "hex": hx,
            "ratio": ratio,
            "use": f"{role} · 约 {ratio}%",
        })
    return colors


# =============================================================================
# Vision AI (OpenAI-compatible) helpers — stdlib urllib.request + Pillow only
# =============================================================================


def encode_image_jpeg_data_uri(src: Path, max_side: int = 768) -> str:
    """Read-only encode NAS image as RGB JPEG (max side 768px) base64 data URI."""
    with Image.open(src) as opened:
        img = ImageOps.exif_transpose(opened)
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            img = Image.alpha_composite(bg, rgba).convert("RGB")
        elif img.mode != "RGB":
            img = img.convert("RGB")
        img.thumbnail((max_side, max_side), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85, optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def extract_json_from_llm(text: str):
    """Parse JSON from an LLM reply, stripping markdown fences or surrounding text."""
    s = str(text or "").strip()
    if not s:
        raise ValueError("模型返回内容为空")

    # Strip ```json ... ``` or ``` ... ``` fences
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", s, re.IGNORECASE)
    if fence:
        candidate = fence.group(1).strip()
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            s = candidate

    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass

    # Try locating outermost JSON object or array
    obj_start = s.find("{")
    obj_end = s.rfind("}")
    if obj_start != -1 and obj_end > obj_start:
        try:
            return json.loads(s[obj_start : obj_end + 1])
        except json.JSONDecodeError:
            pass

    arr_start = s.find("[")
    arr_end = s.rfind("]")
    if arr_start != -1 and arr_end > arr_start:
        try:
            return json.loads(s[arr_start : arr_end + 1])
        except json.JSONDecodeError:
            pass

    raise ValueError(f"无法解析模型返回的 JSON：{s[:160]}")


def ai_http_json(base_url: str, endpoint: str, api_key: str = "", payload: dict = None, timeout: int = 90):
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise RuntimeError("API Base URL 未配置")
    if not re.match(r"^https?://", base, re.IGNORECASE):
        raise RuntimeError("API Base URL 必须以 http:// 或 https:// 开头")

    url = f"{base}/{endpoint.lstrip('/')}"
    headers = {"Accept": "application/json", "User-Agent": "MuseAssetServer/2.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    data = None
    method = "GET"
    if payload is not None:
        method = "POST"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        detail = ""
        if err_body:
            try:
                parsed = json.loads(err_body)
                if isinstance(parsed, dict):
                    err_obj = parsed.get("error")
                    if isinstance(err_obj, dict) and err_obj.get("message"):
                        detail = str(err_obj["message"])
                    elif isinstance(err_obj, str):
                        detail = err_obj
                    elif parsed.get("message"):
                        detail = str(parsed["message"])
            except Exception:
                detail = err_body[:240]
        msg = f"上游接口返回 HTTP {exc.code}" + (f"：{detail}" if detail else "")
        raise RuntimeError(msg)
    except urllib.error.URLError as exc:
        raise RuntimeError(f"无法连接 AI 接口（{url}）：{exc.reason}")
    except TimeoutError:
        raise RuntimeError(f"请求 AI 接口超时（>{timeout}s）")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"AI 接口返回的不是有效 JSON：{exc}")


def list_ai_models(base_url: str, api_key: str = "") -> list:
    data = ai_http_json(base_url, "/models", api_key=api_key, payload=None, timeout=15)
    raw_list = []
    if isinstance(data, dict):
        if isinstance(data.get("data"), list):
            raw_list = data["data"]
        elif isinstance(data.get("models"), list):
            raw_list = data["models"]
    elif isinstance(data, list):
        raw_list = data

    models = []
    seen = set()
    for item in raw_list:
        mid = ""
        if isinstance(item, str):
            mid = item.strip()
        elif isinstance(item, dict):
            mid = str(item.get("id") or item.get("name") or "").strip()
        if mid and mid not in seen:
            seen.add(mid)
            models.append(mid)
    models.sort(key=natural_key)
    return models


def _build_section_vision_prompt(section: str) -> str:
    sec = (section or "white").lower()
    if sec == "models":
        return (
            "你是电商视觉素材标注专家。请识别这张模特参考图，并严格仅输出一个 JSON 对象，不要附加任何解释或多余文字：\n"
            '{\n'
            '  "label": "最准确的视角/图类名称（优先选用：全身正面 / 全身侧面 / 全身背面 / 半身展示 / 大头特写 / 表情九宫格 / 手持产品 / 妆造近景）",\n'
            '  "tags": ["2到4个简短中文标签，如：棚拍、知性、淡妆"],\n'
            '  "desc": "一句话简洁中文画面描述（25字以内）",\n'
            '  "attributes": {\n'
            '    "sex": "女 或 男",\n'
            '    "age": "年龄段，如 25-30 / 30-35 / 35-45",\n'
            '    "body": "纤瘦 / 标准 / 健壮",\n'
            '    "hair": "发型，如 低马尾 / 长卷发 / 短发",\n'
            '    "vibe": "气质关键词，如 知性清冷 / 温婉亲切"\n'
            '  }\n'
            '}'
        )
    if sec == "poses":
        return (
            "你是电商视觉素材标注专家。请识别这张姿势参考图，并严格仅输出一个 JSON 对象，不要附加任何解释：\n"
            '{\n'
            '  "label": "具体姿势名称（4-8字，如：双手捧礼盒 / 侧身回望 / 坐姿持杯）",\n'
            '  "tags": ["2到4个简短中文标签"],\n'
            '  "desc": "一句话描述人物动作与镜头构图（25字以内）"\n'
            '}'
        )
    if sec == "hair":
        return (
            "你是电商视觉素材标注专家。请识别这张发型参考图，并严格仅输出一个 JSON 对象，不要附加任何解释：\n"
            '{\n'
            '  "label": "具体发型名称（如：低盘发 / 法式微卷 / 利落短发 / 低马尾）",\n'
            '  "tags": ["2到4个简短中文标签，如：露颈线、通勤、蓬松"],\n'
            '  "desc": "一句话描述发型轮廓与适配风格（25字以内）"\n'
            '}'
        )
    if sec == "scenes":
        return (
            "你是电商视觉素材标注专家。请识别这张场景参考图，并严格仅输出一个 JSON 对象，不要附加任何解释：\n"
            '{\n'
            '  "label": "场景名称（如：中式茶桌 / 奶油影棚 / 石材静物台 / 城市窗边）",\n'
            '  "light": "光线氛围（如：暖调侧窗光 4500K / 柔光棚拍）",\n'
            '  "props": "主要道具元素（用 / 分隔，如：木桌 / 茶具 / 干枝）",\n'
            '  "tags": ["2到4个简短中文标签"],\n'
            '  "desc": "一句话描述空间氛围与构图（30字以内）"\n'
            '}'
        )
    if sec == "palette":
        return (
            "你是电商视觉素材标注专家。请识别这张配色/色卡参考图，并严格仅输出一个 JSON 对象，不要附加任何解释：\n"
            '{\n'
            '  "label": "配色风格名（如：孔雀绿鎏金 / 燕麦大地色 / 东方暖红）",\n'
            '  "tags": ["2到4个简短中文标签"],\n'
            '  "desc": "一句话描述色彩关系与情绪氛围（25字以内）"\n'
            '}'
        )
    # Default: white (01-white-bg)
    return (
        "你是电商产品白底图视觉标注专家。请识别这张产品图，并严格仅输出一个 JSON 对象，不要附加任何解释或多余文字：\n"
        '{\n'
        '  "label": "最准确的视角/形态名称（优先选用：正视图 / 45°侧视图 / 左视图 / 右视图 / 背面图 / 俯视图 / 仰视图 / 局部细节 / 开盒展示 / 内物平铺）",\n'
        '  "isFrontCover": true或false（仅当该图适合作为商品正面主图封面时为 true）,\n'
        '  "tags": ["2到4个简短中文标签，如：抽屉礼盒、正面、绿金配色、高清白底"],\n'
        '  "desc": "一句话描述画面中产品形态、角度与包装特征（30字以内）"\n'
        '}'
    )


def _normalize_tags(raw_tags) -> list:
    if isinstance(raw_tags, str):
        parts = re.split(r"[,，、/\s]+", raw_tags)
    elif isinstance(raw_tags, list):
        parts = [str(x) for x in raw_tags]
    else:
        return []
    out = []
    seen = set()
    for p in parts:
        t = p.strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t[:20])
    return out[:6]


def normalize_tag_result(parsed: dict, section: str) -> dict:
    if not isinstance(parsed, dict):
        raise ValueError("模型返回的 JSON 不是对象")
    sec = (section or "white").lower()
    entry = {
        "label": str(parsed.get("label") or "").strip()[:32],
        "tags": _normalize_tags(parsed.get("tags")),
        "desc": str(parsed.get("desc") or "").strip()[:120],
        "aiTagged": True,
        "updatedAt": now_iso(),
    }
    if sec == "white":
        entry["isFrontCover"] = bool(parsed.get("isFrontCover"))
    elif sec == "scenes":
        light = str(parsed.get("light") or "").strip()[:60]
        props = str(parsed.get("props") or "").strip()[:80]
        if light:
            entry["light"] = light
        if props:
            entry["props"] = props
    elif sec == "models":
        attrs = parsed.get("attributes")
        if isinstance(attrs, dict):
            clean_attrs = {}
            for k in ("sex", "age", "body", "hair", "vibe"):
                v = str(attrs.get(k) or "").strip()[:40]
                if v:
                    clean_attrs[k] = v
            if clean_attrs:
                entry["attributes"] = clean_attrs
    return entry


def persist_ai_tag_result(product_key: str, rel_path: str, section: str, group_name: str, entry: dict) -> dict:
    """Persist imageMeta (and non-destructively merge modelGroupsMeta) to library-config.json."""
    sec = (section or "white").lower()
    updated_group_meta = None
    suggested_cover = None

    with CONFIG_LOCK:
        if CONFIG_FILE.exists():
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                    cfg = _sanitize_config(json.load(fh))
            except Exception:
                cfg = _load_initial_config()
        else:
            cfg = _load_initial_config()

        prod_meta = dict(cfg["products"].get(product_key) or {})
        img_meta = dict(prod_meta.get("imageMeta") or {})
        img_meta[rel_path] = entry
        prod_meta["imageMeta"] = img_meta

        if sec == "models" and group_name and isinstance(entry.get("attributes"), dict):
            attrs = entry["attributes"]
            gm_all = dict(prod_meta.get("modelGroupsMeta") or {})
            gm = dict(gm_all.get(group_name) or {})
            # Do not overwrite fields manually filled by the user
            if not gm.get("vibe") and attrs.get("vibe"):
                gm["vibe"] = attrs["vibe"]
            if not gm.get("note"):
                bits = [attrs.get(k) for k in ("sex", "age", "body", "hair") if attrs.get(k)]
                if bits:
                    gm["note"] = " · ".join(bits)
            existing_attrs = dict(gm.get("attributes") or {})
            for k, v in attrs.items():
                if not existing_attrs.get(k) and v:
                    existing_attrs[k] = v
            if existing_attrs:
                gm["attributes"] = existing_attrs
            gm_all[group_name] = gm
            prod_meta["modelGroupsMeta"] = gm_all
            updated_group_meta = gm

        if sec == "white" and entry.get("isFrontCover") and not prod_meta.get("coverRelPath"):
            suggested_cover = rel_path

        cfg["products"][product_key] = prod_meta
        _atomic_write_json(CONFIG_FILE, cfg)

    return {
        "imageMeta": entry,
        "modelGroupMeta": updated_group_meta,
        "suggestedCoverRelPath": suggested_cover,
        "productMeta": prod_meta,
    }


def persist_visual_ref_tag_result(rel_path: str, entry: dict) -> dict:
    clean_rel = str(rel_path or "").strip().replace("\\", "/").lstrip("/")
    if not clean_rel or has_parent_traversal(clean_rel):
        raise ValueError("非法的 relPath")
    with CONFIG_LOCK:
        if CONFIG_FILE.exists():
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                    cfg = _sanitize_config(json.load(fh))
            except Exception:
                cfg = _load_initial_config()
        else:
            cfg = _load_initial_config()

        vr = _sanitize_visual_ref(cfg.get("visualRef"))
        im = dict(vr["imageMeta"])
        im[clean_rel] = entry
        vr["imageMeta"] = im
        cfg["visualRef"] = vr
        _atomic_write_json(CONFIG_FILE, cfg)
    return {
        "imageMeta": entry,
        "visualRefImageMeta": im,
    }


def _extract_chat_content(resp: dict) -> str:
    choices = resp.get("choices") if isinstance(resp, dict) else None
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("AI 接口未返回 choices 结果")
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(parts).strip()
    return str(content or "").strip()


def run_ai_tag_image(
    product_key: str,
    rel_path: str,
    abs_path: str,
    section: str,
    group_name: str = "",
    scope: str = "product",
) -> dict:
    cfg = load_config()
    ai = _sanitize_vision_ai(cfg.get("visionAi"))
    if not ai["baseUrl"] or not ai["model"]:
        raise ValueError("AI_NOT_CONFIGURED")

    src = normalize_path(abs_path)
    if not is_allowed_path(src):
        raise PermissionError("路径不在允许的根目录范围内")
    if scope == "visualRef":
        vr_nas = _sanitize_visual_ref(cfg.get("visualRef"))["nasPath"]
        if not vr_nas:
            raise PermissionError("尚未配置视觉参考库 NAS 路径")
        ensure_path_within_root(src, normalize_path(vr_nas))
    if not src.exists() or not src.is_file():
        raise FileNotFoundError("找不到对应的图片文件")
    if src.suffix.lower() not in ALLOWED_EXT:
        raise ValueError("不支持的图片格式")

    data_uri = encode_image_jpeg_data_uri(src, max_side=768)
    prompt = _build_section_vision_prompt(section)
    payload = {
        "model": ai["model"],
        "temperature": 0.2,
        "max_tokens": 500,
        "messages": [
            {
                "role": "system",
                "content": "你是一个严谨的中文电商素材视觉标注助手。只输出合法的 JSON 对象，不要输出 Markdown 说明或其他文字。",
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": data_uri}},
                ],
            },
        ],
    }

    resp = ai_http_json(ai["baseUrl"], "/chat/completions", api_key=ai["apiKey"], payload=payload, timeout=90)
    raw_text = _extract_chat_content(resp)
    parsed = extract_json_from_llm(raw_text)
    entry = normalize_tag_result(parsed, section)
    if scope == "visualRef":
        saved = persist_visual_ref_tag_result(rel_path, entry)
        return {
            "ok": True,
            "scope": "visualRef",
            "relPath": rel_path,
            **saved,
        }
    saved = persist_ai_tag_result(product_key, rel_path, section, group_name, entry)
    return {
        "ok": True,
        "scope": "product",
        "productKey": product_key,
        "relPath": rel_path,
        **saved,
    }


def run_ai_generate_prompts(product_key: str) -> dict:
    cfg = load_config()
    ai = _sanitize_vision_ai(cfg.get("visionAi"))
    if not ai["baseUrl"] or not ai["model"]:
        raise ValueError("AI_NOT_CONFIGURED")

    scan = scan_library()
    prod = next((p for p in scan["products"] if p["key"] == product_key), None)
    if not prod:
        raise FileNotFoundError("未找到对应的产品，请先刷新同步")

    meta = prod.get("meta") or {}
    img_meta = meta.get("imageMeta") or {}
    palette = meta.get("palette") or prod["sections"]["palette"].get("jsonColors") or []

    def summarize_imgs(imgs):
        lines = []
        for img in imgs[:10]:
            m = img_meta.get(img["relPath"]) or {}
            lbl = m.get("label") or img["stem"]
            tags = "、".join(m.get("tags") or [])
            desc = m.get("desc") or ""
            extra = ""
            if m.get("light"):
                extra += f" 光线:{m['light']}"
            if m.get("props"):
                extra += f" 道具:{m['props']}"
            lines.append(f"- {lbl} ({img['name']}){' [' + tags + ']' if tags else ''}{'：' + desc if desc else ''}{extra}")
        return "\n".join(lines) if lines else "暂无"

    models_summary = []
    gm_map = meta.get("modelGroupsMeta") or {}
    for g in prod["sections"]["models"]["groups"]:
        gm = gm_map.get(g["name"]) or {}
        models_summary.append(f"- 分组 {g['name']}（{len(g['images'])}张）：气质={gm.get('vibe', '未标注')}，备注={gm.get('note', '无')}")
    if prod["sections"]["models"]["images"]:
        models_summary.append(summarize_imgs(prod["sections"]["models"]["images"]))

    palette_text = (
        "、".join(f"{c.get('name', '')}({c.get('hex', '')}, {c.get('ratio', 0)}%)" for c in palette)
        if palette else "暂无"
    )

    context = (
        f"产品名：{prod['displayName']}（目录：{prod['folderName']}，分类：{prod['catName']}）\n"
        f"产品备注/卖点：{meta.get('note') or '无'}\n"
        f"配色方案：{palette_text}\n"
        f"白底图素材：\n{summarize_imgs(prod['sections']['white'])}\n"
        f"模特参考：\n{chr(10).join(models_summary) if models_summary else '暂无'}\n"
        f"姿势参考：\n{summarize_imgs(prod['sections']['poses'])}\n"
        f"发型参考：\n{summarize_imgs(prod['sections']['hair'])}\n"
        f"场景参考：\n{summarize_imgs(prod['sections']['scenes'])}\n"
    )

    user_prompt = (
        "请基于以下真实电商产品素材档案，生成 4 条可直接用于 AI 商业生图（如 Midjourney / 即梦 / Flux）的高质量中文提示词，"
        "分别对应：1) 白底主图、2) 模特展示、3) 场景氛围、4) 细节特写。\n"
        "严格仅输出 JSON 对象，格式如下：\n"
        '{\n'
        '  "prompts": [\n'
        '    {"title": "白底主图 · ...", "sub": "适用渠道与构图说明", "model": "推荐模型如 Flux / 即梦 / MJ v6", "ratio": "如 1:1 或 3:4", "text": "完整可直接复制的生图提示词（包含主体、材质、光影、配色、构图与画质词）"}\n'
        '  ]\n'
        '}\n\n'
        f"产品素材信息：\n{context}"
    )

    payload = {
        "model": ai["model"],
        "temperature": 0.5,
        "max_tokens": 1600,
        "messages": [
            {
                "role": "system",
                "content": "你是资深商业视觉导演与 AI 生图 Prompt 工程师。只输出合法 JSON，不输出任何多余说明。",
            },
            {"role": "user", "content": user_prompt},
        ],
    }

    resp = ai_http_json(ai["baseUrl"], "/chat/completions", api_key=ai["apiKey"], payload=payload, timeout=90)
    raw_text = _extract_chat_content(resp)
    parsed = extract_json_from_llm(raw_text)
    raw_prompts = parsed.get("prompts") if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
    if not isinstance(raw_prompts, list) or not raw_prompts:
        raise RuntimeError("模型未返回有效的 prompts 列表")

    ts = int(datetime.datetime.now().timestamp())
    new_items = []
    for idx, item in enumerate(raw_prompts[:6]):
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        new_items.append({
            "id": f"ai-pr-{ts}-{idx + 1}",
            "title": str(item.get("title") or f"AI 提示词 {idx + 1}").strip()[:40],
            "sub": str(item.get("sub") or "AI 根据素材标签自动生成").strip()[:60],
            "model": str(item.get("model") or "Flux / 即梦").strip()[:30],
            "ratio": str(item.get("ratio") or "3:4").strip()[:16],
            "text": text,
            "aiGenerated": True,
        })

    if not new_items:
        raise RuntimeError("模型生成的提示词正文均为空")

    # Preserve user's manually created prompts; replace previously AI-generated ones
    existing = meta.get("prompts") if isinstance(meta.get("prompts"), list) else []
    manual = [p for p in existing if isinstance(p, dict) and not p.get("aiGenerated")]
    merged_prompts = new_items + manual
    updated_meta = update_product_meta(product_key, {"prompts": merged_prompts})

    return {
        "ok": True,
        "productKey": product_key,
        "generatedCount": len(new_items),
        "prompts": updated_meta.get("prompts", merged_prompts),
        "productMeta": updated_meta,
    }


class Handler(SimpleHTTPRequestHandler):
    server_version = "MuseAssetServer/2.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BUNDLE_DIR), **kwargs)

    def translate_path(self, path):
        clean = path.split("?", 1)[0].split("#", 1)[0]
        try:
            clean = unquote(clean, errors="surrogatepass")
        except UnicodeDecodeError:
            clean = unquote(clean)
        clean = posixpath.normpath(clean)
        words = [w for w in clean.split("/") if w]

        safe_parts = []
        for word in words:
            if os.path.dirname(word) or word in (os.curdir, os.pardir):
                continue
            drive, word_no_drive = os.path.splitdrive(word)
            if drive or not word_no_drive:
                continue
            safe_parts.append(word_no_drive)

        if not safe_parts:
            for base in (APP_DIR, BUNDLE_DIR):
                for idx_name in ("index.html", "index.htm"):
                    cand = base / idx_name
                    if cand.is_file():
                        return str(cand)
            return str(BUNDLE_DIR)

        for base in (APP_DIR, BUNDLE_DIR):
            cand = base.joinpath(*safe_parts)
            if cand.is_file():
                return str(cand)
            if cand.is_dir():
                for idx_name in ("index.html", "index.htm"):
                    idx_cand = cand / idx_name
                    if idx_cand.is_file():
                        return str(idx_cand)

        return str(BUNDLE_DIR.joinpath(*safe_parts))

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        if self.path.startswith("/thumb"):
            self.send_header("Cache-Control", "public, max-age=3600")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            count, total_bytes = cache_stats()
            self.send_json({
                "ok": True,
                "service": "muse-thumb",
                "version": 2,
                "cache": str(CACHE_DIR),
                "cacheCount": count,
                "cacheBytes": total_bytes,
                "configFile": str(CONFIG_FILE),
                "frozen": IS_FROZEN,
                "dataDir": str(DATA_DIR),
            })
            return
        if parsed.path == "/health.png":
            self.send_bytes(PROBE_PNG, "image/png", "no-store")
            return
        if parsed.path == "/api/config":
            self.send_json(load_config())
            return
        if parsed.path == "/api/scan":
            qs = parse_qs(parsed.query)
            cat_id = qs.get("catId", [None])[0] or None
            self.send_json(scan_library(cat_id))
            return
        if parsed.path == "/api/visual-ref":
            self.send_json(scan_visual_ref())
            return
        if parsed.path == "/thumb":
            self.handle_thumb(parsed)
            return
        super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/config":
            body = self.read_json_body()
            if body is None:
                return
            try:
                updated = update_config(body)
            except Exception as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=500)
                return
            self.send_json(updated)
            return

        if parsed.path == "/api/product-meta":
            body = self.read_json_body()
            if body is None:
                return
            key = str(body.get("key") or "").strip()
            patch = body.get("patch")
            if not key or not isinstance(patch, dict):
                self.send_json({"ok": False, "error": "Missing key or patch"}, status=400)
                return
            try:
                meta = update_product_meta(key, patch)
            except Exception as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=500)
                return
            self.send_json({"ok": True, "key": key, "meta": meta})
            return

        if parsed.path == "/api/visual-ref-meta":
            body = self.read_json_body()
            if body is None:
                return
            rel_path = str(body.get("relPath") or "").strip()
            if not rel_path or "patch" not in body:
                self.send_json({"ok": False, "error": "Missing relPath or patch"}, status=400)
                return
            try:
                res = update_visual_ref_meta(rel_path, body.get("patch"))
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=400)
                return
            except Exception as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=500)
                return
            self.send_json({"ok": True, **res})
            return

        if parsed.path == "/api/mkdir/product":
            body = self.read_json_body()
            if body is None:
                return
            try:
                res = mkdir_product(body.get("catId"), body.get("productName"))
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=400)
                return
            except PermissionError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=403)
                return
            except FileNotFoundError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=404)
                return
            except OSError as exc:
                self.send_json({"ok": False, "error": f"创建目录失败：{exc}"}, status=500)
                return
            self.send_json(res)
            return

        if parsed.path == "/api/mkdir/model":
            body = self.read_json_body()
            if body is None:
                return
            try:
                res = mkdir_model(body.get("catId"), body.get("folderName"), body.get("modelName"))
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=400)
                return
            except PermissionError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=403)
                return
            except FileNotFoundError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=404)
                return
            except OSError as exc:
                self.send_json({"ok": False, "error": f"创建模特目录失败：{exc}"}, status=500)
                return
            self.send_json(res)
            return

        if parsed.path == "/api/mkdir/visual-ref":
            body = self.read_json_body()
            if body is None:
                return
            try:
                res = mkdir_visual_ref(
                    nas_path_in=body.get("nasPath") or "",
                    section=body.get("section") or "",
                    topic_name=body.get("topicName") or "",
                    save_path=bool(body.get("savePath")),
                )
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=400)
                return
            except PermissionError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=403)
                return
            except OSError as exc:
                self.send_json({"ok": False, "error": f"创建视觉参考目录失败：{exc}"}, status=500)
                return
            self.send_json(res)
            return

        if parsed.path == "/api/upload":
            self.handle_upload(parsed)
            return

        if parsed.path == "/api/extract-palette":
            body = self.read_json_body()
            if body is None:
                return
            raw_path = str(body.get("path") or "").strip()
            if not raw_path:
                self.send_json({"ok": False, "error": "Missing path"}, status=400)
                return
            src = normalize_path(raw_path)
            if not is_allowed_path(src):
                self.send_json({"ok": False, "error": "Path outside allowed roots"}, status=403)
                return
            try:
                if not src.exists() or not src.is_file():
                    self.send_json({"ok": False, "error": "File not found"}, status=404)
                    return
                if src.suffix.lower() not in ALLOWED_EXT:
                    self.send_json({"ok": False, "error": "Unsupported image type"}, status=415)
                    return
                colors = extract_palette(src, k=4)
            except Exception as exc:
                self.send_json({"ok": False, "error": f"Extract failed: {exc}"}, status=500)
                return
            self.send_json({"ok": True, "colors": colors})
            return

        if parsed.path == "/api/cache/clear":
            removed, freed = clear_cache()
            self.send_json({"ok": True, "removed": removed, "freedBytes": freed})
            return

        if parsed.path == "/api/ai/models":
            body = self.read_json_body()
            if body is None:
                return
            cfg = load_config()
            saved_ai = _sanitize_vision_ai(cfg.get("visionAi"))
            base_url = str(body.get("baseUrl") if "baseUrl" in body else saved_ai["baseUrl"]).strip()
            api_key = str(body.get("apiKey") if "apiKey" in body else saved_ai["apiKey"]).strip()
            if not base_url:
                self.send_json({"ok": False, "models": [], "error": "请先填写 API Base URL"}, status=400)
                return
            try:
                models = list_ai_models(base_url, api_key)
            except Exception as exc:
                self.send_json({"ok": False, "models": [], "error": str(exc)}, status=502)
                return
            self.send_json({"ok": True, "models": models, "error": ""})
            return

        if parsed.path == "/api/ai/tag-image":
            body = self.read_json_body()
            if body is None:
                return
            scope = str(body.get("scope") or "product").strip()
            product_key = str(body.get("productKey") or "").strip()
            rel_path = str(body.get("relPath") or "").strip()
            abs_path = str(body.get("absPath") or "").strip()
            section = str(body.get("section") or ("poses" if scope == "visualRef" else "white")).strip()
            group_name = str(body.get("groupName") or "").strip()
            if scope == "visualRef":
                if not rel_path or not abs_path:
                    self.send_json({"ok": False, "error": "缺少 relPath / absPath 参数"}, status=400)
                    return
            else:
                if not product_key or not rel_path or not abs_path:
                    self.send_json({"ok": False, "error": "缺少 productKey / relPath / absPath 参数"}, status=400)
                    return
            try:
                res = run_ai_tag_image(product_key, rel_path, abs_path, section, group_name, scope=scope)
            except ValueError as exc:
                if str(exc) == "AI_NOT_CONFIGURED":
                    self.send_json(
                        {
                            "ok": False,
                            "code": "AI_NOT_CONFIGURED",
                            "error": "尚未配置 AI 视觉接口的 Base URL 或模型名，请先在「目录 / 同步」中配置",
                        },
                        status=400,
                    )
                    return
                self.send_json({"ok": False, "error": str(exc)}, status=400)
                return
            except PermissionError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=403)
                return
            except FileNotFoundError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=404)
                return
            except Exception as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=502)
                return
            self.send_json(res)
            return

        if parsed.path == "/api/ai/generate-prompts":
            body = self.read_json_body()
            if body is None:
                return
            product_key = str(body.get("productKey") or "").strip()
            if not product_key:
                self.send_json({"ok": False, "error": "缺少 productKey 参数"}, status=400)
                return
            try:
                res = run_ai_generate_prompts(product_key)
            except ValueError as exc:
                if str(exc) == "AI_NOT_CONFIGURED":
                    self.send_json(
                        {
                            "ok": False,
                            "code": "AI_NOT_CONFIGURED",
                            "error": "尚未配置 AI 接口的 Base URL 或模型名，请先在「目录 / 同步」中配置",
                        },
                        status=400,
                    )
                    return
                self.send_json({"ok": False, "error": str(exc)}, status=400)
                return
            except FileNotFoundError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=404)
                return
            except Exception as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=502)
                return
            self.send_json(res)
            return

        self.send_json({"ok": False, "error": "Not found"}, status=404)

    def handle_upload(self, parsed):
        qs = parse_qs(parsed.query)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json({"ok": False, "error": "Invalid Content-Length"}, status=400)
            return
        if length <= 0:
            self.send_json({"ok": False, "error": "上传文件为空"}, status=400)
            return
        if length > MAX_UPLOAD_BYTES:
            self.send_json({"ok": False, "error": "单个文件体积超过 50 MB 上限"}, status=413)
            return

        try:
            allowed_root, target_dir, rel_prefix, filename = resolve_upload_target(qs)
        except ValueError as exc:
            self.send_json({"ok": False, "error": str(exc)}, status=400)
            return
        except PermissionError as exc:
            self.send_json({"ok": False, "error": str(exc)}, status=403)
            return
        except FileNotFoundError as exc:
            self.send_json({"ok": False, "error": str(exc)}, status=404)
            return

        tmp_path = None
        try:
            ensure_path_within_root(target_dir, allowed_root)
            target_dir.mkdir(parents=True, exist_ok=True)
            tmp_name = f".muse-upload-{os.getpid()}-{threading.get_ident()}-{secrets.token_hex(6)}.tmp"
            tmp_path = target_dir / tmp_name
            ensure_path_within_root(tmp_path, allowed_root)

            remaining = length
            written = 0
            chunk_size = 64 * 1024
            with open(tmp_path, "wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(chunk_size, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    written += len(chunk)
                    remaining -= len(chunk)
                fh.flush()
                os.fsync(fh.fileno())

            if written != length or written <= 0:
                raise IOError("上传数据不完整，已中止写入")

            stem, ext = os.path.splitext(filename)
            with UPLOAD_LOCK:
                candidate_name = filename
                renamed = False
                counter = 1
                while True:
                    candidate_path = target_dir / candidate_name
                    ensure_path_within_root(candidate_path, allowed_root)
                    if candidate_path.exists():
                        candidate_name = f"{stem}_{counter}{ext}"
                        counter += 1
                        renamed = True
                        continue
                    try:
                        if os.name == "nt":
                            os.rename(tmp_path, candidate_path)
                        else:
                            os.link(tmp_path, candidate_path)
                            os.unlink(tmp_path)
                        tmp_path = None
                        break
                    except FileExistsError:
                        candidate_name = f"{stem}_{counter}{ext}"
                        counter += 1
                        renamed = True
                        continue
        except PermissionError as exc:
            self.send_json({"ok": False, "error": str(exc)}, status=403)
            return
        except Exception as exc:
            self.send_json({"ok": False, "error": f"上传保存失败：{exc}"}, status=500)
            return
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

        self.send_json({
            "ok": True,
            "savedName": candidate_name,
            "renamed": renamed,
            "relPath": f"{rel_prefix}/{candidate_name}",
            "absPath": str(candidate_path),
            "size": written,
        })

    def read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json({"ok": False, "error": "Invalid Content-Length"}, status=400)
            return None
        if length < 0 or length > MAX_JSON_BODY_BYTES:
            self.send_json({"ok": False, "error": "Body too large"}, status=413)
            return None
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self.send_json({"ok": False, "error": f"Invalid JSON: {exc}"}, status=400)
            return None
        if not isinstance(data, dict):
            self.send_json({"ok": False, "error": "JSON body must be an object"}, status=400)
            return None
        return data

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_bytes(body, "application/json; charset=utf-8", "no-store", status=status)

    def send_bytes(self, body, content_type, cache="no-store", status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def handle_thumb(self, parsed):
        qs = parse_qs(parsed.query)
        raw = qs.get("path", [""])[0]
        if not raw:
            self.send_error(400, "Missing path")
            return
        try:
            width = int(qs.get("w", ["900"])[0])
        except ValueError:
            width = 900
        width = max(120, min(2400, width))
        trim = qs.get("trim", ["0"])[0].lower() in ("1", "true", "yes")
        src = normalize_path(raw)
        try:
            if not src.exists() or not src.is_file():
                self.send_error(404, "File not found")
                return
            if src.suffix.lower() not in ALLOWED_EXT:
                self.send_error(415, "Unsupported image type")
                return
            if not is_allowed_path(src):
                self.send_error(403, "Path outside allowed roots")
                return
            out, hit = build_thumb(src, width, trim)
            body = out.read_bytes()
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self.send_error(500, f"Thumbnail failed: {exc}")
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/webp")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.send_header("X-Thumb-Cache", "hit" if hit else "miss")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, fmt, *args):
        if self.path.startswith(("/thumb", "/health")):
            return
        super().log_message(fmt, *args)


class MuseHTTPServer(ThreadingHTTPServer):
    # On Windows, SO_REUSEADDR allows multiple processes to bind the same
    # (host, port) simultaneously. Disable it on Windows and set
    # SO_EXCLUSIVEADDRUSE so a second instance cannot double-bind port 8765.
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()


def _probe_host_for(host: str) -> str:
    return "127.0.0.1" if host in ("", "0.0.0.0", "::") else host


def _is_muse_server_running(host: str, port: int, timeout: float = 1.0) -> bool:
    probe_host = _probe_host_for(host)
    url = f"http://{probe_host}:{port}/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return (
                isinstance(data, dict)
                and data.get("ok") is True
                and data.get("service") == "muse-thumb"
                and data.get("version") == 2
            )
    except Exception:
        return False


def _open_browser(url: str):
    if os.name == "nt":
        try:
            os.startfile(url)
            return
        except Exception:
            pass
    try:
        webbrowser.open(url)
    except Exception:
        pass


def main():
    parser = argparse.ArgumentParser(description="MUSE asset server v2 + NAS scanner + Vision AI + thumbnail cache")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--root",
        action="append",
        default=[],
        help="Only allow paths under this root (repeatable)",
    )
    parser.add_argument(
        "--data-dir",
        default="",
        help="Optional directory for library-config.json and .thumb-cache (isolated mode)",
    )
    parser.add_argument(
        "--open",
        dest="open_browser",
        action="store_true",
        default=False,
        help="启动后自动打开浏览器",
    )
    parser.add_argument(
        "--no-browser",
        dest="no_browser",
        action="store_true",
        default=False,
        help="启动后不自动打开浏览器",
    )
    args = parser.parse_args()

    global DATA_DIR, BASE_DIR, CONFIG_FILE, CACHE_DIR
    if args.data_dir:
        custom_dir = Path(args.data_dir).resolve()
        custom_dir.mkdir(parents=True, exist_ok=True)
        DATA_DIR = custom_dir
        BASE_DIR = custom_dir
        CONFIG_FILE = DATA_DIR / "library-config.json"
        CACHE_DIR = DATA_DIR / ".thumb-cache"
        CACHE_DIR.mkdir(parents=True, exist_ok=True)

    for root in args.root:
        ALLOW_ROOTS.append(Path(root))

    probe_host = _probe_host_for(args.host)
    page_url = f"http://{probe_host}:{args.port}/"
    should_open_browser = (not args.no_browser) and (IS_FROZEN or bool(args.open_browser))

    if _is_muse_server_running(args.host, args.port, timeout=1.0):
        if should_open_browser:
            print(f"MUSE 素材服务已在运行，正在打开页面… ({page_url})", flush=True)
            _open_browser(page_url)
        else:
            print(f"MUSE 素材服务已在运行，无需重复启动 ({page_url})", flush=True)
        return

    load_config()

    try:
        server = MuseHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        if _is_muse_server_running(args.host, args.port, timeout=1.0):
            if should_open_browser:
                print(f"MUSE 素材服务已在运行，正在打开页面… ({page_url})", flush=True)
                _open_browser(page_url)
            else:
                print(f"MUSE 素材服务已在运行，无需重复启动 ({page_url})", flush=True)
            return
        print(f"无法启动 MUSE 素材服务（{args.host}:{args.port} 端口被占用或绑定失败）: {exc}", file=sys.stderr, flush=True)
        if IS_FROZEN and not args.no_browser:
            try:
                input("按回车键退出...")
            except EOFError:
                pass
        raise SystemExit(1)

    print(f"MUSE 素材库已启动：{page_url}（保持本窗口开启，关闭窗口即停止服务）", flush=True)
    print(f"  health : http://{probe_host}:{args.port}/health", flush=True)
    print(f"  config : {CONFIG_FILE}", flush=True)
    print(f"  cache  : {CACHE_DIR}", flush=True)
    if ALLOW_ROOTS:
        print("  roots  : " + " | ".join(str(p) for p in ALLOW_ROOTS), flush=True)
    else:
        print("  roots  : (any readable path; service is bound to localhost)", flush=True)

    if should_open_browser:
        timer = threading.Timer(0.4, lambda: _open_browser(page_url))
        timer.daemon = True
        timer.start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
