from __future__ import annotations

import logging
from datetime import datetime, timezone
from functools import wraps
from typing import Callable, Awaitable, Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from src.config import Settings
from src.db import Assignment
from src.duration import (
    ValidationError,
    format_duration,
    normalize_nft_username,
    normalize_target_identifier,
    parse_duration_seconds,
)
from src.service import AssignmentError, AssignmentService
from src.telethon_client import UserResolutionError

logger = logging.getLogger(__name__)

ASK_TARGET, ASK_USERNAME, ASK_TIMELINE = range(3)

FORMAT_GUIDE = (
    "Assignment Format:\n"
    "  /assign <user_number> <@username> <timeline>\n\n"
    "Examples:\n"
    "  /assign +1234567890 @coolname 7d\n"
    "  /assign +919876543210 coolname 2h30m\n"
    "  /assign 987654321 @coolname 30m\n"
    "  /assign @alice @coolname 2026-12-01 18:00\n"
    "  /assign +1234567890 @coolname 1d channel:-1001234567890\n\n"
    "Timeline Units:\n"
    "  s = seconds, m = minutes, h = hours, d = days, w = weeks\n"
    "  Combine units like 1d12h, or pass YYYY-MM-DD HH:MM\n\n"
    "Other Owner Commands:\n"
    "  /new - Interactive step-by-step wizard\n"
    "  /list - View pending & active assignments\n"
    "  /reclaim <id_or_@username> - Remove & reassign to owner now\n"
    "  /extend <id_or_@username> <timeline> - Extend active timer\n"
    "  /cancel <id_or_@username> - Cancel pending request\n"
    "  /status <id_or_@username> - Detailed status\n"
    "  /fragment_check - Check Fragment cookie session\n"
    "  /format - Show this guide"
)


def owner_only(
    func: Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[Any]],
) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[Any]]:
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Any:
        settings: Settings = context.bot_data["settings"]
        user = update.effective_user
        if user is None or user.id != settings.owner_id:
            if update.effective_message:
                await update.effective_message.reply_text(
                    "Access denied. This command is restricted to the bot owner."
                )
            elif update.callback_query:
                await update.callback_query.answer("Owner only.", show_alert=True)
            return ConversationHandler.END
        return await func(update, context)

    return wrapper


def _parse_assign_args(args: list[str]) -> tuple[str, str, str, int | None]:
    if len(args) < 3:
        raise AssignmentError(
            "Invalid format.\nUse: /assign <user_number> <@username> <timeline>\n"
            "Example: /assign +1234567890 @coolname 7d"
        )
    raw_target = args[0]
    raw_username = args[1]
    remaining = list(args[2:])
    channel_id: int | None = None

    if remaining and remaining[-1].lower().startswith("channel:"):
        chan_raw = remaining.pop().split(":", 1)[1].strip()
        if not chan_raw.lstrip("-").isdigit():
            raise AssignmentError("Invalid channel ID. Expected channel:-1001234567890")
        channel_id = int(chan_raw)

    if not remaining:
        raise AssignmentError("Missing timeline. Example: 7d, 2h30m, 45s")

    raw_timeline = " ".join(remaining)
    return raw_target, raw_username, raw_timeline, channel_id


def _format_assignment_line(item: Assignment, service: AssignmentService) -> str:
    target = item.target_phone or (
        f"@{item.target_tg_username}" if item.target_tg_username else str(item.target_user_id)
    )
    if item.status == "active" and item.expires_dt:
        remaining = int((item.expires_dt - datetime.now(timezone.utc)).total_seconds())
        rem_str = format_duration(remaining) if remaining > 0 else "expiring..."
        return (
            f"#{item.id} @{item.nft_username} -> {target}\n"
            f"   Status: ACTIVE | Remaining: {rem_str} | Ends: {service.format_local_dt(item.expires_at)}"
        )
    return (
        f"#{item.id} @{item.nft_username} -> {target}\n"
        f"   Status: {item.status.upper()} | Duration: {format_duration(item.duration_seconds)}"
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    assert update.effective_message is not None
    assert update.effective_user is not None
    service: AssignmentService = context.bot_data["service"]
    settings: Settings = context.bot_data["settings"]

    # Deep-link payload from Telethon DM: /start req_<token>
    if context.args and context.args[0].startswith("req_"):
        token = context.args[0][4:].strip()
        assignment = service.store.get_by_token(token)
        if assignment is None:
            await update.effective_message.reply_text("This username assignment request was not found.")
            return
        if assignment.target_user_id and assignment.target_user_id != update.effective_user.id:
            await update.effective_message.reply_text(
                "This assignment link was sent to a different Telegram account."
            )
            return
        if assignment.status != "pending_user":
            await update.effective_message.reply_text(
                f"Request #{assignment.id} for @{assignment.nft_username} is currently '{assignment.status}'."
            )
            return

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Accept Assignment", callback_data=f"accept:{token}"),
                    InlineKeyboardButton("Decline", callback_data=f"decline:{token}"),
                ]
            ]
        )
        await update.effective_message.reply_text(
            f"NFT Username Assignment Request (#{assignment.id})\n\n"
            f"Username: @{assignment.nft_username}\n"
            f"Timeline: {format_duration(assignment.duration_seconds)}\n"
            f"Auto-Reclaim: When the timeline ends, @{assignment.nft_username} will be "
            f"automatically removed and reassigned to the owner.\n\n"
            f"Choose an option below:",
            reply_markup=keyboard,
        )
        return

    if update.effective_user.id == settings.owner_id:
        await update.effective_message.reply_text(
            f"NFT Username Auto-Assign Bot Ready\n"
            f"Owner ID: {settings.owner_id} | Mode: {settings.assignment_mode}\n\n"
            f"{FORMAT_GUIDE}"
        )
    else:
        await update.effective_message.reply_text(
            "Hello! If the owner sent you a username assignment request, open the link they sent you to Accept or Decline."
        )


