"""generate_cases.py 单元测试。

固化两类"AI 友好"治本逻辑,防止回归:
1. _repair_inline_quotes / _parse_yaml_to_cases:修复 AI 生成 YAML 的半角引号语法错误。
2. _enforce_timeouts:按步骤类型(@adb 直通 / AI 操作)程序化兜底重算 timeout。
3. _AdbQuotingDumper:@adb: 指令输出为双引号(项目规则 §6)。
"""

import os
import sys

import pytest
import yaml

# generate_cases.py 位于工程根目录(tests 的上一级),确保可被导入
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import generate_cases as g  # noqa: E402


# ---------------------------------------------------------------------------
# _repair_inline_quotes / _parse_yaml_to_cases:引号容错
# ---------------------------------------------------------------------------


class TestRepairInlineQuotes:
    """AI 生成 YAML 的半角引号语法错误修复。"""

    def test_value_starting_with_quote_then_text_is_repaired(self):
        """值以半角引号开头但未整体包裹(真实失败样本)→ 修复后可解析。"""
        bad = (
            "- id: SF-X-01\n"
            "  steps:\n"
            "    - action: 点击\n"
            '      assertion: "默认"颜色选项外圈显示高亮选中态\n'
            "      timeout: 90\n"
        )
        # 原始内容应解析失败
        with pytest.raises(yaml.YAMLError):
            yaml.safe_load(bad)
        # 经 _parse_yaml_to_cases 修复后可解析,内部引号原样保留
        cases = g._parse_yaml_to_cases(bad)
        assert cases[0]["steps"][0]["assertion"] == '"默认"颜色选项外圈显示高亮选中态'

    def test_value_with_multiple_inner_quotes_is_repaired(self):
        """值含多个半角引号片段 → 修复后可解析。"""
        bad = (
            "- id: SF-X-02\n"
            "  steps:\n"
            '    - action: "@adb:edit_mode"\n'
            '      assertion: 页面底部显示包含"壁纸"、"图标风格"的功能栏\n'
            "      timeout: 15\n"
        )
        cases = g._parse_yaml_to_cases(bad)
        step = cases[0]["steps"][0]
        # 合法整体引号包裹的 @adb 指令不被误伤
        assert step["action"] == "@adb:edit_mode"
        assert step["assertion"] == '页面底部显示包含"壁纸"、"图标风格"的功能栏'

    def test_legitimate_quoted_scalar_not_mangled(self):
        """合法的整体双引号包裹值(无尾随内容)不应被改动。"""
        text = (
            "- id: SF-X-03\n"
            "  steps:\n"
            '    - action: "@adb:home"\n'
            "      assertion: 回到桌面\n"
            "      timeout: 15\n"
        )
        cases = g._parse_yaml_to_cases(text)
        assert cases[0]["steps"][0]["action"] == "@adb:home"

    def test_value_with_single_quote_inside_is_escaped(self):
        """修复时若值本身含单引号,需按 YAML 规则转义('')后整体单引号包裹。"""
        repaired = g._repair_inline_quotes('assertion: "默认"值含\'单引号\'测试')
        # 修复结果应能被 YAML 正确解析,且单引号原样保留
        data = yaml.safe_load(repaired)
        assert data["assertion"] == '"默认"值含\'单引号\'测试'

    def test_plain_text_without_quotes_unchanged(self):
        """无半角引号的普通行不受影响。"""
        text = (
            "- id: SF-X-04\n"
            "  steps:\n"
            "    - action: 点击图标风格\n"
            "      assertion: 页面顶部显示标题图标风格\n"
        )
        cases = g._parse_yaml_to_cases(text)
        assert cases[0]["steps"][0]["assertion"] == "页面顶部显示标题图标风格"


# ---------------------------------------------------------------------------
# _enforce_timeouts:timeout 程序化兜底
# ---------------------------------------------------------------------------


