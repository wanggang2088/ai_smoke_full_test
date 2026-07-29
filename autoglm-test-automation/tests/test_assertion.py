"""AssertionChecker 单元测试（模型 API 调用已 mock）"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from autoglm_test.assertion import (
    AssertionChecker,
    _build_messages,
    _clamp,
    _parse_response,
)
from autoglm_test.exceptions import AssertionCheckError
from autoglm_test.models import AssertResult


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_client(raw_content: str) -> MagicMock:
    """创建一个返回指定 raw_content 的 mock model client。"""
    client = MagicMock()
    client.request.return_value = SimpleNamespace(raw_content=raw_content)
    return client


SCREENSHOT_B64 = "iVBORw0KGgoAAAANSUhEUg=="  # 占位 base64


# ---------------------------------------------------------------------------
# _clamp 辅助函数测试
# ---------------------------------------------------------------------------

class TestClamp:
    def test_within_range(self):
        assert _clamp(0.5) == 0.5

    def test_below_zero(self):
        assert _clamp(-0.3) == 0.0

    def test_above_one(self):
        assert _clamp(1.5) == 1.0

    def test_exact_boundaries(self):
        assert _clamp(0.0) == 0.0
        assert _clamp(1.0) == 1.0


# ---------------------------------------------------------------------------
# _build_messages 测试
# ---------------------------------------------------------------------------

class TestBuildMessages:
    def test_structure(self):
        msgs = _build_messages("abc123", "页面显示了搜索结果")
        assert len(msgs) == 2
        assert msgs[0]["role"] == "system"
        assert msgs[1]["role"] == "user"
        # user message 应包含 image_url 和 text
        content = msgs[1]["content"]
        assert len(content) == 2
        assert content[0]["type"] == "image_url"
        assert "abc123" in content[0]["image_url"]["url"]
        assert content[1]["type"] == "text"
        assert "页面显示了搜索结果" in content[1]["text"]

    def test_prompt_is_anti_leading(self):
        """裁判 prompt 应去诱导：要求给实际证据、不可见不判成立、且强制只输出一行 JSON。"""
        from autoglm_test.assertion import _SYSTEM_PROMPT

        assert "证据" in _SYSTEM_PROMPT
        assert "无法确认" in _SYSTEM_PROMPT
        assert "JSON" in _SYSTEM_PROMPT
        # user 提问应要求把证据写进 explanation、只输出 JSON（中立核对而非诱导）
        msgs = _build_messages("x", "某开关处于关闭状态")
        user_text = msgs[1]["content"][1]["text"]
        assert "证据" in user_text
        assert "JSON" in user_text


# ---------------------------------------------------------------------------
# _parse_response 测试
# ---------------------------------------------------------------------------

class TestParseResponse:
    def test_valid_json(self):
        raw = json.dumps({"passed": True, "confidence": 0.85, "explanation": "看到了搜索结果"})
        result = _parse_response(raw, "页面显示了搜索结果")
        assert isinstance(result, AssertResult)
        assert result.passed is True
        assert result.confidence == 0.85
        assert result.explanation == "看到了搜索结果"
        assert result.assertion == "页面显示了搜索结果"

    def test_invalid_json(self):
        # 既非 JSON、也无 passed 字段 → 仍报错（容错有下限）
        with pytest.raises(AssertionCheckError, match="无法解析"):
            _parse_response("not json at all", "断言")

    def test_missing_passed_field(self):
        raw = json.dumps({"confidence": 0.9, "explanation": "ok"})
        with pytest.raises(AssertionCheckError, match="passed"):
            _parse_response(raw, "断言")

    def test_missing_confidence_field_defaults(self):
        # 容错：缺 confidence 不再报错，默认 0.5
        raw = json.dumps({"passed": True, "explanation": "ok"})
        result = _parse_response(raw, "断言")
        assert result.passed is True
        assert result.confidence == 0.5
        assert result.explanation == "ok"

    def test_missing_explanation_field_defaults(self):
        # 容错：缺 explanation 不再报错，默认空串
        raw = json.dumps({"passed": True, "confidence": 0.9})
        result = _parse_response(raw, "断言")
        assert result.passed is True
        assert result.confidence == 0.9
        assert result.explanation == ""

    def test_free_text_with_embedded_json(self):
        # 自由文本前导分析 + 内嵌 JSON 块 → 能提取
        raw = '让我分析一下。\n{"passed": true, "confidence": 1.0, "explanation": "底部功能栏可见"}'
        result = _parse_response(raw, "断言")
        assert result.passed is True
        assert result.confidence == 1.0
        assert result.explanation == "底部功能栏可见"

    def test_markdown_fenced_json(self):
        # ```json 围栏包裹 → 能提取
        raw = '```json\n{"passed": false, "confidence": 0.7, "explanation": "未出现"}\n```'
        result = _parse_response(raw, "断言")
        assert result.passed is False
        assert result.confidence == 0.7

    def test_confidence_clamped_above_one(self):
        raw = json.dumps({"passed": True, "confidence": 1.5, "explanation": "ok"})
        result = _parse_response(raw, "断言")
        assert result.confidence == 1.0

    def test_confidence_clamped_below_zero(self):
        raw = json.dumps({"passed": False, "confidence": -0.3, "explanation": "no"})
        result = _parse_response(raw, "断言")
        assert result.confidence == 0.0

    def test_chinese_verdict_inconsistent_means_fail(self):
        """模型只输出中文散文结论"与截图不一致"（无 JSON）→ 应识别为 FAIL，而非降级放行。"""
        raw = "Follow System Colors 开关为灰色处于关闭状态，描述（开启）与截图不一致。"
        result = _parse_response(raw, "Follow System Colors 开关处于开启状态")
        assert result.passed is False
        assert result.confidence == 0.6

    def test_chinese_verdict_consistent_means_pass(self):
        """模型只输出中文散文结论"与截图一致"（无 JSON）→ 应识别为 PASS。"""
        raw = "页面底部显示壁纸、小部件、设置等选项，该描述与截图一致。"
        result = _parse_response(raw, "页面底部显示功能栏")
        assert result.passed is True
        assert result.confidence == 0.6

    def test_chinese_verdict_negative_not_shadowed_by_yizhi(self):
        """否定结论含"不一致"，不能被"一致"子串误判为成立。"""
        raw = "形状未变为圆形，与描述不一致。"
        result = _parse_response(raw, "形状切换为圆形")
        assert result.passed is False


# ---------------------------------------------------------------------------
# AssertionChecker.check 测试
# ---------------------------------------------------------------------------

class TestAssertionCheckerCheck:
    def test_successful_check(self):
        """正常调用：模型返回有效 JSON，check 返回正确的 AssertResult。"""
        raw = json.dumps({"passed": True, "confidence": 0.92, "explanation": "搜索结果已显示"})
        client = _make_client(raw)
        checker = AssertionChecker(client)

        result = checker.check(SCREENSHOT_B64, "页面显示了搜索结果")

        assert result.passed is True
        assert result.confidence == 0.92
        assert result.explanation == "搜索结果已显示"
        assert result.assertion == "页面显示了搜索结果"
        client.request.assert_called_once()

    def test_api_failure_raises(self):
        """模型 API 调用抛出异常时，check 应抛出 AssertionCheckError。"""
        client = MagicMock()
        client.request.side_effect = ConnectionError("network error")
        checker = AssertionChecker(client)

        with pytest.raises(AssertionCheckError, match="模型 API 调用失败"):
            checker.check(SCREENSHOT_B64, "断言")

    def test_confidence_clamped_in_check(self):
        """confidence 超出 [0, 1] 范围时应被 clamp。"""
        raw = json.dumps({"passed": False, "confidence": 2.0, "explanation": "超出范围"})
        client = _make_client(raw)
        checker = AssertionChecker(client)

        result = checker.check(SCREENSHOT_B64, "断言")
        assert result.confidence == 1.0

    def test_failed_assertion(self):
        """断言判定为失败时，passed 应为 False。"""
        raw = json.dumps({"passed": False, "confidence": 0.8, "explanation": "未找到预期内容"})
        client = _make_client(raw)
        checker = AssertionChecker(client)

        result = checker.check(SCREENSHOT_B64, "页面显示了搜索结果")
        assert result.passed is False

    def test_response_as_plain_string(self):
        """当 response 没有 raw_content 属性时，应回退到 str(response)。"""
        raw = json.dumps({"passed": True, "confidence": 0.7, "explanation": "ok"})
        client = MagicMock()
        # 返回一个没有 raw_content 属性的普通字符串
        client.request.return_value = raw
        checker = AssertionChecker(client)

        result = checker.check(SCREENSHOT_B64, "断言")
        assert result.passed is True
        assert result.confidence == 0.7


# ---------------------------------------------------------------------------
# VisionJudgeClient / build_judge_client（独立视觉断言裁判，P0+P1）
# ---------------------------------------------------------------------------

class TestVisionJudgeClient:
    def test_build_returns_none_without_api_key(self):
        from autoglm_test.assertion import build_judge_client

        assert build_judge_client(api_key="", base_url="https://x") is None

    def test_request_caps_max_tokens_and_returns_content(self, monkeypatch):
        """裁判请求应传入 max_tokens 上限与指定模型，并返回 raw_content。"""
        import openai

        from autoglm_test import assertion as A

        fake_resp = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content='{"passed": true, "confidence": 1.0, "explanation": "ok"}'
                    )
                )
            ]
        )
        create_mock = MagicMock(return_value=fake_resp)
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
        )
        monkeypatch.setattr(openai, "OpenAI", MagicMock(return_value=fake_client))

        jc = A.VisionJudgeClient(
            api_key="k", base_url="https://u", model="glm-4.5v", max_tokens=300
        )
        resp = jc.request([{"role": "user", "content": "x"}])

        assert resp.raw_content == '{"passed": true, "confidence": 1.0, "explanation": "ok"}'
        assert create_mock.call_args.kwargs["max_tokens"] == 300
        assert create_mock.call_args.kwargs["model"] == "glm-4.5v"

    def test_default_model_from_env(self, monkeypatch):
        """未显式指定 model 时，应从 AUTOGLM_ASSERT_MODEL 读取（缺省见 _DEFAULT_ASSERT_MODEL）。"""
        import openai

        from autoglm_test import assertion as A

        monkeypatch.setattr(openai, "OpenAI", MagicMock(return_value=SimpleNamespace()))
        monkeypatch.setenv("AUTOGLM_ASSERT_MODEL", "glm-4v-plus")

        jc = A.VisionJudgeClient(api_key="k", base_url="https://u")
        assert jc.model == "glm-4v-plus"

    def test_judge_client_works_with_assertion_checker(self, monkeypatch):
        """VisionJudgeClient 可直接驱动 AssertionChecker（接口契约一致）。"""
        import openai

        from autoglm_test import assertion as A

        fake_resp = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content='{"passed": false, "confidence": 0.8, "explanation": "未出现"}'
                    )
                )
            ]
        )
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=MagicMock(return_value=fake_resp))
            )
        )
        monkeypatch.setattr(openai, "OpenAI", MagicMock(return_value=fake_client))

        jc = A.VisionJudgeClient(api_key="k", base_url="https://u")
        checker = AssertionChecker(jc)
        result = checker.check(SCREENSHOT_B64, "页面出现结果列表")

        assert result.passed is False
        assert result.confidence == 0.8


# ---------------------------------------------------------------------------
# 推理型模型空 content 兜底（断言大面积「降级放行」根因修复）
# ---------------------------------------------------------------------------

class TestEmptyContentFallback:
    """推理型模型（如 glm-4.5v）思考占满 max_tokens → content 空串。

    修复前：空串进解析 → 五级容错全失效 → 断言降级放行（需人工复核）。
    修复后：回落读 reasoning_content；两者皆空则给出【指向性明确】的报错。
    """

    def _judge(self, monkeypatch, content, reasoning=None):
        import openai

        from autoglm_test import assertion as A

        msg_kwargs = {"content": content}
        if reasoning is not None:
            msg_kwargs["reasoning_content"] = reasoning
        fake_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(**msg_kwargs), finish_reason="length")]
        )
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=MagicMock(return_value=fake_resp))
            )
        )
        monkeypatch.setattr(openai, "OpenAI", MagicMock(return_value=fake_client))
        return A.VisionJudgeClient(api_key="k", base_url="https://u")

    def test_falls_back_to_reasoning_content(self, monkeypatch):
        """content 空 → 用 reasoning_content，配合中文结论兜底仍能判定。"""
        jc = self._judge(
            monkeypatch,
            content="",
            reasoning="截图显示处于桌面主屏，图标与壁纸可见，与描述一致。",
        )
        resp = jc.request([{"role": "user", "content": "x"}])
        assert "与描述一致" in resp.raw_content

        result = _parse_response(resp.raw_content, "当前处于桌面主屏")
        assert result.passed is True

    def test_reasoning_json_also_parsed(self, monkeypatch):
        """reasoning_content 里若已含 JSON，同样能解析出结构化结果。"""
        jc = self._judge(
            monkeypatch,
            content="",
            reasoning='{"passed": false, "confidence": 0.9, "explanation": "不在主屏"}',
        )
        result = _parse_response(jc.request([]).raw_content, "当前处于桌面主屏")
        assert result.passed is False
        assert result.confidence == 0.9

    def test_both_empty_gives_actionable_error(self, monkeypatch):
        """content 与 reasoning 皆空 → 报错文案要指向 AUTOGLM_ASSERT_MODEL / max_tokens。"""
        jc = self._judge(monkeypatch, content="", reasoning="")
        raw = jc.request([]).raw_content

        with pytest.raises(AssertionCheckError) as ei:
            _parse_response(raw, "当前处于桌面主屏")
        msg = str(ei.value)
        assert "空内容" in msg
        assert "AUTOGLM_ASSERT_MODEL" in msg  # 指明怎么修

    def test_empty_error_distinct_from_format_error(self):
        """空内容与「格式不对」是两类错误，文案必须可区分（否则无法定位根因）。"""
        with pytest.raises(AssertionCheckError) as empty_ei:
            _parse_response("   ", "断言")
        with pytest.raises(AssertionCheckError) as fmt_ei:
            _parse_response("some text without verdict", "断言")
        assert "空内容" in str(empty_ei.value)
        assert "空内容" not in str(fmt_ei.value)


class TestDefaultAssertModelIsNonReasoning:
    def test_default_model_is_non_reasoning_paid_tier(self):
        """默认裁判模型：非推理型（避免 content 空）且非免费档（避免共享池 429）。"""
        from autoglm_test.assertion import _DEFAULT_ASSERT_MODEL

        assert _DEFAULT_ASSERT_MODEL == "glm-4.6v-flashx"
        # flash（无 x）是完全免费档，共享池并发配额极低，不可作默认
        assert not _DEFAULT_ASSERT_MODEL.endswith("-flash")

    def test_max_tokens_has_headroom(self):
        """max_tokens 要留余量，防止万一配成推理型模型时 content 被截空。"""
        from autoglm_test.assertion import _DEFAULT_ASSERT_MAX_TOKENS

        assert _DEFAULT_ASSERT_MAX_TOKENS >= 1000
