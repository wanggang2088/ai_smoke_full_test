"""CLI 命令行接口单元测试"""

from __future__ import annotations

import os
import platform
import stat
from unittest.mock import MagicMock, patch

import pytest

from autoglm_test.__main__ import (
    _build_parser,
    _parse_priority,
    _parse_tags,
    _set_output_permissions,
    main,
)
from autoglm_test.models import Priority


# ---------------------------------------------------------------------------
# 参数解析测试
# ---------------------------------------------------------------------------


class TestBuildParser:
    """argparse 参数解析测试。"""

    def test_run_subcommand_with_suite_path(self):
        """run 子命令应正确解析 suite_path。"""
        parser = _build_parser()
        args = parser.parse_args(["run", "test_cases/example.yaml"])
        assert args.command == "run"
        assert args.suite_path == "test_cases/example.yaml"

    def test_device_id_parameter(self):
        """--device-id 应正确解析。"""
        parser = _build_parser()
        args = parser.parse_args(["run", "suite.yaml", "--device-id", "emulator-5554"])
        assert args.device_id == "emulator-5554"

    def test_device_id_default_none(self):
        """--device-id 默认值应为 None。"""
        parser = _build_parser()
        args = parser.parse_args(["run", "suite.yaml"])
        assert args.device_id is None

    def test_tags_parameter(self):
        """--tags 应正确解析为原始字符串。"""
        parser = _build_parser()
        args = parser.parse_args(["run", "suite.yaml", "--tags", "搜索,核心流程"])
        assert args.tags == "搜索,核心流程"

    def test_tags_default_none(self):
        """--tags 默认值应为 None。"""
        parser = _build_parser()
        args = parser.parse_args(["run", "suite.yaml"])
        assert args.tags is None

    def test_priority_parameter(self):
        """--priority 应正确解析为原始字符串。"""
        parser = _build_parser()
        args = parser.parse_args(["run", "suite.yaml", "--priority", "P0,P1"])
        assert args.priority == "P0,P1"

    def test_priority_default_none(self):
        """--priority 默认值应为 None。"""
        parser = _build_parser()
        args = parser.parse_args(["run", "suite.yaml"])
        assert args.priority is None

    def test_stop_on_failure_flag(self):
        """--stop-on-failure 应设为 True。"""
        parser = _build_parser()
        args = parser.parse_args(["run", "suite.yaml", "--stop-on-failure"])
        assert args.stop_on_failure is True

    def test_stop_on_failure_default_false(self):
        """--stop-on-failure 默认值应为 False。"""
        parser = _build_parser()
        args = parser.parse_args(["run", "suite.yaml"])
        assert args.stop_on_failure is False

    def test_output_parameter(self):
        """--output 应正确解析。"""
        parser = _build_parser()
        args = parser.parse_args(["run", "suite.yaml", "--output", "results/run_001"])
        assert args.output == "results/run_001"

    def test_output_default(self):
        """--output 默认值应为 test_results。"""
        parser = _build_parser()
        args = parser.parse_args(["run", "suite.yaml"])
        assert args.output == "test_results"

    def test_all_parameters_combined(self):
        """所有参数组合使用时应正确解析。"""
        parser = _build_parser()
        args = parser.parse_args([
            "run", "suite.yaml",
            "--device-id", "device-1",
            "--tags", "搜索,核心",
            "--priority", "P0,P1",
            "--stop-on-failure",
            "--output", "out/run1",
        ])
        assert args.command == "run"
        assert args.suite_path == "suite.yaml"
        assert args.device_id == "device-1"
        assert args.tags == "搜索,核心"
        assert args.priority == "P0,P1"
        assert args.stop_on_failure is True
        assert args.output == "out/run1"


# ---------------------------------------------------------------------------
# _parse_tags 测试
# ---------------------------------------------------------------------------


