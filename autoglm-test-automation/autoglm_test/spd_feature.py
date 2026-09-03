"""SPD 特性支持查询与用例门控。

SPD 原始响应仅在内存中解析，不写入日志、报告或缓存文件。对外只暴露
“支持 / 不支持 / 查询异常”三态以及用例声明的特性编码。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol


SPD_UNSUPPORTED_PREFIX = "SPD_UNSUPPORTED:"
SPD_QUERY_ERROR_PREFIX = "SPD_QUERY_ERROR:"

_REQUIRED_ENV_KEYS = (
    "SPD_LOGIN_URL",
    "SPD_PROJECT_LIST_URL",
    "SPD_PRODUCT_SPECIFICATION_URL",
    "SPD_FEATURE_CONFIG_URL",
    "SPD_GOOGLE_FEATURE_URL",
    "SPD_USERNAME",
    "SPD_PASSWORD",
)
_TOKEN_EXPIRED_HINTS = ("token", "登录", "认证", "过期", "失效", "未授权")
_PROJECT_SPLIT_RE = re.compile(r"[-_\s()（）]+")
_PARENTHESES_RE = re.compile(r"\s*[（(][^）)]*[）)]\s*$")
_TOS_VERSION_RE = re.compile(r"\d+(?:\.\d+)*")
SPD_FEATURE_CODE_RE = re.compile(r"^SF-\d{6}-\d{6}$")

_PROCESS_CACHE_LOCK = threading.Lock()
_PROCESS_FEATURE_CACHE: dict[
    tuple[tuple[str, ...], str, str], tuple[float, dict[str, dict[str, str]]]
] = {}
_PROCESS_ERROR_CACHE: dict[
    tuple[tuple[str, ...], str, str], tuple[float, "SpdQueryError"]
] = {}
_PROCESS_RATE_LIMIT_LOCK = threading.Lock()
_PROCESS_LAST_REQUEST_AT = 0.0
_PROCESS_LAST_REQUEST_INTERVAL = 0.0


class SpdQueryError(RuntimeError):
    """可安全进入报告的 SPD 查询异常，不携带 URL、凭据或响应正文。"""


class _TokenExpiredError(SpdQueryError):
    pass


@dataclass(frozen=True)
class SpdConfig:
    login_url: str
    project_list_url: str
    product_specification_url: str
    feature_config_url: str
    google_feature_url: str
    username: str
    password: str
    login_username_field: str = "username"
    login_password_field: str = "password"
    auth_json_path: str = ""
    rtoken_json_path: str = ""
    timeout_seconds: float = 15.0
    min_request_interval_seconds: float = 1.0
    success_cache_ttl_seconds: float = 300.0
    error_cache_ttl_seconds: float = 30.0

    @classmethod
    def from_environment(cls, env_file: str | Path | None = None) -> "SpdConfig":
        """从进程环境和 Agent 普通 ``.env`` 读取配置，进程环境优先。"""
        values = _read_env_file(_resolve_env_file(env_file))

        def get(name: str, default: str = "") -> str:
            return os.environ.get(name, "").strip() or values.get(name, "").strip() or default

        missing = [name for name in _REQUIRED_ENV_KEYS if not get(name)]
        if missing:
            raise SpdQueryError("SPD 配置不完整，缺少环境变量: " + ", ".join(missing))

        timeout = _positive_float(get("SPD_TIMEOUT_SECONDS", "15"), "SPD_TIMEOUT_SECONDS")
        interval = _non_negative_float(
            get("SPD_MIN_REQUEST_INTERVAL_SECONDS", "1"),
            "SPD_MIN_REQUEST_INTERVAL_SECONDS",
        )
        success_ttl = _positive_float(
            get("SPD_SUCCESS_CACHE_TTL_SECONDS", "300"),
            "SPD_SUCCESS_CACHE_TTL_SECONDS",
        )
        error_ttl = _positive_float(
            get("SPD_ERROR_CACHE_TTL_SECONDS", "30"),
            "SPD_ERROR_CACHE_TTL_SECONDS",
        )
        return cls(
            login_url=get("SPD_LOGIN_URL"),
            project_list_url=get("SPD_PROJECT_LIST_URL"),
            product_specification_url=get("SPD_PRODUCT_SPECIFICATION_URL"),
            feature_config_url=get("SPD_FEATURE_CONFIG_URL"),
            google_feature_url=get("SPD_GOOGLE_FEATURE_URL"),
            username=get("SPD_USERNAME"),
            password=get("SPD_PASSWORD"),
            login_username_field=get("SPD_LOGIN_USERNAME_FIELD", "username"),
            login_password_field=get("SPD_LOGIN_PASSWORD_FIELD", "password"),
            auth_json_path=get("SPD_LOGIN_AUTH_JSON_PATH"),
            rtoken_json_path=get("SPD_LOGIN_RTOKEN_JSON_PATH"),
            timeout_seconds=timeout,
            min_request_interval_seconds=interval,
            success_cache_ttl_seconds=success_ttl,
            error_cache_ttl_seconds=error_ttl,
        )


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    headers: Mapping[str, str]
    body: dict[str, Any]


class HttpTransport(Protocol):
    def post_json(
        self,
        url: str,
        headers: Mapping[str, str],
        body: Mapping[str, Any],
        timeout: float,
    ) -> HttpResponse: ...


class UrllibTransport:
    """仅返回已解析 JSON；异常信息不包含响应正文。"""

    def post_json(
        self,
        url: str,
        headers: Mapping[str, str],
        body: Mapping[str, Any],
        timeout: float,
    ) -> HttpResponse:
        request = urllib.request.Request(
            url=url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", **dict(headers)},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = int(response.status)
                response_headers = dict(response.headers.items())
                payload = response.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise _TokenExpiredError("SPD 认证已失效") from exc
            raise SpdQueryError(f"SPD 接口请求失败（HTTP {exc.code}）") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SpdQueryError(f"SPD 接口请求失败（{type(exc).__name__}）") from exc

        try:
            parsed = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SpdQueryError("SPD 接口响应不是有效 JSON") from exc
        if not isinstance(parsed, dict):
            raise SpdQueryError("SPD 接口响应根节点必须是对象")
        return HttpResponse(status_code=status, headers=response_headers, body=parsed)


class RequestRateLimiter:
    """进程内共享串行限速器；多个 SPD client 也遵守同一最小请求间隔。"""

    def __init__(self, min_interval_seconds: float) -> None:
        self._min_interval = max(0.0, float(min_interval_seconds))

    def wait(self) -> None:
        global _PROCESS_LAST_REQUEST_AT, _PROCESS_LAST_REQUEST_INTERVAL
        with _PROCESS_RATE_LIMIT_LOCK:
            interval = max(self._min_interval, _PROCESS_LAST_REQUEST_INTERVAL)
            remaining = interval - (time.monotonic() - _PROCESS_LAST_REQUEST_AT)
            if remaining > 0:
                time.sleep(remaining)
            _PROCESS_LAST_REQUEST_AT = time.monotonic()
            _PROCESS_LAST_REQUEST_INTERVAL = self._min_interval


class SpdClient:
    """按项目→产品规格→普通/Google 功能顺序读取 SPD 特性配置。"""

    def __init__(
        self,
        config: SpdConfig,
        transport: HttpTransport | None = None,
        rate_limiter: RequestRateLimiter | None = None,
    ) -> None:
        self.config = config
        self.transport = transport or UrllibTransport()
        self.rate_limiter = rate_limiter or RequestRateLimiter(
            config.min_request_interval_seconds
        )
        self._auth = ""
        self._rtoken = ""

    def fetch_feature_support(
        self, product_name: str, tos_version: str
    ) -> dict[str, dict[str, str]]:
        candidates = self._project_candidates(product_name)
        if not candidates:
            raise SpdQueryError("SPD 未找到匹配的项目")

        for project in candidates:
            project_bid = _required_text(project, "bid", "SPD 项目信息缺少 bid")
            specification_bid = self._product_specification_bid(project_bid, tos_version)
            if not specification_bid:
                continue
            common = self._common_features(specification_bid)
            google = self._google_features(specification_bid)
            merged = {**common, **google}
            indexed = _feature_market_support(merged)
            if indexed:
                return indexed
        raise SpdQueryError("SPD 未找到匹配版本的有效特性配置")

    def _login(self) -> None:
        response = self._post(
            self.config.login_url,
            {},
            {
                self.config.login_username_field: self.config.username,
                self.config.login_password_field: self.config.password,
            },
        )
        auth = _extract_header(response.headers, "P-Auth")
        rtoken = _extract_header(response.headers, "P-Rtoken")
        if self.config.auth_json_path:
            auth = _json_path(response.body, self.config.auth_json_path)
        if self.config.rtoken_json_path:
            rtoken = _json_path(response.body, self.config.rtoken_json_path)
        if not auth:
            auth = _direct_or_data_value(response.body, "P-Auth", "P_Auth")
        if not rtoken:
            rtoken = _direct_or_data_value(response.body, "P-Rtoken", "P_Rtoken")
        if not auth or not rtoken:
            raise SpdQueryError(
                "SPD 登录响应缺少 P-Auth/P-Rtoken；请配置响应 JSON 路径环境变量"
            )
        self._auth = str(auth)
        self._rtoken = str(rtoken)

    def _authenticated_post(self, url: str, body: Mapping[str, Any]) -> dict[str, Any]:
        if not self._auth or not self._rtoken:
            self._login()
        try:
            response = self._post(
                url,
                {"P-Auth": self._auth, "P-Rtoken": self._rtoken},
                body,
            )
            if _body_reports_token_expired(response.body):
                raise _TokenExpiredError("SPD 认证已失效")
            return response.body
        except _TokenExpiredError:
            self._auth = ""
            self._rtoken = ""
            self._login()
            return self._post(
                url,
                {"P-Auth": self._auth, "P-Rtoken": self._rtoken},
                body,
            ).body

    def _post(
        self, url: str, headers: Mapping[str, str], body: Mapping[str, Any]
    ) -> HttpResponse:
        self.rate_limiter.wait()
        return self.transport.post_json(
            url=url,
            headers=headers,
            body=body,
            timeout=self.config.timeout_seconds,
        )

    def _project_candidates(self, product_name: str) -> list[dict[str, Any]]:
        payload = self._authenticated_post(self.config.project_list_url, {})
        projects = _success_data_list(payload, "项目列表")
        normalized_product = _normalize_project_name(product_name)
        ranked: list[tuple[tuple[int, int], int, dict[str, Any]]] = []
        for index, project in enumerate(projects):
            if not isinstance(project, dict):
                raise SpdQueryError("SPD 项目列表记录必须是对象")
            name = str(project.get("name") or "").strip()
            rank = _project_match_rank(normalized_product, name)
            if rank is not None:
                ranked.append((rank, index, project))
        ranked.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in ranked]

    def _product_specification_bid(self, project_bid: str, tos_version: str) -> str:
        payload = self._authenticated_post(
            self.config.product_specification_url,
            {"projectBid": project_bid},
        )
        specifications = _success_data_list(payload, "产品规格列表")
        for item in specifications:
            if not isinstance(item, dict):
                raise SpdQueryError("SPD 产品规格记录必须是对象")
            if str(item.get("tosVersion") or "") == tos_version:
                return str(item.get("bid") or "").strip()
        return ""

    def _common_features(self, bid: str) -> dict[str, dict[str, Any]]:
        payload = self._authenticated_post(
            self.config.feature_config_url,
            {"bid": bid, "current": 1, "size": 99999, "myRelated": False},
        )
        _expect_success(payload, "普通功能列表")
        data = payload.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("records"), list):
            raise SpdQueryError("SPD 普通功能列表响应结构异常")
        return _index_features(data["records"], "lv4Code", "普通功能")

    def _google_features(self, bid: str) -> dict[str, dict[str, Any]]:
        payload = self._authenticated_post(
            self.config.google_feature_url,
            {"bid": bid},
        )
        features = _success_data_list(payload, "Google 功能列表")
        return _index_features(features, "googleConfigCode", "Google 功能")


@dataclass(frozen=True)
class DeviceSpdFacts:
    product_name: str
    tos_version: str
    market: str


class SpdGateStatus(Enum):
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    QUERY_ERROR = "query_error"


@dataclass(frozen=True)
class SpdGateResult:
    status: SpdGateStatus
    required_features: tuple[str, ...]
    unsupported_features: tuple[str, ...] = ()
    message: str = ""


class SpdFeatureGate:
    """每个 Runner 实例至多查询一次 SPD，并对多特性执行 AND 判定。"""

    def __init__(
        self,
        getprop: Callable[[str], str],
        client_factory: Callable[[], SpdClient] | None = None,
    ) -> None:
        self._getprop = getprop
        self._client_factory = client_factory or (
            lambda: SpdClient(SpdConfig.from_environment())
        )
        self._loaded = False
        self._facts: DeviceSpdFacts | None = None
        self._feature_support: dict[str, dict[str, str]] = {}
        self._load_error: SpdQueryError | None = None

    def evaluate(self, required_features: list[str] | tuple[str, ...]) -> SpdGateResult:
        required = tuple(required_features)
        if not required:
            return SpdGateResult(SpdGateStatus.SUPPORTED, required)
        self._load_once()
        if self._load_error is not None:
            return SpdGateResult(
                SpdGateStatus.QUERY_ERROR,
                required,
                message=str(self._load_error),
            )
        assert self._facts is not None
        unsupported = tuple(
            code
            for code in required
            if self._feature_support.get(code, {}).get(self._facts.market) != "1"
        )
        if unsupported:
            return SpdGateResult(
                SpdGateStatus.UNSUPPORTED,
                required,
                unsupported_features=unsupported,
                message=(
                    f"{SPD_UNSUPPORTED_PREFIX} 当前机型不支持用例要求的 SPD 特性（"
                    + ", ".join(unsupported)
                    + "）"
                ),
            )
        return SpdGateResult(SpdGateStatus.SUPPORTED, required)

    def _load_once(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        cache_key: tuple[tuple[str, ...], str, str] | None = None
        error_from_cache = False
        try:
            self._facts = read_device_spd_facts(self._getprop)
            client = self._client_factory()
            config = getattr(client, "config", None)
            success_ttl = float(getattr(config, "success_cache_ttl_seconds", 300.0))
            error_ttl = float(getattr(config, "error_cache_ttl_seconds", 30.0))
            cache_key = (
                _cache_identity(config),
                self._facts.product_name,
                self._facts.tos_version,
            )
            now = time.monotonic()
            with _PROCESS_CACHE_LOCK:
                cached_error = _PROCESS_ERROR_CACHE.get(cache_key)
                if cached_error is not None:
                    cached_at, error = cached_error
                    if now - cached_at < error_ttl:
                        error_from_cache = True
                        raise error
                    del _PROCESS_ERROR_CACHE[cache_key]
                cached_entry = _PROCESS_FEATURE_CACHE.get(cache_key)
                if cached_entry is not None:
                    cached_at, cached = cached_entry
                    if now - cached_at >= success_ttl:
                        del _PROCESS_FEATURE_CACHE[cache_key]
                        cached = None
                else:
                    cached = None
                if cached is None:
                    cached = client.fetch_feature_support(
                        self._facts.product_name,
                        self._facts.tos_version,
                    )
                    _PROCESS_FEATURE_CACHE[cache_key] = (time.monotonic(), cached)
                    _PROCESS_ERROR_CACHE.pop(cache_key, None)
                self._feature_support = cached
        except SpdQueryError as exc:
            if self._facts is not None and cache_key is not None and not error_from_cache:
                with _PROCESS_CACHE_LOCK:
                    _PROCESS_ERROR_CACHE[cache_key] = (time.monotonic(), exc)
            self._load_error = exc
        except Exception as exc:  # noqa: BLE001 - 转成脱敏后的稳定平台错误
            self._load_error = SpdQueryError(
                f"SPD 查询发生未预期异常（{type(exc).__name__}）"
            )


def _cache_identity(config: SpdConfig | None) -> tuple[str, ...]:
    """生成仅驻留内存的缓存隔离键；不保存密码，也不输出到日志或报告。"""
    if config is None:
        return ("injected-client",)
    return (
        config.login_url,
        config.project_list_url,
        config.product_specification_url,
        config.feature_config_url,
        config.google_feature_url,
        config.username,
    )


def read_device_spd_facts(getprop: Callable[[str], str]) -> DeviceSpdFacts:
    """严格读取设备事实；任一关键值缺失都判查询异常，不伪装成不支持。"""
    raw_product = _safe_getprop(getprop, "ro.product.name")
    raw_tos = _safe_getprop(getprop, "ro.tranos.version")
    market = _safe_getprop(getprop, "ro.tran.sw.market")
    if not market:
        market = _safe_getprop(getprop, "ro.tr_build.sw_market")
    if not market and "-" in raw_product:
        market = raw_product.rsplit("-", 1)[1]
    market = market.strip().upper()
    if not raw_product:
        raise SpdQueryError("读取设备 SPD 属性失败：ro.product.name 为空")
    if not raw_tos:
        raise SpdQueryError("读取设备 SPD 属性失败：ro.tranos.version 为空")
    if not market:
        raise SpdQueryError("读取设备 SPD 属性失败：市场属性为空")
    match = _TOS_VERSION_RE.search(raw_tos)
    if match is None:
        raise SpdQueryError("读取设备 SPD 属性失败：tOS 版本无法解析")
    product = raw_product.strip()
    suffix = "-" + market
    if product.upper().endswith(suffix):
        product = product[: -len(suffix)].rstrip("-_")
    if not product:
        raise SpdQueryError("读取设备 SPD 属性失败：产品名无法解析")
    return DeviceSpdFacts(product_name=product, tos_version=match.group(0), market=market)


def _safe_getprop(getprop: Callable[[str], str], name: str) -> str:
    try:
        return str(getprop(name) or "").strip()
    except Exception as exc:  # noqa: BLE001 - 不把 adb stderr 或命令原文带入报告
        raise SpdQueryError(f"读取设备 SPD 属性失败：{name}（{type(exc).__name__}）") from exc


def _resolve_env_file(env_file: str | Path | None) -> Path:
    if env_file is not None:
        return Path(env_file)
    return Path(__file__).resolve().parent.parent / ".env"


def _read_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        result: dict[str, str] = {}
        for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            result[key.strip()] = value.strip().strip("\"'")
        return result
    except OSError as exc:
        raise SpdQueryError(f"SPD .env 配置读取失败（{type(exc).__name__}）") from exc


def _positive_float(raw: str, name: str) -> float:
    value = _non_negative_float(raw, name)
    if value <= 0:
        raise SpdQueryError(f"SPD 配置 {name} 必须大于 0")
    return value


def _non_negative_float(raw: str, name: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise SpdQueryError(f"SPD 配置 {name} 必须是数字") from exc
    if value < 0:
        raise SpdQueryError(f"SPD 配置 {name} 不能小于 0")
    return value


def _extract_header(headers: Mapping[str, str], name: str) -> str:
    expected = name.lower()
    for key, value in headers.items():
        if str(key).lower() == expected:
            return str(value or "").strip()
    return ""


def _json_path(payload: Mapping[str, Any], path: str) -> str:
    current: Any = payload
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return ""
        current = current[part]
    return str(current or "").strip()


def _direct_or_data_value(payload: Mapping[str, Any], *keys: str) -> str:
    containers = [payload]
    if isinstance(payload.get("data"), Mapping):
        containers.append(payload["data"])
    lowered_keys = {key.lower() for key in keys}
    for container in containers:
        for key, value in container.items():
            if str(key).lower() in lowered_keys:
                return str(value or "").strip()
    return ""


def _body_reports_token_expired(payload: Mapping[str, Any]) -> bool:
    message = str(payload.get("msg") or payload.get("message") or "").lower()
    return bool(message) and any(hint in message for hint in _TOKEN_EXPIRED_HINTS) and (
        "success" not in message
    )


def _expect_success(payload: Mapping[str, Any], label: str) -> None:
    message = str(payload.get("msg") or "")
    if "success" not in message.lower():
        raise SpdQueryError(f"SPD {label}请求未成功")


def _success_data_list(payload: Mapping[str, Any], label: str) -> list[Any]:
    _expect_success(payload, label)
    data = payload.get("data")
    if not isinstance(data, list):
        raise SpdQueryError(f"SPD {label}响应结构异常")
    return data


def _required_text(payload: Mapping[str, Any], key: str, error: str) -> str:
    value = str(payload.get(key) or "").strip()
    if not value:
        raise SpdQueryError(error)
    return value


def _normalize_project_name(value: str) -> str:
    return str(value or "").strip().upper()


def _project_match_rank(product: str, project_name: str) -> tuple[int, int] | None:
    normalized = _normalize_project_name(project_name)
    without_parentheses = _PARENTHESES_RE.sub("", normalized).strip()
    tokens = tuple(token for token in _PROJECT_SPLIT_RE.split(normalized) if token)
    if normalized == product:
        base = 0
    elif without_parentheses == product:
        base = 1
    elif product in tokens or normalized.startswith(product + "-") or normalized.startswith(product + "_"):
        base = 3 if "ANDROID" in normalized else 2
    else:
        return None
    return (4 if "SUNMAO" in normalized else base, len(normalized))


def _index_features(
    records: list[Any], code_field: str, label: str
) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for item in records:
        if not isinstance(item, dict):
            raise SpdQueryError(f"SPD {label}记录必须是对象")
        code = str(item.get(code_field) or "").strip()
        if code:
            indexed[code] = item
    return indexed


def _feature_market_support(
    features: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for code, feature in features.items():
        if "marketInfoList" not in feature:
            continue
        market_items = feature.get("marketInfoList")
        if not isinstance(market_items, list):
            raise SpdQueryError("SPD 功能市场配置结构异常")
        markets: dict[str, str] = {}
        for item in market_items:
            if not isinstance(item, dict):
                raise SpdQueryError("SPD 功能市场记录必须是对象")
            market = str(item.get("market") or "").strip().upper()
            value = str(item.get("value") or "").strip()
            if not market or not value:
                continue
            markets[market] = "0" if "不参加" in value or "不支持" in value else "1"
        result[str(code)] = markets
    return result
