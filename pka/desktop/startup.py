"""Windows per-user startup (HKCU Run) and Desktop shortcut helpers.

Never requires administrator privileges.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from pka import APP_SLUG

_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_SHELL_FOLDERS_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"


def get_launch_command(data_dir: Path | None = None) -> str:
    """Build the command string used for Windows HKCU startup."""
    if getattr(sys, "frozen", False):
        cmd = f'"{Path(sys.executable).resolve()}"'
    else:
        exe = Path(sys.executable).resolve()
        pythonw = exe.with_name("pythonw.exe")
        runner = pythonw if pythonw.is_file() else exe
        main_script = Path(__file__).resolve().parents[2] / "main.py"
        cmd = f'"{runner}" "{main_script}"'
    if data_dir is not None:
        cmd += f' --data-dir "{data_dir}"'
    return cmd


def is_autostart_enabled(value_name: str = APP_SLUG) -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _rtype = winreg.QueryValueEx(key, value_name)
            return bool(val)
    except OSError:
        return False


def set_autostart(enabled: bool, command: str | None = None, value_name: str = APP_SLUG) -> tuple[bool, str]:
    """Enable or disable current-user Windows startup (no admin required)."""
    if sys.platform != "win32":
        return False, "仅支持 Windows 系统"
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            _RUN_REG_PATH,
            0,
            winreg.KEY_SET_VALUE | winreg.KEY_READ,
        ) as key:
            if enabled:
                cmd = command or get_launch_command()
                winreg.SetValueEx(key, value_name, 0, winreg.REG_SZ, cmd)
                return True, "已开启 Windows 开机自启动"
            try:
                winreg.DeleteValue(key, value_name)
            except FileNotFoundError:
                pass
            return True, "已关闭 Windows 开机自启动"
    except OSError as exc:
        return False, f"修改开机自启动设置失败：{exc}"


def get_desktop_dir() -> Path:
    """Resolve the real Windows Desktop path (supporting OneDrive Desktop redirection)."""
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _SHELL_FOLDERS_REG_PATH, 0, winreg.KEY_READ) as key:
                raw, _rtype = winreg.QueryValueEx(key, "Desktop")
                expanded = os.path.expandvars(str(raw))
                path = Path(expanded)
                if path.is_dir():
                    return path
        except OSError:
            pass
    return Path.home() / "Desktop"


def create_desktop_shortcut(
    target_path: Path,
    shortcut_name: str,
    icon_path: Path | None = None,
    working_dir: Path | None = None,
    description: str = "个人知识库轻量级自动归档助手",
) -> Path:
    """Create a Windows .lnk shortcut on the user's real Desktop."""
    desktop = get_desktop_dir()
    desktop.mkdir(parents=True, exist_ok=True)
    lnk_path = desktop / f"{shortcut_name}.lnk"
    work_dir = working_dir or target_path.parent
    icon = icon_path or target_path

    def _ps_escape(val: str) -> str:
        return val.replace("'", "''")

    script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{_ps_escape(str(lnk_path))}'); "
        f"$sc.TargetPath = '{_ps_escape(str(target_path))}'; "
        f"$sc.WorkingDirectory = '{_ps_escape(str(work_dir))}'; "
        f"$sc.IconLocation = '{_ps_escape(str(icon))},0'; "
        f"$sc.Description = '{_ps_escape(description)}'; "
        "$sc.Save()"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return lnk_path
