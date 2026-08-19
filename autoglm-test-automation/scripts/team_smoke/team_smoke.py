"""team_smoke.py — 主编排入口

小组级日常冒烟 MVP 主编排脚本，串联"设备健康检查 → 刷机 → 冒烟执行 → 报告输出"。

本模块实现：
- 设备健康检查 check_device_health（Task 4.1）
- autoglm_test 调用封装 run_autoglm_test（Task 4.2）
- 主编排函数 run_smoke 与报告输出 print_summary（Task 4.3）
- CLI 入口 main（Task 4.5）
- --init 自动检测设备并生成/更新配置文件
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

# 兼容直接运行和模块运行两种方式
try:
    from .config import load_config
    from .models import DeviceConfig, FlashResult, SmokeConfig, SmokeResult, TestResult
    from .team_flash import find_device_update_exe, flash_all
except ImportError:
    # 直接运行时，将脚本所在目录加入 sys.path
    sys.path.insert(0, str(Path(__file__).parent))
    from config import load_config
    from models import DeviceConfig, FlashResult, SmokeConfig, SmokeResult, TestResult
    from team_flash import find_device_update_exe, flash_all

logger = logging.getLogger(__name__)


# ============================================================
# --init: 自动检测设备并生成/更新配置文件
# ============================================================


def _detect_platform(board_platform: str) -> str:
    """根据 ro.board.platform 属性值推断芯片平台。

    Args:
        board_platform: adb shell getprop ro.board.platform 的返回值

    Returns:
        平台标识: "mtk" | "qualcomm" | "spreadtrum" | "unknown"
    """
    val = board_platform.lower().strip()
    if not val:
        return "unknown"

    # MTK: 包含 "mt" (如 mt6789, mt6858, mt6983)
    if val.startswith("mt") or "mtk" in val:
        return "mtk"

    # Qualcomm Snapdragon 平台代号（按代际排列）
    qualcomm_keywords = (
        "msm", "qcom", "sdm",
        "sm",  # sm8650, sm7325 等
        # 主要芯片代号
        "lahaina", "taro", "kalama", "pineapple", "sun",  # 8 Gen 系列
        "waipio", "cape",  # 8 Gen 1
        "kona", "lito",    # 865/765
        "bengal", "atoll", "trinket",  # 中端
        "holi", "scuba", "monaco",
        "volcano",  # SM8635 / 7s Gen 3
        "parrot", "shima", "yupik", "khaje", "blair", "ravelin",
    )
    if any(kw in val for kw in qualcomm_keywords):
        return "qualcomm"

    # Spreadtrum (Unisoc) 平台代号
    spreadtrum_keywords = (
        "sp9",  # sp9863a, sp9853 等
        "ums",  # ums312, ums9230 等
        "ud710",
        "sharkl",  # sharkl3, sharkl5
        "roc",
        "qogirn", "qogirl",  # T618/T610 系列
        "tanggula",  # T7510
        "unisoc",
    )
    if any(kw in val for kw in spreadtrum_keywords):
        return "spreadtrum"

    return "unknown"


def _get_adb_devices() -> list[str]:
    """运行 adb devices，返回在线设备序列号列表。"""
    result = subprocess.run(
        ["adb", "devices"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    serials: list[str] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1].strip() == "device":
            serials.append(parts[0].strip())
    return serials


def _get_device_prop(serial: str, prop: str) -> str:
    """通过 adb 获取设备属性值。"""
    result = subprocess.run(
        ["adb", "-s", serial, "shell", "getprop", prop],
        capture_output=True,
        text=True,
        timeout=15,
    )
    return result.stdout.strip()


def init_config(config_path: Path) -> None:
    """自动检测连接的 ADB 设备并生成/更新 team_smoke.yaml 配置文件。

    流程：
    1. 运行 adb devices 获取在线设备列表
    2. 对每台设备查询 model 和 platform 属性
    3. 根据 platform 属性推断芯片平台
    4. 自动分配 role 名称
    5. 如果配置文件已存在，仅更新 devices 段；否则生成完整默认配置
    6. 写入 YAML 文件并打印摘要

    Args:
        config_path: 配置文件路径
    """
    print("=" * 60)
    print("  team_smoke --init: 自动检测设备")
    print("=" * 60)

    # Step 1: 获取在线设备
    try:
        serials = _get_adb_devices()
    except FileNotFoundError:
        print("\n❌ 错误: 未找到 adb 命令，请确认 ADB 已安装且在 PATH 中")
        sys.exit(1)
    except subprocess.TimeoutExpired:
        print("\n❌ 错误: adb devices 命令超时")
        sys.exit(1)

    if not serials:
        print("\n⚠️  未检测到任何在线设备。请确认：")
        print("   1. 手机已通过 USB 连接")
        print("   2. USB 调试已开启")
        print("   3. 已授权 ADB 调试")
        sys.exit(1)

    print(f"\n检测到 {len(serials)} 台在线设备，正在查询属性...\n")

    # Step 2-4: 查询属性并构建设备配置
    devices_data: list[dict] = []
    platform_counters: dict[str, int] = {}
    has_unknown = False

    for serial in serials:
        model = _get_device_prop(serial, "ro.product.model") or "unknown_model"
        board_platform = _get_device_prop(serial, "ro.board.platform") or ""
        platform = _detect_platform(board_platform)

        # 自动分配 role: {platform}_device_{index}
        platform_counters[platform] = platform_counters.get(platform, 0) + 1
        role = f"{platform}_device_{platform_counters[platform]}"

        device_entry = {
            "serial": serial,
            "platform": platform,
            "role": role,
            "case_filter": {"priority": ["P0", "P1"]},
        }
        devices_data.append(device_entry)

        # 打印检测结果
        platform_display = platform if platform != "unknown" else "unknown ⚠️"
        print(f"  📱 {serial}")
        print(f"     Model: {model}")
        print(f"     Board: {board_platform or '(empty)'}")
        print(f"     Platform: {platform_display}")
        print(f"     Role: {role}")
        print()

        if platform == "unknown":
            has_unknown = True

    # Step 5: 生成或更新配置文件
    if config_path.exists():
        # 已有配置：仅更新 devices 段，保留其他配置
        print(f"📄 配置文件已存在: {config_path}")
        print("   仅更新 devices 段，保留 rom_source / strategy 等配置\n")
        with open(config_path, "r", encoding="utf-8") as f:
            existing_config = yaml.safe_load(f) or {}
        existing_config["devices"] = devices_data
        config_data = existing_config
    else:
        # 新建完整默认配置
        print(f"📄 配置文件不存在，生成默认配置: {config_path}\n")
        config_data = {
            "team": "我的小组",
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
            "work_dir": "work",
            "suite_path": "smoke_cases/",
            "output_dir": "test_results",
            "devices": devices_data,
        }

    # Step 6: 写入 YAML
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with open(config_path, "w", encoding="utf-8") as f:
        yaml.dump(
            config_data,
            f,
            allow_unicode=True,
            default_flow_style=False,
            sort_keys=False,
        )

    # 打印摘要
    print("=" * 60)
    print(f"  ✅ 配置已写入: {config_path}")
    print(f"  设备总数: {len(devices_data)}")
    platforms_summary = {}
    for d in devices_data:
        p = d["platform"]
        platforms_summary[p] = platforms_summary.get(p, 0) + 1
    for p, count in platforms_summary.items():
        print(f"    - {p}: {count} 台")
    print("=" * 60)

    if has_unknown:
        print("\n⚠️  警告: 存在 platform='unknown' 的设备。")
        print("   请手动编辑配置文件，将 platform 修改为 mtk / qualcomm / spreadtrum")
        print(f"   编辑命令: notepad {config_path}")


# ============================================================
# Task 4.1: 设备健康检查
# ============================================================


async def check_device_health(devices: list[DeviceConfig]) -> list[DeviceConfig]:
    """检查设备在线状态，返回在线设备列表。

    运行 `adb devices` 并解析输出，筛选出状态为 "device" 的设备。
    仅保留 devices 列表中 serial 出现在 adb 在线列表中的设备。
    如果平台覆盖不完整（缺少 mtk/qualcomm/spreadtrum），输出 warning。

    Preconditions:
      - devices 非空
      - ADB 命令可执行

    Postconditions:
      - 返回的列表是 devices 的子集
      - 返回列表中每个设备的 serial 在 adb devices 输出中状态为 "device"
      - 如果平台覆盖不完整，记录 warning 日志

    Args:
        devices: 配置中声明的设备列表

    Returns:
        在线设备列表（DeviceConfig 子集）
    """
    logger.info("开始设备健康检查，配置设备数: %d", len(devices))

    # 运行 adb devices（带重试，应对 daemon 重启场景）
    # ADB daemon 版本不匹配时会 kill + restart，第一次调用可能返回空或报错
    max_retries = 3
    retry_interval = 3  # 秒
    online_serials: set[str] = set()

    for attempt in range(1, max_retries + 1):
        try:
            proc = await asyncio.create_subprocess_shell(
                "adb devices",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
        except asyncio.TimeoutError:
            logger.warning("adb devices 命令超时 (第 %d/%d 次)", attempt, max_retries)
            if attempt < max_retries:
                await asyncio.sleep(retry_interval)
                continue
            logger.error("adb devices 命令连续 %d 次超时，放弃", max_retries)
            return []
        except OSError as e:
            logger.error("adb devices 执行失败: %s", e)
            return []

        # 解析 adb devices 输出
        # 格式:
        #   List of devices attached
        #   SERIAL1\tdevice
        #   SERIAL2\toffline
        #   SERIAL3\tunauthorized
        output = stdout.decode("utf-8", errors="replace")
        stderr_text = stderr.decode("utf-8", errors="replace")
        online_serials.clear()

        for line in output.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices"):
                continue
            parts = line.split("\t")
            if len(parts) >= 2 and parts[1].strip() == "device":
                online_serials.add(parts[0].strip())

        # 判断是否需要重试：
        # 1. daemon 正在重启（stderr 含 "killing" / "daemon started" / "not running"）
        # 2. 返回设备列表为空（可能 daemon 还没就绪）
        daemon_restarting = any(
            kw in stderr_text.lower()
            for kw in ("killing", "daemon started", "not running", "cannot connect")
        )

        if online_serials:
            # 拿到设备了，成功
            if attempt > 1:
                logger.info("adb devices 第 %d 次重试成功，检测到 %d 台设备",
                            attempt, len(online_serials))
            break

        if daemon_restarting and attempt < max_retries:
            logger.info("ADB daemon 正在重启，%ds 后重试 (第 %d/%d 次)...",
                        retry_interval, attempt, max_retries)
            await asyncio.sleep(retry_interval)
            continue

        if not online_serials and attempt < max_retries:
            # 没有 daemon 重启迹象但也没设备，再试一次
            logger.info("adb devices 返回空，%ds 后重试 (第 %d/%d 次)...",
                        retry_interval, attempt, max_retries)
            await asyncio.sleep(retry_interval)
            continue

        # 最后一次仍然为空，跳出
        break

    logger.info("ADB 在线设备: %s", online_serials)

    # 筛选配置中在线的设备
    configured_serials = {d.serial for d in devices}
    online_devices = [d for d in devices if d.serial in online_serials]

    # 记录离线设备
    offline = [d for d in devices if d.serial not in online_serials]
    for d in offline:
        logger.warning("设备离线: serial=%s, platform=%s, role=%s", d.serial, d.platform, d.role)

    # 自动发现：ADB 在线但不在 YAML 配置中的设备，检测 platform 后临时加入
    unconfigured_serials = online_serials - configured_serials
    if unconfigured_serials:
        logger.info("发现 %d 台未配置设备，自动检测 platform...", len(unconfigured_serials))
        platform_counters: dict[str, int] = {}
        # 初始化计数器：避免 role 与已有配置冲突
        for d in devices:
            platform_counters[d.platform] = platform_counters.get(d.platform, 0) + 1

        for serial in sorted(unconfigured_serials):
            board_platform = _get_device_prop(serial, "ro.board.platform")
            platform = _detect_platform(board_platform)
            if platform == "unknown":
                logger.warning(
                    "未配置设备 %s 平台检测为 unknown (board=%s)，跳过",
                    serial, board_platform,
                )
                continue

            platform_counters[platform] = platform_counters.get(platform, 0) + 1
            role = f"{platform}_auto_{platform_counters[platform]}"
            auto_device = DeviceConfig(
                serial=serial,
                platform=platform,
                role=role,
                case_filter={"priority": ["P0", "P1"]},
            )
            online_devices.append(auto_device)
            logger.info(
                "自动加入设备: serial=%s, platform=%s, role=%s (board=%s)",
                serial, platform, role, board_platform,
            )

    # 校验平台覆盖
    if online_devices:
        platforms = {d.platform for d in online_devices}
        required_platforms = {"mtk", "qualcomm", "spreadtrum"}
        missing = required_platforms - platforms
        if missing:
            logger.warning("平台覆盖不完整，缺少: %s", missing)

    logger.info("健康检查完成: 在线 %d (配置 %d + 自动发现 %d) / 配置总计 %d",
                len(online_devices),
                len(online_devices) - len(unconfigured_serials & {d.serial for d in online_devices}),
                len([d for d in online_devices if d.serial in unconfigured_serials]),
                len(devices))
    return online_devices


# ============================================================
# Task 4.2: autoglm_test 调用封装
# ============================================================


async def run_autoglm_test(
    device_id: str,
    suite_path: str,
    priority: list[str],
    output_dir: Path,
) -> TestResult:
    """调用 autoglm_test 框架执行冒烟用例。

    构造命令：py -m autoglm_test run {suite_path} --device-id {device_id}
              --priority {",".join(priority)} --output {output_dir}
    异步执行并等待完成（超时 300s）。
    执行完成后尝试解析 output_dir/report.json 提取 passed/failed/error 计数。

    Preconditions:
      - device_id 对应的设备 ADB 在线且已完成刷机
      - suite_path 指向有效的 YAML 测试套件文件
      - AUTOGLM_API_KEY 环境变量已设置

    Postconditions:
      - 在 output_dir 下生成 report.json（如果执行成功）
      - 返回 TestResult 包含 passed/failed/error 计数
      - 进程超时或崩溃时返回 status="error"

    Args:
        device_id: ADB 设备序列号
        suite_path: 测试套件 YAML 文件路径
        priority: 用例优先级列表，如 ["P0", "P1"]
        output_dir: 测试结果输出目录

    Returns:
        TestResult 测试结果
    """
    # 确保输出目录存在
    output_dir.mkdir(parents=True, exist_ok=True)

    # 动态计算超时：解析 YAML 获取用例数，每用例预留 300s（多设备并行时 API 可能排队），最低 600s
    try:
        with open(suite_path, "r", encoding="utf-8") as _f:
            _suite_data = yaml.safe_load(_f)
        _case_count = len(_suite_data.get("cases", []))
    except Exception:
        _case_count = 10  # 解析失败时按 10 个用例兜底
    exec_timeout = max(600, _case_count * 300)

    # 构造命令
    priority_str = ",".join(priority)
    cmd = (
        f'py -m autoglm_test run "{suite_path}" '
        f"--device-id {device_id} "
        f"--priority {priority_str} "
        f"--record failed_only "
        f'--output "{output_dir}"'
    )
    logger.info("执行冒烟测试: device=%s, cmd=%s, timeout=%ds, cases=%d", device_id, cmd, exec_timeout, _case_count)

    # autoglm_test 包位于 autoglm-test-automation/ 根目录（scripts/team_smoke 的上两级）
    project_root = Path(__file__).resolve().parent.parent.parent
    # 设置 PYTHONIOENCODING 确保子进程 stderr 输出 UTF-8
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}

    try:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(project_root),
            env=env,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=exec_timeout)

        rc = proc.returncode if proc.returncode is not None else -1
        if rc != 0:
            # 优先 UTF-8（因为设置了 PYTHONIOENCODING），fallback GBK
            try:
                stderr_text = stderr.decode("utf-8").strip()
            except UnicodeDecodeError:
                stderr_text = stderr.decode("gbk", errors="replace").strip()
            logger.warning(
                "autoglm_test 返回非零退出码: device=%s, rc=%d, stderr=%s",
                device_id,
                rc,
                stderr_text[:2000],
            )

    except asyncio.TimeoutError:
        logger.error("autoglm_test 执行超时 (%ds): device=%s", exec_timeout, device_id)
        try:
            proc.kill()  # type: ignore[possibly-undefined]
            await proc.wait()  # 等待进程退出，避免 pipe transport 泄漏
        except (ProcessLookupError, OSError):
            pass
        # 超时后仍尝试读取 report.json（autoglm_test 可能已写入部分/全部结果）
        report_path = output_dir / "report.json"
        if report_path.exists():
            try:
                with open(report_path, "r", encoding="utf-8") as f:
                    report_data = json.load(f)
                passed = int(report_data.get("passed", 0))
                failed = int(report_data.get("failed", 0))
                error = int(report_data.get("error", 0))
                logger.info(
                    "超时但 report.json 存在: device=%s, passed=%d, failed=%d, error=%d",
                    device_id, passed, failed, error,
                )
                status = "error"  # 标记为 error（因为超时了）
                return TestResult(
                    device_id=device_id,
                    status=status,
                    passed=passed,
                    failed=failed,
                    error=error,
                    report_path=str(report_path),
                )
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                pass
        return TestResult(
            device_id=device_id,
            status="error",
            passed=0,
            failed=0,
            error=0,
            report_path=None,
        )
    except OSError as e:
        logger.error("autoglm_test 执行失败: device=%s, error=%s", device_id, e)
        return TestResult(
            device_id=device_id,
            status="error",
            passed=0,
            failed=0,
            error=0,
            report_path=None,
        )

    # 尝试解析 report.json
    report_path = output_dir / "report.json"
    if report_path.exists():
        try:
            with open(report_path, "r", encoding="utf-8") as f:
                report_data = json.load(f)

            passed = int(report_data.get("passed", 0))
            failed = int(report_data.get("failed", 0))
            error = int(report_data.get("error", 0))

            # 确定状态
            if error > 0:
                status = "error"
            elif failed > 0:
                status = "failed"
            else:
                status = "passed"

            logger.info(
                "测试结果: device=%s, passed=%d, failed=%d, error=%d",
                device_id,
                passed,
                failed,
                error,
            )
            return TestResult(
                device_id=device_id,
                status=status,
                passed=passed,
                failed=failed,
                error=error,
                report_path=str(report_path),
            )
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
            logger.warning(
                "report.json 解析失败: device=%s, error=%s", device_id, e
            )

    # report.json 不存在或解析失败，根据退出码判断
    status = "error" if rc != 0 else "passed"
    return TestResult(
        device_id=device_id,
        status=status,
        passed=0,
        failed=0,
        error=0,
        report_path=str(report_path) if report_path.exists() else None,
    )


# ============================================================
# Phase 3 前置：确保设备就绪（解锁 + 常亮 + ADB Keyboard）
# ============================================================


async def _prepare_device_for_smoke(serial: str, work_dir: Path) -> None:
    """冒烟执行前确保设备处于可操作状态。

    无论是刷机后还是跳过刷机，都需要：
    1. 禁用锁屏
    2. 屏幕常亮
    3. 唤醒 + 解锁 + 回桌面
    4. 安装 ADB Keyboard

    这些操作是幂等的，重复执行不会有副作用。
    """
    import subprocess as sp

    logger.info("[%s] 冒烟前设备准备：解锁 + 常亮...", serial)

    # 禁用锁屏 + 屏幕常亮
    _cmds = [
        ["adb", "-s", serial, "shell", "locksettings", "clear"],
        ["adb", "-s", serial, "shell", "settings", "put", "secure", "lockscreen.disabled", "1"],
        ["adb", "-s", serial, "shell", "settings", "put", "global", "stay_on_while_plugged_in", "7"],
        ["adb", "-s", serial, "shell", "settings", "put", "system", "screen_off_timeout", "1800000"],
        ["adb", "-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP"],
    ]
    for cmd in _cmds:
        try:
            sp.run(cmd, capture_output=True, timeout=10)
        except (sp.TimeoutExpired, OSError):
            pass

    await asyncio.sleep(1)

    # 滑动解锁 + HOME
    try:
        sp.run(
            ["adb", "-s", serial, "shell", "input", "swipe", "540", "2000", "540", "800", "300"],
            capture_output=True, timeout=10,
        )
    except (sp.TimeoutExpired, OSError):
        pass
    await asyncio.sleep(1)
    try:
        sp.run(
            ["adb", "-s", serial, "shell", "input", "keyevent", "KEYCODE_HOME"],
            capture_output=True, timeout=10,
        )
    except (sp.TimeoutExpired, OSError):
        pass

    # ADB Keyboard 安装（如果 APK 存在）
    from team_flash import _setup_adb_keyboard
    await _setup_adb_keyboard(serial, work_dir)

    logger.info("[%s] ✓ 设备准备完成", serial)


# ============================================================
# Task 4.3: 主编排函数 + 报告输出
# ============================================================


async def run_smoke(
    config: SmokeConfig, track: str, build_id: str | None = None, force_flash: bool = False
) -> SmokeResult:
    """主编排函数：刷机 → 冒烟 → 报告。

    Phase 1: check_device_health → online_devices（空则 abort）
    Phase 2: flash_all(online_devices, ...)
    Phase 3: 对 flash 状态为 success/skipped 的设备执行 run_autoglm_test
    Phase 4: 构建 SmokeResult，调用 print_summary

    Preconditions:
      - config 已从 YAML 正确解析
      - track in ("TEST", "DEV")
      - ADB 可用

    Postconditions:
      - 所有在线设备完成刷机尝试
      - 刷机成功/跳过的设备完成冒烟用例执行
      - 返回完整的 SmokeResult

    Args:
        config: 冒烟执行总配置
        track: 版本轨道（如 "TEST"）
        build_id: 可选的构建 ID，用于精确匹配

    Returns:
        SmokeResult 冒烟执行总结果

    Raises:
        RuntimeError: 无在线设备
    """
    start_time = datetime.now()
    logger.info("=" * 60)
    logger.info("开始冒烟执行: team=%s, track=%s, build_id=%s", config.team, track, build_id)
    logger.info("=" * 60)

    # Phase 1: 设备健康检查
    online_devices = await check_device_health(config.devices)
    if not online_devices:
        raise RuntimeError("无在线设备，终止冒烟执行")

    # Phase 2: 并行刷机
    logger.info("Phase 2: 开始并行刷机...")
    flash_results = await flash_all(
        devices=online_devices,
        rom_source=config.rom_source,
        track=track,
        work_dir=config.work_dir,
        build_id=build_id,
        flash_root=config.strategy.flash_root,
        tos_version=config.tos_version,
        force_flash=force_flash,
    )

    # Phase 3: 冒烟执行（仅对刷机成功/跳过的设备，多设备并行）
    logger.info("Phase 3: 开始冒烟测试...")
    flashable_serials = {
        r.serial for r in flash_results if r.status in ("success", "skipped")
    }
    test_results: list[TestResult] = []

    # 收集所有用例文件（suite_path 为目录时扫描所有 .yaml/.yml）
    suite_path = Path(config.suite_path)
    if suite_path.is_dir():
        suite_files = sorted(suite_path.glob("*.yaml")) + sorted(suite_path.glob("*.yml"))
    else:
        suite_files = [suite_path] if suite_path.exists() else []

    logger.info("冒烟用例文件: %d 个 — %s", len(suite_files), [f.name for f in suite_files])

    # 构建所有 (设备, suite) 的执行任务
    async def _run_device_suites(serial: str, priority: list[str]) -> list[TestResult]:
        """单设备执行所有 suite 文件（设备内串行，设备间并行）。"""
        # 冒烟前确保设备就绪：解锁 + 常亮 + ADB Keyboard
        await _prepare_device_for_smoke(serial, config.work_dir)

        results: list[TestResult] = []
        for suite_file in suite_files:
            output_dir = Path(config.output_dir) / serial / suite_file.stem
            result = await run_autoglm_test(
                device_id=serial,
                suite_path=str(suite_file),
                priority=priority,
                output_dir=output_dir,
            )
            results.append(result)
        return results

    tasks = []
    for fr in flash_results:
        if fr.serial not in flashable_serials:
            continue

        # 查找设备配置以获取 case_filter
        device_cfg = next(
            (d for d in online_devices if d.serial == fr.serial), None
        )
        if device_cfg is None:
            continue

        # 获取优先级列表
        priority = ["P0", "P1"]  # 默认
        if device_cfg.case_filter and "priority" in device_cfg.case_filter:
            priority = device_cfg.case_filter["priority"]

        tasks.append(_run_device_suites(fr.serial, priority))

    # 并行执行所有设备，互不阻塞
    if tasks:
        all_results = await asyncio.gather(*tasks, return_exceptions=True)
        for item in all_results:
            if isinstance(item, list):
                test_results.extend(item)
            elif isinstance(item, Exception):
                logger.error("设备冒烟执行异常: %s", item)

    # Phase 4: 汇总报告
    end_time = datetime.now()
    smoke_result = SmokeResult(
        flash_results=flash_results,
        test_results=test_results,
        start_time=start_time,
        end_time=end_time,
        track=track,
    )
    print_summary(smoke_result)

    # 写入 summary.json（批次级汇总）
    summary_path = Path(config.output_dir) / "summary.json"
    try:
        duration = (smoke_result.end_time - smoke_result.start_time).total_seconds()
        total_passed = sum(r.passed for r in smoke_result.test_results)
        total_failed = sum(r.failed for r in smoke_result.test_results)
        total_error = sum(r.error for r in smoke_result.test_results)
        total_cases = total_passed + total_failed + total_error

        # 构建中文报告文本（和终端输出一致）
        lines = []
        lines.append("=" * 60)
        lines.append("  冒烟执行报告")
        lines.append("=" * 60)
        lines.append(f"  轨道: {smoke_result.track}")
        lines.append(f"  时间: {smoke_result.start_time.strftime('%Y-%m-%d %H:%M:%S')} ~ "
                     f"{smoke_result.end_time.strftime('%H:%M:%S')}")
        lines.append(f"  总耗时: {duration:.0f}s ({duration / 60:.1f}min)")
        lines.append("")
        lines.append("  [刷机结果]")
        for fr in smoke_result.flash_results:
            if fr.status == "success":
                icon = "✅"
            elif fr.status == "skipped":
                icon = "⏭️"
            else:
                icon = "❌"
            version_info = f" ({fr.rom_version})" if fr.rom_version else ""
            lines.append(f"    {icon} {fr.serial}: {fr.message}{version_info}")
        flash_ok = sum(1 for r in smoke_result.flash_results if r.status in ("success", "skipped"))
        lines.append(f"  刷机: {flash_ok}/{len(smoke_result.flash_results)} 成功/跳过")
        lines.append("")
        lines.append("  [测试结果]")
        if smoke_result.test_results:
            for tr in smoke_result.test_results:
                if tr.status == "passed":
                    icon = "✅"
                elif tr.status == "failed":
                    icon = "❌"
                else:
                    icon = "⚠️"
                lines.append(f"    {icon} {tr.device_id}: 通过={tr.passed}, 失败={tr.failed}, 错误={tr.error}")
            pass_rate = smoke_result.test_pass_rate
            lines.append(f"  通过率: {pass_rate:.1%} ({total_passed}/{total_cases})")
        else:
            lines.append("    无测试结果")
        lines.append("=" * 60)
        report_text = "\n".join(lines)

        summary_data = {
            "轨道": smoke_result.track,
            "开始时间": smoke_result.start_time.strftime("%Y-%m-%d %H:%M:%S"),
            "结束时间": smoke_result.end_time.strftime("%Y-%m-%d %H:%M:%S"),
            "总耗时_秒": round(duration, 1),
            "通过率": f"{smoke_result.test_pass_rate:.1%}",
            "刷机": {
                "总计": len(smoke_result.flash_results),
                "成功": sum(1 for r in smoke_result.flash_results if r.status == "success"),
                "跳过": sum(1 for r in smoke_result.flash_results if r.status == "skipped"),
                "失败": sum(1 for r in smoke_result.flash_results if r.status == "failed"),
            },
            "测试": {
                "总用例数": total_cases,
                "通过": total_passed,
                "失败": total_failed,
                "错误": total_error,
            },
            "设备明细": [
                {
                    "序列号": tr.device_id,
                    "状态": tr.status,
                    "通过": tr.passed,
                    "失败": tr.failed,
                    "错误": tr.error,
                }
                for tr in smoke_result.test_results
            ],
            "报告文本": report_text,
        }
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        with open(summary_path, "w", encoding="utf-8") as f:
            json.dump(summary_data, f, ensure_ascii=False, indent=2)
        logger.info("汇总已写入: %s", summary_path)
    except Exception as exc:
        logger.warning("summary.json 写入失败: %s", exc)

    # 生成 summary.html（汇总报告 + 链接到各设备详细报告）
    try:
        _generate_summary_html(smoke_result, config, Path(config.output_dir))
    except Exception as exc:
        logger.warning("summary.html 生成失败: %s", exc)

    return smoke_result


def _generate_summary_html(result: SmokeResult, config: SmokeConfig | None, output_dir: Path) -> None:
    """生成汇总 HTML 报告，包含链接到各设备详细报告。"""
    duration = (result.end_time - result.start_time).total_seconds()
    total_passed = sum(r.passed for r in result.test_results)
    total_failed = sum(r.failed for r in result.test_results)
    total_error = sum(r.error for r in result.test_results)
    total_cases = total_passed + total_failed + total_error
    pass_rate = result.test_pass_rate

    # 刷机结果行
    flash_rows = ""
    for fr in result.flash_results:
        if fr.status == "success":
            badge = '<span class="badge success">✅ 成功</span>'
        elif fr.status == "skipped":
            badge = '<span class="badge skipped">⏭️ 跳过</span>'
        else:
            badge = '<span class="badge failed">❌ 失败</span>'
        version = fr.rom_version or "-"
        flash_rows += f"<tr><td>{fr.serial}</td><td>{badge}</td><td>{version}</td><td>{fr.duration_seconds:.0f}s</td></tr>\n"

    # 测试结果行（带链接到设备详细报告）
    test_rows = ""
    for tr in result.test_results:
        if tr.status == "passed":
            badge = '<span class="badge success">✅ 通过</span>'
        elif tr.status == "failed":
            badge = '<span class="badge failed">❌ 失败</span>'
        else:
            badge = '<span class="badge error">⚠️ 异常</span>'

        # 查找该设备的 report.html 文件（相对路径）
        device_dir = output_dir / tr.device_id
        report_links = []
        if device_dir.exists():
            for suite_dir in sorted(device_dir.iterdir()):
                report_html = suite_dir / "report.html"
                if report_html.exists():
                    rel_path = f"{tr.device_id}/{suite_dir.name}/report.html"
                    report_links.append(f'<a href="{rel_path}">{suite_dir.name}</a>')

        links_html = " | ".join(report_links) if report_links else "-"
        test_rows += (
            f"<tr><td>{tr.device_id}</td><td>{badge}</td>"
            f"<td>{tr.passed}</td><td>{tr.failed}</td><td>{tr.error}</td>"
            f"<td>{links_html}</td></tr>\n"
        )

    # 通过率颜色
    if pass_rate >= 0.8:
        rate_color = "#4caf50"
    elif pass_rate >= 0.5:
        rate_color = "#ff9800"
    else:
        rate_color = "#f44336"

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>冒烟执行报告 - {result.track} - {result.start_time.strftime('%Y-%m-%d %H:%M')}</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; padding: 20px; background: #f5f5f5; }}
.container {{ max-width: 1000px; margin: 0 auto; background: #fff; border-radius: 8px; box-shadow: 0 2px 8px rgba(0,0,0,0.1); padding: 30px; }}
h1 {{ color: #333; border-bottom: 2px solid #1976d2; padding-bottom: 10px; }}
.meta {{ color: #666; margin-bottom: 20px; }}
.stats {{ display: flex; gap: 20px; margin: 20px 0; flex-wrap: wrap; }}
.stat-card {{ background: #f8f9fa; border-radius: 8px; padding: 15px 20px; flex: 1; min-width: 150px; text-align: center; }}
.stat-card .value {{ font-size: 28px; font-weight: bold; }}
.stat-card .label {{ color: #666; font-size: 13px; margin-top: 4px; }}
table {{ width: 100%; border-collapse: collapse; margin: 15px 0; }}
th {{ background: #1976d2; color: #fff; padding: 10px 12px; text-align: left; }}
td {{ padding: 8px 12px; border-bottom: 1px solid #eee; }}
tr:hover {{ background: #f5f5f5; }}
.badge {{ padding: 3px 8px; border-radius: 4px; font-size: 12px; }}
.badge.success {{ background: #e8f5e9; color: #2e7d32; }}
.badge.skipped {{ background: #fff3e0; color: #e65100; }}
.badge.failed {{ background: #ffebee; color: #c62828; }}
.badge.error {{ background: #fff8e1; color: #f57f17; }}
a {{ color: #1976d2; text-decoration: none; }}
a:hover {{ text-decoration: underline; }}
.pass-rate {{ font-size: 36px; font-weight: bold; color: {rate_color}; }}
</style>
</head>
<body>
<div class="container">
<h1>🔥 冒烟执行报告</h1>
<div class="meta">
  <strong>轨道:</strong> {result.track} &nbsp;|&nbsp;
  <strong>时间:</strong> {result.start_time.strftime('%Y-%m-%d %H:%M:%S')} ~ {result.end_time.strftime('%H:%M:%S')} &nbsp;|&nbsp;
  <strong>耗时:</strong> {duration:.0f}s ({duration/60:.1f}min)
</div>

<div class="stats">
  <div class="stat-card"><div class="pass-rate">{pass_rate:.0%}</div><div class="label">通过率</div></div>
  <div class="stat-card"><div class="value">{total_cases}</div><div class="label">总用例数</div></div>
  <div class="stat-card"><div class="value" style="color:#4caf50">{total_passed}</div><div class="label">通过</div></div>
  <div class="stat-card"><div class="value" style="color:#f44336">{total_failed}</div><div class="label">失败</div></div>
  <div class="stat-card"><div class="value" style="color:#ff9800">{total_error}</div><div class="label">错误</div></div>
</div>

<h2>📱 刷机结果</h2>
<table>
<tr><th>设备序列号</th><th>状态</th><th>ROM 版本</th><th>耗时</th></tr>
{flash_rows}
</table>

<h2>🧪 测试结果</h2>
<table>
<tr><th>设备序列号</th><th>状态</th><th>通过</th><th>失败</th><th>错误</th><th>详细报告</th></tr>
{test_rows}
</table>

<p style="color:#999; font-size:12px; margin-top:30px; text-align:center;">
  Generated by team_smoke MVP | <a href="smoke.log">查看完整日志</a> | <a href="summary.json">JSON 数据</a>
</p>
</div>
</body>
</html>"""

    html_path = output_dir / "summary.html"
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html)
    logger.info("HTML 报告已生成: %s", html_path)