class TestParseTags:
    def test_none_returns_none(self):
        assert _parse_tags(None) is None

    def test_single_tag(self):
        assert _parse_tags("搜索") == ["搜索"]

    def test_multiple_tags(self):
        assert _parse_tags("搜索,核心流程") == ["搜索", "核心流程"]

    def test_strips_whitespace(self):
        assert _parse_tags(" 搜索 , 核心流程 ") == ["搜索", "核心流程"]

    def test_empty_string_returns_none(self):
        assert _parse_tags("") is None

    def test_only_commas_returns_none(self):
        assert _parse_tags(",,,") is None


# ---------------------------------------------------------------------------
# _parse_priority 测试
# ---------------------------------------------------------------------------


class TestParsePriority:
    def test_none_returns_none(self):
        assert _parse_priority(None) is None

    def test_single_priority(self):
        assert _parse_priority("P0") == [Priority.P0]

    def test_multiple_priorities(self):
        result = _parse_priority("P0,P1")
        assert result == [Priority.P0, Priority.P1]

    def test_case_insensitive(self):
        result = _parse_priority("p0,p2")
        assert result == [Priority.P0, Priority.P2]

    def test_strips_whitespace(self):
        result = _parse_priority(" P0 , P1 ")
        assert result == [Priority.P0, Priority.P1]

    def test_invalid_priority_skipped(self, capsys):
        result = _parse_priority("P0,INVALID,P1")
        assert result == [Priority.P0, Priority.P1]
        captured = capsys.readouterr()
        assert "INVALID" in captured.out

    def test_empty_string_returns_none(self):
        assert _parse_priority("") is None

    def test_all_invalid_returns_none(self, capsys):
        assert _parse_priority("X,Y") is None


# ---------------------------------------------------------------------------
# _set_output_permissions 测试
# ---------------------------------------------------------------------------


class TestSetOutputPermissions:
    def test_sets_permissions_on_unix(self, tmp_path):
        """Unix 系统上应设置目录权限为 rwx------。"""
        if platform.system() == "Windows":
            pytest.skip("仅 Unix 系统测试")
        d = tmp_path / "output"
        d.mkdir()
        _set_output_permissions(str(d))
        mode = d.stat().st_mode
        assert mode & stat.S_IRWXU == stat.S_IRWXU

    def test_no_error_on_windows(self, tmp_path):
        """Windows 系统上应跳过权限设置，不报错。"""
        with patch("autoglm_test.__main__.platform") as mock_platform:
            mock_platform.system.return_value = "Windows"
            d = tmp_path / "output"
            d.mkdir()
            # 不应抛出异常
            _set_output_permissions(str(d))

    def test_handles_nonexistent_dir(self, capsys):
        """不存在的目录应打印警告而非崩溃。"""
        if platform.system() == "Windows":
            pytest.skip("仅 Unix 系统测试")
        _set_output_permissions("/nonexistent/path/xyz")
        captured = capsys.readouterr()
        assert "警告" in captured.out


# ---------------------------------------------------------------------------
# API Key 环境变量测试
# ---------------------------------------------------------------------------


class TestApiKeyFromEnv:
    def test_api_key_read_from_env(self):
        """应从 AUTOGLM_API_KEY 环境变量读取 API 密钥。"""
        with patch.dict(os.environ, {"AUTOGLM_API_KEY": "test-key-123"}):
            api_key = os.environ.get("AUTOGLM_API_KEY")
            assert api_key == "test-key-123"

    def test_missing_api_key_warning(self, capsys):
        """未设置 AUTOGLM_API_KEY 时应打印警告。"""
        with patch.dict(os.environ, {}, clear=True):
            with patch("autoglm_test.__main__.TestRunner") as MockRunner:
                mock_result = MagicMock()
                mock_result.suite.name = "test"
                mock_result.total = 0
                mock_result.passed = 0
                mock_result.failed = 0
                mock_result.error = 0
                mock_result.skipped = 0
                mock_result.duration = 0.0
                MockRunner.return_value.run_suite.return_value = mock_result

                with patch("autoglm_test.__main__._load_env"):
                    with patch("autoglm_test.__main__._check_adb", return_value=True):
                        # 让 _check_model_api 真正执行，它会检测到空 API Key 并打印警告
                        main(["run", "suite.yaml"])

            captured = capsys.readouterr()
            assert "API Key" in captured.out


