<#
    Stops the Bale -> Claude Code bot started with .\start-bot.ps1 -Background
    (falls back to killing any python process running this app's src.main).

    This is an INTENTIONAL stop: it writes app\data\bot.paused so the
    autostart watchdog (bot-watchdog.ps1 / the ClaudeBaleRemoteWatchdog
    scheduled task) does not bring the bot back. Run .\start-bot.ps1
    (with or without -Background) to resume.
#>
$ErrorActionPreference = "Stop"
$App = Join-Path $PSScriptRoot "app"
$LogDir = Join-Path $App "logs"
$PidFile = Join-Path $LogDir "bot.pid"
$PauseFlag = Join-Path $App "data\bot.paused"

New-Item -ItemType Directory -Force -Path (Join-Path $App "data") | Out-Null
Set-Content -Path $PauseFlag -Value (Get-Date -Format o) -Encoding ascii

if (Test-Path $PidFile) {
    $pidValue = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($pidValue) {
        $proc = Get-Process -Id ([int]$pidValue) -ErrorAction SilentlyContinue
        if ($proc) { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue; Write-Host "Stopped PID $($proc.Id)" }
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}

# Kill the remaining launcher / interpreter pair for this app's src.main.
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object {
        $_.CommandLine -like "*src.main*" -and
        ($_.CommandLine -like "*$PSScriptRoot*" -or $_.ExecutablePath -like "$App*")
    } |
    ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
        Write-Host "Stopped PID $($_.ProcessId)"
    }

Write-Host "Bot stopped and watchdog paused (app\data\bot.paused). Run .\start-bot.ps1 to resume."
