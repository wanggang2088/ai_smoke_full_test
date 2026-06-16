@echo off
chcp 65001 >nul
echo ============================================================
echo   AutoGLM 冒烟测试框架 - 一键部署脚本 (Windows)
echo ============================================================
echo.

:: 检查 Python
echo [1/5] 检查 Python 环境...
py --version >nul 2>&1
if errorlevel 1 (
    echo   ❌ 未找到 Python，请先安装 Python 3.11+
    echo   下载地址: https://www.python.org/downloads/
    pause
    exit /b 1
)
for /f "tokens=2" %%i in ('py --version 2^>^&1') do echo   ✅ Python %%i

:: 检查 ADB
echo [2/5] 检查 ADB 环境...
adb version >nul 2>&1
if errorlevel 1 (
    echo   ❌ 未找到 ADB，请先安装 Android Platform Tools
    echo   下载地址: https://developer.android.com/tools/releases/platform-tools
    pause
    exit /b 1
)
echo   ✅ ADB 已安装

:: 检查设备连接
adb devices | findstr "device$" >nul 2>&1
if errorlevel 1 (
    echo   ⚠️  未检测到 Android 设备，请用 USB 连接手机并开启 USB 调试
) else (
    echo   ✅ 已检测到 Android 设备
)

:: 安装 Open-AutoGLM（已随分享包打入同级 ..\Open-AutoGLM）
echo [3/5] 安装 Open-AutoGLM（底层 Agent 能力）...
if exist "..\Open-AutoGLM\setup.py" (
    py -m pip install -e "..\Open-AutoGLM\" -q
    echo   ✅ Open-AutoGLM 安装完成
) else (
    echo   ⚠️  未找到 Open-AutoGLM 目录，跳过（仅影响真机执行，不影响用例生成）
)

:: 安装测试框架依赖
echo [4/5] 安装测试框架依赖...
py -m pip install -r requirements.txt -q
echo   ✅ 依赖安装完成

:: 配置 API Key
echo [5/5] 配置 API Key...
if not exist ".env" (
    if exist ".env.example" (
        copy .env.example .env >nul
        echo   ✅ 已创建 .env 文件，请编辑填入 API Key
        echo   文件位置: %cd%\.env
        echo   智谱 BigModel API Key 申请: https://open.bigmodel.cn/
    ) else (
        echo AUTOGLM_API_KEY=your-api-key-here> .env
        echo   ✅ 已创建 .env 文件，请编辑填入 API Key
    )
) else (
    echo   ✅ .env 文件已存在
)

echo.
echo ============================================================
echo   部署完成！
echo ============================================================
echo.
echo   下一步：
echo   1. 编辑 .env 文件，填入智谱 BigModel API Key（目前免费）
echo   2. 用 USB 连接 Android 手机，开启 USB 调试
echo   3. 运行测试：py -m autoglm_test run test_cases/example_suite.yaml
echo.
pause
