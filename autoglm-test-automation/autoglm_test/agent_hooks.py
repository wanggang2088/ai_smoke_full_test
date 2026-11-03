"""Agent 执行旁路：点击前校验（Tap Guard）与点完即停（Early Stop）。

runner 在每次 ``agent.run()`` 前把 PhoneAgent 实例上的 ``action_handler`` /
``model_client`` 临时换成本模块的代理，``run()`` 结束（含超时）后换回：

- Tap Guard：``execute()`` 前对 Tap / Double Tap 做一次 ``uiautomator dump`` 控件树校验，
  只在"近失点空"或"引号目标文案在屏上、却点到别处"时拦下，其余情况一律放行（fail-open）；
  被拦原因经 ``model_client`` 代理追加进下一次模型请求。
- Early Stop：``execute()`` 后用本步断言做一次限时只读探测，通过且置信度达标时
  让 Agent 结束本步；正式断言照常执行并决定步骤状态。

本模块不 import runner：dump / 探测 / 被测包登记都以可调用对象注入。
所有记账都在 ``session.lock`` 内"先判 closed 再写"，超时后的僵尸线程只透传。
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Callable

from autoglm_test import assertion as _assertion
from autoglm_test.exceptions import StepTimeoutError

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量（测试可 monkeypatch；不开放环境变量）
# ---------------------------------------------------------------------------

# dump / 探测开始前要求的剩余时间余量（秒），与 dump_timeout / PROBE_CAP 相加后比较。
HOOK_SLACK_SEC = 5.0
# 单次 Tap Guard 快照（wm size + input_method + uiautomator dump + cat）封顶秒数。
# 真机实测 Infinix X6878(volcano/Android 17)：dump 本身 3.0–3.2s、整段 3.3–4.0s；
# 设计期按 1–2s 估的 3s 会让每次都 dump_timeout，故默认 5s。
DEFAULT_DUMP_TIMEOUT = 5
MAX_XML_BYTES = 2 * 1024 * 1024
NEAR_MISS_DIAG_RATIO = 0.06
LOW_TRUST_MIN_INTERACTIVE = 3
LARGE_NODE_AREA_RATIO = 0.5
SIZE_TOLERANCE_PX = 2
SIZE_FALLBACK_RATIO = 1.03
LABEL_MAX = 20
EXPL_MAX = 60
EV_MAX = 2
TG_SEP = "__TG_SEP__"
TAP_GUARD_ACTIONS = frozenset({"Tap", "Double Tap"})
EARLY_STOP_ACTIONS = frozenset({"Tap", "Double Tap", "Long Press", "Launch", "Back", "Home"})
EARLY_STOP_MESSAGE = "[early_stop] 目标态已满足，结束本步 Agent 执行"

# §3.5 键表（metadata.tap_guard / metadata.early_stop 的唯一口径）
TAP_GUARD_SKIP_REASONS = (
    "system_bar", "dump_failed", "dump_timeout", "dump_empty", "parse_error", "too_large",
    "grace_exhausted", "low_budget", "size_mismatch", "ime_visible", "ime_unknown",
    "low_trust", "no_node", "opaque", "large_node", "blank_intent", "error",
)
TAP_GUARD_BLOCK_REASONS = ("near_miss", "target_mismatch")
TAP_GUARD_EV_VERDICTS = ("blocked", "budget_exhausted", "skipped")
EARLY_STOP_OFF_REASONS = (
    "no_assertion", "luma", "no_judge", "multi_action", "judge_is_agent_model",
    "judge_rate_limited", "probe_timeout", "grace_exhausted",
)
EARLY_STOP_SKIP_REASONS = ("low_budget", "judge_rate_limited")
TAP_GUARD_KEYS = frozenset({"n", "blk", "skip", "exh", "skip_r", "ev"})
TAP_GUARD_EV_KEYS = frozenset({"v", "r", "rel", "hint", "lbl", "note"})
EARLY_STOP_KEYS = frozenset(
    {"on", "off_r", "judge", "probes", "hit", "at", "conf", "expl", "shot", "skip_r"}
)
# 这几种停用原因不能由步骤本身/运行环境推出，值得写进 metadata
_WRITTEN_OFF_REASONS = frozenset(
    {"multi_action", "judge_is_agent_model", "judge_rate_limited", "probe_timeout", "grace_exhausted"}
)
HOOK_METADATA_KEYS = ("tap_guard", "early_stop")


@dataclass
class HookConfig:
    """单个会话的配置快照（runner 按环境变量构造，见 design §3.4）。"""

    mismatch: bool = True          # 规则 (b) 点错
    max_blocks: int = 2            # 每步拦截预算
    dump_timeout: int = DEFAULT_DUMP_TIMEOUT  # 单次 dump 封顶（秒）
    sysbar_top: float = 0.04       # 顶部系统栏带（长边比例）
    sysbar_bottom: float = 0.06    # 底部/侧边导航栏带（长边比例）
    min_conf: float = 0.8          # 早停置信度门槛（≥ MIN_BUSINESS_CONFIDENCE）
    max_probes: int = 2            # 每步探测次数上限
    probe_cap: int = 8             # 单次探测封顶（秒）
    throttle_sec: int = 60         # 限流熔断窗口（秒）
    settle_ms: int = 0             # 探测前等待（毫秒）
    grace_cap: int = 30            # 每次 run 的 hook 开销补偿上限（秒）


@dataclass
class TapGuardSnapshot:
    """一次 dump 的原始输出（runner._tap_guard_dump 返回）。"""

    wm_size_raw: str | None
    ime_raw: str | None
    xml: str
    timeout_avail: bool | None = None


@dataclass
class TapVerdict:
    """evaluate_tap 的判定结果。verdict ∈ allowed / blocked / skipped。"""

    verdict: str
    reason: str
    x: int = 0
    y: int = 0
    hint: tuple[int, int] | None = None   # 提示目标中心（像素）
    label: str = ""                       # 提示控件标签
    hit_label: str = ""                   # 被点节点标签（target_mismatch）
    literal: str | None = None            # 抽取到的目标文案


@dataclass
class ProbeResult:
    """一次早停探测的结论。status ∈ passed / failed / inconclusive / unavailable。"""

    status: str
    passed: bool | None = None
    confidence: float | None = None
    explanation: str = ""
    screenshot_path: str | None = None    # 本地实际路径（删除用）
    reason: str = ""
    shot_rel: str | None = None           # 相对输出目录的路径（写进 metadata.early_stop.shot）


@dataclass
class _GuardActionResult:
    """拦截 / 早停时返回给 PhoneAgent 的结果（只读 success/should_finish/message）。"""

    success: bool
    should_finish: bool
    message: str | None = None
    requires_confirmation: bool = False


@dataclass
class _PreResult:
    blocked: bool
    result: Any = None


# ---------------------------------------------------------------------------
# 文本规则：词表、目标文案抽取、单动作判定
# ---------------------------------------------------------------------------

_QUOTE_RE = re.compile(r'"([^"]*)"|“([^”]*)”|「([^」]*)」|『([^』]*)』|《([^》]*)》')
_DASH_RE = re.compile("[\u2010-\u2015\u2212]")
_WS_RE = re.compile(r"\s+")
# 英文词边界只认 ASCII 字母数字：中文字符在 Python 里也是 \w，
# 直接用 \b 会让「点击OK」「tap按钮」这类中英混排漏判。
_EN_LEFT = r"(?<![A-Za-z0-9_])"
_EN_RIGHT = r"(?![A-Za-z0-9_])"


def _strip_quoted(text: str) -> str:
    """删去引号/书名号括起的片段（文案内的词不算动作词）。"""
    return _QUOTE_RE.sub(" ", text)


class _WordList:
    """编译后的词表：中文子串匹配、英文整词匹配（IGNORECASE，短语内空白为 \\s+）。"""

    def __init__(self, zh: tuple[str, ...], en: tuple[str, ...], extra: tuple[str, ...] = ()):
        alts: list[str] = [re.escape(w) for w in sorted(zh, key=len, reverse=True)]
        en_sorted = sorted(en, key=len, reverse=True)
        if en_sorted:
            en_alt = "|".join(r"\s+".join(re.escape(p) for p in w.split()) for w in en_sorted)
            alts.append(f"{_EN_LEFT}(?:{en_alt}){_EN_RIGHT}")
        alts.extend(extra)
        self.pattern = re.compile("|".join(alts) if alts else r"(?!)", re.IGNORECASE)

    def findall(self, text: str) -> list[str]:
        return [m.group(0) for m in self.pattern.finditer(text or "")]

    def count(self, text: str) -> int:
        return len(self.findall(text))

    def search(self, text: str) -> bool:
        return self.pattern.search(text or "") is not None


def _compile_wordlist(zh, en, extra=()) -> _WordList:
    return _WordList(tuple(zh), tuple(en), tuple(extra))


_CLICK_ZH = ("点击", "点按", "单击", "双击", "轻触", "选择")
_CLICK_EN = ("tap", "click", "press", "select")
_OP_ZH = _CLICK_ZH + (
    "输入", "键入", "保存", "打开", "关闭", "开启", "删除", "添加", "进入", "返回",
    "勾选", "取消", "确认", "提交", "拖动", "长按",
)
_OP_EN = _CLICK_EN + ("save", "open", "close", "delete", "add", "enter", "submit")

CLICK_VERBS = _compile_wordlist(_CLICK_ZH, _CLICK_EN)
INPUT_WORDS = _compile_wordlist(("输入", "键入", "搜索", "填写"), ("type", "enter", "input", "search"))
POSITION_WORDS = _compile_wordlist(
    ("旁", "右侧", "左侧", "上方", "下方", "上面", "下面", "右边", "左边", "附近", "对应",
     "所在", "后面的", "前面的", "里的", "中的", "内的"),
    ("next to", "beside", "right of", "left of", "above", "below", "under"),
)
CONTROL_WORDS = _compile_wordlist(
    ("开关", "按钮", "图标", "勾选", "复选框", "单选"),
    ("switch", "toggle", "checkbox", "button", "icon", "radio"),
)
BLANK_WORDS = _compile_wordlist(
    ("空白", "外部", "外侧", "以外", "任意位置", "任意处", "键盘", "输入法"),
    ("blank", "outside", "anywhere", "keyboard"),
)
OP_VERBS = _compile_wordlist(_OP_ZH, _OP_EN)
SEQ_WORDS = _compile_wordlist(
    ("然后", "之后", "接着", "随后", "并且", "以及", ";", "；"),
    ("and then", "then", "after that"),
    extra=(r"再\s*(?=(?:" + "|".join(re.escape(v) for v in _OP_ZH) + "))",),
)


def normalize_label(s: Any) -> str:
    """文案规范化：NFKC → 各类连字符归一为 '-' → 去首尾空白 → 压空白 → casefold。"""
    t = unicodedata.normalize("NFKC", str(s or ""))
    t = _DASH_RE.sub("-", t)
    t = _WS_RE.sub(" ", t.strip())
    return t.casefold()


def extract_target_literal(action: Any) -> str | None:
    """从 action 抽取唯一的点击目标文案（规范化后）；任一条件不满足返回 None。"""
    text = unicodedata.normalize("NFKC", str(action or ""))
    literals: list[str] = []
    for m in _QUOTE_RE.finditer(text):
        raw = next((g for g in m.groups() if g is not None), "")
        literals.append(normalize_label(raw))
    uniq = list(dict.fromkeys(literals))
    if len(uniq) != 1:
        return None
    literal = uniq[0]
    if not 2 <= len(literal) <= 40:
        return None
    rest = _strip_quoted(text)
    if CLICK_VERBS.count(rest) > 1:
        return None
    if INPUT_WORDS.search(rest) or POSITION_WORDS.search(rest) or CONTROL_WORDS.search(rest):
        return None
    return literal


def is_single_action(action: Any) -> bool:
    """步骤是否只含一个操作动作（多动作步骤关闭早停，防假通过）。"""
    rest = _strip_quoted(unicodedata.normalize("NFKC", str(action or "")))
    if OP_VERBS.count(rest) >= 2:
        return False
    if SEQ_WORDS.search(rest):
        return False
    return True


def is_blank_intent(action: Any) -> bool:
    rest = _strip_quoted(unicodedata.normalize("NFKC", str(action or "")))
    return BLANK_WORDS.search(rest)


# ---------------------------------------------------------------------------
# 设备输出解析
# ---------------------------------------------------------------------------

_WM_OVERRIDE_RE = re.compile(r"Override size:\s*(\d+)\s*x\s*(\d+)")
_WM_PHYSICAL_RE = re.compile(r"Physical size:\s*(\d+)\s*x\s*(\d+)")
_IME_RE = re.compile(r"\b(mInputShown|mIsInputViewShown|isInputViewShown)=(true|false)\b")
_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def parse_wm_size(raw: str | None) -> tuple[int, int] | None:
    """`wm size` 输出 → (W, H)；Override 优先于 Physical；解析失败返回 None。"""
    text = raw or ""
    m = _WM_OVERRIDE_RE.search(text) or _WM_PHYSICAL_RE.search(text)
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    return (w, h) if w > 0 and h > 0 else None


def parse_ime_state(raw: str | None) -> str:
    """只取命中键自身的值：visible / hidden / unknown（同行其它字段不参与判断）。"""
    m = _IME_RE.search(raw or "")
    if not m:
        return "unknown"
    return "visible" if m.group(2) == "true" else "hidden"


def is_system_bar(x: int, y: int, w: int, h: int, top: float, bottom: float) -> bool:
    """点是否落在系统栏带内（按长边比例；横屏额外判左右两侧导航栏）。"""
    long_side = max(w, h)
    top_px = top * long_side
    bot_px = bottom * long_side
    if y < top_px or y > h - bot_px:
        return True
    if w > h and (x < bot_px or x > w - bot_px):
        return True
    return False


@dataclass
class UiNode:
    idx: int
    cls: str
    text: str
    desc: str
    rid: str
    clickable: bool
    long_clickable: bool
    checkable: bool
    focusable: bool
    scrollable: bool
    bounds: tuple[int, int, int, int] | None
    parent: int | None
    depth: int
    children: list[int] = field(default_factory=list)

    @property
    def interactive(self) -> bool:
        return (
            self.clickable or self.long_clickable or self.checkable
            or (self.focusable and not self.scrollable)
        )

    @property
    def area(self) -> int:
        if not self.bounds:
            return 0
        x1, y1, x2, y2 = self.bounds
        return max(0, x2 - x1) * max(0, y2 - y1)

    def contains(self, x: int, y: int) -> bool:
        if not self.bounds:
            return False
        x1, y1, x2, y2 = self.bounds
        return x1 <= x < x2 and y1 <= y < y2

    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bounds or (0, 0, 0, 0)
        return (x1 + x2) // 2, (y1 + y2) // 2

    def distance(self, x: int, y: int) -> float:
        x1, y1, x2, y2 = self.bounds or (0, 0, 0, 0)
        dx = max(x1 - x, 0, x - x2)
        dy = max(y1 - y, 0, y - y2)
        return math.hypot(dx, dy)


class _Skip(Exception):
    """evaluate_tap 内部的放行信号。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _attr_true(el: ET.Element, name: str) -> bool:
    return (el.get(name) or "").strip().lower() == "true"


