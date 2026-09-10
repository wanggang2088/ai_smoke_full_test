import pytest
from autoglm_test.step_contract import StepContractError, validate_contract, contract_prompt


def test_legacy_step_is_inferred():
    c = validate_contract("tap the icon", "it is visible")
    assert c.action_type == "agent"
    assert c.assertion_type == "visual"


def test_explicit_conflict_is_rejected():
    with pytest.raises(StepContractError):
        validate_contract("@adb:home", None, action_type="agent")


def test_agent_prompt_forbids_file_fabrication():
    c = validate_contract("open settings", None)
    assert "禁止臆造" in contract_prompt(c)


def test_canonical_replay_aliases_and_types():
    assert validate_contract("tap", "ok", action_type="tap", action_params={"x": 0.5, "y": 0.5}).action_type == "tap"
    assert validate_contract("swipe", "ok", action_type="swipe", action_params={"x1": 0.1, "y1": 0.8, "x2": 0.1, "y2": 0.2}).action_type == "swipe"
    assert validate_contract("@adb:home", "@adb:shell true", assertion_type="cmd").assertion_type == "cmd"
    assert validate_contract("observe", "画面可见", action_type="observe").action_type == "observe"


def test_legacy_aliases_are_canonicalized():
    assert validate_contract("tap", None, action_type="replay_tap", replay_ratio=[0.1, 0.2]).action_type == "tap"
    assert validate_contract("x", "@adb:shell true", assertion_type="adb").assertion_type == "cmd"


def test_invalid_explicit_type_is_rejected():
    with pytest.raises(StepContractError):
        validate_contract("x", None, action_type="unknown")
