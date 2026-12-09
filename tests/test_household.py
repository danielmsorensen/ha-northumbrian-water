"""Tests for the usage per person and usage band sensors, and the closed-account repair."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.northumbrian_water.api import (
    METER_STATUS_COMMISSIONED,
    AccountInfo,
    NWLApiError,
)
from custom_components.northumbrian_water.const import CONF_LOOKBACK_DAYS, DOMAIN
from custom_components.northumbrian_water.coordinator import (
    ISSUE_ACCOUNT_CLOSED,
    issue_id_for,
)

from .conftest import METER, NOW, FakePortal, make_day

pytestmark = pytest.mark.usefixtures("recorder_mock")


def _day(offset: int) -> date:
    return NOW.date() - timedelta(days=offset)


def _account(**values: object) -> AccountInfo:
    return AccountInfo(meter_status=METER_STATUS_COMMISSIONED, **values)


async def _setup(
    hass: HomeAssistant, entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    hass.config.currency = "GBP"
    freezer.move_to(NOW)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)


async def _refresh(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)


def _state(hass: HomeAssistant, entity_registry: er.EntityRegistry, key: str) -> State:
    entity_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"{METER.meter_serial}_{key}"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    return state


def _week_mean(portal: FakePortal, newest: int) -> float:
    """Mean daily litres over the 7 days ending ``newest`` days ago."""
    days = [_day(offset) for offset in range(newest, newest + 7)]
    return sum(r.litres for day in days for r in portal.days[day]) / 7


async def test_usage_per_person_and_band(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """The week's household mean, per person and against the 2-person bands."""
    mock_client.async_get_account_info.return_value = _account(occupiers=2)
    await _setup(hass, mock_config_entry, freezer)

    mean = _week_mean(portal, 2)
    per_person = _state(hass, entity_registry, "usage_per_person")
    assert float(per_person.state) == pytest.approx(round(mean / 2, 1))
    assert per_person.attributes["state_class"] == "measurement"
    assert per_person.attributes["household_litres_per_day"] == round(mean, 1)
    assert per_person.attributes["occupiers"] == 2
    assert per_person.attributes["days"] == 7
    assert per_person.attributes["period_start"] == _day(8).isoformat()
    assert per_person.attributes["period_end"] == _day(2).isoformat()

    # make_day's ~85 L/day is well inside "low" for two people (<= 192).
    band = _state(hass, entity_registry, "usage_band")
    assert band.state == "low"
    assert band.attributes["unofficial"] is True
    assert band.attributes["low_up_to"] == 192
    assert band.attributes["above_average_up_to"] == 492
    assert "state_class" not in band.attributes

    # Heavier use moves the band, and six people share the 5+ row.
    for offset in range(2, 9):
        portal.days[_day(offset)] = make_day(_day(offset), litres_offset=20)
    mock_client.async_get_account_info.return_value = _account(occupiers=6)
    # Those days were already settled, so a routine refresh would not fetch
    # them again; a reload re-imports the whole window.
    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)
    band = _state(hass, entity_registry, "usage_band")
    assert band.state == "above_average"
    assert band.attributes["average_up_to"] == 466


async def test_short_lookback_reads_stored_hours(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """A window shorter than a week still averages seven days, from statistics."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, options={CONF_LOOKBACK_DAYS: 3}
    )
    mock_client.async_get_account_info.return_value = _account(occupiers=1)
    await _setup(hass, mock_config_entry, freezer)

    # Yesterday arrives: the week is now days 1..7, the window only 0..3.
    portal.days[_day(1)] = make_day(_day(1))
    mock_client.async_get_hourly.reset_mock()
    await _refresh(hass, mock_config_entry)
    assert mock_client.async_get_hourly.await_count == 4

    state = _state(hass, entity_registry, "usage_per_person")
    assert state.attributes["days"] == 7
    assert state.attributes["period_end"] == _day(1).isoformat()
    assert float(state.state) == pytest.approx(round(_week_mean(portal, 1), 1))


async def test_household_sensors_need_account(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Unknown without a household size; unavailable without account details."""
    await _setup(hass, mock_config_entry, freezer)
    for key in ("usage_per_person", "usage_band"):
        assert _state(hass, entity_registry, key).state == STATE_UNKNOWN

    mock_client.async_get_account_info.side_effect = NWLApiError("down")
    await _refresh(hass, mock_config_entry)
    for key in ("usage_per_person", "usage_band"):
        assert _state(hass, entity_registry, key).state == STATE_UNAVAILABLE


async def test_account_closed_repair(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Raised while the account is closed, cleared on reopening and on removal."""
    issue_id = issue_id_for(ISSUE_ACCOUNT_CLOSED, METER.meter_serial)
    mock_client.async_get_account_info.return_value = _account(closed=True)
    await _setup(hass, mock_config_entry, freezer)

    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.is_fixable is False
    assert issue.severity is ir.IssueSeverity.ERROR
    assert issue.translation_key == ISSUE_ACCOUNT_CLOSED

    # A read without the account type leaves it as it was.
    mock_client.async_get_account_info.return_value = _account()
    await _refresh(hass, mock_config_entry)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None

    mock_client.async_get_account_info.return_value = _account(closed=False)
    await _refresh(hass, mock_config_entry)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None

    mock_client.async_get_account_info.return_value = _account(closed=True)
    await _refresh(hass, mock_config_entry)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    await hass.config_entries.async_remove(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None
