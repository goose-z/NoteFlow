"""Tests for file locking, active writes, Obsidian open-note behavior, and link safety.

Covers required scenarios:
- Scenario 10: File currently locked / in use by another process
- Scenario 11: File still being written / not yet saved completely
- Scenario 13: Obsidian currently having the note open (read/autosave simulation)
- Scenario 14: Attachment links & internal Obsidian links safety
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from pka.core.archiver import archive_vault_root, inspect_markdown_links


def _open_win32_lock(path: Path) -> int:
    """Open a real Windows OS handle with sharing disabled (simulating an app holding the file)."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(str(path), 0x80000000 | 0x40000000, 0x00000001, None, 3, 0x80, None)
    assert handle != ctypes.c_void_p(-1).value
    return int(handle)


def _close_win32_handle(handle: int) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.CloseHandle(handle)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows exclusive lock test")
def test_locked_file_skipped_safely(isolated_env: tuple[Path, Path, dict[str, Any]]) -> None:
    vault, data_dir, cfg = isolated_env
    note = vault / "0301 被占用笔记.md"
    note.write_text("# Locked\n", encoding="utf-8")

    handle = _open_win32_lock(note)
    try:
        res = archive_vault_root(cfg, data_dir, stability_delay=0.02)
        assert len(res.succeeded) == 0
        assert len(res.failed) == 1
        assert res.failed[0].error_code == "FILE_BUSY"
        assert "占用" in res.failed[0].reason
        assert note.is_file()
    finally:
        _close_win32_handle(handle)

    # Once unlocked, archiving succeeds cleanly
    res2 = archive_vault_root(cfg, data_dir, stability_delay=0.02)
    assert len(res2.succeeded) == 1
    assert (vault / "03 知识资源" / "计算机专业知识" / "被占用笔记.md").is_file()


def test_actively_writing_file_skipped_safely(isolated_env: tuple[Path, Path, dict[str, Any]]) -> None:
    vault, data_dir, cfg = isolated_env
    note = vault / "0301 正在写入的笔记.md"
    note.write_text("chunk 0\n", encoding="utf-8")

    stop_evt = threading.Event()
    started_evt = threading.Event()

    def chunked_writer() -> None:
        idx = 1
        started_evt.set()
        while not stop_evt.is_set() and idx < 40:
            try:
                with open(note, "a", encoding="utf-8") as fh:
                    fh.write(f"chunk {idx}\n")
                    fh.flush()
            except OSError:
                pass
            idx += 1
            time.sleep(0.03)

    t = threading.Thread(target=chunked_writer, daemon=True)
    t.start()
    started_evt.wait(timeout=1.0)
    time.sleep(0.02)

    try:
        res = archive_vault_root(cfg, data_dir, stability_delay=0.15)
        assert len(res.succeeded) == 0
        assert len(res.failed) == 1
        assert res.failed[0].error_code in ("FILE_WRITING", "FILE_BUSY")
        assert note.is_file()
    finally:
        stop_evt.set()
        t.join(timeout=2.0)

    # Once writer completes, archiving succeeds with full written content preserved!
    final_content = note.read_text(encoding="utf-8")
    res2 = archive_vault_root(cfg, data_dir, stability_delay=0.05)
    assert len(res2.succeeded) == 1
    dst = vault / "03 知识资源" / "计算机专业知识" / "正在写入的笔记.md"
    assert dst.is_file()
    assert dst.read_text(encoding="utf-8") == final_content


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Obsidian open-note simulation")
def test_obsidian_open_note_simulation(isolated_env: tuple[Path, Path, dict[str, Any]]) -> None:
    """Simulate Obsidian's two states for an open note:
    1. Active autosave flush holding handle -> safely skipped.
    2. Saved open tab in Obsidian (Electron releases OS handle after read/save) -> archived cleanly
       with 100% content preservation and atomic NTFS rename.
    """
    vault, data_dir, cfg = isolated_env
    note = vault / "0305 Obsidian打开中的笔记.md"
    body = "# Obsidian 笔记\n\n关联双链：[[00 知识库首页]]\n附件：![[架构图.png]]\n"
    note.write_text(body, encoding="utf-8")

    # Phase A: Obsidian flushing autosave (brief write handle held)
    handle = _open_win32_lock(note)
    try:
        res_busy = archive_vault_root(cfg, data_dir, stability_delay=0.02)
        assert len(res_busy.succeeded) == 0
        assert len(res_busy.failed) == 1
        assert note.is_file()
    finally:
        _close_win32_handle(handle)

    # Phase B: Autosave finished, tab still open in Obsidian memory (no OS handle held)
    res_ok = archive_vault_root(cfg, data_dir, stability_delay=0.02)
    assert len(res_ok.succeeded) == 1
    target = vault / "03 知识资源" / "云计算与网络" / "Obsidian打开中的笔记.md"
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == body


