"""AssertionChecker — 基于大模型视觉能力的断言校验器

利用 OpenAI 兼容的视觉语言模型 API，对屏幕截图执行自然语言断言校验。
"""

from __future__ import annotations

import json
import logging
import os
import random
import time
from typing import Any, Protocol

from autoglm_test.exceptions import AssertionCheckError
from autoglm_test.models import AssertResult

logger = logging.getLogger(__name__)

# 系统提示词：指导模型作为测试断言校验器（裁判，不执行任何操作）。
# 关键约束（针对多模态模型常见跑题/复读 + 诱导式附和）：只核对、不操作、不铺垫、
# 先写实际看到的证据再判定、不可见就别判 true、只输出一行 JSON。
_SYSTEM_PROMPT = (
    "你是一个严格但客观的测试断言校验器，只负责【看图核对】，不操作设备。\n"
    "规则：\n"
    "1) 只依据当前截图核对，不要点击/滑动/导航/打开应用，也不要输出思考过程或操作计划；\n"
    "2) 不要默认断言成立，也不要照抄断言原文；把你在截图中【实际看到的关键证据】"
    "（开关颜色/位置、是否有高亮边框、可见文字、滑块位置等）写进 explanation 字段；\n"
    "3) 开关类按实际颜色判断（蓝色/橙色=开启，灰色=关闭）；\n"
    "4) 断言里的“变为/已/不再/变成/更新为”等只描述【结果状态】，按当前截图的最终状态判断即可，"
    "不需要看到变化过程；\n"
    "5) 若某个点确实无法分辨（如发光/动画等细微视觉效果），不要硬判 false——把 confidence 降到 0.5 "
    "以下并在 explanation 注明“无法确认”，但只要其它关键证据都支持描述，仍可判 passed=true；\n"
    "6) explanation 必须与 passed 自洽：你描述的证据若满足该描述的目标状态，passed 必须为 true；"
    "只有证据与描述明确矛盾时才判 false；\n"
    "7) 【最重要】你的回复必须是【一行 JSON】，从 { 开始、到 } 结束，"
    "禁止在 JSON 之外输出任何描述、分析、结论或 markdown 代码块。\n"
    "格式：{\"passed\": true/false, \"confidence\": 0.0-1.0, \"explanation\": \"证据+依据(80字内)\"}\n"
    "示例：{\"passed\": false, \"confidence\": 0.9, \"explanation\": "
    "\"Follow System Colors 开关显示为灰色=关闭，与描述(开启)不符\"}"
)

# 视觉断言裁判默认模型与输出上限。
# 默认用【非推理型 + 付费档】视觉理解模型 glm-4.6v-flashx
# （可用环境变量 AUTOGLM_ASSERT_MODEL 覆盖），而非执行用的 autoglm-phone
# —— 后者是动作 Agent，当裁判会跑题/复读/超时。
#
# 为什么不用 glm-4.5v：它是【推理型】模型，思考过程放 reasoning_content、答案才放 content。
# 配合下方 max_tokens，思考会把额度吃光导致 content 返回【空串】→ 断言解析全线失败
# → 大面积「降级放行（需人工复核）」。
#
# 为什么不用 glm-4.6v-flash：flash 后缀是【完全免费】档，走共享池、并发配额极低，
# 多机 × 多手机并发时密集触发 429「该模型当前访问量过大」→ 断言退化/幂等前置失灵。
# flashx 是轻量高速【付费】档，有独立配额，同样非推理、直出 JSON，成本也低。
_DEFAULT_ASSERT_MODEL = "glm-4.6v-flashx"
# 断言只需输出一行 JSON（含简短证据），限制 max_tokens 防止模型啰嗦/复读把单步拖到几十秒导致超时。
# 从 400 提到 1200：给「万一被配成推理型模型」留出思考空间，避免 content 被截空
# （非推理模型只输出一行 JSON，不会真的用满，不影响耗时）。
_DEFAULT_ASSERT_MAX_TOKENS = 1200

