<#
  把方舟主库的框架代码与用例文档同步进本仓库（单向：方舟主库 -> 本仓库）。

  用法（在本仓库根目录下）：
    .\sync_from_fangzhou.ps1              # 预演，只打印将发生的改动，不落盘
    .\sync_from_fangzhou.ps1 -Apply       # 真正执行
    .\sync_from_fangzhou.ps1 -Apply -Force        # 忽略覆盖风险强行同步
    .\sync_from_fangzhou.ps1 -SkipCheck           # 跳过覆盖风险检测
    .\sync_from_fangzhou.ps1 -Apply -FangzhouRoot D:\other\path

  === 覆盖风险检测（默认开启）===
  同步前调 check_sync_conflicts.py，找出「目标侧独有」或「双向分叉」的文件并
  **中止同步**。robocopy 是单向覆盖且丢东西时不报错，而 GitLab 仓库已有多人提交
  —— 静默丢失他人改动是这套流程最大的风险。真要覆盖时用 -Force 显式表态。

  链路（2026-08 起简化为两段）：
    方舟主库 --[本脚本]--> 本仓库（= GitLab 源仓库）--[git push]--> GitLab
  本目录**自身就是 GitLab 源仓库**（remote: gitlab.transsion.com/gang.wang/aismoke.git），
  同步完直接在此 git add/commit/push 即可。
  原先中转到 D:\code\aismoke 的 sync_to_gitlab.ps1 已废弃删除，不要再找它。

  === 为什么用 robocopy /E 而不是 /MIR ===
  /E 只增量覆盖、**不删除**目标独有文件。本仓库里有主库不存在的内容必须保住：
    - .env.keys.enc                             加密后的 key 池（按 .gitignore 例外规则入库）
    - tests\test_runner_secrets_case_ref.py     本仓库侧独有的用例引用测试
  用 /MIR 会把它们删掉。

  === 为什么排除 setup.bat / setup.sh ===
  这两个文件**按各自目录结构适配过**，路径不同，覆盖会直接搞坏本仓库的安装流程：
    主库:   ..\..\07-参考\Open-AutoGLM      （Open-AutoGLM 在主库的 07-参考 下）
    本仓库: ..\Open-AutoGLM                （本仓库把 Open-AutoGLM 平铺在根目录）
  本仓库侧还多一步 ffmpeg 检查（录屏用）。若主库的安装脚本有实质改动，
  需要**人工搬运**到本仓库版本，不能靠同步。

  === 为什么排除 .secrets 与 .env ===
  主库的 scripts\team_smoke\.secrets\ 下有**真实** credentials.yaml。
  本仓库要推到 GitLab，同步进去等于把凭据泄漏到仓库。
  （.gitignore 也拦，但不能只靠最后一道防线。）
#>
param(
    [switch]$Apply,
    [switch]$Force,
    [switch]$SkipCheck,
    [string]$FangzhouRoot = "..\方舟1.0-研发自测冒烟"
)

$ErrorActionPreference = "Stop"
$Share = $PSScriptRoot

# 解析方舟主库根目录（相对分享包位置，或用户显式指定的绝对路径）
$fzRoot = if ([System.IO.Path]::IsPathRooted($FangzhouRoot)) {
    $FangzhouRoot
} else {
    Join-Path $Share $FangzhouRoot
}
if (-not (Test-Path $fzRoot)) {
    Write-Error "找不到方舟主库: $fzRoot（用 -FangzhouRoot 指定）"
    exit 1
}
$fzRoot = (Resolve-Path $fzRoot).Path

# ---- 同步任务：源 -> 目标 ----
$tasks = @(
    @{
        Name = "框架代码 autoglm-test-automation"
        Src  = Join-Path $fzRoot "04-工具\autoglm-test-automation"
        Dst  = Join-Path $Share  "autoglm-test-automation"
    },
    @{
        # 底层 Agent 能力（PhoneAgent）。分享包把它平铺在根目录，
        # 主库放在 07-参考 下 —— 这也是两边 setup.bat 路径不同的原因。
        Name = "底层 Agent Open-AutoGLM"
        Src  = Join-Path $fzRoot "07-参考\Open-AutoGLM"
        Dst  = Join-Path $Share  "Open-AutoGLM"
    },
    @{
        Name = "用例文档 08-详细设计\01-用例生成"
        Src  = Join-Path $fzRoot "08-详细设计\01-用例生成"
        Dst  = Join-Path $Share  "08-详细设计\01-用例生成"
    }
)