@owner_only
async def format_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    assert update.effective_message is not None
    await update.effective_message.reply_text(FORMAT_GUIDE)


@owner_only
async def assign_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    assert update.effective_message is not None
    service: AssignmentService = context.bot_data["service"]

    try:
        raw_target, raw_username, raw_timeline, channel_id = _parse_assign_args(
            context.args or []
        )
        result = await service.create_and_send_request(
            raw_target=raw_target,
            raw_username=raw_username,
            raw_timeline=raw_timeline,
            channel_id=channel_id,
        )
    except (AssignmentError, UserResolutionError) as exc:
        await update.effective_message.reply_text(f"Error: {exc}")
        return
    except Exception as exc:
        logger.exception("Unexpected error in /assign")
        await update.effective_message.reply_text(f"Unexpected error: {exc}")
        return

    item = result.assignment
    u = result.resolved_user
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Cancel Request", callback_data=f"cancel:{item.id}")]]
    )
    await update.effective_message.reply_text(
        f"Request #{item.id} Sent!\n\n"
        f"Target: {u.display_name} (ID: {u.user_id}"
        f"{f', {u.phone}' if u.phone else ''}"
        f"{f', @{u.username}' if u.username else ''})\n"
        f"Username: @{item.nft_username}\n"
        f"Timeline: {result.duration_label}\n"
        f"Status: Waiting for user to Accept via bot link.\n"
        f"When accepted, timer starts automatically and auto-reclaims to Owner ID {item.owner_id}.",
        reply_markup=keyboard,
    )


@owner_only
async def new_wizard_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    assert update.effective_message is not None
    context.user_data.pop("wizard", None)
    await update.effective_message.reply_text(
        "Step 1/3: Enter the user's phone number (e.g. +1234567890), Telegram ID, or @username.\n"
        "Send /cancel_wizard anytime to abort."
    )
    return ASK_TARGET


@owner_only
async def new_wizard_target(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    assert update.effective_message is not None
    text = (update.effective_message.text or "").strip()
    try:
        normalize_target_identifier(text)
    except ValidationError as exc:
        await update.effective_message.reply_text(f"{exc}\nTry again:")
        return ASK_TARGET

    context.user_data["wizard"] = {"target": text}
    await update.effective_message.reply_text(
        "Step 2/3: Enter the collectible @username to assign (e.g. @coolname):"
    )
    return ASK_USERNAME


@owner_only
async def new_wizard_username(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    assert update.effective_message is not None
    text = (update.effective_message.text or "").strip()
    try:
        clean = normalize_nft_username(text)
    except ValidationError as exc:
        await update.effective_message.reply_text(f"{exc}\nTry again:")
        return ASK_USERNAME

    context.user_data.setdefault("wizard", {})["username"] = clean
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("30m", callback_data="wiz_time:30m"),
                InlineKeyboardButton("2h", callback_data="wiz_time:2h"),
                InlineKeyboardButton("24h", callback_data="wiz_time:24h"),
                InlineKeyboardButton("7d", callback_data="wiz_time:7d"),
            ]
        ]
    )
    await update.effective_message.reply_text(
        f"Step 3/3: Enter timeline for @{clean} (e.g. 30m, 2h30m, 7d, 2026-12-01 18:00) "
        f"or pick a preset:",
        reply_markup=keyboard,
    )
    return ASK_TIMELINE


