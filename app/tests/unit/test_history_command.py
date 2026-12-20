"""Tests for MessageOrchestrator.agentic_history (/history)."""

import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.orchestrator import MessageOrchestrator
from src.claude import external_sessions as exs
from src.config import create_test_config

SESSION_ID = "aaaa1111-2222-3333-4444-555566667777"


@pytest.fixture
def tmp_dir():
    with tempfile.TemporaryDirectory() as d:
        yield Path(d)


def _info(cwd, title="تست تاریخچه"):
    return SimpleNamespace(
        session_id=SESSION_ID,
        cwd=str(cwd),
        custom_title=title,
        summary=None,
        first_prompt=None,
        last_modified=0,
    )


def _make_orchestrator(approved, tmp_dir):
    settings = create_test_config(
        approved_directory=str(approved),
        agentic_mode=True,
        database_url=f"sqlite:///{tmp_dir / 'data' / 'bot.db'}",
    )
    deps = {"claude_integration": None, "audit_logger": MagicMock()}
    deps["audit_logger"].log_command = AsyncMock()
    return MessageOrchestrator(settings, deps), deps


def _ctx(user_data=None, bot_data=None):
    context = MagicMock()
    context.user_data = user_data if user_data is not None else {}
    context.bot_data = bot_data if bot_data is not None else {}
    return context


def _update(text):
    update = MagicMock()
    update.effective_user.id = 123
    update.message.text = text
    update.message.reply_text = AsyncMock()
    return update


async def test_history_rejects_session_outside_approved(tmp_dir, monkeypatch):
    approved = tmp_dir / "approved"
    outside = tmp_dir / "outside"
    approved.mkdir()
    outside.mkdir()
    orchestrator, _ = _make_orchestrator(approved, tmp_dir)
    monkeypatch.setattr(exs, "find_session", lambda ident: _info(outside))
    called = []
    monkeypatch.setattr(exs, "read_session_history", lambda *a, **k: called.append(a))

    update = _update(f"/history {SESSION_ID[:8]}")
    await orchestrator.agentic_history(update, _ctx())

    assert called == []
    text = update.message.reply_text.call_args[0][0]
    assert "outside the approved directory" in text


async def test_history_unknown_session(tmp_dir, monkeypatch):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _ = _make_orchestrator(approved, tmp_dir)
    monkeypatch.setattr(exs, "find_session", lambda ident: None)

    update = _update("/history deadbeef")
    await orchestrator.agentic_history(update, _ctx())
    text = update.message.reply_text.call_args[0][0]
    assert "Session not found: deadbeef" in text


async def test_history_no_active_session(tmp_dir, monkeypatch):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _ = _make_orchestrator(approved, tmp_dir)
    monkeypatch.setattr(exs, "load_attach_state", lambda path: {})

    update = _update("/history")
    await orchestrator.agentic_history(update, _ctx())
    text = update.message.reply_text.call_args[0][0]
    assert "No active session to read" in text


async def test_history_current_session_splits_chunks(tmp_dir, monkeypatch):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, deps = _make_orchestrator(approved, tmp_dir)
    seen = {}

    monkeypatch.setattr(exs, "find_session", lambda ident: _info(approved))

    def fake_history(session_id, directory, count):
        seen["args"] = (session_id, directory, count)
        return {
            "chunks": ["👤 You\nسلام", "🤖 Claude\nجواب"],
            "shown": 4,
            "total": 10,
            "omitted": 6,
        }

    monkeypatch.setattr(exs, "read_session_history", fake_history)

    update = _update("/history")
    ctx = _ctx(
        user_data={"claude_session_id": SESSION_ID, "current_directory": approved},
        bot_data={"audit_logger": deps["audit_logger"]},
    )
    await orchestrator.agentic_history(update, ctx)

    assert seen["args"] == (SESSION_ID, str(approved), exs.DEFAULT_HISTORY_COUNT)
    calls = update.message.reply_text.call_args_list
    assert len(calls) == 2
    first = calls[0][0][0]
    second = calls[1][0][0]
    assert "(1/2)" in first
    assert "last 4 of 10 messages (6 older hidden — /history 10 for all)" in first
    assert "current session" in first
    assert first.endswith("👤 You\nسلام")
    assert second == "(2/2)\n🤖 Claude\nجواب"
    # Plain text: no parse_mode so session content is not HTML-escaped
    assert "parse_mode" not in calls[0][1]
    deps["audit_logger"].log_command.assert_awaited_once()


