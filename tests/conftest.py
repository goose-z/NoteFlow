"""Shared pytest fixtures using isolated temporary vaults and data directories.

Tests NEVER touch the user's real knowledge base or %APPDATA% configuration.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

# Ensure project root is importable
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from pka.core.config_store import create_default_config, save_config
from pka.core.directory_manager import add_category, sync_directories

SAMPLE_VAULT_TREE: dict[str, list[str]] = {
    "01 当前项目": ["课程实验与报告", "六级备考", "实习求职"],
    "02 长期发展": ["沟通与表达", "技术能力", "健康与生活管理", "英语能力", "职业规划"],
    "03 知识资源": ["计算机专业知识", "商业与行业认知", "售前与解决方案", "学习方法", "云计算与网络"],
    "04 个人资产": ["个人能力证明", "家教经历", "简历版本", "竞赛经历", "项目成果"],
    "05 个人思考": ["经验与教训", "决策记录", "每日复盘", "职业思考"],
    "99 附件资源": ["图片", "PDF", "Word", "Excel", "PPT", "代码", "其他附件"],
}


@pytest.fixture
def isolated_env(tmp_path: Path) -> tuple[Path, Path, dict[str, Any]]:
    """Create an isolated temporary vault + isolated data_dir with exact canonical codes."""
    vault = tmp_path / "test_vault"
    data_dir = tmp_path / "test_data"
    vault.mkdir()
    data_dir.mkdir()

    for parent, subs in SAMPLE_VAULT_TREE.items():
        for sub in subs:
            (vault / parent / sub).mkdir(parents=True, exist_ok=True)

    # Standard root docs that must never be archived
    (vault / "00 知识库首页.md").write_text("# 首页\n", encoding="utf-8")
    (vault / "00 分类索引.md").write_text("# 索引\n", encoding="utf-8")
    (vault / "00 使用说明.md").write_text("# 说明\n", encoding="utf-8")

    cfg = create_default_config(vault_path=str(vault))
    # Populate exact mapping order matching Section 2
    for parent, subs in SAMPLE_VAULT_TREE.items():
        if parent == "99 附件资源":
            continue
        for sub in subs:
            add_category(cfg, parent, sub)

    sync_directories(cfg)
    save_config(cfg, data_dir)
    return vault, data_dir, cfg
