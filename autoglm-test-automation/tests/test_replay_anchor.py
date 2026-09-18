"""replay_anchor（坐标落点校验 + 自愈）的单测。

**为什么需要这个能力**（背景写在这里，免得以后有人觉得多余把它删掉）：
比例坐标只做到「分辨率无关」，做不到「布局无关」。真机实测 Launcher 图标风格页的
风格行会随「当前选中项」整体平移 0.182，而相邻项间距只有 0.212 —— 等于错开一整格：

    当前选中 Classic : Classic=0.167 Drak=0.379 Glass=0.591 Colorful=0.803 More=0.957
    当前选中 其它    : Classic=0.043 Drak=0.197 Glass=0.409 Colorful=0.621 More=0.833

于是同一个写死的比例 0.803，在选中 Classic 时点中 Colorful、在选中 Drak 时却落到
More 上（跳主题商店 → Network request failed）。线上跑挂过一次，耗时 342.9s，
且视觉兜底 AI 找不到目标后满屏滚动、跑进了系统 Display & Brightness 页，
把后续所有基于坐标的步骤一起带崩。

replay_anchor 在点之前 dump 一次控件树校验落点：命中就按用例坐标点、没命中就自愈到
控件真实中心、控件不存在就直接抛错（**不交给视觉兜底**）。
"""
from __future__ import annotations

import pytest

from autoglm_test.loader import SuiteLoadError, TestCaseLoader
from autoglm_test.models import RunnerConfig
from autoglm_test.runner import TestRunner


# --------------------------------------------------------------------------
# 构造 XML 片段：模拟风格行两种平移状态
# --------------------------------------------------------------------------
def _node(text: str, x1: int, y1: int, x2: int, y2: int, rid: str = "") -> str:
    return (
        f'<node text="{text}" resource-id="{rid}" class="android.widget.TextView" '
        f'clickable="false" bounds="[{x1},{y1}][{x2},{y2}]" />'
    )


# 屏 1208x2644。未平移态（当前选中 Classic）：Classic 中心 x=202
XML_UNSHIFTED = (
    '<?xml version="1.0"?><hierarchy>'
    + _node("Classic", 81, 1429, 323, 1476)
    + _node("Drak", 337, 1429, 579, 1476)
    + _node("Glass", 593, 1429, 835, 1476)
    + _node("Colorful", 849, 1429, 1091, 1476)
    + _node("More", 1105, 1429, 1208, 1476)
    + '<node text="" resource-id="com.transsion.launcher3:id/seekBar" '
      'bounds="[54,1640][1154,1740]" />'
    + "</hierarchy>"
)

# 平移态（当前选中非 Classic）：整行左移 220px，Classic 中心 x≈52
XML_SHIFTED = (
    '<?xml version="1.0"?><hierarchy>'
    + _node("Classic", 0, 1429, 103, 1476)
    + _node("Drak", 117, 1429, 359, 1476)
    + _node("Glass", 373, 1429, 615, 1476)
    + _node("Colorful", 629, 1429, 871, 1476)
    + _node("More", 885, 1429, 1127, 1476)
    + '<node text="" resource-id="com.transsion.launcher3:id/seekBar" '
      'bounds="[54,1420][1154,1520]" />'
    + "</hierarchy>"
)


class _FakeRunner(TestRunner):
    """只替掉 adb 出口，其余逻辑真跑。"""

    def __init__(self, xml: str):
        cfg = RunnerConfig(output_dir="/tmp/_t", max_retries=0, device_id="X")
        super().__init__(
            config=cfg, agent=None, assertion_checker=None,
            screenshot_manager=None, screen_record_manager=None,
        )
        self._xml = xml
        self.calls: list[list[str]] = []

    def _get_screen_size(self, timeout, action):
        return 1208, 2644

    def _adb_run(self, args, timeout, action):
        self.calls.append(list(args))
        if len(args) >= 2 and "uiautomator dump" in args[1]:
            return self._xml
        return ""

    def taps(self):
        return [c for c in self.calls if "tap" in c]

    def swipes(self):
        return [c for c in self.calls if "swipe" in c]


