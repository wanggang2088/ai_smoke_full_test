"""DiagnosticArtifact 单元测试（需求 19）。

覆盖 write_artifact 的正常落盘（返回相对路径 + SHA256 完整性哈希）、序列化失败/落盘
失败返回 success=False 且带 error_type、NAS syncer 成功/失败路径、以及 _redact 递归脱敏。

落盘使用 pytest tmp_path，测试自身不残留临时文件。
"""
from __future__ import annotations

import hashlib
import json
import os

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from autoglm_test.diagnostic_artifact import (
    ARTIFACT_FILENAME,
    _REDACTED,
    ArtifactWriteResult,
    DiagnosticArtifact,
    _redact,
    write_artifact,
)


def _sample_artifact() -> DiagnosticArtifact:
    return DiagnosticArtifact(
        device_readiness={"classification": "DEVICE_READY", "ready": True},
        screenshot_diagnostics=[{"classification": "OK", "avg_luma": 120}],
        api_probe={"classification": "API_READY", "host": "h.example.com"},
        agent_telemetry={"model_requests": [{"http_status": 200}]},
        timeouts=[],
    )


# ===========================================================================
# 正常落盘
# ===========================================================================
class TestWriteSuccess:
    def test_write_returns_relative_path_and_hash(self, tmp_path):
        art = _sample_artifact()
        res = write_artifact(art, str(tmp_path))
        assert res.success is True
        assert res.relative_path == ARTIFACT_FILENAME
        assert res.path == os.path.join(str(tmp_path), ARTIFACT_FILENAME)
        assert res.size_bytes > 0
        # 文件确实落盘
        assert os.path.isfile(res.path)

    def test_integrity_hash_matches_file_bytes(self, tmp_path):
        """完整性哈希等于落盘文件字节的 SHA256（需求 19.3）。"""
        res = write_artifact(_sample_artifact(), str(tmp_path))
        with open(res.path, "rb") as f:
            data = f.read()
        assert res.integrity_hash == hashlib.sha256(data).hexdigest()

    def test_written_json_is_parseable(self, tmp_path):
        res = write_artifact(_sample_artifact(), str(tmp_path))
        with open(res.path, "r", encoding="utf-8") as f:
            parsed = json.load(f)
        assert parsed["device_readiness"]["classification"] == "DEVICE_READY"
        assert parsed["api_probe"]["host"] == "h.example.com"

    def test_custom_filename(self, tmp_path):
        res = write_artifact(_sample_artifact(), str(tmp_path), filename="diag2.json")
        assert res.relative_path == "diag2.json"
        assert os.path.isfile(res.path)

    def test_creates_missing_output_dir(self, tmp_path):
        target = os.path.join(str(tmp_path), "nested", "run1")
        res = write_artifact(_sample_artifact(), target)
        assert res.success is True
        assert os.path.isfile(res.path)


# ===========================================================================
# 失败路径
# ===========================================================================
class TestWriteFailure:
    def test_serialization_failure(self, tmp_path):
        """序列化失败 → success=False 且带 error_type（default=str 兜底后仍失败的对象）。"""

        class _Unserializable:
            def __repr__(self):
                raise ValueError("boom repr")

        art = DiagnosticArtifact(extra={"bad": _Unserializable()})
        res = write_artifact(art, str(tmp_path))
        assert res.success is False
        assert res.error_type is not None
        assert res.integrity_hash is None

    def test_write_failure_returns_error_type(self, tmp_path):
        """落盘失败（输出路径被文件占用当作目录）→ success=False 且带 error_type。"""
        # 建一个同名文件占位，makedirs 到其子路径会失败
        blocker = os.path.join(str(tmp_path), "blocker")
        with open(blocker, "w") as f:
            f.write("x")
        target = os.path.join(blocker, "sub")  # blocker 是文件，不能当目录
        res = write_artifact(_sample_artifact(), target)
        assert res.success is False
        assert res.error_type is not None


