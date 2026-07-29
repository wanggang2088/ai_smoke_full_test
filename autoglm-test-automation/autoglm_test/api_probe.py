"""APIProbe - 模型 API 预检器（需求 17.1-17.9）。

在首个自然语言 TestStep 执行前，对模型 API 做一次预检，按失败环节分类快速失败：
config 缺失 / DNS / 连接 / 超时 / TLS / 鉴权(401,403) / 限流(429) / 服务端(5xx) / READY。

诊断增强：默认 requester 用 urllib，底层异常会被包进 urllib.error.URLError，
因此分类前先对异常做「根因解包」（URLError.reason），按根因分类并记录根因类型名、
socket 错误码（errno/winerror）、Windows 常见错误码提示、目标端点与当前生效代理配置。

TLS 栈对齐：默认 requester 的 TLS 上下文优先复用 certifi 的 CA bundle，与真实模型
调用（openai SDK / httpx，默认信任 certifi）保持同一套证书信任链，避免「预检用系统
CA 校验失败、真实调用用 certifi 却能连通」的 TLS 假失败误拦门禁；certifi 不可用时
回退系统默认 CA，并在日志中记录实际使用的 CA 来源（不含任何凭证）。

脱敏：绝不记录 api_key、授权头、令牌或请求正文中的敏感值，仅记录 Host、状态码、
阶段结果、异常类型/错误码和耗时；输出前再做一次 api_key 防御性替换，代理 URL 里的
用户名密码一律剥离。

可注入 resolver / requester 以便单测，不依赖真实网络。
"""
from __future__ import annotations

import logging
import socket
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

API_CONFIG_MISSING = "API_CONFIG_MISSING"
API_DNS_ERROR = "API_DNS_ERROR"
API_CONNECTION_ERROR = "API_CONNECTION_ERROR"
API_TLS_ERROR = "API_TLS_ERROR"
API_TIMEOUT = "API_TIMEOUT"
API_AUTH_ERROR = "API_AUTH_ERROR"
API_RATE_LIMITED = "API_RATE_LIMITED"
API_SERVER_ERROR = "API_SERVER_ERROR"
API_READY = "API_READY"

_REDACT_MARK = "***"
_MAX_UNWRAP_DEPTH = 3  # 根因解包最多 3 层，且带 id 去重防自引用死循环
_MAX_MSG_LEN = 160  # 根因消息截断长度
_MAX_DETAIL_LEN = 500  # 结果中的网络诊断 detail 长度上限
_MAX_LOG_DETAIL = 200  # 日志里 detail 截断长度
_PAC_KEYS = {"pac", "auto", "autoconfig", "auto_config", "proxy_pac", "proxy_auto_config"}

