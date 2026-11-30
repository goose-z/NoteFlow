"""Atomic JSON configuration storage with sanitized open-source defaults."""

from __future__ import annotations

import copy
import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from pka.core.paths import atomic_write_text, data_file_lock, get_config_path

CONFIG_VERSION = 1

DEFAULT_HOTKEYS: dict[str, str] = {
    "index": "Ctrl+Alt+K",
    "archive": "Ctrl+Alt+G",
}

DEFAULT_EXCLUDED_TOP_DIRS: list[str] = [
    "99 附件资源",
    "attachments",
    "assets",
    "templates",
    "_attachments",
    "_templates",
]

DEFAULT_OPTIONS: dict[str, Any] = {
    "index_always_on_top": True,
    "copy_trailing_space": True,
    "relative_link_policy": "warn_and_skip",
    "max_history_batches": 50,
}


def create_default_config(vault_path: str = "") -> dict[str, Any]:
    """Return a clean default configuration with no personal paths hardcoded."""
    return {
        "version": CONFIG_VERSION,
        "vault_path": vault_path,
        "hotkeys": copy.deepcopy(DEFAULT_HOTKEYS),
        "excluded_top_dirs": list(DEFAULT_EXCLUDED_TOP_DIRS),
        "options": copy.deepcopy(DEFAULT_OPTIONS),
        "groups": {},
        "categories": {},
        "used_codes": [],
    }


def _normalize_config(data: dict[str, Any]) -> dict[str, Any]:
    cfg = create_default_config()
    if not isinstance(data, dict):
        return cfg

    cfg["version"] = int(data.get("version", CONFIG_VERSION))
    vault = data.get("vault_path", "")
    cfg["vault_path"] = str(vault).strip() if isinstance(vault, str) else ""

    hotkeys = data.get("hotkeys")
    if isinstance(hotkeys, dict):
        for key in ("index", "archive"):
            val = hotkeys.get(key)
            if isinstance(val, str) and val.strip():
                cfg["hotkeys"][key] = val.strip()

    excluded = data.get("excluded_top_dirs")
    if isinstance(excluded, list):
        cfg["excluded_top_dirs"] = [str(item).strip() for item in excluded if str(item).strip()]

    options = data.get("options")
    if isinstance(options, dict):
        for key, default_val in DEFAULT_OPTIONS.items():
            if key in options:
                cfg["options"][key] = options[key]
        if cfg["options"].get("relative_link_policy") not in ("warn_and_skip", "archive_with_warning"):
            cfg["options"]["relative_link_policy"] = "warn_and_skip"
        try:
            cfg["options"]["max_history_batches"] = max(1, int(cfg["options"]["max_history_batches"]))
        except (TypeError, ValueError):
            cfg["options"]["max_history_batches"] = 50

    groups = data.get("groups")
    if isinstance(groups, dict):
        cfg["groups"] = copy.deepcopy(groups)

    categories = data.get("categories")
    if isinstance(categories, dict):
        cfg["categories"] = copy.deepcopy(categories)

    used_codes = set()
    raw_used = data.get("used_codes")
    if isinstance(raw_used, list):
        for code in raw_used:
            if isinstance(code, str) and len(code) == 4 and code.isdigit():
                used_codes.add(code)
    for code in cfg["categories"].keys():
        if isinstance(code, str) and len(code) == 4 and code.isdigit():
            used_codes.add(code)
    cfg["used_codes"] = sorted(used_codes)

    return cfg


def _load_config_unlocked(data_dir: Path) -> dict[str, Any]:
    path = get_config_path(data_dir)
    if not path.is_file():
        return create_default_config()

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return _normalize_config(raw)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = path.with_name(f"config.corrupt_{stamp}.json")
        try:
            shutil.copy2(path, backup)
        except OSError:
            pass
        return create_default_config()


def _save_config_unlocked(config: dict[str, Any], data_dir: Path) -> tuple[Path, dict[str, Any]]:
    data_dir.mkdir(parents=True, exist_ok=True)
    normalized = _normalize_config(config)
    path = get_config_path(data_dir)
    payload = json.dumps(normalized, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, payload)
    return path, normalized


def load_config(data_dir: Path) -> dict[str, Any]:
    """Load config.json from ``data_dir``, or return a clean default config.

    If config.json exists but is corrupted, a timestamped backup is preserved
    so historical category codes are never silently lost.
    """
    with data_file_lock(data_dir, "config"):
        return _load_config_unlocked(data_dir)


def save_config(config: dict[str, Any], data_dir: Path) -> Path:
    """Atomically persist config.json to ``data_dir`` under a cross-process lock."""
    with data_file_lock(data_dir, "config"):
        path, _normalized = _save_config_unlocked(config, data_dir)
        return path


def update_config(data_dir: Path, updater: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """Atomically load, mutate, and save config.json under a single cross-process lock.

    Prevents stale UI snapshots from overwriting concurrent changes made by
    another window or the background daemon (lost updates).
    """
    with data_file_lock(data_dir, "config"):
        cfg = _load_config_unlocked(data_dir)
        updater(cfg)
        _path, normalized = _save_config_unlocked(cfg, data_dir)
        return normalized


def is_vault_configured(config: dict[str, Any]) -> bool:
    """Return True if a valid, existing vault directory is configured."""
    vault = config.get("vault_path", "")
    return bool(vault) and Path(vault).is_dir()
