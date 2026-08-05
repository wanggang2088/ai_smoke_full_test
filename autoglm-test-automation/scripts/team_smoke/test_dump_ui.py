"""dump_ui.py 单测：覆盖 Windows GBK 解码兼容（subprocess UTF-8 显式编码）。

背景：Windows + 中文 locale 下，subprocess.run(text=True) 默认按系统 codepage(GBK)
解 stdout；但 ``uiautomator dump`` 输出的 XML 与界面文案一律 UTF-8，遇到非 GBK
字节会让 _readerthread 抛 UnicodeDecodeError 直接断流，主进程拿到空/截断缓冲，
parse_nodes 解出 0 节点 → resolver 全部 fallback 到 none。

本测试通过 mock subprocess 验证 ``dump_ui.adb`` 调用 subprocess.run 时显式传入
``encoding="utf-8", errors="replace"``，保证修复不被回退。
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

# 让 scripts.team_smoke 可被作为包导入（测试与生产代码同目录）。
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.team_smoke import dump_ui


class TestDumpUiSubprocessUtf8Encoding:
    def test_dump_ui_run_uses_utf8_with_replace_errors(self):
        """``dump_ui.adb`` 必须以 encoding=utf-8 + errors=replace 调用 subprocess.run。"""
        with mock.patch.object(dump_ui, "subprocess") as m_sub:
            m_sub.run.return_value = mock.MagicMock(stdout="<hierarchy/>")
            out = dump_ui.adb(["shell", "uiautomator", "dump"], "SERIAL1")

        assert out == "<hierarchy/>"
        assert m_sub.run.call_count == 1
        kwargs = m_sub.run.call_args.kwargs
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"
        # 不应改成 bytes 模式（parse_nodes 一直按 str 处理）
        assert kwargs.get("text") is True

    def test_dump_xml_propagates_utf8_kwargs(self):
        """``dump_xml`` 经由 ``adb`` 调用 subprocess.run，kwargs 必须含 utf-8 + replace。"""
        with mock.patch.object(dump_ui, "subprocess") as m_sub:
            m_sub.run.return_value = mock.MagicMock(stdout="<hierarchy/>")
            dump_ui.dump_xml("SERIAL1")

        assert m_sub.run.call_count == 1
        kwargs = m_sub.run.call_args.kwargs
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"
