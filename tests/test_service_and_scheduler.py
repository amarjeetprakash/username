from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.bot import _parse_assign_args
from src.config import Settings
from src.db import AssignmentStore
from src.fragment_adapter import UsernameLifecycleAdapter
from src.service import AssignmentError, AssignmentService
from src.telethon_client import ResolvedUser


class FakeTelethon:
    def __init__(self) -> None:
        self.sent_requests: list[dict] = []
        self.dms: list[tuple[int, str]] = []
        self.owner_toggles: list[tuple[str, bool]] = []
        self.channel_toggles: list[tuple[int, str, bool]] = []

    async def resolve_target(self, kind: str, value: str) -> ResolvedUser:
        return ResolvedUser(
            user_id=555000111,
            phone="+15551234567" if kind == "phone" else None,
            username="targetuser",
            display_name="Target User",
        )

    async def send_request_dm(
        self,
        *,
        user_id: int,
        nft_username: str,
        duration_label: str,
        bot_username: str,
        token: str,
    ) -> None:
        self.sent_requests.append(
            {
                "user_id": user_id,
                "nft_username": nft_username,
                "duration_label": duration_label,
                "bot_username": bot_username,
                "token": token,
            }
        )

    async def send_dm(self, user_id: int, message: str) -> bool:
        self.dms.append((user_id, message))
        return True

    async def activate_owner_username(self, username: str, active: bool) -> tuple[bool, str]:
        self.owner_toggles.append((username, active))
        return True, f"Toggled @{username} -> {active}"

    async def toggle_channel_username(
        self, channel_id: int, username: str, active: bool
    ) -> tuple[bool, str]:
        self.channel_toggles.append((channel_id, username, active))
        return True, f"Channel {channel_id} @{username} -> {active}"

    async def set_channel_username(self, channel_id: int, username: str) -> tuple[bool, str]:
        return True, f"Channel {channel_id} set to @{username}"


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        bot_token="123:test",
        owner_id=999000111,
        api_id=12345,
        api_hash="hash",
        owner_phone="+19990001111",
        telethon_session="",
        session_path=tmp_path / "owner_session",
        db_path=tmp_path / "bot.db",
        timezone="UTC",
        assignment_mode="hybrid",
        fragment_cookie="",
        fragment_hash="",
        auto_start_on_accept=True,
        reminder_minutes_before=0,
    )


