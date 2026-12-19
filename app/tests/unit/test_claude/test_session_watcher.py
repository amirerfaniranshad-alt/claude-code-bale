"""Tests for the live session watcher (src.claude.session_watcher)."""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.claude import session_watcher as sw

SID = "aaaa1111-2222-3333-4444-555566667777"


def _asst(text=None, stop="tool_use", entrypoint="claude-desktop-3p", **extra):
    content = []
    if text is not None:
        content.append({"type": "text", "text": text})
    return {
        "type": "assistant",
        "entrypoint": entrypoint,
        "message": {"role": "assistant", "content": content, "stop_reason": stop},
        **extra,
    }


def _append(path: Path, entries, mode="a"):
    with path.open(mode, encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


def _make(tmp_path, transcript, live=None):
    sent = AsyncMock()
    state = tmp_path / "watch_sessions.json"
    live_set = set(live or [])
    watcher = sw.SessionWatcher(
        send_text=sent,
        state_path=state,
        interval=0.01,
        live_probe=lambda: set(live_set),
        find_file=lambda sid: transcript if sid == SID else None,
    )
    return watcher, sent, state, live_set


# --- incremental reading ----------------------------------------------------


def test_read_incremental_only_complete_lines(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text('{"a": 1}\n{"a": 2}\n{"a":', encoding="utf-8")
    items, off = sw.read_incremental(p, 0)
    assert [e for e, _ in items] == [{"a": 1}, {"a": 2}]
    assert off < p.stat().st_size  # trailing partial line not consumed

    with p.open("a", encoding="utf-8") as f:
        f.write(" 3}\n")
    items2, off2 = sw.read_incremental(p, off)
    assert [e for e, _ in items2] == [{"a": 3}]
    assert off2 == p.stat().st_size


def test_read_incremental_handles_shrunk_file(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text('{"a": 1}\n{"a": 2}\n{"a": 3}\n', encoding="utf-8")
    items, off = sw.read_incremental(p, 0)
    assert len(items) == 3 and off == p.stat().st_size
    p.write_text('{"b": 1}\n', encoding="utf-8")
    items2, off2 = sw.read_incremental(p, off)
    assert [e for e, _ in items2] == [{"b": 1}]
    assert off2 == p.stat().st_size


def test_read_incremental_skips_bad_json(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text("not json\n{\"ok\": true}\n", encoding="utf-8")
    items, off = sw.read_incremental(p, 0)
    assert [e for e, _ in items] == [{"ok": True}]
    assert off == p.stat().st_size


def test_session_file_for_rejects_bad_id():
    assert sw.session_file_for("../evil") is None
    assert sw.session_file_for("") is None


# --- event extraction -------------------------------------------------------


def test_extract_turn_events_filters_noise():
    entries = [
        {"type": "user", "entrypoint": "claude-desktop-3p", "message": {"content": "hi"}},
        {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
        _asst("from sdk", entrypoint="sdk-py"),
        _asst("sidechain", isSidechain=True),
        {"type": "assistant", "entrypoint": "claude-desktop-3p", "message": {
            "content": [{"type": "tool_use", "name": "Bash", "input": {}}],
            "stop_reason": "tool_use",
        }},
        {"type": "assistant", "entrypoint": "claude-desktop-3p", "message": {
            "content": [{"type": "thinking", "thinking": "x"}, {"type": "text", "text": "  سلام  "}],
            "stop_reason": "tool_use",
        }},
        _asst("تمام", stop="end_turn"),
    ]
    events = sw.extract_turn_events(entries)
    assert events == [(["سلام"], False), (["تمام"], True)]


# --- watcher behaviour ------------------------------------------------------


async def test_watch_starts_at_end_and_pushes_new_text(tmp_path):
    transcript = tmp_path / "session.jsonl"
    _append(transcript, [_asst("old message", stop="end_turn")], mode="w")
    watcher, sent, state, live = _make(tmp_path, transcript, live=[SID])

    watch = watcher.add_watch(1, 111, SID, str(tmp_path), "تست")
    assert watch.offset == transcript.stat().st_size
    assert watch.was_live is True

    await watcher.poll_once()
    sent.assert_not_awaited()  # old content is not replayed

    _append(
        transcript,
        [
            {"type": "user", "entrypoint": "claude-desktop-3p", "message": {"content": "سوال"}},
            _asst("دارم چک می‌کنم", stop="tool_use"),
            {"type": "assistant", "entrypoint": "claude-desktop-3p", "message": {
                "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}],
                "stop_reason": "tool_use",
            }},
            _asst("جواب کامل", stop="end_turn"),
        ],
    )
    await watcher.poll_once()
    texts = [c.args[1] for c in sent.await_args_list]
    assert all(c.args[0] == 111 for c in sent.await_args_list)
    assert texts[0] == "دارم چک می‌کنم"
    assert texts[1] == "جواب کامل"
    assert "کار تمام شد" in texts[2] and "تست" in texts[2]
    assert len(texts) == 3

    # nothing is re-sent on the next poll
    sent.reset_mock()
    await watcher.poll_once()
    sent.assert_not_awaited()

    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["1"]["offset"] == transcript.stat().st_size
    assert saved["1"]["session_id"] == SID


async def test_watch_skips_sdk_written_entries(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("", encoding="utf-8")
    watcher, sent, _, _ = _make(tmp_path, transcript, live=[SID])
    watcher.add_watch(1, 111, SID, str(tmp_path), "t")
    _append(transcript, [_asst("from bot sdk", stop="end_turn", entrypoint="sdk-py")])
    await watcher.poll_once()
    sent.assert_not_awaited()


async def test_watch_sends_long_text_in_full_chunks(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("", encoding="utf-8")
    watcher, sent, _, _ = _make(tmp_path, transcript, live=[SID])
    watcher.add_watch(1, 111, SID, str(tmp_path), "t")
    long_text = "a" * 8000
    _append(transcript, [_asst(long_text, stop="end_turn")])
    await watcher.poll_once()
    chunks = [c.args[1] for c in sent.await_args_list]
    assert len(chunks) == 4  # 8000 chars -> 3 chunks (3600+3600+800) + done notice
    assert chunks[-1].startswith("✅")
    assert all(len(c) <= sw.BALE_CHUNK_CHARS for c in chunks[:3])
    assert "".join(chunks[:3]) == long_text
    assert "…" not in "".join(chunks[:3])


async def test_watch_notifies_when_session_closes(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("", encoding="utf-8")
    watcher, sent, state, live = _make(tmp_path, transcript, live=[SID])
    watcher.add_watch(1, 111, SID, str(tmp_path), "تست")
    live.clear()

    await watcher.poll_once()
    sent.assert_not_awaited()  # grace period
    for _ in range(sw.CLOSE_AFTER_MISSING_POLLS - 1):
        await watcher.poll_once()

    sent.assert_awaited_once()
    text = sent.await_args.args[1]
    assert "کاملاً تمام شد" in text
    assert watcher.get_watch(1) is None
    assert json.loads(state.read_text(encoding="utf-8")) == {}


async def test_watch_remembers_offsets_across_restart(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("", encoding="utf-8")
    watcher, sent, state, live = _make(tmp_path, transcript, live=[SID])
    watcher.add_watch(1, 111, SID, str(tmp_path), "t")
    _append(transcript, [_asst("اول", stop="tool_use")])
    await watcher.poll_once()
    assert [c.args[1] for c in sent.await_args_list] == ["اول"]

    # New watcher instance (bot restart) loads watch + offset from disk
    watcher2, sent2, _, _ = _make(tmp_path, transcript, live=[SID])
    assert watcher2.get_watch(1) is not None
    await watcher2.poll_once()
    sent2.assert_not_awaited()
    _append(transcript, [_asst("دوم", stop="end_turn")])
    await watcher2.poll_once()
    texts = [c.args[1] for c in sent2.await_args_list]
    assert texts[0] == "دوم" and "کار تمام شد" in texts[1]


async def test_watch_retries_failed_send_then_drops(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("", encoding="utf-8")
    sent = AsyncMock(side_effect=RuntimeError("boom"))
    state = tmp_path / "watch.json"
    watcher = sw.SessionWatcher(
        send_text=sent,
        state_path=state,
        live_probe=lambda: {SID},
        find_file=lambda sid: transcript,
    )
    watcher.add_watch(1, 111, SID, str(tmp_path), "t")
    _append(transcript, [_asst("پیام", stop="tool_use")])
    start = watcher.get_watch(1).offset

    await watcher.poll_once()
    assert watcher.get_watch(1).offset == start  # rewound for retry
    assert sent.await_count == 1

    for _ in range(sw.MAX_SEND_FAILURES - 1):
        await watcher.poll_once()
    assert sent.await_count == sw.MAX_SEND_FAILURES
    assert watcher.get_watch(1).offset == transcript.stat().st_size  # dropped


def test_remove_watch_and_notice_texts(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("", encoding="utf-8")
    watcher, _, state, _ = _make(tmp_path, transcript)
    watch = watcher.add_watch(1, 111, SID, str(tmp_path), "عنوان تست")
    assert watcher.remove_watch(1) is True
    assert watcher.remove_watch(1) is False
    assert json.loads(state.read_text(encoding="utf-8")) == {}
    assert "عنوان تست" in sw.turn_done_text(watch)
    assert "منتظر دستور بعدی" in sw.turn_done_text(watch)
    assert "عنوان تست" in sw.session_closed_text(watch)
    assert "کاملاً تمام شد" in sw.session_closed_text(watch)


@pytest.mark.parametrize(
    "data",
    [{}, {"session_id": ""}, {"session_id": "../bad"}, {"session_id": SID, "chat_id": "x"}],
)
def test_watch_from_dict_rejects_invalid(data):
    assert sw.Watch.from_dict("1", data) is None


def test_watch_from_dict_roundtrip():
    w = sw.Watch.from_dict(
        "7",
        {"chat_id": 9, "session_id": SID, "cwd": "D:/x", "title": "t", "offset": 42},
    )
    assert w is not None
    assert (w.user_id, w.chat_id, w.session_id, w.offset) == (7, 9, SID, 42)
