"""Tests for the state saved across restarts and reloads.

After a good import, a reload shows every sensor's last value before the
portal is asked for anything, and the refresh that follows fetches only the
days not yet settled. Driven through real setup and reload.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import get_instance
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.northumbrian_water.api import (
    METER_STATUS_COMMISSIONED,
    AccountInfo,
    AlertStatus,
    HourlyReading,
    Instalment,
    MeterInfo,
    NWLApiError,
    PremiseLocation,
    Transaction,
)
from custom_components.northumbrian_water.const import (
    CONF_COST_STATISTIC,
    DOMAIN,
    EVENT_NEW_DATA,
)
from custom_components.northumbrian_water.coordinator import (
    cost_statistic_id_for,
    statistic_id_for,
)

from .conftest import METER, NOW, FakePortal, make_day

pytestmark = pytest.mark.usefixtures("recorder_mock")

# Where Home Assistant's storage keeps each entry's saved state.
STORE_KEY = f"{DOMAIN}.{{}}"


async def _setup(
    hass: HomeAssistant, entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    hass.config.currency = "GBP"
    freezer.move_to(NOW)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)


def _entity_id(entity_registry: er.EntityRegistry, platform: str, key: str) -> str:
    entity_id = entity_registry.async_get_entity_id(
        platform, DOMAIN, f"{METER.meter_serial}_{key}"
    )
    assert entity_id is not None
    return entity_id


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


class _Gate:
    """Holds every hourly fetch until released, recording the days asked for."""

    def __init__(self, portal: FakePortal) -> None:
        self._portal = portal
        self.open = asyncio.Event()
        self.days: list[date] = []

    async def get_hourly(self, meter: MeterInfo, day: date) -> list[HourlyReading]:
        await self.open.wait()
        self.days.append(day)
        return await self._portal.get_hourly(meter, day)


async def test_reload_shows_last_values_before_any_fetch(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """Entities carry their saved values while the post-reload fetch waits."""
    await _setup(hass, mock_config_entry, freezer)
    keys = [
        ("sensor", "last_full_day_usage"),
        ("sensor", "last_full_day_cost"),
        ("sensor", "meter_reading"),
        ("sensor", "account_balance"),
        ("binary_sensor", "leak"),
    ]
    before = {key: _state(hass, _entity_id(entity_registry, *key)) for key in keys}
    assert STATE_UNKNOWN not in before.values()
    assert STATE_UNAVAILABLE not in before.values()

    gate = _Gate(portal)
    mock_client.async_get_hourly.side_effect = gate.get_hourly
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    try:
        assert not gate.days
        after = {key: _state(hass, _entity_id(entity_registry, *key)) for key in keys}
        assert after == before
    finally:
        gate.open.set()
        await hass.async_block_till_done(wait_background_tasks=True)


def _days_fetched(mock_client: MagicMock) -> list[date]:
    return [call.args[1] for call in mock_client.async_get_hourly.await_args_list]


async def test_reload_fetches_only_unsettled_days(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Settled days are not fetched again; the portal's revision days are."""
    await _setup(hass, mock_config_entry, freezer)
    mock_client.async_get_hourly.reset_mock()

    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    today = NOW.date()
    # Days 4 to 10 back came complete with actual reads; the last three days
    # may still be revised, and today is always fetched.
    assert _days_fetched(mock_client) == [
        today - timedelta(days=n) for n in (3, 2, 1, 0)
    ]


