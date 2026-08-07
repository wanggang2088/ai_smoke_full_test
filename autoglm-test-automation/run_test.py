#!/usr/bin/env python3
"""AutoGLM 测试系统跨平台启动脚本

Windows 和 Linux 通用，用法：
    python run_test.py test_cases/example_suite.yaml
    python run_test.py test_cases/example_suite.yaml --tags 搜索 --priority P0
"""

import sys
import os

# 确保项目根目录在 Python 路径中
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from autoglm_test.__main__ import main

if __name__ == "__main__":
    # 如果第一个参数不是 "run"，自动补上
    args = sys.argv[1:]
    if args and args[0] != "run" and not args[0].startswith("-"):
        args = ["run"] + args
    sys.exit(main(args))