# ===========================================================================
# NAS syncer 路径
# ===========================================================================
class TestSyncer:
    def test_sync_success(self, tmp_path):
        synced_paths = []
        res = write_artifact(
            _sample_artifact(), str(tmp_path),
            syncer=lambda p: synced_paths.append(p),
        )
        assert res.success is True
        assert res.synced is True
        assert res.sync_error_type is None
        assert synced_paths == [res.path]

    def test_sync_failure_records_error_type(self, tmp_path):
        """NAS 同步失败 → synced=False 且记录 sync_error_type（需求 19.6）。"""

        def bad_syncer(path):
            raise ConnectionError("nas unreachable")

        res = write_artifact(_sample_artifact(), str(tmp_path), syncer=bad_syncer)
        # 落盘本身成功，但同步失败，不判为整体成功语义
        assert res.success is True
        assert res.synced is False
        assert res.sync_error_type == "ConnectionError"

    def test_no_syncer_leaves_synced_none(self, tmp_path):
        res = write_artifact(_sample_artifact(), str(tmp_path))
        assert res.synced is None


# ===========================================================================
# 递归脱敏 _redact
# ===========================================================================
class TestRedact:
    def test_redacts_sensitive_keys(self):
        data = {
            "api_key": "sk-secret",
            "authorization": "Bearer xyz",
            "token": "tok-123",
            "normal": "keepme",
        }
        out = _redact(data)
        assert out["api_key"] == _REDACTED
        assert out["authorization"] == _REDACTED
        assert out["token"] == _REDACTED
        assert out["normal"] == "keepme"

    def test_redacts_nested(self):
        data = {"outer": {"api_key": "s", "inner": [{"token": "t", "ok": 1}]}}
        out = _redact(data)
        assert out["outer"]["api_key"] == _REDACTED
        assert out["outer"]["inner"][0]["token"] == _REDACTED
        assert out["outer"]["inner"][0]["ok"] == 1

    def test_case_insensitive_key_match(self):
        out = _redact({"API_KEY": "s", "Authorization": "b", "X-Token": "t"})
        assert out["API_KEY"] == _REDACTED
        assert out["Authorization"] == _REDACTED
        assert out["X-Token"] == _REDACTED

    def test_tuple_becomes_list(self):
        out = _redact({"vals": (1, 2, 3)})
        assert out["vals"] == [1, 2, 3]

    def test_to_dict_is_redacted(self):
        """DiagnosticArtifact.to_dict 输出已脱敏。"""
        art = DiagnosticArtifact(
            api_probe={"api_key": "super-secret", "host": "h"},
        )
        d = art.to_dict()
        assert "super-secret" not in json.dumps(d)
        assert d["api_probe"]["api_key"] == _REDACTED

    def test_written_artifact_never_leaks_secret(self, tmp_path):
        """端到端：落盘文件不含明文敏感值（需求 19.7）。"""
        art = DiagnosticArtifact(
            agent_telemetry={"authorization": "Bearer super-secret-token"},
        )
        res = write_artifact(art, str(tmp_path))
        with open(res.path, "r", encoding="utf-8") as f:
            content = f.read()
        assert "super-secret-token" not in content
        assert _REDACTED in content


# ===========================================================================
# 属性测试：_redact 对任意嵌套结构不泄漏敏感键、不抛异常
# ===========================================================================
class TestRedactProperties:
    @settings(max_examples=100)
    @given(
        st.recursive(
            st.one_of(st.integers(), st.text(max_size=20), st.booleans(), st.none()),
            lambda children: st.one_of(
                st.lists(children, max_size=4),
                st.dictionaries(st.text(max_size=10), children, max_size=4),
            ),
            max_leaves=20,
        )
    )
    def test_redact_never_raises_and_hides_sensitive_keys(self, obj):
        out = _redact(obj)

        def check(node):
            if isinstance(node, dict):
                for k, v in node.items():
                    if isinstance(k, str) and any(
                        s in k.lower()
                        for s in ("api_key", "apikey", "authorization",
                                  "token", "secret", "password", "bearer")
                    ):
                        assert v == _REDACTED
                    else:
                        check(v)
            elif isinstance(node, list):
                for v in node:
                    check(v)

        check(out)
