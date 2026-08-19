"""team_flash.py 单元测试 — SMB 挂载与回退逻辑"""

from __future__ import annotations

import asyncio
# MagicMock 在文件中段（TestRunDeviceUpdate 前）还有一次 import，那次靠"函数体晚于模块加载
# 执行"侥幸生效。这里在顶部显式导入，免得那行被当成重复 import 清理掉之后 NameError。
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts.team_smoke.team_flash import (
    check_net_use,
    extract_share_root,
    mount_smb,
    run_cmd,
)


# ============================================================
# extract_share_root 测试
# ============================================================


class TestExtractShareRoot:
    """extract_share_root 纯函数测试"""

    def test_full_unc_path_with_subfolders(self):
        """从完整路径提取 \\\\server\\share"""
        result = extract_share_root(r"\\10.150.98.24\sw_ver_sh\TECNO")
        assert result == r"\\10.150.98.24\sw_ver_sh"

    def test_unc_path_already_root(self):
        """已经是 share root 时原样返回"""
        result = extract_share_root(r"\\10.150.98.24\sw_ver_sh")
        assert result == r"\\10.150.98.24\sw_ver_sh"

    def test_deep_nested_path(self):
        """多层子目录只取前两段"""
        result = extract_share_root(r"\\server\share\a\b\c\d")
        assert result == r"\\server\share"

    def test_invalid_path_returns_as_is(self):
        """非 UNC 路径原样返回"""
        result = extract_share_root("C:\\local\\path")
        assert result == "C:\\local\\path"

    def test_single_backslash_prefix(self):
        """单反斜杠前缀不匹配，原样返回"""
        result = extract_share_root(r"\server\share")
        assert result == r"\server\share"


# ============================================================
# mount_smb 测试（mock run_cmd 和 check_net_use）
# ============================================================


class TestMountSmb:
    """mount_smb 异步函数测试"""

    @pytest.mark.asyncio
    async def test_already_mounted_returns_primary(self):
        """主站已挂载时直接返回 primary"""
        with patch(
            "scripts.team_smoke.team_flash.check_net_use",
            new_callable=AsyncMock,
            return_value=True,
        ):
            result = await mount_smb(
                r"\\10.150.98.24\sw_ver_sh",
                r"\\10.205.4.40\sw_version\CI",
            )
            assert result == r"\\10.150.98.24\sw_ver_sh"

    @pytest.mark.asyncio
    async def test_primary_mount_success(self):
        """主站未挂载但 net use 成功"""
        with patch(
            "scripts.team_smoke.team_flash.check_net_use",
            new_callable=AsyncMock,
            return_value=False,
        ), patch(
            "scripts.team_smoke.team_flash.run_cmd",
            new_callable=AsyncMock,
            return_value=0,
        ):
            result = await mount_smb(
                r"\\10.150.98.24\sw_ver_sh",
                r"\\10.205.4.40\sw_version\CI",
            )
            assert result == r"\\10.150.98.24\sw_ver_sh"

    @pytest.mark.asyncio
    async def test_primary_fails_share_root_succeeds(self):
        """主站完整路径失败，share root 成功，返回 primary"""
        call_count = 0

        async def mock_run_cmd(cmd: str, timeout: int = 30) -> int:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # 第一次调用（主站完整路径）失败
                return 1
            # 第二次调用（share root）成功
            return 0

        with patch(
            "scripts.team_smoke.team_flash.check_net_use",
            new_callable=AsyncMock,
            return_value=False,
        ), patch(
            "scripts.team_smoke.team_flash.run_cmd",
            side_effect=mock_run_cmd,
        ):
            result = await mount_smb(
                r"\\10.150.98.24\sw_ver_sh\TECNO",
                r"\\10.205.4.40\sw_version\CI",
            )
            assert result == r"\\10.150.98.24\sw_ver_sh\TECNO"

    @pytest.mark.asyncio
    async def test_fallback_on_primary_failure(self):
        """主站全部失败，回退备站成功"""
        call_count = 0

        async def mock_run_cmd(cmd: str, timeout: int = 30) -> int:
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                # 主站完整路径和 share root 都失败
                return 1
            # 备站成功
            return 0

        with patch(
            "scripts.team_smoke.team_flash.check_net_use",
            new_callable=AsyncMock,
            return_value=False,
        ), patch(
            "scripts.team_smoke.team_flash.run_cmd",
            side_effect=mock_run_cmd,
        ):
            result = await mount_smb(
                r"\\10.150.98.24\sw_ver_sh\TECNO",
                r"\\10.205.4.40\sw_version\CI",
            )
            assert result == r"\\10.205.4.40\sw_version\CI"

    @pytest.mark.asyncio
    async def test_all_fail_raises_connection_error(self):
        """主站和备站全部失败，抛出 ConnectionError"""
        with patch(
            "scripts.team_smoke.team_flash.check_net_use",
            new_callable=AsyncMock,
            return_value=False,
        ), patch(
            "scripts.team_smoke.team_flash.run_cmd",
            new_callable=AsyncMock,
            return_value=1,
        ):
            with pytest.raises(ConnectionError, match="SMB 挂载失败"):
                await mount_smb(
                    r"\\10.150.98.24\sw_ver_sh",
                    r"\\10.205.4.40\sw_version\CI",
                )

    @pytest.mark.asyncio
    async def test_primary_is_share_root_skips_redundant_attempt(self):
        """当 primary 本身就是 share root 时，不重复尝试"""
        call_count = 0

        async def mock_run_cmd(cmd: str, timeout: int = 30) -> int:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # 主站（也是 share root）失败
                return 1
            # 备站成功
            return 0

        with patch(
            "scripts.team_smoke.team_flash.check_net_use",
            new_callable=AsyncMock,
            return_value=False,
        ), patch(
            "scripts.team_smoke.team_flash.run_cmd",
            side_effect=mock_run_cmd,
        ):
            # primary 本身就是 share root，extract_share_root 返回相同值
            result = await mount_smb(
                r"\\10.150.98.24\sw_ver_sh",
                r"\\10.205.4.40\sw_version\CI",
            )
            assert result == r"\\10.205.4.40\sw_version\CI"
            # 只调用了 2 次 run_cmd（主站 + 备站），没有重复尝试 share root
            assert call_count == 2


