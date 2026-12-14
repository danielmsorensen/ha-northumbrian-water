"""Offline checks for the response parsing, using shapes captured from the site.

These need no credentials and no network access:

    python tools/test_parsing.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Self
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

import aiohttp
from _load_api import load_api, load_statistics_plan, load_usage

_api = load_api()
_plan = load_statistics_plan()
_usage = load_usage()
refresh_window_days = _plan.refresh_window_days
baseline_from_last = _plan.baseline_from_last
unsettled_window_days = _plan.unsettled_window_days
LastStatistic = _plan.LastStatistic
NorthumbrianWaterClient = _api.NorthumbrianWaterClient
NWLConnectionError = _api.NWLConnectionError
NWLAuthError = _api.NWLAuthError
NWLAccountLockedError = _api.NWLAccountLockedError
NWLAccountLockedWebsiteError = _api.NWLAccountLockedWebsiteError
_decode_jwt_expiry = _api._decode_jwt_expiry
_is_unauthorized = _api._is_unauthorized
_loads = _api._loads
parse_period_usage = _api.parse_period_usage
select_period = _api.select_period
classify_account = _api.classify_account
unsupported_reason = _api.unsupported_reason

parse_account_info = _api.parse_account_info
parse_meter_reading = _api.parse_meter_reading
parse_supply_incidents = _api.parse_supply_incidents
parse_verification_token = _api.parse_verification_token
parse_transactions = _api.parse_transactions
parse_payment_plan = _api.parse_payment_plan
last_payment = _api.last_payment
NWLApiError = _api.NWLApiError
full_day_hours = _api.full_day_hours
parse_login_refusal = _api.parse_login_refusal
LoginRefusal = _api.LoginRefusal

LONDON = ZoneInfo("Europe/London")
FAILURES: list[str] = []


def check(name: str, actual: object, expected: object) -> None:
    if actual == expected:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name}: expected {expected!r}, got {actual!r}")
        FAILURES.append(name)


def test_hourly_summer() -> None:
    """A normal BST day: the portal's end-of-hour becomes a start-of-hour."""
    print("hourly readings, British Summer Time")
    payload = [
        {
            "Date": f"2026-08-14T{hour:02d}:00:00",
            "MonetaryValue": 0.07,
            "Key": "12:00 AM|1:00 AM",
            "LitreValue": hour,
            "ReadingType": 1,
            "Status": None,
        }
        for hour in range(1, 24)
    ] + [
        {
            "Date": "2026-08-15T00:00:00",
            "MonetaryValue": 0.0,
            "Key": "11:00 PM|12:00 AM",
            "LitreValue": 24,
            "ReadingType": 1,
            "Status": None,
        }
    ]

    readings = NorthumbrianWaterClient._parse_hourly(payload, date(2026, 8, 14))
    check("count", len(readings), 24)
    # The first entry ends at 01:00 local, so it covers midnight to 01:00, which
    # is 23:00 UTC the previous day during BST.
    check("first start", readings[0].start, datetime(2026, 8, 13, 23, 0, tzinfo=UTC))
    check("first local hour", readings[0].start.astimezone(LONDON).hour, 0)
    check("last start", readings[-1].start, datetime(2026, 8, 14, 22, 0, tzinfo=UTC))
    check("last local hour", readings[-1].start.astimezone(LONDON).hour, 23)
    check("hours are contiguous", len({r.start for r in readings}), 24)
    check("total litres", sum(r.litres for r in readings), sum(range(1, 25)))
    check("none estimated", any(r.estimated for r in readings), False)


def test_hourly_dst_autumn() -> None:
    """The autumn clock change, as the portal really reports it.

    On 2025-10-26 the UK went back an hour at 02:00 BST, so the local day was
    25 hours long -- but the portal returned only 24 rows, stamped 01:00 through
    to 00:00 the next day with no repeat. It publishes nothing for the repeated
    01:00-02:00 hour, so the correct result is 24 readings with a one hour gap
    rather than an invented 25th.

    This shape was taken from the live API, not assumed: an earlier version of
    this test fabricated a duplicated 02:00 stamp and asserted 25 readings, a
    day the portal never produces.
    """
    print("hourly readings, autumn clock change (real shape: 24 rows, 25h day)")
    stamps = [f"2025-10-26T{h:02d}:00:00" for h in range(1, 24)]
    payload = [
        {"Date": stamp, "LitreValue": 10, "MonetaryValue": 0.0, "ReadingType": 1}
        for stamp in stamps
    ] + [{"Date": "2025-10-27T00:00:00", "LitreValue": 10, "ReadingType": 1}]

    readings = NorthumbrianWaterClient._parse_hourly(payload, date(2025, 10, 26))
    check("count", len(readings), 24)
    check("distinct UTC hours", len({r.start for r in readings}), 24)
    check("no litres lost", sum(r.litres for r in readings), 240)
    # Local midnight BST is 23:00 UTC the day before.
    check("first start", readings[0].start, datetime(2025, 10, 25, 23, 0, tzinfo=UTC))
    check("first local hour", readings[0].start.astimezone(LONDON).hour, 0)
    check("last local hour", readings[-1].start.astimezone(LONDON).hour, 23)
    # The hour the portal omitted leaves exactly one gap, and nothing overlaps.
    starts = sorted(r.start for r in readings)
    gaps = [(b - a).total_seconds() / 3600 - 1 for a, b in pairwise(starts)]
    check("no overlapping hours", all(g >= 0 for g in gaps), True)
    check("exactly one missing hour", sum(gaps), 1)


def test_hourly_dst_autumn_duplicate_stamp() -> None:
    """A duplicated stamp must not collapse two hours into one.

    The portal has not been seen to do this -- it sends 24 rows for the 25 hour
    day -- but if it ever sent both halves of the repeated hour, the duplicate
    would be **01:00**, not 02:00:

        01:00-02:00 BST ends at 00:00 UTC, where the clock reads 01:00 BST
        01:00-02:00 GMT ends at 01:00 UTC, where the clock reads 01:00 GMT

    Both stamp as "01:00", and that is the genuinely ambiguous wall-clock hour,
    so ``fold`` can separate them. 02:00 is not ambiguous: the instant the clock
    reached 02:00 BST it became 01:00 GMT.
    """
    print("hourly readings, duplicated stamp (defensive)")
    stamps = ["01:00", "01:00"] + [f"{h:02d}:00" for h in range(2, 24)]
    payload = [
        {"Date": f"2025-10-26T{stamp}:00", "LitreValue": 10, "ReadingType": 1}
        for stamp in stamps
    ] + [{"Date": "2025-10-27T00:00:00", "LitreValue": 10, "ReadingType": 1}]

    readings = NorthumbrianWaterClient._parse_hourly(payload, date(2025, 10, 26))
    check("count", len(readings), 25)
    check("distinct UTC hours", len({r.start for r in readings}), 25)
    check("no litres lost", sum(r.litres for r in readings), 250)
    starts = [r.start for r in readings]
    check(
        "hours are contiguous",
        starts == [starts[0] + timedelta(hours=i) for i in range(25)],
        True,
    )
    # The two halves of the repeated hour land an hour apart, not on top of each
    # other, and the day still starts at local midnight.
    check("first start", starts[0], datetime(2025, 10, 25, 23, 0, tzinfo=UTC))
    check(
        "repeated hour, first half", starts[1], datetime(2025, 10, 26, 0, 0, tzinfo=UTC)
    )
    check(
        "repeated hour, second half",
        starts[2],
        datetime(2025, 10, 26, 1, 0, tzinfo=UTC),
    )


