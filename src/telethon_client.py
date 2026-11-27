from __future__ import annotations

import logging
from dataclasses import dataclass

from telethon import TelegramClient
from telethon.errors import RPCError
from telethon.sessions import StringSession
from telethon.tl.functions.account import ToggleUsernameRequest as AccountToggleUsernameRequest
from telethon.tl.functions.channels import (
    ToggleUsernameRequest as ChannelToggleUsernameRequest,
    UpdateUsernameRequest as ChannelUpdateUsernameRequest,
)
from telethon.tl.functions.contacts import DeleteContactsRequest, ImportContactsRequest
from telethon.tl.types import InputPhoneContact, User

from src.config import Settings

logger = logging.getLogger(__name__)


class UserResolutionError(RuntimeError):
    """Raised when a phone number, user ID, or username cannot be resolved on Telegram."""


@dataclass(frozen=True)
class ResolvedUser:
    user_id: int
    phone: str | None
    username: str | None
    display_name: str


class TelethonService:
    """Wrapper around the owner's MTProto userbot session."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        if settings.telethon_session:
            session: StringSession | str = StringSession(settings.telethon_session)
        else:
            settings.session_path.parent.mkdir(parents=True, exist_ok=True)
            session = str(settings.session_path)
        self.client = TelegramClient(session, settings.api_id, settings.api_hash)

    async def start(self) -> None:
        await self.client.connect()
        if not await self.client.is_user_authorized():
            raise RuntimeError(
                "Telethon owner session is not authorized yet. "
                "Run `python scripts/login_session.py` first to sign in."
            )
        me = await self.client.get_me()
        logger.info("Telethon connected as %s (id=%s)", getattr(me, "username", None) or me.id, me.id)

    async def stop(self) -> None:
        if self.client.is_connected():
            await self.client.disconnect()

    @staticmethod
    def _format_user(user: User, fallback_phone: str | None = None) -> ResolvedUser:
        full_name = " ".join(
            part for part in (user.first_name or "", user.last_name or "") if part
        ).strip()
        display = full_name or (f"@{user.username}" if user.username else str(user.id))
        phone = f"+{user.phone}" if getattr(user, "phone", None) else fallback_phone
        return ResolvedUser(
            user_id=int(user.id),
            phone=phone,
            username=user.username.lower() if user.username else None,
            display_name=display,
        )

    async def resolve_phone(self, phone: str) -> ResolvedUser:
        # 1. Try existing entity cache / contacts
        try:
            entity = await self.client.get_entity(phone)
            if isinstance(entity, User):
                return self._format_user(entity, fallback_phone=phone)
        except Exception:
            pass

        # 2. Import temporarily to resolve user by phone number
        try:
            result = await self.client(
                ImportContactsRequest(
                    contacts=[
                        InputPhoneContact(
                            client_id=0,
                            phone=phone,
                            first_name="NFT",
                            last_name="Request",
                        )
                    ]
                )
            )
        except RPCError as exc:
            raise UserResolutionError(f"Telegram failed to resolve {phone}: {exc}") from exc

        if not result.users:
            raise UserResolutionError(
                f"No Telegram account found for {phone} (or phone privacy blocks lookup)."
            )

        user = result.users[0]
        if not isinstance(user, User):
            raise UserResolutionError(f"Resolved entity for {phone} is not a user account.")

        resolved = self._format_user(user, fallback_phone=phone)

        # Clean up temporary contact if not already an existing mutual/saved contact
        try:
            input_user = await self.client.get_input_entity(user.id)
            await self.client(DeleteContactsRequest(id=[input_user]))
        except Exception:
            logger.debug("Could not delete temporary contact for %s", phone)

        return resolved

    async def resolve_target(self, kind: str, value: str) -> ResolvedUser:
        if kind == "phone":
            return await self.resolve_phone(value)

        if kind == "username":
            try:
                entity = await self.client.get_entity(f"@{value}")
                if not isinstance(entity, User):
                    raise UserResolutionError(f"@{value} is not a user account.")
                return self._format_user(entity)
            except RPCError as exc:
                raise UserResolutionError(f"Could not find @{value}: {exc}") from exc

        # kind == "user_id": could be numeric Telegram ID or phone without '+'
        try:
            entity = await self.client.get_entity(int(value))
            if isinstance(entity, User):
                return self._format_user(entity)
        except Exception:
            if len(value) >= 10:
                return await self.resolve_phone(f"+{value}")
            raise UserResolutionError(
                f"Could not resolve user ID {value}. If this is a phone number, include '+' (e.g. +{value})."
            )

        raise UserResolutionError(f"Target {value} is not a Telegram user account.")

    async def send_request_dm(
        self,
        *,
        user_id: int,
        nft_username: str,
        duration_label: str,
        bot_username: str,
        token: str,
    ) -> None:
        deep_link = f"https://t.me/{bot_username}?start=req_{token}"
        text = (
            f"Username Assignment Request\n\n"
            f"You have been offered the collectible username @{nft_username}\n"
            f"Timeline: {duration_label}\n\n"
            f"Note: Once the timeline ends, @{nft_username} will be automatically removed "
            f"and reassigned back to the owner.\n\n"
            f"Open the bot below to Accept or Decline:\n{deep_link}"
        )
        await self.client.send_message(user_id, text)

    async def send_dm(self, user_id: int, message: str) -> bool:
        try:
            await self.client.send_message(user_id, message)
            return True
        except Exception as exc:
            logger.warning("Failed sending Telethon DM to %s: %s", user_id, exc)
            return False

    async def activate_owner_username(self, username: str, active: bool) -> tuple[bool, str]:
        clean = username.lower().lstrip("@")
        try:
            ok = await self.client(AccountToggleUsernameRequest(username=clean, active=active))
            state = "activated" if active else "deactivated"
            return bool(ok), f"Owner collectible @{clean} {state}."
        except RPCError as exc:
            return False, f"AccountToggleUsername failed: {exc}"

    async def toggle_channel_username(
        self, channel_id: int, username: str, active: bool
    ) -> tuple[bool, str]:
        clean = username.lower().lstrip("@")
        try:
            channel = await self.client.get_input_entity(channel_id)
            ok = await self.client(
                ChannelToggleUsernameRequest(channel=channel, username=clean, active=active)
            )
            state = "activated" if active else "deactivated"
            return bool(ok), f"Channel {channel_id} @{clean} {state}."
        except RPCError as exc:
            return False, f"ChannelToggleUsername failed: {exc}"

    async def set_channel_username(self, channel_id: int, username: str) -> tuple[bool, str]:
        clean = username.lower().lstrip("@")
        try:
            channel = await self.client.get_input_entity(channel_id)
            ok = await self.client(
                ChannelUpdateUsernameRequest(channel=channel, username=clean)
            )
            return bool(ok), f"Channel {channel_id} updated to @{clean}."
        except RPCError as exc:
            return False, f"ChannelUpdateUsername failed: {exc}"
