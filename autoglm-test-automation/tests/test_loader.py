"""TestCaseLoader 单元测试"""

import os
import tempfile

import pytest
import yaml

from autoglm_test.exceptions import SuiteLoadError
from autoglm_test.loader import TestCaseLoader
from autoglm_test.models import Priority, TestCase, TestStep, TestSuite


@pytest.fixture
def loader():
    return TestCaseLoader()


@pytest.fixture
def valid_suite_yaml(tmp_path):
    """创建一个有效的套件 YAML 文件并返回路径。"""
    data = {
        "suite": {
            "name": "测试套件",
            "description": "描述",
            "setup": [{"action": "返回桌面"}],
            "teardown": [{"action": "返回桌面"}],
        },
        "cases": [
            {
                "id": "TC001",
                "name": "用例一",
                "priority": "P0",
                "tags": ["搜索"],
                "timeout": 120,
                "setup": [{"action": "打开应用", "assertion": "应用已打开"}],
                "steps": [
                    {"action": "点击按钮", "assertion": "按钮已点击"},
                    {"action": "输入文字"},
                ],
                "teardown": [{"action": "关闭应用"}],
            },
            {
                "id": "TC002",
                "name": "用例二",
                "priority": "P1",
                "steps": [{"action": "操作一"}],
            },
        ],
    }
    path = tmp_path / "suite.yaml"
    path.write_text(yaml.dump(data, allow_unicode=True), encoding="utf-8")
    return str(path)


@pytest.fixture
def valid_case_yaml(tmp_path):
    """创建一个有效的单用例 YAML 文件。"""
    data = {
        "id": "TC100",
        "name": "单独用例",
        "priority": "P2",
        "tags": ["标签A", "标签B"],
        "timeout": 60,
        "steps": [{"action": "执行操作", "assertion": "操作完成"}],
    }
    path = tmp_path / "case.yaml"
    path.write_text(yaml.dump(data, allow_unicode=True), encoding="utf-8")
    return str(path)


# ---- load_suite 测试 ----


class TestLoadSuite:
    def test_load_valid_suite(self, loader, valid_suite_yaml):
        suite = loader.load_suite(valid_suite_yaml)
        assert suite.name == "测试套件"
        assert suite.description == "描述"
        assert len(suite.cases) == 2
        assert len(suite.setup) == 1
        assert len(suite.teardown) == 1

    def test_suite_cases_parsed_correctly(self, loader, valid_suite_yaml):
        suite = loader.load_suite(valid_suite_yaml)
        tc1 = suite.cases[0]
        assert tc1.id == "TC001"
        assert tc1.name == "用例一"
        assert tc1.priority == Priority.P0
        assert tc1.tags == ["搜索"]
        assert tc1.timeout == 120
        assert len(tc1.steps) == 2
        assert len(tc1.setup) == 1
        assert len(tc1.teardown) == 1

    def test_suite_setup_teardown_steps(self, loader, valid_suite_yaml):
        suite = loader.load_suite(valid_suite_yaml)
        assert suite.setup[0].action == "返回桌面"
        assert suite.teardown[0].action == "返回桌面"

    def test_case_setup_teardown_steps(self, loader, valid_suite_yaml):
        suite = loader.load_suite(valid_suite_yaml)
        tc1 = suite.cases[0]
        assert tc1.setup[0].action == "打开应用"
        assert tc1.setup[0].assertion == "应用已打开"
        assert tc1.teardown[0].action == "关闭应用"

    def test_step_assertion_parsed(self, loader, valid_suite_yaml):
        suite = loader.load_suite(valid_suite_yaml)
        step_with_assert = suite.cases[0].steps[0]
        step_without_assert = suite.cases[0].steps[1]
        assert step_with_assert.assertion == "按钮已点击"
        assert step_without_assert.assertion is None

    def test_optional_fields_defaults(self, loader, valid_suite_yaml):
        suite = loader.load_suite(valid_suite_yaml)
        tc2 = suite.cases[1]
        assert tc2.priority == Priority.P1
        assert tc2.tags == []
        assert tc2.timeout == 300
        assert tc2.required_spd_features == []
        # setup 缺省不再是空列表：loader 会兜底补一步"回桌面"（项目规则 §6 起点归位）。
        # 存量 cases.yaml 大量没写 setup，不归位就会从上一条用例残留的界面开始执行。
        # 详见 TestDefaultSetupHome。
        assert [s.action for s in tc2.setup] == ["@adb:home"]
        assert tc2.teardown == []

    def test_file_not_found(self, loader):
        with pytest.raises(SuiteLoadError, match="套件文件不存在"):
            loader.load_suite("/nonexistent/path.yaml")

    def test_invalid_yaml(self, loader, tmp_path):
        path = tmp_path / "bad.yaml"
        path.write_text("{{invalid yaml", encoding="utf-8")
        with pytest.raises(SuiteLoadError, match="YAML 解析失败"):
            loader.load_suite(str(path))

    def test_non_dict_top_level(self, loader, tmp_path):
        path = tmp_path / "list.yaml"
        path.write_text("- item1\n- item2", encoding="utf-8")
        with pytest.raises(SuiteLoadError, match="顶层必须是字典"):
            loader.load_suite(str(path))

    def test_missing_suite_name(self, loader, tmp_path):
        data = {"suite": {"description": "no name"}, "cases": []}
        path = tmp_path / "no_name.yaml"
        path.write_text(yaml.dump(data, allow_unicode=True), encoding="utf-8")
        with pytest.raises(SuiteLoadError, match="缺少 'name' 字段"):
            loader.load_suite(str(path))

    def test_invalid_priority(self, loader, tmp_path):
        data = {
            "suite": {"name": "s"},
            "cases": [{"id": "TC1", "name": "c", "priority": "P9", "steps": [{"action": "a"}]}],
        }
        path = tmp_path / "bad_priority.yaml"
        path.write_text(yaml.dump(data, allow_unicode=True), encoding="utf-8")
        with pytest.raises(SuiteLoadError, match="无效的优先级"):
            loader.load_suite(str(path))