# Windows socket 错误码 → 定位提示（诊断关键：区分"端口不通"与"被本地策略拦截"）
_SOCKET_CODE_HINTS = {
    10013: "10013=被本地权限策略拦截（安全软件/防火墙/EDR 拦截出站连接）",
    10054: "10054=连接被对端重置",
    10060: "10060=连接超时（无响应，多为防火墙静默丢包）",
    10061: "10061=连接被拒绝（目标端口未监听或被主动拒绝）",
    10065: "10065=主机不可达（路由不通）",
    11001: "11001=DNS 解析失败（主机名未知）",
    111: "111=连接被拒绝（ECONNREFUSED）",
    110: "110=连接超时（ETIMEDOUT）",
}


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
    proxy_config: str | None = None # 探测到的代理配置（脱敏，已剥离用户名密码）

    def to_dict(self) -> dict[str, Any]:
        return {
            "classification": self.classification,
            "ready": self.ready,
            "host": self.host,
            "http_status": self.http_status,
            "error_type": self.error_type,
            "detail": self.detail,
            "duration": self.duration,
            "proxy_config": self.proxy_config,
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
        # 17.3 DNS（阶段独立探测，保持原有语义）
        try:
            self._resolver(host)
        except Exception as exc: # noqa: BLE001
            return self._fail_network(API_DNS_ERROR, start, host, _unwrap_reason(exc))
        # 请求（区分 TLS / 超时 / 连接 / HTTP 状态）
        try:
            resp = self._requester(self.base_url, self.api_key, self.model_name, self.timeout)
        except Exception as exc: # noqa: BLE001
            # urllib 会把底层异常包进 URLError，必须先解包到根因再分类，
            # 否则 TLS/连接被拒/超时全被误判成 API_CONNECTION_ERROR + URLError。
            root = _unwrap_reason(exc)
            return self._fail_network(_classify_exception(root), start, host, root)
        status = getattr(resp, "status", None)
        return self._classify_status(status, start, host)

    def _fail_network(
        self, classification: str, start: float, host: str, root: BaseException,
    ) -> APIProbeResult:
        """网络类失败：按根因分类，并补齐脱敏后的诊断信息（错误码/端点/代理）。"""
        proxy = _describe_proxies()
        detail = _truncate(self._sanitize("；".join(
            p for p in (
                _describe_root_cause(root),
                _describe_endpoint(self.base_url, host),
                f"proxy={proxy}",
            ) if p
        )), _MAX_DETAIL_LEN)
        return self._done(
            classification, start, host=host, error_type=_type_name(root),
            detail=detail, proxy_config=self._sanitize(proxy),
        )

    def _sanitize(self, text: str | None) -> str | None:
        """防御性脱敏：api_key 若出现在待输出文本里，一律替换为 ***。"""
        if not text:
            return text
        if self.api_key:
            text = text.replace(self.api_key, _REDACT_MARK)
        return text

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
        detail: str | None = None, ready: bool = False, proxy_config: str | None = None,
    ) -> APIProbeResult:
        duration = time.time() - start
        logger.info("模型 API 预检: %s (host=%s status=%s error=%s detail=%s) 耗时=%.2fs",
                    classification, host, http_status, error_type,
                    _truncate(detail, _MAX_LOG_DETAIL), duration)
        return APIProbeResult(
            classification=classification, ready=ready, host=host,
            http_status=http_status, error_type=error_type, detail=detail,
            duration=duration, proxy_config=proxy_config,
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


def _build_probe_ssl_context() -> ssl.SSLContext:
    """构建预检 TLS 上下文，优先复用 certifi 的 CA bundle（与真实模型栈对齐）。

    根因：真实模型调用走 openai SDK（底层 httpx），默认信任 certifi 的 CA 包；
    而预检默认走 urllib，信任的是 Python/OpenSSL 编译期配置的系统 CA。两套 CA 来源
    不一致时，会出现「预检 TLS 校验失败、真实调用却能连通」的错配，导致门禁假失败误拦。
    这里让预检优先用 certifi，与真实调用信任同一套证书；certifi 不可用时回退系统默认 CA。

    脱敏：只记录 CA 来源（certifi/system）与 certifi 路径（非密钥），不涉及任何凭证。
    """
    try:
        import certifi
        cafile = certifi.where()
        ctx = ssl.create_default_context(cafile=cafile)
        logger.info("模型 API 预检 TLS: 使用 certifi CA（与真实模型栈对齐）cafile=%s", cafile)
        return ctx
    except Exception as exc:  # noqa: BLE001 - certifi 缺失/加载失败回退系统 CA，不阻断预检
        logger.info(
            "模型 API 预检 TLS: certifi 不可用（%s），回退系统默认 CA（可能与真实模型栈不一致）",
            _type_name(exc),
        )
        return ssl.create_default_context()


def _default_requester(url: str, api_key: str, model_name: str, timeout: float) -> _HTTPStatus:
    """默认请求：对 base_url 发一次最小 GET，返回 HTTP 状态码（脱敏，不读正文）。

    用 urllib，Authorization 头只在请求内使用、绝不记录。TLS 失败抛 ssl.SSLError，
    连接失败抛 URLError/socket 异常，HTTP 错误码经 HTTPError 转为状态码返回。

    TLS 上下文优先复用 certifi 的 CA bundle（与真实模型栈 openai/httpx 对齐），
    避免「预检用系统 CA 校验失败、真实调用用 certifi 却能连通」的假失败误拦。
    """
    context = _build_probe_ssl_context()
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            return _HTTPStatus(resp.status)
    except urllib.error.HTTPError as exc:
        return _HTTPStatus(exc.code)


def _type_name(err: BaseException | None) -> str:
    """取异常类型名（脱敏：只记类型名本身）。"""
    if err is None:
        return "Unknown"
    return type(err).__name__


def _unwrap_reason(exc: BaseException, max_depth: int = 3) -> BaseException:
    """沿 BaseException.reason 解包根因，限制深度并防止循环引用。"""
    seen = {id(exc)}
    current = exc
    for _ in range(max(0, max_depth)):
        reason = getattr(current, "reason", None)
        if not isinstance(reason, BaseException) or id(reason) in seen:
            break
        seen.add(id(reason))
        current = reason
    return current


def _classify_exception(root: BaseException) -> str:
    """按根因异常判定分类（TLS / DNS / 超时 / 连接）。"""
    # SSLCertVerificationError 是 SSLError 子类；CertificateError 在新版本即 SSLCertVerificationError
    if isinstance(root, (ssl.SSLError, ssl.CertificateError)):
        return API_TLS_ERROR
    if isinstance(root, socket.gaierror):
        return API_DNS_ERROR
    # socket.timeout 在 3.10+ 即 TimeoutError 的别名，这里都写上兼容老版本
    if isinstance(root, (TimeoutError, socket.timeout)):
        return API_TIMEOUT
    return API_CONNECTION_ERROR


def _describe_root_cause(root: BaseException) -> str:
    """脱敏描述根因：类型名 + errno/winerror + Windows 错误码提示 + 截断消息。"""
    parts = [f"根因={_type_name(root)}"]
    codes: list[int] = []
    for attr in ("errno", "winerror"):
        code = getattr(root, attr, None)
        if isinstance(code, int):
            parts.append(f"{attr}={code}")
            codes.append(code)
    msg = _truncate(str(root), _MAX_MSG_LEN)
    if msg:
        parts.append(f"msg={msg}")
    for code in codes:
        hint = _SOCKET_CODE_HINTS.get(code)
        if hint:
            parts.append(hint)
    if isinstance(root, (TimeoutError, socket.timeout)):
        parts.append("超时（连接已建立但无响应/握手未完成，查带宽与服务端负载）")
    return " ".join(parts)


def _describe_endpoint(base_url: str | None, host: str | None) -> str:
    """描述目标端点 host:port（端口取显式端口，否则按 scheme 推断）。"""
    port: int | None = None
    scheme = ""
    try:
        parsed = urlparse(base_url if base_url and "://" in base_url else "//" + (base_url or ""))
        scheme = parsed.scheme or ""
        port = parsed.port
    except Exception: # noqa: BLE001 - 端点描述失败不应影响分类
        port = None
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else None
    return f"端点={host}:{port}" if port else f"端点={host}"


def _sanitize_proxy_url(url: str) -> str:
    """剥离代理凭据、路径、查询和片段，只保留 host:port。"""
    try:
        parsed = urlparse(url if "://" in url else "//" + url)
        host = parsed.hostname or ""
        return f"{host}:{parsed.port}" if parsed.port else host
    except (TypeError, ValueError):
        candidate = url.rsplit("@", 1)[-1].split("/", 1)[0]
        return candidate.split("?", 1)[0].split("#", 1)[0]


def _is_explicit_pac(scheme: str, value: str) -> bool:
    """仅识别明确的 PAC/自动配置项，不把普通静态代理误判为 PAC。"""
    normalized = scheme.lower().replace("-", "_")
    if normalized in _PAC_KEYS or "pac" in normalized or "autoconfig" in normalized:
        return True
    lowered = value.lower()
    return lowered.startswith(("pac+", "pac://")) or lowered.endswith(".pac")


def _describe_proxies() -> str:
    """用 urllib 探测代理，仅输出 scheme->host:port 及明确 PAC 提示。"""
    try:
        proxies = urllib.request.getproxies() or {}
    except Exception as exc:  # noqa: BLE001
        return f"probe_error->{_type_name(exc)}"
    if not proxies:
        return "none"
    items: list[str] = []
    pac_detected = False
    for scheme, raw_url in sorted(proxies.items()):
        url = str(raw_url)
        pac_detected = pac_detected or _is_explicit_pac(str(scheme), url)
        items.append(f"{scheme}->{_sanitize_proxy_url(url)}")
    if pac_detected:
        items.append("pac=detected(urllib不支持PAC自动配置)")
    return ",".join(items)


def _truncate(text: str | None, limit: int) -> str | None:
    """按长度截断文本（None 原样返回）。"""
    if text is None:
        return None
    return text if len(text) <= limit else text[:limit] + "..."
