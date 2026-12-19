"""Discover Claude Code sessions on this machine and attach the bot to them.

The desktop app and the CLI store every conversation as
``~/.claude/projects/<project>/<session-id>.jsonl``. The Claude Agent SDK
(which bundles the same CLI version as the desktop app) can list those
sessions with ``list_sessions()`` and read one with ``get_session_info()``;
resuming by id then happens through ``ClaudeAgentOptions.resume``.

This module keeps the bot's APPROVED_DIRECTORY boundary around that data and
stores the per-user "attached session" state in a small JSON file so an
attachment survives a bot restart.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import structlog
from claude_agent_sdk import (
    SDKSessionInfo,
    get_session_info,
    get_session_messages,
    list_sessions,
)

logger = structlog.get_logger()

_SESSION_ID_RE = re.compile(r"^[0-9a-fA-F-]{4,36}$")

# --- history limits (Bale allows 4096 chars per message) --------------------

# Message text is never truncated: /history is meant to show the full text.
DEFAULT_HISTORY_COUNT = 20
MAX_HISTORY_COUNT = 100
MAX_HISTORY_TOOL_CHARS = 300
MAX_HISTORY_CHUNK_CHARS = 3600


def session_title(info: SDKSessionInfo) -> str:
    """Human-readable title for a session (custom title > summary > prompt)."""
    title = (info.custom_title or info.summary or info.first_prompt or "").strip()
    return " ".join(title.split()) or "untitled"


def format_age(last_modified_ms: Optional[int], now_ms: Optional[int] = None) -> str:
    """Compact age like ``2m ago`` / ``3h ago`` / ``2d ago``."""
    if not last_modified_ms:
        return "?"
    import time

    now = now_ms if now_ms is not None else int(time.time() * 1000)
    seconds = max(0, (now - last_modified_ms) // 1000)
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def approved_dir_for(cwd: Optional[str], approved_root: Path) -> Optional[Path]:
    """Return the resolved *cwd* if it exists and lies inside APPROVED_DIRECTORY."""
    if not cwd:
        return None
    try:
        path = Path(cwd).resolve()
        root = Path(approved_root).resolve()
    except OSError:
        return None
    if (path == root or path.is_relative_to(root)) and path.is_dir():
        return path
    return None


def live_session_ids() -> Set[str]:
    """Session ids currently held by a running Claude Code process (desktop app).

    The desktop app writes ``~/.claude/sessions/<pid>.json`` for each live
    session. Resuming such a session from the bot may conflict with the open
    window, so the UI marks them.
    """
    ids: Set[str] = set()
    sessions_dir = Path.home() / ".claude" / "sessions"
    try:
        files = list(sessions_dir.glob("*.json"))
    except OSError:
        return ids
    for f in files:
        try:
            data: Any = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        sid = data.get("sessionId") if isinstance(data, dict) else None
        if isinstance(sid, str) and sid:
            ids.add(sid)
    return ids


def list_attachable_sessions(
    approved_root: Path,
    query: Optional[str] = None,
    limit: int = 10,
) -> List[SDKSessionInfo]:
    """Newest Claude Code sessions whose cwd is inside *approved_root*.

    With *query*, keeps sessions whose title, first prompt or cwd contains it
    (case-insensitive) and searches the full local history.
    """
    try:
        sessions = list_sessions(limit=None)
    except Exception as e:  # pragma: no cover - SDK/disk edge cases
        logger.warning("list_sessions failed", error=str(e))
        return []

    sessions = sorted(sessions, key=lambda s: s.last_modified or 0, reverse=True)
    needle = query.lower() if query else None
    out: List[SDKSessionInfo] = []
    for s in sessions:
        if approved_dir_for(s.cwd, approved_root) is None:
            continue
        if needle:
            hay = " ".join(
                p for p in (s.custom_title, s.summary, s.first_prompt, s.cwd) if p
            ).lower()
            if needle not in hay:
                continue
        out.append(s)
        if len(out) >= limit:
            break
    return out


def find_session(identifier: str) -> Optional[SDKSessionInfo]:
    """Look up a session by full id or unique prefix (newest match wins)."""
    ident = identifier.strip()
    if not ident or not _SESSION_ID_RE.match(ident):
        return None
    if len(ident) == 36:
        try:
            info = get_session_info(ident)
        except Exception as e:  # pragma: no cover
            logger.warning("get_session_info failed", error=str(e))
            info = None
        if info is not None:
            return info
    try:
        matches = [
            s
            for s in list_sessions(limit=None)
            if s.session_id.lower().startswith(ident.lower())
        ]
    except Exception as e:  # pragma: no cover
        logger.warning("list_sessions failed", error=str(e))
        return None
    if not matches:
        return None
    matches.sort(key=lambda s: s.last_modified or 0, reverse=True)
    return matches[0]


# --- attached-session persistence (data/attached_sessions.json) -------------


def load_attach_state(path: Path) -> Dict[str, Dict[str, str]]:
    """Read ``{user_id: {session_id, cwd, title}}``; empty dict on any error."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_attach_state(
    path: Path, user_id: int, entry: Optional[Dict[str, str]]
) -> None:
    """Set (or clear, with ``entry=None``) the attached session for *user_id*."""
    state = load_attach_state(path)
    if entry is None:
        if state.pop(str(user_id), None) is None:
            return
    else:
        state[str(user_id)] = entry
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as e:
        logger.warning("Could not save attach state", path=str(path), error=str(e))


