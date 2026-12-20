"""Message orchestrator — single entry point for all Telegram updates.

Routes messages based on agentic vs classic mode. In agentic mode, provides
a minimal conversational interface without inline keyboards. In classic mode,
delegates to existing full-featured handlers.
"""

import asyncio
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

import structlog
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from ..claude.sdk_integration import StreamUpdate
from ..config.settings import Settings
from ..projects import PrivateTopicsUnavailableError
from .commands import effort_command, restart_command, sync_threads
from .menu import MENU_LABEL_TO_COMMAND, main_menu_keyboard
from .utils.draft_streamer import DraftStreamer, generate_draft_id
from .utils.effort import EFFORT_LEVELS, EFFORT_STATE_KEY, get_effort, set_effort
from .utils.error_messages import _format_error_message
from .utils.html_format import escape_html
from .utils.image_extractor import (
    ImageAttachment,
    should_send_as_photo,
    validate_image_path,
)
from .utils.quote_prompt import build_user_prompt
from .utils.working_directory import _update_working_directory_from_claude_response

logger = structlog.get_logger()


async def _answer_query(query, text: Optional[str] = None, show_alert: bool = False) -> None:
    """Answer a callback query, ignoring expired/invalid query ids.

    Bale (like Telegram) rejects answers to queries older than a few minutes
    with BadRequest ("Query is too old...").  After a long Claude turn the
    spinner is already gone, so the failure is harmless and must not bubble
    up to the global error handler.
    """
    try:
        if text is None:
            await query.answer()
        else:
            await query.answer(text, show_alert=show_alert)
    except BadRequest as exc:
        logger.debug("Ignored callback answer failure", error=str(exc))

_MEDIA_TYPE_MAP = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}

# Patterns that look like secrets/credentials in CLI arguments
_SECRET_PATTERNS: List[re.Pattern[str]] = [
    # API keys / tokens (sk-ant-..., sk-..., ghp_..., gho_..., github_pat_..., xoxb-...)
    re.compile(
        r"(sk-ant-api\d*-[A-Za-z0-9_-]{10})[A-Za-z0-9_-]*"
        r"|(sk-[A-Za-z0-9_-]{20})[A-Za-z0-9_-]*"
        r"|(ghp_[A-Za-z0-9]{5})[A-Za-z0-9]*"
        r"|(gho_[A-Za-z0-9]{5})[A-Za-z0-9]*"
        r"|(github_pat_[A-Za-z0-9_]{5})[A-Za-z0-9_]*"
        r"|(xoxb-[A-Za-z0-9]{5})[A-Za-z0-9-]*"
    ),
    # AWS access keys
    re.compile(r"(AKIA[0-9A-Z]{4})[0-9A-Z]{12}"),
    # Generic long hex/base64 tokens after common flags/env patterns
    re.compile(
        r"((?:--token|--secret|--password|--api-key|--apikey|--auth)"
        r"[= ]+)['\"]?[A-Za-z0-9+/_.:-]{8,}['\"]?"
    ),
    # Inline env assignments like KEY=value
    re.compile(
        r"((?:TOKEN|SECRET|PASSWORD|API_KEY|APIKEY|AUTH_TOKEN|PRIVATE_KEY"
        r"|ACCESS_KEY|CLIENT_SECRET|WEBHOOK_SECRET)"
        r"=)['\"]?[^\s'\"]{8,}['\"]?"
    ),
    # Bearer / Basic auth headers
    re.compile(r"(Bearer )[A-Za-z0-9+/_.:-]{8,}" r"|(Basic )[A-Za-z0-9+/=]{8,}"),
    # Connection strings with credentials  user:pass@host
    re.compile(r"://([^:]+:)[^@]{4,}(@)"),
]


def _redact_secrets(text: str) -> str:
    """Replace likely secrets/credentials with redacted placeholders."""
    result = text
    for pattern in _SECRET_PATTERNS:
        result = pattern.sub(
            lambda m: next((g + "***" for g in m.groups() if g is not None), "***"),
            result,
        )
    return result


# Tool name -> friendly emoji mapping for verbose output
_TOOL_ICONS: Dict[str, str] = {
    "Read": "\U0001f4d6",
    "Write": "\u270f\ufe0f",
    "Edit": "\u270f\ufe0f",
    "MultiEdit": "\u270f\ufe0f",
    "Bash": "\U0001f4bb",
    "Glob": "\U0001f50d",
    "Grep": "\U0001f50d",
    "LS": "\U0001f4c2",
    "Task": "\U0001f9e0",
    "TaskOutput": "\U0001f9e0",
    "WebFetch": "\U0001f310",
    "WebSearch": "\U0001f310",
    "NotebookRead": "\U0001f4d3",
    "NotebookEdit": "\U0001f4d3",
    "TodoRead": "\u2611\ufe0f",
    "TodoWrite": "\u2611\ufe0f",
}


def _tool_icon(name: str) -> str:
    """Return emoji for a tool, with a default wrench."""
    return _TOOL_ICONS.get(name, "\U0001f527")


@dataclass
class ActiveRequest:
    """Tracks an in-flight Claude request so it can be interrupted."""

    user_id: int
    interrupt_event: asyncio.Event = field(default_factory=asyncio.Event)
    interrupted: bool = False
    progress_msg: Any = None  # telegram Message object


@dataclass
class PendingToolApproval:
    """Tracks an in-flight interactive tool-approval prompt."""

    user_id: int
    future: "asyncio.Future[bool]"