def parse_hierarchy(raw: str | None) -> list[UiNode]:
    """解析 uiautomator dump 输出（容忍前后噪声）。失败抛 _Skip(dump_empty/too_large/parse_error)。"""
    if raw is None or not str(raw).strip():
        raise _Skip("dump_empty")
    text = str(raw)
    if len(text.encode("utf-8", "replace")) > MAX_XML_BYTES:
        raise _Skip("too_large")
    starts = [i for i in (text.find("<?xml"), text.find("<hierarchy")) if i >= 0]
    end_tag = "</hierarchy>"
    end = text.rfind(end_tag)
    if not starts or end < min(starts):
        raise _Skip("parse_error")
    body = text[min(starts):end + len(end_tag)]
    if "<!DOCTYPE" in body or "<!ENTITY" in body:
        raise _Skip("parse_error")
    try:
        root = ET.fromstring(body.encode("utf-8"))
    except ET.ParseError as exc:
        raise _Skip("parse_error") from exc
    nodes: list[UiNode] = []
    stack: list[tuple[ET.Element, int | None, int]] = [(c, None, 0) for c in reversed(list(root))]
    while stack:
        el, parent, depth = stack.pop()
        if el.tag != "node":
            stack.extend((c, parent, depth) for c in reversed(list(el)))
            continue
        m = _BOUNDS_RE.search(el.get("bounds") or "")
        bounds = tuple(int(v) for v in m.groups()) if m else None
        node = UiNode(
            idx=len(nodes), cls=el.get("class") or "", text=el.get("text") or "",
            desc=el.get("content-desc") or "", rid=el.get("resource-id") or "",
            clickable=_attr_true(el, "clickable"), long_clickable=_attr_true(el, "long-clickable"),
            checkable=_attr_true(el, "checkable"), focusable=_attr_true(el, "focusable"),
            scrollable=_attr_true(el, "scrollable"), bounds=bounds,  # type: ignore[arg-type]
            parent=parent, depth=depth,
        )
        nodes.append(node)
        if parent is not None:
            nodes[parent].children.append(node.idx)
        stack.extend((c, node.idx, depth + 1) for c in reversed(list(el)))
    return nodes


