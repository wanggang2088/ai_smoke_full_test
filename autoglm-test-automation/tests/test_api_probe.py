"""APIProbe 单元测试（需求 17.1-17.9）。"""
from __future__ import annotations

import logging
import socket
import ssl
import urllib.error
import urllib.request

import pytest

from autoglm_test.api_probe import (
    API_AUTH_ERROR,
    API_CONFIG_MISSING,
    API_CONNECTION_ERROR,
    API_DNS_ERROR,
    API_RATE_LIMITED,
    API_READY,
    API_SERVER_ERROR,
    API_TIMEOUT,
    API_TLS_ERROR,
    APIProbe,
    _HTTPStatus,
    _build_probe_ssl_context,
)


def _probe(status=None, exc=None, resolver_exc=None, **kw):
    """构造一个注入了 resolver/requester 的 APIProbe。"""
    defaults = dict(api_key="k", base_url="https://h.example.com/v4", model_name="m")
    defaults.update(kw)
    def resolver(host):
        if resolver_exc is not None:
            raise resolver_exc
    def requester(*a, **k):
        if exc is not None:
            raise exc
        return _HTTPStatus(status)
    return APIProbe(resolver=resolver, requester=requester, **defaults)


class TestConfigMissing:
    def test_missing_api_key(self):
        r = APIProbe(base_url="https://h/v4", model_name="m").probe()
        assert r.classification == API_CONFIG_MISSING
        assert r.ready is False

    def test_missing_base_url(self):
        r = APIProbe(api_key="k", model_name="m").probe()
        assert r.classification == API_CONFIG_MISSING

    def test_missing_model_name(self):
        r = APIProbe(api_key="k", base_url="https://h/v4").probe()
        assert r.classification == API_CONFIG_MISSING


class TestNetworkClassification:
    def test_dns_error(self):
        r = _probe(resolver_exc=socket.gaierror("name resolution failed")).probe()
        assert r.classification == API_DNS_ERROR
        assert r.host == "h.example.com"
        assert r.error_type == "gaierror"

    def test_tls_error(self):
        r = _probe(exc=ssl.SSLError("handshake failed")).probe()
        assert r.classification == API_TLS_ERROR

    def test_connection_error(self):
        r = _probe(exc=ConnectionRefusedError("refused")).probe()
        assert r.classification == API_CONNECTION_ERROR


class TestHTTPStatusClassification:
    def test_auth_401(self):
        assert _probe(status=401).probe().classification == API_AUTH_ERROR

    def test_auth_403(self):
        assert _probe(status=403).probe().classification == API_AUTH_ERROR

    def test_rate_limited_429(self):
        assert _probe(status=429).probe().classification == API_RATE_LIMITED

    def test_server_error_500(self):
        assert _probe(status=500).probe().classification == API_SERVER_ERROR

    def test_server_error_503(self):
        assert _probe(status=503).probe().classification == API_SERVER_ERROR

    def test_ready_200(self):
        r = _probe(status=200).probe()
        assert r.classification == API_READY
        assert r.ready is True
        assert r.http_status == 200


class TestSecurityNoLeak:
    def test_result_dict_has_no_api_key(self):
        """结果 dict 不包含 api_key/授权头等敏感值（需求 17.11）。"""
        r = _probe(status=200, api_key="super-secret-key").probe()
        d = r.to_dict()
        assert "super-secret-key" not in str(d)
        assert "api_key" not in d


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    """默认把代理探测固定为空，避免单测受开发机真实代理设置影响。"""
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})