# ---- 限流/瞬时错误自动重试（解决裁判模型 429「访问量过大」导致断言/幂等前置大面积降级）----
# 裁判模型在并发高时常返回 429（智谱 code 1305「该模型当前访问量过大」）。单次调用一遇
# 429 就抛错 → 上层降级放行（conf=0.0），更糟的是 idempotent 开关步的「幂等前置」拿不到
# 判定→保守照常执行→把已就位的 toggle 点反。这里对限流/5xx/超时做指数退避重试，让裁判
# 拿到真判定。重试次数/基准退避可用环境变量覆盖（默认 3 次、基准 1.5s、单次封顶 8s）。
_DEFAULT_ASSERT_MAX_RETRIES = 3
_DEFAULT_ASSERT_BACKOFF = 1.5
_ASSERT_BACKOFF_CAP = 8.0
# 可重试的错误特征（状态码 + 文案关键词，兼容不同 SDK 版本的异常类型，不强依赖 openai 异常类）。
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_RETRYABLE_HINTS = (
    "429", "1305", "访问量过大", "稍后再试", "请稍后", "rate limit", "ratelimit",
    "too many requests", "overload", "503", "502", "504", "timeout", "timed out",
)

# ---- 裁判限流标记（供 Agent 旁路探测熔断，不影响正式断言的重试与判定）----
# 只取 _RETRYABLE_HINTS 中的限流子集：5xx 与超时不算限流。
_RATE_LIMIT_HINTS = ("429", "1305", "访问量过大", "rate limit", "ratelimit", "too many requests")
# 最近一次观察到裁判限流的 time.monotonic()；None 表示进程内未见过。赋值即原子，无需加锁。
_last_throttle_at: float | None = None


def is_rate_limit_text(s: str) -> bool:
    """文本是否表现为裁判限流（429 / 智谱 1305 / 访问量过大 / rate limit 等）。"""
    text = str(s or "").lower()
    return any(h in text for h in _RATE_LIMIT_HINTS)


def note_judge_throttled() -> None:
    """记录一次裁判限流（进程内共享）。"""
    global _last_throttle_at
    _last_throttle_at = time.monotonic()


def judge_throttled_within(sec: float) -> bool:
    """最近 ``sec`` 秒内是否出现过裁判限流。"""
    at = _last_throttle_at
    if at is None:
        return False
    return (time.monotonic() - at) < float(sec)


class EmptyJudgeResponse(Exception):
    """裁判模型返回空内容（content 与 reasoning_content 均为空）。

    单独成类是为了**纳入退避重试**。原先这种情况不抛异常、直接返回空串，
    走到 _parse_response 才抛 AssertionCheckError —— 那时已经出了重试循环，
    于是一次空返回就把断言降级放行（confidence=0.0）。线上实测 1/5 的用例栽在这里。
    """


class TruncatedJudgeResponse(Exception):
    """裁判返回被 max_tokens 截断（finish_reason=length）且内容无法解析。

    实测见过被截断的半截 JSON（`{"passed": true, ..., "explanation": "当前界面…Google搜索`），
    侥幸能解析时不重试；解析不了就重试并临时抬高 max_tokens。
    """


# 截断重试时把 max_tokens 抬到这个上限（只在该次重试生效，不改实例配置）
_TRUNCATION_RETRY_MAX_TOKENS = 2000

# ---- 裁判模型准入（不得配成推理型）----
# 推理型模型把思考放 reasoning_content、答案放 content，max_tokens 会被思考吃光
# 导致 content 为空 → 断言大面积降级放行。这类模型**不适合**当裁判。
# 之前这条只写在注释里，线上照样配错，故做成可校验的名单。
_REASONING_MODEL_HINTS = ("glm-4.5v", "glm-4.6v-thinking", "-thinking", "-reasoner", "o1", "qwq")
# 已验证可用作裁判的非推理视觉模型前缀（仅用于提示，不做强白名单以免挡住新模型）
_KNOWN_GOOD_JUDGE_MODELS = ("glm-4.6v-flashx", "glm-4.6v-flash", "glm-4v-plus", "glm-4.1v")