# --------------------------------------------------------------------------
# 解析层
# --------------------------------------------------------------------------
class TestAnchorParsing:
    def _parse(self, raw, ratio=None, swipe=None):
        return TestCaseLoader()._parse_replay_anchor(raw, ratio, swipe)

    def test_none_returns_none(self):
        assert self._parse(None) is None

    @pytest.mark.parametrize("raw", ["text=Classic", "id=seekBar", " text=A "])
    def test_valid_forms(self, raw):
        assert self._parse(raw, ratio=[0.5, 0.5]) == raw.strip()

    @pytest.mark.parametrize(
        "raw", ["Classic", "text=", "=Classic", "cls=Classic", "", "   ", 123]
    )
    def test_invalid_forms_rejected(self, raw):
        with pytest.raises(SuiteLoadError):
            self._parse(raw, ratio=[0.5, 0.5])

    def test_anchor_without_any_coordinate_is_rejected(self):
        """只写 anchor 不写坐标是无意义配置，必须报错而不是静默忽略。"""
        with pytest.raises(SuiteLoadError, match="只能与 replay_ratio"):
            self._parse("text=Classic", ratio=None, swipe=None)

    def test_anchor_with_swipe_ok(self):
        assert self._parse("id=seekBar", swipe=[0.1, 0.2, 0.3, 0.2]) == "id=seekBar"


# --------------------------------------------------------------------------
# 控件定位
# --------------------------------------------------------------------------
class TestFindAnchorCandidates:
    def test_text_exact_match(self):
        got = TestRunner._find_anchor_candidates(XML_UNSHIFTED, "text", "Classic")
        assert got == [(81, 1429, 323, 1476)]

    def test_text_no_substring_match(self):
        """不做包含匹配：Classic 不该命中 'Classic Mode'，选错控件比找不到更难查。"""
        xml = '<hierarchy>' + _node("Classic Mode", 0, 0, 10, 10) + '</hierarchy>'
        assert TestRunner._find_anchor_candidates(xml, "text", "Classic") == []

    def test_content_desc_fallback(self):
        xml = (
            '<hierarchy><node text="" content-desc="Settings" '
            'bounds="[10,20][30,40]" /></hierarchy>'
        )
        assert TestRunner._find_anchor_candidates(xml, "text", "Settings") == [
            (10, 20, 30, 40)
        ]

    def test_text_wins_over_content_desc(self):
        xml = (
            '<hierarchy>'
            '<node text="" content-desc="X" bounds="[0,0][1,1]" />'
            '<node text="X" bounds="[5,5][9,9]" />'
            '</hierarchy>'
        )
        assert TestRunner._find_anchor_candidates(xml, "text", "X") == [(5, 5, 9, 9)]

    def test_id_matches_suffix_not_full_package(self):
        """用例只写 id 后缀：全包名前缀随 applicationId 变，写全会在换品牌时失效。"""
        got = TestRunner._find_anchor_candidates(XML_UNSHIFTED, "id", "seekBar")
        assert got == [(54, 1640, 1154, 1740)]

    def test_id_partial_suffix_not_matched(self):
        assert TestRunner._find_anchor_candidates(XML_UNSHIFTED, "id", "seek") == []

    def test_missing_returns_empty(self):
        assert TestRunner._find_anchor_candidates(XML_UNSHIFTED, "text", "Nope") == []

    def test_empty_xml_returns_empty(self):
        assert TestRunner._find_anchor_candidates("", "text", "Classic") == []

    def test_negative_bounds_parsed(self):
        """列表横向滚动后左侧项的 bounds 会是负数，不能被正则漏掉。"""
        xml = '<hierarchy><node text="A" bounds="[-40,10][60,50]" /></hierarchy>'
        assert TestRunner._find_anchor_candidates(xml, "text", "A") == [
            (-40, 10, 60, 50)
        ]


