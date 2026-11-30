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

_VK_TO_KEY_LABEL: dict[int, str] = {}
for _vk, _label in _KEY_NAME_TO_VK.values():
    _VK_TO_KEY_LABEL.setdefault(_vk, _label)

_SHIFTED_KEYSYM_TO_BASE: dict[str, str] = {
    "exclam": "1",
    "at": "2",
    "numbersign": "3",
    "dollar": "4",
    "percent": "5",
    "asciicircum": "6",
    "ampersand": "7",
    "asterisk": "8",
    "parenleft": "9",
    "parenright": "0",
    "underscore": "-",
    "plus": "=",
    "braceleft": "[",
    "braceright": "]",
    "colon": ";",
    "quotedbl": "'",
    "less": ",",
    "greater": ".",
    "question": "/",
    "bar": "\\",
    "asciitilde": "`",
}

_IGNORED_MODIFIER_KEYSYMS: set[str] = {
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
}

_IGNORED_MODIFIER_VKS: set[int] = {
    0x10,  # VK_SHIFT
    0x11,  # VK_CONTROL
    0x12,  # VK_MENU
    0x14,  # VK_CAPITAL
    0x5B,  # VK_LWIN
    0x5C,  # VK_RWIN
    0x90,  # VK_NUMLOCK
    0x91,  # VK_SCROLL
    0xA0,  # VK_LSHIFT
    0xA1,  # VK_RSHIFT
    0xA2,  # VK_LCONTROL
    0xA3,  # VK_RCONTROL
    0xA4,  # VK_LMENU
    0xA5,  # VK_RMENU
}


def get_current_win_modifiers() -> int:
    """Query live Windows modifier state via Win32 GetKeyState (immune to NumLock)."""
    if sys.platform != "win32":
        return 0
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetKeyState.argtypes = [ctypes.c_int]
    user32.GetKeyState.restype = ctypes.c_short
    mods = 0
    if user32.GetKeyState(0x11) & 0x8000:  # VK_CONTROL
        mods |= MOD_CONTROL
    if user32.GetKeyState(0x12) & 0x8000:  # VK_MENU (Alt)
        mods |= MOD_ALT
    if user32.GetKeyState(0x10) & 0x8000:  # VK_SHIFT
        mods |= MOD_SHIFT
    if (user32.GetKeyState(0x5B) & 0x8000) or (user32.GetKeyState(0x5C) & 0x8000):  # VK_LWIN / VK_RWIN
        mods |= MOD_WIN
    return mods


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


def format_tk_keysym(
    state: int,
    keysym: str,
    keycode: int | None = None,
    *,
    win_modifiers: int | None = None,
    platform: str | None = None,
) -> str | None:
    """Convert a Tkinter KeyPress event to a canonical hotkey string.

    - Returns ``None`` for pure modifier key presses or combos with no modifiers.
    - On Windows Tk 8.6, ``state & 0x0008`` is ``NumLock`` (NOT Alt); Alt is
      ``0x20000``. Prefer ``win_modifiers`` from :func:`get_current_win_modifiers`
      when recording interactively on Windows to also support ``Win`` combos.
    - When ``keycode`` (Win32 VK code) is supplied on Windows, resolves physical
      keys cleanly even when ``Shift`` transforms ``keysym`` (e.g. ``1`` -> ``!``).
    """
    plat = platform if platform is not None else sys.platform
    low = keysym.lower()
    if low in _IGNORED_MODIFIER_KEYSYMS:
        return None
    if plat == "win32" and keycode is not None and int(keycode) in _IGNORED_MODIFIER_VKS:
        return None

    mod_flags = 0
    if win_modifiers is not None:
        mod_flags = int(win_modifiers) & (MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_WIN)
    else:
        if state & 0x0004:
            mod_flags |= MOD_CONTROL
        if plat == "win32":
            # Windows Tk 8.6: Alt is 0x20000; 0x0008 is Mod1Mask (NumLock)!
            if state & 0x20000:
                mod_flags |= MOD_ALT
        else:
            if (state & 0x20000) or (state & 0x0008):
                mod_flags |= MOD_ALT
        if state & 0x0001:
            mod_flags |= MOD_SHIFT

    if mod_flags == 0:
        return None

    key_label: str | None = None
    if plat == "win32" and keycode is not None and int(keycode) in _VK_TO_KEY_LABEL:
        key_label = _VK_TO_KEY_LABEL[int(keycode)]
    elif low in _KEY_NAME_TO_VK:
        _vk, key_label = _KEY_NAME_TO_VK[low]
    elif low in _SHIFTED_KEYSYM_TO_BASE:
        base_key = _SHIFTED_KEYSYM_TO_BASE[low]
        _vk, key_label = _KEY_NAME_TO_VK[base_key]

    if not key_label:
        return None

    mod_labels = [label for flag, label in _CANONICAL_MOD_ORDER if mod_flags & flag]
    return "+".join(mod_labels + [key_label])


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
