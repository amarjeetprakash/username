from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    bot_token: str
    owner_id: int
    api_id: int
    api_hash: str
    owner_phone: str
    telethon_session: str
    session_path: Path
    db_path: Path
    timezone: str
    assignment_mode: str
    fragment_cookie: str = ""
    fragment_hash: str = ""
    fragment_stel_ssid: str = ""
    fragment_stel_token: str = ""
    fragment_stel_ton_token: str = ""
    fragment_stel_dt: str = ""
    fragment_webhook_url: str = ""
    fragment_owner_target: str = ""
    auto_start_on_accept: bool = True
    reminder_minutes_before: int = 15

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def fragment_cookies(self) -> dict[str, str]:
        cookies: dict[str, str] = {}
        if self.fragment_cookie:
            for part in self.fragment_cookie.split(";"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    if k.strip() and v.strip():
                        cookies[k.strip()] = v.strip()
        if self.fragment_stel_ssid:
            cookies["stel_ssid"] = self.fragment_stel_ssid
        if self.fragment_stel_token:
            cookies["stel_token"] = self.fragment_stel_token
        if self.fragment_stel_ton_token:
            cookies["stel_ton_token"] = self.fragment_stel_ton_token
        if self.fragment_stel_dt:
            cookies["stel_dt"] = self.fragment_stel_dt
        return cookies

    @classmethod
    def from_env(cls, env_file: str | Path | None = None) -> "Settings":
        if env_file is not None:
            load_dotenv(env_file, override=False)
        else:
            load_dotenv(override=False)

        bot_token = os.getenv("BOT_TOKEN", "").strip()
        if not bot_token:
            raise ValueError("BOT_TOKEN is required in .env")

        owner_id_raw = os.getenv("OWNER_ID", "").strip()
        if not owner_id_raw or not owner_id_raw.lstrip("-").isdigit():
            raise ValueError("OWNER_ID must be a numeric Telegram user ID")
        owner_id = int(owner_id_raw)

        api_id_raw = os.getenv("API_ID", "").strip()
        if not api_id_raw or not api_id_raw.isdigit():
            raise ValueError("API_ID must be a numeric Telegram API ID")
        api_id = int(api_id_raw)

        api_hash = os.getenv("API_HASH", "").strip()
        if not api_hash:
            raise ValueError("API_HASH is required in .env")

        owner_phone = os.getenv("OWNER_PHONE", "").strip()
        telethon_session = os.getenv("TELETHON_SESSION", "").strip()
        session_path = Path(os.getenv("SESSION_PATH", "data/owner_session").strip())
        db_path = Path(os.getenv("DB_PATH", "data/bot.db").strip())
        timezone = os.getenv("TIMEZONE", "UTC").strip() or "UTC"
        ZoneInfo(timezone)

        assignment_mode = os.getenv("ASSIGNMENT_MODE", "hybrid").strip().lower()
        if assignment_mode not in {"hybrid", "fragment", "channel", "assisted"}:
            raise ValueError(
                "ASSIGNMENT_MODE must be one of: hybrid, fragment, channel, assisted"
            )

        fragment_cookie = os.getenv("FRAGMENT_COOKIE", "").strip()
        fragment_hash = os.getenv("FRAGMENT_HASH", "").strip()
        fragment_stel_ssid = os.getenv("FRAGMENT_STEL_SSID", "").strip()
        fragment_stel_token = os.getenv("FRAGMENT_STEL_TOKEN", "").strip()
        fragment_stel_ton_token = os.getenv("FRAGMENT_STEL_TON_TOKEN", "").strip()
        fragment_stel_dt = os.getenv("FRAGMENT_STEL_DT", "").strip()
        fragment_webhook_url = os.getenv("FRAGMENT_WEBHOOK_URL", "").strip()
        fragment_owner_target = os.getenv("FRAGMENT_OWNER_TARGET", "").strip()

        auto_start_on_accept = (
            os.getenv("AUTO_START_ON_ACCEPT", "true").strip().lower()
            in {"1", "true", "yes", "on"}
        )
        reminder_raw = os.getenv("REMINDER_MINUTES_BEFORE", "15").strip()
        reminder_minutes_before = max(0, int(reminder_raw)) if reminder_raw.isdigit() else 15

        return cls(
            bot_token=bot_token,
            owner_id=owner_id,
            api_id=api_id,
            api_hash=api_hash,
            owner_phone=owner_phone,
            telethon_session=telethon_session,
            session_path=session_path,
            db_path=db_path,
            timezone=timezone,
            assignment_mode=assignment_mode,
            fragment_cookie=fragment_cookie,
            fragment_hash=fragment_hash,
            fragment_stel_ssid=fragment_stel_ssid,
            fragment_stel_token=fragment_stel_token,
            fragment_stel_ton_token=fragment_stel_ton_token,
            fragment_stel_dt=fragment_stel_dt,
            fragment_webhook_url=fragment_webhook_url,
            fragment_owner_target=fragment_owner_target,
            auto_start_on_accept=auto_start_on_accept,
            reminder_minutes_before=reminder_minutes_before,
        )
