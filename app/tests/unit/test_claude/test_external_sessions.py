"""Tests for the /history helpers in src.claude.external_sessions."""

from types import SimpleNamespace

import pytest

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
