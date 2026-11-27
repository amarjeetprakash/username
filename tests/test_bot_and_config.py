from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot import (
    assign_command,
    build_application,
    callback_router,
    cancel_command,
    extend_command,
    fragment_check_command,
    list_command,
    reclaim_command,
    start_command,
    status_command,
)
from src.config import Settings
from src.db import AssignmentStore
from src.fragment_adapter import UsernameLifecycleAdapter
from src.service import AssignmentService
from tests.test_service_and_scheduler import FakeTelethon, _make_settings


def _make_update(user_id: int, text: str = "", callback_data: str | None = None) -> MagicMock:
    update = MagicMock()
    update.effective_user = SimpleNamespace(id=user_id)
    if callback_data is None:
        msg = MagicMock()
        msg.text = text
        msg.reply_text = AsyncMock()
        update.effective_message = msg
        update.callback_query = None
    else:
        query = MagicMock()
        query.data = callback_data
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        update.callback_query = query
        update.effective_message = None
    return update


def _make_context(
    settings: Settings,
    service: AssignmentService,
    args: list[str] | None = None,
) -> MagicMock:
    ctx = MagicMock()
    ctx.args = args or []
    ctx.user_data = {}
    ctx.bot_data = {"settings": settings, "service": service}
    return ctx


def test_settings_from_env_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "BOT_TOKEN",
        "OWNER_ID",
        "API_ID",
        "API_HASH",
        "OWNER_PHONE",
        "ASSIGNMENT_MODE",
        "TIMEZONE",
    ):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "BOT_TOKEN=111:abc\n"
        "OWNER_ID=42\n"
        "API_ID=999\n"
        "API_HASH=xyz\n"
        "OWNER_PHONE=+1234567890\n"
        "ASSIGNMENT_MODE=hybrid\n"
        "TIMEZONE=Asia/Kolkata\n",
        encoding="utf-8",
    )
    settings = Settings.from_env(env_file)
    assert settings.owner_id == 42
    assert settings.api_id == 999
    assert settings.timezone == "Asia/Kolkata"

    monkeypatch.setenv("OWNER_ID", "not_a_number")
    with pytest.raises(ValueError, match="OWNER_ID"):
        Settings.from_env()