# ---- load_case 测试 ----


class TestLoadCase:
    def test_load_valid_case(self, loader, valid_case_yaml):
        case = loader.load_case(valid_case_yaml)
        assert case.id == "TC100"
        assert case.name == "单独用例"
        assert case.priority == Priority.P2
        assert case.tags == ["标签A", "标签B"]
        assert case.timeout == 60
        assert len(case.steps) == 1
        assert case.steps[0].assertion == "操作完成"

    def test_required_spd_features_parsed(self, loader, tmp_path):
        data = {
            "id": "TC-SPD",
            "name": "SPD 门控用例",
            "required_spd_features": ["SF-202507-002591", "SF-202507-001700"],
            "steps": [{"action": "执行操作"}],
        }
        path = tmp_path / "spd_case.yaml"
        path.write_text(yaml.dump(data, allow_unicode=True), encoding="utf-8")
        case = loader.load_case(str(path))
        assert case.required_spd_features == [
            "SF-202507-002591",
            "SF-202507-001700",
        ]

    @pytest.mark.parametrize(
        "value, message",
        [
            ("SF-202507-002591", "必须是列表"),
            ([""], "非空字符串"),
            ([123], "非空字符串"),
            (["SPD-1"], "格式非法"),
            (["SF-202507-002591", "SF-202507-002591"], "重复编码"),
        ],
    )
    def test_required_spd_features_invalid(self, loader, tmp_path, value, message):
        data = {
            "id": "TC-SPD",
            "name": "SPD 门控用例",
            "required_spd_features": value,
            "steps": [{"action": "执行操作"}],
        }
        path = tmp_path / "bad_spd_case.yaml"
        path.write_text(yaml.dump(data, allow_unicode=True), encoding="utf-8")
        with pytest.raises(SuiteLoadError, match=message):
            loader.load_case(str(path))

    def test_case_file_not_found(self, loader):
        with pytest.raises(SuiteLoadError, match="用例文件不存在"):
            loader.load_case("/nonexistent/case.yaml")

    def test_case_missing_id(self, loader, tmp_path):
        data = {"name": "no id", "steps": [{"action": "a"}]}
        path = tmp_path / "no_id.yaml"
        path.write_text(yaml.dump(data, allow_unicode=True), encoding="utf-8")
        with pytest.raises(SuiteLoadError, match="缺少 'id' 字段"):
            loader.load_case(str(path))

    def test_case_missing_name(self, loader, tmp_path):
        data = {"id": "TC1", "steps": [{"action": "a"}]}
        path = tmp_path / "no_name.yaml"
        path.write_text(yaml.dump(data, allow_unicode=True), encoding="utf-8")
        with pytest.raises(SuiteLoadError, match="缺少 'name' 字段"):
            loader.load_case(str(path))


