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
import stat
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
_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_TRAILING_TITLE_RE = re.compile(r"""\s+(?:"[^"]*"|'[^']*')$""")
_REF_DEF_RE = re.compile(r"^[ \t]{0,3}\[([^\]]+)\]:[ \t]*([^\n]+)$", re.MULTILINE)
_IMAGE_REF_USE_RE = re.compile(r"!\[[^\]]*\]\[([^\]]*)\]")
_LINK_REF_USE_RE = re.compile(r"(?<!!)\[([^\]]+)\]\[([^\]]*)\]")
_HTML_IMG_SRC_RE = re.compile(
    r"""<img\b[^>]*?\bsrc\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"'=<>`]+))""",
    re.IGNORECASE,
)
_HTML_A_HREF_RE = re.compile(
    r"""<a\b[^>]*?\bhref\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"'=<>`]+))""",
    re.IGNORECASE,
)
_WIKILINK_RE = re.compile(r"(!?)\[\[([^\]\n]+)\]\]")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")

# Win32 constants for exclusive-access probe
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_DELETE_ACCESS = 0x00010000
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_WIN_ERROR_ACCESS_DENIED = 5
_BUSY_WIN_ERRORS = {32, 33}  # SHARING_VIOLATION, LOCK_VIOLATION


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


def _is_windows_readonly(file_path: Path) -> bool:
    """Return True if ``file_path`` carries the Windows FILE_ATTRIBUTE_READONLY flag."""
    if sys.platform != "win32":
        return False
    try:
        attrs = getattr(os.stat(file_path), "st_file_attributes", 0)
        return bool(attrs & stat.FILE_ATTRIBUTE_READONLY)
    except OSError:
        return False


def _probe_exclusive_access_detail(file_path: Path) -> tuple[bool, str, str]:
    """Check whether another process currently holds an open handle to ``file_path``.

    Returns ``(ok, error_code, reason)``.
    - For Windows read-only files (``FILE_ATTRIBUTE_READONLY``), falls back to an
      exclusive ``GENERIC_READ | DELETE`` (``dwShareMode=0``) probe so unheld
      read-only notes can archive while preserving their read-only attribute and
      locked read-only notes are still reliably caught as ``FILE_BUSY``.
    - Non-readonly ``ERROR_ACCESS_DENIED`` (5) is reported accurately as
      ``FILE_ACCESS_DENIED`` instead of misleadingly claiming file lock/busy.
    """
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
        if handle != _INVALID_HANDLE_VALUE:
            kernel32.CloseHandle(handle)
            return True, "", ""

        err = ctypes.get_last_error()
        if err == _WIN_ERROR_ACCESS_DENIED and _is_windows_readonly(file_path):
            ro_handle = kernel32.CreateFileW(
                str(file_path),
                _GENERIC_READ | _DELETE_ACCESS,
                0,  # dwShareMode = 0 -> still detects any open reader/writer handle
                None,
                _OPEN_EXISTING,
                _FILE_ATTRIBUTE_NORMAL,
                None,
            )
            if ro_handle != _INVALID_HANDLE_VALUE:
                kernel32.CloseHandle(ro_handle)
                return True, "", ""
            err = ctypes.get_last_error()

        if err in _BUSY_WIN_ERRORS:
            return False, "FILE_BUSY", "文件正在被其他程序占用，请先保存并关闭占用程序后重试"
        if err == _WIN_ERROR_ACCESS_DENIED:
            return False, "FILE_ACCESS_DENIED", "没有访问该文件的权限（系统错误码 5），请检查文件或目录权限设置"
        return False, "FILE_ACCESS_ERROR", f"文件暂时无法安全访问（系统错误码 {err}）"

    # Non-Windows fallback (for unit tests on Linux/macOS)
    try:
        with open(file_path, "r+b"):
            return True, "", ""
    except PermissionError as exc:
        try:
            mode = os.stat(file_path).st_mode
            if not (mode & stat.S_IWUSR):
                with open(file_path, "rb"):
                    return True, "", ""
        except OSError:
            pass
        return False, "FILE_ACCESS_DENIED", f"没有访问该文件的权限：{exc}"
    except OSError as exc:
        return False, "FILE_ACCESS_ERROR", f"文件无法安全访问：{exc}"


def _probe_exclusive_access(file_path: Path) -> tuple[bool, str]:
    """Compatibility wrapper returning ``(ok, reason)``."""
    ok, _err_code, reason = _probe_exclusive_access_detail(file_path)
    return ok, reason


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


def _norm_path_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path.resolve(strict=False))))


@dataclass(frozen=True)
class _ExtractedLink:
    raw_target: str
    display_target: str
    kind: str  # md_link | md_image | ref_def | ref_image | html_img | html_a | wikilink | wiki_embed
    allow_implicit_md: bool
    is_conventional_wikilink: bool = False


@dataclass(frozen=True)
class _TargetResolution:
    state: str  # "EXISTS" | "MISSING" | "UNKNOWN"
    path: Path | None = None
    reason: str = ""


@dataclass
class _CandidateLinkReport:
    unknown_reasons: list[str] = field(default_factory=list)
    policy_reasons: list[str] = field(default_factory=list)
    inbound_targets: list[tuple[str, str]] = field(default_factory=list)  # [(target_src_norm_key, display)]
    missing_local_links: list[_ExtractedLink] = field(default_factory=list)
    missing_vault_wikilinks: list[_ExtractedLink] = field(default_factory=list)
    short_wikilinks: list[_ExtractedLink] = field(default_factory=list)


