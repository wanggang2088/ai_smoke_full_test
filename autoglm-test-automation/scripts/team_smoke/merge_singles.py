# -*- coding: utf-8 -*-
"""把 launcher/_singles/NN_*.yaml 合并成模块级 cases.yaml。

用法（在 autoglm-test-automation 包根执行）：
    py scripts\\team_smoke\\merge_singles.py
    py scripts\\team_smoke\\merge_singles.py --max-index 16 --out smoke_cases\\launcher\\cases.yaml

## 为什么是文本级合并，不用 yaml.load → yaml.dump
_singles 里每个文件的注释记录的是**真机实测事实**：控件文案与 resource-id、坐标采样值、
每一轮回放的失败根因与修法（否定式断言判不准、AI 跨步骤边界、抽象状态断言、
破坏性操作的自恢复必须放 setup……）。PyYAML 往返会把这些全部丢掉，
而它们恰恰是后来人改用例时最需要的东西。所以这里按文本切片拼接：
文件头注释块 + `cases:` 段原样保留。

## 单一数据源
_singles/NN_*.yaml 是**唯一可编辑的源**；cases.yaml 是产物，改动请改源文件后重跑本脚本。

## id 规范化
项目规则要求 case id 匹配 `SF-YYYYMM-XXXXXX-NN`。历史遗留的调试 id
（merged-nav-01 之类）在 ID_FIX 里映射为合规 id，并以行内注释保留原编号便于追溯。
新增映射请直接往 ID_FIX 里加，不要在源文件里手改 —— 源文件的 id 还被 run_single.ps1 用着。
"""
import argparse
import io
import pathlib
import re
import sys

# 历史遗留的不合规 id → 合规 id（SF-YYYYMM-XXXXXX-NN）
ID_FIX = {
    "merged-nav-01": "SF-202608-310475-01",
    "merged-search-01": "SF-202608-310476-01",
    "app_search-02": "SF-202608-310477-01",
    "merged-edit-01": "SF-202608-310478-01",
    "merged-widget-01": "SF-202608-310479-01",
}

ID_RE = re.compile(r"SF-\d{6}-\d{6}-\d{2}")

HEADER = """# Launcher 冒烟用例集（app-launcher / 桌面）
#
# 本文件是**产物**，由 scripts/team_smoke/merge_singles.py 从
# smoke_cases/launcher/_singles/NN_*.yaml 合并生成 —— 改用例请改 _singles 下的源文件，
# 再重跑合并脚本，不要直接编辑本文件（否则下次合并会被覆盖）。
#
# 每条用例的文件头注释原样保留。那里面是**真机实测事实**：控件文案与 resource-id、
# 坐标采样值、每一轮回放的失败根因与修法。改用例前先读对应注释，能避开已踩过的坑：
#   · 否定式断言判不准（"不再显示 X" → 改正向单锚点）
#   · AI 会跨越步骤边界（长按弹菜单后自己接着点 → 相邻两步合并成一步）
#   · 断言要写"看得见什么"而不是"处于什么状态"（抽象状态模型判不准）
#   · action 里不要引用"刚才/上一步"的对象（每步是独立推理、不共享上下文）
#   · 含破坏性操作的用例，自恢复必须放 setup（teardown 不保证被执行）
#   · 解散/删除后不要拿"被释放对象落在哪"当断言（落点由系统自动排布、不可预测）
#
# ## 用例顺序有约束，不要随意调整
# 16（文件夹解散）的 setup 与 teardown 都会执行「Restore Home Screen Layout」，
# 弹窗原文是 reset the home screen layout **and settings** —— 会把桌面设置一并抹回默认。
# 07/08/09/10/11/12/13/14 这批是"改设置再改回来"的闭环用例，虽不依赖初始值，
# 但把 16 排在它们**之前**会引入不必要的状态干扰。故 16 固定排最后。
#
# ## 执行
#   .\\run_launcher.ps1 -SuitePath scripts\\team_smoke\\smoke_cases\\launcher\\cases.yaml `
#                       -Output scripts\\team_smoke\\smoke_cases\\launcher\\_run `
#                       -LogFile scripts\\team_smoke\\smoke_cases\\launcher\\_run.log
#
# ## 归属（据 07-参考/仓库、目录明细表.xlsx 回填）
#   module=app-launcher ｜ responsibility_field=桌面
#   dept_l3=桌面开发部 ｜ dept_l2=系统应用开发部

suite:
  name: Launcher 桌面冒烟
  description: 桌面巡览 / 导航 / 搜索 / 抽屉 / 编辑模式与桌面设置 / 小部件 / 文件夹
  setup:
  - action: '@adb:home'
  teardown:
  - action: '@adb:home'
cases:
"""


