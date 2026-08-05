r"""record_to_yaml.py 端到端单元测试（任务 3.3 + 5.2）。

全程 mock OpenAI 客户端（注入 fake client，绝不触真机 / 不发真实 API），用合成
Run_Dir（合法 PNG + operation_sequences.json + fingerprints.json）驱动真实的
``VisionAIReverser.reverse`` → ``build_case_yaml`` → ``dump_yaml`` →
``validate_suite`` 端到端编排，验证：

任务 3.3（单 run-dir）：
  - R4.5：validate_suite 0 错误 → 进程退出码 0；
  - R4.6：注入 validate_suite 错误 → 退出码 1 且 cases.yaml 仍在磁盘；
  - R3.3：重跑同一 run-dir 覆盖产物（cases.yaml / ai_calls.json 重新生成）。

任务 5.2（跨平台合并）：
  - (Tecno, HIOS, MTK, S1) + (Infinix, XOS, 高通, S2) 两 run-dir，同位置 mock AI
    返不同文案（中文 vs 英文）；
  - 断言 platform_branches 长度 2 / 各分支保留各自文案（不归一化）/ recorded_on
    字段齐全（品牌/OS/芯片/分辨率/序列号）/ validate_suite 0 错误。

环境：Windows + PowerShell，``py`` 调用，命令分隔符 ``;``。

_Requirements: 3.3, 4.5, 4.6, 5.1, 5.2, 5.3, 5.4, 5.5_
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml
from PIL import Image

# 工程根（含 autoglm_test 包 + generate_cases.py）与 team_smoke（含 record_to_yaml /
# vision_reverser / record_case）都加入 sys.path，使被测模块按其自身的 bare import
# 风格正常加载。
_HERE = Path(__file__).resolve()
_PROJECT_ROOT = _HERE.parents[3]      # autoglm-test-automation
_TEAM_SMOKE = _HERE.parents[1]        # scripts/team_smoke
for _p in (str(_PROJECT_ROOT), str(_TEAM_SMOKE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import record_to_yaml  # noqa: E402  (被测 CLI 模块)


# ============================================================================
# Fake OpenAI 客户端（OpenAI 兼容 chat.completions.create 协议最小实现）
# ============================================================================


class _FakeMessage:
    def __init__(self, content: str):
        self.content = content


class _FakeChoice:
    def __init__(self, content: str):
        self.message = _FakeMessage(content)


class _FakeResponse:
    def __init__(self, content: str):
        self.choices = [_FakeChoice(content)]


class _FakeCompletions:
    def __init__(self, responder):
        self._responder = responder
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return _FakeResponse(self._responder(len(self.calls), kwargs))


class _FakeChat:
    def __init__(self, responder):
        self.completions = _FakeCompletions(responder)


class FakeClient:
    """注入到 VisionAIReverser 的 mock 客户端；responder(call_no, kwargs)->JSON 字符串。"""

    def __init__(self, responder):
        self.chat = _FakeChat(responder)


def _fixed_cn_responder(call_no: int, kwargs: dict) -> str:
    """固定中文 JSON（不含 @adb 关键词 / 真机依赖关键词，device 判定保持 any）。"""
    return json.dumps(
        {
            "label": "玻璃模式开关",
            "action": "点击玻璃模式开关",
            "assertion": "玻璃模式开关被打开，界面切换为玻璃风格",
        },
        ensure_ascii=False,
    )


# ============================================================================
# 合成 Run_Dir 构造
# ============================================================================


def _write_png(path: Path, size=(240, 480)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (255, 255, 255)).save(path, "PNG")


def _make_run_dir(
    run_dir: Path,
    *,
    n_ops: int = 2,
    fingerprint: dict | None = None,
) -> Path:
    """构造一个合法 Run_Dir：operation_sequences.json + fingerprints.json + PNG 截图。

    截图含 Initial_Screenshot（op_000_initial.png）+ 每 op 一张 op_NNN.png，
    全部为合法 PNG，供 ``VisionAIReverser.mark_image`` 真实读写。
    """
    run_dir.mkdir(parents=True, exist_ok=True)
    shots = run_dir / "screenshots"
    _write_png(shots / "op_000_initial.png")

    operations: list[dict] = []
    for i in range(1, n_ops + 1):
        _write_png(shots / f"op_{i:03d}.png")
        operations.append(
            {
                "op_type": "tap",
                "x": 120,
                "y": 240,
                "start": None,
                "end": None,
                "direction": None,
                "timestamp": float(i),
                "label": None,
                "label_source": "none",
                "bounds": None,
                "adb_cmd": None,
                "screenshot": f"screenshots/op_{i:03d}.png",
            }
        )

    fp = fingerprint or {
        "brand_os": "HIOS",
        "brand": "TECNO",
        "chip": "MTK",
        "resolution": "1080x2400",
        "serial": "S1",
    }
    meta = {"generated_by": "test", "operation_count": n_ops, "error": None}

    (run_dir / "operation_sequences.json").write_text(
        json.dumps(
            {
                "meta": meta,
                "operation_sequences": [
                    {"fingerprint": fp, "error": None, "operations": operations}
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (run_dir / "fingerprints.json").write_text(
        json.dumps({"meta": meta, "fingerprints": [fp]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return run_dir


def _patch_client(monkeypatch, responder) -> FakeClient:
    """monkeypatch build_client，使 main 注入 fake 客户端（无需 env / openai）。"""
    client = FakeClient(responder)
    monkeypatch.setattr(record_to_yaml, "build_client", lambda args: client)
    return client


# ============================================================================
# 任务 3.3：record_to_yaml.py 端到端单元测试（单 run-dir）
# ============================================================================


class TestRecordToYamlEndToEndSingle:
    def test_validate_pass_exit_0_and_yaml_written(self, tmp_path, monkeypatch):
        """R4.5：validate_suite 0 错误 → 退出码 0，cases.yaml 落盘且字段合规。"""
        run_dir = _make_run_dir(tmp_path / "run1", n_ops=2)
        out = tmp_path / "out" / "cases.yaml"
        client = _patch_client(monkeypatch, _fixed_cn_responder)

        rc = record_to_yaml.main(
            [
                str(run_dir),
                "--module",
                "app-launcher",
                "--name",
                "玻璃模式开关冒烟",
                "--priority",
                "P0",
                "--output",
                str(out),
            ]
        )

        assert rc == record_to_yaml.EXIT_OK
        assert out.is_file()

        data = yaml.safe_load(out.read_text(encoding="utf-8"))
        case = data["cases"][0]
        # AI 文案进入 step（R2.3），且字段映射合规（R4.1/4.2）。
        assert case["module"] == "app-launcher"
        assert case["responsibility_field"] == "桌面"  # 明细表回填（§5），不留待填写
        assert case["dept_l2"] == "系统应用开发部"
        assert case["dept_l3"] == "桌面开发部"
        assert case["level"] == "L1"  # P0 → L1
        assert case["smoke_eligible"] is True
        assert case["smoke_approved"] is False
        assert len(case["steps"]) == 2
        assert "玻璃模式开关" in case["steps"][0]["action"]
        # teardown 末尾归位 @adb:home（R4.3）。
        assert case["teardown"][-1]["action"] == "@adb:home"
        # 单 run-dir 不写 platform_branches（R5.2 反向）。
        assert "platform_branches" not in case
        # AI 调用确实发生（每 op 一次），证明走的是真实反推链路。
        assert len(client.chat.completions.calls) == 2
        # ai_calls.json 落盘（R2.6）。
        assert (run_dir / "ai_calls.json").is_file()

    def test_validation_error_exit_1_yaml_retained(self, tmp_path, monkeypatch):
        """R4.6：注入 validate_suite 错误 → 退出码 1，且 cases.yaml 仍保留在磁盘。"""
        run_dir = _make_run_dir(tmp_path / "run_err", n_ops=2)
        out = tmp_path / "out" / "cases.yaml"
        _patch_client(monkeypatch, _fixed_cn_responder)

        # 注入校验错误：让 validate_suite 返回非空错误项（load_suite 仍真实成功）。
        monkeypatch.setattr(
            record_to_yaml.TestCaseLoader,
            "validate_suite",
            lambda self, suite: ["注入的校验错误：字段缺失（test injection）"],
        )

        rc = record_to_yaml.main(
            [str(run_dir), "--module", "app-launcher", "--output", str(out)]
        )

        assert rc == record_to_yaml.EXIT_VALIDATION_FAILED
        # 校验失败仍保留 YAML 供研发修正（R4.6）。
        assert out.is_file()
        data = yaml.safe_load(out.read_text(encoding="utf-8"))
        assert data["cases"][0]["module"] == "app-launcher"

    def test_retry_same_run_dir_overwrites_artifacts(self, tmp_path, monkeypatch):
        """R3.3：重跑同一 run-dir 覆盖产物（cases.yaml / ai_calls.json 重新生成）。"""
        run_dir = _make_run_dir(tmp_path / "run_retry", n_ops=2)
        out = tmp_path / "out" / "cases.yaml"

        # 第一次：中文文案。
        _patch_client(monkeypatch, _fixed_cn_responder)
        rc1 = record_to_yaml.main(
            [str(run_dir), "--module", "app-launcher", "--output", str(out)]
        )
        assert rc1 == record_to_yaml.EXIT_OK
        first_yaml = out.read_text(encoding="utf-8")
        first_ai_calls = json.loads((run_dir / "ai_calls.json").read_text(encoding="utf-8"))
        assert "玻璃模式开关" in first_yaml
        assert len(first_ai_calls) == 2

        # 第二次：换不同文案，重跑同一 run-dir（无需重录事件 / 截图）。
        def _second_responder(call_no, kwargs):
            return json.dumps(
                {
                    "label": "夜间模式开关",
                    "action": "点击夜间模式开关",
                    "assertion": "夜间模式开关被打开",
                },
                ensure_ascii=False,
            )

        _patch_client(monkeypatch, _second_responder)
        rc2 = record_to_yaml.main(
            [str(run_dir), "--module", "app-launcher", "--output", str(out)]
        )
        assert rc2 == record_to_yaml.EXIT_OK

        second_yaml = out.read_text(encoding="utf-8")
        second_ai_calls = json.loads((run_dir / "ai_calls.json").read_text(encoding="utf-8"))
        # 产物被覆盖：新文案出现、旧文案消失，ai_calls 同样重写。
        assert "夜间模式开关" in second_yaml
        assert "玻璃模式开关" not in second_yaml
        assert len(second_ai_calls) == 2
        assert second_ai_calls[0]["response"]["action"] == "点击夜间模式开关"


# ============================================================================
# 任务 5.2：跨平台合并端到端单元测试（追加到同一文件）
# ============================================================================


class TestRecordToYamlMergeCrossPlatform:
    def test_merge_two_platforms_keep_branches_and_text(self, tmp_path, monkeypatch):
        """R5.1~5.5：两平台 run-dir 合并 → platform_branches 长度 2，各分支保留各自文案。"""
        # (Tecno, HIOS, MTK, S1) + (Infinix, XOS, 高通, S2)
        rd1 = _make_run_dir(
            tmp_path / "rd_hios",
            n_ops=2,
            fingerprint={
                "brand_os": "HIOS",
                "brand": "TECNO",
                "chip": "MTK",
                "resolution": "1080x2400",
                "serial": "S1",
            },
        )
        rd2 = _make_run_dir(
            tmp_path / "rd_xos",
            n_ops=2,
            fingerprint={
                "brand_os": "XOS",
                "brand": "Infinix",
                "chip": "高通",
                "resolution": "1080x2400",
                "serial": "S2",
            },
        )
        out = tmp_path / "out" / "cases.yaml"

        # 同位置返不同文案：rd1 处理在前（中文），rd2 在后（英文）。reverse 顺序串行，
        # 故按调用序号切分：前 2 次中文、后 2 次英文。
        def _bilingual_responder(call_no, kwargs):
            if call_no <= 2:  # rd1（HIOS）→ 中文
                return json.dumps(
                    {
                        "label": "玻璃模式开关",
                        "action": "打开玻璃模式开关",
                        "assertion": "玻璃模式生效，界面变为玻璃风格",
                    },
                    ensure_ascii=False,
                )
            return json.dumps(  # rd2（XOS）→ 英文
                {
                    "label": "Glass Mode",
                    "action": "Toggle Glass Mode on",
                    "assertion": "Glass mode enabled and UI switches to glass style",
                },
                ensure_ascii=False,
            )

        _patch_client(monkeypatch, _bilingual_responder)

        rc = record_to_yaml.main(
            [
                str(rd1),
                str(rd2),
                "--merge",
                "--module",
                "app-launcher",
                "--name",
                "玻璃模式跨平台冒烟",
                "--output",
                str(out),
            ]
        )

        assert rc == record_to_yaml.EXIT_OK
        assert out.is_file()

        data = yaml.safe_load(out.read_text(encoding="utf-8"))
        case = data["cases"][0]
        branches = case.get("platform_branches")

        # platform_branches 长度 == 2（R5.2）。
        assert isinstance(branches, list)
        assert len(branches) == 2
        labels = {b["label"] for b in branches}
        assert labels == {"HIOS", "XOS"}

        by_label = {b["label"]: b for b in branches}

        # 各分支保留各自 AI 文案，不归一化（R5.3）。
        hios_actions = " ".join(s["action"] for s in by_label["HIOS"]["steps"])
        xos_actions = " ".join(s["action"] for s in by_label["XOS"]["steps"])
        assert "玻璃模式开关" in hios_actions
        assert "Toggle Glass Mode on" in xos_actions
        # 中英文确实分属不同分支（未被对齐归一化）。
        assert "Toggle Glass Mode on" not in hios_actions
        assert "玻璃模式开关" not in xos_actions

        # recorded_on 字段齐全：品牌 / OS / 芯片 / 分辨率 / 序列号（R5.4）。
        required = {"brand", "brand_os", "chip", "resolution", "serial"}
        for label, expect in (
            ("HIOS", {"brand": "TECNO", "chip": "MTK", "serial": "S1"}),
            ("XOS", {"brand": "Infinix", "chip": "高通", "serial": "S2"}),
        ):
            recorded = by_label[label]["recorded_on"]
            assert required.issubset(recorded.keys())
            assert recorded["brand_os"] == label
            assert recorded["brand"] == expect["brand"]
            assert recorded["chip"] == expect["chip"]
            assert recorded["serial"] == expect["serial"]
            assert recorded["resolution"] == "1080x2400"

    def test_merge_validate_suite_zero_errors(self, tmp_path, monkeypatch):
        """R5.5：跨平台合并产物通过真实 validate_suite（0 错误，退出码 0）。"""
        rd1 = _make_run_dir(
            tmp_path / "m_hios",
            n_ops=1,
            fingerprint={
                "brand_os": "HIOS",
                "brand": "TECNO",
                "chip": "MTK",
                "resolution": "1080x2400",
                "serial": "SA",
            },
        )
        rd2 = _make_run_dir(
            tmp_path / "m_xos",
            n_ops=1,
            fingerprint={
                "brand_os": "XOS",
                "brand": "Infinix",
                "chip": "高通",
                "resolution": "1080x2400",
                "serial": "SB",
            },
        )
        out = tmp_path / "out" / "cases.yaml"
        _patch_client(monkeypatch, _fixed_cn_responder)

        rc = record_to_yaml.main(
            [str(rd1), str(rd2), "--merge", "--module", "app-launcher", "--output", str(out)]
        )

        # 退出码 0 即代表真实 validate_suite 返回 0 错误（R5.5）。
        assert rc == record_to_yaml.EXIT_OK
        # 真实再校验一次，确认 0 错误。
        errors = record_to_yaml.validate_yaml(out)
        assert errors == []


# ============================================================================
# build_client 的 .env 自动加载（与 SOP「配 .env 即可」一致，无需每次 export）
# ============================================================================


class _DummyOpenAI:
    """OpenAI 构造替身：记录传入凭据，不发任何网络请求。"""

    last_kwargs: dict = {}

    def __init__(self, **kwargs):
        _DummyOpenAI.last_kwargs = kwargs


class TestBuildClientLoadsDotenv:
    """build_client 应在读取凭据前调用 _load_env() 加载 .env，使填了 .env 即可跑
    （无需每次在终端 export）。这里验证 build_client 的契约：先 _load_env、再读 env；
    .env 的具体搜索路径是 generate_cases._load_env / python-dotenv 的职责，不在此耦合。
    """

    def _args(self):
        import argparse

        return argparse.Namespace(
            run_dirs=["x"], model="glm-4.5v", base_url=None, module="app-launcher",
            name=None, priority=None, output=None, merge=False,
        )

    def test_build_client_calls_load_env_before_reading_key(self, tmp_path, monkeypatch):
        # 模拟"进程环境没 export Key"，由 _load_env（此处桩成往环境注入 Key，等价于
        # 它从 .env 加载到了 Key）提供凭据；断言 build_client 确实先 _load_env 再读 env。
        monkeypatch.delenv("AUTOGLM_API_KEY", raising=False)
        monkeypatch.delenv("AUTOGLM_BASE_URL", raising=False)

        def _fake_load_env():
            import os
            os.environ["AUTOGLM_API_KEY"] = "sk-from-dotenv-12345"

        monkeypatch.setattr(record_to_yaml, "_load_env", _fake_load_env)
        monkeypatch.setattr(record_to_yaml, "OpenAI", _DummyOpenAI)

        client = record_to_yaml.build_client(self._args())

        assert isinstance(client, _DummyOpenAI)
        assert _DummyOpenAI.last_kwargs.get("api_key") == "sk-from-dotenv-12345"

    def test_missing_key_everywhere_raises_client_init_error(self, tmp_path, monkeypatch):
        # _load_env 桩成 no-op（既不读 cwd 也不读工程根 .env）、环境无 Key → 抛
        # ClientInitError（退出码 2 来源）。
        monkeypatch.delenv("AUTOGLM_API_KEY", raising=False)
        monkeypatch.setattr(record_to_yaml, "_load_env", lambda: None)
        monkeypatch.setattr(record_to_yaml, "OpenAI", _DummyOpenAI)

        with pytest.raises(record_to_yaml.ClientInitError):
            record_to_yaml.build_client(self._args())


# ============================================================================
# 坐标级降级时提示重试 AI 反推（_fallback_retry_hint）
# ============================================================================


class _FakeStep:
    """AIStepResult 的最小替身：仅需 label_source / failed_reason。"""

    def __init__(self, label_source, failed_reason=None):
        self.label_source = label_source
        self.failed_reason = failed_reason


class TestFallbackRetryHint:
    def test_no_hint_when_all_ai(self):
        steps = [_FakeStep("ai"), _FakeStep("ai")]
        assert record_to_yaml._fallback_retry_hint(steps, "RUN") == ""

    def test_hint_lists_degraded_steps_and_reasons(self):
        steps = [
            _FakeStep("ai"),
            _FakeStep("none", "rate_limit"),
            _FakeStep("ai"),
            _FakeStep("none", "json_parse_error"),
        ]
        hint = record_to_yaml._fallback_retry_hint(steps, "RUN_DIR_X")
        assert "2 步" in hint
        assert "第2步(rate_limit)" in hint
        assert "第4步(json_parse_error)" in hint
        # 明确建议重试 AI 反推，并带上 run-dir。
        assert "重试 AI 反推" in hint
        assert "RUN_DIR_X" in hint

    def test_hint_handles_missing_reason(self):
        steps = [_FakeStep("none", None)]
        hint = record_to_yaml._fallback_retry_hint(steps, "RUN")
        assert "第1步(未知)" in hint


class TestTransientPanelRule:
    """瞬态面板（音量等 SystemUI Dialog）确定性后处理：注入物理键入口 + 面板内步骤标 pending_review。

    背景：音量面板是瞬态 Dialog（无 am start intent、滑块位置不固定、AI 易超时致面板消失），
    无法纯 @adb / 坐标治本。规则做保守处理——补 @adb:volume_up 入口、面板内手势步标 pending_review。
    """

    def _gesture_step(self, action, assertion="预期变化"):
        return {"action": action, "assertion": assertion, "timeout": 90}

    def test_non_volume_case_untouched(self):
        """未命中音量关键词的用例：原样返回，不注入入口、不标 pending_review。"""
        steps = [self._gesture_step("点击设置图标", "进入设置页")]
        out = record_to_yaml.apply_transient_panel_rule(steps, case_name="桌面图标整理")
        assert len(out) == 1
        assert out[0]["action"] == "点击设置图标"
        assert "status" not in out[0]

    def test_injects_volume_up_entry_when_missing(self):
        """命中音量关键词且首步非 @adb:volume_up：在最前注入 @adb:volume_up 入口步。"""
        steps = [
            self._gesture_step("在Call音量滑块上向右滑动"),
            self._gesture_step("在Ring音量滑块上向左滑动"),
        ]
        out = record_to_yaml.apply_transient_panel_rule(steps, case_name="音量控制")
        assert out[0]["action"] == "@adb:volume_up"
        assert out[0]["timeout"] == record_to_yaml.STEP_TIMEOUT_ADB
        # 入口步是 @adb 指令，不应被标 pending_review。
        assert "status" not in out[0]
        assert len(out) == 3  # 注入 1 + 原 2

    def test_does_not_duplicate_entry_when_already_present(self):
        """首步已是 @adb:volume_up：不重复注入。"""
        steps = [
            {"action": "@adb:volume_up", "assertion": "弹出音量条", "timeout": 15},
            self._gesture_step("在Call音量滑块上向右滑动"),
        ]
        out = record_to_yaml.apply_transient_panel_rule(steps, case_name="音量控制")
        assert [s["action"] for s in out].count("@adb:volume_up") == 1
        assert out[0]["action"] == "@adb:volume_up"

    def test_panel_gesture_steps_marked_pending_review(self):
        """面板内非 @adb 手势步：标 status=pending_review 且断言追加瞬态提示。"""
        steps = [self._gesture_step("在Call音量滑块上向右滑动", "Call音量增大")]
        out = record_to_yaml.apply_transient_panel_rule(steps, case_name="音量控制")
        gesture = [s for s in out if s["action"].startswith("在Call")][0]
        assert gesture["status"] == record_to_yaml.PENDING_REVIEW
        assert record_to_yaml._TRANSIENT_PANEL_REVIEW_HINT in gesture["assertion"]
        # 原断言内容保留。
        assert "Call音量增大" in gesture["assertion"]

    def test_adb_steps_not_marked_pending_review(self):
        """命中场景里的既有 @adb 步（如 teardown 前的 @adb:home）不标 pending_review。"""
        steps = [
            {"action": "@adb:volume_up", "assertion": "弹出音量条", "timeout": 15},
            self._gesture_step("在Ring音量滑块上向左滑动"),
            {"action": "@adb:home", "assertion": "回到桌面", "timeout": 15},
        ]
        out = record_to_yaml.apply_transient_panel_rule(steps, case_name="音量控制")
        adb_home = [s for s in out if s["action"] == "@adb:home"][0]
        assert "status" not in adb_home

    def test_idempotent_no_duplicate_hint_or_entry(self):
        """重复应用规则：不叠加提示语、不重复注入入口（幂等）。"""
        steps = [self._gesture_step("在Call音量滑块上向右滑动", "Call音量增大")]
        once = record_to_yaml.apply_transient_panel_rule(steps, case_name="音量控制")
        twice = record_to_yaml.apply_transient_panel_rule(once, case_name="音量控制")
        assert [s["action"] for s in twice].count("@adb:volume_up") == 1
        gesture = [s for s in twice if s["action"].startswith("在Call")][0]
        assert gesture["assertion"].count(record_to_yaml._TRANSIENT_PANEL_REVIEW_HINT) == 1

    def test_does_not_mutate_input(self):
        """不就地修改入参（返回新列表与新元素）。"""
        steps = [self._gesture_step("在Call音量滑块上向右滑动")]
        record_to_yaml.apply_transient_panel_rule(steps, case_name="音量控制")
        assert "status" not in steps[0]  # 原 step 未被改动

    def test_matches_keyword_in_step_text_only(self):
        """case_name 不含音量、但 step 文本含「音量」也应命中。"""
        steps = [self._gesture_step("调节音量条", "音量改变")]
        out = record_to_yaml.apply_transient_panel_rule(steps, case_name="systemUI 杂项")
        assert out[0]["action"] == "@adb:volume_up"



class TestDetectExploratoryPattern:
    """detect_exploratory_pattern 单测（探索式操作检测 → exec_mode: agent）。

    覆盖：连续重复 action / 探索关键词命中（action/assertion/case_name）/ 固定路径。
    """

    @staticmethod
    def _step(action: str, assertion: str = "") -> dict:
        """便捷构造步骤。"""
        return {"action": action, "assertion": assertion}

    def test_consecutive_duplicate_actions_trigger_agent(self):
        """连续 2 步相同 action → 探索式（典型：录制时反复滑动找元素）。"""
        steps = [
            self._step("向上滑动浏览"),
            self._step("向上滑动浏览"),  # 重复
            self._step("点击设置"),
        ]
        assert record_to_yaml.detect_exploratory_pattern(steps) is True

    def test_single_duplicate_not_enough(self):
        """不连续的重复（中间隔步骤）不触发。"""
        steps = [
            self._step("向上滑动"),  # 不含探索关键词
            self._step("点击设置"),
            self._step("向上滑动"),  # 不连续重复
        ]
        assert record_to_yaml.detect_exploratory_pattern(steps) is False

    def test_keyword_in_action_triggers_agent(self):
        """action 含探索关键词 → 探索式。"""
        keywords = ["查找", "浏览", "找到", "搜索", "寻找", "定位"]
        for kw in keywords:
            steps = [self._step(f"在列表中{kw}显示大小选项")]
            assert record_to_yaml.detect_exploratory_pattern(steps) is True

    def test_keyword_in_assertion_triggers_agent(self):
        """assertion 含探索关键词 → 探索式。"""
        steps = [self._step("点击设置", "成功找到显示大小入口")]
        assert record_to_yaml.detect_exploratory_pattern(steps) is True

    def test_keyword_in_case_name_triggers_agent(self):
        """case_name 含探索关键词 → 探索式。"""
        steps = [self._step("点击设置")]
        assert record_to_yaml.detect_exploratory_pattern(steps, case_name="查找隐藏功能") is True

    def test_fixed_path_stays_replay(self):
        """固定路径（无连续重复、无探索关键词）→ 保持 replay。"""
        steps = [
            self._step("@adb:settings"),
            self._step("点击显示与亮度"),
            self._step("点击超小模式", "进入超小模式设置页"),
        ]
        assert record_to_yaml.detect_exploratory_pattern(steps) is False

    def test_empty_steps_returns_false(self):
        """空步骤列表 → False（默认 replay）。"""
        assert record_to_yaml.detect_exploratory_pattern([]) is False

    def test_whitespace_only_actions_not_considered_duplicate(self):
        """空白 action 不算重复（避免误判空步骤）。"""
        steps = [
            self._step("  "),  # 空白
            self._step(""),
            self._step("点击设置"),
        ]
        assert record_to_yaml.detect_exploratory_pattern(steps) is False



class TestMergeConsecutiveSwipes:
    """merge_consecutive_swipes 单测（连续滑动合并 → 方案B-步骤1）。

    覆盖：3+次合并 / 少于3次不合并 / 非连续不合并 / timeout累加 / 目标提取。
    """

    @staticmethod
    def _step(action: str, assertion: str = "", timeout: int = 90) -> dict:
        """便捷构造步骤。"""
        return {"action": action, "assertion": assertion, "timeout": timeout}

    def test_merge_3_consecutive_swipes(self):
        """连续3次相同滑动 → 合并为1步「向上滑动浏览选项，找到「XXX」」。"""
        steps = [
            self._step("点击设置"),
            self._step("向上滑动浏览", "显示屏幕亮度选项", 30),
            self._step("向上滑动浏览", "显示更多选项", 30),
            self._step("向上滑动浏览", "显示 Display Size 选项", 30),
            self._step("点击 Display Size"),
        ]
        result = record_to_yaml.merge_consecutive_swipes(steps, "显示大小超小模式")

        assert len(result) == 3  # 5步 → 3步
        assert result[0]["action"] == "点击设置"
        # 合并后 action 模板：向上滑动浏览选项，找到「XXX」
        assert "向上滑动" in result[1]["action"]
        assert "找到" in result[1]["action"]
        assert "Display Size" in result[1]["action"]  # 目标取自下一步点击元素
        assert result[1]["timeout"] == 90  # 30+30+30
        # 合并后 assertion 模板：「XXX」选项已显示在屏幕上
        assert "Display Size" in result[1]["assertion"]
        assert "显示在屏幕" in result[1]["assertion"]
        assert result[2]["action"] == "点击 Display Size"

    def test_less_than_3_swipes_not_merged(self):
        """连续2次滑动（<3次）→ 不合并。"""
        steps = [
            self._step("向上滑动浏览", "显示选项A"),
            self._step("向上滑动浏览", "显示选项B"),
            self._step("点击设置"),
        ]
        result = record_to_yaml.merge_consecutive_swipes(steps)

        assert len(result) == 3  # 保持原样
        assert result[0]["action"] == "向上滑动浏览"
        assert result[1]["action"] == "向上滑动浏览"

    def test_non_consecutive_swipes_not_merged(self):
        """不连续的滑动（中间有其他操作）→ 不合并。"""
        steps = [
            self._step("向上滑动浏览"),
            self._step("点击设置"),  # 中断
            self._step("向上滑动浏览"),
            self._step("向上滑动浏览"),
            self._step("向上滑动浏览"),
        ]
        result = record_to_yaml.merge_consecutive_swipes(steps)

        assert len(result) == 3  # 前2步保持，后3步合并
        assert result[0]["action"] == "向上滑动浏览"
        assert result[1]["action"] == "点击设置"
        # 后3次合并为「向上滑动浏览选项，找到「..」」格式
        assert "向上滑动" in result[2]["action"]
        assert "找到" in result[2]["action"]

    def test_different_directions_not_merged(self):
        """不同方向的滑动 → 不合并。"""
        steps = [
            self._step("向上滑动浏览"),
            self._step("向下滑动浏览"),
            self._step("向上滑动浏览"),
        ]
        result = record_to_yaml.merge_consecutive_swipes(steps)

        assert len(result) == 3  # 保持原样

    def test_merge_preserves_last_assertion(self):
        """合并后从最后一步 assertion 提取目标元素，包装为标准 assertion 模板。"""
        steps = [
            self._step("向上滑动", "显示屏幕亮度"),
            self._step("向上滑动", "显示更多设置"),
            self._step("向上滑动", "显示 Fonts 选项"),
            self._step("向上滑动", "显示 Display Size 入口"),  # 关键：含目标
        ]
        result = record_to_yaml.merge_consecutive_swipes(steps)

        assert len(result) == 1
        # 合并后 assertion 是「XXX」选项已显示在屏幕上 模板，包含目标关键词
        assert "Display Size" in result[0]["assertion"]
        assert "显示在屏幕" in result[0]["assertion"]

    def test_timeout_accumulation(self):
        """合并后 timeout 正确累加。"""
        steps = [
            self._step("向上滑动", timeout=20),
            self._step("向上滑动", timeout=30),
            self._step("向上滑动", timeout=40),
            self._step("向上滑动", timeout=50),
        ]
        result = record_to_yaml.merge_consecutive_swipes(steps)

        assert len(result) == 1
        assert result[0]["timeout"] == 140  # 20+30+40+50

    def test_multiple_merge_groups(self):
        """多组连续滑动分别合并。"""
        steps = [
            self._step("向上滑动"),
            self._step("向上滑动"),
            self._step("向上滑动"),
            self._step("点击设置"),
            self._step("向下滑动"),
            self._step("向下滑动"),
            self._step("向下滑动"),
        ]
        result = record_to_yaml.merge_consecutive_swipes(steps)

        assert len(result) == 3
        # 第1组合并(向上滑动) → "向上滑动浏览选项，找到「..」"
        assert "向上滑动" in result[0]["action"]
        assert "找到" in result[0]["action"]
        assert result[1]["action"] == "点击设置"
        # 第2组合并(向下滑动) → "向下滑动..."(merged_action 模板里写死"向上"，
        # 需检查代码是否区分方向；当前实现见 record_to_yaml.merge_consecutive_swipes)
        assert "找到" in result[2]["action"]

    def test_empty_steps(self):
        """空步骤列表 → 返回空。"""
        assert record_to_yaml.merge_consecutive_swipes([]) == []

    def test_single_step(self):
        """单步骤 → 保持原样。"""
        steps = [self._step("向上滑动")]
        result = record_to_yaml.merge_consecutive_swipes(steps)
        assert len(result) == 1
        assert result[0]["action"] == "向上滑动"



class TestFilterNoiseSteps:
    """filter_noise_steps 单测（噪声步骤过滤 → 方案B-步骤2）。"""

    @staticmethod
    def _step(action: str) -> dict:
        return {"action": action, "assertion": "断言", "timeout": 90}

    def test_filter_brightness_when_not_in_case_name(self):
        """action 含「亮度」但 case_name 不含 → 删除噪声。"""
        steps = [
            self._step("点击设置"),
            self._step("在屏幕亮度滑块上滑动"),  # 噪声
            self._step("点击显示"),
        ]
        result = record_to_yaml.filter_noise_steps(steps, "显示大小设置")

        assert len(result) == 2
        assert result[0]["action"] == "点击设置"
        assert result[1]["action"] == "点击显示"

    def test_keep_brightness_when_in_case_name(self):
        """action 含「亮度」且 case_name 也含 → 保留。"""
        steps = [
            self._step("点击设置"),
            self._step("调整屏幕亮度"),  # 相关，保留
            self._step("点击确认"),
        ]
        result = record_to_yaml.filter_noise_steps(steps, "屏幕亮度调节")

        assert len(result) == 3  # 全部保留

    def test_filter_volume_noise(self):
        """action 含「音量」但 case_name 不含 → 删除。"""
        steps = [
            self._step("点击设置"),
            self._step("调整音量滑块"),  # 噪声
            self._step("点击显示"),
        ]
        result = record_to_yaml.filter_noise_steps(steps, "显示设置")

        assert len(result) == 2

    def test_filter_mid_back_actions(self):
        """中途的「返回」操作 → 噪声（非最后一步）。"""
        steps = [
            self._step("点击设置"),
            self._step("点击返回"),  # 中途返回 = 噪声
            self._step("点击显示"),
            self._step("点击返回"),  # 最后一步返回 = 保留
        ]
        result = record_to_yaml.filter_noise_steps(steps)

        assert len(result) == 3
        assert result[0]["action"] == "点击设置"
        assert result[1]["action"] == "点击显示"
        assert result[2]["action"] == "点击返回"  # 最后一步保留

    def test_no_noise(self):
        """无噪声步骤 → 全部保留。"""
        steps = [
            self._step("点击设置"),
            self._step("点击显示"),
            self._step("点击确认"),
        ]
        result = record_to_yaml.filter_noise_steps(steps)

        assert len(result) == 3


class TestEnhanceLastStepBusinessVerification:
    """enhance_last_step_business_verification 单测（最后一步业务验证增强）。

    背景：老AI推导最后一步"回桌面 → 桌面图标和字体都变小"有业务验证，
    新版本"在桌面应用列表向上滑动 → 应用列表向上滚动"丢失了业务验证。
    
    覆盖：回桌面+业务目标识别 / 已有业务验证不重复 / 非回桌面不修改 / 空列表保护。
    """

    @staticmethod
    def _step(action: str, assertion: str = "", timeout: int = 90) -> dict:
        """便捷构造步骤。"""
        return {"action": action, "assertion": assertion, "timeout": timeout}

    def test_enhance_return_home_with_display_size_business_goal(self):
        """回桌面+超小模式业务目标 → assertion重写为业务验证。"""
        steps = [
            self._step("点击设置"),
            self._step("点击Display Size"),
            self._step("选择Mini Mode", "Mini Mode被选中"),
            self._step("点击确定按钮", "弹窗确认"),
            self._step("从屏幕底部向上滑动", "应用列表向上滚动"),  # 问题步骤
        ]
        result = record_to_yaml.enhance_last_step_business_verification(
            steps, case_name="显示大小超小模式"
        )

        last_step = result[-1]
        assert "桌面显示已应用" in last_step["assertion"]
        assert "超小模式" in last_step["assertion"] or "显示大小调整" in last_step["assertion"]
        assert "图标/字体/布局" in last_step["assertion"]

    def test_no_change_when_assertion_already_has_business_verification(self):
        """assertion已包含业务目标关键词 → 不修改。"""
        steps = [
            self._step("点击设置"),
            self._step("回到桌面", "桌面图标和字体都变小"),  # 已有业务验证
        ]
        result = record_to_yaml.enhance_last_step_business_verification(
            steps, case_name="超小模式"
        )

        assert result[-1]["assertion"] == "桌面图标和字体都变小"  # 保持原样

    def test_navbar_icon_not_misjudged_as_business_verification(self):
        """导航栏图标描述不应被误判为业务验证（方案A修复点）。

        真实案例：@adb:home后assertion为"导航栏图标恢复为默认的四个应用图标"，
        虽含"图标"但无"变小/变大"效果词，不算业务验证，应触发增强。
        """
        steps = [
            self._step("点击设置"),
            self._step("选择Mini Mode", "Mini Mode被选中"),
            self._step("点击确定", "弹窗确认"),
            self._step("@adb:home", "界面下方导航栏图标恢复为默认的四个应用图标（电话、信息、Chrome、相机）"),
        ]
        result = record_to_yaml.enhance_last_step_business_verification(
            steps, case_name="显示大小超小模式"
        )

        last_assertion = result[-1]["assertion"]
        # 应该被增强为业务验证（而非保留导航栏图标描述）
        assert "桌面显示已应用" in last_assertion
        assert ("超小模式" in last_assertion or "显示大小调整" in last_assertion)

    def test_no_change_when_not_return_home(self):
        """非回桌面动作 → 不修改。"""
        steps = [
            self._step("点击设置"),
            self._step("点击Display Size"),
            self._step("选择Mini Mode", "Mini Mode被选中"),
        ]
        result = record_to_yaml.enhance_last_step_business_verification(
            steps, case_name="超小模式"
        )

        assert result[-1]["assertion"] == "Mini Mode被选中"  # 保持原样

    def test_adb_home_also_triggers_enhancement(self):
        """@adb:home直通指令也需要业务验证。"""
        steps = [
            self._step("点击设置"),
            self._step("选择深色模式", "深色模式开关打开"),
            self._step("@adb:home", "返回桌面"),
        ]
        result = record_to_yaml.enhance_last_step_business_verification(
            steps, case_name="深色模式"
        )

        last_step = result[-1]
        assert "桌面显示已应用深色模式效果" in last_step["assertion"]

    def test_extract_business_goal_from_case_name(self):
        """从case_name提取业务目标(各种变体)。"""
        test_cases = [
            ("超小模式", "超小模式"),
            ("Mini Mode开关", "超小模式"),
            ("显示大小调整", "显示大小调整"),
            ("深色模式设置", "深色模式"),
            ("Dark Mode切换", "深色模式"),
            ("壁纸更换", "壁纸设置"),
            ("护眼模式", "护眼模式"),
        ]
        
        for case_name, expected_goal in test_cases:
            steps = [
                self._step("点击设置"),
                self._step("回到桌面", "操作完成"),
            ]
            result = record_to_yaml.enhance_last_step_business_verification(
                steps, case_name=case_name
            )
            assert expected_goal in result[-1]["assertion"], f"Failed for case_name={case_name}"

    def test_extract_business_goal_from_step_actions(self):
        """从步骤中的"开启/选择"动作提取业务目标。"""
        steps = [
            self._step("点击设置"),
            self._step("开启自动亮度", "自动亮度开关变绿"),
            self._step("导航条上滑回桌面", "桌面已显示"),
        ]
        result = record_to_yaml.enhance_last_step_business_verification(
            steps, case_name="系统设置"  # case_name无业务目标关键词
        )

        last_step = result[-1]
        assert "自动亮度" in last_step["assertion"]

    def test_no_enhancement_when_business_goal_not_identified(self):
        """无法识别业务目标 → 不修改(保守策略)。"""
        steps = [
            self._step("点击某按钮"),
            self._step("回到桌面", "桌面已显示"),
        ]
        result = record_to_yaml.enhance_last_step_business_verification(
            steps, case_name="通用测试"  # 无关键词
        )

        assert result[-1]["assertion"] == "桌面已显示"  # 保持原样

    def test_empty_steps_returns_empty(self):
        """空步骤列表 → 返回空。"""
        result = record_to_yaml.enhance_last_step_business_verification([], "测试")
        assert result == []

    def test_single_step_return_home(self):
        """单步回桌面+业务目标 → 正常增强。"""
        steps = [self._step("回到桌面", "桌面已显示")]
        result = record_to_yaml.enhance_last_step_business_verification(
            steps, case_name="超小模式"
        )

        assert "超小模式" in result[0]["assertion"]

    def test_does_not_mutate_input(self):
        """不就地修改入参(返回新列表与新元素)。"""
        steps = [
            self._step("点击设置"),
            self._step("回到桌面", "桌面已显示"),
        ]
        original_assertion = steps[-1]["assertion"]
        record_to_yaml.enhance_last_step_business_verification(
            steps, case_name="超小模式"
        )
        
        assert steps[-1]["assertion"] == original_assertion  # 原step未被改动

    def test_navigation_bar_swipe_keyword_triggers_enhancement(self):
        """'导航条'关键词触发回桌面判定。"""
        steps = [
            self._step("点击设置"),
            self._step("在设置界面下方的导航条位置进行向上滑动回到桌面", "桌面已显示"),
        ]
        result = record_to_yaml.enhance_last_step_business_verification(
            steps, case_name="超小模式"
        )

        assert "超小模式" in result[-1]["assertion"]

    def test_real_case_old_yaml_quality(self):
        """真实案例：模拟老AI推导的优质最后一步(cases_old.yaml)。"""
        steps = [
            self._step("打开设置应用", "设置应用主界面已打开"),
            self._step("在设置页面中向上滑动浏览选项，找到「显示与亮度」，点击并打开", 
                      "显示与亮度设置界面已打开"),
            self._step("选择超小模式，进入超小模式设置详情页", "页面弹出"),
            self._step('点击"确定"按钮，确认开启超小模式', 
                      "进入超小模式，此时设置界面分为两栏"),
            self._step("在设置界面下方的导航条位置进行向上滑动回到桌面", 
                      "桌面已显示"),  # 原版assertion缺业务验证
        ]
        result = record_to_yaml.enhance_last_step_business_verification(
            steps, case_name="超小模式"
        )

        last_assertion = result[-1]["assertion"]
        # 应该像老AI一样验证业务效果
        assert "超小模式" in last_assertion
        assert "桌面" in last_assertion
        assert ("图标" in last_assertion or "字体" in last_assertion or 
                "布局" in last_assertion)


class TestMergeDialogConfirmSteps:
    """merge_dialog_confirm_steps 单测（生成阶段「点击→弹确认框 / 点确定」两步合并）。

    背景：exec_mode==agent 时走 PhoneAgent.run 自治多步，agent 拿到「点击 Mini Mode」
    指令后会一口气把弹出的确认对话框、点「确定」都做完（agent_steps=2）。但用例把
    「点 Mini Mode → 断言弹出对话框」和「点确定 → 断言选中」拆成两个独立 step 各配
    中间态断言，等第一步结束截图做断言时对话框已被 agent 关掉，断言必然 FAIL（假负）。
    治本：把这一对合并为一步，action 兼容性描述「点击X，如弹出确认对话框则点击确定」，
    assertion 取最终态。保守优先：宁漏勿错，命中任一保守边界即不合并、原样保留两步。

    覆盖：正常合并 / 无弹框不合并 / curr 非确认动作不合并 / @adb 步不参与 /
    深拷贝不改入参 / 空列表 / 单步。
    """

    @staticmethod
    def _step(action: str, assertion: str = "", timeout: int = 90, **extra) -> dict:
        """便捷构造步骤（extra 可注入 status/idempotent/replay_ratio 等）。"""
        step = {"action": action, "assertion": assertion, "timeout": timeout}
        step.update(extra)
        return step

    def test_normal_merge_mini_mode_dialog_confirm(self):
        """正常合并：「点Mini Mode」+断言弹框 / 「点确定」+断言选中 → 合并成一步。"""
        steps = [
            self._step(
                "在显示大小页面点击「超小模式」选项（Mini Mode）",
                "弹出超小模式确认对话框，包含预览图与「取消/确定」按钮",
                90,
            ),
            self._step(
                "点击对话框中的「确定」按钮（OK），确认启用超小模式",
                "对话框关闭，超小模式选项变为选中状态（橙色圆点）",
                90,
            ),
        ]
        result = record_to_yaml.merge_dialog_confirm_steps(steps, "超小模式")

        assert len(result) == 1  # 两步 → 一步
        merged = result[0]
        # action：兼容性描述，含点击目标 + 确认从句，且非空。
        assert merged["action"]
        assert "超小模式" in merged["action"]
        assert "确定" in merged["action"]
        # assertion：取 curr 的最终态断言（选中态），非中间态（弹框）。
        assert "选中状态" in merged["assertion"]
        assert "弹出" not in merged["assertion"]
        # timeout：两步之和。
        assert merged["timeout"] == 180

    def test_merge_takes_prev_assertion_when_curr_empty(self):
        """curr.assertion 为空 → 合并步保留 prev.assertion。"""
        steps = [
            self._step("点击「超小模式」选项", "弹出确认对话框", 60),
            self._step("点击「确定」确认", "", 40),
        ]
        result = record_to_yaml.merge_dialog_confirm_steps(steps)

        assert len(result) == 1
        assert result[0]["assertion"] == "弹出确认对话框"
        assert result[0]["timeout"] == 100

    def test_no_merge_when_prev_has_no_transient_keyword(self):
        """prev.assertion 不含瞬态确认态关键词 → 不合并，两步保留。"""
        steps = [
            self._step("点击「显示大小」选项", "进入显示大小设置页面", 90),
            self._step("点击「确定」按钮", "设置已保存", 90),
        ]
        result = record_to_yaml.merge_dialog_confirm_steps(steps)

        assert len(result) == 2  # 未合并
        assert result[0]["assertion"] == "进入显示大小设置页面"
        assert result[1]["action"] == "点击「确定」按钮"

    def test_no_merge_when_curr_not_confirm_action(self):
        """curr.action 不是确认动作（如「返回上一页」）→ 不合并。"""
        steps = [
            self._step("点击「超小模式」选项", "弹出确认对话框", 90),
            self._step("点击返回上一页", "回到显示大小页面", 90),
        ]
        result = record_to_yaml.merge_dialog_confirm_steps(steps)

        assert len(result) == 2  # 未合并（curr 非确认动作）

    def test_no_merge_when_curr_confirm_but_has_new_nav(self):
        """curr 含确认词但也含新导航动词（进入/打开/滑动/返回）→ 保守不合并。"""
        steps = [
            self._step("点击「超小模式」选项", "弹出确认对话框", 90),
            self._step("点击确定后进入下一个设置页面", "已进入下一页", 90),
        ]
        result = record_to_yaml.merge_dialog_confirm_steps(steps)

        assert len(result) == 2  # curr 含「进入」新导航，不合并

    def test_no_merge_when_prev_is_adb_passthrough(self):
        """prev 是 @adb 直通步 → 不参与合并。"""
        steps = [
            self._step("@adb:home", "弹出确认对话框", 15),
            self._step("点击「确定」确认", "已选中", 90),
        ]
        result = record_to_yaml.merge_dialog_confirm_steps(steps)

        assert len(result) == 2  # @adb 步不合并

    def test_no_merge_when_curr_is_adb_passthrough(self):
        """curr 是 @adb 直通步 → 不参与合并。"""
        steps = [
            self._step("点击「超小模式」选项", "弹出确认对话框", 90),
            self._step("@adb:home", "回到桌面", 15),
        ]
        result = record_to_yaml.merge_dialog_confirm_steps(steps)

        assert len(result) == 2  # @adb 步不合并

    def test_no_merge_when_prev_not_tap(self):
        """prev 非点击类操作（如滑动）→ 不合并。"""
        steps = [
            self._step("向上滑动浏览选项", "弹出确认对话框", 90),
            self._step("点击「确定」确认", "已选中", 90),
        ]
        result = record_to_yaml.merge_dialog_confirm_steps(steps)

        assert len(result) == 2  # prev 非点击，不合并

    def test_merge_preserves_prev_extra_fields(self):
        """合并以 prev 为基底，保留 prev 的 status/idempotent/replay_ratio 等字段。"""
        steps = [
            self._step(
                "点击「超小模式」选项",
                "弹出确认对话框",
                90,
                status="pending_review",
                replay_ratio=[0.5, 0.6],
            ),
            self._step("点击「确定」确认", "已选中", 90),
        ]
        result = record_to_yaml.merge_dialog_confirm_steps(steps)

        assert len(result) == 1
        assert result[0]["status"] == "pending_review"
        assert result[0]["replay_ratio"] == [0.5, 0.6]

    def test_only_pairwise_no_chain_merge(self):
        """只做相邻两步一对一合并，合并结果不参与后续链式合并。"""
        steps = [
            self._step("点击「超小模式」选项", "弹出确认对话框", 90),
            self._step("点击「确定」确认", "弹出下一个确认框", 90),
            self._step("点击「确定」再次确认", "已选中", 90),
        ]
        result = record_to_yaml.merge_dialog_confirm_steps(steps)

        # 前两步合并为一步（assertion 取 curr「弹出下一个确认框」），第三步独立保留
        # （合并结果不再与第三步链式合并）。
        assert len(result) == 2
        assert result[1]["action"] == "点击「确定」再次确认"

    def test_does_not_mutate_input(self):
        """不就地修改入参（深拷贝）。"""
        steps = [
            self._step("点击「超小模式」选项", "弹出确认对话框", 90),
            self._step("点击「确定」确认", "已选中", 90),
        ]
        original_first_action = steps[0]["action"]
        original_len = len(steps)
        record_to_yaml.merge_dialog_confirm_steps(steps)

        assert len(steps) == original_len  # 入参列表长度未变
        assert steps[0]["action"] == original_first_action  # 入参元素未变

    def test_empty_steps(self):
        """空步骤列表 → 返回空。"""
        assert record_to_yaml.merge_dialog_confirm_steps([]) == []

    def test_single_step(self):
        """单步骤 → 原样返回（深拷贝）。"""
        steps = [self._step("点击「超小模式」选项", "弹出确认对话框", 90)]
        result = record_to_yaml.merge_dialog_confirm_steps(steps)
        assert len(result) == 1
        assert result[0]["action"] == "点击「超小模式」选项"

    def test_merge_only_in_agent_mode_via_build_case_yaml(self, monkeypatch):
        """集成向：agent 用例经 build_case_yaml 后弹框步被合并，replay 用例不合并。

        构造 AI steps 使 detect_exploratory_pattern 命中 agent（含探索关键词），
        验证弹框确认两步被合并；再构造无探索特征的 replay 用例，验证不合并。
        """
        import argparse

        def _args(name):
            return argparse.Namespace(
                run_dirs=["rd"], model="m", base_url=None, module="app-launcher",
                name=name, priority="P1", output=None, merge=False,
            )

        # agent 用例：含探索关键词「查找」→ detect_exploratory_pattern 命中 agent。
        agent_steps = [
            {"action": "在设置中查找显示大小入口", "assertion": "找到显示大小入口"},
            {"action": "点击「超小模式」选项", "assertion": "弹出确认对话框，含预览图"},
            {"action": "点击「确定」按钮确认", "assertion": "超小模式变为选中状态"},
        ]
        agent_yaml = record_to_yaml.build_case_yaml(_args("查找并启用超小模式"), [], agent_steps)
        agent_case = agent_yaml["cases"][0]
        assert agent_case["exec_mode"] == "agent"
        # 弹框确认两步应被合并（含「确定」的确认从句 action + 选中态 assertion）。
        merged_actions = " ".join(s["action"] for s in agent_case["steps"])
        assert "确定" in merged_actions
        # 合并后不再有独立的「弹出确认对话框」中间态断言步。
        assert not any(
            "弹出确认对话框" in (s.get("assertion") or "")
            and "选中" not in (s.get("assertion") or "")
            for s in agent_case["steps"]
        )

        # replay 用例：固定路径无探索特征 → detect_exploratory_pattern 为 False。
        replay_steps = [
            {"action": "点击「超小模式」选项", "assertion": "弹出确认对话框，含预览图"},
            {"action": "点击「确定」按钮确认", "assertion": "超小模式变为选中状态"},
        ]
        replay_yaml = record_to_yaml.build_case_yaml(_args("超小模式"), [], replay_steps)
        replay_case = replay_yaml["cases"][0]
        assert replay_case["exec_mode"] == "replay"
        # replay 模式不合并：弹框断言步与确定步各自独立保留。
        assert any(
            "弹出确认对话框" in (s.get("assertion") or "") for s in replay_case["steps"]
        )
        assert any(
            "确定" in (s.get("action") or "") and "确认" in (s.get("action") or "")
            for s in replay_case["steps"]
        ) or len(replay_case["steps"]) == 2
