"""Tests for a portal lockout of the NWL account.

A lockout never starts reauth: the integration raises a repair saying until
when, makes no login before the lock ends (across reloads too), and clears the
repair once it logs in again. Driven through real setup and time travel.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.northumbrian_water.api import (
    NWLAccountLockedError,
    NWLAccountLockedWebsiteError,
    NWLApiError,
)
from custom_components.northumbrian_water.const import DOMAIN
from custom_components.northumbrian_water.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .conftest import METER, NOW, FakePortal, reauth_started

pytestmark = pytest.mark.usefixtures("recorder_mock")

ISSUE_ID = "account_locked_21m123456"


async def _setup(
    hass: HomeAssistant, entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    hass.config.currency = "GBP"
    await hass.config.async_set_time_zone("Europe/London")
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


async def _reload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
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
    state = hass.states.get(_entity_id(entity_registry, "sensor", "history_import"))
    assert state is not None
    return state.state, state.attributes["next_attempt"]


def _logins(client: MagicMock) -> int:
    """Portal calls that log in: the account bind and every usage fetch."""
    return client.async_bind_account.await_count + client.async_get_hourly.await_count


async def test_lockout_raises_repair_and_waits_for_lock_end(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    issue_registry: ir.IssueRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """No reauth, a repair with the lock end, no login until it has passed."""
    await _setup(hass, mock_config_entry, freezer)
    usage = _entity_id(entity_registry, "sensor", "last_full_day_usage")
    usage_before = _state(hass, usage)

    # 18:00 UK time when it fails; locked until 18:40.
    lock_end = NOW + timedelta(hours=6, minutes=40)
    mock_client.async_get_hourly.side_effect = NWLAccountLockedError("locked", lock_end)
    await _advance(hass, freezer, timedelta(hours=6))

    assert not reauth_started(hass)
    issue = issue_registry.async_get_issue(DOMAIN, ISSUE_ID)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_key == "account_locked"
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["until"] == "18:40"
    assert _state(hass, usage) == usage_before
    status, next_attempt = _import_status(hass, entity_registry)
    assert status == "retrying"
    assert next_attempt is not None
    assert lock_end <= next_attempt <= lock_end + timedelta(minutes=2)

    mock_client.async_get_hourly.side_effect = portal.get_hourly
    calls = _logins(mock_client)
    await _advance(hass, freezer, timedelta(minutes=39))
    assert _logins(mock_client) == calls

    await _advance(hass, freezer, timedelta(minutes=3))
    assert _logins(mock_client) > calls
    assert issue_registry.async_get_issue(DOMAIN, ISSUE_ID) is None
    assert _import_status(hass, entity_registry)[0] == "complete"


@pytest.mark.parametrize(
    ("error", "translation_key"),
    [
        (NWLAccountLockedError("locked"), "account_locked"),
        (NWLAccountLockedWebsiteError("captcha"), "account_locked_website"),
    ],
)
async def test_lockout_without_end_waits_an_hour(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
    error: Exception,
    translation_key: str,
) -> None:
    """A lock with no stated end, or one only the website clears: 1 h."""
    await _setup(hass, mock_config_entry, freezer)

    mock_client.async_get_hourly.side_effect = error
    await _advance(hass, freezer, timedelta(hours=6))

    assert not reauth_started(hass)
    issue = issue_registry.async_get_issue(DOMAIN, ISSUE_ID)
    assert issue is not None
    assert issue.translation_key == translation_key

    mock_client.async_get_hourly.side_effect = portal.get_hourly
    calls = _logins(mock_client)
    await _advance(hass, freezer, timedelta(minutes=59))
    assert _logins(mock_client) == calls
    await _advance(hass, freezer, timedelta(minutes=3))
    assert _logins(mock_client) > calls
    assert issue_registry.async_get_issue(DOMAIN, ISSUE_ID) is None


async def test_failure_after_lock_end_keeps_repair_and_backs_off(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    issue_registry: ir.IssueRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Without a login after the lock, the repair stays; retries back off."""
    await _setup(hass, mock_config_entry, freezer)
    lock_end = NOW + timedelta(hours=6, minutes=40)
    mock_client.async_get_hourly.side_effect = NWLAccountLockedError("locked", lock_end)
    await _advance(hass, freezer, timedelta(hours=6))

    mock_client.async_get_hourly.side_effect = NWLApiError("boom")
    await _advance(hass, freezer, timedelta(minutes=42))

    assert issue_registry.async_get_issue(DOMAIN, ISSUE_ID) is not None
    status, next_attempt = _import_status(hass, entity_registry)
    assert status == "retrying"
    assert next_attempt is not None
    assert next_attempt > lock_end


