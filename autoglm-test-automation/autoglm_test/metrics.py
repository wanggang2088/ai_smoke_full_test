"""Stable offline metrics calculator for legacy and explicit smoke reports."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

MIN_BUSINESS_CONFIDENCE = 0.6
METRIC_KEYS = (
    "action_execution_success_rate",
    "assertion_effective_rate",
    "visual_assertion_failure_rate",
    "agent_fallback_count",
    "rate_limit_count",
    "timeout_count",
    "platform_failure_count",
)


def _report_steps(reports):
    return [
        step
        for report in reports
        for case in (report.get("case_results") or [])
        for step in (case.get("step_results") or [])
    ]


def _assertion_kind(step: dict) -> str:
    """Return a canonical kind, inferring old reports from assertion text."""
    kind = step.get("assertion_kind")
    if kind:
        return {"adb": "cmd", "vision": "visual"}.get(str(kind).lower(), str(kind).lower())
    assertion = str(step.get("assertion") or "")
    if not assertion:
        return "none"
    if assertion.startswith("@adb:"):
        return "cmd"
    if assertion.startswith("@luma:"):
        return "luma"
    return "visual"


def _action_kind(step: dict) -> str:
    kind = step.get("action_kind")
    if kind:
        return {"replay_tap": "tap", "replay_swipe": "swipe"}.get(
            str(kind).lower(), str(kind).lower()
        )
    action = str(step.get("action") or "")
    if action.startswith("@adb:"):
        return "adb"
    if action.startswith("@case:"):
        return "case_ref"
    return "agent"


def _assertion_effective(step: dict) -> bool:
    """Whether a configured assertion produced a trustworthy business result.

    Legacy reports without confidence remain compatible when ``passed`` is a bool.
    A present confidence is authoritative: 0.0 is the runner's degradation marker
    and must never count as an effective assertion.
    """
    if _assertion_kind(step) == "none":
        return False
    result = step.get("assert_result")
    if not isinstance(result, dict) or not isinstance(result.get("passed"), bool):
        return False
    if "confidence" not in result:
        return True
    try:
        return float(result.get("confidence")) >= MIN_BUSINESS_CONFIDENCE
    except (TypeError, ValueError):
        return False


def _text(step: dict) -> str:
    """Only classify diagnostic fields, never action/assertion descriptions."""
    result = step.get("assert_result") or {}
    values = (
        step.get("error_message"),
        step.get("fail_reason"),
        step.get("failure_reason"),
        step.get("explanation") or result.get("explanation"),
        step.get("diagnostic"),
    )
    return " ".join(str(value or "") for value in values).lower()


def _is_visual(step: dict) -> bool:
    return _assertion_kind(step) == "visual"


def _is_platform_failure(step: dict, text: str) -> bool:
    """Classify execution/environment failures, excluding business assertions."""
    if not text:
        return False
    # A failed cmd/ADB assertion is a deterministic business result, not a platform
    # failure. Device/transport errors are still classified below when diagnostics
    # explicitly say the device disconnected or the command could not execute.
    if _assertion_kind(step) in {"cmd", "luma"}:
        transport = re.search(r"device\s+(?:offline|not found)|adb\s+(?:cannot|failed|error)|设备断连|设备未连接|连接失败", text)
        return bool(transport)
    return bool(
        re.search(
            r"platform|device\s+(?:offline|not found)|adb\s+(?:cannot|failed|error)|"
            r"设备断连|设备未连接|网络错误|连接失败|transport|api unavailable|connection error",
            text,
        )
    )


def calculate(reports):
    steps = _report_steps(reports)
    actions = [step for step in steps if _action_kind(step) != "observe"]
    action_completed = sum(step.get("status") in ("passed", "failed") for step in actions)

    assertions = [step for step in steps if _assertion_kind(step) != "none"]
    effective = sum(_assertion_effective(step) for step in assertions)
    visual = [step for step in assertions if _is_visual(step)]
    visual_fail = sum(
        isinstance((step.get("assert_result") or {}).get("passed"), bool)
        and (step.get("assert_result") or {}).get("passed") is False
        for step in visual
        if _assertion_effective(step)
    )

    diagnostics = [_text(step) for step in steps]
    return {
        "action_execution_success_rate": action_completed / len(actions) if actions else 0.0,
        "assertion_effective_rate": effective / len(assertions) if assertions else 0.0,
        "visual_assertion_failure_rate": visual_fail / sum(_assertion_effective(step) for step in visual) if any(_assertion_effective(step) for step in visual) else 0.0,
        "agent_fallback_count": sum(bool(step.get("fallback_used")) for step in steps),
        "rate_limit_count": sum(bool(re.search(r"429|rate.?limit|限流|配额", text)) for text in diagnostics),
        "timeout_count": sum(bool(re.search(r"timeout|timed out|超时", text)) for text in diagnostics),
        "platform_failure_count": sum(_is_platform_failure(step, text) for step, text in zip(steps, diagnostics)),
    }


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("reports", nargs="+")
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    reports = [json.loads(Path(path).read_text(encoding="utf-8")) for path in args.reports]
    Path(args.output).write_text(
        json.dumps(calculate(reports), ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
