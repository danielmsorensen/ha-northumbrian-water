"""Imports Northumbrian Water hourly readings as long-term statistics.

Home Assistant's Energy dashboard is driven by the statistics tables rather than
by entity state history, which is what makes it the right target here: the
portal publishes readings a day or two after the fact, so there is no live state
to record. Writing external statistics lets each reading land on the hour it
actually belongs to.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Awaitable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any, TypedDict, cast

from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfVolume
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import update_coordinator
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.recorder import get_instance
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    METER_STATUS_COMMISSIONED,
    METER_STATUS_NONE,
    METER_STATUS_PENDING,
    SITE_TZ,
    AccountInfo,
    AlertStatus,
    HourlyReading,
    Instalment,
    MeterInfo,
    MeterReading,
    NorthumbrianWaterClient,
    NWLAccountLockedError,
    NWLAccountLockedWebsiteError,
    NWLApiError,
    NWLAuthError,
    NWLConnectionError,
    NWLError,
    NWLSessionError,
    PeriodUsage,
    PremiseLocation,
    SupplyIncident,
    Transaction,
    full_day_hours,
    select_period,
)
from .const import (
    CURRENCY_GBP,
    DATA_GRACE_HOURS,
    DEFAULT_INITIAL_DAYS,
    DOMAIN,
    EVENT_NEW_DATA,
    INCIDENT_UPDATE_INTERVAL_MINUTES,
    LOCKOUT_RETRY_HOURS,
    MAX_BACKFILL_DAYS,
    RETRY_DELAYS_MINUTES,
    REVISION_DAYS,
    UPDATE_INTERVAL_HOURS,
)
from .statistics_plan import (
    LastStatistic,
    baseline_from_last,
    refresh_window_days,
    unsettled_window_days,
)
from .store import DataclassStore
from .usage import AVERAGE_DAYS, DailyAverage, daily_average

_LOGGER = logging.getLogger(__name__)

# Repair issue kinds; each issue id is "<kind>_<meter slug>".
ISSUE_METER_NOT_COMMISSIONED = "meter_not_commissioned"
ISSUE_STALE_READINGS = "stale_readings"
ISSUE_CURRENCY_MISMATCH = "currency_mismatch"
ISSUE_ACCOUNT_CLOSED = "account_closed"
ISSUE_ACCOUNT_LOCKED = "account_locked"
ISSUE_KINDS = (
    ISSUE_METER_NOT_COMMISSIONED,
    ISSUE_STALE_READINGS,
    ISSUE_CURRENCY_MISMATCH,
    ISSUE_ACCOUNT_CLOSED,
    ISSUE_ACCOUNT_LOCKED,
)
# The account_locked issue's text when only the website can unlock it.
ACCOUNT_LOCKED_WEBSITE = "account_locked_website"

# The first login after a lock waits this long past its end. Home Assistant
# may run a scheduled refresh up to a second early.
LOCK_END_MARGIN = timedelta(minutes=1)

# The portal normally runs a day or two behind. A week with nothing new, while
# refreshes keep succeeding, means it has stopped publishing for this meter.
STALE_READINGS_DAYS = 7

# UpdateFailedUnreachable (HA 2026.12) logs "is unavailable" at info rather
# than error. Older cores lack it; plain UpdateFailed behaves as before.
_UpdateFailedUnreachable: type[UpdateFailed] = getattr(
    update_coordinator, "UpdateFailedUnreachable", UpdateFailed
)

# Home Assistant 2025.2 replaced the has_mean flag with a mean_type enum. Both
# spellings are accepted here so the integration works either side of that.
try:
    from homeassistant.components.recorder.models import StatisticMeanType

    _MEAN_METADATA: dict[str, object] = {"mean_type": StatisticMeanType.NONE}
except ImportError:  # pragma: no cover - cores older than 2025.2
    _MEAN_METADATA = {"has_mean": False}

# Statistics metadata must also name the unit converter class, or from
# 2026.11 the write is refused. "volume" is VolumeConverter.UNIT_CLASS, the
# converter the recorder itself selects for litres; the cost statistic is a
# currency, which has no converter, and the documented spelling of that is an
# explicit None. Cores before 2025.11 have no such column and reject the key
# outright (TypeError in the recorder, so nothing is written), hence it is sent
# only where StatisticMetaData declares it.
_UNIT_CLASS_VOLUME = "volume"
_UNIT_CLASS_NONE = None
_HAS_UNIT_CLASS = "unit_class" in (
    StatisticMetaData.__required_keys__ | StatisticMetaData.__optional_keys__
)


def _metadata(
    name: str, statistic_id: str, unit: str, unit_class: str | None
) -> StatisticMetaData:
    """Return sum-statistic metadata in the spelling this core accepts."""
    metadata: dict[str, Any] = {
        **_MEAN_METADATA,
        "has_sum": True,
        "name": name,
        "source": DOMAIN,
        "statistic_id": statistic_id,
        **({"unit_class": unit_class} if _HAS_UNIT_CLASS else {}),
        "unit_of_measurement": unit,
    }
    return cast(StatisticMetaData, metadata)


@dataclass(slots=True)
class ImportResult:
    """What the most recent refresh managed to import."""

    statistic_id: str
    hours_imported: int = 0
    days_with_data: int = 0
    latest_reading_start: datetime | None = None
    latest_day_litres: float | None = None
    total_litres: float | None = None
    cost_statistic_id: str | None = None
    latest_day_cost: float | None = None
    total_cost: float | None = None
    # None when the alert call failed, so the alert entities show unavailable
    # rather than a reassuring "off".
    alerts: AlertStatus | None = None
    # None when the account call failed, so the account entities show
    # unavailable rather than stale or empty figures.
    account: AccountInfo | None = None
    # None when the read failed or the last week holds none, so the entity
    # shows unavailable rather than a stale register.
    meter_reading: MeterReading | None = None
    # The portal's own period totals. None when that call failed this refresh.
    this_month_litres: float | None = None
    this_month_cost: float | None = None
    last_month_litres: float | None = None
    last_month_cost: float | None = None
    this_year_litres: float | None = None
    this_year_cost: float | None = None
    # Household litres per day over the last week of complete days.
    daily_average: DailyAverage | None = None
    # Bills and payments, newest first, and the payment plan's instalments;
    # each None when its call failed.
    transactions: list[Transaction] | None = None
    instalments: list[Instalment] | None = None

    latest_day: date | None = None
    latest_day_complete: bool = False
    latest_day_estimated_hours: int | None = None


@dataclass(slots=True)
class SavedState:
    """What the coordinator keeps across restarts and reloads."""

    result: ImportResult | None = None
    complete_days: set[date] = field(default_factory=set)
    settled_days: set[date] = field(default_factory=set)
    # Private: never log it or put it in diagnostics.
    location: PremiseLocation | None = field(default=None, repr=False)
    last_full_day: date | None = None
    backfilled_from: datetime | None = None
    last_success_time: datetime | None = None
    # No login before this: the end of the portal's lock on the account, or
    # the time to try again when it gave none.
    locked_until: datetime | None = None
    # Whether only a sign-in on the website clears that lock.
    lock_website: bool = False


# Bump only for a change older code cannot read: a saved state of another
# version is dropped. A field added with a default needs no bump.
STATE_STORAGE_VERSION = 1


def state_store(hass: HomeAssistant, entry_id: str) -> DataclassStore[SavedState]:
    """Return the store of one config entry's saved state."""
    return DataclassStore(
        hass, STATE_STORAGE_VERSION, f"{DOMAIN}.{entry_id}", SavedState
    )


