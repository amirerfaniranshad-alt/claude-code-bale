"""Keeps the Bale -> Claude Code bot alive - without any console window.

Run once per minute (and at logon) by the "ClaudeBaleRemoteWatchdog"
scheduled task registered by .\\install-autostart.ps1.  The task launches
this file with the venv's ``pythonw.exe`` (a GUI-subsystem interpreter), so
Windows creates NO console window - unlike the previous powershell.exe
action, which flashed a cmd window on the desktop every minute.

If no bot process for this app is alive - and the bot was not intentionally
stopped with .\\stop-bot.ps1 (which writes app\\data\\bot.paused) - it starts
the bot directly (python.exe with CREATE_NO_WINDOW, stdout/stderr redirected
to app\\logs\\bot.out.log / bot.err.log, PID in app\\logs\\bot.pid).

The bot therefore stays up as long as this Windows user is logged in,
independent of any terminal, Claude Code session or background task.

Usage (normally only called by the scheduled task):
    pythonw.exe -B bot-watchdog.py            # one check
    pythonw.exe -B bot-watchdog.py --loop     # stay resident, check every 30 s
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP = ROOT / "app"
LOG_DIR = APP / "logs"
WATCH_LOG = LOG_DIR / "watchdog.log"
PAUSE_FLAG = APP / "data" / "bot.paused"
VENV_SCRIPTS = APP / ".venv" / "Scripts"
PYTHON = VENV_SCRIPTS / "python.exe"

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200

# Hidden PowerShell (no window: CREATE_NO_WINDOW) asks WMI which python
# processes belong to this app's bot.
_FIND_BOT_PS = r"""
$found = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object {
        $_.CommandLine -like '*src.main*' -and
        ($_.CommandLine -like "*$env:WATCHDOG_ROOT*" -or $_.ExecutablePath -like "$env:WATCHDOG_APP*")
    } | ForEach-Object { $_.ProcessId })
$found -join ','
"""


def write_log(message: str) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # utf-8 without BOM (PowerShell 5's -Encoding UTF8 added a BOM).
        with open(WATCH_LOG, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(f"{stamp} {message}\n")
    except OSError:
        pass


def find_bot_processes() -> list[int]:
    """PIDs of running bot processes (launcher + real interpreter)."""
    env = dict(os.environ)
    env["WATCHDOG_ROOT"] = str(ROOT)
    env["WATCHDOG_APP"] = str(APP)
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _FIND_BOT_PS],
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=CREATE_NO_WINDOW,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "powershell failed").strip())
    out = proc.stdout.strip()
    return [int(x) for x in out.split(",") if x.strip().isdigit()]


def clean_env() -> dict[str, str]:
    """Environment for the bot process.

    The desktop app injects ANTHROPIC_* only into its own CLI children;
    never let an inherited shell leak them. .env is the base and
    desktop_gateway.py follows the desktop app's live gateway.  Bale
    (tapi.bale.ai) is reachable from Iran directly, so it must bypass any
    system proxy.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("CLAUDE", "ANTHROPIC"))
    }
    hosts = [h.strip() for h in env.get("NO_PROXY", "").split(",") if h.strip()]
    for needed in ("tapi.bale.ai",):
        if needed not in hosts:
            hosts.append(needed)
    env["NO_PROXY"] = ",".join(hosts)
    return env


def start_bot() -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    out_path = LOG_DIR / "bot.out.log"
    err_path = LOG_DIR / "bot.err.log"
    with open(out_path, "wb") as out, open(err_path, "wb") as err:
        proc = subprocess.Popen(
            [str(PYTHON), "-u", "-m", "src.main"],
            cwd=str(APP),
            env=clean_env(),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )
    (LOG_DIR / "bot.pid").write_text(f"{proc.pid}\n", encoding="ascii")
    return proc.pid


def ensure_bot() -> None:
    if PAUSE_FLAG.exists():
        return
    try:
        pids = find_bot_processes()
    except Exception as exc:  # noqa: BLE001 - never spawn blindly on a failed check
        write_log(f"process check failed: {exc}")
        return
    if pids:
        return
    write_log("bot not running - starting it")
    try:
        pid = start_bot()
        write_log(f"bot started, PID={pid}")
    except Exception as exc:  # noqa: BLE001
        write_log(f"start failed: {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Bale -> Claude Code bot watchdog")
    parser.add_argument("--loop", action="store_true", help="stay resident")
    parser.add_argument("--interval", type=int, default=30, help="loop interval (s)")
    args = parser.parse_args()
    if not PYTHON.exists():
        write_log(f"python not found: {PYTHON}")
        return
    if args.loop:
        while True:
            ensure_bot()
            time.sleep(args.interval)
    else:
        ensure_bot()


if __name__ == "__main__":
    main()
    sys.exit(0)
