"""AutoGLM 用例过滤模块

根据标签和优先级条件过滤测试用例，保持原始顺序。
"""

from __future__ import annotations

from autoglm_test.models import Priority, TestCase


def filter_cases(
    cases: list[TestCase],
    tags_filter: list[str] | None = None,
    priority_filter: list[Priority] | None = None,
) -> list[TestCase]:
    """根据标签和/或优先级过滤用例，保持原始顺序。

    Args:
        cases: 待过滤的用例列表
        tags_filter: 标签过滤列表，用例至少包含一个匹配标签才保留。
                     None 或空列表表示不按标签过滤。
        priority_filter: 优先级过滤列表，用例优先级在列表中才保留。
                         None 或空列表表示不按优先级过滤。

    Returns:
        过滤后的用例列表，保持原始顺序。无匹配时返回空列表。
    """
    filter_by_tags = bool(tags_filter)
    filter_by_priority = bool(priority_filter)

    # 两个过滤条件都未设置，直接返回原列表的副本
    if not filter_by_tags and not filter_by_priority:
        return list(cases)

    result: list[TestCase] = []
    tags_set = set(tags_filter) if filter_by_tags else set()
    priority_set = set(priority_filter) if filter_by_priority else set()

    for case in cases:
        # 标签匹配：用例至少包含一个匹配标签
        if filter_by_tags and not (tags_set & set(case.tags)):
            continue
        # 优先级匹配：用例优先级在过滤列表中
        if filter_by_priority and case.priority not in priority_set:
            continue
        result.append(case)

    return result
