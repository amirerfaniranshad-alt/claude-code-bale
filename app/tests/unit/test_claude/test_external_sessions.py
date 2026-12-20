"""Tests for the /history helpers in src.claude.external_sessions."""

import json
import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from claude_agent_sdk import SDKSessionInfo

from src.claude import external_sessions as exs


def _msg(msg_type, content):
    return SimpleNamespace(
        type=msg_type, uuid="u", session_id="s", message={"role": msg_type, "content": content}
    )


def test_format_user_text():
    out = exs.format_session_entry(_msg("user", "سلام، وضعیت چیه؟"))
    assert out == "👤 You\nسلام، وضعیت چیه؟"


def test_format_skips_tool_result_only_user_message():
    content = [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]
    assert exs.format_session_entry(_msg("user", content)) is None


def test_format_assistant_text_and_tool_use():
    content = [
        {"type": "thinking", "thinking": "hidden"},
        {"type": "text", "text": "Checking git status."},
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "git status --short"}},
    ]
    out = exs.format_session_entry(_msg("assistant", content))
    assert out == "🤖 Claude\nChecking git status.\n⚙ Bash: git status --short"


def test_format_tool_use_file_path_and_fallback():
    read = _msg(
        "assistant",
        [{"type": "tool_use", "id": "t", "name": "Read", "input": {"file_path": "D:/x/a.py"}}],
    )
    assert exs.format_session_entry(read) == "🤖 Claude\n⚙ Read: D:/x/a.py"
    todo = _msg(
        "assistant",
        [{"type": "tool_use", "id": "t", "name": "TodoWrite", "input": {"todos": [1, 2, 3]}}],
    )
    assert exs.format_session_entry(todo) == "🤖 Claude\n⚙ TodoWrite: 3 items"
    other = _msg(
        "assistant",
        [{"type": "tool_use", "id": "t", "name": "Weird", "input": {"alpha": 1, "beta": 2}}],
    )
    assert exs.format_session_entry(other) == "🤖 Claude\n⚙ Weird: alpha, beta"


def test_format_keeps_long_text_full_and_clips_tool_input():
    long_text = "x" * 5000
    out = exs.format_session_entry(_msg("assistant", [{"type": "text", "text": long_text}]))
    assert out == "🤖 Claude\n" + long_text
    assert "…" not in out

    tool = _msg(
        "assistant",
        [
            {
                "type": "tool_use",
                "id": "t",
                "name": "Bash",
                "input": {"command": "echo " + "y" * 1000},
            }
        ],
    )
    line = exs.format_session_entry(tool)
    assert line is not None
    assert "\n" not in line.split("🤖 Claude\n", 1)[1]
    assert len(line.split("⚙ Bash: ", 1)[1]) <= exs.MAX_HISTORY_TOOL_CHARS


def test_chunk_text_splits_on_blank_lines_and_limit():
    parts = ["a" * 40, "b" * 40, "c" * 40]
    chunks = exs.chunk_text(parts, limit=90)
    assert len(chunks) == 2
    assert chunks[0] == "a" * 40 + "\n\n" + "b" * 40
    assert chunks[1] == "c" * 40

    huge = "line\n" * 200
    big_chunks = exs.chunk_text([huge], limit=100)
    assert all(len(c) <= 100 for c in big_chunks)
    assert "".join(big_chunks).replace("\n", "") == huge.replace("\n", "")


def test_read_session_history_last_n(monkeypatch):
    messages = []
    for i in range(8):
        messages.append(_msg("user", f"سؤال {i}"))
        messages.append(_msg("assistant", [{"type": "text", "text": f"جواب {i}"}]))
        messages.append(_msg("user", [{"type": "tool_result", "tool_use_id": "t", "content": "x"}]))
    calls = {}

    def fake_get(session_id, directory=None):
        calls["args"] = (session_id, directory)
        return messages

    monkeypatch.setattr(exs, "get_session_messages", fake_get)
    result = exs.read_session_history("sid-1", "D:/proj", count=4)
    assert calls["args"] == ("sid-1", "D:/proj")
    assert result["total"] == 16
    assert result["shown"] == 4
    assert result["omitted"] == 12
    joined = "\n".join(result["chunks"])
    assert "جواب 7" in joined
    assert "سؤال 6" in joined
    assert "جواب 6" in joined
    assert "سؤال 5" not in joined
    assert "سؤال 7" in joined