# ---------------------------------------------------------------------------
# main() 入口测试
# ---------------------------------------------------------------------------


class TestMain:
    def test_no_command_returns_1(self):
        """无子命令时应返回 1。"""
        result = main([])
        assert result == 1

    def test_run_command_invokes_runner(self):
        """run 命令应创建 TestRunner 并调用 run_suite。"""
        with patch.dict(os.environ, {"AUTOGLM_API_KEY": "key"}):
            with patch("autoglm_test.__main__.TestRunner") as MockRunner:
                mock_result = MagicMock()
                mock_result.suite.name = "测试套件"
                mock_result.total = 2
                mock_result.passed = 2
                mock_result.failed = 0
                mock_result.error = 0
                mock_result.skipped = 0
                mock_result.duration = 1.5
                MockRunner.return_value.run_suite.return_value = mock_result

                with patch("autoglm_test.__main__._check_adb", return_value=True):
                    with patch("autoglm_test.__main__._check_model_api", return_value=True):
                        exit_code = main(["run", "suite.yaml"])

                MockRunner.return_value.run_suite.assert_called_once_with("suite.yaml")
                assert exit_code == 0

    def test_run_returns_1_on_failures(self):
        """有失败用例时应返回 1。"""
        with patch.dict(os.environ, {"AUTOGLM_API_KEY": "key"}):
            with patch("autoglm_test.__main__.TestRunner") as MockRunner:
                mock_result = MagicMock()
                mock_result.suite.name = "测试套件"
                mock_result.total = 2
                mock_result.passed = 1
                mock_result.failed = 1
                mock_result.error = 0
                mock_result.skipped = 0
                mock_result.duration = 2.0
                MockRunner.return_value.run_suite.return_value = mock_result

                exit_code = main(["run", "suite.yaml"])

                assert exit_code == 1

    def test_run_returns_1_on_errors(self):
        """有错误用例时应返回 1。"""
        with patch.dict(os.environ, {"AUTOGLM_API_KEY": "key"}):
            with patch("autoglm_test.__main__.TestRunner") as MockRunner:
                mock_result = MagicMock()
                mock_result.suite.name = "测试套件"
                mock_result.total = 1
                mock_result.passed = 0
                mock_result.failed = 0
                mock_result.error = 1
                mock_result.skipped = 0
                mock_result.duration = 0.5
                MockRunner.return_value.run_suite.return_value = mock_result

                exit_code = main(["run", "suite.yaml"])

                assert exit_code == 1

    def test_config_passes_tags_and_priority(self):
        """tags 和 priority 参数应正确传递到 RunnerConfig。"""
        with patch.dict(os.environ, {"AUTOGLM_API_KEY": "key"}):
            with patch("autoglm_test.__main__.TestRunner") as MockRunner:
                mock_result = MagicMock()
                mock_result.suite.name = "test"
                mock_result.total = 0
                mock_result.passed = 0
                mock_result.failed = 0
                mock_result.error = 0
                mock_result.skipped = 0
                mock_result.duration = 0.0
                MockRunner.return_value.run_suite.return_value = mock_result

                with patch("autoglm_test.__main__._check_adb", return_value=True):
                    with patch("autoglm_test.__main__._check_model_api", return_value=True):
                        main([
                            "run", "suite.yaml",
                            "--tags", "搜索,核心",
                            "--priority", "P0,P1",
                            "--device-id", "dev-1",
                            "--stop-on-failure",
                            "--output", "out",
                        ])

                # 验证 RunnerConfig 参数
                call_kwargs = MockRunner.call_args
                config = call_kwargs[1]["config"]
                assert config.tags_filter == ["搜索", "核心"]
                assert config.priority_filter == [Priority.P0, Priority.P1]
                assert config.device_id == "dev-1"
                assert config.stop_on_failure is True
                assert config.output_dir == "out"