# --------------------------------------------------------------------------
# 跨 OS 文案差异：`|` 多候选锚点
#
# 实测背景：Icon Style 的深色风格在 xos 上写作 "Drak"（厂商笔误），
# 在 hios(LK7k) 上是 "Dark"。单值锚点在另一机型必然落空 → 退回 replay_ratio,
# 而两机该行 yr 差 80px，恰好点到下方分隔线上（settings 键值不变、断言判否）。
# --------------------------------------------------------------------------
class TestMultiValueAnchor:
    def test_matches_either_spelling(self):
        for spelling in ("Drak", "Dark"):
            xml = '<hierarchy>' + _node(spelling, 10, 20, 30, 40) + '</hierarchy>'
            assert TestRunner._find_anchor_candidates(
                xml, "text", "Drak|Dark"
            ) == [(10, 20, 30, 40)], f"{spelling} 应被 Drak|Dark 命中"

    def test_still_exact_not_substring(self):
        """多候选不放宽成包含匹配，否则 'Dark Theme Settings' 会被误命中。"""
        xml = '<hierarchy>' + _node("Dark Theme Settings", 0, 0, 10, 10) + '</hierarchy>'
        assert TestRunner._find_anchor_candidates(xml, "text", "Drak|Dark") == []

    def test_collects_all_matching_candidates(self):
        xml = (
            '<hierarchy>'
            + _node("Drak", 0, 0, 10, 10)
            + _node("Dark", 20, 20, 30, 30)
            + '</hierarchy>'
        )
        assert TestRunner._find_anchor_candidates(xml, "text", "Drak|Dark") == [
            (0, 0, 10, 10), (20, 20, 30, 30)
        ]

    def test_single_value_behaviour_unchanged(self):
        """不含 `|` 时行为与改动前一致（向后兼容）。"""
        got = TestRunner._find_anchor_candidates(XML_UNSHIFTED, "text", "Classic")
        assert got == [(81, 1429, 323, 1476)]

    def test_whitespace_around_separator_tolerated(self):
        xml = '<hierarchy>' + _node("Dark", 1, 2, 3, 4) + '</hierarchy>'
        assert TestRunner._find_anchor_candidates(
            xml, "text", "Drak | Dark"
        ) == [(1, 2, 3, 4)]

    def test_id_multi_value(self):
        xml = (
            '<hierarchy><node resource-id="com.x/shape_list_item_view" '
            'bounds="[1,2][3,4]" /></hierarchy>'
        )
        assert TestRunner._find_anchor_candidates(
            xml, "id", "icon_shape_item|shape_list_item_view"
        ) == [(1, 2, 3, 4)]

    def test_content_desc_multi_value(self):
        xml = (
            '<hierarchy><node text="" content-desc="Customize" '
            'bounds="[7,8][9,10]" /></hierarchy>'
        )
        assert TestRunner._find_anchor_candidates(
            xml, "text", "Customise|Customize"
        ) == [(7, 8, 9, 10)]


