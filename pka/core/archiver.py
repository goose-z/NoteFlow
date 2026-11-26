"""Safe, on-demand Markdown batch archiving engine.

Safety guarantees:
- Only scans the first level (root) of the configured vault; never recurses.
- Only touches `.md` files with a leading 4-digit category code.
- Never overwrites existing files at the destination (adds ` (1)`, ` (2)`, ...).
- Never modifies Markdown file content; moves via atomic OS rename where possible.
- Detects exclusive file locks and in-progress writes, skipping busy files safely.
- Detects risky standard Markdown relative links (e.g. `./img.png`) that would break
  when moving from root into a subfolder, and skips/warns per safety policy.
"""

from __future__ import annotations

import ctypes
import errno
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from pka.core.history import HistoryStore, append_archive_log, save_last_run

# Filename patterns
_CODE_WITH_SPACE_RE = re.compile(r"^(\d{4})([ \t]+)(.*)$")
_CODE_NO_SPACE_RE = re.compile(r"^(\d{4})([^\d\-_./\\].*)$")

# Link detection patterns (used ONLY on matched candidate files at archive time)
_FENCED_CODE_RE = re.compile(r"(^|\n)[ \t]{0,3}(`{3,}|~{3,})[^\n]*\n.*?\n[ \t]{0,3}\2[ \t]*(?=\n|$)", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\n]+)\)")
_WIKILINK_RE = re.compile(r"!?\[\[([^\]\n]+)\]\]")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")

# Win32 constants for exclusive-access probe
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_BUSY_WIN_ERRORS = {5, 32, 33}  # ACCESS_DENIED, SHARING_VIOLATION, LOCK_VIOLATION


@dataclass
class ArchiveItemResult:
    original_name: str
    source_path: str
    code: str
    status: str  # "success" | "failed"
    final_name: str = ""
    target_path: str = ""
    parent_dir: str = ""
    sub_dir: str = ""
    renamed_for_conflict: bool = False
    error_code: str = ""
    reason: str = ""
    warning: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ArchiveRunResult:
    timestamp: str
    vault_path: str
    batch_id: str | None = None
    succeeded: list[ArchiveItemResult] = field(default_factory=list)
    failed: list[ArchiveItemResult] = field(default_factory=list)
    ignored_count: int = 0

    @property
    def total_processed(self) -> int:
        return len(self.succeeded) + len(self.failed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "vault_path": self.vault_path,
            "batch_id": self.batch_id,
            "succeeded": [item.to_dict() for item in self.succeeded],
            "failed": [item.to_dict() for item in self.failed],
            "ignored_count": self.ignored_count,
        }


def parse_note_filename(filename: str, known_codes: set[str]) -> tuple[str | None, str]:
    """Parse leading 4-digit category code from a root ``.md`` filename.

    Returns ``(code, cleaned_filename)``.
    Returns ``(None, filename)`` when the file should be ignored (not a ``.md`` file
    or no 4-digit category prefix).
    Returns ``(code, "")`` when stripping the prefix leaves an empty title.
    """
    if not filename.lower().endswith(".md"):
        return None, filename

    stem = filename[:-3]
    ext = filename[-3:]

    m_space = _CODE_WITH_SPACE_RE.match(stem)
    if m_space:
        code = m_space.group(1)
        remainder = m_space.group(3).strip()
        if not remainder:
            return code, ""
        return code, f"{remainder}{ext}"

    if len(stem) == 4 and stem.isdigit() and stem in known_codes:
        return stem, ""

    m_tight = _CODE_NO_SPACE_RE.match(stem)
    if m_tight and m_tight.group(1) in known_codes:
        code = m_tight.group(1)
        remainder = m_tight.group(2).strip()
        if not remainder:
            return code, ""
        return code, f"{remainder}{ext}"

    return None, filename


