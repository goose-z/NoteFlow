"""Tests for filename conflicts, invalid codes, retired codes, and empty titles.

Covers required scenarios:
- Scenario 3: Same-name file conflict (never overwrite; auto-suffix (1), (2))
- Scenario 5: Invalid category code (do not move, do not strip prefix, explain reason)
- Scenario 6: Retired category code (do not move, do not strip prefix, explain reason)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pka.core.archiver import archive_vault_root
from pka.core.directory_manager import retire_category
from pka.desktop.notification import format_archive_notification


def test_same_name_collision_creates_numbered_copy_without_overwrite(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    vault, data_dir, cfg = isolated_env
    target_dir = vault / "03 知识资源" / "计算机专业知识"

    existing1 = target_dir / "NFA转DFA算法.md"
    existing1.write_text("ORIGINAL VERSION 1", encoding="utf-8")

    # First conflicting archive -> creates 'NFA转DFA算法 (1).md'
    src1 = vault / "0301 NFA转DFA算法.md"
    src1.write_text("NEW VERSION 2", encoding="utf-8")
    res1 = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    assert len(res1.succeeded) == 1
    assert res1.succeeded[0].renamed_for_conflict is True
    assert res1.succeeded[0].final_name == "NFA转DFA算法 (1).md"
    assert existing1.read_text(encoding="utf-8") == "ORIGINAL VERSION 1"
    assert (target_dir / "NFA转DFA算法 (1).md").read_text(encoding="utf-8") == "NEW VERSION 2"

    # Second conflicting archive -> creates 'NFA转DFA算法 (2).md'
    src2 = vault / "0301 NFA转DFA算法.md"
    src2.write_text("NEW VERSION 3", encoding="utf-8")
    res2 = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    assert len(res2.succeeded) == 1
    assert res2.succeeded[0].final_name == "NFA转DFA算法 (2).md"
    assert existing1.read_text(encoding="utf-8") == "ORIGINAL VERSION 1"
    assert (target_dir / "NFA转DFA算法 (1).md").read_text(encoding="utf-8") == "NEW VERSION 2"
    assert (target_dir / "NFA转DFA算法 (2).md").read_text(encoding="utf-8") == "NEW VERSION 3"


def test_invalid_code_not_moved_and_reported(isolated_env: tuple[Path, Path, dict[str, Any]]) -> None:
    vault, data_dir, cfg = isolated_env
    bad_note = vault / "9999 测试笔记.md"
    bad_note.write_text("# Invalid code test\n", encoding="utf-8")

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    assert len(res.succeeded) == 0
    assert len(res.failed) == 1
    assert res.failed[0].error_code == "INVALID_CODE"
    assert "9999" in res.failed[0].reason
    assert "不存在" in res.failed[0].reason
    # Must stay in root with original filename intact!
    assert bad_note.is_file()

    _title, body, _flag = format_archive_notification(res)
    assert "9999" in body
    assert "不存在" in body


def test_retired_code_not_moved_and_reported(isolated_env: tuple[Path, Path, dict[str, Any]]) -> None:
    vault, data_dir, cfg = isolated_env
    retire_category(cfg, "0102")

    note = vault / "0102 旧分类笔记.md"
    note.write_text("# Retired code\n", encoding="utf-8")

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    assert len(res.succeeded) == 0
    assert len(res.failed) == 1
    assert res.failed[0].error_code == "RETIRED_CODE"
    assert "已停用" in res.failed[0].reason
    assert note.is_file()


def test_empty_title_after_stripping_code_is_safely_skipped(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    vault, data_dir, cfg = isolated_env
    note = vault / "0301 .md"
    note.write_text("empty title", encoding="utf-8")

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    assert len(res.succeeded) == 0
    assert len(res.failed) == 1
    assert res.failed[0].error_code == "EMPTY_TITLE"
    assert note.is_file()
