from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

import httpx

from src.config import Settings
from src.db import Assignment

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LifecycleResult:
    """Outcome of an assign or reclaim operation."""

    ok: bool
    automated: bool
    summary: str
    fragment_url: str


class TelethonOperations(Protocol):
    async def activate_owner_username(self, username: str, active: bool) -> tuple[bool, str]: ...
    async def set_channel_username(self, channel_id: int, username: str) -> tuple[bool, str]: ...
    async def toggle_channel_username(
        self, channel_id: int, username: str, active: bool
    ) -> tuple[bool, str]: ...


class UsernameLifecycleAdapter:
    """Coordinates NFT / collectible username assignment and auto-reclaim to OWNER_ID.

    Supports three real execution mechanisms depending on configuration:
    1. Managed Telegram Channel/Group MTProto (`channel_id` set) via Telethon.
    2. Owner's Telegram Account collectible toggle via Telethon (`ToggleUsernameRequest`).
    3. External Fragment/TON Signer Webhook (`FRAGMENT_WEBHOOK_URL` in env, if configured)
       with honest owner-assisted Fragment fallback links when wallet signing is required.
    """

    def __init__(self, settings: Settings, webhook_url: str = "") -> None:
        self.settings = settings
        self.webhook_url = webhook_url.strip()

    @staticmethod
    def fragment_url(username: str) -> str:
        clean = username.lower().lstrip("@")
        return f"https://fragment.com/username/{clean}"

    async def _call_webhook(self, payload: dict) -> tuple[bool, str]:
        if not self.webhook_url:
            return False, "No Fragment/TON webhook configured"
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(self.webhook_url, json=payload)
                resp.raise_for_status()
                data = resp.json() if resp.content else {}
                if isinstance(data, dict) and data.get("ok") is False:
                    return False, str(data.get("error", "Webhook returned ok=false"))
                return True, str(data.get("message", "Executed via Fragment/TON webhook"))
        except Exception as exc:
            logger.exception("Fragment webhook call failed")
            return False, f"Webhook error: {exc}"

    async def assign_username(
        self, assignment: Assignment, telethon_ops: TelethonOperations
    ) -> LifecycleResult:
        url = self.fragment_url(assignment.nft_username)

        if self.webhook_url:
            ok, msg = await self._call_webhook(
                {
                    "action": "assign",
                    "assignment_id": assignment.id,
                    "username": assignment.nft_username,
                    "target_user_id": assignment.target_user_id,
                    "target_phone": assignment.target_phone,
                    "target_tg_username": assignment.target_tg_username,
                    "owner_id": assignment.owner_id,
                    "expires_at": assignment.expires_at,
                }
            )
            return LifecycleResult(ok=ok, automated=ok, summary=msg, fragment_url=url)

        if assignment.channel_id is not None:
            ok, msg = await telethon_ops.toggle_channel_username(
                assignment.channel_id, assignment.nft_username, True
            )
            if not ok:
                ok, msg = await telethon_ops.set_channel_username(
                    assignment.channel_id, assignment.nft_username
                )
            return LifecycleResult(ok=ok, automated=ok, summary=msg, fragment_url=url)

        # Owner's Telegram account cannot silently force-assign a Fragment NFT onto another
        # user's personal account without a Fragment/TON wallet signature; deactivate on owner
        # if needed and provide the direct Fragment assignment link.
        return LifecycleResult(
            ok=True,
            automated=False,
            summary=(
                "User accepted and lease timer is active. "
                "Complete/verify the Fragment NFT assignment if not already linked."
            ),
            fragment_url=url,
        )

    async def reclaim_username(
        self, assignment: Assignment, telethon_ops: TelethonOperations
    ) -> LifecycleResult:
        url = self.fragment_url(assignment.nft_username)

        if self.webhook_url:
            ok, msg = await self._call_webhook(
                {
                    "action": "reclaim",
                    "assignment_id": assignment.id,
                    "username": assignment.nft_username,
                    "previous_user_id": assignment.target_user_id,
                    "owner_id": assignment.owner_id,
                }
            )
            return LifecycleResult(ok=ok, automated=ok, summary=msg, fragment_url=url)

        if assignment.channel_id is not None:
            ok, msg = await telethon_ops.toggle_channel_username(
                assignment.channel_id, assignment.nft_username, False
            )
            owner_ok, owner_msg = await telethon_ops.activate_owner_username(
                assignment.nft_username, True
            )
            combined = f"Channel: {msg} | Owner ID ({assignment.owner_id}): {owner_msg}"
            return LifecycleResult(
                ok=ok or owner_ok,
                automated=ok or owner_ok,
                summary=combined,
                fragment_url=url,
            )

        # Attempt to re-enable collectible username on the owner's own Telegram account via MTProto
        owner_ok, owner_msg = await telethon_ops.activate_owner_username(
            assignment.nft_username, True
        )
        if owner_ok:
            return LifecycleResult(
                ok=True,
                automated=True,
                summary=(
                    f"Collectible @{assignment.nft_username} re-activated on owner account "
                    f"({assignment.owner_id})."
                ),
                fragment_url=url,
            )

        return LifecycleResult(
            ok=True,
            automated=False,
            summary=(
                f"Lease expired and marked reclaimed to owner ID {assignment.owner_id}. "
                f"MTProto note: {owner_msg}. If assigned on Fragment externally, click Reassign on Fragment."
            ),
            fragment_url=url,
        )