# ============================================================
# 新增导入（Task 2.2 函数）
# ============================================================

from scripts.team_smoke.team_flash import (
    adb_getprop,
    strip_brand_prefix,
    locate_brand,
    wait_for_device,
)

import os
import tempfile


# ============================================================
# strip_brand_prefix 测试
# ============================================================


class TestStripBrandPrefix:
    """strip_brand_prefix 纯函数测试"""

    def test_tecno_uppercase_prefix(self):
        """剥离 TECNO 前缀"""
        assert strip_brand_prefix("TECNO CN6_H581") == "CN6_H581"

    def test_tecno_lowercase_prefix(self):
        """剥离 tecno 前缀"""
        assert strip_brand_prefix("tecno CN6_H581") == "CN6_H581"

    def test_tecno_titlecase_prefix(self):
        """剥离 Tecno 前缀"""
        assert strip_brand_prefix("Tecno CN6_H581") == "CN6_H581"

    def test_infinix_titlecase_prefix(self):
        """剥离 Infinix 前缀"""
        assert strip_brand_prefix("Infinix X6871") == "X6871"

    def test_infinix_lowercase_prefix(self):
        """剥离 infinix 前缀"""
        assert strip_brand_prefix("infinix X6871") == "X6871"

    def test_infinix_uppercase_prefix(self):
        """剥离 INFINIX 前缀"""
        assert strip_brand_prefix("INFINIX X6871") == "X6871"

    def test_no_prefix(self):
        """无品牌前缀时原样返回"""
        assert strip_brand_prefix("CN6_H581") == "CN6_H581"

    def test_whitespace_stripped(self):
        """输入首尾空白被去除"""
        assert strip_brand_prefix("  TECNO CN6_H581  ") == "CN6_H581"

    def test_prefix_without_space_not_stripped(self):
        """品牌名后无空格时不剥离（避免误匹配）"""
        assert strip_brand_prefix("TECNOCN6_H581") == "TECNOCN6_H581"

    def test_only_brand_name_no_model(self):
        """仅品牌名无机型时，strip 后无法匹配前缀（因为尾部空格被去除）"""
        # "TECNO " → strip → "TECNO"，不匹配 "TECNO "（含空格），原样返回
        assert strip_brand_prefix("TECNO ") == "TECNO"

    def test_brand_prefix_with_model(self):
        """品牌前缀 + 空格 + 机型名正常剥离"""
        assert strip_brand_prefix("TECNO  X6871") == " X6871"
        # 注意：只匹配 "TECNO " 一个空格，第二个空格保留在结果中


# ============================================================
# adb_getprop 测试
# ============================================================


def _sp_result(returncode: int = 0, stdout: str = "", stderr: str = ""):
    """构造 subprocess.run 的返回替身。

    注意是 **str 而非 bytes**：adb_getprop 用 ``sp.run(..., text=True)``，
    stdout/stderr 已是解码后的字符串。早前这里给的是 bytes，
    `.strip()` 出来是 bytes，断言自然对不上。
    """
    m = MagicMock()
    m.returncode = returncode
    m.stdout = stdout
    m.stderr = stderr
    return m


