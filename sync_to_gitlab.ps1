<#
  把本分享包同步到 GitLab 本地仓库（替代手动拷贝）。

  用法（在分享包根目录下）：
    .\sync_to_gitlab.ps1                  # 同步到默认目标 D:\code\aismoke
    .\sync_to_gitlab.ps1 -Dest D:\path    # 指定其它本地仓库

  行为：
    - 用 robocopy /E 增量覆盖（拷贝新增/更新文件），**不删除**目标里源没有的文件
      （保护仓库独有文件，如手工维护的 AI冒烟测试.md）。
    - 自动排除 .git / 中间产物 / __pycache__ / .env 等（与 .gitignore 一致），
      避免把垃圾或密钥同步进仓库。
    - 同步后请到目标仓库 git add/commit/push。

  注：若确实想让仓库完全镜像分享包（删除仓库里多余文件），把 /E 改成 /MIR——
      但请先确认仓库没有需要保留的独有文件。
#>
param([string]$Dest = "D:\code\aismoke")

$Src = $PSScriptRoot

if (-not (Test-Path (Join-Path $Dest ".git"))) {
    Write-Error "目标 '$Dest' 不是 git 仓库（未找到 .git），已中止以防误同步。"
    exit 1
}

Write-Host "同步：$Src" -ForegroundColor Cyan
Write-Host "  ->  $Dest" -ForegroundColor Cyan

robocopy $Src $Dest /E `
    /XD ".git" "__pycache__" "_record_runs" "_poc_runs" "test_results" ".pytest_cache" ".mypy_cache" "screenshots" "screenshots_marked" "*.egg-info" ".secrets" `
    /XF "*.pyc" "*.pyo" ".env" "_run.log" "credentials.yaml" "credentials.local.yaml" `
    /NFL /NDL /NP

if ($LASTEXITCODE -ge 8) {
    Write-Error "robocopy 失败（退出码 $LASTEXITCODE）"
    exit 1
} else {
    Write-Host "同步完成（robocopy code $LASTEXITCODE）。" -ForegroundColor Green
    Write-Host "下一步：" -ForegroundColor Yellow
    Write-Host "  cd `"$Dest`""
    Write-Host "  git status   # 确认改动"
    Write-Host "  git add -A; git commit -m `"sync from share package`"; git push"
}