def validate_assert_model(model: str) -> str | None:
    """校验裁判模型是否适合做断言判定；有问题返回可读原因，正常返回 None。

    只拦**已知会导致 content 为空**的推理型模型，不做强白名单 —— 否则新模型上线就被挡住。
    """
    name = str(model or "").strip().lower()
    if not name:
        return "未指定断言裁判模型"
    for hint in _REASONING_MODEL_HINTS:
        if hint in name:
            return (
                f"断言裁判模型 '{model}' 是推理型：思考占用 max_tokens 会让 content 返回空，"
                "导致断言大面积「无法解析→降级放行」（通过率虚高、真 bug 漏过）。"
                f"请改用非推理视觉模型，如 {_KNOWN_GOOD_JUDGE_MODELS[0]}"
                "（环境变量 AUTOGLM_ASSERT_MODEL）"
            )
    return None


def _retry_config() -> tuple[int, float]:
    """读取重试次数 / 基准退避（环境变量可覆盖，非法值回退默认）。"""
    try:
        retries = int(os.environ.get("AUTOGLM_ASSERT_MAX_RETRIES", _DEFAULT_ASSERT_MAX_RETRIES))
    except (TypeError, ValueError):
        retries = _DEFAULT_ASSERT_MAX_RETRIES
    try:
        backoff = float(os.environ.get("AUTOGLM_ASSERT_BACKOFF", _DEFAULT_ASSERT_BACKOFF))
    except (TypeError, ValueError):
        backoff = _DEFAULT_ASSERT_BACKOFF
    return max(0, retries), max(0.1, backoff)


def _is_retryable_error(exc: Exception) -> bool:
    """判断异常是否为限流 / 瞬时错误（值得退避重试）。"""
    # 空返回与截断：同属"再试一次很可能就好"的瞬时问题，必须重试而不是降级放行
    if isinstance(exc, (EmptyJudgeResponse, TruncatedJudgeResponse)):
        return True
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in _RETRYABLE_STATUS:
        return True
    text = str(exc).lower()
    return any(h.lower() in text for h in _RETRYABLE_HINTS)


class ModelClient(Protocol):
    """模型客户端协议 — 任何提供 request 方法的对象均可使用。"""

    def request(self, messages: list[dict[str, Any]]) -> Any: ...


def _clamp(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    """将 *value* 限制在 [lo, hi] 范围内。"""
    return max(lo, min(hi, value))


def _build_messages(screenshot_base64: str, assertion: str) -> list[dict[str, Any]]:
    """构建发送给视觉语言模型的消息列表。"""
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/png;base64,{screenshot_base64}",
                    },
                },
                {
                    "type": "text",
                    "text": (
                        "请核对下述描述是否与当前截图一致：把你看到的关键证据写进 explanation 字段，"
                        "无法确认的点不要判成立；只输出一行 JSON（从 { 到 }），不要输出 JSON 以外的任何文字。"
                        f"描述：{assertion}"
                    ),
                },
            ],
        },
    ]


def _coerce_bool(value: Any) -> bool:
    """把模型可能返回的 true/false/是/否/字符串等转成 bool。"""
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    return s in ("true", "1", "yes", "y", "是", "成立", "通过", "pass", "passed")


