"""Base entity for the Northumbrian Water integration."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import BASE_URL
from .const import DOMAIN
from .coordinator import NorthumbrianWaterCoordinator


class NorthumbrianWaterEntity(CoordinatorEntity[NorthumbrianWaterCoordinator]):
    """An entity on the meter's device, fed by the coordinator."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: NorthumbrianWaterCoordinator, key: str) -> None:
        super().__init__(coordinator)
        serial = coordinator.meter.meter_serial
        self._attr_unique_id = f"{serial}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, serial)},
            manufacturer="Northumbrian Water",
            name=f"NWL Water Meter ({serial})",
            model="Smart water meter",
            serial_number=serial,
            configuration_url=f"{BASE_URL}/account/",
        )

    @property
    def available(self) -> bool:
        """Keep the last values through failed refreshes, within the grace."""
        return self.coordinator.last_update_success or self.coordinator.within_grace
