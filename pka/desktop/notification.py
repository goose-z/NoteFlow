"""Native Windows desktop notification formatter (zero extra dependencies).

Formats single-file, batch-summary, undo, and error notifications within
Win32 NOTIFYICONDATAW limits (title <= 63 chars, body <= 255 chars).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pka import APP_NAME
from pka.core.archiver import ArchiveRunResult
from pka.core.history import UndoResult

# Win32 NIIF flags
NIIF_NONE = 0x00000000
NIIF_INFO = 0x00000001
NIIF_WARNING = 0x00000002
NIIF_ERROR = 0x00000003


def _clamp(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)] + "…"


def format_archive_notification(result: ArchiveRunResult) -> tuple[str, str, int]:
    """Return ``(title, message, icon_flag)`` tailored for native Windows toast/balloon."""
    ok_list = result.succeeded
    fail_list = result.failed

    # Case 1: Nothing to archive
    if not ok_list and not fail_list:
        return (
            APP_NAME,
            "根目录中暂未发现需要归档的编号 Markdown 文件。",
            NIIF_INFO,
        )

    # Case 2: Exactly 1 file succeeded and 0 failures
    if len(ok_list) == 1 and not fail_list:
        item = ok_list[0]
        target_folder = str(Path(item.target_path).parent)
        lines = [
            "✓ 归档成功",
            f"文件：{item.final_name}",
            f"分类：{item.parent_dir} / {item.sub_dir}",
            f"位置：{target_folder}",
        ]
        if item.renamed_for_conflict:
            lines.append("注：目标存在同名文件，已自动重命名保留。")
        if item.warning:
            lines.append(f"提示：{item.warning}")
        return (APP_NAME, _clamp("\n".join(lines), 255), NIIF_INFO)

    # Case 3: Only 1 failure and 0 successes
    if not ok_list and len(fail_list) == 1:
        item = fail_list[0]
        lines = [
            "✗ 归档未处理",
            f"文件：{item.original_name or '（知识库检查）'}",
            f"原因：{item.reason}",
            "点击通知查看详情。",
        ]
        return (f"{APP_NAME} - 归档提醒", _clamp("\n".join(lines), 255), NIIF_WARNING)

    # Case 4: Multi-file or mixed summary
    title = "本次归档完成"
    lines = [f"成功：{len(ok_list)} 篇  失败：{len(fail_list)} 篇"]

    max_preview = 3 if fail_list else 4
    for item in ok_list[:max_preview]:
        suffix = "（避重名）" if item.renamed_for_conflict else ""
        lines.append(f"{item.final_name}{suffix} → {item.sub_dir}")

    if len(ok_list) > max_preview:
        lines.append(f"…等共 {len(ok_list)} 篇已归档")

    if fail_list:
        if not ok_list:
            first = fail_list[0]
            lines.append(f"{first.original_name}：{first.reason}")
        lines.append(f"另有 {len(fail_list)} 篇文件未处理，点击查看原因。")

    flag = NIIF_WARNING if fail_list else NIIF_INFO
    return (_clamp(title, 63), _clamp("\n".join(lines), 255), flag)


def format_undo_notification(undo_result: UndoResult) -> tuple[str, str, int]:
    """Return ``(title, message, icon_flag)`` for an undo operation."""
    if not undo_result.restored and not undo_result.failed:
        return (APP_NAME, undo_result.message or "没有可撤销的归档记录。", NIIF_INFO)

    lines = [undo_result.message]
    for item in undo_result.restored[:3]:
        lines.append(f"↩ {item.original_name}")
    if len(undo_result.restored) > 3:
        lines.append(f"…等共 {len(undo_result.restored)} 篇")
    if undo_result.failed:
        lines.append(f"另有 {len(undo_result.failed)} 篇未恢复，点击查看详情。")

    flag = NIIF_WARNING if undo_result.failed else NIIF_INFO
    return (f"{APP_NAME} - 撤销归档", _clamp("\n".join(lines), 255), flag)
