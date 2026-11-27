from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Protocol

import httpx

from src.config import Settings
from src.db import Assignment

logger = logging.getLogger(__name__)

_FRAGMENT_BASE = "https://fragment.com"
_API_HASH_RE = re.compile(r"/api\?hash=([a-zA-Z0-9_-]+)")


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


class FragmentWebClient:
    """Direct Fragment web-session HTTP client using owner browser cookies via httpx."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def is_configured(self) -> bool:
        cookies = self.settings.fragment_cookies
        return bool(cookies.get("stel_ssid") and cookies.get("stel_token"))

    @staticmethod
    def _headers(referer: str = f"{_FRAGMENT_BASE}/my/assets") -> dict[str, str]:
        return {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Referer": referer,
            "Origin": _FRAGMENT_BASE,
            "X-Requested-With": "XMLHttpRequest",
        }

    async def _discover_hash(self, client: httpx.AsyncClient, path: str) -> str | None:
        if self.settings.fragment_hash:
            return self.settings.fragment_hash
        resp = await client.get(
            f"{_FRAGMENT_BASE}{path}",
            cookies=self.settings.fragment_cookies,
            headers={"User-Agent": self._headers()["User-Agent"]},
            follow_redirects=True,
        )
        resp.raise_for_status()
        match = _API_HASH_RE.search(resp.text)
        return match.group(1) if match else None

    async def check_session(self) -> tuple[bool, str]:
        if not self.is_configured:
            return (
                False,
                "Fragment cookies not set. Add FRAGMENT_STEL_SSID and FRAGMENT_STEL_TOKEN in .env.",
            )
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    f"{_FRAGMENT_BASE}/my/assets",
                    cookies=self.settings.fragment_cookies,
                    headers={"User-Agent": self._headers()["User-Agent"]},
                    follow_redirects=True,
                )
                resp.raise_for_status()
                body = resp.text
                if "Connect Telegram" in body and "My Assets" not in body:
                    return (
                        False,
                        "Fragment session expired or invalid (Connect Telegram shown). Refresh cookies.",
                    )
                api_hash = _API_HASH_RE.search(body)
                hash_note = f" (api hash: {api_hash.group(1)})" if api_hash else ""
                return True, f"Fragment session active{hash_note}."
        except Exception as exc:
            logger.exception("Fragment session check failed")
            return False, f"Fragment check error: {exc}"

    async def _post_api(
        self,
        *,
        username: str,
        payload: dict[str, str],
    ) -> tuple[bool, str, str | None]:
        clean = username.lower().lstrip("@")
        page_path = f"/username/{clean}"
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                api_hash = await self._discover_hash(client, page_path)
                if not api_hash:
                    return (
                        False,
                        "Could not discover Fragment API hash. Refresh FRAGMENT_STEL_SSID/TOKEN or set FRAGMENT_HASH.",
                        None,
                    )

                resp = await client.post(
                    f"{_FRAGMENT_BASE}/api?hash={api_hash}",
                    data=payload,
                    cookies=self.settings.fragment_cookies,
                    headers=self._headers(f"{_FRAGMENT_BASE}{page_path}"),
                )
                resp.raise_for_status()
                data = resp.json() if resp.content else {}
                if not isinstance(data, dict):
                    return False, "Unexpected non-JSON response from Fragment.", None

                if data.get("error"):
                    return False, f"Fragment error: {data['error']}", None

                confirm_url = (
                    data.get("confirm_url")
                    or data.get("url")
                    or data.get("ton_link")
                    or data.get("redirect")
                )
                if data.get("ok") is True or data.get("assigned") or confirm_url:
                    msg = str(
                        data.get("message")
                        or (
                            "Fragment confirmation link generated."
                            if confirm_url
                            else f"Fragment API succeeded for @{clean}."
                        )
                    )
                    return True, msg, str(confirm_url) if confirm_url else None

                return False, f"Fragment returned unexpected payload: {data}", None
        except Exception as exc:
            logger.exception("Fragment API request failed for @%s", clean)
            return False, f"Fragment API error: {exc}", None

    async def assign_collectible(
        self, *, username: str, target: str
    ) -> tuple[bool, str, str | None]:
        clean = username.lower().lstrip("@")
        return await self._post_api(
            username=clean,
            payload={
                "method": "assignCollectible",
                "username": clean,
                "assign_to": target,
            },
        )

    async def unassign_or_reassign(
        self, *, username: str, owner_target: str
    ) -> tuple[bool, str, str | None]:
        clean = username.lower().lstrip("@")
        payload: dict[str, str] = {
            "method": "assignCollectible" if owner_target else "unassignCollectible",
            "username": clean,
        }
        if owner_target:
            payload["assign_to"] = owner_target
        return await self._post_api(username=clean, payload=payload)


class UsernameLifecycleAdapter:
    """Coordinates NFT / collectible username assignment and auto-reclaim to OWNER_ID.

    Execution order:
    1. External TON/Fragment Signer Webhook (`FRAGMENT_WEBHOOK_URL`), if configured.
    2. Direct Fragment Web Session (`FRAGMENT_STEL_SSID` + `FRAGMENT_STEL_TOKEN`), if configured.
    3. Managed Telegram Channel/Group MTProto (`channel_id` set) via Telethon.
    4. Owner Account MTProto collectible toggle + direct `fragment.com/username/...` link.
    """

    def __init__(self, settings: Settings, webhook_url: str = "") -> None:
        self.settings = settings
        self.webhook_url = (webhook_url or settings.fragment_webhook_url).strip()
        self.fragment_web = FragmentWebClient(settings)

    @staticmethod
    def fragment_url(username: str) -> str:
        clean = username.lower().lstrip("@")
        return f"{_FRAGMENT_BASE}/username/{clean}"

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

        if self.fragment_web.is_configured:
            target = (
                str(assignment.channel_id)
                if assignment.channel_id is not None
                else (
                    f"@{assignment.target_tg_username}"
                    if assignment.target_tg_username
                    else str(assignment.target_user_id or "")
                )
            )
            ok, msg, confirm_url = await self.fragment_web.assign_collectible(
                username=assignment.nft_username,
                target=target,
            )
            if ok and assignment.channel_id is not None:
                await telethon_ops.toggle_channel_username(
                    assignment.channel_id, assignment.nft_username, True
                )
            return LifecycleResult(
                ok=True,
                automated=ok and confirm_url is None,
                summary=msg,
                fragment_url=confirm_url or url,
            )

        if assignment.channel_id is not None:
            ok, msg = await telethon_ops.toggle_channel_username(
                assignment.channel_id, assignment.nft_username, True
            )
            if not ok:
                ok, msg = await telethon_ops.set_channel_username(
                    assignment.channel_id, assignment.nft_username
                )
            return LifecycleResult(ok=ok, automated=ok, summary=msg, fragment_url=url)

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

        if self.fragment_web.is_configured:
            if assignment.channel_id is not None:
                await telethon_ops.toggle_channel_username(
                    assignment.channel_id, assignment.nft_username, False
                )
            owner_target = self.settings.fragment_owner_target or str(assignment.owner_id)
            frag_ok, frag_msg, confirm_url = await self.fragment_web.unassign_or_reassign(
                username=assignment.nft_username,
                owner_target=owner_target,
            )
            owner_ok, owner_msg = await telethon_ops.activate_owner_username(
                assignment.nft_username, True
            )
            return LifecycleResult(
                ok=frag_ok or owner_ok,
                automated=(frag_ok and confirm_url is None) or owner_ok,
                summary=f"Fragment: {frag_msg} | MTProto: {owner_msg}",
                fragment_url=confirm_url or url,
            )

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
