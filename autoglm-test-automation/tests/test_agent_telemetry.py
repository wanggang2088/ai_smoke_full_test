"""AgentTelemetry 单元测试（需求 17.10-17.12, 18）。"""
from __future__ import annotations

import json

import pytest

from autoglm_test.agent_telemetry import (
    PHASE_MODEL_REQUEST,
    PHASE_SCREENSHOT,
    STEP_TIMEOUT_THREAD_ALIVE,
    STEP_TIMEOUT_THREAD_STOPPED,
    AgentTelemetry,
    sanitize_action_result,
)


class TestModelRequests:
    def test_each_attempt_recorded_separately(self):
        """每次模型请求尝试独立记录（需求 17.12）。"""
        t = AgentTelemetry()
        t.record_model_request(attempt=1, host="h", error_type="Timeout", retry_index=0)
        t.record_model_request(attempt=2, host="h", http_status=200, retry_index=1)
        assert len(t.model_requests) == 2
        assert t.model_requests[0]["retry_index"] == 0
        assert t.model_requests[1]["retry_index"] == 1

    def test_duration_computed(self):
        """记录起止时间戳时计算耗时（需求 17.10）。"""
        t = AgentTelemetry()
        t.record_model_request(attempt=1, start_ts=1.0, end_ts=2.5)
        assert t.model_requests[0]["duration"] == 1.5

    def test_last_model_error(self):
        """last_model_error 返回最后一次异常类型（需求 18.9）。"""
        t = AgentTelemetry()
        t.record_model_request(attempt=1, error_type="ConnectionError")
        t.record_model_request(attempt=2, error_type="ReadTimeout")
        assert t.last_model_error() == "ReadTimeout"


class TestPhasesAndRounds:
    def test_round_and_phase_recorded(self):
        """轮次与阶段耗时被记录（需求 18.1 / 18.2）。"""
        t = AgentTelemetry()
        t.record_round_start(round_index=0, step_count=0, start_ts=1.0)
        t.record_phase(phase=PHASE_SCREENSHOT, round_index=0, start_ts=1.0, end_ts=1.3)
        t.record_phase(phase=PHASE_MODEL_REQUEST, round_index=0, start_ts=1.3, end_ts=4.0)
        assert len(t.rounds) == 1
        assert len(t.phases) == 2
        assert abs(t.phases[1]["duration"] - 2.7) < 1e-9
        assert t.last_phase() == PHASE_MODEL_REQUEST

    def test_step_count_change_recorded(self):
        """step_count 变化被记录（需求 18.4）。"""
        t = AgentTelemetry()
        t.record_step_count_change(before=2, after=3, round_index=1)
        assert t.step_count_changes[0] == {"before": 2, "after": 3, "round_index": 1}


class TestInFlightModelRequest:
    def test_begin_end_records_duration_and_phase(self):
        t = AgentTelemetry()
        rec = t.begin_model_request(round_index=3, host="h", start_ts=10.0)
        assert rec["in_flight"] is True and t.last_phase() == PHASE_MODEL_REQUEST
        t.end_model_request(rec, end_ts=12.5, ttfb=0.8)
        assert rec["in_flight"] is False and rec["duration"] == 2.5 and rec["ttfb"] == 0.8
        assert t.phases[-1]["phase"] == PHASE_MODEL_REQUEST and t.phases[-1]["round_index"] == 3

    def test_timeout_event_shows_request_in_flight(self):
        t = AgentTelemetry()
        t.begin_model_request(round_index=1)
        ev = t.record_timeout(blocking_phase=t.last_phase(), round_index=None, step_count=1,
                              thread_alive_at_timeout=True, timeout_seconds=60)
        assert ev["model_request_in_flight"] is True

    def test_timeout_event_after_request_returned(self):
        t = AgentTelemetry()
        rec = t.begin_model_request(round_index=1, start_ts=1.0)
        t.end_model_request(rec, end_ts=2.0, error_type="APITimeoutError")
        ev = t.record_timeout(blocking_phase=t.last_phase(), round_index=None, step_count=1,
                              thread_alive_at_timeout=True, timeout_seconds=60)
        assert ev["model_request_in_flight"] is False
        assert ev["last_model_request_duration"] == 1.0
        assert t.last_model_error() == "APITimeoutError"
