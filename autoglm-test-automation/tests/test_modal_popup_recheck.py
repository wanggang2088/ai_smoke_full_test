"""弹窗遮挡复检：视觉断言判否后清掉模态弹窗再重判一次。

为什么单独成文件（别按文件名当遗留删掉）
--------------------------------------
回归 2026-09-24 整机冒烟 run cb1a5099（设备 LK7KDEVA17000049）的一次假失败：

`SF-202608-784341-01`（下滑弹出输入法）下滑进入全局搜索页后输入法被唤起，
Emoji Keyboard **首次启动弹出 "Terms and Conditions" 条款弹窗**
（按钮 `Agree And Continue`，右上角 ×），盖住整个键盘区域。视觉裁判如实回答
"屏幕下半部分显示离线提示信息，无软键盘区域及字母按键"、confidence=0.90
→ 判 FAILED → 归 business_failed 拦门禁。被测功能本身没问题。

**根因是时机，不是词表**：归位的弹窗清理发生在用例开始前（实测 18:26:03，
设备在桌面），而条款弹窗 18:27:10 才随输入法首次唤起弹出来 —— 输入法没被唤起过
就不会弹条款，归位再怎么清也清不到一个还不存在的弹窗。
所以必须在断言判否后补一次清理 + 重判。
"""
from __future__ import annotations

import base64
import io
from types import SimpleNamespace

import pytest
from PIL import Image

from autoglm_test import runner as runner_module
from autoglm_test.exceptions import AssertionCheckError
from autoglm_test.models import AssertResult, RunnerConfig, StepStatus, TestStep
from autoglm_test.runner import (
    _MODAL_DISMISS_TEXTS_STRICT,
    _POPUP_DISMISS_TEXTS,
    TestRunner,
)


def _png_b64(color=(200, 200, 200)) -> str:
    buf = io.BytesIO()
    Image.new("RGB", color=color, size=(16, 24)).save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


BRIGHT = _png_b64()

# run cb1a5099 实测的弹窗控件树（Emoji Keyboard 条款弹窗）
DUMP_IME_TERMS = (
    '<?xml version="1.0"?><hierarchy>'
    '<node text="Terms and Conditions" clickable="false" bounds="[100,200][980,260]"/>'
    '<node text="Privacy Policy" clickable="true" bounds="[160,380][420,430]"/>'
    '<node text="Agree And Continue" clickable="true" bounds="[110,620][970,720]"/>'
    '<node text="" content-desc="Close" clickable="true" bounds="[900,120][980,190]"/>'
    "</hierarchy>"
)
# 全局搜索页（无弹窗），含正常业务按钮
DUMP_SEARCH_PAGE = (
    '<?xml version="1.0"?><hierarchy>'
    '<node text="Search for apps" clickable="true" bounds="[80,1800][1000,1900]"/>'
    '<node text="Facebook" clickable="true" bounds="[100,900][300,1000]"/>'
    '<node text="Done" clickable="true" bounds="[800,300][980,380]"/>'
    '<node text="OK" clickable="true" bounds="[400,300][560,380]"/>'
    "</hierarchy>"
)


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch):
    monkeypatch.setattr(runner_module.time, "sleep", lambda _s: None)


class _FakeShotManager:
    def __init__(self):
        self.captured: list[str] = []

    def set_context(self, *a, **k) -> None:  # pragma: no cover - 接口占位
        pass

    def capture(self, label: str):
        self.captured.append(label)
        return SimpleNamespace(path=f"/tmp/{label}.png", base64_content=BRIGHT)

    def get_latest(self):
        return SimpleNamespace(path="/tmp/latest.png", base64_content=BRIGHT)


class _SeqChecker:
    """按序返回断言结果，记录被调用次数。"""

    def __init__(self, results: list[AssertResult]):
        self._results = list(results)
        self.calls = 0

    def check(self, screenshot_b64: str, assertion: str) -> AssertResult:
        self.calls += 1
        r = self._results[min(self.calls - 1, len(self._results) - 1)]
        if isinstance(r, BaseException):
            raise r
        return r


def _ar(passed: bool, explanation: str = "stub", confidence: float = 0.9) -> AssertResult:
    return AssertResult(
        passed=passed, assertion="页面显示搜索输入框，屏幕下半部分显示软键盘区域",
        explanation=explanation, confidence=confidence,
    )


