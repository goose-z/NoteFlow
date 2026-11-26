"""Dynamic vault directory scanning and permanent 4-digit category code management.

Rules enforced:
- Category codes are never hardcoded in source; they live in user config.json.
- New subcategories receive the next unused 4-digit code.
- Deleted subcategories have their codes permanently retired (never reused).
- Ambiguous folder changes (possible renames) are NEVER guessed silently; they
  are surfaced as structured candidates for explicit user confirmation.
- Existing notes are NEVER moved when directory structure changes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

_PREFIX_RE = re.compile(r"^(\d{2})(?:\s+|[-_.]+|(?=\D))(.*)$")
_NATURAL_SPLIT_RE = re.compile(r"(\d+)")


@dataclass(frozen=True)
class CategoryChange:
    code: str
    parent_dir: str
    sub_dir: str


@dataclass(frozen=True)
class RenameCandidate:
    """Ambiguous directory change within one parent folder (possible rename)."""

    parent_dir: str
    missing_categories: list[tuple[str, str]]  # [(code, old_sub_dir), ...]
    new_dirs: list[str]


@dataclass(frozen=True)
class ParentRenameCandidate:
    """Ambiguous top-level folder change (possible top-level rename)."""

    missing_parents: list[str]
    new_parents: list[str]
    suggested_pairs: list[tuple[str, str]]  # [(old_parent, new_parent), ...]


@dataclass
class SyncReport:
    added: list[CategoryChange] = field(default_factory=list)
    retired: list[CategoryChange] = field(default_factory=list)
    pending_renames: list[RenameCandidate] = field(default_factory=list)
    pending_parent_renames: list[ParentRenameCandidate] = field(default_factory=list)
    changed: bool = False
    vault_missing: bool = False

    @property
    def has_pending_confirmations(self) -> bool:
        return bool(self.pending_renames or self.pending_parent_renames)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _natural_key(text: str) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok.casefold() for tok in _NATURAL_SPLIT_RE.split(text)]


def extract_display_name(parent_dir: str) -> str:
    """Extract clean display name from a top-level folder like ``03 知识资源``."""
    match = _PREFIX_RE.match(parent_dir.strip())
    if match and match.group(2).strip():
        return match.group(2).strip()
    return parent_dir.strip()


def extract_numeric_prefix(parent_dir: str) -> str | None:
    """Extract leading 2-digit group prefix (01..98) if present."""
    match = _PREFIX_RE.match(parent_dir.strip())
    if match:
        prefix = match.group(1)
        if prefix != "00":
            return prefix
    return None


def is_ignored_dir(name: str, excluded_top_dirs: set[str], is_top_level: bool) -> bool:
    """Check whether a directory should be excluded from category scanning."""
    if not name or name.startswith("."):
        return True
    if is_top_level and name.casefold() in excluded_top_dirs:
        return True
    return False


def list_top_level_dirs(vault_path: Path) -> list[str]:
    """List all non-hidden top-level directories inside ``vault_path``."""
    if not vault_path.is_dir():
        return []
    result: list[str] = []
    try:
        for entry in vault_path.iterdir():
            if entry.is_dir() and not entry.name.startswith("."):
                result.append(entry.name)
    except OSError:
        return []
    result.sort(key=_natural_key)
    return result


def scan_vault_structure(vault_path: Path, excluded_top_dirs: list[str] | set[str]) -> dict[str, list[str]]:
    """Scan top-level category folders and their direct child subcategory folders."""
    if not vault_path.is_dir():
        return {}

    excluded_norm = {item.strip().casefold() for item in excluded_top_dirs if item and item.strip()}
    tree: dict[str, list[str]] = {}

    try:
        top_entries = [
            entry
            for entry in vault_path.iterdir()
            if entry.is_dir() and not is_ignored_dir(entry.name, excluded_norm, is_top_level=True)
        ]
    except OSError:
        return {}

    top_entries.sort(key=lambda e: _natural_key(e.name))

    for parent in top_entries:
        subs: list[str] = []
        try:
            for child in parent.iterdir():
                if child.is_dir() and not is_ignored_dir(child.name, excluded_norm, is_top_level=False):
                    subs.append(child.name)
        except OSError:
            pass
        subs.sort(key=_natural_key)
        tree[parent.name] = subs

    return tree


def _all_used_codes(config: dict[str, Any]) -> set[str]:
    used = {c for c in config.get("used_codes", []) if isinstance(c, str) and len(c) == 4 and c.isdigit()}
    used.update(c for c in config.get("categories", {}).keys() if isinstance(c, str) and len(c) == 4 and c.isdigit())
    return used


def _ensure_group(config: dict[str, Any], parent_dir: str) -> str:
    """Find or create the 2-digit group entry for ``parent_dir`` and return its prefix."""
    groups: dict[str, dict[str, Any]] = config.setdefault("groups", {})

    # Reuse existing group if parent_dir already registered (active or previously active)
    for prefix, info in groups.items():
        if isinstance(info, dict) and info.get("name") == parent_dir:
            info["status"] = "active"
            info["display_name"] = extract_display_name(parent_dir)
            return prefix

    # Allocate a new 2-digit prefix
    used_prefixes = set(groups.keys())
    used_prefixes.update(code[:2] for code in _all_used_codes(config))

    preferred = extract_numeric_prefix(parent_dir)
    if preferred and preferred not in used_prefixes:
        chosen = preferred
    else:
        chosen = None
        for num in range(1, 99):
            cand = f"{num:02d}"
            if cand not in used_prefixes:
                chosen = cand
                break
        if chosen is None:
            for num in range(99, 0, -1):
                cand = f"{num:02d}"
                if cand not in groups:
                    chosen = cand
                    break
        if chosen is None:
            raise RuntimeError("No available 2-digit group prefixes remaining.")

    groups[chosen] = {
        "name": parent_dir,
        "display_name": extract_display_name(parent_dir),
        "next_seq": 1,
        "status": "active",
    }
    return chosen


def allocate_subcategory_code(config: dict[str, Any], parent_dir: str) -> tuple[str, str]:
    """Allocate a permanently unique, never-before-used 4-digit code under ``parent_dir``."""
    group_prefix = _ensure_group(config, parent_dir)
    group = config["groups"][group_prefix]
    used = _all_used_codes(config)

    seq = max(1, int(group.get("next_seq", 1)))
    chosen: str | None = None
    while seq <= 99:
        cand = f"{group_prefix}{seq:02d}"
        if cand not in used:
            chosen = cand
            group["next_seq"] = seq + 1
            break
        seq += 1

    if chosen is None:
        # Fallback if a single group ever exceeds 99 lifetime codes
        for num in range(101, 9900):
            cand = f"{num:04d}"
            if cand not in used:
                chosen = cand
                break

    if chosen is None:
        raise RuntimeError("No available 4-digit category codes remaining.")

    used.add(chosen)
    config["used_codes"] = sorted(used)
    return group_prefix, chosen


def add_category(config: dict[str, Any], parent_dir: str, sub_dir: str, preferred_code: str | None = None) -> CategoryChange:
    """Register a new active subcategory in ``config``."""
    group_prefix = _ensure_group(config, parent_dir)
    used = _all_used_codes(config)

    if preferred_code and len(preferred_code) == 4 and preferred_code.isdigit() and preferred_code not in used:
        code = preferred_code
        used.add(code)
        config["used_codes"] = sorted(used)
        if code.startswith(group_prefix):
            seq_val = int(code[2:])
            config["groups"][group_prefix]["next_seq"] = max(
                int(config["groups"][group_prefix].get("next_seq", 1)),
                seq_val + 1,
            )
    else:
        group_prefix, code = allocate_subcategory_code(config, parent_dir)

    now = _now_iso()
    config.setdefault("categories", {})[code] = {
        "code": code,
        "group_prefix": group_prefix,
        "parent_dir": parent_dir,
        "sub_dir": sub_dir,
        "rel_path": f"{parent_dir}/{sub_dir}",
        "status": "active",
        "created_at": now,
        "updated_at": now,
    }
    return CategoryChange(code=code, parent_dir=parent_dir, sub_dir=sub_dir)


def retire_category(config: dict[str, Any], code: str) -> CategoryChange | None:
    """Permanently retire an existing category code without removing it from used_codes."""
    cat = config.get("categories", {}).get(code)
    if not isinstance(cat, dict) or cat.get("status") == "retired":
        return None
    now = _now_iso()
    cat["status"] = "retired"
    cat["retired_at"] = now
    cat["updated_at"] = now
    used = _all_used_codes(config)
    used.add(code)
    config["used_codes"] = sorted(used)
    return CategoryChange(code=code, parent_dir=cat.get("parent_dir", ""), sub_dir=cat.get("sub_dir", ""))


def rename_category_keep_code(config: dict[str, Any], code: str, new_sub_dir: str, new_parent_dir: str | None = None) -> bool:
    """Update a category's folder name while preserving its original 4-digit code."""
    cat = config.get("categories", {}).get(code)
    if not isinstance(cat, dict):
        return False
    parent = new_parent_dir if new_parent_dir is not None else cat["parent_dir"]
    group_prefix = _ensure_group(config, parent)
    cat["group_prefix"] = group_prefix
    cat["parent_dir"] = parent
    cat["sub_dir"] = new_sub_dir
    cat["rel_path"] = f"{parent}/{new_sub_dir}"
    cat["status"] = "active"
    cat.pop("retired_at", None)
    cat["updated_at"] = _now_iso()
    return True