# --- session transcript, rendered as plain text for Bale --------------------

_HINT_KEYS = (
    "command",
    "file_path",
    "notebook_path",
    "path",
    "pattern",
    "url",
    "query",
    "description",
    "prompt",
)


def clip_text(text: str, limit: int) -> str:
    """Trim *text* to *limit* chars with an ellipsis (newlines preserved)."""
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def clip_one_line(text: str, limit: int) -> str:
    """Collapse whitespace and trim *text* to *limit* chars."""
    return clip_text(" ".join(text.split()), limit)


def _tool_line(name: str, tool_input: Any) -> str:
    """One compact line for a tool call, e.g. ``⚙ Bash: git status``."""
    hint: Optional[str] = None
    if isinstance(tool_input, dict):
        for key in _HINT_KEYS:
            value = tool_input.get(key)
            if isinstance(value, str) and value.strip():
                hint = value
                break
        if hint is None:
            todos = tool_input.get("todos")
            if name == "TodoWrite" and isinstance(todos, list):
                hint = f"{len(todos)} items"
            elif tool_input:
                hint = ", ".join(str(k) for k in list(tool_input.keys())[:4])
    elif isinstance(tool_input, str):
        hint = tool_input
    if hint is None:
        return f"⚙ {name}"
    return f"⚙ {name}: {clip_one_line(hint, MAX_HISTORY_TOOL_CHARS)}"


def format_session_entry(msg: Any) -> Optional[str]:
    """Render one SDK ``SessionMessage`` as plain text (None if nothing to show).

    User prompts and Claude's text are kept; tool calls become one-line
    ``⚙ Name: summary`` entries. Tool results and thinking blocks are skipped,
    and a user message that only carries tool results renders as None.
    """
    msg_type = getattr(msg, "type", None)
    if msg_type not in ("user", "assistant"):
        return None
    payload = getattr(msg, "message", None)
    if not isinstance(payload, dict):
        return None
    content = payload.get("content")
    parts: List[str] = []
    if isinstance(content, str):
        if content.strip():
            parts.append(content.strip())
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text = block.get("text") or ""
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
            elif btype == "tool_use" and msg_type == "assistant":
                parts.append(
                    _tool_line(str(block.get("name") or "tool"), block.get("input"))
                )
            elif btype == "image" and msg_type == "user":
                parts.append("[image]")
    if not parts:
        return None
    who = "👤 You" if msg_type == "user" else "🤖 Claude"
    return f"{who}\n" + "\n".join(parts)


def chunk_text(parts: List[str], limit: int = MAX_HISTORY_CHUNK_CHARS) -> List[str]:
    """Join *parts* with blank lines, splitting into chunks of at most *limit* chars."""
    chunks: List[str] = []
    current = ""
    for part in parts:
        candidate = f"{current}\n\n{part}" if current else part
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        while len(part) > limit:
            split_at = part.rfind("\n", 0, limit)
            if split_at <= 0:
                split_at = limit
            chunks.append(part[:split_at].rstrip())
            part = part[split_at:].lstrip("\n")
        current = part
    if current:
        chunks.append(current)
    return chunks


def read_session_history(
    session_id: str,
    directory: Optional[str] = None,
    count: int = DEFAULT_HISTORY_COUNT,
) -> Dict[str, Any]:
    """Read a session transcript and return its last *count* messages as chunks.

    Nothing is clipped or capped: every selected message is returned in full
    (only split into chunks that fit one Bale message). Returns
    ``{"chunks": [...], "shown": int, "total": int, "omitted": int}`` where
    *total* is the number of renderable messages in the session and *omitted*
    is how many older ones were left out because of *count*.
    """
    try:
        messages = get_session_messages(session_id, directory=directory)
        if not messages and directory:
            # Session may live under another project dir (worktree, moved cwd)
            messages = get_session_messages(session_id, directory=None)
    except Exception as e:  # pragma: no cover - SDK/disk edge cases
        logger.warning("get_session_messages failed", session_id=session_id, error=str(e))
        messages = []

    blocks: List[str] = []
    for msg in messages:
        rendered = format_session_entry(msg)
        if rendered:
            blocks.append(rendered)

    total = len(blocks)
    if total == 0:
        return {"chunks": [], "shown": 0, "total": 0, "omitted": 0}

    selected = blocks[-max(1, count) :]
    return {
        "chunks": chunk_text(selected),
        "shown": len(selected),
        "total": total,
        "omitted": total - len(selected),
    }