def split_one(path: pathlib.Path) -> tuple[list[str], str, str]:
    """把单条用例文件切成 (文件头注释块, cases 段文本, 原 id)。"""
    lines = io.open(path, encoding="utf-8").read().splitlines()

    head: list[str] = []
    for ln in lines:
        if ln.startswith("suite:"):
            break
        head.append(ln)
    while head and not head[-1].strip():
        head.pop()

    try:
        ci = next(i for i, ln in enumerate(lines) if ln.startswith("cases:"))
    except StopIteration:
        raise SystemExit(f"！{path.name} 里找不到顶层 `cases:`")
    body = lines[ci + 1:]
    while body and not body[-1].strip():
        body.pop()
    body_text = "\n".join(body)

    m = re.search(r"^- id:\s*(\S+)", body_text, re.M)
    if not m:
        raise SystemExit(f"！{path.name} 的 cases 段里找不到 `- id:`")
    return head, body_text, m.group(1)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--singles", default=r"smoke_cases\launcher\_singles")
    ap.add_argument("--out", default=r"smoke_cases\launcher\cases.yaml")
    ap.add_argument("--max-index", type=int, default=16,
                    help="只合并序号 <= 该值的文件（默认 16）")
    a = ap.parse_args()

    here = pathlib.Path(__file__).resolve().parent
    singles = (here / a.singles) if not pathlib.Path(a.singles).is_absolute() \
        else pathlib.Path(a.singles)
    out = (here / a.out) if not pathlib.Path(a.out).is_absolute() \
        else pathlib.Path(a.out)

    if not singles.is_dir():
        raise SystemExit(f"！找不到目录: {singles}")

    files = sorted(
        (p for p in singles.glob("*.yaml")
         if p.stem.split("_")[0].isdigit()
         and int(p.stem.split("_")[0]) <= a.max_index),
        key=lambda p: int(p.stem.split("_")[0]),
    )
    if not files:
        raise SystemExit(f"！{singles} 下没有序号 <= {a.max_index} 的用例文件")

    chunks: list[str] = []
    seen: dict[str, str] = {}
    for p in files:
        head, body, old_id = split_one(p)
        new_id = ID_FIX.get(old_id, old_id)
        if new_id != old_id:
            body = re.sub(
                r"^- id:\s*\S+.*$",
                f"- id: {new_id}  # 原单条调试编号: {old_id}",
                body, count=1, flags=re.M,
            )
        if not ID_RE.fullmatch(new_id):
            raise SystemExit(
                f"！{p.name} 的 id 不合规: {new_id}"
                f"（需匹配 SF-YYYYMM-XXXXXX-NN；请在 merge_singles.py 的 ID_FIX 里加映射）"
            )
        if new_id in seen:
            raise SystemExit(f"！id 重复: {new_id}（{p.name} 与 {seen[new_id]}）")
        seen[new_id] = p.name

        bar = "=" * 76
        banner = f"\n# {bar}\n# 【{p.stem.split('_')[0]}】{new_id}   （源文件 {p.name}）\n# {bar}"
        chunks.append(banner + (("\n" + "\n".join(head)) if head else "") + "\n" + body)

    out.parent.mkdir(parents=True, exist_ok=True)
    io.open(out, "w", encoding="utf-8", newline="\n").write(
        HEADER + "\n".join(chunks) + "\n"
    )

    print(f"已生成 {out}")
    print(f"合并 {len(files)} 条：")
    for nid, fn in seen.items():
        print(f"  {nid}  <-  {fn}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