class PeriodTotals(TypedDict):
    """The portal's own period totals, as ``ImportResult`` fields."""

    this_month_litres: float | None
    this_month_cost: float | None
    last_month_litres: float | None
    last_month_cost: float | None
    this_year_litres: float | None
    this_year_cost: float | None


IMPORT_IMPORTING = "importing"
IMPORT_COMPLETE = "complete"
IMPORT_RETRYING = "retrying"
IMPORT_FAILED = "failed"
IMPORT_STATES = [IMPORT_IMPORTING, IMPORT_COMPLETE, IMPORT_RETRYING, IMPORT_FAILED]


@dataclass(slots=True)
class ImportProgress:
    """Where the current or last refresh's fetch got to.

    Kept off ``ImportResult`` because it changes during a refresh, while the
    result only changes when one finishes.
    """

    status: str = IMPORT_IMPORTING
    days_done: int = 0
    days_total: int = 0
    started: datetime | None = None
    estimated_finish: datetime | None = None
    next_attempt: datetime | None = None

    @property
    def percent(self) -> int:
        """Share of the window's days fetched so far."""
        if not self.days_total:
            return 0
        return round(100 * self.days_done / self.days_total)


def _slug(meter_serial: str) -> str:
    return "".join(char if char.isalnum() else "_" for char in meter_serial.lower())


def statistic_id_for(meter_serial: str) -> str:
    """Return the external statistic id used for a meter's consumption."""
    return f"{DOMAIN}:water_{_slug(meter_serial)}"


def cost_statistic_id_for(meter_serial: str) -> str:
    """Return the external statistic id used for a meter's cost.

    Kept separate from consumption because the Energy dashboard wants two
    statistics per water source: one in litres, one in the local currency.
    """
    return f"{DOMAIN}:water_cost_{_slug(meter_serial)}"


def lock_end_text(moment: datetime) -> str:
    """Return a lock's end as local HH:MM, with the date if not today."""
    local = dt_util.as_local(moment)
    if local.date() == dt_util.now().date():
        return local.strftime("%H:%M")
    return local.strftime("%d %b %H:%M")


def issue_id_for(kind: str, meter_serial: str) -> str:
    """Return the repair issue id of ``kind`` for one meter."""
    return f"{kind}_{_slug(meter_serial)}"


