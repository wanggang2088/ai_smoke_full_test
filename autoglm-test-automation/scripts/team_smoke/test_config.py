"""config.py 单元测试"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest
import yaml

from scripts.team_smoke.config import ConfigError, load_config
from scripts.team_smoke.models import (
    DeviceConfig,
    RomSourceConfig,
    SmokeConfig,
    StrategyConfig,
)


@pytest.fixture
def valid_config_data():
    """完整有效的配置数据"""
    return {
        "team": "系统应用一组",
        "strategy": {
            "flash_concurrency": 5,
            "api_concurrency_limit": 5,
            "fail_fast": False,
            "skip_flash_if_version_match": True,
        },
        "rom_source": {
            "primary": "\\\\10.150.98.24\\sw_ver_sh",
            "fallback": "\\\\10.205.4.40\\sw_version\\CI",
            "brands": ["TECNO", "INFINIX"],
        },
        "track": "TEST",
        "work_dir": "D:\\team_smoke_workdir",
        "suite_path": "test_cases/smoke_suite.yaml",
        "output_dir": "test_results",
        "devices": [
            {
                "serial": "ABCDEF001",
                "platform": "mtk",
                "role": "mtk_baseline_a",
                "case_filter": {"priority": ["P0", "P1"]},
            },
            {
                "serial": "QC001",
                "platform": "qualcomm",
                "role": "qcm_baseline",
            },
        ],
    }


@pytest.fixture
def config_file(tmp_path, valid_config_data):
    """写入临时 YAML 文件并返回路径"""
    path = tmp_path / "team_smoke.yaml"
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(valid_config_data, f, allow_unicode=True)
    return path


class TestLoadConfigSuccess:
    def test_full_config(self, config_file):
        cfg = load_config(config_file)
        assert isinstance(cfg, SmokeConfig)
        assert cfg.team == "系统应用一组"
        assert cfg.track == "TEST"
        assert len(cfg.devices) == 2
        assert cfg.devices[0].serial == "ABCDEF001"
        assert cfg.devices[0].platform == "mtk"
        assert cfg.devices[1].serial == "QC001"
        assert cfg.devices[1].platform == "qualcomm"

    def test_rom_source_parsed(self, config_file):
        cfg = load_config(config_file)
        assert cfg.rom_source.primary == "\\\\10.150.98.24\\sw_ver_sh"
        assert cfg.rom_source.fallback == "\\\\10.205.4.40\\sw_version\\CI"
        assert cfg.rom_source.brands == ["TECNO", "INFINIX"]

    def test_strategy_parsed(self, config_file):
        cfg = load_config(config_file)
        assert cfg.strategy.flash_concurrency == 5
        assert cfg.strategy.api_concurrency_limit == 5
        assert cfg.strategy.fail_fast is False
        assert cfg.strategy.skip_flash_if_version_match is True

    def test_work_dir_is_path(self, config_file):
        cfg = load_config(config_file)
        assert isinstance(cfg.work_dir, Path)
        assert str(cfg.work_dir) == "D:\\team_smoke_workdir"

    def test_case_filter_preserved(self, config_file):
        cfg = load_config(config_file)
        assert cfg.devices[0].case_filter == {"priority": ["P0", "P1"]}
        assert cfg.devices[1].case_filter is None

    def test_real_yaml_file(self):
        """真实 team_smoke.yaml 能被解析（只验结构，不验具体内容）。

        原先断言 ``cfg.team == "系统应用一组"`` 且 ``len(cfg.devices) == 5``。
        但 team_smoke.yaml 是**每台机器的运行时配置**：设备清单由 `--init` 按本机实际
        插的手机重写，人也会手改。于是这条断言在任何一台设备数不是 5 的机器上必然失败
        （实测本机 2 台）—— 一个每次都红的测试不会有人再看，只会训练大家忽略红色。

        有价值的部分是「已提交的这份配置不会与 load_config 的 schema 脱节」，
        所以保留解析 + 结构校验，去掉与本机数据强绑的断言。
        """
        real_path = Path(__file__).parent / "team_smoke.yaml"
        if not real_path.exists():
            pytest.skip("team_smoke.yaml 不存在（该文件属本机运行时配置，可能未生成）")

        cfg = load_config(real_path)

        assert isinstance(cfg.team, str) and cfg.team.strip()
        assert isinstance(cfg.work_dir, Path)
        assert cfg.track
        assert cfg.suite_path
        # 设备台数随机器变，只要求至少有一台且字段完整
        assert len(cfg.devices) >= 1
        for dev in cfg.devices:
            assert dev.serial.strip()
            assert dev.platform in ("mtk", "qualcomm", "spreadtrum")


class TestLoadConfigDefaults:
    def test_strategy_defaults_when_missing(self, tmp_path, valid_config_data):
        del valid_config_data["strategy"]
        path = tmp_path / "cfg.yaml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(valid_config_data, f, allow_unicode=True)

        cfg = load_config(path)
        assert cfg.strategy.flash_concurrency == 5
        assert cfg.strategy.fail_fast is False
        assert cfg.strategy.skip_flash_if_version_match is True

    def test_track_defaults_to_test(self, tmp_path, valid_config_data):
        del valid_config_data["track"]
        path = tmp_path / "cfg.yaml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(valid_config_data, f, allow_unicode=True)

        cfg = load_config(path)
        assert cfg.track == "TEST"

    def test_work_dir_defaults(self, tmp_path, valid_config_data):
        del valid_config_data["work_dir"]
        path = tmp_path / "cfg.yaml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(valid_config_data, f, allow_unicode=True)

        cfg = load_config(path)
        assert cfg.work_dir == Path("D:/team_smoke_workdir")

    def test_partial_strategy_uses_defaults(self, tmp_path, valid_config_data):
        valid_config_data["strategy"] = {"flash_concurrency": 3}
        path = tmp_path / "cfg.yaml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(valid_config_data, f, allow_unicode=True)

        cfg = load_config(path)
        assert cfg.strategy.flash_concurrency == 3
        assert cfg.strategy.api_concurrency_limit == 5  # default
        assert cfg.strategy.fail_fast is False  # default


class TestLoadConfigErrors:
    def test_file_not_found(self, tmp_path):
        with pytest.raises(ConfigError, match="配置文件不存在"):
            load_config(tmp_path / "nonexistent.yaml")

    def test_invalid_yaml(self, tmp_path):
        path = tmp_path / "bad.yaml"
        path.write_text("{{invalid yaml: [", encoding="utf-8")
        with pytest.raises(ConfigError, match="YAML 解析失败"):
            load_config(path)

    def test_non_dict_top_level(self, tmp_path):
        path = tmp_path / "list.yaml"
        path.write_text("- item1\n- item2\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="顶层必须是一个映射"):
            load_config(path)

    def test_missing_team(self, tmp_path, valid_config_data):
        del valid_config_data["team"]
        path = tmp_path / "cfg.yaml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(valid_config_data, f, allow_unicode=True)
        with pytest.raises(ConfigError, match="缺少必填字段: team"):
            load_config(path)

    def test_missing_devices(self, tmp_path, valid_config_data):
        del valid_config_data["devices"]
        path = tmp_path / "cfg.yaml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(valid_config_data, f, allow_unicode=True)
        with pytest.raises(ConfigError, match="缺少必填字段: devices"):
            load_config(path)

    def test_empty_devices(self, tmp_path, valid_config_data):
        valid_config_data["devices"] = []
        path = tmp_path / "cfg.yaml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(valid_config_data, f, allow_unicode=True)
        with pytest.raises(ConfigError, match="devices 列表不能为空"):
            load_config(path)

    def test_device_missing_serial(self, tmp_path, valid_config_data):
        valid_config_data["devices"] = [{"platform": "mtk", "role": "test"}]
        path = tmp_path / "cfg.yaml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(valid_config_data, f, allow_unicode=True)
        with pytest.raises(ConfigError, match="devices\\[0\\] 缺少必填字段: serial"):
            load_config(path)

    def test_device_missing_platform(self, tmp_path, valid_config_data):
        valid_config_data["devices"] = [{"serial": "DEV001", "role": "test"}]
        path = tmp_path / "cfg.yaml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(valid_config_data, f, allow_unicode=True)
        with pytest.raises(ConfigError, match="devices\\[0\\] 缺少必填字段: platform"):
            load_config(path)

    def test_device_invalid_platform(self, tmp_path, valid_config_data):
        valid_config_data["devices"] = [
            {"serial": "DEV001", "platform": "intel", "role": "test"}
        ]
        path = tmp_path / "cfg.yaml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(valid_config_data, f, allow_unicode=True)
        with pytest.raises(ValueError, match="platform 必须是"):
            load_config(path)

    def test_missing_rom_source(self, tmp_path, valid_config_data):
        del valid_config_data["rom_source"]
        path = tmp_path / "cfg.yaml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(valid_config_data, f, allow_unicode=True)
        with pytest.raises(ConfigError, match="缺少必填字段: rom_source"):
            load_config(path)

    def test_rom_source_missing_primary(self, tmp_path, valid_config_data):
        del valid_config_data["rom_source"]["primary"]
        path = tmp_path / "cfg.yaml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(valid_config_data, f, allow_unicode=True)
        with pytest.raises(ConfigError, match="rom_source 缺少必填字段: primary"):
            load_config(path)

    def test_rom_source_invalid_unc(self, tmp_path, valid_config_data):
        valid_config_data["rom_source"]["primary"] = "C:\\local\\path"
        path = tmp_path / "cfg.yaml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(valid_config_data, f, allow_unicode=True)
        with pytest.raises(ValueError, match="UNC 路径"):
            load_config(path)

    def test_duplicate_serial_raises(self, tmp_path, valid_config_data):
        valid_config_data["devices"] = [
            {"serial": "DEV001", "platform": "mtk", "role": "a"},
            {"serial": "DEV001", "platform": "qualcomm", "role": "b"},
        ]
        path = tmp_path / "cfg.yaml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(valid_config_data, f, allow_unicode=True)
        with pytest.raises(ValueError, match="重复的 serial"):
            load_config(path)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
