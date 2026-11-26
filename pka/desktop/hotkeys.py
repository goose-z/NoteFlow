"""Native Windows global hotkeys via Win32 RegisterHotKey / UnregisterHotKey.

Strictly event-driven: no keyboard hooks, no global keylogging, no polling.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from dataclasses import dataclass

# Win32 Modifier flags
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

HOTKEY_ID_INDEX = 1
HOTKEY_ID_ARCHIVE = 2

ERROR_HOTKEY_ALREADY_REGISTERED = 1409

_MOD_NAME_TO_FLAG: dict[str, int] = {
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "alt": MOD_ALT,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
    "super": MOD_WIN,
    "meta": MOD_WIN,
}

_CANONICAL_MOD_ORDER: list[tuple[int, str]] = [
    (MOD_CONTROL, "Ctrl"),
    (MOD_ALT, "Alt"),
    (MOD_SHIFT, "Shift"),
    (MOD_WIN, "Win"),
]

_KEY_NAME_TO_VK: dict[str, tuple[int, str]] = {}
for _ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    _KEY_NAME_TO_VK[_ch.lower()] = (ord(_ch), _ch)
for _d in "0123456789":
    _KEY_NAME_TO_VK[_d] = (ord(_d), _d)
for _n in range(1, 13):
    _KEY_NAME_TO_VK[f"f{_n}"] = (0x6F + _n, f"F{_n}")

_EXTRA_KEYS: dict[str, tuple[int, str]] = {
    "space": (0x20, "Space"),
    "tab": (0x09, "Tab"),
    "insert": (0x2D, "Insert"),
    "ins": (0x2D, "Insert"),
    "delete": (0x2E, "Delete"),
    "del": (0x2E, "Delete"),
    "home": (0x24, "Home"),
    "end": (0x23, "End"),
    "pageup": (0x21, "PageUp"),
    "prior": (0x21, "PageUp"),
    "pagedown": (0x22, "PageDown"),
    "next": (0x22, "PageDown"),
    "up": (0x26, "Up"),
    "down": (0x28, "Down"),
    "left": (0x25, "Left"),
    "right": (0x27, "Right"),
    "minus": (0xBD, "-"),
    "-": (0xBD, "-"),
    "equal": (0xBB, "="),
    "=": (0xBB, "="),
    "bracketleft": (0xDB, "["),
    "[": (0xDB, "["),
    "bracketright": (0xDD, "]"),
    "]": (0xDD, "]"),
    "semicolon": (0xBA, ";"),
    ";": (0xBA, ";"),
    "apostrophe": (0xDE, "'"),
    "'": (0xDE, "'"),
    "comma": (0xBC, ","),
    ",": (0xBC, ","),
    "period": (0xBE, "."),
    ".": (0xBE, "."),
    "slash": (0xBF, "/"),
    "/": (0xBF, "/"),
    "backslash": (0xDC, "\\"),
    "\\": (0xDC, "\\"),
    "grave": (0xC0, "`"),
    "`": (0xC0, "`"),
}
_KEY_NAME_TO_VK.update(_EXTRA_KEYS)


@dataclass(frozen=True)
class ParsedHotkey:
    modifiers: int
    vk: int
    canonical: str


def parse_hotkey(combo: str) -> ParsedHotkey:
    """Parse a human-readable hotkey like ``Ctrl+Alt+K`` into Win32 flags + VK."""
    if not isinstance(combo, str) or not combo.strip():
        raise ValueError("快捷键不能为空")

    raw_parts = [part.strip() for part in combo.split("+") if part.strip()]
    if not raw_parts:
        raise ValueError("快捷键格式无效")

    mods = 0
    key_spec: tuple[int, str] | None = None

    for part in raw_parts:
        low = part.lower()
        if low in _MOD_NAME_TO_FLAG:
            mods |= _MOD_NAME_TO_FLAG[low]
        elif low in _KEY_NAME_TO_VK:
            if key_spec is not None:
                raise ValueError(f"快捷键「{combo}」不能包含多个主键")
            key_spec = _KEY_NAME_TO_VK[low]
        else:
            raise ValueError(f"不支持的按键：{part}")

    if key_spec is None:
        raise ValueError("快捷键必须包含一个主键（例如 K、G、F8）")

    vk, key_label = key_spec
    if mods == 0:
        raise ValueError("全局快捷键必须至少包含一个修饰键（Ctrl / Alt / Shift / Win）")

    mod_labels = [label for flag, label in _CANONICAL_MOD_ORDER if mods & flag]
    canonical = "+".join(mod_labels + [key_label])
    return ParsedHotkey(modifiers=mods, vk=vk, canonical=canonical)


def format_tk_keysym(state: int, keysym: str) -> str | None:
    """Convert a Tkinter KeyPress event ``(state, keysym)`` to a canonical hotkey string.

    Returns None for pure modifier key presses (Control_L, Alt_L, etc.).
    """
    low = keysym.lower()
    if low in {
        "control_l",
        "control_r",
        "alt_l",
        "alt_r",
        "shift_l",
        "shift_r",
        "win_l",
        "win_r",
        "super_l",
        "super_r",
        "meta_l",
        "meta_r",
        "caps_lock",
        "num_lock",
        "scroll_lock",
    }:
        return None

    mods: list[str] = []
    # Windows Tk state bitmasks: Shift=0x0001, Control=0x0004, Alt=0x20000 (or 0x0008 on some builds)
    if state & 0x0004:
        mods.append("Ctrl")
    if (state & 0x20000) or (state & 0x0008):
        mods.append("Alt")
    if state & 0x0001:
        mods.append("Shift")

    if not mods:
        return None

    if low not in _KEY_NAME_TO_VK:
        return None

    _vk, key_label = _KEY_NAME_TO_VK[low]
    return "+".join(mods + [key_label])


class HotkeyManager:
    """Manages Win32 global hotkey registration with rollback-safe updates."""

    def __init__(self, hwnd: int | None = None) -> None:
        self.hwnd = hwnd
        self._registered: dict[int, ParsedHotkey] = {}
        self._user32 = None
        if sys.platform == "win32":
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
            user32.RegisterHotKey.restype = wintypes.BOOL
            user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.UnregisterHotKey.restype = wintypes.BOOL
            self._user32 = user32

    @property
    def registered_hotkeys(self) -> dict[int, str]:
        return {hid: parsed.canonical for hid, parsed in self._registered.items()}

    def _win_register(self, hotkey_id: int, parsed: ParsedHotkey) -> tuple[bool, int]:
        if self._user32 is None:
            return True, 0
        ok = bool(
            self._user32.RegisterHotKey(
                self.hwnd,
                hotkey_id,
                parsed.modifiers | MOD_NOREPEAT,
                parsed.vk,
            )
        )
        if ok:
            return True, 0
        return False, ctypes.get_last_error()

    def _win_unregister(self, hotkey_id: int) -> None:
        if self._user32 is not None:
            self._user32.UnregisterHotKey(self.hwnd, hotkey_id)

    def register_single(self, hotkey_id: int, combo: str) -> tuple[bool, str]:
        try:
            parsed = parse_hotkey(combo)
        except ValueError as exc:
            return False, str(exc)

        ok, err = self._win_register(hotkey_id, parsed)
        if not ok:
            if err == ERROR_HOTKEY_ALREADY_REGISTERED:
                return False, f"快捷键 {parsed.canonical} 已被其他程序或系统占用"
            return False, f"快捷键 {parsed.canonical} 注册失败（系统错误码 {err}）"

        self._registered[hotkey_id] = parsed
        return True, ""

    def unregister_all(self) -> None:
        for hid in list(self._registered.keys()):
            self._win_unregister(hid)
        self._registered.clear()

    def apply_pair(self, index_combo: str, archive_combo: str) -> tuple[bool, str, dict[str, str]]:
        """Atomically register both hotkeys; restore previous hotkeys on any conflict."""
        try:
            new_index = parse_hotkey(index_combo)
            new_archive = parse_hotkey(archive_combo)
        except ValueError as exc:
            return False, str(exc), {}

        if new_index.modifiers == new_archive.modifiers and new_index.vk == new_archive.vk:
            return False, "分类索引快捷键与文件归档快捷键不能相同", {}

        previous = dict(self._registered)
        self.unregister_all()

        ok1, err1 = self._win_register(HOTKEY_ID_INDEX, new_index)
        if not ok1:
            self._restore(previous)
            reason = (
                f"分类索引快捷键 {new_index.canonical} 已被其他程序或系统占用，已保留原快捷键"
                if err1 == ERROR_HOTKEY_ALREADY_REGISTERED
                else f"分类索引快捷键 {new_index.canonical} 注册失败（错误码 {err1}），已保留原快捷键"
            )
            return False, reason, {}

        ok2, err2 = self._win_register(HOTKEY_ID_ARCHIVE, new_archive)
        if not ok2:
            self._win_unregister(HOTKEY_ID_INDEX)
            self._restore(previous)
            reason = (
                f"归档快捷键 {new_archive.canonical} 已被其他程序或系统占用，已保留原快捷键"
                if err2 == ERROR_HOTKEY_ALREADY_REGISTERED
                else f"归档快捷键 {new_archive.canonical} 注册失败（错误码 {err2}），已保留原快捷键"
            )
            return False, reason, {}

        self._registered[HOTKEY_ID_INDEX] = new_index
        self._registered[HOTKEY_ID_ARCHIVE] = new_archive
        return True, "", {"index": new_index.canonical, "archive": new_archive.canonical}

    def _restore(self, previous: dict[int, ParsedHotkey]) -> None:
        self._registered.clear()
        for hid, parsed in previous.items():
            ok, _err = self._win_register(hid, parsed)
            if ok:
                self._registered[hid] = parsed
