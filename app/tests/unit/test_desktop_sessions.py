"""Tests for live sessions view, /new folder picker and desktop session linking."""

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.orchestrator import MessageOrchestrator
from src.claude import desktop_sessions as ds
from src.claude import external_sessions as exs
from src.config import create_test_config


@pytest.fixture
def tmp_dir():
    with tempfile.TemporaryDirectory() as d:
        yield Path(d)


def _desktop_root(base: Path) -> Path:
    root = base / "claude-code-sessions"
    scope = root / "11111111-1111-1111-1111-111111111111" / "22222222-2222-2222-2222-222222222222"
    scope.mkdir(parents=True)
    (scope / "local_old.json").write_text(
        json.dumps(
            {
                "recordKind": "ccd",
                "sessionId": "local_old",
                "cliSessionId": "aaaaaaaa-0000-0000-0000-000000000000",
                "cwd": "D:\\x",
                "envScopeId": "22222222-2222-2222-2222-222222222222",
                "startedFromEnvironmentId": "22222222-2222-2222-2222-222222222222",
            }
        ),
        encoding="utf-8",
    )
    return root


def test_link_session_to_desktop_creates_record(tmp_dir):
    root = _desktop_root(tmp_dir)
    path = ds.link_session_to_desktop(
        "bbbbbbbb-1111-1111-1111-111111111111",
        "D:\\Desktop\\Projects\\proj",
        prompt="ساخت لندینگ جدید برای مشتری",
        root=root,
    )
    assert path is not None and path.exists()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["cliSessionId"] == "bbbbbbbb-1111-1111-1111-111111111111"
    assert data["cwd"] == "D:\\Desktop\\Projects\\proj"
    assert data["title"].startswith("ساخت لندینگ")
    assert data["envScopeId"] == "22222222-2222-2222-2222-222222222222"
    assert data["isArchived"] is False
    # The existing record is untouched
    assert len(list(path.parent.glob("local_*.json"))) == 2


def test_link_session_to_desktop_is_idempotent(tmp_dir):
    root = _desktop_root(tmp_dir)
    first = ds.link_session_to_desktop("cccccccc-0000-0000-0000-000000000000", "D:\\p", root=root)
    second = ds.link_session_to_desktop("cccccccc-0000-0000-0000-000000000000", "D:\\p", root=root)
    assert first == second
    assert len(list(first.parent.glob("local_*.json"))) == 2


def test_link_session_to_desktop_missing_root_is_noop(tmp_dir):
    assert ds.link_session_to_desktop("dddd", "D:\\p", root=tmp_dir / "nope") is None


def test_live_sessions_sorted_and_ids(tmp_dir):
    (tmp_dir / "1.json").write_text(
        json.dumps({"pid": 1, "sessionId": "s1", "status": "idle", "updatedAt": 100}),
        encoding="utf-8",
    )
    (tmp_dir / "2.json").write_text(
        json.dumps({"pid": 2, "sessionId": "s2", "status": "busy", "updatedAt": 300}),
        encoding="utf-8",
    )
    (tmp_dir / "junk.json").write_text("not json", encoding="utf-8")
    rows = exs.live_sessions(tmp_dir)
    assert [r["sessionId"] for r in rows] == ["s2", "s1"]


def _make(approved, tmp_dir):
    settings = create_test_config(
        approved_directory=str(approved),
        agentic_mode=True,
        database_url=f"sqlite:///{tmp_dir / 'data' / 'bot.db'}",
    )
    deps = {"claude_integration": None, "audit_logger": MagicMock()}
    deps["audit_logger"].log_command = AsyncMock()
    return MessageOrchestrator(settings, deps), settings, deps


def _ctx(deps=None):
    context = MagicMock()
    context.user_data = {}
    context.args = None
    context.bot_data = deps or {}
    return context


def _msg_update(text):
    update = MagicMock()
    update.effective_user.id = 123
    update.effective_user.first_name = "Test"
    update.message.text = text
    update.message.reply_text = AsyncMock()
    return update


def _cb_update(data, user_id=123):
    update = MagicMock()
    update.callback_query.data = data
    update.callback_query.from_user.id = user_id
    update.callback_query.answer = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()
    update.callback_query.message.chat.id = 555
    update.callback_query.message.reply_text = AsyncMock()
    return update


async def test_new_with_folder_argument_switches_directory(tmp_dir):
    approved = tmp_dir / "approved"
    (approved / "proj").mkdir(parents=True)
    orchestrator, _, deps = _make(approved, tmp_dir)
    update = _msg_update("/new proj")
    context = _ctx(deps)
    context.user_data["claude_session_id"] = "old"
    await orchestrator.agentic_new(update, context)
    assert context.user_data["claude_session_id"] is None
    assert context.user_data["current_directory"] == (approved / "proj").resolve()
    assert "proj" in update.message.reply_text.call_args[0][0]