async def _finish_wizard(
    update: Update, context: ContextTypes.DEFAULT_TYPE, raw_timeline: str
) -> int:
    service: AssignmentService = context.bot_data["service"]
    wizard = context.user_data.get("wizard", {})
    target = wizard.get("target", "")
    username = wizard.get("username", "")

    reply_target = update.effective_message
    assert reply_target is not None

    try:
        parse_duration_seconds(raw_timeline, tz=service.settings.tz)
    except ValidationError as exc:
        await reply_target.reply_text(f"{exc}\nEnter a valid timeline:")
        return ASK_TIMELINE

    try:
        result = await service.create_and_send_request(
            raw_target=target,
            raw_username=username,
            raw_timeline=raw_timeline,
        )
    except (AssignmentError, UserResolutionError) as exc:
        await reply_target.reply_text(f"Error: {exc}")
        context.user_data.pop("wizard", None)
        return ConversationHandler.END

    item = result.assignment
    await reply_target.reply_text(
        f"Request #{item.id} sent to {result.resolved_user.display_name} "
        f"for @{item.nft_username} ({result.duration_label})."
    )
    context.user_data.pop("wizard", None)
    return ConversationHandler.END


@owner_only
async def new_wizard_timeline_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    assert update.effective_message is not None
    return await _finish_wizard(update, context, (update.effective_message.text or "").strip())


@owner_only
async def new_wizard_timeline_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    assert query is not None
    await query.answer()
    _, duration_str = (query.data or "").split(":", 1)
    return await _finish_wizard(update, context, duration_str)


@owner_only
async def cancel_wizard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("wizard", None)
    if update.effective_message:
        await update.effective_message.reply_text("Wizard cancelled.")
    return ConversationHandler.END


@owner_only
async def list_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    assert update.effective_message is not None
    service: AssignmentService = context.bot_data["service"]
    items = service.store.list_assignments(statuses=("pending_user", "active"), limit=20)
    if not items:
        await update.effective_message.reply_text("No pending or active assignments.")
        return

    lines = [_format_assignment_line(item, service) for item in items]
    buttons = []
    for item in items[:8]:
        if item.status == "active":
            buttons.append(
                [
                    InlineKeyboardButton(
                        f"Reclaim #{item.id} (@{item.nft_username})",
                        callback_data=f"reclaim:{item.id}",
                    )
                ]
            )
        elif item.status == "pending_user":
            buttons.append(
                [
                    InlineKeyboardButton(
                        f"Cancel #{item.id} (@{item.nft_username})",
                        callback_data=f"cancel:{item.id}",
                    )
                ]
            )
    await update.effective_message.reply_text(
        "Open Assignments:\n\n" + "\n\n".join(lines),
        reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
    )


@owner_only
async def reclaim_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    assert update.effective_message is not None
    service: AssignmentService = context.bot_data["service"]
    if not context.args:
        await update.effective_message.reply_text("Usage: /reclaim <assignment_id_or_@username>")
        return
    try:
        assignment = service.resolve_assignment_arg(context.args[0])
        res = await service.reclaim_assignment(assignment.id, reason="manual_owner_reclaim")
    except AssignmentError as exc:
        await update.effective_message.reply_text(f"Error: {exc}")
        return
    await update.effective_message.reply_text(
        f"Reclaimed #{res.assignment.id} (@{res.assignment.nft_username}) -> Owner ID {res.assignment.owner_id}\n"
        f"{res.lifecycle.summary}"
    )


@owner_only
async def extend_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    assert update.effective_message is not None
    service: AssignmentService = context.bot_data["service"]
    if len(context.args or []) < 2:
        await update.effective_message.reply_text(
            "Usage: /extend <assignment_id_or_@username> <duration>\nExample: /extend 1 24h"
        )
        return
    try:
        updated = await service.extend_assignment(context.args[0], " ".join(context.args[1:]))
    except AssignmentError as exc:
        await update.effective_message.reply_text(f"Error: {exc}")
        return
    await update.effective_message.reply_text(
        f"Extended #{updated.id} (@{updated.nft_username}).\n"
        f"New auto-reclaim time: {service.format_local_dt(updated.expires_at)}"
    )


@owner_only
async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    assert update.effective_message is not None
    service: AssignmentService = context.bot_data["service"]
    if not context.args:
        await update.effective_message.reply_text("Usage: /cancel <assignment_id_or_@username>")
        return
    try:
        assignment = service.resolve_assignment_arg(context.args[0])
        updated = await service.cancel_assignment(assignment.id)
    except AssignmentError as exc:
        await update.effective_message.reply_text(f"Error: {exc}")
        return
    await update.effective_message.reply_text(
        f"Assignment #{updated.id} (@{updated.nft_username}) status: {updated.status}."
    )


