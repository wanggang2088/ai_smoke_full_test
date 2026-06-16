#!/bin/bash
echo "============================================================"
echo "  AutoGLM 冒烟测试框架 - 一键部署脚本 (Linux/macOS)"
echo "============================================================"
echo

# 检查 Python
echo "[1/5] 检查 Python 环境..."
if ! command -v python3 &> /dev/null; then
    echo "  ❌ 未找到 Python3，请先安装 Python 3.11+"
    exit 1
fi
echo "  ✅ $(python3 --version)"

# 检查 ADB
echo "[2/5] 检查 ADB 环境..."
if ! command -v adb &> /dev/null; then
    echo "  ❌ 未找到 ADB，请先安装 Android Platform Tools"
    echo "  下载地址: https://developer.android.com/tools/releases/platform-tools"
    exit 1
fi
echo "  ✅ ADB 已安装"

# 检查设备
if adb devices | grep -q "device$"; then
    echo "  ✅ 已检测到 Android 设备"
else
    echo "  ⚠️  未检测到 Android 设备，请用 USB 连接手机并开启 USB 调试"
fi

# 安装 Open-AutoGLM（已随分享包打入同级 ../Open-AutoGLM）
echo "[3/5] 安装 Open-AutoGLM（底层 Agent 能力）..."
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
AUTOGLM_DIR="$SCRIPT_DIR/../Open-AutoGLM"
if [ -f "$AUTOGLM_DIR/setup.py" ]; then
    python3 -m pip install -e "$AUTOGLM_DIR" -q
    echo "  ✅ Open-AutoGLM 安装完成"
else
    echo "  ⚠️  未找到 Open-AutoGLM 目录，跳过"
fi

# 安装依赖
echo "[4/5] 安装测试框架依赖..."
python3 -m pip install -r "$SCRIPT_DIR/requirements.txt" -q
echo "  ✅ 依赖安装完成"

# 配置 API Key
echo "[5/5] 配置 API Key..."
if [ ! -f "$SCRIPT_DIR/.env" ]; then
    if [ -f "$SCRIPT_DIR/.env.example" ]; then
        cp "$SCRIPT_DIR/.env.example" "$SCRIPT_DIR/.env"
    else
        echo "AUTOGLM_API_KEY=your-api-key-here" > "$SCRIPT_DIR/.env"
    fi
    echo "  ✅ 已创建 .env 文件，请编辑填入 API Key"
else
    echo "  ✅ .env 文件已存在"
fi

echo
echo "============================================================"
echo "  部署完成！"
echo "============================================================"
echo
echo "  下一步："
echo "  1. 编辑 .env 文件，填入智谱 BigModel API Key（目前免费）"
echo "  2. 用 USB 连接 Android 手机，开启 USB 调试"
echo "  3. 运行测试：python3 -m autoglm_test run test_cases/example_suite.yaml"
echo
