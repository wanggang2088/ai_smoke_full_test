"""team_flash.py — 多机并行刷机引擎

纯 Python 实现多机并行刷机，替代 .bat 模板渲染方式。
通过 asyncio 并发控制多台手机的刷机过程。

本模块实现：
- SMB 挂载与回退逻辑（Task 2.1）
- ADB 工具函数与品牌前缀剥离（Task 2.2）
- ROM 路径定位与 zip 筛选（Task 2.4）
- 单台刷机完整流程 flash_one（Task 2.7）
- 并行刷机入口 flash_all（Task 2.8）
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import time
from pathlib import Path

try:
    from scripts.team_smoke.models import DeviceConfig, FlashResult, RomSourceConfig
except ImportError:
    try:
        from .models import DeviceConfig, FlashResult, RomSourceConfig
    except ImportError:
        from models import DeviceConfig, FlashResult, RomSourceConfig

logger = logging.getLogger(__name__)


async def run_cmd(cmd: str, timeout: int = 30) -> int:
    """异步执行 shell 命令并返回退出码。

    使用 asyncio.create_subprocess_shell 执行命令，
    等待命令完成并返回进程退出码。

    Preconditions:
      - cmd 非空字符串
      - timeout > 0

    Postconditions:
      - 返回命令的退出码（int）
      - 超时时返回 -1 并记录 warning 日志

    Args:
        cmd: 要执行的 shell 命令字符串
        timeout: 命令超时时间（秒），默认 30

    Returns:
        命令退出码，0 表示成功，非 0 表示失败，-1 表示超时
    """
    logger.debug("执行命令: %s (timeout=%ds)", cmd, timeout)
    try:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=timeout
        )
        rc = proc.returncode if proc.returncode is not None else -1
        if rc != 0:
            logger.debug(
                "命令返回非零退出码: rc=%d, stderr=%s",
                rc,
                stderr.decode("gbk", errors="replace").strip(),
            )
        return rc
    except asyncio.TimeoutError:
        logger.warning("命令超时 (%ds): %s", timeout, cmd)
        try:
            proc.kill()  # type: ignore[possibly-undefined]
        except ProcessLookupError:
            pass
        return -1
    except OSError as e:
        logger.error("命令执行失败: %s, 错误: %s", cmd, e)
        return -1


async def check_net_use(path: str) -> bool:
    """检查指定路径是否已通过 net use 挂载。

    运行 `net use` 命令并检查输出中是否包含指定路径。

    Preconditions:
      - path 是合法的 UNC 路径（以 \\\\ 开头）
      - Windows 环境下 net use 命令可用

    Postconditions:
      - 返回 True 表示路径已挂载
      - 返回 False 表示路径未挂载或检查失败

    Args:
        path: 要检查的 UNC 路径

    Returns:
        True 如果路径已在 net use 连接列表中，否则 False
    """
    logger.debug("检查 net use 状态: %s", path)
    try:
        proc = await asyncio.create_subprocess_shell(
            "net use",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        output = stdout.decode("gbk", errors="replace")
        # net use 输出中路径可能大小写不一致，统一比较
        if path.lower() in output.lower():
            logger.debug("路径已挂载: %s", path)
            return True
        return False
    except (asyncio.TimeoutError, OSError) as e:
        logger.warning("检查 net use 失败: %s, 错误: %s", path, e)
        return False


def extract_share_root(unc_path: str) -> str:
    r"""从完整 UNC 路径中提取 \\server\share 根路径。

    Preconditions:
      - unc_path 是合法的 UNC 路径（以 \\\\ 开头，至少包含 server\share）

    Postconditions:
      - 返回 \\\\server\\share 格式的根路径
      - 如果路径不合法，原样返回

    Args:
        unc_path: 完整 UNC 路径，如 \\\\10.150.98.24\\sw_ver_sh\\TECNO

    Returns:
        UNC 共享根路径，如 \\\\10.150.98.24\\sw_ver_sh

    Examples:
        >>> extract_share_root(r"\\\\10.150.98.24\\sw_ver_sh\\TECNO")
        '\\\\10.150.98.24\\sw_ver_sh'
        >>> extract_share_root(r"\\\\10.150.98.24\\sw_ver_sh")
        '\\\\10.150.98.24\\sw_ver_sh'
    """
    # 匹配 \\server\share 部分（前两个路径段）
    match = re.match(r"^(\\\\[^\\]+\\[^\\]+)", unc_path)
    if match:
        return match.group(1)
    # 路径不合法，原样返回
    logger.warning("无法提取 share root: %s", unc_path)
    return unc_path


async def mount_smb(primary: str, fallback: str) -> str:
    r"""挂载 SMB 网络盘，主站失败回退备站。

    挂载策略（按顺序尝试）：
    1. 检查主站是否已挂载（check_net_use）
    2. 尝试 net use 挂载主站完整路径
    3. 尝试 net use 挂载主站的 share root（\\server\share）
    4. 尝试 net use 挂载备站路径
    5. 全部失败则抛出 ConnectionError

    Preconditions:
      - primary 和 fallback 是合法 UNC 路径（以 \\\\ 开头）
      - 当前 Windows 用户有网络盘访问权限

    Postconditions:
      - 返回可用的 SMB 基础路径（str）
      - 如果所有尝试都失败，抛出 ConnectionError

    Args:
        primary: 主站 UNC 路径，如 \\\\10.150.98.24\\sw_ver_sh
        fallback: 备站 UNC 路径，如 \\\\10.205.4.40\\sw_version\\CI

    Returns:
        可用的 SMB 基础路径

    Raises:
        ConnectionError: 主站和备站均无法挂载
    """
    logger.info("开始挂载 SMB: primary=%s, fallback=%s", primary, fallback)

    # Step 1: 检查主站是否已挂载
    if await check_net_use(primary):
        logger.info("主站已挂载: %s", primary)
        return primary

    # Step 2: 尝试挂载主站完整路径
    rc = await run_cmd(f'net use "{primary}" /persistent:no')
    if rc == 0:
        logger.info("主站挂载成功: %s", primary)
        return primary

    # Step 3: 尝试挂载主站 share root
    share_root = extract_share_root(primary)
    if share_root != primary:
        logger.info("尝试挂载 share root: %s", share_root)
        rc = await run_cmd(f'net use "{share_root}" /persistent:no')
        if rc == 0:
            logger.info("share root 挂载成功: %s, 使用主站路径: %s", share_root, primary)
            return primary

    # Step 4: 回退备站
    logger.warning("主站挂载失败，尝试备站: %s", fallback)
    rc = await run_cmd(f'net use "{fallback}" /persistent:no')
    if rc == 0:
        logger.info("备站挂载成功: %s", fallback)
        return fallback

    # Step 5: 全部失败
    msg = f"SMB 挂载失败: primary={primary}, fallback={fallback}"
    logger.error(msg)
    raise ConnectionError(msg)


# ============================================================
# ADB 工具函数（Task 2.2）
# ============================================================


async def adb_ensure_server(max_retries: int = 3) -> bool:
    """确保 ADB server 正常运行，失败时自动 kill-server + start-server 重试。

    对齐 bat 模板中的 adb_check_retry 逻辑：
    - 运行 `adb devices` 验证 ADB 可用
    - 失败时 kill-server → 等待 2s → start-server → 等待 3s → 重试
    - 最多重试 max_retries 次

    Args:
        max_retries: 最大重试次数，默认 3

    Returns:
        True 如果 ADB server 正常，False 如果所有重试都失败
    """
    import subprocess as sp

    for attempt in range(1, max_retries + 1):
        try:
            result = sp.run(
                ["adb", "devices"], capture_output=True, text=True, timeout=15
            )
            if result.returncode == 0:
                logger.info("ADB server 正常 (attempt %d/%d)", attempt, max_retries)
                return True
        except (sp.TimeoutExpired, OSError) as e:
            logger.warning("adb devices 失败: %s", e)

        if attempt < max_retries:
            logger.warning(
                "ADB 命令失败 (attempt %d/%d)，重启 ADB server...",
                attempt, max_retries,
            )
            try:
                sp.run(["adb", "kill-server"], capture_output=True, timeout=10)
            except (sp.TimeoutExpired, OSError):
                pass
            await asyncio.sleep(2)
            try:
                sp.run(["adb", "start-server"], capture_output=True, timeout=10)
            except (sp.TimeoutExpired, OSError):
                pass
            await asyncio.sleep(3)

    logger.error("ADB server 启动失败，已重试 %d 次", max_retries)
    return False


async def verify_device_online(
    serial: str, max_retries: int = 3, reboot_on_fail: bool = True
) -> bool:
    """验证指定设备 ADB 在线，失败时重试并可选 reboot 恢复。

    对齐 bat 模板中的 device_check_retry 逻辑：
    - 运行 `adb -s {serial} get-state` 检查设备状态
    - 失败时重试 max_retries 次，每次间隔 2s
    - 全部失败且 reboot_on_fail=True 时，尝试 `adb reboot` 后等待 90s 再重试

    Args:
        serial: ADB 设备序列号
        max_retries: 每轮最大重试次数，默认 3
        reboot_on_fail: 重试全部失败后是否尝试 reboot 恢复，默认 True

    Returns:
        True 如果设备在线，False 如果所有尝试都失败
    """
    import subprocess as sp

    for attempt in range(1, max_retries + 1):
        try:
            result = sp.run(
                ["adb", "-s", serial, "get-state"],
                capture_output=True, text=True, timeout=15,
            )
            state = result.stdout.strip()
            if result.returncode == 0 and state == "device":
                logger.info("[%s] 设备在线 (attempt %d/%d)", serial, attempt, max_retries)
                return True
            logger.debug("[%s] 设备状态: %s (attempt %d/%d)", serial, state, attempt, max_retries)
        except (sp.TimeoutExpired, OSError) as e:
            logger.debug("[%s] get-state 失败: %s", serial, e)

        if attempt < max_retries:
            await asyncio.sleep(2)

    # 所有重试失败，尝试 reboot 恢复
    if reboot_on_fail:
        logger.warning("[%s] 设备离线，尝试 adb reboot 恢复...", serial)
        try:
            sp.run(["adb", "-s", serial, "reboot"], capture_output=True, timeout=10)
        except (sp.TimeoutExpired, OSError):
            pass
        logger.info("[%s] 等待设备重启 (90s)...", serial)
        await asyncio.sleep(90)

        # reboot 后再试一轮
        for attempt in range(1, max_retries + 1):
            try:
                result = sp.run(
                    ["adb", "-s", serial, "get-state"],
                    capture_output=True, text=True, timeout=15,
                )
                if result.returncode == 0 and result.stdout.strip() == "device":
                    logger.info("[%s] reboot 后设备恢复在线", serial)
                    return True
            except (sp.TimeoutExpired, OSError):
                pass
            if attempt < max_retries:
                await asyncio.sleep(2)

    logger.error("[%s] 设备离线，所有恢复尝试失败", serial)
    return False


async def check_oem_unlock(serial: str) -> bool | None:
    """检查设备 OEM 解锁状态。

    查询 `ro.oem_unlock_supported` 属性，返回是否支持 OEM 解锁。
    此检查为信息性质，不阻断刷机流程。

    Args:
        serial: ADB 设备序列号

    Returns:
        True 如果 OEM 解锁已支持，False 如果不支持，None 如果无法确定
    """
    try:
        value = await adb_getprop(serial, "ro.oem_unlock_supported")
        supported = value == "1"
        if supported:
            logger.info("[%s] OEM 解锁已支持", serial)
        else:
            logger.warning("[%s] OEM 解锁状态不明确: %s", serial, value)
        return supported
    except RuntimeError:
        logger.warning("[%s] 无法获取 OEM 解锁状态，继续刷机", serial)
        return None


async def adb_getprop(serial: str, prop: str) -> str:
    """异步获取设备的系统属性值。

    通过 `adb -s {serial} shell getprop {prop}` 获取设备属性。
    使用 subprocess.run（同步）避免 Windows asyncio pipe 超时问题。

    Args:
        serial: ADB 设备序列号
        prop: 要查询的属性名，如 "ro.product.model"

    Returns:
        属性值字符串

    Raises:
        RuntimeError: 命令执行失败或属性值为空
    """
    import subprocess as sp

    cmd = ["adb", "-s", serial, "shell", "getprop", prop]
    logger.debug("获取设备属性: serial=%s, prop=%s", serial, prop)

    try:
        result = sp.run(cmd, capture_output=True, text=True, timeout=30)
    except sp.TimeoutExpired:
        msg = f"adb getprop 超时: serial={serial}, prop={prop}"
        logger.error(msg)
        raise RuntimeError(msg)
    except OSError as e:
        msg = f"adb getprop 执行失败: serial={serial}, prop={prop}, error={e}"
        logger.error(msg)
        raise RuntimeError(msg)

    if result.returncode != 0:
        msg = (
            f"adb getprop 返回非零退出码: serial={serial}, prop={prop}, "
            f"rc={result.returncode}, stderr={result.stderr.strip()}"
        )
        logger.error(msg)
        raise RuntimeError(msg)

    value = result.stdout.strip()
    if not value:
        msg = f"adb getprop 返回空值: serial={serial}, prop={prop}"
        logger.warning(msg)
        raise RuntimeError(msg)

    logger.debug("属性值: %s=%s (serial=%s)", prop, value, serial)
    return value


def strip_brand_prefix(model_raw: str) -> str:
    """从 ro.product.model 返回值中剥离品牌前缀。

    支持剥离 TECNO、Infinix、INFINIX 等品牌前缀（含大小写变体）。

    Preconditions:
      - model_raw 非空

    Postconditions:
      - 返回纯机型名（如 "CN6_H581"）
      - 如果无品牌前缀，原样返回（去除首尾空白）

    Args:
        model_raw: adb getprop ro.product.model 的原始返回值

    Returns:
        剥离品牌前缀后的机型名

    Examples:
        >>> strip_brand_prefix("TECNO CN6_H581")
        'CN6_H581'
        >>> strip_brand_prefix("Infinix X6871")
        'X6871'
        >>> strip_brand_prefix("INFINIX X6871")
        'X6871'
        >>> strip_brand_prefix("CN6_H581")
        'CN6_H581'
    """
    BRAND_PREFIXES = [
        "TECNO ", "tecno ", "Tecno ",
        "Infinix ", "infinix ", "INFINIX ",
    ]
    model_raw = model_raw.strip()
    for prefix in BRAND_PREFIXES:
        if model_raw.startswith(prefix):
            return model_raw[len(prefix):]
    return model_raw


def locate_brand(smb_base: str, model: str, brands: list[str]) -> str:
    """在 SMB 路径下定位设备所属品牌（大小写不敏感目录匹配）。

    遍历 brands 列表，在 smb_base 下查找包含 model 子目录的品牌目录。
    目录匹配为大小写不敏感。

    Preconditions:
      - smb_base 是已挂载的 UNC 路径或本地路径
      - model 已剥离品牌前缀，非空
      - brands 非空

    Postconditions:
      - 返回匹配的品牌名（如 "TECNO" 或 "INFINIX"）
      - 如果在所有品牌目录下都找不到 model 子目录，抛出 FileNotFoundError

    Args:
        smb_base: SMB 基础路径
        model: 已剥离品牌前缀的机型名
        brands: 支持的品牌列表，如 ["TECNO", "INFINIX"]

    Returns:
        匹配的品牌名

    Raises:
        FileNotFoundError: 在所有品牌目录下都找不到 model 子目录
    """
    model_lower = model.lower()

    for brand in brands:
        brand_dir = os.path.join(smb_base, brand)
        if not os.path.isdir(brand_dir):
            logger.debug("品牌目录不存在: %s", brand_dir)
            continue

        try:
            entries = os.listdir(brand_dir)
        except OSError as e:
            logger.warning("无法列出品牌目录: %s, error=%s", brand_dir, e)
            continue

        # 大小写不敏感匹配
        for entry in entries:
            if entry.lower() == model_lower:
                entry_path = os.path.join(brand_dir, entry)
                if os.path.isdir(entry_path):
                    logger.info(
                        "定位品牌成功: model=%s, brand=%s", model, brand
                    )
                    return brand

    msg = (
        f"未找到机型对应的品牌目录: model={model}, "
        f"brands={brands}, smb_base={smb_base}"
    )
    logger.error(msg)
    raise FileNotFoundError(msg)


async def wait_for_device(serial: str, timeout: int = 120) -> bool:
    """等待设备重启后上线。

    运行 `adb -s {serial} wait-for-device` 并在指定超时时间内等待。

    Preconditions:
      - serial 非空
      - timeout > 0

    Postconditions:
      - 返回 True 表示设备在超时时间内上线
      - 返回 False 表示超时未上线

    Args:
        serial: ADB 设备序列号
        timeout: 等待超时时间（秒），默认 120

    Returns:
        True 如果设备在超时时间内上线，否则 False
    """
    cmd = f"adb -s {serial} wait-for-device"
    logger.info("等待设备上线: serial=%s, timeout=%ds", serial, timeout)

    try:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=timeout)

        if proc.returncode == 0:
            logger.info("设备已上线: serial=%s", serial)
            return True
        else:
            logger.warning(
                "wait-for-device 返回非零退出码: serial=%s, rc=%d",
                serial,
                proc.returncode,
            )
            return False
    except asyncio.TimeoutError:
        logger.warning("等待设备超时 (%ds): serial=%s", timeout, serial)
        try:
            proc.kill()  # type: ignore[possibly-undefined]
        except ProcessLookupError:
            pass
        return False
    except OSError as e:
        logger.error("wait-for-device 执行失败: serial=%s, error=%s", serial, e)
        return False


# ============================================================
# 刷机后初始化（跳过 OOBE 进入 Launcher）
# ============================================================


async def _setup_adb_keyboard(serial: str, work_dir: Path | None = None) -> bool:
    """安装并设置 ADB Keyboard 为当前输入法。

    刷机后每次都需要重新安装（刷机会清除所有应用）。
    步骤：install → ime enable → ime set

    ADBKeyboard.apk 固定位于 work_dir/ADBKeyboard.apk

    Args:
        serial: ADB 设备序列号
        work_dir: 工作目录（scripts/team_smoke/work/）

    Returns:
        True 如果设置成功，False 如果失败（不阻断刷机流程）
    """
    import subprocess as sp

    ADB_KB_PACKAGE = "com.android.adbkeyboard/.AdbIME"

    # APK 优先取**框架根目录**下的随仓库版本（scripts/team_smoke/../.. = autoglm-test-automation），
    # 其次兼容历史上放在 work_dir 的手工副本。
    #
    # 为什么改：原来只找 `work_dir / "ADBKeyboard.apk"`，但随仓库分发的那份在框架根，
    # 且 work/ 整个目录是 gitignore 的 —— 于是这里恒定走"未找到 → 跳过"，
    # 只留一条 warning，实测本地也从未真正装上过。
    candidates: list[Path] = [Path(__file__).resolve().parents[2] / "ADBKeyboard.apk"]
    if work_dir:
        candidates.append(work_dir / "ADBKeyboard.apk")

    apk_path = next((p for p in candidates if p.exists()), None)
    if apk_path is None:
        logger.warning(
            "[%s] ADBKeyboard.apk 未找到（查找位置: %s），跳过输入法设置",
            serial,
            " | ".join(str(p) for p in candidates),
        )
        return False

    # Step 1: 安装 APK
    logger.info("[%s] 安装 ADB Keyboard: %s", serial, apk_path)
    try:
        result = sp.run(
            ["adb", "-s", serial, "install", "-r", str(apk_path)],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            logger.warning("[%s] ADB Keyboard 安装失败: %s", serial, (result.stderr or "").strip())
            return False
    except (sp.TimeoutExpired, OSError) as e:
        logger.warning("[%s] ADB Keyboard 安装异常: %s", serial, e)
        return False

    # Step 2: 启用输入法
    logger.info("[%s] 启用 ADB Keyboard...", serial)
    try:
        sp.run(
            ["adb", "-s", serial, "shell", "ime", "enable", ADB_KB_PACKAGE],
            capture_output=True, text=True, timeout=15,
        )
    except (sp.TimeoutExpired, OSError):
        pass

    # Step 3: 设置为当前输入法
    logger.info("[%s] 设置 ADB Keyboard 为当前输入法...", serial)
    try:
        result = sp.run(
            ["adb", "-s", serial, "shell", "ime", "set", ADB_KB_PACKAGE],
            capture_output=True, text=True, timeout=15,
        )
        if result.returncode == 0:
            logger.info("[%s] ✓ ADB Keyboard 设置成功", serial)
            return True
        else:
            logger.warning("[%s] ADB Keyboard 设置失败: %s", serial, (result.stderr or "").strip())
            return False
    except (sp.TimeoutExpired, OSError) as e:
        logger.warning("[%s] ADB Keyboard 设置异常: %s", serial, e)
        return False


async def skip_oobe_to_launcher(serial: str, work_dir: Path | None = None, max_retries: int = 3) -> bool:
    """刷机后初始化设备，确保可用于冒烟测试。

    DeviceUpdate 已自动完成 OOBE 跳过（user_setup_complete + device_provisioned + reboot），
    本函数只做：
    1. 重启 ADB server 确保连接稳定
    2. 验证设备在线
    3. 等待系统稳定
    4. 安装并设置 ADB Keyboard（AI 冒烟输入中文必须）

    Args:
        serial: ADB 设备序列号
        work_dir: 工作目录，用于查找 ADBKeyboard.apk
        max_retries: 验证设备在线的最大重试次数

    Returns:
        True 如果设备就绪，False 如果失败
    """
    import subprocess as sp

    logger.info("[%s] 刷机后初始化：验证设备就绪...", serial)

    # Step 1: 重启 ADB server 确保连接稳定
    logger.info("[%s] 重启 ADB server...", serial)
    try:
        sp.run(["adb", "kill-server"], capture_output=True, timeout=10)
    except (sp.TimeoutExpired, OSError):
        pass
    await asyncio.sleep(2)
    try:
        sp.run(["adb", "start-server"], capture_output=True, timeout=10)
    except (sp.TimeoutExpired, OSError):
        pass
    await asyncio.sleep(3)

    # Step 2: 验证设备连接
    logger.info("[%s] 验证设备连接...", serial)
    if not await verify_device_online(serial, max_retries=max_retries, reboot_on_fail=False):
        logger.error("[%s] 刷机后设备未上线", serial)
        return False

    # Step 3: 等待系统启动完成（轮询 sys.boot_completed，最长等 60s）
    logger.info("[%s] 等待系统启动完成...", serial)
    boot_timeout = 60
    boot_start = time.time()
    boot_completed = False
    while time.time() - boot_start < boot_timeout:
        try:
            result = sp.run(
                ["adb", "-s", serial, "shell", "getprop", "sys.boot_completed"],
                capture_output=True, text=True, timeout=10,
            )
            if (result.stdout or "").strip() == "1":
                boot_completed = True
                break
        except (sp.TimeoutExpired, OSError):
            pass
        await asyncio.sleep(3)

    if boot_completed:
        logger.info("[%s] ✓ 系统启动完成 (%.0fs)", serial, time.time() - boot_start)
    else:
        logger.warning("[%s] 系统启动超时 (%ds)，继续尝试...", serial, boot_timeout)
    # 额外等 5s 让 Launcher/OOBE Activity 完全加载
    await asyncio.sleep(5)

    # Step 3.5: 检查是否仍在 OOBE 界面，如果是则跳过
    # DeviceUpdate 已执行过 OOBE skip，但高通平台刷机后可能未生效（开机时间不够）
    logger.info("[%s] 检查 OOBE 状态...", serial)
    try:
        oobe_result = sp.run(
            ["adb", "-s", serial, "shell", "settings", "get", "secure", "user_setup_complete"],
            capture_output=True, text=True, timeout=10,
        )
        oobe_value = (oobe_result.stdout or "").strip()
    except (sp.TimeoutExpired, OSError):
        oobe_value = ""

    if oobe_value != "1":
        logger.info("[%s] 设备仍在 OOBE 界面 (user_setup_complete=%s)，执行跳过...", serial, oobe_value)
        _oobe_cmds = [
            ["adb", "-s", serial, "shell", "settings", "put", "secure", "user_setup_complete", "1"],
            ["adb", "-s", serial, "shell", "settings", "put", "global", "device_provisioned", "1"],
            # 部分 tOS 版本需要额外设置
            ["adb", "-s", serial, "shell", "settings", "put", "secure", "tv_user_setup_complete", "1"],
        ]
        for cmd in _oobe_cmds:
            try:
                sp.run(cmd, capture_output=True, timeout=10)
            except (sp.TimeoutExpired, OSError):
                pass
        # 按 HOME 尝试退出 OOBE 界面
        try:
            sp.run(
                ["adb", "-s", serial, "shell", "input", "keyevent", "KEYCODE_HOME"],
                capture_output=True, timeout=10,
            )
        except (sp.TimeoutExpired, OSError):
            pass
        # 等待系统响应 OOBE skip 后切换到 Launcher
        await asyncio.sleep(5)
        logger.info("[%s] ✓ OOBE 跳过完成", serial)
    else:
        logger.info("[%s] ✓ 设备已在桌面，无需跳过 OOBE", serial)

    # Step 4: 禁用锁屏 + 屏幕常亮（确保冒烟期间不会息屏/锁屏）
    logger.info("[%s] 设置屏幕常亮 + 禁用锁屏...", serial)
    _screen_cmds = [
        # 禁用锁屏（设置滑动解锁 → 无锁屏）
        ["adb", "-s", serial, "shell", "locksettings", "clear"],
        ["adb", "-s", serial, "shell", "settings", "put", "secure", "lockscreen.disabled", "1"],
        # 屏幕常亮：stay_on_while_plugged_in = 7（USB+AC+Wireless 全部常亮）
        ["adb", "-s", serial, "shell", "settings", "put", "global", "stay_on_while_plugged_in", "7"],
        # 屏幕超时设为 30 分钟（兜底，防止 stay_on 不生效）
        ["adb", "-s", serial, "shell", "settings", "put", "system", "screen_off_timeout", "1800000"],
        # 唤醒屏幕（KEYCODE_WAKEUP）
        ["adb", "-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP"],
    ]
    for cmd in _screen_cmds:
        try:
            sp.run(cmd, capture_output=True, timeout=10)
        except (sp.TimeoutExpired, OSError):
            pass
    await asyncio.sleep(1)

    # 滑动解锁（从屏幕底部向上滑）
    logger.info("[%s] 滑动解锁...", serial)
    try:
        sp.run(
            ["adb", "-s", serial, "shell", "input", "swipe", "540", "2000", "540", "800", "300"],
            capture_output=True, timeout=10,
        )
    except (sp.TimeoutExpired, OSError):
        pass
    await asyncio.sleep(1)

    # 再按一次 HOME 确保在桌面
    try:
        sp.run(
            ["adb", "-s", serial, "shell", "input", "keyevent", "KEYCODE_HOME"],
            capture_output=True, timeout=10,
        )
    except (sp.TimeoutExpired, OSError):
        pass

    # Step 5: 安装并设置 ADB Keyboard（AI 冒烟输入中文必须）
    await _setup_adb_keyboard(serial, work_dir)

    logger.info("[%s] ✓ 设备就绪，可开始冒烟测试", serial)
    return True


# ============================================================
# ROM 路径定位与 zip 筛选 (Task 2.4)
# ============================================================


def select_build_dir(
    track_dir: Path, build_id: str | None = None, tos_version: str | None = None
) -> Path:
    """在轨道目录下选择构建目录。

    选择策略（按优先级）：
    1. 如果指定了 build_id，查找目录名中包含该字符串的目录
    2. 如果指定了 tos_version，只匹配目录名中包含该关键字的目录（如 "tOS17"），
       然后在匹配结果中按目录名排序取最新
    3. 都不指定时，按目录名排序取字典序最大（即最新）的目录

    Preconditions:
      - track_dir 存在且可访问

    Postconditions:
      - 返回最新（或指定）的构建目录 Path
      - 如果目录为空或无匹配，抛出 FileNotFoundError

    Args:
        track_dir: 轨道目录路径，如 \\\\server\\share\\TECNO\\CN6_H581\\TEST
        build_id: 可选的构建 ID 字符串，用于精确匹配
        tos_version: 可选的 tOS 版本过滤关键字（如 "tOS17"），大小写不敏感

    Returns:
        匹配的构建目录 Path

    Raises:
        FileNotFoundError: 未找到匹配的构建目录

    Examples:
        >>> select_build_dir(track_dir)  # 返回最新的目录
        >>> select_build_dir(track_dir, build_id="37952")  # 返回包含 37952 的目录
        >>> select_build_dir(track_dir, tos_version="tOS17")  # 返回含 tOS17 的最新目录
    """
    if build_id:
        # 精确匹配指定 build_id
        candidates = [
            d for d in track_dir.iterdir() if d.is_dir() and build_id in d.name
        ]
        if candidates:
            return candidates[0]
        raise FileNotFoundError(
            f"未找到包含 build_id='{build_id}' 的目录，路径: {track_dir}"
        )

    # 获取所有子目录
    all_dirs = [d for d in track_dir.iterdir() if d.is_dir()]

    # 如果指定了 tos_version，先过滤
    if tos_version:
        tos_lower = tos_version.lower()
        filtered = [d for d in all_dirs if tos_lower in d.name.lower()]
        if not filtered:
            raise FileNotFoundError(
                f"未找到包含 tos_version='{tos_version}' 的目录，路径: {track_dir}"
            )
        logger.info(
            "tos_version 过滤: '%s' → 匹配 %d 个目录", tos_version, len(filtered)
        )
        all_dirs = filtered

    # 按目录名排序取最新（时间戳格式天然可排序）
    dirs = sorted(all_dirs, key=lambda d: d.name, reverse=True)
    if not dirs:
        raise FileNotFoundError(f"轨道目录为空: {track_dir}")
    return dirs[0]


def select_dev_build_dir(
    track_dir: Path, build_id: str | None = None, tos_version: str | None = None
) -> Path:
    """在 DEV 轨道下深层扫描构建目录。

    DEV 轨道路径结构：
      track_dir/{project}/{branch}/{stage}/{build_dir}/Open
    例如：
      DEV/X6878_Q352[Android_17]/tOS_qcom_A17_trunk/fooding/2026.05.26..._EFUSE/Open

    扫描策略：
    1. 遍历 track_dir 下所有 project 目录
    2. 遍历每个 project 下所有 branch 目录
    3. 遍历每个 branch 下所有 stage 目录（fooding/staging 等）
    4. 收集所有 stage 下的 build_dir（含 Open 子目录的目录）
    5. 按 tos_version 过滤（如有）
    6. 按 build_id 精确匹配（如有）
    7. 按目录名排序取最新

    Args:
        track_dir: DEV 轨道根目录，如 \\\\server\\share\\TECNO\\LK7k\\DEV
        build_id: 可选的构建 ID 字符串
        tos_version: 可选的 tOS 版本过滤关键字

    Returns:
        最新的构建目录 Path（其下应有 Open 子目录）

    Raises:
        FileNotFoundError: 未找到匹配的构建目录
    """
    candidates: list[Path] = []

    if not track_dir.exists():
        raise FileNotFoundError(f"轨道目录不存在: {track_dir}")

    # 遍历 project → branch → stage → build_dir
    for project in track_dir.iterdir():
        if not project.is_dir():
            continue
        for branch in project.iterdir():
            if not branch.is_dir():
                continue
            for stage in branch.iterdir():
                if not stage.is_dir():
                    continue
                # stage 下的每个子目录就是 build_dir
                for build in stage.iterdir():
                    if not build.is_dir():
                        continue
                    # 验证 build_dir 下有 Open 子目录
                    if (build / "Open").is_dir():
                        candidates.append(build)

    if not candidates:
        raise FileNotFoundError(
            f"DEV 轨道下未找到含 Open 子目录的构建目录: {track_dir}"
        )

    logger.info("DEV 轨道扫描到 %d 个构建目录", len(candidates))

    # build_id 精确匹配
    if build_id:
        matched = [d for d in candidates if build_id in d.name]
        if matched:
            return matched[0]
        raise FileNotFoundError(
            f"DEV 轨道未找到包含 build_id='{build_id}' 的目录"
        )

    # tos_version 过滤（匹配 build_dir 名或其父路径中的任何部分）
    # 智能匹配：如果配置 "tOS17"，同时匹配 "tos17" 和 "a17"（DEV 分支名用 A17 格式）
    if tos_version:
        tos_lower = tos_version.lower()
        # 提取版本号（如 "tOS17" → "17"），生成额外匹配模式 "a17"
        import re as _re
        ver_match = _re.search(r"(\d+)", tos_version)
        alt_pattern = f"a{ver_match.group(1)}" if ver_match else None

        filtered = []
        for d in candidates:
            rel_path = str(d.relative_to(track_dir)).lower()
            if tos_lower in rel_path:
                filtered.append(d)
            elif alt_pattern and alt_pattern in rel_path:
                filtered.append(d)
        if not filtered:
            raise FileNotFoundError(
                f"DEV 轨道未找到包含 tos_version='{tos_version}' 的目录"
            )
        logger.info("tos_version '%s' 过滤后剩余 %d 个", tos_version, len(filtered))
        candidates = filtered

    # 按 build_dir 名排序取最新（时间戳格式天然可排序）
    candidates.sort(key=lambda d: d.name, reverse=True)
    logger.info("DEV 轨道选择最新构建: %s", candidates[0])
    return candidates[0]


def find_rom_zip(open_dir: Path, model: str) -> Path:
    """在 Open 目录下筛选符合规则的 ROM zip 文件。

    筛选规则（对齐 .bat 模板逻辑）：
      1. 文件名以 model 开头（大小写不敏感）
      2. 文件名包含 "("（标准格式标识）
      3. 排除: Tcard_ / Cuttlefish_ / target_files / _user_root / _fans

    回退规则：
      如果主规则无匹配，尝试以 "Tcard_{model}" 开头的文件
      （仍排除 Cuttlefish_、target_files、_user_root、_fans）

    Preconditions:
      - open_dir 存在
      - model 非空（已剥离品牌前缀）

    Postconditions:
      - 返回符合命名规则的 zip 文件 Path
      - 如果无匹配，抛出 FileNotFoundError

    Args:
        open_dir: Open 目录路径
        model: 机型名（已剥离品牌前缀），如 "CN6_H581"

    Returns:
        匹配的 ROM zip 文件 Path

    Raises:
        FileNotFoundError: 未找到匹配的 ROM zip 文件

    Examples:
        >>> find_rom_zip(open_dir, "CN6_H581")
        PosixPath('.../CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip')
    """
    EXCLUDE_PATTERNS = [
        "Tcard_", "Cuttlefish_", "target_files", "_user_root", "_fans",
        "_SU_SPARSE",  # 高通 root 小包，由 find_root_zip 单独处理
    ]
    # MTK root 包以 root.zip 结尾，额外排除
    EXCLUDE_SUFFIX = "root.zip"

    candidates = []
    for f in open_dir.glob("*.zip"):
        name = f.name
        # 必须以 model 开头（大小写不敏感）
        if not name.lower().startswith(model.lower()):
            continue
        # 必须包含括号
        if "(" not in name:
            continue
        # 排除特殊包
        if any(pat.lower() in name.lower() for pat in EXCLUDE_PATTERNS):
            continue
        # 排除 MTK root 包（以 root.zip 结尾）
        if name.lower().endswith(EXCLUDE_SUFFIX):
            continue
        candidates.append(f)

    if not candidates:
        # 回退：尝试 Tcard_{model} 前缀
        fallback_excludes = EXCLUDE_PATTERNS[1:]  # 不排除 Tcard_ 本身
        for f in open_dir.glob("*.zip"):
            name = f.name
            if not name.lower().startswith(f"tcard_{model.lower()}"):
                continue
            if "(" not in name:
                continue
            if any(pat.lower() in name.lower() for pat in fallback_excludes):
                continue
            candidates.append(f)

    if not candidates:
        raise FileNotFoundError(
            f"未找到匹配的 ROM zip: model={model}, dir={open_dir}"
        )

    return candidates[0]


def extract_version_from_filename(filename: str) -> str:
    """从 ROM 文件名中提取版本字符串。

    ROM 文件名典型格式：
      CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip

    提取规则：取第一个 "-" 之后到第一个 "(" 之前的部分作为版本标识。
    上例提取结果为 "V1.0-tOS16.1.0.026SP01"。

    Preconditions:
      - filename 是 ROM zip 文件名（含扩展名）

    Postconditions:
      - 返回版本字符串
      - 如果提取失败（格式不匹配），返回空字符串

    Args:
        filename: ROM 文件名，如 "CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip"

    Returns:
        版本字符串，如 "V1.0-tOS16.1.0.026SP01"；提取失败返回空字符串

    Examples:
        >>> extract_version_from_filename("CN6_H581-V1.0-tOS16.1.0.026SP01(CN6_H581-default).zip")
        'V1.0-tOS16.1.0.026SP01'
        >>> extract_version_from_filename("invalid_name.zip")
        ''
    """
    # 查找第一个 "-" 的位置
    dash_idx = filename.find("-")
    if dash_idx == -1:
        return ""

    # 查找第一个 "(" 的位置
    paren_idx = filename.find("(")
    if paren_idx == -1 or paren_idx <= dash_idx:
        return ""

    # 提取 "-" 之后到 "(" 之前的部分
    version = filename[dash_idx + 1 : paren_idx]
    return version.strip()


# ============================================================
# 单台刷机完整流程 (Task 2.7)
# ============================================================


def find_root_zip(open_dir: Path, model: str, platform: str = "mtk") -> Path | None:
    """在 Open 目录下查找 root 小包。

    命名规则按平台区分：
      - MTK/展锐：{model}...root.zip（以 root.zip 结尾，不含 SPARSE）
      - 高通：{model}..._SPARSE_root.zip 或 _SU_SPARSEsparse-root.zip

    Preconditions:
      - open_dir 存在
      - model 非空（已剥离品牌前缀）

    Postconditions:
      - 返回匹配的 root zip 文件 Path
      - 如果无匹配，返回 None（root 包可选）

    Args:
        open_dir: Open 目录路径
        model: 机型名（已剥离品牌前缀），如 "X6878" 或 "CN6_H581"
        platform: 芯片平台 (mtk | qualcomm | spreadtrum)

    Returns:
        匹配的 root zip 文件 Path，未找到返回 None
    """
    model_lower = model.lower()

    for f in open_dir.glob("*.zip"):
        name_lower = f.name.lower()
        if not name_lower.startswith(model_lower):
            continue

        if platform == "qualcomm":
            # 高通：文件名含 _su_sparse 或以 sparse_root.zip 结尾
            if "_su_sparse" in name_lower or name_lower.endswith("sparse_root.zip"):
                logger.info("找到高通 root 包: %s", f.name)
                return f
        else:
            # MTK/展锐：以 root.zip 结尾，但不含 sparse（排除高通格式）
            if name_lower.endswith("root.zip") and "sparse" not in name_lower:
                logger.info("找到 MTK/展锐 root 包: %s", f.name)
                return f

    logger.info("未找到 root 包 (model=%s, platform=%s, dir=%s)", model, platform, open_dir)
    return None


def find_device_update_exe(work_dir: Path) -> Path | None:
    """在 work_dir 里找刷机器可执行文件；找不到返回 None。

    查找范围（按顺序，先命中先用）：
      1. ``work_dir`` 根下（早期物料是把 exe 直接丢在 work/ 里）
      2. ``work_dir/device_update/``（当前物料形态：exe 带 configs/ 与 tools/ 同级）
      3. ``work_dir`` 下其它一级子目录（按名字排序，保证多份时行为可复现）

    只认后缀 ``.exe`` 且文件名同时含 device 与 update（大小写不敏感），
    所以 ``device_update``（同目录下那个无后缀的 Linux 版）不会被误选。

    为什么要下探一级：物料实际是 ``work/device_update/device_update.exe`` —— 刷机器
    自带 configs/ 与 tools/，解压出来天然是一个目录。原先只 iterdir 根目录，
    于是"文件明明放了却报不存在"。**不做全量 rglob**：work/ 下有上百 GB 的 ROM，
    递归遍历既慢又可能撞上 ROM 包里同名的 exe。
    """
    if not work_dir.exists():
        return None

    def _pick(directory: Path) -> Path | None:
        try:
            candidates = sorted(directory.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return None
        for f in candidates:
            name = f.name.lower()
            if f.is_file() and f.suffix.lower() == ".exe" and "device" in name and "update" in name:
                return f
        return None

    hit = _pick(work_dir)
    if hit is not None:
        return hit

    preferred = work_dir / "device_update"
    if preferred.is_dir():
        hit = _pick(preferred)
        if hit is not None:
            return hit

    try:
        subdirs = sorted(
            (d for d in work_dir.iterdir() if d.is_dir() and d != preferred),
            key=lambda p: p.name.lower(),
        )
    except OSError:
        return None
    for d in subdirs:
        hit = _pick(d)
        if hit is not None:
            return hit
    return None


def _build_flash_cmd(
    exe_path: Path, rom_path: Path, serial: str, platform: str,
    root_path: Path | None = None,
) -> list[str]:
    """根据平台构造 DeviceUpdate 刷机命令。

    MTK/展锐：DeviceUpdate -s {serial} -p {rom_path} [-rp {root_path}] -stage Open
    高通：    DeviceUpdate -s {serial} [-rp {root_path}] -icp q -izp {rom_path}

    Args:
        exe_path: DeviceUpdate.exe 路径
        rom_path: ROM 文件本地路径（MTK 传 zip，高通也传 zip）
        serial: ADB 设备序列号
        platform: 芯片平台 (mtk | qualcomm | spreadtrum)
        root_path: root 小包本地路径（可选）

    Returns:
        命令参数列表
    """
    if platform == "qualcomm":
        # 高通：-icp q -izp {zip_path}，不用 -p
        cmd = [str(exe_path), "-s", serial]
        if root_path is not None:
            cmd.extend(["-rp", str(root_path)])
        cmd.extend(["-icp", "q", "-izp", str(rom_path)])
    else:
        # MTK / 展锐：-p {rom_path} -stage Open
        cmd = [str(exe_path), "-p", str(rom_path), "-s", serial]
        if root_path is not None:
            cmd.extend(["-rp", str(root_path)])
        cmd.extend(["-stage", "Open"])
    return cmd


async def run_device_update(
    work_dir: Path, rom_path: Path, serial: str, platform: str = "mtk",
    root_path: Path | None = None,
) -> int:
    """调用 DeviceUpdate.exe 执行刷机。

    构造命令：{work_dir}/DeviceUpdate.exe -p {rom_path} -s {serial} -stage Open [-rp {root_path}]
    使用 subprocess.run（同步）执行并捕获 stdout/stderr。
    统一超时 2400s（40 分钟），涵盖下载 + 解压 + 刷机全流程。
    高通平台如有 root 包，额外传入 -rp 参数。

    Preconditions:
      - work_dir / "DeviceUpdate.exe" 存在
      - rom_path 指向有效的 ROM zip 文件
      - serial 对应的设备 ADB 在线

    Postconditions:
      - 返回 DeviceUpdate.exe 的退出码
      - rc=0 表示刷机成功
      - rc≠0 表示刷机失败
      - 超时返回 -1

    Args:
        work_dir: 工作目录，DeviceUpdate.exe 所在路径
        rom_path: ROM zip 文件的本地路径
        serial: ADB 设备序列号
        platform: 芯片平台 (mtk | qualcomm | spreadtrum)，用于决定超时时间
        root_path: 高通 root 小包本地路径（可选），传入时加 -rp 参数

    Returns:
        DeviceUpdate.exe 的退出码，0 表示成功，非 0 表示失败，-1 表示超时
    """
    import subprocess as sp

    # 统一超时 2400s（40 分钟）：涵盖下载版本 + 解压 + 刷机全流程
    flash_timeout = 2400

    # 查找刷机器（含 work/device_update/ 这类一级子目录），与启动前检查用同一个函数，
    # 免得两处查找逻辑各自漂移：预检说"找到了"、真刷时却说"不存在"。
    exe_path = find_device_update_exe(work_dir)
    if exe_path is None:
        exe_path = work_dir / "device_update.exe"  # fallback (will fail with clear error)

    # ROM/root 路径转绝对：下面要把 cwd 切到 exe 所在目录，相对路径会失效。
    rom_path = rom_path.resolve() if not rom_path.is_absolute() else rom_path
    if root_path is not None and not root_path.is_absolute():
        root_path = root_path.resolve()

    cmd = _build_flash_cmd(exe_path, rom_path, serial, platform, root_path)
    logger.info(
        "调用 DeviceUpdate: serial=%s, rom=%s, platform=%s, timeout=%ds",
        serial, rom_path.name, platform, flash_timeout,
    )
    if root_path:
        logger.info("[%s] 使用 root 包: %s", serial, root_path.name)
    logger.info("DeviceUpdate 完整命令: %s", " ".join(cmd))

    t0 = time.time()
    try:
        result = sp.run(
            cmd,
            capture_output=True,
            text=False,  # 二进制模式，手动解码避免编码异常
            timeout=flash_timeout,
            # 从 exe 自己的目录起跑：刷机器同级带 configs/ 与 tools/，多半按相对路径找它们，
            # 在别处起跑会报"配置缺失"这类与刷机无关的错。ROM 路径上面已转绝对，不受影响。
            cwd=str(exe_path.parent),
        )
    except sp.TimeoutExpired:
        duration = time.time() - t0
        logger.error(
            "DeviceUpdate 超时 (%ds): serial=%s, 耗时=%.1fs",
            flash_timeout, serial, duration,
        )
        return -1
    except OSError as e:
        duration = time.time() - t0
        logger.error(
            "DeviceUpdate 执行失败: serial=%s, error=%s, 耗时=%.1fs",
            serial, e, duration,
        )
        return -1

    duration = time.time() - t0
    rc = result.returncode

    # 解码并逐行记录 stdout
    stdout_text = result.stdout.decode("gbk", errors="replace") if result.stdout else ""
    if stdout_text.strip():
        for line in stdout_text.splitlines():
            if line.strip():
                logger.info("[DeviceUpdate stdout] %s", line.rstrip())

    # 解码并逐行记录 stderr
    stderr_text = result.stderr.decode("gbk", errors="replace") if result.stderr else ""
    if stderr_text.strip():
        for line in stderr_text.splitlines():
            if line.strip():
                logger.warning("[DeviceUpdate stderr] %s", line.rstrip())

    # 记录退出码和耗时
    if rc == 0:
        logger.info(
            "DeviceUpdate 成功: serial=%s, rc=%d, 耗时=%.1fs", serial, rc, duration
        )
    else:
        logger.error(
            "DeviceUpdate 失败: serial=%s, rc=%d, 耗时=%.1fs", serial, rc, duration
        )
    return rc


async def flash_one(
    device: DeviceConfig,
    rom_source: RomSourceConfig,
    track: str,
    work_dir: Path,
    build_id: str | None = None,
    flash_root: bool = False,
    tos_version: str | None = None,
    force_flash: bool = False,
) -> FlashResult:
    """单台设备完整刷机流程。

    串联：mount_smb → adb_getprop → locate_brand → select_build_dir
    → find_rom_zip → 版本比对 → copy → DeviceUpdate → wait_for_device

    Preconditions:
      - device.serial 对应的设备 ADB 在线
      - rom_source.primary 或 rom_source.fallback 至少一个可达
      - work_dir 存在且可写
      - DeviceUpdate.exe 在 work_dir 下可用

    Postconditions:
      - 返回 FlashResult，status 为 success/skipped/failed
      - success: 设备已刷入新版本并重启完成
      - skipped: 设备当前版本与目标版本一致
      - failed: 刷机过程出错，message 包含错误信息

    Args:
        device: 设备配置
        rom_source: ROM 来源配置
        track: 版本轨道（如 "TEST"）
        work_dir: 工作目录
        build_id: 可选的构建 ID，用于精确匹配
        flash_root: 是否刷 root 版本（日版本 True 带 -rp，周版本 False 不带）

    Returns:
        FlashResult 刷机结果
    """
    t0 = time.time()
    serial = device.serial

    try:
        # Step 0: 确保 ADB server 正常 + 验证设备在线
        logger.info("[%s] Step 0: ADB 连接检查...", serial)
        if not await adb_ensure_server():
            return FlashResult(
                serial=serial,
                status="failed",
                message="ADB server 启动失败",
                rom_version=None,
                duration_seconds=time.time() - t0,
            )
        if not await verify_device_online(serial):
            return FlashResult(
                serial=serial,
                status="failed",
                message="设备离线，无法恢复",
                rom_version=None,
                duration_seconds=time.time() - t0,
            )

        # OEM 解锁状态检查（信息性，不阻断）
        await check_oem_unlock(serial)

        # Step 1/7: 挂载 SMB 网络盘
        logger.info("[%s] Step 1/7: 挂载 SMB 网络盘...", serial)
        # 高通平台使用独立的 ROM 路径（如有配置）
        if device.platform == "qualcomm" and rom_source.qualcomm_primary:
            primary_path = rom_source.qualcomm_primary
            logger.info("[%s] 高通平台使用 qualcomm_primary: %s", serial, primary_path)
        else:
            primary_path = rom_source.primary
        smb_base = await mount_smb(primary_path, rom_source.fallback)
        logger.info("[%s] SMB 挂载完成: %s", serial, smb_base)

        # Step 2/7: 查询设备机型 + 当前版本
        logger.info("[%s] Step 2/7: 查询设备机型和当前版本...", serial)
        model_raw = await adb_getprop(serial, "ro.product.model")
        model = strip_brand_prefix(model_raw)
        current_version = await adb_getprop(serial, "ro.build.display.id")
        logger.info("[%s] 设备机型: %s → %s", serial, model_raw, model)
        logger.info("[%s] 设备当前版本: %s", serial, current_version)

        # Step 3/7: 定位品牌目录
        logger.info("[%s] Step 3/7: 定位品牌目录...", serial)
        brand = locate_brand(smb_base, model, rom_source.brands)
        logger.info("[%s] 品牌: %s", serial, brand)

        # Step 4/7: 查找构建目录
        logger.info("[%s] Step 4/7: 查找构建目录...", serial)
        track_dir = Path(smb_base) / brand / model / track
        logger.info("[%s] 轨道目录: %s", serial, track_dir)

        if track == "TEST":
            # TEST 轨道：build_dir 直接在 track_dir 下，Open 在 build_dir 下
            build_dir = select_build_dir(track_dir, build_id, tos_version)
        else:
            # DEV 等轨道：track_dir/{project}/{branch}/{stage}/{build_dir}/Open
            # 需要深层扫描找到含 Open 子目录的 build_dir
            build_dir = select_dev_build_dir(track_dir, build_id, tos_version)

        logger.info("[%s] 构建目录: %s", serial, build_dir.name)

        # Step 5/7: 筛选 ROM 文件 + 版本比对
        logger.info("[%s] Step 5/7: 筛选 ROM 文件...", serial)
        rom_zip = find_rom_zip(build_dir / "Open", model)
        rom_size_mb = rom_zip.stat().st_size / 1024 / 1024
        rom_version = extract_version_from_filename(rom_zip.name)
        logger.info(
            "[%s] ROM 文件: %s (%.0f MB)", serial, rom_zip.name, rom_size_mb
        )
        logger.info("[%s] ROM 目标版本: %s", serial, rom_version)

        # Step 6/7: 版本比对
        logger.info("[%s] Step 6/7: 版本比对...", serial)
        logger.info(
            "[%s] 比对: 手机=%s vs ROM=%s",
            serial, current_version, rom_version,
        )
        if rom_version and rom_version in current_version and not force_flash:
            logger.info("[%s] ✓ 版本一致，跳过刷机", serial)
            return FlashResult(
                serial=serial,
                status="skipped",
                message="版本一致，跳过刷机",
                rom_version=rom_version,
                duration_seconds=time.time() - t0,
            )
        logger.info("[%s] ✗ 版本不一致，需要刷机", serial)

        # Step 7/7: 执行刷机
        logger.info("[%s] Step 7/7: 执行刷机...", serial)

        # 复制 ROM 到本地（每台设备独立子目录，避免并发解压互相覆盖）
        rom_local_dir = work_dir / "rom" / serial
        rom_local_dir.mkdir(parents=True, exist_ok=True)
        local_rom = rom_local_dir / rom_zip.name
        if local_rom.exists():
            local_size_mb = local_rom.stat().st_size / 1024 / 1024
            if abs(local_size_mb - rom_size_mb) < 1:
                # 大小接近，认为是同一个文件，跳过下载
                logger.info(
                    "[%s] ROM 已缓存，跳过下载: %s (%.0f MB)",
                    serial, local_rom.name, local_size_mb,
                )
            else:
                # 大小不一致，可能是旧版本残留，重新下载
                logger.warning(
                    "[%s] 本地 ROM 大小不一致 (本地%.0fMB vs 远程%.0fMB)，重新下载",
                    serial, local_size_mb, rom_size_mb,
                )
                local_rom.unlink()
                logger.info(
                    "[%s] 下载 ROM: %s → %s (%.0f MB)",
                    serial, rom_zip.name, local_rom, rom_size_mb,
                )
                shutil.copy2(str(rom_zip), str(local_rom))
                logger.info("[%s] ROM 下载完成", serial)
        else:
            logger.info(
                "[%s] 下载 ROM: %s → %s (%.0f MB)",
                serial, rom_zip.name, local_rom, rom_size_mb,
            )
            shutil.copy2(str(rom_zip), str(local_rom))
            logger.info("[%s] ROM 下载完成", serial)

        # 调用 DeviceUpdate.exe（传入 platform 以区分超时时间）
        # 日版本 flash_root=True 时查找并下载 root 小包，周版本不带 -rp
        local_root: Path | None = None
        if flash_root:
            root_zip = find_root_zip(build_dir / "Open", model, device.platform)
            if root_zip is not None:
                local_root = rom_local_dir / root_zip.name
                if not local_root.exists():
                    root_size_mb = root_zip.stat().st_size / 1024 / 1024
                    logger.info(
                        "[%s] 下载 root 包: %s (%.0f MB)",
                        serial, root_zip.name, root_size_mb,
                    )
                    shutil.copy2(str(root_zip), str(local_root))
                    logger.info("[%s] root 包下载完成", serial)
                else:
                    logger.info("[%s] root 包已缓存: %s", serial, local_root.name)
        else:
            logger.info("[%s] flash_root=False（周版本），跳过 root 包", serial)

        rc = await run_device_update(
            work_dir, local_rom, serial, device.platform, root_path=local_root
        )

        # 判断刷机结果
        if rc == 0:
            logger.info("[%s] 刷机成功，等待设备重启上线...", serial)
            await wait_for_device(serial, timeout=120)

            # 刷机后跳过 OOBE 进入 Launcher
            oobe_ok = await skip_oobe_to_launcher(serial, work_dir)
            if not oobe_ok:
                logger.warning("[%s] OOBE 跳过失败，设备可能停在开机向导", serial)

            return FlashResult(
                serial=serial,
                status="success",
                message="刷机成功" if oobe_ok else "刷机成功，但 OOBE 跳过失败",
                rom_version=rom_version,
                duration_seconds=time.time() - t0,
            )
        else:
            return FlashResult(
                serial=serial,
                status="failed",
                message=f"DeviceUpdate 返回 rc={rc}",
                rom_version=rom_version,
                duration_seconds=time.time() - t0,
            )

    except Exception as e:
        logger.error("flash_one 异常: serial=%s, error=%s", serial, e)
        return FlashResult(
            serial=serial,
            status="failed",
            message=str(e),
            rom_version=None,
            duration_seconds=time.time() - t0,
        )


# ============================================================
# 并行刷机入口 (Task 2.8)
# ============================================================


async def flash_all(
    devices: list[DeviceConfig],
    rom_source: RomSourceConfig,
    track: str,
    work_dir: Path,
    build_id: str | None = None,
    flash_root: bool = False,
    tos_version: str | None = None,
    force_flash: bool = False,
) -> list[FlashResult]:
    """并行刷机入口：所有设备同时执行 flash_one。

    使用 asyncio.gather 并发执行所有设备的刷机流程，
    每台设备独立运行，一台失败不影响其他设备。

    Preconditions:
      - devices 列表中每台设备的 serial 唯一
      - rom_source 配置合法（UNC 路径格式正确）
      - work_dir 存在且可写

    Postconditions:
      - 返回的 FlashResult 列表长度等于 devices 列表长度
      - 返回顺序与输入 devices 顺序一致
      - 每个结果的 status 为 success/skipped/failed 之一
      - work_dir/rom/{serial}/ 目录按需创建（每台设备独立子目录）

    Args:
        devices: 设备配置列表
        rom_source: ROM 来源配置
        track: 版本轨道（如 "TEST"）
        work_dir: 工作目录
        build_id: 可选的构建 ID，用于精确匹配

    Returns:
        FlashResult 列表，顺序与输入 devices 一致
    """
    # 确保 work_dir 存在（各设备的 rom/{serial}/ 子目录在 flash_one 中按需创建）
    work_dir.mkdir(parents=True, exist_ok=True)

    if not devices:
        logger.info("flash_all: 设备列表为空，无需刷机")
        return []

    logger.info(
        "flash_all: 开始并行刷机，设备数=%d, track=%s", len(devices), track
    )

    # 使用 asyncio.gather 并发执行所有设备的 flash_one
    # return_exceptions=True 确保单台异常不影响其他设备
    raw_results = await asyncio.gather(
        *(
            flash_one(device, rom_source, track, work_dir, build_id, flash_root, tos_version, force_flash)
            for device in devices
        ),
        return_exceptions=True,
    )

    # 处理结果：如果 gather 返回了 Exception（理论上不应发生，
    # 因为 flash_one 内部已 catch all），转换为 FlashResult(failed)
    results: list[FlashResult] = []
    for i, raw in enumerate(raw_results):
        if isinstance(raw, Exception):
            logger.error(
                "flash_all: 设备 %s 返回未捕获异常: %s",
                devices[i].serial,
                raw,
            )
            results.append(
                FlashResult(
                    serial=devices[i].serial,
                    status="failed",
                    message=f"未捕获异常: {raw}",
                    rom_version=None,
                    duration_seconds=0.0,
                )
            )
        else:
            results.append(raw)

    # 日志汇总
    success_count = sum(1 for r in results if r.status == "success")
    skipped_count = sum(1 for r in results if r.status == "skipped")
    failed_count = sum(1 for r in results if r.status == "failed")
    logger.info(
        "flash_all 完成: 总计=%d, 成功=%d, 跳过=%d, 失败=%d",
        len(results),
        success_count,
        skipped_count,
        failed_count,
    )

    return results
