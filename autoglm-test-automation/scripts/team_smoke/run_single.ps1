# run_single.ps1 -- run ONE case from _singles/ for debugging.
# =============================================================================
# NOTE: This file is intentionally ASCII-only.
#   PowerShell reads .ps1 as GBK(936) on Chinese Windows unless there is a BOM.
#   A UTF-8 (no BOM) script with Chinese text gets mis-decoded and the parser
#   breaks on things like `if (...) { ... }` (observed: MissingEndCurlyBrace).
#   Case titles are still Chinese -- they come from the YAML at runtime, which
#   is read by Python (UTF-8), not by PowerShell.
#
# Why single-case runs:
#   The gate subset needs 1~2h per full round, and one failing case can leave
#   the desktop in a bad state for the next one. Running one at a time isolates
#   that and makes the fix->verify loop fast.
#
# Usage:
#   .\run_single.ps1 -List                     # list available cases
#   .\run_single.ps1 -Index 1                  # run by number
#   .\run_single.ps1 -CaseId SF-202310-874321-14
#   .\run_single.ps1 -Index 1 -DeviceId <serial>
#
# Output:
#   _singles_run\<tag>\report.html | report.json | screenshots\
#   _singles_run\<tag>.log
# =============================================================================

[CmdletBinding()]
param(
    [int]$Index = 0,
    [string]$CaseId = "",
    [switch]$List,
    [string]$DeviceId = "16306705AR100136",
    [ValidateSet("all", "failed_only", "none")]
    [string]$Record = "all",
    [string[]]$ExtraArgs = @()
)

# Make the pipeline decode Python's UTF-8 stdout correctly (else CJK is garbled).
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding           = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING     = "utf-8"
$env:PYTHONUTF8           = "1"

$pkgRoot    = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$singlesDir = Join-Path $pkgRoot "scripts\team_smoke\smoke_cases\launcher\_singles"
$runRoot    = Join-Path $pkgRoot "scripts\team_smoke\smoke_cases\launcher\_singles_run"

if (-not (Test-Path $singlesDir)) {
    Write-Error "singles dir not found: $singlesDir"
    exit 1
}

$files = Get-ChildItem $singlesDir -Filter "*.yaml" | Sort-Object Name

if ($List -or ($Index -le 0 -and -not $CaseId)) {
    Write-Host ""
    Write-Host "Available single cases:" -ForegroundColor Cyan
    Write-Host ""
    foreach ($f in $files) {
        $num = $f.BaseName.Split('_')[0]
        # Read the suite name from YAML as UTF-8 so Chinese titles show up.
        $line = Get-Content $f.FullName -Encoding UTF8 |
                Where-Object { $_ -match '^\s*name:\s*' } |
                Select-Object -First 1
        $desc = $line -replace '^\s*name:\s*', ''
        Write-Host ("  {0}. {1}" -f $num, $desc)
    }
    Write-Host ""
    Write-Host "Run:  .\run_single.ps1 -Index <n>" -ForegroundColor Yellow
    Write-Host ""
    exit 0
}

if ($CaseId) {
    $target = $files | Where-Object { $_.Name -like "*$CaseId*" } | Select-Object -First 1
    if (-not $target) {
        Write-Error "case id not found: $CaseId"
        exit 1
    }
} else {
    $target = $files | Where-Object { [int]($_.BaseName.Split('_')[0]) -eq $Index } | Select-Object -First 1
    if (-not $target) {
        Write-Error "index not found: $Index (use -List)"
        exit 1
    }
}

$tag     = $target.BaseName
$outDir  = Join-Path $runRoot $tag
$logFile = Join-Path $runRoot "$tag.log"
New-Item -ItemType Directory -Path $runRoot -Force | Out-Null

Write-Host ""
Write-Host ("=" * 70) -ForegroundColor Cyan
Write-Host "  single case : $tag" -ForegroundColor Cyan
Write-Host "  suite file  : $($target.Name)"
Write-Host "  device      : $DeviceId"
Write-Host "  output      : $outDir"
Write-Host ("=" * 70) -ForegroundColor Cyan
Write-Host ""

Push-Location $pkgRoot
try {
    $cmd = @(
        "-m", "autoglm_test", "run", $target.FullName,
        "--output", $outDir,
        "--device-id", $DeviceId,
        "--record", $Record
    ) + $ExtraArgs

    & py @cmd 2>&1 | Tee-Object -FilePath $logFile
    $code = $LASTEXITCODE
}
finally {
    Pop-Location
}

Write-Host ""
Write-Host ("=" * 70) -ForegroundColor Cyan
Write-Host "  done (exit $code)" -ForegroundColor Cyan
Write-Host "  report : $outDir\report.html"
Write-Host "  log    : $logFile"
Write-Host ("=" * 70) -ForegroundColor Cyan

exit $code
