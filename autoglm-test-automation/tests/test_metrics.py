import json
from autoglm_test.metrics import calculate, main

def test_metrics_legacy_and_explicit():
    report={"case_results":[{"step_results":[
        {"action":"Calculator", "assertion":"结果", "status":"passed", "assert_result":{"passed":True}},
        {"action_kind":"tap", "assertion_kind":"visual", "status":"failed", "assert_result":{"passed":False}, "fallback_used":True, "error_message":"timeout"},
        {"action_kind":"agent", "assertion_kind":"none", "status":"error", "error_message":"429 rate limit platform"}]}]}
    m=calculate([report])
    assert m["action_execution_success_rate"] == 2/3
    assert m["assertion_effective_rate"] == 1.0
    assert m["visual_assertion_failure_rate"] == 0.5
    assert m["agent_fallback_count"] == 1
    assert m["rate_limit_count"] == m["timeout_count"] == m["platform_failure_count"] == 1

def test_cli_stable_output(tmp_path):
    src=tmp_path/'report.json'; out=tmp_path/'metrics.json'; src.write_text(json.dumps({"case_results":[]}), encoding='utf-8')
    main([str(src), '--output', str(out)])
    assert list(json.loads(out.read_text()).keys()) == sorted(["action_execution_success_rate", "assertion_effective_rate", "visual_assertion_failure_rate", "agent_fallback_count", "rate_limit_count", "timeout_count", "platform_failure_count"])


def test_confidence_zero_is_not_effective_or_visual_failure_denominator():
    report = {"case_results": [{"step_results": [
        {
            "action_kind": "agent",
            "assertion_kind": "visual",
            "status": "passed",
            "assert_result": {"passed": True, "confidence": 0.0},
            "error_message": "断言解析失败，降级放行",
        },
        {
            "action_kind": "agent",
            "assertion_kind": "visual",
            "status": "failed",
            "assert_result": {"passed": False, "confidence": 1.0},
        },
    ]}]}
    metrics = calculate([report])
    assert metrics["assertion_effective_rate"] == 0.5
    assert metrics["visual_assertion_failure_rate"] == 1.0


def test_business_adb_assertion_is_not_platform_failure():
    report = {"case_results": [{"step_results": [
        {
            "action": "检查设置值",
            "assertion": "@adb:shell settings get system foo => contains 1",
            "status": "failed",
            "assert_result": {"passed": False, "confidence": 1.0},
            "error_message": "命令返回不匹配，实际值为 0",
        },
    ]}]}
    metrics = calculate([report])
    assert metrics["assertion_effective_rate"] == 1.0
    assert metrics["platform_failure_count"] == 0


def test_legacy_report_infers_transport_failure_only_from_diagnostics():
    report = {"case_results": [{"step_results": [
        {
            "action": "打开设置",
            "assertion": "页面显示设置",
            "status": "error",
            "error_message": "adb: device offline",
        },
        {
            "action": "打开 ADB 文档说明",
            "assertion": "页面显示 adb 文本",
            "status": "failed",
            "assert_result": {"passed": False},
            "error_message": "页面内容不符合预期",
        },
    ]}]}
    metrics = calculate([report])
    assert metrics["platform_failure_count"] == 1
