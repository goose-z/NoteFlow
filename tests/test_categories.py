"""Tests for dynamic directory adaptation and permanent 4-digit category codes.

Covers required scenarios:
- Scenario 7: Add new category (subcategory & new top-level category, plus non-numbered generic vault)
- Scenario 8: Delete category (retire code permanently, never reuse, never move notes)
- Scenario 9: Rename category (no silent guessing; explicit user confirmation to keep or retire)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pka.core.archiver import archive_vault_root
from pka.core.config_store import create_default_config
from pka.core.directory_manager import (
    apply_parent_rename_decision,
    apply_subcategory_rename_decision,
    get_category_tree,
    sync_directories,
)


def test_add_new_subcategory_and_new_top_group(isolated_env: tuple[Path, Path, dict[str, Any]]) -> None:
    vault, _data_dir, cfg = isolated_env

    # Add a new subcategory under existing '03 知识资源' (already has 0301..0305)
    (vault / "03 知识资源" / "人工智能基础").mkdir()
    # Add a brand new top-level folder with 2 subcategories (generic non-numbered name too!)
    (vault / "读书与书评" / "技术书籍").mkdir(parents=True)
    (vault / "读书与书评" / "经管书籍").mkdir(parents=True)

    report = sync_directories(cfg)

    assert not report.has_pending_confirmations
    assert len(report.added) == 3
    added_map = {(c.parent_dir, c.sub_dir): c.code for c in report.added}
    assert added_map[("03 知识资源", "人工智能基础")] == "0306"
    # New non-numbered top-level folder gets next unused 2-digit prefix '06'
    assert added_map[("读书与书评", "技术书籍")].startswith("06")
    assert added_map[("读书与书评", "经管书籍")].startswith("06")
    assert added_map[("读书与书评", "技术书籍")] != added_map[("读书与书评", "经管书籍")]

    # Search works by code and name
    tree_code = get_category_tree(cfg, query="0306")
    assert len(tree_code) == 1
    assert tree_code[0]["items"][0]["sub_dir"] == "人工智能基础"


def test_delete_subcategory_retires_code_and_never_reuses(isolated_env: tuple[Path, Path, dict[str, Any]]) -> None:
    vault, _data_dir, cfg = isolated_env
    # Put an existing note inside an unaffected folder to prove it is never touched
    untouched = vault / "01 当前项目" / "实习求职" / "面试记录.md"
    untouched.write_text("# 面试\n", encoding="utf-8")

    # Delete '01 当前项目/六级备考' (0102)
    (vault / "01 当前项目" / "六级备考").rmdir()

    report1 = sync_directories(cfg)
    assert not report1.has_pending_confirmations
    assert len(report1.retired) == 1
    assert report1.retired[0].code == "0102"
    assert cfg["categories"]["0102"]["status"] == "retired"
    assert "0102" in cfg["used_codes"]
    assert untouched.is_file()

    # Now add a new folder (even with the exact same name!) -> MUST NOT reuse 0102!
    (vault / "01 当前项目" / "六级备考").mkdir()
    report2 = sync_directories(cfg)
    assert len(report2.added) == 1
    new_code = report2.added[0].code
    assert new_code == "0104"
    assert new_code != "0102"
    assert cfg["categories"]["0102"]["status"] == "retired"
    assert cfg["categories"][new_code]["status"] == "active"


def test_rename_category_requires_confirmation_and_preserves_code_or_retires(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    vault, data_dir, cfg = isolated_env
    # Place an existing note inside '六级备考' before renaming folder
    existing_note = vault / "01 当前项目" / "六级备考" / "词汇表.md"
    existing_note.write_text("# 词汇\n", encoding="utf-8")

    # Rename '六级备考' -> '英语六级冲刺'
    (vault / "01 当前项目" / "六级备考").rename(vault / "01 当前项目" / "英语六级冲刺")

    report = sync_directories(cfg)
    # Must NOT guess silently!
    assert report.has_pending_confirmations
    assert len(report.pending_renames) == 1
    cand = report.pending_renames[0]
    assert cand.parent_dir == "01 当前项目"
    assert cand.missing_categories == [("0102", "六级备考")]
    assert cand.new_dirs == ["英语六级冲刺"]

    # Even BEFORE user confirms rename, unaffected categories (e.g. 0301) MUST still archive!
    unaffected_note = vault / "0301 算法测试.md"
    unaffected_note.write_text("# Algo\n", encoding="utf-8")
    arc_res = archive_vault_root(cfg, data_dir, stability_delay=0.01)
    assert len(arc_res.succeeded) == 1
    assert (vault / "03 知识资源" / "计算机专业知识" / "算法测试.md").is_file()

    # Option A: User confirms keeping old code 0102
    apply_subcategory_rename_decision(
        cfg,
        parent_dir="01 当前项目",
        keep_mappings={"0102": "英语六级冲刺"},
        retire_codes=[],
        allocate_new_dirs=[],
    )
    assert cfg["categories"]["0102"]["status"] == "active"
    assert cfg["categories"]["0102"]["sub_dir"] == "英语六级冲刺"
    assert (vault / "01 当前项目" / "英语六级冲刺" / "词汇表.md").is_file()

    # Now test Option B: rename '实习求职' (0103) -> '春招投递', user chooses retire + allocate new
    (vault / "01 当前项目" / "实习求职").rename(vault / "01 当前项目" / "春招投递")
    report2 = sync_directories(cfg)
    assert report2.has_pending_confirmations
    apply_subcategory_rename_decision(
        cfg,
        parent_dir="01 当前项目",
        keep_mappings={},
        retire_codes=["0103"],
        allocate_new_dirs=["春招投递"],
    )
    assert cfg["categories"]["0103"]["status"] == "retired"
    assert cfg["categories"]["0104"]["sub_dir"] == "春招投递"
    assert cfg["categories"]["0104"]["status"] == "active"


def test_top_level_parent_rename_preserves_codes_on_confirmation(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    vault, _data_dir, cfg = isolated_env
    (vault / "05 个人思考").rename(vault / "05 复盘与思考")

    report = sync_directories(cfg)
    assert len(report.pending_parent_renames) == 1
    pr = report.pending_parent_renames[0]
    assert ("05 个人思考", "05 复盘与思考") in pr.suggested_pairs

    apply_parent_rename_decision(
        cfg,
        keep_parent_mappings={"05 个人思考": "05 复盘与思考"},
        retire_parents=[],
        allocate_new_parents=[],
        vault_path=vault,
    )
    assert cfg["categories"]["0503"]["parent_dir"] == "05 复盘与思考"
    assert cfg["categories"]["0503"]["sub_dir"] == "每日复盘"
    assert cfg["categories"]["0503"]["status"] == "active"


def test_generic_open_source_vault_without_chinese_or_5_groups(tmp_path: Path) -> None:
    """Verify full open-source generality for any arbitrary Obsidian vault structure."""
    vault = tmp_path / "custom_user_vault"
    (vault / "Work" / "Backend").mkdir(parents=True)
    (vault / "Work" / "Frontend").mkdir(parents=True)
    (vault / "Life" / "Fitness").mkdir(parents=True)
    (vault / "attachments" / "img").mkdir(parents=True)
    (vault / ".obsidian").mkdir(parents=True)

    cfg = create_default_config(vault_path=str(vault))
    report = sync_directories(cfg)

    assert not report.has_pending_confirmations
    assert len(report.added) == 3
    # 'attachments' and '.obsidian' excluded by default
    parents = {c["parent_dir"] for c in cfg["categories"].values()}
    assert parents == {"Life", "Work"}
    assert all(len(code) == 4 and code.isdigit() for code in cfg["categories"].keys())