def test_hourly_dst_spring() -> None:
    """The spring clock change, as the portal really reports it.

    On 2026-03-29 the UK jumped from 01:00 GMT to 02:00 BST, so the local day
    was 23 hours. The portal's first row is stamped **02:00**, not 01:00: the
    hour 00:00-01:00 GMT ends at the instant the clock reads 02:00 BST.

    That stamp is why the interval end has to be resolved to an instant before
    an hour is subtracted. Taking the hour off the wall clock first asks for
    01:00 local, which did not occur that day, putting every reading an hour
    late and cascading collisions into the 30th. This shape came from the live
    API; an earlier version of this test assumed a 01:00 first stamp and so
    passed while the real day was broken.
    """
    print("hourly readings, spring clock change (real shape: 23 rows, 23h day)")
    stamps = [f"2026-03-29T{h:02d}:00:00" for h in range(2, 24)]
    payload = [
        {"Date": stamp, "LitreValue": 10, "ReadingType": 1} for stamp in stamps
    ] + [{"Date": "2026-03-30T00:00:00", "LitreValue": 10, "ReadingType": 1}]

    readings = NorthumbrianWaterClient._parse_hourly(payload, date(2026, 3, 29))
    check("count", len(readings), 23)
    check("distinct UTC hours", len({r.start for r in readings}), 23)
    check("no litres lost", sum(r.litres for r in readings), 230)
    # The day starts at local midnight in GMT, which is midnight UTC.
    check("first start", readings[0].start, datetime(2026, 3, 29, 0, 0, tzinfo=UTC))
    check("first local hour", readings[0].start.astimezone(LONDON).hour, 0)
    # The last hour must stay inside the 29th, not spill into the 30th.
    check("last start", readings[-1].start, datetime(2026, 3, 29, 22, 0, tzinfo=UTC))
    check("last local hour", readings[-1].start.astimezone(LONDON).hour, 23)
    check(
        "last reading is still the 29th locally",
        readings[-1].start.astimezone(LONDON).date(),
        date(2026, 3, 29),
    )
    starts = [r.start for r in readings]
    check(
        "hours are contiguous",
        starts == [starts[0] + timedelta(hours=i) for i in range(23)],
        True,
    )


def test_estimated_flag() -> None:
    print("estimated readings")
    payload = [
        {"Date": "2026-08-14T01:00:00", "LitreValue": 5, "ReadingType": 1},
        {"Date": "2026-08-14T02:00:00", "LitreValue": 5, "ReadingType": 2},
    ]
    readings = NorthumbrianWaterClient._parse_hourly(payload, date(2026, 8, 14))
    check("actual not flagged", readings[0].estimated, False)
    check("estimate flagged", readings[1].estimated, True)


def test_reading_type_unparseable() -> None:
    """An odd ReadingType must not fail the whole day."""
    print("unparseable ReadingType")
    payload = [
        {"Date": "2026-08-14T01:00:00", "LitreValue": 5, "ReadingType": "1"},
        {"Date": "2026-08-14T02:00:00", "LitreValue": 5, "ReadingType": "E"},
        {"Date": "2026-08-14T03:00:00", "LitreValue": 5, "ReadingType": {}},
        {"Date": "2026-08-14T04:00:00", "LitreValue": 5, "ReadingType": None},
        {"Date": "2026-08-14T05:00:00", "LitreValue": 5},
    ]
    readings = NorthumbrianWaterClient._parse_hourly(payload, date(2026, 8, 14))
    check("no rows lost", len(readings), 5)
    check(
        "flags",
        [r.estimated for r in readings],
        [False, True, True, False, False],
    )


def test_full_day_hours() -> None:
    """Rows a complete local day has, so the 23 hour day still counts."""
    print("full day length")
    check("normal day", full_day_hours(date(2026, 8, 14)), 24)
    check("winter day", full_day_hours(date(2026, 1, 14)), 24)
    check("spring forward", full_day_hours(date(2026, 3, 29)), 23)
    # 25 hours long, but the portal publishes only 24 rows for it.
    check("autumn back", full_day_hours(date(2025, 10, 26)), 24)
    check("day before spring", full_day_hours(date(2026, 3, 28)), 24)
    check("day after spring", full_day_hours(date(2026, 3, 30)), 24)

    # The real spring-forward shape must count as a complete day.
    stamps = [f"2026-03-29T{h:02d}:00:00" for h in range(2, 24)]
    payload = [
        {"Date": stamp, "LitreValue": 10, "ReadingType": 1} for stamp in stamps
    ] + [{"Date": "2026-03-30T00:00:00", "LitreValue": 10, "ReadingType": 1}]
    readings = NorthumbrianWaterClient._parse_hourly(payload, date(2026, 3, 29))
    on_day = [
        r for r in readings if r.start.astimezone(LONDON).date() == date(2026, 3, 29)
    ]
    check(
        "spring day is complete",
        len(on_day) >= full_day_hours(date(2026, 3, 29)),
        True,
    )
    # ...and the real autumn shape too.
    stamps = [f"2025-10-26T{h:02d}:00:00" for h in range(1, 24)]
    payload = [
        {"Date": stamp, "LitreValue": 10, "ReadingType": 1} for stamp in stamps
    ] + [{"Date": "2025-10-27T00:00:00", "LitreValue": 10, "ReadingType": 1}]
    readings = NorthumbrianWaterClient._parse_hourly(payload, date(2025, 10, 26))
    on_day = [
        r for r in readings if r.start.astimezone(LONDON).date() == date(2025, 10, 26)
    ]
    check(
        "autumn day is complete",
        len(on_day) >= full_day_hours(date(2025, 10, 26)),
        True,
    )


def test_unauthorized_marker() -> None:
    """The live shape returned when the Id_token has expired."""
    print("in-band Unauthorized detection")
    expired = [
        {
            "Date": None,
            "MonetaryValue": 0.0,
            "Key": None,
            "LitreValue": 0,
            "ReadingType": 0,
            "Status": {"Code": "Unauthorized", "Message": None},
        }
    ]
    check("expired detected", _is_unauthorized(expired), True)
    check(
        "good payload not flagged",
        _is_unauthorized([{"Date": "2026-08-14T01:00:00", "Status": None}]),
        False,
    )
    check("empty list not flagged", _is_unauthorized([]), False)
    check(
        "unauthorized yields no readings",
        NorthumbrianWaterClient._parse_hourly(expired, date(2026, 8, 14)),
        [],
    )


def test_loads_unwraps_double_encoding() -> None:
    print("response decoding")
    check("plain array", _loads('[{"LitreValue": 1}]'), [{"LitreValue": 1}])
    check("double encoded", _loads('"[{\\"LitreValue\\": 1}]"'), [{"LitreValue": 1}])
    check("object", _loads('{"Id_token": "x"}'), {"Id_token": "x"})


def test_jwt_expiry() -> None:
    print("JWT expiry parsing")
    # {"exp": 1787187960} with the signature dropped; only the claim is read.
    token = "eyJhbGciOiJSUzI1NiJ9.eyJleHAiOjE3ODcxODc5NjB9.sig"
    check(
        "exp decoded",
        _decode_jwt_expiry(token),
        datetime.fromtimestamp(1787187960, tz=UTC),
    )
    check("garbage tolerated", _decode_jwt_expiry("not-a-jwt"), None)


