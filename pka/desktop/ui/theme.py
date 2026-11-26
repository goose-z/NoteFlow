"""Clean Windows 10/11 DPI-aware Tkinter theme helpers."""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from pathlib import Path
from tkinter import ttk

from pka.desktop.icon_gen import ensure_app_icon

BG_MAIN = "#F6F8FB"
BG_CARD = "#FFFFFF"
FG_PRIMARY = "#1E293B"
FG_MUTED = "#64748B"
ACCENT = "#2563EB"
ACCENT_HOVER = "#1D4ED8"
SUCCESS_BG = "#ECFDF5"
SUCCESS_FG = "#047857"
WARN_BG = "#FFFBEB"
WARN_FG = "#B45309"
ERROR_BG = "#FEF2F2"
ERROR_FG = "#B91C1C"
BORDER = "#CBD5E1"

FONT_FAMILY = "Microsoft YaHei UI" if sys.platform == "win32" else "Sans"


def enable_dpi_awareness() -> None:
    """Enable per-monitor DPI awareness on Windows for crisp text rendering."""
    if sys.platform != "win32":
        return
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def resolve_ui_icon(data_dir: Path) -> Path:
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "assets" / "app.ico")
        if hasattr(sys, "_MEIPASS"):
            candidates.append(Path(sys._MEIPASS) / "assets" / "app.ico")
    else:
        candidates.append(Path(__file__).resolve().parents[3] / "assets" / "app.ico")
    for cand in candidates:
        if cand.is_file():
            return cand
    return ensure_app_icon(data_dir / "app.ico")


def apply_window_icon(root: tk.Tk | tk.Toplevel, data_dir: Path) -> None:
    try:
        ico = resolve_ui_icon(data_dir)
        root.iconbitmap(default=str(ico))
    except Exception:
        pass


def configure_style(root: tk.Tk) -> ttk.Style:
    root.configure(bg=BG_MAIN)
    style = ttk.Style(root)
    for theme_name in ("vista", "xpnative", "clam"):
        if theme_name in style.theme_names():
            style.theme_use(theme_name)
            break

    style.configure(".", font=(FONT_FAMILY, 10), background=BG_MAIN, foreground=FG_PRIMARY)
    style.configure("TFrame", background=BG_MAIN)
    style.configure("Card.TFrame", background=BG_CARD)
    style.configure("TLabel", background=BG_MAIN, foreground=FG_PRIMARY, font=(FONT_FAMILY, 10))
    style.configure("Muted.TLabel", background=BG_MAIN, foreground=FG_MUTED, font=(FONT_FAMILY, 9))
    style.configure("Title.TLabel", background=BG_MAIN, foreground=FG_PRIMARY, font=(FONT_FAMILY, 12, "bold"))
    style.configure("TButton", font=(FONT_FAMILY, 9), padding=(10, 5))
    style.configure("Primary.TButton", font=(FONT_FAMILY, 9, "bold"), padding=(12, 6))
    style.configure("TCheckbutton", background=BG_MAIN, font=(FONT_FAMILY, 9))
    style.configure(
        "Treeview",
        background=BG_CARD,
        fieldbackground=BG_CARD,
        foreground=FG_PRIMARY,
        rowheight=28,
        font=(FONT_FAMILY, 10),
    )
    style.configure("Treeview.Heading", font=(FONT_FAMILY, 9, "bold"))
    style.map("Treeview", background=[("selected", "#DBEAFE")], foreground=[("selected", "#1E3A8A")])
    return style


def center_window(win: tk.Tk | tk.Toplevel, width: int, height: int) -> None:
    win.update_idletasks()
    sw = win.winfo_screenwidth()
    sh = win.winfo_screenheight()
    x = max(20, (sw - width) // 2)
    y = max(20, (sh - height) // 2)
    win.geometry(f"{width}x{height}+{x}+{y}")