class NorthumbrianWaterCoordinator(DataUpdateCoordinator[ImportResult]):
    """Fetches recent hourly readings and writes them into statistics."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        client: NorthumbrianWaterClient,
        meter: MeterInfo,
        lookback_days: int,
        *,
        store: DataclassStore[SavedState],
        saved: SavedState | None = None,
        write_cost: bool = True,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} {meter.meter_serial}",
            update_interval=timedelta(hours=UPDATE_INTERVAL_HOURS),
        )
        self.client = client
        self.meter = meter
        self.lookback_days = lookback_days
        self.write_cost = write_cost
        self.statistic_id = statistic_id_for(meter.meter_serial)
        self.cost_statistic_id = cost_statistic_id_for(meter.meter_serial)
        self._did_initial_import = False
        self._alerts_failing = False
        self.progress = ImportProgress()
        # The stored row a gap-filling refresh last reached back to. If the
        # portal had nothing newer, the next refresh would only repeat it.
        self._backfilled_from: datetime | None = None
        self._account_failing = False
        self._billing_failing = False
        self._meter_reading_failing = False
        self._last_full_day: date | None = None
        self._period_failures: set[str] = set()
        # Days in the lookback window that the last fetch of each found
        # complete, and the subset with no estimated hours. Routine refreshes
        # skip settled days. Saved across restarts; without saved state the
        # first refresh fetches its whole window.
        self._complete_days: set[date] = set()
        self._settled_days: set[date] = set()
        # The property's grid reference from the last account read, for the
        # incident lookup. Kept when a later account read fails.
        self.location: PremiseLocation | None = None
        self._last_success_time: datetime | None = None
        self._unsub_grace_end: CALLBACK_TYPE | None = None
        # Failed refreshes since the last success; picks the retry delay.
        self._failed_attempts = 0
        # No login before this while the portal has the account locked.
        self._locked_until: datetime | None = None
        self._lock_website = False
        self._lock_issue_id = issue_id_for(ISSUE_ACCOUNT_LOCKED, meter.meter_serial)
        # Set while setup could not bind the account because of a lock.
        self._bind_pending = False
        self._store = store
        if saved is not None:
            self._restore(saved)

    def _restore(self, saved: SavedState) -> None:
        """Carry on from the state saved before a restart or reload."""
        # Assigned through the property, so the grace runs from the saved time.
        self.last_success_time = saved.last_success_time
        # Past the grace the entities would show it as unavailable anyway.
        if self.within_grace:
            self.data = saved.result
        self._complete_days = set(saved.complete_days)
        self._settled_days = set(saved.settled_days)
        self._backfilled_from = saved.backfilled_from
        self._last_full_day = saved.last_full_day
        self.location = saved.location
        self._locked_until = saved.locked_until
        self._lock_website = saved.lock_website

    def _saved_state(self, result: ImportResult | None) -> SavedState:
        """Return what a restart needs to carry on from ``result``."""
        return SavedState(
            result=result,
            complete_days=set(self._complete_days),
            settled_days=set(self._settled_days),
            backfilled_from=self._backfilled_from,
            location=self.location,
            last_full_day=self._last_full_day,
            last_success_time=self.last_success_time,
            locked_until=self._locked_until,
            lock_website=self._lock_website,
        )

    @property
    def locked_until(self) -> datetime | None:
        """No login before this, while the portal has the account locked."""
        return self._locked_until

    async def async_bind_account(self) -> None:
        """Log in and select the meter's account, unless the account is locked.

        A lockout does not fail setup: the first refresh after it ends binds
        the account instead. Any other refusal is left to the caller.
        """
        if self._login_held():
            self._bind_pending = True
            return
        try:
            await self.client.async_bind_account(self.meter)
        except NWLAccountLockedError as err:
            self._bind_pending = True
            await self._async_hold_for_lock(err)

    def _login_held(self) -> bool:
        """Whether a lock on the account still forbids logging in."""
        return self._locked_until is not None and dt_util.utcnow() < self._locked_until

    async def _async_hold_for_lock(self, err: NWLAccountLockedError) -> None:
        """Hold off logging in until the lock ends, and say so in a repair.

        Without a stated end, the wait is an hour or the retry schedule's next
        delay, whichever is longer. Saved, so a restart does not log in early.
        """
        now = dt_util.utcnow()
        self._lock_website = isinstance(err, NWLAccountLockedWebsiteError)
        self._locked_until = (
            err.locked_until
            if err.locked_until is not None and err.locked_until > now
            else now + max(timedelta(hours=LOCKOUT_RETRY_HOURS), self._retry_delay())
        )
        self._failed_attempts += 1
        self._schedule_after_lock()
        await self._store.async_save(self._saved_state(self.data))

    def _schedule_after_lock(self) -> None:
        """Set the next attempt for just after the lock, and raise the repair."""
        assert self._locked_until is not None
        self.update_interval = self._locked_until - dt_util.utcnow() + LOCK_END_MARGIN
        self._set_progress_failed(IMPORT_RETRYING)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._lock_issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=(
                ACCOUNT_LOCKED_WEBSITE if self._lock_website else ISSUE_ACCOUNT_LOCKED
            ),
            translation_placeholders={
                "serial": self.meter.meter_serial,
                "until": lock_end_text(self._locked_until),
            },
        )

    @property
    def last_success_time(self) -> datetime | None:
        """When a refresh last succeeded.

        Data entities keep showing its result for DATA_GRACE_HOURS after it,
        through failed refreshes.
        """
        return self._last_success_time

    @last_success_time.setter
    def last_success_time(self, value: datetime | None) -> None:
        self._last_success_time = value
        self._cancel_grace_end()
        if value is None:
            return
        # Entities only re-check availability when told to, and a failing
        # refresh may not run again for hours after the grace runs out.
        self._unsub_grace_end = async_track_point_in_utc_time(
            self.hass,
            self._async_grace_ended,
            value + timedelta(hours=DATA_GRACE_HOURS),
        )

    @property
    def within_grace(self) -> bool:
        """Whether the last successful refresh is recent enough to show."""
        last = self._last_success_time
        return last is not None and dt_util.utcnow() - last < timedelta(
            hours=DATA_GRACE_HOURS
        )

    async def async_shutdown(self) -> None:
        """Cancel the grace timer along with the refresh schedule."""
        self._cancel_grace_end()
        await super().async_shutdown()

    async def _async_update_data(self) -> ImportResult:
        """Import, then set when the next attempt is due.

        A failure, expected or not, retries on the backoff schedule; a success
        restores the usual interval. Refused credentials are left to Home
        Assistant, which starts reauth and stops polling.
        """
        if self._login_held():
            # Restored after a restart, or a refresh asked for during the
            # lock: logging in now would only prolong it.
            self._schedule_after_lock()
            raise UpdateFailed(
                f"The NWL account is locked; not logging in before {self._locked_until}"
            )
        try:
            result = await self._async_import()
        except ConfigEntryAuthFailed:
            raise
        except NWLAccountLockedError as err:
            await self._async_hold_for_lock(err)
            raise UpdateFailed(str(err)) from err
        except Exception:
            self._retry_later()
            raise
        self._failed_attempts = 0
        self.update_interval = timedelta(hours=UPDATE_INTERVAL_HOURS)
        self.last_success_time = dt_util.utcnow()
        self._locked_until = None
        self._lock_website = False
        ir.async_delete_issue(self.hass, DOMAIN, self._lock_issue_id)
        await self._store.async_save(self._saved_state(result))
        return result

    async def _async_import(self) -> ImportResult:
        """Pull the recent window and reconcile it with what is already stored."""
        last = await self._async_last_statistic(self.statistic_id)
        # A cost statistic that is switched off stops advancing, so it must
        # not drag the backfill back to when it was turned off.
        cost_last = (
            await self._async_last_statistic(self.cost_statistic_id)
            if self.write_cost
            else None
        )
        # With no history stored for a statistic being written (a new install,
        # or cost just switched on), the first import reaches back further, so
        # it arrives with usable history instead of a few days. Once per run:
        # a meter that publishes nothing would otherwise repeat it every
        # refresh.
        initial = not self._did_initial_import and (
            last is None or (self.write_cost and cost_last is None)
        )
        window_days = self.lookback_days
        if initial:
            window_days = max(self.lookback_days, DEFAULT_INITIAL_DAYS)
            # Once, not on every retry of a failing first import.
            log = _LOGGER.debug if self._failed_attempts else _LOGGER.info
            log(
                "Importing up to %s days of hourly readings for meter %s; this "
                "takes a few minutes",
                window_days,
                self.meter.meter_serial,
            )

        # After downtime longer than the window, reach back to the newest
        # stored hour so the gap is imported rather than skipped. The older of
        # the two statistics decides, so neither is left with a gap. Once per
        # stored row: if the portal had nothing newer, every later refresh
        # would repeat the same long fetch for nothing.
        oldest = min((stat.start for stat in (last, cost_last) if stat), default=None)
        if oldest == self._backfilled_from:
            oldest = None
        # Day boundaries follow the portal, which reports UK local time. Taken
        # once, so a refresh that runs past midnight fetches the planned days.
        today = datetime.now(SITE_TZ).date()
        usual_days = window_days
        window_days = refresh_window_days(
            today, window_days, oldest, MAX_BACKFILL_DAYS, SITE_TZ
        )
        backfill = window_days > usual_days
        if backfill:
            _LOGGER.info(
                "Importing %s days for meter %s to fill the gap since the last "
                "stored reading",
                window_days,
                self.meter.meter_serial,
            )
        elif not initial:
            # Days already seen complete with actual reads, and past the
            # portal's revisions, are not fetched again.
            newest_complete = max(self._complete_days, default=None)
            window_days = unsettled_window_days(
                today,
                self.lookback_days,
                REVISION_DAYS,
                self._settled_days,
                newest_complete,
            )

        try:
            if self._bind_pending:
                await self.client.async_bind_account(self.meter)
                self._bind_pending = False
            readings, complete, settled = await self._async_fetch_window(
                today, window_days
            )
        except NWLSessionError as err:
            # Caught before NWLAuthError, which it subclasses. The client
            # rebuilds a dropped session in-band, so reaching here means the
            # rebuild failed too -- a portal fault, not a credential one.
            # Retrying quietly is right; prompting for a password is not.
            raise UpdateFailed(str(err)) from err
        except NWLConnectionError as err:
            # Before NWLApiError, which it subclasses: the portal is down or
            # the network is, which is an outage rather than a fault.
            raise _UpdateFailedUnreachable(str(err)) from err
        except NWLAuthError as err:
            # Surfaces in the UI as a re-authentication prompt rather than as a
            # generic failure, since only new credentials can fix it.
            self._set_progress_failed(IMPORT_FAILED)
            raise ConfigEntryAuthFailed(str(err)) from err
        except NWLApiError as err:
            raise UpdateFailed(str(err)) from err

        self._did_initial_import = True
        if backfill:
            self._backfilled_from = oldest
        if initial:
            _LOGGER.info(
                "Imported %s hours of readings for meter %s",
                len(readings),
                self.meter.meter_serial,
            )

        self._update_currency_issue()

        # After the readings, so it rides on the token and session they warmed.
        alerts = await self._async_fetch_alerts()

        if not readings:
            _LOGGER.debug(
                "No readings published in the last %s days for meter %s",
                window_days,
                self.meter.meter_serial,
            )
            self._record_day_status(today, window_days, complete, settled)
            result = self.data or ImportResult(statistic_id=self.statistic_id)
            self._update_stale_issue(result.latest_reading_start)
            return replace(
                result,
                alerts=alerts,
                account=await self._async_fetch_account(),
                meter_reading=await self._async_fetch_meter_reading(),
                **await self._async_fetch_periods(),
                **await self._async_fetch_billing(),
            )

        baseline = await self._async_baseline_sum(
            readings[0].start, self.statistic_id, last
        )
        await self._async_write_statistics(readings, baseline)
        cost_baseline: float | None = None
        if self.write_cost:
            # Turned off, the existing history is left as it is, not deleted.
            cost_baseline = await self._async_baseline_sum(
                readings[0].start, self.cost_statistic_id, cost_last
            )
            await self._async_write_cost_statistics(readings, cost_baseline)
        # Only once written: a settled day is never fetched again, so it must
        # be stored as fetched.
        self._record_day_status(today, window_days, complete, settled)
        self._update_stale_issue(readings[-1].start)
        # After the writes, so a failure here cannot cost the import, and on
        # the session the readings just warmed.
        account = await self._async_fetch_account()
        meter_reading = await self._async_fetch_meter_reading()
        periods = await self._async_fetch_periods()
        result = replace(
            self._summarise(readings, baseline, cost_baseline),
            alerts=alerts,
            account=account,
            meter_reading=meter_reading,
            daily_average=await self._async_daily_average(readings),
            **periods,
            **await self._async_fetch_billing(),
        )
        self._async_fire_new_data(result)
        return result

    async def _async_fetch_billing(self) -> dict[str, Any]:
        """Fetch payment history and plan; None for each call that fails.

        Like the account details, a failure here must not fail the refresh,
        and is logged once when it starts and once when it recovers.
        """
        failures: list[str] = []
        transactions: list[Transaction] | None = None
        instalments: list[Instalment] | None = None
        try:
            transactions = await self.client.async_get_transactions(self.meter)
        except NWLAccountLockedError:
            # A session rebuild here hit the lock. Every later call would log
            # in again, so stop the refresh: _async_update_data holds off.
            raise
        except NWLError as err:
            failures.append(f"payments: {err}")
        try:
            instalments = await self.client.async_get_payment_plan(self.meter)
        except NWLAccountLockedError:
            raise
        except NWLError as err:
            failures.append(f"payment plan: {err}")
        if failures:
            log = _LOGGER.debug if self._billing_failing else _LOGGER.info
            log(
                "Could not read billing history for meter %s (%s)",
                self.meter.meter_serial,
                "; ".join(failures),
            )
        elif self._billing_failing:
            _LOGGER.info(
                "Billing history is readable again for meter %s",
                self.meter.meter_serial,
            )
        self._billing_failing = bool(failures)
        return {"transactions": transactions, "instalments": instalments}

    async def _async_daily_average(
        self, readings: list[HourlyReading]
    ) -> DailyAverage | None:
        """Average the last week of complete days.

        A short lookback window may not reach a week back, so the hours before
        it come from the statistics already stored. Those are not rewritten by
        this refresh, so reading them straight after the queued write is safe.
        """
        hours = [(reading.start, reading.litres) for reading in readings]
        newest_day = readings[-1].start.astimezone(SITE_TZ).date()
        week_start = datetime.combine(
            newest_day - timedelta(days=AVERAGE_DAYS), datetime.min.time(), SITE_TZ
        )
        if readings[0].start > week_start:
            hours.extend(await self._async_stored_hours(week_start, readings[0].start))
        return daily_average(hours, SITE_TZ)

    async def _async_stored_hours(
        self, start: datetime, end: datetime
    ) -> list[tuple[datetime, float]]:
        """Return the stored hourly litres from ``start`` up to ``end``."""
        stats = await get_instance(self.hass).async_add_executor_job(
            partial(
                statistics_during_period,
                self.hass,
                start,
                end,
                {self.statistic_id},
                "hour",
                None,
                {"state"},
            )
        )
        hours: list[tuple[datetime, float]] = []
        for row in stats.get(self.statistic_id) or []:
            row_start, state = row.get("start"), row.get("state")
            if state is None or row_start is None:
                continue
            hour = (
                row_start
                if isinstance(row_start, datetime)
                else datetime.fromtimestamp(row_start, UTC)
            )
            if hour < end:
                hours.append((hour, float(state)))
        return hours

    async def _async_fetch_periods(self) -> PeriodTotals:
        """Fetch this month, last month and this year from the portal.

        The monthly endpoint never returns the current month, but the yearly
        one counts the current year up to the newest day and treats
        ``StartDate`` as an inclusive lower bound, so asking it for the year
        from the 1st of this month gives this month so far. Each call fails on
        its own: its sensors go unknown and nothing else is affected.
        """
        today = datetime.now(SITE_TZ).date()
        year_start = today.replace(month=1, day=1)
        month_start = today.replace(day=1)
        last_month_start = (month_start - timedelta(days=1)).replace(day=1)

        # Every key is set, so a failed call clears the previous refresh's value.
        values = PeriodTotals(
            this_month_litres=None,
            this_month_cost=None,
            last_month_litres=None,
            last_month_cost=None,
            this_year_litres=None,
            this_year_cost=None,
        )

        def totals(bucket: PeriodUsage | None) -> tuple[float, float]:
            return (bucket.litres, round(bucket.cost, 2)) if bucket else (0.0, 0.0)

        year = await self._async_period_call(
            "this year", self.client.async_get_yearly(self.meter, year_start)
        )
        month = year
        if month_start != year_start:
            month = await self._async_period_call(
                "this month", self.client.async_get_yearly(self.meter, month_start)
            )
        last = await self._async_period_call(
            "last month", self.client.async_get_monthly(self.meter, last_month_start)
        )

        # No bucket from a successful call means nothing used (or published)
        # yet in a running period, but no data at all for a finished month.
        if year is not None:
            values["this_year_litres"], values["this_year_cost"] = totals(
                select_period(year, today.year)
            )
        if month is not None:
            values["this_month_litres"], values["this_month_cost"] = totals(
                select_period(month, today.year)
            )
        if last is not None:
            bucket = select_period(last, last_month_start.year, last_month_start.month)
            if bucket:
                values["last_month_litres"], values["last_month_cost"] = totals(bucket)
        return values

    async def _async_period_call(
        self, name: str, call: Awaitable[list[PeriodUsage]]
    ) -> list[PeriodUsage] | None:
        """Await one period call; a failure is logged once, not raised."""
        try:
            buckets = await call
        except NWLAccountLockedError:
            raise
        except NWLError as err:
            if name not in self._period_failures:
                _LOGGER.info("Could not fetch %s's usage total: %s", name, err)
            self._period_failures.add(name)
            return None
        if name in self._period_failures:
            _LOGGER.info("Fetching %s's usage total works again", name)
            self._period_failures.discard(name)
        return buckets

    def _async_fire_new_data(self, result: ImportResult) -> None:
        """Fire EVENT_NEW_DATA once when a newer complete day is published.

        Not fired for the first complete day a fresh install sees. The last
        announced day is saved, so a restart does not repeat it but does
        announce a day published while Home Assistant was down.
        """
        day = result.latest_day
        if not result.latest_day_complete or day is None:
            return
        previous = self._last_full_day
        if previous is not None and day <= previous:
            return
        self._last_full_day = day
        if previous is None:
            return
        self.hass.bus.async_fire(
            EVENT_NEW_DATA,
            {
                "entry_id": self.config_entry.entry_id if self.config_entry else None,
                "day": day.isoformat(),
                "litres": result.latest_day_litres,
                "cost": result.latest_day_cost,
            },
        )

    def _update_stale_issue(self, latest: datetime | None) -> None:
        """Raise a repair while the portal has published nothing for a week.

        Only called after a successful refresh, so a portal outage shows as
        the entities going unavailable instead. Left alone while nothing has
        been imported since Home Assistant started: a meter that has never
        published is new or not commissioned, which is not this issue.
        """
        if latest is None:
            return
        self._set_issue(
            ISSUE_STALE_READINGS,
            dt_util.utcnow() - latest > timedelta(days=STALE_READINGS_DAYS),
            {
                "serial": self.meter.meter_serial,
                "days": str(STALE_READINGS_DAYS),
                "latest": latest.astimezone(SITE_TZ).date().isoformat(),
            },
        )

    def _update_currency_issue(self) -> None:
        """Raise a repair while the instance currency is not GBP.

        The figures are GBP whatever the instance is set to. Reporting them as
        another currency would be a lie, and the Energy dashboard rejects a
        cost statistic whose unit is not the instance currency, so say so once
        as a repair rather than failing silently or logging every run.
        """
        currency = self.hass.config.currency or CURRENCY_GBP
        self._set_issue(
            ISSUE_CURRENCY_MISMATCH,
            # Only matters while the cost statistic is being written.
            self.write_cost and currency != CURRENCY_GBP,
            {"currency": currency, "serial": self.meter.meter_serial},
        )

    def _set_issue(self, kind: str, active: bool, placeholders: dict[str, str]) -> None:
        """Create or clear one of this meter's repair issues."""
        issue_id = issue_id_for(kind, self.meter.meter_serial)
        if not active:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=kind,
            translation_placeholders=placeholders,
        )

    async def _async_fetch_meter_reading(self) -> MeterReading | None:
        """Fetch the meter register, or None if the portal fails.

        A portal failure here must not fail the refresh: the statistics import
        is done and is what the Energy dashboard depends on. Logged
        once when it starts failing and once when it recovers.
        """
        try:
            reading = await self.client.async_get_meter_reading(self.meter)
        except NWLAccountLockedError:
            raise
        except NWLError as err:
            # Info, once, per Home Assistant's log-when-unavailable rule: the
            # entity already shows the outage.
            log = _LOGGER.debug if self._meter_reading_failing else _LOGGER.info
            log(
                "Could not read the register of meter %s: %s",
                self.meter.meter_serial,
                err,
            )
            self._meter_reading_failing = True
            return None
        if self._meter_reading_failing:
            _LOGGER.info(
                "The register of meter %s is readable again", self.meter.meter_serial
            )
        self._meter_reading_failing = False
        return reading

    async def _async_fetch_account(self) -> AccountInfo | None:
        """Fetch billing and meter facts, or None if the portal fails.

        A portal failure here must not fail the refresh: the statistics import
        is done and is what the Energy dashboard depends on. Logged
        once when it starts failing and once when it recovers.
        """
        try:
            account = await self.client.async_get_account_info(self.meter)
        except NWLAccountLockedError:
            raise
        except NWLError as err:
            # Info, once, per Home Assistant's log-when-unavailable rule: the
            # entities already show the outage.
            log = _LOGGER.debug if self._account_failing else _LOGGER.info
            log(
                "Could not read account details for meter %s: %s",
                self.meter.meter_serial,
                err,
            )
            self._account_failing = True
            return None
        if self._account_failing:
            _LOGGER.info(
                "Account details are readable again for meter %s",
                self.meter.meter_serial,
            )
        self._account_failing = False
        if account.location is not None:
            self.location = account.location
        self._update_meter_issue(account)
        self._update_closed_issue(account)
        return account

    def _update_closed_issue(self, account: AccountInfo) -> None:
        """Raise a repair while the portal says the account is closed.

        A closed account publishes no more usage, and only removing the entry
        stops the refreshes. Left alone when the portal omits the account type.
        """
        if account.closed is None:
            return
        issue_id = issue_id_for(ISSUE_ACCOUNT_CLOSED, self.meter.meter_serial)
        if not account.closed:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_ACCOUNT_CLOSED,
            translation_placeholders={"serial": self.meter.meter_serial},
        )

    def _update_meter_issue(self, account: AccountInfo) -> None:
        """Raise a repair while the portal says the meter is not commissioned.

        The portal publishes no usage for such a meter, so the integration
        imports nothing until it is. Left alone for a status code this client
        does not know.
        """
        issue_id = issue_id_for(ISSUE_METER_NOT_COMMISSIONED, self.meter.meter_serial)
        if account.meter_status in (METER_STATUS_PENDING, METER_STATUS_NONE):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_METER_NOT_COMMISSIONED,
                translation_placeholders={"serial": self.meter.meter_serial},
            )
        elif account.meter_status == METER_STATUS_COMMISSIONED:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def _async_fetch_alerts(self) -> AlertStatus | None:
        """Fetch leak and high-usage alerts, or None if the portal fails.

        A failure here must not abort the refresh: the statistics import has
        already succeeded and is what the Energy dashboard depends on. Logged
        once when it starts failing and once when it recovers.
        """
        try:
            alerts = await self.client.async_get_alert_status(self.meter)
        except NWLAccountLockedError:
            raise
        except NWLError as err:
            # Info, once, per Home Assistant's log-when-unavailable rule: the
            # entities already show the outage.
            log = _LOGGER.debug if self._alerts_failing else _LOGGER.info
            log(
                "Could not read leak and high usage alerts for meter %s: %s",
                self.meter.meter_serial,
                err,
            )
            self._alerts_failing = True
            return None
        if self._alerts_failing:
            _LOGGER.info(
                "Leak and high usage alerts are readable again for meter %s",
                self.meter.meter_serial,
            )
        self._alerts_failing = False
        return alerts

    def _set_progress_failed(self, status: str) -> None:
        """Record a failed fetch, and when the next attempt is due."""
        self.progress.status = status
        self.progress.estimated_finish = None
        self.progress.next_attempt = (
            datetime.now(UTC) + self.update_interval
            if status == IMPORT_RETRYING and self.update_interval
            else None
        )
        # Home Assistant does not notify listeners of a failure that follows a
        # failure, so the import sensor would otherwise stay on "importing".
        self.async_update_listeners()

    def _retry_delay(self) -> timedelta:
        """Return the backoff schedule's next delay."""
        delays = RETRY_DELAYS_MINUTES
        if self._failed_attempts < len(delays):
            return timedelta(minutes=delays[self._failed_attempts])
        return timedelta(hours=UPDATE_INTERVAL_HOURS)

    def _retry_later(self) -> None:
        """Schedule the next attempt after a failed refresh, backing off."""
        self.update_interval = self._retry_delay()
        self._failed_attempts += 1
        self._set_progress_failed(IMPORT_RETRYING)

    @callback
    def _async_grace_ended(self, _now: datetime) -> None:
        """Let the data entities go unavailable now the grace has run out."""
        self._unsub_grace_end = None
        self.async_update_listeners()

    def _cancel_grace_end(self) -> None:
        """Cancel the pending end-of-grace timer, if any."""
        if self._unsub_grace_end is not None:
            self._unsub_grace_end()
            self._unsub_grace_end = None

    async def _async_fetch_window(
        self, today: date, window_days: int
    ) -> tuple[list[HourlyReading], set[date], set[date]]:
        """Fetch hourly readings for ``window_days`` before ``today``, and today.

        Returns the readings, the days that came back complete, and the
        complete days with no estimated hours.

        A day the portal reports as empty is simply absent from the result. That
        is normal for the most recent day or two and is stable between runs, so
        the recomputed sums stay consistent.

        A failed request is deliberately *not* swallowed. Dropping a day we had
        previously imported would lower every sum after it, which the Energy
        dashboard reads as a meter reset. Aborting the whole refresh and
        retrying later leaves the stored statistics untouched instead.
        """
        started = datetime.now(UTC)
        progress = self.progress = ImportProgress(
            days_total=window_days + 1, started=started
        )
        self.async_update_listeners()

        readings: list[HourlyReading] = []
        complete: set[date] = set()
        settled: set[date] = set()
        for offset in range(window_days, -1, -1):
            day: date = today - timedelta(days=offset)
            day_readings = await self.client.async_get_hourly(self.meter, day)
            readings.extend(day_readings)
            if len(day_readings) >= full_day_hours(day):
                complete.add(day)
                if not any(reading.estimated for reading in day_readings):
                    settled.add(day)

            # One portal call per day, so the time per day so far is a fair
            # guide to the time left.
            progress.days_done += 1
            now = datetime.now(UTC)
            remaining = progress.days_total - progress.days_done
            progress.estimated_finish = (
                now + (now - started) / progress.days_done * remaining
                if remaining
                else None
            )
            self.async_update_listeners()

        progress.status = IMPORT_COMPLETE
        readings.sort(key=lambda item: item.start)
        return readings, complete, settled

    def _record_day_status(
        self, today: date, window_days: int, complete: set[date], settled: set[date]
    ) -> None:
        """Replace the fetched days' status; forget days past the lookback."""
        oldest_fetched = today - timedelta(days=window_days)
        oldest_kept = today - timedelta(days=self.lookback_days)

        def merge(known: set[date], fetched: set[date]) -> set[date]:
            kept = {day for day in known if oldest_kept <= day < oldest_fetched}
            return kept | {day for day in fetched if day >= oldest_kept}

        self._complete_days = merge(self._complete_days, complete)
        self._settled_days = merge(self._settled_days, settled)

    async def _async_last_statistic(self, statistic_id: str) -> LastStatistic | None:
        """Return the newest stored row, however old."""
        stats = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, statistic_id, False, {"sum"}
        )
        rows = stats.get(statistic_id) or []
        if not rows:
            return None
        return LastStatistic(
            datetime.fromtimestamp(rows[0]["start"], UTC), rows[0].get("sum")
        )

    async def _async_baseline_sum(
        self,
        first_hour: datetime,
        statistic_id: str,
        last: LastStatistic | None,
    ) -> float:
        """Return the running sum recorded immediately before ``first_hour``.

        Re-importing a window means recomputing its cumulative sums, and those
        have to continue from whatever total already stands before the window
        starts, or the Energy dashboard would show a step change.

        ``last`` is the newest stored row. When it predates the window its sum
        is the answer directly, however long Home Assistant was down.
        Otherwise the row just before the window is looked up: first in the
        30 days before it, then, if a long gap in the portal's data left that
        empty, across all history.
        """
        baseline = baseline_from_last(first_hour, last)
        if baseline is not None:
            return baseline

        for lookup_start in (
            first_hour - timedelta(days=DEFAULT_INITIAL_DAYS),
            datetime.fromtimestamp(0, UTC),
        ):
            stats = await get_instance(self.hass).async_add_executor_job(
                partial(
                    statistics_during_period,
                    self.hass,
                    lookup_start,
                    first_hour,
                    {statistic_id},
                    "hour",
                    None,
                    {"sum"},
                )
            )
            rows = stats.get(statistic_id) or []
            if rows:
                last_sum = rows[-1].get("sum")
                return float(last_sum) if last_sum is not None else 0.0
        return 0.0

    async def _async_write_statistics(
        self, readings: list[HourlyReading], baseline: float
    ) -> None:
        """Write the window as external statistics."""
        metadata = _metadata(
            f"Water consumption ({self.meter.meter_serial})",
            self.statistic_id,
            UnitOfVolume.LITERS,
            _UNIT_CLASS_VOLUME,
        )

        running = baseline
        statistics: list[StatisticData] = []
        for reading in readings:
            running += reading.litres
            statistics.append(
                StatisticData(
                    start=reading.start,
                    state=reading.litres,
                    sum=running,
                )
            )

        async_add_external_statistics(self.hass, metadata, statistics)
        _LOGGER.debug(
            "Imported %s hourly statistics for %s (%.1f L in window)",
            len(statistics),
            self.statistic_id,
            running - baseline,
        )

    async def _async_write_cost_statistics(
        self, readings: list[HourlyReading], baseline: float
    ) -> None:
        """Write the window's cost as a second external statistic.

        The portal returns a ``MonetaryValue`` alongside every hourly reading,
        so the Energy dashboard's optional cost tracker can be fed from the
        supplier's own figures rather than from a rate we guess at.

        Each hourly value is rounded to the penny at source, so an hour using
        only a litre or two reports 0.00 and its fraction of a penny is lost.
        The running total therefore drifts slightly below the portal's own daily
        cost. Summing what the portal actually reports is still preferable to
        inventing a unit rate, which would go stale at the next tariff change.
        """

        metadata = _metadata(
            f"Water cost ({self.meter.meter_serial})",
            self.cost_statistic_id,
            CURRENCY_GBP,
            _UNIT_CLASS_NONE,
        )

        running = baseline
        statistics: list[StatisticData] = []
        for reading in readings:
            running += reading.cost
            statistics.append(
                StatisticData(
                    start=reading.start,
                    state=reading.cost,
                    # Costs are pennies; carrying float error into a cumulative
                    # sum would show up as fractions of a penny in the UI.
                    sum=round(running, 2),
                )
            )

        async_add_external_statistics(self.hass, metadata, statistics)
        _LOGGER.debug(
            "Imported %s hourly cost statistics for %s (%.2f %s in window)",
            len(statistics),
            self.cost_statistic_id,
            running - baseline,
            CURRENCY_GBP,
        )

    def _summarise(
        self,
        readings: list[HourlyReading],
        baseline: float,
        cost_baseline: float | None,
    ) -> ImportResult:
        latest = readings[-1]
        # Group by the portal's own day boundaries so the daily total lines up
        # with what the website shows.
        by_day: dict[date, float] = defaultdict(float)
        cost_by_day: dict[date, float] = defaultdict(float)
        for reading in readings:
            local_day = reading.start.astimezone(SITE_TZ).date()
            by_day[local_day] += reading.litres
            cost_by_day[local_day] += reading.cost
        days = set(by_day)

        # Report the most recent *complete* day. British Summer Time puts the
        # final reading of a UTC day into the next local day, so the newest day
        # in the window is routinely a single hour -- reporting that would show
        # a near-zero total that looks like a fault. Fall back to the newest day
        # only when nothing complete has been published yet.
        hours_per_day: Counter[date] = Counter(
            reading.start.astimezone(SITE_TZ).date() for reading in readings
        )
        complete = [
            day for day, hours in hours_per_day.items() if hours >= full_day_hours(day)
        ]
        latest_day = max(complete) if complete else max(days)
        latest_day_litres = by_day[latest_day]
        estimated_hours = sum(
            1
            for reading in readings
            if reading.estimated
            and reading.start.astimezone(SITE_TZ).date() == latest_day
        )
        return ImportResult(
            statistic_id=self.statistic_id,
            cost_statistic_id=self.cost_statistic_id if self.write_cost else None,
            latest_day_cost=round(cost_by_day[latest_day], 2),
            total_cost=(
                round(cost_baseline + sum(r.cost for r in readings), 2)
                if cost_baseline is not None
                else None
            ),
            hours_imported=len(readings),
            days_with_data=len(days),
            latest_reading_start=latest.start,
            latest_day_litres=round(latest_day_litres, 1),
            total_litres=round(baseline + sum(r.litres for r in readings), 1),
            latest_day=latest_day,
            latest_day_complete=bool(complete),
            latest_day_estimated_hours=estimated_hours,
        )


