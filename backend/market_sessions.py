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

A short grace period after the regular close is part of the bound:
at the exact closing instant the final bar may not be published yet
(or may still be settling), so the session counts as completed only
``SESSION_CLOSE_GRACE_SECONDS`` after the close. A fetch inside the
grace window therefore still excludes that day's bar as partial, and
the first fetch after it adopts the final close.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SEOUL = "Asia/Seoul"
NEW_YORK = "America/New_York"
# Yahoo KRW=X labels each daily candle with the London calendar date.
# This is an FX observation day, not the London Stock Exchange session.
LONDON_FX = "Europe/London"

# Regular session close, exchange-local time, for the supported listings.
SESSION_CLOSE = {SEOUL: time(15, 30), NEW_YORK: time(16, 0)}
# An unknown exchange is assumed to close late rather than risk adopting
# a possibly partial bar early.
DEFAULT_SESSION_CLOSE = time(16, 0)
# Final bars are not reliably published at the closing instant itself.
SESSION_CLOSE_GRACE_SECONDS = 120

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


def _close_moment(zone_name, day) -> datetime:
    """Regular close of ``day`` plus the publication grace, in the zone."""
    # FX has no equity exchange closing bell. A London-dated Yahoo daily
    # bar may continue changing after the US stock-market close. Wait
    # conservatively until its entire London calendar day has elapsed,
    # then apply the same publication grace. Combining in the zone keeps
    # the day boundary correct across British summer/winter time.
    if zone_name == LONDON_FX:
        close = datetime.combine(day + timedelta(days=1), time.min, _zone(zone_name))
    else:
        close = datetime.combine(day, session_close(zone_name), _zone(zone_name))
    return close + timedelta(seconds=SESSION_CLOSE_GRACE_SECONDS)


def session_close_epoch(zone_name, day) -> float:
    """Epoch when ``day``'s session counts as completed (close + grace)."""
    if isinstance(day, str):
        day = date.fromisoformat(day)
    return _close_moment(zone_name, day).timestamp()


def last_completed_session(zone_name, now=None) -> date:
    """Latest session date whose regular close has passed in the exchange zone.

    Bars dated on or before this date are completed sessions; anything
    later is the still-open session or a future-dated data error. The
    close must have passed by the grace period, not just been reached.
    """
    local = local_now(zone_name, now)
    day = local.date()
    # In FX's midnight grace window both today's and yesterday's
    # business-day candles can be unfinished. Walk past *all* such days.
    while day.weekday() >= 5 or local < _close_moment(zone_name, day):
        day -= timedelta(days=1)
    return day


# A completed-close fallback counts as *current* (informational, not a
# partial-collection gap) only when it is the freshest close that can
# exist: either its session is the last completed session itself, or
# the series was (re)fetched well after that session's close and still
# ends earlier -- the bound day then had no bar to publish (exchange
# holiday or a halt), which is indistinguishable without a calendar.
# The publication lag keeps a fetch minutes after the close, when the
# final bar may simply not be published yet, from claiming the older
# close is current. The weekday-gap cap keeps a provider data hole
# (several missing sessions in a row) partial even when refetched:
# three weekdays is the longest regular holiday stretch on the
# supported exchanges (e.g. Seollal/Chuseok, or Christmas plus the
# following weekend sessions), so a close four or more weekdays
# behind the bound is a missing-data hole, not a holiday. The same
# cap judges the ECB daily reference rate. Anything older is still
# usable as a disclosed reference within the callers' 7-day window,
# but it stays a partial-collection reason.
COMPLETED_CLOSE_PUBLICATION_LAG_SECONDS = 1800
COMPLETED_CLOSE_MAX_WEEKDAY_GAP = 3


def _weekday_gap(start, end):
    """Weekdays in (start, end]; 0 when start >= end."""
    gap = 0
    day = start
    while day < end:
        day += timedelta(days=1)
        if day.weekday() < 5:
            gap += 1
    return gap


def completed_close_is_current(session_date, zone_name, fetched_at_epoch,
                               now_epoch=None, *, prompt_publication=True):
    """True when a completed daily close is the freshest obtainable.

    ``session_date`` is the close's session (date or ISO string),
    ``fetched_at_epoch`` when the series carrying it was collected
    (cache collection time or the live fetch time). A future session
    is never current. See the constants above for the rule.
    ``prompt_publication=False`` is for providers whose release lag is
    measured in days (FRED H.10): a refetch ending before the bound
    there proves nothing about newer fixings, so only the bound
    session itself counts as current.
    """
    try:
        day = (session_date if isinstance(session_date, date)
               else date.fromisoformat(str(session_date)))
    except ValueError:
        return False
    bound = last_completed_session(zone_name, now_epoch)
    if day > bound or day.weekday() >= 5:
        return False
    if day == bound:
        return True
    if not prompt_publication:
        return False
    if _weekday_gap(day, bound) > COMPLETED_CLOSE_MAX_WEEKDAY_GAP:
        return False
    if not isinstance(fetched_at_epoch, (int, float)) \
            or isinstance(fetched_at_epoch, bool):
        return False
    return float(fetched_at_epoch) >= (
        session_close_epoch(zone_name, bound)
        + COMPLETED_CLOSE_PUBLICATION_LAG_SECONDS)


def current_session(zone_name, now=None):
    """Today's session date while it may still be incomplete, else ``None``.

    A weekday before the regular close. Exchange holidays are unknown
    here, so this may name a holiday; callers use it only to label a
    bar that actually exists for that date.
    """
    local = local_now(zone_name, now)
    if local.weekday() < 5 and local < _close_moment(zone_name, local.date()):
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
    if partial is None and zone_name == LONDON_FX:
        # The previous FX day may still be in its grace window even
        # when the provider has not sent today's bar (e.g. Saturday).
        # Do not mislabel a future-dated or weekend bar as unfinished.
        local = local_now(zone_name, now)
        yesterday = local.date() - timedelta(days=1)
        if (yesterday.weekday() < 5 and local < _close_moment(zone_name, yesterday)
                and yesterday.isoformat() in dates[keep:]):
            partial = yesterday.isoformat()
    trimmed = dict(series)
    for key in ("dates", "closes", "volumes", "adjusted_closes"):
        values = series.get(key)
        if isinstance(values, list):
            trimmed[key] = values[:keep]
    return trimmed, partial
