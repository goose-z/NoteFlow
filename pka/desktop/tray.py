"""Ultra-lightweight Windows native tray & global hotkey daemon.

Architecture highlights:
- ZERO tkinter imports in the resident process.
- ZERO third-party runtime libraries (pure Python stdlib + ctypes Win32 APIs).
- Single kernel-blocked GetMessageW message loop -> ~0.0% idle CPU.
- Launches UI windows lazily on demand as short-lived child processes so all
  Tk/Tcl memory is immediately reclaimed when windows close.
"""

from __future__ import annotations

import ctypes
import gc
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import traceback
from collections.abc import Callable
from ctypes import wintypes
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from pka import APP_NAME
from pka.core.archiver import archive_vault_root
from pka.core.config_store import is_vault_configured, load_config, save_config, update_config
from pka.core.directory_manager import sync_directories
from pka.core.history import HistoryStore
from pka.core.paths import data_file_lock, get_logs_dir
from pka.desktop.hotkeys import HOTKEY_ID_ARCHIVE, HOTKEY_ID_INDEX, HotkeyManager
from pka.desktop.icon_gen import ensure_app_icon
from pka.desktop.ipc import (
    COPYDATASTRUCT,
    IPC_CMD_APPLY_HOTKEYS,
    IPC_CMD_OPEN_INDEX,
    IPC_CMD_RELOAD_CONFIG,
    IPC_CMD_RUN_ARCHIVE,
    IPC_CMD_SHUTDOWN,
    IPC_CMD_UNDO_LAST,
    WM_COPYDATA,
    cleanup_stale_ipc_replies,
    daemon_window_class,
    write_ipc_reply,
)
from pka.desktop.notification import (
    NIIF_INFO,
    NIIF_WARNING,
    format_archive_notification,
    format_undo_notification,
)
from pka.desktop.startup import get_launch_command, is_autostart_enabled, set_autostart

# Win32 constants
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_HOTKEY = 0x0312
WM_USER = 0x0400
WM_TRAYICON = WM_USER + 20
WM_APP = 0x8000
WM_APP_NOTIFY = WM_APP + 1

WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
NIN_BALLOONUSERCLICK = WM_USER + 5

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040
IDI_APPLICATION = 32512

MF_STRING = 0x00000000
MF_CHECKED = 0x00000008
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_BOTTOMALIGN = 0x0020
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

# Context menu item IDs
MENU_OPEN_INDEX = 1001
MENU_RUN_ARCHIVE = 1002
MENU_UNDO_LAST = 1003
MENU_OPEN_HISTORY = 1004
MENU_REFRESH_DIRS = 1005
MENU_OPEN_SETTINGS = 1006
MENU_TOGGLE_AUTOSTART = 1007
MENU_OPEN_WIZARD = 1008
MENU_OPEN_VAULT = 1009
MENU_EXIT = 1099

WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HICON),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", WPARAM),
        ("lParam", LPARAM),
        ("time", wintypes.DWORD),
        ("pt", POINT),
    ]


def _setup_win32_apis():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.SetProcessWorkingSetSize.argtypes = [wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t]
    kernel32.SetProcessWorkingSetSize.restype = wintypes.BOOL

    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wintypes.UINT
    user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE,
        wintypes.LPCWSTR,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    user32.LoadIconW.restype = wintypes.HICON
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        ctypes.c_void_p,
    ]
    user32.TrackPopupMenu.restype = wintypes.UINT
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyMenu.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL

    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL

    return user32, shell32, kernel32


def _log_daemon_error(data_dir: Path, context: str, exc: BaseException) -> None:
    """Write unexpected daemon exceptions to a bounded rotating log (on-demand)."""
    try:
        log_file = get_logs_dir(data_dir) / "daemon_error.log"
        logger = logging.getLogger(f"pka.daemon_error.{log_file}")
        logger.setLevel(logging.ERROR)
        logger.propagate = False
        handler = RotatingFileHandler(log_file, maxBytes=512_000, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        logger.addHandler(handler)
        try:
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            logger.error("Daemon error in %s: %s\n%s", context, exc, tb.rstrip())
        finally:
            logger.removeHandler(handler)
            handler.close()
    except Exception:
        pass


def _resolve_icon_path(data_dir: Path) -> Path:
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "assets" / "app.ico")
        if hasattr(sys, "_MEIPASS"):
            candidates.append(Path(sys._MEIPASS) / "assets" / "app.ico")
    else:
        candidates.append(Path(__file__).resolve().parents[2] / "assets" / "app.ico")

    for cand in candidates:
        if cand.is_file():
            return cand
    return ensure_app_icon(data_dir / "app.ico")


