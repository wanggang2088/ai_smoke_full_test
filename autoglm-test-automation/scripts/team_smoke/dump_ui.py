# -*- coding: utf-8 -*-
r"""dump_ui.py — 导出当前安卓界面的真实控件树，用于校正冒烟用例 step。

用途（B 方案通用入口）：
    生成/修订冒烟用例时，先用本工具把目标页面的"真实可见元素名"导出，
    用例 step 只引用真机上确实存在的 text/desc，避免写出界面上不存在的
    虚构控件（如"默认/个性化颜色选项""应用按钮"），也避免中英文意译反猜。

原理（dump 落文件再 cat 出 XML；直接 dump 到 tty 在 adb 非交互下拿不到内容）：
    解析每个 node 的 text / content-desc / class / clickable / bounds，
    输出"可点击且有文字"的元素清单 + 全部有文字元素清单。

用法：
    py scripts\team_smoke\dump_ui.py --device 16464255C2000020
    py scripts\team_smoke\dump_ui.py --device <id> --out ui_dump.txt
    # 不传 --device 时用默认（adb 唯一设备）
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys


def adb(args: list[str], device: str | None) -> str:
    cmd = ["adb"]
    if device:
        cmd += ["-s", device]
    cmd += args
    # Windows 中文 locale 下 subprocess 默认按 GBK 解 stdout，但 uiautomator
    # dump 出的 XML 与界面文案一律 UTF-8，遇到非 GBK 字节会让 _readerthread 抛
    # UnicodeDecodeError 直接断流（实测真机中文设备稳定复现）。强制
    # encoding="utf-8" + errors="replace"：极端坏字节会显式落成 \ufffd，便于排
    # 查且保持长度稳定，下游 parse_nodes 的正则不会因丢位错位。
    p = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    return p.stdout or ""


def dump_xml(device: str | None) -> str:
    remote = "/sdcard/_dump_ui.xml"
    return adb(
        ["shell",
         f"uiautomator dump {remote} >/dev/null 2>&1; cat {remote}; rm -f {remote}"],
        device,
    )


def parse_nodes(xml: str) -> list[dict]:
    nodes = []
    for m in re.finditer(r"<node\b([^>]*)/?>", xml):
        attrs_raw = m.group(1)
        attrs = dict(re.findall(r'(\w[\w-]*)="([^"]*)"', attrs_raw))
        bm = re.search(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", attrs.get("bounds", ""))
        if bm:
            x1, y1, x2, y2 = (int(g) for g in bm.groups())
            cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
        else:
            x1 = y1 = x2 = y2 = cx = cy = -1
        nodes.append({
            "text": attrs.get("text", ""),
            "desc": attrs.get("content-desc", ""),
            "cls": attrs.get("class", "").split(".")[-1],
            "clickable": attrs.get("clickable", "false") == "true",
            "bounds": (x1, y1, x2, y2),
            "center": (cx, cy),
        })
    return nodes


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default=None, help="ADB 设备 ID")
    ap.add_argument("--out", default=None, help="输出文件（默认打印到 stdout）")
    args = ap.parse_args()

    xml = dump_xml(args.device)
    nodes = parse_nodes(xml)

    labeled = [n for n in nodes if n["text"] or n["desc"]]
    clickable = [n for n in labeled if n["clickable"]]

    lines = []
    lines.append(f"=== 可点击且有文字的元素（{len(clickable)}）===")
    for n in clickable:
        label = n["text"] or f"[desc]{n['desc']}"
        lines.append(f"  {label!r}  <{n['cls']}>  center={n['center']}  bounds={n['bounds']}")
    lines.append("")
    lines.append(f"=== 全部有文字的元素（{len(labeled)}）===")
    for n in labeled:
        label = n["text"] or f"[desc]{n['desc']}"
        clk = "clickable" if n["clickable"] else "-"
        lines.append(f"  {label!r}  <{n['cls']}>  {clk}  center={n['center']}")

    out = "\n".join(lines)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(out)
        print(f"written: {args.out}  (clickable={len(clickable)}, labeled={len(labeled)})")
    else:
        # 直接 stdout 在 Windows 控制台可能吞中文，故同时落一份默认文件
        with open("_ui_dump.txt", "w", encoding="utf-8") as f:
            f.write(out)
        print(f"written: _ui_dump.txt  (clickable={len(clickable)}, labeled={len(labeled)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
