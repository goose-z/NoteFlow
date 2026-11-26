"""Cross-locale safe PyInstaller build script for PersonalKnowledgeAssistant."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pka import APP_NAME
from pka.desktop.icon_gen import ensure_app_icon


def main() -> int:
    icon_path = ensure_app_icon(ROOT / "assets" / "app.ico")
    print(f"[1/2] Application icon ready: {icon_path}")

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
    print("[2/2] Running PyInstaller (single-process onedir build)...")
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    exe_path = ROOT / "dist" / APP_NAME / f"{APP_NAME}.exe"
    if not exe_path.is_file():
        raise FileNotFoundError(f"Expected exe not found: {exe_path}")
    print(f"Build succeeded: {exe_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
