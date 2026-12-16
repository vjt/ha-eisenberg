"""Entities start from what the coordinator already knows.

A camera behind a base station has no battery or signal in the REST device
list: the hub reports them, when asked, as a devices reply. The coordinator
asks during its own setup, and the reply lands before Home Assistant sets up
the platforms. Entities only read the coordinator on an update, so with no
other traffic Battery, Signal strength and Base station connectivity stayed
"unknown" until the next health check, up to 30 minutes after every start.
Siren and Spotlight had the same gap for states reported at startup.
"""

from __future__ import annotations

from typing import Any

from custom_components.eisenberg.binary_sensor import BasestationConnectivity
from custom_components.eisenberg.coordinator import EisenbergCoordinator
from custom_components.eisenberg.light import SpotlightLight
from custom_components.eisenberg.sensor import BatterySensor, SignalStrengthSensor
from custom_components.eisenberg.switch import SirenSwitch
from eisenberg import DeviceInfo
from eisenberg.models import SirenState, SpotlightState

BASE = "BASE1"
CAM = "CAM1"


def _camera() -> DeviceInfo:
    # As the REST device list has it for a camera behind a hub: no properties.
    return DeviceInfo.model_validate(
        {
            "deviceId": CAM,
            "deviceName": "Hof",
            "modelId": "VMC5040",
            "deviceType": "camera",
            "xCloudId": "XC",
            "parentId": BASE,
        }
    )


def _coord() -> EisenbergCoordinator:
    coord = EisenbergCoordinator.__new__(EisenbergCoordinator)
    coord._devices = [_camera()]
    coord.device_states = {}
    coord.siren_states = {}
    coord.spotlight_states = {}
    coord.basestation_connection = {}
    coord.data = {}
    coord._push_to_entities = lambda: None  # type: ignore[method-assign]
    return coord


async def _startup_reply(coord: EisenbergCoordinator) -> None:
    """The hub's answer to the startup devices request."""
    reply: dict[str, Any] = {
        "from": BASE,
        "resource": "devices",
        "action": "is",
        "devices": {
            BASE: {"connectionState": "available"},
            CAM: {"batteryLevel": 52, "signalStrength": 3},
        },
    }
    await coord._handle_devices_response("d/XC/out/devices/is", reply)


class TestSeededAtSetup:
    async def test_battery_and_signal(self) -> None:
        coord = _coord()
        await _startup_reply(coord)
        assert BatterySensor(coord, _camera()).native_value == 52
        assert SignalStrengthSensor(coord, _camera()).native_value == 3

    async def test_base_station_connectivity(self) -> None:
        coord = _coord()
        await _startup_reply(coord)
        assert BasestationConnectivity(coord, _camera()).is_on is True

    def test_siren(self) -> None:
        coord = _coord()
        coord.siren_states[CAM] = SirenState.model_validate({"sirenState": "on"})
        assert SirenSwitch(coord, _camera()).is_on is True

    def test_spotlight(self) -> None:
        coord = _coord()
        coord.spotlight_states[CAM] = SpotlightState.model_validate(
            {"enabled": True, "intensity": 100}
        )
        light = SpotlightLight(coord, _camera())
        assert light.is_on is True
        assert light.brightness == 255

    def test_nothing_reported_stays_unknown(self) -> None:
        coord = _coord()
        assert BatterySensor(coord, _camera()).native_value is None
        assert BasestationConnectivity(coord, _camera()).is_on is None

    def test_rest_value_used_when_coordinator_has_none(self) -> None:
        """Base-less devices (doorbells) still seed from the device list."""
        device = DeviceInfo.model_validate(
            {
                "deviceId": "DB1",
                "deviceName": "Haustür",
                "modelId": "AVD4001A",
                "deviceType": "doorbell",
                "xCloudId": "XD",
                "properties": {"batteryLevel": 44},
            }
        )
        assert BatterySensor(_coord(), device).native_value == 44