async def test_history_parses_id_and_count(tmp_dir, monkeypatch):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _ = _make_orchestrator(approved, tmp_dir)
    seen = {}

    monkeypatch.setattr(exs, "find_session", lambda ident: _info(approved))

    def fake_history(session_id, directory, count):
        seen["ident"] = session_id
        seen["count"] = count
        return {"chunks": ["👤 You\nhi"], "shown": 1, "total": 1, "omitted": 0}

    monkeypatch.setattr(exs, "read_session_history", fake_history)

    update = _update("/history aaaa1111 7")
    await orchestrator.agentic_history(update, _ctx())
    assert seen == {"ident": SESSION_ID, "count": 7}
    body = update.message.reply_text.call_args[0][0]
    assert "current session" not in body

    update = _update("/history 999")
    await orchestrator.agentic_history(
        update,
        _ctx(user_data={"claude_session_id": SESSION_ID, "current_directory": approved}),
    )
    assert seen["count"] == exs.MAX_HISTORY_COUNT


async def test_history_empty_transcript(tmp_dir, monkeypatch):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _ = _make_orchestrator(approved, tmp_dir)
    monkeypatch.setattr(exs, "find_session", lambda ident: _info(approved))
    monkeypatch.setattr(
        exs,
        "read_session_history",
        lambda *a, **k: {"chunks": [], "shown": 0, "total": 0, "omitted": 0},
    )
    update = _update(f"/history {SESSION_ID[:8]}")
    await orchestrator.agentic_history(update, _ctx())
    assert "No readable messages" in update.message.reply_text.call_args[0][0]


# --- /watch ---------------------------------------------------------------


async def test_watch_current_session_registers_watch(tmp_dir, monkeypatch):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, deps = _make_orchestrator(approved, tmp_dir)
    monkeypatch.setattr(exs, "find_session", lambda ident: _info(approved))
    monkeypatch.setattr(exs, "live_session_ids", lambda: {SESSION_ID})
    watcher = MagicMock()

    update = _update("/watch")
    update.effective_chat.id = 555
    ctx = _ctx(
        user_data={"claude_session_id": SESSION_ID, "current_directory": approved},
        bot_data={"session_watcher": watcher, "audit_logger": deps["audit_logger"]},
    )
    await orchestrator.agentic_watch(update, ctx)

    watcher.add_watch.assert_called_once_with(
        123, 555, SESSION_ID, str(approved.resolve()), "تست تاریخچه"
    )
    body = update.message.reply_text.call_args[0][0]
    assert "واچ زنده روشن شد" in body
    assert "🟢" in body
    assert SESSION_ID[:8] in body
    # The confirmation carries a stop button instead of typing /watch off
    markup = update.message.reply_text.call_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].callback_data == "watch:off"


async def test_watch_explicit_id_then_off(tmp_dir, monkeypatch):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, deps = _make_orchestrator(approved, tmp_dir)
    monkeypatch.setattr(exs, "find_session", lambda ident: _info(approved))
    monkeypatch.setattr(exs, "live_session_ids", lambda: set())
    watcher = MagicMock()
    watcher.remove_watch = MagicMock(return_value=True)
    ctx = _ctx(bot_data={"session_watcher": watcher})

    update = _update("/watch aaaa1111")
    await orchestrator.agentic_watch(update, ctx)
    watcher.add_watch.assert_called_once()
    assert "⚪" in update.message.reply_text.call_args[0][0]

    update = _update("/watch off")
    await orchestrator.agentic_watch(update, ctx)
    watcher.remove_watch.assert_called_once_with(123)
    assert "خاموش شد" in update.message.reply_text.call_args[0][0]


async def test_watch_unknown_session_and_no_active_session(tmp_dir, monkeypatch):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, deps = _make_orchestrator(approved, tmp_dir)
    monkeypatch.setattr(exs, "load_attach_state", lambda path: {})
    monkeypatch.setattr(exs, "find_session", lambda ident: None)
    watcher = MagicMock()
    ctx = _ctx(bot_data={"session_watcher": watcher})

    update = _update("/watch deadbeef")
    await orchestrator.agentic_watch(update, ctx)
    assert "Session not found: deadbeef" in update.message.reply_text.call_args[0][0]

    update = _update("/watch")
    await orchestrator.agentic_watch(update, ctx)
    assert "No active session to watch" in update.message.reply_text.call_args[0][0]
    watcher.add_watch.assert_not_called()


async def test_watch_rejects_session_outside_approved(tmp_dir, monkeypatch):
    approved = tmp_dir / "approved"
    outside = tmp_dir / "outside"
    approved.mkdir()
    outside.mkdir()
    orchestrator, deps = _make_orchestrator(approved, tmp_dir)
    monkeypatch.setattr(exs, "find_session", lambda ident: _info(outside))
    watcher = MagicMock()
    ctx = _ctx(bot_data={"session_watcher": watcher})

    update = _update(f"/watch {SESSION_ID[:8]}")
    await orchestrator.agentic_watch(update, ctx)
    assert "outside the approved directory" in update.message.reply_text.call_args[0][0]
    watcher.add_watch.assert_not_called()