@owner_only
async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    assert update.effective_message is not None
    service: AssignmentService = context.bot_data["service"]
    if not context.args:
        await update.effective_message.reply_text("Usage: /status <assignment_id_or_@username>")
        return
    try:
        item = service.resolve_assignment_arg(context.args[0])
    except AssignmentError as exc:
        await update.effective_message.reply_text(f"Error: {exc}")
        return
    await update.effective_message.reply_text(
        f"{_format_assignment_line(item, service)}\n"
        f"   Owner ID: {item.owner_id}\n"
        f"   Target ID: {item.target_user_id}\n"
        f"   Notes: {item.notes or 'None'}"
    )


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    assert query is not None
    assert update.effective_user is not None
    data = query.data or ""
    service: AssignmentService = context.bot_data["service"]
    settings: Settings = context.bot_data["settings"]

    if data.startswith("accept:"):
        token = data.split(":", 1)[1]
        await query.answer()
        try:
            res = await service.accept_request(token, update.effective_user.id)
        except AssignmentError as exc:
            await query.edit_message_text(f"Cannot accept: {exc}")
            return
        await query.edit_message_text(
            f"Accepted! @{res.assignment.nft_username} is assigned to you.\n"
            f"Timeline: {format_duration(res.assignment.duration_seconds)}\n"
            f"Auto-removal & owner reclaim at: {service.format_local_dt(res.assignment.expires_at)}"
        )
        return

    if data.startswith("decline:"):
        token = data.split(":", 1)[1]
        await query.answer()
        try:
            updated = await service.decline_request(token, update.effective_user.id)
        except AssignmentError as exc:
            await query.edit_message_text(f"Cannot decline: {exc}")
            return
        await query.edit_message_text(
            f"You declined the assignment request for @{updated.nft_username}."
        )
        return

    # Owner-only inline actions
    if update.effective_user.id != settings.owner_id:
        await query.answer("Owner only.", show_alert=True)
        return

    await query.answer()
    if data.startswith("reclaim:"):
        assignment_id = int(data.split(":", 1)[1])
        try:
            res = await service.reclaim_assignment(assignment_id, reason="manual_button_reclaim")
        except AssignmentError as exc:
            await query.edit_message_text(f"Error: {exc}")
            return
        await query.edit_message_text(
            f"Reclaimed #{res.assignment.id} (@{res.assignment.nft_username}) -> Owner ID {res.assignment.owner_id}\n"
            f"{res.lifecycle.summary}"
        )
        return

    if data.startswith("cancel:"):
        assignment_id = int(data.split(":", 1)[1])
        try:
            updated = await service.cancel_assignment(assignment_id)
        except AssignmentError as exc:
            await query.edit_message_text(f"Error: {exc}")
            return
        await query.edit_message_text(
            f"Assignment #{updated.id} (@{updated.nft_username}) is now {updated.status}."
        )


@owner_only
async def fragment_check_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    assert update.effective_message is not None
    service: AssignmentService = context.bot_data["service"]
    ok, msg = await service.adapter.fragment_web.check_session()
    status_label = "OK" if ok else "NOT READY"
    await update.effective_message.reply_text(f"Fragment Session [{status_label}]:\n{msg}")


def build_application(settings: Settings, service: AssignmentService) -> Application:
    app = Application.builder().token(settings.bot_token).build()
    app.bot_data["settings"] = settings
    app.bot_data["service"] = service

    wizard = ConversationHandler(
        entry_points=[CommandHandler("new", new_wizard_start)],
        states={
            ASK_TARGET: [MessageHandler(filters.TEXT & ~filters.COMMAND, new_wizard_target)],
            ASK_USERNAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, new_wizard_username)],
            ASK_TIMELINE: [
                CallbackQueryHandler(new_wizard_timeline_button, pattern=r"^wiz_time:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, new_wizard_timeline_text),
            ],
        },
        fallbacks=[CommandHandler("cancel_wizard", cancel_wizard)],
    )

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler(["format", "help"], format_command))
    app.add_handler(CommandHandler("assign", assign_command))
    app.add_handler(wizard)
    app.add_handler(CommandHandler("list", list_command))
    app.add_handler(CommandHandler("reclaim", reclaim_command))
    app.add_handler(CommandHandler("extend", extend_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("fragment_check", fragment_check_command))
    app.add_handler(CallbackQueryHandler(callback_router))
    return app