class TestURLErrorUnwrap:
    """urllib 会把根因包进 URLError，分类必须解包后按根因判定（诊断增强核心）。"""

    def test_wrapped_tls_cert_error_is_tls(self):
        """URLError(SSLCertVerificationError) → TLS，而非 CONNECTION_ERROR。"""
        root = ssl.SSLCertVerificationError("certificate verify failed")
        r = _probe(exc=urllib.error.URLError(root)).probe()
        assert r.classification == API_TLS_ERROR
        assert r.error_type == "SSLCertVerificationError"
        assert r.error_type != "URLError"

    def test_wrapped_connection_refused_carries_errno(self):
        """URLError(ConnectionRefusedError(10061)) → 连接错误，detail 带 10061。"""
        root = ConnectionRefusedError(10061, "由于目标计算机积极拒绝，无法连接")
        r = _probe(exc=urllib.error.URLError(root)).probe()
        assert r.classification == API_CONNECTION_ERROR
        assert r.error_type == "ConnectionRefusedError"
        assert "10061" in r.detail

    def test_wrapped_permission_blocked_10013(self):
        """URLError(OSError(10013)) → 连接错误，detail 带 10013（本地策略拦截）。"""
        root = OSError(10013, "以一种访问权限不允许的方式做了一个访问套接字的尝试")
        r = _probe(exc=urllib.error.URLError(root)).probe()
        assert r.classification == API_CONNECTION_ERROR
        assert "10013" in r.detail

    def test_wrapped_timeout_is_timeout_classification(self):
        """URLError(socket.timeout) → 新增的 API_TIMEOUT，detail 标注超时。"""
        r = _probe(exc=urllib.error.URLError(socket.timeout("timed out"))).probe()
        assert r.classification == API_TIMEOUT
        assert "超时" in r.detail

    def test_bare_timeout_is_timeout_classification(self):
        """裸 TimeoutError（未包装）同样归 API_TIMEOUT。"""
        assert _probe(exc=TimeoutError("timed out")).probe().classification == API_TIMEOUT

    def test_bare_ssl_error_still_tls(self):
        """裸 ssl.SSLError（改动前能命中的路径）不回归。"""
        r = _probe(exc=ssl.SSLError("handshake failed")).probe()
        assert r.classification == API_TLS_ERROR
        assert r.error_type == "SSLError"

    def test_wrapped_gaierror_is_dns(self):
        """requester 内部再遇 DNS 失败 → 归 DNS 更准确。"""
        r = _probe(exc=urllib.error.URLError(socket.gaierror("unknown host"))).probe()
        assert r.classification == API_DNS_ERROR

    def test_nested_wrapping_resolves_innermost(self):
        """多层包装能解到最内层根因，且不死循环。"""
        root = ConnectionRefusedError(10061, "refused")
        exc = urllib.error.URLError(urllib.error.URLError(root))
        r = _probe(exc=exc).probe()
        assert r.classification == API_CONNECTION_ERROR
        assert r.error_type == "ConnectionRefusedError"

    def test_self_referencing_reason_does_not_hang(self):
        """reason 自引用不会无限循环（防御性上限 + id 去重）。"""
        class _Loop(Exception):
            @property
            def reason(self):
                return self

        r = _probe(exc=_Loop("loop")).probe()
        assert r.classification == API_CONNECTION_ERROR
        assert r.error_type == "_Loop"

    def test_plain_exception_without_reason(self):
        """无 reason 属性的普通异常 → 连接错误，不崩。"""
        r = _probe(exc=RuntimeError("boom")).probe()
        assert r.classification == API_CONNECTION_ERROR
        assert r.error_type == "RuntimeError"


