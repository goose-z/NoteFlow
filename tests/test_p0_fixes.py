"""Regression tests for all four P0 risk fixes:

- P0-1: Non-blocking async daemon execution (tray WndProc never freezes on long archives)
- P0-2: Windows Tk 8.6 hotkey recording (NumLock 0x0008 != Alt, Win key, Shift+digit/symbol)
- P0-3: Cross-process lock, unique temp atomic writes, and update_config (no lost updates)
- P0-4: Strict IPC reply path validation (blocks arbitrary file overwrite) & stale reply cleanup
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

import pytest

from pka.core.config_store import load_config, save_config, update_config
from pka.core.history import HistoryStore
from pka.desktop.hotkeys import MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, format_tk_keysym
from pka.desktop.ipc import (
    COPYDATASTRUCT,
    IPC_CMD_RUN_ARCHIVE,
    IPC_CMD_SHUTDOWN,
    WM_COPYDATA,
    cleanup_stale_ipc_replies,
    find_daemon_hwnd,
    resolve_safe_ipc_reply_path,
    send_daemon_command,
    write_ipc_reply,
)


def test_p0_2_hotkey_recording_ignores_windows_numlock_and_supports_win_and_shift() -> None:
    """Windows Tk 8.6 sets bit 0x0008 for NumLock, NOT Alt (Alt is 0x20000)."""
    # NumLock ON + bare key 'k' must NOT be recorded as Alt+K
    assert format_tk_keysym(state=0x0008, keysym="k", keycode=ord("K"), platform="win32") is None

    # NumLock ON + Ctrl+K must record Ctrl+K (NOT Ctrl+Alt+K)
    assert format_tk_keysym(state=0x0004 | 0x0008, keysym="k", keycode=ord("K"), platform="win32") == "Ctrl+K"

    # NumLock ON + Ctrl+Shift+G must record Ctrl+Shift+G (NOT Ctrl+Alt+Shift+G)
    assert (
        format_tk_keysym(state=0x0004 | 0x0001 | 0x0008, keysym="G", keycode=ord("G"), platform="win32")
        == "Ctrl+Shift+G"
    )

    # Real Alt (0x20000) + Ctrl + K with NumLock ON still records Ctrl+Alt+K
    assert (
        format_tk_keysym(state=0x0004 | 0x20000 | 0x0008, keysym="k", keycode=ord("K"), platform="win32")
        == "Ctrl+Alt+K"
    )

    # Shift + digit / punctuation using Win32 VK keycode and shifted keysym fallback
    assert (
        format_tk_keysym(state=0x0004 | 0x0001, keysym="exclam", keycode=ord("1"), platform="win32")
        == "Ctrl+Shift+1"
    )
    assert (
        format_tk_keysym(state=0x0004 | 0x0001, keysym="underscore", keycode=0xBD, platform="win32")
        == "Ctrl+Shift+-"
    )
    # Cross-platform fallback (no keycode) also resolves shifted symbols
    assert format_tk_keysym(state=0x0004 | 0x0001, keysym="colon", platform="linux") == "Ctrl+Shift+;"

    # Win key via win_modifiers
    assert (
        format_tk_keysym(
            state=0x0008,
            keysym="k",
            keycode=ord("K"),
            win_modifiers=MOD_WIN | MOD_ALT,
            platform="win32",
        )
        == "Alt+Win+K"
    )
    assert (
        format_tk_keysym(
            state=0,
            keysym="g",
            keycode=ord("G"),
            win_modifiers=MOD_CONTROL | MOD_SHIFT | MOD_WIN,
            platform="win32",
        )
        == "Ctrl+Shift+Win+G"
    )

    # Pure modifier keys (including Win_L / Num_Lock) must return None
    assert format_tk_keysym(state=0, keysym="Win_L", keycode=0x5B, win_modifiers=MOD_WIN, platform="win32") is None
    assert format_tk_keysym(state=0x0008, keysym="Num_Lock", keycode=0x90, platform="win32") is None


def test_p0_3_update_config_prevents_lost_updates_and_concurrent_writes(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    """Concurrent atomic config/history writes succeed cleanly and preserve independent fields."""
    _vault, data_dir, _cfg = isolated_env

    # Simulate stale snapshot vs partial update_config:
    # Settings window updates hotkeys while index window toggles index_always_on_top
    update_config(
        data_dir,
        lambda c: c.__setitem__("hotkeys", {"index": "Ctrl+Shift+K", "archive": "Ctrl+Shift+G"}),
    )
    update_config(
        data_dir,
        lambda c: c.setdefault("options", {}).__setitem__("index_always_on_top", False),
    )

    final_cfg = load_config(data_dir)
    assert final_cfg["hotkeys"] == {"index": "Ctrl+Shift+K", "archive": "Ctrl+Shift+G"}
    assert final_cfg["options"]["index_always_on_top"] is False

    # Multi-threaded concurrent stress test on config & history (unique temp files + mutex lock)
    errors: list[Exception] = []

    def config_worker(worker_id: int) -> None:
        try:
            for i in range(10):
                update_config(
                    data_dir,
                    lambda c, wid=worker_id, step=i: c.setdefault("options", {}).__setitem__(
                        "copy_trailing_space", (wid + step) % 2 == 0
                    ),
                )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def history_worker(worker_id: int) -> None:
        try:
            store = HistoryStore(data_dir, max_batches=100)
            for i in range(6):
                store.record_batch(
                    vault_path="mock",
                    items=[
                        {
                            "original_name": f"0301 w{worker_id}_{i}.md",
                            "final_name": f"w{worker_id}_{i}.md",
                            "source_path": f"src_{worker_id}_{i}",
                            "target_path": f"dst_{worker_id}_{i}",
                            "code": "0301",
                        }
                    ],
                )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=config_worker, args=(i,)) for i in range(4)]
    threads += [threading.Thread(target=history_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)

    assert not errors, f"Concurrent write errors: {errors}"
    assert len(HistoryStore(data_dir, max_batches=100).load_batches()) == 24
    # No leftover .tmp files in data_dir
    leftover_tmps = list(data_dir.glob("*.tmp"))
    assert leftover_tmps == []


def test_p0_4_ipc_reply_path_validation_and_stale_cleanup(tmp_path: Path) -> None:
    """IPC reply writer must strictly reject arbitrary paths outside data_dir or non-reply files."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    outside_victim = tmp_path / "victim.txt"
    outside_victim.write_text("DO NOT OVERWRITE", encoding="utf-8")
    config_victim = data_dir / "config.json"
    config_victim.write_text('{"safe": true}', encoding="utf-8")

    # Malicious payloads must be rejected
    bad_payloads: list[dict[str, Any]] = [
        {"_reply_path": str(outside_victim)},
        {"_reply_path": str(config_victim)},
        {"_reply_path": str(data_dir / ".." / ".ipc_reply_deadbeef.json")},
        {"_reply_path": str(data_dir / "arbitrary.json")},
        {"_reply_id": "../deadbeef"},
        {"_reply_id": "not-hex!"},
        {"_reply_id": "short"},
    ]
    for payload in bad_payloads:
        assert resolve_safe_ipc_reply_path(data_dir, payload) is None
        assert write_ipc_reply(data_dir, payload, {"ok": True}) is False

    assert outside_victim.read_text(encoding="utf-8") == "DO NOT OVERWRITE"
    assert config_victim.read_text(encoding="utf-8") == '{"safe": true}'

    # Valid _reply_id writes safely inside data_dir
    ok_payload = {"_reply_id": "0123456789abcdef"}
    expected_reply = data_dir.resolve() / ".ipc_reply_0123456789abcdef.json"
    assert resolve_safe_ipc_reply_path(data_dir, ok_payload) == expected_reply
    assert write_ipc_reply(data_dir, ok_payload, {"ok": True, "msg": "hello"}) is True
    assert json.loads(expected_reply.read_text(encoding="utf-8")) == {"ok": True, "msg": "hello"}

    # Stale reply cleanup removes old reply files while leaving fresh ones and config.json intact
    stale_reply = data_dir / ".ipc_reply_aaaabbbbccccdddd.json"
    stale_reply.write_text("{}", encoding="utf-8")
    old_ts = time.time() - 120.0
    os.utime(stale_reply, (old_ts, old_ts))

    removed = cleanup_stale_ipc_replies(data_dir, max_age_seconds=60.0)
    assert removed == 1
    assert not stale_reply.exists()
    assert expected_reply.is_file()
    assert config_victim.is_file()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows live daemon async & IPC security test")
