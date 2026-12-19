"""Live-follow a Claude Code session and push Claude's replies to Bale.

A watched session's transcript (``~/.claude/projects/<project>/<id>.jsonl``)
is tail-read every :data:`POLL_INTERVAL_SECONDS` seconds. New assistant text
written by the desktop app or the CLI is sent to the user's chat — full text,
split only where one Bale message (4096 chars) requires it. Tool calls,
thinking blocks and user prompts are not pushed.

Two separate notices are sent:

* when Claude ends its turn (the transcript records an assistant message with
  ``stop_reason`` ``end_turn`` / ``stop_sequence`` / ``max_tokens``) —
  "the work is done for now, waiting for your next instruction";
* when the session process itself disappears from ``~/.claude/sessions`` —
  "the session is completely finished" — and the watch is removed.

Entries written by this bot's own SDK runs (``entrypoint == "sdk-py"``) are
skipped: the bot already delivered those replies directly.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

import structlog

from .external_sessions import (
    _SESSION_ID_RE,
    MAX_HISTORY_CHUNK_CHARS,
    chunk_text,
    live_session_ids,
)

logger = structlog.get_logger()

POLL_INTERVAL_SECONDS = 1.5
CLOSE_AFTER_MISSING_POLLS = 3
MAX_SEND_FAILURES = 3
BALE_CHUNK_CHARS = MAX_HISTORY_CHUNK_CHARS

# stop_reason values that mean Claude ended its turn and awaits user input
_TERMINAL_STOP_REASONS = frozenset({"end_turn", "stop_sequence", "max_tokens"})


def session_file_for(session_id: str) -> Optional[Path]:
    """Locate ``~/.claude/projects/<project>/<session_id>.jsonl`` on disk."""
    if not session_id or not _SESSION_ID_RE.match(session_id):
        return None
    projects = Path.home() / ".claude" / "projects"
    try:
        candidates = sorted(projects.glob(f"*/{session_id}.jsonl"))
    except OSError:
        return None
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def extract_turn_events(entries: List[Dict[str, Any]]) -> List[Tuple[List[str], bool]]:
    """Turn transcript entries into ``(texts, turn_finished)`` live events.

    Only assistant entries from the desktop app / CLI are kept. Sidechain
    (subagent) entries and entries from this bot's own SDK runs are skipped.
    """
    events: List[Tuple[List[str], bool]] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("type") != "assistant":
            continue
        if entry.get("isSidechain"):
            continue
        if entry.get("entrypoint") == "sdk-py":
            continue
        payload = entry.get("message")
        if not isinstance(payload, dict):
            continue
        content = payload.get("content")
        texts: List[str] = []
        if isinstance(content, str):
            if content.strip():
                texts.append(content.strip())
        elif isinstance(content, list):
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                    and block["text"].strip()
                ):
                    texts.append(block["text"].strip())
        finished = payload.get("stop_reason") in _TERMINAL_STOP_REASONS
        if texts or finished:
            events.append((texts, finished))
    return events


def read_incremental(
    path: Path, offset: int
) -> Tuple[List[Tuple[Dict[str, Any], int]], int]:
    """Read complete JSONL lines appended after byte *offset*.

    Returns ``([(entry, end_offset), ...], new_offset)`` where *end_offset* is
    the byte offset just after that entry's line. A trailing partial line
    (still being written) is left for the next poll. If the file shrank
    (truncated or replaced) reading restarts from 0.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return [], offset
    if size < offset:
        offset = 0
    if size == offset:
        return [], offset
    try:
        with path.open("rb") as f:
            f.seek(offset)
            data = f.read(size - offset)
    except OSError:
        return [], offset

    out: List[Tuple[Dict[str, Any], int]] = []
    pos = 0
    while True:
        nl = data.find(b"\n", pos)
        if nl < 0:
            break
        raw = data[pos:nl].strip()
        pos = nl + 1
        if not raw:
            continue
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append((obj, offset + pos))
    return out, offset + pos


@dataclass
class Watch:
    """One user's live-follow subscription on one session."""

    user_id: int
    chat_id: int
    session_id: str
    cwd: str
    title: str
    path: str = ""
    offset: int = 0
    was_live: bool = False
    missing_polls: int = 0
    send_failures: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "chat_id": self.chat_id,
            "session_id": self.session_id,
            "cwd": self.cwd,
            "title": self.title,
            "path": self.path,
            "offset": self.offset,
            "was_live": self.was_live,
        }

    @classmethod
    def from_dict(cls, user_id: Any, data: Any) -> Optional["Watch"]:
        if not isinstance(data, dict):
            return None
        try:
            uid = int(user_id)
            chat_id = int(data.get("chat_id", uid))
            offset = int(data.get("offset", 0))
        except (TypeError, ValueError):
            return None
        session_id = str(data.get("session_id") or "")
        if not session_id or not _SESSION_ID_RE.match(session_id):
            return None
        return cls(
            user_id=uid,
            chat_id=chat_id,
            session_id=session_id,
            cwd=str(data.get("cwd") or ""),
            title=str(data.get("title") or session_id[:8]),
            path=str(data.get("path") or ""),
            offset=max(0, offset),
            was_live=bool(data.get("was_live")),
        )


def turn_done_text(watch: Watch) -> str:
    """Notice sent when Claude finished a turn and awaits the next prompt."""
    title = watch.title[:70]
    return (
        f"✅ کار تمام شد — «{title}»\n"
        "Claude این نوبت را جمع کرد و الان منتظر دستور بعدی توست."
    )


def session_closed_text(watch: Watch) -> str:
    """Notice sent when the session's process/window is gone for good."""
    title = watch.title[:70]
    return (
        f"🏁 کار این سشن کاملاً تمام شد — «{title}»\n"
        "پنجره/پروسه‌اش بسته شد؛ دیگر خبری از آن نمی‌آید و واچ خاموش شد."
    )


