# -*- coding: utf-8 -*-
"""冒烟用例可执行性体检 (lint_cases)

扫描 YAML 冒烟用例,标记对 AI 视觉 Agent 不友好的 action/assertion,
帮助研发定位"语言表述不合理、AI 无法理解"的步骤,便于人工或 AI 重写。

检测维度(每条命中给出 issue code):
  MENU_SHORTHAND  菜单简写路径(-> —> > - 连接的多级菜单),AI 难解析
  NON_ACTION      非操作前提语句被当成步骤(核对PD/确保/注：/备注/PS/链接/http)
  PERF_NOISE      性能计时噪声(起点：/结束：/计算规则/计时/≤/差异/提单/竞品)
  COMPOUND        复合长步骤(单个 action 串了多个箭头动作,或过长)
  WEAK_ASSERT     无意义断言(assertion 基本等于 action 套模板)
  LINK            含外部链接 URL

用法:
  py scripts\team_smoke\lint_cases.py scripts\team_smoke\smoke_cases\launcher\testcase.yaml
  py scripts\team_smoke\lint_cases.py <suite.yaml> --json report.json
  py scripts\team_smoke\lint_cases.py <suite.yaml> --only MENU_SHORTHAND,NON_ACTION
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml


def _ensure_utf8_output() -> None:
    try:
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
    except Exception:
        pass
    for st in (sys.stdout, sys.stderr):
        try:
            st.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


# 多级菜单箭头/连接符
_ARROW_RE = re.compile(r"(->|—>|=>|》|>>)")
# 形如 "设置-密码与安全-xxx" / "桌面编辑-桌面设置" 的破折号菜单链(≥2 个中文段用单个 - 连)
_DASH_MENU_RE = re.compile(r"[\u4e00-\u9fff]{2,}-[\u4e00-\u9fff]{2,}-[\u4e00-\u9fff]{2,}")
_DASH_MENU2_RE = re.compile(r"[\u4e00-\u9fff]{2,}-[\u4e00-\u9fff]{2,}")

# 非操作/前提关键词
_NON_ACTION_KW = ("核对PD", "确保", "注：", "注:", "备注", "PS：", "PS:", "链接", "若支持", "若不支持", "需覆盖", "需要覆盖")
_PERF_KW = ("起点：", "起点:", "结束：", "结束:", "计算规则", "开始计时", "结束计时", "差异", "提单", "竞品", "响应时长", "时延")
_LINK_RE = re.compile(r"https?://")

# 箭头计数阈值:一个 action 里 >=2 个箭头视为复合
_COMPOUND_ARROW_MIN = 2
_ACTION_LEN_WARN = 45  # 单 action 文本过长阈值

ALL_CODES = ["MENU_SHORTHAND", "NON_ACTION", "PERF_NOISE", "COMPOUND", "WEAK_ASSERT", "LINK"]


def _norm(s):
    return (s or "").strip()


def lint_action(action: str) -> list[str]:
    codes: list[str] = []
    a = _norm(action)
    if not a:
        return codes
    if a.startswith("@adb:"):
        return codes  # 直通指令不检测

    arrows = len(_ARROW_RE.findall(a))
    if arrows >= 1 or _DASH_MENU_RE.search(a):
        codes.append("MENU_SHORTHAND")
    if any(k in a for k in _NON_ACTION_KW):
        codes.append("NON_ACTION")
    if any(k in a for k in _PERF_KW):
        codes.append("PERF_NOISE")
    if _LINK_RE.search(a):
        codes.append("LINK")
    if arrows >= _COMPOUND_ARROW_MIN or len(a) > _ACTION_LEN_WARN:
        codes.append("COMPOUND")
    return codes


def lint_assertion(action: str, assertion: str) -> list[str]:
    a, asrt = _norm(action), _norm(assertion)
    if not asrt:
        return []
    # 去掉模板后缀再比对
    stripped = asrt
    for suf in ("执行成功", "已打开", "已启动", "切换成功"):
        if stripped.endswith(suf):
            stripped = stripped[: -len(suf)]
    # 断言去掉"已/正常"等动词前缀后与 action 高度重合 → 无意义
    core = re.sub(r"^(已|正常|成功)", "", stripped).strip()
    a_core = re.sub(r"^\d+[.、]\s*", "", a).strip()
    if core and (core in a_core or a_core in core) and len(core) > 6:
        return ["WEAK_ASSERT"]
    return []


def main(argv=None) -> int:
    _ensure_utf8_output()
    p = argparse.ArgumentParser(description="冒烟用例可执行性体检")
    p.add_argument("suite", help="YAML 用例文件路径")
    p.add_argument("--json", default=None, help="输出 JSON 明细报告路径")
    p.add_argument("--only", default=None, help="只看指定 issue code(逗号分隔)")
    args = p.parse_args(argv)

    only = set(c.strip() for c in args.only.split(",")) if args.only else None

    doc = yaml.safe_load(open(args.suite, encoding="utf-8"))
    cases = doc.get("cases", []) if isinstance(doc, dict) else []

    findings = []  # {case_id, case_name, step_index, action, codes, assertion}
    code_counter = {c: 0 for c in ALL_CODES}
    flagged_case_ids = set()

    for c in cases:
        cid = c.get("id", "")
        cname = c.get("name", "")
        for i, st in enumerate(c.get("steps") or []):
            act = st.get("action", "")
            asrt = st.get("assertion", "")
            codes = lint_action(act) + lint_assertion(act, asrt)
            codes = sorted(set(codes))
            if only:
                codes = [x for x in codes if x in only]
            if codes:
                for x in codes:
                    code_counter[x] = code_counter.get(x, 0) + 1
                flagged_case_ids.add(cid)
                findings.append({
                    "case_id": cid, "case_name": cname, "step_index": i,
                    "action": act, "assertion": asrt, "codes": codes,
                })

    total_cases = len(cases)
    print("=" * 70)
    print(f"用例可执行性体检: {args.suite}")
    print("=" * 70)
    print(f"用例总数: {total_cases}  命中问题用例: {len(flagged_case_ids)}  问题步骤: {len(findings)}")
    print("-" * 70)
    print("问题分类统计(步骤数):")
    labels = {
        "MENU_SHORTHAND": "菜单简写路径(AI难解析)",
        "NON_ACTION": "非操作前提语句当步骤",
        "PERF_NOISE": "性能计时噪声",
        "COMPOUND": "复合长步骤",
        "WEAK_ASSERT": "无意义断言(套模板)",
        "LINK": "含外部链接URL",
    }
    for code in ALL_CODES:
        if only and code not in only:
            continue
        print(f"  {code:<16}{labels[code]:<24} {code_counter[code]} 处")
    print("-" * 70)

    # 打印前若干条样例
    print("问题步骤明细(前 40 条):")
    for f in findings[:40]:
        print(f"  [{','.join(f['codes'])}] {f['case_id']} #{f['step_index']}")
        print(f"      action: {f['action'][:80]}")
    if len(findings) > 40:
        print(f"  ... 其余 {len(findings) - 40} 条见 --json 报告")

    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({
                "suite": args.suite,
                "total_cases": total_cases,
                "flagged_cases": len(flagged_case_ids),
                "flagged_steps": len(findings),
                "code_counter": code_counter,
                "findings": findings,
            }, f, ensure_ascii=False, indent=2)
        print(f"\n📄 明细报告: {args.json}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