def test_p0_1_and_p0_4_live_daemon_nonblocking_archive_and_forged_ipc_blocked(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    """Live daemon handles long batch archives asynchronously without blocking IPC,
    and refuses forged _reply_path pointing outside data_dir."""
    vault, data_dir, cfg = isolated_env
    cfg["hotkeys"] = {"index": "Ctrl+Alt+F3", "archive": "Ctrl+Alt+F4"}
    save_config(cfg, data_dir)

    # Create 12 coded notes (12 * 0.12s = ~1.44s archive duration)
    for i in range(12):
        (vault / f"0301 异步测试笔记_{i:02d}.md").write_text(f"# Note {i}\n", encoding="utf-8")

    victim_file = data_dir.parent / "forged_victim.txt"
    victim_file.write_text("ORIGINAL_SECRET", encoding="utf-8")

    main_py = Path(__file__).resolve().parents[1] / "main.py"
    proc = subprocess.Popen(
        [sys.executable, str(main_py), "--data-dir", str(data_dir), "--no-startup-notify"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        deadline = time.time() + 6.0
        while time.time() < deadline and not find_daemon_hwnd(data_dir):
            time.sleep(0.05)
        hwnd = find_daemon_hwnd(data_dir)
        assert hwnd != 0, "Daemon did not become ready within 6s"

        # 1. Trigger 12-file archive via IPC: must return immediately (< 0.5s), NOT block ~1.5s!
        t0 = time.perf_counter()
        ok, reply = send_daemon_command(data_dir, IPC_CMD_RUN_ARCHIVE, expect_reply=True)
        elapsed = time.perf_counter() - t0
        assert ok is True
        assert reply.get("accepted") is True
        assert elapsed < 0.8, f"IPC_CMD_RUN_ARCHIVE blocked WndProc for {elapsed:.2f}s!"

        # 2. Immediately send another archive request while worker is still busy: must reply fast & busy=True
        t1 = time.perf_counter()
        ok2, reply2 = send_daemon_command(data_dir, IPC_CMD_RUN_ARCHIVE, expect_reply=True)
        elapsed2 = time.perf_counter() - t1
        assert ok2 is True
        assert elapsed2 < 0.5
        assert reply2.get("busy") is True

        # 3. Send a raw forged WM_COPYDATA attempting arbitrary file overwrite outside data_dir
        forged_body = json.dumps({"_reply_path": str(victim_file)}, ensure_ascii=False).encode("utf-8")
        buf = ctypes.create_string_buffer(forged_body)
        cds = COPYDATASTRUCT()
        cds.dwData = 999  # Unknown command still produces a reply
        cds.cbData = len(forged_body)
        cds.lpData = ctypes.cast(buf, ctypes.c_void_p)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SendMessageTimeoutW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
        res_val = ctypes.c_size_t(0)
        user32.SendMessageTimeoutW(hwnd, WM_COPYDATA, 0, ctypes.addressof(cds), 0x0002, 2000, ctypes.byref(res_val))
        assert victim_file.read_text(encoding="utf-8") == "ORIGINAL_SECRET"

        # 4. Wait for the background worker to finish archiving all 12 notes
        target_dir = vault / "03 知识资源" / "计算机专业知识"
        wait_deadline = time.time() + 10.0
        while time.time() < wait_deadline:
            if len(list(target_dir.glob("异步测试笔记_*.md"))) == 12:
                break
            time.sleep(0.1)
        assert len(list(target_dir.glob("异步测试笔记_*.md"))) == 12
    finally:
        send_daemon_command(data_dir, IPC_CMD_SHUTDOWN, expect_reply=False)
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
