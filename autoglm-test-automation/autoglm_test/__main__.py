"""AutoGLM 测试系统命令行接口

用法:
    py -m autoglm_test run <suite_path> [options]
"""

from __future__ import annotations

import argparse
import os
import platform
import stat
import sys
from pathlib import Path

from dotenv import load_dotenv

from autoglm_test.models import Priority, RunnerConfig
from autoglm_test.runner import TestRunner


def _ensure_utf8_output() -> None:
    """确保标准输出/错误以 UTF-8 编码工作，避免 Windows 控制台乱码。

    Windows 控制台默认代码页常为 GBK(936)，而本程序输出包含中文与 emoji。
    若 stdout 仍以 GBK 编码，中文会变成 mojibake（如 "馃攳"）。
    此函数在程序启动时：
    1. 将 Windows 控制台代码页切换为 UTF-8(65001)。
    2. 重新配置 sys.stdout / sys.stderr 为 UTF-8，并对无法编码的字符做替换而非抛错。

    幂等且容错：任何步骤失败都不会影响主流程。
    """
    if platform.system() == "Windows":
        try:
            import ctypes

            # 65001 = UTF-8 代码页，对齐控制台输入/输出编码
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass

    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            # errors="replace" 保证个别不可编码字符不会中断整个测试运行
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _load_env() -> None:
    """按优先级加载 .env 文件（不覆盖已有环境变量）。

    查找顺序：
    1. 当前工作目录下的 .env
    2. 项目根目录（autoglm_test 包的上级目录）下的 .env
    """
    # 当前工作目录
    cwd_env = Path.cwd() / ".env"
    if cwd_env.is_file():
        load_dotenv(cwd_env, override=False)
        return

    # 项目根目录（autoglm_test 包的上级）
    project_root = Path(__file__).resolve().parent.parent
    root_env = project_root / ".env"
    if root_env.is_file():
        load_dotenv(root_env, override=False)
        return