def test_read_session_history_has_no_total_cap(monkeypatch):
    messages = [_msg("user", f"msg-{i}-" + "z" * 2000) for i in range(20)]
    monkeypatch.setattr(exs, "get_session_messages", lambda sid, directory=None: messages)
    result = exs.read_session_history("sid", None, count=20)
    assert result["total"] == 20
    assert result["shown"] == 20
    assert result["omitted"] == 0
    assert all(len(c) <= exs.MAX_HISTORY_CHUNK_CHARS for c in result["chunks"])
    joined = "\n".join(result["chunks"])
    assert "msg-0-" in joined and "msg-19-" in joined
    assert "…" not in joined
    assert "z" * 2000 in joined


def test_read_session_history_empty(monkeypatch):
    monkeypatch.setattr(exs, "get_session_messages", lambda sid, directory=None: [])
    result = exs.read_session_history("sid", None)
    assert result == {"chunks": [], "shown": 0, "total": 0, "omitted": 0}


def test_read_session_history_falls_back_without_directory(monkeypatch):
    seen = []

    def fake_get(session_id, directory=None):
        seen.append(directory)
        return [] if directory else [_msg("user", "hi")]

    monkeypatch.setattr(exs, "get_session_messages", fake_get)
    result = exs.read_session_history("sid", "D:/old", count=5)
    assert seen == ["D:/old", None]
    assert result["shown"] == 1


def test_read_session_history_swallows_sdk_errors(monkeypatch):
    def boom(session_id, directory=None):
        raise RuntimeError("disk")

    monkeypatch.setattr(exs, "get_session_messages", boom)
    assert exs.read_session_history("sid", None)["chunks"] == []


@pytest.mark.parametrize(
    "text,limit,expected",
    [("  hello   world  ", 50, "hello world"), ("abcdef", 4, "abc…"), ("", 10, "")],
)
def test_clip_helpers(text, limit, expected):
    assert exs.clip_one_line(text, limit) == expected


# --- session recency: transcript timestamp beats file mtime -----------------


def _ms(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def _write_jsonl(path, lines, mtime_s):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines)
        + "\n",
        encoding="utf-8",
    )
    os.utime(path, (mtime_s, mtime_s))


def _sdk_info(session_id, cwd, title, mtime_ms):
    return SDKSessionInfo(
        session_id=session_id,
        summary=title,
        custom_title=title,
        first_prompt=title,
        last_modified=mtime_ms,
        cwd=str(cwd),
    )