def sync_directories(config: dict[str, Any]) -> SyncReport:
    """Refresh category mapping against the current vault directories on disk.

    - Unambiguous additions -> automatically allocate new unique codes.
    - Unambiguous deletions -> automatically retire old codes (never reused).
    - Ambiguous changes (missing + new in the same parent, or missing + new top-level
      parents) -> NEVER guessed; returned in ``SyncReport.pending_*`` for confirmation.
    """
    report = SyncReport()
    vault_str = config.get("vault_path", "")
    vault_path = Path(vault_str) if vault_str else None
    if vault_path is None or not vault_path.is_dir():
        report.vault_missing = True
        return report

    excluded = config.get("excluded_top_dirs", [])
    disk_tree = scan_vault_structure(vault_path, excluded)
    categories: dict[str, dict[str, Any]] = config.setdefault("categories", {})
    groups: dict[str, dict[str, Any]] = config.setdefault("groups", {})

    # Active categories grouped by parent_dir
    active_by_parent: dict[str, dict[str, str]] = {}
    for code, info in categories.items():
        if isinstance(info, dict) and info.get("status") == "active":
            active_by_parent.setdefault(info["parent_dir"], {})[info["sub_dir"]] = code

    disk_parents = set(disk_tree.keys())
    known_active_parents = set(active_by_parent.keys())
    for g in groups.values():
        if isinstance(g, dict) and g.get("status") == "active" and g.get("name"):
            known_active_parents.add(g["name"])

    missing_parents = sorted(known_active_parents - disk_parents, key=_natural_key)
    new_parents = sorted(disk_parents - known_active_parents, key=_natural_key)

    # Check if top-level parent folders had an ambiguous rename (both missing and new parents exist)
    ambiguous_parents: set[str] = set()
    if missing_parents and new_parents:
        suggested: list[tuple[str, str]] = []
        used_new: set[str] = set()
        for old_p in missing_parents:
            old_subs = set(active_by_parent.get(old_p, {}).keys())
            best_match: str | None = None
            best_score = 0
            for new_p in new_parents:
                if new_p in used_new:
                    continue
                new_subs = set(disk_tree.get(new_p, []))
                overlap = len(old_subs & new_subs)
                if overlap > best_score:
                    best_score = overlap
                    best_match = new_p
            if best_match is None and len(missing_parents) == 1 and len(new_parents) == 1:
                best_match = new_parents[0]
            if best_match is not None:
                suggested.append((old_p, best_match))
                used_new.add(best_match)

        report.pending_parent_renames.append(
            ParentRenameCandidate(
                missing_parents=missing_parents,
                new_parents=new_parents,
                suggested_pairs=suggested,
            )
        )
        ambiguous_parents.update(missing_parents)
        ambiguous_parents.update(new_parents)
    elif missing_parents and not new_parents:
        # Unambiguous top-level deletion -> retire all categories under missing_parents
        for old_p in missing_parents:
            for sub_name, code in sorted(active_by_parent.get(old_p, {}).items(), key=lambda kv: kv[1]):
                retired = retire_category(config, code)
                if retired:
                    report.retired.append(retired)
                    report.changed = True
            for g in groups.values():
                if isinstance(g, dict) and g.get("name") == old_p:
                    g["status"] = "retired"
                    report.changed = True

    # Process every disk parent that is not held back by an ambiguous top-level rename
    for parent_dir, disk_subs in disk_tree.items():
        if parent_dir in ambiguous_parents:
            continue

        _ensure_group(config, parent_dir)
        active_subs = active_by_parent.get(parent_dir, {})
        disk_sub_set = set(disk_subs)
        active_sub_set = set(active_subs.keys())

        missing_subs = sorted(
            [(active_subs[s], s) for s in (active_sub_set - disk_sub_set)],
            key=lambda item: item[0],
        )
        new_subs = [s for s in disk_subs if s not in active_sub_set]

        if new_subs and not missing_subs:
            # Unambiguous addition
            for sub in new_subs:
                added = add_category(config, parent_dir, sub)
                report.added.append(added)
                report.changed = True
        elif missing_subs and not new_subs:
            # Unambiguous deletion
            for code, _old_sub in missing_subs:
                retired = retire_category(config, code)
                if retired:
                    report.retired.append(retired)
                    report.changed = True
        elif missing_subs and new_subs:
            # Ambiguous: could be rename(s), or delete + add -> ask user explicitly!
            report.pending_renames.append(
                RenameCandidate(
                    parent_dir=parent_dir,
                    missing_categories=missing_subs,
                    new_dirs=new_subs,
                )
            )

    return report