# 排除目录：构建/缓存产物、执行中间产物、密钥目录（与 .gitignore 一致）
#
# 注意 work：整个目录都排除（不只 rom）。work\rom 是刷机 ROM 的下载/解包产物，
# 实测 **114 GB**（单个 super.img 就有 11 GB）；work\device_update 是刷机器
# （device_update.exe + SPRD_CmdDloader + img2simg），实测 397 MB / 165 文件。
# 它是 team_flash 运行时下载的临时物，不是代码。漏掉这条会让同步跑到天荒地老、
# 甚至撑爆磁盘。work\tools（380 MB 刷机工具）同理，由各人本地准备。
# _run_results：单次执行的结果目录，内含录屏 mp4（实测 58 MB / 20 个文件）。
# 只写 screenshots 拦不住它 —— 录屏就落在 _run_results 根下，不在 screenshots 子目录里。
$excludeDirs = @(
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".hypothesis",
    "_record_runs", "_poc_runs", "test_results", "_run_results",
    "screenshots", "screenshots_marked", "*.egg-info", ".secrets",
    "work"
)
# 排除文件：
#   凭据/环境         .env / credentials*.yaml —— 分享包要推 GitLab，绝不能带真实凭据
#   目录结构相关      setup.bat / setup.sh —— 见文件头说明，需人工搬运
#   开发临时产物      _diag_dump / _probe_load / pytest_*.txt 等，不该进团队分享包
$excludeFiles = @(
    "*.pyc", "*.pyo", ".env", "_run.log",
    "credentials.yaml", "credentials.local.yaml",
    "setup.bat", "setup.sh",
    "_diag_dump.txt", "_probe_load.py", "_view_retry.py",
    "pytest_out.txt", "pytest_err.txt"
)

$mode = if ($Apply) { "执行" } else { "预演（不落盘）" }
Write-Host "`n===== 方舟主库 -> 分享包 同步：$mode =====" -ForegroundColor Cyan
Write-Host "方舟主库: $fzRoot"
Write-Host "分享包:   $Share`n"

# ---- 覆盖风险检测（robocopy /E 会静默盖掉目标侧独有改动）----
# 为什么必须前置：GitLab 仓库已有多人提交，覆盖式同步丢东西时**不报错**。
# 实测出过两次事故：runner.py 双向分叉丢掉更详细的 adb 报错；
# test_runner.py 被拷进仓库但实现没跟上，造成 42 个测试失败。
if (-not $SkipCheck) {
    $checker = Join-Path $Share "check_sync_conflicts.py"
    if (-not (Test-Path $checker)) {
        Write-Host "警告: 未找到 check_sync_conflicts.py，跳过覆盖风险检测" -ForegroundColor DarkYellow
    } else {
        $anyConflict = $false
        foreach ($t in $tasks) {
            if (-not (Test-Path $t.Src) -or -not (Test-Path $t.Dst)) { continue }
            Write-Host "---- 检测: $($t.Name) ----" -ForegroundColor DarkCyan
            & py $checker $t.Src $t.Dst --quiet
            if ($LASTEXITCODE -eq 1) { $anyConflict = $true }
            elseif ($LASTEXITCODE -gt 1) {
                Write-Host "  检测器异常（退出码 $LASTEXITCODE），按有冲突处理" -ForegroundColor Red
                $anyConflict = $true
            }
        }
        if ($anyConflict) {
            if ($Force) {
                Write-Host "`n-Force 已指定：忽略上述覆盖风险，继续同步。" -ForegroundColor Yellow
            } else {
                Write-Host "`n已中止。确认目标侧改动可丢弃后，加 -Force 再跑；" -ForegroundColor Red
                Write-Host "或先把目标侧改动搬回方舟主库。" -ForegroundColor Red
                exit 1
            }
        } else {
            Write-Host "`n覆盖风险检测通过。OK`n" -ForegroundColor Green
        }
    }
}

$failed = $false
foreach ($t in $tasks) {
    Write-Host "---- $($t.Name) ----" -ForegroundColor Yellow
    if (-not (Test-Path $t.Src)) {
        Write-Host "  跳过：源不存在 $($t.Src)" -ForegroundColor DarkYellow
        continue
    }

    # /FFT：按 2 秒粒度比时间戳。默认的亚秒精度会把内容完全相同的文件误判成
    # "较旧的"（实测 phone_agent\config\apps.py 哈希/大小/分钟级时间全同却仍被标记），
    # 导致每次跑都显示有改动、看不出来到底同步干净了没有。
    $args = @($t.Src, $t.Dst, "/E", "/FFT", "/XD") + $excludeDirs + @("/XF") + $excludeFiles +
            @("/NFL", "/NDL", "/NP", "/NJH")
    if (-not $Apply) { $args += "/L" }        # /L = list only，robocopy 自带的预演

    & robocopy @args | Where-Object { $_ -match "\S" } | Select-Object -Last 8
    if ($LASTEXITCODE -ge 8) {
        Write-Host "  robocopy 失败（退出码 $LASTEXITCODE）" -ForegroundColor Red
        $failed = $true
    }
}

if ($failed) { exit 1 }

Write-Host "`n===== 完成 =====" -ForegroundColor Green
if (-not $Apply) {
    Write-Host "以上为预演结果。确认无误后加 -Apply 真正执行：" -ForegroundColor Yellow
    Write-Host "  .\sync_from_fangzhou.ps1 -Apply"
} else {
    Write-Host "下一步：" -ForegroundColor Yellow
    Write-Host "  1. 检查 setup.bat / setup.sh 是否需要人工搬运主库的改动（本脚本刻意不覆盖）"
    Write-Host "  2. 本目录就是 GitLab 源仓库，按文件显式提交（勿用 git add -A，工作区有大量运行产物）："
    Write-Host "       git status"
    Write-Host "       git add <改动文件>; git commit -m `"...`"; git push"
}
