<#
    Stops the Bale -> Claude Code bot started with .\start-bot.ps1 -Background
    (falls back to killing any python process running this app's src.main).
#>
$ErrorActionPreference = "Stop"
$App = Join-Path $PSScriptRoot "app"
$PidFile = Join-Path $App "logs\bot.pid"

$stopped = $false
if (Test-Path $PidFile) {
    $pidValue = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($pidValue) {
        $proc = Get-Process -Id ([int]$pidValue) -ErrorAction SilentlyContinue
        if ($proc) { Stop-Process -Id $proc.Id -Force; $stopped = $true; Write-Host "Stopped PID $($proc.Id)" }
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}

if (-not $stopped) {
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -like "*src.main*" -and $_.ExecutablePath -like "$App*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Write-Host "Stopped PID $($_.ProcessId)" }
}
