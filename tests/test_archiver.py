"""Tests for normal single-file archiving, batch archiving, and ignored files.

Covers required scenarios:
- Scenario 1: Normal coded file archive
- Scenario 2: Multiple files batch archive & summary notification
- Scenario 4: Uncoded / non-.md / subdirectory files untouched
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from pka.core.archiver import archive_vault_root, parse_note_filename
from pka.desktop.notification import format_archive_notification


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_single_normal_archive(isolated_env: tuple[Path, Path, dict[str, Any]]) -> None:
    vault, data_dir, cfg = isolated_env
    note = vault / "0301 NFA转DFA算法.md"
    content = "# NFA转DFA算法\n\n子集构造法核心步骤：\n1. 求 ε-closure\n2. 构造状态转移表\n"
    note.write_text(content, encoding="utf-8")
    before_hash = _sha256(note)

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    assert len(res.succeeded) == 1
    assert len(res.failed) == 0
    assert not note.exists()

    expected = vault / "03 知识资源" / "计算机专业知识" / "NFA转DFA算法.md"
    assert expected.is_file()
    assert _sha256(expected) == before_hash
    assert expected.read_text(encoding="utf-8") == content

    # Verify single-file desktop notification formatting
    title, body, _flag = format_archive_notification(res)
    assert "个人知识库助手" in title
    assert "归档成功" in body
    assert "NFA转DFA算法.md" in body
    assert "计算机专业知识" in body
    assert str(expected.parent) in body

    # Verify archive log was written
    log_file = data_dir / "logs" / "archive.log"
    assert log_file.is_file()
    assert "NFA转DFA算法.md" in log_file.read_text(encoding="utf-8")


def test_batch_multiple_files_and_summary_notification(isolated_env: tuple[Path, Path, dict[str, Any]]) -> None:
    vault, data_dir, cfg = isolated_env
    (vault / "0301 NFA转DFA算法.md").write_text("# NFA\n", encoding="utf-8")
    (vault / "0305 RDS故障排查.md").write_text("# RDS\n", encoding="utf-8")
    (vault / "0402 家教经历.md").write_text("# 家教\n", encoding="utf-8")
    (vault / "9999 错误编号笔记.md").write_text("# Bad\n", encoding="utf-8")

    # Non-.md files and nested .md files must never be touched
    pdf_file = vault / "0301 编译原理讲义.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 mock")
    nested_note = vault / "01 当前项目" / "0301 嵌套目录笔记.md"
    nested_note.write_text("# Nested\n", encoding="utf-8")
    deep_note = vault / "01 当前项目" / "实习求职" / "0301 三级目录笔记.md"
    deep_note.write_text("# Deep\n", encoding="utf-8")

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    assert len(res.succeeded) == 3
    assert len(res.failed) == 1
    assert (vault / "03 知识资源" / "计算机专业知识" / "NFA转DFA算法.md").is_file()
    assert (vault / "03 知识资源" / "云计算与网络" / "RDS故障排查.md").is_file()
    assert (vault / "04 个人资产" / "家教经历" / "家教经历.md").is_file()

    # Non-.md, nested, and invalid-code files stayed untouched
    assert pdf_file.is_file()
    assert nested_note.is_file()
    assert deep_note.is_file()
    assert (vault / "9999 错误编号笔记.md").is_file()

    # Verify batch summary notification
    title, body, _flag = format_archive_notification(res)
    assert "本次归档完成" in title
    assert "成功：3 篇" in body
    assert "失败：1 篇" in body
    assert "计算机专业知识" in body
    assert "另有 1 篇文件未处理" in body
    assert len(body) <= 255


def test_uncoded_and_date_prefixed_files_ignored(isolated_env: tuple[Path, Path, dict[str, Any]]) -> None:
    vault, data_dir, cfg = isolated_env
    files = [
        vault / "我的随笔.md",
        vault / "2026-11-27 每日随想.md",
        vault / "2026年学习计划.md",
        vault / "diagram.png",
        vault / "notes.docx",
        vault / "script.py",
    ]
    for f in files:
        f.write_text("keep me", encoding="utf-8")

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)

    assert len(res.succeeded) == 0
    assert len(res.failed) == 0
    assert res.ignored_count >= len(files) + 3  # +3 root 00 *.md docs
    for f in files:
        assert f.is_file()
    assert (vault / "00 知识库首页.md").is_file()


def test_parse_note_filename_edge_cases() -> None:
    known = {"0301", "0102"}
    assert parse_note_filename("0301 NFA转DFA算法.md", known) == ("0301", "NFA转DFA算法.md")
    assert parse_note_filename("0301   多空格标题.md", known) == ("0301", "多空格标题.md")
    assert parse_note_filename("0301紧挨标题.md", known) == ("0301", "紧挨标题.md")
    assert parse_note_filename("9999 测试笔记.md", known) == ("9999", "测试笔记.md")
    assert parse_note_filename("0301 .md", known) == ("0301", "")
    assert parse_note_filename("0301.md", known) == ("0301", "")
    assert parse_note_filename("我的随笔.md", known) == (None, "我的随笔.md")
    assert parse_note_filename("00 知识库首页.md", known) == (None, "00 知识库首页.md")
    assert parse_note_filename("2026-11-27 日志.md", known) == (None, "2026-11-27 日志.md")
    assert parse_note_filename("0301 图片.png", known) == (None, "0301 图片.png")
