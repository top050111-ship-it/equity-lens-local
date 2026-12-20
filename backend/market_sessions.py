# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exchange session completion policy shared by every daily-close source.

Only a completed session may be adopted as a daily close. A bar dated
with the exchange's current, still-open session is a partial bar: its
"close" is just the latest intraday price and its volume is a fraction
of a full day, so indicators computed from it (the volume ratio above
all) are structurally distorted, and caching it would freeze an
intraday price as if it were the final close. Every provider therefore
truncates its series at the last completed session, judged in the
exchange's own timezone against its regular close time.

Early-close days (for example the US session after Thanksgiving) are
treated conservatively: that day's bar is adopted only after the
regular close time, never before the real one. Exchange holidays need
no calendar here: the bound is an upper limit on bar dates, and a
holiday simply has no bar.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SEOUL = "Asia/Seoul"
NEW_YORK = "America/New_York"

# Regular session close, exchange-local time, for the supported listings.
SESSION_CLOSE = {SEOUL: time(15, 30), NEW_YORK: time(16, 0)}
# An unknown exchange is assumed to close late rather than risk adopting
# a possibly partial bar early.
DEFAULT_SESSION_CLOSE = time(16, 0)

def _zone(zone_name):
    try:
        return ZoneInfo(zone_name) if isinstance(zone_name, str) and zone_name else timezone.utc
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def session_close(zone_name) -> time:
    return SESSION_CLOSE.get(zone_name, DEFAULT_SESSION_CLOSE)


def local_now(zone_name, now=None) -> datetime:
    """``now`` (epoch seconds, aware datetime, or None for the clock) in the zone."""
    if now is None:
        moment = datetime.now(timezone.utc)
    elif isinstance(now, datetime):
        moment = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    else:
        moment = datetime.fromtimestamp(float(now), timezone.utc)
    return moment.astimezone(_zone(zone_name))


def last_completed_session(zone_name, now=None) -> date:
    """Latest session date whose regular close has passed in the exchange zone.

    Bars dated on or before this date are completed sessions; anything
    later is the still-open session or a future-dated data error.
    """
    local = local_now(zone_name, now)
    day = local.date()
    if local.time() < session_close(zone_name):
        day -= timedelta(days=1)
    while day.weekday() >= 5:  # supported listings trade Monday-Friday
        day -= timedelta(days=1)
    return day


def current_session(zone_name, now=None):
    """Today's session date while it may still be incomplete, else ``None``.

    A weekday before the regular close. Exchange holidays are unknown
    here, so this may name a holiday; callers use it only to label a
    bar that actually exists for that date.
    """
    local = local_now(zone_name, now)
    if local.weekday() < 5 and local.time() < session_close(zone_name):
        return local.date()
    return None


def truncate_incomplete(series, zone_name, now=None):
    """Drop bars after the last completed session from a parsed series.

    Returns ``(series, partial_session_date_or_None)`` where the date is
    set only when a bar for the still-open session was actually present
    and dropped. The input dict is not mutated; aligned lists
    (``dates``/``closes``/``volumes``/``adjusted_closes``) stay aligned.
    """
    bound = last_completed_session(zone_name, now).isoformat()
    dates = series["dates"]
    keep = 0
    while keep < len(dates) and dates[keep] <= bound:
        keep += 1
    if keep == len(dates):
        return series, None
    partial = current_session(zone_name, now)
    partial = partial.isoformat() if partial is not None and partial.isoformat() in dates[keep:] else None
    trimmed = dict(series)
    for key in ("dates", "closes", "volumes", "adjusted_closes"):
        values = series.get(key)
        if isinstance(values, list):
            trimmed[key] = values[:keep]
    return trimmed, partial