class TestAdbGetprop:
    """adb_getprop 测试。

    ⚠️ patch 目标必须是 ``subprocess.run``，不是 ``asyncio.create_subprocess_shell``。
    实现早已从 asyncio 子进程改成同步 ``sp.run``（原因见 adb_getprop 的 docstring：
    规避 Windows asyncio pipe 超时），但这里的 patch 目标当时没跟着改 —— mock 失效后
    测试**打到了真 adb**，于是本机没插 ABC123 这台设备就必然失败，5 个用例里挂 4 个。

    更隐蔽的是 test_nonzero_rc 那条：真 adb 找不到设备也返回非零，于是它
    "碰巧通过"，看起来这组测试只是部分坏了。mock 一旦失效，通过与失败都不可信。
    """

    @pytest.mark.asyncio
    async def test_success_returns_stripped_value(self):
        """命令成功时返回去除空白的属性值"""
        with patch("subprocess.run", return_value=_sp_result(0, "CN6_H581\n")):
            result = await adb_getprop("ABC123", "ro.product.model")
            assert result == "CN6_H581"

    @pytest.mark.asyncio
    async def test_nonzero_rc_raises_runtime_error(self):
        """命令返回非零退出码时抛出 RuntimeError"""
        with patch("subprocess.run",
                   return_value=_sp_result(1, "", "error: device not found\n")):
            with pytest.raises(RuntimeError, match="非零退出码"):
                await adb_getprop("ABC123", "ro.product.model")

    @pytest.mark.asyncio
    async def test_empty_value_raises_runtime_error(self):
        """命令成功但返回空值时抛出 RuntimeError"""
        with patch("subprocess.run", return_value=_sp_result(0, "\n")):
            with pytest.raises(RuntimeError, match="返回空值"):
                await adb_getprop("ABC123", "ro.product.model")

    @pytest.mark.asyncio
    async def test_timeout_raises_runtime_error(self):
        """命令超时时抛出 RuntimeError"""
        import subprocess as sp

        with patch("subprocess.run", side_effect=sp.TimeoutExpired("adb", 30)):
            with pytest.raises(RuntimeError, match="超时"):
                await adb_getprop("ABC123", "ro.product.model")

    @pytest.mark.asyncio
    async def test_oserror_raises_runtime_error(self):
        """adb 不在 PATH（OSError）时抛 RuntimeError，而不是把原始异常抛给上层"""
        with patch("subprocess.run", side_effect=OSError("adb not found")):
            with pytest.raises(RuntimeError, match="执行失败"):
                await adb_getprop("ABC123", "ro.product.model")

    @pytest.mark.asyncio
    async def test_value_with_brand_prefix(self):
        """返回值包含品牌前缀时原样返回（不在此函数剥离）"""
        with patch("subprocess.run", return_value=_sp_result(0, "TECNO CN6_H581\r\n")):
            result = await adb_getprop("ABC123", "ro.product.model")
            assert result == "TECNO CN6_H581"

    @pytest.mark.asyncio
    async def test_不会真的调用adb(self):
        """守住"mock 生效"这件事本身：命令必须是 adb -s <serial> shell getprop <prop>。

        这条是这次坏掉的根因守卫 —— 只要 patch 目标再次与实现脱节，
        mock 就不会被调用，这里立刻报错，而不是等到某台机器上"莫名失败"。
        """
        with patch("subprocess.run", return_value=_sp_result(0, "37\n")) as m:
            await adb_getprop("SERIAL9", "ro.build.version.sdk")
        assert m.call_count == 1
        assert m.call_args.args[0] == [
            "adb", "-s", "SERIAL9", "shell", "getprop", "ro.build.version.sdk"
        ]


# ============================================================
# locate_brand 测试
# ============================================================


class TestLocateBrand:
    """locate_brand 函数测试"""

    def test_model_found_under_first_brand(self):
        """机型在第一个品牌目录下找到"""
        with tempfile.TemporaryDirectory() as tmpdir:
            # 创建 TECNO/CN6_H581 目录
            os.makedirs(os.path.join(tmpdir, "TECNO", "CN6_H581"))
            result = locate_brand(tmpdir, "CN6_H581", ["TECNO", "INFINIX"])
            assert result == "TECNO"

    def test_model_found_under_second_brand(self):
        """机型在第二个品牌目录下找到"""
        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, "TECNO"))
            os.makedirs(os.path.join(tmpdir, "INFINIX", "X6871"))
            result = locate_brand(tmpdir, "X6871", ["TECNO", "INFINIX"])
            assert result == "INFINIX"

    def test_case_insensitive_match(self):
        """大小写不敏感匹配"""
        with tempfile.TemporaryDirectory() as tmpdir:
            # 目录名大写，查询小写
            os.makedirs(os.path.join(tmpdir, "TECNO", "CN6_H581"))
            result = locate_brand(tmpdir, "cn6_h581", ["TECNO", "INFINIX"])
            assert result == "TECNO"

    def test_model_not_found_raises_file_not_found(self):
        """所有品牌目录下都找不到机型时抛出 FileNotFoundError"""
        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, "TECNO"))
            os.makedirs(os.path.join(tmpdir, "INFINIX"))
            with pytest.raises(FileNotFoundError, match="未找到机型"):
                locate_brand(tmpdir, "UNKNOWN_MODEL", ["TECNO", "INFINIX"])

    def test_brand_dir_not_exist(self):
        """品牌目录不存在时跳过"""
        with tempfile.TemporaryDirectory() as tmpdir:
            # 不创建任何品牌目录
            with pytest.raises(FileNotFoundError):
                locate_brand(tmpdir, "CN6_H581", ["TECNO", "INFINIX"])

    def test_file_with_same_name_not_matched(self):
        """同名文件（非目录）不匹配"""
        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, "TECNO"))
            # 创建同名文件而非目录
            with open(os.path.join(tmpdir, "TECNO", "CN6_H581"), "w") as f:
                f.write("")
            with pytest.raises(FileNotFoundError):
                locate_brand(tmpdir, "CN6_H581", ["TECNO"])


# ============================================================
# wait_for_device 测试
# ============================================================


