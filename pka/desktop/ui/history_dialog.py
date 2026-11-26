"""Archive Result Details & Undo History window.

Opened when clicking a desktop notification (to inspect failure reasons) or
from the system tray menu ('归档记录与详情...').
"""

from __future__ import annotations

import os
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any

from pka import APP_NAME
from pka.core.history import HistoryStore, load_last_run
from pka.core.paths import get_logs_dir
from pka.desktop.ui.theme import (
    BG_CARD,
    BG_MAIN,
    ERROR_FG,
    FG_MUTED,
    FONT_FAMILY,
    SUCCESS_FG,
    apply_window_icon,
    center_window,
    configure_style,
    enable_dpi_awareness,
)


def run_history_ui(data_dir: Path) -> int:
    enable_dpi_awareness()
    root = tk.Tk()
    root.title(f"{APP_NAME} - 归档记录与详情")
    configure_style(root)
    apply_window_icon(root, data_dir)
    center_window(root, 720, 520)
    root.minsize(600, 420)

    store = HistoryStore(data_dir)

    notebook = ttk.Notebook(root)
    notebook.pack(fill=tk.BOTH, expand=True, padx=12, pady=(12, 6))

    # --- Tab 1: Last archive run details (including failure reasons!) ---
    tab_last = ttk.Frame(notebook, padding=10)
    notebook.add(tab_last, text="最近一次归档详情")

    last_summary_var = tk.StringVar(value="暂无归档记录")
    ttk.Label(tab_last, textvariable=last_summary_var, style="Title.TLabel").pack(anchor="w", pady=(0, 8))

    last_tree = ttk.Treeview(tab_last, columns=("status", "file", "detail"), show="headings")
    last_tree.heading("status", text="状态")
    last_tree.heading("file", text="原文件名")
    last_tree.heading("detail", text="归档位置 / 未处理原因")
    last_tree.column("status", width=72, anchor="center", stretch=False)
    last_tree.column("file", width=210, anchor="w")
    last_tree.column("detail", width=380, anchor="w")
    last_tree.tag_configure("ok", foreground=SUCCESS_FG)
    last_tree.tag_configure("fail", foreground=ERROR_FG)

    last_vsb = ttk.Scrollbar(tab_last, orient=tk.VERTICAL, command=last_tree.yview)
    last_tree.configure(yscrollcommand=last_vsb.set)
    last_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    last_vsb.pack(side=tk.RIGHT, fill=tk.Y)

    # --- Tab 2: Batch history & undo ---
    tab_hist = ttk.Frame(notebook, padding=10)
    notebook.add(tab_hist, text="历史批次与撤销")

    batch_tree = ttk.Treeview(tab_hist, columns=("time", "count", "state"), show="headings", height=7)
    batch_tree.heading("time", text="归档时间")
    batch_tree.heading("count", text="归档篇数")
    batch_tree.heading("state", text="状态")
    batch_tree.column("time", width=180, anchor="w")
    batch_tree.column("count", width=90, anchor="center")
    batch_tree.column("state", width=120, anchor="center")
    batch_tree.pack(fill=tk.X)

    ttk.Label(tab_hist, text="选中批次的文件明细：", style="Muted.TLabel").pack(anchor="w", pady=(10, 4))

    detail_tree = ttk.Treeview(tab_hist, columns=("orig", "target", "state"), show="headings")
    detail_tree.heading("orig", text="原始文件名")
    detail_tree.heading("target", text="目标路径")
    detail_tree.heading("state", text="恢复状态")
    detail_tree.column("orig", width=180, anchor="w")
    detail_tree.column("target", width=360, anchor="w")
    detail_tree.column("state", width=90, anchor="center")
    detail_tree.pack(fill=tk.BOTH, expand=True)

    batches_by_iid: dict[str, dict[str, Any]] = {}

    def refresh_all() -> None:
        # Refresh Tab 1
        last_tree.delete(*last_tree.get_children())
        last_run = load_last_run(data_dir)
        if not last_run:
            last_summary_var.set("暂无归档执行记录")
        else:
            ok_items = last_run.get("succeeded", [])
            fail_items = last_run.get("failed", [])
            ts = last_run.get("timestamp", "")
            last_summary_var.set(f"时间：{ts}  |  成功：{len(ok_items)} 篇  |  未处理/失败：{len(fail_items)} 篇")
            # Put failures at the top so user sees reasons immediately!
            for item in fail_items:
                last_tree.insert(
                    "",
                    tk.END,
                    values=("✗ 失败", item.get("original_name") or "-", item.get("reason") or "未知原因"),
                    tags=("fail",),
                )
            for item in ok_items:
                extra = "（避重名）" if item.get("renamed_for_conflict") else ""
                warn = f" | 提醒：{item['warning']}" if item.get("warning") else ""
                detail = f"→ {item.get('parent_dir', '')} / {item.get('sub_dir', '')} ({item.get('final_name', '')}{extra}){warn}"
                last_tree.insert(
                    "",
                    tk.END,
                    values=("✓ 成功", item.get("original_name", ""), detail),
                    tags=("ok",),
                )

        # Refresh Tab 2
        batch_tree.delete(*batch_tree.get_children())
        detail_tree.delete(*detail_tree.get_children())
        batches_by_iid.clear()
        batches = store.load_batches()
        for batch in reversed(batches):
            items = batch.get("items", [])
            restored_cnt = sum(1 for i in items if i.get("restored"))
            if batch.get("undone") or (items and restored_cnt == len(items)):
                state_str = "已撤销"
            elif restored_cnt > 0:
                state_str = f"部分撤销 ({restored_cnt}/{len(items)})"
            else:
                state_str = "可撤销"
            iid = batch_tree.insert(
                "",
                tk.END,
                values=(batch.get("timestamp", ""), f"{len(items)} 篇", state_str),
            )
            batches_by_iid[iid] = batch

        children = batch_tree.get_children()
        if children:
            batch_tree.selection_set(children[0])
            on_select_batch()

    def on_select_batch(_event: Any = None) -> None:
        detail_tree.delete(*detail_tree.get_children())
        sel = batch_tree.selection()
        if not sel:
            return
        batch = batches_by_iid.get(sel[0])
        if not batch:
            return
        for item in batch.get("items", []):
            detail_tree.insert(
                "",
                tk.END,
                values=(
                    item.get("original_name", ""),
                    item.get("target_path", ""),
                    "已恢复" if item.get("restored") else "已归档",
                ),
            )

    batch_tree.bind("<<TreeviewSelect>>", on_select_batch)

    def do_undo(batch_id: str | None) -> None:
        if not messagebox.askyesno(
            "确认撤销归档",
            "将把该批次中归档的笔记恢复回知识库根目录并还原原文件名（不会覆盖已存在的同名文件）。是否继续？",
            parent=root,
        ):
            return
        res = store.undo_batch(batch_id=batch_id)
        refresh_all()
        if res.failed:
            reasons = "\n".join(f"• {f.original_name}: {f.reason}" for f in res.failed[:5])
            messagebox.showwarning("撤销完成（存在未恢复项）", f"{res.message}\n\n{reasons}", parent=root)
        else:
            messagebox.showinfo("撤销完成", res.message, parent=root)

    def undo_selected() -> None:
        sel = batch_tree.selection()
        if not sel:
            do_undo(None)
            return
        batch = batches_by_iid.get(sel[0])
        do_undo(batch["batch_id"] if batch else None)

    footer = ttk.Frame(root, padding=(12, 4, 12, 12))
    footer.pack(fill=tk.X)
    ttk.Button(footer, text="打开日志目录", command=lambda: os.startfile(str(get_logs_dir(data_dir)))).pack(side=tk.LEFT)
    ttk.Button(footer, text="刷新", command=refresh_all).pack(side=tk.LEFT, padx=(6, 0))
    ttk.Button(footer, text="关闭", command=root.destroy).pack(side=tk.RIGHT, padx=(8, 0))
    ttk.Button(footer, text="撤销选中批次", command=undo_selected).pack(side=tk.RIGHT, padx=(6, 0))
    ttk.Button(footer, text="撤销上次归档", style="Primary.TButton", command=lambda: do_undo(None)).pack(side=tk.RIGHT)

    root.bind("<Escape>", lambda _e: root.destroy())
    refresh_all()
    root.mainloop()
    return 0