def _read_markdown_text(file_path: Path) -> tuple[str | None, str]:
    """Read Markdown bytes and decode strictly (UTF-16 BOM / UTF-8-SIG / UTF-8 / GB18030)."""
    try:
        raw = file_path.read_bytes()
    except OSError as exc:
        return None, f"无法读取文件内容以检查链接：{exc}"

    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ("utf-16",)
    else:
        if b"\x00" in raw:
            return None, "文件包含不可解析的二进制数据（非有效文本），为安全起见已跳过归档"
        encodings = ("utf-8-sig", "utf-8", "gb18030")

    for enc in encodings:
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        if "\x00" in text:
            return None, "文件解码后包含空字节（非有效 Markdown 文本），为安全起见已跳过归档"
        return text, ""

    return None, "文件编码无法可靠解析（非 UTF-8 / GB18030 文本），为安全起见已跳过归档"


def _strip_inline_code(text: str) -> str:
    """Strip CommonMark single- and multi-backtick inline code spans in linear time."""
    n = len(text)
    out: list[str] = []
    i = 0
    while i < n:
        if text[i] != "`":
            out.append(text[i])
            i += 1
            continue
        run_end = i
        while run_end < n and text[run_end] == "`":
            run_end += 1
        tick_len = run_end - i

        # Search for matching exact-length closing backtick run without crossing blank lines
        search = run_end
        closed_at = -1
        while search < n:
            if text[search] == "\n" and search + 1 < n and text[search + 1] == "\n":
                break
            if text[search] == "`":
                cand_end = search
                while cand_end < n and text[cand_end] == "`":
                    cand_end += 1
                if cand_end - search == tick_len:
                    closed_at = cand_end
                    break
                search = cand_end
            else:
                search += 1

        if closed_at != -1:
            out.append(" ")
            i = closed_at
        else:
            out.append(text[i:run_end])
            i = run_end
    return "".join(out)