def print_summary(result: SmokeResult) -> None:
    """打印冒烟执行摘要报告。

    输出内容：
    - 刷机结果（每台设备 ✅/⏭️/❌ 图标）
    - 测试通过率
    - 总耗时

    Args:
        result: 冒烟执行总结果
    """
    duration = (result.end_time - result.start_time).total_seconds()

    print("\n" + "=" * 60)
    print("  冒烟执行报告")
    print("=" * 60)
    print(f"  轨道: {result.track}")
    print(f"  时间: {result.start_time.strftime('%Y-%m-%d %H:%M:%S')} ~ "
          f"{result.end_time.strftime('%H:%M:%S')}")
    print(f"  总耗时: {duration:.0f}s ({duration / 60:.1f}min)")

    # 刷机结果
    print("\n  [刷机结果]")
    for fr in result.flash_results:
        if fr.status == "success":
            icon = "✅"
        elif fr.status == "skipped":
            icon = "⏭️"
        else:
            icon = "❌"
        version_info = f" ({fr.rom_version})" if fr.rom_version else ""
        print(f"    {icon} {fr.serial}: {fr.message}{version_info}")

    flash_ok = sum(1 for r in result.flash_results if r.status in ("success", "skipped"))
    flash_total = len(result.flash_results)
    print(f"  刷机: {flash_ok}/{flash_total} 成功/跳过")

    # 测试结果
    print("\n  [测试结果]")
    if result.test_results:
        total_passed = sum(r.passed for r in result.test_results)
        total_failed = sum(r.failed for r in result.test_results)
        total_error = sum(r.error for r in result.test_results)
        total_cases = total_passed + total_failed + total_error

        for tr in result.test_results:
            if tr.status == "passed":
                icon = "✅"
            elif tr.status == "failed":
                icon = "❌"
            else:
                icon = "⚠️"
            print(f"    {icon} {tr.device_id}: passed={tr.passed}, failed={tr.failed}, error={tr.error}")

        pass_rate = result.test_pass_rate
        print(f"  通过率: {pass_rate:.1%} ({total_passed}/{total_cases})")
    else:
        print("    无测试结果")

    print("=" * 60 + "\n")


