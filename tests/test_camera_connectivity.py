"""A camera's own link, apart from its base station's.

Field capture (VMC5040 behind a VMB5000, battery gone): the hub's devices
reply listed the camera with `connectionState: "unavailable"` while its two
siblings were "available", and a snapshot request came back as error 4017
("Cannot take snapshot. Camera currently unavailable."). Yet every entity of
the camera stayed available with its last values, and the only connectivity
sensor, the base station's, said "connected".
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from custom_components.eisenberg.binary_sensor import (
    BasestationConnectivity,
    CameraConnectivity,
    DetectionSensor,
    MotionSensor,
    build_binary_sensors,
)
from custom_components.eisenberg.camera import EisenbergCamera
from custom_components.eisenberg.coordinator import EisenbergCoordinator
from custom_components.eisenberg.sensor import BatterySensor
from eisenberg import DeviceInfo

BASE = "BASE1"
CAM = "CAM1"
OTHER = "CAM2"
SOLO = "SOLO1"


def _camera(device_id: str, parent_id: str | None) -> DeviceInfo:
    raw: dict[str, Any] = {
        "deviceId": device_id,
        "deviceName": f"Camera {device_id}",
        "modelId": "VMC5040",
        "deviceType": "camera",
        "xCloudId": "XC",
    }
    if parent_id is not None:
        raw["parentId"] = parent_id
    return DeviceInfo.model_validate(raw)


def _coord(devices: list[DeviceInfo]) -> EisenbergCoordinator:
    coord = EisenbergCoordinator.__new__(EisenbergCoordinator)
    coord._devices = devices
    coord.device_states = {}
    coord.siren_states = {}
    coord.spotlight_states = {}
    coord.basestation_connection = {}
    coord.motion_events = {}
    coord.data = {}
    coord.last_update_success = True
    coord._push_to_entities = lambda: None  # type: ignore[method-assign]
    return coord


def _quiet[E](entity: E) -> E:
    entity.async_write_ha_state = lambda: None  # type: ignore[attr-defined]
    return entity


def _devices_reply(states: dict[str, str]) -> dict[str, Any]:
    return {
        "from": BASE,
        "resource": "devices",
        "action": "is",
        "devices": {
            device_id: {"connectionState": state, "batteryLevel": 71}
            for device_id, state in states.items()
        },
    }


def _unavailable_frame() -> dict[str, Any]:
    return {
        "from": BASE,
        "action": "is",
        "resource": f"cameras/{CAM}",
        "properties": {"activityState": "fullFrameSnapshot"},
        "error": {"code": 4017, "message": "Cannot take snapshot. Camera currently unavailable."},
    }


class TestReachability:
    async def test_hub_reports_camera_unavailable(self) -> None:
        coord = _coord([_camera(CAM, BASE), _camera(OTHER, BASE)])
        reply = _devices_reply({BASE: "available", CAM: "unavailable", OTHER: "available"})
        await coord._handle_devices_response("d/XC/out/devices/is", reply)
        assert not coord.device_is_reachable(CAM)
        assert coord.device_is_reachable(OTHER)

    async def test_camera_comes_back(self) -> None:
        coord = _coord([_camera(CAM, BASE)])
        await coord._handle_devices_response(
            "d/XC/out/devices/is", _devices_reply({CAM: "unavailable"})
        )
        await coord._handle_devices_response(
            "d/XC/out/devices/is", _devices_reply({CAM: "available"})
        )
        assert coord.device_is_reachable(CAM)

    def test_unknown_counts_as_reachable(self) -> None:
        assert _coord([_camera(CAM, BASE)]).device_is_reachable(CAM)

    async def test_error_4017_marks_camera_offline(self) -> None:
        coord = _coord([_camera(CAM, BASE)])
        await coord._handle_camera_state(f"d/XC/out/cameras/{CAM}/is", _unavailable_frame())
        assert not coord.device_is_reachable(CAM)

    async def test_other_errors_do_not(self) -> None:
        coord = _coord([_camera(CAM, BASE)])
        frame = _unavailable_frame()
        frame["error"] = {"code": 4006, "message": "Invalid camera activity state change"}
        await coord._handle_camera_state(f"d/XC/out/cameras/{CAM}/is", frame)
        assert coord.device_is_reachable(CAM)


class TestEntities:
    def _entry(self) -> Any:
        return SimpleNamespace(options={})

    def test_camera_behind_hub_gets_own_connectivity(self) -> None:
        coord = _coord([_camera(CAM, BASE)])
        types = [type(e) for e in build_binary_sensors(coord, self._entry())]
        assert CameraConnectivity in types
        assert BasestationConnectivity in types

    def test_base_less_camera_gets_no_second_sensor(self) -> None:
        """Its base station connectivity sensor already reads its own link."""
        coord = _coord([_camera(SOLO, None)])
        types = [type(e) for e in build_binary_sensors(coord, self._entry())]
        assert CameraConnectivity not in types

    def test_connectivity_follows_the_camera_not_the_hub(self) -> None:
        coord = _coord([_camera(CAM, BASE)])
        coord.basestation_connection = {BASE: "available", CAM: "unavailable"}
        own = _quiet(CameraConnectivity(coord, _camera(CAM, BASE)))
        hub = _quiet(BasestationConnectivity(coord, _camera(CAM, BASE)))
        own._handle_coordinator_update()
        hub._handle_coordinator_update()
        assert own.is_on is False
        assert hub.is_on is True
        assert own.available

    def test_connectivity_unknown_until_reported(self) -> None:
        sensor = _quiet(CameraConnectivity(_coord([_camera(CAM, BASE)]), _camera(CAM, BASE)))
        assert sensor.is_on is None

    def test_offline_camera_entities_unavailable(self) -> None:
        coord = _coord([_camera(CAM, BASE), _camera(OTHER, BASE)])
        coord.basestation_connection = {BASE: "available", CAM: "unavailable"}
        assert not MotionSensor(coord, _camera(CAM, BASE)).available
        assert not BatterySensor(coord, _camera(CAM, BASE)).available
        assert MotionSensor(coord, _camera(OTHER, BASE)).available

    def test_stream_outage_still_wins(self) -> None:
        coord = _coord([_camera(CAM, BASE)])
        coord.last_update_success = False
        assert not MotionSensor(coord, _camera(CAM, BASE)).available

    def test_offline_camera_entity_unavailable(self) -> None:
        """The camera entity mixes in HA's Camera; availability must still win."""
        coord = _coord([_camera(CAM, BASE)])
        camera = EisenbergCamera.__new__(EisenbergCamera)
        camera.coordinator = coord
        camera._device = _camera(CAM, BASE)
        assert camera.available
        coord.basestation_connection = {CAM: "unavailable"}
        assert not camera.available


