"""Decide what a refresh re-imports so the running sum never breaks.

Kept free of Home Assistant imports so ``tools/test_parsing.py`` can check it
without an HA install. The coordinator does the recorder I/O and asks this
module what to make of the answers.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import date, datetime, tzinfo
from typing import NamedTuple


class LastStatistic(NamedTuple):
    """The newest stored row of one statistic."""

    start: datetime
    sum: float | None


def refresh_window_days(
    today: date,
    days: int,
    last_start: datetime | None,
    max_days: int,
    site_tz: tzinfo,
) -> int:
    """Return how many days before ``today`` the refresh should start.

    ``days`` is the usual window and ``last_start`` the start of the newest
    stored statistic. After downtime longer than the window the gap would
    otherwise never be imported, so reach back to that statistic's day in
    ``site_tz``, but no further than ``max_days``. An older gap stays empty;
    the baseline still carries the sum across it.
    """
    if last_start is None:
        return days
    gap = (today - last_start.astimezone(site_tz).date()).days
    return max(days, min(gap, max_days))


def unsettled_window_days(
    today: date,
    lookback_days: int,
    revision_days: int,
    settled: Collection[date],
    newest_complete: date | None,
) -> int:
    """Return how many days before ``today`` a routine refresh must re-fetch.

    A day is settled once a fetch found it complete with no estimated hours;
    days older than ``revision_days`` that are settled are not fetched again.
    The window still has to be contiguous up to today, since the sums are
    recomputed from its first hour, so it starts at the oldest unsettled day
    in the last ``lookback_days``. It also keeps the newest complete day, which
    the last-full-day sensors are computed from. Never longer than
    ``lookback_days``.
    """
    days = min(revision_days, lookback_days)
    for offset in range(lookback_days, days, -1):
        if date.fromordinal(today.toordinal() - offset) not in settled:
            days = offset
            break
    if newest_complete is not None:
        days = max(days, min((today - newest_complete).days, lookback_days))
    return days


def baseline_from_last(
    first_hour: datetime, last: LastStatistic | None
) -> float | None:
    """Return the sum the window continues from, or None to look it up.

    If the newest stored row ends before ``first_hour`` its sum is the
    baseline, however old it is, so a long outage never resets the total. If it
    overlaps the window its sum already counts window hours, and the caller
    must find the row just before ``first_hour`` instead. A row without a sum
    is looked up too: taking it as zero would be exactly the reset to avoid.
    """
    if last is None:
        return 0.0
    if last.start < first_hour and last.sum is not None:
        return float(last.sum)
    return None