# ---- validate 测试 ----


class TestValidate:
    def test_valid_case_no_errors(self, loader):
        case = TestCase(
            id="TC001",
            name="有效用例",
            steps=[TestStep(action="操作")],
            priority=Priority.P0,
            timeout=60,
        )
        errors = loader.validate(case)
        assert errors == []

    def test_invalid_timeout(self, loader):
        case = TestCase(
            id="TC001", name="c", steps=[TestStep(action="a")], timeout=0
        )
        errors = loader.validate(case)
        assert any("timeout" in e for e in errors)

    def test_negative_timeout(self, loader):
        case = TestCase(
            id="TC001", name="c", steps=[TestStep(action="a")], timeout=-10
        )
        errors = loader.validate(case)
        assert any("timeout" in e for e in errors)

    def test_empty_action(self, loader):
        case = TestCase(
            id="TC001", name="c", steps=[TestStep(action="")]
        )
        errors = loader.validate(case)
        assert any("action 不能为空" in e for e in errors)

    def test_whitespace_action(self, loader):
        case = TestCase(
            id="TC001", name="c", steps=[TestStep(action="   ")]
        )
        errors = loader.validate(case)
        assert any("action 不能为空" in e for e in errors)

    def test_empty_steps(self, loader):
        case = TestCase(id="TC001", name="c", steps=[])
        errors = loader.validate(case)
        assert any("至少一个测试步骤" in e for e in errors)

    def test_empty_action_in_setup(self, loader):
        case = TestCase(
            id="TC001",
            name="c",
            steps=[TestStep(action="ok")],
            setup=[TestStep(action="")],
        )
        errors = loader.validate(case)
        assert any("action 不能为空" in e for e in errors)

    def test_multiple_errors(self, loader):
        case = TestCase(
            id="TC001", name="c", steps=[TestStep(action="")], timeout=-1
        )
        errors = loader.validate(case)
        assert len(errors) >= 2


# ---- validate_suite 测试 ----


class TestValidateSuite:
    def test_valid_suite_no_errors(self, loader):
        suite = TestSuite(
            name="s",
            cases=[
                TestCase(id="TC001", name="c1", steps=[TestStep(action="a")]),
                TestCase(id="TC002", name="c2", steps=[TestStep(action="b")]),
            ],
        )
        errors = loader.validate_suite(suite)
        assert errors == []

    def test_empty_suite(self, loader):
        suite = TestSuite(name="empty", cases=[])
        errors = loader.validate_suite(suite)
        assert any("至少一个用例" in e for e in errors)

    def test_duplicate_ids(self, loader):
        suite = TestSuite(
            name="s",
            cases=[
                TestCase(id="TC001", name="c1", steps=[TestStep(action="a")]),
                TestCase(id="TC001", name="c2", steps=[TestStep(action="b")]),
            ],
        )
        errors = loader.validate_suite(suite)
        assert any("重复" in e for e in errors)

    def test_suite_validates_each_case(self, loader):
        suite = TestSuite(
            name="s",
            cases=[
                TestCase(id="TC001", name="c1", steps=[TestStep(action="")], timeout=-1),
            ],
        )
        errors = loader.validate_suite(suite)
        assert any("timeout" in e for e in errors)
        assert any("action" in e for e in errors)


# ---- 示例文件集成测试 ----


class TestExampleSuiteFile:
    def test_load_example_suite(self, loader):
        suite = loader.load_suite("test_cases/example_suite.yaml")
        assert suite.name  # 套件名非空
        assert len(suite.cases) >= 1  # 至少有一个用例
        assert suite.cases[0].id  # 用例 ID 非空
        assert suite.cases[0].priority  # 优先级已设置

    def test_example_suite_validates(self, loader):
        suite = loader.load_suite("test_cases/example_suite.yaml")
        errors = loader.validate_suite(suite)
        assert errors == []


# ---- 平台分支（方案 B）向后兼容 + 新解析测试 ----

# 既有单平台套件（无 platform_branches），用于验证升级后 loader 行为不变。
_LEGACY_SINGLE_PLATFORM_SUITE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "scripts",
    "team_smoke",
    "smoke_cases",
    "launcher",
    "testcase.yaml",
)