class TestWaitForDevice:
    """wait_for_device 异步函数测试"""

    @pytest.mark.asyncio
    async def test_device_comes_online(self):
        """设备在超时时间内上线返回 True"""
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(b"", b""))
        mock_proc.returncode = 0

        with patch(
            "asyncio.create_subprocess_shell",
            new_callable=AsyncMock,
            return_value=mock_proc,
        ):
            result = await wait_for_device("ABC123", timeout=10)
            assert result is True

    @pytest.mark.asyncio
    async def test_timeout_returns_false(self):
        """超时未上线返回 False"""
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(
            side_effect=asyncio.TimeoutError()
        )
        mock_proc.kill = AsyncMock()

        with patch(
            "asyncio.create_subprocess_shell",
            new_callable=AsyncMock,
            return_value=mock_proc,
        ), patch(
            "asyncio.wait_for",
            side_effect=asyncio.TimeoutError(),
        ):
            result = await wait_for_device("ABC123", timeout=1)
            assert result is False

    @pytest.mark.asyncio
    async def test_nonzero_rc_returns_false(self):
        """命令返回非零退出码时返回 False"""
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(b"", b"error\n"))
        mock_proc.returncode = 1

        with patch(
            "asyncio.create_subprocess_shell",
            new_callable=AsyncMock,
            return_value=mock_proc,
        ):
            result = await wait_for_device("ABC123", timeout=10)
            assert result is False


# ============================================================
# ROM 路径定位与 zip 筛选测试 (Task 2.4)
# ============================================================

from pathlib import Path

from scripts.team_smoke.team_flash import (
    extract_version_from_filename,
    find_rom_zip,
    select_build_dir,
)


class TestSelectBuildDir:
    """select_build_dir 单元测试"""

    def test_returns_latest_by_timestamp_sort(self, tmp_path):
        """无 build_id 时返回字典序最大（最新）的目录"""
        (tmp_path / "2026.05.18.10.00.00_37900_user_EFUSE").mkdir()
        (tmp_path / "2026.05.19.07.58.21_37952_user_EFUSE").mkdir()
        (tmp_path / "2026.05.17.08.30.00_37800_user_EFUSE").mkdir()

        result = select_build_dir(tmp_path)
        assert result.name == "2026.05.19.07.58.21_37952_user_EFUSE"

    def test_returns_matching_build_id(self, tmp_path):
        """指定 build_id 时返回包含该字符串的目录"""
        (tmp_path / "2026.05.18.10.00.00_37900_user_EFUSE").mkdir()
        (tmp_path / "2026.05.19.07.58.21_37952_user_EFUSE").mkdir()

        result = select_build_dir(tmp_path, build_id="37900")
        assert "37900" in result.name

    def test_raises_when_empty_directory(self, tmp_path):
        """目录为空时抛出 FileNotFoundError"""
        with pytest.raises(FileNotFoundError, match="轨道目录为空"):
            select_build_dir(tmp_path)

    def test_raises_when_build_id_not_found(self, tmp_path):
        """build_id 无匹配时抛出 FileNotFoundError"""
        (tmp_path / "2026.05.19.07.58.21_37952_user_EFUSE").mkdir()

        with pytest.raises(FileNotFoundError, match="未找到包含 build_id"):
            select_build_dir(tmp_path, build_id="99999")

    def test_ignores_files_only_considers_dirs(self, tmp_path):
        """只考虑目录，忽略文件"""
        (tmp_path / "2026.05.19.07.58.21_37952_user_EFUSE").mkdir()
        (tmp_path / "2026.05.20.00.00.00_readme.txt").write_text("not a dir")

        result = select_build_dir(tmp_path)
        assert result.name == "2026.05.19.07.58.21_37952_user_EFUSE"

    def test_single_directory(self, tmp_path):
        """只有一个目录时直接返回"""
        (tmp_path / "2026.05.19.07.58.21_37952_user_EFUSE").mkdir()

        result = select_build_dir(tmp_path)
        assert result.name == "2026.05.19.07.58.21_37952_user_EFUSE"