# --------------------------------------------------------------------------
# tap：校验通过 / 自愈 / 抛错
# --------------------------------------------------------------------------
class TestReplayTapWithAnchor:
    def test_hit_uses_authored_ratio(self):
        """比例点落在锚点内 → 按用例写的坐标点，不改动。"""
        r = _FakeRunner(XML_UNSHIFTED)
        r._run_replay_tap([0.167, 0.549], 20, "点 Classic", "text=Classic")
        # 0.167*1208=201.7→202, 0.549*2644=1451.6→1452
        assert r.taps()[-1][-2:] == ["202", "1452"]

    def test_miss_heals_to_anchor_center(self):
        """行平移后比例点落到隔壁 → 自愈到 Classic 真实中心 (51,1452)，而不是盲点。"""
        r = _FakeRunner(XML_SHIFTED)
        r._run_replay_tap([0.167, 0.549], 20, "点 Classic", "text=Classic")
        x, y = int(r.taps()[-1][-2]), int(r.taps()[-1][-1])
        assert (x, y) == (51, 1452)
        # 关键：自愈后落点必须真的在 Classic 控件内，而不是在 Drak(117..359) 上
        assert 0 <= x <= 103

    def test_miss_would_have_hit_wrong_item_without_anchor(self):
        """反向验证 anchor 的价值：不带 anchor 时同一比例点落在 Drak 上。"""
        r = _FakeRunner(XML_SHIFTED)
        r._run_replay_tap([0.167, 0.549], 20, "点 Classic")
        x = int(r.taps()[-1][-2])
        assert 117 <= x <= 359, "无 anchor 时确实点到了 Drak，这正是线上挂掉的原因"

    def test_anchor_missing_falls_back_to_authored_coordinate(self):
        """锚点不存在 → **不抛错**，沿用用例坐标继续，把判定权交回断言 + AI 视觉兜底。

        早先实现是抛 ValueError 让该步 ERROR，但那会**跳过视觉兜底** —— 等于为了
        一个校验把框架最重要的容错能力关掉。锚点只是「坐标优先 + 视觉兜底」链路上的
        一次改进尝试，不该成为新的失败来源。
        """
        r = _FakeRunner(XML_UNSHIFTED)
        r._run_replay_tap([0.5, 0.5], 20, "点 X", "text=NotThere")
        assert r.taps()[-1][-2:] == ["604", "1322"], "应沿用用例坐标 (0.5,0.5)"

    def test_no_anchor_keeps_original_behavior(self):
        """不写 anchor 的既有用例行为完全不变（不 dump、直接点）。"""
        r = _FakeRunner(XML_UNSHIFTED)
        r._run_replay_tap([0.25, 0.5], 20, "点某处")
        assert not any("uiautomator dump" in c[1] for c in r.calls if len(c) > 1)
        assert r.taps()[-1][-2:] == ["302", "1322"]

    def test_dump_failure_falls_back_not_raise(self):
        """dump 失败（设备抖动/掉线瞬间）也只跳过校验，不把用例判成 ERROR。"""
        class _Broken(_FakeRunner):
            def _adb_run(self, args, timeout, action):
                if len(args) >= 2 and "uiautomator dump" in args[1]:
                    raise RuntimeError("device offline")
                return super()._adb_run(args, timeout, action)

        r = _Broken(XML_UNSHIFTED)
        r._run_replay_tap([0.167, 0.549], 20, "点 Classic", "text=Classic")
        assert r.taps()[-1][-2:] == ["202", "1452"], "应沿用用例坐标"


