"""Comprehensive tests for Plan C (reference state-change safety), B2 (batch wikilinks),
three-state existence resolution, implicit .md rules, parser fixes, and pinned target consistency.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

import pytest

import pka.core.archiver as archiver_mod
from pka.core.archiver import archive_vault_root, inspect_markdown_links


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_external_github_markdown_with_dead_links_archives_cleanly(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    """Standalone external Markdown (e.g. copied from GitHub) with already-broken relative
    links and non-path slash text must archive smoothly without altering content."""
    vault, data_dir, cfg = isolated_env
    note = vault / "0301 GitHub项目说明.md"
    content = (
        "# Open Source Project\n\n"
        "![Banner](./images/banner.png)\n"
        "详细文档见 [Architecture](../docs/architecture.md) 与 [Guide](docs/guide.md)。\n"
        "对比数据：[通过率](3/5)、[路线对比](A/B)、[日期](2026/11)。\n"
        '<img src="./assets/missing_logo.svg" alt="logo">\n'
        "引用式：[参考][ref1]\n\n"
        "[ref1]: ./nonexistent/spec.pdf\n"
    )
    note.write_text(content, encoding="utf-8")
    before_hash = _sha256(note)

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    assert len(res.succeeded) == 1
    assert len(res.failed) == 0
    dst = vault / "03 知识资源" / "计算机专业知识" / "GitHub项目说明.md"
    assert dst.is_file()
    assert _sha256(dst) == before_hash
    assert dst.read_text(encoding="utf-8") == content


def test_valid_link_same_entity_allowed_and_different_entity_blocked(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    """EXISTS -> same physical file (samefile) is allowed; EXISTS -> different file is blocked."""
    vault, data_dir, cfg = isolated_env
    target_dir = vault / "03 知识资源" / "计算机专业知识"

    # Case A: Same physical file before and after (verified via real os.path.samefile)
    root_shared = vault / "shared_same.png"
    root_shared.write_bytes(b"\x89PNG same entity")
    note_same = vault / "0301 同实体引用.md"
    note_same.write_text("![同文件](./shared_same.png)\n![经由上级](./03%20知识资源/../shared_same.png)\n", encoding="utf-8")
    assert inspect_markdown_links(note_same, vault, target_dir=vault) == []

    # When target_dir can hold a hard link (non-sandbox NTFS), also verify end-to-end archive move
    hardlink_tested = False
    try:
        os.link(root_shared, target_dir / "shared_same.png")
        hardlink_tested = True
    except OSError:
        note_same.unlink()

    # Case B: Two distinct files with identical name in root and target_dir
    (vault / "same_name.md").write_text("ROOT FILE\n", encoding="utf-8")
    (target_dir / "same_name.md").write_text("TARGET DIFFERENT FILE\n", encoding="utf-8")
    note_diff = vault / "0301 异实体引用.md"
    note_diff.write_text("[同名不同文件](./same_name.md)\n", encoding="utf-8")

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    if hardlink_tested:
        assert [item.original_name for item in res.succeeded] == ["0301 同实体引用.md"]
        assert (target_dir / "同实体引用.md").is_file()
    else:
        assert res.succeeded == []

    assert [item.original_name for item in res.failed] == ["0301 异实体引用.md"]
    assert res.failed[0].error_code == "RELATIVE_LINK_RISK"
    assert "其他文件" in res.failed[0].reason
    assert note_diff.is_file()


def test_missing_before_existing_after_follows_relative_link_policy(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    """Previously missing link that accidentally hits an existing file in target_dir obeys relative_link_policy."""
    vault, data_dir, cfg = isolated_env
    target_dir = vault / "03 知识资源" / "计算机专业知识"
    (target_dir / "README.md").write_text("# Old README in target\n", encoding="utf-8")

    note = vault / "0301 外部文档.md"
    content = "# External\n\n查看 [说明](README.md)\n"
    note.write_text(content, encoding="utf-8")
    before_hash = _sha256(note)

    # Default warn_and_skip blocks accidental binding
    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)
    assert len(res.succeeded) == 0
    assert len(res.failed) == 1
    assert res.failed[0].error_code == "RELATIVE_LINK_RISK"
    assert "意外指向" in res.failed[0].reason
    assert note.is_file()

    # archive_with_warning allows archive and emits clear warning without altering content
    cfg["options"]["relative_link_policy"] = "archive_with_warning"
    res2 = archive_vault_root(cfg, data_dir, stability_delay=0.01)
    assert len(res2.succeeded) == 1
    assert "意外指向" in res2.succeeded[0].warning
    dst = target_dir / "外部文档.md"
    assert dst.is_file()
    assert _sha256(dst) == before_hash


def test_batch_internal_relative_links_and_chain_protect_all_referenced_files(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    """Counterexample fix: if B references A (or C -> B -> A) in the same batch,
    ALL referenced candidates stay safely in root while unrelated notes archive normally."""
    vault, data_dir, cfg = isolated_env
    target_dir = vault / "03 知识资源" / "计算机专业知识"

    note_a = vault / "0301 A.md"
    note_b = vault / "0301 B.md"
    note_c = vault / "0301 C.md"
    note_unrelated = vault / "0301 无关笔记.md"

    note_a.write_text("# A (no outgoing links)\n", encoding="utf-8")
    note_b.write_text("# B\n\n参考 [前文](0301%20A.md)\n", encoding="utf-8")
    note_c.write_text("# C\n\n继续看 [中转](./0301%20B.md)\n", encoding="utf-8")
    note_unrelated.write_text("# Unrelated\n", encoding="utf-8")

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    assert [item.original_name for item in res.succeeded] == ["0301 无关笔记.md"]
    assert (target_dir / "无关笔记.md").is_file()

    failed_names = {item.original_name for item in res.failed}
    assert failed_names == {"0301 A.md", "0301 B.md", "0301 C.md"}
    assert note_a.is_file()
    assert note_b.is_file()
    assert note_c.is_file()

    reason_a = next(item.reason for item in res.failed if item.original_name == "0301 A.md")
    assert "0301 B.md" in reason_a


def test_batch_internal_conventional_obsidian_wikilinks_b2_protected(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    """B2: Conventional Obsidian wikilinks targeting another candidate's original coded name
    (plain, .md, alias, heading, embed) protect both files; unrelated vault wikilinks still pass."""
    vault, data_dir, cfg = isolated_env
    target_dir = vault / "03 知识资源" / "计算机专业知识"

    note_a = vault / "0301 A.md"
    note_a.write_text("# Target A\n", encoding="utf-8")

    note_b = vault / "0301 B.md"
    note_b.write_text(
        "# Referencer B\n\n"
        "- [[0301 A]]\n"
        "- [[0301 A.md]]\n"
        "- [[0301 A|前文]]\n"
        "- [[0301 A#章节]]\n"
        "- ![[0301 A]]\n",
        encoding="utf-8",
    )

    note_ok = vault / "0301 常规双链安全.md"
    note_ok.write_text("关联已有笔记：[[00 知识库首页]] 与 [[00 分类索引|索引]]\n", encoding="utf-8")

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    assert [item.original_name for item in res.succeeded] == ["0301 常规双链安全.md"]
    assert (target_dir / "常规双链安全.md").is_file()
    assert {item.original_name for item in res.failed} == {"0301 A.md", "0301 B.md"}
    assert note_a.is_file()
    assert note_b.is_file()


def test_planned_targets_self_binding_mover_collision_and_stayer_dead_link(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    """Verify planned_targets catches:
    1. Previously missing link accidentally binding to file itself after code stripping.
    2. Mover's dead link hitting another mover's planned destination in the same batch.
    3. Staying candidate's dead link at root hitting a mover's planned destination.
    """
    vault, data_dir, cfg = isolated_env
    target_dir = vault / "03 知识资源" / "计算机专业知识"

    # 1. Self-binding: '0301 自引用.md' links to '自引用.md' (missing in root -> itself in target_dir)
    self_note = vault / "0301 自引用.md"
    self_note.write_text("链接到 [自己](自引用.md)\n", encoding="utf-8")

    # 2. Batch mover -> mover planned target
    mover_x = vault / "0301 笔记X.md"
    mover_x.write_text("# X\n", encoding="utf-8")
    mover_y = vault / "0301 笔记Y.md"
    mover_y.write_text("死链 [见X](笔记X.md)\n", encoding="utf-8")

    # 3. Stayer (blocked by valid root link) also has dead link pointing into target_dir/新归档.md
    stayer = vault / "0301 留守笔记.md"
    stayer.write_text(
        "有效引用 [说明](00%20使用说明.md)\n"
        "原失效引用 [未来目标](03%20知识资源/计算机专业知识/新归档.md)\n",
        encoding="utf-8",
    )
    mover_z = vault / "0301 新归档.md"
    mover_z.write_text("# Z\n", encoding="utf-8")

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    # mover_x succeeds; self_note, mover_y, stayer, and mover_z are all safely blocked!
    assert [item.original_name for item in res.succeeded] == ["0301 笔记X.md"]
    assert (target_dir / "笔记X.md").is_file()

    failed_by_name = {item.original_name: item for item in res.failed}
    assert set(failed_by_name.keys()) == {
        "0301 自引用.md",
        "0301 笔记Y.md",
        "0301 留守笔记.md",
        "0301 新归档.md",
    }
    assert "自身" in failed_by_name["0301 自引用.md"].reason
    assert "意外指向" in failed_by_name["0301 笔记Y.md"].reason
    assert "留守笔记.md" in failed_by_name["0301 新归档.md"].reason
    assert self_note.is_file() and mover_y.is_file() and stayer.is_file() and mover_z.is_file()


def test_pinned_planned_target_consistency_on_same_batch_collision_and_partial_failure(
    isolated_env: tuple[Path, Path, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same-batch collisions get distinct reserved destinations; if an earlier move fails,
    later files still move to their verified pinned destination rather than silently shifting."""
    vault, data_dir, cfg = isolated_env
    target_dir = vault / "03 知识资源" / "计算机专业知识"

    # Two distinct root files whose cleaned name is identical: '撞名.md'
    # Sorted order: '0301  撞名.md' (two spaces) comes before '0301 撞名.md' (one space)
    first_src = vault / "0301  撞名.md"
    second_src = vault / "0301 撞名.md"
    first_src.write_text("FIRST CONTENT\n", encoding="utf-8")
    second_src.write_text("SECOND CONTENT\n", encoding="utf-8")

    real_move = archiver_mod.safe_move_no_overwrite

    def flaky_move(src: Path, dst: Path) -> None:
        if src.name == "0301  撞名.md":
            raise PermissionError("Simulated sudden lock on first file")
        real_move(src, dst)

    monkeypatch.setattr(archiver_mod, "safe_move_no_overwrite", flaky_move)

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    assert [item.original_name for item in res.failed] == ["0301  撞名.md"]
    assert res.failed[0].error_code == "MOVE_ERROR"
    assert first_src.is_file()

    # Second file moves to its pinned verified target '撞名 (1).md', NOT stealing unverified '撞名.md'
    assert [item.original_name for item in res.succeeded] == ["0301 撞名.md"]
    assert res.succeeded[0].final_name == "撞名 (1).md"
    assert (target_dir / "撞名 (1).md").read_text(encoding="utf-8") == "SECOND CONTENT\n"
    assert not (target_dir / "撞名.md").exists()


