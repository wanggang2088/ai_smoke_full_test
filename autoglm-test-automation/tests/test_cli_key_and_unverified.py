# -*- coding: utf-8 -*-
"""CLI 侧两个"静默通过"缺陷的回归守卫。

背景（实测踩到）：本机 .env 是从 .env.example 直接复制的，AUTOGLM_API_KEY 还是占位符
`your-api-key-here`。而模型 API 预检整块写在 `try: from phone_agent ...` 里，
Open-AutoGLM 没装 → ImportError → **预检被连带跳过**。于是：
  - 启动阶段一声不响；
  - 跑到每条断言才失败 → 断言解析失败 → 降级放行 → 步骤记 PASSED；
  - 退出码 0、摘要全绿，实际一条都没验到。

守两件事：
  1. 占位符 KEY 被识别为"未配置"（本地零成本，比等网络回 401 更早）；
  2. 未有效验证的步骤被统计出来（confidence<0.6 或 assert_result 为 None）。
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from autoglm_test.__main__ import (                    # noqa: E402
    MIN_BUSINESS_CONFIDENCE,
    count_unverified,
    looks_like_placeholder_key,
    resolve_api_key,
)
from autoglm_test.models import (                      # noqa: E402
    AssertResult,
    CaseResult,
    CaseStatus,
    Priority,
    StepResult,
    StepStatus,
    SuiteResult,
    TestCase,
    TestStep,
    TestSuite,
)


class TestPlaceholderKey:
    @pytest.mark.parametrize(
        "key",
        [
            "your-api-key-here",      # .env.example 里的原文，实测就是它
            "YOUR-API-KEY-HERE",
            "your_api_key",
            "changeme",
            "xxxxxxxx",
            "<你的KEY>",
            "TODO",
        ],
    )
    def test_占位符被识别(self, key):
        assert looks_like_placeholder_key(key)

    @pytest.mark.parametrize(
        "key",
        [
            # 真实智谱 KEY 形态：十六进制 + "." + 十六进制，总长 49，不含 x/占位词
            "34f7a1b2c3d4e5f6a7b8c9d0e1f2a3b4.5c6d7e8f9a0b1c2d",
            "7f2b0011223344556677889900aabbcc.ddeeff0011223344",
        ],
    )
    def test_真实KEY不被误判(self, key):
        assert len(key) == 49
        assert not looks_like_placeholder_key(key)

    def test_空值不算占位符(self):
        """空是"没配"，不是"配错了"，提示文案不同，不能混。"""
        assert not looks_like_placeholder_key("")
        assert not looks_like_placeholder_key(None)

    def test_resolve_把占位符当未配置(self, monkeypatch, capsys):
        monkeypatch.setenv("AUTOGLM_API_KEY", "your-api-key-here")
        assert resolve_api_key() == ""
        out = capsys.readouterr().out
        assert "占位符" in out
        assert "降级放行" in out          # 必须讲清后果，否则会被当成无害告警
        assert "your-api-key-here" not in out   # 只回显指纹，不整条打出来

    def test_resolve_真实KEY原样返回(self, monkeypatch):
        real = "34f7a1b2c3d4e5f6a7b8c9d0e1f2a3b4.5c6d7e8f9a0b1c2d"
        monkeypatch.setenv("AUTOGLM_API_KEY", real)
        assert resolve_api_key() == real

    def test_resolve_未设置返回空(self, monkeypatch):
        monkeypatch.delenv("AUTOGLM_API_KEY", raising=False)
        assert resolve_api_key() == ""


def _step_result(assertion, status=StepStatus.PASSED, confidence=None):
    """confidence=None 表示 assert_result 为 None（断言压根没执行）。"""
    ar = None
    if confidence is not None:
        ar = AssertResult(
            passed=True, assertion=assertion, explanation="", confidence=confidence
        )
    return StepResult(
        step=TestStep(action="act", assertion=assertion),
        status=status, duration=0.1, agent_steps=0, assert_result=ar,
    )


def _suite_result(step_results_per_case):
    cases = []
    for i, srs in enumerate(step_results_per_case):
        case = TestCase(
            id=f"SF-202508-00000{i}-01", name=f"case{i}",
            steps=[sr.step for sr in srs], priority=Priority.P0,
        )
        cases.append(CaseResult(
            case=case, status=CaseStatus.PASSED, step_results=srs, duration=1.0
        ))
    return SuiteResult(
        suite=TestSuite(name="s", cases=[c.case for c in cases]),
        case_results=cases, duration=1.0,
        total=len(cases), passed=len(cases), failed=0, error=0, skipped=0,
    )


class TestCountUnverified:
    def test_降级放行被计入(self):
        """降级放行固定写 confidence=0.0，步骤记 PASSED —— 不统计就是全绿假象。"""
        r = _suite_result([[_step_result("桌面显示编辑栏", confidence=0.0)]])
        assert count_unverified(r) == (1, 1)

    def test_断言未执行被计入(self):
        """裁判 client 没建起来时 assert_result 为 None，同样等于没验。"""
        r = _suite_result([[_step_result("桌面显示编辑栏", confidence=None)]])
        assert count_unverified(r) == (1, 1)

    def test_有效判定不计入(self):
        r = _suite_result([[_step_result("桌面显示编辑栏", confidence=0.9)]])
        assert count_unverified(r) == (0, 0)

    def test_命令断言不计入(self):
        """命令断言 confidence 固定 1.0，是确定性判定。"""
        r = _suite_result([[
            _step_result("@adb:shell settings get global bluetooth_on => eq 1", confidence=1.0)
        ]])
        assert count_unverified(r) == (0, 0)

    def test_门槛取0点6(self):
        """中文结论兜底写 0.6，属有效判定；低于 0.6 才算没判出来。"""
        assert MIN_BUSINESS_CONFIDENCE == 0.6
        assert count_unverified(_suite_result([[_step_result("x", confidence=0.6)]])) == (0, 0)
        assert count_unverified(_suite_result([[_step_result("x", confidence=0.59)]])) == (1, 1)

    def test_没配断言的步骤不计入(self):
        """没有 assertion 的步骤本来就不做验证，不该算进去。"""
        r = _suite_result([[_step_result(None, confidence=None)]])
        assert count_unverified(r) == (0, 0)

    def test_skipped步骤不计入(self):
        r = _suite_result([[
            _step_result("x", status=StepStatus.SKIPPED, confidence=0.0)
        ]])
        assert count_unverified(r) == (0, 0)

    def test_多用例分别计数(self):
        r = _suite_result([
            [_step_result("a", confidence=0.0), _step_result("b", confidence=0.0)],
            [_step_result("c", confidence=0.9)],
            [_step_result("d", confidence=None)],
        ])
        assert count_unverified(r) == (3, 2)

    def test_空结果不炸(self):
        assert count_unverified(_suite_result([])) == (0, 0)