class NorthumbrianWaterIncidentCoordinator(DataUpdateCoordinator[list[SupplyIncident]]):
    """Polls the supply incidents the portal lists near the property.

    Separate from the readings import: incidents start and end within hours, so
    the six-hour import cycle would report most of them late or not at all. The
    call needs no login and is small, and a failure here leaves the import
    untouched.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        client: NorthumbrianWaterClient,
        readings: NorthumbrianWaterCoordinator,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} {readings.meter.meter_serial} incidents",
            update_interval=timedelta(minutes=INCIDENT_UPDATE_INTERVAL_MINUTES),
        )
        self.client = client
        self.meter = readings.meter
        self._readings = readings

    @callback
    def async_readings_updated(self) -> None:
        """Poll as soon as the location is known, if not polled yet.

        Called at setup, for a saved location, and after each readings
        refresh, since a first install learns it from the background import.
        """
        if self.data is None and self._readings.location is not None:
            self.config_entry.async_create_background_task(
                self.hass, self.async_request_refresh(), f"{self.name} first poll"
            )

    async def _async_update_data(self) -> list[SupplyIncident]:
        location = self._readings.location
        if location is None:
            # No grid reference yet, or the portal has none for the property.
            raise UpdateFailed("The property's location is not known")
        try:
            return await self.client.async_get_supply_incidents(location)
        except NWLError as err:
            raise UpdateFailed(str(err)) from err