def _probe_exclusive_access(file_path: Path) -> tuple[bool, str]:
    """Check whether another process currently holds an open handle to ``file_path``."""
    if sys.platform == "win32":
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
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        handle = kernel32.CreateFileW(
            str(file_path),
            _GENERIC_READ | _GENERIC_WRITE,
            0,  # dwShareMode = 0 -> requires exclusive access
            None,
            _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            if err in _BUSY_WIN_ERRORS:
                return False, "文件正在被其他程序占用，请先保存并关闭占用程序后重试"
            return False, f"文件暂时无法安全访问（系统错误码 {err}）"
        kernel32.CloseHandle(handle)
        return True, ""

    # Non-Windows fallback (for unit tests on Linux/macOS)
    try:
        with open(file_path, "r+b"):
            return True, ""
    except OSError as exc:
        return False, f"文件无法安全访问：{exc}"


def check_file_ready(
    file_path: Path,
    stability_delay: float = 0.12,
    recent_mtime_guard: float = 0.0,
) -> tuple[bool, str]:
    """Verify the file is neither exclusively locked nor actively being written."""
    if not file_path.is_file():
        return False, "文件不存在或已被移动"

    ok, reason = _probe_exclusive_access(file_path)
    if not ok:
        return False, reason

    try:
        st1 = file_path.stat()
    except OSError as exc:
        return False, f"无法读取文件状态：{exc}"

    if recent_mtime_guard > 0 and (time.time() - st1.st_mtime) < recent_mtime_guard:
        # Wait at least stability_delay to confirm the write has settled
        wait = max(stability_delay, 0.15)
    else:
        wait = stability_delay

    if wait > 0:
        time.sleep(wait)
        try:
            st2 = file_path.stat()
        except OSError as exc:
            return False, f"文件状态检查失败：{exc}"
        if st1.st_size != st2.st_size or st1.st_mtime_ns != st2.st_mtime_ns:
            return False, "文件正在写入或尚未保存完成，已跳过，请保存完成后重试"

        ok2, reason2 = _probe_exclusive_access(file_path)
        if not ok2:
            return False, reason2

    return True, ""


def _clean_md_target(raw_target: str) -> str:
    target = raw_target.strip()
    if target.startswith("<") and ">" in target:
        target = target[1 : target.index(">")].strip()
    else:
        # Strip optional title like: path/to/img.png "title"
        parts = target.split(None, 1)
        target = parts[0] if parts else ""
    # Strip anchor/query
    for sep in ("#", "?"):
        if sep in target:
            target = target.split(sep, 1)[0]
    return target.strip()


def inspect_markdown_links(file_path: Path, vault_path: Path) -> list[str]:
    """Inspect a candidate Markdown file for relative links that would break on move.

    - Standard Obsidian wikilinks like ``[[Note]]``, ``![[img.png]]``, and
      ``![[99 附件资源/图片/a.png]]`` resolve vault-wide in Obsidian and are SAFE.
    - Explicit relative wikilinks (``[[./foo]]``, ``![[../a.png]]``) and standard
      Markdown relative links/images (``[text](./foo.md)``, ``![img](99 附件资源/图片/a.png)``)
      are flagged as risky because moving from vault root to depth-2 breaks relative resolution.
    """
    try:
        text = file_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []

    # Ignore code blocks and inline code spans to avoid false positives
    cleaned = _FENCED_CODE_RE.sub("\n", text)
    cleaned = _INLINE_CODE_RE.sub("", cleaned)

    risky: list[str] = []
    seen: set[str] = set()

    for match in _MD_LINK_RE.finditer(cleaned):
        raw_target = _clean_md_target(match.group(1))
        if not raw_target or raw_target.startswith("#") or raw_target.startswith("/"):
            continue
        if _SCHEME_RE.match(raw_target):
            continue

        decoded = unquote(raw_target)
        is_explicit_relative = decoded.startswith("./") or decoded.startswith("../") or decoded.startswith(".\\") or decoded.startswith("..\\")
        has_subpath = ("/" in decoded) or ("\\" in decoded)
        exists_at_root = False
        try:
            exists_at_root = (vault_path / decoded).exists()
        except OSError:
            exists_at_root = False

        if is_explicit_relative or has_subpath or exists_at_root:
            if decoded not in seen:
                seen.add(decoded)
                risky.append(decoded)

    for match in _WIKILINK_RE.finditer(cleaned):
        inner = match.group(1).strip()
        target = inner.split("|", 1)[0].split("#", 1)[0].strip()
        if target.startswith("./") or target.startswith("../") or target.startswith(".\\") or target.startswith("..\\"):
            if target not in seen:
                seen.add(target)
                risky.append(target)

    return risky


def resolve_unique_target(target_dir: Path, desired_name: str) -> tuple[Path, bool]:
    """Return a non-colliding path in ``target_dir``, adding `` (1)``, `` (2)`` if needed."""
    candidate = target_dir / desired_name
    if not candidate.exists():
        return candidate, False

    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        alt = target_dir / f"{stem} ({counter}){suffix}"
        if not alt.exists():
            return alt, True
        counter += 1


def safe_move_no_overwrite(src: Path, dst: Path) -> None:
    """Move ``src`` to ``dst`` without EVER overwriting an existing destination file.

    On same volume, ``os.rename`` updates the NTFS entry atomically without touching
    file contents, and raises ``FileExistsError`` if ``dst`` already exists on Windows.
    """
    if dst.exists():
        raise FileExistsError(f"Destination already exists: {dst}")

    try:
        os.rename(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        # Cross-volume safe fallback (never overwrites)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(str(dst), flags)
        try:
            with os.fdopen(fd, "wb") as out_f, open(src, "rb") as in_f:
                while True:
                    chunk = in_f.read(65536)
                    if not chunk:
                        break
                    out_f.write(chunk)
                out_f.flush()
                os.fsync(out_f.fileno())
        except Exception:
            try:
                dst.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        if dst.stat().st_size != src.stat().st_size:
            dst.unlink(missing_ok=True)
            raise IOError("Cross-device copy verification failed; original file kept intact.")
        src.unlink()


def archive_vault_root(
    config: dict[str, Any],
    data_dir: Path,
    stability_delay: float = 0.12,
) -> ArchiveRunResult:
    """Scan only the root layer of the vault and batch-archive matching ``.md`` files."""
    timestamp = datetime.now().isoformat(timespec="seconds")
    vault_str = config.get("vault_path", "")
    vault_path = Path(vault_str) if vault_str else Path("")
    result = ArchiveRunResult(timestamp=timestamp, vault_path=str(vault_path))

    if not vault_str or not vault_path.is_dir():
        result.failed.append(
            ArchiveItemResult(
                original_name="",
                source_path=vault_str,
                code="",
                status="failed",
                error_code="VAULT_MISSING",
                reason="知识库目录不存在或尚未配置，请先在设置中指定有效的知识库路径",
            )
        )
        save_last_run(result.to_dict(), data_dir)
        append_archive_log(result.to_dict(), data_dir)
        return result

    categories: dict[str, dict[str, Any]] = config.get("categories", {})
    known_codes = set(categories.keys()) | set(config.get("used_codes", []))
    link_policy = config.get("options", {}).get("relative_link_policy", "warn_and_skip")

    try:
        entries = sorted(
            (e for e in os.scandir(vault_path) if e.is_file(follow_symlinks=False)),
            key=lambda e: e.name.casefold(),
        )
    except OSError as exc:
        result.failed.append(
            ArchiveItemResult(
                original_name="",
                source_path=str(vault_path),
                code="",
                status="failed",
                error_code="SCAN_ERROR",
                reason=f"无法扫描知识库根目录：{exc}",
            )
        )
        save_last_run(result.to_dict(), data_dir)
        append_archive_log(result.to_dict(), data_dir)
        return result

    for entry in entries:
        filename = entry.name
        src_path = Path(entry.path)
        code, cleaned_name = parse_note_filename(filename, known_codes)
        if code is None:
            result.ignored_count += 1
            continue

        if not cleaned_name:
            result.failed.append(
                ArchiveItemResult(
                    original_name=filename,
                    source_path=str(src_path),
                    code=code,
                    status="failed",
                    error_code="EMPTY_TITLE",
                    reason=f"去除编号 {code} 后文件名为空，已跳过并保留原文件",
                )
            )
            continue

        cat_info = categories.get(code)
        if not isinstance(cat_info, dict):
            result.failed.append(
                ArchiveItemResult(
                    original_name=filename,
                    source_path=str(src_path),
                    code=code,
                    status="failed",
                    error_code="INVALID_CODE",
                    reason=f"分类编号 {code} 不存在，未移动文件",
                )
            )
            continue

        if cat_info.get("status") != "active":
            old_label = f"{cat_info.get('parent_dir', '')} / {cat_info.get('sub_dir', '')}".strip(" /")
            result.failed.append(
                ArchiveItemResult(
                    original_name=filename,
                    source_path=str(src_path),
                    code=code,
                    status="failed",
                    error_code="RETIRED_CODE",
                    parent_dir=cat_info.get("parent_dir", ""),
                    sub_dir=cat_info.get("sub_dir", ""),
                    reason=f"分类编号 {code} 已停用（原分类：{old_label}），未移动文件",
                )
            )
            continue

        parent_dir = cat_info["parent_dir"]
        sub_dir = cat_info["sub_dir"]
        target_dir = vault_path / parent_dir / sub_dir
        if not target_dir.is_dir():
            result.failed.append(
                ArchiveItemResult(
                    original_name=filename,
                    source_path=str(src_path),
                    code=code,
                    status="failed",
                    error_code="TARGET_DIR_MISSING",
                    parent_dir=parent_dir,
                    sub_dir=sub_dir,
                    reason=f"目标分类目录不存在（{parent_dir}\\{sub_dir}），请先刷新目录结构",
                )
            )
            continue

        ready, busy_reason = check_file_ready(src_path, stability_delay=stability_delay)
        if not ready:
            err_code = "FILE_WRITING" if "写入" in busy_reason else "FILE_BUSY"
            result.failed.append(
                ArchiveItemResult(
                    original_name=filename,
                    source_path=str(src_path),
                    code=code,
                    status="failed",
                    error_code=err_code,
                    parent_dir=parent_dir,
                    sub_dir=sub_dir,
                    reason=busy_reason,
                )
            )
            continue

        risky_links = inspect_markdown_links(src_path, vault_path)
        warning_text = ""
        if risky_links:
            preview = "、".join(risky_links[:3])
            if len(risky_links) > 3:
                preview += f" 等 {len(risky_links)} 处"
            if link_policy == "warn_and_skip":
                result.failed.append(
                    ArchiveItemResult(
                        original_name=filename,
                        source_path=str(src_path),
                        code=code,
                        status="failed",
                        error_code="RELATIVE_LINK_RISK",
                        parent_dir=parent_dir,
                        sub_dir=sub_dir,
                        reason=(
                            f"检测到相对路径引用（{preview}），移动后可能导致引用失效，"
                            "已优先保留原文件（建议改用 Obsidian 双链 ![[...]] / [[...]]）"
                        ),
                    )
                )
                continue
            warning_text = f"包含相对路径引用（{preview}），请检查移动后引用是否正常"

        # Perform non-overwriting move with collision retry
        moved_path: Path | None = None
        renamed_conflict = False
        last_exc: Exception | None = None
        for _ in range(5):
            dst_path, conflict = resolve_unique_target(target_dir, cleaned_name)
            try:
                safe_move_no_overwrite(src_path, dst_path)
                moved_path = dst_path
                renamed_conflict = conflict
                break
            except FileExistsError as exc:
                last_exc = exc
                continue
            except OSError as exc:
                last_exc = exc
                break

        if moved_path is None:
            result.failed.append(
                ArchiveItemResult(
                    original_name=filename,
                    source_path=str(src_path),
                    code=code,
                    status="failed",
                    error_code="MOVE_ERROR",
                    parent_dir=parent_dir,
                    sub_dir=sub_dir,
                    reason=f"移动文件失败：{last_exc}",
                )
            )
            continue

        result.succeeded.append(
            ArchiveItemResult(
                original_name=filename,
                final_name=moved_path.name,
                source_path=str(src_path),
                target_path=str(moved_path),
                code=code,
                parent_dir=parent_dir,
                sub_dir=sub_dir,
                status="success",
                renamed_for_conflict=renamed_conflict,
                warning=warning_text,
            )
        )

    if result.succeeded:
        max_batches = int(config.get("options", {}).get("max_history_batches", 50))
        store = HistoryStore(data_dir, max_batches=max_batches)
        batch = store.record_batch(
            vault_path=str(vault_path),
            items=[item.to_dict() for item in result.succeeded],
            timestamp=timestamp,
        )
        result.batch_id = batch["batch_id"]

    save_last_run(result.to_dict(), data_dir)
    append_archive_log(result.to_dict(), data_dir)
    return result
