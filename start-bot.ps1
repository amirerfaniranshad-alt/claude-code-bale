<#
    Starts the Bale -> Claude Code bot (app\, fork of overwirehq/claude-code-telegram v1.9.0).

    Usage:
        .\start-bot.ps1              # runs in this terminal (Ctrl+C to stop)
        .\start-bot.ps1 -Background  # hidden process, logs in app\logs\, PID in app\logs\bot.pid

    Starting the bot also resumes it after an intentional .\stop-bot.ps1
    (removes app\data\bot.paused, which the watchdog respects).
#>
param([switch]$Background)

$ErrorActionPreference = "Stop"
$App = Join-Path $PSScriptRoot "app"
$Python = Join-Path $App ".venv\Scripts\python.exe"
$LogDir = Join-Path $App "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

# Manual start re-enables the watchdog after .\stop-bot.ps1 paused it.
Remove-Item (Join-Path $App "data\bot.paused") -Force -ErrorAction SilentlyContinue

# Bale (tapi.bale.ai) is reachable from Iran directly. Make sure httpx skips
# HTTPS_PROXY for it while the system proxy stays available to Claude.
$hosts = @()
foreach ($h in ((@($env:NO_PROXY, "tapi.bale.ai") -join ",") -split ",")) {
    $t = $h.Trim()
    if ($t -and ($hosts -notcontains $t)) { $hosts += $t }
}
$env:NO_PROXY = $hosts -join ","

if ($Background) {
    # The desktop app injects ANTHROPIC_* only into its own CLI children;
    # never let a shell that inherited those leak them into the bot. .env is
    # the base and desktop_gateway.py follows the desktop app's live gateway.
    Get-ChildItem Env: | Where-Object { $_.Name -match '^(CLAUDE|ANTHROPIC)' } |
        ForEach-Object { Remove-Item -Path ("Env:" + $_.Name) -ErrorAction SilentlyContinue }

    $Out = Join-Path $LogDir "bot.out.log"
    $Err = Join-Path $LogDir "bot.err.log"
    $p = Start-Process -FilePath $Python -ArgumentList "-u", "-m", "src.main" `
        -WorkingDirectory $App -WindowStyle Hidden `
        -RedirectStandardOutput $Out -RedirectStandardError $Err -PassThru
    $p.Id | Out-File -Encoding ascii (Join-Path $LogDir "bot.pid")
    Write-Host "Bot started in background. PID=$($p.Id)  logs: $Out"
} else {
    Set-Location $App
    & $Python -u -m src.main @args
}
