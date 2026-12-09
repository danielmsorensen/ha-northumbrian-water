"""Tests for the last payment sensors and the payment plan attributes."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.northumbrian_water.api import (
    METER_STATUS_COMMISSIONED,
    TRANSACTION_BILL,
    TRANSACTION_PAYMENT,
    AccountInfo,
    Instalment,
    NWLApiError,
    Transaction,
)
from custom_components.northumbrian_water.const import DOMAIN

from .conftest import METER, NOW

pytestmark = pytest.mark.usefixtures("recorder_mock")

TODAY = NOW.date()

TRANSACTIONS = [
    Transaction(day=TODAY - timedelta(days=3), kind=TRANSACTION_BILL, amount=212.34),
    Transaction(
        day=TODAY - timedelta(days=8),
        kind=TRANSACTION_PAYMENT,
        amount=-40.0,
        method="Direct debit",
    ),
    Transaction(
        day=TODAY - timedelta(days=39),
        kind=TRANSACTION_PAYMENT,
        amount=-35.5,
        method="Direct debit",
    ),
]

PLAN = [
    # Already due: no longer upcoming.
    Instalment(due_date=TODAY - timedelta(days=1), amount=40.0),
    Instalment(due_date=TODAY + timedelta(days=20), amount=40.0),
    Instalment(due_date=TODAY + timedelta(days=51), amount=41.5),
]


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


def _mock_billing(client: MagicMock) -> None:
    client.async_get_account_info.return_value = AccountInfo(
        meter_status=METER_STATUS_COMMISSIONED,
        next_payment_amount=40.0,
        next_payment_date=PLAN[1].due_date,
    )
    client.async_get_transactions.side_effect = None
    client.async_get_transactions.return_value = TRANSACTIONS
    client.async_get_payment_plan.side_effect = None
    client.async_get_payment_plan.return_value = PLAN


async def test_last_payment_and_plan(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Newest payment, positive, and the plan's upcoming instalments."""
    _mock_billing(mock_client)
    await _setup(hass, mock_config_entry, freezer)

    payment = _state(hass, entity_registry, "last_payment")
    assert float(payment.state) == 40.0
    assert payment.attributes["unit_of_measurement"] == "GBP"
    assert payment.attributes["payment_method"] == "Direct debit"
    assert "state_class" not in payment.attributes
    payment_date = _state(hass, entity_registry, "last_payment_date")
    assert payment_date.state == (TODAY - timedelta(days=8)).isoformat()

    next_payment = _state(hass, entity_registry, "next_payment")
    assert float(next_payment.state) == 40.0
    assert next_payment.attributes["instalments"] == [
        {"due_date": PLAN[1].due_date.isoformat(), "amount": 40.0},
        {"due_date": PLAN[2].due_date.isoformat(), "amount": 41.5},
    ]
    assert next_payment.attributes["plan_remaining"] == 81.5

    # No active plan, and no payment in the window.
    mock_client.async_get_payment_plan.return_value = []
    mock_client.async_get_transactions.return_value = TRANSACTIONS[:1]
    await _refresh(hass, mock_config_entry)
    next_payment = _state(hass, entity_registry, "next_payment")
    assert next_payment.attributes["instalments"] == []
    assert next_payment.attributes["plan_remaining"] == 0
    assert _state(hass, entity_registry, "last_payment").state == STATE_UNKNOWN
    assert _state(hass, entity_registry, "last_payment_date").state == STATE_UNKNOWN


async def test_billing_failures_do_not_break_refresh(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
    mock_client: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Each failed call hides only its own sensors or attributes."""
    _mock_billing(mock_client)
    mock_client.async_get_transactions.side_effect = NWLApiError("down")
    mock_client.async_get_payment_plan.side_effect = NWLApiError("down")
    await _setup(hass, mock_config_entry, freezer)

    assert mock_config_entry.runtime_data.coordinator.last_update_success
    for key in ("last_payment", "last_payment_date"):
        assert _state(hass, entity_registry, key).state == STATE_UNAVAILABLE
    next_payment = _state(hass, entity_registry, "next_payment")
    assert float(next_payment.state) == 40.0
    assert "instalments" not in next_payment.attributes
    assert _state(hass, entity_registry, "last_full_day_usage").state not in (
        STATE_UNAVAILABLE,
        STATE_UNKNOWN,
    )

    # Recovery of one call does not wait for the other.
    mock_client.async_get_transactions.side_effect = None
    await _refresh(hass, mock_config_entry)
    assert float(_state(hass, entity_registry, "last_payment").state) == 40.0
    assert "instalments" not in _state(hass, entity_registry, "next_payment").attributes
