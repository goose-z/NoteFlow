"""Archive batch history, safe non-overwriting undo, and bounded structured logging."""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from pka.core.paths import (
    atomic_write_text,
    data_file_lock,
    get_history_path,
    get_last_run_path,
    get_logs_dir,
)


@dataclass
class UndoItemResult:
    original_name: str
    source_path: str
    target_path: str
    status: str  # "restored" | "failed"
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class UndoResult:
    batch_id: str | None = None
    restored: list[UndoItemResult] = field(default_factory=list)
    failed: list[UndoItemResult] = field(default_factory=list)
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "restored": [item.to_dict() for item in self.restored],
            "failed": [item.to_dict() for item in self.failed],
            "message": self.message,
        }


def save_last_run(run_data: dict[str, Any], data_dir: Path) -> None:
    """Persist the latest archive run summary for notification click-through."""
    data_dir.mkdir(parents=True, exist_ok=True)
    path = get_last_run_path(data_dir)
    payload = json.dumps(run_data, ensure_ascii=False, indent=2) + "\n"
    with data_file_lock(data_dir, "last_run"):
        atomic_write_text(path, payload)


def load_last_run(data_dir: Path) -> dict[str, Any] | None:
    path = get_last_run_path(data_dir)
    with data_file_lock(data_dir, "last_run"):
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None


