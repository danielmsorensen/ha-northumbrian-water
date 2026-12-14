"""Tests for how the readings refresh rides out portal failures.

A failed refresh retries on a backoff schedule, data entities keep their last
values for a day after the last success, and the alerts go unavailable at once.
Driven through real setup and time travel, as Home Assistant would run it.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.northumbrian_water.api import (
    NWLApiError,
    NWLAuthError,
    NWLConnectionError,
    NWLSessionError,
)
from custom_components.northumbrian_water.const import DOMAIN

from .conftest import METER, NOW, FakePortal, reauth_started

pytestmark = pytest.mark.usefixtures("recorder_mock")

# The agreed retry schedule after a failed refresh, then the usual interval.
RETRY_DELAYS = [
    timedelta(minutes=15),
    timedelta(minutes=30),
    timedelta(hours=1),
    timedelta(hours=2),
    timedelta(hours=4),
    timedelta(hours=6),
    timedelta(hours=6),
]


async def _setup(
    hass: HomeAssistant, entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    hass.config.currency = "GBP"
    freezer.move_to(NOW)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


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


def _import_status(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> tuple[str, datetime | None]:
    """Return the history import state and its next_attempt attribute."""
    state = hass.states.get(_entity_id(entity_registry, "sensor", "history_import"))
    assert state is not None
    return state.state, state.attributes["next_attempt"]


@pytest.mark.parametrize(
    "error",
    [
        NWLSessionError("rebuild refused"),
        NWLConnectionError("unreachable"),
        NWLApiError("boom"),
        RuntimeError("unexpected"),
    ],
)
async def test_failure_keeps_data_and_retries_with_backoff(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    error: Exception,
) -> None:
    """Retries at 15 m, 30 m, 1 h, 2 h, 4 h, then every 6 h; data stays."""
    await _setup(hass, mock_config_entry, freezer)
    usage = _entity_id(entity_registry, "sensor", "last_full_day_usage")
    reading = _entity_id(entity_registry, "sensor", "meter_reading")
    leak = _entity_id(entity_registry, "binary_sensor", "leak")
    high_usage = _entity_id(entity_registry, "binary_sensor", "high_usage")
    usage_before = _state(hass, usage)
    reading_before = _state(hass, reading)
    assert _state(hass, leak) == "off"

    mock_client.async_get_hourly.side_effect = error
    await _advance(hass, freezer, timedelta(hours=6))

    assert _state(hass, usage) == usage_before
    assert _state(hass, reading) == reading_before
    assert _state(hass, leak) == STATE_UNAVAILABLE
    assert _state(hass, high_usage) == STATE_UNAVAILABLE

    for delay in RETRY_DELAYS:
        status, next_attempt = _import_status(hass, entity_registry)
        assert status == "retrying"
        assert next_attempt == dt_util.utcnow() + delay
        calls = mock_client.async_get_hourly.await_count
        await _advance(hass, freezer, delay - timedelta(minutes=1))
        assert mock_client.async_get_hourly.await_count == calls
        await _advance(hass, freezer, timedelta(minutes=1))
        assert mock_client.async_get_hourly.await_count == calls + 1


async def test_success_restores_alerts_and_usual_interval(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """A success resets the backoff: the next failure retries at 15 m again."""
    await _setup(hass, mock_config_entry, freezer)
    leak = _entity_id(entity_registry, "binary_sensor", "leak")

    mock_client.async_get_hourly.side_effect = NWLApiError("boom")
    await _advance(hass, freezer, timedelta(hours=6))
    await _advance(hass, freezer, timedelta(minutes=15))
    assert _import_status(hass, entity_registry)[1] == dt_util.utcnow() + timedelta(
        minutes=30
    )

    mock_client.async_get_hourly.side_effect = portal.get_hourly
    await _advance(hass, freezer, timedelta(minutes=30))

    assert _state(hass, leak) == "off"
    status, next_attempt = _import_status(hass, entity_registry)
    assert status == "complete"
    assert next_attempt is None
    calls = mock_client.async_get_hourly.await_count
    await _advance(hass, freezer, timedelta(hours=6) - timedelta(minutes=1))
    assert mock_client.async_get_hourly.await_count == calls

    mock_client.async_get_hourly.side_effect = NWLApiError("boom")
    await _advance(hass, freezer, timedelta(minutes=1))
    assert _import_status(hass, entity_registry) == (
        "retrying",
        dt_util.utcnow() + timedelta(minutes=15),
    )


async def test_data_unavailable_a_day_after_last_success(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """Data entities hold their values for 24 h, then go unavailable."""
    await _setup(hass, mock_config_entry, freezer)
    usage = _entity_id(entity_registry, "sensor", "last_full_day_usage")
    usage_before = _state(hass, usage)

    mock_client.async_get_hourly.side_effect = NWLApiError("boom")
    await _advance(hass, freezer, timedelta(hours=24) - timedelta(minutes=1))
    assert _state(hass, usage) == usage_before

    await _advance(hass, freezer, timedelta(minutes=2))
    assert _state(hass, usage) == STATE_UNAVAILABLE
    # The import sensor reports the failure rather than vanishing.
    assert _import_status(hass, entity_registry)[0] == "retrying"

    # The retry due 15 minutes after that first failure succeeds.
    mock_client.async_get_hourly.side_effect = portal.get_hourly
    await _advance(hass, freezer, timedelta(hours=2))
    assert _state(hass, usage) == usage_before


async def test_auth_failure_stops_polling(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Refused credentials start reauth and no retry follows."""
    await _setup(hass, mock_config_entry, freezer)

    mock_client.async_get_hourly.side_effect = NWLAuthError("refused")
    await _advance(hass, freezer, timedelta(hours=6))
    calls = mock_client.async_get_hourly.await_count

    assert reauth_started(hass)
    assert _import_status(hass, entity_registry) == ("failed", None)
    await _advance(hass, freezer, timedelta(hours=12))
    assert mock_client.async_get_hourly.await_count == calls


async def test_repeated_failures_log_one_error(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A run of failed retries logs at error level once, not every attempt."""
    await _setup(hass, mock_config_entry, freezer)

    mock_client.async_get_hourly.side_effect = NWLApiError("boom")
    caplog.clear()
    await _advance(hass, freezer, timedelta(hours=6))
    for delay in RETRY_DELAYS[:4]:
        await _advance(hass, freezer, delay)

    errors = [
        record
        for record in caplog.records
        if record.levelno >= logging.ERROR
        and record.name.startswith("custom_components.northumbrian_water")
        # The incident poll fails on its own: the fake account has no location.
        and "incidents" not in record.getMessage()
    ]
    assert len(errors) == 1
