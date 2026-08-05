# -*- coding: utf-8 -*-
"""同步前冲突检测：找出「双向分叉」的文件，阻止覆盖式同步吃掉他人改动。

## 为什么需要它

`robocopy /E` 是**单向覆盖**：目标文件比源新、或包含源没有的修改，一律被盖掉，
而且**不报错**。GitLab 仓库已有多人提交（peixuan.qiu 等），覆盖式同步会静默
丢失他们的工作 —— 这与 git 合并有本质区别：git 会在冲突处停下来让人决断。

实测已经出过两次事故：
  1. runner.py 双向分叉 —— 分享包有 replay_swipe/dismiss_popups，
     仓库有更详细的 adb 报错，直接覆盖会丢掉后者；
  2. test_runner.py 被拷进仓库但实现没跟上 —— 造成 42 个测试失败。

## 判定方法

以「目标」为基准做序列比对，把差异分成两类：
  - 仅源侧新增  → 目标缺内容，同步是安全的「补齐」
  - 目标侧独有  → **同步会丢东西**，必须人工决断

行尾差异（仓库 CRLF / 分享包 LF）会把内容相同的文件误报成有差异，
因此比对前统一归一化。

## 退出码
  0 = 无冲突，可以同步
  1 = 检测到冲突（调用方应中止同步）
  2 = 参数/路径错误
"""
from __future__ import annotations

import argparse
import difflib
import io
import sys
from dataclasses import dataclass, field
from pathlib import Path

# 与 sync_from_fangzhou.ps1 保持一致的排除规则。
# 不一致会导致「检测说没冲突、同步却动了别的文件」这种更糟的情况。
EXCLUDE_DIRS = {
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".hypothesis",
    "_record_runs", "_poc_runs", "test_results", "_run_results",
    "screenshots", "screenshots_marked", ".secrets", "work",
}
EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".mp4", ".img"}
EXCLUDE_NAMES = {
    ".env", "_run.log", "credentials.yaml", "credentials.local.yaml",
    "setup.bat", "setup.sh",          # 按各自目录结构适配过，刻意不同步
    "_diag_dump.txt", "_probe_load.py", "_view_retry.py",
    "pytest_out.txt", "pytest_err.txt",
}
# 二进制/非文本：无法做行级比对，只按哈希报「不同」，不判断方向
BINARY_SUFFIXES = {".apk", ".jar", ".xlsx", ".png", ".jpg", ".zip", ".dll", ".exe"}


@dataclass
class Verdict:
    rel: str
    kind: str                  # same / source_only / target_only / diverged / binary_diff / missing
    src_lines: int = 0
    dst_lines: int = 0
    added: int = 0             # 源侧独有行数
    removed: int = 0           # 目标侧独有行数（>0 即有丢失风险）
    samples: list = field(default_factory=list)

    @property
    def is_conflict(self) -> bool:
        return self.kind in ("target_only", "diverged", "binary_diff")


def _excluded(p: Path, root: Path) -> bool:
    rel_parts = p.relative_to(root).parts
    if any(part in EXCLUDE_DIRS for part in rel_parts):
        return True
    if p.suffix.lower() in EXCLUDE_SUFFIXES:
        return True
    return p.name in EXCLUDE_NAMES


def _list_files(root: Path) -> dict:
    out = {}
    if not root.is_dir():
        return out
    for p in root.rglob("*"):
        if p.is_file() and not _excluded(p, root):
            out[str(p.relative_to(root))] = p
    return out