def test_malformed_entries_skipped() -> None:
    print("malformed entries")
    payload = [
        {"Date": None, "LitreValue": 5},
        {"Date": "2026-08-14T01:00:00", "LitreValue": None},
        {"Date": "nonsense", "LitreValue": 5},
        {"Date": "2026-08-14T02:00:00", "LitreValue": 7, "ReadingType": 1},
    ]
    readings = NorthumbrianWaterClient._parse_hourly(payload, date(2026, 8, 14))
    check("only the valid row survives", len(readings), 1)
    check("value kept", readings[0].litres, 7.0)
    check(
        "non-list payload",
        NorthumbrianWaterClient._parse_hourly({}, date(2026, 8, 14)),
        [],
    )


def test_alert_status() -> None:
    """GetSmartMeterAlertStatus. The site reads 0 as a leak, 1 as high usage."""
    print("smart meter alert status")
    parse = _api.parse_alert_status
    # Captured from the live site on an account with no active alerts.
    none_active = parse({"usageAlertState": [], "Status": None})
    check("no alerts: leak off", none_active.leak, False)
    check("no alerts: high usage off", none_active.high_usage, False)
    check("no alerts: no codes", none_active.codes, ())

    leak = parse({"usageAlertState": [0], "Status": None})
    check("leak: leak on", leak.leak, True)
    check("leak: high usage off", leak.high_usage, False)

    high = parse({"usageAlertState": [1], "Status": None})
    check("high usage: leak off", high.leak, False)
    check("high usage: high usage on", high.high_usage, True)

    both = parse({"usageAlertState": [1, 0], "Status": None})
    check("both: leak on", both.leak, True)
    check("both: high usage on", both.high_usage, True)
    check("both: codes kept", both.codes, (1, 0))

    # The site compares with ==, so a code sent as a string still counts.
    check("string code", parse({"usageAlertState": ["0"]}).leak, True)
    check("junk codes dropped", parse({"usageAlertState": [None, "x", 1]}).codes, (1,))
    check("unknown code kept", parse({"usageAlertState": [7]}).codes, (7,))
    # int() would truncate 0.5 to a leak; the site's == would not match it.
    check("fraction dropped", parse({"usageAlertState": [0.5]}).codes, ())
    check("whole float kept", parse({"usageAlertState": [1.0]}).codes, (1,))
    check("huge number dropped", parse({"usageAlertState": [1e400]}).codes, ())
    check(
        "double encoded",
        parse(_loads('"{\\"usageAlertState\\":[0],\\"Status\\":null}"')).leak,
        True,
    )
    # A failed call must never read as "no alerts".
    stale = {"usageAlertState": None, "Status": {"Code": "Unauthorized"}}
    check("stale token detected", _is_unauthorized(stale), True)
    check(
        "captured body not flagged",
        _is_unauthorized({"usageAlertState": [], "Status": None}),
        False,
    )
    for bad in (
        [],
        "nope",
        {"Status": None},
        {"usageAlertState": None, "Status": None},
        {"usageAlertState": [], "Status": {"Code": "Error"}},
    ):
        try:
            parse(bad)
        except _api.NWLApiError:
            check(f"unrecognised body {bad!r} rejected", True, True)
        else:
            check(f"unrecognised body {bad!r} rejected", False, True)


def test_account_start_date() -> None:
    """The alert call's StartDate is the account's start date."""
    print("account start date")
    parse = _api.parse_account_start_date
    # Field layout as the site caches it in localStorage accountDetailInfo.
    detail = {"accountField": {"startDateField": "2026-07-01T00:00:00"}}
    check("camel case", parse(detail), date(2026, 7, 1))
    check(
        "wrapped in accountDetailField",
        parse({"accountDetailField": detail}),
        date(2026, 7, 1),
    )
    check(
        "Pascal case",
        parse({"Account": {"StartDate": "2026-07-01T00:00:00"}}),
        date(2026, 7, 1),
    )
    check("missing", parse({"accountField": {}}), None)
    check("unparseable", parse({"accountField": {"startDateField": "soon"}}), None)
    check("not a dict", parse([]), None)


def _account_detail(**account: object) -> dict:
    """An ``accountDetailField`` in the shape GetAccountDetails returns."""
    return {
        "accountField": {
            "accountTypeField": 1,
            "smartMeterField": True,
            "smartMeterFieldSpecified": True,
            "ownerTypeField": 1,
            "customerClassField": "RES",
            **account,
        },
        "premiseField": {"measuredField": True},
        "metersField": [{"badgeNumberField": "12A345678", "smartStatusField": "COMM"}],
    }


def test_classify_account() -> None:
    """Account types the portal publishes no hourly usage for (issue #5)."""
    print("account classification")
    check("smart metered is supported", classify_account(_account_detail()), None)
    check(
        "no smart meter",
        classify_account(_account_detail(smartMeterField=False)),
        "no_smart_meter",
    )
    check(
        "closed account",
        classify_account(_account_detail(accountTypeField=3)),
        "account_closed",
    )
    check(
        "landlord by owner type",
        classify_account(_account_detail(ownerTypeField=6)),
        "landlord_account",
    )
    check(
        "scheduled landlord by customer class",
        classify_account(_account_detail(customerClassField="SCHED-L")),
        "landlord_account",
    )
    # A closed landlord account without a smart meter is reported as closed:
    # that is the reason the user can least do anything about.
    check(
        "closed outranks the rest",
        classify_account(
            _account_detail(accountTypeField=3, ownerTypeField=6, smartMeterField=False)
        ),
        "account_closed",
    )


def test_classify_account_lenient() -> None:
    """Only an explicit marker rejects an account; anything unclear is let in.

    No non-smart account's detail has been captured, so the field formats are
    taken from the site's JavaScript. Rejecting on a guess would lock out
    accounts that work today.
    """
    print("account classification, unclear fields")
    # .NET serialisers send false alongside FieldSpecified=false for "not set".
    check(
        "unspecified smart flag is not a 'no'",
        classify_account(
            _account_detail(smartMeterField=False, smartMeterFieldSpecified=False)
        ),
        None,
    )
    detail = _account_detail()
    del detail["accountField"]["smartMeterField"]
    check("missing smart flag", classify_account(detail), None)
    check(
        "no accountField at all",
        classify_account({"metersField": [{"badgeNumberField": "12A345678"}]}),
        None,
    )
    check(
        "unspecified flag sent as a string",
        classify_account(
            _account_detail(smartMeterField=False, smartMeterFieldSpecified="false")
        ),
        None,
    )
    detail = {"accountField": "x", "metersField": [{"badgeNumberField": "12A345678"}]}
    check("accountField not an object", classify_account(detail), None)
    check(
        "string smart flag",
        classify_account(_account_detail(smartMeterField="false")),
        "no_smart_meter",
    )
    check(
        "string account type",
        classify_account(_account_detail(accountTypeField="3")),
        "account_closed",
    )
    check(
        "string owner type",
        classify_account(_account_detail(ownerTypeField="6")),
        "landlord_account",
    )
    check(
        "customer class case and padding",
        classify_account(_account_detail(customerClassField=" sched-l ")),
        "landlord_account",
    )
    check(
        "summonsed account is still supported",
        classify_account(_account_detail(accountTypeField=2)),
        None,
    )


def test_classify_account_without_meter() -> None:
    """Unmetered properties (issue #5) may simply list no meter at all."""
    print("account classification, no meter listed")
    detail = _account_detail()
    detail["metersField"] = []
    check("empty meter list", classify_account(detail), "no_smart_meter")
    del detail["metersField"]
    check("no meter list", classify_account(detail), "no_smart_meter")
    detail["metersField"] = [{"badgeNumberField": " "}, "junk"]
    check("no meter with a serial", classify_account(detail), "no_smart_meter")
    detail = _account_detail()
    detail["Meters"] = [{"BadgeNumber": "12A345678"}]
    del detail["metersField"]
    check("PascalCase meter list", classify_account(detail), None)