class TestFailureDiagnostics:
    def test_detail_contains_endpoint_host_and_port(self):
        """detail 记录目标端点 host:port，便于确认连的是哪个端点。"""
        r = _probe(exc=urllib.error.URLError(ConnectionRefusedError(10061, "refused"))).probe()
        assert "h.example.com:443" in r.detail

    def test_detail_contains_explicit_port(self):
        r = _probe(
            exc=urllib.error.URLError(ConnectionRefusedError(10061, "refused")),
            base_url="https://h.example.com:8443/v4",
        ).probe()
        assert "h.example.com:8443" in r.detail

    def test_api_key_in_exception_message_is_redacted(self, caplog):
        """根因消息里意外带上 api_key 时，detail 与日志都必须替换为 ***。"""
        secret = "sk-LEAKED-TOKEN-abcdef"
        root = OSError(10013, f"blocked while sending Bearer {secret}")
        with caplog.at_level(logging.INFO, logger="autoglm_test.api_probe"):
            r = _probe(exc=urllib.error.URLError(root), api_key=secret).probe()
        assert secret not in r.detail
        assert "***" in r.detail
        assert secret not in caplog.text
        assert secret not in str(r.to_dict())

    def test_no_proxy_detected_is_recorded(self):
        """未探测到代理本身就是排查证据，须显式记录。"""
        r = _probe(exc=urllib.error.URLError(ConnectionRefusedError(10061, "x"))).probe()
        assert "proxy=none" in r.detail
        assert r.proxy_config == "none"

    def test_static_proxy_credentials_stripped_without_pac_hint(self, monkeypatch):
        """普通静态代理只输出 scheme->host:port，不泄露凭据且不误报 PAC。"""
        monkeypatch.setattr(
            urllib.request, "getproxies",
            lambda: {"https": "http://user:pass@proxy.corp:8080/path?q=secret#fragment"},
        )
        r = _probe(exc=urllib.error.URLError(ConnectionRefusedError(10061, "x"))).probe()
        dumped = str(r.to_dict())
        assert "user:pass" not in dumped
        assert "secret" not in dumped
        assert r.proxy_config == "https->proxy.corp:8080"
        assert "PAC" not in r.proxy_config

    def test_explicit_pac_config_reports_unsupported(self, monkeypatch):
        """只有明确 PAC 配置才提示 urllib 不支持自动配置。"""
        monkeypatch.setattr(
            urllib.request, "getproxies",
            lambda: {"pac": "http://config.corp/proxy.pac"},
        )
        r = _probe(exc=urllib.error.URLError(ConnectionRefusedError(10061, "x"))).probe()
        assert "pac->config.corp" in r.proxy_config
        assert "urllib不支持PAC自动配置" in r.proxy_config

    def test_ready_result_has_no_proxy_field_noise(self):
        """成功路径不写 proxy_config（保持 READY 结果与既有消费方一致）。"""
        r = _probe(status=200).probe()
        assert r.proxy_config is None
        assert "proxy_config" in r.to_dict()

    def test_dns_failure_also_gets_diagnostics(self):
        """DNS 失败同样补齐诊断信息（错误码/端点/代理）。"""
        r = _probe(resolver_exc=socket.gaierror(11001, "getaddrinfo failed")).probe()
        assert r.classification == API_DNS_ERROR
        assert "11001" in r.detail


class TestProbeTLSContextAlignment:
    """预检 TLS 上下文与真实模型栈（openai/httpx→certifi）对齐（避免 TLS 假失败误拦）。"""

    def test_uses_certifi_ca_when_available(self, caplog):
        """certifi 可用时：返回可用 SSLContext，并在日志记录用了 certifi CA（不含凭证）。"""
        certifi = pytest.importorskip("certifi")
        with caplog.at_level(logging.INFO, logger="autoglm_test.api_probe"):
            ctx = _build_probe_ssl_context()
        assert isinstance(ctx, ssl.SSLContext)
        assert "certifi" in caplog.text
        assert certifi.where() in caplog.text

    def test_falls_back_to_system_ca_when_certifi_missing(self, monkeypatch, caplog):
        """certifi 不可用时：回退系统默认 CA，仍返回可用 SSLContext 并记录回退（不崩）。"""
        import builtins

        real_import = builtins.__import__

        def _fake_import(name, *args, **kwargs):
            if name == "certifi":
                raise ImportError("certifi not installed")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _fake_import)
        with caplog.at_level(logging.INFO, logger="autoglm_test.api_probe"):
            ctx = _build_probe_ssl_context()
        assert isinstance(ctx, ssl.SSLContext)
        assert "回退系统默认 CA" in caplog.text

    def test_context_log_has_no_api_key(self, caplog):
        """TLS 上下文构建日志只记录 CA 来源，绝不涉及任何密钥。"""
        with caplog.at_level(logging.INFO, logger="autoglm_test.api_probe"):
            _build_probe_ssl_context()
        assert "Bearer" not in caplog.text
        assert "api_key" not in caplog.text