class TestPlatformBranchBackwardCompat:
    """回归：升级后 loader 加载既有单平台用例，行为与升级前完全一致。

    _Requirements: 4.2, 8.3_
    """

    def test_legacy_suite_file_exists(self):
        # 前置确认：被测的既有单平台套件文件确实存在。
        assert os.path.isfile(_LEGACY_SINGLE_PLATFORM_SUITE)

    def test_legacy_single_platform_suite_validates(self, loader):
        # 既有单平台套件加载后 validate_suite 仍为 0 错误（向后兼容硬约束）。
        suite = loader.load_suite(_LEGACY_SINGLE_PLATFORM_SUITE)
        errors = loader.validate_suite(suite)
        assert errors == []

    def test_legacy_cases_have_empty_branches(self, loader):
        # 无 platform_branches 字段 → 每个用例 platform_branches==[]、default_branch is None。
        suite = loader.load_suite(_LEGACY_SINGLE_PLATFORM_SUITE)
        assert len(suite.cases) >= 1
        for case in suite.cases:
            assert case.platform_branches == []
            assert case.default_branch is None

    def test_legacy_steps_parsed_as_before(self, loader):
        # 顶层 steps 仍按既有方式解析：action/assertion/timeout 正常填充。
        suite = loader.load_suite(_LEGACY_SINGLE_PLATFORM_SUITE)
        first = suite.cases[0]
        assert first.id  # ID 非空
        assert first.priority  # 优先级已设置
        assert len(first.steps) >= 1
        assert all(step.action for step in first.steps)  # 每个 step action 非空


class TestPlatformBranchParsing:
    """新解析：含 platform_branches 的用例正确解析。

    _Requirements: 4.2, 8.3_
    """

    @pytest.fixture
    def branched_case_raw(self):
        """构造一个含 platform_branches 的用例原始字典（含未知键 recorded_on）。"""
        return {
            "id": "SF-202601-100001-01",
            "name": "下拉通知栏分支用例",
            "module": "app-launcher",
            "priority": "P0",
            "tags": ["通知栏"],
            "timeout": 600,
            # 顶层 steps 仍存在并被校验
            "steps": [
                {"action": "@adb:home", "assertion": "位于桌面主界面", "timeout": 15},
                {"action": "下拉打开通知栏", "assertion": "通知栏已展开"},
            ],
            "default_branch": "HIOS",
            "platform_branches": [
                {
                    "label": "HIOS",
                    "match": {"brand_os": "HIOS", "chip": "any"},
                    "recorded_on": "2026-01-05 TECNO-XYZ",  # 未知键，应被静默忽略
                    "steps": [
                        {"action": "从顶部状态栏下拉", "assertion": "HIOS 通知栏样式展开"},
                        {"action": "点击设置图标"},
                    ],
                },
                {
                    "label": "XOS",
                    "match": {"brand_os": "XOS"},
                    "steps": [
                        {"action": "从顶部右侧下拉", "assertion": "XOS 控制中心展开"},
                    ],
                },
            ],
        }

    def test_branches_count_and_labels(self, loader, branched_case_raw):
        case = loader._parse_case(branched_case_raw)
        assert [b.label for b in case.platform_branches] == ["HIOS", "XOS"]

    def test_default_branch_set(self, loader, branched_case_raw):
        case = loader._parse_case(branched_case_raw)
        assert case.default_branch == "HIOS"

    def test_branch_match_populated(self, loader, branched_case_raw):
        case = loader._parse_case(branched_case_raw)
        hios = case.platform_branches[0]
        assert hios.match == {"brand_os": "HIOS", "chip": "any"}

    def test_branch_steps_parsed(self, loader, branched_case_raw):
        case = loader._parse_case(branched_case_raw)
        hios = case.platform_branches[0]
        assert len(hios.steps) == 2
        assert hios.steps[0].action == "从顶部状态栏下拉"
        assert hios.steps[0].assertion == "HIOS 通知栏样式展开"
        assert hios.steps[1].assertion is None  # 缺省断言为 None
        xos = case.platform_branches[1]
        assert len(xos.steps) == 1
        assert xos.steps[0].assertion == "XOS 控制中心展开"

    def test_unknown_branch_keys_ignored(self, loader, branched_case_raw):
        # recorded_on 等未知键不应导致解析失败，也不进入 PlatformBranch。
        case = loader._parse_case(branched_case_raw)
        hios = case.platform_branches[0]
        assert not hasattr(hios, "recorded_on")
        assert "recorded_on" not in hios.match

    def test_top_level_steps_still_parsed_and_validated(self, loader, branched_case_raw):
        # 含分支时顶层 steps 仍按既有方式解析，并通过 validate（0 错误）。
        case = loader._parse_case(branched_case_raw)
        assert len(case.steps) == 2
        assert case.steps[0].action == "@adb:home"
        assert loader.validate(case) == []