# ============================================================
# Task 4.5: CLI 入口
# ============================================================


def main() -> None:
    """CLI 入口函数。

    使用 argparse 解析命令行参数：
      --config: 配置文件路径（默认: 同目录下 team_smoke.yaml）
      --track: 版本轨道（默认: TEST）
      --build-id: 可选的构建 ID
      --exclude-serial: 排除的设备序列号（逗号分隔）
      --priority: 用例优先级覆盖（逗号分隔）

    加载配置后应用 --exclude-serial 过滤，然后调用 run_smoke。
    """
    # 配置日志
    from datetime import datetime as _dt

    log_format = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    log_datefmt = "%Y-%m-%d %H:%M:%S"

    logging.basicConfig(
        level=logging.INFO,
        format=log_format,
        datefmt=log_datefmt,
    )

    # 按批次归档：test_results/<run_id>/smoke.log
    results_dir = Path(__file__).parent / "test_results"
    run_id = _dt.now().strftime("%Y%m%d_%H%M%S")
    run_dir = results_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    file_handler = logging.FileHandler(
        run_dir / "smoke.log", encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter(log_format, datefmt=log_datefmt))
    logging.getLogger().addHandler(file_handler)
    logger.info("日志文件: %s", run_dir / "smoke.log")

    # 默认配置文件路径：与本脚本同目录下的 team_smoke.yaml
    default_config = Path(__file__).parent / "team_smoke.yaml"

    parser = argparse.ArgumentParser(
        description="小组级日常冒烟 MVP — 刷机 → 冒烟 → 报告",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--init",
        action="store_true",
        help="自动检测 ADB 设备并生成/更新配置文件（不执行冒烟流程）",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=default_config,
        help=f"配置文件路径 (默认: {default_config})",
    )
    parser.add_argument(
        "--track",
        type=str,
        default="TEST",
        help="版本轨道 (默认: TEST)",
    )
    parser.add_argument(
        "--build-id",
        type=str,
        default=None,
        help="指定构建 ID（精确匹配目录名中的子串）",
    )
    parser.add_argument(
        "--exclude-serial",
        type=str,
        default=None,
        help="排除的设备序列号，逗号分隔 (如: QC001,SPRD001)",
    )
    parser.add_argument(
        "--priority",
        type=str,
        default=None,
        help="用例优先级覆盖，逗号分隔 (如: P0,P1)",
    )
    parser.add_argument(
        "--force-flash",
        action="store_true",
        help="强制刷机，跳过版本比对（即使版本一致也刷）",
    )

    args = parser.parse_args()

    # --init: 自动检测设备并生成配置，然后退出
    if args.init:
        init_config(args.config)
        sys.exit(0)

    # 相对路径基准：脚本所在目录
    script_dir = Path(__file__).parent

    # 加载配置
    config = load_config(args.config)

    # 将相对路径转为绝对路径（基于脚本所在目录）
    if not config.work_dir.is_absolute():
        config.work_dir = script_dir / config.work_dir
    output_dir_path = Path(config.output_dir)
    if not output_dir_path.is_absolute():
        config.output_dir = str(script_dir / output_dir_path / run_id)
    else:
        config.output_dir = str(output_dir_path / run_id)
    suite_path = Path(config.suite_path)
    if not suite_path.is_absolute():
        config.suite_path = str(script_dir / suite_path)

    # 启动前检查
    errors: list[str] = []

    # 检查刷机器（大小写不敏感 + 支持下划线变体 + 下探一级子目录）。
    # 与 team_flash.run_device_update 共用 find_device_update_exe，避免两处逻辑漂移。
    device_update_exe = find_device_update_exe(config.work_dir)

    if device_update_exe is None:
        errors.append(
            f"未找到刷机器可执行文件（DeviceUpdate.exe / device_update.exe）\n"
            f"   已查找: {config.work_dir}\\ 及其一级子目录（含 {config.work_dir}\\device_update\\）\n"
            f"   请把刷机器放到 {config.work_dir}\\device_update\\ 下"
            f"（解压出来那个带 configs/ 与 tools/ 的目录整体放进去即可）"
        )
    else:
        logger.info("刷机器: %s", device_update_exe)

    # 检查冒烟用例
    suite_path = Path(config.suite_path)
    if suite_path.is_dir():
        yaml_files = list(suite_path.glob("*.yaml")) + list(suite_path.glob("*.yml"))
        if not yaml_files:
            errors.append(
                f"冒烟用例目录为空（无 .yaml 文件）: {suite_path}\n"
                f"   请将各模块用例 YAML 放到该目录下"
            )
    else:
        if not suite_path.exists():
            errors.append(
                f"冒烟用例路径不存在: {suite_path}\n"
                f"   请创建 smoke_cases/ 目录并放入用例 YAML 文件"
            )

    if errors:
        print("\n❌ 启动前检查失败:\n")
        for i, err in enumerate(errors, 1):
            print(f"  {i}. {err}\n")
        sys.exit(1)

    # 确保工作目录和输出目录存在
    config.work_dir.mkdir(parents=True, exist_ok=True)
    Path(config.output_dir).mkdir(parents=True, exist_ok=True)

    # 应用 --exclude-serial 过滤
    if args.exclude_serial:
        exclude_set = {s.strip() for s in args.exclude_serial.split(",")}
        original_count = len(config.devices)
        config.devices = [d for d in config.devices if d.serial not in exclude_set]
        excluded_count = original_count - len(config.devices)
        if excluded_count > 0:
            logger.info("已排除 %d 台设备: %s", excluded_count, exclude_set)

    # 应用 --priority 覆盖到所有设备的 case_filter
    if args.priority:
        priority_list = [p.strip() for p in args.priority.split(",")]
        for device in config.devices:
            if device.case_filter is None:
                device.case_filter = {}
            device.case_filter["priority"] = priority_list
        logger.info("优先级覆盖: %s", priority_list)

    # 覆盖 track
    track = args.track

    # 执行冒烟
    try:
        result = asyncio.run(run_smoke(config, track=track, build_id=args.build_id, force_flash=args.force_flash))
        # 写入 latest.txt 记录最新 run_id
        (results_dir / "latest.txt").write_text(run_id, encoding="utf-8")
        # 根据测试结果设置退出码
        if result.test_pass_rate < 1.0:
            sys.exit(1)
    except RuntimeError as e:
        logger.error("冒烟执行失败: %s", e)
        (results_dir / "latest.txt").write_text(run_id, encoding="utf-8")
        sys.exit(2)
    except KeyboardInterrupt:
        logger.info("用户中断执行")
        (results_dir / "latest.txt").write_text(run_id, encoding="utf-8")
        sys.exit(130)


if __name__ == "__main__":
    main()
