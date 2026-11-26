"""Tests for Win32 RegisterHotKey parsing, conflict rollback, and live immediate effect.

Covers required scenarios:
- Scenario 15: Hotkey conflict detection & preserving original hotkeys
- Scenario 16: Live hotkey modification taking immediate effect via daemon IPC
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from pka.core.config_store import load_config, save_config
from pka.desktop.hotkeys import HOTKEY_ID_ARCHIVE, HOTKEY_ID_INDEX, HotkeyManager, parse_hotkey
from pka.desktop.ipc import (
    IPC_CMD_APPLY_HOTKEYS,
    IPC_CMD_SHUTDOWN,
    find_daemon_hwnd,
    send_daemon_command,
)


def test_parse_hotkey_validation() -> None:
    p = parse_hotkey("ctrl + alt + k")
    assert p.canonical == "Ctrl+Alt+K"
    assert p.vk == ord("K")

    p2 = parse_hotkey("Shift+Ctrl+F9")
    assert p2.canonical == "Ctrl+Shift+F9"

    with pytest.raises(ValueError):
        parse_hotkey("K")  # Missing modifier

    with pytest.raises(ValueError):
        parse_hotkey("Ctrl+Alt")  # Missing key

    with pytest.raises(ValueError):
        parse_hotkey("")


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 RegisterHotKey test")
def test_hotkey_conflict_preserves_original_and_reports_reason() -> None:
    mgr = HotkeyManager(hwnd=None)
    blocker = HotkeyManager(hwnd=None)

    try:
        # Step 1: Register initial pair on mgr (use high F-keys to avoid colliding with system apps)
        ok, err, canonical = mgr.apply_pair("Ctrl+Alt+F9", "Ctrl+Alt+F10")
        assert ok, f"Initial registration failed: {err}"
        assert canonical == {"index": "Ctrl+Alt+F9", "archive": "Ctrl+Alt+F10"}

        # Step 2: Same hotkey for both must be rejected while keeping originals
        ok_same, err_same, _ = mgr.apply_pair("Ctrl+Alt+F9", "Ctrl+Alt+F9")
        assert not ok_same
        assert "不能相同" in err_same
        assert mgr.registered_hotkeys == {HOTKEY_ID_INDEX: "Ctrl+Alt+F9", HOTKEY_ID_ARCHIVE: "Ctrl+Alt+F10"}

        # Step 3: Occupy Ctrl+Alt+F11 externally via blocker
        ok_blk, err_blk = blocker.register_single(99, "Ctrl+Alt+F11")
        assert ok_blk, f"Blocker registration failed: {err_blk}"

        # Step 4: Attempting to switch mgr to conflicting Ctrl+Alt+F11 must fail AND restore F9/F10
        ok_conf, err_conf, _ = mgr.apply_pair("Ctrl+Alt+F11", "Ctrl+Alt+F12")
        assert not ok_conf
        assert "占用" in err_conf
        assert "保留原快捷键" in err_conf
        assert mgr.registered_hotkeys == {HOTKEY_ID_INDEX: "Ctrl+Alt+F9", HOTKEY_ID_ARCHIVE: "Ctrl+Alt+F10"}

        # Verify original Ctrl+Alt+F9 is truly still held by mgr (blocker cannot steal it)
        ok_steal, _ = blocker.register_single(100, "Ctrl+Alt+F9")
        assert not ok_steal
    finally:
        mgr.unregister_all()
        blocker.unregister_all()


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 live daemon IPC hotkey test")
def test_live_daemon_hotkey_change_immediate_effect_via_ipc(
    isolated_env: tuple[Path, Path, dict[str, Any]]
) -> None:
    _vault, data_dir, cfg = isolated_env
    # Use test-safe hotkeys so we never disturb user's live shortcuts during pytest
    cfg["hotkeys"] = {"index": "Ctrl+Alt+F7", "archive": "Ctrl+Alt+F8"}
    save_config(cfg, data_dir)

    main_py = Path(__file__).resolve().parents[1] / "main.py"
    proc = subprocess.Popen(
        [sys.executable, str(main_py), "--data-dir", str(data_dir), "--no-startup-notify"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    probe = HotkeyManager(hwnd=None)

    try:
        # Wait for daemon window to initialize
        deadline = time.time() + 6.0
        while time.time() < deadline and not find_daemon_hwnd(data_dir):
            time.sleep(0.05)
        assert find_daemon_hwnd(data_dir) != 0, "Daemon failed to start within 6s"

        # Verify daemon holds Ctrl+Alt+F7 (probe cannot register it)
        ok_f7, _ = probe.register_single(201, "Ctrl+Alt+F7")
        assert not ok_f7, "Daemon should currently own Ctrl+Alt+F7"

        # Immediately switch daemon hotkeys via IPC -> Ctrl+Shift+F7 / Ctrl+Shift+F8
        ok_ipc, reply = send_daemon_command(
            data_dir,
            IPC_CMD_APPLY_HOTKEYS,
            payload={"index": "Ctrl+Shift+F7", "archive": "Ctrl+Shift+F8"},
            expect_reply=True,
        )
        assert ok_ipc, f"Live IPC hotkey switch failed: {reply}"

        # Old Ctrl+Alt+F7 is now immediately FREE (probe CAN register it!)
        ok_old_free, _ = probe.register_single(202, "Ctrl+Alt+F7")
        assert ok_old_free, "Old hotkey should be released immediately after switch"
        probe.unregister_all()

        # New Ctrl+Shift+F7 is immediately ACTIVE (probe CANNOT register it!)
        ok_new_busy, _ = probe.register_single(203, "Ctrl+Shift+F7")
        assert not ok_new_busy, "New hotkey should be immediately active on daemon"

        # Config file persisted automatically
        reloaded = load_config(data_dir)
        assert reloaded["hotkeys"] == {"index": "Ctrl+Shift+F7", "archive": "Ctrl+Shift+F8"}

        # Now occupy Ctrl+Alt+F12 in probe, ask daemon to switch to it -> must reject & keep Ctrl+Shift+F7!
        ok_hold, _ = probe.register_single(204, "Ctrl+Alt+F12")
        assert ok_hold
        ok_fail, fail_reply = send_daemon_command(
            data_dir,
            IPC_CMD_APPLY_HOTKEYS,
            payload={"index": "Ctrl+Alt+F12", "archive": "Ctrl+Shift+F8"},
            expect_reply=True,
        )
        assert not ok_fail
        assert "占用" in fail_reply.get("error", "")
        assert load_config(data_dir)["hotkeys"]["index"] == "Ctrl+Shift+F7"
    finally:
        probe.unregister_all()
        send_daemon_command(data_dir, IPC_CMD_SHUTDOWN, expect_reply=False)
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
