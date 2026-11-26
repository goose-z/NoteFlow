"""Explicit confirmation dialog for ambiguous directory changes (possible renames).

Never guesses silently: lets the user decide whether to preserve the original
4-digit category code or retire it and allocate a new code.
"""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any

from pka import APP_NAME
from pka.core.config_store import load_config, save_config
from pka.core.directory_manager import (
    SyncReport,
    apply_parent_rename_decision,
    apply_subcategory_rename_decision,
    sync_directories,
)
from pka.desktop.ui.theme import (
    BG_CARD,
    BG_MAIN,
    FG_MUTED,
    FONT_FAMILY,
    apply_window_icon,
    center_window,
    configure_style,
    enable_dpi_awareness,
)

_RETIRE_LABEL = "停用原编号（原分类已删除，新文件夹分配新编号）"


def show_rename_dialog(
    config: dict[str, Any],
    report: SyncReport,
    data_dir: Path,
    parent: tk.Misc | None = None,
) -> bool:
    """Display confirmation UI for pending rename candidates; returns True if applied."""
    if not report.has_pending_confirmations:
        return False

    owns_root = parent is None
    if owns_root:
        enable_dpi_awareness()
        win: tk.Tk | tk.Toplevel = tk.Tk()
        configure_style(win)
    else:
        win = tk.Toplevel(parent)
        win.configure(bg=BG_MAIN)
        win.transient(parent)

    win.title(f"{APP_NAME} - 目录变化确认")
    apply_window_icon(win, data_dir)
    center_window(win, 580, 440)
    win.minsize(520, 360)
    win.attributes("-topmost", True)

    applied = {"value": False}

    header = ttk.Frame(win, padding=(16, 14, 16, 8))
    header.pack(fill=tk.X)
    ttk.Label(header, text="检测到知识库目录变化，请确认编号处理方式", style="Title.TLabel").pack(anchor="w")
    ttk.Label(
        header,
        text="程序不会擅自猜测重命名或移动已有笔记。确认后将按你的选择更新分类编号配置。",
        style="Muted.TLabel",
        wraplength=540,
    ).pack(anchor="w", pady=(4, 0))

    # Scrollable content area
    body_wrap = ttk.Frame(win, padding=(16, 4, 16, 8))
    body_wrap.pack(fill=tk.BOTH, expand=True)

    canvas = tk.Canvas(body_wrap, bg=BG_MAIN, highlightthickness=0)
    scrollbar = ttk.Scrollbar(body_wrap, orient=tk.VERTICAL, command=canvas.yview)
    content = ttk.Frame(canvas)
    content.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
    canvas_window = canvas.create_window((0, 0), window=content, anchor="nw")
    canvas.bind("<Configure>", lambda e: canvas.itemconfigure(canvas_window, width=e.width))
    canvas.configure(yscrollcommand=scrollbar.set)
    canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

    # Track user selections
    parent_selectors: list[tuple[str, list[str], tk.StringVar]] = []
    sub_selectors: list[tuple[str, str, str, list[str], tk.StringVar]] = []

    for pr in report.pending_parent_renames:
        card = tk.Frame(content, bg=BG_CARD, highlightbackground="#CBD5E1", highlightthickness=1, padx=12, pady=10)
        card.pack(fill=tk.X, pady=(0, 10))
        tk.Label(
            card,
            text="一级分类目录变动（疑似重命名）",
            bg=BG_CARD,
            font=(FONT_FAMILY, 10, "bold"),
            anchor="w",
        ).pack(fill=tk.X)
        suggested_map = dict(pr.suggested_pairs)
        options = [f"保留原编号 → 对应新目录「{np}」" for np in pr.new_parents] + [_RETIRE_LABEL]
        for old_p in pr.missing_parents:
            row = tk.Frame(card, bg=BG_CARD)
            row.pack(fill=tk.X, pady=(8, 2))
            tk.Label(row, text=f"原目录「{old_p}」已不存在：", bg=BG_CARD, font=(FONT_FAMILY, 9)).pack(anchor="w")
            default_opt = (
                f"保留原编号 → 对应新目录「{suggested_map[old_p]}」"
                if old_p in suggested_map
                else options[0]
            )
            var = tk.StringVar(value=default_opt)
            cb = ttk.Combobox(row, textvariable=var, values=options, state="readonly")
            cb.pack(fill=tk.X, pady=(3, 0))
            parent_selectors.append((old_p, pr.new_parents, var))

    for rc in report.pending_renames:
        card = tk.Frame(content, bg=BG_CARD, highlightbackground="#CBD5E1", highlightthickness=1, padx=12, pady=10)
        card.pack(fill=tk.X, pady=(0, 10))
        tk.Label(
            card,
            text=f"分类「{rc.parent_dir}」下的子目录变动",
            bg=BG_CARD,
            font=(FONT_FAMILY, 10, "bold"),
            anchor="w",
        ).pack(fill=tk.X)
        tk.Label(
            card,
            text=f"发现新文件夹：{', '.join(rc.new_dirs)}",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=(FONT_FAMILY, 9),
            anchor="w",
        ).pack(fill=tk.X, pady=(2, 6))

        options = [f"保留原编号 → 对应「{nd}」" for nd in rc.new_dirs] + [_RETIRE_LABEL]
        for idx, (code, old_sub) in enumerate(rc.missing_categories):
            row = tk.Frame(card, bg=BG_CARD)
            row.pack(fill=tk.X, pady=(4, 4))
            tk.Label(
                row,
                text=f"原分类 {code} {old_sub} 已不存在：",
                bg=BG_CARD,
                font=(FONT_FAMILY, 9),
            ).pack(anchor="w")
            default_opt = options[idx] if idx < len(rc.new_dirs) else _RETIRE_LABEL
            var = tk.StringVar(value=default_opt)
            cb = ttk.Combobox(row, textvariable=var, values=options, state="readonly")
            cb.pack(fill=tk.X, pady=(3, 0))
            sub_selectors.append((rc.parent_dir, code, old_sub, rc.new_dirs, var))

    def on_confirm() -> None:
        # Process parent renames first
        if parent_selectors:
            keep_parents: dict[str, str] = {}
            retire_parents: list[str] = []
            claimed_new_parents: set[str] = set()
            all_new_parents: list[str] = []

            for old_p, new_parents, var in parent_selectors:
                for np in new_parents:
                    if np not in all_new_parents:
                        all_new_parents.append(np)
                val = var.get()
                if val == _RETIRE_LABEL:
                    retire_parents.append(old_p)
                else:
                    target = val.split("「", 1)[1].rsplit("」", 1)[0]
                    if target in claimed_new_parents:
                        messagebox.showwarning("映射冲突", f"新目录「{target}」不能同时对应两个旧分类。", parent=win)
                        return
                    claimed_new_parents.add(target)
                    keep_parents[old_p] = target

            alloc_parents = [np for np in all_new_parents if np not in claimed_new_parents]
            apply_parent_rename_decision(
                config,
                keep_parent_mappings=keep_parents,
                retire_parents=retire_parents,
                allocate_new_parents=alloc_parents,
                vault_path=Path(config["vault_path"]),
            )

        # Process subcategory renames grouped by parent_dir
        if sub_selectors:
            by_parent: dict[str, list[tuple[str, str, list[str], str]]] = {}
            for parent_dir, code, old_sub, new_dirs, var in sub_selectors:
                by_parent.setdefault(parent_dir, []).append((code, old_sub, new_dirs, var.get()))

            for parent_dir, items in by_parent.items():
                keep_map: dict[str, str] = {}
                retire_list: list[str] = []
                claimed_dirs: set[str] = set()
                all_new_dirs: list[str] = items[0][2]

                for code, _old_sub, _new_dirs, val in items:
                    if val == _RETIRE_LABEL:
                        retire_list.append(code)
                    else:
                        target = val.split("「", 1)[1].rsplit("」", 1)[0]
                        if target in claimed_dirs:
                            messagebox.showwarning(
                                "映射冲突",
                                f"在「{parent_dir}」中，新文件夹「{target}」不能同时保留两个旧编号。",
                                parent=win,
                            )
                            return
                        claimed_dirs.add(target)
                        keep_map[code] = target

                alloc_dirs = [nd for nd in all_new_dirs if nd not in claimed_dirs]
                apply_subcategory_rename_decision(
                    config,
                    parent_dir=parent_dir,
                    keep_mappings=keep_map,
                    retire_codes=retire_list,
                    allocate_new_dirs=alloc_dirs,
                )

        # Re-sync once more to catch any newly revealed unambiguous changes under renamed parents
        sync_directories(config)
        save_config(config, data_dir)
        applied["value"] = True
        win.destroy()

    footer = ttk.Frame(win, padding=(16, 8, 16, 14))
    footer.pack(fill=tk.X)
    ttk.Button(footer, text="稍后处理", command=win.destroy).pack(side=tk.RIGHT, padx=(8, 0))
    ttk.Button(footer, text="确认并保存", style="Primary.TButton", command=on_confirm).pack(side=tk.RIGHT)

    win.bind("<Escape>", lambda _e: win.destroy())
    if owns_root:
        win.mainloop()
    else:
        win.grab_set()
        win.wait_window()
    return applied["value"]


def run_rename_ui(data_dir: Path) -> int:
    """Standalone entry point invoked by the daemon when ambiguous renames occur."""
    config = load_config(data_dir)
    report = sync_directories(config)
    if report.changed:
        save_config(config, data_dir)
    if report.has_pending_confirmations:
        show_rename_dialog(config, report, data_dir)
    return 0
