"""Pure-Python minimal Windows .ico generator (zero third-party image dependencies).

Generates a crisp multi-size 32-bit BGRA icon (16x16, 32x32, 48x48) suitable
for the Windows system tray, application windows, PyInstaller exe, and shortcuts.
"""

from __future__ import annotations

import struct
from pathlib import Path


def _draw_icon_pixels(size: int) -> bytearray:
    """Draw a clean rounded badge with a stylized archive/folder glyph in BGRA."""
    buf = bytearray(size * size * 4)

    def set_px(x: int, y: int, r: int, g: int, b: int, a: int = 255) -> None:
        if 0 <= x < size and 0 <= y < size:
            # ICO BMP data is stored bottom-up
            row = (size - 1 - y) * size * 4
            idx = row + x * 4
            if a >= 255:
                buf[idx] = b
                buf[idx + 1] = g
                buf[idx + 2] = r
                buf[idx + 3] = 255
            elif a > 0:
                alpha = a / 255.0
                inv = 1.0 - alpha
                buf[idx] = int(b * alpha + buf[idx] * inv)
                buf[idx + 1] = int(g * alpha + buf[idx + 1] * inv)
                buf[idx + 2] = int(r * alpha + buf[idx + 2] * inv)
                buf[idx + 3] = min(255, int(a + buf[idx + 3] * inv))

    radius = max(2.0, size * 0.22)
    margin = max(1, size // 16)
    x0, y0 = margin, margin
    x1, y1 = size - 1 - margin, size - 1 - margin

    # Rounded square deep indigo-blue background with subtle vertical gradient
    for y in range(size):
        t = y / max(1, size - 1)
        bg_r = int(42 + (24 - 42) * t)
        bg_g = int(104 + (72 - 104) * t)
        bg_b = int(214 + (176 - 214) * t)
        for x in range(size):
            if x < x0 or x > x1 or y < y0 or y > y1:
                continue
            dx = 0.0
            dy = 0.0
            if x < x0 + radius:
                dx = (x0 + radius) - x
            elif x > x1 - radius:
                dx = x - (x1 - radius)
            if y < y0 + radius:
                dy = (y0 + radius) - y
            elif y > y1 - radius:
                dy = y - (y1 - radius)
            if dx > 0 and dy > 0:
                dist = (dx * dx + dy * dy) ** 0.5
                if dist > radius + 0.5:
                    continue
                alpha = 255 if dist <= radius - 0.5 else int(255 * (radius + 0.5 - dist))
            else:
                alpha = 255
            set_px(x, y, bg_r, bg_g, bg_b, alpha)

    # White stylized folder / archive box in center
    fx0 = int(size * 0.22)
    fx1 = int(size * 0.78)
    fy_tab_top = int(size * 0.28)
    fy_body_top = int(size * 0.37)
    fy_bot = int(size * 0.74)
    tab_x1 = int(size * 0.48)

    for y in range(fy_tab_top, fy_bot + 1):
        for x in range(fx0, fx1 + 1):
            if y < fy_body_top and x > tab_x1:
                continue
            # Light crisp off-white folder body
            set_px(x, y, 245, 249, 255, 255)

    # Accent divider bar & downward archive arrow notch inside folder
    bar_y0 = int(size * 0.45)
    bar_y1 = max(bar_y0, int(size * 0.49))
    for y in range(bar_y0, bar_y1 + 1):
        for x in range(fx0 + max(1, size // 12), fx1 - max(1, size // 12) + 1):
            set_px(x, y, 52, 120, 226, 255)

    # Small teal checkmark/pill near lower center representing clean archiving
    cx = size // 2
    cy0 = int(size * 0.55)
    cy1 = int(size * 0.67)
    half_w = max(1, size // 10)
    for y in range(cy0, cy1 + 1):
        for x in range(cx - half_w, cx + half_w + 1):
            set_px(x, y, 36, 178, 134, 255)

    return buf


def _encode_bmp_entry(size: int) -> bytes:
    pixels = _draw_icon_pixels(size)
    # BITMAPINFOHEADER (40 bytes): height is 2 * size (XOR + AND masks)
    bih = struct.pack(
        "<IIIHHIIIIII",
        40,
        size,
        size * 2,
        1,
        32,
        0,
        len(pixels),
        0,
        0,
        0,
        0,
    )
    # AND mask: 1 bit per pixel, padded to 4-byte row boundary
    mask_row_bytes = ((size + 31) // 32) * 4
    and_mask = bytes(mask_row_bytes * size)
    return bih + bytes(pixels) + and_mask


def generate_ico_bytes(sizes: tuple[int, ...] = (16, 32, 48)) -> bytes:
    """Return raw bytes for a valid multi-resolution Windows .ico file."""
    entries = [(sz, _encode_bmp_entry(sz)) for sz in sizes]
    header = struct.pack("<HHH", 0, 1, len(entries))
    offset = 6 + 16 * len(entries)
    dir_parts: list[bytes] = []
    data_parts: list[bytes] = []
    for sz, blob in entries:
        dim = 0 if sz >= 256 else sz
        dir_parts.append(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(blob), offset))
        data_parts.append(blob)
        offset += len(blob)
    return header + b"".join(dir_parts) + b"".join(data_parts)


def ensure_app_icon(target_path: Path) -> Path:
    """Write ``app.ico`` if missing and return its path."""
    if not target_path.is_file():
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(generate_ico_bytes())
    return target_path
