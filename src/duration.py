from __future__ import annotations

import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

_DURATION_PART_RE = re.compile(r"(\d+)\s*([smhdw])", re.IGNORECASE)
_USERNAME_RE = re.compile(r"^[a-z][a-z0-9_]{3,31}$")
_PHONE_RE = re.compile(r"^\+[1-9]\d{6,14}$")

_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}

MIN_DURATION_SECONDS = 10
MAX_DURATION_SECONDS = 365 * 86400


class ValidationError(ValueError):
    """Raised when user-supplied command arguments fail validation."""


def normalize_target_identifier(raw: str) -> tuple[str, str]:
    """Classify and normalize the target user identifier.

    Returns (kind, normalized_value) where kind is 'phone', 'user_id', or 'username'.
    """
    cleaned = raw.strip()
    if not cleaned:
        raise ValidationError("Target user number/ID cannot be empty.")

    # Phone number: starts with '+' or contains spaces/dashes/parens around digits
    compact = re.sub(r"[\s\-\(\)]+", "", cleaned)
    if compact.startswith("+"):
        if not _PHONE_RE.match(compact):
            raise ValidationError(
                "Invalid phone number. Use international E.164 format like +1234567890."
            )
        return "phone", compact

    if compact.startswith("@"):
        handle = compact[1:].lower()
        if not _USERNAME_RE.match(handle):
            raise ValidationError(
                "Invalid target @username. Must start with a letter and be 4-32 characters."
            )
        return "username", handle

    if compact.isdigit():
        # Treat pure digits >= 11 chars starting with country code or short user IDs:
        # Telegram IDs can be 5-12 digits, while phone numbers without '+' are also 10-15 digits.
        # We return 'user_id' when <=10 digits or ambiguous, and Telethon resolver can also fall back.
        return "user_id", compact

    raise ValidationError(
        "Invalid user identifier. Enter phone number (+1234567890), Telegram ID, or @username."
    )


def normalize_nft_username(raw: str) -> str:
    """Normalize and validate the Fragment/Telegram collectible @username."""
    cleaned = raw.strip().lstrip("@").lower()
    if not _USERNAME_RE.match(cleaned):
        raise ValidationError(
            "Invalid NFT @username. Must start with a letter, contain only a-z, 0-9, '_', "
            "and be 4-32 characters (e.g. @coolname)."
        )
    return cleaned


def parse_duration_seconds(
    raw: str,
    *,
    tz: ZoneInfo | None = None,
    now: datetime | None = None,
) -> int:
    """Parse a timeline like '7d', '2h30m', '45s', or '2026-12-01 18:00' into seconds."""
    text = raw.strip()
    if not text:
        raise ValidationError(
            "Timeline cannot be empty. Examples: 30s, 15m, 2h, 7d, 1d12h, or 2026-12-01 18:00"
        )

    # Try duration token format (e.g. 7d, 2h30m, 1w 2d)
    stripped = re.sub(r"\s+", "", text)
    pos = 0
    total = 0
    for match in _DURATION_PART_RE.finditer(stripped):
        if match.start() != pos:
            total = 0
            break
        amount = int(match.group(1))
        unit = match.group(2).lower()
        total += amount * _UNIT_SECONDS[unit]
        pos = match.end()

    if pos == len(stripped) and total > 0:
        if total < MIN_DURATION_SECONDS:
            raise ValidationError(
                f"Timeline too short (minimum is {MIN_DURATION_SECONDS}s)."
            )
        if total > MAX_DURATION_SECONDS:
            raise ValidationError("Timeline too long (maximum is 365d).")
        return total

    # Try explicit date/time string: YYYY-MM-DD HH:MM or ISO-8601
    current = now or datetime.now(timezone.utc)
    target_tz = tz or timezone.utc
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=target_tz)
            delta = int((parsed.astimezone(timezone.utc) - current.astimezone(timezone.utc)).total_seconds())
            if delta < MIN_DURATION_SECONDS:
                raise ValidationError("Target expiry date/time must be in the future.")
            if delta > MAX_DURATION_SECONDS:
                raise ValidationError("Target expiry date/time cannot exceed 365 days.")
            return delta
        except ValueError:
            continue

    raise ValidationError(
        "Invalid timeline format. Use units like 30s, 15m, 2h, 7d, 1d12h, "
        "or a datetime like '2026-12-01 18:00'."
    )


def format_duration(seconds: int) -> str:
    """Format a duration in seconds into a concise human-readable string."""
    remaining = max(0, int(seconds))
    if remaining == 0:
        return "0s"

    parts: list[str] = []
    for unit, unit_seconds in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if remaining >= unit_seconds:
            count, remaining = divmod(remaining, unit_seconds)
            parts.append(f"{count}{unit}")
    return " ".join(parts)