@pytest.fixture
def recency_world(tmp_path, monkeypatch):
    """Fake ~/.claude/projects with an old-mtime-bumped session and a fresh one."""
    projects = tmp_path / "projects"
    proj_a = projects / "proj-a"
    proj_b = projects / "proj-b"
    approved = tmp_path / "work"
    (approved / "sub").mkdir(parents=True)
    outside = tmp_path / "elsewhere"
    outside.mkdir()

    old_ts = "2026-11-02T08:15:00.000Z"
    new_ts = "2026-12-20T05:51:25.324Z"

    # Old session the desktop app touched: newest mtime, old transcript.
    _write_jsonl(
        proj_a / "old-id.jsonl",
        [
            {"type": "user", "timestamp": old_ts, "cwd": str(approved)},
            {"type": "assistant", "timestamp": "2026-11-02T08:16:00.000Z"},
            {"type": "last-prompt", "lastPrompt": "stale"},
            {"type": "cost-state", "totalCostUSD": 1.2},
            {"type": "mode", "mode": "normal"},
        ],
        mtime_s=1_795_100_000,  # newest mtime, but old transcript
    )
    # Genuinely recent session: older mtime than the stale one.
    _write_jsonl(
        proj_b / "fresh-id.jsonl",
        [
            {"type": "user", "timestamp": new_ts, "cwd": str(approved)},
            {"type": "cost-state", "totalCostUSD": 0.1},
        ],
        mtime_s=1_750_000_000,
    )
    # No timestamped entries at all -> fall back to mtime.
    _write_jsonl(
        proj_a / "notime-id.jsonl",
        [{"type": "mode", "mode": "normal"}, {"type": "tools-used", "tools": []}],
        mtime_s=1_795_000_000,
    )
    # Outside approved_root: must never be returned.
    _write_jsonl(
        proj_a / "outside-id.jsonl",
        [{"type": "user", "timestamp": "2026-12-20T06:00:00.000Z"}],
        mtime_s=1_795_200_000,
    )

    infos = [
        _sdk_info("notime-id", approved, "notime", 1_795_000_000_000),
        _sdk_info("old-id", approved, "old alpha", 1_795_100_000_000),
        _sdk_info("fresh-id", approved / "sub", "fresh beta", 1_750_000_000_000),
        _sdk_info("outside-id", outside, "outside alpha", 1_795_200_000_000),
    ]
    monkeypatch.setattr(exs, "list_sessions", lambda limit=None: list(infos))
    monkeypatch.setattr(exs, "_PROJECTS_DIR", projects)
    return SimpleNamespace(
        approved=approved,
        projects=projects,
        old_ms=_ms(old_ts),
        new_ms=_ms(new_ts),
        old_last_ms=_ms("2026-11-02T08:16:00.000Z"),
    )


def test_session_activity_ms_reads_newest_timestamp(recency_world):
    paths = exs.session_paths_by_id()
    assert set(paths) == {"old-id", "fresh-id", "notime-id", "outside-id"}
    assert exs.session_activity_ms(paths["old-id"]) == recency_world.old_last_ms
    assert exs.session_activity_ms(paths["fresh-id"]) == recency_world.new_ms
    assert exs.session_activity_ms(paths["notime-id"]) is None
    assert exs.session_activity_ms(recency_world.projects / "missing.jsonl") is None


def test_session_activity_ms_tolerates_partial_first_line(tmp_path):
    path = tmp_path / "big.jsonl"
    lines = [
        json.dumps({"type": "cost-state", "pad": "x" * 70000}),
        json.dumps({"type": "user", "timestamp": "2026-06-01T00:00:00.000Z"}),
        json.dumps({"type": "mode", "mode": "normal"}),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert exs.session_activity_ms(path) == _ms("2026-06-01T00:00:00.000Z")


def test_list_attachable_sessions_sorts_by_timestamp_not_mtime(recency_world):
    out = exs.list_attachable_sessions(recency_world.approved, None, 10)
    assert [s.session_id for s in out] == ["fresh-id", "notime-id", "old-id"]
    assert out[0].last_modified == recency_world.new_ms
    assert out[1].last_modified == 1_795_000_000_000  # no timestamps -> mtime
    assert out[2].last_modified == recency_world.old_last_ms
    # Titles and other fields survive the corrected copy.
    assert out[0].custom_title == "fresh beta"


def test_list_attachable_sessions_query_and_limit_after_resort(recency_world):
    assert [s.session_id for s in exs.list_attachable_sessions(
        recency_world.approved, "alpha", 10
    )] == ["old-id"]
    assert [s.session_id for s in exs.list_attachable_sessions(
        recency_world.approved, "BETA", 10
    )] == ["fresh-id"]
    assert [s.session_id for s in exs.list_attachable_sessions(
        recency_world.approved, None, 2
    )] == ["fresh-id", "notime-id"]
    assert [s.session_id for s in exs.list_attachable_sessions(
        recency_world.approved, None, 1
    )] == ["fresh-id"]
