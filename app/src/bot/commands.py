"""Commands registered in both agentic and classic mode.

``/restart``, ``/sync_threads`` and ``/effort`` are not classic-mode features: the agentic
orchestrator registers them too.  They live here, outside
``src/bot/handlers/``, so that agentic mode does not import from the classic
handlers package.
"""

import os
import signal
from pathlib import Path
from typing import cast

import structlog
from claude_agent_sdk import EffortLevel
from telegram import Update
from telegram.ext import ContextTypes

from ..config.settings import Settings
from ..projects import PrivateTopicsUnavailableError, load_project_registry
from ..security.audit import AuditLogger
from .utils.effort import EFFORT_LEVELS, get_effort, set_effort
from .utils.html_format import escape_html

logger = structlog.get_logger()


def _is_private_chat(update: Update) -> bool:
    """Return True when update is from a private chat."""
    chat = update.effective_chat
    return bool(chat and getattr(chat, "type", "") == "private")


async def sync_threads(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Synchronize project topics in the configured forum chat."""
    settings: Settings = context.bot_data["settings"]
    audit_logger: AuditLogger = context.bot_data.get("audit_logger")
    user_id = update.effective_user.id

    if not settings.enable_project_threads:
        await update.message.reply_text(
            "ℹ️ <b>Project thread mode is disabled.</b>", parse_mode="HTML"
        )
        return

    manager = context.bot_data.get("project_threads_manager")
    if not manager:
        await update.message.reply_text(
            "❌ <b>Project thread manager not initialized.</b>", parse_mode="HTML"
        )
        return

    status_msg = await update.message.reply_text(
        "🔄 <b>Syncing project topics...</b>", parse_mode="HTML"
    )

    if settings.project_threads_mode == "private":
        if not _is_private_chat(update):
            await status_msg.edit_text(
                "❌ <b>Private Thread Mode</b>\n\n"
                "Run <code>/sync_threads</code> in your private chat with the bot.",
                parse_mode="HTML",
            )
            return
        target_chat_id = update.effective_chat.id
    else:
        if settings.project_threads_chat_id is None:
            await status_msg.edit_text(
                "❌ <b>Group Thread Mode Misconfigured</b>\n\n"
                "Set <code>PROJECT_THREADS_CHAT_ID</code> first.",
                parse_mode="HTML",
            )
            return
        if (
            not update.effective_chat
            or update.effective_chat.id != settings.project_threads_chat_id
        ):
            await status_msg.edit_text(
                "❌ <b>Group Thread Mode</b>\n\n"
                "Run <code>/sync_threads</code> in the configured project threads group.",
                parse_mode="HTML",
            )
            return
        target_chat_id = settings.project_threads_chat_id

    try:
        if not settings.projects_config_path:
            await status_msg.edit_text(
                "❌ <b>Project thread mode is misconfigured</b>\n\n"
                "Set <code>PROJECTS_CONFIG_PATH</code> to a valid YAML file.",
                parse_mode="HTML",
            )
            if audit_logger:
                await audit_logger.log_command(user_id, "sync_threads", [], False)
            return

        registry = load_project_registry(
            config_path=settings.projects_config_path,
            approved_directory=settings.approved_directory,
        )
        manager.registry = registry
        context.bot_data["project_registry"] = registry

        result = await manager.sync_topics(context.bot, chat_id=target_chat_id)
        await status_msg.edit_text(
            "✅ <b>Project topic sync complete</b>\n\n"
            f"• Created: <b>{result.created}</b>\n"
            f"• Reused: <b>{result.reused}</b>\n"
            f"• Renamed: <b>{result.renamed}</b>\n"
            f"• Reopened: <b>{result.reopened}</b>\n"
            f"• Closed: <b>{result.closed}</b>\n"
            f"• Deactivated: <b>{result.deactivated}</b>\n"
            f"• Failed: <b>{result.failed}</b>",
            parse_mode="HTML",
        )
        if audit_logger:
            await audit_logger.log_command(user_id, "sync_threads", [], True)
    except PrivateTopicsUnavailableError:
        await status_msg.edit_text(
            manager.private_topics_unavailable_message(),
            parse_mode="HTML",
        )
        if audit_logger:
            await audit_logger.log_command(user_id, "sync_threads", [], False)
    except Exception as e:
        await status_msg.edit_text(
            f"❌ <b>Project topic sync failed</b>\n\n{escape_html(str(e))}",
            parse_mode="HTML",
        )
        if audit_logger:
            await audit_logger.log_command(user_id, "sync_threads", [], False)


def _relaunch_self_windows() -> None:
    """Windows: spawn a fresh bot process before this one exits.

    ``os.kill(pid, SIGTERM)`` on Windows is a hard TerminateProcess and there
    is no systemd/supervisor around a plain ``start-bot.ps1`` process, so
    without this ``/restart`` would leave the bot dead. The replacement
    inherits the environment (NO_PROXY, HTTPS_PROXY, ...), appends to the
    same logs as ``start-bot.ps1 -Background`` and rewrites ``logs/bot.pid``
    so ``stop-bot.ps1`` keeps working.
    """
    import subprocess
    import sys

    app_dir = Path(__file__).resolve().parents[2]
    log_dir = app_dir / "logs"
    stdout = stderr = None
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        stdout = open(log_dir / "bot.out.log", "ab")  # noqa: SIM115
        stderr = open(log_dir / "bot.err.log", "ab")  # noqa: SIM115
    except OSError:
        # Fall back to inheriting this process's handles: under
        # start-bot.ps1 -Background they already point at the same log files.
        stdout = stderr = None

    creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "src.main"],
        cwd=str(app_dir),
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        creationflags=creationflags,
        close_fds=True,
    )
    try:
        (log_dir / "bot.pid").write_text(f"{proc.pid}\n", encoding="ascii")
    except OSError:
        pass
    logger.info("Spawned replacement bot process", pid=proc.pid)


async def restart_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /restart command - gracefully restart the bot process.

    Sends a confirmation message then triggers SIGTERM so systemd
    (or any process manager with restart-on-exit) brings the bot back up.
    On Windows (no service manager) a replacement process is spawned first.

    Auth: protected by the auth middleware (group -2) which raises
    ``ApplicationHandlerStop`` for unauthenticated users before any
    handler in group 10 runs.  No per-handler check is needed.
    """
    audit_logger: AuditLogger = context.bot_data.get("audit_logger")
    user_id = update.effective_user.id

    await update.message.reply_text(
        "🔄 <b>Restarting bot…</b>\n\nBack shortly.",
        parse_mode="HTML",
    )

    if audit_logger:
        await audit_logger.log_command(user_id, "restart", [], True)

    logger.info("Restart requested via /restart command", user_id=user_id)

    # Windows has no systemd Restart=always behind start-bot.ps1: spawn the
    # replacement ourselves, then exit through the same os.kill() path.
    if os.name == "nt":
        try:
            _relaunch_self_windows()
        except Exception as e:  # pragma: no cover - never kill without a successor
            logger.error("Could not spawn replacement process", error=str(e))
            await update.message.reply_text(
                f"❌ Restart failed: {escape_html(str(e))}", parse_mode="HTML"
            )
            return

    # SIGTERM triggers the existing graceful-shutdown handler in main.py;
    # systemd Restart=always will bring the process back up.
    os.kill(os.getpid(), signal.SIGTERM)


async def effort_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show or set the SDK effort override for the current conversation."""
    args = list(context.args or [])
    current = get_effort(context)

    if not args:
        value = current or "SDK default"
        await update.message.reply_text(
            f"⚙️ <b>Claude Effort</b>: <code>{value}</code>\n\n"
            "Usage: <code>/effort low|medium|high|xhigh|max|default</code>",
            parse_mode="HTML",
        )
        return

    requested = args[0].lower()
    valid_values = (*EFFORT_LEVELS, "default")
    if len(args) != 1 or requested not in valid_values:
        await update.message.reply_text(
            "❌ <b>Invalid effort level</b>\n\n"
            "Usage: <code>/effort low|medium|high|xhigh|max|default</code>",
            parse_mode="HTML",
        )
        return

    if requested == "default":
        set_effort(context, None)
        display = "SDK default"
    else:
        set_effort(context, cast(EffortLevel, requested))
        display = requested

    await update.message.reply_text(
        f"✅ Claude effort set to <code>{display}</code> for this conversation.",
        parse_mode="HTML",
    )

    audit_logger: AuditLogger = context.bot_data.get("audit_logger")
    if audit_logger:
        await audit_logger.log_command(
            user_id=update.effective_user.id,
            command="effort",
            args=args,
            success=True,
        )
