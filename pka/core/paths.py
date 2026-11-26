"""Path resolution and Obsidian vault discovery utilities.

Separates source code, user configuration/history/logs, and the user's vault.
No personal paths are ever hardcoded.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from pka import APP_SLUG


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
