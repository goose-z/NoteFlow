"""Tests for file locking, active writes, Obsidian open-note behavior, and link safety.

Covers required scenarios:
- Scenario 10: File currently locked / in use by another process
- Scenario 11: File still being written / not yet saved completely
- Scenario 13: Obsidian currently having the note open (read/autosave simulation)
- Scenario 14: Attachment links & internal Obsidian links safety
"""

from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import pka.core.archiver as archiver_mod
from pka.core.archiver import archive_vault_root, inspect_markdown_links
from pka.core.history import HistoryStore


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


def test_batch_archive_uses_shared_stability_window_and_skips_busy_or_writing(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    """Batch archiving sleeps once globally (O(1)) instead of O(N), while still
    reliably skipping actively writing and exclusively locked files."""
    vault, data_dir, cfg = isolated_env

    for i in range(20):
        (vault / f"0301 批量提速测试_{i:02d}.md").write_text(f"# Batch {i}\n", encoding="utf-8")

    writing_note = vault / "0301 批量中正在写入.md"
    writing_note.write_text("init\n", encoding="utf-8")

    locked_note = vault / "0301 批量中被占用.md"
    locked_note.write_text("# Locked in batch\n", encoding="utf-8")

    stop_evt = threading.Event()
    started_evt = threading.Event()

    def writer() -> None:
        idx = 1
        started_evt.set()
        while not stop_evt.is_set() and idx < 60:
            try:
                with open(writing_note, "a", encoding="utf-8") as fh:
                    fh.write(f"line {idx}\n")
                    fh.flush()
            except OSError:
                pass
            idx += 1
            time.sleep(0.025)

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    started_evt.wait(timeout=1.0)
    time.sleep(0.02)

    handle = _open_win32_lock(locked_note) if sys.platform == "win32" else None
    try:
        t0 = time.perf_counter()
        res = archive_vault_root(cfg, data_dir, stability_delay=0.12)
        elapsed = time.perf_counter() - t0
    finally:
        if handle is not None:
            _close_win32_handle(handle)
        stop_evt.set()
        t.join(timeout=2.0)

    expected_ok = 20 if sys.platform == "win32" else 21
    expected_fail = 2 if sys.platform == "win32" else 1
    assert len(res.succeeded) == expected_ok
    assert len(res.failed) == expected_fail
    # Serial 22 * 0.12s would take >= 2.64s; O(1) shared window finishes well under 1.0s
    assert elapsed < 1.0, f"Expected O(1) shared window (<1.0s), got {elapsed:.3f}s"

    failed_by_name = {item.original_name: item.error_code for item in res.failed}
    assert failed_by_name["0301 批量中正在写入.md"] in ("FILE_WRITING", "FILE_BUSY")
    assert writing_note.is_file()
    if sys.platform == "win32":
        assert failed_by_name["0301 批量中被占用.md"] == "FILE_BUSY"
        assert locked_note.is_file()

    # After writing stops and lock releases, remaining files archive cleanly
    final_writing_content = writing_note.read_text(encoding="utf-8")
    res2 = archive_vault_root(cfg, data_dir, stability_delay=0.05)
    assert len(res2.succeeded) == expected_fail
    assert len(res2.failed) == 0
    assert (vault / "03 知识资源" / "计算机专业知识" / "批量中正在写入.md").read_text(
        encoding="utf-8"
    ) == final_writing_content
    if sys.platform == "win32":
        assert (vault / "03 知识资源" / "计算机专业知识" / "批量中被占用.md").is_file()


def _open_win32_read_handle(path: Path) -> int:
    """Open a Windows read handle with FILE_SHARE_READ (simulating a viewer reading a read-only file)."""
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
    handle = kernel32.CreateFileW(str(path), 0x80000000, 0x00000001, None, 3, 0x80, None)
    assert handle != ctypes.c_void_p(-1).value
    return int(handle)


def test_readonly_file_archives_preserving_attribute_and_can_be_undone(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    """Read-only notes archive cleanly without false FILE_BUSY, keep their read-only
    attribute, and can be safely undone back to vault root."""
    vault, data_dir, cfg = isolated_env
    note = vault / "0301 只读参考笔记.md"
    content = "# 只读参考资料\n\n正文保持不变。\n"
    note.write_text(content, encoding="utf-8")
    os.chmod(note, stat.S_IREAD)
    dst = vault / "03 知识资源" / "计算机专业知识" / "只读参考笔记.md"

    try:
        res = archive_vault_root(cfg, data_dir, stability_delay=0.02)
        assert len(res.succeeded) == 1
        assert len(res.failed) == 0
        assert not note.exists()
        assert dst.is_file()
        assert dst.read_text(encoding="utf-8") == content
        if sys.platform == "win32":
            assert bool(os.stat(dst).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)

        # Undo should also work seamlessly on the read-only archived file
        undo_res = HistoryStore(data_dir).undo_batch(stability_delay=0.02)
        assert len(undo_res.restored) == 1
        assert len(undo_res.failed) == 0
        assert note.is_file()
        assert note.read_text(encoding="utf-8") == content
        if sys.platform == "win32":
            assert bool(os.stat(note).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)
    finally:
        for p in (note, dst):
            if p.exists():
                os.chmod(p, stat.S_IWRITE)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows read-only handle lock test")
def test_locked_readonly_file_still_skipped_as_file_busy(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    """A read-only file currently opened by another process MUST still be skipped as FILE_BUSY."""
    vault, data_dir, cfg = isolated_env
    note = vault / "0301 被占用只读笔记.md"
    note.write_text("# Locked Read-Only\n", encoding="utf-8")
    os.chmod(note, stat.S_IREAD)
    dst = vault / "03 知识资源" / "计算机专业知识" / "被占用只读笔记.md"

    try:
        handle = _open_win32_read_handle(note)
        try:
            res = archive_vault_root(cfg, data_dir, stability_delay=0.02)
            assert len(res.succeeded) == 0
            assert len(res.failed) == 1
            assert res.failed[0].error_code == "FILE_BUSY"
            assert "占用" in res.failed[0].reason
            assert note.is_file()
        finally:
            _close_win32_handle(handle)

        # After handle closes, read-only file archives cleanly
        res2 = archive_vault_root(cfg, data_dir, stability_delay=0.02)
        assert len(res2.succeeded) == 1
        assert dst.is_file()
    finally:
        for p in (note, dst):
            if p.exists():
                os.chmod(p, stat.S_IWRITE)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ERROR_ACCESS_DENIED classification test")
def test_non_readonly_access_denied_reported_as_file_access_denied_not_busy(
    isolated_env: tuple[Path, Path, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-readonly WinError 5 (ACL permission denied) must report FILE_ACCESS_DENIED, not FILE_BUSY."""
    vault, data_dir, cfg = isolated_env
    note = vault / "0301 权限受限笔记.md"
    note.write_text("# ACL Denied\n", encoding="utf-8")

    class _FakeKernel32:
        class _FakeCreateFileW:
            argtypes: Any = None
            restype: Any = None

            def __call__(self, *_args: Any) -> Any:
                return archiver_mod._INVALID_HANDLE_VALUE

        class _FakeCloseHandle:
            argtypes: Any = None
            restype: Any = None

            def __call__(self, *_args: Any) -> int:
                return 1

        CreateFileW = _FakeCreateFileW()
        CloseHandle = _FakeCloseHandle()

    monkeypatch.setattr(archiver_mod.ctypes, "WinDLL", lambda *_a, **_kw: _FakeKernel32())
    monkeypatch.setattr(archiver_mod.ctypes, "get_last_error", lambda: 5)

    res = archive_vault_root(cfg, data_dir, stability_delay=0.01)
    assert len(res.succeeded) == 0
    assert len(res.failed) == 1
    assert res.failed[0].error_code == "FILE_ACCESS_DENIED"
    assert "权限" in res.failed[0].reason
    assert "占用" not in res.failed[0].reason
    assert note.is_file()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows cross-volume read-only safety test")
def test_cross_volume_readonly_move_fails_safely_without_leaving_duplicate(
    isolated_env: tuple[Path, Path, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simulated EXDEV cross-volume move of a read-only file fails cleanly with no duplicate at dst."""
    vault, data_dir, cfg = isolated_env
    note = vault / "0301 跨盘只读测试.md"
    note.write_text("# Cross-volume RO\n", encoding="utf-8")
    os.chmod(note, stat.S_IREAD)
    dst = vault / "03 知识资源" / "计算机专业知识" / "跨盘只读测试.md"

    def raise_exdev(_src: Any, _dst: Any) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(archiver_mod.os, "rename", raise_exdev)

    try:
        res = archive_vault_root(cfg, data_dir, stability_delay=0.01)
        assert len(res.succeeded) == 0
        assert len(res.failed) == 1
        assert res.failed[0].error_code == "MOVE_ERROR"
        assert "只读" in res.failed[0].reason
        assert note.is_file()
        assert not dst.exists()
        assert bool(os.stat(note).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)
    finally:
        if note.exists():
            os.chmod(note, stat.S_IWRITE)