def test_concurrent_external_collision_reverification_blocks_unexpected_binding(
    isolated_env: tuple[Path, Path, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If an external file appears at pinned_dst before move, forcing rename to '笔记 (1).md',
    and another note has a missing link pointing to '笔记 (1).md', re-verification catches it."""
    vault, data_dir, cfg = isolated_env
    target_dir = vault / "03 知识资源" / "计算机专业知识"

    mover = vault / "0301 笔记.md"
    mover.write_text("# Note\n", encoding="utf-8")
    watcher = vault / "0301 观察者.md"
    watcher.write_text("[未来冲突](笔记%20(1).md)\n", encoding="utf-8")

    real_move = archiver_mod.safe_move_no_overwrite
    injected = {"done": False}

    def racing_move(src: Path, dst: Path) -> None:
        if src.name == "0301 笔记.md" and dst.name == "笔记.md" and not injected["done"]:
            injected["done"] = True
            # Simulate another process creating '笔记.md' right after Step 2c planning
            dst.write_text("EXTERNAL CONCURRENT FILE\n", encoding="utf-8")
        real_move(src, dst)

    monkeypatch.setattr(archiver_mod, "safe_move_no_overwrite", racing_move)

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    # '0301 笔记.md' would have renamed to '笔记 (1).md', triggering watcher's dead link -> safely aborted!
    failed_names = {item.original_name: item for item in res.failed}
    assert "0301 笔记.md" in failed_names
    assert failed_names["0301 笔记.md"].error_code == "RELATIVE_LINK_RISK"
    assert "并发重名" in failed_names["0301 笔记.md"].reason
    assert mover.is_file()
    assert (target_dir / "笔记.md").read_text(encoding="utf-8") == "EXTERNAL CONCURRENT FILE\n"


def test_parser_handles_empty_fence_parens_html_ref_and_ignores_comments_yaml_inline(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    """Verify parser fixes: empty fenced code block no longer swallows body, parens in path
    not truncated, HTML <img>/<a> & ref-style links detected, YAML/HTML comments/double-backticks ignored."""
    vault, data_dir, cfg = isolated_env
    (vault / "99 附件资源" / "图片" / "screen (1).png").write_bytes(b"\x89PNG")
    (vault / "99 附件资源" / "图片" / "arch.png").write_bytes(b"\x89PNG")

    # 1. Empty code block followed by real relative link + parens + HTML + ref-style
    risky_note = vault / "0301 解析边界测试.md"
    risky_note.write_text(
        "```\n"
        "```\n"
        "空代码块之后的链接：![截图](99 附件资源/图片/screen (1).png)\n"
        '<img src="./99 附件资源/图片/arch.png">\n'
        '<a href="00%20使用说明.md">说明</a>\n'
        "引用式：[首页][r1]\n\n"
        "[r1]: ./00%20知识库首页.md\n"
        "```\n"
        "代码块内的假链接：[假](./00 使用说明.md)\n"
        "```\n",
        encoding="utf-8",
    )

    # 2. Safe note containing links ONLY inside YAML frontmatter, HTML comments, double-backticks, footnotes
    safe_note = vault / "0301 忽略区域测试.md"
    safe_content = (
        "---\n"
        "title: 测试\n"
        "ref: '[frontmatter](./00 使用说明.md)'\n"
        "---\n\n"
        "<!-- HTML 注释中的链接：[comment](./00 使用说明.md) <img src='./99 附件资源/图片/arch.png'> -->\n"
        "双反引号代码：``[inline with `tick`](./00 使用说明.md)``\n"
        "脚注示例[^1]\n\n"
        "[^1]: 00 使用说明.md\n"
    )
    safe_note.write_text(safe_content, encoding="utf-8")

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    assert [item.original_name for item in res.succeeded] == ["0301 忽略区域测试.md"]
    assert [item.original_name for item in res.failed] == ["0301 解析边界测试.md"]
    reason = res.failed[0].reason
    assert "screen (1).png" in reason

    # Direct inspect check verifies all 4 distinct real links were extracted
    found = inspect_markdown_links(risky_note, vault, target_dir=vault / "03 知识资源" / "计算机专业知识")
    joined = " | ".join(found)
    assert "screen (1).png" in joined
    assert "arch.png" in joined
    assert "00 使用说明.md" in joined
    assert "00 知识库首页.md" in joined


def test_gbk_decoding_and_unknown_errors_force_skip_even_with_archive_with_warning(
    isolated_env: tuple[Path, Path, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GBK Chinese paths are properly decoded; undecodable binary files and stat PermissionError
    (UNKNOWN) are ALWAYS skipped even when relative_link_policy is 'archive_with_warning'."""
    vault, data_dir, cfg = isolated_env

    # 1. GBK-encoded Markdown with real Chinese relative link
    gbk_note = vault / "0301 GBK编码笔记.md"
    gbk_bytes = "# GBK 测试\n\n查看 [说明](./00 使用说明.md)\n".encode("gb18030")
    gbk_note.write_bytes(gbk_bytes)

    res_gbk = archive_vault_root(cfg, data_dir, stability_delay=0.01)
    assert len(res_gbk.succeeded) == 0
    assert len(res_gbk.failed) == 1
    assert res_gbk.failed[0].error_code == "RELATIVE_LINK_RISK"
    assert "00 使用说明.md" in res_gbk.failed[0].reason
    gbk_note.unlink()

    # 2. Switch to archive_with_warning: UNKNOWN (undecodable / PermissionError) MUST STILL SKIP!
    cfg["options"]["relative_link_policy"] = "archive_with_warning"

    bad_bin = vault / "0301 损坏二进制伪装.md"
    bad_bin.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe")

    perm_note = vault / "0301 权限异常链接.md"
    perm_note.write_text("查看 [受限文件](./restricted_target.md)\n", encoding="utf-8")

    real_stat = archiver_mod.os.stat

    def mock_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        if "restricted_target.md" in str(path):
            raise PermissionError(13, "Permission denied", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(archiver_mod.os, "stat", mock_stat)

    res_unknown = archive_vault_root(cfg, data_dir, stability_delay=0.01)
    assert len(res_unknown.succeeded) == 0
    failed_by_name = {item.original_name: item for item in res_unknown.failed}
    assert set(failed_by_name.keys()) == {"0301 损坏二进制伪装.md", "0301 权限异常链接.md"}
    assert failed_by_name["0301 损坏二进制伪装.md"].error_code == "LINK_CHECK_ERROR"
    assert failed_by_name["0301 权限异常链接.md"].error_code == "LINK_CHECK_ERROR"
    assert bad_bin.is_file()
    assert perm_note.is_file()


def test_obsidian_implicit_md_suffix_priority_and_boundaries(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    """Verify Obsidian implicit .md resolution rules:
    - Regular Markdown links resolve '00 使用说明' -> '00 使用说明.md' and 'v1.0 发布说明' -> 'v1.0 发布说明.md'.
    - Image embeds ![alt](00 使用说明) and trailing-slash dirs do NOT append .md.
    - Exact path takes priority over implicit .md when both exist.
    """
    vault, data_dir, cfg = isolated_env
    target_dir = vault / "03 知识资源" / "计算机专业知识"

    (vault / "v1.0 发布说明.md").write_text("# v1.0\n", encoding="utf-8")

    # 1. Implicit .md link to '00 使用说明' -> hits '00 使用说明.md' -> blocked
    note_implicit = vault / "0301 省略后缀链接.md"
    note_implicit.write_text("见 [说明](00%20使用说明) 和 [版本](v1.0%20发布说明)\n", encoding="utf-8")

    # 2. Image embed '![图](00 使用说明)' & dir link '[目录](00 使用说明/)' must NOT append .md -> allowed
    note_boundaries = vault / "0301 不补后缀边界.md"
    note_boundaries.write_text(
        "![图](00%20使用说明)\n"
        "[目录](00%20使用说明/)\n"
        '<a href="00%20使用说明">html链接不隐式补md</a>\n',
        encoding="utf-8",
    )

    # 3. Exact match priority: both 'exact_item' and 'exact_item.md' exist in root.
    #    Priority 1 MUST resolve 'exact_item' to the exact path (not 'exact_item.md').
    exact_root = vault / "exact_item"
    exact_root.write_text("EXACT FILE", encoding="utf-8")
    (vault / "exact_item.md").write_text("MD FILE", encoding="utf-8")

    resolved_exact = archiver_mod._resolve_local_target(vault, "exact_item", allow_implicit_md=True)
    assert resolved_exact.state == "EXISTS"
    assert resolved_exact.path == exact_root

    # Also verify a directory named 'dir_with_md.md' is NOT matched as implicit .md file
    (vault / "dir_only.md").mkdir()
    resolved_dir_md = archiver_mod._resolve_local_target(vault, "dir_only", allow_implicit_md=True)
    assert resolved_dir_md.state == "MISSING"

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    succeeded_names = {item.original_name for item in res.succeeded}
    failed_names = {item.original_name: item for item in res.failed}
    assert succeeded_names == {"0301 不补后缀边界.md"}
    assert set(failed_names.keys()) == {"0301 省略后缀链接.md"}
    assert "00 使用说明" in failed_names["0301 省略后缀链接.md"].reason
    assert "v1.0 发布说明" in failed_names["0301 省略后缀链接.md"].reason