def _extract_result_dict(raw_content: str) -> dict:
    """从模型返回文本中尽量提取出 {passed, confidence, explanation} 结构。

    多模态模型（如 autoglm-phone）常返回带前导分析的自由文本，而非严格 JSON：
      "让我分析一下...{...}"、```json\n{...}\n```、甚至 "passed: true, explanation=..."。
    这里逐级降级解析，最大化容错，避免断言校验因格式问题误判为 ERROR：
      1) 直接 json.loads；
      2) 剥离 markdown 代码围栏后再试；
      3) 用括号配对从文本中截取第一个完整 {...} JSON 块再试；
      4) 正则兜底抓 passed / confidence / explanation 字段。
    全部失败抛 ValueError（由上层转 AssertionCheckError）。
    """
    import re

    text = (raw_content or "").strip()

    # 1) 直接解析
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except (json.JSONDecodeError, TypeError):
        pass

    # 2) 剥 markdown 代码围栏（```json ... ``` / ``` ... ```）
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.DOTALL | re.IGNORECASE)
    if fence:
        try:
            obj = json.loads(fence.group(1).strip())
            if isinstance(obj, dict):
                return obj
        except (json.JSONDecodeError, TypeError):
            pass

    # 3) 括号配对截取第一个完整 {...} 块
    start = text.find("{")
    if start != -1:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    candidate = text[start : i + 1]
                    try:
                        obj = json.loads(candidate)
                        if isinstance(obj, dict):
                            return obj
                    except (json.JSONDecodeError, TypeError):
                        break

    # 4) 正则兜底：从自由文本里抓 passed / confidence / explanation
    passed_m = re.search(r'"?passed"?\s*[:=]\s*(true|false|是|否|成立|不成立)', text, re.IGNORECASE)
    if passed_m:
        conf_m = re.search(r'"?confidence"?\s*[:=]\s*([0-9]*\.?[0-9]+)', text, re.IGNORECASE)
        expl_m = re.search(r'"?explanation"?\s*[:=]\s*"?(.+?)"?\s*[}\n]', text, re.IGNORECASE | re.DOTALL)
        return {
            "passed": passed_m.group(1),
            "confidence": float(conf_m.group(1)) if conf_m else 0.5,
            "explanation": (expl_m.group(1).strip() if expl_m else text[:200]),
        }

    # 5) 中文结论兜底：模型只输出自然语言描述+结论（无 JSON、无 passed 字段）时，
    #    从"与截图一致 / 不一致"等措辞识别判定。先判否定（避免"不一致"被"一致"误命中），
    #    再判肯定。这类是模型看图后的真实结论，给 0.6 置信（高于降级放行的 0），避免把真
    #    FAIL/PASS 误降级为"无法解析放行"。
    neg = re.search(
        r"(不一致|不相符|不符合|不成立|与描述不符|未(显示|出现|找到|变|成功)|没有(显示|出现|变))",
        text,
    )
    if neg:
        return {"passed": False, "confidence": 0.6, "explanation": text[:200]}
    pos = re.search(
        r"(与截图一致|与描述一致|描述与截图一致|与描述相符|完全一致|确实|相符|一致|成立)",
        text,
    )
    if pos:
        return {"passed": True, "confidence": 0.6, "explanation": text[:200]}

    raise ValueError("无法从模型返回中提取断言结果（既非 JSON 也无 passed 字段）")


def _is_parsable(raw_content: str) -> bool:
    """内容是否能提取出判定结果（用于判断截断输出是否还救得回来）。"""
    try:
        return "passed" in _extract_result_dict(raw_content)
    except (ValueError, TypeError):
        return False


def _parse_response(raw_content: str, assertion: str) -> AssertResult:
    """解析模型返回，构建 AssertResult（容错：兼容自由文本/markdown/JSON）。

    对 confidence 做 clamp 处理，确保在 [0.0, 1.0] 范围内。
    完全无法提取结果时抛出 AssertionCheckError。
    """
    # 空内容单独成一类错误：与「返回了但格式不对」区分开，否则日志里两者文案一样、
    # 无法判断是模型被截断（max_tokens/推理型）还是提示词没约束住格式。
    if not str(raw_content or "").strip():
        raise AssertionCheckError(
            "模型返回空内容（未拿到任何文本）：常见于推理型裁判模型把 max_tokens 用于思考、"
            "content 被截断为空；请确认 AUTOGLM_ASSERT_MODEL 是否为非推理模型"
            "（如 glm-4.6v-flash）或增大 max_tokens"
        )

    try:
        result = _extract_result_dict(raw_content)
    except ValueError as exc:
        raise AssertionCheckError(
            f"模型返回的断言结果无法解析: {exc}；原始内容前 200 字: {str(raw_content)[:200]}"
        ) from exc

    # passed 必须存在；confidence / explanation 缺失时给默认值（容错，不因缺字段直接 ERROR）。
    if "passed" not in result:
        raise AssertionCheckError("模型返回缺少必要字段: passed")

    try:
        confidence = _clamp(float(result.get("confidence", 0.5)))
    except (TypeError, ValueError):
        confidence = 0.5

    return AssertResult(
        passed=_coerce_bool(result["passed"]),
        assertion=assertion,
        explanation=str(result.get("explanation", "") or ""),
        confidence=confidence,
    )