def test_unsupported_reason() -> None:
    """What setup says when no account on the login can be imported."""
    print("reason shown when nothing can be imported")
    check(
        "one reason is named", unsupported_reason(["account_closed"]), "account_closed"
    )
    check(
        "the same reason twice is still named",
        unsupported_reason(["no_smart_meter", "no_smart_meter"]),
        "no_smart_meter",
    )
    check(
        "mixed reasons fall back to the general one",
        unsupported_reason(["no_smart_meter", "landlord_account"]),
        "no_supported_meter",
    )
    # Accounts the portal sent in an unreadable shape give no reason. Telling
    # the user they have no smart meter would then be a guess.
    check("no reasons at all", unsupported_reason([]), None)


def test_window_reaches_back_to_last_statistic() -> None:
    """After downtime the window reopens at the last stored hour (capped)."""
    print("refresh window after downtime")
    today = date(2026, 8, 20)
    check("nothing stored yet", refresh_window_days(today, 10, None, 90, LONDON), 10)
    check(
        "last statistic inside the window",
        refresh_window_days(
            today, 10, datetime(2026, 8, 15, 12, tzinfo=UTC), 90, LONDON
        ),
        10,
    )
    check(
        "15 days down with a 10 day lookback",
        refresh_window_days(
            today, 10, datetime(2026, 8, 5, 12, tzinfo=UTC), 90, LONDON
        ),
        15,
    )
    # 23:00 UTC on 31 July is midnight on 1 August in BST, so that is the day
    # to re-import from.
    check(
        "gap measured in UK local days",
        refresh_window_days(
            today, 10, datetime(2026, 7, 31, 23, tzinfo=UTC), 90, LONDON
        ),
        19,
    )
    check(
        "long downtime is capped",
        refresh_window_days(today, 10, datetime(2026, 1, 1, tzinfo=UTC), 90, LONDON),
        90,
    )
    check(
        "cap never shrinks the configured window",
        refresh_window_days(today, 30, datetime(2026, 8, 19, tzinfo=UTC), 20, LONDON),
        30,
    )


def test_unsettled_window() -> None:
    """Routine refreshes skip days already complete with actual reads."""
    print("routine window skips settled days")
    today = date(2026, 1, 20)

    def ago(*offsets: int) -> set[date]:
        return {today - timedelta(days=offset) for offset in offsets}

    settled = ago(*range(2, 31))
    newest = today - timedelta(days=2)
    check(
        "all settled: only the revision days",
        unsettled_window_days(today, 10, 3, settled, newest),
        3,
    )
    check(
        "estimated or partial day 7 is fetched again",
        unsettled_window_days(today, 10, 3, settled - ago(7), newest),
        7,
    )
    check(
        "oldest unsettled day decides",
        unsettled_window_days(today, 10, 3, settled - ago(5, 9), newest),
        9,
    )
    check(
        "unsettled day past the lookback is left",
        unsettled_window_days(today, 10, 3, settled - ago(12), newest),
        3,
    )
    check(
        "nothing known (after a restart): whole lookback",
        unsettled_window_days(today, 10, 3, set(), None),
        10,
    )
    check(
        "lookback below the revision days caps it",
        unsettled_window_days(today, 2, 3, settled, newest),
        2,
    )
    # The portal stalled: the newest complete day is a week old and the days
    # since are empty, so those are fetched anyway; it is kept too.
    check(
        "keeps the newest complete day",
        unsettled_window_days(
            today, 10, 3, ago(*range(7, 31)), today - timedelta(days=7)
        ),
        7,
    )
    check(
        "newest complete day past the lookback is not reached for",
        unsettled_window_days(today, 10, 3, set(), today - timedelta(days=15)),
        10,
    )


def test_baseline_from_last_statistic() -> None:
    """The sum a re-import continues from, whatever the downtime was."""
    print("baseline sum")
    first_hour = datetime(2026, 8, 10, 23, tzinfo=UTC)
    check("first install starts at zero", baseline_from_last(first_hour, None), 0.0)
    # Downtime: everything stored ends before the window, so its newest sum is
    # exactly the total the window continues from, however long ago it was.
    check(
        "newest statistic before the window",
        baseline_from_last(
            first_hour, LastStatistic(datetime(2025, 1, 1, tzinfo=UTC), 51234.5)
        ),
        51234.5,
    )
    check(
        "hour just before the window",
        baseline_from_last(
            first_hour, LastStatistic(first_hour - timedelta(hours=1), 900.0)
        ),
        900.0,
    )
    # Routine refresh: stored hours overlap the window, so the newest sum
    # already includes window hours and the hour before has to be looked up.
    check(
        "overlap needs a lookup",
        baseline_from_last(first_hour, LastStatistic(first_hour, 1000.0)),
        None,
    )
    check(
        "newer statistic needs a lookup",
        baseline_from_last(
            first_hour, LastStatistic(first_hour + timedelta(days=3), 1000.0)
        ),
        None,
    )
    check(
        "a row without a sum is looked up, not taken as zero",
        baseline_from_last(
            first_hour, LastStatistic(datetime(2025, 1, 1, tzinfo=UTC), None)
        ),
        None,
    )


def _account_detail_body(**overrides: dict) -> dict:
    """A GetAccountDetails body in the live shape, values invented.

    Captured 2026-12-09: dates are naive ``T00:00:00`` stamps, amounts JSON
    numbers, and a negative ``AccountBalance`` is money in credit.
    """
    detail = {
        "Account": {
            "AccountType": 1,
            "LastBillPeriodStart": "2026-04-01T00:00:00",
            "LastBillPeriodEnd": "2026-09-30T00:00:00",
            "LastBillAmount": 212.34,
            "NextBillDueDate": "2027-03-15T00:00:00",
            "NumberOfOccupiers": 2,
            "SmartMeter": True,
            "StartDate": "2024-08-01T00:00:00",
        },
        "Meters": [
            {
                "BadgeNumber": "26LU000001",
                "MeterLocation": "Garden",
                "InternalExternal": "E",
                "LastRead": "0.123456",
                "smartPoint": "12345678",
                "smartStatus": "COMM",
                "meterInstalledDate": "2026-05-20T00:00:00",
                "smartStatusDate": "2026-06-02",
            }
        ],
        "Payment": {
            "AccountBalance": -23.45,
            "NextInstalmentAmount": 40,
            "NextInstalmentDate": "2026-12-31T00:00:00",
        },
        "Premise": {
            "Measured": True,
            "RateableValue": 321.0,
            # Invented; ZZ99 is the pseudo-postcode range, never a real place.
            "PropertyAddress": "1 Example Street, Sometown, ZZ99 9ZZ",
            "GisX": "412345",
            "GisY": "567890",
        },
    }
    for section, values in overrides.items():
        if values is None:
            detail.pop(section, None)
        elif section == "Meters":
            detail["Meters"] = [{**detail["Meters"][0], **values}]
        else:
            detail[section] = {**detail[section], **values}
    return {
        "statusField": {"codeField": "0", "messageField": "Success"},
        "accountDetailField": detail,
    }


