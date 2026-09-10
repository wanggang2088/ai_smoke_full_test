"""四类代表场景的 legacy/explicit YAML 兼容回归。

这些 fixture 只验证共用框架的解析和契约归一化，不迁移或修改 07-参考 下的真实用例。
"""

from __future__ import annotations

import copy

import pytest
import yaml

from autoglm_test.loader import TestCaseLoader


_CASES = {
    "calculator": {
        "id": "SF-202609-100001-01",
        "name": "Calculator 基础计算",
        "legacy_steps": [
            {"action": "打开 Calculator 应用", "assertion": "页面显示 Calculator"},
            {"action": "输入 2 + 2 并点击等号", "assertion": "结果显示 4"},
        ],
        "explicit_steps": [
            {
                "action": "打开 Calculator 应用",
                "action_type": "agent",
                "action_params": {"instruction": "打开 Calculator 应用"},
                "assertion": "页面显示 Calculator",
                "assertion_type": "visual",
                "assertion_params": {"expected": "页面显示 Calculator"},
            },
            {
                "action": "点击等号",
                "action_type": "tap",
                "action_params": {"x": 0.88, "y": 0.82},
                "assertion": "结果显示 4",
                "assertion_type": "visual",
            },
        ],
        "expected_legacy": [("agent", "visual"), ("agent", "visual")],
        "expected_explicit": [("agent", "visual"), ("tap", "visual")],
    },
    "fonts": {
        "id": "SF-202609-100002-01",
        "name": "Fonts 页面入口与标题",
        "legacy_steps": [
            {
                "action": "在 Themes 页面向上滑动到 Fonts 可见",
                "replay_swipe": [0.50, 0.82, 0.50, 0.28, 500],
                "assertion": "页面出现 Fonts 入口",
            },
            {
                "action": "点击 Fonts",
                "replay_ratio": [0.50, 0.42],
                "assertion": "标题显示 Fonts",
            },
        ],
        "explicit_steps": [
            {
                "action": "向上滑动 Themes 页面",
                "action_type": "swipe",
                "action_params": {
                    "x1": 0.50,
                    "y1": 0.82,
                    "x2": 0.50,
                    "y2": 0.28,
                    "duration_ms": 500,
                },
                "assertion": "页面出现 Fonts 入口",
                "assertion_type": "visual",
            },
            {
                "action": "点击 Fonts",
                "action_type": "tap",
                "action_params": {"x": 0.50, "y": 0.42},
                "assertion": "标题显示 Fonts",
                "assertion_type": "visual",
            },
        ],
        "expected_legacy": [("swipe", "visual"), ("tap", "visual")],
        "expected_explicit": [("swipe", "visual"), ("tap", "visual")],
    },
    "mini_mode": {
        "id": "SF-202609-100003-01",
        "name": "Mini Mode 切换",
        "legacy_steps": [
            {
                "action": "@adb:shell am start -a android.settings.DISPLAY_SETTINGS",
                "assertion": "已进入显示相关设置页",
            },
            {
                "action": "点击 Mini Mode",
                "assertion": "Mini Mode 右侧为蓝色高亮选中圆环",
            },
        ],
        "explicit_steps": [
            {
                "action": "@adb:shell am start -a android.settings.DISPLAY_SETTINGS",
                "action_type": "adb",
                "action_params": {
                    "command": "shell am start -a android.settings.DISPLAY_SETTINGS"
                },
                "assertion": "已进入显示相关设置页",
                "assertion_type": "visual",
            },
            {
                "action": "点击 Mini Mode",
                "action_type": "tap",
                "action_params": {"x": 0.50, "y": 0.62},
                "assertion": "Mini Mode 右侧为蓝色高亮选中圆环",
                "assertion_type": "visual",
            },
        ],
        "expected_legacy": [("adb", "visual"), ("agent", "visual")],
        "expected_explicit": [("adb", "visual"), ("tap", "visual")],
    },
    "rotation": {
        "id": "SF-202609-100004-01",
        "name": "Rotation 横竖屏切换",
        "legacy_steps": [
            {
                "action": "@adb:rotate_landscape",
                "assertion": "当前界面已切换为横屏布局",
            },
            {
                "action": "@adb:rotate_portrait",
                "assertion": "当前界面已切换为竖屏布局",
            },
        ],
        "explicit_steps": [
            {
                "action": "@adb:rotate_landscape",
                "action_type": "adb",
                "action_params": {"command": "rotate_landscape"},
                "assertion": "@adb:shell settings get system user_rotation => contains 1",
                "assertion_type": "cmd",
                "assertion_params": {"expected": "1"},
            },
            {
                "action": "@adb:rotate_portrait",
                "action_type": "adb",
                "action_params": {"command": "rotate_portrait"},
                "assertion": "竖屏布局正确",
                "assertion_type": "visual",
            },
        ],
        "expected_legacy": [("adb", "visual"), ("adb", "visual")],
        "expected_explicit": [("adb", "cmd"), ("adb", "visual")],
    },
}


def _write_case(tmp_path, name: str, steps: list[dict]) -> str:
    case = {
        "id": _CASES[name]["id"],
        "name": _CASES[name]["name"],
        "module": "framework-compatibility",
        "priority": "P0",
        "tags": [name, "compatibility"],
        "steps": steps,
    }
    path = tmp_path / f"{name}.yaml"
    path.write_text(yaml.safe_dump(case, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("name", sorted(_CASES))
@pytest.mark.parametrize("variant", ("legacy", "explicit"))
def test_representative_case_loads_and_normalizes(tmp_path, name, variant):
    spec = _CASES[name]
    steps = copy.deepcopy(spec[f"{variant}_steps"])
    case = TestCaseLoader().load_case(_write_case(tmp_path, name, steps))

    expected = spec[f"expected_{variant}"]
    assert [(step.action_type, step.assertion_type) for step in case.steps] == expected
    assert TestCaseLoader().validate(case) == []

    if name == "fonts":
        assert case.steps[0].action_params["duration_ms"] == 500
        assert case.steps[1].action_params == {"x": 0.50, "y": 0.42}
    if name == "rotation" and variant == "explicit":
        assert case.steps[0].assertion_params["expected"] == "1"


@pytest.mark.parametrize("name", sorted(_CASES))
def test_representative_case_as_suite_preserves_validation_contract(tmp_path, name):
    spec = _CASES[name]
    path = _write_case(tmp_path, name, copy.deepcopy(spec["explicit_steps"]))
    suite_path = tmp_path / f"{name}_suite.yaml"
    suite_path.write_text(
        yaml.safe_dump(
            {"suite": {"name": f"{name} compatibility"}, "cases": [yaml.safe_load(open(path, encoding="utf-8").read())]},
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    suite = TestCaseLoader().load_suite(str(suite_path))
    assert TestCaseLoader().validate_suite(suite) == []
