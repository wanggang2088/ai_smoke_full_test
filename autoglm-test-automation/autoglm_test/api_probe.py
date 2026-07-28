"""APIProbe - 模型 API 预检器（需求 17.1-17.9）。

在首个自然语言 TestStep 执行前，对模型 API 做一次预检，按失败环节分类快速失败：
config 缺失 / DNS / 连接 / TLS / 鉴权(401,403) / 限流(429) / 服务端(5xx) / READY。

脱敏：绝不记录 api_key、授权头、令牌或请求正文中的敏感值，仅记录 Host、状态码、
阶段结果、异常类型和耗时。

可注入 resolver / requester 以便单测，不依赖真实网络。
"""
from __future__ import annotations

import logging
import socket
import ssl
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

API_CONFIG_MISSING = "API_CONFIG_MISSING"
API_DNS_ERROR = "API_DNS_ERROR"
API_CONNECTION_ERROR = "API_CONNECTION_ERROR"
API_TLS_ERROR = "API_TLS_ERROR"
API_AUTH_ERROR = "API_AUTH_ERROR"
API_RATE_LIMITED = "API_RATE_LIMITED"
API_SERVER_ERROR = "API_SERVER_ERROR"
API_READY = "API_READY"


@dataclass
class APIProbeResult:
    """模型 API 预检结果（脱敏，不含任何密钥/令牌）。"""
    classification: str
    ready: bool = False
    host: str | None = None
    http_status: int | None = None
    error_type: str | None = None
    detail: str | None = None
    duration: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "classification": self.classification,
            "ready": self.ready,
            "host": self.host,
            "http_status": self.http_status,
            "error_type": self.error_type,
            "detail": self.detail,
            "duration": self.duration,
        }


class _HTTPStatus:
    """requester 返回值：仅携带 HTTP 状态码（脱敏，不含响应正文敏感值）。"""

    def __init__(self, status: int) -> None:
        self.status = status


class APIProbe:
    """模型 API 预检器（需求 17）。

    Parameters
    ----------
    api_key / base_url / model_name:
        模型 API 配置。任一缺失 -> API_CONFIG_MISSING。
    resolver:
        可注入 DNS 解析函数 resolver(host) -> None（失败抛异常）。缺省用 socket。
    requester:
        可注入请求函数 requester(url, api_key, model_name, timeout) -> _HTTPStatus，
        可抛 ssl.SSLError / socket 相关异常。缺省用内置最小实现。
    timeout:
        预检网络超时（秒）。
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model_name: str | None = None,
        resolver: Callable[[str], Any] | None = None,
        requester: Callable[..., Any] | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url
        self.model_name = model_name
        self._resolver = resolver or _default_resolver
        self._requester = requester or _default_requester
        self.timeout = timeout

    def probe(self) -> APIProbeResult:
        """执行一次模型 API 预检并返回分类结果（快速失败，不重试）。"""
        start = time.time()
        # 17.2 配置缺失
        if not self.api_key or not self.base_url or not self.model_name:
            return self._done(API_CONFIG_MISSING, start, detail="api_key/base_url/model_name 缺失")
        host = _parse_host(self.base_url)
        if not host:
            return self._done(API_CONFIG_MISSING, start, detail="base_url 无法解析出 host")
        # 17.3 DNS
        try:
            self._resolver(host)
        except Exception as exc: # noqa: BLE001
            return self._done(API_DNS_ERROR, start, host=host, error_type=_type_name(exc))
        # 请求（区分 TLS / 连接 / HTTP 状态）
        try:
            resp = self._requester(self.base_url, self.api_key, self.model_name, self.timeout)
        except ssl.SSLError as exc:
            return self._done(API_TLS_ERROR, start, host=host, error_type=_type_name(exc))
        except ssl.CertificateError as exc:
            return self._done(API_TLS_ERROR, start, host=host, error_type=_type_name(exc))
        except Exception as exc: # noqa: BLE001 - 其余归连接错误
            return self._done(API_CONNECTION_ERROR, start, host=host, error_type=_type_name(exc))
        status = getattr(resp, "status", None)
        return self._classify_status(status, start, host)

    def _classify_status(self, status: int | None, start: float, host: str) -> APIProbeResult:
        """按 HTTP 状态码分类（需求 17.6-17.9）。"""
        if status is None:
            return self._done(API_CONNECTION_ERROR, start, host=host, detail="无 HTTP 状态码")
        if status in (401, 403):
            return self._done(API_AUTH_ERROR, start, host=host, http_status=status)
        if status == 429:
            return self._done(API_RATE_LIMITED, start, host=host, http_status=status)
        if 500 <= status <= 599:
            return self._done(API_SERVER_ERROR, start, host=host, http_status=status)
        # 其余（含 2xx/4xx 非鉴权）视为服务可达且可解析响应 -> READY
        return self._done(API_READY, start, host=host, http_status=status, ready=True)

    @staticmethod
    def _done(
        classification: str, start: float, *, host: str | None = None,
        http_status: int | None = None, error_type: str | None = None,
        detail: str | None = None, ready: bool = False,
    ) -> APIProbeResult:
        duration = time.time() - start
        logger.info("模型 API 预检: %s (host=%s status=%s error=%s) 耗时=%.2fs",
                    classification, host, http_status, error_type, duration)
        return APIProbeResult(
            classification=classification, ready=ready, host=host,
            http_status=http_status, error_type=error_type, detail=detail, duration=duration,
        )


def _parse_host(base_url: str) -> str | None:
    """从 base_url 解析主机名。带 scheme 用 urlparse，否则取首段。"""
    try:
        parsed = urlparse(base_url if "://" in base_url else "//" + base_url)
        return parsed.hostname
    except Exception: # noqa: BLE001
        return None


def _default_resolver(host: str) -> None:
    """默认 DNS 解析：socket.getaddrinfo，失败抛 socket.gaierror。"""
    socket.getaddrinfo(host, None)


def _default_requester(url: str, api_key: str, model_name: str, timeout: float) -> _HTTPStatus:
    """默认请求：对 base_url 发一次最小 GET，返回 HTTP 状态码（脱敏，不读正文）。

    用 urllib，Authorization 头只在请求内使用、绝不记录。TLS 失败抛 ssl.SSLError，
    连接失败抛 URLError/socket 异常，HTTP 错误码经 HTTPError 转为状态码返回。
    """
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _HTTPStatus(resp.status)
    except urllib.error.HTTPError as exc:
        return _HTTPStatus(exc.code)


def _type_name(err: BaseException | None) -> str:
    """取异常类型名（脱敏：只记类型，不记消息里可能含 URL/密钥的内容）。"""
    if err is None:
        return "Unknown"
    return type(err).__name__
