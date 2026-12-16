"""Preview image time and source, and the refresh_preview action (#50).

The camera exposes when its preview image was taken and how it was obtained
(snapshot, motion thumbnail, stream frame), whatever path delivered it and
whether or not media archival is on. refresh_preview takes one frame from the
live stream, which also works in standby, where Arlo refuses snapshots.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import UTC, datetime
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.eisenberg import camera as camera_module
from custom_components.eisenberg.camera import (
    ATTR_LAST_IMAGE_SOURCE,
    ATTR_LAST_IMAGE_TIMESTAMP,
    EisenbergCamera,
)
from custom_components.eisenberg.coordinator import EisenbergCoordinator
from custom_components.eisenberg.preview import PreviewSource, source_of_archived
from eisenberg import DeviceInfo

if TYPE_CHECKING:
    from pathlib import Path

CAM = "CAM1"
RTSP_URL = "rtsp://arlo.example/live/abc"


def _device() -> DeviceInfo:
    return DeviceInfo.model_validate(
        {
            "deviceId": CAM,
            "deviceName": "Hof",
            "modelId": "VMC5040",
            "deviceType": "camera",
            "xCloudId": "XC",
            "parentId": "BASE1",
        }
    )


def _coord() -> EisenbergCoordinator:
    coord = EisenbergCoordinator.__new__(EisenbergCoordinator)
    coord._devices = [_device()]
    coord.image_bytes = {}
    coord.image_info = {}
    return coord


class _Client:
    def __init__(self) -> None:
        self.starts = 0

    async def start_stream(self, device_id: str) -> Any:
        self.starts += 1
        return SimpleNamespace(url=RTSP_URL)


def _camera(coord: EisenbergCoordinator) -> tuple[EisenbergCamera, _Client, list[bytes]]:
    client = _Client()
    archived: list[bytes] = []

    async def call_with_session_retry(name: str, op: Any) -> Any:
        return await op()

    async def archive_bytes(device_id: str, content: bytes, media_type: str) -> None:
        archived.append(content)

    coord.client = client  # type: ignore[assignment]
    coord.call_with_session_retry = call_with_session_retry  # type: ignore[method-assign]
    coord.archive_bytes = archive_bytes  # type: ignore[method-assign]
    cam = EisenbergCamera.__new__(EisenbergCamera)
    cam.coordinator = coord
    cam._device = _device()
    cam.hass = SimpleNamespace()  # type: ignore[assignment]
    cam.stream = None  # type: ignore[assignment]
    cam._attr_is_streaming = False
    cam._preview_lock = asyncio.Lock()
    cam.async_write_ha_state = lambda: None  # type: ignore[method-assign]
    return cam, client, archived


@pytest.fixture
def ffmpeg_frames(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stand in for homeassistant.components.ffmpeg (its binding is absent here)."""
    asked: list[str] = []
    module = ModuleType("homeassistant.components.ffmpeg")

    async def async_get_image(hass: Any, input_source: str) -> bytes | None:
        asked.append(input_source)
        return b"ffmpeg-frame"

    module.async_get_image = async_get_image  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "homeassistant.components.ffmpeg", module)
    return asked


class TestAttributes:
    def test_null_until_an_image_arrives(self) -> None:
        cam, _, _ = _camera(_coord())
        assert cam.extra_state_attributes == {
            ATTR_LAST_IMAGE_TIMESTAMP: None,
            ATTR_LAST_IMAGE_SOURCE: None,
        }

    def test_follow_the_image(self) -> None:
        coord = _coord()
        cam, _, _ = _camera(coord)
        taken = datetime(2026, 12, 8, 21, 29, 14, tzinfo=UTC)
        coord.set_image(CAM, b"jpeg", PreviewSource.MOTION, taken)
        assert cam.extra_state_attributes == {
            ATTR_LAST_IMAGE_TIMESTAMP: "2026-12-08T21:29:14+00:00",
            ATTR_LAST_IMAGE_SOURCE: "motion",
        }