class TestExecModeParsing:
    """exec_mode 解析：缺省 agent；replay 透传；非法值报错。"""

    def test_exec_mode_defaults_to_agent(self, loader):
        case = loader._parse_case(
            {"id": "TC1", "name": "c", "steps": [{"action": "a"}]}
        )
        assert case.exec_mode == "agent"

    def test_exec_mode_replay_parsed(self, loader):
        case = loader._parse_case(
            {"id": "TC1", "name": "c", "steps": [{"action": "a"}], "exec_mode": "replay"}
        )
        assert case.exec_mode == "replay"

    def test_exec_mode_case_insensitive(self, loader):
        case = loader._parse_case(
            {"id": "TC1", "name": "c", "steps": [{"action": "a"}], "exec_mode": "REPLAY"}
        )
        assert case.exec_mode == "replay"

    def test_exec_mode_invalid_raises(self, loader):
        with pytest.raises(SuiteLoadError, match="exec_mode"):
            loader._parse_case(
                {"id": "TC1", "name": "c", "steps": [{"action": "a"}], "exec_mode": "auto"}
            )


class TestIdempotentReplayParsing:
    """idempotent_replay 解析：缺省 False；显式 true 透传。"""

    def test_idempotent_defaults_to_false(self, loader):
        case = loader._parse_case(
            {"id": "TC1", "name": "c", "steps": [{"action": "a"}]}
        )
        assert case.idempotent_replay is False

    def test_idempotent_true_parsed(self, loader):
        case = loader._parse_case(
            {
                "id": "TC1",
                "name": "c",
                "steps": [{"action": "a"}],
                "idempotent_replay": True,
            }
        )
        assert case.idempotent_replay is True



# ---- gate_stage 灰度阶段解析（对齐 YAML用例Schema规范.md §8）----


class TestGateStage:
    """gate_stage 决定"失败能否拦门禁"，不影响执行行为。

    拼写错误必须报错而非静默降级：若 "enforce" 被悄悄当成默认 shadow，
    用例会意外失去拦门禁能力，属于难以察觉的门禁强度漂移。
    """

    @staticmethod
    def _write(tmp_path, case_extra: dict, name: str = "gs.yaml") -> str:
        data = {
            "suite": {"name": "灰度套件"},
            "cases": [
                {
                    "id": "TC-GS-001",
                    "name": "灰度用例",
                    "steps": [{"action": "操作", "assertion": "断言"}],
                    **case_extra,
                }
            ],
        }
        path = tmp_path / name
        path.write_text(yaml.dump(data, allow_unicode=True), encoding="utf-8")
        return str(path)

    def test_defaults_to_shadow_when_absent(self, loader, tmp_path):
        """缺省即 shadow —— 新用例默认不拦门禁，避免自身抖动拦住研发 MR。"""
        suite = loader.load_suite(self._write(tmp_path, {}))
        assert suite.cases[0].gate_stage == "shadow"

    @pytest.mark.parametrize("stage", ["shadow", "enforcing", "quarantined"])
    def test_accepts_all_three_stages(self, loader, tmp_path, stage):
        suite = loader.load_suite(
            self._write(tmp_path, {"gate_stage": stage}, f"gs_{stage}.yaml")
        )
        assert suite.cases[0].gate_stage == stage

    @pytest.mark.parametrize("bad", ["enforce", "Shadow", "SHADOW", "blocking", "", "  "])
    def test_rejects_invalid_or_miscased_value(self, loader, tmp_path, bad):
        """含大小写变体：Schema 定义的是小写枚举，不做大小写兜底以免掩盖拼写问题。"""
        path = self._write(tmp_path, {"gate_stage": bad}, "gs_bad.yaml")
        if bad.strip() == "":
            # 空串/纯空白按缺省处理（等同没写），不报错
            assert loader.load_suite(path).cases[0].gate_stage == "shadow"
            return
        with pytest.raises(SuiteLoadError) as exc:
            loader.load_suite(path)
        assert "gate_stage" in str(exc.value)

    def test_error_message_lists_legal_values_and_case_id(self, loader, tmp_path):
        """报错要能直接定位到哪条用例、合法取值是什么，不用去翻文档。"""
        with pytest.raises(SuiteLoadError) as exc:
            loader.load_suite(self._write(tmp_path, {"gate_stage": "nope"}))
        msg = str(exc.value)
        assert "TC-GS-001" in msg
        for legal in ("shadow", "enforcing", "quarantined"):
            assert legal in msg

    def test_whitespace_is_trimmed(self, loader, tmp_path):
        suite = loader.load_suite(self._write(tmp_path, {"gate_stage": "  enforcing  "}))
        assert suite.cases[0].gate_stage == "enforcing"

    def test_does_not_affect_other_fields(self, loader, tmp_path):
        """新增字段不能干扰既有解析（回归：曾因插错位置吞掉 idempotent_replay）。"""
        suite = loader.load_suite(
            self._write(
                tmp_path,
                {
                    "gate_stage": "enforcing",
                    "priority": "P0",
                    "tags": ["a", "b"],
                    "timeout": 45,
                    "exec_mode": "replay",
                    "idempotent_replay": True,
                },
            )
        )
        case = suite.cases[0]
        assert case.gate_stage == "enforcing"
        assert case.priority == Priority.P0
        assert case.tags == ["a", "b"]
        assert case.timeout == 45
        assert case.exec_mode == "replay"
        assert case.idempotent_replay is True

    def test_mixed_stages_in_one_suite(self, loader, tmp_path):
        """同一份 cases.yaml 里可以混用不同阶段（灰度是逐条推进的）。"""
        data = {
            "suite": {"name": "混合套件"},
            "cases": [
                {"id": "A", "name": "a", "gate_stage": "enforcing",
                 "steps": [{"action": "x"}]},
                {"id": "B", "name": "b", "steps": [{"action": "x"}]},
                {"id": "C", "name": "c", "gate_stage": "quarantined",
                 "steps": [{"action": "x"}]},
            ],
        }
        path = tmp_path / "mixed.yaml"
        path.write_text(yaml.dump(data, allow_unicode=True), encoding="utf-8")
        stages = [c.gate_stage for c in loader.load_suite(str(path)).cases]
        assert stages == ["enforcing", "shadow", "quarantined"]