def test_account_billing() -> None:
    print("account detail, billing")
    info = parse_account_info(_account_detail_body(), "26LU000001")
    # The portal's ledger sign is flipped: a credit reads as a positive balance.
    check("balance in credit is positive", info.balance, 23.45)
    check("next payment", info.next_payment_amount, 40.0)
    check("next payment date", info.next_payment_date, date(2026, 12, 31))
    check("last bill", info.last_bill_amount, 212.34)
    check("last bill start", info.last_bill_period_start, date(2026, 4, 1))
    check("last bill end", info.last_bill_period_end, date(2026, 9, 30))
    check("next bill date", info.next_bill_date, date(2027, 3, 15))

    owed = parse_account_info(
        _account_detail_body(Payment={"AccountBalance": 12.5}), "26LU000001"
    )
    check("balance owed is negative", owed.balance, -12.5)


def test_account_meter_status() -> None:
    print("account detail, meter status")
    info = parse_account_info(_account_detail_body(), "26LU000001")
    check("commissioned", info.meter_status, "commissioned")
    check("raw status kept", info.meter_status_raw, "COMM")
    check("status date without a time", info.meter_status_date, date(2026, 6, 2))
    check("installed date", info.meter_installed_date, date(2026, 5, 20))
    check("location", info.meter_location, "Garden")

    def status(raw: str, **meter: str) -> str | None:
        body = _account_detail_body(Meters={"smartStatus": raw, **meter})
        return parse_account_info(body, "26LU000001").meter_status

    check("PEND is pending", status("PEND"), "pending")
    # The site treats a smart point with no status as "no smart status".
    check("blank status is none", status(""), "none")
    check("blank status, no smart point", status("", smartPoint=""), "none")
    check("unknown code is unknown", status("XYZ"), None)

    other = parse_account_info(_account_detail_body(), "26LU999999")
    check("other meter's serial gives no status", other.meter_status, None)
    check("other meter's serial keeps billing", other.balance, 23.45)


def test_account_household() -> None:
    print("account detail, billing basis and household")
    info = parse_account_info(_account_detail_body(), "26LU000001")
    check("metered", info.metered, True)
    check("rateable value", info.rateable_value, 321.0)
    check("occupiers", info.occupiers, 2)

    unmetered = parse_account_info(
        _account_detail_body(Premise={"Measured": "false"}), "26LU000001"
    )
    check("unmetered, sent as text", unmetered.metered, False)
    bare = parse_account_info(_account_detail_body(Premise=None), "26LU000001")
    check("no premise, basis unknown", bare.metered, None)


def test_account_errors_and_casing() -> None:
    print("account detail, failures and field casing")

    def raises(payload: object) -> bool:
        try:
            parse_account_info(payload, "26LU000001")
        except NWLApiError:
            return True
        return False

    check("non-object body", raises([]), True)
    check("no account detail", raises({"statusField": {"codeField": "0"}}), True)
    failed = _account_detail_body()
    failed["statusField"] = {"codeField": "101", "messageField": "No account"}
    check("non-zero status code", raises(failed), True)

    # The same record, as the endpoint's camel-cased twin fields.
    body = {
        "accountDetailField": {
            "accountField": {"nextBillDueDateField": "2027-03-15T00:00:00"},
            "metersField": [
                {"badgeNumberField": "26LU000001", "smartStatusField": "PEND"}
            ],
            "paymentField": {
                "accountBalanceField": "5.00",
                "nextInstalmentDateField": "0001-01-01T00:00:00",
            },
            "premiseField": {"measuredField": True},
        }
    }
    info = parse_account_info(body, "26LU000001")
    check("Field casing, date", info.next_bill_date, date(2027, 3, 15))
    check("Field casing, status", info.meter_status, "pending")
    check("numeric string balance", info.balance, -5.0)
    check(".NET unset date is missing", info.next_payment_date, None)
    check("Field casing, basis", info.metered, True)
    unwrapped = parse_account_info(
        _account_detail_body()["accountDetailField"], "26LU000001"
    )
    check("unwrapped detail", unwrapped.balance, 23.45)


def _mdm_row(day: int, read: int, read_type: str = "60") -> dict:
    """One GetMDMMeterReads row in the live shape, values invented."""
    stamp = f"2026-12-{day:02d}"
    return {
        "meterReadRowNum": "1",
        "startDate": f"{stamp}T00:00:00",
        "startTime": f"{stamp}T00:00:00",
        "startDateTime": f"{stamp}T00:00:00Z",
        "endDateTime": f"{stamp}T00:00:00Z",
        "read": read,
        "readType": read_type,
    }


def _mdm_body(rows: list) -> dict:
    return {
        "processResponse": {
            "spId": "123456",
            "mrId": "26LU000001",
            "meterReads": rows,
            "Status": {"Code": "0", "Message": "Success"},
        }
    }


def test_meter_reading() -> None:
    """Captured 2026-12-09: daily integer m3 reads, newest first."""
    print("meter register reading")
    reading = parse_meter_reading(
        _mdm_body([_mdm_row(9, 8, "35"), _mdm_row(8, 7), _mdm_row(7, 7)])
    )
    check("newest read", reading.cubic_metres, 8.0)
    check("its time", reading.read_time, datetime(2026, 12, 9, tzinfo=UTC))
    check("its read type", reading.read_type, "35")

    shuffled = parse_meter_reading(_mdm_body([_mdm_row(7, 7), _mdm_row(9, 8)]))
    check("newest wins whatever the order", shuffled.cubic_metres, 8.0)
    check("no reads in the window", parse_meter_reading(_mdm_body([])), None)


def test_meter_reading_failures() -> None:
    print("meter register reading, failures")

    def raises(payload: object) -> bool:
        try:
            parse_meter_reading(payload)
        except NWLApiError:
            return True
        return False

    check("non-object body", raises([]), True)
    check("no processResponse", raises({"Status": None}), True)
    failed = _mdm_body([_mdm_row(9, 8)])
    failed["processResponse"]["Status"] = {"Code": "500", "Message": "Error"}
    check("non-zero status code", raises(failed), True)

    bad_rows = [
        "nonsense",
        {**_mdm_row(10, 9), "read": None},
        {**_mdm_row(10, 9), "startDateTime": "garbage"},
        {**_mdm_row(10, 9), "read": True},
        _mdm_row(8, 7),
    ]
    reading = parse_meter_reading(_mdm_body(bad_rows))
    check("malformed rows skipped", reading.cubic_metres, 7.0)


class _FakeResponse:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self._body = body

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def text(self) -> str:
        return self._body

    async def read(self) -> bytes:
        return self._body.encode()


class _FakeSession:
    """Raises ``error`` on request, or answers with ``response``."""

    cookie_jar = ()

    def __init__(
        self, error: Exception | None = None, response: _FakeResponse | None = None
    ) -> None:
        self._error = error
        self._response = response

    def request(self, *args: object, **kwargs: object) -> _FakeResponse:
        if self._error is not None:
            raise self._error
        assert self._response is not None
        return self._response

    def get(self, *args: object, **kwargs: object) -> _FakeResponse:
        """The page load that primes the session before a login."""
        return _FakeResponse(200, "<html></html>")


def _request_error(session: _FakeSession) -> Exception | None:
    client = NorthumbrianWaterClient(session, "user@example.invalid", "x")
    try:
        asyncio.run(client._request_text("GET", "/api/Test"))
    except Exception as err:  # noqa: BLE001 - the type is what is checked
        return err
    return None


def test_connection_errors() -> None:
    """Timeouts and connection failures are told apart from portal faults."""
    print("connection errors")
    for name, error in (
        ("timeout", TimeoutError()),
        ("connection", aiohttp.ClientConnectionError("refused")),
    ):
        err = _request_error(_FakeSession(error=error))
        check(f"{name} is NWLConnectionError", type(err), NWLConnectionError)
        check(f"{name} is still NWLApiError", isinstance(err, NWLApiError), True)
    err = _request_error(_FakeSession(response=_FakeResponse(500, "boom")))
    check("HTTP 500 is NWLApiError", type(err), NWLApiError)


