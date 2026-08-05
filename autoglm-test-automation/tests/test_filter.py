"""用例过滤模块单元测试"""

import pytest

from autoglm_test.models import Priority, TestStep, TestCase
from autoglm_test.filter import filter_cases


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_case(
    id: str,
    priority: Priority = Priority.P1,
    tags: list[str] | None = None,
) -> TestCase:
    return TestCase(
        id=id,
        name=f"Case {id}",
        steps=[TestStep(action="操作")],
        priority=priority,
        tags=tags or [],
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def cases():
    """构造一组覆盖不同优先级和标签的用例"""
    return [
        _make_case("TC001", Priority.P0, ["搜索", "核心流程"]),
        _make_case("TC002", Priority.P1, ["搜索", "异常"]),
        _make_case("TC003", Priority.P2, ["设置"]),
        _make_case("TC004", Priority.P0, ["设置", "核心流程"]),
        _make_case("TC005", Priority.P3, []),
    ]


# ---------------------------------------------------------------------------
# 标签过滤
# ---------------------------------------------------------------------------

class TestTagsFilter:
    def test_filter_by_single_tag(self, cases):
        result = filter_cases(cases, tags_filter=["设置"])
        assert [c.id for c in result] == ["TC003", "TC004"]

    def test_filter_by_multiple_tags(self, cases):
        result = filter_cases(cases, tags_filter=["搜索", "设置"])
        assert [c.id for c in result] == ["TC001", "TC002", "TC003", "TC004"]

    def test_no_matching_tag(self, cases):
        result = filter_cases(cases, tags_filter=["不存在的标签"])
        assert result == []

    def test_empty_tags_filter_means_no_filter(self, cases):
        result = filter_cases(cases, tags_filter=[])
        assert len(result) == len(cases)

    def test_none_tags_filter_means_no_filter(self, cases):
        result = filter_cases(cases, tags_filter=None)
        assert len(result) == len(cases)


# ---------------------------------------------------------------------------
# 优先级过滤
# ---------------------------------------------------------------------------

class TestPriorityFilter:
    def test_filter_by_single_priority(self, cases):
        result = filter_cases(cases, priority_filter=[Priority.P0])
        assert [c.id for c in result] == ["TC001", "TC004"]

    def test_filter_by_multiple_priorities(self, cases):
        result = filter_cases(cases, priority_filter=[Priority.P0, Priority.P1])
        assert [c.id for c in result] == ["TC001", "TC002", "TC004"]

    def test_no_matching_priority(self, cases):
        result = filter_cases(cases, priority_filter=[Priority.P3])
        assert [c.id for c in result] == ["TC005"]

    def test_empty_priority_filter_means_no_filter(self, cases):
        result = filter_cases(cases, priority_filter=[])
        assert len(result) == len(cases)

    def test_none_priority_filter_means_no_filter(self, cases):
        result = filter_cases(cases, priority_filter=None)
        assert len(result) == len(cases)


# ---------------------------------------------------------------------------
# 组合过滤（AND 逻辑）
# ---------------------------------------------------------------------------

class TestCombinedFilter:
    def test_both_conditions_must_match(self, cases):
        result = filter_cases(
            cases,
            tags_filter=["核心流程"],
            priority_filter=[Priority.P0],
        )
        # TC001: P0 + 核心流程 ✓, TC004: P0 + 核心流程 ✓
        assert [c.id for c in result] == ["TC001", "TC004"]

    def test_combined_no_match(self, cases):
        result = filter_cases(
            cases,
            tags_filter=["设置"],
            priority_filter=[Priority.P3],
        )
        # TC003 有"设置"但 P2, TC005 是 P3 但无标签
        assert result == []

    def test_combined_partial_match(self, cases):
        result = filter_cases(
            cases,
            tags_filter=["搜索"],
            priority_filter=[Priority.P1],
        )
        # TC002: P1 + 搜索 ✓
        assert [c.id for c in result] == ["TC002"]


# ---------------------------------------------------------------------------
# 保序性与边界
# ---------------------------------------------------------------------------

class TestOrderAndEdgeCases:
    def test_preserves_original_order(self, cases):
        result = filter_cases(cases, priority_filter=[Priority.P2, Priority.P0])
        ids = [c.id for c in result]
        assert ids == ["TC001", "TC003", "TC004"]

    def test_empty_input_returns_empty(self):
        assert filter_cases([], tags_filter=["任意"]) == []

    def test_no_filters_returns_all(self, cases):
        result = filter_cases(cases)
        assert len(result) == len(cases)
        assert [c.id for c in result] == [c.id for c in cases]

    def test_result_is_new_list(self, cases):
        """过滤结果应是新列表，不影响原列表"""
        result = filter_cases(cases)
        assert result is not cases
