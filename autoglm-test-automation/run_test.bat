@echo off
REM AutoGLM 测试系统 Windows 启动脚本
REM
REM 用法:
REM   run_test.bat test_cases\example_suite.yaml
REM   run_test.bat test_cases\example_suite.yaml --tags 搜索 --priority P0

cd /d "%~dp0"

REM 检查 Python
where py >nul 2>&1 && (set PY=py) || (
    where python >nul 2>&1 && (set PY=python) || (
        echo 错误: 未找到 Python，请先安装 Python 3.11+
        exit /b 1
    )
)

REM 检查依赖
%PY% -c "import yaml, jinja2, dotenv" 2>nul || (
    echo 安装依赖...
    %PY% -m pip install pyyaml jinja2 python-dotenv --quiet
)

REM 无参数时显示帮助
if "%~1"=="" (
    echo 用法: %~nx0 ^<suite_path^> [options]
    echo.
    echo 示例:
    echo   %~nx0 test_cases\example_suite.yaml
    echo   %~nx0 test_cases\example_suite.yaml --tags 搜索,核心流程
    echo   %~nx0 test_cases\example_suite.yaml --priority P0,P1
    echo   %~nx0 test_cases\example_suite.yaml --stop-on-failure
    echo   %~nx0 test_cases\example_suite.yaml --output results\run_001
    exit /b 1
)

%PY% -m autoglm_test run %*
