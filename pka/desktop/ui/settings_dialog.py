"""Minimal Hotkey & Vault Settings window.

Allows direct keyboard-combo recording for both global hotkeys, immediate
live re-registration via daemon IPC (with rollback on conflict), restore
defaults, and vault / relative-link safety configuration.
"""

from __future__ import annotations

import sys
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

from pka import APP_NAME
from pka.core.config_store import DEFAULT_HOTKEYS, load_config, update_config
from pka.core.directory_manager import sync_directories
from pka.desktop.hotkeys import format_tk_keysym, get_current_win_modifiers, parse_hotkey
from pka.desktop.ipc import (
    IPC_CMD_APPLY_HOTKEYS,
    IPC_CMD_RELOAD_CONFIG,
    find_daemon_hwnd,
    send_daemon_command,
)
from pka.desktop.ui.theme import (
    BG_CARD,
    BG_MAIN,
    ERROR_BG,
    ERROR_FG,
    FG_MUTED,
    FONT_FAMILY,
    SUCCESS_BG,
    SUCCESS_FG,
    apply_window_icon,
    center_window,
    configure_style,
    enable_dpi_awareness,
)


def _build_settings_window(win: tk.Tk | tk.Toplevel, data_dir: Path) -> None:
    win.title(f"{APP_NAME} - 快捷键与设置")
    apply_window_icon(win, data_dir)
    center_window(win, 500, 420)
    win.resizable(False, False)
    win.attributes("-topmost", True)

    config: dict[str, Any] = load_config(data_dir)

    container = ttk.Frame(win, padding=16)
    container.pack(fill=tk.BOTH, expand=True)

    ttk.Label(container, text="快捷键与基础设置", style="Title.TLabel").pack(anchor="w")
    ttk.Label(
        container,
        text="点击输入框后直接按下新的组合键（例如 Ctrl + Alt + K），保存后立即生效。",
        style="Muted.TLabel",
    ).pack(anchor="w", pady=(4, 12))

    # Hotkey card
    hk_card = tk.Frame(container, bg=BG_CARD, highlightbackground="#CBD5E1", highlightthickness=1, padx=14, pady=12)
    hk_card.pack(fill=tk.X)

    index_var = tk.StringVar(value=config.get("hotkeys", {}).get("index", DEFAULT_HOTKEYS["index"]))
    archive_var = tk.StringVar(value=config.get("hotkeys", {}).get("archive", DEFAULT_HOTKEYS["archive"]))
    status_var = tk.StringVar(value="")

    def make_hotkey_row(parent_frame: tk.Frame, label_text: str, var: tk.StringVar) -> ttk.Entry:
        row = tk.Frame(parent_frame, bg=BG_CARD)
        row.pack(fill=tk.X, pady=6)
        tk.Label(row, text=label_text, bg=BG_CARD, font=(FONT_FAMILY, 10), width=16, anchor="w").pack(side=tk.LEFT)
        entry = ttk.Entry(row, textvariable=var, width=22, font=(FONT_FAMILY, 10, "bold"))
        entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 8))

        def on_keypress(event: tk.Event[Any]) -> str:
            win_mods = get_current_win_modifiers() if sys.platform == "win32" else None
            has_mods = bool(win_mods) if win_mods is not None else bool(int(event.state) & (0x0001 | 0x0004 | 0x0008 | 0x20000))
            if event.keysym == "Escape" and not has_mods:
                win.destroy()
                return "break"
            if event.keysym in ("BackSpace", "Delete") and not has_mods:
                var.set("")
                return "break"
            combo = format_tk_keysym(
                int(event.state),
                event.keysym,
                keycode=getattr(event, "keycode", None),
                win_modifiers=win_mods,
            )
            if combo:
                var.set(combo)
                status_label.configure(bg=BG_MAIN, fg=FG_MUTED)
                status_var.set(f"已录制组合键：{combo}（点击「保存并立即生效」应用）")
            else:
                status_label.configure(bg=BG_MAIN, fg=FG_MUTED)
                status_var.set("请同时按下修饰键（Ctrl / Alt / Shift / Win）与主键")
            return "break"

        entry.bind("<KeyPress>", on_keypress)

        def focus_record() -> None:
            entry.focus_set()
            entry.selection_range(0, tk.END)
            status_label.configure(bg=BG_MAIN, fg=FG_MUTED)
            status_var.set(f"请直接按下「{label_text}」的组合键…")

        ttk.Button(row, text="录制", width=6, command=focus_record).pack(side=tk.RIGHT)
        return entry

    make_hotkey_row(hk_card, "分类索引快捷键", index_var)
    make_hotkey_row(hk_card, "执行归档快捷键", archive_var)

    # Vault & Safety section (compact)
    opt_card = tk.Frame(container, bg=BG_CARD, highlightbackground="#CBD5E1", highlightthickness=1, padx=14, pady=12)
    opt_card.pack(fill=tk.X, pady=(12, 0))

    vault_var = tk.StringVar(value=config.get("vault_path", ""))
    v_row = tk.Frame(opt_card, bg=BG_CARD)
    v_row.pack(fill=tk.X, pady=(0, 8))
    tk.Label(v_row, text="当前知识库目录", bg=BG_CARD, font=(FONT_FAMILY, 9), width=14, anchor="w").pack(side=tk.LEFT)
    ttk.Entry(v_row, textvariable=vault_var, state="readonly").pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 6))

    def browse_vault() -> None:
        chosen = filedialog.askdirectory(title="选择 Obsidian 知识库根目录", parent=win)
        if chosen:
            vault_var.set(chosen)

    ttk.Button(v_row, text="更改...", width=7, command=browse_vault).pack(side=tk.RIGHT)

    trailing_var = tk.BooleanVar(value=bool(config.get("options", {}).get("copy_trailing_space", True)))
    tk.Checkbutton(
        opt_card,
        text="点击分类复制编号时自动附带空格（如 \"0301 \"）",
        variable=trailing_var,
        bg=BG_CARD,
        font=(FONT_FAMILY, 9),
        anchor="w",
    ).pack(fill=tk.X, pady=(2, 6))

    link_policy_labels = {
        "warn_and_skip": "安全模式：检测到相对路径引用时跳过并提示（推荐）",
        "archive_with_warning": "允许归档并在通知中提醒检查相对路径",
    }
    reverse_policy = {v: k for k, v in link_policy_labels.items()}
    current_policy = config.get("options", {}).get("relative_link_policy", "warn_and_skip")
    policy_var = tk.StringVar(value=link_policy_labels.get(current_policy, link_policy_labels["warn_and_skip"]))

    p_row = tk.Frame(opt_card, bg=BG_CARD)
    p_row.pack(fill=tk.X, pady=(2, 0))
    tk.Label(p_row, text="相对路径保护", bg=BG_CARD, font=(FONT_FAMILY, 9), width=14, anchor="w").pack(side=tk.LEFT)
    ttk.Combobox(
        p_row,
        textvariable=policy_var,
        values=list(link_policy_labels.values()),
        state="readonly",
    ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 0))

    # Status message bar
    status_label = tk.Label(
        container,
        textvariable=status_var,
        bg=BG_MAIN,
        fg=FG_MUTED,
        font=(FONT_FAMILY, 9),
        anchor="w",
        padx=8,
        pady=6,
        wraplength=455,
        justify=tk.LEFT,
    )
    status_label.pack(fill=tk.X, pady=(10, 6))

    def show_status(msg: str, ok: bool) -> None:
        if ok:
            status_label.configure(bg=SUCCESS_BG, fg=SUCCESS_FG)
        else:
            status_label.configure(bg=ERROR_BG, fg=ERROR_FG)
        status_var.set(msg)

    def on_restore_defaults() -> None:
        index_var.set(DEFAULT_HOTKEYS["index"])
        archive_var.set(DEFAULT_HOTKEYS["archive"])
        show_status("已填入默认快捷键（Ctrl+Alt+K / Ctrl+Alt+G），点击「保存并立即生效」应用。", True)

    def on_save() -> None:
        idx_str = index_var.get().strip()
        arc_str = archive_var.get().strip()
        vault_str = vault_var.get().strip()

        if not vault_str or not Path(vault_str).is_dir():
            show_status("请选择有效的知识库文件夹路径。", False)
            return

        try:
            p_idx = parse_hotkey(idx_str)
            p_arc = parse_hotkey(arc_str)
        except ValueError as exc:
            show_status(str(exc), False)
            return

        if p_idx.modifiers == p_arc.modifiers and p_idx.vk == p_arc.vk:
            show_status("分类索引快捷键与执行归档快捷键不能相同。", False)
            return

        # Save non-hotkey options atomically under lock so concurrent UI edits are never lost
        vault_changed_box = {"changed": False}

        def _apply_options(latest: dict[str, Any]) -> None:
            vault_changed = latest.get("vault_path") != vault_str
            vault_changed_box["changed"] = vault_changed
            latest["vault_path"] = vault_str
            latest.setdefault("options", {})["copy_trailing_space"] = bool(trailing_var.get())
            latest["options"]["relative_link_policy"] = reverse_policy.get(policy_var.get(), "warn_and_skip")
            if vault_changed:
                # Switching vault keeps old history separate and scans new vault cleanly
                latest["groups"] = {}
                latest["categories"] = {}
                latest["used_codes"] = []
                sync_directories(latest)

        # If daemon is running, apply hotkeys atomically on the daemon's Win32 message thread
        if find_daemon_hwnd(data_dir):
            update_config(data_dir, _apply_options)
            ok, reply = send_daemon_command(
                data_dir,
                IPC_CMD_APPLY_HOTKEYS,
                payload={"index": p_idx.canonical, "archive": p_arc.canonical},
                expect_reply=True,
            )
            if not ok:
                err = reply.get("error") or "快捷键注册失败，已保留原快捷键。"
                show_status(err, False)
                # Reload original hotkeys into fields so user sees what stayed active
                refreshed = load_config(data_dir)
                index_var.set(refreshed.get("hotkeys", {}).get("index", DEFAULT_HOTKEYS["index"]))
                archive_var.set(refreshed.get("hotkeys", {}).get("archive", DEFAULT_HOTKEYS["archive"]))
                return
            if vault_changed_box["changed"]:
                send_daemon_command(data_dir, IPC_CMD_RELOAD_CONFIG, expect_reply=False)
            index_var.set(p_idx.canonical)
            archive_var.set(p_arc.canonical)
            show_status(f"✓ 已保存并立即生效（索引：{p_idx.canonical}，归档：{p_arc.canonical}）", True)
        else:
            def _apply_all(latest: dict[str, Any]) -> None:
                _apply_options(latest)
                latest["hotkeys"] = {"index": p_idx.canonical, "archive": p_arc.canonical}

            update_config(data_dir, _apply_all)
            index_var.set(p_idx.canonical)
            archive_var.set(p_arc.canonical)
            show_status("✓ 设置已保存到本地配置文件（启动后台程序后自动生效）。", True)

    btn_bar = ttk.Frame(container)
    btn_bar.pack(fill=tk.X, side=tk.BOTTOM)
    ttk.Button(btn_bar, text="恢复默认快捷键", command=on_restore_defaults).pack(side=tk.LEFT)
    ttk.Button(btn_bar, text="关闭", command=win.destroy).pack(side=tk.RIGHT, padx=(8, 0))
    ttk.Button(btn_bar, text="保存并立即生效", style="Primary.TButton", command=on_save).pack(side=tk.RIGHT)

    win.bind("<Escape>", lambda _e: win.destroy())


def open_settings_modal(data_dir: Path, parent: tk.Misc) -> None:
    win = tk.Toplevel(parent)
    win.configure(bg=BG_MAIN)
    win.transient(parent)
    _build_settings_window(win, data_dir)
    win.grab_set()
    win.wait_window()


def run_settings_ui(data_dir: Path) -> int:
    enable_dpi_awareness()
    root = tk.Tk()
    configure_style(root)
    _build_settings_window(root, data_dir)
    root.mainloop()
    return 0
