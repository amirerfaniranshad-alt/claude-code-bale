"""Make sessions created from the bot visible in the Claude desktop app.

The desktop app (Claude-3p, Code tab) keeps a sidebar index of its sessions
as one JSON file per session::

    %LOCALAPPDATA%\\Claude-3p\\claude-code-sessions\\<account>\\<scope>\\local_<uuid>.json

Each record links to the Claude Code CLI transcript through ``cliSessionId``
(the same id the SDK reports; the transcript itself lives in
``~/.claude/projects/<project>/<id>.jsonl`` and is shared by both sides).
Sessions started from the bot (entrypoint ``sdk-py``) never get such a record,
so the desktop sidebar does not list them even though the transcript exists.

``link_session_to_desktop`` writes that missing record once per CLI session -
a new file only, never an existing one - so a bot session shows up in the
desktop app like any other session.  If the desktop app is not installed (or
its session folder cannot be found) the function is a silent no-op.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import structlog

logger = structlog.get_logger()


def _local_appdata() -> Optional[Path]:
    raw = os.environ.get("LOCALAPPDATA")
    return Path(raw) if raw else None


def desktop_sessions_root() -> Optional[Path]:
    """Root folder of the desktop app's session index, if it exists."""
    appdata = _local_appdata()
    if appdata is None:
        return None
    root = appdata / "Claude-3p" / "claude-code-sessions"
    return root if root.is_dir() else None


def _scope_dir(root: Optional[Path] = None) -> Optional[Path]:
    """The ``<account>/<scope>`` folder that holds the ``local_*.json`` records."""
    base = root if root is not None else desktop_sessions_root()
    if base is None:
        return None
    best: Optional[Path] = None
    best_count = 0
    try:
        candidates = [d for d in base.glob("*/*") if d.is_dir()]
    except OSError:
        return None
    for d in candidates:
        try:
            count = sum(1 for _ in d.glob("local_*.json"))
        except OSError:
            continue
        if count > best_count:
            best, best_count = d, count
    return best


def _read_record(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def record_for_cli_session(cli_session_id: str, root: Optional[Path] = None) -> Optional[Path]:
    """Path of the desktop record already linked to *cli_session_id*, if any."""
    scope = _scope_dir(root)
    if scope is None:
        return None
    for path in scope.glob("local_*.json"):
        data = _read_record(path)
        if data and data.get("cliSessionId") == cli_session_id:
            return path
    return None


def _newest_records(scope: Path, limit: int = 20) -> List[Dict[str, Any]]:
    """The most recently touched desktop records (for shared defaults)."""
    rows: List[tuple[float, Dict[str, Any]]] = []
    for path in scope.glob("local_*.json"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        data = _read_record(path)
        if data:
            rows.append((mtime, data))
    rows.sort(key=lambda r: r[0], reverse=True)
    return [d for _, d in rows[:limit]]


def _record_title(title: Optional[str], prompt: Optional[str]) -> str:
    text = (title or "").strip()
    if not text and prompt:
        text = " ".join((prompt or "").split())
    text = " ".join(text.split())
    return (text[:60] or "سشن بله")


def link_session_to_desktop(
    cli_session_id: str,
    cwd: str,
    prompt: Optional[str] = None,
    title: Optional[str] = None,
    model: Optional[str] = None,
    root: Optional[Path] = None,
) -> Optional[Path]:
    """Ensure a desktop-app sidebar record exists for a bot-created session.

    Returns the record path (existing or new), or ``None`` when the desktop
    app's session folder is unavailable or the record could not be written.
    Never overwrites an existing record.
    """
    if not cli_session_id or not cwd:
        return None
    scope = _scope_dir(root)
    if scope is None:
        return None
    existing = record_for_cli_session(cli_session_id, root)
    if existing is not None:
        return existing

    now_ms = int(time.time() * 1000)
    local_id = f"local_{uuid.uuid4()}"
    folder = str(Path(cwd))
    record: Dict[str, Any] = {
        "recordKind": "ccd",
        "sessionId": local_id,
        "cliSessionId": cli_session_id,
        "cwd": folder,
        "originCwd": folder,
        "gitAnchorsFolderRealpath": folder,
        "folderPlace": {"cwd": folder, "realPath": folder},
        "lastFocusedAt": now_ms,
        "createdAt": now_ms,
        "lastActivityAt": now_ms,
        "lastTurnEdgeAt": now_ms,
        "model": model or "",
        "effort": "medium",
        "isArchived": False,
        "title": _record_title(title, prompt),
        "titleSource": "auto",
        "permissionMode": "bypassPermissions",
        "remoteMcpServersConfig": [],
        "isStarred": False,
        "chromePermissionMode": "skip_all_permission_checks",
        "completedTurns": 0,
        "usedBeforeMcpScan": True,
        "interruptedAwaitingPerson": None,
        "lastSpawnRootDetected": False,
        "bypassChosenInApp": True,
        "autoChosenInApp": False,
        "appSpokeLast": False,
    }
    # Copy the environment scope from a recent record so the app files this
    # session under the same environment as the others.
    for other in _newest_records(scope):
        if other.get("envScopeId"):
            record["envScopeId"] = other["envScopeId"]
            record["startedFromEnvironmentId"] = other.get(
                "startedFromEnvironmentId", other["envScopeId"]
            )
            break

    path = scope / f"{local_id}.json"
    tmp = scope / f".{local_id}.json.tmp"
    try:
        tmp.write_text(
            json.dumps(record, ensure_ascii=False), encoding="utf-8"
        )
        if path.exists():
            tmp.unlink(missing_ok=True)
            return path
        tmp.replace(path)
    except OSError as exc:
        logger.warning("Could not write desktop session record", error=str(exc))
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    logger.info(
        "Linked bot session to desktop app",
        cli_session_id=cli_session_id,
        record=path.name,
    )
    return path