def _build_ui_subprocess_cmd(mode: str, data_dir: Path, extra_args: list[str] | None = None) -> list[str]:
    if getattr(sys, "frozen", False):
        cmd = [str(Path(sys.executable).resolve()), "--ui", mode, "--data-dir", str(data_dir)]
    else:
        exe = Path(sys.executable).resolve()
        pythonw = exe.with_name("pythonw.exe")
        runner = pythonw if pythonw.is_file() else exe
        main_script = Path(__file__).resolve().parents[2] / "main.py"
        cmd = [str(runner), str(main_script), "--ui", mode, "--data-dir", str(data_dir)]
    if extra_args:
        cmd.extend(extra_args)
    return cmd


class TrayDaemon:
    """Native Win32 message-loop daemon owning tray icon and global hotkeys."""

    def __init__(self, data_dir: Path, no_startup_notify: bool = False) -> None:
        self.data_dir = data_dir
        self.no_startup_notify = no_startup_notify
        self.user32, self.shell32, self.kernel32 = _setup_win32_apis()
        self.hinstance = self.kernel32.GetModuleHandleW(None)
        self.class_name = daemon_window_class(data_dir)
        self.hwnd: int = 0
        self.hicon: int = 0
        self._owns_icon: bool = False
        self._tray_added: bool = False
        self._taskbar_created_msg: int = self.user32.RegisterWindowMessageW("TaskbarCreated")
        self._wndproc_ref = WNDPROC(self._wndproc)
        self.hotkeys: HotkeyManager | None = None
        self.config: dict[str, Any] = load_config(data_dir)
        self._ui_procs: dict[str, subprocess.Popen[Any]] = {}
        self._ui_lock = threading.Lock()
        self._task_lock = threading.Lock()
        self._active_task: str | None = None
        self._worker_thread: threading.Thread | None = None
        self._notify_queue: queue.Queue[tuple[str, str, int, bool]] = queue.Queue()

    def _trim_memory(self) -> None:
        gc.collect()
        try:
            proc = self.kernel32.GetCurrentProcess()
            max_size = ctypes.c_size_t(-1).value
            self.kernel32.SetProcessWorkingSetSize(proc, max_size, max_size)
        except Exception:
            pass

    def _load_tray_icon(self) -> None:
        ico_path = _resolve_icon_path(self.data_dir)
        hicon = self.user32.LoadImageW(None, str(ico_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
        if hicon:
            self.hicon = int(hicon)
            self._owns_icon = True
        else:
            self.hicon = int(self.user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION)))
            self._owns_icon = False

    def _tooltip_text(self) -> str:
        hk = self.config.get("hotkeys", {})
        idx = hk.get("index", "Ctrl+Alt+K")
        arc = hk.get("archive", "Ctrl+Alt+G")
        tip = f"{APP_NAME}\n索引: {idx} | 归档: {arc}"
        return tip[:127]

    def _add_tray_icon(self) -> None:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self.hicon
        nid.szTip = self._tooltip_text()
        self._tray_added = bool(self.shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))

    def _update_tray_tooltip(self) -> None:
        if not self._tray_added:
            return
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = NIF_TIP
        nid.szTip = self._tooltip_text()
        self.shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _remove_tray_icon(self) -> None:
        if not self._tray_added:
            return
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        self.shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        self._tray_added = False

    def show_notification(self, title: str, message: str, icon_flag: int = NIIF_INFO) -> bool:
        if not self._tray_added:
            return False
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = NIF_INFO | NIF_TIP
        nid.szTip = self._tooltip_text()
        nid.szInfoTitle = title[:63]
        nid.szInfo = message[:255]
        nid.dwInfoFlags = icon_flag
        return bool(self.shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid)))

    def _spawn_ui(self, mode: str, wait: bool = False, extra_args: list[str] | None = None) -> int:
        title_map = {
            "index": "个人知识库分类索引",
            "settings": f"{APP_NAME} - 快捷键与设置",
            "history": f"{APP_NAME} - 归档记录与详情",
            "wizard": f"{APP_NAME} - 首次配置向导",
            "rename": f"{APP_NAME} - 目录变化确认",
        }
        with self._ui_lock:
            existing = self._ui_procs.get(mode)
            if existing is not None and existing.poll() is None:
                win_title = title_map.get(mode)
                if win_title:
                    existing_hwnd = self.user32.FindWindowW(None, win_title)
                    if existing_hwnd:
                        self.user32.ShowWindow(existing_hwnd, 9)  # SW_RESTORE
                        self.user32.SetForegroundWindow(existing_hwnd)
                        return 0

            cmd = _build_ui_subprocess_cmd(mode, self.data_dir, extra_args=extra_args)
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.Popen(cmd, creationflags=creationflags)
            self._ui_procs[mode] = proc

        if wait:
            try:
                return proc.wait()
            finally:
                with self._ui_lock:
                    if self._ui_procs.get(mode) is proc:
                        self._ui_procs.pop(mode, None)
        return 0

    def _register_configured_hotkeys(self) -> tuple[bool, str]:
        assert self.hotkeys is not None
        hk = self.config.get("hotkeys", {})
        idx = hk.get("index", "Ctrl+Alt+K")
        arc = hk.get("archive", "Ctrl+Alt+G")
        ok, err, canonical = self.hotkeys.apply_pair(idx, arc)
        if ok:
            self.config = update_config(
                self.data_dir,
                lambda cfg: cfg.__setitem__("hotkeys", canonical),
            )
            self._update_tray_tooltip()
        return ok, err

    def _post_notification(
        self,
        title: str,
        message: str,
        icon_flag: int = NIIF_INFO,
        trim_after: bool = False,
    ) -> None:
        """Thread-safe notification dispatch onto the Win32 message-loop thread."""
        if self.hwnd:
            self._notify_queue.put((title, message, icon_flag, trim_after))
            self.user32.PostMessageW(self.hwnd, WM_APP_NOTIFY, 0, 0)

    def _start_async_task(self, task_label: str, fn: Callable[[], None]) -> bool:
        """Run a potentially blocking task on an on-demand short-lived worker thread.

        Keeps the Win32 WndProc message loop completely non-blocking while
        preserving zero idle background threads and ~0% idle CPU.
        """
        if not self._task_lock.acquire(blocking=False):
            busy_label = self._active_task or "后台任务"
            self._post_notification(
                APP_NAME,
                f"正在执行「{busy_label}」，请等待完成后重试。",
                NIIF_INFO,
            )
            return False

        self._active_task = task_label

        def _runner() -> None:
            try:
                fn()
            except Exception as exc:
                _log_daemon_error(self.data_dir, task_label, exc)
                self._post_notification(APP_NAME, f"{task_label}发生异常：{exc}", NIIF_WARNING, trim_after=True)
            finally:
                self._active_task = None
                self._task_lock.release()

        worker = threading.Thread(target=_runner, name=f"pka-worker-{task_label}", daemon=True)
        self._worker_thread = worker
        worker.start()
        return True

    def _sync_directories_locked(self) -> tuple[dict[str, Any], Any]:
        with data_file_lock(self.data_dir, "config"):
            cfg = load_config(self.data_dir)
            if not is_vault_configured(cfg):
                return cfg, None
            report = sync_directories(cfg)
            if report.changed:
                save_config(cfg, self.data_dir)
            return cfg, report

    def _refresh_directories(
        self,
        prompt_on_ambiguous: bool = True,
        notify_changes: bool = False,
        from_worker: bool = False,
    ) -> None:
        cfg, report = self._sync_directories_locked()
        if report is None:
            return
        if report.has_pending_confirmations and prompt_on_ambiguous:
            self._spawn_ui("rename", wait=True)
            cfg = load_config(self.data_dir)
        if not from_worker:
            self.config = cfg
        if notify_changes:
            if report.added or report.retired:
                msg = f"目录刷新完成：新增 {len(report.added)} 个分类，停用 {len(report.retired)} 个旧编号。"
            elif report.has_pending_confirmations:
                msg = "检测到目录结构变动，已更新确认结果。"
            else:
                msg = "目录结构已是最新，无新增或变更分类。"
            if from_worker:
                self._post_notification(APP_NAME, msg, NIIF_INFO, trim_after=True)
            else:
                self.show_notification(APP_NAME, msg, NIIF_INFO)

    def _run_archive_task(self) -> None:
        cfg, report = self._sync_directories_locked()
        if report is None:
            self._post_notification(APP_NAME, "尚未配置有效的知识库目录，请先完成配置向导。", NIIF_WARNING)
            self._spawn_ui("wizard")
            return

        if report.has_pending_confirmations:
            # Ask user explicitly before moving files; unaffected categories still work even if dismissed
            self._spawn_ui("rename", wait=True)
            cfg = load_config(self.data_dir)

        result = archive_vault_root(cfg, self.data_dir)
        title, body, flag = format_archive_notification(result)
        self._post_notification(title, body, flag, trim_after=True)

    def _run_undo_last_task(self) -> None:
        cfg = load_config(self.data_dir)
        max_batches = int(cfg.get("options", {}).get("max_history_batches", 50))
        store = HistoryStore(self.data_dir, max_batches=max_batches)
        undo_res = store.undo_batch()
        title, body, flag = format_undo_notification(undo_res)
        self._post_notification(title, body, flag, trim_after=True)

    def _trigger_archive(self) -> bool:
        return self._start_async_task("归档笔记", self._run_archive_task)

    def _trigger_undo_last(self) -> bool:
        return self._start_async_task("撤销归档", self._run_undo_last_task)

    def _trigger_refresh_directories(self) -> bool:
        return self._start_async_task(
            "刷新目录",
            lambda: self._refresh_directories(prompt_on_ambiguous=True, notify_changes=True, from_worker=True),
        )

    def _open_vault_folder(self) -> None:
        vault = self.config.get("vault_path", "")
        if vault and Path(vault).is_dir():
            os.startfile(vault)
        else:
            self.show_notification(APP_NAME, "知识库目录不存在，请在设置中重新选择。", NIIF_WARNING)

    def _show_context_menu(self) -> None:
        menu = self.user32.CreatePopupMenu()
        if not menu:
            return
        try:
            hk = self.config.get("hotkeys", {})
            idx_hk = hk.get("index", "Ctrl+Alt+K")
            arc_hk = hk.get("archive", "Ctrl+Alt+G")
            autostart_flag = MF_STRING | (MF_CHECKED if is_autostart_enabled() else 0)

            self.user32.AppendMenuW(menu, MF_STRING, MENU_OPEN_INDEX, f"打开分类索引 ({idx_hk})")
            self.user32.AppendMenuW(menu, MF_STRING, MENU_RUN_ARCHIVE, f"立即执行归档 ({arc_hk})")
            self.user32.AppendMenuW(menu, MF_STRING, MENU_UNDO_LAST, "撤销上次归档")
            self.user32.AppendMenuW(menu, MF_STRING, MENU_OPEN_HISTORY, "归档记录与详情...")
            self.user32.AppendMenuW(menu, MF_STRING, MENU_REFRESH_DIRS, "刷新目录结构")
            self.user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            self.user32.AppendMenuW(menu, MF_STRING, MENU_OPEN_SETTINGS, "快捷键与设置...")
            self.user32.AppendMenuW(menu, autostart_flag, MENU_TOGGLE_AUTOSTART, "Windows 开机自启动")
            self.user32.AppendMenuW(menu, MF_STRING, MENU_OPEN_WIZARD, "重新运行配置向导...")
            self.user32.AppendMenuW(menu, MF_STRING, MENU_OPEN_VAULT, "打开知识库目录")
            self.user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            self.user32.AppendMenuW(menu, MF_STRING, MENU_EXIT, "退出")

            pt = POINT()
            self.user32.GetCursorPos(ctypes.byref(pt))
            self.user32.SetForegroundWindow(self.hwnd)
            cmd_id = self.user32.TrackPopupMenu(
                menu,
                TPM_RIGHTBUTTON | TPM_BOTTOMALIGN | TPM_NONOTIFY | TPM_RETURNCMD,
                pt.x,
                pt.y,
                0,
                self.hwnd,
                None,
            )
            self.user32.PostMessageW(self.hwnd, 0, 0, 0)
            if cmd_id:
                self._handle_menu_command(int(cmd_id))
        finally:
            self.user32.DestroyMenu(menu)

    def _handle_menu_command(self, cmd_id: int) -> None:
        if cmd_id == MENU_OPEN_INDEX:
            self._spawn_ui("index")
        elif cmd_id == MENU_RUN_ARCHIVE:
            self._trigger_archive()
        elif cmd_id == MENU_UNDO_LAST:
            self._trigger_undo_last()
        elif cmd_id == MENU_OPEN_HISTORY:
            self._spawn_ui("history")
        elif cmd_id == MENU_REFRESH_DIRS:
            self._trigger_refresh_directories()
        elif cmd_id == MENU_OPEN_SETTINGS:
            self._spawn_ui("settings")
        elif cmd_id == MENU_TOGGLE_AUTOSTART:
            enabled = is_autostart_enabled()
            ok, msg = set_autostart(not enabled, command=get_launch_command())
            self.show_notification(APP_NAME, msg, NIIF_INFO if ok else NIIF_WARNING)
        elif cmd_id == MENU_OPEN_WIZARD:
            self._spawn_ui("wizard")
        elif cmd_id == MENU_OPEN_VAULT:
            self._open_vault_folder()
        elif cmd_id == MENU_EXIT:
            self.user32.DestroyWindow(self.hwnd)

    def _handle_copydata(self, lparam: int) -> int:
        cds = ctypes.cast(lparam, ctypes.POINTER(COPYDATASTRUCT)).contents
        raw = ctypes.string_at(cds.lpData, cds.cbData) if cds.cbData else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            payload = {}

        reply: dict[str, Any] = {"ok": True}
        cmd = int(cds.dwData)

        if cmd == IPC_CMD_APPLY_HOTKEYS:
            assert self.hotkeys is not None
            idx_combo = str(payload.get("index", ""))
            arc_combo = str(payload.get("archive", ""))
            ok, err, canonical = self.hotkeys.apply_pair(idx_combo, arc_combo)
            if ok:
                self.config = update_config(
                    self.data_dir,
                    lambda cfg: cfg.__setitem__("hotkeys", canonical),
                )
                self._update_tray_tooltip()
                reply = {"ok": True, "hotkeys": canonical}
            else:
                reply = {"ok": False, "error": err}
        elif cmd == IPC_CMD_RELOAD_CONFIG:
            self.config = load_config(self.data_dir)
            ok, err = self._register_configured_hotkeys()
            reply = {"ok": ok, "error": err}
        elif cmd == IPC_CMD_RUN_ARCHIVE:
            accepted = self._trigger_archive()
            reply = {"ok": True, "accepted": accepted, "busy": not accepted}
        elif cmd == IPC_CMD_OPEN_INDEX:
            self._spawn_ui("index")
            reply = {"ok": True}
        elif cmd == IPC_CMD_UNDO_LAST:
            accepted = self._trigger_undo_last()
            reply = {"ok": True, "accepted": accepted, "busy": not accepted}
        elif cmd == IPC_CMD_SHUTDOWN:
            reply = {"ok": True}
            self.user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
        else:
            reply = {"ok": False, "error": f"Unknown IPC command: {cmd}"}

        if "_reply_id" in payload or "_reply_path" in payload:
            write_ipc_reply(self.data_dir, payload, reply)
        return 1 if reply.get("ok") else 0

    def _wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        try:
            if msg == WM_HOTKEY:
                if wparam == HOTKEY_ID_INDEX:
                    self._spawn_ui("index")
                elif wparam == HOTKEY_ID_ARCHIVE:
                    self._trigger_archive()
                return 0

            if msg == WM_APP_NOTIFY:
                should_trim = False
                while True:
                    try:
                        title, body, flag, trim_after = self._notify_queue.get_nowait()
                    except queue.Empty:
                        break
                    self.show_notification(title, body, flag)
                    if trim_after:
                        should_trim = True
                if should_trim:
                    self.config = load_config(self.data_dir)
                    self._trim_memory()
                return 0

            if msg == WM_TRAYICON:
                event = lparam & 0xFFFF
                if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self._spawn_ui("index")
                elif event == WM_RBUTTONUP:
                    self._show_context_menu()
                elif event == NIN_BALLOONUSERCLICK:
                    self._spawn_ui("history")
                return 0

            if msg == WM_COPYDATA:
                return self._handle_copydata(lparam)

            if msg == self._taskbar_created_msg and self._taskbar_created_msg != 0:
                self._add_tray_icon()
                return 0

            if msg == WM_CLOSE:
                self.user32.DestroyWindow(hwnd)
                return 0

            if msg == WM_DESTROY:
                if self.hotkeys is not None:
                    self.hotkeys.unregister_all()
                self._remove_tray_icon()
                self.user32.PostQuitMessage(0)
                return 0
        except Exception as exc:
            # Never crash the native WndProc callback, but log for diagnostics
            _log_daemon_error(self.data_dir, f"wndproc(msg={msg})", exc)

        return self.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def run(self) -> int:
        cleanup_stale_ipc_replies(self.data_dir, max_age_seconds=60.0)

        # First-launch setup wizard if vault is not configured yet
        self.config = load_config(self.data_dir)
        if not is_vault_configured(self.config):
            self._spawn_ui("wizard", wait=True)
            self.config = load_config(self.data_dir)
            if not is_vault_configured(self.config):
                return 0

        # Refresh directory mapping once on startup (per spec)
        self._refresh_directories(prompt_on_ambiguous=True, notify_changes=False)

        self._load_tray_icon()

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = self.hinstance
        wc.lpszClassName = self.class_name
        atom = self.user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            err = ctypes.get_last_error()
            if err != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise OSError(f"RegisterClassExW failed with error {err}")

        self.hwnd = int(
            self.user32.CreateWindowExW(
                0,
                self.class_name,
                APP_NAME,
                0,
                0,
                0,
                0,
                0,
                None,
                None,
                self.hinstance,
                None,
            )
        )
        if not self.hwnd:
            raise OSError(f"CreateWindowExW failed with error {ctypes.get_last_error()}")

        self._add_tray_icon()
        self.hotkeys = HotkeyManager(hwnd=self.hwnd)
        ok, err = self._register_configured_hotkeys()
        if not ok:
            self.show_notification(f"{APP_NAME} - 快捷键冲突", err, NIIF_WARNING)
        elif not self.no_startup_notify:
            hk = self.config.get("hotkeys", {})
            self.show_notification(
                APP_NAME,
                f"已在后台运行。\n分类索引：{hk.get('index', 'Ctrl+Alt+K')}\n执行归档：{hk.get('archive', 'Ctrl+Alt+G')}",
                NIIF_INFO,
            )

        self._trim_memory()

        # Blocking event-driven Win32 message loop (0% idle CPU)
        msg = MSG()
        while self.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            self.user32.TranslateMessage(ctypes.byref(msg))
            self.user32.DispatchMessageW(ctypes.byref(msg))

        worker = self._worker_thread
        if worker is not None and worker.is_alive():
            worker.join(timeout=3.0)
        cleanup_stale_ipc_replies(self.data_dir, max_age_seconds=60.0)

        if self._owns_icon and self.hicon:
            self.user32.DestroyIcon(self.hicon)
        self.user32.UnregisterClassW(self.class_name, self.hinstance)
        return 0
