"""Day-boundary helpers: days can start at a configurable local hour (default 05:00)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta


def shifted_date(moment: datetime, day_start_hour: int) -> date:
    """Calendar day a timestamp belongs to when the day starts at ``day_start_hour``."""
    return (moment - timedelta(hours=int(day_start_hour))).date()


def shifted_date_for_ts(ts: float, day_start_hour: int) -> date:
    return shifted_date(datetime.fromtimestamp(ts), day_start_hour)


def day_start_timestamp(day: date, day_start_hour: int) -> float:
    """Local POSIX timestamp of the moment ``day`` starts (day_start_hour:00 local)."""
    local_midnight = datetime.combine(day, time.min)
    return (local_midnight + timedelta(hours=int(day_start_hour))).timestamp()


def current_day(now: datetime, day_start_hour: int) -> date:
    return shifted_date(now, day_start_hour)


def current_day_start_ts(now: datetime, day_start_hour: int) -> float:
    return day_start_timestamp(shifted_date(now, day_start_hour), day_start_hour)