@pytest.mark.asyncio
async def test_assign_accept_and_auto_reclaim(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = AssignmentStore(settings.db_path)
    telethon = FakeTelethon()
    adapter = UsernameLifecycleAdapter(settings)
    notifications: list[tuple[int, str, str | None]] = []

    async def fake_notify(uid: int, text: str, url: str | None = None) -> bool:
        notifications.append((uid, text, url))
        return True

    service = AssignmentService(
        settings=settings,
        store=store,
        telethon=telethon,  # type: ignore[arg-type]
        adapter=adapter,
        bot_username_getter=lambda: "my_nft_bot",
        notify_telegram_user=fake_notify,
    )
    service.scheduler.start()
    try:
        created = await service.create_and_send_request(
            raw_target="+15551234567",
            raw_username="@CoolNFT",
            raw_timeline="15s",
        )
        assert created.assignment.status == "pending_user"
        assert created.assignment.nft_username == "coolnft"
        assert len(telethon.sent_requests) == 1
        token = created.assignment.token

        # Wrong user cannot accept
        with pytest.raises(AssignmentError):
            await service.accept_request(token, acting_user_id=777777)

        # Correct user accepts
        accepted = await service.accept_request(token, acting_user_id=555000111)
        assert accepted.assignment.status == "active"
        assert accepted.assignment.expires_at is not None

        # Duplicate request for same username should be blocked
        with pytest.raises(AssignmentError):
            await service.create_and_send_request(
                raw_target="+15551234567",
                raw_username="@coolnft",
                raw_timeline="1h",
            )

        # Simulate expiry handler firing
        await service.handle_scheduled_expiry(accepted.assignment.id)
        final_record = store.get_by_id(accepted.assignment.id)
        assert final_record is not None
        assert final_record.status == "expired_reclaimed"
        assert final_record.reclaimed_at is not None
        assert ("coolnft", True) in telethon.owner_toggles
        # Owner notified of acceptance + reclaim
        owner_msgs = [m for uid, m, _ in notifications if uid == settings.owner_id]
        assert any("ACCEPTED" in m for m in owner_msgs)
        assert any("Auto-Reclaim Executed" in m for m in owner_msgs)
    finally:
        service.scheduler.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_restore_overdue_assignment_on_startup(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = AssignmentStore(settings.db_path)
    telethon = FakeTelethon()
    adapter = UsernameLifecycleAdapter(settings)

    async def fake_notify(uid: int, text: str, url: str | None = None) -> bool:
        return True

    service = AssignmentService(
        settings=settings,
        store=store,
        telethon=telethon,  # type: ignore[arg-type]
        adapter=adapter,
        bot_username_getter=lambda: "my_nft_bot",
        notify_telegram_user=fake_notify,
    )

    # Create and force an overdue active assignment directly in SQLite
    item = store.create_assignment(
        owner_id=settings.owner_id,
        target_input="+15551234567",
        target_kind="phone",
        target_phone="+15551234567",
        target_user_id=555000111,
        target_tg_username="targetuser",
        target_display_name="Target User",
        nft_username="rarehandle",
        duration_seconds=60,
        mode="hybrid",
        channel_id=-100999888,
    )
    store.mark_active(item.id)
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    with store._lock:
        store._conn.execute("UPDATE assignments SET expires_at = ? WHERE id = ?", (past, item.id))

    service.scheduler.start()
    try:
        restored = await service.scheduler.restore_active_jobs()
        assert restored == 0  # overdue one was reclaimed immediately instead of scheduled
        updated = store.get_by_id(item.id)
        assert updated is not None
        assert updated.status == "expired_reclaimed"
        assert (-100999888, "rarehandle", False) in telethon.channel_toggles
        assert ("rarehandle", True) in telethon.owner_toggles
    finally:
        service.scheduler.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_extend_and_cancel(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = AssignmentStore(settings.db_path)
    telethon = FakeTelethon()
    adapter = UsernameLifecycleAdapter(settings)

    async def fake_notify(uid: int, text: str, url: str | None = None) -> bool:
        return True

    service = AssignmentService(
        settings=settings,
        store=store,
        telethon=telethon,  # type: ignore[arg-type]
        adapter=adapter,
        bot_username_getter=lambda: "my_nft_bot",
        notify_telegram_user=fake_notify,
    )
    service.scheduler.start()
    try:
        res = await service.create_and_send_request(
            raw_target="+15551234567",
            raw_username="@extendme",
            raw_timeline="1h",
        )
        accepted = await service.accept_request(res.assignment.token, 555000111)
        old_exp = accepted.assignment.expires_dt
        extended = await service.extend_assignment("@extendme", "2h")
        assert extended.expires_dt is not None and old_exp is not None
        assert int((extended.expires_dt - old_exp).total_seconds()) == 7200
        assert extended.duration_seconds == 10800
    finally:
        service.scheduler.shutdown()
        store.close()


def test_parse_assign_args() -> None:
    assert _parse_assign_args(["+1234567890", "@cool", "7d"]) == (
        "+1234567890",
        "@cool",
        "7d",
        None,
    )
    assert _parse_assign_args(["+1234567890", "@cool", "2026-12-01", "18:00"]) == (
        "+1234567890",
        "@cool",
        "2026-12-01 18:00",
        None,
    )
    assert _parse_assign_args(["+1234567890", "@cool", "24h", "channel:-100123"]) == (
        "+1234567890",
        "@cool",
        "24h",
        -100123,
    )
