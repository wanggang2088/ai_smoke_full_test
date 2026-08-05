r"""record_to_yaml.py 属性测试（Property 5 / 7 / 6，任务 3.4 / 3.5 / 5.3）。

合并交付三条 Property（同一被测文件 record_to_yaml.py，避免并行写冲突）：

  - Property 5（任务 3.4）：生成 YAML 必过 validate_suite。
    **Validates: Requirements 4.1, 4.2, 4.3, 4.5, 6.4**
  - Property 7（任务 3.5）：device 字段命中真机依赖关键词。
    **Validates: Requirements 4.4**
  - Property 6（任务 5.3）：跨平台合并保平台数。
    **Validates: Requirements 5.1, 5.2, 5.3, 5.4, 5.5**

全程 **不触真机、不发任何 API**：直接合成 ``vision_reverser.AIStepResult`` 列表与
``record_case`` 的 ``Operation`` / ``OperationSequence`` / ``EnvironmentFingerprint``
驱动 ``build_case_yaml`` / ``build_case_yaml_with_branches`` 的字段映射与合并逻辑，
不实例化 OpenAI 客户端、不调 ``VisionAIReverser.reverse``。

Hypothesis ``@settings(max_examples=100)``，每条属性 ≥100 iterations。

环境：Windows + PowerShell，``py`` 调用，命令分隔符 ``;``。

_Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 5.1, 5.2, 5.3, 5.4, 5.5, 6.4_
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

# 工程根（含 autoglm_test 包 + generate_cases.py）与 team_smoke（含 record_to_yaml /
# vision_reverser / record_case）都加入 sys.path，使被测模块按其 bare import 风格加载。
_HERE = Path(__file__).resolve()
_PROJECT_ROOT = _HERE.parents[3]      # autoglm-test-automation
_TEAM_SMOKE = _HERE.parents[1]        # scripts/team_smoke
for _p in (str(_PROJECT_ROOT), str(_TEAM_SMOKE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import record_to_yaml  # noqa: E402  (被测 CLI 模块)
from record_to_yaml import (  # noqa: E402
    build_case_yaml,
    build_case_yaml_with_branches,
    validate_yaml,
)
from record_case import (  # noqa: E402
    CASE_ID_RE,
    REAL_DEVICE_KEYWORDS,
    EnvironmentFingerprint,
    Operation,
    OperationSequence,
    OpType,
    YamlGenerator,
)
from vision_reverser import AIStepResult  # noqa: E402


# ============================================================================
# 共享常量与辅助
# ============================================================================

# 唯一已收录（明细表回填命中）的责任模块，保证 responsibility_field / dept_l2 /
# dept_l3 不留「待填写」（project-rules §5）。
REGISTERED_MODULE = "app-launcher"

# 屏幕分辨率上界（design.md 生成器策略：坐标在 1080×2400 内）。
SCREEN_W = 1080
SCREEN_H = 2400

# 合规优先级集合（loader._VALID_PRIORITIES 仅接受 P0/P1/P2）。
PRIORITIES = ("P0", "P1", "P2")

# 真机依赖必填映射（project-rules §2 / R4.1）。
_LEVEL_BY_PRIORITY = {"P0": "L1", "P1": "L1", "P2": "L2"}

# cases.yaml 必填字段（YAML用例Schema规范 §4 / R4.1）。
_REQUIRED_CASE_FIELDS = (
    "id",
    "name",
    "module",
    "responsibility_field",
    "dept_l3",
    "dept_l2",
    "level",
    "tags",
    "smoke_eligible",
    "steps",
)

# ----------------------------------------------------------------------------
# 安全文案池（保证 **不含** 任一真机依赖关键词，供 Property 5 / 7「不含」组使用）。
# 经下方 _assert_pool_is_keyword_free 在模块加载时校验，杜绝生成器误命中关键词。
# ----------------------------------------------------------------------------
SAFE_ACTION_WORDS = (
    "点击设置图标",
    "打开蓝牙开关",
    "选择红色主题",
    "滑动浏览列表",
    "点击应用图标",
    "返回上一页面",
    "选择圆角方形",
    "点击壁纸预览",
    "打开夜间模式",
    "调整亮度滑块",
    "确认保存修改",
    "Toggle Glass Mode on",
)
SAFE_ASSERTION_WORDS = (
    "界面切换为新风格",
    "开关被打开并高亮",
    "列表滚动出后续内容",
    "预览图标轮廓发生变化",
    "页面顶部标题更新",
    "颜色选择器红色被选中",
)
SAFE_NAMES = (
    "玻璃模式开关冒烟",
    "桌面图标风格切换",
    "壁纸设置进入流程",
    "夜间模式开关",
    "亮度调节滑块",
)


def _assert_pool_is_keyword_free() -> None:
    """模块加载时校验：所有「安全文案池」不含任一真机依赖关键词（防生成器误命中）。"""
    pools = SAFE_ACTION_WORDS + SAFE_ASSERTION_WORDS + SAFE_NAMES
    for text in pools:
        low = text.lower()
        for kw in REAL_DEVICE_KEYWORDS:
            assert kw.lower() not in low, (
                f"安全文案池 {text!r} 误含真机依赖关键词 {kw!r}，请修正测试常量"
            )


_assert_pool_is_keyword_free()


def _make_args(
    *,
    module: str = REGISTERED_MODULE,
    name: str | None = None,
    priority: str = "P2",
    run_dirs: list[str] | None = None,
    merge: bool = False,
) -> argparse.Namespace:
    """构造 build_case_yaml / build_case_yaml_with_branches 所需的最小 args。"""
    return argparse.Namespace(
        run_dirs=run_dirs or ["run-dir-x"],
        model="glm-4.5v",
        base_url=None,
        module=module,
        name=name,
        priority=priority,
        output=None,
        merge=merge,
    )


def _ai_step(action: str, assertion: str, label_source: str = "ai") -> AIStepResult:
    """构造合成 AIStepResult（ai 成功 / none 兜底两种 label_source）。"""
    return AIStepResult(
        label="" if label_source == "none" else "元素标签",
        action=action,
        assertion=assertion,
        label_source=label_source,
        ai_raw=None if label_source == "none" else {"label": "元素标签"},
        failed_reason="api_error" if label_source == "none" else None,
        duration_ms=12.5,
    )


def _validate_yaml_dict(case_yaml: dict) -> list[str]:
    """把 case_yaml dump 到临时文件并跑真实 validate_suite，返回错误项列表。"""
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "cases.yaml"
        YamlGenerator().dump_yaml(case_yaml, str(out))
        return validate_yaml(out)


# ============================================================================
# 生成器策略
# ============================================================================

_x = st.integers(min_value=0, max_value=SCREEN_W - 1)
_y = st.integers(min_value=0, max_value=SCREEN_H - 1)
_op_types = st.sampled_from(["tap", "longpress", "swipe"])
_directions = st.sampled_from(["上", "下", "左", "右"])


@st.composite
def _op_and_step(draw):
    """生成一对 (op dict, AIStepResult)，label_source 在 ai / none 间混合。"""
    op_type = draw(_op_types)
    x = draw(_x)
    y = draw(_y)
    op: dict = {
        "op_type": op_type,
        "x": x,
        "y": y,
        "start": None,
        "end": None,
        "direction": None,
        "timestamp": 1.0,
        "label": None,
        "label_source": "none",
        "bounds": None,
        "adb_cmd": None,
        "screenshot": None,
    }
    if op_type == "swipe":
        x2 = draw(_x)
        y2 = draw(_y)
        op["start"] = [x, y]
        op["end"] = [x2, y2]
        op["direction"] = draw(_directions)

    label_source = draw(st.sampled_from(["ai", "none"]))
    if label_source == "ai":
        step = _ai_step(draw(st.sampled_from(SAFE_ACTION_WORDS)),
                        draw(st.sampled_from(SAFE_ASSERTION_WORDS)),
                        label_source="ai")
    else:
        # 失败兜底步：坐标级 action（与 VisionAIReverser._coord_fallback_action 一致）。
        step = _ai_step(f"点击屏幕坐标({x}, {y})", "", label_source="none")
    return op, step


@st.composite
def _sequence(draw):
    """生成 (ops, steps)：1..20 个操作，op_type ∈ {tap,longpress,swipe}，坐标在屏内。"""
    n = draw(st.integers(min_value=1, max_value=20))
    pairs = [draw(_op_and_step()) for _ in range(n)]
    ops = [p[0] for p in pairs]
    steps = [p[1] for p in pairs]
    return ops, steps


# ============================================================================
# Property 5（任务 3.4）：生成 YAML 必过 validate_suite
# ============================================================================


# Feature: device-record-vision-ai-cases, Property 5: 生成 YAML 必过 validate_suite
@given(
    seq=_sequence(),
    priority=st.sampled_from(PRIORITIES),
    name=st.sampled_from(SAFE_NAMES),
)
@settings(max_examples=100)
def test_property5_generated_yaml_passes_validate_suite(seq, priority, name):
    """任意合法 OperationSequence(≥1 op) + 已收录 module → cases.yaml 合规且过校验。

    **Validates: Requirements 4.1, 4.2, 4.3, 4.5, 6.4**
    """
    ops, steps = seq
    args = _make_args(module=REGISTERED_MODULE, name=name, priority=priority)

    case_yaml = build_case_yaml(args, ops, steps)
    case = case_yaml["cases"][0]

    # R4.1：必填字段齐全（且明细表回填不留「待填写」，project-rules §5）。
    for field_name in _REQUIRED_CASE_FIELDS:
        assert field_name in case, f"缺必填字段 {field_name}"
    assert case["responsibility_field"] == "桌面"
    assert case["dept_l2"] == "系统应用开发部"
    assert case["dept_l3"] == "桌面开发部"
    assert len(case["tags"]) >= 1
    assert len(case["steps"]) >= 1

    # R4.1：id 符合 SF-YYYYMM-XXXXXX-NN。
    assert CASE_ID_RE.match(case["id"]), f"id 不符正则: {case['id']}"

    # R4.1：level↔priority 映射正确（P0/P1→L1、P2→L2）。
    assert case["level"] == _LEVEL_BY_PRIORITY[priority]
    assert case["priority"] == priority

    # R4.2 / R6.4：smoke_eligible=true 且 smoke_approved=false。
    assert case["smoke_eligible"] is True
    assert case["smoke_approved"] is False

    # R4.3：teardown 末尾 @adb:home。
    assert case["teardown"][-1]["action"] == "@adb:home"

    # 每个 step.action 非空（validate_suite 硬约束）。
    for step in case["steps"]:
        assert str(step["action"]).strip(), "step.action 不能为空"

    # R4.5：写盘后真实 validate_suite 返回 0 错误。
    errors = _validate_yaml_dict(case_yaml)
    assert errors == [], f"validate_suite 应 0 错误，实际: {errors}"


# ============================================================================
# Property 7（任务 3.5）：device 字段命中真机依赖关键词
# ============================================================================


@st.composite
def _clean_steps(draw, min_size=1, max_size=6):
    """生成一组「不含真机依赖关键词」的 AIStepResult（device 应判 any）。"""
    n = draw(st.integers(min_value=min_size, max_value=max_size))
    return [
        _ai_step(draw(st.sampled_from(SAFE_ACTION_WORDS)),
                 draw(st.sampled_from(SAFE_ASSERTION_WORDS)))
        for _ in range(n)
    ]


# Feature: device-record-vision-ai-cases, Property 7: device 字段命中真机依赖关键词
@given(
    steps=_clean_steps(),
    name=st.sampled_from(SAFE_NAMES),
    priority=st.sampled_from(PRIORITIES),
)
@settings(max_examples=100)
def test_property7_no_keyword_device_any(steps, name, priority):
    """name + 全部 step 文本不含真机依赖关键词 → device == "any"。

    **Validates: Requirements 4.4**
    """
    ops = [{"op_type": "tap", "x": 1, "y": 1} for _ in steps]
    args = _make_args(name=name, priority=priority)

    case = build_case_yaml(args, ops, steps)["cases"][0]
    assert case["device"] == "any", (
        f"无关键词应判 any，实际 {case['device']}；name={name!r}"
    )


# Feature: device-record-vision-ai-cases, Property 7: device 字段命中真机依赖关键词
@given(
    keyword=st.sampled_from(REAL_DEVICE_KEYWORDS),
    steps=_clean_steps(),
    name=st.sampled_from(SAFE_NAMES),
    inject_into_name=st.booleans(),
    inject_index=st.integers(min_value=0, max_value=10),
    priority=st.sampled_from(PRIORITIES),
)
@settings(max_examples=100)
def test_property7_with_keyword_real_device_only(
    keyword, steps, name, inject_into_name, inject_index, priority
):
    """name 或任一 step 文本含真机依赖关键词 → device == "real_device_only"。

    device 判定基于 AI 原文（@adb 替换前），与 record_case.detect_device /
    REAL_DEVICE_KEYWORDS 一致。

    **Validates: Requirements 4.4**
    """
    # 把关键词注入 name 或某一 step 的 action（AI 原文），其余文本保持 clean。
    if inject_into_name or not steps:
        name = f"{name}（涉及{keyword}）"
    else:
        idx = inject_index % len(steps)
        injected = _ai_step(f"在真机执行{keyword}相关操作", "界面应出现预期变化")
        steps = list(steps)
        steps[idx] = injected

    ops = [{"op_type": "tap", "x": 1, "y": 1} for _ in steps]
    args = _make_args(name=name, priority=priority)

    case = build_case_yaml(args, ops, steps)["cases"][0]
    assert case["device"] == "real_device_only", (
        f"含关键词 {keyword!r} 应判 real_device_only，实际 {case['device']}"
    )


# ============================================================================
# Property 6（任务 5.3）：跨平台合并保平台数
# ============================================================================

# 不同 brand_os 池：保证各分支不被 VariantMerger 同 label 去重合并。
_BRAND_OS_POOL = ("HIOS", "XOS", "itel-OS", "SPD-OS", "AOSP")
_BRAND_BY_OS = {
    "HIOS": ("TECNO", "MTK"),
    "XOS": ("Infinix", "高通"),
    "itel-OS": ("itel", "展锐"),
    "SPD-OS": ("Spark", "MTK"),
    "AOSP": ("Generic", "高通"),
}


def _make_per_run_entry(brand_os: str):
    """为单个平台构造 (fingerprint, OperationSequence, ops, steps)。

    steps 内嵌 brand_os 标记 token，便于断言各分支 AI 文案不被归一化（R5.3）。
    """
    brand, chip = _BRAND_BY_OS[brand_os]
    fp = EnvironmentFingerprint(
        brand_os=brand_os,
        brand=brand,
        chip=chip,
        resolution="1080x2400",
        serial=f"SN-{brand_os}",
    )
    seq = OperationSequence(
        operations=[Operation(op_type=OpType.TAP, x=100, y=200, timestamp=1.0)],
        fingerprint=fp,
    )
    ops = [{"op_type": "tap", "x": 100, "y": 200}]
    token = f"开关_{brand_os}"
    steps = [_ai_step(f"点击{token}", f"{token}被打开")]
    return fp, seq, ops, steps


# Feature: device-record-vision-ai-cases, Property 6: 跨平台合并保平台数
@given(
    brand_oses=st.lists(
        st.sampled_from(_BRAND_OS_POOL),
        min_size=1,
        max_size=len(_BRAND_OS_POOL),
        unique=True,
    ),
    name=st.sampled_from(SAFE_NAMES),
    priority=st.sampled_from(PRIORITIES),
)
@settings(max_examples=100)
def test_property6_merge_preserves_platform_count(brand_oses, name, priority):
    """N==1 不含 platform_branches；N≥2 platform_branches 长度==N 且各分支文案不归一化。

    **Validates: Requirements 5.1, 5.2, 5.3, 5.4, 5.5**
    """
    n = len(brand_oses)
    per_run = [_make_per_run_entry(bo) for bo in brand_oses]
    run_dirs = [f"rd-{bo}" for bo in brand_oses]

    if n == 1:
        # N==1：走单序列 build_case_yaml，不写 platform_branches（R5.2 反向）。
        fp, _seq, ops, steps = per_run[0]
        args = _make_args(name=name, priority=priority, run_dirs=run_dirs)
        case = build_case_yaml(args, ops, steps)["cases"][0]
        assert "platform_branches" not in case
        return

    # N≥2：跨平台合并。
    args = _make_args(name=name, priority=priority, run_dirs=run_dirs, merge=True)
    case_yaml = build_case_yaml_with_branches(args, per_run)
    case = case_yaml["cases"][0]

    branches = case.get("platform_branches")
    assert isinstance(branches, list)
    # R5.2：platform_branches 长度 == N（不同 brand_os 不被去重）。
    assert len(branches) == n, f"分支数应 == {n}，实际 {len(branches)}"

    labels = {b["label"] for b in branches}
    assert labels == set(brand_oses)

    by_label = {b["label"]: b for b in branches}
    required_recorded = {"brand", "brand_os", "chip", "resolution", "serial"}
    for bo in brand_oses:
        branch = by_label[bo]
        # R5.4：recorded_on 含品牌 / OS / 芯片 / 分辨率 / 序列号。
        recorded = branch["recorded_on"]
        assert required_recorded.issubset(recorded.keys()), (
            f"分支 {bo} recorded_on 字段不全: {recorded.keys()}"
        )
        assert recorded["brand_os"] == bo
        assert recorded["brand"] == _BRAND_BY_OS[bo][0]
        assert recorded["chip"] == _BRAND_BY_OS[bo][1]
        assert recorded["serial"] == f"SN-{bo}"
        assert recorded["resolution"] == "1080x2400"

        # R5.3：各分支保留各自 AI 文案，不归一化（本平台 token 出现、他平台不出现）。
        own_actions = " ".join(s["action"] for s in branch["steps"])
        assert f"开关_{bo}" in own_actions, f"分支 {bo} 丢失本平台文案"
        for other in brand_oses:
            if other != bo:
                assert f"开关_{other}" not in own_actions, (
                    f"分支 {bo} 混入了 {other} 的文案（被错误归一化）"
                )

    # R5.5：合并产物通过真实 validate_suite（0 错误）。
    errors = _validate_yaml_dict(case_yaml)
    assert errors == [], f"合并产物 validate_suite 应 0 错误，实际: {errors}"
