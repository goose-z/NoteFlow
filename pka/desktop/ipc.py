"""Lightweight Win32 WM_COPYDATA IPC between on-demand UI windows and the tray daemon.

Zero network sockets, zero polling, synchronous request/reply.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import sys
import time
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Any

from pka.core.paths import atomic_write_text

WM_COPYDATA = 0x004A

_REPLY_ID_RE = re.compile(r"^[0-9a-f]{8,32}$")
_REPLY_FILENAME_RE = re.compile(r"^\.ipc_reply_[0-9a-f]{8,32}\.json$")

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


def resolve_safe_ipc_reply_path(data_dir: Path, payload: dict[str, Any]) -> Path | None:
    """Resolve and strictly validate an IPC reply path confined to ``data_dir``.

    Prevents arbitrary local file overwrites via forged ``WM_COPYDATA`` payloads
    by accepting only a strict hex ``_reply_id`` or a strictly validated filename
    directly inside ``data_dir`` (never following symlinks or parent traversal).
    """
    base_dir = data_dir.resolve()

    reply_id = payload.get("_reply_id")
    if isinstance(reply_id, str):
        if not _REPLY_ID_RE.fullmatch(reply_id):
            return None
        candidate = base_dir / f".ipc_reply_{reply_id}.json"
        if candidate.is_symlink() or candidate.parent != base_dir:
            return None
        return candidate

    raw_path = payload.get("_reply_path")
    if isinstance(raw_path, str) and raw_path and "\x00" not in raw_path:
        raw_p = Path(raw_path)
        if raw_p.is_symlink():
            return None
        try:
            resolved = raw_p.resolve(strict=False)
        except OSError:
            return None
        if resolved.parent != base_dir:
            return None
        if not _REPLY_FILENAME_RE.fullmatch(resolved.name):
            return None
        if resolved.is_symlink():
            return None
        return resolved

    return None


def write_ipc_reply(data_dir: Path, payload: dict[str, Any], reply: dict[str, Any]) -> bool:
    """Safely persist a validated IPC reply JSON inside ``data_dir``."""
    target = resolve_safe_ipc_reply_path(data_dir, payload)
    if target is None:
        return False
    try:
        if target.is_symlink():
            return False
        atomic_write_text(target, json.dumps(reply, ensure_ascii=False))
        return True
    except OSError:
        return False


def cleanup_stale_ipc_replies(data_dir: Path, max_age_seconds: float = 60.0) -> int:
    """Remove orphaned ``.ipc_reply_*.json`` files older than ``max_age_seconds``."""
    if not data_dir.is_dir():
        return 0
    now = time.time()
    removed = 0
    try:
        for entry in os.scandir(data_dir):
            if not _REPLY_FILENAME_RE.fullmatch(entry.name):
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
                if (now - st.st_mtime) >= max_age_seconds:
                    os.unlink(entry.path)
                    removed += 1
            except OSError:
                pass
    except OSError:
        pass
    return removed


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
        reply_id = uuid.uuid4().hex[:16]
        reply_path = data_dir.resolve() / f".ipc_reply_{reply_id}.json"
        body["_reply_id"] = reply_id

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
