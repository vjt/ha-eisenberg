"""Arlo chimes (Chime 2, AC2001A) are not cameras.

A chime is listed with deviceType "chime". It rings for a doorbell and lists
a siren among its resources, like the cameras do, but it has no stream, no
motion or AI detection, no spotlight and no battery. Set up as a camera it got
all of those, none of which ever worked, and its startup snapshot request was
answered with an Arlo error 4000 ("Resource not found").
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from custom_components.eisenberg import remove_stale_chime_entities
from custom_components.eisenberg.binary_sensor import (
    BasestationConnectivity,
    build_binary_sensors,
)
from custom_components.eisenberg.const import CHIME_UNIQUE_ID_SUFFIXES
from custom_components.eisenberg.coordinator import EisenbergCoordinator
from custom_components.eisenberg.sensor import SignalStrengthSensor, build_sensors
from custom_components.eisenberg.switch import SirenSwitch, build_switches
from eisenberg import DeviceInfo
from eisenberg.models import SubscribeOutcome, TopicResult

CHIME_CLOUD = "CHIMEXC"
CHIME_ID = "ACG1"
CAM_ID = "CAM1"


def _chime() -> DeviceInfo:
    return DeviceInfo.model_validate(
        {
            "deviceId": CHIME_ID,
            "deviceName": "Chime UG",
            "modelId": "AC2001A",
            "deviceType": "chime",
            "xCloudId": CHIME_CLOUD,
            "properties": {"signalStrength": 3, "connectionState": "available"},
        }
    )


def _camera() -> DeviceInfo:
    return DeviceInfo.model_validate(
        {
            "deviceId": CAM_ID,
            "deviceName": "Patio",
            "modelId": "VMC5040",
            "deviceType": "camera",
            "xCloudId": "CAMXC",
        }
    )


def _coord(devices: list[DeviceInfo]) -> EisenbergCoordinator:
    coord = EisenbergCoordinator.__new__(EisenbergCoordinator)
    coord._devices = devices
    coord.device_states = {}
    coord.siren_states = {}
    coord.spotlight_states = {}
    coord.basestation_connection = {}
    coord.data = {}
    return coord


def _chime_entities(coord: EisenbergCoordinator) -> list[Any]:
    entry: Any = SimpleNamespace(options={})
    built: list[Any] = [
        *build_binary_sensors(coord, entry),
        *build_sensors(coord),
        *build_switches(coord),
    ]
    return [e for e in built if (e.unique_id or "").startswith(f"{CHIME_ID}_")]


class TestClassification:
    def test_chime_is_not_a_camera(self) -> None:
        coord = _coord([_chime(), _camera()])
        assert [d.device_id for d in coord.cameras] == [CAM_ID]
        assert [d.device_id for d in coord.chimes] == [CHIME_ID]

    def test_camera_is_not_a_chime(self) -> None:
        assert not _camera().is_chime
        assert _chime().is_chime

    def test_chime_resource_is_not_left_to_sse(self) -> None:
        """No cameras/<chime> resource exists, so SSE must not carry one."""
        coord = _coord([_chime()])
        outcome = SubscribeOutcome(
            results=[TopicResult(topic=f"d/{CHIME_CLOUD}/out/#", code=0x80, granted=False)]
        )
        assert coord._sse_gap_resources(outcome) == {}


class TestEntities:
    def test_chime_gets_connectivity_signal_and_siren_only(self) -> None:
        entities = _chime_entities(_coord([_chime()]))
        assert sorted(type(e).__name__ for e in entities) == sorted(
            [BasestationConnectivity.__name__, SignalStrengthSensor.__name__, SirenSwitch.__name__]
        )

    def test_chime_entities_match_the_kept_suffixes(self) -> None:
        """The cleanup keeps exactly what setup creates for a chime."""
        entities = _chime_entities(_coord([_chime()]))
        assert {e.unique_id for e in entities} == {
            f"{CHIME_ID}_{suffix}" for suffix in CHIME_UNIQUE_ID_SUFFIXES
        }

    def test_signal_seeded_from_device_list(self) -> None:
        sensor = SignalStrengthSensor(_coord([_chime()]), _chime())
        assert sensor.native_value == 3

    def test_connectivity_registers_the_chime(self) -> None:
        sensor = BasestationConnectivity(_coord([_chime()]), _chime())
        info = sensor.device_info
        assert info is not None
        assert info.get("name") == "Chime UG"
        assert info.get("model") == "AC2001A"

    def test_camera_connectivity_does_not_register_the_device(self) -> None:
        """A camera's own camera entity registers it; nothing changes there."""
        sensor = BasestationConnectivity(_coord([_camera()]), _camera())
        info = sensor.device_info
        assert info is not None
        assert "name" not in info


class _Entries:
    def __init__(self, entries: list[Any]) -> None:
        self._entries = entries

    def get_entries_for_config_entry_id(self, entry_id: str) -> list[Any]:
        return [e for e in self._entries if e.config_entry_id == entry_id]


class _Registry:
    """The slice of HA's entity registry the cleanup touches."""

    def __init__(self, entries: dict[str, tuple[str, str]]) -> None:
        # entity_id -> (unique_id, config_entry_id)
        self.entities = _Entries(
            [
                SimpleNamespace(entity_id=eid, unique_id=uid, config_entry_id=entry)
                for eid, (uid, entry) in entries.items()
            ]
        )
        self.removed: list[str] = []

    def async_remove(self, entity_id: str) -> None:
        self.removed.append(entity_id)


class TestStaleEntityCleanup:
    def _registry(self) -> _Registry:
        return _Registry(
            {
                "camera.chime_ug": (f"{CHIME_ID}_camera", "entry1"),
                "light.chime_ug_spotlight": (f"{CHIME_ID}_spotlight", "entry1"),
                "binary_sensor.chime_ug_motion": (f"{CHIME_ID}_motion", "entry1"),
                "sensor.chime_ug_battery": (f"{CHIME_ID}_battery", "entry1"),
                "sensor.chime_ug_signal_strength": (f"{CHIME_ID}_signal", "entry1"),
                "switch.chime_ug_siren": (f"{CHIME_ID}_siren", "entry1"),
                "binary_sensor.chime_ug_connectivity": (
                    f"{CHIME_ID}_basestation_connectivity",
                    "entry1",
                ),
                "camera.patio": (f"{CAM_ID}_camera", "entry1"),
                "camera.other_entry_chime": (f"{CHIME_ID}_camera", "entry2"),
            }
        )

    def test_removes_only_the_chimes_camera_leftovers(self) -> None:
        reg = self._registry()
        remove_stale_chime_entities(reg, "entry1", [CHIME_ID])  # type: ignore[arg-type]
        assert sorted(reg.removed) == [
            "binary_sensor.chime_ug_motion",
            "camera.chime_ug",
            "light.chime_ug_spotlight",
            "sensor.chime_ug_battery",
        ]

    def test_no_chimes_removes_nothing(self) -> None:
        reg = self._registry()
        remove_stale_chime_entities(reg, "entry1", [])  # type: ignore[arg-type]
        assert reg.removed == []