async def test_saved_state_lost_with_history_fetches_lookback(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Stored statistics, no saved state: the usual window, not 30 days."""
    await _setup(hass, mock_config_entry, freezer)
    hass_storage.pop(STORE_KEY.format(mock_config_entry.entry_id))
    mock_client.async_get_hourly.reset_mock()

    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    today = NOW.date()
    assert _days_fetched(mock_client) == [
        today - timedelta(days=n) for n in range(10, -1, -1)
    ]


async def test_empty_recorder_fetches_thirty_days(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A saved state but no statistics for the meter: the 30 day import."""
    await _setup(hass, mock_config_entry, freezer)
    get_instance(hass).async_clear_statistics(
        [
            statistic_id_for(METER.meter_serial),
            cost_statistic_id_for(METER.meter_serial),
        ]
    )
    await async_wait_recording_done(hass)
    mock_client.async_get_hourly.reset_mock()

    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    today = NOW.date()
    assert _days_fetched(mock_client) == [
        today - timedelta(days=n) for n in range(30, -1, -1)
    ]


@pytest.mark.parametrize(
    "stored",
    [
        # Formats this version cannot read: older, and newer after a downgrade.
        {"version": 0, "data": {"settled_days": []}},
        {"version": 2, "data": {"settled_days": []}},
        # Damaged: wrong shapes and types.
        {"version": 1, "data": ["not", "an", "object"]},
        {"version": 1, "data": {"settled_days": "2026-01-10"}},
        {"version": 1, "data": {"result": {"statistic_id": 7}}},
        {"version": 1, "data": {"last_success_time": "2026-01-20T12:00:00"}},
    ],
)
async def test_unusable_saved_state_is_ignored(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    stored: dict[str, Any],
) -> None:
    """Setup carries on as a fresh install would, and logs only at debug."""
    hass_storage[STORE_KEY.format(mock_config_entry.entry_id)] = stored
    caplog.set_level(logging.DEBUG)

    await _setup(hass, mock_config_entry, freezer)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_client.async_get_hourly.await_count == 31
    assert mock_config_entry.runtime_data.coordinator.last_update_success
    ignored = [r for r in caplog.records if "Ignoring" in r.getMessage()]
    assert [r.levelno for r in ignored] == [logging.DEBUG]
    # The next successful refresh replaces it.
    assert hass_storage[STORE_KEY.format(mock_config_entry.entry_id)]["version"] == 1


async def test_new_data_event_across_reload(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """A day announced before a reload is not announced again; a newer one is."""
    await _setup(hass, mock_config_entry, freezer)
    events = async_capture_events(hass, EVENT_NEW_DATA)

    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert events == []

    # Published while Home Assistant was down.
    newest = NOW.date() - timedelta(days=1)
    portal.days[newest] = make_day(newest)
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [event.data["day"] for event in events] == [newest.isoformat()]


async def test_incidents_poll_at_once_with_saved_location(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """The incident lookup does not wait for the readings import after a reload."""
    location = PremiseLocation(easting="425000", northing="564000", postcode="NE1 1AA")
    mock_client.async_get_account_info.return_value = AccountInfo(
        meter_status=METER_STATUS_COMMISSIONED, location=location
    )
    mock_client.async_get_supply_incidents.side_effect = None
    mock_client.async_get_supply_incidents.return_value = []
    await _setup(hass, mock_config_entry, freezer)
    mock_client.async_get_supply_incidents.reset_mock()

    gate = _Gate(portal)
    mock_client.async_get_hourly.side_effect = gate.get_hourly
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    try:
        assert not gate.days
        mock_client.async_get_supply_incidents.assert_awaited_once_with(location)
    finally:
        gate.open.set()
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_grace_counts_from_saved_success(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Values restored while the portal fails go unavailable a day after the
    last success before the reload, not a day after the reload."""
    await _setup(hass, mock_config_entry, freezer)
    usage = _entity_id(entity_registry, "sensor", "last_full_day_usage")
    usage_before = _state(hass, usage)

    mock_client.async_get_hourly.side_effect = NWLApiError("boom")
    freezer.tick(timedelta(hours=20))
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, usage) == usage_before

    freezer.tick(timedelta(hours=4, minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, usage) == STATE_UNAVAILABLE


async def test_saved_state_removed_with_entry(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Removing the entry deletes its saved state."""
    await _setup(hass, mock_config_entry, freezer)
    key = STORE_KEY.format(mock_config_entry.entry_id)
    assert key in hass_storage

    await hass.config_entries.async_remove(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert key not in hass_storage


async def test_reload_restores_the_whole_result(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """Every part of the last result survives, nested values included."""
    mock_client.async_get_account_info.return_value = AccountInfo(
        balance=-3.5,
        next_payment_date=date(2026, 2, 1),
        meter_status=METER_STATUS_COMMISSIONED,
        occupiers=2,
        location=PremiseLocation(easting="1", northing="2", postcode="NE1 1AA"),
    )
    mock_client.async_get_alert_status.return_value = AlertStatus(
        leak=True, high_usage=False, codes=(1, 99)
    )
    mock_client.async_get_transactions.side_effect = None
    mock_client.async_get_transactions.return_value = [
        Transaction(day=date(2026, 1, 5), kind=2, amount=-30, method="Direct debit")
    ]
    mock_client.async_get_payment_plan.side_effect = None
    mock_client.async_get_payment_plan.return_value = [
        Instalment(due_date=date(2026, 2, 5), amount=30.0)
    ]
    await _setup(hass, mock_config_entry, freezer)
    before = mock_config_entry.runtime_data.coordinator.data
    assert before.daily_average is not None

    gate = _Gate(portal)
    mock_client.async_get_hourly.side_effect = gate.get_hourly
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    try:
        assert mock_config_entry.runtime_data.coordinator.data == before
    finally:
        gate.open.set()
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_result_past_grace_not_restored(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """A result over a day old is not shown again after a reload."""
    await _setup(hass, mock_config_entry, freezer)
    usage = _entity_id(entity_registry, "sensor", "last_full_day_usage")

    mock_client.async_get_hourly.side_effect = NWLApiError("boom")
    freezer.tick(timedelta(hours=25))
    gate = _Gate(portal)
    mock_client.async_get_hourly.side_effect = gate.get_hourly
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    try:
        assert _state(hass, usage) == STATE_UNKNOWN
    finally:
        gate.open.set()
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_enabling_cost_imports_thirty_days(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A newly enabled cost statistic gets the 30 day import, not 4 days."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, options={CONF_COST_STATISTIC: False}
    )
    await _setup(hass, mock_config_entry, freezer)
    mock_client.async_get_hourly.reset_mock()

    hass.config_entries.async_update_entry(
        mock_config_entry, options={CONF_COST_STATISTIC: True}
    )
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    today = NOW.date()
    assert _days_fetched(mock_client) == [
        today - timedelta(days=n) for n in range(30, -1, -1)
    ]


async def test_reload_after_long_downtime_fills_the_gap(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """Down longer than the lookback: the reload reaches back to the newest
    stored day rather than only the unsettled days."""
    await _setup(hass, mock_config_entry, freezer)
    newest_stored = NOW.date() - timedelta(days=2)
    for offset in range(1, 16):
        day = newest_stored + timedelta(days=offset)
        portal.days[day] = make_day(day)
    freezer.tick(timedelta(days=15))
    mock_client.async_get_hourly.reset_mock()

    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    today = NOW.date() + timedelta(days=15)
    days = (today - newest_stored).days
    assert _days_fetched(mock_client) == [
        today - timedelta(days=n) for n in range(days, -1, -1)
    ]
