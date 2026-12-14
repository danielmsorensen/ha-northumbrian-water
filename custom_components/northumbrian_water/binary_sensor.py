"""Alert and supply incident sensors for the Northumbrian Water integration.

The leak and high usage alerts are worked out by the portal itself from the
meter's readings, the same alerts its app pushes, and are refreshed with the
readings every few hours. The supply incident sensor is on while the portal
lists a water supply incident in progress near the property, as the account
page's notification banner does.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import NorthumbrianWaterConfigEntry
from .api import AlertStatus
from .const import DOMAIN
from .coordinator import (
    NorthumbrianWaterCoordinator,
    NorthumbrianWaterIncidentCoordinator,
)
from .entity import NorthumbrianWaterEntity


@dataclass(frozen=True, kw_only=True)
class NWLBinarySensorDescription(BinarySensorEntityDescription):
    """Describes a Northumbrian Water alert."""

    value_fn: Callable[[AlertStatus], bool]


BINARY_SENSORS: tuple[NWLBinarySensorDescription, ...] = (
    NWLBinarySensorDescription(
        key="leak",
        translation_key="leak",
        device_class=BinarySensorDeviceClass.MOISTURE,
        value_fn=lambda alerts: alerts.leak,
    ),
    NWLBinarySensorDescription(
        key="high_usage",
        translation_key="high_usage",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda alerts: alerts.high_usage,
    ),
)

# Entities only read coordinator data, so updates need no limit.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NorthumbrianWaterConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the alert and supply incident binary sensors."""
    coordinator = entry.runtime_data.coordinator
    entities: list[BinarySensorEntity] = [
        NorthumbrianWaterBinarySensor(coordinator, description)
        for description in BINARY_SENSORS
    ]
    entities.append(SupplyIncidentBinarySensor(entry.runtime_data.incidents))
    async_add_entities(entities)


class NorthumbrianWaterBinarySensor(NorthumbrianWaterEntity, BinarySensorEntity):
    """An alert the portal raises for the meter."""

    entity_description: NWLBinarySensorDescription

    def __init__(
        self,
        coordinator: NorthumbrianWaterCoordinator,
        description: NWLBinarySensorDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def _alerts(self) -> AlertStatus | None:
        data = self.coordinator.data
        return data.alerts if data is not None else None

    @property
    def available(self) -> bool:
        """Unavailable rather than off when the alerts could not be read.

        No grace after a failed refresh, unlike the data entities: a stale
        "off" would falsely reassure.
        """
        return self.coordinator.last_update_success and self._alerts is not None

    @property
    def is_on(self) -> bool | None:
        """Return whether the portal is raising this alert."""
        alerts = self._alerts
        return self.entity_description.value_fn(alerts) if alerts is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, list[int]] | None:
        """Expose the raw codes, so an alert type not yet mapped is visible."""
        alerts = self._alerts
        return {"alert_codes": list(alerts.codes)} if alerts is not None else None


class SupplyIncidentBinarySensor(
    CoordinatorEntity[NorthumbrianWaterIncidentCoordinator], BinarySensorEntity
):
    """Whether a supply incident is in progress near the property."""

    _attr_has_entity_name = True
    _attr_translation_key = "supply_incident"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: NorthumbrianWaterIncidentCoordinator) -> None:
        super().__init__(coordinator)
        serial = coordinator.meter.meter_serial
        self._attr_unique_id = f"{serial}_supply_incident"
        # The meter's device, described in full as NorthumbrianWaterEntity
        # does: this platform may be set up first. That base is tied to the
        # readings coordinator, so it cannot be used here.
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, serial)},
            manufacturer="Northumbrian Water",
            name=f"NWL Water Meter ({serial})",
            model="Smart water meter",
            serial_number=serial,
        )

    @property
    def is_on(self) -> bool | None:
        """Return whether any incident is in progress."""
        incidents = self.coordinator.data
        return bool(incidents) if incidents is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """List the incidents, oldest first."""
        incidents = self.coordinator.data
        if incidents is None:
            return None
        return {
            "incidents": [
                {
                    "name": incident.name,
                    "started": incident.started.isoformat(),
                    "planned": incident.planned,
                }
                for incident in incidents
            ]
        }
