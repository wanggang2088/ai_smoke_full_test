# =============================================================================
# run_launcher.ps1 — Launcher 冒烟全量执行封装，解决 Windows PowerShell 中文/emoji 乱码
# -----------------------------------------------------------------------------
# 背景:
#   PowerShell 默认控制台活动代码页 CP936(GBK)。autoglm_test 的 stdout 已在
#   程序内 reconfigure 为 UTF-8；当输出走 `| Tee-Object` 管道时，由 PowerShell
#   按 [Console]::OutputEncoding 解码字节流。若仍为 GBK 则中文/emoji 全乱码
#   （如 "鐢ㄤ緥鑷姩鍖?"），且写入的 _run.log 也会是乱码。
#
#   关键修复：把 [Console]::OutputEncoding 切到 UTF-8，让管道按 UTF-8 解码。
#   （单独设 $env:PYTHONIOENCODING 对管道场景无效，故此处不依赖它。）
#
# 本脚本一次性:
#   1. 把 [Console]::OutputEncoding / $OutputEncoding 切到 UTF-8（仅当前会话）
#   2. 设置 PYTHONIOENCODING / PYTHONUTF8 兜底（直接控制台输出场景）
#   3. 执行 launcher 全量冒烟，输出同时落盘 _run.log（UTF-8）
#
# 用法:
#   # 直接跑全量 194 条（默认设备/默认输出目录）
#   .\run_launcher.ps1
#
#   # 覆盖设备号
#   .\run_launcher.ps1 -DeviceId 16306705AR100136
#
#   # 透传额外参数给 autoglm_test run（例如只跑 P0、失败即停）
#   .\run_launcher.ps1 -ExtraArgs '--priority','P0','--stop-on-failure'
#
# 说明:
#   - 工作目录无关：脚本内部以 autoglm-test-automation 包根为 cwd 运行，
#     路径与原始命令保持一致，可从任意目录调用。
#   - 退出码透传 autoglm_test，便于流水线判断成败。
# =============================================================================

[CmdletBinding()]
param(
    # ADB 设备 ID（默认沿用原始全量命令中的设备号）
    [string]$DeviceId = "16306705AR100136",

    # 套件 YAML 路径（相对包根）
    [string]$SuitePath = "scripts\team_smoke\smoke_cases\framework_base\framework-power.yaml",

    # 输出目录（相对包根）
    [string]$Output = "scripts\team_smoke\smoke_cases\framework_base\_gate_run",

    # 录屏保留策略: all / failed_only / none
    [ValidateSet("all", "failed_only", "none")]
    [string]$Record = "failed_only",

    # 日志文件路径（相对包根）
    [string]$LogFile = "scripts\team_smoke\smoke_cases\framework_base\_gate_run.log",

    # 透传给 `autoglm_test run` 的额外参数
    [string[]]$ExtraArgs = @()
)

# --- 1. 编码对齐：让 PowerShell 管道按 UTF-8 解码（核心修复） ---
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding           = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING     = "utf-8"
$env:PYTHONUTF8           = "1"

# --- 2. 定位包根（scripts\team_smoke 的上两级即 autoglm-test-automation） ---
$here    = Split-Path -Parent $MyInvocation.MyCommand.Path   # ...\scripts\team_smoke
$pkgRoot = Split-Path -Parent (Split-Path -Parent $here)     # ...\autoglm-test-automation

Push-Location $pkgRoot
try {
    Write-Host "[run_launcher] 包根: $pkgRoot" -ForegroundColor Cyan
    Write-Host "[run_launcher] 套件: $SuitePath" -ForegroundColor Cyan
    Write-Host "[run_launcher] 设备: $DeviceId" -ForegroundColor Cyan
    Write-Host "[run_launcher] 输出: $Output" -ForegroundColor Cyan
    Write-Host "[run_launcher] 日志: $LogFile" -ForegroundColor Cyan

    # --- 3. 组装并执行全量命令，输出同时落盘日志 ---
    py -m autoglm_test run $SuitePath `
        --device-id $DeviceId `
        --output $Output `
        --record $Record `
        @ExtraArgs 2>&1 | Tee-Object -FilePath $LogFile

    $code = $LASTEXITCODE
}
finally {
    Pop-Location
}

exit $code
