"""Path resolution and Obsidian vault discovery utilities.

Separates source code, user configuration/history/logs, and the user's vault.
No personal paths are ever hardcoded.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pka import APP_SLUG

_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_KERNEL32_LOCK = threading.Lock()
_KERNEL32: Any = None
_FALLBACK_LOCKS_GUARD = threading.Lock()
_FALLBACK_LOCKS: dict[str, threading.RLock] = {}


def _get_kernel32():
    global _KERNEL32
    if _KERNEL32 is not None:
        return _KERNEL32
    with _KERNEL32_LOCK:
        if _KERNEL32 is None:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            k32.CreateMutexW.restype = wintypes.HANDLE
            k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            k32.WaitForSingleObject.restype = wintypes.DWORD
            k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
            k32.ReleaseMutex.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            _KERNEL32 = k32
    return _KERNEL32


def _lock_mutex_name(data_dir: Path, lock_name: str) -> str:
    norm = os.path.normcase(os.path.normpath(str(data_dir.resolve())))
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]
    safe_name = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in lock_name)
    return f"Local\\PKA_Lock_{safe_name}_{digest}"


@contextmanager
def data_file_lock(data_dir: Path, lock_name: str = "state", timeout_ms: int = 5000) -> Iterator[None]:
    """Cross-process and cross-thread mutual exclusion scoped to ``(data_dir, lock_name)``.

    Uses a Win32 named mutex on Windows (zero lock files, crash-safe via
    ``WAIT_ABANDONED``) and a re-entrant thread lock on non-Windows platforms.
    """
    mutex_name = _lock_mutex_name(data_dir, lock_name)
    if sys.platform == "win32":
        k32 = _get_kernel32()
        handle = k32.CreateMutexW(None, False, mutex_name)
        if not handle:
            raise OSError(f"CreateMutexW failed for {mutex_name} (error {ctypes.get_last_error()})")
        acquired = False
        try:
            wait_res = int(k32.WaitForSingleObject(handle, int(timeout_ms)))
            if wait_res not in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
                raise TimeoutError(f"Timed out waiting for data lock '{lock_name}' after {timeout_ms}ms")
            acquired = True
            yield
        finally:
            if acquired:
                k32.ReleaseMutex(handle)
            k32.CloseHandle(handle)
        return

    with _FALLBACK_LOCKS_GUARD:
        lock = _FALLBACK_LOCKS.setdefault(mutex_name, threading.RLock())
    with lock:
        yield


def atomic_write_text(path: Path, content: str) -> Path:
    """Atomically write UTF-8 text to ``path`` using a unique temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        last_err: OSError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.02 * (attempt + 1))
        if last_err is not None:
            raise last_err
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


@dataclass(frozen=True)
class DiscoveredVault:
    """An Obsidian vault found in Obsidian's local configuration."""

    path: Path
    is_open: bool = False
    timestamp: int = 0


def resolve_data_dir(override: str | Path | None = None) -> Path:
    """Resolve the runtime directory for personal config, history, and logs.

    Priority:
    1. Explicit ``override`` argument (CLI ``--data-dir`` or tests).
    2. ``PKA_DATA_DIR`` environment variable.
    3. Portable mode if ``portable.flag`` exists alongside the frozen executable.
    4. Windows ``%APPDATA%\\PersonalKnowledgeAssistant`` (or ``~/.personal_knowledge_assistant``).
    """
    if override is not None:
        data_dir = Path(override).expanduser().resolve()
    elif os.environ.get("PKA_DATA_DIR"):
        data_dir = Path(os.environ["PKA_DATA_DIR"]).expanduser().resolve()
    elif getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        if (exe_dir / "portable.flag").exists():
            data_dir = exe_dir / "data"
        else:
            appdata = os.environ.get("APPDATA")
            data_dir = (Path(appdata) / APP_SLUG) if appdata else (Path.home() / f".{APP_SLUG}")
    else:
        appdata = os.environ.get("APPDATA")
        data_dir = (Path(appdata) / APP_SLUG) if appdata else (Path.home() / f".{APP_SLUG}")

    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_config_path(data_dir: Path) -> Path:
    return data_dir / "config.json"


def get_history_path(data_dir: Path) -> Path:
    return data_dir / "history.json"


def get_last_run_path(data_dir: Path) -> Path:
    return data_dir / "last_run.json"


def get_logs_dir(data_dir: Path) -> Path:
    logs_dir = data_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    return logs_dir


def get_ipc_reply_path(data_dir: Path) -> Path:
    return data_dir / ".ipc_reply.json"


def discover_obsidian_vaults(obsidian_config_path: Path | None = None) -> list[DiscoveredVault]:
    """Read Obsidian's local ``obsidian.json`` to suggest existing vaults.

    Strictly read-only; returns an empty list if Obsidian is not installed or
    its config cannot be read.
    """
    if obsidian_config_path is None:
        appdata = os.environ.get("APPDATA")
        if not appdata:
            return []
        obsidian_config_path = Path(appdata) / "obsidian" / "obsidian.json"

    if not obsidian_config_path.is_file():
        return []

    try:
        raw = json.loads(obsidian_config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return []

    vaults_map = raw.get("vaults")
    if not isinstance(vaults_map, dict):
        return []

    discovered: list[DiscoveredVault] = []
    seen: set[str] = set()
    for info in vaults_map.values():
        if not isinstance(info, dict):
            continue
        raw_path = info.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        candidate = Path(raw_path)
        norm = os.path.normcase(os.path.normpath(str(candidate)))
        if norm in seen or not candidate.is_dir():
            continue
        seen.add(norm)
        discovered.append(
            DiscoveredVault(
                path=candidate,
                is_open=bool(info.get("open", False)),
                timestamp=int(info.get("ts", 0) or 0),
            )
        )

    discovered.sort(key=lambda v: (not v.is_open, -v.timestamp, str(v.path).lower()))
    return discovered