def apply_subcategory_rename_decision(
    config: dict[str, Any],
    parent_dir: str,
    keep_mappings: dict[str, str],
    retire_codes: list[str],
    allocate_new_dirs: list[str],
) -> SyncReport:
    """Apply explicit user decisions for ambiguous subcategory changes."""
    report = SyncReport()
    for code, new_sub in keep_mappings.items():
        if rename_category_keep_code(config, code, new_sub, new_parent_dir=parent_dir):
            report.changed = True

    for code in retire_codes:
        retired = retire_category(config, code)
        if retired:
            report.retired.append(retired)
            report.changed = True

    for new_sub in allocate_new_dirs:
        added = add_category(config, parent_dir, new_sub)
        report.added.append(added)
        report.changed = True

    return report


def apply_parent_rename_decision(
    config: dict[str, Any],
    keep_parent_mappings: dict[str, str],
    retire_parents: list[str],
    allocate_new_parents: list[str],
    vault_path: Path,
) -> SyncReport:
    """Apply explicit user decisions for ambiguous top-level folder changes."""
    report = SyncReport()
    groups = config.setdefault("groups", {})
    categories = config.setdefault("categories", {})
    disk_tree = scan_vault_structure(vault_path, config.get("excluded_top_dirs", []))

    for old_parent, new_parent in keep_parent_mappings.items():
        # Update group entry in place to preserve prefix
        for g in groups.values():
            if isinstance(g, dict) and g.get("name") == old_parent:
                g["name"] = new_parent
                g["display_name"] = extract_display_name(new_parent)
                g["status"] = "active"
                report.changed = True
                break
        # Update every active category under old_parent
        for code, cat in categories.items():
            if isinstance(cat, dict) and cat.get("status") == "active" and cat.get("parent_dir") == old_parent:
                cat["parent_dir"] = new_parent
                cat["rel_path"] = f"{new_parent}/{cat['sub_dir']}"
                cat["updated_at"] = _now_iso()
                report.changed = True

    for old_parent in retire_parents:
        for code, cat in list(categories.items()):
            if isinstance(cat, dict) and cat.get("status") == "active" and cat.get("parent_dir") == old_parent:
                retired = retire_category(config, code)
                if retired:
                    report.retired.append(retired)
                    report.changed = True
        for g in groups.values():
            if isinstance(g, dict) and g.get("name") == old_parent:
                g["status"] = "retired"
                report.changed = True

    for new_parent in allocate_new_parents:
        _ensure_group(config, new_parent)
        for sub in disk_tree.get(new_parent, []):
            added = add_category(config, new_parent, sub)
            report.added.append(added)
            report.changed = True

    return report