class TestFindRomZip:
    """find_rom_zip 单元测试"""

    def test_standard_match(self, tmp_path):
        """标准格式匹配：model 开头 + 含括号"""
        (tmp_path / "CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip").write_text("")
        result = find_rom_zip(tmp_path, "CN6_H581")
        assert "CN6_H581" in result.name
        assert "(" in result.name

    def test_case_insensitive_model_match(self, tmp_path):
        """model 匹配大小写不敏感"""
        (tmp_path / "cn6_h581-V1.0-tOS16.1.0.026SP01(cn6_h581-default).zip").write_text("")
        result = find_rom_zip(tmp_path, "CN6_H581")
        assert result.name.lower().startswith("cn6_h581")

    def test_excludes_tcard_prefix(self, tmp_path):
        """排除 Tcard_ 前缀的文件（主规则）"""
        (tmp_path / "Tcard_CN6_H581-V1.0(CN6_H581-default).zip").write_text("")
        (tmp_path / "CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip").write_text("")
        result = find_rom_zip(tmp_path, "CN6_H581")
        assert not result.name.startswith("Tcard_")

    def test_excludes_cuttlefish(self, tmp_path):
        """排除 Cuttlefish_ 文件"""
        (tmp_path / "CN6_H581-Cuttlefish_V1.0(CN6_H581-default).zip").write_text("")
        (tmp_path / "CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip").write_text("")
        result = find_rom_zip(tmp_path, "CN6_H581")
        assert "Cuttlefish_" not in result.name

    def test_excludes_target_files(self, tmp_path):
        """排除 target_files 文件"""
        (tmp_path / "CN6_H581-V1.0-target_files(CN6_H581-default).zip").write_text("")
        (tmp_path / "CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip").write_text("")
        result = find_rom_zip(tmp_path, "CN6_H581")
        assert "target_files" not in result.name

    def test_excludes_user_root(self, tmp_path):
        """排除 _user_root 文件"""
        (tmp_path / "CN6_H581-V1.0_user_root(CN6_H581-default).zip").write_text("")
        (tmp_path / "CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip").write_text("")
        result = find_rom_zip(tmp_path, "CN6_H581")
        assert "_user_root" not in result.name

    def test_excludes_fans(self, tmp_path):
        """排除 _fans 文件"""
        (tmp_path / "CN6_H581-V1.0_fans(CN6_H581-default).zip").write_text("")
        (tmp_path / "CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip").write_text("")
        result = find_rom_zip(tmp_path, "CN6_H581")
        assert "_fans" not in result.name

    def test_requires_parenthesis(self, tmp_path):
        """文件名必须包含括号"""
        (tmp_path / "CN6_H581-V1.0-tOS16.1.0.026SP01.zip").write_text("")
        with pytest.raises(FileNotFoundError):
            find_rom_zip(tmp_path, "CN6_H581")

    def test_fallback_to_tcard_prefix(self, tmp_path):
        """主规则无匹配时回退到 Tcard_{model} 前缀"""
        (tmp_path / "Tcard_CN6_H581-V1.0(CN6_H581-default).zip").write_text("")
        result = find_rom_zip(tmp_path, "CN6_H581")
        assert result.name.startswith("Tcard_CN6_H581")

    def test_fallback_excludes_cuttlefish(self, tmp_path):
        """回退规则仍排除 Cuttlefish_"""
        (tmp_path / "Tcard_CN6_H581-Cuttlefish_V1.0(CN6_H581-default).zip").write_text("")
        with pytest.raises(FileNotFoundError):
            find_rom_zip(tmp_path, "CN6_H581")

    def test_raises_when_no_zip_files(self, tmp_path):
        """目录下无 zip 文件时抛出 FileNotFoundError"""
        (tmp_path / "readme.txt").write_text("")
        with pytest.raises(FileNotFoundError, match="未找到匹配的 ROM zip"):
            find_rom_zip(tmp_path, "CN6_H581")

    def test_raises_when_no_matching_model(self, tmp_path):
        """无匹配 model 的 zip 文件时抛出 FileNotFoundError"""
        (tmp_path / "X6871-V1.0(X6871-default).zip").write_text("")
        with pytest.raises(FileNotFoundError):
            find_rom_zip(tmp_path, "CN6_H581")


class TestExtractVersionFromFilename:
    """extract_version_from_filename 单元测试"""

    def test_standard_format(self):
        """标准 ROM 文件名格式"""
        result = extract_version_from_filename(
            "CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip"
        )
        assert result == "V1.0-tOS16.1.0.026SP01"

    def test_simple_version(self):
        """简单版本格式"""
        result = extract_version_from_filename(
            "X6871-V2.0(X6871-default).zip"
        )
        assert result == "V2.0"

    def test_complex_version_string(self):
        """复杂版本字符串"""
        result = extract_version_from_filename(
            "MODEL-V1.0-tOS16.1.0.026SP01-beta2(MODEL-custom).zip"
        )
        assert result == "V1.0-tOS16.1.0.026SP01-beta2"

    def test_no_dash_returns_empty(self):
        """无 '-' 时返回空字符串"""
        result = extract_version_from_filename("nodash.zip")
        assert result == ""

    def test_no_parenthesis_returns_empty(self):
        """无 '(' 时返回空字符串"""
        result = extract_version_from_filename("MODEL-V1.0-tOS16.zip")
        assert result == ""

    def test_parenthesis_before_dash_returns_empty(self):
        """'(' 在 '-' 之前时返回空字符串"""
        result = extract_version_from_filename("(MODEL)-V1.0.zip")
        assert result == ""

    def test_empty_string_returns_empty(self):
        """空字符串返回空"""
        result = extract_version_from_filename("")
        assert result == ""

    def test_tcard_prefix_format(self):
        """Tcard_ 前缀格式"""
        result = extract_version_from_filename(
            "Tcard_CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip"
        )
        assert result == "V1.0-tOS16.1.0.026SP01"


# ============================================================
# flash_one / run_device_update 测试 (Task 2.7)
# ============================================================

from unittest.mock import patch, AsyncMock, MagicMock

from scripts.team_smoke.team_flash import flash_one, run_device_update
from scripts.team_smoke.models import DeviceConfig, RomSourceConfig, FlashResult


