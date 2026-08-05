"""record_case.py 数据模型单元测试（任务 1.2）。

验证 dataclass 默认值：指纹各字段缺省 "unknown"、Operation.label 缺省 None /
label_source 缺省 "none"、OperationSequence.operations 缺省空列表 等。

_Requirements: 5.1, 5.6_
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest

from scripts.team_smoke.record_case import (
    Direction,
    DeviceConnectionError,
    DeviceNotFoundError,
    EnvironmentFingerprint,
    Operation,
    OperationSequence,
    OpType,
    PlatformBranch,
    ProbeError,
    TouchDeviceProfile,
)


# === EnvironmentFingerprint 默认值（R5.1 / R5.6 逐字段降级）===


class TestEnvironmentFingerprintDefaults:
    def test_all_fields_default_unknown(self):
        fp = EnvironmentFingerprint()
        assert fp.brand_os == "unknown"
        assert fp.brand == "unknown"
        assert fp.chip == "unknown"
        assert fp.resolution == "unknown"
        assert fp.serial == "unknown"

    def test_partial_fields_set(self):
        # 单字段成功、其余保持 unknown（逐字段独立降级语义）
        fp = EnvironmentFingerprint(brand_os="HIOS", chip="MTK")
        assert fp.brand_os == "HIOS"
        assert fp.chip == "MTK"
        assert fp.brand == "unknown"
        assert fp.resolution == "unknown"
        assert fp.serial == "unknown"


# === Operation 默认值 ===


class TestOperationDefaults:
    def test_label_and_source_defaults(self):
        op = Operation(op_type=OpType.TAP)
        assert op.label is None
        assert op.label_source == "none"
        assert op.x == -1
        assert op.y == -1
        assert op.start is None
        assert op.end is None
        assert op.direction is None
        assert op.timestamp == 0.0
        assert op.bounds is None
        assert op.adb_cmd is None


# === OperationSequence 默认值 ===


class TestOperationSequenceDefaults:
    def test_operations_default_empty_list(self):
        seq = OperationSequence()
        assert seq.operations == []
        assert seq.fingerprint is None

    def test_operations_lists_are_independent(self):
        # default_factory 保证每个实例独立列表，不共享可变默认值
        a = OperationSequence()
        b = OperationSequence()
        a.operations.append(Operation(op_type=OpType.TAP))
        assert a.operations != b.operations
        assert b.operations == []


# === platform_branches 缺省空（方案 B 用例缺省即单平台普通用例，R5.1）===


class TestPlatformBranchesDefaultEmpty:
    def test_testcase_platform_branches_default_empty(self):
        # platform_branches 缺省空列表、default_branch 缺省 None
        # （承载于 autoglm_test.models.TestCase，方案 B 顶层扩展字段）
        from autoglm_test.models import TestCase

        case = TestCase(id="SF-202601-000001-01", name="demo", steps=[])
        assert case.platform_branches == []
        assert case.default_branch is None

    def test_testcase_platform_branches_lists_are_independent(self):
        # default_factory 保证每个实例独立列表，不共享可变默认值
        from autoglm_test.models import PlatformBranch as ModelPlatformBranch
        from autoglm_test.models import TestCase

        a = TestCase(id="SF-202601-000001-01", name="a", steps=[])
        b = TestCase(id="SF-202601-000002-01", name="b", steps=[])
        a.platform_branches.append(
            ModelPlatformBranch(label="HIOS", match={"brand_os": "HIOS"}, steps=[])
        )
        assert b.platform_branches == []


# === PlatformBranch / TouchDeviceProfile 结构 ===


class TestStructuralModels:
    def test_platform_branch_fields(self):
        branch = PlatformBranch(label="HIOS", match={"brand_os": "HIOS", "chip": "any"}, steps=[])
        assert branch.label == "HIOS"
        assert branch.match["brand_os"] == "HIOS"
        assert branch.steps == []

    def test_touch_device_profile_fields(self):
        prof = TouchDeviceProfile(
            node="/dev/input/event3",
            abs_x_min=0,
            abs_x_max=4095,
            abs_y_min=0,
            abs_y_max=4095,
            screen_w=1080,
            screen_h=2400,
        )
        assert prof.node == "/dev/input/event3"
        assert prof.abs_x_max == 4095
        assert prof.screen_h == 2400


# === 枚举取值 ===


class TestEnums:
    def test_direction_values_are_chinese(self):
        assert Direction.UP.value == "上"
        assert Direction.DOWN.value == "下"
        assert Direction.LEFT.value == "左"
        assert Direction.RIGHT.value == "右"

    def test_optype_values(self):
        assert OpType.TAP.value == "tap"
        assert OpType.SWIPE.value == "swipe"
        assert OpType.LONGPRESS.value == "longpress"
        assert OpType.ADB.value == "adb"


# === 异常类型（消息含序列号 + 复用既有 DeviceConnectionError）===


class TestExceptions:
    def test_probe_error_contains_serial(self):
        err = ProbeError("ABC123")
        assert "ABC123" in str(err)
        assert err.serial == "ABC123"

    def test_device_not_found_error_contains_serial(self):
        err = DeviceNotFoundError("XYZ789")
        assert "XYZ789" in str(err)
        assert err.serial == "XYZ789"

    def test_device_connection_error_is_reused(self):
        # 复用既有 autoglm_test.exceptions.DeviceConnectionError
        from autoglm_test.exceptions import DeviceConnectionError as Original

        assert DeviceConnectionError is Original


# ============================================================================
# Device_Adapter 测试（任务 2.3 / 2.4）
# ============================================================================

from hypothesis import given, settings
from hypothesis import strategies as st

from scripts.team_smoke.record_case import DeviceAdapter, ProbeError


def _make_adapter(getevent_out: str = "", wm_size_out: str = ""):
    """构造注入了 mock adb runner 的 DeviceAdapter。

    按 args 区分 ``getevent -lp`` 与 ``wm size`` 两类调用，返回预置文本。
    """

    def fake_adb(serial, args):
        if "getevent" in args:
            return getevent_out
        if "wm" in args and "size" in args:
            return wm_size_out
        return ""

    return DeviceAdapter(adb=fake_adb)


# === 2.3 PBT: 坐标换算落域与端点对齐（Property 7）===


class TestToScreenXYProperty:
    # Feature: device-record-case-generation, Property 7: 坐标换算落域与端点对齐
    # —— to_screen_xy 输出恒落 [0,w)×[0,h)、对 raw 单调不减、端点对齐(abs_min→0, abs_max→维度-1)
    # Validates: Requirements 6.1, 6.2
    @settings(max_examples=100)
    @given(
        abs_x_min=st.integers(min_value=0, max_value=1000),
        x_span=st.integers(min_value=1, max_value=8000),
        abs_y_min=st.integers(min_value=0, max_value=1000),
        y_span=st.integers(min_value=1, max_value=8000),
        screen_w=st.integers(min_value=2, max_value=4000),
        screen_h=st.integers(min_value=2, max_value=4000),
        rx=st.floats(min_value=0.0, max_value=1.0),
        ry=st.floats(min_value=0.0, max_value=1.0),
    )
    def test_in_range_monotonic_and_endpoints(
        self, abs_x_min, x_span, abs_y_min, y_span, screen_w, screen_h, rx, ry
    ):
        abs_x_max = abs_x_min + x_span
        abs_y_max = abs_y_min + y_span
        prof = TouchDeviceProfile(
            node="/dev/input/event3",
            abs_x_min=abs_x_min,
            abs_x_max=abs_x_max,
            abs_y_min=abs_y_min,
            abs_y_max=abs_y_max,
            screen_w=screen_w,
            screen_h=screen_h,
        )
        adapter = _make_adapter()

        raw_x = abs_x_min + round(rx * x_span)
        raw_y = abs_y_min + round(ry * y_span)

        sx, sy = adapter.to_screen_xy(prof, raw_x, raw_y)

        # 落域：恒落 [0, w-1] × [0, h-1]，即 [0,w)×[0,h)
        assert 0 <= sx <= screen_w - 1
        assert 0 <= sy <= screen_h - 1

        # 端点对齐：abs_min → 0, abs_max → 维度-1
        ex0, ey0 = adapter.to_screen_xy(prof, abs_x_min, abs_y_min)
        ex1, ey1 = adapter.to_screen_xy(prof, abs_x_max, abs_y_max)
        assert (ex0, ey0) == (0, 0)
        assert (ex1, ey1) == (screen_w - 1, screen_h - 1)

        # 单调不减：raw 增大，屏幕坐标不减
        if raw_x + 1 <= abs_x_max:
            sx2, _ = adapter.to_screen_xy(prof, raw_x + 1, raw_y)
            assert sx2 >= sx
        if raw_y + 1 <= abs_y_max:
            _, sy2 = adapter.to_screen_xy(prof, raw_x, raw_y + 1)
            assert sy2 >= sy

    @settings(max_examples=100)
    @given(
        raw=st.integers(min_value=-5000, max_value=5000),
        abs_min=st.integers(min_value=0, max_value=1000),
        span=st.integers(min_value=1, max_value=8000),
        screen=st.integers(min_value=2, max_value=4000),
    )
    def test_out_of_range_raw_is_clamped(self, raw, abs_min, span, screen):
        # 即便 raw 超出值域，clamp 仍保证落在 [0, screen-1]
        abs_max = abs_min + span
        prof = TouchDeviceProfile(
            node="/dev/input/event3",
            abs_x_min=abs_min,
            abs_x_max=abs_max,
            abs_y_min=abs_min,
            abs_y_max=abs_max,
            screen_w=screen,
            screen_h=screen,
        )
        sx, sy = _make_adapter().to_screen_xy(prof, raw, raw)
        assert 0 <= sx <= screen - 1
        assert 0 <= sy <= screen - 1


# === 2.4 单测: Device_Adapter 探测 ===

# 单候选触摸屏：值域 0..4095
_GETEVENT_SINGLE = """add device 1: /dev/input/event3
  name:     "touchscreen"
    ABS (0003): ABS_MT_POSITION_X    : value 0, min 0, max 4095, fuzz 0, flat 0, resolution 0
    ABS (0003): ABS_MT_POSITION_Y    : value 0, min 0, max 4095, fuzz 0, flat 0, resolution 0
"""

# 多候选：event1 为小值域虚拟设备，event5 为大值域真触摸屏 → 应选 event5
_GETEVENT_MULTI = """add device 1: /dev/input/event1
  name:     "gpio-keys"
    ABS (0003): ABS_MT_POSITION_X    : value 0, min 0, max 100, fuzz 0, flat 0, resolution 0
    ABS (0003): ABS_MT_POSITION_Y    : value 0, min 0, max 100, fuzz 0, flat 0, resolution 0
add device 2: /dev/input/event5
  name:     "fts_ts"
    ABS (0003): ABS_MT_POSITION_X    : value 0, min 0, max 1080, fuzz 0, flat 0, resolution 0
    ABS (0003): ABS_MT_POSITION_Y    : value 0, min 0, max 2400, fuzz 0, flat 0, resolution 0
"""

# 无触摸节点：只有按键设备（无 ABS_MT_POSITION_X/Y）
_GETEVENT_NO_TOUCH = """add device 1: /dev/input/event0
  name:     "gpio-keys"
    KEY (0001): KEY_VOLUMEDOWN KEY_VOLUMEUP KEY_POWER
"""

# 只上报 X 不上报 Y → 不算触摸候选
_GETEVENT_ONLY_X = """add device 1: /dev/input/event2
  name:     "partial"
    ABS (0003): ABS_MT_POSITION_X    : value 0, min 0, max 4095, fuzz 0, flat 0, resolution 0
