"""AgentTelemetry - PhoneAgent 可观测性记录器（需求 17.10-17.12, 18）。

记录模型请求（每次尝试独立）、代理循环轮次、各阶段（截图/模型请求/响应解析/ADB 动作）
耗时、step_count 变化和超时清理诊断事件。

脱敏（需求 17.11 / 18.3）：从所有记录中排除 api_key、授权头、令牌和请求正文敏感值；
ADB 动作只记录 Sanitized_Action_Result（脱敏摘要 + 返回码 + 错误类型）。
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# 阶段名（需求 18.2）
PHASE_SCREENSHOT = "screenshot"
PHASE_MODEL_REQUEST = "model_request"
PHASE_RESPONSE_PARSE = "response_parse"
PHASE_ADB_ACTION = "adb_action"

# 超时分类（需求 18.7 / 18.8）
STEP_TIMEOUT_THREAD_ALIVE = "STEP_TIMEOUT_THREAD_ALIVE"
STEP_TIMEOUT_THREAD_STOPPED = "STEP_TIMEOUT_THREAD_STOPPED"

# 脱敏占位
_REDACTED = "***REDACTED***"

# 需脱敏的键名（大小写不敏感）
_SENSITIVE_KEYS = ("api_key", "apikey", "authorization", "token", "secret", "password", "bearer")


def sanitize_action_result(
    action_summary: str | None,
    return_code: int | None = None,
    error_type: str | None = None,
) -> dict[str, Any]:
    """构造 Sanitized_Action_Result（需求 18.3）：脱敏动作摘要 + 返回码 + 错误类型。

    移除 API 密钥/令牌/账号/输入文本等敏感值：这里对 action_summary 做保守脱敏，
    剥离形如 text=... / input ... 的用户输入内容，仅保留动作类型骨架。
    """
    return {
        "action": _sanitize_text(action_summary),
        "return_code": return_code,
        "error_type": error_type,
    }


def _sanitize_text(text: str | None) -> str | None:
    """脱敏自由文本：屏蔽 key=value 中的敏感键值与常见输入文本片段。"""
    if not text:
        return text
    out = text
    # 屏蔽 sensitive_key=value / sensitive_key: value
    for key in _SENSITIVE_KEYS:
        out = re.sub(rf"(?i)({key}\s*[=:]\s*)(\S+)", rf"\g<1>{_REDACTED}", out)
    # 屏蔽 input text 内容（type/input 后的引号串），避免泄漏账号/密码等输入
    out = re.sub(r"(?i)(text\s*[=:]\s*)([^\s,;]+)", rf"\g<1>{_REDACTED}", out)
    return out


class AgentTelemetry:
    """PhoneAgent 可观测性记录器。累积结构化、脱敏的事件供 DiagnosticArtifact 落盘。"""

    def __init__(self) -> None:
        self.model_requests: list[dict[str, Any]] = []
        self.rounds: list[dict[str, Any]] = []
        self.phases: list[dict[str, Any]] = []
        self.step_count_changes: list[dict[str, Any]] = []
        self.action_results: list[dict[str, Any]] = []
        self.timeouts: list[dict[str, Any]] = []
        self._last_phase: str | None = None
        self._last_model_error: str | None = None

    def record_model_request(
        self, *, attempt: int, host: str | None = None, dns_result: str | None = None,
        connection_result: str | None = None, tls_result: str | None = None,
        http_status: int | None = None, retry_index: int = 0, error_type: str | None = None,
        ttfb: float | None = None, start_ts: float | None = None, end_ts: float | None = None,
    ) -> None:
        """记录一次模型请求尝试（需求 17.10 / 17.12）。每次重试独立记录。"""
        duration = None
        if start_ts is not None and end_ts is not None:
            duration = end_ts - start_ts
        if error_type is not None:
            self._last_model_error = error_type
        self.model_requests.append({
            "attempt": attempt, "retry_index": retry_index, "host": host,
            "dns_result": dns_result, "connection_result": connection_result,
            "tls_result": tls_result, "http_status": http_status,
            "error_type": error_type, "ttfb": ttfb,
            "start_ts": start_ts, "end_ts": end_ts, "duration": duration,
        })

    def begin_model_request(
        self, *, round_index: int | None, host: str | None = None, start_ts: float | None = None,
    ) -> dict[str, Any]:
        """登记一次进行中的模型请求（``in_flight=True``），返回记录供 end_model_request 补全。

        与 record_model_request 的区别：请求发出时就落一条，超时现场才能看出
        "最后一次模型请求还在进行中"还是"已经返回、卡在别处"。
        """
        start = start_ts if start_ts is not None else time.time()
        rec: dict[str, Any] = {
            "attempt": len(self.model_requests) + 1, "retry_index": 0, "host": host,
            "dns_result": None, "connection_result": None, "tls_result": None,
            "http_status": None, "error_type": None, "ttfb": None,
            "start_ts": start, "end_ts": None, "duration": None,
            "round_index": round_index, "in_flight": True,
        }
        self.model_requests.append(rec)
        self._last_phase = PHASE_MODEL_REQUEST
        return rec

    def end_model_request(
        self, rec: dict[str, Any], *, end_ts: float | None = None,
        error_type: str | None = None, ttfb: float | None = None,
    ) -> None:
        """补全 begin_model_request 登记的记录，并记一条 model_request 阶段耗时。"""
        end = end_ts if end_ts is not None else time.time()
        rec["end_ts"] = end
        rec["duration"] = end - rec["start_ts"]
        rec["error_type"] = error_type
        rec["ttfb"] = ttfb
        rec["in_flight"] = False
        if error_type is not None:
            self._last_model_error = error_type
        self.record_phase(
            phase=PHASE_MODEL_REQUEST, round_index=rec.get("round_index") or 0,
            start_ts=rec["start_ts"], end_ts=end,
        )

    def last_model_request(self) -> dict[str, Any] | None:
        """最后一次模型请求记录的浅拷贝（无记录返回 None）。"""
        if not self.model_requests:
            return None
        return dict(self.model_requests[-1])

    def last_model_error(self) -> str | None:
        """返回最后一次模型请求异常类型（需求 18.9）。"""
        return self._last_model_error

    def last_phase(self) -> str | None:
        """返回最后进入的 PhoneAgent 阶段（需求 18.8 / 18.9）。"""
        return self._last_phase

    def record_round_start(self, *, round_index: int, step_count: int, start_ts: float | None = None) -> None:
        """记录一轮代理循环开始（需求 18.1）。"""
        self.rounds.append({
            "round_index": round_index, "step_count": step_count,
            "start_ts": start_ts if start_ts is not None else time.time(),
        })

    def record_phase(
        self, *, phase: str, round_index: int, start_ts: float, end_ts: float,
    ) -> None:
        """记录一个阶段（截图/模型请求/响应解析/ADB 动作）的耗时（需求 18.2）。"""
        self._last_phase = phase
        self.phases.append({
            "phase": phase, "round_index": round_index,
            "start_ts": start_ts, "end_ts": end_ts, "duration": end_ts - start_ts,
        })

    def enter_phase(self, phase: str) -> None:
        """仅标记进入某阶段（超时现场需要 last_phase 时用；无耗时统计）。"""
        self._last_phase = phase

    def record_action_result(
        self, *, round_index: int, action_summary: str | None,
        return_code: int | None = None, error_type: str | None = None,
    ) -> None:
        """记录 ADB 动作阶段的 Sanitized_Action_Result（需求 18.3）。"""
        result = sanitize_action_result(action_summary, return_code, error_type)
        result["round_index"] = round_index
        self.action_results.append(result)

    def record_step_count_change(
        self, *, before: int, after: int, round_index: int,
    ) -> None:
        """记录 step_count 变化（需求 18.4）。"""
        self.step_count_changes.append({
            "before": before, "after": after, "round_index": round_index,
        })

    def record_timeout(
        self, *, blocking_phase: str | None, round_index: int | None, step_count: int | None,
        thread_alive_at_timeout: bool, timeout_seconds: float,
    ) -> dict[str, Any]:
        """记录超时发生现场（需求 18.5）。返回该事件 dict 供后续补充清理结果。"""
        last_req = self.model_requests[-1] if self.model_requests else None
        event: dict[str, Any] = {
            # 最后一次模型请求是否仍在进行：True=卡在模型；False=模型已返回、慢在设备/动作
            "model_request_in_flight": (
                bool(last_req.get("in_flight")) if last_req is not None else None
            ),
            "last_model_request_duration": (
                last_req.get("duration") if last_req is not None else None
            ),
            "blocking_phase": blocking_phase, "round_index": round_index,
            "step_count": step_count, "thread_alive_at_timeout": thread_alive_at_timeout,
            "timeout_seconds": timeout_seconds,
            "last_phase": self._last_phase, "last_model_error": self._last_model_error,
            "cancel_requested": None, "cleanup_result": None, "cleanup_duration": None,
            "thread_alive_after_cleanup": None, "classification": None,
        }
        self.timeouts.append(event)
        return event

    def record_cleanup(
        self, event: dict[str, Any], *, cancel_requested: bool, cleanup_result: str,
        cleanup_duration: float, thread_alive_after_cleanup: bool,
    ) -> None:
        """补充超时清理结果与分类（需求 18.6 / 18.7 / 18.8）。"""
        event["cancel_requested"] = cancel_requested
        event["cleanup_result"] = cleanup_result
        event["cleanup_duration"] = cleanup_duration
        event["thread_alive_after_cleanup"] = thread_alive_after_cleanup
        event["classification"] = (
            STEP_TIMEOUT_THREAD_ALIVE if thread_alive_after_cleanup
            else STEP_TIMEOUT_THREAD_STOPPED
        )

    def to_dict(self) -> dict[str, Any]:
        """导出全部脱敏遥测事件供 DiagnosticArtifact 落盘。"""
        return {
            "model_requests": list(self.model_requests),
            "rounds": list(self.rounds),
            "phases": list(self.phases),
            "step_count_changes": list(self.step_count_changes),
            "action_results": list(self.action_results),
            "timeouts": list(self.timeouts),
        }