def test_period_usage() -> None:
    """Monthly and yearly buckets, from responses captured on 2026-12-09."""
    print("monthly and yearly totals")
    fixture_path = Path(__file__).resolve().parent / "fixtures" / "period_usage.json"
    fixtures = json.loads(fixture_path.read_text(encoding="utf-8"))

    monthly = parse_period_usage(fixtures["monthly_from_account_start"]["response"])
    check("one complete month", len(monthly), 1)
    check("bucket ends on the last day", monthly[0].end, date(2026, 11, 30))
    check("label is the portal key", monthly[0].label, "Nov")
    check("litres", monthly[0].litres, 5468.0)
    check("cost", monthly[0].cost, 17.65)
    check("month selected", select_period(monthly, 2026, 11), monthly[0])
    check("missing month is None", select_period(monthly, 2026, 10), None)
    check("other year is None", select_period(monthly, 2025, 11), None)
    check(
        "current month comes back as null",
        parse_period_usage(fixtures["monthly_current_month"]["response"]),
        [],
    )

    year = select_period(
        parse_period_usage(fixtures["yearly_from_account_start"]["response"]), 2026
    )
    month = select_period(
        parse_period_usage(fixtures["yearly_from_month_start"]["response"]), 2026
    )
    assert year is not None and month is not None
    check("yearly bucket ends 31 Dec", year.end, date(2026, 12, 31))
    # Yearly from the 1st of the month is this month so far: the year minus
    # the complete months, to the litre and the penny.
    check("month so far (litres)", month.litres, year.litres - monthly[0].litres)
    check("month so far (cost)", month.cost, round(year.cost - monthly[0].cost, 2))

    parsed = parse_period_usage(
        [
            {"Date": "2026-10-31T00:00:00", "LitreValue": 1, "MonetaryValue": None},
            {"Date": None, "LitreValue": 5},
            {"Date": "nonsense", "LitreValue": 5},
            {"Date": "2026-09-30T00:00:00", "LitreValue": None},
            "not a row",
        ]
    )
    check("malformed rows skipped", [b.end for b in parsed], [date(2026, 10, 31)])
    check("missing cost is zero", parsed[0].cost, 0.0)
    check("non-list payload", parse_period_usage({}), [])


def test_premise_location() -> None:
    print("account detail, property location for incidents")
    info = parse_account_info(_account_detail_body(), "26LU000001")
    location = info.location
    check("easting", location.easting if location else None, "412345")
    check("northing", location.northing if location else None, "567890")
    # The site takes the last comma-separated part of the address.
    check("postcode", location.postcode if location else None, "ZZ99 9ZZ")
    check(
        "location kept out of repr",
        any(part in repr(info) for part in ("412345", "567890", "ZZ99")),
        False,
    )

    no_grid = parse_account_info(
        _account_detail_body(Premise={"GisX": "", "GisY": None}), "26LU000001"
    )
    check("no grid reference, no location", no_grid.location, None)
    camel = parse_account_info(
        {
            "accountDetailField": {
                "accountField": {},
                "premiseField": {
                    "propertyAddressField": "Flat 2,ZZ99 1ZZ",
                    "gisXField": "400001",
                    "gisYField": "500001",
                },
            }
        },
        "26LU000001",
    )
    check(
        "Field casing, location",
        (camel.location.easting, camel.location.postcode) if camel.location else None,
        ("400001", "ZZ99 1ZZ"),
    )


def test_verification_token() -> None:
    print("anti-forgery token from page HTML")
    # As the live layout serves it, among the forms' own token inputs.
    html = (
        '<form><input name="__RequestVerificationToken" type="hidden" '
        'value="form-token" /></form>\n'
        '<input id="VerificationToken" type="hidden" value="CfDJ8_example-1" />'
    )
    check("live shape", parse_verification_token(html), "CfDJ8_example-1")
    check(
        "value before id",
        parse_verification_token(
            "<input type='hidden' value='CfDJ8_example-2' id='VerificationToken'>"
        ),
        "CfDJ8_example-2",
    )
    check("absent", parse_verification_token("<html></html>"), None)
    check(
        "empty value",
        parse_verification_token('<input id="VerificationToken" value="">'),
        None,
    )


def test_supply_incidents() -> None:
    print("supply incidents (GetEvents)")
    now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    # Captured 2026-12-09: the answer when nothing is nearby, backing fields too.
    empty = {"Event": None, "Status": None, "<Event>k__BackingField": None}
    check("nothing nearby", parse_supply_incidents(empty, now), [])

    # Fields as the site's account page reads them; values invented.
    def event(**values: object) -> dict:
        return {
            "ID": "EV1",
            "name": "BURST MAIN",
            "dateStarted": "2026-12-09T08:30:00",
            "closed": "0",
            "planned": "N",
            **values,
        }

    payload = {
        "Event": [
            event(ID="EV2", name="Low pressure", dateStarted="2026-12-08T22:00:00Z"),
            event(),
            event(ID="EV3", closed="1"),
            event(ID="EV4", dateStarted="2026-12-10T09:00:00"),
            event(ID="EV5", name=""),
            event(ID="EV6", dateStarted="not a date"),
            "junk",
        ],
        "Status": None,
    }
    incidents = parse_supply_incidents(payload, now)
    check(
        "only open, started, complete events",
        [i.id for i in incidents],
        ["EV2", "EV1"],
    )
    check("name kept as sent", incidents[1].name, "BURST MAIN")
    # Naive stamps are UK wall-clock time, as the browser reads them.
    check(
        "naive stamp is UK time",
        incidents[1].started,
        datetime(2026, 12, 9, 8, 30, tzinfo=LONDON),
    )
    check(
        "offset stamp kept",
        incidents[0].started,
        datetime(2026, 12, 8, 22, 0, tzinfo=UTC),
    )
    check("planned flag", incidents[1].planned, False)
    unknown = parse_supply_incidents({"Event": [event(planned="maybe")]}, now)
    check("planned unknown", unknown[0].planned, None)

    def raises(body: object) -> bool:
        try:
            parse_supply_incidents(body, now)
        except NWLApiError:
            return True
        return False

    check("non-object body", raises([]), True)
    check("event list not a list", raises({"Event": "x"}), True)
    check("non-zero status", raises({"Event": None, "Status": {"Code": "400"}}), True)
    check("zero status", raises({"Event": None, "Status": {"Code": "0"}}), False)


def test_account_type() -> None:
    print("account detail, closed account")

    def closed(**account: object) -> bool | None:
        body = _account_detail_body(Account=account)
        return parse_account_info(body, "26LU000001").closed

    check("type 1 is open", closed(), False)
    check("type 2 (summonsed) is open", closed(AccountType=2), False)
    check("type 3 is closed", closed(AccountType=3), True)
    check("type 3 as text is closed", closed(AccountType="3"), True)
    body = _account_detail_body()
    del body["accountDetailField"]["Account"]["AccountType"]
    check(
        "missing type is unknown", parse_account_info(body, "26LU000001").closed, None
    )


def _day_hours(day: date, litres: float, hours: int | None = None) -> list:
    """Hourly (start, litres) pairs from local midnight, ``hours`` long."""
    start = datetime(day.year, day.month, day.day, tzinfo=LONDON).astimezone(UTC)
    count = hours if hours is not None else _usage._hours_in_day(day, LONDON)
    return [(start + timedelta(hours=h), litres / count) for h in range(count)]