def _runner(tmp_path, dump: str, checker):
    config = RunnerConfig(
        output_dir=str(tmp_path), device_id="LK7KDEVA17000049",
        max_retries=0, case_home_reset=False,
    )
    mgr = _FakeShotManager()
    runner = TestRunner(
        config=config, agent=None, assertion_checker=checker,
        screenshot_manager=mgr, screen_record_manager=None,
    )
    taps: list[tuple[int, int]] = []
    dump_state = {"xml": dump}

    def fake_adb_run(args, timeout, action):
        joined = " ".join(args)
        if "uiautomator dump" in joined:
            return dump_state["xml"]
        if "input tap" in joined:
            taps.append((int(args[-2]), int(args[-1])))
            # 点掉弹窗后界面变成无弹窗的业务页，避免无限点
            dump_state["xml"] = DUMP_SEARCH_PAGE
            return ""
        if "mScreenState" in joined:
            return "  mScreenState=ON"
        return ""

    runner._adb_run = fake_adb_run  # type: ignore[method-assign]
    return runner, mgr, taps


def _step() -> TestStep:
    return TestStep(
        action="@adb:home",
        assertion="页面显示搜索输入框，屏幕下半部分显示软键盘区域，可见字母按键",
        screenshot_after=True, screenshot_before=False, timeout=10,
    )


class TestImeTermsPopupRecovered:
    """输入法条款弹窗挡住断言 → 清掉后重判通过（本次事故的正回归）。"""

    def test_failed_assertion_recovers_after_dismiss(self, tmp_path):
        checker = _SeqChecker([_ar(False, "无软键盘区域及字母按键"), _ar(True, "可见字母按键")])
        runner, mgr, taps = _runner(tmp_path, DUMP_IME_TERMS, checker)

        result = runner._execute_step(_step())

        assert result.status == StepStatus.PASSED
        assert checker.calls == 2, "应在清掉弹窗后重判一次"
        assert taps, "应点击了弹窗按钮"

    def test_close_wins_over_agree_button(self, tmp_path):
        """同时有 × 和 Agree And Continue 时优先点 ×（(940,155)）。

        关闭弹窗不代表"用户接受了条款"，语义上比自动点同意保守得多。
        实测的 Emoji Keyboard 弹窗右上角就有 ×，走这条路径。
        """
        checker = _SeqChecker([_ar(False), _ar(True)])
        runner, _, taps = _runner(tmp_path, DUMP_IME_TERMS, checker)

        runner._execute_step(_step())

        assert taps == [(940, 155)], f"应优先点 × 而不是同意按钮: {taps}"

    def test_agree_button_used_when_no_close_entry(self, tmp_path):
        """没有关闭入口时才退到 Agree And Continue（(540,670)）。

        有些条款弹窗不给 ×，不同意就没法继续用输入法 —— 那种情况必须能点同意，
        否则所有依赖输入法的用例全废。
        """
        dump_no_close = (
            '<?xml version="1.0"?><hierarchy>'
            '<node text="Terms and Conditions" clickable="false" bounds="[100,200][980,260]"/>'
            '<node text="Agree And Continue" clickable="true" bounds="[110,620][970,720]"/>'
            "</hierarchy>"
        )
        checker = _SeqChecker([_ar(False), _ar(True)])
        runner, _, taps = _runner(tmp_path, dump_no_close, checker)

        runner._execute_step(_step())

        assert taps == [(540, 670)], f"未点中 Agree And Continue: {taps}"

    def test_explanation_records_the_dismissal(self, tmp_path):
        """复检结论要写明清过弹窗，否则报告里是一次莫名其妙的通过。"""
        checker = _SeqChecker([_ar(False), _ar(True, "可见字母按键")])
        runner, _, _ = _runner(tmp_path, DUMP_IME_TERMS, checker)

        result = runner._execute_step(_step())

        assert "模态弹窗后复检" in result.assert_result.explanation
        assert "可见字母按键" in result.assert_result.explanation

    def test_recheck_screenshot_recorded(self, tmp_path):
        """复检截图要进 screenshots，报告能下钻到"清完弹窗后长什么样"。"""
        checker = _SeqChecker([_ar(False), _ar(True)])
        runner, mgr, _ = _runner(tmp_path, DUMP_IME_TERMS, checker)

        result = runner._execute_step(_step())

        assert any("after_dismiss_modal" in p for p in result.screenshots)
        assert "after_dismiss_modal" in mgr.captured

    def test_still_failed_when_recheck_also_fails(self, tmp_path):
        """清掉弹窗后仍判否 → 保持 FAILED，这才是真业务失败。"""
        checker = _SeqChecker([_ar(False), _ar(False, "仍无软键盘")])
        runner, _, _ = _runner(tmp_path, DUMP_IME_TERMS, checker)

        result = runner._execute_step(_step())

        assert result.status == StepStatus.FAILED
        assert checker.calls == 2


