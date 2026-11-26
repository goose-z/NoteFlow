"""Tests for archive history persistence and safe non-overwriting undo.

Covers required scenario:
- Scenario 12: Undo archive batch (restoring exact original path & name, never overwriting)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pka.core.archiver import archive_vault_root
from pka.core.history import HistoryStore


def test_undo_last_batch_restores_original_paths_and_names(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    vault, data_dir, cfg = isolated_env
    # Pre-seed an existing target to also verify undo works on conflict-renamed files
    existing = vault / "03 知识资源" / "计算机专业知识" / "编译原理.md"
    existing.write_text("KEEP EXISTING", encoding="utf-8")

    n1 = vault / "0301 编译原理.md"
    n2 = vault / "0503 今日复盘.md"
    n1.write_text("NEW COMPILER NOTE", encoding="utf-8")
    n2.write_text("DAILY REVIEW", encoding="utf-8")

    arc_res = archive_vault_root(cfg, data_dir, stability_delay=0.01)
    assert len(arc_res.succeeded) == 2
    assert not n1.exists()
    assert not n2.exists()
    assert (vault / "03 知识资源" / "计算机专业知识" / "编译原理 (1).md").is_file()
    assert (vault / "05 个人思考" / "每日复盘" / "今日复盘.md").is_file()

    # Undo the batch
    store = HistoryStore(data_dir)
    undo_res = store.undo_batch()

    assert len(undo_res.restored) == 2
    assert len(undo_res.failed) == 0
    assert n1.is_file() and n1.read_text(encoding="utf-8") == "NEW COMPILER NOTE"
    assert n2.is_file() and n2.read_text(encoding="utf-8") == "DAILY REVIEW"
    # Existing target remained untouched; moved copies are gone
    assert existing.is_file() and existing.read_text(encoding="utf-8") == "KEEP EXISTING"
    assert not (vault / "03 知识资源" / "计算机专业知识" / "编译原理 (1).md").exists()
    assert not (vault / "05 个人思考" / "每日复盘" / "今日复盘.md").exists()

    # Second undo with nothing left returns clean message
    undo_again = store.undo_batch()
    assert len(undo_again.restored) == 0
    assert "没有可撤销" in undo_again.message


def test_undo_never_overwrites_existing_root_file(isolated_env: tuple[Path, Path, dict[str, Any]]) -> None:
    vault, data_dir, cfg = isolated_env
    src = vault / "0301 网络协议.md"
    src.write_text("ARCHIVED VERSION", encoding="utf-8")

    arc_res = archive_vault_root(cfg, data_dir, stability_delay=0.01)
    assert len(arc_res.succeeded) == 1
    archived_path = Path(arc_res.succeeded[0].target_path)

    # User creates a brand new file with the exact same name in root
    src.write_text("BRAND NEW ROOT FILE", encoding="utf-8")

    store = HistoryStore(data_dir)
    undo_res = store.undo_batch()

    assert len(undo_res.restored) == 0
    assert len(undo_res.failed) == 1
    assert "覆盖" in undo_res.failed[0].reason
    # Both files remain intact!
    assert src.read_text(encoding="utf-8") == "BRAND NEW ROOT FILE"
    assert archived_path.is_file() and archived_path.read_text(encoding="utf-8") == "ARCHIVED VERSION"


def test_undo_handles_manually_deleted_target_gracefully(isolated_env: tuple[Path, Path, dict[str, Any]]) -> None:
    vault, data_dir, cfg = isolated_env
    src = vault / "0204 英语作文.md"
    src.write_text("ESSAY", encoding="utf-8")

    arc_res = archive_vault_root(cfg, data_dir, stability_delay=0.01)
    archived_path = Path(arc_res.succeeded[0].target_path)
    archived_path.unlink()

    store = HistoryStore(data_dir)
    undo_res = store.undo_batch()

    assert len(undo_res.restored) == 0
    assert len(undo_res.failed) == 1
    assert "不存在" in undo_res.failed[0].reason