class TestRunDeviceUpdate:
    """run_device_update 异步函数测试"""

    @pytest.mark.asyncio
    async def test_success_returns_zero(self, tmp_path):
        """DeviceUpdate 成功时返回 0"""
        # 创建假的 DeviceUpdate.exe 让 iterdir 能找到
        fake_exe = tmp_path / "DeviceUpdate.exe"
        fake_exe.write_text("")

        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = b""
        mock_result.stderr = b""

        with patch("subprocess.run", return_value=mock_result):
            rc = await run_device_update(
                tmp_path, Path("D:/work/rom/test.zip"), "ABC123"
            )
            assert rc == 0

    @pytest.mark.asyncio
    async def test_failure_returns_nonzero(self, tmp_path):
        """DeviceUpdate 失败时返回非零退出码"""
        fake_exe = tmp_path / "DeviceUpdate.exe"
        fake_exe.write_text("")

        mock_result = MagicMock()
        mock_result.returncode = 1
        mock_result.stdout = b""
        mock_result.stderr = b"error"

        with patch("subprocess.run", return_value=mock_result):
            rc = await run_device_update(
                tmp_path, Path("D:/work/rom/test.zip"), "ABC123"
            )
            assert rc == 1

    @pytest.mark.asyncio
    async def test_timeout_returns_negative_one(self, tmp_path):
        """DeviceUpdate 超时时返回 -1"""
        import subprocess as sp

        fake_exe = tmp_path / "DeviceUpdate.exe"
        fake_exe.write_text("")

        with patch("subprocess.run", side_effect=sp.TimeoutExpired("cmd", 900)):
            rc = await run_device_update(
                tmp_path, Path("D:/work/rom/test.zip"), "ABC123"
            )
            assert rc == -1

    @pytest.mark.asyncio
    async def test_qualcomm_uses_longer_timeout(self, tmp_path):
        """所有平台统一使用 2400s 超时"""
        fake_exe = tmp_path / "DeviceUpdate.exe"
        fake_exe.write_text("")

        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = b""
        mock_result.stderr = b""

        with patch("subprocess.run", return_value=mock_result) as mock_run:
            rc = await run_device_update(
                tmp_path, Path("D:/work/rom/test.zip"), "ABC123", "qualcomm"
            )
            assert rc == 0
            # 验证 timeout 参数为 2400
            call_kwargs = mock_run.call_args
            assert call_kwargs.kwargs.get("timeout") == 2400 or call_kwargs[1].get("timeout") == 2400


