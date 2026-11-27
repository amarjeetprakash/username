from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Awaitable

from src.config import Settings
from src.db import Assignment, AssignmentStore
from src.duration import (
    ValidationError,
    format_duration,
    normalize_nft_username,
    normalize_target_identifier,
    parse_duration_seconds,
)
from src.fragment_adapter import LifecycleResult, UsernameLifecycleAdapter
from src.scheduler import ExpiryScheduler
from src.telethon_client import ResolvedUser, TelethonService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RequestCreatedResult:
    assignment: Assignment
    resolved_user: ResolvedUser
    duration_label: str


@dataclass(frozen=True)
class AcceptResult:
    assignment: Assignment
    lifecycle: LifecycleResult


@dataclass(frozen=True)
class ReclaimResult:
    assignment: Assignment
    lifecycle: LifecycleResult


class AssignmentError(RuntimeError):
    """Domain-level error shown cleanly to the user or owner."""


class AssignmentService:
    """Orchestrates username assignment requests, acceptances, reminders, and auto-reclaim."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: AssignmentStore,
        telethon: TelethonService,
        adapter: UsernameLifecycleAdapter,
        bot_username_getter: Callable[[], str],
        notify_telegram_user: Callable[[int, str, str | None], Awaitable[bool]] | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.telethon = telethon
        self.adapter = adapter
        self.bot_username_getter = bot_username_getter
        self.notify_telegram_user = notify_telegram_user
        self.scheduler = ExpiryScheduler(
            store=store,
            on_expire=self.handle_scheduled_expiry,
            on_remind=self.handle_reminder,
            reminder_minutes_before=settings.reminder_minutes_before,
        )

    def format_local_dt(self, iso_dt: str | None) -> str:
        if not iso_dt:
            return "N/A"
        dt = datetime.fromisoformat(iso_dt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone(self.settings.tz)
        return local_dt.strftime("%Y-%m-%d %H:%M:%S %Z")

    async def _notify_user(self, user_id: int, text: str, button_url: str | None = None) -> None:
        sent = False
        if self.notify_telegram_user is not None:
            sent = await self.notify_telegram_user(user_id, text, button_url)
        if not sent:
            full_text = f"{text}\n{button_url}" if button_url else text
            await self.telethon.send_dm(user_id, full_text)

    async def create_and_send_request(
        self,
        *,
        raw_target: str,
        raw_username: str,
        raw_timeline: str,
        channel_id: int | None = None,
    ) -> RequestCreatedResult:
        try:
            kind, normalized_target = normalize_target_identifier(raw_target)
            nft_username = normalize_nft_username(raw_username)
            duration_seconds = parse_duration_seconds(raw_timeline, tz=self.settings.tz)
        except ValidationError as exc:
            raise AssignmentError(str(exc)) from exc

        existing = self.store.get_open_for_username(nft_username)
        if existing is not None:
            raise AssignmentError(
                f"@{nft_username} already has an open assignment (#{existing.id}, status: {existing.status}). "
                f"Use /reclaim {existing.id} or /cancel {existing.id} first."
            )

        resolved = await self.telethon.resolve_target(kind, normalized_target)
        duration_label = format_duration(duration_seconds)

        assignment = self.store.create_assignment(
            owner_id=self.settings.owner_id,
            target_input=raw_target.strip(),
            target_kind=kind,
            target_phone=resolved.phone,
            target_user_id=resolved.user_id,
            target_tg_username=resolved.username,
            target_display_name=resolved.display_name,
            nft_username=nft_username,
            duration_seconds=duration_seconds,
            mode=self.settings.assignment_mode,
            channel_id=channel_id,
        )

        bot_username = self.bot_username_getter()
        await self.telethon.send_request_dm(
            user_id=resolved.user_id,
            nft_username=nft_username,
            duration_label=duration_label,
            bot_username=bot_username,
            token=assignment.token,
        )

        return RequestCreatedResult(
            assignment=assignment,
            resolved_user=resolved,
            duration_label=duration_label,
        )

    async def accept_request(self, token: str, acting_user_id: int) -> AcceptResult:
        assignment = self.store.get_by_token(token)
        if assignment is None:
            raise AssignmentError("Assignment request not found or already removed.")
        if assignment.status != "pending_user":
            raise AssignmentError(
                f"This request is no longer pending (current status: {assignment.status})."
            )
        if assignment.target_user_id is not None and assignment.target_user_id != acting_user_id:
            raise AssignmentError("This assignment request was issued for a different user.")

        updated = self.store.mark_active(assignment.id, user_id=acting_user_id)
        assert updated is not None

        lifecycle = await self.adapter.assign_username(updated, self.telethon)
        self.store.update_notes(updated.id, lifecycle.summary)
        self.scheduler.schedule_assignment(updated)

        owner_msg = (
            f"Request #{updated.id} ACCEPTED\n"
            f"Username: @{updated.nft_username}\n"
            f"User: {updated.target_display_name or acting_user_id} (ID: {acting_user_id})\n"
            f"Duration: {format_duration(updated.duration_seconds)}\n"
            f"Auto-reclaim at: {self.format_local_dt(updated.expires_at)}\n"
            f"Status: {lifecycle.summary}"
        )
        await self._notify_user(
            self.settings.owner_id,
            owner_msg,
            None if lifecycle.automated else lifecycle.fragment_url,
        )

        return AcceptResult(assignment=updated, lifecycle=lifecycle)

    async def decline_request(self, token: str, acting_user_id: int) -> Assignment:
        assignment = self.store.get_by_token(token)
        if assignment is None:
            raise AssignmentError("Assignment request not found.")
        if assignment.status != "pending_user":
            raise AssignmentError(f"Request is already {assignment.status}.")
        if assignment.target_user_id is not None and assignment.target_user_id != acting_user_id:
            raise AssignmentError("This assignment request belongs to a different user.")

        updated = self.store.update_status(
            assignment.id, "declined", notes="Declined by target user"
        )
        assert updated is not None
        await self._notify_user(
            self.settings.owner_id,
            f"Request #{updated.id} for @{updated.nft_username} was DECLINED by "
            f"{updated.target_display_name or acting_user_id}.",
        )
        return updated

    async def cancel_assignment(self, assignment_id: int) -> Assignment:
        assignment = self.store.get_by_id(assignment_id)
        if assignment is None:
            raise AssignmentError(f"Assignment #{assignment_id} not found.")
        if assignment.status not in {"pending_user", "active"}:
            raise AssignmentError(f"Assignment #{assignment_id} is already {assignment.status}.")

        if assignment.status == "active":
            result = await self.reclaim_assignment(assignment.id, reason="cancelled_by_owner")
            return result.assignment

        self.scheduler.cancel_jobs(assignment.id)
        updated = self.store.update_status(
            assignment.id, "cancelled", notes="Cancelled by owner before acceptance"
        )
        assert updated is not None
        if updated.target_user_id:
            await self._notify_user(
                updated.target_user_id,
                f"The pending request (#{updated.id}) for @{updated.nft_username} was cancelled by the owner.",
            )
        return updated

    async def extend_assignment(self, identifier: str, raw_duration: str) -> Assignment:
        assignment = self.resolve_assignment_arg(identifier)
        if assignment.status != "active":
            raise AssignmentError(
                f"Only active assignments can be extended (status is {assignment.status})."
            )
        try:
            extra_seconds = parse_duration_seconds(raw_duration, tz=self.settings.tz)
        except ValidationError as exc:
            raise AssignmentError(str(exc)) from exc

        updated = self.store.extend_expiry(assignment.id, extra_seconds)
        assert updated is not None
        self.scheduler.schedule_assignment(updated)

        if updated.target_user_id:
            await self._notify_user(
                updated.target_user_id,
                f"Your assignment for @{updated.nft_username} (#{updated.id}) was extended by "
                f"{format_duration(extra_seconds)}.\n"
                f"New auto-reclaim time: {self.format_local_dt(updated.expires_at)}",
            )
        return updated

    def resolve_assignment_arg(self, identifier: str) -> Assignment:
        cleaned = identifier.strip().lstrip("#")
        if cleaned.isdigit():
            found = self.store.get_by_id(int(cleaned))
            if found:
                return found
        username = cleaned.lstrip("@").lower()
        found = self.store.get_open_for_username(username)
        if found:
            return found
        raise AssignmentError(f"No open assignment found for '{identifier}'.")

    async def reclaim_assignment(
        self, assignment_id: int, *, reason: str = "expired"
    ) -> ReclaimResult:
        assignment = self.store.get_by_id(assignment_id)
        if assignment is None:
            raise AssignmentError(f"Assignment #{assignment_id} not found.")
        if assignment.status in {"expired_reclaimed", "cancelled", "declined"}:
            raise AssignmentError(
                f"Assignment #{assignment_id} is already closed ({assignment.status})."
            )

        self.scheduler.cancel_jobs(assignment.id)
        lifecycle = await self.adapter.reclaim_username(assignment, self.telethon)
        new_status = "expired_reclaimed" if lifecycle.ok else "reclaim_failed"
        updated = self.store.update_status(
            assignment.id,
            new_status,
            reclaimed=True,
            notes=f"[{reason}] {lifecycle.summary}",
        )
        assert updated is not None

        if updated.target_user_id:
            await self._notify_user(
                updated.target_user_id,
                f"Timeline ended for @{updated.nft_username} (#{updated.id}).\n"
                f"The username has been removed and reassigned back to the owner.",
            )

        owner_msg = (
            f"Auto-Reclaim Executed (#{updated.id})\n"
            f"Reason: {reason}\n"
            f"Username: @{updated.nft_username}\n"
            f"Removed from: {updated.target_display_name or updated.target_user_id}\n"
            f"Reassigned to Owner ID: {updated.owner_id}\n"
            f"Result: {lifecycle.summary}"
        )
        await self._notify_user(
            updated.owner_id,
            owner_msg,
            None if lifecycle.automated else lifecycle.fragment_url,
        )

        return ReclaimResult(assignment=updated, lifecycle=lifecycle)

    async def handle_scheduled_expiry(self, assignment_id: int) -> None:
        assignment = self.store.get_by_id(assignment_id)
        if assignment is None or assignment.status != "active":
            return
        try:
            await self.reclaim_assignment(assignment_id, reason="timeline_expired")
        except Exception:
            logger.exception("Scheduled expiry failed for assignment #%s", assignment_id)

    async def handle_reminder(self, assignment_id: int) -> None:
        assignment = self.store.get_by_id(assignment_id)
        if assignment is None or assignment.status != "active":
            return
        msg = (
            f"Reminder: @{assignment.nft_username} (#{assignment.id}) expires at "
            f"{self.format_local_dt(assignment.expires_at)} and will auto-reclaim to owner."
        )
        if assignment.target_user_id:
            await self._notify_user(assignment.target_user_id, msg)
        await self._notify_user(assignment.owner_id, msg)