class TestNoPopupNoExtraCost:
    """没弹窗时不能多花 AI 调用 —— 断言判否本来就该记失败。"""

    def test_no_second_ai_call_without_popup(self, tmp_path):
        checker = _SeqChecker([_ar(False, "确实没有软键盘")])
        runner, _, taps = _runner(tmp_path, DUMP_SEARCH_PAGE, checker)

        result = runner._execute_step(_step())

        assert result.status == StepStatus.FAILED
        assert checker.calls == 1, "无弹窗不该重判"
        assert taps == [], "无弹窗不该点任何控件"

    def test_passed_assertion_never_triggers_recheck(self, tmp_path):
        """断言通过的步骤完全不进这条路径（零开销、不改变既有行为）。"""
        checker = _SeqChecker([_ar(True)])
        runner, _, taps = _runner(tmp_path, DUMP_IME_TERMS, checker)

        result = runner._execute_step(_step())

        assert result.status == StepStatus.PASSED
        assert checker.calls == 1
        assert taps == [], "通过的步骤不该去动弹窗"


class TestStrictWordListSafety:
    """执行途中用收窄词表：业务界面上不能误触正常按钮。"""

    def test_strict_list_excludes_short_ambiguous_words(self):
        """ok / start / done / 好的 / 完成 不得进收窄表 —— 业务界面满屏都是。"""
        for word in ("ok", "start", "done", "finish", "好的", "确定", "完成", "明白了"):
            assert word not in _MODAL_DISMISS_TEXTS_STRICT, (
                f"{word!r} 太常见，执行途中扫全屏会误触正常业务按钮"
            )

    def test_strict_list_is_subset_of_full_list(self):
        """收窄表必须是全量表的子集，避免两处语义漂移。"""
        assert set(_MODAL_DISMISS_TEXTS_STRICT) <= set(_POPUP_DISMISS_TEXTS)

    def test_business_buttons_not_clicked_during_step(self, tmp_path):
        """全局搜索页里的 Done / OK / Facebook 一个都不许点。"""
        checker = _SeqChecker([_ar(False)])
        runner, _, taps = _runner(tmp_path, DUMP_SEARCH_PAGE, checker)

        runner._execute_step(_step())

        assert taps == [], f"误触了业务按钮: {taps}"

    def test_permission_allow_never_dismissed(self):
        """权限弹窗的 Allow / 允许 绝不能自动点 —— 会授出不该给的权限。"""
        for word in ("allow", "允许", "允許", "deny", "while using"):
            assert word not in _POPUP_DISMISS_TEXTS
            assert word not in _MODAL_DISMISS_TEXTS_STRICT

    def test_terms_agreement_phrases_are_full_phrases(self):
        """条款同意只收完整短语，不收裸 agree/同意（否则会命中隐私授权弹窗）。"""
        assert "agree" not in _POPUP_DISMISS_TEXTS
        assert "同意" not in _POPUP_DISMISS_TEXTS
        assert "agree and continue" in _MODAL_DISMISS_TEXTS_STRICT
        assert "同意并继续" in _MODAL_DISMISS_TEXTS_STRICT


class TestRecheckDegradesSafely:
    """复检自身出问题时，不能改变原失败结论、更不能把步骤带崩。"""

    def test_dump_failure_keeps_original_verdict(self, tmp_path):
        """弹窗检测 dump 失败 → 保持原失败结论，不重判、不崩。

        只让 dump 失败、不让动作失败：动作也失败的话步骤会判 ERROR，
        测不到"复检降级"这条路径。
        """
        checker = _SeqChecker([_ar(False, "原始失败原因")])
        runner, _, _ = _runner(tmp_path, DUMP_IME_TERMS, checker)
        base_adb = runner._adb_run

        def dump_boom(args, timeout, action):
            if "uiautomator dump" in " ".join(args):
                raise RuntimeError("device offline")
            return base_adb(args, timeout, action)

        runner._adb_run = dump_boom  # type: ignore[method-assign]

        result = runner._execute_step(_step())

        assert result.status == StepStatus.FAILED
        assert "原始失败原因" in result.assert_result.explanation

    def test_recheck_assertion_error_keeps_original_verdict(self, tmp_path):
        """复检时裁判抛 AssertionCheckError → 保持原失败结论。"""
        checker = _SeqChecker([
            _ar(False, "原始失败原因"),
            AssertionCheckError("模型输出无法解析"),  # type: ignore[list-item]
        ])
        runner, _, _ = _runner(tmp_path, DUMP_IME_TERMS, checker)

        result = runner._execute_step(_step())

        assert result.status == StepStatus.FAILED
        assert "原始失败原因" in result.assert_result.explanation

    def test_cmd_assertion_not_rechecked(self, tmp_path):
        """@adb: 命令断言不受遮挡影响，不该走这条路径。"""
        checker = _SeqChecker([_ar(False)])
        runner, _, taps = _runner(tmp_path, DUMP_IME_TERMS, checker)
        step = TestStep(
            action="@adb:home",
            assertion="@adb:shell settings get system screen_off_timeout => eq 1800000 within 0",
            screenshot_after=True, screenshot_before=False, timeout=10,
        )

        runner._execute_step(step)

        assert taps == [], "命令断言不该触发弹窗清理"