def test_daily_average() -> None:
    print("usage, daily average of complete days")
    daily_average = _usage.daily_average
    hours = []
    for offset in range(10):
        hours += _day_hours(date(2026, 12, 1) + timedelta(days=offset), 100 + offset)
    # The newest day is partial and must not count.
    hours += _day_hours(date(2026, 12, 11), 50, hours=5)
    average = daily_average(hours, LONDON)
    check("last complete day", average.last_day, date(2026, 12, 10))
    check("first day of the week", average.first_day, date(2026, 12, 4))
    check("days", average.days, 7)
    check("mean of days 3..9", round(average.litres, 6), 106.0)

    # A gap in the week is left out, not counted as zero.
    gappy = [h for h in hours if h[0].astimezone(LONDON).date() != date(2026, 12, 5)]
    average = daily_average(gappy, LONDON)
    check("gap: days", average.days, 6)
    check("gap: mean", round(average.litres, 6), round((742 - 104) / 6, 6))

    check(
        "nothing complete",
        daily_average(_day_hours(date(2026, 12, 1), 9, 3), LONDON),
        None,
    )
    check("no hours", daily_average([], LONDON), None)

    # Clock-change days: 23 rows in spring, and the portal's 24 rows in autumn.
    spring = daily_average(_day_hours(date(2026, 3, 29), 230), LONDON)
    check("spring day (23h) is complete", spring and spring.days, 1)
    autumn = daily_average(_day_hours(date(2025, 10, 26), 240, hours=24), LONDON)
    check("autumn day (24 of 25 rows) is complete", autumn and autumn.days, 1)


def test_usage_band() -> None:
    print("usage, per person and unofficial band")
    check("per person", _usage.per_person(300, 2), 150)
    check("per person, no occupiers", _usage.per_person(300, None), None)
    check("per person, zero occupiers", _usage.per_person(300, 0), None)
    band = _usage.usage_band
    check("1 person, 110 is low", band(110, 1), "low")
    check("1 person, 111 is average", band(111, 1), "average")
    check("1 person, 192 is average", band(192, 1), "average")
    check("1 person, 367 is above", band(367, 1), "above_average")
    check("1 person, 368 is high", band(368, 1), "high")
    check("2 people, 247 is average", band(247, 2), "average")
    check("3 people, 602 is above", band(602, 3), "above_average")
    check("4 people, 316 is average", band(316, 4), "average")
    check("5 people, 766 is above", band(766, 5), "above_average")
    check("7 people use the 5+ row", band(767, 7), "high")
    check("no occupiers, no band", band(100, None), None)
    check("limits for 5+", _usage.band_limits(9), (370, 466, 766))


def _bills_payments_body(rows: list[dict] | None) -> dict:
    """A GetBillsPayments body in the live shape, values invented.

    Captured 2026-12-09: rows newest first, payments negative, a ``null``
    list for a window with nothing in it.
    """
    return {
        "Status": {"Code": "0", "Message": "Success"},
        "BillsAndPayments": rows,
    }


def _transaction(day: str, kind: int, amount: float, tender: str = "") -> dict:
    return {
        "Date": f"{day}T00:00:00",
        "TransactionType": kind,
        "Amount": amount,
        "AccountBalance": -12.34,
        "TenderType": tender,
        "BillId": None,
        "adjustmentType": None,
    }


def test_transactions() -> None:
    print("bills and payments")
    body = _bills_payments_body(
        [
            _transaction("2026-12-01", 2, -40, "Direct debit"),
            _transaction("2026-11-20", 3, 40, "Direct debit"),
            _transaction("2026-11-02", 2, -40, "Direct debit"),
            _transaction("2026-10-27", 1, 212.34),
            _transaction("2026-10-01", 4, 212.34),
        ]
    )
    transactions = parse_transactions(body)
    check("all rows", len(transactions), 5)
    check("newest first", transactions[0].day, date(2026, 12, 1))
    payment = last_payment(transactions)
    check("last payment amount, portal sign", payment.amount, -40.0)
    check("last payment date", payment.day, date(2026, 12, 1))
    check("last payment method", payment.method, "Direct debit")
    check("bill has no method", transactions[3].method, None)

    # Out of order, and the newest row a bill: the newest *payment* still wins.
    shuffled = parse_transactions(
        _bills_payments_body(
            [
                _transaction("2026-10-01", 2, -35.5, "Direct debit"),
                _transaction("2026-12-05", 1, 99.0),
                _transaction("2026-11-01", 2, -36.25, "Card"),
            ]
        )
    )
    newest = last_payment(shuffled)
    check("payment behind a bill", newest.day, date(2026, 11, 1))
    check("pence kept", newest.amount, -36.25)

    check("null rows are empty", parse_transactions(_bills_payments_body(None)), [])
    check(
        "no payments",
        last_payment(
            parse_transactions(
                _bills_payments_body([_transaction("2026-10-27", 1, 212.34)])
            )
        ),
        None,
    )

    camel = {
        "statusField": {"codeField": "0"},
        "billsAndPaymentsField": [
            {
                "dateField": "2026-12-01T00:00:00",
                "transactionTypeField": 2,
                "amountField": "-40.00",
                "tenderTypeField": "Direct debit",
            },
            {"dateField": "0001-01-01T00:00:00", "amountField": -1},
            {"dateField": "2026-11-01T00:00:00"},
            "junk",
        ],
    }
    rows = parse_transactions(camel)
    check("Field casing, unreadable rows skipped", len(rows), 1)
    check("Field casing, numeric string", rows[0].amount, -40.0)

    def raises(payload: object) -> bool:
        try:
            parse_transactions(payload)
        except NWLApiError:
            return True
        return False

    check("non-object body", raises([]), True)
    check("no rows key", raises({"Status": {"Code": "0"}}), True)
    failed = _bills_payments_body([])
    failed["Status"] = {"Code": "101", "Message": "Failed"}
    check("non-zero status", raises(failed), True)


def test_payment_plan() -> None:
    print("payment plan")
    body = {
        "Status": {"Code": "0", "Message": "Success"},
        "PaymentPlans": [
            {"DueDate": "2027-01-01T00:00:00", "AmountDue": 40, "AmountRemaining": 40},
            {"DueDate": "2026-12-31T00:00:00", "AmountDue": 40, "AmountRemaining": 80},
            {"DueDate": "2027-01-31T00:00:00", "AmountDue": 41.5, "AmountRemaining": 0},
        ],
    }
    plan = parse_payment_plan(body)
    check("instalments", len(plan), 3)
    check("earliest first", plan[0].due_date, date(2026, 12, 31))
    check("amount", plan[2].amount, 41.5)

    no_plan = {"statusField": {"codeField": "114", "messageField": "No plan"}}
    check("status 114 is no plan", parse_payment_plan(no_plan), [])
    check(
        "null schedule is no plan",
        parse_payment_plan({"Status": {"Code": "0"}, "PaymentPlans": None}),
        [],
    )
    camel = {
        "statusField": {"codeField": "0"},
        "paymentPlansField": [
            {"dueDateField": "2027-02-28T00:00:00", "amountDueField": "40"},
            {"dueDateField": "", "amountDueField": 40},
        ],
    }
    check(
        "Field casing, unreadable row skipped",
        parse_payment_plan(camel),
        [_api.Instalment(due_date=date(2027, 2, 28), amount=40.0)],
    )

    def raises(payload: object) -> bool:
        try:
            parse_payment_plan(payload)
        except NWLApiError:
            return True
        return False

    check("non-object body", raises(None), True)
    check("other status", raises({"Status": {"Code": "500"}}), True)
    check("no schedule key", raises({"Status": {"Code": "0"}}), True)