def test_obsidian_wikilinks_and_attachments_archive_safely(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    vault, data_dir, cfg = isolated_env
    (vault / "99 附件资源" / "图片" / "demo.png").write_bytes(b"\x89PNG\r\n")

    note = vault / "0301 双链与附件测试.md"
    content = (
        "# 双链测试\n\n"
        "- 内部笔记链接：[[00 知识库首页]] 与 [[00 分类索引|分类表]]\n"
        "- 短路径图片附件：![[demo.png]]\n"
        "- 库根路径附件：![[99 附件资源/图片/demo.png]]\n"
        "- 外部链接：[Obsidian](https://obsidian.md)\n"
        "- 页内锚点：[跳转到总结](#总结)\n"
        "\n```markdown\n"
        "代码块中的示例相对路径不应误报：![示例](./fake/path.png)\n"
        "```\n"
        "行内代码 `[not a link](./ignore.md)` 也不应误报。\n"
    )
    note.write_text(content, encoding="utf-8")

    assert inspect_markdown_links(note, vault) == []

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)
    assert len(res.succeeded) == 1
    assert len(res.failed) == 0
    dst = vault / "03 知识资源" / "计算机专业知识" / "双链与附件测试.md"
    assert dst.is_file()
    assert dst.read_text(encoding="utf-8") == content


def test_relative_markdown_links_detected_and_protected(isolated_env: tuple[Path, Path, dict[str, Any]]) -> None:
    vault, data_dir, cfg = isolated_env
    (vault / "99 附件资源" / "图片" / "arch.png").write_bytes(b"\x89PNG\r\n")

    note = vault / "0305 相对路径引用测试.md"
    content = (
        "# 相对路径测试\n\n"
        "![架构图](./99%20附件资源/图片/arch.png)\n"
        "参考：[说明](00%20使用说明.md)\n"
    )
    note.write_text(content, encoding="utf-8")

    risky = inspect_markdown_links(note, vault)
    assert "./99 附件资源/图片/arch.png" in risky
    assert "00 使用说明.md" in risky

    # Default safe policy ('warn_and_skip') keeps file in root untouched!
    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)
    assert len(res.succeeded) == 0
    assert len(res.failed) == 1
    assert res.failed[0].error_code == "RELATIVE_LINK_RISK"
    assert "相对路径" in res.failed[0].reason
    assert note.is_file()
    assert note.read_text(encoding="utf-8") == content

    # If user explicitly switches to 'archive_with_warning', it archives and attaches warning
    cfg["options"]["relative_link_policy"] = "archive_with_warning"
    res2 = archive_vault_root(cfg, data_dir, stability_delay=0.01)
    assert len(res2.succeeded) == 1
    assert "相对路径" in res2.succeeded[0].warning
    dst = vault / "03 知识资源" / "云计算与网络" / "相对路径引用测试.md"
    assert dst.is_file()
    assert dst.read_text(encoding="utf-8") == content
