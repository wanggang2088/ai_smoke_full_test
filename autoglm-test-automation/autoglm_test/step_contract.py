"""Optional step execution contracts.

Contracts are deliberately additive: legacy steps are inferred from their action and
assertion text and keep the existing runner behavior.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

ACTION_TYPES = frozenset({"adb", "tap", "swipe", "text", "observe", "agent", "case_ref"})
LEGACY_ACTION_TYPES = frozenset({"replay_tap", "replay_swipe"})
ASSERTION_TYPES = frozenset({"cmd", "luma", "visual", "none"})
LEGACY_ASSERTION_TYPES = frozenset({"adb", "vision"})
_ACTION_ALIASES = {"replay_tap": "tap", "replay_swipe": "swipe"}
_ASSERTION_ALIASES = {"adb": "cmd", "vision": "visual"}

_REQUIRED_PARAMS = {
    "adb": {"command"}, "tap": {"x", "y"}, "swipe": {"x1", "y1", "x2", "y2"},
    "text": {"text"}, "observe": set(), "agent": {"instruction"}, "case_ref": {"case"},
}


class StepContractError(ValueError):
    """Raised when an explicit contract is malformed or conflicts with a step."""


@dataclass(frozen=True)
class StepContract:
    action_type: str
    action_params: dict[str, Any]
    assertion_type: str
    assertion_params: dict[str, Any]


def _params(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise StepContractError(f"{name} 必须是字典")
    return dict(value)


def infer_action_type(action: str, *, replay_ratio=None, replay_swipe=None) -> str:
    if action.startswith("@adb:"):
        return "adb"
    if action.startswith("@case:"):
        return "case_ref"
    if replay_ratio:
        return "replay_tap"
    if replay_swipe:
        return "replay_swipe"
    return "agent"


def infer_assertion_type(assertion: str | None) -> str:
    """Infer the canonical assertion type from legacy assertion text."""
    if not assertion:
        return "none"
    if assertion.startswith("@adb:"):
        return "cmd"
    if assertion.startswith("@luma:"):
        return "luma"
    return "visual"


def validate_contract(
    action: str,
    assertion: str | None,
    *,
    action_type: str | None = None,
    action_params: Any = None,
    assertion_type: str | None = None,
    assertion_params: Any = None,
    replay_ratio=None,
    replay_swipe=None,
) -> StepContract:
    for value, name in ((action_type, "action_type"), (assertion_type, "assertion_type")):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise StepContractError(f"{name} 必须是非空字符串")
    inferred_action = _ACTION_ALIASES.get(
        infer_action_type(action, replay_ratio=replay_ratio, replay_swipe=replay_swipe),
        infer_action_type(action, replay_ratio=replay_ratio, replay_swipe=replay_swipe),
    )
    inferred_assertion = infer_assertion_type(assertion)
    canonical_assertion = _ASSERTION_ALIASES.get(inferred_assertion, inferred_assertion)
    at = (action_type or inferred_action).strip().lower()
    ast = (assertion_type or canonical_assertion).strip().lower()
    ast = _ASSERTION_ALIASES.get(ast, ast)
    at = _ACTION_ALIASES.get(at, at)
    ast = _ASSERTION_ALIASES.get(ast, ast)
    if at not in ACTION_TYPES and at not in LEGACY_ACTION_TYPES:
        raise StepContractError(f"action_type 取值非法: {at}")
    if ast not in ASSERTION_TYPES and ast not in LEGACY_ASSERTION_TYPES:
        raise StepContractError(f"assertion_type 取值非法: {ast}")
    ap = _params(action_params, "action_params")
    asp = _params(assertion_params, "assertion_params")
    if replay_ratio is not None and replay_swipe is not None:
        raise StepContractError("replay_ratio 与 replay_swipe 冲突")
    if action_type and inferred_action != "agent" and at != inferred_action:
        raise StepContractError(f"action_type={at} 与 action 内容冲突（推断为 {inferred_action}）")
    if assertion_type and ast != canonical_assertion:
        raise StepContractError(f"assertion_type={ast} 与 assertion 内容冲突（推断为 {canonical_assertion}）")
    # Parameters describe the same operation as legacy executable text/coordinates.
    if at == "tap" and replay_ratio is not None:
        for key, value in zip(("x", "y"), replay_ratio):
            if key in ap and ap[key] != value:
                raise StepContractError(f"action_params.{key} 与 replay_ratio 冲突")
            ap[key] = value
    if at == "swipe" and replay_swipe is not None:
        for key, value in zip(("x1", "y1", "x2", "y2", "duration_ms"), replay_swipe):
            if key in ap and ap[key] != value:
                raise StepContractError(f"action_params.{key} 与 replay_swipe 冲突")
            ap[key] = value
    required = _REQUIRED_PARAMS[at]
    if at in {"adb", "case_ref"}:
        prefix = "@adb:" if at == "adb" else "@case:"
        key = "command" if at == "adb" else "case"
        if not action.startswith(prefix) or not action[len(prefix):].strip():
            raise StepContractError(f"{at} action 必须以 {prefix} 开头且内容非空")
        if key in ap and ap[key] != action[len(prefix):]:
            raise StepContractError(f"action_params.{key} 与 action 内容冲突")
        required = set()
    if at == "agent" and action.strip():
        required = set()
    if not required.issubset(ap):
        raise StepContractError(f"{at} 缺少必要参数: {sorted(required - set(ap))}")
    import math
    for key in {"x", "y", "x1", "y1", "x2", "y2"} & ap.keys():
        value = ap[key]
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
            raise StepContractError(f"action_params.{key} 必须是 [0,1] 范围数字")
    if "duration_ms" in ap:
        value = ap["duration_ms"]
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise StepContractError("duration_ms 必须是有限正数")
    for key in {"text", "command", "case", "instruction", "target", "screen"} & ap.keys():
        if not isinstance(ap[key], str) or not ap[key].strip():
            raise StepContractError(f"action_params.{key} 必须是非空字符串")
    if ast == "none" and asp:
        raise StepContractError("assertion_type=none 不允许 assertion_params")
    for key in {"command", "expected", "target", "region", "matcher"} & asp.keys():
        if not isinstance(asp[key], str) or not asp[key].strip():
            raise StepContractError(f"assertion_params.{key} 必须是非空字符串")
    for key in {"threshold", "confidence"} & asp.keys():
        value = asp[key]
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
            raise StepContractError(f"assertion_params.{key} 必须是 [0,1] 范围数字")
    return StepContract(at, ap, ast, asp)


def contract_prompt(contract: StepContract) -> str:
    """Return a strict, short instruction appended only to agent prompts."""
    if contract.action_type != "agent":
        return ""
    params = contract.action_params
    target = params.get("target") or params.get("screen")
    suffix = f" Target: {target}." if target else ""
    return (
        "\n[单步约束] 只完成当前 action 明确要求的目标；完成当前步骤后允许 finish。"
        "允许当前 action 明确要求的查找、滚动及必要导航，不限制为一次手势。"
        "禁止替后续步骤操作，禁止为满足断言添加当前 action 未要求的业务动作；"
        "禁止臆造目标或擅自创建、删除、修改文件，除非当前 action 明确要求。" + suffix
    )