class AssertionChecker:
    """基于大模型视觉能力的断言校验器。

    Parameters
    ----------
    model_client:
        任何实现了 ``request(messages) -> response`` 的对象，
        其中 ``response`` 需要有 ``raw_content`` 属性（字符串）。
        兼容 Open-AutoGLM 的 ModelClient 以及任何 OpenAI 兼容 API 封装。
    """

    def __init__(self, model_client: Any) -> None:
        self._client = model_client

    def check(self, screenshot_base64: str, assertion: str) -> AssertResult:
        """对当前屏幕截图执行自然语言断言。

        Args:
            screenshot_base64: 屏幕截图的 base64 编码。
            assertion: 自然语言断言描述，如 "页面显示了搜索结果列表"。

        Returns:
            AssertResult 包含通过/失败状态、模型解释和置信度。

        Raises:
            AssertionCheckError: 模型 API 调用或响应解析失败时抛出。
        """
        messages = _build_messages(screenshot_base64, assertion)

        try:
            response = self._client.request(messages)
        except Exception as exc:
            raise AssertionCheckError(
                f"模型 API 调用失败: {exc}"
            ) from exc

        # 支持 response.raw_content（Open-AutoGLM）或直接字符串
        raw = getattr(response, "raw_content", None)
        if raw is None:
            raw = str(response)

        return _parse_response(raw, assertion)


class _JudgeResponse:
    """裁判 client 的轻量响应对象，提供 raw_content 属性以兼容 AssertionChecker。"""

    def __init__(self, raw_content: str) -> None:
        self.raw_content = raw_content


