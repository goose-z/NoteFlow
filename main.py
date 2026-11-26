"""Entry point for PersonalKnowledgeAssistant (个人知识库助手 V1.0).

Modes:
- Default (no --ui): Single-instance ultra-lightweight native Win32 tray + hotkey
  daemon (NEVER imports tkinter in the resident background process).
- --ui <index|settings|history|wizard|rename>: Short-lived on-demand Tkinter UI
  process that releases 100% of Tk/Tcl memory upon closing.
- --archive-now: One-shot CLI archive trigger (useful for scripting/testing).
"""

from __future__ import annotations

import argparse
import ctypes
import sys
from ctypes import wintypes
from pathlib import Path

from pka.core.paths import resolve_data_dir

ERROR_ALREADY_EXISTS = 183


def _acquire_single_instance_mutex(data_dir: Path) -> int | None:
    """Acquire a per-data-dir Win32 mutex; return None if another daemon is already active."""
    if sys.platform != "win32":
        return 1
    from pka.desktop.ipc import daemon_mutex_name

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.CreateMutexW(None, False, daemon_mutex_name(data_dir))
    if not handle:
        return None
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return int(handle)


def _release_mutex(handle: int | None) -> None:
    if sys.platform == "win32" and handle:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(handle)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="个人知识库助手 V1.0 - Obsidian 轻量级自动归档助手")
    parser.add_argument("--data-dir", type=str, default=None, help="自定义配置与日志目录（测试或便携模式）")
    parser.add_argument(
        "--ui",
        choices=("index", "settings", "history", "wizard", "rename"),
        default=None,
        help="按需启动单个桌面窗口并在关闭后退出",
    )
    parser.add_argument("--no-startup-notify", action="store_true", help="后台启动时不弹出启动提示通知")
    parser.add_argument("--archive-now", action="store_true", help="立即执行一次命令行归档并退出")
    args = parser.parse_args(argv)

    data_dir = resolve_data_dir(args.data_dir)

    # On-demand UI subprocess mode (ONLY place tkinter is ever imported!)
    if args.ui == "index":
        from pka.desktop.ui.category_index import run_category_index_ui

        return run_category_index_ui(data_dir)
    if args.ui == "settings":
        from pka.desktop.ui.settings_dialog import run_settings_ui

        return run_settings_ui(data_dir)
    if args.ui == "history":
        from pka.desktop.ui.history_dialog import run_history_ui

        return run_history_ui(data_dir)
    if args.ui == "wizard":
        from pka.desktop.ui.wizard import run_wizard_ui

        return run_wizard_ui(data_dir)
    if args.ui == "rename":
        from pka.desktop.ui.rename_dialog import run_rename_ui

        return run_rename_ui(data_dir)

    # One-shot CLI archive mode
    if args.archive_now:
        from pka.core.archiver import archive_vault_root
        from pka.core.config_store import load_config, save_config
        from pka.core.directory_manager import sync_directories

        cfg = load_config(data_dir)
        rep = sync_directories(cfg)
        if rep.changed:
            save_config(cfg, data_dir)
        res = archive_vault_root(cfg, data_dir)
        print(f"Archive complete: succeeded={len(res.succeeded)}, failed={len(res.failed)}, ignored={res.ignored_count}")
        return 0 if not res.failed else 1

    # Single-instance resident Win32 daemon mode
    mutex = _acquire_single_instance_mutex(data_dir)
    if mutex is None:
        # Already running: ask the existing daemon to open the Category Index window
        from pka.desktop.ipc import IPC_CMD_OPEN_INDEX, send_daemon_command

        send_daemon_command(data_dir, IPC_CMD_OPEN_INDEX, expect_reply=False)
        return 0

    try:
        from pka.desktop.tray import TrayDaemon

        daemon = TrayDaemon(data_dir=data_dir, no_startup_notify=args.no_startup_notify)
        return daemon.run()
    finally:
        _release_mutex(mutex)


if __name__ == "__main__":
    raise SystemExit(main())
