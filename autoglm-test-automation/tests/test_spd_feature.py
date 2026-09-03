"""SPD 特性查询与门控单元测试；不访问真实设备和网络。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from autoglm_test import spd_feature as sf


@pytest.fixture(autouse=True)
def _clear_process_cache():
    with sf._PROCESS_CACHE_LOCK:
        sf._PROCESS_FEATURE_CACHE.clear()
        sf._PROCESS_ERROR_CACHE.clear()
    with sf._PROCESS_RATE_LIMIT_LOCK:
        sf._PROCESS_LAST_REQUEST_AT = 0.0
        sf._PROCESS_LAST_REQUEST_INTERVAL = 0.0
    yield
    with sf._PROCESS_CACHE_LOCK:
        sf._PROCESS_FEATURE_CACHE.clear()
        sf._PROCESS_ERROR_CACHE.clear()
    with sf._PROCESS_RATE_LIMIT_LOCK:
        sf._PROCESS_LAST_REQUEST_AT = 0.0
        sf._PROCESS_LAST_REQUEST_INTERVAL = 0.0


def _props(overrides=None):
    values = {
        "ro.product.name": "X6871-IN",
        "ro.tranos.version": "XOS 15.0.2",
        "ro.tran.sw.market": "in",
        "ro.tr_build.sw_market": "",
    }
    values.update(overrides or {})
    return lambda name: values.get(name, "")


class _Client:
    def __init__(self, result=None, error=None):
        self.result = result or {}
        self.error = error
        self.calls = []

    def fetch_feature_support(self, product_name, tos_version):
        self.calls.append((product_name, tos_version))
        if self.error:
            raise self.error
        return self.result


def test_device_facts_parse_product_tos_and_market():
    facts = sf.read_device_spd_facts(_props())
    assert facts == sf.DeviceSpdFacts("X6871", "15.0.2", "IN")


def test_missing_device_fact_is_query_error():
    with pytest.raises(sf.SpdQueryError, match="ro.product.name"):
        sf.read_device_spd_facts(_props({"ro.product.name": ""}))


def test_gate_supports_single_and_multiple_features_with_and_semantics():
    client = _Client({"SF-202507-000001": {"IN": "1"}, "SF-202507-000002": {"IN": "1"}})
    gate = sf.SpdFeatureGate(_props(), client_factory=lambda: client)
    result = gate.evaluate(["SF-202507-000001", "SF-202507-000002"])
    assert result.status == sf.SpdGateStatus.SUPPORTED
    assert client.calls == [("X6871", "15.0.2")]


def test_gate_marks_zero_missing_feature_and_missing_market_unsupported():
    client = _Client({
        "SF-202507-000001": {"IN": "0"},
        "SF-202507-000003": {"EU": "1"},
    })
    gate = sf.SpdFeatureGate(_props(), client_factory=lambda: client)
    result = gate.evaluate([
        "SF-202507-000001",
        "SF-202507-000002",
        "SF-202507-000003",
    ])
    assert result.status == sf.SpdGateStatus.UNSUPPORTED
    assert result.unsupported_features == (
        "SF-202507-000001",
        "SF-202507-000002",
        "SF-202507-000003",
    )
    assert result.message.startswith(sf.SPD_UNSUPPORTED_PREFIX)


def test_query_error_is_cached_and_does_not_expose_secret():
    secret = "super-secret-password"
    client = _Client(error=sf.SpdQueryError("SPD 登录失败"))
    gate = sf.SpdFeatureGate(_props(), client_factory=lambda: client)
    first = gate.evaluate(["SF-202507-000001"])
    second = gate.evaluate(["SF-202507-000002"])
    assert first.status == second.status == sf.SpdGateStatus.QUERY_ERROR
    assert len(client.calls) == 1
    assert secret not in first.message


def test_process_cache_reused_across_gate_instances():
    client = _Client({"SF-202507-000001": {"IN": "1"}})
    first = sf.SpdFeatureGate(_props(), client_factory=lambda: client)
    second = sf.SpdFeatureGate(_props(), client_factory=lambda: client)
    assert first.evaluate(["SF-202507-000001"]).status == sf.SpdGateStatus.SUPPORTED
    assert second.evaluate(["SF-202507-000001"]).status == sf.SpdGateStatus.SUPPORTED
    assert len(client.calls) == 1


def test_environment_config_prefers_process_env_without_leaking_values(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "SPD_LOGIN_URL=https://file/login\n"
        "SPD_PROJECT_LIST_URL=https://file/projects\n"
        "SPD_PRODUCT_SPECIFICATION_URL=https://file/specs\n"
        "SPD_FEATURE_CONFIG_URL=https://file/features\n"
        "SPD_GOOGLE_FEATURE_URL=https://file/google\n"
        "SPD_USERNAME=file-user\n"
        "SPD_PASSWORD=file-password\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SPD_USERNAME", "process-user")
    config = sf.SpdConfig.from_environment(env_file)
    assert config.username == "process-user"
    assert config.password == "file-password"


def test_feature_market_parser_normalizes_market_and_support_values():
    parsed = sf._feature_market_support({
        "SF-202507-000001": {
            "marketInfoList": [
                {"market": "in", "value": "参加"},
                {"market": "EU", "value": "不支持"},
            ]
        }
    })
    assert parsed == {"SF-202507-000001": {"IN": "1", "EU": "0"}}


def _config(**overrides):
    base = sf.SpdConfig(
        login_url="https://example.invalid/login",
        project_list_url="https://example.invalid/projects",
        product_specification_url="https://example.invalid/specs",
        feature_config_url="https://example.invalid/features",
        google_feature_url="https://example.invalid/google",
        username="user",
        password="password",
        min_request_interval_seconds=0,
    )
    return replace(base, **overrides)


def test_client_empty_project_candidates_is_query_error():
    client = sf.SpdClient(_config())
    client._project_candidates = lambda product: []

    with pytest.raises(sf.SpdQueryError, match="未找到匹配的项目"):
        client.fetch_feature_support("X6871", "15.0.2")


def test_client_continues_candidates_until_effective_feature_config():
    client = sf.SpdClient(_config())
    client._project_candidates = lambda product: [{"bid": "first"}, {"bid": "second"}]
    client._product_specification_bid = lambda bid, version: bid + "-spec"
    client._common_features = lambda bid: (
        {} if bid == "first-spec" else {
            "SF-202507-000001": {
                "marketInfoList": [{"market": "IN", "value": "参加"}]
            }
        }
    )
    client._google_features = lambda bid: {}

    assert client.fetch_feature_support("X6871", "15.0.2") == {
        "SF-202507-000001": {"IN": "1"}
    }


def test_client_no_effective_feature_config_is_query_error():
    client = sf.SpdClient(_config())
    client._project_candidates = lambda product: [{"bid": "only"}]
    client._product_specification_bid = lambda bid, version: "spec"
    client._common_features = lambda bid: {}
    client._google_features = lambda bid: {}

    with pytest.raises(sf.SpdQueryError, match="有效特性配置"):
        client.fetch_feature_support("X6871", "15.0.2")


def test_expired_success_cache_is_reloaded(monkeypatch):
    clock = iter([100.0, 100.0, 120.0, 120.0])
    monkeypatch.setattr(sf.time, "monotonic", lambda: next(clock))
    client = _Client({"SF-202507-000001": {"IN": "1"}})
    client.config = _config(success_cache_ttl_seconds=10)

    first = sf.SpdFeatureGate(_props(), client_factory=lambda: client)
    second = sf.SpdFeatureGate(_props(), client_factory=lambda: client)
    assert first.evaluate(["SF-202507-000001"]).status == sf.SpdGateStatus.SUPPORTED
    assert second.evaluate(["SF-202507-000001"]).status == sf.SpdGateStatus.SUPPORTED
    assert len(client.calls) == 2


def test_process_rate_limiter_is_shared_between_instances(monkeypatch):
    now = [10.0]
    sleeps = []
    monkeypatch.setattr(sf.time, "monotonic", lambda: now[0])

    def fake_sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(sf.time, "sleep", fake_sleep)
    sf.RequestRateLimiter(1.0).wait()
    sf.RequestRateLimiter(1.0).wait()

    assert sleeps == [1.0]


def test_expired_error_cache_is_retried(monkeypatch):
    clock = iter([100.0, 100.0, 140.0, 140.0])
    monkeypatch.setattr(sf.time, "monotonic", lambda: next(clock))

    class FlakyClient(_Client):
        def fetch_feature_support(self, product_name, tos_version):
            self.calls.append((product_name, tos_version))
            if len(self.calls) == 1:
                raise sf.SpdQueryError("SPD 临时不可用")
            return {"SF-202507-000001": {"IN": "1"}}

    client = FlakyClient()
    client.config = _config(error_cache_ttl_seconds=30)

    first = sf.SpdFeatureGate(_props(), client_factory=lambda: client)
    second = sf.SpdFeatureGate(_props(), client_factory=lambda: client)
    assert first.evaluate(["SF-202507-000001"]).status == sf.SpdGateStatus.QUERY_ERROR
    assert second.evaluate(["SF-202507-000001"]).status == sf.SpdGateStatus.SUPPORTED
    assert len(client.calls) == 2


def test_error_cache_hit_does_not_extend_ttl(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(sf.time, "monotonic", lambda: now[0])
    client = _Client(error=sf.SpdQueryError("SPD 查询失败"))
    client.config = _config(error_cache_ttl_seconds=30)

    first = sf.SpdFeatureGate(_props(), client_factory=lambda: client)
    assert first.evaluate(["SF-202507-000001"]).status == sf.SpdGateStatus.QUERY_ERROR

    now[0] = 120.0
    second = sf.SpdFeatureGate(_props(), client_factory=lambda: client)
    assert second.evaluate(["SF-202507-000001"]).status == sf.SpdGateStatus.QUERY_ERROR
    assert len(client.calls) == 1

    now[0] = 131.0
    third = sf.SpdFeatureGate(_props(), client_factory=lambda: client)
    assert third.evaluate(["SF-202507-000001"]).status == sf.SpdGateStatus.QUERY_ERROR
    assert len(client.calls) == 2