class TestSources:
    async def test_motion_thumbnail_carries_arlo_capture_time(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        coord = _coord()

        class _Resp:
            status = 200

            async def read(self) -> bytes:
                return b"thumb"

            async def __aenter__(self) -> _Resp:
                return self

            async def __aexit__(self, *exc: object) -> None:
                return None

        class _Session:
            def get(self, url: str) -> _Resp:
                return _Resp()

            async def __aenter__(self) -> _Session:
                return self

            async def __aexit__(self, *exc: object) -> None:
                return None

        monkeypatch.setattr("aiohttp.ClientSession", _Session)
        taken = datetime.fromtimestamp(1793000000, UTC)
        await coord._cache_image_bytes(CAM, "https://x/t.jpg", PreviewSource.MOTION, taken)
        assert coord.image_bytes[CAM] == b"thumb"
        assert coord.image_info[CAM].captured_at == taken
        assert coord.image_info[CAM].source is PreviewSource.MOTION

    @pytest.mark.parametrize(
        ("media_type", "source"),
        [
            ("snapshot", PreviewSource.SNAPSHOT),
            ("motion_person_thumb", PreviewSource.MOTION),
            ("stream_thumb", PreviewSource.STREAM),
            ("something_else", None),
        ],
    )
    def test_archived_names(self, media_type: str, source: PreviewSource | None) -> None:
        assert source_of_archived(media_type) is source

    async def test_seeded_from_archive_with_its_time(self, tmp_path: Path) -> None:
        coord = _coord()
        day = tmp_path / "eisenberg" / "2026-12-08"
        day.mkdir(parents=True)
        (day / f"1796765354_{CAM}_motion_person_thumb.jpg").write_bytes(b"old")
        newest = day / f"1796765954_{CAM}_stream_thumb.jpg"
        newest.write_bytes(b"new")

        async def run(func: Any, *args: Any) -> Any:
            return func(*args)

        coord.hass = SimpleNamespace(  # type: ignore[assignment]
            async_add_executor_job=run,
            config=SimpleNamespace(media_dirs={"local": str(tmp_path)}),
        )
        coord.entry = SimpleNamespace(options={"media_dir": "local"})  # type: ignore[assignment]
        os.utime(newest, (2_000_000_000, 2_000_000_000))
        await coord._seed_image_cache_from_disk()
        assert coord.image_bytes[CAM] == b"new"
        assert coord.image_info[CAM].source is PreviewSource.STREAM
        assert coord.image_info[CAM].captured_at == datetime.fromtimestamp(1796765954, UTC)


class TestRefreshPreview:
    async def test_takes_a_frame_from_a_new_session(self, ffmpeg_frames: list[str]) -> None:
        coord = _coord()
        cam, client, archived = _camera(coord)
        await cam.async_refresh_preview()
        assert client.starts == 1
        assert ffmpeg_frames == ["rtsps://arlo.example/live/abc"]
        assert coord.image_bytes[CAM] == b"ffmpeg-frame"
        assert coord.image_info[CAM].source is PreviewSource.STREAM
        assert archived == [b"ffmpeg-frame"]

    async def test_leaves_the_live_view_alone(self, ffmpeg_frames: list[str]) -> None:
        """No second session, and the viewer's Stream is not touched."""
        coord = _coord()
        cam, client, _ = _camera(coord)

        class _Stream:
            async def async_get_image(self) -> bytes:
                return b"live-keyframe"

        stream = _Stream()
        cam.stream = stream  # type: ignore[assignment]
        cam._attr_is_streaming = True
        await cam.async_refresh_preview()
        assert client.starts == 0
        assert ffmpeg_frames == []
        assert coord.image_bytes[CAM] == b"live-keyframe"
        assert cam.stream is stream

    async def test_no_frame_is_an_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        module = ModuleType("homeassistant.components.ffmpeg")

        async def async_get_image(hass: Any, input_source: str) -> bytes | None:
            return None

        module.async_get_image = async_get_image  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "homeassistant.components.ffmpeg", module)
        coord = _coord()
        cam, _, archived = _camera(coord)
        with pytest.raises(HomeAssistantError):
            await cam.async_refresh_preview()
        assert CAM not in coord.image_bytes
        assert archived == []

    async def test_gives_up_after_the_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        module = ModuleType("homeassistant.components.ffmpeg")

        async def async_get_image(hass: Any, input_source: str) -> bytes | None:
            await asyncio.sleep(10)
            return b"too-late"

        module.async_get_image = async_get_image  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "homeassistant.components.ffmpeg", module)
        monkeypatch.setattr(camera_module, "PREVIEW_TIMEOUT_SECONDS", 0.05)
        cam, _, _ = _camera(_coord())
        with pytest.raises(HomeAssistantError, match="within"):
            await cam.async_refresh_preview()

    async def test_failed_start_is_an_error_without_the_url(
        self, ffmpeg_frames: list[str]
    ) -> None:
        coord = _coord()
        cam, _, _ = _camera(coord)

        async def failing(name: str, op: Any) -> Any:
            raise RuntimeError(f"boom {RTSP_URL}")

        coord.call_with_session_retry = failing  # type: ignore[method-assign]
        with pytest.raises(HomeAssistantError) as err:
            await cam.async_refresh_preview()
        assert "arlo.example" not in str(err.value)