# ---- setup 缺省归位：YAML 没写 setup 时 loader 自动补"回桌面"（项目规则 §6）----


class TestDefaultSetupHome:
    """存量已入库的 cases.yaml 大量没有 setup。

    不归位就会从上一条用例残留的界面开始执行 → 点空 / 断言判否的假失败。
    在 loader 补，等于所有加载路径（执行 / 校验 / 报告）看到的都是归位后的用例，
    不必逐个模块仓库改 YAML。
    """

    @staticmethod
    def _write(tmp_path, case_extra: dict, name="s.yaml") -> str:
        data = {
            "suite": {"name": "套件"},
            "cases": [
                {
                    "id": "TC-SETUP-001",
                    "name": "用例",
                    "steps": [{"action": "操作", "assertion": "断言"}],
                    **case_extra,
                }
            ],
        }
        path = tmp_path / name
        path.write_text(yaml.dump(data, allow_unicode=True), encoding="utf-8")
        return str(path)

    def test_missing_setup_gets_home(self, loader, tmp_path):
        """完全没有 setup 键 → 自动补一步 @adb:home。"""
        suite = loader.load_suite(self._write(tmp_path, {}))
        setup = suite.cases[0].setup
        assert len(setup) == 1
        assert setup[0].action == "@adb:home"

    def test_empty_setup_list_gets_home(self, loader, tmp_path):
        """setup: [] 也算没写，同样补。"""
        suite = loader.load_suite(self._write(tmp_path, {"setup": []}))
        assert [s.action for s in suite.cases[0].setup] == ["@adb:home"]

    def test_existing_setup_is_left_untouched(self, loader, tmp_path):
        """研发自己写了前置就不擅自改其语义（首步归位由生成期保证 + runner 兜底）。"""
        suite = loader.load_suite(
            self._write(tmp_path, {"setup": [{"action": "确认已授予存储权限"}]})
        )
        assert [s.action for s in suite.cases[0].setup] == ["确认已授予存储权限"]

    def test_existing_setup_with_home_not_duplicated(self, loader, tmp_path):
        suite = loader.load_suite(
            self._write(
                tmp_path,
                {"setup": [{"action": "@adb:home"}, {"action": "确认已登录"}]},
            )
        )
        assert [s.action for s in suite.cases[0].setup] == ["@adb:home", "确认已登录"]

    def test_default_setup_step_is_adb_shortcut_not_ai(self, loader, tmp_path):
        """补的必须是 @adb: 直通指令，不能是自然语言（否则又要走大模型、可能超时）。"""
        suite = loader.load_suite(self._write(tmp_path, {}))
        assert suite.cases[0].setup[0].action.startswith("@adb:")

    def test_teardown_untouched_when_absent(self, loader, tmp_path):
        """只兜底 setup；teardown 缺省不在 loader 补（生成期负责，避免改变既有语义）。"""
        suite = loader.load_suite(self._write(tmp_path, {}))
        assert suite.cases[0].teardown == []

    def test_each_case_gets_its_own_step_object(self, loader, tmp_path):
        """多条用例各自持有独立 TestStep，改一个不影响另一个。"""
        data = {
            "suite": {"name": "套件"},
            "cases": [
                {"id": "A", "name": "a", "steps": [{"action": "x"}]},
                {"id": "B", "name": "b", "steps": [{"action": "x"}]},
            ],
        }
        path = tmp_path / "multi.yaml"
        path.write_text(yaml.dump(data, allow_unicode=True), encoding="utf-8")
        cases = loader.load_suite(str(path)).cases
        assert cases[0].setup[0] is not cases[1].setup[0]
        assert all(c.setup[0].action == "@adb:home" for c in cases)

    def test_validate_suite_still_passes(self, loader, tmp_path):
        """补出来的 setup 不能让既有校验报错。"""
        suite = loader.load_suite(self._write(tmp_path, {}))
        assert loader.validate_suite(suite) == []


