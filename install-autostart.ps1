<#
    Registers (or removes) the Windows autostart for the bot watchdog.

    A scheduled task "ClaudeBaleRemoteWatchdog" runs .\bot-watchdog.py with the
    venv's pythonw.exe (GUI subsystem - no console window ever appears) at
    logon and then every minute. The watchdog starts the bot whenever it is
    not running (unless .\stop-bot.ps1 paused it), so the bot stays alive as
    long as this Windows user is logged in - independent of any terminal,
    Claude Code session or background task.

    No Administrator rights needed: the task runs as the current user and
    only while that user is logged on.

    Usage:
        .\install-autostart.ps1             # register / update
        .\install-autostart.ps1 -Uninstall  # remove the task
        .\install-autostart.ps1 -Status     # show task state + last watchdog lines
#>
param([switch]$Uninstall, [switch]$Status)

$TaskName = "ClaudeBaleRemoteWatchdog"
$Root = $PSScriptRoot
$Watchdog = Join-Path $Root "bot-watchdog.py"
$PythonW = Join-Path $Root "app\.venv\Scripts\pythonw.exe"
if (-not (Test-Path $PythonW)) { Write-Host "Missing $PythonW"; exit 1 }

if ($Status) {
    Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue |
        Select-Object TaskName, State | Format-Table
    Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue |
        Select-Object LastRunTime, LastTaskResult, NextRunTime | Format-List
    $wl = Join-Path $Root "app\logs\watchdog.log"
    if (Test-Path $wl) { Write-Host "--- watchdog.log (tail)"; Get-Content $wl -Tail 5 }
    exit 0
}

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed scheduled task $TaskName"
    exit 0
}

# pythonw.exe is a GUI-subsystem interpreter: the task starts without any
# console window (powershell.exe -WindowStyle Hidden still flashed a cmd
# window once a minute on the desktop).
$action = New-ScheduledTaskAction -Execute $PythonW `
    -Argument "-B `"$Watchdog`"" -WorkingDirectory $Root
$user = "$env:USERDOMAIN\$env:USERNAME"
$logon = New-ScheduledTaskTrigger -AtLogOn -User $user
$repeat = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(1)) `
    -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -Hidden
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action `
    -Trigger @($logon, $repeat) -Settings $settings -Principal $principal `
    -Description "Keeps the Bale -> Claude Code bot running: checks every minute and starts it if needed." `
    -Force | Out-Null

Write-Host "Registered scheduled task $TaskName (at logon + every minute)."