# --------------------------------------------------------------------------
# swipe：y 取控件中心、x 夹进控件范围
# --------------------------------------------------------------------------
class TestReplaySwipeWithAnchor:
    def test_y_snaps_to_anchor_center(self):
        """滑块纵向位置随整页布局漂移，y 一律取控件中心，不信用例里的 ry。"""
        r = _FakeRunner(XML_SHIFTED)      # seekBar 在 [54,1420][1154,1520] → 中心 y=1470
        r._run_replay_swipe([0.50, 0.639, 0.94, 0.639, 700], 20, "拖滑块", "id=seekBar")
        _, _, _, x1, y1, x2, y2, dur = r.swipes()[-1]
        assert (y1, y2) == ("1470", "1470")
        assert dur == "700"

    def test_x_clamped_into_anchor_range(self):
        """把 x 夹进控件横向范围：拖到端点不会落到屏幕边缘去触发系统侧滑手势。"""
        # swipe 参数位序: [shell, input, swipe, x1, y1, x2, y2, dur] → x2 在下标 5
        r = _FakeRunner(XML_UNSHIFTED)    # seekBar x 范围 54..1154
        r._run_replay_swipe([0.50, 0.639, 0.999, 0.639], 20, "拖到最右", "id=seekBar")
        assert int(r.swipes()[-1][5]) == 1154   # 0.999*1208=1207 被夹回 1154
        r2 = _FakeRunner(XML_UNSHIFTED)
        r2._run_replay_swipe([0.50, 0.639, 0.001, 0.639], 20, "拖到最左", "id=seekBar")
        assert int(r2.swipes()[-1][5]) == 54    # 0.001*1208=1 被夹回 54

    def test_x_inside_range_preserved(self):
        """本来就在控件范围内的 x 不动，保留用例表达的档位意图（如中间档）。"""
        r = _FakeRunner(XML_UNSHIFTED)
        r._run_replay_swipe([0.70, 0.639, 0.50, 0.639], 20, "拖回中间", "id=seekBar")
        x1, x2 = int(r.swipes()[-1][3]), int(r.swipes()[-1][5])
        assert (x1, x2) == (846, 604)

    def test_anchor_missing_falls_back_to_authored_coordinate(self):
        """滑块锚点找不到时同样沿用用例坐标，不抛错、不阻断视觉兜底。"""
        r = _FakeRunner(XML_UNSHIFTED)
        r._run_replay_swipe([0.5, 0.6, 0.9, 0.6, 500], 20, "拖", "id=nope")
        _, _, _, x1, y1, x2, y2, dur = r.swipes()[-1]
        assert (x1, y1, x2, y2, dur) == ("604", "1586", "1087", "1586", "500")

    def test_no_anchor_keeps_original_behavior(self):
        r = _FakeRunner(XML_UNSHIFTED)
        r._run_replay_swipe([0.50, 0.639, 0.94, 0.639, 700], 20, "拖滑块")
        _, _, _, x1, y1, x2, y2, dur = r.swipes()[-1]
        # 0.639*2644=1689.5→1690, 0.94*1208=1135.5→1136（未按锚点校正 y）
        assert (x1, y1, x2, y2, dur) == ("604", "1690", "1136", "1690", "700")


# --------------------------------------------------------------------------
# 端到端：loader → runner
# --------------------------------------------------------------------------
def test_loader_to_runner_end_to_end(tmp_path):
    yaml_text = """
suite:
  name: t
cases:
- id: SF-202608-000000-01
  name: t
  module: app-launcher
  responsibility_field: 桌面
  dept_l3: d3
  dept_l2: d2
  level: L1
  tags: [smoke]
  smoke_eligible: true
  steps:
  - action: 点击图标风格「Classic」
    replay_ratio: [0.167, 0.549]
    replay_anchor: text=Classic
    assertion: x
    timeout: 30
"""
    p = tmp_path / "c.yaml"
    p.write_text(yaml_text, encoding="utf-8")
    suite = TestCaseLoader().load_suite(str(p))
    step = suite.cases[0].steps[0]
    assert step.replay_anchor == "text=Classic"

    r = _FakeRunner(XML_SHIFTED)
    r._run_replay_tap(
        step.replay_ratio, step.timeout, step.action, step.replay_anchor
    )
    assert int(r.taps()[-1][-2]) <= 103   # 自愈到了 Classic，而非 Drak


# --------------------------------------------------------------------------
# 同名控件消歧：坐标说「大概在哪」，锚点说「是什么」
# --------------------------------------------------------------------------
# 真机实测的坑：桌面编辑态下 text=Settings 同时命中
#   · 桌面的 Settings 应用图标（y≈955，即 y_r≈0.36）
#   · 底部编辑栏的 Settings 入口（y≈2472，即 y_r≈0.935）
# 若取"第一个命中"，会点开设置 app —— 比不加校验更糟。
XML_DUP_SETTINGS = (
    '<?xml version="1.0"?><hierarchy>'
    '<node text="Settings" bounds="[882,805][1160,1106]" />'      # 桌面应用图标
    '<node text="Wallpapers" bounds="[600,2380][836,2500]" />'
    '<node text="Settings" bounds="[900,2400][1098,2540]" />'     # 编辑栏入口
    '</hierarchy>'
)


