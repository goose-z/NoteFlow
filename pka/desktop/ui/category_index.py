"""Category Index popup window (default hotkey: Ctrl + Alt + K).

Compact, searchable, always-on-top capable tree view of vault categories.
Clicking a subcategory immediately copies its 4-digit code (with optional
trailing space, e.g. '0301 ') to the Windows clipboard.
"""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import Any

from pka.core.config_store import is_vault_configured, load_config, save_config, update_config
from pka.core.directory_manager import get_category_tree, sync_directories
from pka.core.paths import data_file_lock
from pka.desktop.ipc import IPC_CMD_RUN_ARCHIVE, send_daemon_command
from pka.desktop.ui.rename_dialog import show_rename_dialog
from pka.desktop.ui.theme import (
    BG_MAIN,
    FG_MUTED,
    FONT_FAMILY,
    SUCCESS_BG,
    SUCCESS_FG,
    WARN_BG,
    WARN_FG,
    apply_window_icon,
    center_window,
    configure_style,
    enable_dpi_awareness,
)


def run_category_index_ui(data_dir: Path) -> int:
    enable_dpi_awareness()
    root = tk.Tk()
    root.title("个人知识库分类索引")
    configure_style(root)
    apply_window_icon(root, data_dir)
    center_window(root, 420, 560)
    root.minsize(350, 420)

    config: dict[str, Any] = load_config(data_dir)
    topmost_var = tk.BooleanVar(value=bool(config.get("options", {}).get("index_always_on_top", True)))
    root.attributes("-topmost", topmost_var.get())

    # Header
    top_frame = ttk.Frame(root, padding=(14, 12, 14, 6))
    top_frame.pack(fill=tk.X)

    title_row = ttk.Frame(top_frame)
    title_row.pack(fill=tk.X)
    ttk.Label(title_row, text="个人知识库分类索引", style="Title.TLabel").pack(side=tk.LEFT)

    def on_toggle_topmost() -> None:
        nonlocal config
        val = topmost_var.get()
        root.attributes("-topmost", val)
        config = update_config(
            data_dir,
            lambda cfg: cfg.setdefault("options", {}).__setitem__("index_always_on_top", val),
        )

    ttk.Checkbutton(title_row, text="窗口置顶", variable=topmost_var, command=on_toggle_topmost).pack(side=tk.RIGHT)

    # Search row
    search_row = ttk.Frame(top_frame)
    search_row.pack(fill=tk.X, pady=(10, 4))
    ttk.Label(search_row, text="搜索：").pack(side=tk.LEFT)
    search_var = tk.StringVar()
    search_entry = ttk.Entry(search_row, textvariable=search_var)
    search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 6))

    clear_btn = ttk.Button(search_row, text="清空", width=5, command=lambda: search_var.set(""))
    clear_btn.pack(side=tk.RIGHT)

    # Hint line
    hk = config.get("hotkeys", {})
    ttk.Label(
        top_frame,
        text=f"点击任意小分类即可复制编号 · 归档快捷键：{hk.get('archive', 'Ctrl+Alt+G')} · Esc 关闭",
        style="Muted.TLabel",
    ).pack(anchor="w", pady=(2, 0))

    # Tree area
    tree_frame = ttk.Frame(root, padding=(14, 4, 14, 6))
    tree_frame.pack(fill=tk.BOTH, expand=True)

    tree = ttk.Treeview(tree_frame, show="tree", selectmode="browse")
    vsb = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=tree.yview)
    tree.configure(yscrollcommand=vsb.set)
    tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    vsb.pack(side=tk.RIGHT, fill=tk.Y)

    tree.tag_configure("parent", font=(FONT_FAMILY, 10, "bold"), foreground="#0F172A")
    tree.tag_configure("child", font=(FONT_FAMILY, 10), foreground="#1E293B")

    # Map tree item iid -> subcategory dict
    item_meta: dict[str, dict[str, Any]] = {}

    # Copy toast banner
    toast_var = tk.StringVar(value="点击小分类自动复制四位编号到剪贴板")
    toast_label = tk.Label(
        root,
        textvariable=toast_var,
        bg=BG_MAIN,
        fg=FG_MUTED,
        font=(FONT_FAMILY, 9),
        anchor="w",
        padx=14,
        pady=6,
    )
    toast_label.pack(fill=tk.X)
    toast_after_id: dict[str, str | None] = {"id": None}

    def show_toast(msg: str, kind: str = "success") -> None:
        if toast_after_id["id"]:
            try:
                root.after_cancel(toast_after_id["id"])
            except Exception:
                pass
        if kind == "success":
            toast_label.configure(bg=SUCCESS_BG, fg=SUCCESS_FG)
        elif kind == "warn":
            toast_label.configure(bg=WARN_BG, fg=WARN_FG)
        else:
            toast_label.configure(bg=BG_MAIN, fg=FG_MUTED)
        toast_var.set(msg)

        def reset_toast() -> None:
            toast_label.configure(bg=BG_MAIN, fg=FG_MUTED)
            toast_var.set("点击小分类自动复制四位编号到剪贴板")
            toast_after_id["id"] = None

        toast_after_id["id"] = root.after(2600, reset_toast)

    def populate_tree() -> None:
        tree.delete(*tree.get_children())
        item_meta.clear()
        query = search_var.get()
        groups = get_category_tree(config, query=query)
        if not groups:
            if not is_vault_configured(config):
                tree.insert("", tk.END, text="尚未配置知识库目录，请先打开设置或配置向导。", tags=("child",))
            elif query.strip():
                tree.insert("", tk.END, text=f"未找到匹配「{query.strip()}」的分类", tags=("child",))
            else:
                tree.insert("", tk.END, text="知识库中暂未检测到二级分类文件夹", tags=("child",))
            return

        for group in groups:
            p_iid = tree.insert(
                "",
                tk.END,
                text=f" {group['parent_dir']}",
                open=True,
                tags=("parent",),
            )
            for sub in group["items"]:
                c_iid = tree.insert(
                    p_iid,
                    tk.END,
                    text=f"  {sub['code']}  {sub['sub_dir']}",
                    tags=("child",),
                )
                item_meta[c_iid] = sub

    def copy_selected(iid: str) -> None:
        meta = item_meta.get(iid)
        if not meta:
            return
        trailing = " " if config.get("options", {}).get("copy_trailing_space", True) else ""
        text = f"{meta['code']}{trailing}"
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update()
        show_toast(f"✓ 已复制「{text}」（{meta['sub_dir']}）", kind="success")

    def on_tree_click(event: tk.Event[Any]) -> None:
        iid = tree.identify_row(event.y)
        if not iid:
            return
        if iid in item_meta:
            copy_selected(iid)
        else:
            # Toggle expand/collapse on parent category click
            element = tree.identify_element(event.x, event.y)
            if "indicator" not in element:
                tree.item(iid, open=not bool(tree.item(iid, "open")))

    def on_tree_return(_event: tk.Event[Any]) -> None:
        sel = tree.selection()
        if not sel:
            return
        iid = sel[0]
        if iid in item_meta:
            copy_selected(iid)
        else:
            tree.item(iid, open=not bool(tree.item(iid, "open")))

    tree.bind("<ButtonRelease-1>", on_tree_click)
    tree.bind("<Return>", on_tree_return)

    def do_refresh(show_feedback: bool = True) -> None:
        nonlocal config
        with data_file_lock(data_dir, "config"):
            config = load_config(data_dir)
            if not is_vault_configured(config):
                populate_tree()
                return
            report = sync_directories(config)
            if report.changed:
                save_config(config, data_dir)
        if report.has_pending_confirmations:
            show_rename_dialog(config, report, data_dir, parent=root)
            config = load_config(data_dir)
        populate_tree()
        if show_feedback:
            if report.added or report.retired:
                show_toast(f"目录已刷新：新增 {len(report.added)} 项，停用 {len(report.retired)} 项", kind="success")
            else:
                show_toast("目录分类已是最新", kind="success")

    def expand_all(expanded: bool) -> None:
        for iid in tree.get_children():
            tree.item(iid, open=expanded)

    def on_archive_now() -> None:
        ok, reply = send_daemon_command(data_dir, IPC_CMD_RUN_ARCHIVE, expect_reply=True)
        if ok:
            if reply.get("busy"):
                show_toast("后台正在执行上一次任务，请稍候…", kind="warn")
            else:
                show_toast("已触发归档，请查看右下角通知", kind="success")
        else:
            show_toast("后台服务未运行，请先启动主程序后再使用一键归档", kind="warn")

    def on_open_settings() -> None:
        from pka.desktop.ui.settings_dialog import open_settings_modal

        open_settings_modal(data_dir, parent=root)
        do_refresh(show_feedback=False)

    # Bottom action bar
    footer = ttk.Frame(root, padding=(14, 4, 14, 12))
    footer.pack(fill=tk.X)
    ttk.Button(footer, text="刷新目录", command=lambda: do_refresh(True)).pack(side=tk.LEFT)
    ttk.Button(footer, text="展开", width=5, command=lambda: expand_all(True)).pack(side=tk.LEFT, padx=(6, 0))
    ttk.Button(footer, text="折叠", width=5, command=lambda: expand_all(False)).pack(side=tk.LEFT, padx=(4, 0))
    ttk.Button(footer, text="设置", width=5, command=on_open_settings).pack(side=tk.RIGHT)
    ttk.Button(footer, text="立即归档", command=on_archive_now).pack(side=tk.RIGHT, padx=(0, 6))

    search_var.trace_add("write", lambda *_args: populate_tree())
    root.bind("<Escape>", lambda _e: root.destroy())

    # Sync directories on window open (per spec)
    do_refresh(show_feedback=False)
    search_entry.focus_set()
    root.lift()
    root.focus_force()

    root.mainloop()
    return 0
