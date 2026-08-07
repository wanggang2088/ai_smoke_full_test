#!/usr/bin/env bash
# AutoGLM 测试系统 Linux/macOS 启动脚本
#
# 用法:
#   ./run_test.sh test_cases/example_suite.yaml
#   ./run_test.sh test_cases/example_suite.yaml --tags 搜索 --priority P0

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# 检查 Python
if command -v python3 &>/dev/null; then
    PY=python3
elif command -v python &>/dev/null; then
    PY=python
else
    echo "错误: 未找到 Python，请先安装 Python 3.11+"
    exit 1
fi

# 检查依赖
$PY -c "import yaml, jinja2, dotenv" 2>/dev/null || {
    echo "安装依赖..."
    $PY -m pip install pyyaml jinja2 python-dotenv --quiet
}

# 默认参数
if [ $# -eq 0 ]; then
    echo "用法: $0 <suite_path> [options]"
    echo ""
    echo "示例:"
    echo "  $0 test_cases/example_suite.yaml"
    echo "  $0 test_cases/example_suite.yaml --tags 搜索,核心流程"
    echo "  $0 test_cases/example_suite.yaml --priority P0,P1"
    echo "  $0 test_cases/example_suite.yaml --stop-on-failure"
    echo "  $0 test_cases/example_suite.yaml --output results/run_001"
    exit 1
fi

exec $PY -m autoglm_test run "$@"