def _refusal_body(code: object, description: object = None, **data: object) -> dict:
    """A login refusal as the portal wraps LoginRadius's error."""
    return {
        "Response": None,
        "RestException": {
            "Description": description,
            "ErrorCode": code,
            "Message": "Error",
            "IsProviderError": False,
            "ProviderErrorResponse": None,
            **({"Data": data} if data else {}),
        },
    }


def test_login_refusal() -> None:
    """The refusal's code, description and lock end, however they are sent."""
    print("login refusal")
    refusal = parse_login_refusal(
        _refusal_body(
            1198,
            "Your account has been locked, please try again after sometime.",
            LoginLockedTimeout="2026-12-14T15:30:00.000Z",
        )
    )
    check("1198 code", refusal.code, 1198)
    check(
        "1198 lock end",
        refusal.locked_until,
        datetime(2026, 12, 14, 15, 30, tzinfo=UTC),
    )
    check(
        "1198 description",
        refusal.description,
        "Your account has been locked, please try again after sometime.",
    )
    check(
        "1198 without timeout",
        parse_login_refusal(_refusal_body("1198")).locked_until,
        None,
    )
    check(
        "unreadable timeout",
        parse_login_refusal(
            _refusal_body(1198, LoginLockedTimeout="soon")
        ).locked_until,
        None,
    )
    # The browser reads a stamp without an offset as local time.
    check(
        "timeout without offset is UK time",
        parse_login_refusal(
            _refusal_body(1198, LoginLockedTimeout="2026-07-14T15:30:00")
        ).locked_until,
        datetime(2026, 7, 14, 14, 30, tzinfo=UTC),
    )
    check("string code", parse_login_refusal(_refusal_body("966")).code, 966)
    check("padded string code", parse_login_refusal(_refusal_body(" 938 ")).code, 938)
    check("missing code", parse_login_refusal(_refusal_body(None)).code, None)
    check("non-numeric code", parse_login_refusal(_refusal_body("abc")).code, None)
    check(
        "no RestException",
        parse_login_refusal({"Response": None}),
        LoginRefusal(code=None, description=None, locked_until=None),
    )
    check(
        "RestException not an object",
        parse_login_refusal({"RestException": "boom"}).code,
        None,
    )
    check(
        "success is no refusal",
        parse_login_refusal({"Response": {"access_token": "t"}}),
        None,
    )
    check("not an object is no refusal", parse_login_refusal([1, 2]), None)
    # LoginRadius's own error object, should a 401/403 pass it through bare.
    bare = _refusal_body(1198, LoginLockedTimeout="2026-12-14T15:30:00Z")
    refusal = parse_login_refusal(bare["RestException"])
    check(
        "bare LoginRadius error",
        (refusal.code, refusal.locked_until),
        (1198, datetime(2026, 12, 14, 15, 30, tzinfo=UTC)),
    )


LOGIN_EMAIL = "user@example.invalid"
LOGIN_PASSWORD = "s3cret-pw"


def _login_error(status: int, body: object) -> Exception | None:
    """Log in against a portal answering the login with ``body``."""
    session = _FakeSession(response=_FakeResponse(status, json.dumps(body)))
    client = NorthumbrianWaterClient(session, LOGIN_EMAIL, LOGIN_PASSWORD)
    try:
        asyncio.run(client.async_login())
    except Exception as err:  # noqa: BLE001 - the type is what is checked
        return err
    return None


def test_login_refusal_errors() -> None:
    """Each refusal code maps to its error, whether sent as 200 or 401/403."""
    print("login refusal errors")
    lock_end = "2026-12-14T15:30:00.000Z"
    for status in (200, 401, 403):
        err = _login_error(status, _refusal_body(966, "Invalid password"))
        check(f"{status} 966 is NWLAuthError", type(err), NWLAuthError)
        check(f"{status} 966 message has code", "966" in str(err), True)
        err = _login_error(status, _refusal_body("938"))
        check(f"{status} 938 is NWLAuthError", type(err), NWLAuthError)
        check(f"{status} 938 message has code", "938" in str(err), True)
        err = _login_error(status, _refusal_body("1198", LoginLockedTimeout=lock_end))
        check(
            f"{status} 1198 is NWLAccountLockedError", type(err), NWLAccountLockedError
        )
        check(
            f"{status} 1198 lock end",
            getattr(err, "locked_until", None),
            datetime(2026, 12, 14, 15, 30, tzinfo=UTC),
        )
        check(f"{status} 1198 no reauth", isinstance(err, NWLAuthError), False)
        for code in (1132, 1148, 991):
            err = _login_error(status, _refusal_body(code))
            check(
                f"{status} {code} is website unlock",
                type(err),
                NWLAccountLockedWebsiteError,
            )
            check(f"{status} {code} no reauth", isinstance(err, NWLAuthError), False)
            check(f"{status} {code} no lock end", err.locked_until, None)
        err = _login_error(status, _refusal_body(4242, "Something new"))
        check(f"{status} unknown is NWLAuthError", type(err), NWLAuthError)
        check(
            f"{status} unknown message has code and description",
            "4242" in str(err) and "Something new" in str(err),
            True,
        )

    err = _login_error(200, _refusal_body(1198))
    check(
        "1198 without timeout",
        (type(err), err.locked_until),
        (NWLAccountLockedError, None),
    )
    err = _login_error(200, {"Response": None})
    check("no code is NWLAuthError", type(err), NWLAuthError)
    err = _login_error(401, "not a refusal")
    check("bare 401 is NWLAuthError", type(err), NWLAuthError)

    # The credentials never reach an error message.
    for body in (
        _refusal_body(966, f"Invalid {LOGIN_EMAIL}"),
        _refusal_body(1198, LoginLockedTimeout=lock_end),
        _refusal_body(1132),
        _refusal_body(4242, f"{LOGIN_EMAIL} {LOGIN_PASSWORD}"),
        _refusal_body(4242, f"No account for {LOGIN_EMAIL.upper()}"),
    ):
        text = str(_login_error(200, body)).lower()
        check(
            f"no credentials in {text[:40]!r}",
            LOGIN_EMAIL.lower() in text or LOGIN_PASSWORD.lower() in text,
            False,
        )


def main() -> int:
    for test in (
        test_hourly_summer,
        test_hourly_dst_autumn,
        test_hourly_dst_autumn_duplicate_stamp,
        test_hourly_dst_spring,
        test_estimated_flag,
        test_reading_type_unparseable,
        test_full_day_hours,
        test_unauthorized_marker,
        test_loads_unwraps_double_encoding,
        test_jwt_expiry,
        test_malformed_entries_skipped,
        test_alert_status,
        test_account_start_date,
        test_classify_account,
        test_classify_account_lenient,
        test_classify_account_without_meter,
        test_unsupported_reason,
        test_window_reaches_back_to_last_statistic,
        test_unsettled_window,
        test_baseline_from_last_statistic,
        test_account_billing,
        test_account_meter_status,
        test_account_household,
        test_account_errors_and_casing,
        test_meter_reading,
        test_meter_reading_failures,
        test_connection_errors,
        test_period_usage,
        test_premise_location,
        test_verification_token,
        test_supply_incidents,
        test_account_type,
        test_daily_average,
        test_usage_band,
        test_transactions,
        test_payment_plan,
        test_login_refusal,
        test_login_refusal_errors,
    ):
        test()
        print()

    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed: {', '.join(FAILURES)}")
        return 1
    print("All parsing checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
