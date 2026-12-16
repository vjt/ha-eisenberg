"""Binary sensor platform for Eisenberg.

Motion detected: from MQTT motionDetected property (resets via MQTT).
Person/Vehicle/Animal: from AI classification in feed/live events
(auto-resets after configurable timeout since MQTT only resets generic motion).
Contact: an all-in-one sensor's (MS1001) contactState, on when open.
Doorbell pressed: a video doorbell's buttonPressed (auto-resets, since Arlo
never reports the release).
"""

from __future__ import annotations

import asyncio
import logging

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from eisenberg import DeviceInfo

from .const import (
    CONF_DETECTION_TIMEOUT,
    DEFAULT_DETECTION_TIMEOUT,
    DOORBELL_PRESS_RESET_SECONDS,
)
from .coordinator import EisenbergCoordinator
from .entity import EisenbergDeviceEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Eisenberg binary sensors."""
    coordinator: EisenbergCoordinator = entry.runtime_data
    async_add_entities(build_binary_sensors(coordinator, entry))


def build_binary_sensors(
    coordinator: EisenbergCoordinator, entry: ConfigEntry
) -> list[BinarySensorEntity]:
    """Motion, AI detection and connectivity per camera, plus the camera's own
    connectivity when a base station gateways it; a button press
    sensor per video doorbell; a contact sensor per all-in-one sensor (MS1001)."""
    entities: list[BinarySensorEntity] = []
    for device in coordinator.cameras:
        entities.append(MotionSensor(coordinator, device))
        entities.append(DetectionSensor(coordinator, device, "Person", entry))
        entities.append(DetectionSensor(coordinator, device, "Vehicle", entry))
        entities.append(DetectionSensor(coordinator, device, "Animal", entry))
        entities.append(BasestationConnectivity(coordinator, device))
        if device.parent_id and device.parent_id != device.device_id:
            entities.append(CameraConnectivity(coordinator, device))
    entities.extend(DoorbellPressSensor(coordinator, d) for d in coordinator.doorbells)
    entities.extend(ContactSensor(coordinator, d) for d in coordinator.contact_sensors)
    return entities


class MotionSensor(EisenbergDeviceEntity, BinarySensorEntity):
    """Motion detected binary sensor — directly from MQTT motionDetected."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.MOTION
    _attr_name = "Motion"
    _attr_is_on: bool | None = False

    def __init__(
        self,
        coordinator: EisenbergCoordinator,
        device: DeviceInfo,
    ) -> None:
        super().__init__(coordinator)
        self._device = device
        self._attr_unique_id = f"{device.device_id}_motion"
        self._attr_device_info = {
            "identifiers": {("eisenberg", device.device_id)},
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        """Update is_on from coordinator state.

        Only overwrite when MQTT actually reported a motion value — most
        camera state updates (snapshots, mode changes) do not include
        motionDetected and would otherwise reset the sensor to unknown.
        """
        state = self.coordinator.device_states.get(self._device.device_id)
        if state is not None and state.motion_detected is not None:
            self._attr_is_on = state.motion_detected
        self.async_write_ha_state()


class DetectionSensor(EisenbergDeviceEntity, BinarySensorEntity):
    """AI detection binary sensor (person/vehicle/animal).

    Turns on when the AI classification matches, auto-resets after
    a configurable timeout since MQTT only sends motionDetected=false
    for generic motion, not per-category.
    """

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.MOTION
    _attr_is_on: bool | None = False

    def __init__(
        self,
        coordinator: EisenbergCoordinator,
        device: DeviceInfo,
        category: str,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self._device = device
        self._category = category
        self._entry = entry
        self._reset_task: asyncio.Task[None] | None = None
        self._last_seen_event_key: str | None = None
        self._attr_name = f"{category} detected"
        self._attr_unique_id = f"{device.device_id}_{category.lower()}"
        self._attr_device_info = {
            "identifiers": {("eisenberg", device.device_id)},
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        """Fire only on a new event for our category.

        Every coordinator broadcast (siren/mode/motion from ANY device)
        re-runs this on ALL sensors, and motion_events keeps the last
        event per device forever. Guarding on is_on alone re-fired this
        sensor off its own stale event whenever some other camera updated.
        Track the last processed event so we act once per real event.
        """
        event = self.coordinator.motion_events.get(self._device.device_id)
        if not event or not event.obj_categories:
            return
        if self._category not in event.obj_categories:
            return

        event_key = event.feed_id or str(event.utc_created_date)
        if event_key == self._last_seen_event_key:
            return

        self._last_seen_event_key = event_key
        self._attr_is_on = True
        self._schedule_reset()
        self.async_write_ha_state()

    def _schedule_reset(self) -> None:
        """Schedule auto-reset after timeout."""
        if self._reset_task:
            self._reset_task.cancel()

        timeout = self._entry.options.get(CONF_DETECTION_TIMEOUT, DEFAULT_DETECTION_TIMEOUT)

        async def _reset() -> None:
            await asyncio.sleep(timeout)
            self._attr_is_on = False
            self.async_write_ha_state()

        self._reset_task = self.hass.async_create_task(_reset())


class DoorbellPressSensor(EisenbergDeviceEntity, BinarySensorEntity):
    """On for a few seconds after a video doorbell's button is pressed.

    Arlo sends `buttonPressed: true` and nothing when the button is let go,
    so the sensor resets itself after DOORBELL_PRESS_RESET_SECONDS. Like
    DetectionSensor it acts once per press: the coordinator counts presses
    and the sensor remembers the last count it saw, so the broadcasts every
    other device triggers cannot re-fire it.
    """

    _attr_has_entity_name = True
    _attr_name = "Doorbell pressed"
    _attr_icon = "mdi:doorbell"
    _attr_is_on: bool | None = False

    def __init__(
        self,
        coordinator: EisenbergCoordinator,
        device: DeviceInfo,
    ) -> None:
        super().__init__(coordinator)
        self._device = device
        self._reset_task: asyncio.Task[None] | None = None
        # Presses before this entity existed are history, not a ring.
        self._last_seen_presses = coordinator.doorbell_presses.get(device.device_id, 0)
        self._attr_unique_id = f"{device.device_id}_doorbell_pressed"
        self._attr_device_info = {
            "identifiers": {("eisenberg", device.device_id)},
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        presses = self.coordinator.doorbell_presses.get(self._device.device_id, 0)
        if presses == self._last_seen_presses:
            return
        self._last_seen_presses = presses
        self._attr_is_on = True
        self._schedule_reset()
        self.async_write_ha_state()

    def _schedule_reset(self) -> None:
        """Turn off after the reset delay; a new press restarts the delay."""
        if self._reset_task:
            self._reset_task.cancel()

        async def _reset() -> None:
            await asyncio.sleep(DOORBELL_PRESS_RESET_SECONDS)
            self._attr_is_on = False
            self.async_write_ha_state()

        self._reset_task = self.hass.async_create_task(_reset())


class ContactSensor(EisenbergDeviceEntity, BinarySensorEntity):
    """Door/window contact of an all-in-one sensor (MS1001): on when open.

    No camera entity exists for this device, so this one registers it.
    """

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.OPENING
    _attr_name = None

    def __init__(
        self,
        coordinator: EisenbergCoordinator,
        device: DeviceInfo,
    ) -> None:
        super().__init__(coordinator)
        self._device = device
        self._attr_unique_id = f"{device.device_id}_contact"
        self._attr_device_info = {
            "identifiers": {("eisenberg", device.device_id)},
            "name": device.device_name,
            "manufacturer": "Arlo",
            "model": device.model_id,
        }
        self._attr_is_on = self._is_open()

    def _is_open(self) -> bool | None:
        state = self.coordinator.device_states.get(self._device.device_id)
        if state is not None and state.contact_state is not None:
            return state.contact_state
        # Nothing reported yet: the device list read at startup may have it.
        contact = (self._device.properties or {}).get("contactState")
        return contact if isinstance(contact, bool) else None

    @callback
    def _handle_coordinator_update(self) -> None:
        self._attr_is_on = self._is_open()
        self.async_write_ha_state()


class BasestationConnectivity(CoordinatorEntity[EisenbergCoordinator], BinarySensorEntity):
    """Connectivity binary sensor for the base station / camera gateway."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_name = "Base station connectivity"
    _attr_is_on: bool | None = None

    def __init__(
        self,
        coordinator: EisenbergCoordinator,
        device: DeviceInfo,
    ) -> None:
        super().__init__(coordinator)
        self._device = device
        self._attr_unique_id = f"{device.device_id}_basestation_connectivity"
        self._attr_device_info = {
            "identifiers": {("eisenberg", device.device_id)},
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        # Connectivity is stored under the base station's gateway id (the
        # heartbeat `from` field == this camera's parentId). Resolve by
        # parent; base-less cameras have no parentId and publish under their
        # own id, so fall back to device_id for them.
        key = self._device.parent_id or self._device.device_id
        state = self.coordinator.basestation_connection.get(key)
        if state is not None:
            self._attr_is_on = state == "available"
        self.async_write_ha_state()


class CameraConnectivity(CoordinatorEntity[EisenbergCoordinator], BinarySensorEntity):
    """Whether a camera behind a base station is itself reachable.

    The base station connectivity sensor says whether the hub is; a camera
    with a flat battery or out of the hub's range is offline behind a hub
    that is fine. The hub reports each camera's own connectionState in its
    devices reply, and a camera that rejects a request with error 4017
    ("Camera currently unavailable") is offline too. Base-less devices are
    their own gateway, so their base station connectivity sensor already
    says this and they get no second one.

    Not an EisenbergDeviceEntity: it must stay available to say "off".
    """

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_name = "Connectivity"

    def __init__(
        self,
        coordinator: EisenbergCoordinator,
        device: DeviceInfo,
    ) -> None:
        super().__init__(coordinator)
        self._device = device
        self._attr_unique_id = f"{device.device_id}_connectivity"
        self._attr_device_info = {
            "identifiers": {("eisenberg", device.device_id)},
        }

    @property
    def is_on(self) -> bool | None:
        """Read at each state write, so it never lags the last report."""
        state = self.coordinator.basestation_connection.get(self._device.device_id)
        return None if state is None else state == "available"
