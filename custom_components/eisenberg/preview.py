"""Where a camera's preview image came from, and when it was taken (#50)."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel


class PreviewSource(StrEnum):
    """How the image currently shown as a camera's preview was obtained."""

    SNAPSHOT = "snapshot"
    MOTION = "motion"
    STREAM = "stream"


class PreviewImage(BaseModel):
    """Capture time and source of the cached preview image."""

    captured_at: datetime
    source: PreviewSource


def source_of_archived(media_type: str) -> PreviewSource | None:
    """The source of an archived image, from the media type in its file name.

    Archived images are named `{ts}_{device_id}_{media_type}.jpg`, with media
    types `snapshot`, `motion_<category>_thumb` and `stream_thumb`.
    """
    if media_type == "snapshot":
        return PreviewSource.SNAPSHOT
    if media_type.startswith("motion_"):
        return PreviewSource.MOTION
    if media_type.startswith("stream"):
        return PreviewSource.STREAM
    return None


def from_epoch(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)
