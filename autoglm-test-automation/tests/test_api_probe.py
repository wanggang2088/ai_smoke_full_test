"""APIProbe 单元测试（需求 17.1-17.9）。"""
from __future__ import annotations

import socket
import ssl

import pytest

from autoglm_test.api_probe import (
    API_AUTH_ERROR,
    API_CONFIG_MISSING,
    API_CONNECTION_ERROR,
    API_DNS_ERROR,
    API_RATE_LIMITED,
    API_READY,
    API_SERVER_ERROR,
    API_TLS_ERROR,
    APIProbe,
    _HTTPStatus,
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
