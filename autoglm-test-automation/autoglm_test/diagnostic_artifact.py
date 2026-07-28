"""DiagnosticArtifact - 结构化诊断产物（需求 19）。

聚合单次执行的：设备就绪预检、截图质量指标、API 预检、模型请求、PhoneAgent 循环、
超时清理事件，写入与报告相同的输出目录，并返回相对路径 + 完整性哈希（SHA256）。

脱敏（需求 19.7）：排除 API 密钥、授权头、令牌和未脱敏的动作敏感值。上游 telemetry /
api_probe / device_readiness 已做脱敏，这里再做一次保守键名过滤兜底。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

ARTIFACT_FILENAME = "diagnostic_artifact.json"

_SENSITIVE_KEYS = ("api_key", "apikey", "authorization", "token", "secret", "password", "bearer")
_REDACTED = "***REDACTED***"


@dataclass
class ArtifactWriteResult:
    """诊断产物落盘结果（需求 19.5 / 19.6）。"""
    success: bool
    path: str | None = None # 绝对路径
    relative_path: str | None = None # 相对报告目录的路径（写入 JSON 报告，需求 19.4）
    integrity_hash: str | None = None # 文件字节 SHA256（需求 19.4）
    size_bytes: int = 0
    error_type: str | None = None # 失败时的异常类型（需求 19.5）
    error_detail: str | None = None
    synced: bool | None = None # NAS 同步结果（需求 19.6），None=未尝试
    sync_error_type: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success, "path": self.path, "relative_path": self.relative_path,
            "integrity_hash": self.integrity_hash, "size_bytes": self.size_bytes,
            "error_type": self.error_type, "error_detail": self.error_detail,
            "synced": self.synced, "sync_error_type": self.sync_error_type,
        }


@dataclass
class DiagnosticArtifact:
    """单次执行的结构化诊断聚合体（需求 19.1 / 19.2）。"""
    device_readiness: dict[str, Any] | None = None
    screenshot_diagnostics: list[dict[str, Any]] = field(default_factory=list)
    api_probe: dict[str, Any] | None = None
    agent_telemetry: dict[str, Any] | None = None
    timeouts: list[dict[str, Any]] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """导出为可 JSON 序列化的脱敏字典。"""
        return _redact({
            "device_readiness": self.device_readiness,
            "screenshot_diagnostics": self.screenshot_diagnostics,
            "api_probe": self.api_probe,
            "agent_telemetry": self.agent_telemetry,
            "timeouts": self.timeouts,
            "extra": self.extra,
        })


def write_artifact(
    artifact: DiagnosticArtifact,
    output_dir: str,
    *,
    filename: str = ARTIFACT_FILENAME,
    syncer: Any = None,
) -> ArtifactWriteResult:
    """将诊断产物写入 output_dir，返回相对路径 + 完整性哈希（需求 19.3 / 19.4）。

    落盘失败（需求 19.5）：不抛出，返回 success=False 并记录 error_type/detail，由调用方
    据此在 SuiteResult 标注失败、不将本次运行判为成功。
    syncer（需求 19.6）：可选 syncer(path)->None，用于同步到 NAS；同步失败记录
    sync_error_type，同样不将运行判为成功。
    """
    try:
        data = artifact.to_dict()
        payload = json.dumps(data, ensure_ascii=False, indent=2, default=str).encode("utf-8")
    except Exception as exc: # noqa: BLE001
        logger.error("诊断产物序列化失败: %s", type(exc).__name__)
        return ArtifactWriteResult(success=False, error_type=type(exc).__name__, error_detail=str(exc))
    try:
        os.makedirs(output_dir, exist_ok=True)
        path = os.path.join(output_dir, filename)
        with open(path, "wb") as f:
            f.write(payload)
        integrity_hash = hashlib.sha256(payload).hexdigest()
    except Exception as exc: # noqa: BLE001
        logger.error("诊断产物落盘失败: %s", type(exc).__name__)
        return ArtifactWriteResult(success=False, error_type=type(exc).__name__, error_detail=str(exc))
    result = ArtifactWriteResult(
        success=True, path=path, relative_path=filename,
        integrity_hash=integrity_hash, size_bytes=len(payload),
    )
    if syncer is not None:
        try:
            syncer(path)
            result.synced = True
        except Exception as exc: # noqa: BLE001
            logger.error("诊断产物 NAS 同步失败: %s", type(exc).__name__)
            result.synced = False
            result.sync_error_type = type(exc).__name__
    return result


def _redact(obj: Any) -> Any:
    """递归脱敏：命中敏感键名的值替换为占位符（需求 19.7 兜底）。"""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and any(s in k.lower() for s in _SENSITIVE_KEYS):
                out[k] = _REDACTED
            else:
                out[k] = _redact(v)
        return out
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    if isinstance(obj, tuple):
        return [_redact(v) for v in obj]
    return obj