def _descendants(nodes: list[UiNode], n: UiNode):
    stack = list(reversed(n.children))
    while stack:
        child = nodes[stack.pop()]
        yield child
        stack.extend(reversed(child.children))


def _ancestors(nodes: list[UiNode], n: UiNode):
    cur = n.parent
    while cur is not None:
        yield nodes[cur]
        cur = nodes[cur].parent


def _own_labels(n: UiNode) -> tuple[str, str]:
    return n.text, n.desc


def node_label(nodes: list[UiNode], n: UiNode) -> str:
    """控件标签：自身 text/desc → 子孙第一个非空 text/desc → resource-id 末段 → 类名短名。"""
    for cand in (n, *_descendants(nodes, n)):
        for v in _own_labels(cand):
            if v and v.strip():
                return v.strip()[:LABEL_MAX]
    if n.rid:
        return n.rid.rsplit("/", 1)[-1][:LABEL_MAX]
    return (n.cls.rsplit(".", 1)[-1] if n.cls else "")[:LABEL_MAX]


_OPAQUE_ANY = ("WebView", "SurfaceView", "TextureView", "GLSurfaceView", "VideoView", "UnityPlayer")
_OPAQUE_LEAF = (
    "ComposeView", "AndroidComposeView", "FlutterView", "FlutterSurfaceView", "FlutterTextureView",
)


def _is_opaque(containing: list[UiNode]) -> bool:
    for n in containing:
        if any(k in n.cls for k in _OPAQUE_ANY):
            return True
        if not n.children and any(k in n.cls for k in _OPAQUE_LEAF):
            return True
    return False


def _label_matches(n: UiNode, literal: str) -> bool:
    return any(v and normalize_label(v) == literal for v in _own_labels(n))


def _interactive_anchor(nodes: list[UiNode], n: UiNode) -> UiNode | None:
    for cand in (n, *_ancestors(nodes, n)):
        if cand.interactive and cand.bounds:
            return cand
    return None


def _label_in_chain(nodes: list[UiNode], hit: UiNode, literal: str) -> bool:
    if _label_matches(hit, literal):
        return True
    if any(_label_matches(d, literal) for d in _descendants(nodes, hit)):
        return True
    return any(_label_matches(a, literal) for a in _ancestors(nodes, hit))


def _size_mismatch(nodes: list[UiNode], w: int, h: int, wm_size: tuple[int, int] | None) -> bool:
    if wm_size:
        big_w, big_h = wm_size
        tol = SIZE_TOLERANCE_PX

        def _close(a: int, b: int) -> bool:
            return abs(a - b) <= tol

        portrait = _close(w, big_w) and _close(h, big_h)
        landscape = _close(w, big_h) and _close(h, big_w)
        return not (portrait or landscape)
    xs = [n.bounds[2] for n in nodes if n.bounds]
    ys = [n.bounds[3] for n in nodes if n.bounds]
    if not xs:
        return False
    return max(xs) > w * SIZE_FALLBACK_RATIO or max(ys) > h * SIZE_FALLBACK_RATIO


