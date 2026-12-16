"""Base class for the entities of one Arlo device."""

from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from eisenberg import DeviceInfo

from .coordinator import EisenbergCoordinator


class EisenbergDeviceEntity(CoordinatorEntity[EisenbergCoordinator]):
    """An entity of one device: unavailable while that device is offline.

    Availability already follows the event stream (the coordinator's
    last_update_success). On top of that, a device Arlo reports as
    unreachable (a camera with a flat battery, out of its base station's
    range) takes its entities with it, instead of showing its last values as
    if nothing had happened.
    """

    _device: DeviceInfo
    # The availability last written to the state machine.
    _written_available: bool | None = None

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.device_is_reachable(self._device.device_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._written_available = self.available
        self.async_on_remove(
            self.coordinator.async_add_listener(self._write_on_availability_change)
        )

    @callback
    def _write_on_availability_change(self) -> None:
        """Write the state when the device comes or goes.

        Event-like entities (AI detection, doorbell press, doorbell event)
        write only on a new event of their own, so a device turning
        unreachable, or back, would not reach them until that event.
        """
        available = self.available
        if available == self._written_available:
            return
        self._written_available = available
        self.async_write_ha_state()
