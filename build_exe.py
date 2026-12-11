#!/usr/bin/env python3
"""Build standalone Windows executable (dist/MUSE素材库.exe) via PyInstaller.

Usage:
    python build_exe.py
"""

import copy
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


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

PROJECT_DIR = Path(__file__).resolve().parent
DIST_DIR = PROJECT_DIR / "dist"
BUILD_DIR = Path(tempfile.gettempdir()) / "muse-build"
APP_NAME = "MUSE素材库"


def ensure_dependencies():
    if importlib.util.find_spec("PIL") is None:
        print("错误：未检测到 Pillow，请先运行：python -m pip install pillow", file=sys.stderr)
        raise SystemExit(1)

    if importlib.util.find_spec("PyInstaller") is None:
        print("未检测到 PyInstaller，正在自动安装 (python -m pip install pyinstaller)...")
        proc = subprocess.run([sys.executable, "-m", "pip", "install", "pyinstaller"], check=False)
        if proc.returncode != 0:
            print("错误：安装 PyInstaller 失败，请检查网络连接或手动安装。", file=sys.stderr)
            raise SystemExit(proc.returncode)
        if importlib.util.find_spec("PyInstaller") is None:
            print("错误：安装后仍无法导入 PyInstaller。", file=sys.stderr)
            raise SystemExit(1)


def create_sanitized_default_config(src_path: Path, dst_path: Path) -> dict:
    if src_path.exists() and src_path.is_file():
        with open(src_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            raw = {}
    else:
        raw = {}

    cfg = copy.deepcopy(raw)
    vision_raw = cfg.get("visionAi") if isinstance(cfg.get("visionAi"), dict) else {}
    cfg["visionAi"] = {
        "baseUrl": str(vision_raw.get("baseUrl") or "http://127.0.0.1:11434/v1").strip(),
        "apiKey": "",
        "model": str(vision_raw.get("model") or "").strip(),
    }

    # Keep only expected non-secret top-level sections
    sanitized = {
        "version": cfg.get("version", 1) if isinstance(cfg.get("version"), int) else 1,
        "categories": cfg.get("categories") if isinstance(cfg.get("categories"), list) else [],
        "visionAi": cfg["visionAi"],
        "products": cfg.get("products") if isinstance(cfg.get("products"), dict) else {},
        "copyLibrary": cfg.get("copyLibrary") if isinstance(cfg.get("copyLibrary"), dict) else {
            "brand": [],
            "secondary": [],
        },
    }

    assert sanitized["visionAi"]["apiKey"] == "", "Sanitization failed: visionAi.apiKey is not empty"

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with open(dst_path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(sanitized, fh, ensure_ascii=False, indent=2)
    return sanitized


def main():
    serve_py = PROJECT_DIR / "serve.py"
    index_html = PROJECT_DIR / "index.html"
    src_config = PROJECT_DIR / "library-config.json"

    if not serve_py.is_file():
        print(f"错误：找不到 {serve_py}", file=sys.stderr)
        raise SystemExit(1)
    if not index_html.is_file():
        print(f"错误：找不到 {index_html}", file=sys.stderr)
        raise SystemExit(1)

    ensure_dependencies()

    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR, ignore_errors=True)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    try:
        default_cfg_path = BUILD_DIR / "default-config.json"
        sanitized = create_sanitized_default_config(src_config, default_cfg_path)
        cat_count = len(sanitized.get("categories") or [])
        print(f"已生成脱敏初始配置：{default_cfg_path}（分类 {cat_count} 个，visionAi.apiKey 已清空）")

        work_dir = BUILD_DIR / "work"
        cmd = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--onefile",
            "--console",
            "--clean",
            "--noconfirm",
            "--name",
            APP_NAME,
            "--distpath",
            str(DIST_DIR),
            "--workpath",
            str(work_dir),
            "--specpath",
            str(BUILD_DIR),
            "--add-data",
            f"{index_html}{os.pathsep}.",
            "--add-data",
            f"{default_cfg_path}{os.pathsep}.",
            str(serve_py),
        ]

        print("正在使用 PyInstaller 打包独立 EXE...")
        proc = subprocess.run(cmd, cwd=str(PROJECT_DIR), check=False)
        if proc.returncode != 0:
            print("错误：PyInstaller 打包失败。", file=sys.stderr)
            raise SystemExit(proc.returncode)

        exe_path = DIST_DIR / f"{APP_NAME}.exe"
        if not exe_path.is_file():
            print(f"错误：打包完成但未找到输出文件 {exe_path}", file=sys.stderr)
            raise SystemExit(1)

        # Ensure EXE does not inherit Low Mandatory Integrity Level from parent folders
        # (Low integrity blocks PyInstaller onefile from creating its %TEMP%\_MEI* directory).
        if os.name == "nt":
            icacls_res = subprocess.run(
                ["icacls", str(exe_path), "/setintegritylevel", "Medium"],
                capture_output=True,
                check=False,
            )
            if icacls_res.returncode == 0:
                print("已将 EXE 完整性级别设置为 Medium（避免低完整性目录导致无法解压启动）")
            else:
                print("提示：未能自动设置 Medium 完整性级别（不影响普通目录运行）", file=sys.stderr)

        size_bytes = exe_path.stat().st_size
        size_mb = size_bytes / (1024 * 1024)
        print("")
        print("========================================")
        print("打包成功！")
        print(f"输出文件：{exe_path}")
        print(f"文件大小：{size_mb:.2f} MB ({size_bytes:,} bytes)")
        print("========================================")
    finally:
        if BUILD_DIR.exists():
            shutil.rmtree(BUILD_DIR, ignore_errors=True)
            print(f"已清理临时构建目录：{BUILD_DIR}")


if __name__ == "__main__":
    main()
