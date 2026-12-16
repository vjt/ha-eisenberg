"""Base class for the entities of one Arlo device."""

from __future__ import annotations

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

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.device_is_reachable(self._device.device_id)
