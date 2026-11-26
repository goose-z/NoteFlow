"""First-launch Setup Wizard for open-source / multi-user onboarding.

Automatically detects Obsidian vaults from Obsidian's config, lets any user pick
their own folder, choose excluded directories, preview assigned 4-digit codes,
and confirm initial hotkeys without hardcoding any personal paths.
"""

from __future__ import annotations

import copy
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

from pka import APP_NAME
from pka.core.config_store import (
    DEFAULT_EXCLUDED_TOP_DIRS,
    DEFAULT_HOTKEYS,
    create_default_config,
    load_config,
    save_config,
)
from pka.core.directory_manager import get_category_tree, list_top_level_dirs, sync_directories
from pka.core.paths import discover_obsidian_vaults
from pka.desktop.hotkeys import parse_hotkey
from pka.desktop.ipc import IPC_CMD_RELOAD_CONFIG, find_daemon_hwnd, send_daemon_command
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


def run_wizard_ui(data_dir: Path) -> int:
    enable_dpi_awareness()
    root = tk.Tk()
    root.title(f"{APP_NAME} - 首次配置向导")
    configure_style(root)
    apply_window_icon(root, data_dir)
    center_window(root, 640, 580)
    root.minsize(580, 520)

    existing_cfg = load_config(data_dir)
    discovered = discover_obsidian_vaults()

    initial_vault = existing_cfg.get("vault_path", "")
    if not initial_vault and discovered:
        initial_vault = str(discovered[0].path)

    outer = ttk.Frame(root, padding=16)
    outer.pack(fill=tk.BOTH, expand=True)

    ttk.Label(outer, text=f"欢迎使用 {APP_NAME}", style="Title.TLabel").pack(anchor="w")
    ttk.Label(
        outer,
        text="纯本地、零联网、零 AI 的 Obsidian 轻量级自动归档工具。请选择你的知识库目录并确认分类编号。",
        style="Muted.TLabel",
    ).pack(anchor="w", pady=(4, 12))

    # Step 1: Vault selection
    step1 = tk.Frame(outer, bg=BG_CARD, highlightbackground="#CBD5E1", highlightthickness=1, padx=12, pady=10)
    step1.pack(fill=tk.X)
    tk.Label(step1, text="1. 选择 Obsidian 知识库根目录", bg=BG_CARD, font=(FONT_FAMILY, 10, "bold")).pack(anchor="w")

    vault_var = tk.StringVar(value=initial_vault)

    if discovered:
        det_row = tk.Frame(step1, bg=BG_CARD)
        det_row.pack(fill=tk.X, pady=(6, 4))
        tk.Label(det_row, text="已自动检测到本机 Obsidian 知识库：", bg=BG_CARD, fg=FG_MUTED, font=(FONT_FAMILY, 9)).pack(
            side=tk.LEFT
        )
        vault_choices = [str(v.path) for v in discovered]
        combo = ttk.Combobox(det_row, textvariable=vault_var, values=vault_choices, state="readonly")
        combo.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))

    path_row = tk.Frame(step1, bg=BG_CARD)
    path_row.pack(fill=tk.X, pady=(6, 2))
    ttk.Entry(path_row, textvariable=vault_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

    def on_browse() -> None:
        chosen = filedialog.askdirectory(title="选择你的 Obsidian 知识库目录", parent=root)
        if chosen:
            vault_var.set(chosen)
            refresh_preview()

    ttk.Button(path_row, text="浏览目录...", command=on_browse).pack(side=tk.RIGHT)

    # Step 2: Folder inclusion & live code preview
    step2 = tk.Frame(outer, bg=BG_CARD, highlightbackground="#CBD5E1", highlightthickness=1, padx=12, pady=10)
    step2.pack(fill=tk.BOTH, expand=True, pady=(10, 0))
    tk.Label(
        step2,
        text="2. 勾选参与归档的一级目录并预览四位分类编号（附件/模板目录建议取消勾选）",
        bg=BG_CARD,
        font=(FONT_FAMILY, 10, "bold"),
    ).pack(anchor="w", pady=(0, 6))

    split = tk.Frame(step2, bg=BG_CARD)
    split.pack(fill=tk.BOTH, expand=True)

    # Left: top-level checkboxes
    left_frame = tk.Frame(split, bg=BG_CARD, width=210)
    left_frame.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
    left_frame.pack_propagate(False)
    tk.Label(left_frame, text="一级目录", bg=BG_CARD, fg=FG_MUTED, font=(FONT_FAMILY, 9)).pack(anchor="w")

    dir_canvas = tk.Canvas(left_frame, bg=BG_MAIN, highlightthickness=1, highlightbackground="#E2E8F0")
    dir_inner = tk.Frame(dir_canvas, bg=BG_MAIN)
    dir_inner.bind("<Configure>", lambda _e: dir_canvas.configure(scrollregion=dir_canvas.bbox("all")))
    dir_canvas.create_window((0, 0), window=dir_inner, anchor="nw")
    dir_canvas.pack(fill=tk.BOTH, expand=True, pady=(4, 0))

    # Right: preview tree
    right_frame = tk.Frame(split, bg=BG_CARD)
    right_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    tk.Label(right_frame, text="分类编号预览", bg=BG_CARD, fg=FG_MUTED, font=(FONT_FAMILY, 9)).pack(anchor="w")

    preview_tree = ttk.Treeview(right_frame, show="tree")
    preview_vsb = ttk.Scrollbar(right_frame, orient=tk.VERTICAL, command=preview_tree.yview)
    preview_tree.configure(yscrollcommand=preview_vsb.set)
    preview_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, pady=(4, 0))
    preview_vsb.pack(side=tk.RIGHT, fill=tk.Y, pady=(4, 0))

    dir_check_vars: dict[str, tk.BooleanVar] = {}
    preview_config_holder: dict[str, Any] = {"cfg": None}

    def rebuild_preview_only() -> None:
        vault_str = vault_var.get().strip()
        preview_tree.delete(*preview_tree.get_children())
        if not vault_str or not Path(vault_str).is_dir():
            preview_tree.insert("", tk.END, text="请选择有效的知识库文件夹")
            preview_config_holder["cfg"] = None
            return

        excluded = [name for name, var in dir_check_vars.items() if not var.get()]
        # Preserve existing codes if re-configuring the same vault
        if existing_cfg.get("vault_path") and Path(existing_cfg["vault_path"]).resolve() == Path(vault_str).resolve():
            sim_cfg = copy.deepcopy(existing_cfg)
        else:
            sim_cfg = create_default_config(vault_path=vault_str)
        sim_cfg["vault_path"] = vault_str
        sim_cfg["excluded_top_dirs"] = excluded
        sync_directories(sim_cfg)
        preview_config_holder["cfg"] = sim_cfg

        groups = get_category_tree(sim_cfg)
        if not groups:
            preview_tree.insert("", tk.END, text="当前目录下未检测到二级分类文件夹（也可完成后随时新建）")
            return
        for g in groups:
            p_iid = preview_tree.insert("", tk.END, text=g["parent_dir"], open=True)
            for sub in g["items"]:
                preview_tree.insert(p_iid, tk.END, text=f"{sub['code']}  {sub['sub_dir']}")

    def refresh_preview() -> None:
        for child in dir_inner.winfo_children():
            child.destroy()
        dir_check_vars.clear()

        vault_str = vault_var.get().strip()
        if not vault_str or not Path(vault_str).is_dir():
            rebuild_preview_only()
            return

        default_excl = {
            d.casefold()
            for d in (existing_cfg.get("excluded_top_dirs") or DEFAULT_EXCLUDED_TOP_DIRS)
        }
        top_dirs = list_top_level_dirs(Path(vault_str))
        if not top_dirs:
            tk.Label(dir_inner, text="（暂无子目录）", bg=BG_MAIN, fg=FG_MUTED, font=(FONT_FAMILY, 9)).pack(
                anchor="w", padx=6, pady=6
            )
        else:
            for dname in top_dirs:
                is_excluded = dname.casefold() in default_excl or dname.startswith("99 ")
                var = tk.BooleanVar(value=not is_excluded)
                dir_check_vars[dname] = var
                tk.Checkbutton(
                    dir_inner,
                    text=dname,
                    variable=var,
                    bg=BG_MAIN,
                    font=(FONT_FAMILY, 9),
                    anchor="w",
                    command=rebuild_preview_only,
                ).pack(fill=tk.X, padx=4, pady=1)

        rebuild_preview_only()

    # Step 3: Default hotkeys summary
    step3 = tk.Frame(outer, bg=BG_CARD, highlightbackground="#CBD5E1", highlightthickness=1, padx=12, pady=8)
    step3.pack(fill=tk.X, pady=(10, 0))
    idx_var = tk.StringVar(value=existing_cfg.get("hotkeys", {}).get("index", DEFAULT_HOTKEYS["index"]))
    arc_var = tk.StringVar(value=existing_cfg.get("hotkeys", {}).get("archive", DEFAULT_HOTKEYS["archive"]))

    hk_row = tk.Frame(step3, bg=BG_CARD)
    hk_row.pack(fill=tk.X)
    tk.Label(hk_row, text="3. 快捷键：", bg=BG_CARD, font=(FONT_FAMILY, 9, "bold")).pack(side=tk.LEFT)
    tk.Label(hk_row, text="分类索引", bg=BG_CARD, font=(FONT_FAMILY, 9)).pack(side=tk.LEFT, padx=(8, 4))
    ttk.Entry(hk_row, textvariable=idx_var, width=14).pack(side=tk.LEFT)
    tk.Label(hk_row, text="执行归档", bg=BG_CARD, font=(FONT_FAMILY, 9)).pack(side=tk.LEFT, padx=(12, 4))
    ttk.Entry(hk_row, textvariable=arc_var, width=14).pack(side=tk.LEFT)
    tk.Label(hk_row, text="（后续可随时在设置中修改）", bg=BG_CARD, fg=FG_MUTED, font=(FONT_FAMILY, 8)).pack(
        side=tk.LEFT, padx=(8, 0)
    )

    def on_finish() -> None:
        vault_str = vault_var.get().strip()
        if not vault_str or not Path(vault_str).is_dir():
            messagebox.showwarning("提示", "请先选择一个有效的 Obsidian 知识库文件夹。", parent=root)
            return

        try:
            p_idx = parse_hotkey(idx_var.get())
            p_arc = parse_hotkey(arc_var.get())
        except ValueError as exc:
            messagebox.showwarning("快捷键无效", str(exc), parent=root)
            return

        if p_idx.modifiers == p_arc.modifiers and p_idx.vk == p_arc.vk:
            messagebox.showwarning("快捷键冲突", "两个快捷键不能相同。", parent=root)
            return

        cfg = preview_config_holder.get("cfg")
        if cfg is None:
            rebuild_preview_only()
            cfg = preview_config_holder.get("cfg") or create_default_config(vault_path=vault_str)

        cfg["hotkeys"] = {"index": p_idx.canonical, "archive": p_arc.canonical}
        save_config(cfg, data_dir)

        if find_daemon_hwnd(data_dir):
            send_daemon_command(data_dir, IPC_CMD_RELOAD_CONFIG, expect_reply=False)

        root.destroy()

    footer = ttk.Frame(outer, padding=(0, 12, 0, 0))
    footer.pack(fill=tk.X)
    ttk.Button(footer, text="取消", command=root.destroy).pack(side=tk.RIGHT, padx=(8, 0))
    ttk.Button(footer, text="完成配置", style="Primary.TButton", command=on_finish).pack(side=tk.RIGHT)

    vault_var.trace_add("write", lambda *_args: refresh_preview())
    refresh_preview()
    root.mainloop()
    return 0