def evaluate_tap(
    xml: str | None,
    x: int,
    y: int,
    w: int,
    h: int,
    action_text: str,
    cfg: HookConfig | None = None,
    *,
    wm_size: tuple[int, int] | None = None,
    ime: str | None = None,
) -> TapVerdict:
    """Tap Guard 纯函数判定（design §3.2 第 4–10 步）。

    ``ime`` 为 parse_ime_state 的结果；None 表示未检查（纯函数测试用）。
    任何异常都退化为 ``skipped/error``，绝不外抛。
    """
    cfg = cfg or HookConfig()
    try:
        if is_system_bar(x, y, w, h, cfg.sysbar_top, cfg.sysbar_bottom):
            raise _Skip("system_bar")
        nodes = parse_hierarchy(xml)
        if _size_mismatch(nodes, w, h, wm_size):
            raise _Skip("size_mismatch")
        if ime == "visible":
            raise _Skip("ime_visible")
        if ime == "unknown":
            raise _Skip("ime_unknown")
        inter = [n for n in nodes if n.interactive and n.bounds and n.area > 0]
        if len(inter) < LOW_TRUST_MIN_INTERACTIVE:
            raise _Skip("low_trust")
        containing = [n for n in nodes if n.contains(x, y)]
        if not containing:
            raise _Skip("no_node")
        if _is_opaque(containing):
            raise _Skip("opaque")
        smallest = min(containing, key=lambda n: (n.area, n.idx))
        if smallest.area >= LARGE_NODE_AREA_RATIO * w * h and not any(
            d.interactive for d in _descendants(nodes, smallest)
        ):
            raise _Skip("large_node")
        if is_blank_intent(action_text):
            raise _Skip("blank_intent")

        hit_cands = [n for n in containing if n.interactive]
        hit = min(hit_cands, key=lambda n: (-n.depth, n.area, n.idx)) if hit_cands else None

        literal = extract_target_literal(action_text) if cfg.mismatch else None
        if literal and hit is not None:
            targets: list[UiNode] = []
            for n in nodes:
                if _label_matches(n, literal):
                    anchor = _interactive_anchor(nodes, n)
                    if anchor is not None and anchor not in targets:
                        targets.append(anchor)
            if targets:
                if any(t.contains(x, y) for t in targets) or _label_in_chain(nodes, hit, literal):
                    return TapVerdict("allowed", "in_target", x, y, literal=literal)
                best = min(targets, key=lambda t: (t.distance(x, y), t.idx))
                return TapVerdict(
                    "blocked", "target_mismatch", x, y, hint=best.center(),
                    label=node_label(nodes, best), hit_label=node_label(nodes, hit),
                    literal=literal,
                )

        if any(n.contains(x, y) for n in inter):
            return TapVerdict("allowed", "ok", x, y, literal=literal)
        nearest = min(inter, key=lambda n: (n.distance(x, y), n.idx))
        if nearest.distance(x, y) <= NEAR_MISS_DIAG_RATIO * math.hypot(w, h):
            return TapVerdict(
                "blocked", "near_miss", x, y, hint=nearest.center(),
                label=node_label(nodes, nearest), literal=literal,
            )
        return TapVerdict("allowed", "far_from_controls", x, y, literal=literal)
    except _Skip as sk:
        return TapVerdict("skipped", sk.reason, x, y)
    except Exception:  # noqa: BLE001 - 判定自身出错 → fail-open
        logger.debug("tap_guard evaluate error", exc_info=True)
        return TapVerdict("skipped", "error", x, y)


def to_permille(px: tuple[int, int] | None, w: int, h: int) -> list[int] | None:
    if px is None or w <= 0 or h <= 0:
        return None
    return [int(round(px[0] * 1000 / w)), int(round(px[1] * 1000 / h))]


def render_note(verdict: TapVerdict, rel: list[int], hint_rel: list[int] | None) -> str:
    """拦截原因回灌提示（坐标为千分比，与模型输出同坐标系）。"""
    rx, ry = rel
    cx, cy = hint_rel or (0, 0)
    if verdict.reason == "target_mismatch":
        return (
            f"【框架提示】上一步点击({rx},{ry})落在「{verdict.hit_label}」上，而步骤目标"
            f"「{verdict.literal}」位于约({cx},{cy})，该点击未执行。请确认目标后再操作。"
        )
    return (
        f"【框架提示】上一步点击({rx},{ry})处没有可点击控件，该点击未执行。离该点最近的"
        f"可点击控件是「{verdict.label}」，中心约({cx},{cy})。请重新观察屏幕后再操作。"
    )


# ---------------------------------------------------------------------------
# 会话 / 挂接
# ---------------------------------------------------------------------------


class AgentHookSession:
    """步骤级会话：跨 _retry_on_timeout 重试、跨视觉兜底共享计数与预算。"""

    def __init__(
        self,
        *,
        step: Any = None,
        action: str = "",
        assertion: str | None = None,
        assertion_type: str = "none",
        cfg: HookConfig | None = None,
        tap_guard: bool = True,
        early_stop: bool = False,
        early_stop_off_r: str | None = None,
        judge: str | None = None,
        save_dir: Any = None,
    ) -> None:
        self.lock = threading.Lock()
        self.step = step
        self.action = action or ""
        self.assertion = assertion
        self.assertion_type = assertion_type
        self.cfg = cfg or HookConfig()
        self.save_dir = save_dir
        # Tap Guard
        self.tap_guard_on = bool(tap_guard)
        self.tg_n = 0
        self.tg_blk = 0
        self.tg_skip = 0
        self.tg_exh = 0
        self.tg_skip_r: dict[str, int] = {}
        self.tg_events: list[dict[str, Any]] = []
        # Early Stop
        self.es_on = bool(early_stop)
        self.es_off_r = early_stop_off_r
        self.es_judge = judge
        self.es_disabled = not self.es_on
        self.es_probes = 0
        self.es_hit = False
        self.es_at: int | None = None
        self.es_conf: float | None = None
        self.es_expl: str | None = None
        self.es_shot: str | None = None
        self.es_skip_r: dict[str, int] = {}
        # 缓存与统计
        self.first_dump_done = False
        self.wm_size: tuple[int, int] | None = None
        self.timeout_avail: bool | None = None
        self.actions_done = 0
        self.dump_calls = 0

    @property
    def enabled(self) -> bool:
        return self.tap_guard_on or self.es_on


def _agent_supports_hooks(agent: Any) -> bool:
    """agent 实例 __dict__ 中同时有可调用 execute 的 action_handler 与可调用 request 的 model_client。"""
    try:
        attrs = vars(agent)
    except TypeError:
        return False
    handler = attrs.get("action_handler")
    client = attrs.get("model_client")
    return (
        handler is not None and callable(getattr(handler, "execute", None))
        and client is not None and callable(getattr(client, "request", None))
    )


_unhookable_lock = threading.Lock()
_unhookable_logged = False


def note_unhookable_once() -> None:
    """不可挂接的 agent 静默降级，进程内只 info 一次（FR-A3.2）。"""
    global _unhookable_logged
    with _unhookable_lock:
        if _unhookable_logged:
            return
        _unhookable_logged = True
    logger.info("agent 不支持实例属性挂接（如 MagicMock / 非 PhoneAgent），Tap Guard / 早停不生效")


