"""真实环境集成测试只在具有独立观察样本时运行。"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def require_real_environment(real_environment: dict) -> None:
    """读写运行防线已统一在 tests/conftest.py，避免 UI 或单元测试绕过。"""
    if not real_environment:
        pytest.skip("未配置本机真实 GoH 只读验收样本。")
