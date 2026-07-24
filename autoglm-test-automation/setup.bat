@echo off
chcp 936 >nul
echo ============================================================
echo   AutoGLM ð�̲��Կ�� - һ������ű� (Windows)
echo ============================================================
echo.

:: ��� Python
echo [1/6] ��� Python ����...
py --version >nul 2>&1
if errorlevel 1 (
    echo   [X] δ�ҵ� Python�����Ȱ�װ Python 3.11+
    echo   ���ص�ַ: https://www.python.org/downloads/
    pause
    exit /b 1
)
for /f "tokens=2" %%i in ('py --version 2^>^&1') do echo   [OK] Python %%i

:: ��� ADB
echo [2/6] ��� ADB ����...
adb version >nul 2>&1
if errorlevel 1 (
    echo   [X] δ�ҵ� ADB�����Ȱ�װ Android Platform Tools
    echo   ���ص�ַ: https://developer.android.com/tools/releases/platform-tools
    pause
    exit /b 1
)
echo   [OK] ADB �Ѱ�װ

:: ����豸����
adb devices | findstr "device$" >nul 2>&1
if errorlevel 1 (
    echo   [!] δ��⵽ Android �豸������ USB �����ֻ������� USB ����
) else (
    echo   [OK] �Ѽ�⵽ Android �豸
)

:: ��� ffmpeg��¼���ã���������
echo [3/6] ��� ffmpeg��¼������ѡ��...
ffmpeg -version >nul 2>&1
if errorlevel 1 (
    echo   [!] δ�ҵ� ffmpeg����Ӱ��ʧ������¼����������ð��ִ�У�
    echo   ���ص�ַ: https://www.gyan.dev/ffmpeg/builds/  ��ѹ��� bin Ŀ¼���� PATH
) else (
    echo   [OK] ffmpeg �Ѱ�װ
)

:: ��װ Open-AutoGLM���������������ͬ�� ..\Open-AutoGLM��
echo [4/6] ��װ Open-AutoGLM���ײ� Agent ������...
if exist "..\Open-AutoGLM\setup.py" (
    py -m pip install -e "..\Open-AutoGLM" -q
    echo   [OK] Open-AutoGLM ��װ���
) else (
    echo   [!] δ�ҵ� Open-AutoGLM Ŀ¼����������Ӱ�����ִ�У���Ӱ���������ɣ�
)

:: ��װ���Կ������
echo [5/6] ��װ���Կ������...
py -m pip install -r requirements.txt -q
echo   [OK] ������װ���

:: ���� API Key���ȱ��� .env���ٽ������벢 setx ���û�����������
echo [6/6] ���� API Key...
if not exist ".env" (
    if exist ".env.example" (
        copy .env.example .env >nul
        echo   [OK] �Ѵ��� .env �ļ�����༭���� API Key
        echo   �ļ�λ��: %cd%\.env
        echo   ���� BigModel API Key ����: https://open.bigmodel.cn/
    ) else (
        echo AUTOGLM_API_KEY=your-api-key-here> .env
        echo   [OK] �Ѵ��� .env �ļ�����༭���� API Key
    )
) else (
    echo   [OK] .env �ļ��Ѵ���
)
set "APIKEY="
set /p "APIKEY=  ���������� BigModel API Key��ֱ�ӻس��������Ժ�����д�� .env��: "
if defined APIKEY (
    setx AUTOGLM_API_KEY "%APIKEY%" >nul
    set "AUTOGLM_API_KEY=%APIKEY%"
    echo   [OK] ��д���û��������� AUTOGLM_API_KEY���¿��ն���Ч��������ִ�ж��˱�����
) else (
    echo   [!] δ���룻�����б༭ .env ���ֶ�ִ�У�setx AUTOGLM_API_KEY "���key"
)

echo.
echo ============================================================
echo   ������ɣ�
echo ============================================================
echo.
echo   ��һ����
echo   1. �༭ .env �ļ����������� BigModel API Key��Ŀǰ��ѣ�
echo   2. �� USB ���� Android �ֻ������� USB ����
echo   3. ���в��ԣ�py -m autoglm_test run test_cases/example_suite.yaml
echo.
pause
exit /b 0