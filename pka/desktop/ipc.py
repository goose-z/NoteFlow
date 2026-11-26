"""Lightweight Win32 WM_COPYDATA IPC between on-demand UI windows and the tray daemon.

Zero network sockets, zero polling, synchronous request/reply.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sys
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Any

WM_COPYDATA = 0x004A

IPC_CMD_APPLY_HOTKEYS = 1
IPC_CMD_RELOAD_CONFIG = 2
IPC_CMD_RUN_ARCHIVE = 3
IPC_CMD_OPEN_INDEX = 4
IPC_CMD_UNDO_LAST = 5
IPC_CMD_SHUTDOWN = 6

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t


class COPYDATASTRUCT(ctypes.Structure):
    _fields_ = [
        ("dwData", ctypes.c_size_t),
        ("cbData", wintypes.DWORD),
        ("lpData", ctypes.c_void_p),
    ]


def daemon_window_class(data_dir: Path) -> str:
    """Derive a unique Win32 window class name scoped to ``data_dir``."""
    norm = os.path.normcase(os.path.normpath(str(data_dir.resolve())))
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]
    return f"PKA_Daemon_{digest}"


def daemon_mutex_name(data_dir: Path) -> str:
    norm = os.path.normcase(os.path.normpath(str(data_dir.resolve())))
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]
    return f"Local\\PKA_Mutex_{digest}"


def find_daemon_hwnd(data_dir: Path) -> int:
    """Return the HWND of the running daemon for ``data_dir``, or 0 if not running."""
    if sys.platform != "win32":
        return 0
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    hwnd = user32.FindWindowW(daemon_window_class(data_dir), None)
    return int(hwnd or 0)


def send_daemon_command(
    data_dir: Path,
    command: int,
    payload: dict[str, Any] | None = None,
    expect_reply: bool = True,
) -> tuple[bool, dict[str, Any]]:
    """Send a synchronous ``WM_COPYDATA`` command to the background daemon."""
    if sys.platform != "win32":
        return False, {"error": "Not on Windows"}

    hwnd = find_daemon_hwnd(data_dir)
    if not hwnd:
        return False, {"error": "后台常驻进程未运行"}

    body = dict(payload or {})
    reply_path: Path | None = None
    if expect_reply:
        reply_path = data_dir / f".ipc_reply_{uuid.uuid4().hex[:8]}.json"
        body["_reply_path"] = str(reply_path)

    raw_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
    buf = ctypes.create_string_buffer(raw_bytes)
    cds = COPYDATASTRUCT()
    cds.dwData = command
    cds.cbData = len(raw_bytes)
    cds.lpData = ctypes.cast(buf, ctypes.c_void_p)

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        WPARAM,
        LPARAM,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    user32.SendMessageTimeoutW.restype = LRESULT

    SMTO_ABORTIFHUNG = 0x0002
    res_val = ctypes.c_size_t(0)
    ok = user32.SendMessageTimeoutW(
        hwnd,
        WM_COPYDATA,
        0,
        ctypes.addressof(cds),
        SMTO_ABORTIFHUNG,
        5000,
        ctypes.byref(res_val),
    )

    reply_data: dict[str, Any] = {}
    if reply_path is not None:
        try:
            if reply_path.is_file():
                reply_data = json.loads(reply_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
        finally:
            try:
                reply_path.unlink(missing_ok=True)
            except OSError:
                pass

    if not ok:
        return False, {"error": "与后台常驻进程通信超时"}

    if "ok" in reply_data:
        return bool(reply_data["ok"]), reply_data
    return bool(res_val.value), reply_data
