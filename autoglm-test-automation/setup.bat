@echo off
chcp 936 >nul
echo ============================================================
echo   AutoGLM 冒烟测试框架 - 一键部署脚本 (Windows)
echo ============================================================
echo.

:: 检查 Python
echo [1/6] 检查 Python 环境...
py --version >nul 2>&1
if errorlevel 1 (
    echo   [X] 未找到 Python，请先安装 Python 3.11+
    echo   下载地址: https://www.python.org/downloads/
    pause
    exit /b 1
)
for /f "tokens=2" %%i in ('py --version 2^>^&1') do echo   [OK] Python %%i

:: 检查 ADB
echo [2/6] 检查 ADB 环境...
adb version >nul 2>&1
if errorlevel 1 (
    echo   [X] 未找到 ADB，请先安装 Android Platform Tools
    echo   下载地址: https://developer.android.com/tools/releases/platform-tools
    pause
    exit /b 1
)
echo   [OK] ADB 已安装

:: 检查设备连接
adb devices | findstr "device$" >nul 2>&1
if errorlevel 1 (
    echo   [!] 未检测到 Android 设备，请用 USB 连接手机并开启 USB 调试
) else (
    echo   [OK] 已检测到 Android 设备
)

:: 检查 ffmpeg（录屏用，软依赖）
echo [3/6] 检查 ffmpeg（录屏，可选）...
ffmpeg -version >nul 2>&1
if errorlevel 1 (
    echo   [!] 未找到 ffmpeg（仅影响失败用例录屏，不阻塞冒烟执行）
    echo   下载地址: https://www.gyan.dev/ffmpeg/builds/  解压后把 bin 目录加入 PATH
) else (
    echo   [OK] ffmpeg 已安装
)

:: 安装 Open-AutoGLM（已随分享包打入同级 ..\Open-AutoGLM）
echo [4/6] 安装 Open-AutoGLM（底层 Agent 能力）...
if exist "..\Open-AutoGLM\setup.py" (
    py -m pip install -e "..\Open-AutoGLM" -q
    if errorlevel 1 goto :fail_pip_autoglm
    echo   [OK] Open-AutoGLM 安装完成
) else (
    echo   [!] 未找到 Open-AutoGLM 目录，跳过（仅影响真机执行，不影响用例生成）
)

:: 安装测试框架依赖
echo [5/6] 安装测试框架依赖...
py -m pip install -r requirements.txt -q
if errorlevel 1 goto :fail_pip_requirements
echo   [OK] 依赖安装完成

:: 配置 API Key（先备好 .env，再交互输入并 setx 到用户环境变量）
echo [6/6] 配置 API Key...
if not exist ".env" (
    if exist ".env.example" (
        copy .env.example .env >nul
        echo   [OK] 已创建 .env 文件，请编辑填入 API Key
        echo   文件位置: %cd%\.env
        echo   智谱 BigModel API Key 申请: https://open.bigmodel.cn/
    ) else (
        echo AUTOGLM_API_KEY=your-api-key-here> .env
        echo   [OK] 已创建 .env 文件，请编辑填入 API Key
    )
) else (
    echo   [OK] .env 文件已存在
)
set "APIKEY="
set /p "APIKEY=  请输入智谱 BigModel API Key（直接回车跳过，稍后自行写入 .env）: "
if defined APIKEY (
    setx AUTOGLM_API_KEY "%APIKEY%" >nul
    set "AUTOGLM_API_KEY=%APIKEY%"
    echo   [OK] 已写入用户环境变量 AUTOGLM_API_KEY（新开终端生效；插件真机执行读此变量）
) else (
    echo   [!] 未输入；请自行编辑 .env 或手动执行：setx AUTOGLM_API_KEY "你的key"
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
exit /b 0

:fail_pip_autoglm
echo   [X] Open-AutoGLM 安装失败：pip 返回非 0，请看上面 pip 的报错
goto :fail_pip_common

:fail_pip_requirements
echo   [X] 依赖安装失败：pip 返回非 0，请看上面 pip 的报错
goto :fail_pip_common

:fail_pip_common
echo   常见原因：网络或代理不通、pip 源不可用、安装过程被 Ctrl+C 中断
echo   处理后重新运行本脚本
pause
exit /b 1