class VisionJudgeClient:
    """独立的视觉断言裁判客户端（OpenAI 兼容 API）。

    与执行用的 autoglm-phone Agent 解耦：用通用视觉理解模型（默认 ``glm-4.5v``，
    可用环境变量 ``AUTOGLM_ASSERT_MODEL`` 覆盖）只做"看图→判定"，不产生动作。
    并限制 ``max_tokens``，防止模型啰嗦/复读把单步断言拖到几十秒、最终导致用例超时。

    暴露 ``request(messages) -> _JudgeResponse`` 接口，与 AssertionChecker 期望的
    ``model_client`` 协议一致（响应含 ``raw_content`` 属性）。
    """

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str | None = None,
        max_tokens: int = _DEFAULT_ASSERT_MAX_TOKENS,
        temperature: float = 0.0,
    ) -> None:
        from openai import OpenAI  # 延迟导入，缺依赖时由 build_judge_client 兜底

        self._client = OpenAI(api_key=api_key, base_url=base_url)
        self.model = model or os.environ.get("AUTOGLM_ASSERT_MODEL", _DEFAULT_ASSERT_MODEL)
        self.max_tokens = max_tokens
        self.temperature = temperature
        # 准入校验：配成推理型模型会让断言大面积降级放行（通过率虚高）。
        # 这里只告警不抛错 —— 抛错会被 build_judge_client 吞成 None、退回 agent 当裁判，
        # 反而更隐蔽。硬失败由插件侧 preflight（env_check）负责，那里能归因 platform_failure。
        problem = validate_assert_model(self.model)
        if problem:
            logger.error("断言裁判模型准入校验未通过: %s", problem)
        # 限流/瞬时错误自动重试配置（环境变量可覆盖）。
        self.max_retries, self.backoff = _retry_config()

    def request(self, messages: list[dict[str, Any]]) -> _JudgeResponse:
        # 对限流(429)/5xx/超时做指数退避重试：裁判模型在并发高时常返回
        # 429「访问量过大」，单次失败会让断言降级放行、幂等前置失灵（把 toggle 点反）。
        last_exc: Exception | None = None
        # 截断重试时临时抬高的 max_tokens（只在本次调用内生效，不改实例配置）
        max_tokens = self.max_tokens
        for attempt in range(self.max_retries + 1):
            is_last = attempt >= self.max_retries
            try:
                resp = self._client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    max_tokens=max_tokens,
                    temperature=self.temperature,
                )
                msg = resp.choices[0].message
                finish_reason = getattr(resp.choices[0], "finish_reason", None)
                content = getattr(msg, "content", None) or ""
                # 推理型模型（如 glm-4.5v）把思考过程放 reasoning_content、答案放 content；
                # 若 max_tokens 被思考吃光，content 会是空串。此时回落读 reasoning_content —
                # 里面通常已含判定结论，配合 _extract_result_dict 的中文结论兜底仍可救回，
                # 避免「模型返回空内容」直接导致断言降级放行。
                if not str(content).strip():
                    reasoning = getattr(msg, "reasoning_content", None) or ""
                    if str(reasoning).strip():
                        logger.warning(
                            "断言裁判 content 为空（疑似推理型模型 %s 的思考占满 max_tokens=%s），"
                            "回落使用 reasoning_content 解析",
                            self.model, max_tokens,
                        )
                        content = reasoning
                    elif not is_last:
                        # 两个字段都空 → 抛可重试异常进重试循环。
                        # 原先这里只 log 然后返回空串，出了循环才报错，等于一次空返回就降级放行。
                        raise EmptyJudgeResponse(
                            f"content 与 reasoning_content 均为空"
                            f"（model={self.model}, max_tokens={max_tokens}, "
                            f"finish_reason={finish_reason}）"
                        )
                    else:
                        logger.warning(
                            "断言裁判返回空内容且重试已用尽（model=%s, max_tokens=%s, "
                            "finish_reason=%s）",
                            self.model, max_tokens, finish_reason,
                        )

                # 截断：内容能解析就照用（实测半截 JSON 常仍可解析）；解析不了才重试并抬 max_tokens
                if (
                    str(finish_reason or "").lower() == "length"
                    and str(content).strip()
                    and not _is_parsable(content)
                    and not is_last
                ):
                    bumped = max(max_tokens, _TRUNCATION_RETRY_MAX_TOKENS)
                    raise TruncatedJudgeResponse(
                        f"输出被 max_tokens={max_tokens} 截断且无法解析，"
                        f"下次重试抬到 {bumped}；内容前 80 字: {str(content)[:80]}"
                    )

                return _JudgeResponse(str(content))
            except Exception as exc:  # noqa: BLE001 - 统一判定是否可重试
                if is_rate_limit_text(str(exc)):
                    note_judge_throttled()
                last_exc = exc
                if attempt < self.max_retries and _is_retryable_error(exc):
                    if isinstance(exc, TruncatedJudgeResponse):
                        max_tokens = max(max_tokens, _TRUNCATION_RETRY_MAX_TOKENS)
                    wait = min(self.backoff * (2 ** attempt), _ASSERT_BACKOFF_CAP)
                    wait += random.uniform(0.0, 0.5 * self.backoff)  # 抖动，错峰退避
                    logger.warning(
                        "断言裁判瞬时问题（%s），第 %d/%d 次重试，%.1fs 后重试: %s",
                        type(exc).__name__, attempt + 1, self.max_retries, wait, exc,
                    )
                    time.sleep(wait)
                    continue
                raise
        # 理论不可达（循环内要么 return 要么 raise）；防御性兜底。
        raise last_exc  # type: ignore[misc]


def build_judge_client(
    api_key: str,
    base_url: str,
    model: str | None = None,
    max_tokens: int = _DEFAULT_ASSERT_MAX_TOKENS,
) -> VisionJudgeClient | None:
    """构建视觉断言裁判 client。

    缺 api_key 或 openai 未安装/初始化失败时返回 None（由上层决定是否兜底）。
    """
    if not api_key:
        return None
    try:
        return VisionJudgeClient(
            api_key=api_key, base_url=base_url, model=model, max_tokens=max_tokens
        )
    except Exception as exc:  # noqa: BLE001 - 构建失败不致命，返回 None 由上层兜底
        logger.warning("构建视觉断言裁判 client 失败: %s", exc)
        return None