class TestAnchorDisambiguation:
    def test_all_candidates_collected(self):
        cands = TestRunner._find_anchor_candidates(XML_DUP_SETTINGS, "text", "Settings")
        assert len(cands) == 2, "同名控件必须全部收集，不能只取第一个"

    def test_picks_candidate_containing_hint(self):
        cands = TestRunner._find_anchor_candidates(XML_DUP_SETTINGS, "text", "Settings")
        # 用例坐标 (0.827,0.935) → (999,2472)，落在编辑栏那个里
        assert TestRunner._pick_anchor(cands, (999, 2472)) == (900, 2400, 1098, 2540)

    def test_picks_nearest_when_none_contains_hint(self):
        """都不包含用例坐标时取最近的，不会跨半屏跳到同名的无关控件上。"""
        cands = TestRunner._find_anchor_candidates(XML_DUP_SETTINGS, "text", "Settings")
        assert TestRunner._pick_anchor(cands, (999, 2300)) == (900, 2400, 1098, 2540)
        assert TestRunner._pick_anchor(cands, (999, 900)) == (882, 805, 1160, 1106)

    def test_tap_on_duplicated_text_hits_edit_bar_not_app_icon(self):
        r = _FakeRunner(XML_DUP_SETTINGS)
        r._run_replay_tap([0.827, 0.935], 20, "点编辑栏 Settings", "text=Settings")
        x, y = int(r.taps()[-1][-2]), int(r.taps()[-1][-1])
        assert y > 2000, "必须点编辑栏那个，不能点开桌面的 Settings 应用"

    def test_text_hits_preferred_over_content_desc(self):
        """text 有命中时不混入 content-desc 的巧合命中。"""
        xml = (
            '<hierarchy>'
            '<node text="" content-desc="X" bounds="[0,0][10,10]" />'
            '<node text="X" bounds="[500,500][600,600]" />'
            '<node text="X" bounds="[700,700][800,800]" />'
            '</hierarchy>'
        )
        cands = TestRunner._find_anchor_candidates(xml, "text", "X")
        assert cands == [(500, 500, 600, 600), (700, 700, 800, 800)]

    def test_content_desc_used_only_when_no_text_hit(self):
        xml = (
            '<hierarchy>'
            '<node text="" content-desc="X" bounds="[0,0][10,10]" />'
            '<node text="" content-desc="X" bounds="[20,20][30,30]" />'
            '</hierarchy>'
        )
        cands = TestRunner._find_anchor_candidates(xml, "text", "X")
        assert cands == [(0, 0, 10, 10), (20, 20, 30, 30)]

    def test_id_candidates_collected(self):
        xml = (
            '<hierarchy>'
            '<node resource-id="a.b:id/seekBar" bounds="[0,0][10,10]" />'
            '<node resource-id="c.d:id/seekBar" bounds="[20,20][30,30]" />'
            '</hierarchy>'
        )
        cands = TestRunner._find_anchor_candidates(xml, "id", "seekBar")
        assert len(cands) == 2

    def test_pick_without_hint_falls_back_to_first(self):
        cands = [(0, 0, 1, 1), (5, 5, 6, 6)]
        assert TestRunner._pick_anchor(cands, None) == (0, 0, 1, 1)

    def test_style_row_shift_heals_to_correct_item(self):
        """回归线上那次失败：行平移 220px 后，锚点把落点纠正回 Classic。

        不带锚点时同一比例落在 Drak 上（见 test_miss_would_have_hit_wrong_item_without_anchor），
        那次线上跑挂正是这么来的。
        """
        r = _FakeRunner(XML_SHIFTED)
        r._run_replay_tap([0.803, 0.549], 20, "点 Colorful", "text=Colorful")
        x = int(r.taps()[-1][-2])
        assert 629 <= x <= 871, "应落在平移后的 Colorful(629..871)，而不是 More(885..1127)"