class TestAvailabilityReachesEventEntities:
    """AI detection writes its state only on a new event of its own.

    Field test: after the battery swap the camera came back and every entity
    turned available again except Person/Vehicle/Animal detected, which kept
    "unavailable" until their next detection.
    """

    def _detection(self, coord: EisenbergCoordinator) -> tuple[DetectionSensor, list[bool]]:
        sensor = DetectionSensor(coord, _camera(CAM, BASE), "Person", SimpleNamespace(options={}))  # type: ignore[arg-type]
        written: list[bool] = []
        sensor.async_write_ha_state = lambda: written.append(sensor.available)  # type: ignore[method-assign]
        return sensor, written

    def test_coming_back_is_written(self) -> None:
        coord = _coord([_camera(CAM, BASE)])
        coord.basestation_connection = {CAM: "unavailable"}
        sensor, written = self._detection(coord)
        sensor._written_available = sensor.available
        coord.basestation_connection = {CAM: "available"}
        sensor._handle_coordinator_update()  # no new event: writes nothing
        sensor._write_on_availability_change()
        assert written == [True]

    def test_going_offline_is_written(self) -> None:
        coord = _coord([_camera(CAM, BASE)])
        sensor, written = self._detection(coord)
        sensor._written_available = sensor.available
        coord.basestation_connection = {CAM: "unavailable"}
        sensor._write_on_availability_change()
        assert written == [False]

    def test_unchanged_writes_nothing(self) -> None:
        coord = _coord([_camera(CAM, BASE)])
        sensor, written = self._detection(coord)
        sensor._written_available = sensor.available
        sensor._write_on_availability_change()
        assert written == []