@pytest.mark.asyncio
async def test_bot_commands_authorization_and_callbacks(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = AssignmentStore(settings.db_path)
    telethon = FakeTelethon()
    adapter = UsernameLifecycleAdapter(settings)
    notifications: list[tuple[int, str]] = []

    async def fake_notify(uid: int, text: str, url: str | None = None) -> bool:
        notifications.append((uid, text))
        return True

    service = AssignmentService(
        settings=settings,
        store=store,
        telethon=telethon,  # type: ignore[arg-type]
        adapter=adapter,
        bot_username_getter=lambda: "my_nft_bot",
        notify_telegram_user=fake_notify,
    )
    app = build_application(settings, service)
    assert app is not None

    service.scheduler.start()
    try:
        # 1. Non-owner is blocked from /assign
        stranger_update = _make_update(user_id=123456)
        await assign_command(
            stranger_update,
            _make_context(settings, service, ["+15551234567", "@testnft", "1h"]),
        )
        stranger_update.effective_message.reply_text.assert_awaited_once()
        assert "Access denied" in stranger_update.effective_message.reply_text.call_args[0][0]

        # 2. Owner runs /assign
        owner_update = _make_update(user_id=settings.owner_id)
        await assign_command(
            owner_update,
            _make_context(settings, service, ["+15551234567", "@testnft", "1h"]),
        )
        reply_text = owner_update.effective_message.reply_text.call_args[0][0]
        assert "Request #1 Sent!" in reply_text

        item = store.get_by_id(1)
        assert item is not None

        # 3. Target user opens /start req_<token>
        target_start = _make_update(user_id=555000111)
        await start_command(target_start, _make_context(settings, service, [f"req_{item.token}"]))
        assert "NFT Username Assignment Request" in target_start.effective_message.reply_text.call_args[0][0]

        # 4. Target user clicks Accept callback
        accept_cb = _make_update(user_id=555000111, callback_data=f"accept:{item.token}")
        await callback_router(accept_cb, _make_context(settings, service))
        assert "Accepted! @testnft is assigned to you." in accept_cb.callback_query.edit_message_text.call_args[0][0]

        # 5. Owner checks /list, /status, /extend, /reclaim
        list_up = _make_update(user_id=settings.owner_id)
        await list_command(list_up, _make_context(settings, service))
        assert "@testnft" in list_up.effective_message.reply_text.call_args[0][0]

        status_up = _make_update(user_id=settings.owner_id)
        await status_command(status_up, _make_context(settings, service, ["1"]))
        assert "ACTIVE" in status_up.effective_message.reply_text.call_args[0][0]

        extend_up = _make_update(user_id=settings.owner_id)
        await extend_command(extend_up, _make_context(settings, service, ["1", "30m"]))
        assert "Extended #1" in extend_up.effective_message.reply_text.call_args[0][0]

        reclaim_up = _make_update(user_id=settings.owner_id)
        await reclaim_command(reclaim_up, _make_context(settings, service, ["@testnft"]))
        assert "Reclaimed #1" in reclaim_up.effective_message.reply_text.call_args[0][0]

        # 6. Pending request decline & cancel flow
        owner_up2 = _make_update(user_id=settings.owner_id)
        await assign_command(
            owner_up2,
            _make_context(settings, service, ["+15551234567", "@secondnft", "2h"]),
        )
        item2 = store.get_by_id(2)
        assert item2 is not None
        decline_cb = _make_update(user_id=555000111, callback_data=f"decline:{item2.token}")
        await callback_router(decline_cb, _make_context(settings, service))
        assert store.get_by_id(2).status == "declined"  # type: ignore[union-attr]

        owner_up3 = _make_update(user_id=settings.owner_id)
        await assign_command(
            owner_up3,
            _make_context(settings, service, ["+15551234567", "@thirdnft", "2h"]),
        )
        cancel_up = _make_update(user_id=settings.owner_id)
        await cancel_command(cancel_up, _make_context(settings, service, ["3"]))
        assert store.get_by_id(3).status == "cancelled"  # type: ignore[union-attr]
    finally:
        service.scheduler.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_webhook_adapter_and_real_scheduler_trigger(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = AssignmentStore(settings.db_path)
    telethon = FakeTelethon()
    adapter = UsernameLifecycleAdapter(settings, webhook_url="https://signer.example/hook")

    mock_response = MagicMock()
    mock_response.content = b'{"ok": true, "message": "Signed on TON"}'
    mock_response.json.return_value = {"ok": True, "message": "Signed on TON"}
    mock_response.raise_for_status = MagicMock()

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

    with patch("src.fragment_adapter.httpx.AsyncClient") as client_cls:
        client_instance = AsyncMock()
        client_instance.post = AsyncMock(return_value=mock_response)
        client_cls.return_value.__aenter__.return_value = client_instance

        service.scheduler.start()
        try:
            created = await service.create_and_send_request(
                raw_target="+15551234567",
                raw_username="@autonft",
                raw_timeline="10s",
            )
            accepted = await service.accept_request(created.assignment.token, 555000111)
            assert accepted.lifecycle.automated is True

            # Speed up expiry to 0.2s from now to test real APScheduler job execution
            soon = (datetime.now(timezone.utc) + timedelta(milliseconds=200)).isoformat()
            with store._lock:
                store._conn.execute(
                    "UPDATE assignments SET expires_at = ? WHERE id = ?",
                    (soon, accepted.assignment.id),
                )
            refreshed = store.get_by_id(accepted.assignment.id)
            assert refreshed is not None
            service.scheduler.schedule_assignment(refreshed)

            await asyncio.sleep(0.6)
            done = store.get_by_id(accepted.assignment.id)
            assert done is not None
            assert done.status == "expired_reclaimed"
            assert client_instance.post.await_count == 2
        finally:
            service.scheduler.shutdown()
            store.close()


@pytest.mark.asyncio
async def test_fragment_cookie_session_assign_reclaim_and_check(tmp_path: Path) -> None:
    base = _make_settings(tmp_path)
    settings = Settings(
        bot_token=base.bot_token,
        owner_id=base.owner_id,
        api_id=base.api_id,
        api_hash=base.api_hash,
        owner_phone=base.owner_phone,
        telethon_session="",
        session_path=base.session_path,
        db_path=base.db_path,
        timezone=base.timezone,
        assignment_mode="fragment",
        fragment_stel_ssid="ssid_val",
        fragment_stel_token="tok_val",
        fragment_stel_ton_token="ton_val",
        fragment_owner_target="@ownerhandle",
    )
    assert settings.fragment_cookies == {
        "stel_ssid": "ssid_val",
        "stel_token": "tok_val",
        "stel_ton_token": "ton_val",
    }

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

    page_resp = MagicMock()
    page_resp.text = '<html>My Assets <script>var apiUrl="/api?hash=deadbeef1234";</script></html>'
    page_resp.raise_for_status = MagicMock()

    api_resp = MagicMock()
    api_resp.content = b'{"ok": true, "message": "Assigned via Fragment"}'
    api_resp.json.return_value = {"ok": True, "message": "Assigned via Fragment"}
    api_resp.raise_for_status = MagicMock()

    with patch("src.fragment_adapter.httpx.AsyncClient") as client_cls:
        client_instance = AsyncMock()
        client_instance.get = AsyncMock(return_value=page_resp)
        client_instance.post = AsyncMock(return_value=api_resp)
        client_cls.return_value.__aenter__.return_value = client_instance

        # 1. /fragment_check command reports active session
        check_up = _make_update(user_id=settings.owner_id)
        await fragment_check_command(check_up, _make_context(settings, service))
        check_msg = check_up.effective_message.reply_text.call_args[0][0]
        assert "Fragment Session [OK]" in check_msg
        assert "deadbeef1234" in check_msg

        # 2. Assign + accept + reclaim calls Fragment API
        service.scheduler.start()
        try:
            created = await service.create_and_send_request(
                raw_target="+15551234567",
                raw_username="@fragnft",
                raw_timeline="1h",
            )
            accepted = await service.accept_request(created.assignment.token, 555000111)
            assert accepted.lifecycle.automated is True
            assert "Assigned via Fragment" in accepted.lifecycle.summary

            reclaimed = await service.reclaim_assignment(accepted.assignment.id, reason="expired")
            assert reclaimed.assignment.status == "expired_reclaimed"
            assert client_instance.post.await_count == 2
            last_call_kwargs = client_instance.post.call_args_list[-1].kwargs
            assert last_call_kwargs["data"]["assign_to"] == "@ownerhandle"
        finally:
            service.scheduler.shutdown()
            store.close()