def append_archive_log(run_data: dict[str, Any], data_dir: Path) -> None:
    """Append an archive run summary to rotating UTF-8 log file (on-demand only)."""
    log_file = get_logs_dir(data_dir) / "archive.log"
    logger = logging.getLogger(f"pka.archive.{log_file}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)
    try:
        succeeded = run_data.get("succeeded", [])
        failed = run_data.get("failed", [])
        ignored = run_data.get("ignored_count", 0)
        batch_id = run_data.get("batch_id") or "-"
        logger.info(
            "ARCHIVE batch=%s ok=%d fail=%d ignored=%d vault=%s",
            batch_id,
            len(succeeded),
            len(failed),
            ignored,
            run_data.get("vault_path", ""),
        )
        for item in succeeded:
            logger.info(
                "  OK   [%s] %s -> %s%s",
                item.get("code", ""),
                item.get("original_name", ""),
                item.get("target_path", ""),
                " (conflict-renamed)" if item.get("renamed_for_conflict") else "",
            )
        for item in failed:
            logger.warning(
                "  FAIL [%s] %s | %s: %s",
                item.get("code", ""),
                item.get("original_name", ""),
                item.get("error_code", ""),
                item.get("reason", ""),
            )
    finally:
        logger.removeHandler(handler)
        handler.close()


def append_undo_log(undo_result: UndoResult, data_dir: Path) -> None:
    log_file = get_logs_dir(data_dir) / "archive.log"
    logger = logging.getLogger(f"pka.undo.{log_file}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)
    try:
        logger.info(
            "UNDO batch=%s restored=%d failed=%d msg=%s",
            undo_result.batch_id or "-",
            len(undo_result.restored),
            len(undo_result.failed),
            undo_result.message,
        )
        for item in undo_result.restored:
            logger.info("  RESTORED %s -> %s", item.target_path, item.source_path)
        for item in undo_result.failed:
            logger.warning("  UNDO_FAIL %s -> %s | %s", item.target_path, item.source_path, item.reason)
    finally:
        logger.removeHandler(handler)
        handler.close()


class HistoryStore:
    """Stores recent archive batches and executes safe non-overwriting undo."""

    def __init__(self, data_dir: Path, max_batches: int = 50) -> None:
        self.data_dir = data_dir
        self.max_batches = max(1, int(max_batches))
        self.path = get_history_path(data_dir)

    def _load_batches_unlocked(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            batches = raw.get("batches", []) if isinstance(raw, dict) else []
            return batches if isinstance(batches, list) else []
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return []

    def load_batches(self) -> list[dict[str, Any]]:
        with data_file_lock(self.data_dir, "history"):
            return self._load_batches_unlocked()

    def _save_batches(self, batches: list[dict[str, Any]]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        trimmed = batches[-self.max_batches :]
        payload = json.dumps({"version": 1, "batches": trimmed}, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(self.path, payload)

    def record_batch(self, vault_path: str, items: list[dict[str, Any]], timestamp: str | None = None) -> dict[str, Any]:
        ts = timestamp or datetime.now().isoformat(timespec="seconds")
        batch = {
            "batch_id": f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}",
            "timestamp": ts,
            "vault_path": vault_path,
            "undone": False,
            "items": [
                {
                    "original_name": item["original_name"],
                    "final_name": item.get("final_name", ""),
                    "source_path": item["source_path"],
                    "target_path": item["target_path"],
                    "code": item.get("code", ""),
                    "parent_dir": item.get("parent_dir", ""),
                    "sub_dir": item.get("sub_dir", ""),
                    "restored": False,
                }
                for item in items
            ],
        }
        with data_file_lock(self.data_dir, "history"):
            batches = self._load_batches_unlocked()
            batches.append(batch)
            self._save_batches(batches)
        return batch

    def get_latest_undoable_batch(self) -> dict[str, Any] | None:
        batches = self.load_batches()
        for batch in reversed(batches):
            if not batch.get("undone") and any(not i.get("restored") for i in batch.get("items", [])):
                return batch
        return None

    def undo_batch(self, batch_id: str | None = None, stability_delay: float = 0.05) -> UndoResult:
        """Restore files from a specific batch (or latest undoable batch) safely."""
        from pka.core.archiver import check_file_ready, safe_move_no_overwrite

        with data_file_lock(self.data_dir, "history"):
            batches = self._load_batches_unlocked()
            target_batch: dict[str, Any] | None = None

            if batch_id is None:
                for batch in reversed(batches):
                    if not batch.get("undone") and any(not i.get("restored") for i in batch.get("items", [])):
                        target_batch = batch
                        break
            else:
                for batch in batches:
                    if batch.get("batch_id") == batch_id:
                        target_batch = batch
                        break

            if target_batch is None:
                res = UndoResult(message="没有可撤销的归档记录")
                append_undo_log(res, self.data_dir)
                return res

            res = UndoResult(batch_id=target_batch["batch_id"])
            items = target_batch.get("items", [])

            for item in reversed(items):
                if item.get("restored"):
                    continue
                src = Path(item["source_path"])
                dst = Path(item["target_path"])

                if not dst.is_file():
                    res.failed.append(
                        UndoItemResult(
                            original_name=item["original_name"],
                            source_path=str(src),
                            target_path=str(dst),
                            status="failed",
                            reason="已归档文件不存在（可能已被手动移动或删除）",
                        )
                    )
                    continue

                if src.exists():
                    res.failed.append(
                        UndoItemResult(
                            original_name=item["original_name"],
                            source_path=str(src),
                            target_path=str(dst),
                            status="failed",
                            reason="原位置已存在同名文件，为防止覆盖已跳过撤销",
                        )
                    )
                    continue

                if not src.parent.is_dir():
                    res.failed.append(
                        UndoItemResult(
                            original_name=item["original_name"],
                            source_path=str(src),
                            target_path=str(dst),
                            status="failed",
                            reason="原始目录不存在，无法恢复",
                        )
                    )
                    continue

                ready, busy_reason = check_file_ready(dst, stability_delay=stability_delay)
                if not ready:
                    res.failed.append(
                        UndoItemResult(
                            original_name=item["original_name"],
                            source_path=str(src),
                            target_path=str(dst),
                            status="failed",
                            reason=busy_reason,
                        )
                    )
                    continue

                try:
                    safe_move_no_overwrite(dst, src)
                    item["restored"] = True
                    res.restored.append(
                        UndoItemResult(
                            original_name=item["original_name"],
                            source_path=str(src),
                            target_path=str(dst),
                            status="restored",
                        )
                    )
                except OSError as exc:
                    res.failed.append(
                        UndoItemResult(
                            original_name=item["original_name"],
                            source_path=str(src),
                            target_path=str(dst),
                            status="failed",
                            reason=f"恢复文件失败：{exc}",
                        )
                    )

            if all(i.get("restored") for i in items):
                target_batch["undone"] = True
                target_batch["undone_at"] = datetime.now().isoformat(timespec="seconds")

            self._save_batches(batches)

        if res.restored and not res.failed:
            res.message = f"已撤销 {len(res.restored)} 篇归档文件"
        elif res.restored and res.failed:
            res.message = f"已恢复 {len(res.restored)} 篇，另有 {len(res.failed)} 篇未恢复"
        else:
            res.message = f"撤销未完成（{len(res.failed)} 篇跳过/失败）"

        append_undo_log(res, self.data_dir)
        return res
