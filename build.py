"""Cross-locale safe PyInstaller build script for PersonalKnowledgeAssistant.

Includes pre-build lock check (preventing half-deleted dist/ if the app is
currently running) and post-build completeness verification.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pka import APP_NAME
from pka.desktop.icon_gen import ensure_app_icon


def _check_dist_not_locked(dist_dir: Path) -> None:
    """Fail fast before PyInstaller runs if an existing build is still running."""
    if not dist_dir.exists():
        return
    probe_files = [
        dist_dir / f"{APP_NAME}.exe",
        dist_dir / "_internal" / "python312.dll",
    ]
    for f in probe_files:
        if f.is_file():
            try:
                with open(f, "r+b"):
                    pass
            except PermissionError:
                print(
                    f"[ERROR] 检测到 {f.name} 正在被占用（程序可能仍在系统托盘后台运行）。\n"
                    "请先右键系统托盘图标点击「退出」，再重新运行 build.bat，避免打包目录被破坏。",
                    file=sys.stderr,
                )
                raise SystemExit(2)


def _verify_dist_complete(dist_dir: Path) -> None:
    """Verify critical PyInstaller runtime artifacts are all present."""
    required = [
        dist_dir / f"{APP_NAME}.exe",
        dist_dir / "_internal" / "base_library.zip",
        dist_dir / "_internal" / "assets" / "app.ico",
        dist_dir / "_internal" / "_tcl_data",
        dist_dir / "_internal" / "_tk_data",
    ]
    missing = [str(p.relative_to(dist_dir)) for p in required if not p.exists()]
    if missing:
        raise FileNotFoundError(f"Build output incomplete, missing: {', '.join(missing)}")


def main() -> int:
    dist_dir = ROOT / "dist" / APP_NAME
    _check_dist_not_locked(dist_dir)

    icon_path = ensure_app_icon(ROOT / "assets" / "app.ico")
    print(f"[1/3] Application icon ready: {icon_path}")

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        APP_NAME,
        "--icon",
        str(icon_path),
        "--add-data",
        f"{icon_path};assets",
        "--exclude-module",
        "pytest",
        "--exclude-module",
        "psutil",
        "--exclude-module",
        "numpy",
        "--exclude-module",
        "scipy",
        "--exclude-module",
        "pandas",
        "--exclude-module",
        "matplotlib",
        "--exclude-module",
        "PIL",
        "--exclude-module",
        "PyQt5",
        "--exclude-module",
        "PyQt6",
        "--exclude-module",
        "PySide6",
        "--exclude-module",
        "unittest",
        "--exclude-module",
        "pydoc",
        "--exclude-module",
        "doctest",
        str(ROOT / "main.py"),
    ]
    print("[2/3] Running PyInstaller (single-process onedir build)...")
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    print("[3/3] Verifying build completeness...")
    _verify_dist_complete(dist_dir)
    exe_path = dist_dir / f"{APP_NAME}.exe"
    print(f"Build succeeded and verified: {exe_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