class TestFlashOne:
    """flash_one 单台刷机完整流程测试"""

    def _make_device(self, serial: str = "ABC123") -> DeviceConfig:
        return DeviceConfig(serial=serial, platform="mtk", role="mtk_baseline_a")

    def _make_rom_source(self) -> RomSourceConfig:
        return RomSourceConfig(
            primary=r"\\10.150.98.24\sw_ver_sh",
            fallback=r"\\10.205.4.40\sw_version\CI",
            brands=["TECNO", "INFINIX"],
        )

    @pytest.mark.asyncio
    async def test_happy_path_flash_success(self, tmp_path):
        """Happy path: 版本不同 → 刷机成功"""
        # 准备本地 ROM 目录
        rom_dir = tmp_path / "rom"
        rom_dir.mkdir()

        # 准备远程 ROM 文件（模拟 find_rom_zip 返回的路径）
        remote_rom = tmp_path / "CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip"
        remote_rom.write_text("fake rom content")

        device = self._make_device()
        rom_source = self._make_rom_source()

        with patch(
            "scripts.team_smoke.team_flash.adb_ensure_server",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "scripts.team_smoke.team_flash.verify_device_online",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "scripts.team_smoke.team_flash.check_oem_unlock",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "scripts.team_smoke.team_flash.mount_smb",
            new_callable=AsyncMock,
            return_value=r"\\10.150.98.24\sw_ver_sh",
        ), patch(
            "scripts.team_smoke.team_flash.adb_getprop",
            new_callable=AsyncMock,
            side_effect=["TECNO CN6_H581", "OLD-VERSION-1.0"],
        ), patch(
            "scripts.team_smoke.team_flash.locate_brand",
            return_value="TECNO",
        ), patch(
            "scripts.team_smoke.team_flash.select_build_dir",
            return_value=tmp_path / "build",
        ), patch(
            "scripts.team_smoke.team_flash.find_rom_zip",
            return_value=remote_rom,
        ), patch(
            "scripts.team_smoke.team_flash.extract_version_from_filename",
            return_value="V1.0-tOS16.1.0.026SP01",
        ), patch(
            "scripts.team_smoke.team_flash.run_device_update",
            new_callable=AsyncMock,
            return_value=0,
        ), patch(
            "scripts.team_smoke.team_flash.wait_for_device",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "scripts.team_smoke.team_flash.skip_oobe_to_launcher",
            new_callable=AsyncMock,
            return_value=True,
        ):
            result = await flash_one(device, rom_source, "TEST", tmp_path)

        assert result.status == "success"
        assert result.serial == "ABC123"
        assert result.rom_version == "V1.0-tOS16.1.0.026SP01"
        assert result.message == "刷机成功"
        assert result.duration_seconds >= 0

    @pytest.mark.asyncio
    async def test_version_match_returns_skipped(self, tmp_path):
        """版本一致 → 返回 skipped"""
        device = self._make_device()
        rom_source = self._make_rom_source()

        # 创建 find_rom_zip 返回路径对应的假文件（stat() 需要）
        remote_rom = tmp_path / "CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip"
        remote_rom.write_text("fake rom content")

        with patch(
            "scripts.team_smoke.team_flash.adb_ensure_server",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "scripts.team_smoke.team_flash.verify_device_online",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "scripts.team_smoke.team_flash.check_oem_unlock",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "scripts.team_smoke.team_flash.mount_smb",
            new_callable=AsyncMock,
            return_value=r"\\10.150.98.24\sw_ver_sh",
        ), patch(
            "scripts.team_smoke.team_flash.adb_getprop",
            new_callable=AsyncMock,
            side_effect=["TECNO CN6_H581", "V1.0-tOS16.1.0.026SP01"],
        ), patch(
            "scripts.team_smoke.team_flash.locate_brand",
            return_value="TECNO",
        ), patch(
            "scripts.team_smoke.team_flash.select_build_dir",
            return_value=tmp_path / "build",
        ), patch(
            "scripts.team_smoke.team_flash.find_rom_zip",
            return_value=remote_rom,
        ), patch(
            "scripts.team_smoke.team_flash.extract_version_from_filename",
            return_value="V1.0-tOS16.1.0.026SP01",
        ):
            result = await flash_one(device, rom_source, "TEST", tmp_path)

        assert result.status == "skipped"
        assert result.serial == "ABC123"
        assert result.rom_version == "V1.0-tOS16.1.0.026SP01"
        assert "版本一致" in result.message

    @pytest.mark.asyncio
    async def test_device_update_fails_returns_failed(self, tmp_path):
        """DeviceUpdate 返回非零 → 返回 failed"""
        device = self._make_device()
        rom_source = self._make_rom_source()

        # 创建 find_rom_zip 返回路径对应的假文件（stat() 需要）
        remote_rom = tmp_path / "CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip"
        remote_rom.write_text("fake rom content")

        with patch(
            "scripts.team_smoke.team_flash.adb_ensure_server",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "scripts.team_smoke.team_flash.verify_device_online",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "scripts.team_smoke.team_flash.check_oem_unlock",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "scripts.team_smoke.team_flash.mount_smb",
            new_callable=AsyncMock,
            return_value=r"\\10.150.98.24\sw_ver_sh",
        ), patch(
            "scripts.team_smoke.team_flash.adb_getprop",
            new_callable=AsyncMock,
            side_effect=["TECNO CN6_H581", "OLD-VERSION"],
        ), patch(
            "scripts.team_smoke.team_flash.locate_brand",
            return_value="TECNO",
        ), patch(
            "scripts.team_smoke.team_flash.select_build_dir",
            return_value=tmp_path / "build",
        ), patch(
            "scripts.team_smoke.team_flash.find_rom_zip",
            return_value=remote_rom,
        ), patch(
            "scripts.team_smoke.team_flash.extract_version_from_filename",
            return_value="V1.0-tOS16.1.0.026SP01",
        ), patch(
            "scripts.team_smoke.team_flash.run_device_update",
            new_callable=AsyncMock,
            return_value=1,
        ):
            result = await flash_one(device, rom_source, "TEST", tmp_path)

        assert result.status == "failed"
        assert result.serial == "ABC123"
        assert "rc=1" in result.message

    @pytest.mark.asyncio
    async def test_exception_during_flow_returns_failed(self, tmp_path):
        """流程中抛出异常 → 返回 failed 并包含错误信息"""
        device = self._make_device()
        rom_source = self._make_rom_source()

        with patch(
            "scripts.team_smoke.team_flash.adb_ensure_server",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "scripts.team_smoke.team_flash.verify_device_online",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "scripts.team_smoke.team_flash.check_oem_unlock",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "scripts.team_smoke.team_flash.mount_smb",
            new_callable=AsyncMock,
            side_effect=ConnectionError("SMB 挂载失败: 网络不可达"),
        ):
            result = await flash_one(device, rom_source, "TEST", tmp_path)

        assert result.status == "failed"
        assert result.serial == "ABC123"
        assert "SMB 挂载失败" in result.message
        assert result.rom_version is None


# ============================================================
# flash_all 并行刷机入口测试 (Task 2.8)
# ============================================================

from scripts.team_smoke.team_flash import flash_all


