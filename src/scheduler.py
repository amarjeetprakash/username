from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger

from src.db import Assignment, AssignmentStore

logger = logging.getLogger(__name__)


class ExpiryScheduler:
    """Schedules assignment expiry & warning reminders, recovering pending timers on startup."""

    def __init__(
        self,
        store: AssignmentStore,
        on_expire: Callable[[int], Awaitable[None]],
        on_remind: Callable[[int], Awaitable[None]] | None = None,
        reminder_minutes_before: int = 15,
    ) -> None:
        self.store = store
        self.on_expire = on_expire
        self.on_remind = on_remind
        self.reminder_minutes_before = reminder_minutes_before
        self.scheduler = AsyncIOScheduler(timezone=timezone.utc)

    def start(self) -> None:
        if not self.scheduler.running:
            self.scheduler.start()

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    @staticmethod
    def _expire_job_id(assignment_id: int) -> str:
        return f"expire:{assignment_id}"

    @staticmethod
    def _remind_job_id(assignment_id: int) -> str:
        return f"remind:{assignment_id}"

    def cancel_jobs(self, assignment_id: int) -> None:
        for job_id in (self._expire_job_id(assignment_id), self._remind_job_id(assignment_id)):
            if self.scheduler.get_job(job_id) is not None:
                self.scheduler.remove_job(job_id)

    def schedule_assignment(self, assignment: Assignment) -> None:
        if assignment.status != "active" or not assignment.expires_at:
            return

        self.cancel_jobs(assignment.id)
        now = datetime.now(timezone.utc)
        expires_dt = datetime.fromisoformat(assignment.expires_at)
        if expires_dt.tzinfo is None:
            expires_dt = expires_dt.replace(tzinfo=timezone.utc)

        run_at = expires_dt if expires_dt > now else now + timedelta(seconds=1)
        self.scheduler.add_job(
            self.on_expire,
            trigger=DateTrigger(run_date=run_at),
            args=[assignment.id],
            id=self._expire_job_id(assignment.id),
            replace_existing=True,
            misfire_grace_time=3600,
        )

        if self.on_remind and self.reminder_minutes_before > 0:
            remind_dt = expires_dt - timedelta(minutes=self.reminder_minutes_before)
            if remind_dt > now + timedelta(seconds=5):
                self.scheduler.add_job(
                    self.on_remind,
                    trigger=DateTrigger(run_date=remind_dt),
                    args=[assignment.id],
                    id=self._remind_job_id(assignment.id),
                    replace_existing=True,
                    misfire_grace_time=300,
                )

    async def restore_active_jobs(self) -> int:
        """Re-schedule active timers from SQLite and immediately expire overdue ones."""
        active = self.store.get_active_assignments()
        now = datetime.now(timezone.utc)
        restored = 0
        for item in active:
            expires_dt = item.expires_dt
            if expires_dt is None:
                continue
            if expires_dt.tzinfo is None:
                expires_dt = expires_dt.replace(tzinfo=timezone.utc)
            if expires_dt <= now:
                logger.info("Assignment #%s expired during downtime; reclaiming now.", item.id)
                await self.on_expire(item.id)
            else:
                self.schedule_assignment(item)
                restored += 1
        return restored