def _read(p: Path) -> list:
    """读文本并归一化行尾（CRLF/CR -> LF）。"""
    text = io.open(p, encoding="utf-8", errors="replace").read()
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def compare(src_root: Path, dst_root: Path) -> list:
    src = _list_files(src_root)
    dst = _list_files(dst_root)
    verdicts = []

    for rel in sorted(set(src) | set(dst)):
        sp, dp = src.get(rel), dst.get(rel)
        if sp is None:
            # 目标独有：/E 不删除，只是同步不会碰它。不算冲突但值得知道。
            verdicts.append(Verdict(rel, "target_only_file"))
            continue
        if dp is None:
            verdicts.append(Verdict(rel, "source_only"))
            continue

        if sp.suffix.lower() in BINARY_SUFFIXES:
            if sp.read_bytes() != dp.read_bytes():
                verdicts.append(Verdict(rel, "binary_diff"))
            else:
                verdicts.append(Verdict(rel, "same"))
            continue

        a, b = _read(sp), _read(dp)
        if a == b:
            verdicts.append(Verdict(rel, "same", len(a), len(b)))
            continue

        sm = difflib.SequenceMatcher(None, b, a)      # b=目标 基准
        added = removed = 0
        samples = []
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "insert":
                added += j2 - j1
            elif tag == "delete":
                removed += i2 - i1
                if len(samples) < 3:
                    samples.append(f"目标独有 L{i1+1}-{i2}: {b[i1].strip()[:70]}")
            elif tag == "replace":
                added += j2 - j1
                removed += i2 - i1
                if len(samples) < 3:
                    samples.append(f"改写 L{i1+1}-{i2}: {b[i1].strip()[:70]}")
        kind = "source_only" if removed == 0 else ("target_only" if added == 0 else "diverged")
        verdicts.append(Verdict(rel, kind, len(a), len(b), added, removed, samples))

    return verdicts


def main() -> int:
    ap = argparse.ArgumentParser(
        description="同步前冲突检测：目标侧有独有改动时阻止覆盖式同步"
    )
    ap.add_argument("source", help="源目录（方舟主库侧）")
    ap.add_argument("target", help="目标目录（分享包 / GitLab 仓库侧）")
    ap.add_argument("--quiet", action="store_true", help="只输出结论与冲突清单")
    args = ap.parse_args()

    src_root, dst_root = Path(args.source), Path(args.target)
    for p, label in ((src_root, "源"), (dst_root, "目标")):
        if not p.is_dir():
            print(f"错误: {label}目录不存在: {p}")
            return 2

    verdicts = compare(src_root, dst_root)
    conflicts = [v for v in verdicts if v.is_conflict]
    counts = {}
    for v in verdicts:
        counts[v.kind] = counts.get(v.kind, 0) + 1

    print(f"\n源:   {src_root}")
    print(f"目标: {dst_root}")
    print("\n---- 比对结果（已归一化行尾）----")
    labels = {
        "same": "内容一致",
        "source_only": "仅源侧更新（同步安全）",
        "target_only": "目标侧独有（同步会丢！）",
        "diverged": "双向分叉（同步会丢！）",
        "binary_diff": "二进制不同（无法判方向）",
        "source_only_file": "源侧新文件",
        "target_only_file": "目标侧独有文件（不会被删）",
    }
    for kind, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {labels.get(kind, kind):<28} {n}")

    if not args.quiet:
        newf = [v for v in verdicts if v.kind == "source_only" and v.dst_lines == 0]
        if newf:
            print(f"\n将新增 {len(newf)} 个文件（示例）:")
            for v in newf[:8]:
                print(f"  + {v.rel}")

    if conflicts:
        print(f"\n{'='*78}")
        print(f"检测到 {len(conflicts)} 个文件存在覆盖风险，已中止同步：")
        print(f"{'='*78}")
        for v in conflicts:
            if v.kind == "binary_diff":
                print(f"\n  [二进制] {v.rel}\n      内容不同，需人工确认该用哪一份")
                continue
            print(f"\n  [{labels[v.kind]}] {v.rel}")
            print(f"      源 {v.src_lines} 行 / 目标 {v.dst_lines} 行"
                  f"（源侧独有 +{v.added} / 目标侧独有 +{v.removed}）")
            for s in v.samples:
                print(f"      {s}")
        print(f"\n{'='*78}")
        print("处理方式（不要直接覆盖）：")
        print("  1. 目标是 GitLab 仓库 → 走 git 分支：在仓库里改、提 MR，让 git 处理合并")
        print("  2. 目标侧改动值得保留 → 先搬回方舟主库，再同步")
        print("  3. 确认目标侧改动可丢弃 → 同步脚本加 -Force 跳过本检测")
        return 1

    print("\n无覆盖风险：目标侧没有源缺失的内容，可以安全同步。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