class TestEnforceTimeouts:
    """按步骤类型强制重算 step.timeout 与 case.timeout。"""

    def test_adb_step_gets_short_timeout(self):
        """@adb: 直通步骤 step.timeout = 15。"""
        case = {"steps": [{"action": "@adb:home", "assertion": "回到桌面"}]}
        g._enforce_timeouts(case)
        assert case["steps"][0]["timeout"] == g._ADB_STEP_TIMEOUT == 15

    def test_ai_step_gets_long_timeout(self):
        """AI 操作步骤 step.timeout = 90。"""
        case = {"steps": [{"action": "点击图标风格", "assertion": "进入"}]}
        g._enforce_timeouts(case)
        assert case["steps"][0]["timeout"] == g._AI_STEP_TIMEOUT == 90

    def test_case_timeout_has_floor_120(self):
        """少量步骤时 case.timeout 不低于下限 120。"""
        case = {"steps": [{"action": "@adb:home"}, {"action": "点击"}]}
        g._enforce_timeouts(case)
        assert case["timeout"] == 120

    def test_case_timeout_scales_with_ai_steps(self):
        """多 AI 步时 case.timeout 按 Σ预算×1.2 放大(8 AI 步 → 336)。"""
        case = {"steps": [{"action": f"AI步骤{i}"} for i in range(8)]}
        g._enforce_timeouts(case)
        assert case["timeout"] == int(8 * g._AI_STEP_BUDGET * 1.2) == 336

    def test_existing_larger_timeout_preserved(self):
        """研发显式调大的 timeout 取较大值,不被压低。"""
        case = {
            "timeout": 999,
            "steps": [{"action": "@adb:home", "timeout": 60}],
        }
        g._enforce_timeouts(case)
        assert case["steps"][0]["timeout"] == 60  # max(60, 15)
        assert case["timeout"] == 999  # max(999, computed)

    def test_no_steps_is_noop(self):
        """无 steps 字段时不报错、不写 timeout。"""
        case = {"name": "x"}
        g._enforce_timeouts(case)
        assert "timeout" not in case


# ---------------------------------------------------------------------------
# _AdbQuotingDumper:@adb 指令双引号输出
# ---------------------------------------------------------------------------


class TestAdbQuotingDumper:
    """@adb: 指令应以双引号输出,普通文本不加引号。"""

    def test_adb_action_dumped_with_double_quotes(self):
        data = {"setup": [{"action": "@adb:home"}]}
        out = yaml.dump(
            data, Dumper=g._AdbQuotingDumper, allow_unicode=True,
            default_flow_style=False, sort_keys=False,
        )
        assert 'action: "@adb:home"' in out

    def test_plain_text_not_quoted(self):
        data = {"steps": [{"action": "点击图标风格"}]}
        out = yaml.dump(
            data, Dumper=g._AdbQuotingDumper, allow_unicode=True,
            default_flow_style=False, sort_keys=False,
        )
        assert "action: 点击图标风格" in out
        assert '"点击图标风格"' not in out

    def test_dumped_yaml_roundtrips(self):
        """双引号输出仍可被正确解析回原值。"""
        data = {"setup": [{"action": "@adb:edit_mode"}], "name": "图标风格"}
        out = yaml.dump(
            data, Dumper=g._AdbQuotingDumper, allow_unicode=True,
            default_flow_style=False, sort_keys=False,
        )
        assert yaml.safe_load(out) == data


# ---------------------------------------------------------------------------
# _ai_render_case_with_retry + _log_fallback:失败重试与回退诊断落盘
# ---------------------------------------------------------------------------


class _FakeAIClient:
    """模拟 AIClient.complete_yaml:按预设的返回序列依次产出(字符串或抛异常)。"""

    def __init__(self, responses):
        self._responses = list(responses)
        self.call_count = 0

    def complete_yaml(self, system_prompt, user_prompt, **kwargs):
        self.call_count += 1
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


_GOOD_YAML = (
    "- id: SF-202601-000001-01\n"
    "  name: 图标风格\n"
    "  module: app-launcher\n"
    "  steps:\n"
    '    - action: "@adb:home"\n'
    "      assertion: 回到桌面\n"
)