class MessageOrchestrator:
    """Routes messages based on mode. Single entry point for all Telegram updates."""

    def __init__(self, settings: Settings, deps: Dict[str, Any]):
        self.settings = settings
        self.deps = deps
        self._active_requests: Dict[int, ActiveRequest] = {}
        self._pending_tool_approvals: Dict[str, PendingToolApproval] = {}
        self._known_commands: frozenset[str] = frozenset()

    def _inject_deps(self, handler: Callable) -> Callable:  # type: ignore[type-arg]
        """Wrap handler to inject dependencies into context.bot_data."""

        async def wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            for key, value in self.deps.items():
                context.bot_data[key] = value
            context.bot_data["settings"] = self.settings
            context.user_data.pop("_thread_context", None)

            is_sync_bypass = handler.__name__ == "sync_threads"
            is_start_bypass = handler.__name__ in {"start_command", "agentic_start"}
            message_thread_id = self._extract_message_thread_id(update)
            should_enforce = self.settings.enable_project_threads

            if should_enforce:
                if self.settings.project_threads_mode == "private":
                    should_enforce = not is_sync_bypass and not (
                        is_start_bypass and message_thread_id is None
                    )
                else:
                    should_enforce = not is_sync_bypass

            if should_enforce:
                allowed = await self._apply_thread_routing_context(update, context)
                if not allowed:
                    return

            try:
                await handler(update, context)
            finally:
                if should_enforce:
                    self._persist_thread_state(context)

        return wrapped

    async def _apply_thread_routing_context(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> bool:
        """Enforce strict project-thread routing and load thread-local state."""
        manager = context.bot_data.get("project_threads_manager")
        if manager is None:
            await self._reject_for_thread_mode(
                update,
                "❌ <b>Project Thread Mode Misconfigured</b>\n\n"
                "Thread manager is not initialized.",
            )
            return False

        chat = update.effective_chat
        message = update.effective_message
        if not chat or not message:
            return False

        if self.settings.project_threads_mode == "group":
            if chat.id != self.settings.project_threads_chat_id:
                await self._reject_for_thread_mode(
                    update,
                    manager.guidance_message(mode=self.settings.project_threads_mode),
                )
                return False
        else:
            if getattr(chat, "type", "") != "private":
                await self._reject_for_thread_mode(
                    update,
                    manager.guidance_message(mode=self.settings.project_threads_mode),
                )
                return False

        message_thread_id = self._extract_message_thread_id(update)
        if not message_thread_id:
            await self._reject_for_thread_mode(
                update,
                manager.guidance_message(mode=self.settings.project_threads_mode),
            )
            return False

        project = await manager.resolve_project(chat.id, message_thread_id)
        if not project:
            await self._reject_for_thread_mode(
                update,
                manager.guidance_message(mode=self.settings.project_threads_mode),
            )
            return False

        state_key = f"{chat.id}:{message_thread_id}"
        thread_states = context.user_data.setdefault("thread_state", {})
        state = thread_states.get(state_key, {})

        project_root = project.absolute_path
        current_dir_raw = state.get("current_directory")
        current_dir = (
            Path(current_dir_raw).resolve() if current_dir_raw else project_root
        )
        if not self._is_within(current_dir, project_root) or not current_dir.is_dir():
            current_dir = project_root

        context.user_data["current_directory"] = current_dir
        context.user_data["claude_session_id"] = state.get("claude_session_id")
        effort = state.get(EFFORT_STATE_KEY)
        if effort in EFFORT_LEVELS:
            context.user_data[EFFORT_STATE_KEY] = effort
        else:
            context.user_data.pop(EFFORT_STATE_KEY, None)
        context.user_data["_thread_context"] = {
            "chat_id": chat.id,
            "message_thread_id": message_thread_id,
            "state_key": state_key,
            "project_slug": project.slug,
            "project_root": str(project_root),
            "project_name": project.name,
        }
        return True

    def _persist_thread_state(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Persist compatibility keys back into per-thread state."""
        thread_context = context.user_data.get("_thread_context")
        if not thread_context:
            return

        project_root = Path(thread_context["project_root"])
        current_dir = context.user_data.get("current_directory", project_root)
        if not isinstance(current_dir, Path):
            current_dir = Path(str(current_dir))
        current_dir = current_dir.resolve()
        if not self._is_within(current_dir, project_root) or not current_dir.is_dir():
            current_dir = project_root

        thread_states = context.user_data.setdefault("thread_state", {})
        thread_states[thread_context["state_key"]] = {
            "current_directory": str(current_dir),
            "claude_session_id": context.user_data.get("claude_session_id"),
            EFFORT_STATE_KEY: get_effort(context),
            "project_slug": thread_context["project_slug"],
        }

    @staticmethod
    def _is_within(path: Path, root: Path) -> bool:
        """Return True if path is within root."""
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    @staticmethod
    def _extract_message_thread_id(update: Update) -> Optional[int]:
        """Extract topic/thread id from update message for forum/direct topics."""
        message = update.effective_message
        if not message:
            return None
        message_thread_id = getattr(message, "message_thread_id", None)
        if isinstance(message_thread_id, int) and message_thread_id > 0:
            return message_thread_id
        dm_topic = getattr(message, "direct_messages_topic", None)
        topic_id = getattr(dm_topic, "topic_id", None) if dm_topic else None
        if isinstance(topic_id, int) and topic_id > 0:
            return topic_id
        # Telegram omits message_thread_id for the General topic in forum
        # supergroups; its canonical thread ID is 1.
        chat = update.effective_chat
        if chat and getattr(chat, "is_forum", False):
            return 1
        return None

    async def _reject_for_thread_mode(self, update: Update, message: str) -> None:
        """Send a guidance response when strict thread routing rejects an update."""
        query = update.callback_query
        if query:
            try:
                await _answer_query(query)
            except Exception:
                pass
            if query.message:
                await query.message.reply_text(message, parse_mode="HTML")
            return

        if update.effective_message:
            await update.effective_message.reply_text(message, parse_mode="HTML")

    def register_handlers(self, app: Application) -> None:
        """Register handlers based on mode."""
        if self.settings.agentic_mode:
            self._register_agentic_handlers(app)
        else:
            self._register_classic_handlers(app)

    def _register_agentic_handlers(self, app: Application) -> None:
        """Register agentic handlers: commands + text/file/photo."""
        # Commands
        handlers = [
            ("start", self.agentic_start),
            ("new", self.agentic_new),
            ("status", self.agentic_status),
            ("verbose", self.agentic_verbose),
            ("effort", self.agentic_effort),
            ("model", self.agentic_model),
            ("repo", self.agentic_repo),
            ("sessions", self.agentic_sessions),
            ("attach", self.agentic_attach),
            ("history", self.agentic_history),
            ("watch", self.agentic_watch),
            ("menu", self.agentic_menu),
            ("help", self.agentic_menu),
            ("restart", restart_command),
        ]
        if self.settings.enable_project_threads:
            handlers.append(("sync_threads", sync_threads))

        # Derive known commands dynamically — avoids drift when new commands are added
        self._known_commands: frozenset[str] = frozenset(cmd for cmd, _ in handlers)

        for cmd, handler in handlers:
            app.add_handler(CommandHandler(cmd, self._inject_deps(handler)))

        # Main-menu keyboard buttons (plain text == button label) — dispatched
        # to the matching command; registered before the plain-text handler.
        app.add_handler(
            MessageHandler(
                filters.Text(list(MENU_LABEL_TO_COMMAND)),
                self._inject_deps(self._handle_menu_button),
            )
        )

        # Text messages -> Claude
        app.add_handler(
            MessageHandler(
                filters.TEXT & ~filters.COMMAND,
                self._inject_deps(self.agentic_text),
            ),
            group=10,
        )

        # Unknown slash commands -> Claude (passthrough in agentic mode).
        # Registered commands are handled by CommandHandlers in group 0
        # (higher priority). This catches any /command not matched there
        # and forwards it to Claude, while skipping known commands to
        # avoid double-firing.
        app.add_handler(
            MessageHandler(
                filters.COMMAND,
                self._inject_deps(self._handle_unknown_command),
            ),
            group=10,
        )

        # File uploads -> Claude
        app.add_handler(
            MessageHandler(
                filters.Document.ALL, self._inject_deps(self.agentic_document)
            ),
            group=10,
        )

        # Photo uploads -> Claude
        app.add_handler(
            MessageHandler(filters.PHOTO, self._inject_deps(self.agentic_photo)),
            group=10,
        )

        # Voice messages -> transcribe -> Claude
        app.add_handler(
            MessageHandler(filters.VOICE, self._inject_deps(self.agentic_voice)),
            group=10,
        )

        # Stop button callback (must be before cd: handler)
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._handle_stop_callback),
                pattern=r"^stop:",
            )
        )

        # Interactive tool-approval callback (Allow/Deny buttons)
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._handle_tool_approval_callback),
                pattern=r"^tapv:",
            )
        )

        # Only cd: callbacks (for project selection), scoped by pattern
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._agentic_callback),
                pattern=r"^cd:",
            )
        )

        # /new folder-picker callbacks
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._handle_newdir_callback),
                pattern=r"^newdir:",
            )
        )

        # Attach-to-Claude-Code-session callbacks (/sessions list buttons)
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._handle_session_callback),
                pattern=r"^sess:",
            )
        )

        # Model-picker callbacks (/model buttons)
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._handle_model_callback),
                pattern=r"^model:",
            )
        )

        # Effort-picker callbacks (/effort buttons)
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._handle_effort_callback),
                pattern=r"^effort:",
            )
        )

        # Watch stop button (/watch confirmation)
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._handle_watch_callback),
                pattern=r"^watch:",
            )
        )

        logger.info("Agentic handlers registered")

    def _register_classic_handlers(self, app: Application) -> None:
        """Register full classic handler set (moved from core.py)."""
        from .handlers import callback, command, message

        handlers = [
            ("start", command.start_command),
            ("help", command.help_command),
            ("new", command.new_session),
            ("continue", command.continue_session),
            ("end", command.end_session),
            ("ls", command.list_files),
            ("cd", command.change_directory),
            ("pwd", command.print_working_directory),
            ("projects", command.show_projects),
            ("status", command.session_status),
            ("effort", effort_command),
            ("export", command.export_session),
            ("actions", command.quick_actions),
            ("git", command.git_command),
            ("restart", restart_command),
        ]
        if self.settings.enable_project_threads:
            handlers.append(("sync_threads", sync_threads))

        for cmd, handler in handlers:
            app.add_handler(CommandHandler(cmd, self._inject_deps(handler)))

        app.add_handler(
            MessageHandler(
                filters.TEXT & ~filters.COMMAND,
                self._inject_deps(message.handle_text_message),
            ),
            group=10,
        )
        app.add_handler(
            MessageHandler(
                filters.Document.ALL, self._inject_deps(message.handle_document)
            ),
            group=10,
        )
        app.add_handler(
            MessageHandler(filters.PHOTO, self._inject_deps(message.handle_photo)),
            group=10,
        )
        app.add_handler(
            MessageHandler(filters.VOICE, self._inject_deps(message.handle_voice)),
            group=10,
        )
        app.add_handler(
            CallbackQueryHandler(self._inject_deps(callback.handle_callback_query))
        )

        logger.info("Classic handlers registered (15 commands + full handler set)")

    async def get_bot_commands(self) -> list:  # type: ignore[type-arg]
        """Return bot commands appropriate for current mode."""
        if self.settings.agentic_mode:
            commands = [
                BotCommand("start", "Start the bot"),
                BotCommand("new", "Start a fresh session"),
                BotCommand("status", "Show session status"),
                BotCommand("verbose", "Set output verbosity (0/1/2)"),
                BotCommand("effort", "Set Claude reasoning effort"),
                BotCommand("model", "Select Claude model"),
                BotCommand("repo", "List repos / switch workspace"),
                BotCommand("sessions", "Attach to a Claude Code session"),
                BotCommand("history", "Replay a session's recent messages"),
                BotCommand("watch", "Live-follow a session's replies"),
                BotCommand("menu", "منوی اصلی"),
                BotCommand("restart", "Restart the bot"),
            ]
            if self.settings.enable_project_threads:
                commands.append(BotCommand("sync_threads", "Sync project topics"))
            return commands
        else:
            commands = [
                BotCommand("start", "Start bot and show help"),
                BotCommand("help", "Show available commands"),
                BotCommand("new", "Clear context and start fresh session"),
                BotCommand("continue", "Explicitly continue last session"),
                BotCommand("end", "End current session and clear context"),
                BotCommand("ls", "List files in current directory"),
                BotCommand("cd", "Change directory (resumes project session)"),
                BotCommand("pwd", "Show current directory"),
                BotCommand("projects", "Show all projects"),
                BotCommand("status", "Show session status"),
                BotCommand("effort", "Set Claude reasoning effort"),
                BotCommand("export", "Export current session"),
                BotCommand("actions", "Show quick actions"),
                BotCommand("git", "Git repository commands"),
                BotCommand("restart", "Restart the bot"),
            ]
            if self.settings.enable_project_threads:
                commands.append(BotCommand("sync_threads", "Sync project topics"))
            return commands

    # --- Agentic handlers ---

    async def agentic_start(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Brief welcome, no buttons."""
        user = update.effective_user
        sync_line = ""
        if (
            self.settings.enable_project_threads
            and self.settings.project_threads_mode == "private"
        ):
            if (
                not update.effective_chat
                or getattr(update.effective_chat, "type", "") != "private"
            ):
                await update.message.reply_text(
                    "🚫 <b>Private Topics Mode</b>\n\n"
                    "Use this bot in a private chat and run <code>/start</code> there.",
                    parse_mode="HTML",
                )
                return
            manager = context.bot_data.get("project_threads_manager")
            if manager:
                try:
                    result = await manager.sync_topics(
                        context.bot,
                        chat_id=update.effective_chat.id,
                    )
                    sync_line = (
                        "\n\n🧵 Topics synced"
                        f" (created {result.created}, reused {result.reused})."
                    )
                except PrivateTopicsUnavailableError:
                    await update.message.reply_text(
                        manager.private_topics_unavailable_message(),
                        parse_mode="HTML",
                    )
                    return
                except Exception:
                    sync_line = "\n\n🧵 Topic sync failed. Run /sync_threads to retry."
        current_dir = context.user_data.get(
            "current_directory", self.settings.approved_directory
        )
        session_id = context.user_data.get("claude_session_id")
        session_label = (
            f"<code>{escape_html(str(session_id)[:8])}</code>"
            if session_id
            else "بدون سشن فعال"
        )
        model_label = self.settings.claude_model or "پیش‌فرض"

        safe_name = escape_html(user.first_name)
        await update.message.reply_text(
            f"سلام {safe_name} 👋\n\n"
            "✨ <b>Claude Code Remote</b>\n"
            "از همین‌جا Claude Code را روی سیستمت کنترل کن.\n\n"
            f"📂 <code>{escape_html(str(current_dir))}</code>\n"
            f"🧵 سشن: {session_label}\n"
            f"🤖 مدل: <code>{escape_html(model_label)}</code>"
            f"{sync_line}\n\n"
            "دکمه‌های پایین را بزن یا فقط پیامت را بنویس.",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )

    async def _link_desktop_session(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        session_id: Optional[str],
        cwd: Any,
        prompt: Optional[str] = None,
    ) -> None:
        """Make a bot-created session show up in the desktop app's sidebar."""
        if not session_id or not getattr(self.settings, "claude_desktop_session_sync", True):
            return
        try:
            from ..claude.desktop_sessions import link_session_to_desktop

            await asyncio.to_thread(
                link_session_to_desktop,
                session_id,
                str(cwd),
                prompt,
                None,
                self.settings.claude_model,
            )
        except Exception as e:  # pragma: no cover - never break a reply
            logger.debug("Desktop session link skipped", error=str(e))

    async def _reset_session_for(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        user_id: int,
        target_dir: Optional[Path] = None,
    ) -> None:
        """Start a fresh session (optionally in *target_dir*) and drop any attach."""
        context.user_data["claude_session_id"] = None
        context.user_data["session_started"] = True
        context.user_data["force_new_session"] = True
        if target_dir is not None:
            context.user_data["current_directory"] = target_dir

        # Forget a persisted /sessions attachment so a restart stays on /new
        state_path = self._attach_state_path()
        if state_path is not None:
            from ..claude.external_sessions import save_attach_state

            await asyncio.to_thread(save_attach_state, state_path, user_id, None)

    async def agentic_new(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """/new [folder] or menu button — start a fresh session in a chosen project folder."""
        from ..claude.external_sessions import approved_dir_for

        base = self.settings.approved_directory
        tail = self._command_tail(update, "new").strip().strip('"').strip("'")
        user_id = update.effective_user.id

        if tail:
            candidate = Path(tail)
            if not candidate.is_absolute():
                candidate = base / tail
            target = await asyncio.to_thread(
                approved_dir_for, str(candidate), base
            )
            if target is None:
                await update.message.reply_text(
                    f"پوشه پیدا نشد یا بیرون از مسیر مجاز است: <code>{escape_html(tail)}</code>",
                    parse_mode="HTML",
                )
                return
            await self._reset_session_for(context, user_id, target)
            await update.message.reply_text(
                f"🆕 سشن جدید در <code>{escape_html(str(target))}</code> آماده است — چه کاری شروع کنم؟",
                parse_mode="HTML",
            )
            return

        # No folder given — show the project folders as buttons.
        try:
            entries = sorted(
                [d for d in base.iterdir() if d.is_dir() and not d.name.startswith(".")],
                key=lambda d: d.name.lower(),
            )
        except OSError:
            entries = []

        current_dir = context.user_data.get("current_directory", base)
        rows: List[List[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    f"📂 همین پوشه ({current_dir.name or 'ریشه'})",
                    callback_data="newdir:__current__",
                )
            ]
        ]
        for i in range(0, min(len(entries), 30), 2):
            row = []
            for d in entries[i : i + 2]:
                data = f"newdir:{d.name}"
                if len(data.encode("utf-8")) > 60:
                    continue
                row.append(InlineKeyboardButton(d.name, callback_data=data))
            if row:
                rows.append(row)

        await update.message.reply_text(
            "🆕 <b>سشن جدید</b>\nپوشهٔ پروژه را انتخاب کن:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(rows),
        )

    async def _handle_newdir_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle newdir: callbacks — start a fresh session in the chosen folder."""
        from ..claude.external_sessions import approved_dir_for

        query = update.callback_query
        await _answer_query(query)
        choice = (query.data or "").split(":", 1)[-1]
        base = self.settings.approved_directory
        if choice == "__current__":
            target = context.user_data.get("current_directory", base)
        else:
            target = await asyncio.to_thread(
                approved_dir_for, str(base / choice), base
            )
        if target is None or not Path(target).is_dir():
            try:
                await query.edit_message_text(
                    f"پوشه پیدا نشد: <code>{escape_html(choice)}</code>",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            return
        await self._reset_session_for(context, query.from_user.id, Path(target))
        try:
            await query.edit_message_text(
                f"🆕 سشن جدید در <code>{escape_html(str(target))}</code> آماده است — چه کاری شروع کنم؟",
                parse_mode="HTML",
            )
        except Exception:
            pass
        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=query.from_user.id,
                command="new",
                args=[Path(target).name],
                success=True,
            )

    async def agentic_status(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Compact one-line status, no buttons."""
        current_dir = context.user_data.get(
            "current_directory", self.settings.approved_directory
        )
        dir_display = str(current_dir)

        session_id = context.user_data.get("claude_session_id")
        session_status = f"active ({session_id[:8]})" if session_id else "none"
        effort = get_effort(context) or "default"
        model_label = self.settings.claude_model or "default"

        # Cost info
        cost_str = ""
        rate_limiter = context.bot_data.get("rate_limiter")
        if rate_limiter:
            try:
                user_status = rate_limiter.get_user_status(update.effective_user.id)
                cost_usage = user_status.get("cost_usage", {})
                current_cost = cost_usage.get("current", 0.0)
                cost_str = f"\n💰 Cost: ${current_cost:.2f}"
            except Exception:
                pass

        await update.message.reply_text(
            "📊 <b>وضعیت</b>\n"
            f"📂 <code>{escape_html(str(dir_display))}</code>\n"
            f"🧵 Session: {session_status}\n"
            f"🎚 Effort: {effort}\n"
            f"🤖 Model: {escape_html(model_label)}{cost_str}",
            parse_mode="HTML",
        )

    # --- Model picker (/model) ---

    def _gateway_sdk_manager(self, context: ContextTypes.DEFAULT_TYPE) -> Any:
        integration = context.bot_data.get("claude_integration")
        if integration is None:
            integration = self.deps.get("claude_integration")
        return getattr(integration, "sdk_manager", None)

    async def _refresh_gateway_env(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Re-read the desktop app's gateway credentials before listing models."""
        sdk_manager = self._gateway_sdk_manager(context)
        if sdk_manager is None or not hasattr(sdk_manager, "refresh_gateway_env"):
            return
        try:
            await asyncio.to_thread(sdk_manager.refresh_gateway_env)
        except Exception as exc:
            logger.debug("Gateway refresh failed", error=str(exc))

    async def _gateway_models(
        self, context: ContextTypes.DEFAULT_TYPE, *, force: bool = False
    ) -> Optional[List[Dict[str, Any]]]:
        """All models the active gateway offers, or None when unreachable."""
        from ..claude.desktop_gateway import list_gateway_models

        await self._refresh_gateway_env(context)
        try:
            return await asyncio.to_thread(
                list_gateway_models, None, None, force=force
            )
        except Exception as exc:
            logger.info("Could not list gateway models", error=str(exc))
            return None

    async def _apply_model_choice(
        self, context: ContextTypes.DEFAULT_TYPE, model: Optional[str]
    ) -> str:
        """Set + persist the model override; return the confirmation text."""
        from ..claude.model_override import save_model_override

        self.settings.claude_model = model or None
        sdk_manager = self._gateway_sdk_manager(context)
        sdk_config = getattr(sdk_manager, "config", None) if sdk_manager else None
        if sdk_config is not None and sdk_config is not self.settings:
            try:
                sdk_config.claude_model = model or None
            except Exception:
                pass
        try:
            await asyncio.to_thread(save_model_override, self.settings, model)
        except Exception as exc:
            logger.warning("Could not persist model override", error=str(exc))
        if model:
            return f"✅ مدل روی <code>{escape_html(model)}</code> تنظیم شد."
        env_default = os.environ.get("CLAUDE_MODEL")
        fallback = (
            f" (<code>{escape_html(env_default)}</code>)"
            if env_default
            else " (پیش‌فرض CLI)"
        )
        return f"↩️ مدل به پیش‌فرض برگشت{fallback}."

    async def _audit_model(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        args: List[str],
        success: bool,
    ) -> None:
        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=update.effective_user.id,
                command="model",
                args=args,
                success=success,
            )

    async def agentic_model(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """/model [<id> | default | list] — pick the model the gateway offers."""
        from ..claude.desktop_gateway import claude_models

        args = list(context.args or [])
        unreachable = (
            "❌ نتوانستم فهرست مدل‌های گیت‌وی را بگیرم. مطمئن شو اپ "
            "دسکتاپ Claude باز است (یا ANTHROPIC_BASE_URL / "
            "ANTHROPIC_API_KEY تنظیم شده‌اند)."
        )

        if args and len(args) == 1 and args[0].lower() == "list":
            models = await self._gateway_models(context, force=True)
            if not models:
                await update.message.reply_text(unreachable)
                return
            claude_ids = {m["id"] for m in claude_models(models)}
            claude_part = [m["id"] for m in models if m["id"] in claude_ids]
            other_part = [m["id"] for m in models if m["id"] not in claude_ids]
            text = (
                "🤖 <b>مدل‌های گیت‌وی</b>\n\nClaude:\n<code>"
                + "\n".join(escape_html(x) for x in claude_part)
                + "</code>"
            )
            if other_part:
                text += (
                    "\n\nسایر:\n<code>"
                    + "\n".join(escape_html(x) for x in other_part)
                    + "</code>"
                )
            text += "\n\nانتخاب: <code>/model &lt;id&gt;</code> یا دکمه‌های /model."
            await update.message.reply_text(text, parse_mode="HTML")
            return

        if args and len(args) == 1 and args[0].lower() in {"default", "reset", "off"}:
            text = await self._apply_model_choice(context, None)
            await update.message.reply_text(text, parse_mode="HTML")
            await self._audit_model(update, context, args, True)
            return

        if args:
            requested = " ".join(args).strip()
            models = await self._gateway_models(context)
            if models is not None:
                known = {m["id"] for m in models}
                if requested not in known:
                    await update.message.reply_text(
                        f"❌ مدل <code>{escape_html(requested)}</code> در فهرست گیت‌وی نیست.\n"
                        "/model را بزن تا از دکمه‌ها انتخاب کنی یا /model list را ببین.",
                        parse_mode="HTML",
                    )
                    await self._audit_model(update, context, args, False)
                    return
            text = await self._apply_model_choice(context, requested)
            await update.message.reply_text(text, parse_mode="HTML")
            await self._audit_model(update, context, args, True)
            return

        models = await self._gateway_models(context)
        if models is None:
            await update.message.reply_text(
                unreachable
                + "\nانتخاب مستقیم: <code>/model &lt;id&gt;</code> یا <code>/model default</code>.",
                parse_mode="HTML",
            )
            return

        current = self.settings.claude_model
        rows: List[List[InlineKeyboardButton]] = []
        for m in claude_models(models):
            mid = m["id"]
            mark = "✅ " if mid == current else ""
            paid = "💳 " if m.get("billing") == "purchased_credits" else ""
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{mark}{paid}{mid}", callback_data=f"model:{mid}"
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    ("✅ " if not current else "") + "پیش‌فرض",
                    callback_data="model:__default__",
                )
            ]
        )
        await update.message.reply_text(
            "🤖 <b>انتخاب مدل</b>\n"
            f"مدل فعلی: <code>{escape_html(current or 'پیش‌فرض')}</code>\n\n"
            "یکی از دکمه‌ها را بزن؛ 💳 یعنی فقط از اعتبار خریداری‌شده.",
            reply_markup=InlineKeyboardMarkup(rows),
            parse_mode="HTML",
        )

    async def _handle_model_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle model: callbacks — the user tapped a model button."""
        query = update.callback_query
        await _answer_query(query)
        choice = (query.data or "").split(":", 1)[-1]
        model = None if choice == "__default__" else choice
        text = await self._apply_model_choice(context, model)
        try:
            await query.edit_message_text(text, parse_mode="HTML")
        except Exception:
            try:
                await query.message.reply_text(text, parse_mode="HTML")
            except Exception:
                pass
        await self._audit_model(update, context, [choice], True)

    # --- Effort picker (/effort) ---

    def _apply_effort(
        self, context: ContextTypes.DEFAULT_TYPE, level: Optional[str]
    ) -> str:
        set_effort(context, level)  # type: ignore[arg-type]
        if level:
            return f"✅ میزان تلاش روی <code>{escape_html(level)}</code> تنظیم شد."
        return "↩️ میزان تلاش به پیش‌فرض برگشت."

    async def _audit_effort(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        args: List[str],
        success: bool,
    ) -> None:
        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=update.effective_user.id,
                command="effort",
                args=args,
                success=success,
            )

    async def agentic_effort(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """/effort [low|medium|high|xhigh|max|default] — buttons or direct set."""
        args = list(context.args or [])
        if args:
            requested = args[0].lower()
            valid = (*EFFORT_LEVELS, "default")
            if len(args) != 1 or requested not in valid:
                await update.message.reply_text(
                    "❌ مقدار نامعتبر.\n"
                    "یکی از low/medium/high/xhigh/max/default را بده "
                    "یا /effort را بدون آرگومان بزن.",
                    parse_mode="HTML",
                )
                return
            text = self._apply_effort(
                context, None if requested == "default" else requested
            )
            await update.message.reply_text(text, parse_mode="HTML")
            await self._audit_effort(update, context, args, True)
            return

        current = get_effort(context)
        rows: List[List[InlineKeyboardButton]] = []
        for lvl in EFFORT_LEVELS:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{'✅ ' if current == lvl else ''}{lvl}",
                        callback_data=f"effort:{lvl}",
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    ("✅ " if not current else "") + "پیش‌فرض",
                    callback_data="effort:default",
                )
            ]
        )
        await update.message.reply_text(
            "🎚 <b>میزان تلاش (Effort)</b>\n"
            f"فعلی: <code>{escape_html(current or 'پیش‌فرض')}</code>\n\n"
            "یکی را انتخاب کن:",
            reply_markup=InlineKeyboardMarkup(rows),
            parse_mode="HTML",
        )

    async def _handle_effort_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle effort: callbacks — the user tapped an effort button."""
        query = update.callback_query
        await _answer_query(query)
        choice = (query.data or "").split(":", 1)[-1].lower()
        text = "❌ مقدار نامعتبر."
        if choice in (*EFFORT_LEVELS, "default"):
            text = self._apply_effort(
                context, None if choice == "default" else choice
            )
        try:
            await query.edit_message_text(text, parse_mode="HTML")
        except Exception:
            pass
        await self._audit_effort(update, context, [choice], True)

    # --- Main menu (/menu, /help and the bottom keyboard) ---

    @staticmethod
    def _command_tail(update: Update, command: str) -> str:
        """Text typed after ``/command``; '' for a keyboard button or other text."""
        text = (update.message.text or "").strip() if update.message else ""
        if not text.startswith("/"):
            return ""
        parts = text.split(maxsplit=1)
        head = parts[0].lstrip("/").split("@", 1)[0].lower()
        if head != command.lower():
            return ""
        return parts[1].strip() if len(parts) > 1 else ""

    async def agentic_menu(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """/menu (and /help) — main keyboard plus a short guide."""
        current_model = self.settings.claude_model or "پیش‌فرض"
        await update.message.reply_text(
            "✨ <b>منوی اصلی</b>\n\n"
            "🗂 <b>سشن‌ها</b> — انتخاب و ادامهٔ سشن‌های Claude Code\n"
            "🆕 <b>سشن جدید</b> — شروع تازه\n"
            "📜 <b>تاریخچه</b> — پیام‌های قبلی همین سشن\n"
            "👁 <b>واچ</b> — پیام‌های زندهٔ سشن انتخاب‌شده\n"
            "🤖 <b>مدل</b> — انتخاب مدل از مدل‌های گیت‌وی\n"
            "🎚 <b>افورت</b> — میزان تلاش استدلال\n"
            "📊 <b>وضعیت</b> · 📂 <b>ریپو</b> · 🔄 <b>ری‌استارت</b>\n\n"
            f"🤖 مدل فعلی: <code>{escape_html(current_model)}</code>\n"
            "هر پیامی بنویسی مستقیم به Claude می‌رود.",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )

    async def _handle_menu_button(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Dispatch a main-menu keyboard button to the matching command."""
        label = (update.message.text or "").strip() if update.message else ""
        command = MENU_LABEL_TO_COMMAND.get(label)
        if not command:
            return
        dispatch = {
            "sessions": self.agentic_sessions,
            "new": self.agentic_new,
            "history": self.agentic_history,
            "watch": self.agentic_watch,
            "model": self.agentic_model,
            "effort": self.agentic_effort,
            "status": self.agentic_status,
            "repo": self.agentic_repo,
            "restart": restart_command,
            "menu": self.agentic_menu,
        }
        handler = dispatch.get(command)
        if handler is not None:
            await handler(update, context)
        # Groups are dispatched independently in PTB: without this stop the
        # same text would also reach the plain-text (group 10) Claude handler.
        raise ApplicationHandlerStop

    def _get_verbose_level(self, context: ContextTypes.DEFAULT_TYPE) -> int:
        """Return effective verbose level: per-user override or global default."""
        user_override = context.user_data.get("verbose_level")
        if user_override is not None:
            return int(user_override)
        return self.settings.verbose_level

    async def agentic_verbose(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Set output verbosity: /verbose [0|1|2]."""
        args = update.message.text.split()[1:] if update.message.text else []
        if not args:
            current = self._get_verbose_level(context)
            labels = {0: "quiet", 1: "normal", 2: "detailed"}
            await update.message.reply_text(
                f"Verbosity: <b>{current}</b> ({labels.get(current, '?')})\n\n"
                "Usage: <code>/verbose 0|1|2</code>\n"
                "  0 = quiet (final response only)\n"
                "  1 = normal (tools + reasoning)\n"
                "  2 = detailed (tools with inputs + reasoning)",
                parse_mode="HTML",
            )
            return

        try:
            level = int(args[0])
            if level not in (0, 1, 2):
                raise ValueError
        except ValueError:
            await update.message.reply_text(
                "Please use: /verbose 0, /verbose 1, or /verbose 2"
            )
            return

        context.user_data["verbose_level"] = level
        labels = {0: "quiet", 1: "normal", 2: "detailed"}
        await update.message.reply_text(
            f"Verbosity set to <b>{level}</b> ({labels[level]})",
            parse_mode="HTML",
        )

    def _format_verbose_progress(
        self,
        activity_log: List[Dict[str, Any]],
        verbose_level: int,
        start_time: float,
    ) -> str:
        """Build the progress message text based on activity so far."""
        if not activity_log:
            return "Working..."

        elapsed = time.time() - start_time
        lines: List[str] = [f"Working... ({elapsed:.0f}s)\n"]

        for entry in activity_log[-15:]:  # Show last 15 entries max
            kind = entry.get("kind", "tool")
            if kind == "text":
                # Claude's intermediate reasoning/commentary
                snippet = entry.get("detail", "")
                if verbose_level >= 2:
                    lines.append(f"\U0001f4ac {snippet}")
                else:
                    # Level 1: one short line
                    lines.append(f"\U0001f4ac {snippet[:80]}")
            else:
                # Tool call
                icon = _tool_icon(entry["name"])
                if verbose_level >= 2 and entry.get("detail"):
                    lines.append(f"{icon} {entry['name']}: {entry['detail']}")
                else:
                    lines.append(f"{icon} {entry['name']}")

        if len(activity_log) > 15:
            lines.insert(1, f"... ({len(activity_log) - 15} earlier entries)\n")

        return "\n".join(lines)

    @staticmethod
    def _summarize_tool_input(tool_name: str, tool_input: Dict[str, Any]) -> str:
        """Return a short summary of tool input for verbose level 2."""
        if not tool_input:
            return ""
        if tool_name in ("Read", "Write", "Edit", "MultiEdit"):
            path = tool_input.get("file_path") or tool_input.get("path", "")
            if path:
                # Show just the filename, not the full path
                return path.rsplit("/", 1)[-1]
        if tool_name in ("Glob", "Grep"):
            pattern = tool_input.get("pattern", "")
            if pattern:
                return pattern[:60]
        if tool_name == "Bash":
            cmd = tool_input.get("command", "")
            if cmd:
                return _redact_secrets(cmd[:100])[:80]
        if tool_name in ("WebFetch", "WebSearch"):
            return (tool_input.get("url", "") or tool_input.get("query", ""))[:60]
        if tool_name == "Task":
            desc = tool_input.get("description", "")
            if desc:
                return desc[:60]
        # Generic: show first key's value
        for v in tool_input.values():
            if isinstance(v, str) and v:
                return v[:60]
        return ""

    @staticmethod
    def _summarize_tool_input_for_approval(
        tool_name: str, tool_input: Dict[str, Any]
    ) -> str:
        """Return a detailed summary of tool input for an approval prompt.

        Unlike ``_summarize_tool_input`` (built for compact verbose-log
        lines), this needs to give a human enough detail to make an
        allow/deny security decision: the full file path rather than just
        the filename, and a long window for Bash commands rather than an
        80-character preview that hides everything after it.
        """
        if not tool_input:
            return ""
        if tool_name in ("Read", "Write", "Edit", "MultiEdit"):
            path = tool_input.get("file_path") or tool_input.get("path", "")
            if path:
                return path
        if tool_name in ("Glob", "Grep"):
            pattern = tool_input.get("pattern", "")
            if pattern:
                return pattern[:200]
        if tool_name == "Bash":
            cmd = tool_input.get("command", "")
            if cmd:
                redacted = _redact_secrets(cmd)
                if len(redacted) > 1000:
                    return redacted[:1000] + "…"
                return redacted
        if tool_name in ("WebFetch", "WebSearch"):
            return (tool_input.get("url", "") or tool_input.get("query", ""))[:200]
        if tool_name == "Task":
            desc = tool_input.get("description", "")
            if desc:
                return desc[:200]
        # Generic: show first key's value
        for v in tool_input.values():
            if isinstance(v, str) and v:
                return v[:200]
        return ""

    @staticmethod
    def _start_typing_heartbeat(
        chat: Any,
        interval: float = 2.0,
    ) -> "asyncio.Task[None]":
        """Start a background typing indicator task.

        Sends typing every *interval* seconds, independently of
        stream events. Cancel the returned task in a ``finally``
        block.
        """

        async def _heartbeat() -> None:
            try:
                while True:
                    await asyncio.sleep(interval)
                    try:
                        await chat.send_action("typing")
                    except Exception:
                        pass
            except asyncio.CancelledError:
                pass

        return asyncio.create_task(_heartbeat())

    def _make_stream_callback(
        self,
        verbose_level: int,
        progress_msg: Any,
        tool_log: List[Dict[str, Any]],
        start_time: float,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
        mcp_images: Optional[List[ImageAttachment]] = None,
        approved_directory: Optional[Path] = None,
        draft_streamer: Optional[DraftStreamer] = None,
        interrupt_event: Optional[asyncio.Event] = None,
    ) -> Optional[Callable[[StreamUpdate], Any]]:
        """Create a stream callback for verbose progress updates.

        When *mcp_images* is provided, the callback also intercepts
        ``send_image_to_user`` tool calls and collects validated
        :class:`ImageAttachment` objects for later Telegram delivery.

        When *draft_streamer* is provided, tool activity and assistant
        text are streamed to the user in real time via
        ``sendMessageDraft``.

        Returns None when verbose_level is 0 **and** no MCP image
        collection or draft streaming is requested.
        Typing indicators are handled by a separate heartbeat task.
        """
        need_mcp_intercept = mcp_images is not None and approved_directory is not None

        if verbose_level == 0 and not need_mcp_intercept and draft_streamer is None:
            return None

        last_edit_time = [0.0]  # mutable container for closure

        async def _on_stream(update_obj: StreamUpdate) -> None:
            # Stop all streaming activity after interrupt
            if interrupt_event is not None and interrupt_event.is_set():
                return

            # Intercept send_image_to_user MCP tool calls.
            # The SDK namespaces MCP tools as "mcp__<server>__<tool>",
            # so match both the bare name and the namespaced variant.
            if update_obj.tool_calls and need_mcp_intercept:
                for tc in update_obj.tool_calls:
                    tc_name = tc.get("name", "")
                    if tc_name == "send_image_to_user" or tc_name.endswith(
                        "__send_image_to_user"
                    ):
                        tc_input = tc.get("input", {})
                        file_path = tc_input.get("file_path", "")
                        caption = tc_input.get("caption", "")
                        img = validate_image_path(
                            file_path, approved_directory, caption
                        )
                        if img:
                            mcp_images.append(img)

            # Capture tool calls
            if update_obj.tool_calls:
                for tc in update_obj.tool_calls:
                    name = tc.get("name", "unknown")
                    detail = self._summarize_tool_input(name, tc.get("input", {}))
                    if verbose_level >= 1:
                        tool_log.append(
                            {"kind": "tool", "name": name, "detail": detail}
                        )
                    if draft_streamer:
                        icon = _tool_icon(name)
                        line = (
                            f"{icon} {name}: {detail}" if detail else f"{icon} {name}"
                        )
                        await draft_streamer.append_tool(line)

            # Capture assistant text (reasoning / commentary)
            if update_obj.type == "assistant" and update_obj.content:
                text = update_obj.content.strip()
                if text:
                    first_line = text.split("\n", 1)[0].strip()
                    if first_line:
                        if verbose_level >= 1:
                            tool_log.append(
                                {"kind": "text", "detail": first_line[:120]}
                            )
                        if draft_streamer:
                            await draft_streamer.append_tool(
                                f"\U0001f4ac {first_line[:120]}"
                            )

            # Stream text to user via draft (prefer token deltas;
            # skip full assistant messages to avoid double-appending)
            if draft_streamer and update_obj.content:
                if update_obj.type == "stream_delta":
                    await draft_streamer.append_text(update_obj.content)

            # Throttle progress message edits to avoid Telegram rate limits
            if not draft_streamer and verbose_level >= 1:
                now = time.time()
                if (now - last_edit_time[0]) >= 2.0 and tool_log:
                    last_edit_time[0] = now
                    new_text = self._format_verbose_progress(
                        tool_log, verbose_level, start_time
                    )
                    try:
                        await progress_msg.edit_text(
                            new_text, reply_markup=reply_markup
                        )
                    except Exception:
                        pass

        return _on_stream

    async def _send_images(
        self,
        update: Update,
        images: List[ImageAttachment],
        reply_to_message_id: Optional[int] = None,
        caption: Optional[str] = None,
        caption_parse_mode: Optional[str] = None,
    ) -> bool:
        """Send extracted images as a media group (album) or documents.

        If *caption* is provided and fits (≤1024 chars), it is attached to the
        photo / first album item so text + images appear as one message.

        Returns True if the caption was successfully embedded in the photo message.
        """
        photos: List[ImageAttachment] = []
        documents: List[ImageAttachment] = []
        for img in images:
            if should_send_as_photo(img.path):
                photos.append(img)
            else:
                documents.append(img)

        # Telegram caption limit
        use_caption = bool(
            caption and len(caption) <= 1024 and photos and not documents
        )
        caption_sent = False

        # Send raster photos as a single album (Telegram groups 2-10 items)
        if photos:
            try:
                if len(photos) == 1:
                    with open(photos[0].path, "rb") as f:
                        await update.message.reply_photo(
                            photo=f,
                            reply_to_message_id=reply_to_message_id,
                            caption=caption if use_caption else None,
                            parse_mode=caption_parse_mode if use_caption else None,
                        )
                    caption_sent = use_caption
                else:
                    media = []
                    file_handles = []
                    for idx, img in enumerate(photos[:10]):
                        fh = open(img.path, "rb")  # noqa: SIM115
                        file_handles.append(fh)
                        media.append(
                            InputMediaPhoto(
                                media=fh,
                                caption=caption if use_caption and idx == 0 else None,
                                parse_mode=(
                                    caption_parse_mode
                                    if use_caption and idx == 0
                                    else None
                                ),
                            )
                        )
                    try:
                        await update.message.chat.send_media_group(
                            media=media,
                            reply_to_message_id=reply_to_message_id,
                        )
                        caption_sent = use_caption
                    finally:
                        for fh in file_handles:
                            fh.close()
            except Exception as e:
                logger.warning("Failed to send photo album", error=str(e))

        # Send SVGs / large files as documents (one by one — can't mix in album)
        for img in documents:
            try:
                with open(img.path, "rb") as f:
                    await update.message.reply_document(
                        document=f,
                        filename=img.path.name,
                        reply_to_message_id=reply_to_message_id,
                    )
                await asyncio.sleep(0.5)
            except Exception as e:
                logger.warning(
                    "Failed to send document image",
                    path=str(img.path),
                    error=str(e),
                )

        return caption_sent

    async def agentic_text(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Direct Claude passthrough. Simple progress. No suggestions."""
        user_id = update.effective_user.id
        # Defense in depth: a tapped main-menu button is a plain text message
        # whose text equals the button label.  It must never reach Claude.
        raw_text = (update.message.text or "").strip() if update.message else ""
        if raw_text in MENU_LABEL_TO_COMMAND:
            logger.info("Ignored menu label in plain-text handler", label=raw_text)
            return
        # Include reply/quote context so Claude sees the fragment the user is
        # responding to, not just their new text.
        message_text = build_user_prompt(update.message)

        logger.info(
            "Agentic text message",
            user_id=user_id,
            message_length=len(message_text),
        )

        # Rate limit check
        rate_limiter = context.bot_data.get("rate_limiter")
        if rate_limiter:
            allowed, limit_message = await rate_limiter.check_rate_limit(user_id, 0.001)
            if not allowed:
                await update.message.reply_text(f"⏱️ {limit_message}")
                return

        chat = update.message.chat
        await chat.send_action("typing")

        verbose_level = self._get_verbose_level(context)

        # Create Stop button and interrupt event
        interrupt_event = asyncio.Event()
        stop_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Stop", callback_data=f"stop:{user_id}")]]
        )
        progress_msg = await update.message.reply_text(
            "Working...", reply_markup=stop_kb
        )

        # Register active request for stop callback
        active_request = ActiveRequest(
            user_id=user_id,
            interrupt_event=interrupt_event,
            progress_msg=progress_msg,
        )
        self._active_requests[user_id] = active_request

        claude_integration = context.bot_data.get("claude_integration")
        if not claude_integration:
            self._active_requests.pop(user_id, None)
            await progress_msg.edit_text(
                "Claude integration not available. Check configuration.",
                reply_markup=None,
            )
            return

        current_dir = context.user_data.get(
            "current_directory", self.settings.approved_directory
        )
        session_id = context.user_data.get("claude_session_id")

        # Check if /new was used — skip auto-resume for this first message.
        # Flag is only cleared after a successful run so retries keep the intent.
        force_new = bool(context.user_data.get("force_new_session"))

        # --- Verbose progress tracking via stream callback ---
        tool_log: List[Dict[str, Any]] = []
        start_time = time.time()
        mcp_images: List[ImageAttachment] = []

        # Stream drafts (private chats only)
        draft_streamer: Optional[DraftStreamer] = None
        if self.settings.enable_stream_drafts and chat.type == "private":
            draft_streamer = DraftStreamer(
                bot=context.bot,
                chat_id=chat.id,
                draft_id=generate_draft_id(),
                message_thread_id=update.message.message_thread_id,
                throttle_interval=self.settings.stream_draft_interval,
            )

        on_stream = self._make_stream_callback(
            verbose_level,
            progress_msg,
            tool_log,
            start_time,
            reply_markup=stop_kb,
            mcp_images=mcp_images,
            approved_directory=self.settings.approved_directory,
            draft_streamer=draft_streamer,
            interrupt_event=interrupt_event,
        )

        # Independent typing heartbeat — stays alive even with no stream events
        heartbeat = self._start_typing_heartbeat(chat)

        approval_cb = None
        if self.settings.interactive_tool_approval:
            approval_cb = self._make_tool_approval_callback(
                user_id=user_id,
                chat_id=chat.id,
                bot=context.bot,
                message_thread_id=update.message.message_thread_id,
            )

        success = True
        try:
            claude_response = await claude_integration.run_command(
                prompt=message_text,
                working_directory=current_dir,
                user_id=user_id,
                session_id=session_id,
                on_stream=on_stream,
                force_new=force_new,
                interrupt_event=interrupt_event,
                approval_callback=approval_cb,
                effort=get_effort(context),
            )

            # New session created successfully — clear the one-shot flag
            if force_new:
                context.user_data["force_new_session"] = False

            context.user_data["claude_session_id"] = claude_response.session_id
            await self._link_desktop_session(
                context, claude_response.session_id, current_dir, message_text
            )

            # Track directory changes
            _update_working_directory_from_claude_response(
                claude_response, context, self.settings, user_id
            )

            # Store interaction
            storage = context.bot_data.get("storage")
            if storage:
                try:
                    await storage.save_claude_interaction(
                        user_id=user_id,
                        session_id=claude_response.session_id,
                        prompt=message_text,
                        response=claude_response,
                        ip_address=None,
                    )
                except Exception as e:
                    logger.warning("Failed to log interaction", error=str(e))

            # Format response (no reply_markup — strip keyboards)
            from .utils.formatting import ResponseFormatter, with_stop_reason

            formatter = ResponseFormatter(self.settings)

            # with_stop_reason carries the interruption note, the reason the
            # run stopped, and any blocked tool calls (#230, #172).
            formatted_messages = formatter.format_claude_response(
                with_stop_reason(claude_response)
            )

        except Exception as e:
            success = False
            logger.error("Claude integration failed", error=str(e), user_id=user_id)
            from .utils.formatting import FormattedMessage

            formatted_messages = [
                FormattedMessage(_format_error_message(e), parse_mode="HTML")
            ]
        finally:
            heartbeat.cancel()
            self._active_requests.pop(user_id, None)
            if draft_streamer:
                try:
                    await draft_streamer.flush()
                except Exception:
                    logger.debug("Draft flush failed in finally block", user_id=user_id)

        try:
            await progress_msg.delete()
        except Exception:
            logger.debug("Failed to delete progress message, ignoring")

        # Use MCP-collected images (from send_image_to_user tool calls)
        images: List[ImageAttachment] = mcp_images

        # Try to combine text + images in one message when possible
        caption_sent = False
        if images and len(formatted_messages) == 1:
            msg = formatted_messages[0]
            if msg.text and len(msg.text) <= 1024:
                try:
                    caption_sent = await self._send_images(
                        update,
                        images,
                        reply_to_message_id=update.message.message_id,
                        caption=msg.text,
                        caption_parse_mode=msg.parse_mode,
                    )
                except Exception as img_err:
                    logger.warning("Image+caption send failed", error=str(img_err))

        # Send text messages (skip if caption was already embedded in photos)
        if not caption_sent:
            for i, message in enumerate(formatted_messages):
                if not message.text or not message.text.strip():
                    continue
                try:
                    await update.message.reply_text(
                        message.text,
                        parse_mode=message.parse_mode,
                        reply_markup=None,  # No keyboards in agentic mode
                        reply_to_message_id=(
                            update.message.message_id if i == 0 else None
                        ),
                    )
                    if i < len(formatted_messages) - 1:
                        await asyncio.sleep(0.5)
                except Exception as send_err:
                    logger.warning(
                        "Failed to send HTML response, retrying as plain text",
                        error=str(send_err),
                        message_index=i,
                    )
                    try:
                        await update.message.reply_text(
                            message.text,
                            reply_markup=None,
                            reply_to_message_id=(
                                update.message.message_id if i == 0 else None
                            ),
                        )
                    except Exception as plain_err:
                        await update.message.reply_text(
                            f"Failed to deliver response "
                            f"(Telegram error: {str(plain_err)[:150]}). "
                            f"Please try again.",
                            reply_to_message_id=(
                                update.message.message_id if i == 0 else None
                            ),
                        )

            # Send images separately if caption wasn't used
            if images:
                try:
                    await self._send_images(
                        update,
                        images,
                        reply_to_message_id=update.message.message_id,
                    )
                except Exception as img_err:
                    logger.warning("Image send failed", error=str(img_err))

        # Audit log
        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=user_id,
                command="text_message",
                args=[message_text[:100]],
                success=success,
            )

    async def agentic_document(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Process file upload -> Claude, minimal chrome."""
        user_id = update.effective_user.id
        document = update.message.document

        logger.info(
            "Agentic document upload",
            user_id=user_id,
            filename=document.file_name,
        )

        # Security validation
        security_validator = context.bot_data.get("security_validator")
        if security_validator:
            valid, error = security_validator.validate_filename(document.file_name)
            if not valid:
                await update.message.reply_text(f"File rejected: {error}")
                return

        # Size check
        max_size = 10 * 1024 * 1024
        if document.file_size > max_size:
            await update.message.reply_text(
                f"File too large ({document.file_size / 1024 / 1024:.1f}MB). Max: 10MB."
            )
            return

        chat = update.message.chat
        await chat.send_action("typing")
        progress_msg = await update.message.reply_text("Working...")

        # Try enhanced file handler, fall back to basic
        features = context.bot_data.get("features")
        file_handler = features.get_file_handler() if features else None
        prompt: Optional[str] = None

        if file_handler:
            try:
                processed_file = await file_handler.handle_document_upload(
                    document,
                    user_id,
                    update.message.caption or "Please review this file:",
                )
                prompt = processed_file.prompt
            except Exception:
                file_handler = None

        if not file_handler:
            file = await document.get_file()
            file_bytes = await file.download_as_bytearray()
            try:
                content = file_bytes.decode("utf-8")
                if len(content) > 50000:
                    content = content[:50000] + "\n... (truncated)"
                caption = update.message.caption or "Please review this file:"
                prompt = (
                    f"{caption}\n\n**File:** `{document.file_name}`\n\n"
                    f"```\n{content}\n```"
                )
            except UnicodeDecodeError:
                await progress_msg.edit_text(
                    "Unsupported file format. Must be text-based (UTF-8)."
                )
                return

        # Process with Claude
        claude_integration = context.bot_data.get("claude_integration")
        if not claude_integration:
            await progress_msg.edit_text(
                "Claude integration not available. Check configuration."
            )
            return

        current_dir = context.user_data.get(
            "current_directory", self.settings.approved_directory
        )
        session_id = context.user_data.get("claude_session_id")

        # Check if /new was used — skip auto-resume for this first message.
        # Flag is only cleared after a successful run so retries keep the intent.
        force_new = bool(context.user_data.get("force_new_session"))

        verbose_level = self._get_verbose_level(context)
        tool_log: List[Dict[str, Any]] = []
        mcp_images_doc: List[ImageAttachment] = []
        on_stream = self._make_stream_callback(
            verbose_level,
            progress_msg,
            tool_log,
            time.time(),
            mcp_images=mcp_images_doc,
            approved_directory=self.settings.approved_directory,
        )

        heartbeat = self._start_typing_heartbeat(chat)
        try:
            claude_response = await claude_integration.run_command(
                prompt=prompt,
                working_directory=current_dir,
                user_id=user_id,
                session_id=session_id,
                on_stream=on_stream,
                force_new=force_new,
                effort=get_effort(context),
            )

            if force_new:
                context.user_data["force_new_session"] = False

            context.user_data["claude_session_id"] = claude_response.session_id

            _update_working_directory_from_claude_response(
                claude_response, context, self.settings, user_id
            )

            from .utils.formatting import ResponseFormatter, with_stop_reason

            formatter = ResponseFormatter(self.settings)
            formatted_messages = formatter.format_claude_response(
                with_stop_reason(claude_response)
            )

            try:
                await progress_msg.delete()
            except Exception:
                logger.debug("Failed to delete progress message, ignoring")

            # Use MCP-collected images (from send_image_to_user tool calls)
            images: List[ImageAttachment] = mcp_images_doc

            caption_sent = False
            if images and len(formatted_messages) == 1:
                msg = formatted_messages[0]
                if msg.text and len(msg.text) <= 1024:
                    try:
                        caption_sent = await self._send_images(
                            update,
                            images,
                            reply_to_message_id=update.message.message_id,
                            caption=msg.text,
                            caption_parse_mode=msg.parse_mode,
                        )
                    except Exception as img_err:
                        logger.warning("Image+caption send failed", error=str(img_err))

            if not caption_sent:
                for i, message in enumerate(formatted_messages):
                    await update.message.reply_text(
                        message.text,
                        parse_mode=message.parse_mode,
                        reply_markup=None,
                        reply_to_message_id=(
                            update.message.message_id if i == 0 else None
                        ),
                    )
                    if i < len(formatted_messages) - 1:
                        await asyncio.sleep(0.5)

                if images:
                    try:
                        await self._send_images(
                            update,
                            images,
                            reply_to_message_id=update.message.message_id,
                        )
                    except Exception as img_err:
                        logger.warning("Image send failed", error=str(img_err))

        except Exception as e:
            await progress_msg.edit_text(_format_error_message(e), parse_mode="HTML")
            logger.error("Claude file processing failed", error=str(e), user_id=user_id)
        finally:
            heartbeat.cancel()

    async def agentic_photo(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Process photo -> Claude, minimal chrome."""
        user_id = update.effective_user.id

        features = context.bot_data.get("features")
        image_handler = features.get_image_handler() if features else None

        if not image_handler:
            await update.message.reply_text("Photo processing is not available.")
            return

        chat = update.message.chat
        await chat.send_action("typing")
        progress_msg = await update.message.reply_text("Working...")

        try:
            photo = update.message.photo[-1]
            processed_image = await image_handler.process_image(
                photo, update.message.caption
            )
            fmt = processed_image.metadata.get("format", "png")
            images = [
                {
                    "data": processed_image.base64_data,
                    "media_type": _MEDIA_TYPE_MAP.get(fmt, "image/png"),
                }
            ]

            await self._handle_agentic_media_message(
                update=update,
                context=context,
                prompt=processed_image.prompt,
                progress_msg=progress_msg,
                user_id=user_id,
                chat=chat,
                images=images,
            )

        except Exception as e:
            await progress_msg.edit_text(_format_error_message(e), parse_mode="HTML")
            logger.error(
                "Claude photo processing failed", error=str(e), user_id=user_id
            )

    async def agentic_voice(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Transcribe voice message -> Claude, minimal chrome."""
        user_id = update.effective_user.id

        features = context.bot_data.get("features")
        voice_handler = features.get_voice_handler() if features else None

        if not voice_handler:
            await update.message.reply_text(self._voice_unavailable_message())
            return

        chat = update.message.chat
        await chat.send_action("typing")
        progress_msg = await update.message.reply_text("Transcribing...")

        try:
            voice = update.message.voice
            processed_voice = await voice_handler.process_voice_message(
                voice, update.message.caption
            )

            await progress_msg.edit_text("Working...")
            await self._handle_agentic_media_message(
                update=update,
                context=context,
                prompt=processed_voice.prompt,
                progress_msg=progress_msg,
                user_id=user_id,
                chat=chat,
            )

        except Exception as e:
            await progress_msg.edit_text(_format_error_message(e), parse_mode="HTML")
            logger.error(
                "Claude voice processing failed", error=str(e), user_id=user_id
            )

    async def _handle_agentic_media_message(
        self,
        *,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        prompt: str,
        progress_msg: Any,
        user_id: int,
        chat: Any,
        images: Optional[List[Dict[str, str]]] = None,
    ) -> None:
        """Run a media-derived prompt through Claude and send responses."""
        claude_integration = context.bot_data.get("claude_integration")
        if not claude_integration:
            await progress_msg.edit_text(
                "Claude integration not available. Check configuration."
            )
            return

        current_dir = context.user_data.get(
            "current_directory", self.settings.approved_directory
        )
        session_id = context.user_data.get("claude_session_id")
        force_new = bool(context.user_data.get("force_new_session"))

        verbose_level = self._get_verbose_level(context)
        tool_log: List[Dict[str, Any]] = []
        mcp_images_media: List[ImageAttachment] = []
        on_stream = self._make_stream_callback(
            verbose_level,
            progress_msg,
            tool_log,
            time.time(),
            mcp_images=mcp_images_media,
            approved_directory=self.settings.approved_directory,
        )

        heartbeat = self._start_typing_heartbeat(chat)
        try:
            claude_response = await claude_integration.run_command(
                prompt=prompt,
                working_directory=current_dir,
                user_id=user_id,
                session_id=session_id,
                on_stream=on_stream,
                force_new=force_new,
                images=images,
                effort=get_effort(context),
            )
        finally:
            heartbeat.cancel()

        if force_new:
            context.user_data["force_new_session"] = False

        context.user_data["claude_session_id"] = claude_response.session_id

        _update_working_directory_from_claude_response(
            claude_response, context, self.settings, user_id
        )

        from .utils.formatting import ResponseFormatter, with_stop_reason

        formatter = ResponseFormatter(self.settings)
        formatted_messages = formatter.format_claude_response(
            with_stop_reason(claude_response)
        )

        try:
            await progress_msg.delete()
        except Exception:
            logger.debug("Failed to delete progress message, ignoring")

        # Use MCP-collected images (from send_image_to_user tool calls).
        images: List[ImageAttachment] = mcp_images_media

        caption_sent = False
        if images and len(formatted_messages) == 1:
            msg = formatted_messages[0]
            if msg.text and len(msg.text) <= 1024:
                try:
                    caption_sent = await self._send_images(
                        update,
                        images,
                        reply_to_message_id=update.message.message_id,
                        caption=msg.text,
                        caption_parse_mode=msg.parse_mode,
                    )
                except Exception as img_err:
                    logger.warning("Image+caption send failed", error=str(img_err))

        if not caption_sent:
            for i, message in enumerate(formatted_messages):
                if not message.text or not message.text.strip():
                    continue
                await update.message.reply_text(
                    message.text,
                    parse_mode=message.parse_mode,
                    reply_markup=None,
                    reply_to_message_id=(update.message.message_id if i == 0 else None),
                )
                if i < len(formatted_messages) - 1:
                    await asyncio.sleep(0.5)

            if images:
                try:
                    await self._send_images(
                        update,
                        images,
                        reply_to_message_id=update.message.message_id,
                    )
                except Exception as img_err:
                    logger.warning("Image send failed", error=str(img_err))

    async def _handle_unknown_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Forward unknown slash commands to Claude in agentic mode.

        Known commands are handled by their own CommandHandlers (group 0);
        this handler fires for *every* COMMAND message in group 10 but
        returns immediately when the command is registered, preventing
        double execution.
        """
        msg = update.effective_message
        if not msg or not msg.text:
            return
        cmd = msg.text.split()[0].lstrip("/").split("@")[0].lower()
        if cmd in self._known_commands:
            return  # let the registered CommandHandler take care of it
        # Forward unrecognised /commands to Claude as natural language
        await self.agentic_text(update, context)

    def _voice_unavailable_message(self) -> str:
        """Return provider-aware guidance when voice feature is unavailable."""
        if self.settings.voice_provider == "local":
            return (
                "Voice processing is not available. "
                "Ensure whisper.cpp is installed and the model file exists. "
                "Check WHISPER_CPP_BINARY_PATH and WHISPER_CPP_MODEL_PATH settings."
            )
        return (
            "Voice processing is not available. "
            f"Set {self.settings.voice_provider_api_key_env} "
            f"for {self.settings.voice_provider_display_name} and install "
            'voice extras with: pip install "claude-code-telegram[voice]"'
        )

    async def agentic_repo(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """List repos in workspace or switch to one.

        /repo          — list subdirectories with git indicators
        /repo <name>   — switch to that directory, resume session if available
        """
        args = self._command_tail(update, "repo").split()
        base = self.settings.approved_directory
        current_dir = context.user_data.get("current_directory", base)

        if args:
            # Switch to named repo
            target_name = args[0]
            target_path = base / target_name
            if not target_path.is_dir():
                await update.message.reply_text(
                    f"Directory not found: <code>{escape_html(target_name)}</code>",
                    parse_mode="HTML",
                )
                return

            context.user_data["current_directory"] = target_path

            # Try to find a resumable session
            claude_integration = context.bot_data.get("claude_integration")
            session_id = None
            if claude_integration:
                existing = await claude_integration._find_resumable_session(
                    update.effective_user.id, target_path
                )
                if existing:
                    session_id = existing.session_id
            context.user_data["claude_session_id"] = session_id

            is_git = (target_path / ".git").is_dir()
            git_badge = " (git)" if is_git else ""
            session_badge = " · session resumed" if session_id else ""

            await update.message.reply_text(
                f"Switched to <code>{escape_html(target_name)}/</code>"
                f"{git_badge}{session_badge}",
                parse_mode="HTML",
            )
            return

        # No args — list repos
        try:
            entries = sorted(
                [
                    d
                    for d in base.iterdir()
                    if d.is_dir() and not d.name.startswith(".")
                ],
                key=lambda d: d.name,
            )
        except OSError as e:
            await update.message.reply_text(f"Error reading workspace: {e}")
            return

        if not entries:
            await update.message.reply_text(
                f"No repos in <code>{escape_html(str(base))}</code>.\n"
                'Clone one by telling me, e.g. <i>"clone org/repo"</i>.',
                parse_mode="HTML",
            )
            return

        lines: List[str] = []
        keyboard_rows: List[list] = []  # type: ignore[type-arg]
        current_name = current_dir.name if current_dir != base else None

        for d in entries:
            is_git = (d / ".git").is_dir()
            icon = "\U0001f4e6" if is_git else "\U0001f4c1"
            marker = " \u25c0" if d.name == current_name else ""
            lines.append(f"{icon} <code>{escape_html(d.name)}/</code>{marker}")

        # Build inline keyboard (2 per row)
        for i in range(0, len(entries), 2):
            row = []
            for j in range(2):
                if i + j < len(entries):
                    name = entries[i + j].name
                    row.append(InlineKeyboardButton(name, callback_data=f"cd:{name}"))
            keyboard_rows.append(row)

        reply_markup = InlineKeyboardMarkup(keyboard_rows)

        await update.message.reply_text(
            "<b>Repos</b>\n\n" + "\n".join(lines),
            parse_mode="HTML",
            reply_markup=reply_markup,
        )

    # --- Attach to Claude Code desktop/CLI sessions ---

    def _attach_state_path(self) -> Optional[Path]:
        """JSON file where per-user session attachments survive restarts."""
        db_path = self.settings.database_path
        if not db_path:
            return None
        return db_path.parent / "attached_sessions.json"

    async def agentic_sessions(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """/sessions [query] — list Claude Code sessions on this machine to attach to."""
        from ..claude.external_sessions import (
            approved_dir_for,
            format_age,
            list_attachable_sessions,
            live_session_ids,
            live_sessions,
            session_title,
        )

        tail = self._command_tail(update, "sessions")
        query = tail or None

        sessions = await asyncio.to_thread(
            list_attachable_sessions, self.settings.approved_directory, query, 10
        )
        live_rows = await asyncio.to_thread(live_sessions)
        live = {d["sessionId"] for d in live_rows}

        # Live section: what is running right now (desktop app / CLI sessions).
        live_blocks: List[str] = []
        keyboard_rows: List[List[InlineKeyboardButton]] = []
        for d in live_rows[:5]:
            lsid = str(d.get("sessionId") or "")
            lcwd = await asyncio.to_thread(
                approved_dir_for, d.get("cwd"), self.settings.approved_directory
            )
            if not lsid or lcwd is None:
                continue
            status = str(d.get("status") or "?")
            icon = "⚡" if status == "busy" else "💤"
            lname = " ".join(str(d.get("name") or "").split()) or lsid[:8]
            live_blocks.append(
                f"{icon} <b>{escape_html(lname[:60])}</b>\n"
                f"    {escape_html(lcwd.name)} · {escape_html(status)} · "
                f"{format_age(d.get('updatedAt'))} · <code>{lsid[:8]}</code>"
            )
            keyboard_rows.append(
                [
                    InlineKeyboardButton(
                        f"👁 {icon} {lname[:30]}", callback_data=f"watch:{lsid}"
                    )
                ]
            )

        if not sessions:
            suffix = (
                f" matching <code>{escape_html(query)}</code>" if query else ""
            )
            text = (
                f"No Claude Code sessions found{suffix} under "
                f"<code>{escape_html(str(self.settings.approved_directory))}</code>."
            )
            if live_blocks:
                text = "🟢 <b>در حال اجرا</b>\n" + "\n".join(live_blocks) + "\n\n" + text
            await update.message.reply_text(
                text,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(keyboard_rows) if keyboard_rows else None,
            )
            return

        lines: List[str] = []
        for i, s in enumerate(sessions, 1):
            title = session_title(s)
            project = Path(s.cwd).name if s.cwd else "?"
            badges = (
                f" · {format_age(s.last_modified)} · <code>{s.session_id[:8]}</code>"
            )
            if s.session_id in live:
                badges += " · 🟢 live"
            lines.append(
                f"{i}. <b>{escape_html(title[:70])}</b>\n"
                f"    {escape_html(project)}{badges}"
            )
            keyboard_rows.append(
                [
                    InlineKeyboardButton(
                        f"{i}. {title[:36]}", callback_data=f"sess:{s.session_id}"
                    )
                ]
            )

        header = ""
        if live_blocks:
            header = (
                "🟢 <b>در حال اجرا</b> — دکمه‌اش را بزن تا زنده واچش کنی\n"
                + "\n".join(live_blocks)
                + "\n\n"
            )
        await update.message.reply_text(
            header
            + "🗂 <b>سشن‌های Claude Code</b>\n"
            "یکی را بزن تا از همین‌جا ادامه دهی · <code>/attach &lt;id&gt;</code>\n"
            "قدیمی‌ها: <code>/sessions &lt;کلمه&gt;</code>\n\n"
            + "\n".join(lines),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(keyboard_rows),
        )

    async def agentic_attach(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """/attach <session-id|prefix> — continue an existing Claude Code session."""
        text = update.message.text or ""
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await update.message.reply_text(
                "Usage: /attach <session-id or first 8 chars>"
            )
            return
        _, message = await self._attach_external_session(
            update.effective_user.id, parts[1].strip(), context
        )
        await update.message.reply_text(message, parse_mode="HTML")

    async def _handle_session_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle sess: callbacks — attach to the tapped Claude Code session."""
        query = update.callback_query
        await _answer_query(query)
        session_id = (query.data or "").split(":", 1)[-1]
        _, message = await self._attach_external_session(
            query.from_user.id, session_id, context
        )
        try:
            await query.edit_message_text(message, parse_mode="HTML")
        except Exception:
            await context.bot.send_message(
                chat_id=query.message.chat.id, text=message, parse_mode="HTML"
            )

    async def _attach_external_session(
        self, user_id: int, identifier: str, context: ContextTypes.DEFAULT_TYPE
    ) -> tuple[bool, str]:
        """Bind this chat to an existing Claude Code session (desktop or CLI)."""
        from ..claude.external_sessions import (
            find_session,
            live_session_ids,
            save_attach_state,
            session_title,
        )

        info = await asyncio.to_thread(find_session, identifier)
        if info is None:
            return False, f"❌ Session not found: <code>{escape_html(identifier)}</code>"

        if not info.cwd:
            return False, "❌ This session has no working directory recorded."
        try:
            cwd = Path(info.cwd).resolve()
            root = self.settings.approved_directory.resolve()
        except OSError as e:
            return False, f"❌ Invalid session directory: {escape_html(str(e))}"
        if not (cwd == root or cwd.is_relative_to(root)) or not cwd.is_dir():
            return False, (
                "❌ Session directory is outside the approved directory: "
                f"<code>{escape_html(str(cwd))}</code>"
            )

        context.user_data["current_directory"] = cwd
        context.user_data["claude_session_id"] = info.session_id
        context.user_data["force_new_session"] = False

        title = session_title(info)
        state_path = self._attach_state_path()
        if state_path is not None:
            await asyncio.to_thread(
                save_attach_state,
                state_path,
                user_id,
                {"session_id": info.session_id, "cwd": str(cwd), "title": title},
            )

        live = info.session_id in (await asyncio.to_thread(live_session_ids))
        warn = (
            "\n⚠️ This session is live in the desktop app right now — "
            "continuing it here may conflict with the open window."
            if live
            else ""
        )
        return True, (
            f"✅ Attached to <b>{escape_html(title[:80])}</b>\n"
            f"📂 <code>{escape_html(str(cwd))}</code>\n"
            f"🆔 <code>{info.session_id}</code>\n"
            "Your next messages continue this session. "
            "/history shows recent messages, /watch live-pushes replies, "
            "/new starts a fresh one."
            f"{warn}"
        )

    async def agentic_history(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """/history [N | <session-id|prefix> [N]] — replay a session's recent messages.

        Without an id it uses the current chat session (the attached Claude Code
        session, or the bot's own session for the current directory). The
        transcript is read straight from the JSONL on disk, so it also shows
        what the desktop app did in that session while nobody was at the PC.
        """
        from ..claude.external_sessions import (
            DEFAULT_HISTORY_COUNT,
            MAX_HISTORY_COUNT,
            approved_dir_for,
            find_session,
            read_session_history,
            session_title,
        )

        user_id = update.effective_user.id
        tokens = self._command_tail(update, "history").split()

        count = DEFAULT_HISTORY_COUNT
        identifier: Optional[str] = None
        for tok in tokens:
            if tok.isdigit() and len(tok) <= 3:
                count = max(1, min(MAX_HISTORY_COUNT, int(tok)))
            elif identifier is None:
                identifier = tok

        if identifier is None:
            sid, info = await self._resolve_current_session(user_id, context)
            if not sid:
                await update.message.reply_text(
                    "No active session to read.\n"
                    "Pick one with /sessions or /attach <id>, "
                    "or pass an id: /history <id>"
                )
                return
            if info is None:
                await update.message.reply_text(
                    f"Session {sid[:8]} has no transcript on disk yet. "
                    "Send a message first, or pick another with /sessions."
                )
                return
        else:
            info = await asyncio.to_thread(find_session, identifier)
            if info is None:
                await update.message.reply_text(
                    f"Session not found: {identifier}\n"
                    "Send /sessions to see recent sessions (or /sessions <word>)."
                )
                return

        cwd = await asyncio.to_thread(
            approved_dir_for, info.cwd, self.settings.approved_directory
        )
        if cwd is None:
            await update.message.reply_text(
                "This session's directory is outside the approved directory, "
                "so its history is not shown."
            )
            return

        result = await asyncio.to_thread(
            read_session_history, info.session_id, info.cwd, count
        )
        chunks: List[str] = result["chunks"]

        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=user_id,
                command="history",
                args=[identifier or info.session_id[:8], str(count)],
                success=bool(chunks),
            )

        if not chunks:
            await update.message.reply_text(
                f"No readable messages in session {info.session_id[:8]} yet."
            )
            return

        title = session_title(info)
        header = (
            f"🗂 {title[:80]}\n"
            f"{info.session_id[:8]} · last {result['shown']} of {result['total']} messages"
        )
        if result["omitted"]:
            header += f" ({result['omitted']} older hidden"
            if result["total"] <= MAX_HISTORY_COUNT:
                header += f" — /history {result['total']} for all"
            header += ")"
        if not identifier:
            header += " · current session"

        total_chunks = len(chunks)
        for i, chunk in enumerate(chunks, 1):
            body = f"{header}\n\n{chunk}" if i == 1 else chunk
            if total_chunks > 1:
                body = f"({i}/{total_chunks})\n{body}"
            await update.message.reply_text(body)

    async def _resolve_current_session(
        self, user_id: int, context: ContextTypes.DEFAULT_TYPE
    ) -> tuple[Optional[str], Any]:
        """Resolve the chat's current session for /history and /watch.

        Order: the chat's active session id, the persisted /sessions
        attachment, then the bot's resumable session for this directory.
        Returns ``(session_id, SDKSessionInfo | None)``; the info is None when
        the id is known but no transcript exists on disk yet.
        """
        from ..claude.external_sessions import find_session, load_attach_state

        sid: Optional[str] = context.user_data.get("claude_session_id")
        if not sid:
            state_path = self._attach_state_path()
            if state_path is not None:
                state = await asyncio.to_thread(load_attach_state, state_path)
                entry = state.get(str(user_id))
                if entry and entry.get("session_id"):
                    sid = entry["session_id"]
        if not sid:
            claude = context.bot_data.get("claude_integration")
            current_dir = context.user_data.get(
                "current_directory", self.settings.approved_directory
            )
            if claude is not None:
                try:
                    existing = await claude._find_resumable_session(
                        user_id, Path(current_dir)
                    )
                except Exception:
                    existing = None
                if existing is not None:
                    sid = existing.session_id
        if not sid:
            return None, None
        info = await asyncio.to_thread(find_session, sid)
        return sid, info

    async def agentic_watch(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """/watch [off | <session-id|prefix>] — live-follow a session's replies.

        While a watch is active, Claude's text replies in that session (written
        by the desktop app / CLI) are pushed here as they appear, plus a
        separate notice when a turn finishes and when the session closes.
        """
        from ..claude.external_sessions import (
            approved_dir_for,
            find_session,
            live_session_ids,
            session_title,
        )

        user_id = update.effective_user.id
        chat = update.effective_chat
        chat_id = chat.id if chat is not None else user_id
        tokens = self._command_tail(update, "watch").split()
        arg = tokens[0].strip() if tokens else ""

        watcher = context.bot_data.get("session_watcher")
        if arg.lower() in ("off", "stop", "false", "0"):
            if watcher is None:
                await update.message.reply_text("Live watch is not available right now.")
                return
            removed = watcher.remove_watch(user_id)
            audit_logger = context.bot_data.get("audit_logger")
            if audit_logger:
                await audit_logger.log_command(
                    user_id=user_id, command="watch", args=["off"], success=True
                )
            await update.message.reply_text(
                "⏹ واچ زنده خاموش شد." if removed else "واچ زنده‌ای فعال نبود."
            )
            return

        if watcher is None:
            await update.message.reply_text("Live watch is not available right now.")
            return

        if arg:
            info = await asyncio.to_thread(find_session, arg)
            if info is None:
                await update.message.reply_text(
                    f"Session not found: {arg}\n"
                    "Send /sessions to see recent sessions, or /watch to watch the current one."
                )
                return
            sid = info.session_id
            cwd_raw = info.cwd
            title = session_title(info)
        else:
            sid, info = await self._resolve_current_session(user_id, context)
            if not sid:
                await update.message.reply_text(
                    "No active session to watch.\n"
                    "Pick one with /sessions or /attach <id>, "
                    "or pass an id: /watch <id>"
                )
                return
            if info is not None:
                cwd_raw = info.cwd
                title = session_title(info)
            else:
                cwd_raw = str(
                    context.user_data.get(
                        "current_directory", self.settings.approved_directory
                    )
                )
                title = f"session {sid[:8]}"

        cwd = await asyncio.to_thread(
            approved_dir_for, cwd_raw, self.settings.approved_directory
        )
        if cwd is None:
            await update.message.reply_text(
                "This session's directory is outside the approved directory, "
                "so it cannot be watched."
            )
            return

        await asyncio.to_thread(
            watcher.add_watch, user_id, chat_id, sid, str(cwd), title
        )
        live = sid in (await asyncio.to_thread(live_session_ids))

        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=user_id, command="watch", args=[sid[:8]], success=True
            )

        state_line = (
            "🟢 الان live است — پاسخ‌ها همین‌طور که می‌آیند اینجا فرستاده می‌شوند."
            if live
            else "⚪ الان live نیست؛ به‌محض اجرا شدن، پاسخ‌های جدید فرستاده می‌شوند."
        )
        await update.message.reply_text(
            f"🔴 واچ زنده روشن شد — {escape_html(title[:80])}\n"
            f"🆔 <code>{sid[:8]}</code> · 📂 <code>{escape_html(str(cwd))}</code>\n"
            f"{state_line}\n"
            "فقط پاسخ‌های متنی Claude فرستاده می‌شود. پایان هر نوبت و بسته‌شدن سشن هم جدا خبر داده می‌شود.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⏹ توقف واچ", callback_data="watch:off")]]
            ),
        )

    async def _handle_watch_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle watch: callbacks — the stop button on a watch confirmation."""
        from ..claude.external_sessions import (
            approved_dir_for,
            find_session,
            live_session_ids,
            session_title,
        )

        query = update.callback_query
        await _answer_query(query)
        watcher = context.bot_data.get("session_watcher")
        choice = (query.data or "").split(":", 1)[-1].strip()
        if choice and choice != "off":
            # Live-list button: start watching this session's replies.
            if watcher is None:
                return
            info = await asyncio.to_thread(find_session, choice)
            if info is None:
                try:
                    await query.edit_message_text(
                        f"سشن پیدا نشد: <code>{escape_html(choice[:12])}</code>",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
                return
            cwd = await asyncio.to_thread(
                approved_dir_for, info.cwd, self.settings.approved_directory
            )
            if cwd is None:
                try:
                    await query.edit_message_text(
                        "این سشن بیرون از مسیر مجاز است و واچ نمی‌شود."
                    )
                except Exception:
                    pass
                return
            title = session_title(info)
            chat_id = query.message.chat.id if query.message else query.from_user.id
            await asyncio.to_thread(
                watcher.add_watch, query.from_user.id, chat_id, info.session_id, str(cwd), title
            )
            is_live = info.session_id in (await asyncio.to_thread(live_session_ids))
            audit_logger = context.bot_data.get("audit_logger")
            if audit_logger:
                await audit_logger.log_command(
                    user_id=query.from_user.id,
                    command="watch",
                    args=[info.session_id[:8]],
                    success=True,
                )
            state_line = (
                "🟢 الان live است — پاسخ‌ها همین‌طور که می‌آیند اینجا فرستاده می‌شوند."
                if is_live
                else "⚪ الان live نیست؛ به‌محض اجرا شدن، پاسخ‌های جدید فرستاده می‌شوند."
            )
            text = (
                f"🔴 واچ زنده روشن شد — {escape_html(title[:80])}\n"
                f"🆔 <code>{info.session_id[:8]}</code> · 📂 <code>{escape_html(str(cwd))}</code>\n"
                f"{state_line}"
            )
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("⏹ توقف واچ", callback_data="watch:off")]]
            )
            try:
                await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
            except Exception:
                await query.message.reply_text(text, parse_mode="HTML", reply_markup=markup)
            return

        removed = False
        if watcher is not None:
            try:
                removed = bool(watcher.remove_watch(query.from_user.id))
            except Exception:
                removed = False
        text = "⏹ واچ زنده خاموش شد." if removed else "واچ زنده‌ای فعال نبود."
        try:
            await query.edit_message_text(text)
        except Exception:
            pass

    async def _handle_stop_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle stop: callbacks — interrupt a running Claude request."""
        query = update.callback_query
        target_user_id = int(query.data.split(":", 1)[1])

        # Only the requesting user can stop their own request
        if query.from_user.id != target_user_id:
            await _answer_query(query, 
                "Only the requesting user can stop this.", show_alert=True
            )
            return

        active = self._active_requests.get(target_user_id)
        if not active:
            await _answer_query(query, "Already completed.", show_alert=False)
            return
        if active.interrupted:
            await _answer_query(query, "Already stopping...", show_alert=False)
            return

        active.interrupt_event.set()
        active.interrupted = True
        await _answer_query(query, "Stopping...", show_alert=False)

        try:
            await active.progress_msg.edit_text("Stopping...", reply_markup=None)
        except Exception:
            pass

    def _make_tool_approval_callback(
        self,
        user_id: int,
        chat_id: int,
        bot: Any,
        message_thread_id: Optional[int],
    ) -> Callable[[str, Dict[str, Any]], Awaitable[bool]]:
        """Build an approval_callback closure for a single Claude run.

        Sends a Telegram Allow/Deny prompt for a tool call and blocks (with a
        timeout) until the user responds via the ``tapv:`` callback handler.
        Fails closed (denies) on timeout.
        """

        async def request_approval(tool_name: str, tool_input: Dict[str, Any]) -> bool:
            request_id = uuid.uuid4().hex[:12]
            summary = self._summarize_tool_input_for_approval(tool_name, tool_input)
            text = f"⚠️ Claude wants to run <b>{escape_html(tool_name)}</b>"
            if summary:
                text += f"\n<code>{escape_html(summary)}</code>"
            text += "\n\nAllow this action?"

            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "✅ Allow", callback_data=f"tapv:allow:{request_id}"
                        ),
                        InlineKeyboardButton(
                            "❌ Deny", callback_data=f"tapv:deny:{request_id}"
                        ),
                    ]
                ]
            )

            # Register the pending approval *before* sending the prompt, so a
            # click that races the send (fast tapper, slow network) always
            # finds an entry instead of hitting "Already handled." and
            # stalling the future until timeout.
            future: "asyncio.Future[bool]" = asyncio.get_running_loop().create_future()
            self._pending_tool_approvals[request_id] = PendingToolApproval(
                user_id=user_id, future=future
            )

            try:
                msg = await bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=keyboard,
                    message_thread_id=message_thread_id,
                )
            except Exception:
                self._pending_tool_approvals.pop(request_id, None)
                raise

            try:
                return await asyncio.wait_for(
                    future,
                    timeout=self.settings.interactive_tool_approval_timeout_seconds,
                )
            except asyncio.TimeoutError:
                timeout_allow = (
                    self.settings.interactive_tool_approval_timeout_action == "allow"
                )
                try:
                    suffix = (
                        "\n\n⏱ Timed out — auto-allowed"
                        if timeout_allow
                        else "\n\n⏱ Timed out — denied"
                    )
                    await msg.edit_text(
                        text + suffix,
                        parse_mode="HTML",
                        reply_markup=None,
                    )
                except Exception:
                    pass
                return timeout_allow
            finally:
                self._pending_tool_approvals.pop(request_id, None)

        return request_approval

    async def _handle_tool_approval_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle tapv: callbacks — resolve a pending tool-approval prompt."""
        query = update.callback_query
        _, action, request_id = query.data.split(":", 2)

        pending = self._pending_tool_approvals.get(request_id)
        if pending is None:
            await _answer_query(query, "Already handled.", show_alert=False)
            return

        if query.from_user.id != pending.user_id:
            await _answer_query(query, "Only the requesting user can respond.", show_alert=True)
            return

        if pending.future.done():
            await _answer_query(query, "Already handled.", show_alert=False)
            return

        approved = action == "allow"
        pending.future.set_result(approved)
        await _answer_query(query, "Allowed" if approved else "Denied", show_alert=False)

        try:
            status = "✅ Allowed" if approved else "❌ Denied"
            await query.edit_message_text(status, reply_markup=None)
        except Exception:
            pass

    async def _agentic_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle cd: callbacks — switch directory and resume session if available."""
        query = update.callback_query
        await _answer_query(query)

        data = query.data
        _, project_name = data.split(":", 1)

        base = self.settings.approved_directory
        new_path = base / project_name

        if not new_path.is_dir():
            await query.edit_message_text(
                f"Directory not found: <code>{escape_html(project_name)}</code>",
                parse_mode="HTML",
            )
            return

        context.user_data["current_directory"] = new_path

        # Look for a resumable session instead of always clearing
        claude_integration = context.bot_data.get("claude_integration")
        session_id = None
        if claude_integration:
            existing = await claude_integration._find_resumable_session(
                query.from_user.id, new_path
            )
            if existing:
                session_id = existing.session_id
        context.user_data["claude_session_id"] = session_id

        is_git = (new_path / ".git").is_dir()
        git_badge = " (git)" if is_git else ""
        session_badge = " · session resumed" if session_id else ""

        await query.edit_message_text(
            f"Switched to <code>{escape_html(project_name)}/</code>"
            f"{git_badge}{session_badge}",
            parse_mode="HTML",
        )

        # Audit log
        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=query.from_user.id,
                command="cd",
                args=[project_name],
                success=True,
            )
