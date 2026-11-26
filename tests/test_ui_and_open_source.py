"""Tests for open-source hygiene, icon generation, vault discovery, and lazy UI isolation."""

from __future__ import annotations

import json
import re
import struct
import subprocess
import sys
from pathlib import Path

from pka.core.paths import discover_obsidian_vaults
from pka.desktop.icon_gen import generate_ico_bytes
from pka.desktop.startup import is_autostart_enabled, set_autostart

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_no_hardcoded_personal_paths_in_source() -> None:
    """Open-source requirement: never hardcode personal vault or user-profile paths in source code."""
    forbidden_patterns = [
        re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+", re.IGNORECASE),
        re.compile(r"[A-Za-z]:[\\/]+[^\s\"']*知识库"),
        re.compile(r"[A-Za-z]:[\\/]+0\."),
    ]
    source_files = list((PROJECT_ROOT / "pka").rglob("*.py")) + [PROJECT_ROOT / "main.py"]
    for py_file in source_files:
        text = py_file.read_text(encoding="utf-8")
        for pat in forbidden_patterns:
            match = pat.search(text)
            assert match is None, f"Hardcoded personal path {match.group(0)!r} found in {py_file}"


def test_daemon_layer_never_imports_tkinter() -> None:
    """Verify extreme lightweight design: importing daemon modules never loads tkinter."""
    code = (
        "import sys; "
        "import pka.core.archiver, pka.core.directory_manager, pka.desktop.tray, pka.desktop.hotkeys; "
        "assert 'tkinter' not in sys.modules, 'tkinter must NOT be imported by background daemon!'; "
        "print('OK')"
    )
    res = subprocess.run([sys.executable, "-c", code], cwd=str(PROJECT_ROOT), capture_output=True, text=True, check=True)
    assert "OK" in res.stdout


def test_all_ui_modules_import_cleanly() -> None:
    """Verify all on-demand Tkinter UI modules import cleanly without errors."""
    import pka.desktop.ui.category_index
    import pka.desktop.ui.history_dialog
    import pka.desktop.ui.rename_dialog
    import pka.desktop.ui.settings_dialog
    import pka.desktop.ui.wizard

    assert callable(pka.desktop.ui.category_index.run_category_index_ui)
    assert callable(pka.desktop.ui.settings_dialog.run_settings_ui)
    assert callable(pka.desktop.ui.history_dialog.run_history_ui)
    assert callable(pka.desktop.ui.wizard.run_wizard_ui)
    assert callable(pka.desktop.ui.rename_dialog.run_rename_ui)


def test_generate_valid_ico_bytes() -> None:
    blob = generate_ico_bytes((16, 32, 48))
    reserved, img_type, count = struct.unpack_from("<HHH", blob, 0)
    assert reserved == 0
    assert img_type == 1
    assert count == 3
    assert len(blob) > 4000


def test_discover_obsidian_vaults_from_mock_json(tmp_path: Path) -> None:
    v1 = tmp_path / "vault_old"
    v2 = tmp_path / "vault_open"
    v1.mkdir()
    v2.mkdir()
    mock_json = tmp_path / "obsidian.json"
    mock_json.write_text(
        json.dumps(
            {
                "vaults": {
                    "a": {"path": str(v1), "ts": 1000, "open": False},
                    "b": {"path": str(v2), "ts": 500, "open": True},
                    "c": {"path": str(tmp_path / "nonexistent"), "ts": 9999, "open": True},
                }
            }
        ),
        encoding="utf-8",
    )
    found = discover_obsidian_vaults(mock_json)
    assert [v.path for v in found] == [v2, v1]


def test_autostart_registry_toggle_isolated() -> None:
    """Test HKCU Run toggle using an isolated test registry value name (cleaned up immediately)."""
    if sys.platform != "win32":
        return
    test_name = "PersonalKnowledgeAssistant_UnitTest_Temp"
    try:
        ok_on, _ = set_autostart(True, command='"C:\\Windows\\notepad.exe"', value_name=test_name)
        assert ok_on
        assert is_autostart_enabled(value_name=test_name) is True

        ok_off, _ = set_autostart(False, value_name=test_name)
        assert ok_off
        assert is_autostart_enabled(value_name=test_name) is False
    finally:
        set_autostart(False, value_name=test_name)