def get_category_tree(config: dict[str, Any], query: str = "") -> list[dict[str, Any]]:
    """Return active top-level categories and their subcategories for UI display.

    Supports filtering by 4-digit code, group prefix, parent name, or subcategory name.
    """
    q = query.strip().casefold()
    categories = config.get("categories", {})
    groups = config.get("groups", {})

    grouped: dict[str, list[dict[str, Any]]] = {}
    group_meta: dict[str, dict[str, Any]] = {}

    for prefix, g in groups.items():
        if isinstance(g, dict) and g.get("status", "active") == "active":
            group_meta[g.get("name", prefix)] = {
                "prefix": prefix,
                "parent_dir": g.get("name", prefix),
                "display_name": g.get("display_name") or extract_display_name(g.get("name", prefix)),
            }

    for code, info in categories.items():
        if not isinstance(info, dict) or info.get("status") != "active":
            continue
        parent_dir = info["parent_dir"]
        if parent_dir not in group_meta:
            group_meta[parent_dir] = {
                "prefix": info.get("group_prefix", code[:2]),
                "parent_dir": parent_dir,
                "display_name": extract_display_name(parent_dir),
            }
        grouped.setdefault(parent_dir, []).append(info)

    result: list[dict[str, Any]] = []
    sorted_parents = sorted(
        group_meta.values(),
        key=lambda item: (_natural_key(item["prefix"]), _natural_key(item["parent_dir"])),
    )

    for meta in sorted_parents:
        parent_dir = meta["parent_dir"]
        items = sorted(grouped.get(parent_dir, []), key=lambda c: c["code"])
        parent_matches = bool(
            not q
            or q in parent_dir.casefold()
            or q in meta["display_name"].casefold()
            or q in meta["prefix"].casefold()
        )

        if q and not parent_matches:
            items = [
                item
                for item in items
                if q in item["code"].casefold() or q in item["sub_dir"].casefold()
            ]
            if not items:
                continue
        elif q and parent_matches:
            # Show all children if user searched the parent group name
            pass

        result.append(
            {
                "prefix": meta["prefix"],
                "parent_dir": parent_dir,
                "display_name": meta["display_name"],
                "items": items,
            }
        )

    return result