def _build_parser() -> argparse.ArgumentParser:
    """构建命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="autoglm_test",
        description="AutoGLM 用例自动化测试系统",
    )
    subparsers = parser.add_subparsers(dest="command")

    # run 子命令
    run_parser = subparsers.add_parser("run", help="执行测试套件")
    run_parser.add_argument(
        "suite_path",
        help="YAML 测试套件文件路径",
    )
    run_parser.add_argument(
        "--device-id",
        default=None,
        help="ADB 设备 ID",
    )
    run_parser.add_argument(
        "--tags",
        default=None,
        help="按标签过滤用例（逗号分隔，如: 搜索,核心流程）",
    )
    run_parser.add_argument(
        "--priority",
        default=None,
        help="按优先级过滤用例（逗号分隔，如: P0,P1）",
    )
    run_parser.add_argument(
        "--stop-on-failure",
        action="store_true",
        default=False,
        help="首个用例失败后停止执行",
    )
    run_parser.add_argument(
        "--output",
        default="test_results",
        help="输出目录（默认: test_results）",
    )
    run_parser.add_argument(
        "--record",
        choices=["all", "failed_only", "none"],
        default="failed_only",
        help="录屏保留策略: all=全部保留, failed_only=仅失败保留（默认）, none=不录屏",
    )

    return parser


def _parse_tags(raw: str | None) -> list[str] | None:
    """解析逗号分隔的标签字符串。"""
    if raw is None:
        return None
    tags = [t.strip() for t in raw.split(",") if t.strip()]
    return tags if tags else None


def _parse_priority(raw: str | None) -> list[Priority] | None:
    """解析逗号分隔的优先级字符串，转换为 Priority 枚举列表。"""
    if raw is None:
        return None
    priorities: list[Priority] = []
    for token in raw.split(","):
        token = token.strip().upper()
        if not token:
            continue
        try:
            priorities.append(Priority(token))
        except ValueError:
            print(f"警告: 忽略无效优先级 '{token}'，有效值为 P0, P1, P2, P3")
    return priorities if priorities else None


def _set_output_permissions(output_dir: str) -> None:
    """设置输出目录权限为当前用户可读写（仅 Unix）。"""
    if platform.system() == "Windows":
        return
    try:
        os.chmod(output_dir, stat.S_IRWXU)
    except OSError as exc:
        print(f"警告: 无法设置输出目录权限: {exc}")


def main(argv: list[str] | None = None) -> int:
    """CLI 入口函数。

    Args:
        argv: 命令行参数列表，None 时使用 sys.argv[1:]。

    Returns:
        退出码，0 表示成功。
    """
    parser = _build_parser()
    args = parser.parse_args(argv)

    # 确保输出为 UTF-8，避免 Windows 控制台乱码（需在任何打印前调用）
    _ensure_utf8_output()

    # 加载 .env 文件（不覆盖已有环境变量）
    _load_env()

    if args.command is None:
        parser.print_help()
        return 1

    if args.command == "run":
        return _handle_run(args)

    return 0


def _check_adb(device_id: str | None = None) -> bool:
    """检查 ADB 环境和设备连接。"""
    import shutil
    import subprocess

    print("🔍 检查系统环境...")
    print("-" * 50)

    # 1. 检查 ADB 安装
    print("1. 检查 ADB 安装...", end=" ")
    if shutil.which("adb") is None:
        print("❌ 未安装")
        print("   请安装 Android Platform Tools 并添加到 PATH")
        return False
    try:
        r = subprocess.run(["adb", "version"], capture_output=True, text=True, timeout=10)
        version = r.stdout.strip().split("\n")[0] if r.returncode == 0 else "unknown"
        print(f"✅ {version}")
    except Exception:
        print("❌ 执行失败")
        return False

    # 2. 检查设备连接
    print("2. 检查设备连接...", end=" ")
    try:
        r = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=10)
        lines = [l for l in r.stdout.strip().split("\n")[1:] if l.strip() and "device" in l]
        if not lines:
            print("❌ 未检测到设备")
            print("   请通过 USB 连接 Android 设备并开启调试模式")
            return False
        device_info = lines[0].split("\t")[0]
        if device_id and device_id not in [l.split("\t")[0] for l in lines]:
            print(f"❌ 指定设备 {device_id} 未找到")
            return False
        print(f"✅ {device_info}" + (f" (指定: {device_id})" if device_id else " (自动检测)"))
    except Exception:
        print("❌ 检测失败")
        return False

    # 3. 检查 ADB Keyboard
    print("3. 检查 ADB Keyboard...", end=" ")
    try:
        adb_cmd = ["adb"]
        if device_id:
            adb_cmd.extend(["-s", device_id])
        adb_cmd.extend(["shell", "ime", "list", "-s"])
        r = subprocess.run(adb_cmd, capture_output=True, text=True, timeout=10)
        if "com.android.adbkeyboard/.AdbIME" in r.stdout:
            print("✅ 已安装")
        else:
            print("⚠️  未安装（文字输入可能受限）")
            print("   安装方式:")
            print("   1. 下载: https://github.com/senzhk/ADBKeyBoard/blob/master/ADBKeyboard.apk")
            print("   2. 安装: adb install ADBKeyboard.apk")
            print("   3. 在设置 > 系统 > 语言和输入法 > 虚拟键盘 中启用")
            # 不阻断，只是警告
    except Exception:
        print("⚠️  检测失败（跳过）")

    return True


def _check_model_api(api_key: str, base_url: str, model_name: str) -> bool:
    """检查模型 API 连通性。失败则阻断。"""
    print("4. 检查模型 API...", end=" ")
    if not api_key:
        print("❌ 未配置 API Key")
        print("   请设置环境变量 AUTOGLM_API_KEY 或在 .env 文件中配置")
        return False
    try:
        from openai import OpenAI
        client = OpenAI(api_key=api_key, base_url=base_url)
        client.models.list()
        print(f"✅ {model_name} @ {base_url}")
        return True
    except ImportError:
        print("❌ openai 库未安装")
        print("   安装方式: pip install openai")
        return False
    except Exception as exc:
        err_msg = str(exc)[:100]
        print(f"❌ 连接失败")
        print(f"   错误: {err_msg}")
        print(f"   请检查 API Key 和网络连接")
        return False


def _handle_run(args: argparse.Namespace) -> int:
    """处理 run 子命令。"""
    # 14.1: 从环境变量读取 API Key
    api_key = os.environ.get("AUTOGLM_API_KEY", "")

    # 解析过滤参数
    tags_filter = _parse_tags(args.tags)
    priority_filter = _parse_priority(args.priority)

    # 构建 RunnerConfig
    config = RunnerConfig(
        device_id=args.device_id,
        output_dir=args.output,
        stop_on_failure=args.stop_on_failure,
        tags_filter=tags_filter,
        priority_filter=priority_filter,
        record_retention=args.record,
    )

    # 创建 PhoneAgent（依赖 Open-AutoGLM，优雅处理导入失败）
    agent = None
    base_url = "https://open.bigmodel.cn/api/paas/v4"
    model_name = "autoglm-phone"

    try:
        from phone_agent.agent import AgentConfig, PhoneAgent  # type: ignore[import-not-found]
        from phone_agent.model import ModelConfig  # type: ignore[import-not-found]

        # 环境检查
        if not _check_adb(args.device_id):
            print("-" * 50)
            print("❌ 环境检查未通过，请修复后重试")
            return 1

        if not _check_model_api(api_key, base_url, model_name):
            print("-" * 50)
            print("❌ 模型 API 检查未通过，请修复后重试")
            return 1
        print("-" * 50)

        model_config = ModelConfig(
            base_url=base_url,
            model_name=model_name,
            api_key=api_key,
        )
        agent_config = AgentConfig(max_steps=100, verbose=True, device_id=args.device_id)
        config.model_config = model_config
        config.agent_config = agent_config
        agent = PhoneAgent(model_config=model_config, agent_config=agent_config)

    except ImportError:
        print("⚠️  Open-AutoGLM 未安装，PhoneAgent 不可用。仅可用于测试模式。")
        print("   安装方式: pip install -e ../../07-参考/Open-AutoGLM/")

    # 打印运行配置
    print()
    print("=" * 50)
    print("🚀 AutoGLM 用例自动化测试")
    print("=" * 50)
    print(f"  套件文件: {args.suite_path}")
    print(f"  输出目录: {args.output}")
    if args.device_id:
        print(f"  设备 ID:  {args.device_id}")
    if tags_filter:
        print(f"  标签过滤: {', '.join(tags_filter)}")
    if priority_filter:
        print(f"  优先级:   {', '.join(p.value for p in priority_filter)}")
    if args.stop_on_failure:
        print(f"  失败停止: 是")
    print(f"  模型:     {model_name}")
    print("=" * 50)
    print()

    # 创建 TestRunner 并执行
    # 断言裁判用【独立的视觉判定模型】（默认 glm-4.5v，env AUTOGLM_ASSERT_MODEL 可覆盖），
    # 而非执行用的 autoglm-phone —— 后者是动作 Agent，当裁判会跑题/复读/超时。
    # 裁判 client 限制 max_tokens，输出稳定 JSON。缺 api_key/openai 时退回 agent 模型（有校验胜于无）。
    assertion_checker = None
    if api_key:
        from autoglm_test.assertion import AssertionChecker, build_judge_client

        judge_client = build_judge_client(api_key=api_key, base_url=base_url)
        if judge_client is not None:
            assertion_checker = AssertionChecker(judge_client)
            print(f"  断言裁判: {judge_client.model}（独立视觉判定模型）")
    if assertion_checker is None and agent is not None and getattr(agent, "model_client", None) is not None:
        # 兜底：裁判 client 不可用时退回 agent 模型（不理想，但断言形同虚设更糟）。
        from autoglm_test.assertion import AssertionChecker

        assertion_checker = AssertionChecker(agent.model_client)
        print("  断言裁判: 退回 agent 模型（建议配置 AUTOGLM_ASSERT_MODEL 使用独立视觉模型）")
    runner = TestRunner(config=config, agent=agent, assertion_checker=assertion_checker)
    result = runner.run_suite(args.suite_path)

    # 14.2: 设置输出目录权限
    _set_output_permissions(args.output)

    # 打印摘要
    print()
    print("=" * 50)
    print("📊 执行结果")
    print("=" * 50)
    print(f"  套件: {result.suite.name}")
    print(f"  总计: {result.total}  通过: {result.passed}  "
          f"失败: {result.failed}  错误: {result.error}  跳过: {result.skipped}")
    print(f"  耗时: {result.duration:.1f}s")
    print(f"  报告: {args.output}/report.html")
    print(f"  数据: {args.output}/report.json")
    print("=" * 50)

    return 0 if result.failed == 0 and result.error == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
