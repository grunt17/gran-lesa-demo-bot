"""Rolling consultation schedule in the company's timezone."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

HOURS = tuple(f"{hour:02d}:00" for hour in range(9, 18))
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def days(now: datetime) -> list[str]:
    """Return today and the next thirteen calendar dates."""
    return [(now.date() + timedelta(days=offset)).isoformat() for offset in range(14)]


def upcoming(day: str, hour: str, now: datetime) -> bool:
    """Check that the slot has not started yet."""
    return datetime.combine(date.fromisoformat(day), time.fromisoformat(hour), now.tzinfo) > now


def label(day: str) -> str:
    """Format a date for Telegram buttons."""
    value = date.fromisoformat(day)
    return f"{value:%d.%m} · {WEEKDAYS[value.weekday()]}"


def clock(zone: ZoneInfo) -> datetime:
    """Read the current time in the configured business timezone."""
    return datetime.now(zone)
