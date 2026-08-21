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
from autoglm_test.runner import (
    TestRunner,
    noninteractive_confirmation,
    noninteractive_takeover,
)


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
        r = subprocess.run(
            ["adb", "version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        version = r.stdout.strip().split("\n")[0] if r.returncode == 0 else "unknown"
        print(f"✅ {version}")
    except Exception:
        print("❌ 执行失败")
        return False

    # 2. 检查设备连接
    print("2. 检查设备连接...", end=" ")
    try:
        r = subprocess.run(
            ["adb", "devices"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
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
        r = subprocess.run(
            adb_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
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


# .env 从 .env.example 复制后忘了填真实 KEY 的典型残留值。
# 这类值**非空**，只判 `if api_key:` 会当成已配置，于是每条断言都去撞 401 → 断言解析失败
# → 降级放行 → 整轮"跑完了"但一条都没真验到（退出码还是 0，最容易被当成通过）。
# 本地零成本识别，比等网络回 401 更早、提示也更准。
_PLACEHOLDER_KEY_MARKERS = (
    "your-api-key", "your_api_key", "yourapikey", "api-key-here",
    "placeholder", "changeme", "change-me", "todo", "xxx", "<", ">",
)


def looks_like_placeholder_key(api_key: str) -> bool:
    """判断 API Key 是否为 .env.example 里的占位符（真实智谱 KEY 为十六进制+`.`，不含这些标记）。"""
    text = str(api_key or "").strip().lower()
    if not text:
        return False
    return any(mark in text for mark in _PLACEHOLDER_KEY_MARKERS)


def resolve_api_key() -> str:
    """读取 AUTOGLM_API_KEY；占位符一律视为**未配置**并给出可执行的修复提示。"""
    api_key = os.environ.get("AUTOGLM_API_KEY", "").strip()
    if api_key and looks_like_placeholder_key(api_key):
        print(f"❌ AUTOGLM_API_KEY 还是 .env.example 里的占位符（{api_key[:4]}***），未换成真实 KEY")
        print("   后果：每条自然语言断言都会 401 → 降级放行 → 整轮冒烟一条都没真验到")
        print("   修复：在 autoglm-test-automation/.env 里把 AUTOGLM_API_KEY 换成真实 KEY")
        return ""
    return api_key


def _check_model_api(api_key: str, base_url: str, model_name: str) -> bool:
    """检查模型 API 连通性。返回是否可用（是否因此阻断由调用方决定）。"""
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


# 断言置信度门槛：低于此值视为"没判出来"，不作为业务结论。
# 与插件侧 failure_classifier.MIN_BUSINESS_CONFIDENCE 保持一致（降级放行固定写 0.0）。
MIN_BUSINESS_CONFIDENCE = 0.6


def count_unverified(result) -> tuple[int, int]:
    """统计「配了断言但没拿到有效判定」的步骤数与涉及用例数。

    两种都算没验到：
      1. ``assert_result is None`` —— 断言没被执行（如裁判 client 没建起来）；
      2. ``confidence < 0.6``     —— 断言解析失败降级放行（固定 0.0），模型并未真正判定。

    为什么必须单独统计：这类步骤**记 PASSED**，退出码也是 0，摘要看起来全绿，
    但一条都没真验到。插件侧有 failure_classifier 兜这个口径，本地 CLI 原先没有 ——
    于是"占位符 KEY 跑一整轮"看起来像跑通了。命令断言 confidence 固定 1.0，不会被计入。

    Returns:
        ``(未有效验证的步骤数, 涉及的用例数)``
    """
    steps = 0
    cases = 0
    for case_result in getattr(result, "case_results", []) or []:
        hit = 0
        for sr in getattr(case_result, "step_results", []) or []:
            if str(getattr(getattr(sr, "status", ""), "name", "")).upper() == "SKIPPED":
                continue
            assertion = str(getattr(getattr(sr, "step", None), "assertion", "") or "").strip()
            if not assertion:
                continue
            ar = getattr(sr, "assert_result", None)
            if ar is None:
                hit += 1
                continue
            try:
                confidence = float(getattr(ar, "confidence", 0.0) or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            if confidence < MIN_BUSINESS_CONFIDENCE:
                hit += 1
        if hit:
            steps += hit
            cases += 1
    return steps, cases


def _handle_run(args: argparse.Namespace) -> int:
    """处理 run 子命令。"""
    # 14.1: 从环境变量读取 API Key（占位符视为未配置）
    api_key = resolve_api_key()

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

    # phone_agent 是否可用，与「模型 API 能不能用」是两件独立的事，必须分开判。
    # 教训：原先环境检查（含模型 API 预检）整块写在 `try: from phone_agent ...` 里，
    # Open-AutoGLM 没装 → ImportError → **预检被连带跳过**。于是 .env 里是占位符 KEY 时
    # 启动阶段一声不响，跑到每条断言才 401 → 降级放行 → 整轮"跑完了"但一条都没真验到。
    phone_agent_mods: tuple | None = None
    try:
        from phone_agent.agent import AgentConfig, PhoneAgent  # type: ignore[import-not-found]
        from phone_agent.model import ModelConfig  # type: ignore[import-not-found]

        phone_agent_mods = (AgentConfig, PhoneAgent, ModelConfig)
    except ImportError:
        print("⚠️  Open-AutoGLM 未安装或 import 失败，PhoneAgent 不可用。")
        print("   影响：自然语言步骤无法执行；仅 @adb: 直通步骤 + @adb: 命令断言可跑。")
        # 路径以 setup.bat 为准（主库在本仓库根的 Open-AutoGLM）。
        # 旧提示写的是 ../../07-参考/Open-AutoGLM/ —— 那个目录已废弃只剩 README，
        # 照着装会失败；更隐蔽的是**旧 editable 安装指向那里**，目录搬走后
        # `import phone_agent` 就断了，而这里的 except ImportError 会把它静静吞掉。
        print("   安装方式: py -m pip install -e ..\\Open-AutoGLM   （或直接跑 setup.bat）")
        print("   若显示 phone-agent 已安装却仍报此条，多半是 editable 安装指向了旧路径，重装即可。")

    if phone_agent_mods is not None:
        if not _check_adb(args.device_id):
            print("-" * 50)
            print("❌ 环境检查未通过，请修复后重试")
            return 1

    # 模型 API 预检：**无条件执行**，不再依赖 phone_agent 是否安装。
    #   - phone_agent 在：预检不过就中断（沿用既有语义，没有模型自然语言步必败）；
    #   - phone_agent 缺：只告警不中断 —— 纯 @adb 步骤 + 命令断言的套件本就不需要模型，
    #     不该因为没配 KEY 就跑不了。
    api_ready = _check_model_api(api_key, base_url, model_name)
    if phone_agent_mods is not None and not api_ready:
        print("-" * 50)
        print("❌ 模型 API 检查未通过，请修复后重试")
        return 1
    if not api_ready:
        print("   ⚠️  模型不可用：自然语言断言会「降级放行」，不构成有效验证。")
        print("      判据是确定值的断言请改写成 @adb: 命令断言（不需要模型）。")
    print("-" * 50)

    if phone_agent_mods is not None:
        AgentConfig, PhoneAgent, ModelConfig = phone_agent_mods
        model_config = ModelConfig(
            base_url=base_url,
            model_name=model_name,
            api_key=api_key,
        )
        agent_config = AgentConfig(max_steps=100, verbose=True, device_id=args.device_id)
        config.model_config = model_config
        config.agent_config = agent_config
        # 非交互回调：自动化执行**绝不能**停下来等人按键。
        # phone_agent 的默认实现是 input() 阻塞（handler.py::_default_takeover /
        # _default_confirmation），无人值守跑会把设备挂住到天亮。
        # 实测：设备未登录 Infinix ID 时模型发 Take_over 动作，
        # 日志出现 "Press Enter after completing manual operation..." 并卡死。
        agent = PhoneAgent(
            model_config=model_config,
            agent_config=agent_config,
            confirmation_callback=noninteractive_confirmation,
            takeover_callback=noninteractive_takeover,
        )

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
    unverified_steps, unverified_cases = count_unverified(result)
    if unverified_steps:
        print(f"  未有效验证: {unverified_steps} 个步骤（{unverified_cases} 条用例）")
    print(f"  耗时: {result.duration:.1f}s")
    print(f"  报告: {args.output}/report.html")
    print(f"  数据: {args.output}/report.json")
    print("=" * 50)

    # 「跑完了但没验到」必须显式说出来。这类步骤记 PASSED、退出码也是 0，
    # 摘要看着全绿 —— 不告警就会被当成通过（线上踩过：裁判 429/401 全程降级放行）。
    # 退出码保持不变：按既有约定这属于平台问题，不拦门禁，但不能藏起来。
    if unverified_steps:
        print()
        print("⚠️  " + "-" * 46)
        print(f"⚠️  有 {unverified_steps} 个步骤配了断言但**未取得有效判定**")
        print("⚠️  （断言解析失败降级放行 / 断言未执行 / 步骤 ERROR 提前中断）。")
        print("⚠️  这些步骤不构成对功能的验证；其中被记为「通过」的最危险 ——")
        print("⚠️  摘要看着是绿的，实际一条都没验到，不能当作冒烟通过。")
        print("⚠️  常见原因: 裁判模型不可用（KEY 是占位符 / 401 / 429 / 连接失败）。")
        print("⚠️  排查: 看 report.html 里该步断言的 explanation；判据是确定值的断言")
        print("⚠️        改写成 @adb: 命令断言即可完全不依赖模型。")
        print("⚠️  " + "-" * 46)

    return 0 if result.failed == 0 and result.error == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
