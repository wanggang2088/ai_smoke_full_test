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
        """测试加载真实的 team_smoke.yaml"""
        real_path = Path(__file__).parent / "team_smoke.yaml"
        if real_path.exists():
            cfg = load_config(real_path)
            assert cfg.team == "系统应用一组"
            assert len(cfg.devices) == 5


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
