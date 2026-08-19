# -*- coding: utf-8 -*-
"""find_device_update_exe 单测：刷机器查找路径。

背景（实测踩到）：物料实际形态是 ``work/device_update/device_update.exe`` —— 刷机器
自带 configs/ 与 tools/，解压出来天然是一个目录。而原实现只 iterdir work/ 根目录，
于是"文件明明放了却报 DeviceUpdate.exe 不存在"。

同一份查找逻辑被 team_smoke 的启动前检查与 team_flash 的实际刷机共用，
必须一致 —— 否则会出现"预检说找到了、真刷时说不存在"（或反之）。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.team_smoke.team_flash import find_device_update_exe  # noqa: E402


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    return path


class TestLookupLocations:
    def test_根目录下能找到(self, tmp_path):
        """早期物料形态：exe 直接丢在 work/ 里，不能回退。"""
        exe = _touch(tmp_path / "DeviceUpdate.exe")
        assert find_device_update_exe(tmp_path) == exe

    def test_device_update子目录下能找到(self, tmp_path):
        """当前物料形态，本次修复的核心场景。"""
        exe = _touch(tmp_path / "device_update" / "device_update.exe")
        assert find_device_update_exe(tmp_path) == exe

    def test_其它一级子目录也能找到(self, tmp_path):
        exe = _touch(tmp_path / "flash_tool_v3" / "DeviceUpdate.exe")
        assert find_device_update_exe(tmp_path) == exe

    def test_根目录优先于子目录(self, tmp_path):
        """两处都有时以根目录为准，保持与旧行为一致。"""
        root_exe = _touch(tmp_path / "DeviceUpdate.exe")
        _touch(tmp_path / "device_update" / "device_update.exe")
        assert find_device_update_exe(tmp_path) == root_exe

    def test_device_update优先于其它子目录(self, tmp_path):
        """多份并存时行为要可复现，不能看 iterdir 的偶然顺序。"""
        preferred = _touch(tmp_path / "device_update" / "device_update.exe")
        _touch(tmp_path / "aaa_other" / "DeviceUpdate.exe")   # 名字排序在前，也不能抢
        assert find_device_update_exe(tmp_path) == preferred

    def test_不递归到二级子目录(self, tmp_path):
        """work/ 下有上百 GB ROM，递归既慢又可能撞上 ROM 包里同名 exe。"""
        _touch(tmp_path / "a" / "b" / "DeviceUpdate.exe")
        assert find_device_update_exe(tmp_path) is None


class TestNameMatching:
    def test_大小写不敏感(self, tmp_path):
        exe = _touch(tmp_path / "device_update" / "DEVICEUPDATE.EXE")
        assert find_device_update_exe(tmp_path) == exe

    def test_无后缀的linux版不被误选(self, tmp_path):
        """实测同目录下还有一个无后缀的 device_update（8MB Linux 版），选中它会直接跑不起来。"""
        _touch(tmp_path / "device_update" / "device_update")       # 无后缀
        exe = _touch(tmp_path / "device_update" / "device_update.exe")
        assert find_device_update_exe(tmp_path) == exe

    def test_只有linux版时返回None(self, tmp_path):
        _touch(tmp_path / "device_update" / "device_update")
        assert find_device_update_exe(tmp_path) is None

    def test_不相关的exe不被选中(self, tmp_path):
        _touch(tmp_path / "device_update" / "adb.exe")
        _touch(tmp_path / "device_update" / "updater.exe")          # 只含 update
        _touch(tmp_path / "device_update" / "device_info.exe")      # 只含 device
        assert find_device_update_exe(tmp_path) is None

    def test_目录名像exe不被选中(self, tmp_path):
        (tmp_path / "DeviceUpdate.exe").mkdir()
        assert find_device_update_exe(tmp_path) is None


class TestMissing:
    def test_work目录不存在(self, tmp_path):
        assert find_device_update_exe(tmp_path / "nope") is None

    def test_work目录为空(self, tmp_path):
        assert find_device_update_exe(tmp_path) is None