async def test_lock_honoured_across_reload(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    issue_registry: ir.IssueRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """A reload during the lock neither logs in nor drops the repair."""
    await _setup(hass, mock_config_entry, freezer)
    usage = _entity_id(entity_registry, "sensor", "last_full_day_usage")
    usage_before = _state(hass, usage)
    lock_end = NOW + timedelta(hours=6, minutes=40)
    mock_client.async_get_hourly.side_effect = NWLAccountLockedError("locked", lock_end)
    await _advance(hass, freezer, timedelta(hours=6, minutes=10))

    mock_client.async_get_hourly.side_effect = portal.get_hourly
    calls = _logins(mock_client)
    await _reload(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert _logins(mock_client) == calls
    assert _state(hass, usage) == usage_before
    issue = issue_registry.async_get_issue(DOMAIN, ISSUE_ID)
    assert issue is not None
    assert issue.translation_placeholders["until"] == "18:40"

    await _advance(hass, freezer, timedelta(minutes=29))
    assert _logins(mock_client) == calls
    await _advance(hass, freezer, timedelta(minutes=3))
    assert mock_client.async_bind_account.await_count == 2
    assert mock_client.async_get_hourly.await_count > 0
    assert issue_registry.async_get_issue(DOMAIN, ISSUE_ID) is None


@pytest.mark.parametrize(
    ("error", "wait"),
    [
        (NWLAccountLockedError("locked", NOW + timedelta(minutes=40)), 40),
        (NWLAccountLockedWebsiteError("captcha"), 60),
    ],
)
async def test_lockout_at_setup_completes_setup(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    issue_registry: ir.IssueRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    error: Exception,
    wait: int,
) -> None:
    """Setup finishes, raises the repair, and imports once the lock ends."""
    mock_client.async_bind_account.side_effect = error
    await _setup(hass, mock_config_entry, freezer)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert not reauth_started(hass)
    assert issue_registry.async_get_issue(DOMAIN, ISSUE_ID) is not None
    assert mock_client.async_get_hourly.await_count == 0
    usage = _entity_id(entity_registry, "sensor", "last_full_day_usage")
    assert _state(hass, usage) == STATE_UNAVAILABLE

    mock_client.async_bind_account.side_effect = None
    await _advance(hass, freezer, timedelta(minutes=wait - 1))
    assert mock_client.async_bind_account.await_count == 1
    assert mock_client.async_get_hourly.await_count == 0

    await _advance(hass, freezer, timedelta(minutes=3))
    assert mock_client.async_bind_account.await_count == 2
    assert mock_client.async_get_hourly.await_count > 0
    assert _state(hass, usage) != STATE_UNAVAILABLE
    assert issue_registry.async_get_issue(DOMAIN, ISSUE_ID) is None


async def test_lockout_at_reload_keeps_saved_values(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    issue_registry: ir.IssueRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A lockout at setup still shows the values saved by the last run."""
    await _setup(hass, mock_config_entry, freezer)
    usage = _entity_id(entity_registry, "sensor", "last_full_day_usage")
    usage_before = _state(hass, usage)

    mock_client.async_bind_account.side_effect = NWLAccountLockedError(
        "locked", NOW + timedelta(minutes=40)
    )
    calls = mock_client.async_get_hourly.await_count
    await _reload(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert not reauth_started(hass)
    assert _state(hass, usage) == usage_before
    assert issue_registry.async_get_issue(DOMAIN, ISSUE_ID) is not None
    assert mock_client.async_get_hourly.await_count == calls


async def test_diagnostics_show_lock_end(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """Diagnostics say until when the account is locked, and clear it after."""
    await _setup(hass, mock_config_entry, freezer)
    diagnostics = await async_get_config_entry_diagnostics(hass, mock_config_entry)
    assert diagnostics["locked_until"] is None

    lock_end = NOW + timedelta(hours=6, minutes=40)
    mock_client.async_get_hourly.side_effect = NWLAccountLockedError("locked", lock_end)
    await _advance(hass, freezer, timedelta(hours=6))
    diagnostics = await async_get_config_entry_diagnostics(hass, mock_config_entry)
    assert diagnostics["locked_until"] == "2026-01-20T18:40:00+00:00"

    mock_client.async_get_hourly.side_effect = portal.get_hourly
    await _advance(hass, freezer, timedelta(minutes=42))
    diagnostics = await async_get_config_entry_diagnostics(hass, mock_config_entry)
    assert diagnostics["locked_until"] is None


def _portal_calls(client: MagicMock) -> int:
    """Every call made on the mocked client."""
    return sum(
        getattr(client, name).await_count
        for name in dir(client)
        if name.startswith("async_")
    )


@pytest.mark.parametrize(
    "call",
    ["async_get_alert_status", "async_get_account_info", "async_get_transactions"],
)
async def test_lockout_in_later_call_stops_the_refresh(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    call: str,
) -> None:
    """A lockout after the readings, on a session rebuild, is not swallowed."""
    await _setup(hass, mock_config_entry, freezer)
    lock_end = NOW + timedelta(hours=6, minutes=40)
    getattr(mock_client, call).side_effect = NWLAccountLockedError("locked", lock_end)
    plan_calls = mock_client.async_get_payment_plan.await_count
    await _advance(hass, freezer, timedelta(hours=6))

    assert not reauth_started(hass)
    assert issue_registry.async_get_issue(DOMAIN, ISSUE_ID) is not None
    # Billing's second call comes last: nothing runs after the lockout.
    assert mock_client.async_get_payment_plan.await_count == plan_calls
    calls = _portal_calls(mock_client)
    await _advance(hass, freezer, timedelta(minutes=39))
    assert _portal_calls(mock_client) == calls


async def test_open_ended_lock_honoured_across_reload(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """A lock with no stated end keeps its hour's wait, and its text, too."""
    await _setup(hass, mock_config_entry, freezer)
    mock_client.async_get_hourly.side_effect = NWLAccountLockedWebsiteError("captcha")
    await _advance(hass, freezer, timedelta(hours=6))
    await _advance(hass, freezer, timedelta(minutes=10))

    mock_client.async_get_hourly.side_effect = portal.get_hourly
    calls = _logins(mock_client)
    await _reload(hass, mock_config_entry)

    assert _logins(mock_client) == calls
    issue = issue_registry.async_get_issue(DOMAIN, ISSUE_ID)
    assert issue is not None
    assert issue.translation_key == "account_locked_website"
    assert issue.translation_placeholders["until"] == "19:00"

    await _advance(hass, freezer, timedelta(minutes=49))
    assert _logins(mock_client) == calls
    await _advance(hass, freezer, timedelta(minutes=3))
    assert _logins(mock_client) > calls