class TestOwnershipAndTraceFields:
    """责任田 / 特性编码的透传（纯元信息，不参与执行）。

    **为什么要有这组单测**：这两个字段曾经被 loader 直接丢掉，于是缺陷自动提单插件的
    「按责任田定特性树兜底节点」那一层实际是死的 —— 责任田恒为空 → 每条用例只能记
    pending → **一张缺陷单也提不出来**，而且没有任何报错。
    """

    def _load_one(self, loader, tmp_path, extra: dict):
        raw = {
            "suite": {"name": "s"},
            "cases": [{
                "id": "SF-202508-000073-01", "name": "桌面下滑进入搜索",
                "module": "app-launcher",
                "steps": [{"action": "下滑", "assertion": "出现搜索框"}],
                **extra,
            }],
        }
        path = tmp_path / "own.yaml"
        path.write_text(yaml.dump(raw, allow_unicode=True), encoding="utf-8")
        return loader.load_suite(str(path)).cases[0]

    def test_fields_are_passed_through(self, loader, tmp_path):
        case = self._load_one(loader, tmp_path, {
            "responsibility_field": "桌面", "feature_code": "LOCAL-0390",
        })
        assert case.responsibility_field == "桌面"
        assert case.feature_code == "LOCAL-0390"

    def test_absent_fields_default_to_empty_string(self, loader, tmp_path):
        """两个字段都是可选的，缺省不能报错（存量用例大量没写 feature_code）。"""
        case = self._load_one(loader, tmp_path, {})
        assert case.responsibility_field == ""
        assert case.feature_code == ""

    def test_dirty_values_are_conservatively_normalized(self, loader, tmp_path):
        """只去空白与残留引号，**不做同义词映射** —— 映射错会把缺陷挂到别的域下。"""
        case = self._load_one(loader, tmp_path, {
            "responsibility_field": "  '桌面'  ", "feature_code": "  LOCAL-0390 ",
        })
        assert case.responsibility_field == "桌面"
        assert case.feature_code == "LOCAL-0390"

    def test_none_values_do_not_crash(self, loader, tmp_path):
        case = self._load_one(loader, tmp_path, {
            "responsibility_field": None, "feature_code": None,
        })
        assert (case.responsibility_field, case.feature_code) == ("", "")

    def test_feature_code_is_not_validated_against_jira(self, loader, tmp_path):
        """加载期**绝不去打 Jira 接口校验**编码，否则 Jira 挂了冒烟就跑不了。

        所以任何字符串都能加载成功，格式对不对由提单侧（resolve-value 404）发现。
        """
        case = self._load_one(loader, tmp_path, {"feature_code": "随便写的东西"})
        assert case.feature_code == "随便写的东西"