def resolve_launch_package(app: Any) -> str | None:
    """Launch 动作的应用名 → 包名（软导入 phone_agent 映射表，缺失返回 None）。"""
    if not isinstance(app, str) or not app.strip():
        return None
    try:
        from phone_agent.config.apps import APP_PACKAGES  # type: ignore
    except Exception:  # noqa: BLE001
        return None
    pkg = APP_PACKAGES.get(app) or APP_PACKAGES.get(app.strip())
    return pkg if isinstance(pkg, str) and pkg else None


class AgentHookHandle:
    """一次 ``_run_agent_with_timeout`` 调用内的代理挂接。

    dump(first_in_session, session) -> TapGuardSnapshot
    probe(handle, n) -> ProbeResult（runner 负责限时、计入 hook_spent）
    note_package(pkg, source)
    """

    def __init__(
        self,
        agent: Any,
        session: AgentHookSession,
        timeout: float,
        *,
        dump: Callable[..., TapGuardSnapshot] | None = None,
        probe: Callable[..., ProbeResult] | None = None,
        note_package: Callable[[str, str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.agent = agent
        self.session = session
        self._dump = dump
        self._probe = probe
        self._note_package = note_package
        self._clock = clock
        self.orig_action_handler = getattr(agent, "action_handler", None)
        self.orig_model_client = getattr(agent, "model_client", None)
        self.base_deadline = clock() + float(timeout)
        self.hook_spent = 0.0
        self.owner: int | None = None
        self.closed = False
        self.pending_note: str | None = None
        self._pending_event: dict[str, Any] | None = None
        self.action_proxy: _GuardedActionHandler | None = None
        self.client_proxy: _NoteInjectingModelClient | None = None
        self.installed = False

    # ---- 安装 / 卸载 -----------------------------------------------------
    def install(self) -> bool:
        try:
            self.action_proxy = _GuardedActionHandler(self.orig_action_handler, self)
            self.client_proxy = _NoteInjectingModelClient(self.orig_model_client, self)
            self.agent.action_handler = self.action_proxy
            self.agent.model_client = self.client_proxy
            self.installed = True
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("安装 Agent 代理失败，本步按未启用执行: %s", exc)
            self._restore()
            return False

    def _restore(self) -> None:
        for attr, proxy, orig in (
            ("action_handler", self.action_proxy, self.orig_action_handler),
            ("model_client", self.client_proxy, self.orig_model_client),
        ):
            if proxy is None:
                continue
            try:
                current = getattr(self.agent, attr, None)
                if current is proxy:
                    setattr(self.agent, attr, orig)
                elif current is not orig:
                    logger.warning("agent.%s 已被他人替换，卸载代理时不覆盖", attr)
            except Exception as exc:  # noqa: BLE001
                logger.warning("卸载 Agent 代理失败（%s）: %s", attr, exc)

    def close(self) -> None:
        """幂等：持锁置 closed，锁外仅当属性仍是本代理时换回原对象。"""
        with self.session.lock:
            if self.closed:
                return
            self.closed = True
        self._restore()

    def bind_current_thread(self) -> None:
        self.owner = threading.get_ident()

    def active(self) -> bool:
        return not self.closed and self.owner == threading.get_ident()


    # ---- 时间记账 ---------------------------------------------------------
    def spent(self) -> float:
        with self.session.lock:
            return self.hook_spent

    def add_spent(self, dt: float) -> None:
        with self.session.lock:
            if self.closed:
                return
            self.hook_spent += max(0.0, float(dt))

    def effective_deadline(self) -> float:
        return self.base_deadline + self.spent()

    def remaining(self) -> float:
        return self.effective_deadline() - self._clock()

    def admit(self, cost: float) -> bool:
        """宽限准入：本次最坏耗时加上已花开销不超过 grace_cap 才允许开始。"""
        return self.spent() + float(cost) <= float(self.session.cfg.grace_cap)

    # ---- Tap Guard 记账 ---------------------------------------------------
    def record_tap(
        self,
        verdict: str,
        reason: str,
        rel: list[int] | None = None,
        hint: list[int] | None = None,
        lbl: str = "",
        note_text: str | None = None,
    ) -> str | None:
        """记一次进入 Tap Guard 的点击；返回最终裁定（blocked 可能因预算转为 budget_exhausted）。

        closed 后返回 None 且不改任何状态。
        """
        s = self.session
        with s.lock:
            if self.closed:
                return None
            s.tg_n += 1
            if verdict == "blocked" and s.tg_blk >= s.cfg.max_blocks:
                verdict = "budget_exhausted"
            ev = None
            if verdict == "skipped":
                s.tg_skip += 1
                s.tg_skip_r[reason] = s.tg_skip_r.get(reason, 0) + 1
            elif verdict == "blocked":
                s.tg_blk += 1
            elif verdict == "budget_exhausted":
                s.tg_exh += 1
            if verdict in TAP_GUARD_EV_VERDICTS:
                ev = {
                    "v": verdict, "r": reason, "rel": list(rel) if rel else None,
                    "hint": list(hint) if (hint and verdict != "skipped") else None,
                    "lbl": (lbl or "")[:LABEL_MAX] if verdict != "skipped" else "",
                    "note": False,
                }
                same = sum(1 for e in s.tg_events if e["v"] == verdict)
                if same < EV_MAX:
                    s.tg_events.append(ev)
            if verdict == "blocked":
                self.pending_note = note_text
                self._pending_event = ev
            return verdict

    def inject_pending_note(self, messages: Any) -> None:
        if not self.active():
            return
        with self.session.lock:
            if self.closed or self.pending_note is None:
                return
            note, ev = self.pending_note, self._pending_event
            self.pending_note = None
            self._pending_event = None
        item = _last_text_item(messages)
        if item is None:
            logger.debug("tap_guard note: 最后一条消息无 text 项，放弃回灌")
            return
        item["text"] = f"{item.get('text') or ''}\n\n{note}"
        with self.session.lock:
            if ev is not None and not self.closed:
                ev["note"] = True


    def _skip(self, reason: str, rel: list[int] | None) -> None:
        if self.record_tap("skipped", reason, rel) is not None:
            logger.debug("tap_guard skip[%s] rel=%s | %s", reason, rel, self.session.action[:30])
        return None

    def before_execute(self, action: Any, w: Any, h: Any) -> _PreResult | None:
        """Tap Guard：只读校验；返回 blocked 结果则本次动作不下发。"""
        if not self.active():
            return None
        s = self.session
        if not s.tap_guard_on or not isinstance(action, dict):
            return None
        if action.get("_metadata") != "do" or action.get("action") not in TAP_GUARD_ACTIONS:
            return None
        if "message" in action:
            return None
        el = action.get("element")
        if not isinstance(el, (list, tuple)) or len(el) != 2:
            return None
        if not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            and 0 <= v <= 1000 for v in el
        ):
            return None
        try:
            w, h = int(w), int(h)
        except (TypeError, ValueError):
            return None
        if w <= 0 or h <= 0:
            return None
        cfg = s.cfg
        x = int(el[0] / 1000 * w)
        y = int(el[1] / 1000 * h)
        rel = [int(round(el[0])), int(round(el[1]))]
        # 判定次序固定：system_bar → grace_exhausted → low_budget → dump
        if is_system_bar(x, y, w, h, cfg.sysbar_top, cfg.sysbar_bottom):
            return self._skip("system_bar", rel)
        if not self.admit(cfg.dump_timeout):
            return self._skip("grace_exhausted", rel)
        if self.remaining() < cfg.dump_timeout + HOOK_SLACK_SEC:
            return self._skip("low_budget", rel)
        if self._dump is None:
            return self._skip("dump_failed", rel)
        first = not s.first_dump_done
        snap: TapGuardSnapshot | None = None
        reason = None
        with s.lock:
            s.dump_calls += 1
        t0 = self._clock()
        try:
            snap = self._dump(first, s)
        except StepTimeoutError:
            reason = "dump_timeout"
        except Exception:  # noqa: BLE001 - dump 失败 → fail-open
            reason = "dump_failed"
        finally:
            self.add_spent(self._clock() - t0)
        if reason is not None or snap is None:
            return self._skip(reason or "dump_failed", rel)
        if first:
            with s.lock:
                s.first_dump_done = True
                s.timeout_avail = snap.timeout_avail
                s.wm_size = parse_wm_size(snap.wm_size_raw)
        verdict = evaluate_tap(
            snap.xml, x, y, w, h, s.action, cfg,
            wm_size=s.wm_size, ime=parse_ime_state(snap.ime_raw),
        )
        if verdict.verdict == "skipped":
            return self._skip(verdict.reason, rel)
        if verdict.verdict != "blocked":
            self.record_tap("allowed", verdict.reason, rel)
            return None
        hint_rel = to_permille(verdict.hint, w, h)
        note = render_note(verdict, rel, hint_rel)
        final = self.record_tap("blocked", verdict.reason, rel, hint_rel, verdict.label, note)
        act = s.action[:30]
        if final == "blocked":
            hx, hy = hint_rel or (0, 0)
            print(
                f"🛡️ 点击拦截[{verdict.reason}] ({rel[0]},{rel[1]})‰ → 最近可点「{verdict.label}」"
                f"({hx},{hy})‰ | {act}"
            )
            return _PreResult(True, _GuardActionResult(False, False, note))
        if final == "budget_exhausted":
            print(f"🛡️ 点击放行[预算耗尽] ({rel[0]},{rel[1]})‰ | {act}")
        return None


    # ---- Early Stop 记账 --------------------------------------------------
    def es_disable(self, reason: str) -> None:
        with self.session.lock:
            if self.closed:
                return
            self.session.es_disabled = True
            self.session.es_off_r = reason
        logger.debug("early_stop off[%s] | %s", reason, self.session.action[:30])

    def es_skip(self, reason: str) -> None:
        with self.session.lock:
            if self.closed:
                return
            r = self.session.es_skip_r
            r[reason] = r.get(reason, 0) + 1
        logger.debug("early_stop skip[%s] | %s", reason, self.session.action[:30])

    def _es_admit_probe(self) -> int | None:
        s = self.session
        cfg = s.cfg
        with s.lock:
            if self.closed or s.es_disabled or not s.es_on or s.es_probes >= cfg.max_probes:
                return None
        if not self.admit(cfg.probe_cap):
            self.es_disable("grace_exhausted")
            return None
        if self.remaining() < cfg.probe_cap + HOOK_SLACK_SEC:
            self.es_skip("low_budget")
            return None
        if s.es_judge == "visual" and _assertion.judge_throttled_within(cfg.throttle_sec):
            self.es_skip("judge_rate_limited")
            return None
        with s.lock:
            if self.closed or s.es_disabled:
                return None
            s.es_probes += 1
            return s.es_probes

    def _es_record_hit(self, at: int, pr: ProbeResult) -> bool:
        s = self.session
        with s.lock:
            if self.closed:
                return False
            s.es_hit = True
            s.es_disabled = True
            s.es_at = at
            conf = pr.confidence
            s.es_conf = round(float(conf), 3) if isinstance(conf, (int, float)) else None
            s.es_expl = (pr.explanation or "")[:EXPL_MAX]
            s.es_shot = pr.shot_rel or pr.screenshot_path
            return True

    def after_execute(self, action: Any, res: Any) -> Any:
        """inner 执行后：登记 Launch 包名、早停探测。异常由代理兜底返回 inner 原结果。"""
        if not self.active():
            return res
        s = self.session
        with s.lock:
            if self.closed:
                return res
            s.actions_done += 1
            at = s.actions_done
        if not isinstance(action, dict) or action.get("_metadata") != "do":
            return res
        name = action.get("action")
        success = getattr(res, "success", None) is True
        if name == "Launch" and success and self._note_package is not None:
            pkg = resolve_launch_package(action.get("app"))
            if pkg:
                self._note_package(pkg, "agent_launch")
        if name not in EARLY_STOP_ACTIONS or not success or getattr(res, "should_finish", False):
            return res
        if self._probe is None:
            return res
        n = self._es_admit_probe()
        if n is None:
            return res
        pr = self._probe(self, n)
        if not self.active():
            _remove_quietly(getattr(pr, "screenshot_path", None))
            return res
        if getattr(pr, "status", None) == "passed" and self._es_record_hit(at, pr):
            conf = s.es_conf if s.es_conf is not None else pr.confidence
            print(
                f"⏹️ 点完即停 conf={conf} 第{at}个动作后目标态已满足 | {s.action[:30]} → "
                f"{(s.assertion or '')[:40]}"
            )
            return _finish_result(res)
        return res



def _remove_quietly(path: Any) -> None:
    if not path:
        return
    try:
        os.remove(path)
    except OSError:
        logger.debug("删除探测截图失败: %s", path)


def _finish_result(res: Any) -> Any:
    if dataclasses.is_dataclass(res) and not isinstance(res, type):
        try:
            return dataclasses.replace(res, should_finish=True, message=EARLY_STOP_MESSAGE)
        except Exception:  # noqa: BLE001
            pass
    return _GuardActionResult(True, True, EARLY_STOP_MESSAGE)


def _last_text_item(messages: Any) -> dict[str, Any] | None:
    if not isinstance(messages, list) or not messages:
        return None
    last = messages[-1]
    content = last.get("content") if isinstance(last, dict) else None
    if not isinstance(content, list):
        return None
    for item in reversed(content):
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
            return item
    return None


class _GuardedActionHandler:
    """action_handler 代理：前处理 try / inner 不包 try / 后处理 try（失败返回 inner 原结果）。"""

    def __init__(self, inner: Any, handle: AgentHookHandle) -> None:
        self._inner = inner
        self._handle = handle

    def __getattr__(self, name: str) -> Any:
        inner = self.__dict__.get("_inner")
        if inner is None:
            raise AttributeError(name)
        return getattr(inner, name)

    def execute(self, action, screen_width, screen_height):
        pre = None
        try:
            pre = self._handle.before_execute(action, screen_width, screen_height)
        except Exception as exc:  # noqa: BLE001 - 前处理失败 → 当作未启用
            logger.warning("Tap Guard 前处理异常，本次按未启用放行: %s", exc)
            pre = None
        if pre is not None and pre.blocked:
            return pre.result
        res = self._inner.execute(action, screen_width, screen_height)
        try:
            return self._handle.after_execute(action, res)
        except Exception as exc:  # noqa: BLE001 - 后处理失败 → 返回 inner 原结果，绝不重放
            logger.warning("Agent 动作后处理异常，返回原结果: %s", exc)
            return res


class _NoteInjectingModelClient:
    """model_client 代理：只有"注入提示"在 try 内，inner.request 在 try 外调用一次。"""

    def __init__(self, inner: Any, handle: AgentHookHandle) -> None:
        self._inner = inner
        self._handle = handle

    def __getattr__(self, name: str) -> Any:
        inner = self.__dict__.get("_inner")
        if inner is None:
            raise AttributeError(name)
        return getattr(inner, name)

    def request(self, messages):
        try:
            self._handle.inject_pending_note(messages)
        except Exception as exc:  # noqa: BLE001
            logger.warning("拦截提示回灌异常，本次不回灌: %s", exc)
        return self._inner.request(messages)


# ---------------------------------------------------------------------------
# 停止标志 + 模型请求遥测（常驻底层代理，不受 Tap Guard / 早停开关影响）
# ---------------------------------------------------------------------------
#
# 为什么要常驻在最底层：PhoneAgent 没有 cancel/stop，Python 线程也杀不掉。步骤超时后
# 旧线程仍会在 `while _step_count < max_steps` 里继续截图、调模型、点手机；重试前的
# agent.reset() 还会把 _step_count 清零，旧线程等于又拿到一整轮预算。
#
# 每轮必经 model_client.request 与 action_handler.execute，所以在这两处检查标志即可
# 让旧线程在"当前这一轮"结束后退出。标志按**线程**绑定（threading.local）：runner 每次
# 起线程都给一个新的 Event，新执行不会被旧标志误停。
#
# 叠放顺序：AgentHookHandle 安装时把"当前属性"记为 orig、卸载时换回 orig，因此只要
# 先装本代理、再装 Tap Guard 代理，Tap Guard 卸载后属性落回本代理，旧线程依然经过检查。

STOP_WAIT_DEFAULT = 15.0   # 置位后等待旧线程退出的秒数（受 grace_cap 约束）

_stop_tls = threading.local()


class AgentStopRequested(Exception):
    """步骤已超时、runner 要求本线程的 Agent 循环停下（不再调模型、不再执行动作）。"""


def bind_stop_event(event: threading.Event | None) -> None:
    """在 Agent 工作线程内绑定本次执行的停止标志（None 解绑）。"""
    _stop_tls.event = event


def stop_requested() -> bool:
    ev = getattr(_stop_tls, "event", None)
    return ev is not None and ev.is_set()


def _check_stop(where: str) -> None:
    if stop_requested():
        raise AgentStopRequested(f"步骤已超时，停止 Agent 循环（{where}）")


def _safe_host(inner: Any) -> str | None:
    """取模型服务 host（不含 userinfo/路径），取不到返回 None。"""
    try:
        from urllib.parse import urlsplit

        base = getattr(getattr(inner, "config", None), "base_url", None)
        if not isinstance(base, str) or not base:
            return None
        return urlsplit(base).hostname
    except Exception:  # noqa: BLE001
        return None


class _StopGuardModelClient:
    """model_client 底层代理：请求前后检查停止标志，并记录每次请求的耗时遥测。"""

    def __init__(self, inner: Any, agent: Any, telemetry: Callable[[], Any]) -> None:
        self._inner = inner
        self._agent = agent
        self._telemetry = telemetry

    def __getattr__(self, name: str) -> Any:
        inner = self.__dict__.get("_inner")
        if inner is None:
            raise AttributeError(name)
        return getattr(inner, name)

    def _begin(self) -> tuple[Any, Any]:
        try:
            tel = self._telemetry()
            if tel is None:
                return None, None
            rnd = getattr(self._agent, "step_count", None)
            rec = tel.begin_model_request(
                round_index=rnd if isinstance(rnd, int) else None,
                host=_safe_host(self._inner),
            )
            return tel, rec
        except Exception as exc:  # noqa: BLE001 - 遥测失败绝不影响执行
            logger.debug("模型请求遥测登记失败: %s", exc)
            return None, None

    @staticmethod
    def _end(tel: Any, rec: Any, *, error_type: str | None, resp: Any = None) -> None:
        if tel is None or rec is None:
            return
        try:
            ttfb = getattr(resp, "time_to_first_token", None) if resp is not None else None
            tel.end_model_request(
                rec, error_type=error_type,
                ttfb=ttfb if isinstance(ttfb, (int, float)) else None,
            )
            if error_type is None:
                tel.enter_phase("response_parse")
        except Exception as exc:  # noqa: BLE001
            logger.debug("模型请求遥测补全失败: %s", exc)

    def request(self, messages):
        _check_stop("model_request")
        tel, rec = self._begin()
        try:
            resp = self._inner.request(messages)
        except BaseException as exc:
            self._end(tel, rec, error_type=type(exc).__name__)
            raise
        self._end(tel, rec, error_type=None, resp=resp)
        # 请求期间被置位：模型已返回也不再往下执行动作
        _check_stop("model_response")
        return resp


class _StopGuardActionHandler:
    """action_handler 底层代理：动作下发前检查停止标志，并记录动作阶段耗时。"""

    def __init__(self, inner: Any, agent: Any, telemetry: Callable[[], Any]) -> None:
        self._inner = inner
        self._agent = agent
        self._telemetry = telemetry

    def __getattr__(self, name: str) -> Any:
        inner = self.__dict__.get("_inner")
        if inner is None:
            raise AttributeError(name)
        return getattr(inner, name)

    def execute(self, action, screen_width, screen_height):
        _check_stop("action")
        tel = None
        start = time.time()
        try:
            tel = self._telemetry()
            if tel is not None:
                tel.enter_phase("adb_action")
        except Exception as exc:  # noqa: BLE001
            logger.debug("动作阶段遥测登记失败: %s", exc)
            tel = None
        error_type: str | None = None
        try:
            return self._inner.execute(action, screen_width, screen_height)
        except BaseException as exc:
            error_type = type(exc).__name__
            raise
        finally:
            if tel is not None:
                try:
                    rnd = getattr(self._agent, "step_count", None)
                    rnd = rnd if isinstance(rnd, int) else 0
                    tel.record_phase(
                        phase="adb_action", round_index=rnd,
                        start_ts=start, end_ts=time.time(),
                    )
                    kind = action.get("action") if isinstance(action, dict) else None
                    if kind is None and isinstance(action, dict):
                        kind = action.get("_metadata")
                    tel.record_action_result(
                        round_index=rnd,
                        action_summary=str(kind)[:40] if kind is not None else None,
                        error_type=error_type,
                    )
                    tel.enter_phase("screenshot")
                except Exception as exc:  # noqa: BLE001
                    logger.debug("动作阶段遥测补全失败: %s", exc)


def uninstall_stop_guard(agent: Any) -> None:
    """把本代理换回原对象（仅当属性仍是本代理时）；runner 在没有存活的旧线程时调用。"""
    try:
        attrs = vars(agent)
    except TypeError:
        return
    for attr, cls in (
        ("model_client", _StopGuardModelClient), ("action_handler", _StopGuardActionHandler),
    ):
        cur = attrs.get(attr)
        if isinstance(cur, cls):
            try:
                setattr(agent, attr, cur.__dict__["_inner"])
            except Exception as exc:  # noqa: BLE001
                logger.debug("卸载停止标志代理失败（%s）: %s", attr, exc)


def install_stop_guard(agent: Any, telemetry: Callable[[], Any]) -> bool:
    """给 agent 常驻安装停止标志 + 遥测代理（幂等）；不可挂接或已有其它代理时返回 False。

    返回 True 表示当前 agent 的两处入口都经过本代理（含之前已装好的情况）。
    """
    try:
        if not _agent_supports_hooks(agent):
            return False
        client = agent.model_client
        handler = agent.action_handler
        if isinstance(client, _StopGuardModelClient) and isinstance(
            handler, _StopGuardActionHandler
        ):
            return True
        # 已被其它代理包着（如 Tap Guard 代理未卸载）时不叠加，避免卸载顺序错乱
        if isinstance(client, (_NoteInjectingModelClient, _StopGuardModelClient)) or isinstance(
            handler, (_GuardedActionHandler, _StopGuardActionHandler)
        ):
            return False
        agent.model_client = _StopGuardModelClient(client, agent, telemetry)
        agent.action_handler = _StopGuardActionHandler(handler, agent, telemetry)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("安装停止标志代理失败: %s", exc)
        return False



# ---------------------------------------------------------------------------
# 序列化（§3.5 键表唯一入口）、汇总日志、体积裁剪
# ---------------------------------------------------------------------------


def session_to_metadata(session: AgentHookSession | None) -> dict[str, Any]:
    """会话 → {"tap_guard": …, "early_stop": …}；只在"有事可记"时写对应子键。"""
    if session is None:
        return {}
    out: dict[str, Any] = {}
    with session.lock:
        if session.tg_blk + session.tg_skip + session.tg_exh > 0:
            events: list[dict[str, Any]] = []
            for verdict in TAP_GUARD_EV_VERDICTS:
                events.extend(dict(e) for e in session.tg_events if e["v"] == verdict)
            out["tap_guard"] = {
                "n": session.tg_n,
                "blk": session.tg_blk,
                "skip": session.tg_skip,
                "exh": session.tg_exh,
                "skip_r": dict(session.tg_skip_r),
                "ev": events[:EV_MAX],
            }
        if session.es_hit or session.es_off_r in _WRITTEN_OFF_REASONS or session.es_skip_r:
            es: dict[str, Any] = {
                "on": session.es_on,
                "off_r": session.es_off_r,
                "judge": session.es_judge,
                "probes": session.es_probes,
                "hit": session.es_hit,
                "skip_r": dict(session.es_skip_r),
            }
            if session.es_hit:
                es["at"] = session.es_at
                es["conf"] = session.es_conf
                es["expl"] = session.es_expl or ""
                es["shot"] = session.es_shot
            out["early_stop"] = es
    return out


def log_session_summary(session: AgentHookSession | None, meta: dict[str, Any]) -> None:
    """会话末汇总一条 INFO（仅当子键会被写入时）。"""
    if session is None or not meta:
        return
    logger.info(
        "tap_guard: n=%d blk=%d exh=%d skip_r=%s | early_stop: on=%s hit=%s probes=%d off_r=%s | %s",
        session.tg_n, session.tg_blk, session.tg_exh, dict(session.tg_skip_r),
        session.es_on, session.es_hit, session.es_probes, session.es_off_r,
        session.action[:30],
    )


def compact_json_bytes(obj: Any) -> int:
    """紧凑 UTF-8 JSON 字节数（与 report.json 体积口径一致的度量函数）。"""
    return len(
        json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    )


def _hook_md(sr: Any) -> dict[str, Any] | None:
    md = getattr(sr, "metadata", None)
    return md if isinstance(md, dict) else None


def hook_metadata_bytes(step_results: Any) -> int:
    """所有步骤 metadata 中 tap_guard / early_stop 子键的紧凑字节数之和。"""
    total = 0
    for sr in step_results or []:
        md = _hook_md(sr)
        if not md:
            continue
        sub = {k: md[k] for k in HOOK_METADATA_KEYS if k in md}
        if sub:
            total += compact_json_bytes(sub)
    return total


def _drop_key(sr: Any, key: str) -> None:
    md = _hook_md(sr)
    if md is None or key not in md:
        return
    del md[key]
    if not md:
        sr.metadata = None


def trim_case_hook_metadata(step_results: Any, budget: int) -> int:
    """把用例内 tap_guard / early_stop 明细裁到 ``budget`` 字节以内，返回裁剪后字节数。

    顺序（§3.5，各阶段内从后往前逐步处理、达标即停）：
      1. 去掉只有 skipped 的 tap_guard（blk==0 且 exh==0）；
      2. 去掉未触发早停（hit 为假）的 early_stop 停用记录；
      3. 剩余 ev 截成 1 条、expl 截成 30 字；
      4. 仍超出则从后往前删除整个子键。
    扁平字段 tap_guard_blocked / early_stopped 不受影响。永不抛异常。
    """
    try:
        srs = [sr for sr in (step_results or []) if _hook_md(sr) is not None]
        limit = max(0, int(budget or 0))

        def over() -> bool:
            return hook_metadata_bytes(srs) > limit

        if not over():
            return hook_metadata_bytes(srs)
        for sr in reversed(srs):
            if not over():
                break
            tg = (_hook_md(sr) or {}).get("tap_guard")
            if isinstance(tg, dict) and not tg.get("blk") and not tg.get("exh"):
                _drop_key(sr, "tap_guard")
        for sr in reversed(srs):
            if not over():
                break
            es = (_hook_md(sr) or {}).get("early_stop")
            if isinstance(es, dict) and not es.get("hit"):
                _drop_key(sr, "early_stop")
        for sr in reversed(srs):
            if not over():
                break
            md = _hook_md(sr) or {}
            tg = md.get("tap_guard")
            if isinstance(tg, dict) and isinstance(tg.get("ev"), list):
                tg["ev"] = tg["ev"][:1]
            es = md.get("early_stop")
            if isinstance(es, dict) and isinstance(es.get("expl"), str):
                es["expl"] = es["expl"][:30]
        for sr in reversed(srs):
            for key in ("early_stop", "tap_guard"):
                if not over():
                    break
                _drop_key(sr, key)
        return hook_metadata_bytes(srs)
    except Exception:  # noqa: BLE001
        logger.debug("trim_case_hook_metadata 失败", exc_info=True)
        return 0
