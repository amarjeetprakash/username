from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from src.duration import (
    ValidationError,
    format_duration,
    normalize_nft_username,
    normalize_target_identifier,
    parse_duration_seconds,
)


def test_parse_duration_units() -> None:
    assert parse_duration_seconds("30s") == 30
    assert parse_duration_seconds("15m") == 900
    assert parse_duration_seconds("2h") == 7200
    assert parse_duration_seconds("7d") == 7 * 86400
    assert parse_duration_seconds("1w") == 7 * 86400
    assert parse_duration_seconds("1d 12h 30m") == 86400 + 43200 + 1800


def test_parse_duration_datetime() -> None:
    now = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)
    seconds = parse_duration_seconds("2026-11-28 12:00", tz=ZoneInfo("UTC"), now=now)
    assert seconds == 86400


@pytest.mark.parametrize("bad", ["", "0s", "5s", "7", "abc", "400d", "2020-01-01 00:00"])
def test_parse_duration_invalid(bad: str) -> None:
    now = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)
    with pytest.raises(ValidationError):
        parse_duration_seconds(bad, tz=ZoneInfo("UTC"), now=now)


def test_format_duration() -> None:
    assert format_duration(0) == "0s"
    assert format_duration(45) == "45s"
    assert format_duration(9000) == "2h 30m"
    assert format_duration(7 * 86400 + 3600) == "1w 1h"


def test_normalize_target_identifier() -> None:
    assert normalize_target_identifier("+1 (234) 567-8901") == ("phone", "+12345678901")
    assert normalize_target_identifier("@Alice_99") == ("username", "alice_99")
    assert normalize_target_identifier("987654321") == ("user_id", "987654321")

    with pytest.raises(ValidationError):
        normalize_target_identifier("+123")
    with pytest.raises(ValidationError):
        normalize_target_identifier("invalid!")


def test_normalize_nft_username() -> None:
    assert normalize_nft_username("@CoolName") == "coolname"
    assert normalize_nft_username("ton_nft_1") == "ton_nft_1"

    with pytest.raises(ValidationError):
        normalize_nft_username("@1bad")
    with pytest.raises(ValidationError):
        normalize_nft_username("@ab")