class TestAIRenderWithRetry:
    """AI 渲染失败重试与回退落盘。"""

    def test_first_attempt_success_no_retry(self):
        client = _FakeAIClient([_GOOD_YAML])
        case = g._ai_render_case_with_retry(
            ai_client=client, user_prompt="x", source_label="t", output_path=None,
        )
        assert case is not None
        assert case["name"] == "图标风格"
        assert client.call_count == 1  # 一次成功,不重试

    def test_retry_after_schema_error_then_success(self):
        """首次 SchemaError(坏 YAML),重试一次成功。"""
        bad = "这不是合法的 YAML 列表: : :"
        client = _FakeAIClient([g.SchemaError("坏YAML", raw_output=bad), _GOOD_YAML])
        case = g._ai_render_case_with_retry(
            ai_client=client, user_prompt="x", source_label="t", output_path=None,
        )
        assert case is not None
        assert client.call_count == 2  # 重试了一次

    def test_all_attempts_fail_returns_none_and_logs(self, tmp_path):
        """重试耗尽后返回 None,并把诊断写入 <output>.fallback.log。"""
        out = tmp_path / "cases.yaml"
        bad_raw = '  assertion: "默认"颜色...\n'
        client = _FakeAIClient([
            g.SchemaError("坏YAML-1", raw_output=bad_raw),
            g.SchemaError("坏YAML-2", raw_output=bad_raw),
        ])
        case = g._ai_render_case_with_retry(
            ai_client=client, user_prompt="测试输入提示词",
            source_label="CSV 行 5: 图标风格", output_path=str(out),
        )
        assert case is None
        assert client.call_count == 1 + g.AI_FALLBACK_RETRIES
        log_p = out.with_suffix(out.suffix + g.FALLBACK_LOG_SUFFIX)
        assert log_p.exists()
        content = log_p.read_text(encoding="utf-8")
        assert "SchemaError" in content
        assert "测试输入提示词" in content
        assert "默认" in content  # AI 原始输出被记录

    def test_aiunavailable_records_error_type(self, tmp_path):
        """AIUnavailable 回退时落盘记录底层 error_type。"""
        out = tmp_path / "cases.yaml"
        client = _FakeAIClient([
            g.AIUnavailable("超时", error_type="APITimeoutError"),
            g.AIUnavailable("超时", error_type="APITimeoutError"),
        ])
        case = g._ai_render_case_with_retry(
            ai_client=client, user_prompt="p", source_label="t", output_path=str(out),
        )
        assert case is None
        log_p = out.with_suffix(out.suffix + g.FALLBACK_LOG_SUFFIX)
        assert "AIUnavailable/APITimeoutError" in log_p.read_text(encoding="utf-8")

    def test_log_fallback_noop_when_no_output_path(self):
        """output_path 为空时不落盘、不报错。"""
        g._log_fallback(
            output_path=None, source_label="t", user_prompt="p",
            error_type="SchemaError", error_message="m", raw_output="r",
        )  # 不抛异常即通过


# ---------------------------------------------------------------------------
# _normalize_tags:字符串型 tags 归一化为列表
# ---------------------------------------------------------------------------


class TestNormalizeTags:
    """AI 偶发把 tags 写成分隔字符串,需归一化为列表(否则 validate 跳过用例)。"""

    def test_comma_separated_string(self):
        case = {"tags": "景深布局,拖拽"}
        g._normalize_tags(case)
        assert case["tags"] == ["景深布局", "拖拽"]

    def test_mixed_separators(self):
        case = {"tags": "标签1；标签2、标签3，标签4"}
        g._normalize_tags(case)
        assert case["tags"] == ["标签1", "标签2", "标签3", "标签4"]

    def test_single_value_string_becomes_list(self):
        case = {"tags": "单标签"}
        g._normalize_tags(case)
        assert case["tags"] == ["单标签"]

    def test_already_list_unchanged(self):
        case = {"tags": ["a", "b"]}
        g._normalize_tags(case)
        assert case["tags"] == ["a", "b"]

    def test_empty_list_dropped(self):
        """空列表 tags 应删键,交给 setdefault 兜底(防止绕过默认值后被 validate 判空)。"""
        case = {"tags": []}
        g._normalize_tags(case)
        assert "tags" not in case

    def test_none_tags_dropped(self):
        case = {"tags": None}
        g._normalize_tags(case)
        assert "tags" not in case

    def test_list_with_blank_items_cleaned(self):
        case = {"tags": ["a", "", "  ", "b"]}
        g._normalize_tags(case)
        assert case["tags"] == ["a", "b"]

    def test_empty_list_falls_back_to_default(self):
        """端到端:空列表 tags 经 _apply_defaults_to_case 兜底为默认并通过校验。"""
        case = {
            "id": "SF-202601-000010-01", "name": "x", "module": "app-launcher",
            "priority": "P0", "tags": [],
            "steps": [{"action": "@adb:home", "assertion": "回到桌面"}],
        }
        d = g.Defaults(responsibility_field="桌面", dept_l3="桌面开发部", dept_l2="系统应用开发部")
        out = g._apply_defaults_to_case(case, d)
        assert out["tags"] == ["冒烟用例"]
        assert g.validate_case(out).ok

    def test_empty_string_dropped(self):
        case = {"tags": "  ,  ；"}
        g._normalize_tags(case)
        assert "tags" not in case

    def test_apply_defaults_normalizes_string_tags(self):
        """端到端:_apply_defaults_to_case 应把字符串 tags 修成列表并通过校验。"""
        case = {
            "id": "SF-202601-000009-01", "name": "x", "module": "app-launcher",
            "priority": "P0", "tags": "景深布局,拖拽",
            "steps": [{"action": "@adb:home", "assertion": "回到桌面"}],
        }
        d = g.Defaults(responsibility_field="桌面", dept_l3="桌面开发部", dept_l2="系统应用开发部")
        out = g._apply_defaults_to_case(case, d)
        assert out["tags"] == ["景深布局", "拖拽"]
        v = g.validate_case(out)
        assert v.ok, v.missing_required