class SessionWatcher:
    """Background task that tails watched session transcripts."""

    def __init__(
        self,
        send_text: Callable[[int, str], Awaitable[None]],
        state_path: Optional[Path] = None,
        interval: float = POLL_INTERVAL_SECONDS,
        live_probe: Callable[[], Set[str]] = live_session_ids,
        find_file: Callable[[str], Optional[Path]] = session_file_for,
    ) -> None:
        self._send_text = send_text
        self._state_path = state_path
        self._interval = interval
        self._live_probe = live_probe
        self._find_file = find_file
        self._watches: Dict[int, Watch] = {}
        self._task: Optional[asyncio.Task] = None
        self._load()

    # --- persistence ---

    def _load(self) -> None:
        if self._state_path is None:
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for uid, data in raw.items():
            watch = Watch.from_dict(uid, data)
            if watch is not None:
                self._watches[watch.user_id] = watch

    def _save(self) -> None:
        if self._state_path is None:
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                str(uid): watch.to_dict() for uid, watch in self._watches.items()
            }
            tmp = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            tmp.replace(self._state_path)
        except OSError as e:
            logger.warning(
                "Could not save watch state", path=str(self._state_path), error=str(e)
            )

    # --- subscription management (called from bot handlers) ---

    def get_watch(self, user_id: int) -> Optional[Watch]:
        return self._watches.get(user_id)

    def add_watch(
        self,
        user_id: int,
        chat_id: int,
        session_id: str,
        cwd: str,
        title: str,
    ) -> Watch:
        """Start watching *session_id* from now on (existing lines are skipped)."""
        path = self._find_file(session_id)
        offset = 0
        if path is not None:
            try:
                offset = path.stat().st_size
            except OSError:
                offset = 0
        watch = Watch(
            user_id=user_id,
            chat_id=chat_id,
            session_id=session_id,
            cwd=cwd,
            title=title,
            path=str(path) if path is not None else "",
            offset=offset,
            was_live=session_id in self._live_probe(),
        )
        self._watches[user_id] = watch
        self._save()
        logger.info(
            "Session watch added",
            user_id=user_id,
            session_id=session_id,
            offset=offset,
            live=watch.was_live,
        )
        return watch

    def remove_watch(self, user_id: int) -> bool:
        removed = self._watches.pop(user_id, None) is not None
        if removed:
            self._save()
            logger.info("Session watch removed", user_id=user_id)
        return removed

    # --- background task ---

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="session-watcher")
        return self._task

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._save()

    async def run(self) -> None:
        logger.info(
            "Session watcher started",
            watches=len(self._watches),
            interval=self._interval,
        )
        while True:
            await self.poll_once()
            await asyncio.sleep(self._interval)

    async def poll_once(self) -> None:
        """Check every watched session once (also used directly by tests)."""
        for user_id, watch in list(self._watches.items()):
            try:
                await self._poll_watch(watch)
            except Exception as e:  # pragma: no cover - defensive
                logger.warning(
                    "Session watch poll failed",
                    user_id=user_id,
                    session_id=watch.session_id,
                    error=str(e),
                )

    async def _send_long(self, chat_id: int, text: str) -> None:
        for chunk in chunk_text([text], BALE_CHUNK_CHARS):
            await self._send_text(chat_id, chunk)

    async def _poll_watch(self, watch: Watch) -> None:
        # 1) new transcript lines
        path: Optional[Path] = Path(watch.path) if watch.path else None
        if path is None or not path.is_file():
            found = self._find_file(watch.session_id)
            if found is not None:
                path = found
                watch.path = str(found)
                self._save()
        if path is not None and path.is_file():
            items, new_offset = read_incremental(path, watch.offset)
            for entry, end_offset in items:
                events = extract_turn_events([entry])
                prev_offset = watch.offset
                watch.offset = end_offset
                if not events:
                    # Not something the user sees (tool result, prompt, ...)
                    continue
                try:
                    for texts, finished in events:
                        for text in texts:
                            await self._send_long(watch.chat_id, text)
                        if finished:
                            await self._send_text(
                                watch.chat_id, turn_done_text(watch)
                            )
                except Exception as e:
                    watch.send_failures += 1
                    logger.warning(
                        "Could not push watched message to chat",
                        user_id=watch.user_id,
                        session_id=watch.session_id,
                        failures=watch.send_failures,
                        error=str(e),
                    )
                    if watch.send_failures < MAX_SEND_FAILURES:
                        # Rewind so this entry is retried on the next poll
                        watch.offset = prev_offset
                        self._save()
                        return
                    logger.error(
                        "Dropping watched message after repeated send failures",
                        user_id=watch.user_id,
                        session_id=watch.session_id,
                    )
                watch.send_failures = 0
                self._save()
            if new_offset != watch.offset:
                watch.offset = new_offset
                self._save()

        # 2) did the session process (desktop window / CLI) go away?
        try:
            live = watch.session_id in self._live_probe()
        except Exception:  # pragma: no cover - defensive
            live = watch.was_live
        if live:
            if not watch.was_live or watch.missing_polls:
                watch.was_live = True
                watch.missing_polls = 0
                self._save()
        elif watch.was_live:
            watch.missing_polls += 1
            self._save()
            if watch.missing_polls >= CLOSE_AFTER_MISSING_POLLS:
                self._watches.pop(watch.user_id, None)
                self._save()
                logger.info(
                    "Watched session closed",
                    user_id=watch.user_id,
                    session_id=watch.session_id,
                )
                await self._send_text(watch.chat_id, session_closed_text(watch))