# --------------------------------------------------------------------------
# 自愈位移上限：位移过大时拒绝自愈、沿用用例坐标
# --------------------------------------------------------------------------
# 真机踩过的坑：桌面编辑态那一步 dump 恰好拿到了**非编辑态**的控件树，
# `text=Settings` 只命中桌面的 Settings 应用图标（bounds [882,805][1160,1106]），
# 于是从编辑栏入口 (999,2472) 一路自愈到 (1021,955)，点开了系统设置 app，
# 断言判否 → 整条用例重试。位移 1517px = 屏幕对角线的 52%。
#
# 规则：位移 > 对角线 * 0.20 就拒绝自愈、沿用用例原坐标 ——
# 最差退回"没有锚点校验"的老行为，绝不会比不加锚点更糟。
XML_ONLY_DESKTOP_SETTINGS = (
    '<?xml version="1.0"?><hierarchy>'
    '<node text="Settings" bounds="[882,805][1160,1106]" />'   # 只有桌面应用图标
    '</hierarchy>'
)


class TestHealDistanceLimit:
    def test_far_anchor_refuses_to_heal(self):
        """唯一候选离用例坐标 52% 对角线 → 拒绝自愈，仍点用例坐标 (999,2472)。"""
        r = _FakeRunner(XML_ONLY_DESKTOP_SETTINGS)
        r._run_replay_tap([0.827, 0.935], 20, "点编辑栏 Settings", "text=Settings")
        x, y = int(r.taps()[-1][-2]), int(r.taps()[-1][-1])
        assert (x, y) == (999, 2472), "位移过大时必须沿用用例坐标，不能跳到桌面图标上"
        assert y > 2000, "绝不能点到 y≈955 的桌面 Settings 应用图标"

    def test_near_anchor_still_heals(self):
        """风格行平移只有 5.2% 对角线 → 照常自愈，上限不能把正常场景一起挡掉。"""
        r = _FakeRunner(XML_SHIFTED)
        r._run_replay_tap([0.167, 0.549], 20, "点 Classic", "text=Classic")
        assert int(r.taps()[-1][-2]) == 51

    @pytest.mark.parametrize(
        "src,dst,expected",
        [
            ((202, 1452), (51, 1452), True),      # 151px  = 5.2%  正常平移
            ((999, 2472), (1021, 955), False),    # 1517px = 52%   误命中
            ((0, 0), (581, 0), True),             # 581px  = 20.0% 边界内
            ((0, 0), (582, 0), False),            # 582px  = 20.02% 刚过界
        ],
    )
    def test_limit_boundary(self, src, dst, expected):
        assert TestRunner._heal_within_limit(src, dst, 1208, 2644) is expected

    def test_zero_size_screen_refuses(self):
        """屏幕尺寸拿不到时（异常兜底）不自愈，避免拿 0 做除数或盲跳。"""
        assert TestRunner._heal_within_limit((0, 0), (1, 1), 0, 0) is False

    def test_swipe_far_anchor_refuses_correction(self):
        """swipe 同一条规则：锚点 y 离用例 y 过远时沿用用例坐标，不吸附。"""
        xml = (
            '<hierarchy><node resource-id="a:id/seekBar" '
            'bounds="[54,200][1154,300]" /></hierarchy>'   # 控件中心 y=250
        )
        r = _FakeRunner(xml)
        r._run_replay_swipe([0.50, 0.639, 0.94, 0.639, 700], 20, "拖", "id=seekBar")
        _, _, _, x1, y1, x2, y2, _ = r.swipes()[-1]
        # 用例 y=1690，控件中心 y=250，位移 1440px=49.5% → 拒绝校正
        assert (y1, y2) == ("1690", "1690")
        assert (x1, x2) == ("604", "1136"), "拒绝校正时 x 也不夹"

    def test_swipe_near_anchor_still_corrects(self):
        r = _FakeRunner(XML_SHIFTED)   # seekBar 中心 y=1470，距用例 1690 为 220px=7.6%
        r._run_replay_swipe([0.50, 0.639, 0.94, 0.639, 700], 20, "拖", "id=seekBar")
        _, _, _, _, y1, x2, y2, _ = r.swipes()[-1]
        assert (y1, y2) == ("1470", "1470")