class TestFlashAll:
    """flash_all 并行刷机入口测试"""

    def _make_device(self, serial: str, platform: str = "mtk") -> DeviceConfig:
        return DeviceConfig(serial=serial, platform=platform, role=f"{platform}_test")

    def _make_rom_source(self) -> RomSourceConfig:
        return RomSourceConfig(
            primary=r"\\10.150.98.24\sw_ver_sh",
            fallback=r"\\10.205.4.40\sw_version\CI",
            brands=["TECNO", "INFINIX"],
        )

    @pytest.mark.asyncio
    async def test_all_devices_succeed(self, tmp_path):
        """所有设备刷机成功"""
        devices = [
            self._make_device("DEV001"),
            self._make_device("DEV002", "qualcomm"),
            self._make_device("DEV003", "spreadtrum"),
        ]
        rom_source = self._make_rom_source()

        async def mock_flash_one(device, rom_source, track, work_dir, build_id=None, flash_root=False, tos_version=None, force_flash=False):
            return FlashResult(
                serial=device.serial,
                status="success",
                message="刷机成功",
                rom_version="V1.0",
                duration_seconds=10.0,
            )

        with patch(
            "scripts.team_smoke.team_flash.flash_one",
            side_effect=mock_flash_one,
        ):
            results = await flash_all(devices, rom_source, "TEST", tmp_path)

        assert len(results) == 3
        assert all(r.status == "success" for r in results)
        assert [r.serial for r in results] == ["DEV001", "DEV002", "DEV003"]

    @pytest.mark.asyncio
    async def test_mixed_results(self, tmp_path):
        """混合结果：部分成功、部分跳过、部分失败"""
        devices = [
            self._make_device("DEV001"),
            self._make_device("DEV002", "qualcomm"),
            self._make_device("DEV003", "spreadtrum"),
        ]
        rom_source = self._make_rom_source()

        results_map = {
            "DEV001": FlashResult(
                serial="DEV001", status="success", message="刷机成功",
                rom_version="V1.0", duration_seconds=10.0,
            ),
            "DEV002": FlashResult(
                serial="DEV002", status="skipped", message="版本一致，跳过刷机",
                rom_version="V1.0", duration_seconds=0.5,
            ),
            "DEV003": FlashResult(
                serial="DEV003", status="failed", message="DeviceUpdate 返回 rc=1",
                rom_version="V1.0", duration_seconds=15.0,
            ),
        }

        async def mock_flash_one(device, rom_source, track, work_dir, build_id=None, flash_root=False, tos_version=None, force_flash=False):
            return results_map[device.serial]

        with patch(
            "scripts.team_smoke.team_flash.flash_one",
            side_effect=mock_flash_one,
        ):
            results = await flash_all(devices, rom_source, "TEST", tmp_path)

        assert len(results) == 3
        assert results[0].status == "success"
        assert results[1].status == "skipped"
        assert results[2].status == "failed"

    @pytest.mark.asyncio
    async def test_empty_device_list_returns_empty(self, tmp_path):
        """空设备列表返回空结果"""
        rom_source = self._make_rom_source()

        results = await flash_all([], rom_source, "TEST", tmp_path)

        assert results == []

    @pytest.mark.asyncio
    async def test_results_order_matches_input_order(self, tmp_path):
        """结果顺序与输入设备顺序一致"""
        devices = [
            self._make_device("ZZZ_LAST"),
            self._make_device("AAA_FIRST", "qualcomm"),
            self._make_device("MMM_MIDDLE", "spreadtrum"),
        ]
        rom_source = self._make_rom_source()

        async def mock_flash_one(device, rom_source, track, work_dir, build_id=None, flash_root=False, tos_version=None, force_flash=False):
            # 模拟不同耗时，验证顺序不受执行时间影响
            return FlashResult(
                serial=device.serial,
                status="success",
                message="刷机成功",
                rom_version="V1.0",
                duration_seconds=1.0,
            )

        with patch(
            "scripts.team_smoke.team_flash.flash_one",
            side_effect=mock_flash_one,
        ):
            results = await flash_all(devices, rom_source, "TEST", tmp_path)

        assert [r.serial for r in results] == ["ZZZ_LAST", "AAA_FIRST", "MMM_MIDDLE"]

    @pytest.mark.asyncio
    async def test_exception_converted_to_failed_result(self, tmp_path):
        """gather 返回 Exception 时转换为 FlashResult(failed)"""
        devices = [
            self._make_device("DEV001"),
            self._make_device("DEV002", "qualcomm"),
        ]
        rom_source = self._make_rom_source()

        call_count = 0

        async def mock_flash_one(device, rom_source, track, work_dir, build_id=None, flash_root=False, tos_version=None, force_flash=False):
            nonlocal call_count
            call_count += 1
            if device.serial == "DEV001":
                # 模拟未捕获异常（理论上不应发生）
                raise RuntimeError("意外崩溃")
            return FlashResult(
                serial=device.serial,
                status="success",
                message="刷机成功",
                rom_version="V1.0",
                duration_seconds=5.0,
            )

        with patch(
            "scripts.team_smoke.team_flash.flash_one",
            side_effect=mock_flash_one,
        ):
            results = await flash_all(devices, rom_source, "TEST", tmp_path)

        assert len(results) == 2
        # DEV001 异常被转换为 failed
        assert results[0].serial == "DEV001"
        assert results[0].status == "failed"
        assert "未捕获异常" in results[0].message
        # DEV002 不受影响
        assert results[1].serial == "DEV002"
        assert results[1].status == "success"

    @pytest.mark.asyncio
    async def test_rom_dir_created(self, tmp_path):
        """flash_all 确保 work_dir 目录存在"""
        rom_source = self._make_rom_source()
        work_dir = tmp_path / "new_work_dir"
        # 不预先创建 work_dir，验证 flash_all 会自动创建

        # 空设备列表，但仍应创建 work_dir
        results = await flash_all([], rom_source, "TEST", work_dir)

        assert work_dir.exists()
        assert work_dir.is_dir()

