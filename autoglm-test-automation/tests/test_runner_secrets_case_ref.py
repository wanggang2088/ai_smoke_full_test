"""Unit tests — TestRunner: ${SECRETS.*} 变量替换 & @case: 子用例内联引用"""
from __future__ import annotations

import tempfile
import textwrap
from unittest.mock import MagicMock

import pytest

from autoglm_test.models import RunnerConfig, StepResult, StepStatus, TestCase, TestStep
from autoglm_test.runner import TestRunner


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _runner(suite_dir: str = "") -> TestRunner:
    config = RunnerConfig(device_id=None, output_dir=tempfile.gettempdir())
    r = TestRunner(config, agent=None, assertion_checker=None)
    r._suite_dir = suite_dir
    r._secrets = {}  # 默认空，各测试按需覆盖
    return r


def _step(action: str, assertion: str | None = None) -> TestStep:
    return TestStep(action=action, assertion=assertion)


def _passed(step: TestStep) -> StepResult:
    return StepResult(step=step, status=StepStatus.PASSED, duration=0.1, agent_steps=1)


def _failed(step: TestStep) -> StepResult:
    return StepResult(step=step, status=StepStatus.FAILED, duration=0.1, agent_steps=1)


# ---------------------------------------------------------------------------
# ${SECRETS.*} 替换
# ---------------------------------------------------------------------------

class TestResolveText:
    def test_no_placeholder_unchanged(self):
        assert _runner()._resolve_text("打开账号登录页") == "打开账号登录页"

    def test_replaces_known_variable(self):
        r = _runner()
        r._secrets = {"system_shared": {"username": "13800138000"}}
        assert r._resolve_text("输入 ${SECRETS.system_shared.username}") == "输入 13800138000"

    def test_unknown_variable_kept_as_is(self):
        r = _runner()
        text = "输入 ${SECRETS.missing.field}"
        assert r._resolve_text(text) == text

    def test_multiple_placeholders_in_one_string(self):
        r = _runner()
        r._secrets = {"ns": {"a": "AAA", "b": "BBB"}}
        result = r._resolve_text("${SECRETS.ns.a}/${SECRETS.ns.b}")
        assert result == "AAA/BBB"

    def test_assertion_field_also_replaced(self):
        r = _runner()
        r._secrets = {"ns": {"user": "u1"}}
        step = _step("登录", assertion="显示 ${SECRETS.ns.user}")
        resolved = r._resolve_step(step)
        assert resolved.assertion == "显示 u1"
        assert resolved.action == "登录"  # action 无占位符，不变

    def test_original_step_not_mutated(self):
        r = _runner()
        r._secrets = {"ns": {"k": "v"}}
        original = _step("${SECRETS.ns.k}")
        r._resolve_step(original)
        assert original.action == "${SECRETS.ns.k}"  # 原对象不被修改


class TestLoadSecrets:
    def test_loads_from_secrets_dir(self, tmp_path):
        (tmp_path / ".secrets").mkdir()
        (tmp_path / ".secrets" / "credentials.yaml").write_text(
            textwrap.dedent("""\
                accounts:
                  system_shared:
                    username: test_user
                    password: test_pass
            """),
            encoding="utf-8",
        )
        r = _runner(suite_dir=str(tmp_path))
        result = r._load_secrets()
        assert result["system_shared"]["username"] == "test_user"
        assert result["system_shared"]["password"] == "test_pass"

    def test_returns_empty_when_file_missing(self, tmp_path):
        r = _runner(suite_dir=str(tmp_path))
        assert r._load_secrets() == {}

    def test_finds_secrets_in_ancestor_dir(self, tmp_path):
        """套件在子目录时，应向上找到父级 .secrets/credentials.yaml"""
        (tmp_path / ".secrets").mkdir()
        (tmp_path / ".secrets" / "credentials.yaml").write_text(
            "accounts:\n  ns:\n    key: found\n", encoding="utf-8"
        )
        deep = tmp_path / "a" / "b" / "c"
        deep.mkdir(parents=True)
        r = _runner(suite_dir=str(deep))
        assert r._load_secrets().get("ns", {}).get("key") == "found"

    def test_secrets_lazy_loaded_once(self, tmp_path):
        """_secrets 只加载一次（延迟 + 缓存）"""
        (tmp_path / ".secrets").mkdir()
        (tmp_path / ".secrets" / "credentials.yaml").write_text(
            "accounts:\n  ns:\n    k: v\n", encoding="utf-8"
        )
        r = _runner(suite_dir=str(tmp_path))
        r._secrets = None
        _ = r._resolve_text("${SECRETS.ns.k}")
        first = r._secrets
        _ = r._resolve_text("${SECRETS.ns.k}")
        assert r._secrets is first  # 同一个对象，说明只加载了一次


# ---------------------------------------------------------------------------
# @case: 子用例内联引用
# ---------------------------------------------------------------------------

class TestRunCaseRef:
    def _runner_with(self, *cases: TestCase) -> TestRunner:
        r = _runner()
        r._case_registry = {c.id: c for c in cases}
        return r

    def test_unknown_case_id_raises_value_error(self):
        r = self._runner_with()
        with pytest.raises(ValueError, match="NONEXISTENT"):
            r._run_case_ref("@case:NONEXISTENT", timeout=60)

    def test_inlines_all_sub_steps_on_success(self):
        sub = TestCase(id="SUB-01", name="登录", steps=[_step("步骤1"), _step("步骤2")])
        r = self._runner_with(sub)
        r._execute_step = MagicMock(side_effect=[_passed(sub.steps[0]), _passed(sub.steps[1])])
        results = r._run_case_ref("@case:SUB-01", timeout=60)
        assert len(results) == 2
        assert all(res.status == StepStatus.PASSED for res in results)

    def test_stops_at_first_failure(self):
        sub = TestCase(id="SUB-02", name="登录", steps=[_step("步骤1"), _step("步骤2"), _step("步骤3")])
        r = self._runner_with(sub)
        r._execute_step = MagicMock(side_effect=[
            _passed(sub.steps[0]),
            _failed(sub.steps[1]),
            # 步骤3 不应被调用
        ])
        results = r._run_case_ref("@case:SUB-02", timeout=60)
        assert len(results) == 2  # 步骤3 没有执行
        assert results[-1].status == StepStatus.FAILED
        assert r._execute_step.call_count == 2

    def test_secrets_resolved_in_sub_steps(self):
        """@case: 内联展开时，子步骤的 SECRETS 占位符也应被替换"""
        sub = TestCase(
            id="SUB-03", name="登录",
            steps=[_step("输入 ${SECRETS.ns.user}")]
        )
        r = self._runner_with(sub)
        r._secrets = {"ns": {"user": "u1"}}
        captured: list[TestStep] = []

        def fake_execute(step: TestStep, **_):
            captured.append(step)
            return _passed(step)

        r._execute_step = MagicMock(side_effect=fake_execute)
        r._run_case_ref("@case:SUB-03", timeout=60)
        assert captured[0].action == "输入 u1"
