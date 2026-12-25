"""Timezone-aware business calendar, inquiry windows, daily digest and morning briefing schedules."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Iterable
from zoneinfo import ZoneInfo


DEFAULT_TZ = ZoneInfo("Asia/Shanghai")


def get_zone(tz_name: str | ZoneInfo = DEFAULT_TZ) -> ZoneInfo:
    return tz_name if isinstance(tz_name, ZoneInfo) else ZoneInfo(tz_name)


def parse_hhmm(value: str) -> time:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"invalid_hhmm:{value}")
    hour, minute = int(parts[0]), int(parts[1])
    return time(hour, minute)


def aware(value: datetime | str | None = None, tz: str | ZoneInfo = DEFAULT_TZ) -> datetime:
    zone = get_zone(tz)
    if value is None:
        return datetime.now(zone)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise TypeError("unsupported_datetime_value")
    if parsed.tzinfo is None:
        raise ValueError("timezone_aware_datetime_required")
    return parsed.astimezone(zone)


def stamp(dt: datetime | None = None, tz: str | ZoneInfo = DEFAULT_TZ) -> str:
    return aware(dt, tz).isoformat(timespec="seconds")


def local_day_key(dt: datetime | str | None = None, tz: str | ZoneInfo = DEFAULT_TZ) -> str:
    """Return YYYY-MM-DD in the configured timezone for daily @ mention deduplication."""
    return aware(dt, tz).date().isoformat()


def is_workday(
    day: date,
    *,
    holiday_dates: Iterable[str] = (),
    extra_workdays: Iterable[str] = (),
) -> bool:
    iso = day.isoformat()
    if iso in set(extra_workdays):
        return True
    if iso in set(holiday_dates):
        return False
    return day.weekday() < 5


def is_business_time(
    now: datetime | str | None = None,
    *,
    tz: str | ZoneInfo = DEFAULT_TZ,
    start: str = "09:30",
    end: str = "22:00",
    holiday_dates: Iterable[str] = (),
    extra_workdays: Iterable[str] = (),
) -> bool:
    local = aware(now, tz)
    if not is_workday(local.date(), holiday_dates=holiday_dates, extra_workdays=extra_workdays):
        return False
    clock = local.time().replace(tzinfo=None)
    return parse_hhmm(start) <= clock < parse_hhmm(end)


def next_business_time(
    now: datetime | str | None = None,
    *,
    tz: str | ZoneInfo = DEFAULT_TZ,
    start: str = "09:30",
    end: str = "22:00",
    holiday_dates: Iterable[str] = (),
    extra_workdays: Iterable[str] = (),
) -> datetime:
    zone = get_zone(tz)
    local = aware(now, zone)
    start_t, end_t = parse_hhmm(start), parse_hhmm(end)
    if is_business_time(local, tz=zone, start=start, end=end, holiday_dates=holiday_dates, extra_workdays=extra_workdays):
        return local
    day = local.date()
    if is_workday(day, holiday_dates=holiday_dates, extra_workdays=extra_workdays) and local.time().replace(tzinfo=None) < start_t:
        return datetime.combine(day, start_t, zone)
    for _ in range(3700):
        day += timedelta(days=1)
        if is_workday(day, holiday_dates=holiday_dates, extra_workdays=extra_workdays):
            return datetime.combine(day, start_t, zone)
    raise RuntimeError("no_business_day_in_calendar")


def add_business_days(
    now: datetime | str | None = None,
    days: int = 1,
    *,
    tz: str | ZoneInfo = DEFAULT_TZ,
    start: str = "09:30",
    end: str = "22:00",
    holiday_dates: Iterable[str] = (),
    extra_workdays: Iterable[str] = (),
) -> datetime:
    if type(days) is not int or days < 0:
        raise ValueError("invalid_business_days")
    zone = get_zone(tz)
    local = next_business_time(now, tz=zone, start=start, end=end, holiday_dates=holiday_dates, extra_workdays=extra_workdays)
    day = local.date()
    remaining = days
    for _ in range(3700):
        if remaining == 0:
            return datetime.combine(day, local.time().replace(tzinfo=None), zone)
        day += timedelta(days=1)
        if is_workday(day, holiday_dates=holiday_dates, extra_workdays=extra_workdays):
            remaining -= 1
    raise RuntimeError("business_day_range_exceeded")


def digest_due(
    now: datetime | str | None = None,
    *,
    activated_at: datetime | str,
    completed_date: str | None = None,
    digest_time: str = "21:00",
    tz: str | ZoneInfo = DEFAULT_TZ,
) -> dict[str, object] | None:
    """Return latest due daily digest (never a backlog predating activation)."""
    zone = get_zone(tz)
    current = aware(now, zone)
    activated = aware(activated_at, zone)
    target_clock = parse_hhmm(digest_time)
    day = current.date() if current.time().replace(tzinfo=None) >= target_clock else current.date() - timedelta(days=1)
    due_at = datetime.combine(day, target_clock, zone)
    if due_at < activated or (completed_date and day.isoformat() <= str(completed_date)):
        return None
    return {
        "date": day.isoformat(),
        "due_at": stamp(due_at, zone),
        "catch_up": current.date() != day or (current - due_at) > timedelta(minutes=2),
    }


def in_morning_window(
    now: datetime | str | None = None,
    *,
    start: str = "09:30",
    end: str = "12:00",
    tz: str | ZoneInfo = DEFAULT_TZ,
) -> bool:
    local = aware(now, tz)
    clock = local.time().replace(tzinfo=None)
    return parse_hhmm(start) <= clock < parse_hhmm(end)