def _strip_non_link_markdown(text: str) -> str:
    """Remove leading YAML frontmatter, fenced code blocks (including empty ones),
    HTML comments, and inline code spans before scanning for links."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    # Strip leading YAML frontmatter if properly closed
    if lines and lines[0].strip() == "---":
        for idx in range(1, len(lines)):
            if lines[idx].strip() in ("---", "..."):
                lines = lines[idx + 1 :]
                break

    # Line-by-line fenced code block removal (handles ``` and ~~~ and empty code blocks)
    kept_lines: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in lines:
        if not in_fence:
            m_open = _FENCE_OPEN_RE.match(line)
            if m_open:
                marker = m_open.group(1)
                info = m_open.group(2)
                # CommonMark: backtick fence info strings cannot contain backticks
                if marker[0] == "`" and "`" in info:
                    kept_lines.append(line)
                else:
                    in_fence = True
                    fence_char = marker[0]
                    fence_len = len(marker)
            else:
                kept_lines.append(line)
        else:
            stripped = line.lstrip(" \t")
            indent = len(line) - len(stripped)
            if (
                indent <= 3
                and stripped.startswith(fence_char * fence_len)
                and stripped.rstrip(" \t").strip(fence_char) == ""
            ):
                in_fence = False
                fence_char = ""
                fence_len = 0

    body = "\n".join(kept_lines)
    body = _HTML_COMMENT_RE.sub("", body)
    body = _strip_inline_code(body)
    return body


def _clean_md_target(raw_target: str) -> str:
    target = raw_target.strip()
    if not target:
        return ""
    if target.startswith("<") and ">" in target:
        target = target[1 : target.index(">")].strip()
    else:
        target = _TRAILING_TITLE_RE.sub("", target).strip()
    for sep in ("#", "?"):
        if sep in target:
            target = target.split(sep, 1)[0]
    return target.strip()


def _is_ignored_non_local_target(raw_target: str) -> bool:
    if not raw_target or raw_target.startswith("#") or raw_target.startswith("/"):
        return True
    if _SCHEME_RE.match(raw_target):
        return True
    return False


def _iter_inline_md_links(cleaned: str) -> list[_ExtractedLink]:
    """Extract inline Markdown links/images while supporting balanced parentheses in paths."""
    links: list[_ExtractedLink] = []
    n = len(cleaned)
    i = 0
    while i < n:
        if cleaned[i] != "[":
            i += 1
            continue
        # Skip escaped \[ or wikilinks [[...]]
        if i > 0 and cleaned[i - 1] == "\\":
            i += 1
            continue
        if (i + 1 < n and cleaned[i + 1] == "[") or (i > 0 and cleaned[i - 1] == "["):
            i += 1
            continue

        is_image = i > 0 and cleaned[i - 1] == "!" and not (i > 1 and cleaned[i - 2] == "\\")

        # Find matching ']' (allowing nested brackets such as [![alt](img.png)](link.md))
        bracket_depth = 1
        j = i + 1
        has_nested_bracket = False
        while j < n and bracket_depth > 0:
            ch = cleaned[j]
            if ch == "\\" and j + 1 < n:
                j += 2
                continue
            if ch == "\n" and j + 1 < n and cleaned[j + 1] == "\n":
                break
            if ch == "[":
                bracket_depth += 1
                has_nested_bracket = True
            elif ch == "]":
                bracket_depth -= 1
                if bracket_depth == 0:
                    break
            j += 1

        if bracket_depth != 0 or j + 1 >= n or cleaned[j + 1] != "(":
            i += 1
            continue

        # Parse (...) destination with balanced parentheses or <...> destination
        k = j + 2
        while k < n and cleaned[k] in (" ", "\t"):
            k += 1

        raw_dest = ""
        found_close = False
        if k < n and cleaned[k] == "<":
            gt = cleaned.find(">", k + 1)
            nl = cleaned.find("\n", k + 1)
            if gt != -1 and (nl == -1 or gt < nl):
                # Advance to closing ')' on the same line
                close_p = cleaned.find(")", gt + 1)
                if close_p != -1 and (nl == -1 or close_p < nl):
                    raw_dest = cleaned[k : gt + 1]
                    k = close_p
                    found_close = True
        else:
            paren_depth = 1
            quote_char = ""
            start_k = k
            while k < n:
                ch = cleaned[k]
                if ch == "\n":
                    break
                if ch == "\\" and k + 1 < n:
                    k += 2
                    continue
                if quote_char:
                    if ch == quote_char:
                        quote_char = ""
                    k += 1
                    continue
                if ch in ('"', "'") and k > start_k and cleaned[k - 1] in (" ", "\t"):
                    quote_char = ch
                    k += 1
                    continue
                if ch == "(":
                    paren_depth += 1
                elif ch == ")":
                    paren_depth -= 1
                    if paren_depth == 0:
                        raw_dest = cleaned[start_k:k]
                        found_close = True
                        break
                k += 1

        if found_close:
            cleaned_target = _clean_md_target(raw_dest)
            if not _is_ignored_non_local_target(cleaned_target):
                decoded = unquote(cleaned_target)
                links.append(
                    _ExtractedLink(
                        raw_target=decoded,
                        display_target=decoded,
                        kind="md_image" if is_image else "md_link",
                        allow_implicit_md=not is_image,
                    )
                )
            i = (i + 1) if has_nested_bracket else (k + 1)
        else:
            i += 1

    return links


def _extract_markdown_links(cleaned: str) -> list[_ExtractedLink]:
    """Extract all local Markdown, reference-style, HTML, and Obsidian links."""
    links: list[_ExtractedLink] = []

    # 1. Inline Markdown links & images
    links.extend(_iter_inline_md_links(cleaned))

    # 2. Markdown reference-style link definitions: [label]: target "optional title"
    image_ref_labels = {
        m.group(1).strip().casefold() for m in _IMAGE_REF_USE_RE.finditer(cleaned) if m.group(1).strip()
    }
    link_ref_labels = {
        (m.group(2).strip() or m.group(1).strip()).casefold() for m in _LINK_REF_USE_RE.finditer(cleaned)
    }
    for m in _REF_DEF_RE.finditer(cleaned):
        label = m.group(1).strip().casefold()
        if label.startswith("^"):
            # Skip Markdown footnote definitions like [^1]: note text
            continue
        cleaned_target = _clean_md_target(m.group(2))
        if _is_ignored_non_local_target(cleaned_target):
            continue
        decoded = unquote(cleaned_target)
        is_image_only = label in image_ref_labels and label not in link_ref_labels
        links.append(
            _ExtractedLink(
                raw_target=decoded,
                display_target=decoded,
                kind="ref_image" if is_image_only else "ref_def",
                allow_implicit_md=not is_image_only,
            )
        )

    # 3. HTML <img src="..."> and <a href="...">
    for m in _HTML_IMG_SRC_RE.finditer(cleaned):
        raw_val = next((g for g in m.groups() if g is not None), "")
        cleaned_target = _clean_md_target(raw_val)
        if _is_ignored_non_local_target(cleaned_target):
            continue
        decoded = unquote(cleaned_target)
        links.append(
            _ExtractedLink(
                raw_target=decoded,
                display_target=decoded,
                kind="html_img",
                allow_implicit_md=False,
            )
        )

    for m in _HTML_A_HREF_RE.finditer(cleaned):
        raw_val = next((g for g in m.groups() if g is not None), "")
        cleaned_target = _clean_md_target(raw_val)
        if _is_ignored_non_local_target(cleaned_target):
            continue
        decoded = unquote(cleaned_target)
        links.append(
            _ExtractedLink(
                raw_target=decoded,
                display_target=decoded,
                kind="html_a",
                allow_implicit_md=False,
            )
        )

    # 4. Obsidian wikilinks [[...]] and embeds ![[...]]
    for m in _WIKILINK_RE.finditer(cleaned):
        is_embed = bool(m.group(1))
        raw_inner = m.group(2).strip()
        target = raw_inner.split("|", 1)[0].split("#", 1)[0].strip()
        if not target or _SCHEME_RE.match(target):
            continue
        if target.startswith(("./", "../", ".\\", "..\\")):
            links.append(
                _ExtractedLink(
                    raw_target=target,
                    display_target=target,
                    kind="wiki_embed" if is_embed else "wikilink",
                    allow_implicit_md=True,
                    is_conventional_wikilink=False,
                )
            )
        else:
            display = f"{'!' if is_embed else ''}[[{raw_inner}]]"
            links.append(
                _ExtractedLink(
                    raw_target=target,
                    display_target=display,
                    kind="wiki_embed" if is_embed else "wikilink",
                    allow_implicit_md=True,
                    is_conventional_wikilink=True,
                )
            )

    return links


def _stat_path_state(candidate: Path, *, require_file: bool = False) -> _TargetResolution:
    """Three-state existence probe: EXISTS, MISSING, or UNKNOWN (never masks permission/IO errors)."""
    try:
        st = os.stat(candidate)
    except (FileNotFoundError, NotADirectoryError):
        return _TargetResolution(state="MISSING")
    except OSError as exc:
        # Windows ERROR_INVALID_NAME (123): characters like *, |, <, > cannot exist on NTFS
        if sys.platform == "win32" and getattr(exc, "winerror", None) == 123:
            return _TargetResolution(state="MISSING")
        return _TargetResolution(state="UNKNOWN", reason=f"无法确认引用目标「{candidate.name}」是否存在：{exc}")
    if require_file and stat.S_ISDIR(st.st_mode):
        return _TargetResolution(state="MISSING")
    return _TargetResolution(state="EXISTS", path=candidate)


def _resolve_local_target(base_dir: Path, decoded: str, *, allow_implicit_md: bool) -> _TargetResolution:
    """Resolve a local link target against ``base_dir`` with exact-match priority.

    Priority 1: Exact path ``base_dir / decoded`` (file or directory).
    Priority 2 (only when Priority 1 is MISSING and ``allow_implicit_md`` is True,
    target is not a directory path ending in '/' or '\\', and does not already end
    with '.md'): regular file ``base_dir / f"{decoded}.md"``.
    """
    if not decoded or "\x00" in decoded:
        return _TargetResolution(state="MISSING")

    exact = _stat_path_state(base_dir / decoded, require_file=False)
    if exact.state != "MISSING":
        return exact

    if allow_implicit_md and not decoded.endswith(("/", "\\")) and not decoded.lower().endswith(".md"):
        md_res = _stat_path_state(base_dir / f"{decoded}.md", require_file=True)
        if md_res.state != "MISSING":
            return md_res

    return _TargetResolution(state="MISSING")


def _compare_same_entity(path_a: Path, path_b: Path) -> bool | None:
    """Check whether two existing paths point to the exact same filesystem entity."""
    try:
        return os.path.samefile(path_a, path_b)
    except OSError:
        return None


def _candidate_target_norm_keys(base_dir: Path, decoded: str, *, allow_implicit_md: bool) -> list[str]:
    """Return normalized candidate destination path keys (exact + optional implicit .md)."""
    if not decoded or "\x00" in decoded:
        return []
    keys = [_norm_path_key(base_dir / decoded)]
    if allow_implicit_md and not decoded.endswith(("/", "\\")) and not decoded.lower().endswith(".md"):
        keys.append(_norm_path_key(base_dir / f"{decoded}.md"))
    return keys


def _analyze_candidate_links(
    file_path: Path,
    src_dir: Path,
    dst_dir: Path | None,
    vault_path: Path,
    batch_candidates_by_src: dict[str, _ArchiveCandidate] | None = None,
    batch_wiki_by_orig: dict[str, list[_ArchiveCandidate]] | None = None,
) -> _CandidateLinkReport:
    """Analyze local references of a candidate Markdown file using before/after state comparison.

    Scope & known boundaries:
    - Only inspects the candidate file itself and paths resolved directly against
      ``src_dir`` / ``dst_dir`` / ``vault_path`` (never recursively scans the vault).
    - Conventional Obsidian wikilinks (non-relative ``[[...]]``) are checked against
      candidates in the current batch (to catch code-stripping/renaming breakage and
      conservative same-name ambiguity) and vault-root subpath collisions, but full-vault
      backlinks and cross-folder short-link disambiguation are intentionally out of scope.
    """
    report = _CandidateLinkReport()
    text, read_err = _read_markdown_text(file_path)
    if text is None:
        report.unknown_reasons.append(read_err)
        return report

    cleaned = _strip_non_link_markdown(text)
    extracted = _extract_markdown_links(cleaned)
    src_norm = _norm_path_key(file_path)
    batch_src_map = batch_candidates_by_src or {}
    batch_wiki_map = batch_wiki_by_orig or {}

    seen_policy: set[str] = set()
    seen_unknown: set[str] = set()
    seen_inbound: set[tuple[str, str]] = set()

    def add_policy(msg: str) -> None:
        if msg not in seen_policy:
            seen_policy.add(msg)
            report.policy_reasons.append(msg)

    def add_unknown(msg: str) -> None:
        if msg not in seen_unknown:
            seen_unknown.add(msg)
            report.unknown_reasons.append(msg)

    def add_inbound(target_norm_key: str, display: str) -> None:
        if target_norm_key == src_norm:
            return
        pair = (target_norm_key, display)
        if pair not in seen_inbound:
            seen_inbound.add(pair)
            report.inbound_targets.append(pair)

    for link in extracted:
        if link.is_conventional_wikilink:
            # B2: Check conventional Obsidian wikilinks against current-batch candidates
            norm_wiki = link.raw_target.lstrip("/").replace("\\", "/")
            wiki_cf = norm_wiki.casefold()
            matched_cands = batch_wiki_map.get(wiki_cf, [])
            if matched_cands:
                for other in matched_cands:
                    add_policy(
                        f"双链 {link.display_target} 引用了同批次待归档文件「{other.filename}」，归档去除编号后可能导致引用失效"
                    )
                    add_inbound(_norm_path_key(other.src_path), link.display_target)
                continue

            if "/" in norm_wiki:
                # Vault-root subpath wikilink (e.g. [[03 知识资源/计算机专业知识/A]])
                vault_res = _resolve_local_target(vault_path, norm_wiki, allow_implicit_md=True)
                if vault_res.state == "UNKNOWN":
                    add_unknown(vault_res.reason)
                elif vault_res.state == "MISSING":
                    report.missing_vault_wikilinks.append(
                        _ExtractedLink(
                            raw_target=norm_wiki,
                            display_target=link.display_target,
                            kind=link.kind,
                            allow_implicit_md=True,
                            is_conventional_wikilink=True,
                        )
                    )
            else:
                # Short wikilink: cache for conservative Step 2c planned-target name-collision check
                report.short_wikilinks.append(
                    _ExtractedLink(
                        raw_target=norm_wiki,
                        display_target=link.display_target,
                        kind=link.kind,
                        allow_implicit_md=True,
                        is_conventional_wikilink=True,
                    )
                )
            continue

        # Local relative link (standard Markdown, ref-style, HTML, or explicit relative wikilink)
        before = _resolve_local_target(src_dir, link.raw_target, allow_implicit_md=link.allow_implicit_md)
        if before.state == "UNKNOWN":
            add_unknown(before.reason)
            continue

        # Record batch-internal inbound reference if `before` points to another candidate's source file
        if before.state == "EXISTS" and before.path is not None and batch_src_map:
            before_key = _norm_path_key(before.path)
            matched_other = batch_src_map.get(before_key)
            if matched_other is None:
                # Fallback samefile check for symlinks / hard links / 8.3 short names
                for other_key, other_cand in batch_src_map.items():
                    if other_key == src_norm:
                        continue
                    same_res = _compare_same_entity(before.path, other_cand.src_path)
                    if same_res is None:
                        add_unknown(f"无法可靠比对引用目标「{link.display_target}」是否为同一文件")
                        break
                    if same_res:
                        matched_other = other_cand
                        break
            if matched_other is not None:
                same_other = _compare_same_entity(before.path, matched_other.src_path)
                if same_other is None:
                    add_unknown(f"无法可靠比对引用目标「{link.display_target}」是否为同一文件")
                    continue
                if same_other:
                    add_inbound(_norm_path_key(matched_other.src_path), link.display_target)

        if dst_dir is None:
            # Compatibility mode (2-arg inspect_markdown_links without target_dir)
            if before.state == "EXISTS":
                add_policy(link.display_target)
            continue

        after = _resolve_local_target(dst_dir, link.raw_target, allow_implicit_md=link.allow_implicit_md)
        if after.state == "UNKNOWN":
            add_unknown(after.reason)
            continue

        if before.state == "EXISTS" and before.path is not None:
            if after.state == "MISSING":
                add_policy(f"相对路径「{link.display_target}」归档后将失效")
            elif after.state == "EXISTS" and after.path is not None:
                same = _compare_same_entity(before.path, after.path)
                if same is None:
                    add_unknown(f"无法可靠判断引用「{link.display_target}」归档前后是否指向同一文件")
                elif not same:
                    add_policy(f"相对路径「{link.display_target}」归档后将指向目标目录中的其他文件（{after.path.name}）")
        else:
            # before.state == "MISSING"
            if after.state == "EXISTS" and after.path is not None:
                add_policy(
                    f"原本失效的引用「{link.display_target}」归档后将意外指向目标目录中的已有文件（{after.path.name}）"
                )
            else:
                # MISSING -> MISSING on current disk: cache for Step 2c planned_targets check
                report.missing_local_links.append(link)

    return report


def inspect_markdown_links(
    file_path: Path,
    vault_path: Path,
    target_dir: Path | None = None,
) -> list[str]:
    """Inspect a candidate Markdown file for local links that change state on archive.

    - Standard non-relative Obsidian wikilinks (e.g. ``[[Note]]``, ``![[img.png]]``,
      ``![[99 附件资源/图片/a.png]]``) are allowed when they do not target a moving
      batch file (note: full-vault backlinks and cross-folder short-link ambiguity
      are not scanned to stay strictly lightweight).
    - Local relative links are judged by comparing their resolved target before
      archiving (relative to ``file_path.parent``) vs. after archiving (relative to
      ``target_dir``). Previously broken links that remain broken are allowed.
    """
    rep = _analyze_candidate_links(
        file_path=file_path,
        src_dir=file_path.parent,
        dst_dir=target_dir,
        vault_path=vault_path,
    )
    return rep.unknown_reasons + rep.policy_reasons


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


def _reserve_unique_target(target_dir: Path, desired_name: str, reserved: set[str]) -> tuple[Path, bool]:
    """Reserve a non-colliding destination path against both disk and in-batch reservations."""
    candidate = target_dir / desired_name
    cand_key = _norm_path_key(candidate)
    if not candidate.exists() and cand_key not in reserved:
        reserved.add(cand_key)
        return candidate, False

    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        alt = target_dir / f"{stem} ({counter}){suffix}"
        alt_key = _norm_path_key(alt)
        if not alt.exists() and alt_key not in reserved:
            reserved.add(alt_key)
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
        if _is_windows_readonly(src):
            raise PermissionError("只读文件暂不支持跨磁盘分区移动（程序不会擅自修改只读属性），请先取消只读属性后重试") from exc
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
        try:
            src.unlink()
        except OSError:
            try:
                dst.unlink(missing_ok=True)
            except OSError:
                pass
            raise


@dataclass(frozen=True)
class _ArchiveCandidate:
    filename: str
    src_path: Path
    code: str
    cleaned_name: str
    parent_dir: str
    sub_dir: str
    target_dir: Path
    initial_size: int
    initial_mtime_ns: int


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

    # Phase 1: Validate metadata and take initial exclusive-access + stat snapshots
    candidates: list[_ArchiveCandidate] = []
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

        if not src_path.is_file():
            result.failed.append(
                ArchiveItemResult(
                    original_name=filename,
                    source_path=str(src_path),
                    code=code,
                    status="failed",
                    error_code="FILE_BUSY",
                    parent_dir=parent_dir,
                    sub_dir=sub_dir,
                    reason="文件不存在或已被移动",
                )
            )
            continue

        ok1, err_code1, busy_reason1 = _probe_exclusive_access_detail(src_path)
        if not ok1:
            result.failed.append(
                ArchiveItemResult(
                    original_name=filename,
                    source_path=str(src_path),
                    code=code,
                    status="failed",
                    error_code=err_code1 or "FILE_BUSY",
                    parent_dir=parent_dir,
                    sub_dir=sub_dir,
                    reason=busy_reason1,
                )
            )
            continue

        try:
            st1 = src_path.stat()
        except OSError as exc:
            result.failed.append(
                ArchiveItemResult(
                    original_name=filename,
                    source_path=str(src_path),
                    code=code,
                    status="failed",
                    error_code="FILE_BUSY",
                    parent_dir=parent_dir,
                    sub_dir=sub_dir,
                    reason=f"无法读取文件状态：{exc}",
                )
            )
            continue

        candidates.append(
            _ArchiveCandidate(
                filename=filename,
                src_path=src_path,
                code=code,
                cleaned_name=cleaned_name,
                parent_dir=parent_dir,
                sub_dir=sub_dir,
                target_dir=target_dir,
                initial_size=st1.st_size,
                initial_mtime_ns=st1.st_mtime_ns,
            )
        )

    # Shared O(1) stability observation window across the entire batch
    if candidates and stability_delay > 0:
        time.sleep(stability_delay)

    # Phase 2a: Re-verify write stability & exclusive access across all candidates first
    stable_candidates: list[_ArchiveCandidate] = []
    for cand in candidates:
        filename = cand.filename
        src_path = cand.src_path
        code = cand.code
        parent_dir = cand.parent_dir
        sub_dir = cand.sub_dir

        if stability_delay > 0:
            try:
                st2 = src_path.stat()
            except OSError as exc:
                result.failed.append(
                    ArchiveItemResult(
                        original_name=filename,
                        source_path=str(src_path),
                        code=code,
                        status="failed",
                        error_code="FILE_BUSY",
                        parent_dir=parent_dir,
                        sub_dir=sub_dir,
                        reason=f"文件状态检查失败：{exc}",
                    )
                )
                continue

            if st2.st_size != cand.initial_size or st2.st_mtime_ns != cand.initial_mtime_ns:
                result.failed.append(
                    ArchiveItemResult(
                        original_name=filename,
                        source_path=str(src_path),
                        code=code,
                        status="failed",
                        error_code="FILE_WRITING",
                        parent_dir=parent_dir,
                        sub_dir=sub_dir,
                        reason="文件正在写入或尚未保存完成，已跳过，请保存完成后重试",
                    )
                )
                continue

            ok2, err_code2, busy_reason2 = _probe_exclusive_access_detail(src_path)
            if not ok2:
                result.failed.append(
                    ArchiveItemResult(
                        original_name=filename,
                        source_path=str(src_path),
                        code=code,
                        status="failed",
                        error_code=err_code2 or "FILE_BUSY",
                        parent_dir=parent_dir,
                        sub_dir=sub_dir,
                        reason=busy_reason2,
                    )
                )
                continue

        stable_candidates.append(cand)

    # Single-pass read-only link analysis before moving ANY file (eliminates move-order dependency)
    batch_by_src: dict[str, _ArchiveCandidate] = {_norm_path_key(c.src_path): c for c in stable_candidates}
    batch_wiki_by_orig: dict[str, list[_ArchiveCandidate]] = {}
    for c in stable_candidates:
        batch_wiki_by_orig.setdefault(c.filename.casefold(), []).append(c)
        orig_stem_cf = Path(c.filename).stem.casefold()
        if orig_stem_cf != c.filename.casefold():
            batch_wiki_by_orig.setdefault(orig_stem_cf, []).append(c)

    reports_by_key: dict[str, _CandidateLinkReport] = {}
    inbound_refs: dict[str, list[tuple[str, str]]] = {}

    for cand in stable_candidates:
        cand_key = _norm_path_key(cand.src_path)
        rep = _analyze_candidate_links(
            file_path=cand.src_path,
            src_dir=cand.src_path.parent,
            dst_dir=cand.target_dir,
            vault_path=vault_path,
            batch_candidates_by_src=batch_by_src,
            batch_wiki_by_orig=batch_wiki_by_orig,
        )
        reports_by_key[cand_key] = rep
        for target_src_key, ref_display in rep.inbound_targets:
            inbound_refs.setdefault(target_src_key, []).append((cand.filename, ref_display))

    # Phase 2b: Apply batch-internal inbound_refs protection and mandatory UNKNOWN skips
    preliminary_movers: list[_ArchiveCandidate] = []
    staying_candidates: list[_ArchiveCandidate] = []

    def _format_reasons(reasons: list[str]) -> str:
        preview = "；".join(reasons[:3])
        if len(reasons) > 3:
            preview += f" 等 {len(reasons)} 处"
        return preview

    for cand in stable_candidates:
        cand_key = _norm_path_key(cand.src_path)
        rep = reports_by_key[cand_key]
        for ref_from, ref_display in inbound_refs.get(cand_key, []):
            msg = f"正被同批次待归档文件「{ref_from}」引用（{ref_display}），移动将导致对方引用失效"
            if msg not in rep.policy_reasons:
                rep.policy_reasons.append(msg)

        # UNKNOWN (read/decode/permission/stat failure) is ALWAYS skipped, even in archive_with_warning mode
        if rep.unknown_reasons:
            result.failed.append(
                ArchiveItemResult(
                    original_name=cand.filename,
                    source_path=str(cand.src_path),
                    code=cand.code,
                    status="failed",
                    error_code="LINK_CHECK_ERROR",
                    parent_dir=cand.parent_dir,
                    sub_dir=cand.sub_dir,
                    reason=f"无法可靠验证引用安全性（{_format_reasons(rep.unknown_reasons)}），已安全跳过并保留原文件",
                )
            )
            staying_candidates.append(cand)
            continue

        if rep.policy_reasons and link_policy == "warn_and_skip":
            result.failed.append(
                ArchiveItemResult(
                    original_name=cand.filename,
                    source_path=str(cand.src_path),
                    code=cand.code,
                    status="failed",
                    error_code="RELATIVE_LINK_RISK",
                    parent_dir=cand.parent_dir,
                    sub_dir=cand.sub_dir,
                    reason=(
                        f"检测到引用安全风险（{_format_reasons(rep.policy_reasons)}），"
                        "已优先保留原文件"
                    ),
                )
            )
            staying_candidates.append(cand)
            continue

        preliminary_movers.append(cand)

    # Phase 2c: Reserve pinned destination paths and run single-pass planned_targets checks
    reserved_dsts: set[str] = set()
    planned_dst_by_cand: dict[str, tuple[Path, bool]] = {}
    planned_map: dict[str, tuple[_ArchiveCandidate, Path]] = {}
    planned_short_names: dict[str, list[tuple[_ArchiveCandidate, Path]]] = {}

    for cand in preliminary_movers:
        cand_key = _norm_path_key(cand.src_path)
        dst_path, conflict = _reserve_unique_target(cand.target_dir, cand.cleaned_name, reserved_dsts)
        planned_dst_by_cand[cand_key] = (dst_path, conflict)
        planned_map[_norm_path_key(dst_path)] = (cand, dst_path)
        planned_short_names.setdefault(dst_path.name.casefold(), []).append((cand, dst_path))
        if dst_path.stem.casefold() != dst_path.name.casefold():
            planned_short_names.setdefault(dst_path.stem.casefold(), []).append((cand, dst_path))

    # Check 2c-1: Movers' previously missing links against planned_targets (including self-target)
    for cand in preliminary_movers:
        cand_key = _norm_path_key(cand.src_path)
        rep = reports_by_key[cand_key]

        for link in rep.missing_local_links:
            for target_key in _candidate_target_norm_keys(
                cand.target_dir, link.raw_target, allow_implicit_md=link.allow_implicit_md
            ):
                hit = planned_map.get(target_key)
                if hit is not None:
                    hit_cand, hit_dst = hit
                    if _norm_path_key(hit_cand.src_path) == cand_key:
                        msg = f"原本失效的引用「{link.display_target}」归档后将意外指向文件自身（{hit_dst.name}）"
                    else:
                        msg = (
                            f"原本失效的引用「{link.display_target}」归档后将意外指向同批次归档文件"
                            f"「{hit_cand.filename} → {hit_dst.name}」"
                        )
                    if msg not in rep.policy_reasons:
                        rep.policy_reasons.append(msg)
                    break

        for wlink in rep.missing_vault_wikilinks:
            for target_key in _candidate_target_norm_keys(vault_path, wlink.raw_target, allow_implicit_md=True):
                hit = planned_map.get(target_key)
                if hit is not None:
                    hit_cand, hit_dst = hit
                    msg = (
                        f"双链 {wlink.display_target} 归档后将指向同批次归档文件"
                        f"「{hit_cand.filename} → {hit_dst.name}」"
                    )
                    if msg not in rep.policy_reasons:
                        rep.policy_reasons.append(msg)
                    break

        for swlink in rep.short_wikilinks:
            hits = planned_short_names.get(swlink.raw_target.casefold(), [])
            if hits:
                hit_cand, hit_dst = hits[0]
                msg = (
                    f"双链 {swlink.display_target} 与同批次归档目标「{hit_dst.name}」"
                    f"（来源：{hit_cand.filename}）同名，可能产生意外指向或同名歧义"
                )
                if msg not in rep.policy_reasons:
                    rep.policy_reasons.append(msg)

    # Check 2c-2: Staying candidates' cached missing links (at root src_dir) against planned_targets
    for stayer in staying_candidates:
        stayer_key = _norm_path_key(stayer.src_path)
        srep = reports_by_key[stayer_key]
        for link in srep.missing_local_links:
            for target_key in _candidate_target_norm_keys(
                stayer.src_path.parent, link.raw_target, allow_implicit_md=link.allow_implicit_md
            ):
                hit = planned_map.get(target_key)
                if hit is not None:
                    hit_cand, hit_dst = hit
                    hit_rep = reports_by_key[_norm_path_key(hit_cand.src_path)]
                    msg = (
                        f"归档至「{hit_dst.name}」后将使留在根目录的「{stayer.filename}」中"
                        f"原有失效引用「{link.display_target}」意外指向该文件"
                    )
                    if msg not in hit_rep.policy_reasons:
                        hit_rep.policy_reasons.append(msg)
                    break

        for wlink in srep.missing_vault_wikilinks:
            for target_key in _candidate_target_norm_keys(vault_path, wlink.raw_target, allow_implicit_md=True):
                hit = planned_map.get(target_key)
                if hit is not None:
                    hit_cand, hit_dst = hit
                    hit_rep = reports_by_key[_norm_path_key(hit_cand.src_path)]
                    msg = (
                        f"归档至「{hit_dst.name}」后将使留在根目录的「{stayer.filename}」中"
                        f"双链 {wlink.display_target} 指向该文件"
                    )
                    if msg not in hit_rep.policy_reasons:
                        hit_rep.policy_reasons.append(msg)
                    break

        for swlink in srep.short_wikilinks:
            hits = planned_short_names.get(swlink.raw_target.casefold(), [])
            for hit_cand, hit_dst in hits:
                hit_rep = reports_by_key[_norm_path_key(hit_cand.src_path)]
                msg = (
                    f"归档后生成的「{hit_dst.name}」与留在根目录的「{stayer.filename}」中"
                    f"双链 {swlink.display_target} 同名，可能产生意外指向或同名歧义"
                )
                if msg not in hit_rep.policy_reasons:
                    hit_rep.policy_reasons.append(msg)

    # Finalize movers after single-pass conservative planned_targets filtering
    final_movers: list[_ArchiveCandidate] = []
    for cand in preliminary_movers:
        cand_key = _norm_path_key(cand.src_path)
        rep = reports_by_key[cand_key]
        if rep.policy_reasons and link_policy == "warn_and_skip":
            result.failed.append(
                ArchiveItemResult(
                    original_name=cand.filename,
                    source_path=str(cand.src_path),
                    code=cand.code,
                    status="failed",
                    error_code="RELATIVE_LINK_RISK",
                    parent_dir=cand.parent_dir,
                    sub_dir=cand.sub_dir,
                    reason=(
                        f"检测到引用安全风险（{_format_reasons(rep.policy_reasons)}），"
                        "已优先保留原文件"
                    ),
                )
            )
            staying_candidates.append(cand)
        else:
            final_movers.append(cand)

    # Build O(1) watch index of all cached missing-link target paths & short wikilinks
    # so any emergency rename during Phase 2d (concurrent external file creation) is re-verified
    watched_missing_paths: dict[str, list[str]] = {}
    watched_short_wikis: dict[str, list[str]] = {}

    for cand in final_movers:
        rep = reports_by_key[_norm_path_key(cand.src_path)]
        for link in rep.missing_local_links:
            for tkey in _candidate_target_norm_keys(
                cand.target_dir, link.raw_target, allow_implicit_md=link.allow_implicit_md
            ):
                watched_missing_paths.setdefault(tkey, []).append(f"「{cand.filename}」中的「{link.display_target}」")
        for wlink in rep.missing_vault_wikilinks:
            for tkey in _candidate_target_norm_keys(vault_path, wlink.raw_target, allow_implicit_md=True):
                watched_missing_paths.setdefault(tkey, []).append(f"「{cand.filename}」中的 {wlink.display_target}")
        for swlink in rep.short_wikilinks:
            watched_short_wikis.setdefault(swlink.raw_target.casefold(), []).append(
                f"「{cand.filename}」中的 {swlink.display_target}"
            )

    for stayer in staying_candidates:
        srep = reports_by_key[_norm_path_key(stayer.src_path)]
        for link in srep.missing_local_links:
            for tkey in _candidate_target_norm_keys(
                stayer.src_path.parent, link.raw_target, allow_implicit_md=link.allow_implicit_md
            ):
                watched_missing_paths.setdefault(tkey, []).append(
                    f"留在根目录的「{stayer.filename}」中的「{link.display_target}」"
                )
        for wlink in srep.missing_vault_wikilinks:
            for tkey in _candidate_target_norm_keys(vault_path, wlink.raw_target, allow_implicit_md=True):
                watched_missing_paths.setdefault(tkey, []).append(
                    f"留在根目录的「{stayer.filename}」中的 {wlink.display_target}"
                )
        for swlink in srep.short_wikilinks:
            watched_short_wikis.setdefault(swlink.raw_target.casefold(), []).append(
                f"留在根目录的「{stayer.filename}」中的 {swlink.display_target}"
            )

    # Phase 2d: Execute moves directly to pinned planned destinations (with re-verification on collision)
    for cand in final_movers:
        cand_key = _norm_path_key(cand.src_path)
        rep = reports_by_key[cand_key]
        pinned_dst, renamed_conflict = planned_dst_by_cand[cand_key]
        warning_reasons = list(rep.policy_reasons)

        moved_path: Path | None = None
        last_exc: Exception | None = None
        aborted_for_link_risk: str | None = None
        current_dst = pinned_dst
        current_conflict = renamed_conflict

        for attempt in range(5):
            if attempt > 0:
                current_dst, current_conflict = _reserve_unique_target(
                    cand.target_dir, cand.cleaned_name, reserved_dsts
                )
                # Target changed from verified plan due to concurrent external file creation: re-verify!
                alt_risks: list[str] = []
                alt_key = _norm_path_key(current_dst)
                for hit_desc in watched_missing_paths.get(alt_key, []):
                    alt_risks.append(f"重命名后的目标「{current_dst.name}」将被 {hit_desc} 意外指向")
                for sw_key in (current_dst.name.casefold(), current_dst.stem.casefold()):
                    for hit_desc in watched_short_wikis.get(sw_key, []):
                        alt_risks.append(f"重命名后的目标「{current_dst.name}」与 {hit_desc} 同名")

                if alt_risks:
                    if link_policy == "warn_and_skip":
                        aborted_for_link_risk = (
                            f"目标文件发生并发重名变更且引入新引用风险（{_format_reasons(alt_risks)}），已安全跳过"
                        )
                        break
                    for ar in alt_risks:
                        if ar not in warning_reasons:
                            warning_reasons.append(ar)

            try:
                safe_move_no_overwrite(cand.src_path, current_dst)
                moved_path = current_dst
                renamed_conflict = current_conflict
                break
            except FileExistsError as exc:
                last_exc = exc
                continue
            except OSError as exc:
                last_exc = exc
                break

        if aborted_for_link_risk is not None:
            result.failed.append(
                ArchiveItemResult(
                    original_name=cand.filename,
                    source_path=str(cand.src_path),
                    code=cand.code,
                    status="failed",
                    error_code="RELATIVE_LINK_RISK",
                    parent_dir=cand.parent_dir,
                    sub_dir=cand.sub_dir,
                    reason=aborted_for_link_risk,
                )
            )
            continue

        if moved_path is None:
            result.failed.append(
                ArchiveItemResult(
                    original_name=cand.filename,
                    source_path=str(cand.src_path),
                    code=cand.code,
                    status="failed",
                    error_code="MOVE_ERROR",
                    parent_dir=cand.parent_dir,
                    sub_dir=cand.sub_dir,
                    reason=f"移动文件失败：{last_exc}",
                )
            )
            continue

        warning_text = (
            f"包含引用安全提醒（{_format_reasons(warning_reasons)}），请检查移动后引用是否正常"
            if warning_reasons
            else ""
        )
        result.succeeded.append(
            ArchiveItemResult(
                original_name=cand.filename,
                final_name=moved_path.name,
                source_path=str(cand.src_path),
                target_path=str(moved_path),
                code=cand.code,
                parent_dir=cand.parent_dir,
                sub_dir=cand.sub_dir,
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