"""

_WM_SIZE = "Physical size: 1080x2400\n"


class TestDeviceAdapterProbe:
    def test_probe_single_candidate(self):
        adapter = _make_adapter(_GETEVENT_SINGLE, _WM_SIZE)
        prof = adapter.probe("SERIAL01")
        assert prof.node == "/dev/input/event3"
        assert (prof.abs_x_min, prof.abs_x_max) == (0, 4095)
        assert (prof.abs_y_min, prof.abs_y_max) == (0, 4095)
        assert (prof.screen_w, prof.screen_h) == (1080, 2400)

    def test_probe_picks_largest_range_node(self):
        # 多候选时应选 X/Y 值域最大的节点（event5），而非小值域虚拟设备
        adapter = _make_adapter(_GETEVENT_MULTI, _WM_SIZE)
        prof = adapter.probe("SERIAL02")
        assert prof.node == "/dev/input/event5"
        assert prof.abs_x_max == 1080
        assert prof.abs_y_max == 2400

    def test_probe_no_touch_node_raises_probe_error(self):
        adapter = _make_adapter(_GETEVENT_NO_TOUCH, _WM_SIZE)
        with pytest.raises(ProbeError) as exc:
            adapter.probe("NOTOUCH99")
        # 错误信息含序列号
        assert "NOTOUCH99" in str(exc.value)
        assert exc.value.serial == "NOTOUCH99"

    def test_probe_only_x_axis_not_a_candidate(self):
        # 仅上报 X 缺 Y 不构成触摸候选 → 抛 ProbeError
        adapter = _make_adapter(_GETEVENT_ONLY_X, _WM_SIZE)
        with pytest.raises(ProbeError):
            adapter.probe("ONLYX01")

    def test_probe_parses_override_size_when_present(self):
        # 同时存在 Physical 与 Override 时取 Override（最后一个生效）
        wm = "Physical size: 1080x2400\nOverride size: 720x1600\n"
        adapter = _make_adapter(_GETEVENT_SINGLE, wm)
        prof = adapter.probe("SERIAL03")
        assert (prof.screen_w, prof.screen_h) == (720, 1600)


class TestDeviceAdapterToScreenXYExamples:
    def test_center_maps_to_center(self):
        prof = TouchDeviceProfile(
            node="/dev/input/event3",
            abs_x_min=0,
            abs_x_max=4095,
            abs_y_min=0,
            abs_y_max=4095,
            screen_w=1080,
            screen_h=2400,
        )
        sx, sy = _make_adapter().to_screen_xy(prof, 2048, 2048)
        # 2048/4095 * 1079 ≈ 539.7 → 540 ; 2048/4095 * 2399 ≈ 1199.8 → 1200
        assert sx == 540
        assert sy == 1200

    def test_degenerate_range_returns_zero(self):
        # 值域退化(min==max)防除零 → 该维度返回 0
        prof = TouchDeviceProfile(
            node="/dev/input/event3",
            abs_x_min=5,
            abs_x_max=5,
            abs_y_min=0,
            abs_y_max=4095,
            screen_w=1080,
            screen_h=2400,
        )
        sx, _ = _make_adapter().to_screen_xy(prof, 5, 100)
        assert sx == 0


# ============================================================================
# FingerprintCollector 环境指纹采集（任务 6.1 / 6.2 / 6.3）
# ============================================================================

from hypothesis import given, settings
from hypothesis import strategies as st

from scripts.team_smoke.record_case import FingerprintCollector


def _make_adb_from_props(props: dict, *, packages: str = "", raise_props=None):
    """构造可注入的 fake AdbRunner：按 (serial, args) 返回预置 getprop / wm size / pm 输出。

    props: {属性名: 返回值}，缺失的属性返回空串（模拟探测失败）。
    packages: pm list packages 的输出。
    raise_props: 一组属性名，读取时抛异常（模拟命令出错）。
    """
    raise_props = raise_props or set()

    def _adb(serial: str, args: list[str], timeout: int = 30) -> str:
        # getprop <prop>
        if len(args) >= 3 and args[0] == "shell" and args[1] == "getprop":
            prop = args[2]
            if prop in raise_props:
                raise RuntimeError(f"adb getprop {prop} failed")
            return props.get(prop, "")
        # wm size
        if args[:3] == ["shell", "wm", "size"]:
            return props.get("__wm_size__", "")
        # pm list packages
        if args[:3] == ["shell", "pm", "list"]:
            return packages
        return ""

    return _adb


class TestFingerprintChipMapping:
    """chip 关键字映射：mt*→MTK / qcom·msm·kona·lahaina→高通 / ums·sp·unisoc→展锐。"""

    @pytest.mark.parametrize(
        "platform,expected",
        [
            ("mt6789", "MTK"),
            ("mt6877", "MTK"),
            ("qcom", "高通"),
            ("msm8998", "高通"),
            ("kona", "高通"),
            ("lahaina", "高通"),
            ("ums9230", "展锐"),
            ("sp9863a", "展锐"),
            ("unisoc", "展锐"),
        ],
    )
    def test_board_platform_maps_to_chip(self, platform, expected):
        adb = _make_adb_from_props({"ro.board.platform": platform})
        fp = FingerprintCollector(adb=adb).collect("S1")
        assert fp.chip == expected

    def test_falls_back_to_ro_hardware(self):
        # ro.board.platform 无法判定，ro.hardware 命中 mt*
        adb = _make_adb_from_props(
            {"ro.board.platform": "generic", "ro.hardware": "mt6768"}
        )
        fp = FingerprintCollector(adb=adb).collect("S1")
        assert fp.chip == "MTK"

    def test_unknown_chip_when_no_match(self):
        adb = _make_adb_from_props({"ro.board.platform": "weirdplat"})
        fp = FingerprintCollector(adb=adb).collect("S1")
        assert fp.chip == "unknown"


class TestFingerprintBrandOs:
    """brand_os：属性优先，缺失则包名前缀，再兜底品牌。"""

    def test_tranos_type_priority(self):
        adb = _make_adb_from_props({"ro.tranos.type": "HiOS 14.0"})
        fp = FingerprintCollector(adb=adb).collect("S1")
        assert fp.brand_os == "HIOS"

    def test_os_product_series_priority(self):
        adb = _make_adb_from_props({"ro.os_product.series": "XOS"})
        fp = FingerprintCollector(adb=adb).collect("S1")
        assert fp.brand_os == "XOS"

    def test_package_prefix_fallback_hios(self):
        # 无 OS 属性，靠 launcher 包名判定
        adb = _make_adb_from_props(
            {}, packages="package:com.transsion.hios.launcher\npackage:com.android.settings"
        )
        fp = FingerprintCollector(adb=adb).collect("S1")
        assert fp.brand_os == "HIOS"

    def test_package_prefix_fallback_xos(self):
        adb = _make_adb_from_props(
            {}, packages="package:com.transsion.xos.launcher"
        )
        fp = FingerprintCollector(adb=adb).collect("S1")
        assert fp.brand_os == "XOS"

    def test_brand_fallback_tecno_is_hios(self):
        # TECNO 出 HiOS
        adb = _make_adb_from_props({"ro.product.brand": "TECNO"})
        fp = FingerprintCollector(adb=adb).collect("S1")
        assert fp.brand_os == "HIOS"

    def test_brand_fallback_infinix_is_xos(self):
        # Infinix 出 XOS
        adb = _make_adb_from_props({"ro.product.brand": "Infinix"})
        fp = FingerprintCollector(adb=adb).collect("S1")
        assert fp.brand_os == "XOS"

    def test_unknown_when_nothing_detectable(self):
        adb = _make_adb_from_props({})
        fp = FingerprintCollector(adb=adb).collect("S1")
        assert fp.brand_os == "unknown"


class TestFingerprintPerFieldDegrade:
    """单字段失败置 unknown，其余字段照常保留（R5.6 逐字段独立降级）。"""

    def test_resolution_success_others_degrade(self):
        adb = _make_adb_from_props({"__wm_size__": "Physical size: 1080x2400"})
        fp = FingerprintCollector(adb=adb).collect("DEV9")
        assert fp.resolution == "1080x2400"
        # 其余字段探测不到 → unknown，但 serial 用入参
        assert fp.brand_os == "unknown"
        assert fp.brand == "unknown"
        assert fp.chip == "unknown"
        assert fp.serial == "DEV9"

    def test_brand_success_others_degrade(self):
        adb = _make_adb_from_props({"ro.product.brand": "TECNO"})
        fp = FingerprintCollector(adb=adb).collect("S2")
        assert fp.brand == "TECNO"
        assert fp.resolution == "unknown"
        assert fp.chip == "unknown"

    def test_command_error_does_not_break_collection(self):
        # ro.board.platform 命令抛异常，但 brand 仍可采集（逐字段独立）
        adb = _make_adb_from_props(
            {"ro.product.brand": "Infinix", "ro.hardware": "mt6768"},
            raise_props={"ro.board.platform"},
        )
        fp = FingerprintCollector(adb=adb).collect("S3")
        assert fp.brand == "Infinix"
        # ro.board.platform 抛错，回退 ro.hardware=mt6768 → MTK
        assert fp.chip == "MTK"

    def test_brand_manufacturer_fallback(self):
        adb = _make_adb_from_props({"ro.product.manufacturer": "TRANSSION"})
        fp = FingerprintCollector(adb=adb).collect("S4")
        assert fp.brand == "TRANSSION"


# === Property 8: 指纹缺失逐字段降级 ===

# Feature: device-record-case-generation, Property 8: For any getprop 探测结果
# （任意字段子集为空），FingerprintCollector.collect 应将探测失败的字段置为 unknown、
# 保留成功字段的值，且不抛异常（不中断录制）。
# Validates: Requirements 5.6

# 各字段对应的「成功取值 → 期望指纹值」候选，供生成器随机选取「成功/缺失」子集。
_FIELD_SAMPLES = {
    "brand_os": [
        ({"ro.tranos.type": "HiOS"}, "HIOS"),
        ({"ro.os_product.series": "XOS"}, "XOS"),
    ],
    # 用 manufacturer 取值，避免与 brand_os 的 ro.product.brand 兜底耦合，
    # 使各字段在本属性测试中相互独立（专注「逐字段降级」不变量）。
    "brand": [
        ({"ro.product.manufacturer": "TRANSSION"}, "TRANSSION"),
        ({"ro.product.manufacturer": "ABC"}, "ABC"),
    ],
    "chip": [
        ({"ro.board.platform": "mt6789"}, "MTK"),
        ({"ro.board.platform": "kona"}, "高通"),
        ({"ro.board.platform": "ums9230"}, "展锐"),
    ],
    "resolution": [
        ({"__wm_size__": "Physical size: 1080x2400"}, "1080x2400"),
        ({"__wm_size__": "Physical size: 720x1600"}, "720x1600"),
    ],
}


@settings(max_examples=100)
@given(
    present=st.dictionaries(
        keys=st.sampled_from(sorted(_FIELD_SAMPLES.keys())),
        values=st.integers(min_value=0, max_value=10),
        max_size=4,
    ),
    serial=st.one_of(st.just(""), st.text(min_size=1, max_size=12)),
)
def test_property8_per_field_degrade(present, serial):
    """任意「成功字段子集」下：成功字段保留期望值、缺失字段置 unknown、不抛异常。"""
    props: dict = {}
    expected: dict = {"brand_os": "unknown", "brand": "unknown", "chip": "unknown", "resolution": "unknown"}
    for field_name, idx in present.items():
        samples = _FIELD_SAMPLES[field_name]
        sample_props, sample_val = samples[idx % len(samples)]
        props.update(sample_props)
        expected[field_name] = sample_val

    adb = _make_adb_from_props(props)
    # 不应抛异常
    fp = FingerprintCollector(adb=adb).collect(serial)

    assert fp.brand_os == expected["brand_os"]
    assert fp.brand == expected["brand"]
    assert fp.chip == expected["chip"]
    assert fp.resolution == expected["resolution"]
    # serial：入参非空则取入参，否则 unknown
    assert fp.serial == (serial if serial else "unknown")


# ============================================================================
# UIResolver 控件反推（任务 5.1 / 5.2 / 5.3）
# ============================================================================

from unittest import mock

from scripts.team_smoke.record_case import UIResolver


def _node(bounds, text="", desc=""):
    """构造 dump_ui.parse_nodes 风格的控件 dict（字段名对齐 dump_ui）。"""
    x1, y1, x2, y2 = bounds
    return {
        "text": text,
        "desc": desc,
        "cls": "View",
        "clickable": True,
        "bounds": (x1, y1, x2, y2),
        "center": ((x1 + x2) // 2, (y1 + y2) // 2),
    }


def _resolver_with_nodes(nodes, serial="S1"):
    """构造注入桩 dump_xml / parse_nodes 的 UIResolver（不触真机、不自实现解析）。"""
    return UIResolver(
        serial=serial,
        dump_xml=lambda s: "<xml/>",
        parse_nodes=lambda xml: nodes,
    )


# === 5.3 单测：UIResolver 确实复用 dump_ui.parse_nodes（R4.4）===


class TestUIResolverReusesDumpUi:
    def test_calls_existing_parse_nodes_not_self_implemented(self):
        # mock dump_ui.parse_nodes / dump_xml，断言 resolve 确实调用既有解析（R4.4）
        from scripts.team_smoke import dump_ui

        op = Operation(op_type=OpType.TAP, x=50, y=50)
        with mock.patch.object(dump_ui, "dump_xml", return_value="<xml/>") as m_dump, mock.patch.object(
            dump_ui, "parse_nodes", return_value=[_node((0, 0, 100, 100), text="设置")]
        ) as m_parse:
            # 默认构造（不注入）应回落到 dump_ui 既有函数
            UIResolver(serial="SER42").resolve(op)
            m_dump.assert_called_once_with("SER42")
            m_parse.assert_called_once_with("<xml/>")
        assert op.label == "设置"
        assert op.label_source == "text"

    def test_multi_hit_picks_smallest_area_leaf(self):
        # 命中多个控件时取面积最小的叶子控件
        nodes = [
            _node((0, 0, 200, 200), text="外层容器"),  # 面积 40000
            _node((40, 40, 90, 90), text="按钮"),  # 面积 2500（最小）
            _node((0, 0, 100, 100), text="中层"),  # 面积 10000
        ]
        op = Operation(op_type=OpType.TAP, x=60, y=60)
        _resolver_with_nodes(nodes).resolve(op)
        assert op.label == "按钮"
        assert op.label_source == "text"
        assert op.bounds == (40, 40, 90, 90)

    def test_text_priority_over_desc(self):
        op = Operation(op_type=OpType.TAP, x=10, y=10)
        _resolver_with_nodes([_node((0, 0, 50, 50), text="文本", desc="描述")]).resolve(op)
        assert op.label == "文本"
        assert op.label_source == "text"

    def test_content_desc_when_text_empty(self):
        op = Operation(op_type=OpType.TAP, x=10, y=10)
        _resolver_with_nodes([_node((0, 0, 50, 50), text="  ", desc="返回")]).resolve(op)
        assert op.label == "返回"
        assert op.label_source == "content-desc"

    def test_no_label_when_both_empty(self):
        # 命中控件但 text/desc 都空 → none，保留原始坐标
        op = Operation(op_type=OpType.TAP, x=10, y=10)
        _resolver_with_nodes([_node((0, 0, 50, 50), text="", desc="")]).resolve(op)
        assert op.label is None
        assert op.label_source == "none"

    def test_no_hit_keeps_original_coords_none(self):
        # 坐标不落任何控件 → none，保留原始坐标（供坐标降级）
        op = Operation(op_type=OpType.TAP, x=500, y=500)
        _resolver_with_nodes([_node((0, 0, 50, 50), text="设置")]).resolve(op)
        assert op.label is None
        assert op.label_source == "none"
        assert op.x == 500 and op.y == 500

    def test_dump_failure_degrades_to_none(self):
        # uiautomator dump 失败/超时 → 吞异常降级，不让整次录制失败
        def boom(_s):
            raise TimeoutError("uiautomator dump timeout")

        op = Operation(op_type=OpType.TAP, x=10, y=10)
        resolver = UIResolver(serial="S1", dump_xml=boom, parse_nodes=lambda xml: [])
        resolver.resolve(op)  # 不应抛出
        assert op.label is None
        assert op.label_source == "none"


# === 5.4 单测：UIResolver pre-op 快照协议（修复批量 resolve 拿到桌面快照的架构 bug）===
#
# 真机录制场景下，design.md §3 明确要求 dump 在「每个操作抬手后」触发——也就是
# 录制期间逐操作 dump，绝不能在录制结束后批量 resolve。原实现的 record_one_device
# 在 recorder 返回后 for op in seq.operations: resolver.resolve(op)，由于 resolve
# 内部调用 dump_xml(serial)，此时设备已回桌面，所有操作都被错配为桌面图标
# （真实事故：图标风格设置录制 43 个步骤全被命中为 Chrome/Play Store/Folder 等）。
#
# 修复后协议：
#   - capture.start 后 resolver.refresh(serial) 预热 → 缓存 op_0 的 pre-op 快照；
#   - 每条新 op_i：先 resolver.resolve(op_i)（用当前缓存=pre-op_i 快照）→
#     再 resolver.refresh(serial)（缓存为 op_{i+1} 的 pre-op 快照）。
#
# 本测试用 3 个合成快照 [ui_0, ui_1, ui_2] 各自在同一坐标 (100, 200) 含不同标签
# {L0, L1, L2} 验证：op_i 解析得到的 label 必须来自 ui_i（pre-op_i），不能全
# 退化为最后一帧 ui_2 的 L2（即原 batch resolve bug 的表现）。


class TestUIResolverPreOpSnapshotProtocol:
    """验证 UIResolver 的 pre-op 快照协议：每个 op 解析的标签来自其 pre-op 快照。"""

    def _make_snapshot_resolver(self, snapshots):
        """构造按 dump 调用次数顺序产出 snapshots[i] 的 UIResolver。

        snapshots[i] 是一份控件 dict 列表（_node 风格），每次 dump_xml/parse_nodes
        被成对调用一次后游标 +1，模拟真机 UI 在每次 refresh 时已切换到新页面。
        """
        idx = {"n": 0}

        def fake_dump_xml(_serial):
            i = idx["n"]
            return f"snapshot_{i}"

        def fake_parse_nodes(_xml):
            i = idx["n"]
            idx["n"] += 1
            return list(snapshots[i]) if i < len(snapshots) else []

        return UIResolver(serial="S1", dump_xml=fake_dump_xml, parse_nodes=fake_parse_nodes)

    def test_each_op_label_comes_from_its_pre_op_snapshot(self):
        # ui_i 在同一坐标 (100, 200) 命中标签 "L<i>"——若实现错把所有操作都对齐
        # 到最后一帧 ui_2 (L2)，三条 op 的 label 会全是 "L2"（原 bug 表现）。
        snapshots = [
            [_node((50, 150, 150, 250), text="L0")],
            [_node((50, 150, 150, 250), text="L1")],
            [_node((50, 150, 150, 250), text="L2")],
        ]
        resolver = self._make_snapshot_resolver(snapshots)

        ops = [
            Operation(op_type=OpType.TAP, x=100, y=200),
            Operation(op_type=OpType.TAP, x=100, y=200),
            Operation(op_type=OpType.TAP, x=100, y=200),
        ]

        # 模拟 _default_recorder 的 pre-op 快照协议：start 后先 refresh(预热=ui_0)，
        # 然后每条 op 先 resolve(用当前缓存) 再 refresh(为下一条缓存)。
        resolver.refresh("S1")  # 缓存 ui_0 = pre-op_0
        for op in ops:
            resolver.resolve(op)
            resolver.refresh("S1")

        # 关键不变量：op_i 的 label 来自 ui_i（pre-op_i），不是录制结束后 ui_2。
        assert ops[0].label == "L0"
        assert ops[1].label == "L1"
        assert ops[2].label == "L2"
        # 每个 op 的 label_source 都应是 "text"（命中真实控件）
        assert all(op.label_source == "text" for op in ops)

    def test_batch_resolve_after_recording_would_collapse_to_last_snapshot(self):
        # 反向回归：如果不先 refresh、而是录制结束后批量 resolve，由于 resolve
        # 内部 fallback 会调用 dump_xml + parse_nodes，且每次 dump_xml 拿到「当前
        # 状态」（这里模拟为 ui_2 已经停留），所有操作都会错配为同一标签——这正
        # 是修复前 record_one_device 的 batch 循环的 bug 表现。本测试用一个
        # 「永远返回 ui_2」的 fake 验证：不走 refresh 协议时三条 op 标签全相同。
        ui_final = [_node((50, 150, 150, 250), text="桌面图标")]
        resolver = UIResolver(
            serial="S1",
            dump_xml=lambda _s: "<xml/>",
            parse_nodes=lambda _xml: list(ui_final),
        )
        ops = [Operation(op_type=OpType.TAP, x=100, y=200) for _ in range(3)]
        for op in ops:
            resolver.resolve(op)  # 没 refresh → 走 dump_xml fallback → 同一帧

        # 三条操作全被错配为同一桌面控件——证明该测试的反向场景能区分两种行为。
        assert all(op.label == "桌面图标" for op in ops)

    def test_refresh_failure_falls_back_without_raising(self):
        # refresh 时 dump 失败 → cached_nodes 置 None 但不抛；下一次 resolve 走
        # 一次性兜底 dump，仍失败则 label_source="none" 降级，不让整次录制失败（R2.6）。
        def boom_dump(_s):
            raise TimeoutError("dump timeout")

        resolver = UIResolver(serial="S1", dump_xml=boom_dump, parse_nodes=lambda _x: [])
        resolver.refresh("S1")  # 不应抛
        assert resolver.cached_nodes is None

        op = Operation(op_type=OpType.TAP, x=10, y=10)
        resolver.resolve(op)  # 仍不抛；走兜底 dump 仍失败 → none 降级
        assert op.label is None
        assert op.label_source == "none"

    def test_refresh_then_resolve_does_not_call_dump_xml_in_resolve(self):
        # 调用 refresh 后 cached_nodes 已就位，resolve 必须直接用缓存命中，**不再**
        # 在 resolve 内调用 dump_xml——避免架构 bug 重新引入。
        dump_calls = {"n": 0}

        def counting_dump(_s):
            dump_calls["n"] += 1
            return "<xml/>"

        nodes = [_node((50, 150, 150, 250), text="缓存命中")]
        resolver = UIResolver(
            serial="S1",
            dump_xml=counting_dump,
            parse_nodes=lambda _x: list(nodes),
        )

        resolver.refresh("S1")  # dump_calls = 1
        op = Operation(op_type=OpType.TAP, x=100, y=200)
        resolver.resolve(op)  # 应走缓存路径，不再 dump

        assert dump_calls["n"] == 1, "resolve 在 cached_nodes 已就位时不应再 dump_xml"
        assert op.label == "缓存命中"
        assert op.label_source == "text"


# === 5.2 PBT: 命中控件与标签优先级（Property 4）===

# Feature: device-record-case-generation, Property 4: 命中控件与标签优先级
# —— 坐标落在某控件内 → 标签来自命中控件且 text 优先 / content-desc 次之；
#    不落任何控件 → label_source=none 且保留原始坐标。
# Validates: Requirements 2.2, 2.3, 2.4, 2.5


@st.composite
def _node_and_point(draw):
    """合成随机控件树 + 一个操作坐标。

    控件 bounds 在 0..1000 网格内随机生成（保证 x1<x2, y1<y2）；
    text/desc 随机为非空字符串或空串；坐标随机落在画布内。
    """
    n = draw(st.integers(min_value=0, max_value=6))
    nodes = []
    for _ in range(n):
        x1 = draw(st.integers(min_value=0, max_value=900))
        y1 = draw(st.integers(min_value=0, max_value=900))
        w = draw(st.integers(min_value=1, max_value=100))
        h = draw(st.integers(min_value=1, max_value=100))
        # 非空文本用受限字符集（去掉首尾空白后非空）
        text = draw(st.one_of(st.just(""), st.text(alphabet="abc中设置", min_size=1, max_size=5)))
        desc = draw(st.one_of(st.just(""), st.text(alphabet="xyz返回", min_size=1, max_size=5)))
        nodes.append(_node((x1, y1, x1 + w, y1 + h), text=text.strip(), desc=desc.strip()))
    px = draw(st.integers(min_value=0, max_value=1000))
    py = draw(st.integers(min_value=0, max_value=1000))
    return nodes, px, py


class TestUIResolverProperty4:
    @settings(max_examples=100)
    @given(_node_and_point())
    def test_hit_label_priority_and_miss_keeps_coords(self, data):
        nodes, px, py = data
        op = Operation(op_type=OpType.TAP, x=px, y=py)
        _resolver_with_nodes(nodes).resolve(op)

        # 复算命中集（与实现一致：闭区间覆盖、bounds 合法）
        def covers(b):
            x1, y1, x2, y2 = b
            return x1 <= px <= x2 and y1 <= py <= y2

        hits = [nd for nd in nodes if covers(nd["bounds"])]

        if not hits:
            # 不落任何控件 → none，保留原始坐标
            assert op.label is None
            assert op.label_source == "none"
            assert op.x == px and op.y == py
            return

        # 命中：应选面积最小叶子
        chosen = min(hits, key=lambda nd: (nd["bounds"][2] - nd["bounds"][0]) * (nd["bounds"][3] - nd["bounds"][1]))
        text = chosen["text"].strip()
        desc = chosen["desc"].strip()
        # op.bounds 必来自某个命中控件
        assert op.bounds in [tuple(nd["bounds"]) for nd in hits]

        if text:
            assert op.label_source == "text"
            assert op.label == text
        elif desc:
            assert op.label_source == "content-desc"
            assert op.label == desc
        else:
            # 命中控件但文字全空 → none（但仍可能回填 bounds）
            assert op.label_source == "none"
            assert op.label is None


# ============================================================================
# Event_Capture 事件流解析（任务 3.1 / PBT 3.3 / 3.4 / 3.5）
# ============================================================================

from scripts.team_smoke.record_case import (
    EventCapture,
    LONGPRESS_MS,
    TAP_SLOP,
    swipe_direction,
)

# 合成事件流统一用「单位映射」profile：abs 值域 == 屏幕尺寸 - 1，使原始坐标 raw
# 与屏幕坐标 1:1 对齐（端点对齐特性已在 Property 7 单独覆盖），便于本组测试
# 直接以期望屏幕坐标合成事件、断言抬手坐标。
_UNIT_PROFILE = TouchDeviceProfile(
    node="/dev/input/event3",
    abs_x_min=0,
    abs_x_max=1079,
    abs_y_min=0,
    abs_y_max=2399,
    screen_w=1080,
    screen_h=2400,
)


def _ev(ts: float, ev_type: str, code: str, value: str) -> str:
    """合成一行 getevent -lt 文本。"""
    return f"[{ts:>14.6f}] {ev_type:<10} {code:<22} {value}"


def _frame(ts: float, x: int, y: int) -> list[str]:
    """一帧：上报 X/Y + SYN_REPORT。坐标按 hex 编码（getevent 原始值）。"""
    return [
        _ev(ts, "EV_ABS", "ABS_MT_POSITION_X", f"{x:08x}"),
        _ev(ts, "EV_ABS", "ABS_MT_POSITION_Y", f"{y:08x}"),
        _ev(ts, "EV_SYN", "SYN_REPORT", "00000000"),
    ]


def _gesture(
    down_ts: float,
    frames: list[tuple[float, int, int]],
    up_ts: float,
    *,
    use_tracking_up: bool = False,
) -> list[str]:
    """合成一个完整手势事件流：BTN_TOUCH DOWN → 若干帧 → 抬手。"""
    lines = [_ev(down_ts, "EV_KEY", "BTN_TOUCH", "DOWN")]
    for ts, x, y in frames:
        lines.extend(_frame(ts, x, y))
    if use_tracking_up:
        lines.append(_ev(up_ts, "EV_ABS", "ABS_MT_TRACKING_ID", "ffffffff"))
    else:
        lines.append(_ev(up_ts, "EV_KEY", "BTN_TOUCH", "UP"))
    return lines


def _capture() -> EventCapture:
    return EventCapture(adapter=DeviceAdapter(), profile=_UNIT_PROFILE)


# === 单测：状态机基本行为 ===


class TestEventCaptureExamples:
    def test_single_tap_quick_takes_release_coord(self):
        # 原地、快速 → tap，坐标取抬手帧
        lines = _gesture(0.0, [(0.01, 500, 800), (0.02, 501, 801)], 0.03)
        ops = _capture().parse_stream(lines)
        assert len(ops) == 1
        assert ops[0].op_type is OpType.TAP
        assert (ops[0].x, ops[0].y) == (501, 801)
        assert ops[0].timestamp == 0.0

    def test_longpress_when_duration_exceeds_threshold(self):
        # 原地、时长 >= LONGPRESS_MS → longpress
        dur_s = (LONGPRESS_MS + 100) / 1000.0
        lines = _gesture(1.0, [(1.0, 300, 300), (1.0 + dur_s, 300, 300)], 1.0 + dur_s)
        ops = _capture().parse_stream(lines)
        assert len(ops) == 1
        assert ops[0].op_type is OpType.LONGPRESS
        assert (ops[0].x, ops[0].y) == (300, 300)

    def test_swipe_when_distance_exceeds_slop(self):
        # 大位移 → swipe，含起止点与方向
        lines = _gesture(0.0, [(0.0, 100, 500), (0.1, 900, 500)], 0.1)
        ops = _capture().parse_stream(lines)
        assert len(ops) == 1
        assert ops[0].op_type is OpType.SWIPE
        assert ops[0].start == (100, 500)
        assert ops[0].end == (900, 500)
        assert ops[0].direction is Direction.RIGHT

    def test_tracking_id_ffffffff_ends_gesture(self):
        # 部分设备不发 BTN_TOUCH UP，靠 ABS_MT_TRACKING_ID=ffffffff 结束
        lines = _gesture(0.0, [(0.01, 400, 400)], 0.02, use_tracking_up=True)
        ops = _capture().parse_stream(lines)
        assert len(ops) == 1
        assert ops[0].op_type is OpType.TAP
        assert (ops[0].x, ops[0].y) == (400, 400)

    def test_multiple_gestures_in_sequence(self):
        lines: list[str] = []
        lines += _gesture(0.0, [(0.0, 100, 500), (0.1, 900, 500)], 0.1)  # swipe right
        lines += _gesture(0.2, [(0.21, 540, 1200)], 0.22)  # tap
        ops = _capture().parse_stream(lines)
        assert [o.op_type for o in ops] == [OpType.SWIPE, OpType.TAP]

    def test_profile_required(self):
        with pytest.raises(ValueError):
            EventCapture(adapter=DeviceAdapter()).parse_stream(
                _gesture(0.0, [(0.0, 1, 1)], 0.01)
            )


class TestSwipeDirectionExamples:
    def test_four_directions(self):
        o = (500, 500)
        assert swipe_direction(o, (900, 500)) is Direction.RIGHT
        assert swipe_direction(o, (100, 500)) is Direction.LEFT
        assert swipe_direction(o, (500, 900)) is Direction.DOWN  # y 向下增大
        assert swipe_direction(o, (500, 100)) is Direction.UP


# === 3.3 PBT: tap 解析与抬手坐标（Property 1）===


class TestTapParsingProperty:
    # Feature: device-record-case-generation, Property 1: tap 解析与抬手坐标
    # —— 单指事件流，位移 < TAP_SLOP 且时长 < LONGPRESS_MS → 一条 tap，
    #    坐标 == 抬手帧经 to_screen_xy 换算的屏幕坐标
    # Validates: Requirements 1.2
    @settings(max_examples=100)
    @given(
        x0=st.integers(min_value=0, max_value=1079),
        y0=st.integers(min_value=0, max_value=2399),
        # 抬手帧相对起点的微小位移，保证欧氏距离 < TAP_SLOP
        dx=st.integers(min_value=-6, max_value=6),
        dy=st.integers(min_value=-6, max_value=6),
        down_ts=st.integers(min_value=0, max_value=10_000_000).map(lambda ms: ms / 1000.0),
        # 时长 < LONGPRESS_MS（毫秒），转秒
        dur_ms=st.integers(min_value=0, max_value=LONGPRESS_MS - 1),
    )
    def test_tap_takes_release_screen_coord(self, x0, y0, dx, dy, down_ts, dur_ms):
        x1 = max(0, min(1079, x0 + dx))
        y1 = max(0, min(2399, y0 + dy))
        adapter = DeviceAdapter()
        # 期望抬手坐标（单位映射 profile，raw==screen 但仍走换算路径取值）
        exp_x, exp_y = adapter.to_screen_xy(_UNIT_PROFILE, x1, y1)
        # 仅当确实满足 tap 判定（< slop）时断言（dx/dy 极端组合可能恰好越界）
        dist = ((exp_x - adapter.to_screen_xy(_UNIT_PROFILE, x0, y0)[0]) ** 2
                + (exp_y - adapter.to_screen_xy(_UNIT_PROFILE, x0, y0)[1]) ** 2) ** 0.5
        if dist >= TAP_SLOP:
            return  # 不属于 tap 输入空间，跳过

        up_ts = down_ts + dur_ms / 1000.0
        lines = _gesture(down_ts, [(down_ts, x0, y0), (up_ts, x1, y1)], up_ts)
        ops = EventCapture(adapter=adapter, profile=_UNIT_PROFILE).parse_stream(lines)

        assert len(ops) == 1
        assert ops[0].op_type is OpType.TAP
        assert (ops[0].x, ops[0].y) == (exp_x, exp_y)
        assert ops[0].timestamp == down_ts


# === 3.4 PBT: 滑动方向正确归类（Property 2）===


class TestSwipeDirectionProperty:
    # Feature: device-record-case-generation, Property 2: 滑动方向正确归类
    # —— 位移 > TAP_SLOP 时，方向与位移主轴(|dx| vs |dy|)及正负号一致
    # Validates: Requirements 1.3
    @settings(max_examples=100)
    @given(
        x0=st.integers(min_value=0, max_value=1079),
        y0=st.integers(min_value=0, max_value=2399),
        x1=st.integers(min_value=0, max_value=1079),
        y1=st.integers(min_value=0, max_value=2399),
    )
    def test_direction_matches_dominant_axis_and_sign(self, x0, y0, x1, y1):
        start, end = (x0, y0), (x1, y1)
        dx, dy = x1 - x0, y1 - y0
        dist = (dx * dx + dy * dy) ** 0.5
        if dist < TAP_SLOP:
            return  # 非 swipe 输入空间

        lines = _gesture(0.0, [(0.0, x0, y0), (0.1, x1, y1)], 0.1)
        ops = EventCapture(adapter=DeviceAdapter(), profile=_UNIT_PROFILE).parse_stream(lines)
        assert len(ops) == 1
        assert ops[0].op_type is OpType.SWIPE
        direction = ops[0].direction

        # 期望：主轴 + 正负号（y 向下增大）
        if abs(dx) >= abs(dy):
            expected = Direction.RIGHT if dx >= 0 else Direction.LEFT
        else:
            expected = Direction.DOWN if dy >= 0 else Direction.UP
        assert direction is expected
        assert ops[0].start == start
        assert ops[0].end == end


# === 3.5 PBT: 操作按序且时间戳保序（Property 3）===

# 单个手势规格：(类型标签, 起点, 终点, 帧间时长ms)，由生成器组装多手势序列。
_gesture_spec = st.tuples(
    st.sampled_from(["tap", "swipe"]),
    st.integers(min_value=0, max_value=1079),  # x0
    st.integers(min_value=0, max_value=2399),  # y0
    st.integers(min_value=0, max_value=1079),  # x1
    st.integers(min_value=0, max_value=2399),  # y1
)


class TestOrderAndTimestampProperty:
    # Feature: device-record-case-generation, Property 3: 操作按序且时间戳保序
    # —— 随机手势序列 → 输出顺序与发生顺序一致、每条操作 timestamp 非降
    # Validates: Requirements 1.4
    @settings(max_examples=100)
    @given(specs=st.lists(_gesture_spec, min_size=1, max_size=8))
    def test_operations_preserve_order_and_nondecreasing_timestamp(self, specs):
        lines: list[str] = []
        t_ms = 0  # 整数毫秒计时，转秒后 %.6f 格式化无精度丢失
        expected_down_ts: list[float] = []
        for _label, x0, y0, x1, y1 in specs:
            down = t_ms / 1000.0
            mid = (t_ms + 50) / 1000.0
            up = (t_ms + 100) / 1000.0
            lines += _gesture(down, [(down, x0, y0), (mid, x1, y1)], up)
            expected_down_ts.append(down)
            t_ms += 200  # 下一手势严格晚于上一手势

        ops = EventCapture(adapter=DeviceAdapter(), profile=_UNIT_PROFILE).parse_stream(lines)

        # 每个手势恰好产出一条操作，数量与顺序一致
        assert len(ops) == len(specs)
        # timestamp == 各手势 down_ts，且严格按发生顺序
        assert [o.timestamp for o in ops] == expected_down_ts
        # 时间戳非降
        for a, b in zip(ops, ops[1:]):
            assert b.timestamp >= a.timestamp


# ============================================================================
# Event_Capture 会话生命周期（任务 3.2：start/poll/stop + 连接错误处理）
# ============================================================================

from scripts.team_smoke.record_case import DeviceConnectionError


class _FakeProc:
    """伪采集子进程：用预置事件行列表充当 getevent stdout。

    支持模拟「正常被 stop 终止」与「采集中 adb 断连」两种结束方式：
      - 正常：stdout 行迭代完后阻塞（用 self_exit=False，迭代结束即视为 EOF）；
      - 断连：self_exit=True，迭代完所有行后 poll() 返回非 None（进程已退出）。
    """

    def __init__(self, lines, self_exit=False):
        self.stdout = iter(lines)
        self._self_exit = self_exit
        self._terminated = False

    def terminate(self):
        self._terminated = True

    def poll(self):
        # self_exit=True 模拟 getevent 因断连而自行退出（返回退出码）。
        return 1 if self._self_exit else (0 if self._terminated else None)


def _lifecycle_capture(lines, *, serial="SER01", online=None, self_exit=False):
    """构造注入了 fake 设备列表 + fake 采集进程的 EventCapture。"""
    online = online if online is not None else [serial]
    return EventCapture(
        adapter=DeviceAdapter(),
        profile=_UNIT_PROFILE,
        serial=serial,
        list_devices=lambda: list(online),
        spawn=lambda s: _FakeProc(lines, self_exit=self_exit),
    )


class TestEventCaptureSessionLifecycle:
    def test_start_device_not_found_raises_with_serial(self):
        # R1.6：序列号不在 adb devices 在线列表 → DeviceNotFoundError（含序列号）
        cap = _lifecycle_capture([], serial="GHOST9", online=["OTHER1", "OTHER2"])
        with pytest.raises(DeviceNotFoundError) as exc:
            cap.start()
        assert "GHOST9" in str(exc.value)
        assert exc.value.serial == "GHOST9"

    def test_start_offline_device_treated_as_not_found(self):
        # adb devices 中 state != "device"（如 offline）不算在线 → 仍报 not found
        cap = _lifecycle_capture([], serial="DEV1", online=[])
        with pytest.raises(DeviceNotFoundError):
            cap.start()

    def test_normal_session_records_full_sequence(self):
        # 正常会话：start → poll 增量产出 → stop 返回完整序列、无错误
        g1 = _gesture(0.0, [(0.01, 500, 800), (0.02, 501, 801)], 0.03)  # tap
        g2 = _gesture(1.0, [(1.0, 100, 100), (1.1, 900, 110)], 1.1)  # swipe 右
        cap = _lifecycle_capture(g1 + g2, serial="SER01")
        cap.start()

        polled = list(cap.poll())  # 抽干全部已喂入事件，增量产出
        seq = cap.stop()

        assert seq.error is None
        assert len(seq.operations) == 2
        assert seq.operations[0].op_type is OpType.TAP
        assert seq.operations[1].op_type is OpType.SWIPE
        # poll 已产出的操作即最终序列（按序、不重复）
        assert [o.op_type for o in polled] == [o.op_type for o in seq.operations]

    def test_poll_yields_incrementally_without_duplication(self):
        # 多次 poll 不重复产出同一操作（按已产出计数切片）
        g1 = _gesture(0.0, [(0.01, 500, 800)], 0.02)
        cap = _lifecycle_capture(g1, serial="SER01")
        cap.start()
        import time

        time.sleep(0.05)  # 让采集线程把行喂入队列
        first = list(cap.poll())
        second = list(cap.poll())
        assert len(first) == 1
        assert second == []  # 无新操作，不重复
        cap.stop()

    def test_disconnect_returns_recorded_sequence_plus_error(self):
        # R1.7：采集中 adb 断连 → 停止采集并返回已录序列 + 连接中断错误（不丢数据）
        g1 = _gesture(0.0, [(0.01, 500, 800), (0.02, 501, 801)], 0.03)  # 断连前已录 1 个 tap
        cap = _lifecycle_capture(g1, serial="SER01", self_exit=True)
        cap.start()
        import time

        time.sleep(0.05)
        list(cap.poll())  # poll 检测到流结束 → 记录断连错误
        seq = cap.stop()

        # 已记录的操作不丢失
        assert len(seq.operations) == 1
        assert seq.operations[0].op_type is OpType.TAP
        # 附带连接中断错误，且含序列号
        assert isinstance(seq.error, DeviceConnectionError)
        assert "SER01" in str(seq.error)

    def test_disconnect_detected_on_stop_even_without_poll(self):
        # 即便未显式 poll，stop 时检测到进程已自行退出也判定为断连（R1.7）
        g1 = _gesture(0.0, [(0.01, 300, 300)], 0.02)
        cap = _lifecycle_capture(g1, serial="SER01", self_exit=True)
        cap.start()
        import time

        time.sleep(0.05)
        seq = cap.stop()
        assert len(seq.operations) == 1
        assert isinstance(seq.error, DeviceConnectionError)

    def test_user_stop_does_not_flag_disconnect_on_stop(self):
        # 修复：用户 Ctrl+C 结束时，控制台信号顺带杀掉 getevent 子进程（poll()!=None），
        # 不应被误判为 adb 断连。request_stop() 标记用户主动结束 → stop().error 为 None。
        g1 = _gesture(0.0, [(0.01, 500, 800), (0.02, 501, 801)], 0.03)
        cap = _lifecycle_capture(g1, serial="SER01", self_exit=True)
        cap.start()
        import time

        time.sleep(0.05)
        cap.request_stop()  # 模拟 Ctrl+C 处理器标记用户主动结束
        seq = cap.stop()
        # 已录数据保留，但不再误报断连
        assert len(seq.operations) == 1
        assert seq.error is None

    def test_user_stop_does_not_flag_disconnect_on_poll(self):
        # request_stop() 后，poll() 检测到流结束 + 进程退出也不记断连错误。
        g1 = _gesture(0.0, [(0.01, 500, 800), (0.02, 501, 801)], 0.03)
        cap = _lifecycle_capture(g1, serial="SER01", self_exit=True)
        cap.start()
        import time

        time.sleep(0.05)
        cap.request_stop()
        list(cap.poll())
        seq = cap.stop()
        assert seq.error is None

    def test_genuine_disconnect_still_flagged_when_no_user_stop(self):
        # 反向保证：未调用 request_stop（非用户结束）时，真断连仍被正确标记（R1.7 不回退）。
        g1 = _gesture(0.0, [(0.01, 300, 300)], 0.02)
        cap = _lifecycle_capture(g1, serial="SER02", self_exit=True)
        cap.start()
        import time

        time.sleep(0.05)
        list(cap.poll())
        seq = cap.stop()
        assert isinstance(seq.error, DeviceConnectionError)
        assert "SER02" in str(seq.error)


# ============================================================================
# YAML_Generator: 单操作 → step action 映射（任务 7.1）
# _Requirements: 3.1, 3.2, 3.3, 3.4, 3.8_
# ============================================================================

from scripts.team_smoke.record_case import (
    ADB_PASSTHROUGH_CMDS,
    PENDING_REVIEW,
    STEP_TIMEOUT_ADB,
    STEP_TIMEOUT_GESTURE,
    YamlGenerator,
)


def _seq(*ops: Operation) -> OperationSequence:
    return OperationSequence(operations=list(ops))


def _gen() -> YamlGenerator:
    return YamlGenerator()


class TestStepsFromSequenceTap:
    def test_tap_with_label_maps_to_click_label(self):
        # R3.1：有标签 tap → 点击"<label>"
        op = Operation(op_type=OpType.TAP, x=10, y=20, label="设置", label_source="text")
        steps = _gen().steps_from_sequence(_seq(op))
        assert len(steps) == 1
        step = steps[0]
        assert step["action"] == '点击"设置"'
        assert step["timeout"] == STEP_TIMEOUT_GESTURE
        # R3.4：每个 step 带 pending_review 占位断言
        assert step["status"] == PENDING_REVIEW
        assert step["assertion"]  # 非空占位

    def test_tap_with_content_desc_label(self):
        # content-desc 也是有效标签来源
        op = Operation(op_type=OpType.TAP, x=10, y=20, label="返回", label_source="content-desc")
        step = _gen().steps_from_sequence(_seq(op))[0]
        assert step["action"] == '点击"返回"'

    def test_tap_without_label_falls_back_to_coords_pending_review(self):
        # R3.8：无标签 tap → 坐标降级 action + pending_review
        op = Operation(op_type=OpType.TAP, x=360, y=720, label=None, label_source="none")
        step = _gen().steps_from_sequence(_seq(op))[0]
        assert step["action"] == "点击屏幕坐标(360,720)"
        assert step["status"] == PENDING_REVIEW


class TestStepsFromSequenceSwipe:
    @pytest.mark.parametrize(
        "direction,expected",
        [
            (Direction.UP, "向上滑动"),
            (Direction.DOWN, "向下滑动"),
            (Direction.LEFT, "向左滑动"),
            (Direction.RIGHT, "向右滑动"),
        ],
    )
    def test_swipe_four_directions(self, direction, expected):
        # R3.2：滑动 → 向{上/下/左/右}滑动（取 Direction 中文值）
        op = Operation(
            op_type=OpType.SWIPE,
            start=(100, 100),
            end=(100, 800),
            direction=direction,
        )
        step = _gen().steps_from_sequence(_seq(op))[0]
        assert step["action"] == expected
        assert step["status"] == PENDING_REVIEW


class TestStepsFromSequenceLongpress:
    def test_longpress_with_label(self):
        op = Operation(op_type=OpType.LONGPRESS, x=5, y=5, label="文件夹", label_source="text")
        step = _gen().steps_from_sequence(_seq(op))[0]
        assert step["action"] == '长按"文件夹"'

    def test_longpress_without_label_coord_fallback_pending_review(self):
        # R3.8：无标签长按 → 坐标降级 + pending_review
        op = Operation(op_type=OpType.LONGPRESS, x=400, y=300, label=None, label_source="none")
        step = _gen().steps_from_sequence(_seq(op))[0]
        assert step["action"] == "长按屏幕坐标(400,300)"
        assert step["status"] == PENDING_REVIEW


class TestStepsFromSequenceAdb:
    @pytest.mark.parametrize("cmd", sorted(ADB_PASSTHROUGH_CMDS))
    def test_adb_passthrough_actions(self, cmd):
        # R3.3：物理操作 → @adb: 直通指令 passthrough（原样保留，落盘阶段双引号包裹）
        op = Operation(op_type=OpType.ADB, adb_cmd=cmd)
        step = _gen().steps_from_sequence(_seq(op))[0]
        assert step["action"] == cmd
        assert step["timeout"] == STEP_TIMEOUT_ADB
        assert step["status"] == PENDING_REVIEW

    def test_illegal_adb_cmd_raises(self):
        # 非法 @adb 指令应报错，避免生成 runner 不识别的步骤
        op = Operation(op_type=OpType.ADB, adb_cmd="@adb:unknown")
        with pytest.raises(ValueError):
            _gen().steps_from_sequence(_seq(op))


class TestStepsFromSequenceMixed:
    def test_order_preserved_and_each_step_pending_review(self):
        # 混合序列：顺序保持，每步均带 pending_review 占位断言（R3.4）
        ops = [
            Operation(op_type=OpType.ADB, adb_cmd="@adb:edit_mode"),
            Operation(op_type=OpType.TAP, x=1, y=2, label="图标风格", label_source="text"),
            Operation(op_type=OpType.SWIPE, start=(0, 0), end=(0, 500), direction=Direction.DOWN),
            Operation(op_type=OpType.TAP, x=9, y=9, label=None, label_source="none"),
        ]
        steps = _gen().steps_from_sequence(_seq(*ops))
        actions = [s["action"] for s in steps]
        assert actions == [
            "@adb:edit_mode",
            '点击"图标风格"',
            "向下滑动",
            "点击屏幕坐标(9,9)",
        ]
        assert all(s["status"] == PENDING_REVIEW for s in steps)
        assert all(s["assertion"] for s in steps)

    def test_empty_sequence_yields_no_steps(self):
        assert _gen().steps_from_sequence(_seq()) == []


# ============================================================================
# YAML_Generator: build_case 必填字段填充与 device 判定（任务 7.2）
# _Requirements: 3.5, 3.6, 3.7, 3.9, 7.3, 7.4, 7.5_
# ============================================================================

import random as _random
from datetime import datetime as _datetime

from scripts.team_smoke.record_case import (
    CASE_ID_RE,
    DEFAULT_TEARDOWN_ADB,
    MODULE_OWNERSHIP,
    ModuleOwnership,
    PlatformBranch,
    detect_device,
    lookup_module_ownership,
    priority_to_level,
)


def _branch(label="HIOS", *, chip="any", steps=None) -> PlatformBranch:
    """构造一个含有效 step dict 的平台分支（默认 1 步点击）。"""
    if steps is None:
        steps = [
            {
                "action": '点击"图标风格"',
                "assertion": "页面顶部显示标题\"图标风格\"（待研发确认）",
                "timeout": 90,
                "status": "pending_review",
            }
        ]
    return PlatformBranch(label=label, match={"brand_os": label, "chip": chip}, steps=steps)


def _fixed_id_args():
    """固定 now + rng，使 id 可复现，便于断言。"""
    return {"now": _datetime(2026, 1, 15), "rng": _random.Random(42)}


class TestBuildCaseRequiredFields:
    def test_all_required_fields_present_and_not_placeholder(self):
        # R3.5/3.9：必填字段齐全且非「待填写」
        case = _gen().build_case(
            branches=[_branch("HIOS")],
            default_label="HIOS",
            fp_list=[],
            module="app-launcher",
            **_fixed_id_args(),
        )
        for key in (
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
        ):
            assert key in case, f"缺少必填字段 {key}"

        assert case["module"] == "app-launcher"
        # 责任田 / 部门按明细表回填，绝不留「待填写」
        assert case["responsibility_field"] == "桌面"
        assert case["dept_l3"] == "桌面开发部"
        assert case["dept_l2"] == "系统应用开发部"
        for key in ("module", "responsibility_field", "dept_l3", "dept_l2"):
            assert case[key] != "待填写"

        # tags ≥ 1
        assert isinstance(case["tags"], list) and len(case["tags"]) >= 1
        # steps ≥ 1
        assert isinstance(case["steps"], list) and len(case["steps"]) >= 1

    def test_name_defaults_from_module_when_absent(self):
        case = _gen().build_case(
            branches=[_branch()], default_label="HIOS", fp_list=[], module="app-launcher",
            **_fixed_id_args(),
        )
        assert case["name"] == "app-launcher 录制冒烟用例"

    def test_explicit_name_and_tags_used(self):
        case = _gen().build_case(
            branches=[_branch()],
            default_label="HIOS",
            fp_list=[],
            module="app-launcher",
            name="图标风格设置（跨平台）",
            tags=["图标风格", "跨平台录制"],
            **_fixed_id_args(),
        )
        assert case["name"] == "图标风格设置（跨平台）"
        assert case["tags"] == ["图标风格", "跨平台录制"]


class TestBuildCaseSmokeFlags:
    def test_smoke_flags_and_status(self):
        # R3.7：smoke_eligible=true、smoke_approved=false、status=pending_review
        case = _gen().build_case(
            branches=[_branch()], default_label="HIOS", fp_list=[], module="app-launcher",
            **_fixed_id_args(),
        )
        assert case["smoke_eligible"] is True
        assert case["smoke_approved"] is False
        assert case["status"] == "pending_review"


class TestBuildCaseTeardownDefault:
    def test_teardown_defaults_to_adb_home(self):
        # project-rules §6：case 级 teardown 默认补 @adb:home
        case = _gen().build_case(
            branches=[_branch()], default_label="HIOS", fp_list=[], module="app-launcher",
            **_fixed_id_args(),
        )
        assert case["teardown"]
        assert case["teardown"][0]["action"] == DEFAULT_TEARDOWN_ADB
        assert DEFAULT_TEARDOWN_ADB == "@adb:home"


class TestBuildCaseIdRegexAndDedup:
    def test_id_matches_regex(self):
        case = _gen().build_case(
            branches=[_branch()], default_label="HIOS", fp_list=[], module="app-launcher",
            **_fixed_id_args(),
        )
        assert CASE_ID_RE.match(case["id"]), case["id"]

    def test_id_contains_current_year_month(self):
        case = _gen().build_case(
            branches=[_branch()], default_label="HIOS", fp_list=[], module="app-launcher",
            now=_datetime(2026, 3, 1), rng=_random.Random(1),
        )
        assert case["id"].startswith("SF-202603-")

    def test_id_dedup_within_same_file(self):
        # R3.5：同文件去重——已存在的 id 不会被重复产出
        gen = _gen()
        existing: set[str] = set()
        ids = []
        for _ in range(20):
            case = gen.build_case(
                branches=[_branch()],
                default_label="HIOS",
                fp_list=[],
                module="app-launcher",
                existing_ids=existing,
                now=_datetime(2026, 1, 1),
                rng=_random.Random(7),  # 同种子也不应产生重复（去重逻辑兜底）
            )
            ids.append(case["id"])
        assert len(ids) == len(set(ids)), "build_case 产出的 id 在同文件内重复"

    def test_id_dedup_appends_suffix_on_collision(self):
        # 预置一个会碰撞的 id，验证序号后缀递增
        gen = _gen()
        rng = _random.Random(99)
        # 先生成一个 id 占位
        first = gen._generate_id(set(), now=_datetime(2026, 1, 1), rng=_random.Random(99))
        existing = {first}
        second = gen._generate_id(existing, now=_datetime(2026, 1, 1), rng=_random.Random(99))
        assert first != second
        assert CASE_ID_RE.match(second)


class TestBuildCaseLevelPriorityMapping:
    @pytest.mark.parametrize(
        "priority,expected_level",
        [("P0", "L1"), ("P1", "L1"), ("P2", "L2")],
    )
    def test_level_follows_priority(self, priority, expected_level):
        case = _gen().build_case(
            branches=[_branch()],
            default_label="HIOS",
            fp_list=[],
            module="app-launcher",
            priority=priority,
            **_fixed_id_args(),
        )
        assert case["priority"] == priority
        assert case["level"] == expected_level

    def test_default_level_is_l2_when_priority_absent(self):
        case = _gen().build_case(
            branches=[_branch()], default_label="HIOS", fp_list=[], module="app-launcher",
            **_fixed_id_args(),
        )
        assert case["level"] == "L2"
        assert case["priority"] == "P2"

    def test_priority_to_level_helper(self):
        assert priority_to_level("P0") == "L1"
        assert priority_to_level("P1") == "L1"
        assert priority_to_level("P2") == "L2"
        assert priority_to_level(None) == "L2"
        assert priority_to_level("unknown") == "L2"


class TestBuildCaseDeviceDetection:
    def test_device_any_for_plain_case(self):
        # 普通桌面用例无真机依赖关键词 → any
        case = _gen().build_case(
            branches=[_branch()], default_label="HIOS", fp_list=[], module="app-launcher",
            name="图标风格设置", **_fixed_id_args(),
        )
        assert case["device"] == "any"

    def test_device_real_device_only_when_name_hits_keyword(self):
        # name 命中「SIM」→ real_device_only
        case = _gen().build_case(
            branches=[_branch()],
            default_label="HIOS",
            fp_list=[],
            module="app-launcher",
            name="插入不同SIM卡后桌面显示运营商名称",
            **_fixed_id_args(),
        )
        assert case["device"] == "real_device_only"

    def test_device_real_device_only_when_step_hits_keyword(self):
        # 步骤文本命中「重启」→ real_device_only
        steps = [
            {"action": "@adb:reboot", "assertion": "重启后桌面正常", "timeout": 15, "status": "pending_review"},
        ]
        case = _gen().build_case(
            branches=[_branch(steps=steps)],
            default_label="HIOS",
            fp_list=[],
            module="app-launcher",
            name="整机重启验证",
            **_fixed_id_args(),
        )
        assert case["device"] == "real_device_only"

    @pytest.mark.parametrize(
        "name", ["OOBE首次开机", "恢复出厂设置", "tOS for Pad 平板适配", "双系统切换", "OTA升级"]
    )
    def test_device_keyword_hits(self, name):
        assert detect_device(name, []) == "real_device_only"

    def test_detect_device_default_any(self):
        assert detect_device("点击图标风格并切换样式", []) == "any"


class TestBuildCasePlatformBranches:
    def test_platform_branches_in_output(self):
        # 方案 B：输出含 platform_branches + default_branch，顶层 steps == 默认分支
        hios = _branch("HIOS", steps=[{"action": '点击"HiOS"', "assertion": "出现 Color", "timeout": 90, "status": "pending_review"}])
        xos = _branch("XOS", steps=[{"action": '点击"XOS"', "assertion": "XOS 选中", "timeout": 90, "status": "pending_review"}])
        case = _gen().build_case(
            branches=[hios, xos],
            default_label="HIOS",
            fp_list=[
                EnvironmentFingerprint(brand_os="HIOS", chip="MTK", resolution="1080x2400", serial="HSER1"),
                EnvironmentFingerprint(brand_os="XOS", chip="高通", resolution="1080x2400", serial="XSER1"),
            ],
            module="app-launcher",
            **_fixed_id_args(),
        )
        assert case["default_branch"] == "HIOS"
        assert [b["label"] for b in case["platform_branches"]] == ["HIOS", "XOS"]
        # 顶层 steps 取自默认分支 HIOS
        assert case["steps"][0]["action"] == '点击"HiOS"'
        # recorded_on 指纹留痕
        hios_branch = case["platform_branches"][0]
        assert hios_branch["recorded_on"]["brand_os"] == "HIOS"
        assert hios_branch["recorded_on"]["serial"] == "HSER1"

    def test_default_label_falls_back_to_first_branch(self):
        # default_label 不在分支中 → 回退首个分支
        case = _gen().build_case(
            branches=[_branch("HIOS"), _branch("XOS")],
            default_label="UNKNOWN_OS",
            fp_list=[],
            module="app-launcher",
            **_fixed_id_args(),
        )
        assert case["default_branch"] == "HIOS"

    def test_no_branches_still_valid_steps(self):
        # 无分支时顶层 steps 仍非空（占位兜底），不写 platform_branches
        case = _gen().build_case(
            branches=[], default_label="", fp_list=[], module="app-launcher",
            **_fixed_id_args(),
        )
        assert len(case["steps"]) >= 1
        assert "platform_branches" not in case


class TestModuleOwnershipLookup:
    def test_known_module_backfills_all_fields(self):
        own = lookup_module_ownership("app-launcher")
        assert own.responsibility_field == "桌面"
        assert own.dept_l3 == "桌面开发部"
        assert own.dept_l2 == "系统应用开发部"

    def test_unknown_module_returns_placeholder(self):
        own = lookup_module_ownership("totally-unknown-module")
        assert own.responsibility_field == "待填写"

    def test_injected_ownership_table(self):
        table = {"my-mod": ModuleOwnership("责任田X", "三部", "二部")}
        own = lookup_module_ownership("my-mod", ownership_table=table)
        assert own.dept_l2 == "二部"


# === build_case 产物经 loader.validate_suite 校验 0 错误（任务 7.2 步骤 5）===

import yaml as _yaml

from autoglm_test.loader import TestCaseLoader


class TestBuildCasePassesValidateSuite:
    def _build_and_load(self, case: dict):
        """把 build_case 产物包成 suite dict → YAML 文本 → loader 解析 → validate_suite。"""
        suite_dict = {
            "suite": {
                "name": "record_case 校验套件",
                "setup": [{"action": "@adb:home"}],
                "teardown": [{"action": "@adb:home"}],
            },
            "cases": [case],
        }
        text = _yaml.safe_dump(suite_dict, allow_unicode=True, sort_keys=False)
        import tempfile
        import os

        fd, path = tempfile.mkstemp(suffix=".yaml")
        os.close(fd)
        try:
            Path(path).write_text(text, encoding="utf-8")
            loader = TestCaseLoader()
            suite = loader.load_suite(path)
            return loader.validate_suite(suite)
        finally:
            os.unlink(path)

    def test_single_branch_case_zero_errors(self):
        case = _gen().build_case(
            branches=[_branch("HIOS")],
            default_label="HIOS",
            fp_list=[],
            module="app-launcher",
            name="图标风格设置",
            priority="P0",
            **_fixed_id_args(),
        )
        errors = self._build_and_load(case)
        assert errors == [], errors

    def test_two_branch_scheme_b_case_zero_errors(self):
        hios = _branch("HIOS", steps=[{"action": '点击"HiOS"', "assertion": "出现 Color", "timeout": 90, "status": "pending_review"}])
        xos = _branch("XOS", steps=[{"action": '点击"XOS"', "assertion": "XOS 选中", "timeout": 90, "status": "pending_review"}])
        case = _gen().build_case(
            branches=[hios, xos],
            default_label="HIOS",
            fp_list=[
                EnvironmentFingerprint(brand_os="HIOS", chip="MTK", resolution="1080x2400", serial="HSER1"),
                EnvironmentFingerprint(brand_os="XOS", chip="高通", resolution="1080x2400", serial="XSER1"),
            ],
            module="app-launcher",
            name="图标风格设置（跨平台）",
            priority="P0",
            **_fixed_id_args(),
        )
        errors = self._build_and_load(case)
        assert errors == [], errors

    def test_no_branch_case_zero_errors(self):
        # 无分支（占位步骤兜底）也应通过校验
        case = _gen().build_case(
            branches=[], default_label="", fp_list=[], module="app-launcher",
            **_fixed_id_args(),
        )
        errors = self._build_and_load(case)
        assert errors == [], errors


# ============================================================================
# YAML_Generator: dump_yaml 落盘 + 中间产物落盘（任务 7.3）
# _Requirements: 7.1, 7.2_
# ============================================================================

import json as _json

from scripts.team_smoke.record_case import Operation as _Operation
from scripts.team_smoke.record_case import OperationSequence as _OperationSequence


def _built_case(*, name="图标风格设置", priority="P0", branches=None, default_label="HIOS"):
    """复用 build_case 产出一条合规用例 dict。"""
    if branches is None:
        branches = [_branch("HIOS")]
    return _gen().build_case(
        branches=branches,
        default_label=default_label,
        fp_list=[],
        module="app-launcher",
        name=name,
        priority=priority,
        **_fixed_id_args(),
    )


def _suite_with_adb(case: dict) -> dict:
    """把用例包成含 @adb setup/teardown 的 suite dict（与最终落盘结构一致）。"""
    return {
        "suite": {
            "name": "app-launcher 录制冒烟用例",
            "description": "真机录制生成（方式三）",
            "setup": [{"action": "@adb:home"}],
            "teardown": [{"action": "@adb:home"}],
        },
        "cases": [case],
    }


class TestDumpYamlOutput:
    def test_creates_parent_dirs_and_writes_file(self, tmp_path):
        # R7.1：父目录不存在时自动创建并落盘
        target = tmp_path / "smoke_cases" / "app-launcher" / "cases.yaml"
        assert not target.parent.exists()

        _gen().dump_yaml(_suite_with_adb(_built_case()), str(target))

        assert target.exists()
        assert target.parent.is_dir()

    def test_adb_actions_double_quoted_in_raw_text(self, tmp_path):
        # R7.1 / project-rules §6：@adb 指令以双引号输出（复用 generate_cases representer）
        target = tmp_path / "app-launcher" / "cases.yaml"
        _gen().dump_yaml(_suite_with_adb(_built_case()), str(target))

        raw = target.read_text(encoding="utf-8")
        # setup / teardown 的 @adb:home 必须是双引号风格
        assert 'action: "@adb:home"' in raw
        # 不应出现单引号包裹的 @adb（SafeDumper 默认会用单引号）
        assert "action: '@adb:home'" not in raw

    def test_adb_action_inside_steps_double_quoted(self, tmp_path):
        # 步骤内的 @adb 指令同样双引号
        steps = [
            {"action": "@adb:edit_mode", "assertion": "进入编辑模式", "timeout": 15, "status": "pending_review"},
            {"action": '点击"图标风格"', "assertion": "出现样式区", "timeout": 90, "status": "pending_review"},
        ]
        case = _built_case(branches=[_branch("HIOS", steps=steps)])
        target = tmp_path / "app-launcher" / "cases.yaml"
        _gen().dump_yaml(_suite_with_adb(case), str(target))

        raw = target.read_text(encoding="utf-8")
        assert 'action: "@adb:edit_mode"' in raw

    def test_output_is_valid_yaml(self, tmp_path):
        target = tmp_path / "app-launcher" / "cases.yaml"
        suite = _suite_with_adb(_built_case())
        _gen().dump_yaml(suite, str(target))

        loaded = _yaml.safe_load(target.read_text(encoding="utf-8"))
        assert isinstance(loaded, dict)
        assert "suite" in loaded and "cases" in loaded
        assert loaded["cases"][0]["id"] == suite["cases"][0]["id"]

    def test_dumped_suite_reloads_and_validates_zero_errors(self, tmp_path):
        # R7.1 + R4.2：落盘后经 loader.load_suite + validate_suite 校验 0 错误
        hios = _branch("HIOS", steps=[{"action": '点击"HiOS"', "assertion": "出现 Color", "timeout": 90, "status": "pending_review"}])
        xos = _branch("XOS", steps=[{"action": '点击"XOS"', "assertion": "XOS 选中", "timeout": 90, "status": "pending_review"}])
        case = _built_case(name="图标风格设置（跨平台）", branches=[hios, xos])
        target = tmp_path / "app-launcher" / "cases.yaml"
        _gen().dump_yaml(_suite_with_adb(case), str(target))

        loader = TestCaseLoader()
        suite = loader.load_suite(str(target))
        errors = loader.validate_suite(suite)
        assert errors == [], errors


class TestDumpArtifacts:
    def _sample_sequence(self) -> _OperationSequence:
        ops = [
            _Operation(op_type=OpType.TAP, x=100, y=200, label="图标风格", label_source="text",
                       bounds=(10, 20, 300, 80), timestamp=1.5),
            _Operation(op_type=OpType.SWIPE, start=(10, 900), end=(10, 200),
                       direction=Direction.UP, timestamp=2.0),
            _Operation(op_type=OpType.ADB, adb_cmd="@adb:home", timestamp=3.0),
        ]
        fp = EnvironmentFingerprint(brand_os="HIOS", brand="TECNO", chip="MTK",
                                    resolution="1080x2400", serial="HSER1")
        return _OperationSequence(operations=ops, fingerprint=fp)

    def test_artifacts_dir_associated_with_final_yaml(self, tmp_path):
        # R7.2：中间产物落到与最终 YAML 关联可追溯的同级子目录
        target = tmp_path / "app-launcher" / "cases.yaml"
        target.parent.mkdir(parents=True)
        target.write_text("# placeholder\n", encoding="utf-8")

        seq = self._sample_sequence()
        art_dir = _gen().dump_artifacts(str(target), [seq])

        assert art_dir == target.parent / "cases_record_artifacts"
        assert art_dir.is_dir()
        assert (art_dir / "operation_sequences.json").exists()
        assert (art_dir / "fingerprints.json").exists()
        assert (art_dir / "snapshots").is_dir()

    def test_operation_sequence_artifact_content(self, tmp_path):
        target = tmp_path / "app-launcher" / "cases.yaml"
        seq = self._sample_sequence()
        art_dir = _gen().dump_artifacts(str(target), [seq])

        payload = _json.loads((art_dir / "operation_sequences.json").read_text(encoding="utf-8"))
        # 关联元信息指回最终 YAML（可追溯）
        assert payload["meta"]["final_yaml"] == "cases.yaml"
        assert payload["meta"]["sequence_count"] == 1
        recorded = payload["operation_sequences"][0]
        assert len(recorded["operations"]) == 3
        assert recorded["operations"][0]["op_type"] == "tap"
        assert recorded["operations"][0]["label"] == "图标风格"
        assert recorded["operations"][1]["direction"] == "上"
        assert recorded["operations"][2]["adb_cmd"] == "@adb:home"

    def test_fingerprints_artifact_content(self, tmp_path):
        target = tmp_path / "app-launcher" / "cases.yaml"
        seq = self._sample_sequence()
        art_dir = _gen().dump_artifacts(str(target), [seq])

        payload = _json.loads((art_dir / "fingerprints.json").read_text(encoding="utf-8"))
        assert len(payload["fingerprints"]) == 1
        fp = payload["fingerprints"][0]
        assert fp["brand_os"] == "HIOS"
        assert fp["chip"] == "MTK"
        assert fp["serial"] == "HSER1"

    def test_explicit_fingerprints_override_sequence_ones(self, tmp_path):
        target = tmp_path / "app-launcher" / "cases.yaml"
        seq = self._sample_sequence()
        explicit = [
            EnvironmentFingerprint(brand_os="XOS", chip="高通", serial="XSER1"),
        ]
        art_dir = _gen().dump_artifacts(str(target), [seq], fingerprints=explicit)

        payload = _json.loads((art_dir / "fingerprints.json").read_text(encoding="utf-8"))
        assert len(payload["fingerprints"]) == 1
        assert payload["fingerprints"][0]["brand_os"] == "XOS"


# ============================================================================
# Variant_Merger: 多平台序列合并为 platform_branches（任务 9.1）
# _Requirements: 5.3, 5.4, 5.5, 8.4_
# ============================================================================

from scripts.team_smoke.record_case import VariantMerger


def _tap(label, *, x=10, y=20):
    """构造一条命中真实控件标签的 tap 操作。"""
    return _Operation(op_type=OpType.TAP, x=x, y=y, label=label, label_source="text")


def _tap_no_label(*, x=9, y=9):
    """构造一条未命中控件、坐标降级的 tap 操作。"""
    return _Operation(op_type=OpType.TAP, x=x, y=y, label=None, label_source="none")


def _fp(brand_os, *, chip="MTK", serial="S1"):
    return EnvironmentFingerprint(brand_os=brand_os, chip=chip, serial=serial)


class TestVariantMergerBasic:
    def test_two_platforms_yield_two_branches(self):
        # R5.4 / R8.4：HIOS + XOS 两序列 → 2 个分支
        hios_seq = _OperationSequence(operations=[_tap("HiOS"), _tap("Color")])
        xos_seq = _OperationSequence(operations=[_tap("XOS")])
        branches, default = VariantMerger().merge(
            [(_fp("HIOS", chip="MTK"), hios_seq), (_fp("XOS", chip="高通"), xos_seq)]
        )
        assert [b.label for b in branches] == ["HIOS", "XOS"]
        # HIOS 命中 2 个真实控件标签 > XOS 1 个 → 默认分支 HIOS
        assert default == "HIOS"

    def test_branch_match_dict_shape(self):
        # design.md：match = {"brand_os": ..., "chip": ...}
        seq = _OperationSequence(operations=[_tap("HiOS")])
        branches, _ = VariantMerger().merge([(_fp("HIOS", chip="MTK"), seq)])
        assert branches[0].match == {"brand_os": "HIOS", "chip": "MTK"}

    def test_unknown_chip_degrades_to_any(self):
        # chip 探测失败(unknown) → match.chip = "any"
        seq = _OperationSequence(operations=[_tap("HiOS")])
        branches, _ = VariantMerger().merge([(_fp("HIOS", chip="unknown"), seq)])
        assert branches[0].match == {"brand_os": "HIOS", "chip": "any"}

    def test_each_branch_keeps_own_steps_not_aligned(self):
        # R5.5：各分支保留各自真实步骤序列，不强行对齐到等长
        hios_seq = _OperationSequence(operations=[_tap("HiOS"), _tap("Color"), _tap("Glow Effect")])
        xos_seq = _OperationSequence(operations=[_tap("XOS")])
        branches, _ = VariantMerger().merge(
            [(_fp("HIOS"), hios_seq), (_fp("XOS"), xos_seq)]
        )
        hios_branch = next(b for b in branches if b.label == "HIOS")
        xos_branch = next(b for b in branches if b.label == "XOS")
        assert len(hios_branch.steps) == 3
        assert len(xos_branch.steps) == 1

    def test_branch_only_references_its_own_controls(self):
        # R5.5：分支内只引用本平台命中的控件标签，不含其它平台独有项
        hios_seq = _OperationSequence(operations=[_tap("HiOS"), _tap("Color")])
        xos_seq = _OperationSequence(operations=[_tap("XOS")])
        branches, _ = VariantMerger().merge(
            [(_fp("HIOS"), hios_seq), (_fp("XOS"), xos_seq)]
        )
        hios_actions = " ".join(s["action"] for s in next(b for b in branches if b.label == "HIOS").steps)
        xos_actions = " ".join(s["action"] for s in next(b for b in branches if b.label == "XOS").steps)
        assert "HiOS" in hios_actions and "XOS" not in hios_actions
        assert "XOS" in xos_actions and "HiOS" not in xos_actions

    def test_steps_reuse_steps_from_sequence_shape(self):
        # 复用 YamlGenerator.steps_from_sequence：每步含 action/assertion/timeout/status
        seq = _OperationSequence(operations=[_tap("HiOS")])
        branches, _ = VariantMerger().merge([(_fp("HIOS"), seq)])
        step = branches[0].steps[0]
        assert step["action"] == '点击"HiOS"'
        assert step["status"] == PENDING_REVIEW
        assert "assertion" in step and "timeout" in step


class TestVariantMergerDefaultSelection:
    def test_default_is_branch_with_most_resolved_labels(self):
        # 默认分支 = 命中真实控件标签最多者（与序列出现顺序无关）
        few = _OperationSequence(operations=[_tap("XOS")])
        many = _OperationSequence(operations=[_tap("HiOS"), _tap("Color"), _tap("Glow")])
        branches, default = VariantMerger().merge(
            [(_fp("XOS"), few), (_fp("HIOS"), many)]
        )
        assert default == "HIOS"

    def test_coord_fallback_steps_not_counted_as_resolved(self):
        # 坐标降级步（未命中控件）不计入标签完整度
        labeled = _OperationSequence(operations=[_tap("XOS"), _tap("Theme")])
        fallback_only = _OperationSequence(operations=[_tap_no_label(), _tap_no_label(), _tap_no_label()])
        branches, default = VariantMerger().merge(
            [(_fp("HIOS"), fallback_only), (_fp("XOS"), labeled)]
        )
        # HIOS 3 步全是坐标降级(0 个真实标签) < XOS 2 个真实标签 → 默认 XOS
        assert default == "XOS"

    def test_tie_breaks_to_earlier_branch(self):
        # 标签数并列时取靠前分支
        a = _OperationSequence(operations=[_tap("A")])
        b = _OperationSequence(operations=[_tap("B")])
        branches, default = VariantMerger().merge(
            [(_fp("HIOS"), a), (_fp("XOS"), b)]
        )
        assert default == "HIOS"


class TestVariantMergerDuplicateAndEdge:
    def test_same_brand_os_later_overrides_and_warns(self, caplog):
        # R5.4：同 brand_os 录两次 → 后录覆盖先录 + 告警
        first = _OperationSequence(operations=[_tap("旧风格")])
        second = _OperationSequence(operations=[_tap("新风格HiOS"), _tap("Color")])
        with caplog.at_level("WARNING"):
            branches, default = VariantMerger().merge(
                [(_fp("HIOS"), first), (_fp("HIOS"), second)]
            )
        # 去重后仅 1 个 HIOS 分支，且为后录内容
        assert [b.label for b in branches] == ["HIOS"]
        actions = " ".join(s["action"] for s in branches[0].steps)
        assert "新风格HiOS" in actions and "旧风格" not in actions
        assert len(branches[0].steps) == 2
        # 触发了告警
        assert any("brand_os" in rec.message or "覆盖" in rec.message for rec in caplog.records)

    def test_empty_input_returns_empty(self):
        branches, default = VariantMerger().merge([])
        assert branches == []
        assert default == ""

    def test_merge_output_builds_valid_case(self):
        # 合并产物喂给 build_case → 方案 B 输出（顶层 steps = 默认分支 + platform_branches）
        hios_seq = _OperationSequence(operations=[_tap("HiOS"), _tap("Color")])
        xos_seq = _OperationSequence(operations=[_tap("XOS")])
        fps = [_fp("HIOS", serial="HSER1"), _fp("XOS", chip="高通", serial="XSER1")]
        seqs = list(zip(fps, [hios_seq, xos_seq]))
        merger = VariantMerger()
        branches, default = merger.merge(seqs)

        case = _gen().build_case(
            branches=branches,
            default_label=default,
            fp_list=fps,
            module="app-launcher",
            name="图标风格设置（跨平台）",
            priority="P0",
            **_fixed_id_args(),
        )
        assert case["default_branch"] == "HIOS"
        assert [b["label"] for b in case["platform_branches"]] == ["HIOS", "XOS"]
        # 顶层 steps == 默认分支(HIOS) steps
        assert case["steps"][0]["action"] == '点击"HiOS"'
        assert len(case["steps"]) == 2

    def test_merge_output_passes_validate_suite(self):
        # 端到端：merge → build_case → 落盘结构 → validate_suite 0 错误
        hios_seq = _OperationSequence(operations=[_tap("HiOS"), _tap("Color")])
        xos_seq = _OperationSequence(operations=[_tap("XOS")])
        fps = [_fp("HIOS", serial="HSER1"), _fp("XOS", chip="高通", serial="XSER1")]
        branches, default = VariantMerger().merge(list(zip(fps, [hios_seq, xos_seq])))
        case = _gen().build_case(
            branches=branches, default_label=default, fp_list=fps,
            module="app-launcher", name="图标风格设置（跨平台）", priority="P0",
            **_fixed_id_args(),
        )
        suite = {
            "suite": {"name": "s", "setup": [{"action": "@adb:home"}], "teardown": [{"action": "@adb:home"}]},
            "cases": [case],
        }
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "cases.yaml"
            _gen().dump_yaml(suite, str(p))
            loader = TestCaseLoader()
            loaded = loader.load_suite(str(p))
            assert loader.validate_suite(loaded) == []


# ============================================================================
# Property 5 / 6 / 11 (任务 7.4 / 7.5 / 7.6) + Property 9 / 10 (任务 9.2 / 9.3)
# 复用上文既有 helper：_seq / _gen / _branch / _tap / _tap_no_label / _fp /
# _fixed_id_args，以及 VariantMerger / detect_device / build_case 等实现入口。
# adb / 真机全程不触达：本组测试纯内存合成 Operation/OperationSequence/指纹。
# ============================================================================

from hypothesis import assume

from scripts.team_smoke.record_case import REAL_DEVICE_KEYWORDS

# 不含任何真机依赖关键词的安全中文词元（逐项核对：均不含 SIM/运营商/数据流量/
# 插卡/拔卡/插入不同/热点/Pad/平板/双系统/OOBE/恢复出厂/OTA/T卡/升级/重启/
# 重新启动/多用户/儿童模式/省电模式 等关键词，且无 ASCII 形态的 sim/pad/ota）。
_SAFE_TOKENS = ["点击图标", "切换样式", "颜色配置", "桌面布局", "滑动列表", "样式区域"]


# === 7.4 PBT: 操作到 step action 的映射（Property 5）===


@st.composite
def _op_with_expected_action(draw):
    """合成单条 Operation 并给出其期望的 step action 文本。

    覆盖：有标签 tap / 无标签 tap（坐标降级）/ 四向 swipe / 有·无标签 longpress /
    合法 @adb 物理操作。标签用受限字符集（不含引号/反斜杠），保证 action 文本可断言。
    """
    kind = draw(st.sampled_from(["tap", "tap_nolabel", "swipe", "longpress", "longpress_nolabel", "adb"]))
    x = draw(st.integers(min_value=0, max_value=2000))
    y = draw(st.integers(min_value=0, max_value=2000))
    label = draw(st.text(alphabet="abcXY中设置图标风格颜色", min_size=1, max_size=8))

    if kind == "tap":
        op = Operation(op_type=OpType.TAP, x=x, y=y, label=label, label_source="text")
        return op, f'点击"{label}"'
    if kind == "tap_nolabel":
        op = Operation(op_type=OpType.TAP, x=x, y=y, label=None, label_source="none")
        return op, f"点击屏幕坐标({x},{y})"
    if kind == "swipe":
        direction = draw(st.sampled_from(list(Direction)))
        op = Operation(op_type=OpType.SWIPE, start=(x, y), end=(x, y + 500), direction=direction)
        return op, f"向{direction.value}滑动"
    if kind == "longpress":
        op = Operation(op_type=OpType.LONGPRESS, x=x, y=y, label=label, label_source="text")
        return op, f'长按"{label}"'
    if kind == "longpress_nolabel":
        op = Operation(op_type=OpType.LONGPRESS, x=x, y=y, label=None, label_source="none")
        return op, f"长按屏幕坐标({x},{y})"
    # adb 物理操作
    cmd = draw(st.sampled_from(sorted(ADB_PASSTHROUGH_CMDS)))
    op = Operation(op_type=OpType.ADB, adb_cmd=cmd)
    return op, cmd


class TestStepActionMappingProperty:
    # Feature: device-record-case-generation, Property 5: 操作到 step action 的映射
    # —— 单条操作经 steps_from_sequence 产出的 step action 满足：有标签 tap →
    #    含该标签的 点击"<label>"；滑动 → 对应「向上/下/左/右滑动」；物理操作 →
    #    合法的 @adb: 直通指令字符串（@adb:home/back/edit_mode/rotate_*/reboot 之一）。
    # Validates: Requirements 3.1, 3.2, 3.3
    @settings(max_examples=100)
    @given(_op_with_expected_action())
    def test_single_op_maps_to_expected_action(self, data):
        op, expected_action = data
        steps = _gen().steps_from_sequence(_seq(op))

        assert len(steps) == 1
        step = steps[0]
        # action 与该操作类型/标签/方向一致
        assert step["action"] == expected_action
        # 物理操作的 action 必是受支持的 @adb 直通指令（R3.3）
        if op.op_type is OpType.ADB:
            assert step["action"] in ADB_PASSTHROUGH_CMDS
        # 滑动 action 必为四向之一（R3.2）
        if op.op_type is OpType.SWIPE:
            assert step["action"] in {"向上滑动", "向下滑动", "向左滑动", "向右滑动"}
        # 每步带 pending_review 占位断言（贯穿映射，R3.4 同时验证）
        assert step["status"] == PENDING_REVIEW
        assert step["assertion"]

    @settings(max_examples=100)
    @given(st.lists(_op_with_expected_action(), min_size=0, max_size=8))
    def test_sequence_maps_in_order(self, pairs):
        # 多操作序列：steps 与操作一一对应、顺序保持、每个 action 正确
        ops = [op for op, _ in pairs]
        expected_actions = [act for _, act in pairs]
        steps = _gen().steps_from_sequence(_seq(*ops))
        assert [s["action"] for s in steps] == expected_actions


# === 7.5 PBT: 生成用例字段不变量（Property 6）===

# build_case 的责任田/部门回填只对已登记模块（app-launcher）保证非「待填写」，
# 故属性测试固定 module=app-launcher（happy-path 模块，恒命中明细表）。
_REQUIRED_CASE_FIELDS = (
    "id", "name", "module", "responsibility_field", "dept_l3", "dept_l2",
    "level", "tags", "smoke_eligible", "steps",
)


@st.composite
def _branches_and_priority(draw):
    """合成 (branches, default_label, fp_list, priority)：经 VariantMerger 由随机
    多平台序列产出（含 0 平台→占位兜底、含坐标降级步、含 @adb/滑动步）。"""
    n = draw(st.integers(min_value=0, max_value=3))
    labels = ["HIOS", "XOS", "OS_C"][:n]
    seqs = []
    for i in range(n):
        m = draw(st.integers(min_value=0, max_value=4))
        ops = []
        for j in range(m):
            opkind = draw(st.sampled_from(["tap", "tap_nolabel", "swipe", "adb"]))
            if opkind == "tap":
                ops.append(_tap(f"{labels[i]}_ctrl{j}"))
            elif opkind == "tap_nolabel":
                ops.append(_tap_no_label(x=j, y=j))
            elif opkind == "swipe":
                ops.append(Operation(op_type=OpType.SWIPE, start=(0, 0), end=(0, 400), direction=Direction.DOWN))
            else:
                ops.append(Operation(op_type=OpType.ADB, adb_cmd=draw(st.sampled_from(sorted(ADB_PASSTHROUGH_CMDS)))))
        seqs.append((_fp(labels[i], serial=f"S{i}"), _OperationSequence(operations=ops)))
    branches, default = VariantMerger().merge(seqs)
    fp_list = [fp for fp, _ in seqs]
    priority = draw(st.sampled_from(["P0", "P1", "P2", None]))
    return branches, default, fp_list, priority


class TestBuildCaseFieldInvariantsProperty:
    # Feature: device-record-case-generation, Property 6: 生成用例字段不变量
    # —— 任意 Operation_Sequence 与优先级，build_case 产出的用例：必填字段
    #    (id/name/module/responsibility_field/dept_l3/dept_l2/level/tags(≥1)/
    #    smoke_eligible/steps(≥1)) 齐全且非「待填写」；id 匹配 SF-YYYYMM-XXXXXX-NN；
    #    level↔priority 映射正确（P0→L1、P1→L1、P2→L2，默认 L2）；smoke_eligible=true、
    #    smoke_approved=false；每个 step 带 status: pending_review 占位断言；
    #    teardown 末尾含 "@adb:home"。
    # Validates: Requirements 3.4, 3.5, 3.6, 3.7, 3.9
    @settings(max_examples=100)
    @given(_branches_and_priority())
    def test_field_invariants(self, data):
        branches, default, fp_list, priority = data
        case = _gen().build_case(
            branches=branches,
            default_label=default,
            fp_list=fp_list,
            module="app-launcher",
            priority=priority,
            **_fixed_id_args(),
        )

        # 必填字段齐全且非「待填写」
        for key in _REQUIRED_CASE_FIELDS:
            assert key in case, f"缺少必填字段 {key}"
        for key in ("module", "responsibility_field", "dept_l3", "dept_l2"):
            assert case[key] != "待填写"

        # tags ≥ 1、steps ≥ 1
        assert isinstance(case["tags"], list) and len(case["tags"]) >= 1
        assert isinstance(case["steps"], list) and len(case["steps"]) >= 1

        # id 匹配正则
        assert CASE_ID_RE.match(case["id"]), case["id"]

        # level↔priority 映射（缺省 → P2/L2）
        expected_prio = (priority or "P2").upper()
        assert case["priority"] == expected_prio
        assert case["level"] == priority_to_level(expected_prio)

        # smoke 旗标
        assert case["smoke_eligible"] is True
        assert case["smoke_approved"] is False

        # 每个 step（顶层 + 各分支）带 pending_review 占位断言
        all_steps = list(case["steps"])
        for b in case.get("platform_branches", []):
            all_steps.extend(b.get("steps", []))
        for step in all_steps:
            assert step["status"] == PENDING_REVIEW
            assert step.get("assertion")

        # teardown 末尾含 @adb:home
        assert case["teardown"]
        assert case["teardown"][-1]["action"] == "@adb:home"


# === 7.6 PBT: device 真机依赖判定（Property 11）===


@st.composite
def _name_steps_with_keyword(draw):
    """合成「命中至少一个真机依赖关键词」的 (name, steps)：关键词随机落在 name
    或某个 step 的 action/assertion 中，其余文本用安全词元填充。"""
    keyword = draw(st.sampled_from(REAL_DEVICE_KEYWORDS))
    slot = draw(st.sampled_from(["name", "action", "assertion"]))
    filler = "·".join(draw(st.lists(st.sampled_from(_SAFE_TOKENS), min_size=0, max_size=3)))

    name = filler
    action = "点击图标"
    assertion = "切换样式"
    if slot == "name":
        name = f"{filler}{keyword}场景"
    elif slot == "action":
        action = f"点击图标{keyword}"
    else:
        assertion = f"{keyword}后界面变化"
    steps = [{"action": action, "assertion": assertion}]
    return name, steps


@st.composite
def _name_steps_without_keyword(draw):
    """合成「不含任何真机依赖关键词」的 (name, steps)：纯安全词元拼接。"""
    name = "·".join(draw(st.lists(st.sampled_from(_SAFE_TOKENS), min_size=0, max_size=4)))
    n = draw(st.integers(min_value=0, max_value=3))
    steps = []
    for _ in range(n):
        steps.append({
            "action": "·".join(draw(st.lists(st.sampled_from(_SAFE_TOKENS), min_size=1, max_size=2))),
            "assertion": "·".join(draw(st.lists(st.sampled_from(_SAFE_TOKENS), min_size=1, max_size=2))),
        })
    return name, steps


class TestDetectDeviceProperty:
    # Feature: device-record-case-generation, Property 11: device 真机依赖判定
    # —— 当且仅当用例 name 与 steps 文本命中真机依赖关键词集合时 device=real_device_only，
    #    否则 device=any；不存在未命中关键词却被置为 real_device_only 的情况。
    # Validates: Requirements 7.4, 7.5
    @settings(max_examples=100)
    @given(_name_steps_with_keyword())
    def test_keyword_hit_yields_real_device_only(self, data):
        name, steps = data
        assert detect_device(name, steps) == "real_device_only"

    @settings(max_examples=100)
    @given(_name_steps_without_keyword())
    def test_no_keyword_yields_any(self, data):
        name, steps = data
        # 防御：合成文本确实不含任一关键词（大小写不敏感）
        haystack = (name + " " + " ".join(s["action"] + s["assertion"] for s in steps)).lower()
        assume(all(kw.lower() not in haystack for kw in REAL_DEVICE_KEYWORDS))
        assert detect_device(name, steps) == "any"

    @settings(max_examples=100)
    @given(_name_steps_without_keyword())
    def test_build_case_device_any_without_keyword(self, data):
        # 端到端经 build_case：不含关键词 → device=any（R7.5 不提供手动改写能力）
        name, steps = data
        haystack = (name + " ".join(s["action"] + s["assertion"] for s in steps)).lower()
        assume(all(kw.lower() not in haystack for kw in REAL_DEVICE_KEYWORDS))
        branch = _branch("HIOS", steps=[{**s, "timeout": 90, "status": "pending_review"} for s in steps] or None)
        case = _gen().build_case(
            branches=[branch], default_label="HIOS", fp_list=[], module="app-launcher",
            name=name or "桌面样式", **_fixed_id_args(),
        )
        assert case["device"] == "any"


# === 9.2 PBT: 多设备合并产出带平台标注的分支（Property 9）===


@st.composite
def _multi_platform_sequences(draw):
    """合成一组 (指纹, 序列)（含可能的同 brand_os 重复录制），用于校验合并分支数
    与平台标注一致性。"""
    n = draw(st.integers(min_value=1, max_value=5))
    entries = []
    for i in range(n):
        brand_os = draw(st.sampled_from(["HIOS", "XOS", "unknown", "OS_C"]))
        chip = draw(st.sampled_from(["MTK", "高通", "展锐", "unknown"]))
        m = draw(st.integers(min_value=0, max_value=3))
        ops = [_tap(f"{brand_os}_c{i}_{j}") for j in range(m)]
        fp = _fp(brand_os, chip=chip, serial=f"SER{i}")
        entries.append((fp, _OperationSequence(operations=ops)))
    return entries


class TestVariantMergerBranchAnnotationProperty:
    # Feature: device-record-case-generation, Property 9: 多设备合并产出带平台标注的分支
    # —— 一组 (指纹, 序列) 输入，merge 产出的分支数等于去重后的平台数，且每个分支的
    #    match / recorded_on 标注与其来源录制指纹的品牌/OS/芯片一致。
    # Validates: Requirements 5.4
    @settings(max_examples=100)
    @given(_multi_platform_sequences())
    def test_branch_count_and_match_annotation(self, entries):
        branches, default = VariantMerger().merge(entries)

        # 期望平台 = 去重后的 brand_os（label）；后录覆盖先录，保持首次出现顺序。
        labels_in_order = []
        last_fp_by_label = {}
        for fp, _seq_ in entries:
            label = fp.brand_os or "unknown"
            if label not in labels_in_order:
                labels_in_order.append(label)
            last_fp_by_label[label] = fp

        # 分支数 == 去重后的平台数
        assert len(branches) == len(labels_in_order)
        assert [b.label for b in branches] == labels_in_order

        # 每个分支 match 标注与其来源指纹一致（chip 未知降级 any）
        for b in branches:
            fp = last_fp_by_label[b.label]
            expected_chip = "any" if fp.chip == "unknown" else fp.chip
            assert b.match == {"brand_os": b.label, "chip": expected_chip}

        # default_label 必是某个分支 label
        assert default in {b.label for b in branches}

    @settings(max_examples=100)
    @given(_multi_platform_sequences())
    def test_recorded_on_annotation_in_built_case(self, entries):
        # 经 build_case：每个 platform_branch 的 recorded_on 标注品牌/OS/芯片，
        # 且 recorded_on.brand_os 与该分支 label 一致、(chip,serial) 来自该平台输入指纹。
        branches, default = VariantMerger().merge(entries)
        fp_list = [fp for fp, _ in entries]
        case = _gen().build_case(
            branches=branches, default_label=default, fp_list=fp_list,
            module="app-launcher", **_fixed_id_args(),
        )
        # 按平台收集输入指纹的 (chip, serial) 候选
        fps_by_label = {}
        for fp, _ in entries:
            fps_by_label.setdefault(fp.brand_os or "unknown", []).append(fp)

        for pb in case["platform_branches"]:
            rec = pb["recorded_on"]
            assert rec["brand_os"] == pb["label"]
            candidates = fps_by_label[pb["label"]]
            assert any(rec["chip"] == c.chip and rec["serial"] == c.serial for c in candidates)


# === 9.3 PBT: 平台分支只引用本平台命中控件（Property 10）===

import re as _re

_LABEL_IN_ACTION_RE = _re.compile(r'(?:点击|长按)"(.+)"')


@st.composite
def _disjoint_platform_sequences(draw):
    """合成多平台序列，各平台命中控件标签互不相交（distinct brand_os + 各自标签池）。"""
    n = draw(st.integers(min_value=1, max_value=3))
    entries = []
    pools = {}
    for i in range(n):
        label = f"OS{i}"
        m = draw(st.integers(min_value=1, max_value=4))
        # 各平台标签前缀独占，保证跨平台不相交
        platform_labels = [f"P{i}_ctrl{j}" for j in range(m)]
        pools[label] = set(platform_labels)
        ops = [_tap(lbl) for lbl in platform_labels]
        entries.append((_fp(label, chip="MTK", serial=f"S{i}"), _OperationSequence(operations=ops)))
    return entries, pools


class TestVariantMergerNoCrossContaminationProperty:
    # Feature: device-record-case-generation, Property 10: 平台分支只引用本平台命中控件
    # —— 分平台录制序列合并后，每个分支内 step 出现的元素标签集合，是该平台录制序列中
    #    实际命中控件标签集合的子集（不含其它平台独有的菜单项）。
    # Validates: Requirements 5.5
    @settings(max_examples=100)
    @given(_disjoint_platform_sequences())
    def test_branch_labels_are_subset_of_own_platform(self, data):
        entries, pools = data
        branches, _ = VariantMerger().merge(entries)

        for b in branches:
            own = pools[b.label]
            other = set().union(*(p for lbl, p in pools.items() if lbl != b.label)) if len(pools) > 1 else set()
            # 提取该分支 step action 中引用的控件标签
            referenced = set()
            for step in b.steps:
                mt = _LABEL_IN_ACTION_RE.search(str(step.get("action", "")))
                if mt:
                    referenced.add(mt.group(1))
            # 引用标签 ⊆ 本平台命中控件集合
            assert referenced <= own, f"{b.label} 引用了非本平台标签: {referenced - own}"
            # 不含其它平台独有菜单项
            assert referenced.isdisjoint(other)


# ============================================================================
# CLI 主流程串联（argparse main / run_record）—— 任务 12.1
# _Requirements: 4.1, 4.3, 6.4, 7.1, 7.2_
# 全程 mock：DeviceAdapter.probe / FingerprintCollector.collect / EventCapture
# 录制 / UIResolver / loader 校验皆以注入组件 + fake recorder 驱动，不触真机。
# ============================================================================

from scripts.team_smoke.record_case import (
    DeviceNotFoundError as _CliDeviceNotFound,
    ProbeError as _CliProbeError,
    RecordComponents,
    build_arg_parser,
    record_one_device,
    run_record,
    main as _cli_main,
)


def _fake_profile() -> TouchDeviceProfile:
    return TouchDeviceProfile(
        node="/dev/input/event3",
        abs_x_min=0, abs_x_max=1079, abs_y_min=0, abs_y_max=2399,
        screen_w=1080, screen_h=2400,
    )


class _FakeAdapter:
    """probe 返回固定 profile；可设为按序列号抛 ProbeError/DeviceNotFound。"""

    def __init__(self, fail_serials=None, not_found_serials=None):
        self._fail = set(fail_serials or [])
        self._nf = set(not_found_serials or [])

    def probe(self, serial):
        if serial in self._nf:
            raise _CliDeviceNotFound(serial)
        if serial in self._fail:
            raise _CliProbeError(serial)
        return _fake_profile()


class _FakeFingerprint:
    """collect 返回按序列号映射的指纹（默认 HIOS/MTK）。"""

    def __init__(self, by_serial=None):
        self._by_serial = by_serial or {}

    def collect(self, serial):
        return self._by_serial.get(
            serial, EnvironmentFingerprint(brand_os="HIOS", chip="MTK", serial=serial)
        )


class _FakeResolver:
    """resolve / refresh 均为 no-op（操作标签已由 fake recorder 预置）。

    fake recorder 直接产出已带 label 的 ``Operation``，无需走真实的 dump→parse→
    命中判定，因此 ``resolve`` 不改 op；``refresh`` 仅记录调用次数便于测试断言
    pre-op 快照协议被正确触发。
    """

    def __init__(self, serial=""):
        self.serial = serial
        self.refresh_calls = 0

    def resolve(self, op):
        return None

    def refresh(self, serial=None):
        self.refresh_calls += 1
        return None


def _recorder_returning(seq_by_serial, *, connection_error_serials=None):
    """构造 fake recorder：按 capture.serial（或单一序列）返回预置 OperationSequence。

    新签名 ``(capture, profile, resolver)``——与 ``Recorder`` 协议对齐（resolver
    在 poll 循环内 inline 反推，避免录制结束后批量 dump 拿到桌面快照的架构 bug）。

    connection_error_serials 中的设备返回的序列带 DeviceConnectionError（模拟断连，
    R1.7：保留已录数据 + 错误）。
    """
    conn = set(connection_error_serials or [])

    def _recorder(capture, profile, resolver):
        serial = getattr(capture, "serial", "") or getattr(capture, "_serial", "")
        ops = seq_by_serial.get(serial, [])
        # 模拟真实 _default_recorder 的 pre-op 快照协议：先 refresh 预热，再
        # 每条操作 resolve+refresh。fake resolver 是 no-op，但调用顺序保证测试
        # 也走同一生命周期路径。
        resolver.refresh(serial)
        for op in ops:
            resolver.resolve(op)
            resolver.refresh(serial)
        err = DeviceConnectionError(f"断连({serial})") if serial in conn else None
        return OperationSequence(operations=list(ops), error=err)

    return _recorder


class _CaptureStub:
    """携带 serial 的最小 capture 占位（fake recorder 据 serial 取序列）。"""

    def __init__(self, serial, adapter, profile):
        self.serial = serial


def _cli_components(*, adapter=None, fingerprint=None, recorder_seq=None,
                    conn_error_serials=None):
    """构造注入全 fake 的 RecordComponents + 对应 recorder。"""
    components = RecordComponents(
        adapter=adapter or _FakeAdapter(),
        fingerprint=fingerprint or _FakeFingerprint(),
        # merger / generator 用真实实现（纯逻辑，不触真机）——验证真实串联。
        capture_factory=lambda s, a, p: _CaptureStub(s, a, p),
        resolver_factory=lambda s: _FakeResolver(s),
    )
    recorder = _recorder_returning(recorder_seq or {}, connection_error_serials=conn_error_serials)
    return components, recorder


def _parse_cli(*argv):
    return build_arg_parser().parse_args(list(argv))


# === argparse 参数设计 ===


class TestCliArgParsing:
    def test_device_repeatable_collects_list(self):
        args = _parse_cli("--device", "S1", "--device", "S2", "--module", "app-launcher")
        assert args.devices == ["S1", "S2"]
        assert args.module == "app-launcher"

    def test_device_and_module_required(self):
        with pytest.raises(SystemExit):
            _parse_cli("--module", "app-launcher")  # 缺 --device
        with pytest.raises(SystemExit):
            _parse_cli("--device", "S1")  # 缺 --module

    def test_optional_args_defaults(self):
        args = _parse_cli("--device", "S1", "--module", "app-launcher")
        assert args.default_label is None
        assert args.priority is None
        assert args.output is None
        assert args.stop is False

    def test_priority_choices_enforced(self):
        with pytest.raises(SystemExit):
            _parse_cli("--device", "S1", "--module", "m", "--priority", "P9")


# === record_one_device 错误处理表（R1.6 / R6.3 / R1.7）===


class TestRecordOneDeviceErrors:
    def test_probe_fail_returns_error_with_serial(self):
        components, recorder = _cli_components(adapter=_FakeAdapter(fail_serials={"BAD1"}))
        res = record_one_device("BAD1", components, recorder=recorder)
        assert res.sequence is None
        assert isinstance(res.error, _CliProbeError)
        assert "BAD1" in str(res.error)

    def test_device_not_found_returns_error_with_serial(self):
        components, recorder = _cli_components(adapter=_FakeAdapter(not_found_serials={"NF1"}))
        res = record_one_device("NF1", components, recorder=recorder)
        assert res.sequence is None
        assert isinstance(res.error, _CliDeviceNotFound)
        assert "NF1" in str(res.error)

    def test_disconnect_keeps_recorded_sequence_and_error(self):
        # R1.7：断连仍返回已录序列 + 连接中断错误（保留数据）
        components, recorder = _cli_components(
            recorder_seq={"S1": [_tap("图标风格")]},
            conn_error_serials={"S1"},
        )
        res = record_one_device("S1", components, recorder=recorder)
        assert res.ok  # 仍有序列
        assert len(res.sequence.operations) == 1
        assert isinstance(res.error, DeviceConnectionError)

    def test_resolver_invoked_and_fingerprint_attached(self):
        components, recorder = _cli_components(recorder_seq={"S1": [_tap("HiOS")]})
        res = record_one_device("S1", components, recorder=recorder)
        assert res.fingerprint is not None
        assert res.sequence.fingerprint is res.fingerprint


# === run_record happy path（probe→collect→record→resolve→merge→build→dump→validate 0）===


class TestRunRecordHappyPath:
    def test_single_device_zero_errors_and_file_kept(self, tmp_path):
        out = tmp_path / "app-launcher" / "cases.yaml"
        components, recorder = _cli_components(
            recorder_seq={"S1": [_tap("图标风格"), _tap("HiOS")]}
        )
        args = _parse_cli(
            "--device", "S1", "--module", "app-launcher",
            "--name", "图标风格设置", "--priority", "P0",
            "--output", str(out),
        )
        result = run_record(args, components=components, recorder=recorder)

        assert result.exit_code == 0
        assert result.validation_errors == []
        assert out.exists()  # R7.1 落盘
        # R7.2 中间产物目录
        assert result.artifact_dir == out.parent / "cases_record_artifacts"
        assert (result.artifact_dir / "operation_sequences.json").exists()

        # 落盘 YAML 可被 loader 重新加载并 0 错误
        from autoglm_test.loader import TestCaseLoader
        loader = TestCaseLoader()
        suite = loader.load_suite(str(out))
        assert loader.validate_suite(suite) == []

    def test_multi_device_merges_into_platform_branches(self, tmp_path):
        out = tmp_path / "app-launcher" / "cases.yaml"
        fps = _FakeFingerprint({
            "HSER": EnvironmentFingerprint(brand_os="HIOS", chip="MTK", serial="HSER"),
            "XSER": EnvironmentFingerprint(brand_os="XOS", chip="高通", serial="XSER"),
        })
        components, recorder = _cli_components(
            fingerprint=fps,
            recorder_seq={"HSER": [_tap("HiOS"), _tap("Color")], "XSER": [_tap("XOS")]},
        )
        args = _parse_cli(
            "--device", "HSER", "--device", "XSER",
            "--module", "app-launcher", "--name", "图标风格（跨平台）", "--priority", "P0",
            "--output", str(out),
        )
        result = run_record(args, components=components, recorder=recorder)

        assert result.exit_code == 0
        # 两平台 → platform_branches 落盘
        loaded = _yaml.safe_load(out.read_text(encoding="utf-8"))
        case = loaded["cases"][0]
        assert [b["label"] for b in case["platform_branches"]] == ["HIOS", "XOS"]
        assert case["default_branch"] == "HIOS"  # 标签最全分支

    def test_all_devices_fail_returns_exit_2_no_file(self, tmp_path):
        out = tmp_path / "app-launcher" / "cases.yaml"
        components, recorder = _cli_components(adapter=_FakeAdapter(fail_serials={"BAD"}))
        args = _parse_cli("--device", "BAD", "--module", "app-launcher", "--output", str(out))
        result = run_record(args, components=components, recorder=recorder)
        assert result.exit_code == 2
        assert not out.exists()  # 未落盘


# === run_record 校验失败路径：保留文件 + 报告错误项（R4.3）===


class _BrokenLoaderResult:
    """validate_suite 返回固定错误项的桩 loader（模拟校验失败）。"""

    _ERRORS = ["用例 'X' 的步骤 1 action 不能为空", "用例 ID 重复: 'X'"]

    def load_suite(self, path):
        return object()  # 不需要真实解析

    def validate_suite(self, suite):
        return list(self._ERRORS)


class TestRunRecordValidationFailureKeepsFile:
    def test_validation_errors_keep_yaml_and_report(self, tmp_path):
        out = tmp_path / "app-launcher" / "cases.yaml"
        components, recorder = _cli_components(recorder_seq={"S1": [_tap("图标风格")]})
        components.loader = _BrokenLoaderResult()  # 注入"校验失败" loader

        args = _parse_cli("--device", "S1", "--module", "app-launcher", "--output", str(out))
        result = run_record(args, components=components, recorder=recorder)

        assert result.exit_code == 1
        # R4.3：校验失败仍**保留** Generated_YAML 供修正
        assert out.exists()
        assert result.output_path == out
        # 报告列出了具体错误项
        assert result.validation_errors == _BrokenLoaderResult._ERRORS


# === main() 端到端退出码（不触真机：注入 mock 组件经 run_record 不可行，
#     故 main 仅验证 argparse → run_record 串通；happy path 走真实组件由上面覆盖）===


class TestCliMainSmoke:
    def test_main_returns_exit_code_from_run(self, tmp_path, monkeypatch):
        # monkeypatch run_record 验证 main 返回其 exit_code（参数解析 → 调用 → 退出码）
        import scripts.team_smoke.record_case as rc

        captured = {}

        def _fake_run(args, **kwargs):
            captured["devices"] = args.devices
            captured["module"] = args.module
            return rc.RecordRunResult(exit_code=0)

        monkeypatch.setattr(rc, "run_record", _fake_run)
        code = _cli_main(["--device", "S1", "--module", "app-launcher"])
        assert code == 0
        assert captured["devices"] == ["S1"]
        assert captured["module"] == "app-launcher"


# ============================================================================
# Windows GBK 编码兼容：subprocess 调用必须显式 encoding="utf-8" + errors="replace"
#
# 背景：Windows + 中文 locale 下，subprocess.run/Popen(text=True) 默认按系统
# codepage(GBK) 解 stdout；但 adb（属性名/控件文案/uiautomator XML）一律 UTF-8，
# 遇非 GBK 字节会让 _readerthread 抛 UnicodeDecodeError 断流，主进程拿到空/截断
# 缓冲，下游 dump_xml 出现"看似正常但 resolver 全 none"的隐性坏数据。
#
# 修复：在每个 subprocess 调用点显式 encoding="utf-8", errors="replace"
# （replace 而非 ignore：极端坏字节落成 \ufffd 可排查，长度稳定不丢位）。
# 下面的测试通过 mock subprocess 验证调用 kwargs，保证修复不被回退。
# ============================================================================


import scripts.team_smoke.record_case as _record_case  # noqa: E402


class TestSubprocessUtf8Encoding:
    """覆盖 record_case.py 三处 subprocess 调用点的 UTF-8 解码 kwargs。"""

    def test_run_adb_cmd_uses_utf8_with_replace_errors(self):
        """``_default_adb``（adb -s <serial> ...）必须传 encoding=utf-8 + errors=replace。"""
        with mock.patch.object(_record_case, "subprocess") as m_sub:
            m_sub.run.return_value = mock.MagicMock(stdout="ok")
            _record_case._default_adb("SERIAL1", ["shell", "getprop"])

        assert m_sub.run.call_count == 1
        kwargs = m_sub.run.call_args.kwargs
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"
        # 不应改成 bytes 模式（下游一直按 str 处理）
        assert kwargs.get("text") is True

    def test_default_list_devices_uses_utf8_with_replace_errors(self):
        """``_default_list_devices``（adb devices）必须传 encoding=utf-8 + errors=replace。"""
        with mock.patch.object(_record_case, "subprocess") as m_sub:
            m_sub.run.return_value = mock.MagicMock(stdout="List of devices attached\n")
            _record_case._default_list_devices()

        assert m_sub.run.call_count == 1
        kwargs = m_sub.run.call_args.kwargs
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"
        assert kwargs.get("text") is True

    def test_default_spawn_uses_utf8_with_replace_errors(self):
        """``_default_spawn``（getevent -lt）的 Popen 也必须传 encoding=utf-8 + errors=replace。"""
        with mock.patch.object(_record_case, "subprocess") as m_sub:
            # subprocess 整体被 mock：PIPE/DEVNULL/Popen 都是 MagicMock 属性，
            # 我们只关心 Popen 的 kwargs，不关心其参数被替换为何种 mock。
            m_sub.Popen.return_value = mock.MagicMock()
            _record_case._default_spawn("SERIAL1")

        assert m_sub.Popen.call_count == 1
        kwargs = m_sub.Popen.call_args.kwargs
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"
        assert kwargs.get("text") is True


# ============================================================================
# _default_recorder Ctrl+C 鲁棒性单测
#
# 真实事故复现：用户用 Ctrl+C 结束录制，但 ``resolver.refresh`` 内部走 ~1-2 秒
# ``uiautomator dump`` + ``cat``，Ctrl+C 极易落在该 ``subprocess.run`` 里。原
# 实现：
#   - 主循环里 ``resolver.refresh`` 抛 KeyboardInterrupt → 被外层 ``except``
#     吃掉进入收尾分支；
#   - 收尾分支再次 ``resolver.refresh`` 又被第二次 KI 打断 → ``capture.stop()``
#     永远走不到 → 整次录制全丢、yaml 落不下。
#
# 修复后协议（见 ``_default_recorder`` docstring）：
#   1. 每处 ``resolver.refresh``（含初始预热 + 主循环逐 op）都包 try/except
#      KeyboardInterrupt，捕获后置 stop=True 进入收尾，不向上抛；
#   2. 收尾分支**绝不**再调用 ``resolver.refresh``——录制即将结束、不需要为
#      「下一条」准备 pre-op 快照，避免延长 Ctrl+C 命中窗口；
#   3. 收尾分支的 ``resolver.resolve`` 同样 try/except KI 打断，跳出后仍走到
#      ``capture.stop()``；
#   4. 函数**始终**返回 ``capture.stop()`` 产物，不向上抛 KeyboardInterrupt，
#      让 ``record_one_device`` 永远拿到可用序列、能落盘 yaml。
# ============================================================================


from scripts.team_smoke.record_case import _default_recorder as _ctrlc_default_recorder  # noqa: E402


class _CtrlCResolver:
    """可在指定第 N 次 refresh / resolve 调用上抛 KeyboardInterrupt 的 fake。

    ``refresh_calls`` / ``resolve_calls`` 计数从 1 开始；用 set 表示「在哪几次
    调用上抛」，便于一个 fake 同时模拟多次 Ctrl+C。
    """

    def __init__(self, raise_on_refresh=None, raise_on_resolve=None, serial=""):
        self.serial = serial
        self.refresh_calls = 0
        self.resolve_calls = 0
        self._raise_on_refresh = set(raise_on_refresh or [])
        self._raise_on_resolve = set(raise_on_resolve or [])

    def refresh(self, serial=None):
        self.refresh_calls += 1
        if self.refresh_calls in self._raise_on_refresh:
            raise KeyboardInterrupt

    def resolve(self, op):
        self.resolve_calls += 1
        if self.resolve_calls in self._raise_on_resolve:
            raise KeyboardInterrupt


class _CtrlCCapture:
    """fake capture：按预置 ``polls`` 列表逐次 poll 产出操作；stop 返回完整序列。

    每次 ``poll()`` 调用返回 ``polls[idx]`` 的新生成器，idx 自增；耗尽后产空。
    ``stop()`` 返回包含所有预置操作的 ``OperationSequence``——模拟真实
    ``EventCapture.stop`` 的「无论 poll 是否被消费完，事件都已记入内部
    operations 列表」语义。
    """

    def __init__(self, serial="S1", polls=None):
        self.serial = serial
        self._polls = [list(batch) for batch in (polls or [])]
        self._idx = 0
        self.start_called = False
        self.stop_called = False

    def start(self, profile):
        self.start_called = True

    def poll(self):
        if self._idx < len(self._polls):
            batch = self._polls[self._idx]
            self._idx += 1
            for op in batch:
                yield op

    def stop(self):
        self.stop_called = True
        all_ops = [op for batch in self._polls for op in batch]
        return OperationSequence(operations=list(all_ops))


def _ctrlc_op(i):
    """构造一个最小可用 Operation 占位（坐标随便给，测试只看身份）。"""
    return Operation(op_type=OpType.TAP, x=10 + i, y=20 + i, timestamp=float(i))


class TestDefaultRecorderCtrlCRobustness:
    """覆盖 _default_recorder 在 Ctrl+C 各种落点下的鲁棒性。"""

    def test_recorder_returns_sequence_when_keyboardinterrupt_during_refresh(self):
        """refresh 在第 2 个 op 抛 KI → 收尾分支不再 refresh + 始终返回序列。

        - capture.poll #1 yields [op_1, op_2, op_3]；poll #2（收尾）yields [op_4]。
        - resolver.refresh 在第 3 次调用抛 KI（即 op_2 后的 refresh）：
            - refresh #1 = 初始预热 (OK)
            - op_1: resolve(#1) OK, refresh(#2) OK
            - op_2: resolve(#2) OK, refresh(#3) → KI → stop=True, break 主循环
        - 修复后收尾分支不再 refresh，仅 resolve op_4：
            - 收尾 op_4: resolve(#3)
        - 关键不变量：
            - 不向上抛 KeyboardInterrupt
            - capture.stop() 被调用，返回的 OperationSequence 含完整 4 op
            - resolver.refresh 调用数 = 3（KI 之后**没有**新的 refresh）
            - resolver.resolve 调用数 = 3（op_1/op_2 在主循环 + op_4 在收尾；
              op_3 因主循环 break 未消费，留在 capture 内部由 stop 返回）
        """
        ops = [_ctrlc_op(i) for i in range(1, 5)]
        capture = _CtrlCCapture(
            serial="S1", polls=[[ops[0], ops[1], ops[2]], [ops[3]]]
        )
        # 第 3 次 refresh 抛 KI = op_2 后的那次 refresh（初始 + op_1 后 + op_2 后）
        resolver = _CtrlCResolver(raise_on_refresh={3}, serial="S1")
        profile = _fake_profile()

        # 不向上抛任何异常；返回完整 OperationSequence。
        seq = _ctrlc_default_recorder(capture, profile, resolver)

        assert isinstance(seq, OperationSequence)
        assert capture.stop_called is True
        assert seq.operations == ops  # capture.stop 返回所有 4 op

        # KI 之后 refresh 不再被调用：精确为 3（初始 + op_1 后 + op_2 后抛）。
        assert resolver.refresh_calls == 3, (
            f"refresh should NOT be called after KI in flush; got "
            f"{resolver.refresh_calls}, expected 3"
        )
        # resolve 调用数 = 主循环 op_1/op_2 + 收尾 op_4 = 3。
        assert resolver.resolve_calls == 3

    def test_recorder_flush_does_not_call_refresh(self):
        """收尾分支必须只调用 resolve，绝不调用 refresh（避免新一轮 dump 阻塞）。

        - 让初始预热 refresh 抛 KI → 直接 stop=True 跳过主循环进入收尾。
        - capture.poll #1（收尾）yields 2 个尾部 op：[op_a, op_b]。
        - 关键不变量：
            - 收尾分支调用 resolve 2 次（op_a / op_b 各一次）
            - refresh 调用总数 = 1（仅初始预热那次抛 KI），收尾**不**再 refresh
        """
        ops = [_ctrlc_op(1), _ctrlc_op(2)]
        capture = _CtrlCCapture(serial="S1", polls=[ops])
        # 初始预热 refresh 抛 KI → stop=True，直接进入收尾。
        resolver = _CtrlCResolver(raise_on_refresh={1}, serial="S1")
        profile = _fake_profile()

        seq = _ctrlc_default_recorder(capture, profile, resolver)

        assert isinstance(seq, OperationSequence)
        assert capture.stop_called is True

        # 收尾分支必须只 resolve 不 refresh。
        assert resolver.resolve_calls == 2, (
            f"flush should resolve every trailing op; got {resolver.resolve_calls}"
        )
        assert resolver.refresh_calls == 1, (
            f"flush MUST NOT call refresh; total refresh_calls={resolver.refresh_calls}, "
            "expected 1 (initial pre-op refresh that raised KI)"
        )

    def test_recorder_handles_second_ctrl_c_during_flush(self):
        """收尾分支里 resolve 再被第二次 Ctrl+C 打断仍能走到 capture.stop。

        - 主循环：op_1 之后的 refresh（第 2 次 refresh 调用）抛 KI →
          stop=True 进入收尾。
        - 收尾分支：第一个尾部 op 的 resolve（第 2 次 resolve 调用）抛 KI →
          break 收尾循环。
        - 关键不变量：
            - 不向上抛 KeyboardInterrupt
            - capture.stop() 被调用 + 返回 OperationSequence（**永远**给上游
              ``record_one_device`` 一份可落盘的序列）
        """
        ops = [_ctrlc_op(1), _ctrlc_op(2)]
        capture = _CtrlCCapture(serial="S1", polls=[[ops[0]], [ops[1]]])
        # refresh #1 = 初始预热 (OK), refresh #2 = op_1 后 (KI)
        # resolve #1 = op_1 (OK), resolve #2 = op_2 收尾 (KI)
        resolver = _CtrlCResolver(
            raise_on_refresh={2}, raise_on_resolve={2}, serial="S1"
        )
        profile = _fake_profile()

        seq = _ctrlc_default_recorder(capture, profile, resolver)

        assert isinstance(seq, OperationSequence)
        assert capture.stop_called is True
        # 序列保留完整 ops（capture.stop 模拟真实 EventCapture：事件已入库）
        assert seq.operations == ops

        # 主循环 + 收尾各被 KI 打断一次：refresh=2, resolve=2。
        # 收尾分支**绝不**额外调用 refresh。
        assert resolver.refresh_calls == 2
        assert resolver.resolve_calls == 2