async def test_new_with_bad_folder_reports_error(tmp_dir):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _, deps = _make(approved, tmp_dir)
    update = _msg_update("/new ../outside")
    context = _ctx(deps)
    context.user_data["claude_session_id"] = "keep"
    await orchestrator.agentic_new(update, context)
    assert context.user_data["claude_session_id"] == "keep"
    assert "پیدا نشد" in update.message.reply_text.call_args[0][0]


async def test_newdir_callback_resets_session_in_folder(tmp_dir):
    approved = tmp_dir / "approved"
    (approved / "proj").mkdir(parents=True)
    orchestrator, _, deps = _make(approved, tmp_dir)
    update = _cb_update("newdir:proj")
    context = _ctx(deps)
    context.user_data["claude_session_id"] = "old"
    await orchestrator._handle_newdir_callback(update, context)
    assert context.user_data["claude_session_id"] is None
    assert context.user_data["force_new_session"] is True
    assert context.user_data["current_directory"] == (approved / "proj").resolve()
    assert "proj" in update.callback_query.edit_message_text.call_args[0][0]


async def test_sessions_shows_live_section_with_watch_button(tmp_dir, monkeypatch):
    approved = tmp_dir / "approved"
    (approved / "proj").mkdir(parents=True)
    orchestrator, _, deps = _make(approved, tmp_dir)
    live_sid = "eeeeeeee-1111-2222-3333-444444444444"
    monkeypatch.setattr(exs, "list_attachable_sessions", lambda root, query, limit: [])
    monkeypatch.setattr(
        exs,
        "live_sessions",
        lambda *a, **k: [
            {
                "pid": 1,
                "sessionId": live_sid,
                "cwd": str(approved / "proj"),
                "name": "کار روی پروژه",
                "status": "busy",
                "updatedAt": 1_700_000_000_000,
            }
        ],
    )
    update = _msg_update("/sessions")
    await orchestrator.agentic_sessions(update, _ctx(deps))
    text = update.message.reply_text.call_args[0][0]
    markup = update.message.reply_text.call_args[1]["reply_markup"]
    datas = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert "در حال اجرا" in text
    assert "کار روی پروژه" in text
    assert f"watch:{live_sid}" in datas


async def test_watch_callback_on_live_session_starts_watch(tmp_dir, monkeypatch):
    approved = tmp_dir / "approved"
    (approved / "proj").mkdir(parents=True)
    orchestrator, _, deps = _make(approved, tmp_dir)
    watcher = MagicMock()
    watcher.remove_watch = MagicMock(return_value=False)
    deps["session_watcher"] = watcher
    sid = "ffffffff-1111-2222-3333-444444444444"
    info = SimpleNamespace(session_id=sid, cwd=str(approved / "proj"), custom_title="عنوان", summary="", first_prompt="")
    monkeypatch.setattr(exs, "find_session", lambda ident: info if ident == sid else None)
    monkeypatch.setattr(exs, "live_session_ids", lambda: {sid})
    update = _cb_update(f"watch:{sid}")
    await orchestrator._handle_watch_callback(update, _ctx(deps))
    watcher.add_watch.assert_called_once_with(123, 555, sid, str((approved / "proj").resolve()), "عنوان")
    assert "واچ زنده روشن شد" in update.callback_query.edit_message_text.call_args[0][0]


async def test_handle_text_links_new_session_to_desktop(tmp_dir, monkeypatch):
    """agentic_text calls the desktop linker after Claude returns a new session id."""
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _, deps = _make(approved, tmp_dir)
    calls = []

    def fake_link(session_id, cwd, prompt=None, title=None, model=None, root=None):
        calls.append((session_id, cwd, prompt))
        return None

    monkeypatch.setattr(ds, "link_session_to_desktop", fake_link)
    response = SimpleNamespace(
        session_id="99999999-0000-0000-0000-000000000000",
        content="ok",
        is_error=False,
        cost=0.0,
        duration_ms=1.0,
        num_turns=1,
        tools_used=[],
        error_message=None,
        stop_reason=None,
        interrupted=False,
        metadata={},
    )
    fake_claude = MagicMock()
    fake_claude.run_command = AsyncMock(return_value=response)
    deps["claude_integration"] = fake_claude
    update = _msg_update("سلام")
    update.message.chat.send_action = AsyncMock()
    progress = MagicMock()
    progress.edit_text = AsyncMock()
    update.message.reply_text = AsyncMock(return_value=progress)
    context = _ctx(deps)
    context.user_data = {"current_directory": approved}
    await orchestrator.agentic_text(update, context)
    assert calls and calls[0][0] == "99999999-0000-0000-0000-000000000000"
    assert calls[0][2] == "سلام"
