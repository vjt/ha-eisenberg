"""Event-driven coordinator for Eisenberg.

Unlike a typical DataUpdateCoordinator that polls, this coordinator
listens to MQTT events and updates entity state in real-time. The
periodic update is only used for health checks (token refresh, device
list sync).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Iterable

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from eisenberg import (
    EVENT_STREAM_URL,
    AuthenticationError,
    AuthServiceError,
    DeviceInfo,
    EisenbergClient,
    MfaRequired,
    MQTTAuthError,
    MQTTEventStream,
    RateLimitedError,
    SessionExpiredError,
    SSEEventStream,
)
from eisenberg.models import (
    CUSTOM_MODE,
    ActiveMode,
    ArloMode,
    BasestationState,
    DeviceState,
    DoorbellPress,
    LastImageSnapshotAvailable,
    LocationInfo,
    LocationState,
    MediaUpload,
    ModeChangeEvent,
    MotionEvent,
    SirenState,
    SnapshotAvailable,
    SpotlightState,
    SubscribeOutcome,
    custom_mode_labels,
)
from eisenberg.mqtt import EventHandler, TopicRouter, topic_matches
from eisenberg.redact import loggable

from .const import (
    ARLO_UNREACHABLE,
    CONF_DEVICE_ID,
    CONF_MEDIA_DIR,
    CONF_MEDIA_RETENTION_DAYS,
    CONF_TRUST_COOKIE,
    DEFAULT_MEDIA_RETENTION_DAYS,
    DOMAIN,
    EVENT_MEDIA,
    TRUST_COOKIE_PREFIX,
)
from .preview import PreviewImage, PreviewSource, from_epoch, source_of_archived

_LOGGER = logging.getLogger(__name__)

_STANDARD_MODES = frozenset(m.value for m in ArloMode)

# Health check interval (token refresh, device sync)
HEALTH_CHECK_INTERVAL = timedelta(minutes=30)

# How long to wait before each attempt to rebuild a dropped MQTT connection.
# The health tick is a 30-minute floor on the deaf window, which is how a
# 02:45 drop went unnoticed until the next morning (#32); a socket that just
# died deserves a retry in seconds. Escalating so a broker that is genuinely
# down is not hammered, and finite so a persistent outage falls back to the
# health tick rather than looping forever.
MQTT_RECONNECT_BACKOFF: tuple[float, ...] = (5.0, 15.0, 60.0, 180.0, 300.0)

# SSE supplement (issue #38): retry delays for a dropped or refused stream —
# the last one repeats, since the stream is the only path for its resources —
# and how long a silent connection may sit before it is presumed dead.
SSE_RECONNECT_BACKOFF: tuple[float, ...] = (5.0, 15.0, 60.0, 300.0)
SSE_READ_TIMEOUT = 300.0

# Base-station event subscriptions expire. Renew a little inside the health
# tick so a slow tick can never leave a gap, but not so eagerly that the
# registration startup just made is immediately redone (issue #27).
BASE_STATION_RENEW_INTERVAL = timedelta(minutes=25).total_seconds()

# ...but the registration itself lapses within about two minutes: a VMB4000
# answered snapshot requests 34 s and 92 s after a renewal and never from
# 161 s on (issue #45). So re-register on a timer of its own, every minute,
# as pyaarlo does (FAST_REFRESH_INTERVAL = 60 → `_ping_bases`). The renew
# above keeps only the device-state pull.
BASE_STATION_PING_INTERVAL = timedelta(seconds=60)


def resolve_location_for_device(
    device: DeviceInfo, locations: Iterable[LocationState]
) -> LocationState | None:
    """Return the location whose gateway list contains this device's gateway.

    A device's gateway is its base station (`parentId`), or its own `deviceId`
    when it is base-less (e.g. an Essential XL, which is its own base). Returns
    None when no location claims the gateway.

    Arlo returns each gatewayDeviceId as "{ownerId}_{deviceId}", while our
    gateway ids are bare deviceIds, so we compare against the suffix after the
    first underscore as well (mirrors pyaarlo's location.py prefix-strip).
    """
    gateway = device.parent_id or device.device_id
    for location in locations:
        for gid in location.gateway_device_ids:
            suffix = gid.split("_", 1)[-1] if "_" in gid else gid
            if gateway in (gid, suffix):
                return location
    return None


def relevant_locations(infos: list[LocationInfo], devices: list[DeviceInfo]) -> list[LocationInfo]:
    """Keep only locations that gateway at least one discovered device (#21).

    Shared-device accounts get an empty own default location plus a shared
    location that actually gateways the base station. The empty one would spawn
    a phantom mode select and silently absorb mode set/get that never reaches
    the physical base (DirkWeber1972's VMB4000, shared from another account).
    Prune locations that claim none of our devices — unless NO location claims
    any (Arlo omitted gatewayDeviceIds), in which case keep all so
    single-location accounts still resolve via the coordinator fallback.
    """
    gateways = {(d.parent_id or d.device_id) for d in devices}

    def claims_a_device(info: LocationInfo) -> bool:
        for gid in info.gateway_device_ids:
            suffix = gid.split("_", 1)[-1] if "_" in gid else gid
            if gid in gateways or suffix in gateways:
                return True
        return False

    relevant = [info for info in infos if claims_a_device(info)]
    return relevant if relevant else infos


class EisenbergCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Eisenberg coordinator — MQTT event-driven."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=HEALTH_CHECK_INTERVAL,
        )
        self.entry = entry
        self.client = EisenbergClient(
            email=entry.data[CONF_USERNAME],
            password=entry.data[CONF_PASSWORD],
            device_id=entry.data[CONF_DEVICE_ID],
        )
        self._mqtt: MQTTEventStream | None = None
        self._devices: list[DeviceInfo] = []
        self._http_session: aiohttp.ClientSession | None = None
        # Serialises the two paths that can build the MQTT stream — the health
        # tick and the post-disconnect backoff — so they cannot race a second
        # one into existence and leave an orphan listening in the background.
        self._mqtt_lock = asyncio.Lock()
        self._reconnect_task: asyncio.Task[None] | None = None
        # Whether a stream has been up before: every later connect follows a
        # gap whose events were lost, and re-reads what it can (review I6).
        self._mqtt_connected_before = False
        # SSE supplement, open only while the broker leaves a device resource
        # uncovered (issue #38). _sse_resources maps each such resource
        # ("cameras/<id>") to its device's xCloudId — the only frames SSE
        # is allowed to feed in.
        self._sse: SSEEventStream | None = None
        self._sse_resources: dict[str, str] = {}
        self._sse_router = TopicRouter()
        # Set when Arlo has rejected the session and the silent re-login could
        # not recover it. Blocks further Arlo calls until a login succeeds, so
        # a dead session cannot be retried into a rate-limit lockout (#35).
        self._auth_is_dead = False
        # The silent login in flight, if any. Every path that needs a new
        # token awaits this one instead of starting its own (review P6).
        self._login_task: asyncio.Task[None] | None = None

        # Entity state — updated by MQTT handlers.
        self.device_states: dict[str, DeviceState] = {}
        self.siren_states: dict[str, SirenState] = {}
        self.spotlight_states: dict[str, SpotlightState] = {}
        # Mode is scoped per location in Arlo's v3 automation API. We keep one
        # LocationState per location (identity + gateway membership + current
        # mode + revision), learned at startup, so each location's select is
        # responsive immediately and its PUT revision counter stays in sync.
        # A device maps to a location via its gateway (parentId, or its own id
        # when base-less); see resolve_location_for_device / location_for_device.
        self.locations: dict[str, LocationState] = {}
        self.latest_snapshots: dict[str, str] = {}  # device_id -> URL
        self.latest_thumbnails: dict[str, str] = {}  # device_id -> URL or path
        # Most recent image bytes per device. Cached so the dashboard tile
        # has something to show even after Arlo's presigned URL has
        # expired or while the camera is disarmed (no live snapshots
        # possible from the cloud in that state).
        self.image_bytes: dict[str, bytes] = {}
        # When and how the image in image_bytes was obtained (#50). Set with
        # it, through set_image, never on its own.
        self.image_info: dict[str, PreviewImage] = {}
        # One lock per device for its media downloads, which run off the
        # event pipeline (review I5): a device's images and clips still land,
        # and its eisenberg_media events still fire, in arrival order.
        self._media_locks: dict[str, asyncio.Lock] = {}
        self.motion_events: dict[str, MotionEvent] = {}  # device_id -> last event
        # device_id -> number of doorbell presses seen this session. A counter,
        # not a flag: entities compare it with the last value they acted on, so
        # a press fires exactly once however many unrelated broadcasts follow,
        # and two quick presses are two events.
        self.doorbell_presses: dict[str, int] = {}
        # gateway_id -> last connectionState ("available" / "unavailable" / ...)
        self.basestation_connection: dict[str, str] = {}
        # When we last registered with the base stations (monotonic seconds).
        self._last_base_bringup: float = 0.0

    @property
    def devices(self) -> list[DeviceInfo]:
        return self._devices

    @property
    def cameras(self) -> list[DeviceInfo]:
        """Devices that get per-camera entities — every device except base
        stations. Bases stay in `devices` (they gateway locations/connectivity
        and each carries an MQTT subscription) but must never become cameras:
        a base has no stream/snapshot, so its camera entity fails every
        startStream (issue #24, DirkWeber1972's VMB4000). All-in-one sensors
        are not cameras either; they live in `contact_sensors`."""
        return [d for d in self._devices if not d.is_base_station and not d.is_sensor]

    @property
    def contact_sensors(self) -> list[DeviceInfo]:
        """All-in-one sensors (MS1001): a contact sensor and a battery each."""
        return [d for d in self._devices if d.is_sensor]

    @property
    def doorbells(self) -> list[DeviceInfo]:
        """Video doorbells: cameras that also get a button press entity."""
        return [d for d in self.cameras if d.is_doorbell]

    def _mqtt_extra_topics(self) -> list[str]:
        """Union of every device's declared allowedMqttTopics, order-stable.

        These are the authoritative per-device topic filters. Doorbells and
        base-less cameras publish motion/battery/signal on roots the broad
        `d/{xCloudId}/out/#` wildcard can miss, so we hand them to the
        subscriber explicitly. Empty when no device declares any.

        Doorbells also get their `cameras/<id>/#` filter, which Arlo leaves
        out of their declared list even though Gen2 doorbells publish motion
        there (issue #38). The broker may refuse it; the SUBACK summary says.
        """
        topics: list[str] = []
        for device in self._devices:
            declared = list(device.allowed_mqtt_topics)
            if device.is_doorbell:
                declared.append(device.camera_resource_filter)
            for topic in declared:
                if topic not in topics:
                    topics.append(topic)
        return topics

    @property
    def media_dir(self) -> str:
        """Configured media directory key, or empty string for disabled."""
        return self.entry.options.get(CONF_MEDIA_DIR, "")

    @property
    def media_path(self) -> Path | None:
        """Resolved media storage path, or None if disabled."""
        key = self.media_dir
        if not key:
            return None
        path_str = self.hass.config.media_dirs.get(key)
        if not path_str:
            return None
        return Path(path_str) / "eisenberg"

    async def _login_silent(self) -> None:
        """Login using trust cookie. Any auth failure → ConfigEntryAuthFailed.

        Coordinator NEVER triggers push at startup — push approval is
        user-driven via the reauth flow. Each finishAuth call costs a
        rate-limit token; an unattended retry loop can lock the user out.
        """
        _LOGGER.info("Silent login starting (trust cookie based)")
        await self.client.login()
        # A session again: whatever blocked calls before no longer applies.
        self._auth_is_dead = False
        _LOGGER.info("Silent login complete; mqtt_url=%s", self.client.mqtt_url)
        await self._save_cookies()

    async def _login_shared(self) -> None:
        """Silent login, at most one at a time; latecomers share its outcome.

        Three cameras opened right after Arlo killed the session used to get
        three 2015s and run three full logins side by side, with the health
        tick's refresh possibly a fourth: the login burst #35 warns about.
        """
        task = self._login_task
        if task is None or task.done():
            task = asyncio.get_running_loop().create_task(self._login_silent())
            # Retrieve the outcome even if every waiter was cancelled, so a
            # failure is not reported again as "never retrieved".
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            self._login_task = task
        await asyncio.shield(task)

    async def _recover_session(self, op_name: str, rejected_token: str | None) -> None:
        """Replace a token Arlo has rejected, or give up and ask the user.

        `rejected_token` is the token the failed call presented. If another
        path has replaced it since, there is nothing to do but retry. The
        relogin is shared with every other caller (see _login_shared).

        When it fails, the session is dead and only the user can revive it,
        so the reauth flow is started and ConfigEntryAuthFailed raised. Other
        failures (Arlo not reached) propagate untouched: no verdict, no
        reauth.
        """
        if self._auth_is_dead:
            raise ConfigEntryAuthFailed("Arlo rejected this session; re-authenticate to continue")
        if self.client.token != rejected_token:
            _LOGGER.debug("Token already replaced since %s was rejected; retrying", op_name)
            return
        _LOGGER.warning("Arlo rejected token during %s — re-logging in", op_name)
        try:
            await self._login_shared()
        except (AuthenticationError, AuthServiceError, RateLimitedError) as err:
            # MfaRequired is an AuthenticationError, so it lands here too.
            # AuthServiceError is no verdict, but there is no working token
            # left either, and a login that keeps failing must not be
            # retried by every call that comes along (#35).
            self._mark_auth_dead(op_name, err)
            raise ConfigEntryAuthFailed(str(err)) from err

    def set_image(
        self, device_id: str, data: bytes, source: PreviewSource, captured_at: datetime
    ) -> None:
        """Make `data` the camera's preview image, taken at `captured_at`.

        The one way into image_bytes, so the image and its time and source
        (the camera's last_image_* attributes) cannot drift apart.
        """
        self.image_bytes[device_id] = data
        self.image_info[device_id] = PreviewImage(captured_at=captured_at, source=source)

    async def _seed_image_cache_from_disk(self) -> None:
        """Load the newest archived JPEG per device into image_bytes.

        Lets the dashboard tile survive HA restarts and long disarmed
        gaps. Scans the media archive (configured during setup) for the
        most recent `*_thumb.jpg` or `*_snapshot.jpg` matching each
        device id and loads its bytes synchronously off the executor.
        """
        media_path = self.media_path
        if media_path is None or not self._devices:
            return

        device_ids = {d.device_id for d in self._devices}

        def _scan() -> dict[str, tuple[bytes, Path]]:
            if not media_path.exists():
                return {}
            newest: dict[str, tuple[float, Path]] = {}
            for path in media_path.rglob("*.jpg"):
                # filename: {ts}_{device_id}_{type}.jpg
                parts = path.stem.split("_", 2)
                if len(parts) < 3:
                    continue
                device_id = parts[1]
                if device_id not in device_ids:
                    continue
                mtime = path.stat().st_mtime
                if device_id not in newest or newest[device_id][0] < mtime:
                    newest[device_id] = (mtime, path)
            return {dev: (file.read_bytes(), file) for dev, (_, file) in newest.items()}

        loaded = await self.hass.async_add_executor_job(_scan)
        for device_id, (data, path) in loaded.items():
            ts, _, media_type = path.stem.split("_", 2)
            source = source_of_archived(media_type)
            if ts.isdigit() and source is not None:
                self.set_image(device_id, data, source, from_epoch(int(ts)))
            else:
                # Not one of ours by name: show it, but claim no time for it.
                self.image_bytes[device_id] = data
                self.image_info.pop(device_id, None)
            _LOGGER.info("Seeded %d bytes from archive for %s", len(data), device_id)

    async def _prune_old_media(self, max_age_days: int | None = None) -> None:
        """Delete archived media older than max_age_days. Best-effort."""
        media_path = self.media_path
        if media_path is None:
            return

        days: int = (
            max_age_days
            if max_age_days is not None
            else self.entry.options.get(CONF_MEDIA_RETENTION_DAYS, DEFAULT_MEDIA_RETENTION_DAYS)
        )

        from datetime import UTC, datetime, timedelta

        cutoff = (datetime.now(UTC) - timedelta(days=days)).timestamp()

        def _prune() -> int:
            if not media_path.exists():
                return 0
            removed = 0
            for path in media_path.rglob("*"):
                if not path.is_file():
                    continue
                try:
                    if path.stat().st_mtime < cutoff:
                        path.unlink()
                        removed += 1
                except OSError:
                    continue
            # Sweep empty date dirs.
            for path in sorted(media_path.iterdir(), reverse=True):
                if path.is_dir() and not any(path.iterdir()):
                    with contextlib.suppress(OSError):
                        path.rmdir()
            return removed

        removed = await self.hass.async_add_executor_job(_prune)
        if removed:
            _LOGGER.info("Pruned %d archived files older than %d days", removed, days)

    async def archive_bytes(self, device_id: str, content: bytes, media_type: str) -> None:
        """Archive raw image bytes (e.g. a stream-extracted frame) to disk.

        Same naming scheme as _archive_media so the boot-time seed picks
        these up alongside snapshots and motion thumbnails.
        """
        media_path = self.media_path
        if media_path is None:
            return
        from datetime import UTC, datetime

        now = datetime.now(UTC)
        date_dir = media_path / now.strftime("%Y-%m-%d")
        timestamp = int(now.timestamp())
        filepath = date_dir / f"{timestamp}_{device_id}_{media_type}.jpg"

        def _write() -> None:
            date_dir.mkdir(parents=True, exist_ok=True)
            filepath.write_bytes(content)

        try:
            await self.hass.async_add_executor_job(_write)
            _LOGGER.debug("Archived %d bytes to %s", len(content), filepath)
        except OSError:
            _LOGGER.debug("Failed to archive bytes for %s", device_id, exc_info=True)

    async def _cache_image_bytes(
        self, device_id: str, url: str, source: PreviewSource, captured_at: datetime
    ) -> None:
        """Download an image URL and cache the bytes for the camera entity.

        Run as soon as the URL arrives via MQTT — Arlo's presigned URLs
        expire after a few hours and the camera tile has no other source
        of truth when the device is disarmed (no on-demand snapshots).
        """
        try:
            async with aiohttp.ClientSession() as session, session.get(url) as resp:
                if resp.status != 200:
                    _LOGGER.debug("Failed to cache image for %s: HTTP %s", device_id, resp.status)
                    return
                self.set_image(device_id, await resp.read(), source, captured_at)
                _LOGGER.debug(
                    "Cached %d bytes for %s",
                    len(self.image_bytes[device_id]),
                    device_id,
                )
        except Exception as err:
            # No traceback: the exception may quote the presigned URL.
            _LOGGER.debug("Image cache fetch failed for %s: %s", device_id, type(err).__name__)

    def _push_to_entities(self) -> None:
        """Publish MQTT-driven state to the entities, without deferring the tick.

        HA's ``async_set_updated_data`` is documented "Manually update data,
        notify listeners and **reset refresh interval**" — it cancels the
        pending refresh and schedules a whole fresh interval. That is right for
        an integration whose push IS its poll, and wrong for this one: our
        periodic tick is not a data fetch, it is maintenance — the token
        refresh, the base-station subscription renewal (#27), the MQTT
        reconnect (#32), the media prune.

        Every MQTT frame used to call it, and MQTT is the primary data source
        here, so on an account with any traffic the 30-minute health check only
        fired after 30 minutes of total MQTT silence — a base-station heartbeat
        alone was enough to push it back indefinitely. peteramelang caught the
        shadow of this as a token refresh at 5,845s against a documented worst
        case of 90 minutes (#35), and said he was not claiming a defect from
        it; he had found the reason the token in that same report expired.

        Entities get their update; the schedule is left alone. So is their
        availability: it follows the event stream (see _set_event_stream_up),
        and forcing it on with every frame (an SSE frame, a REST reply) kept
        entities "available" through an MQTT outage (review I6).
        """
        self.data = self.data or {}
        self.async_update_listeners()

    @property
    def _mqtt_expected(self) -> bool:
        """Whether this account has an event stream to keep up at all."""
        return bool(self.client.mqtt_url and self._devices)

    def _set_event_stream_up(self) -> None:
        """The stream is (back) up: entities are live again."""
        if not self.last_update_success:
            self.last_update_success = True
            self.last_exception = None
            self.async_update_listeners()

    async def call_with_session_retry[T](
        self,
        op_name: str,
        op: Callable[[], Awaitable[T]],
    ) -> T:
        """Run an Arlo API call; on Invalid-Token (2015) relogin and retry once.

        Arlo can invalidate a session server-side at any time — usually
        because the user logged in elsewhere (the official app on a
        different phone, for example). The token sitting in our memory
        looks fine but the next request comes back with error 2015.

        We surface that as SessionExpiredError from the client, catch it
        here, force a silent relogin via the trust cookie, and retry the
        same call once. Background work (the base-station ping, the device
        refresh) goes through here too: a token killed server-side used to
        stay dead until the token's age alone triggered the next login, up to
        90 minutes later, with every hub shown unreachable meanwhile (review
        I3).

        When the relogin fails too, the session is dead and only the user can
        revive it, so the reauth flow is started from here. The previous
        version of this docstring claimed the exception would "bubble — the
        coordinator's update loop turns it into a HA reauth flow", and that
        was simply wrong: the callers are entities, not the update loop, and
        camera.stream_source catches everything and returns None. The entry
        went on reporting `loaded`, the user was never told the account needed
        them, and **72 start_stream rejections were logged in ten minutes**,
        each one spending another silent login — which is exactly the retry
        loop _login_silent warns can lock the account out (#35).

        So the block is sticky: once the session is known dead, later calls
        fail immediately without touching Arlo, until a login succeeds again.
        Only genuine auth verdicts count. A TransientAPIError means the edge
        refused to answer and says nothing about the credentials (#32), so it
        propagates untouched — starting a reauth the user cannot act on would
        be worse than the silence.
        """
        if self._auth_is_dead:
            raise ConfigEntryAuthFailed("Arlo rejected this session; re-authenticate to continue")
        token = self.client.token
        try:
            return await op()
        except SessionExpiredError:
            await self._recover_session(op_name, token)
            return await op()

    def _mark_auth_dead(self, op_name: str, err: Exception) -> None:
        """Stop asking Arlo, and ask the user instead — once.

        HA dedupes concurrent reauth flows for the same entry, but the log
        storm and the spent login attempts are ours to prevent.
        """
        if self._auth_is_dead:
            return
        self._auth_is_dead = True
        _LOGGER.error(
            "Arlo rejected the session during %s and the silent re-login failed "
            "(%s). Pausing Arlo requests and asking for re-authentication.",
            op_name,
            err,
        )
        self.entry.async_start_reauth(self.hass)

    def location_for_device(self, device: DeviceInfo) -> LocationState | None:
        """Resolve a device to its location, falling back when unmatched.

        When no location claims the device's gateway, fall back to the first
        location so single-location accounts (and accounts where Arlo omitted
        gatewayDeviceIds) still gate/track correctly. The fallback is loud only
        when there is real ambiguity (more than one location).
        """
        match = resolve_location_for_device(device, self.locations.values())
        if match is not None:
            return match
        if not self.locations:
            return None
        fallback = next(iter(self.locations.values()))
        gateway = device.parent_id or device.device_id
        if len(self.locations) > 1:
            _LOGGER.warning(
                "Device %s (gateway %s) matched no location's gatewayDeviceIds; "
                "falling back to location %s",
                device.device_id,
                gateway,
                fallback.location_id,
            )
        else:
            _LOGGER.debug(
                "Device %s (gateway %s) not in gatewayDeviceIds; using sole location %s",
                device.device_id,
                gateway,
                fallback.location_id,
            )
        return fallback

    def mode_for_device(self, device_id: str) -> str | None:
        """The active security mode of the device's location, or None."""
        device = next((d for d in self._devices if d.device_id == device_id), None)
        if device is None:
            return None
        location = self.location_for_device(device)
        return location.active_mode if location is not None else None

    async def request_snapshot(self, device_id: str) -> None:
        """Ask Arlo for a fresh full-frame snapshot of a camera.

        The image arrives later via MQTT (fullFrameSnapshotAvailable) and is
        cached/archived by the update handler — this call only triggers it.
        Arlo refuses with error 4006 while the camera is disarmed (standby),
        so guard that up front and surface it as HomeAssistantError instead of
        firing a call that silently no-ops. Shared by the camera snapshot
        service and the per-camera snapshot button (#8).
        """
        from homeassistant.exceptions import HomeAssistantError

        if self.mode_for_device(device_id) == "standby":
            raise HomeAssistantError(
                "Cannot snapshot while disarmed — Arlo refuses cloud snapshots in standby"
            )
        try:
            await self.call_with_session_retry(
                "request_snapshot",
                lambda: self.client.request_snapshot(device_id),
            )
        except HomeAssistantError:
            raise
        except Exception as err:
            raise HomeAssistantError(f"Snapshot request failed: {err}") from err

    def _apply_mode(self, location_id: str | None, mode: str, custom: dict[str, str]) -> None:
        """Record a mode change from an MQTT event onto the right location.

        Events that carry a locationId route precisely. Events without one are
        only safe to apply when there is exactly one location; on multi-location
        accounts they are ambiguous and ignored rather than corrupting state.
        """
        if location_id is not None:
            location = self.locations.get(location_id)
            if location is not None:
                location.set_mode(mode, custom)
            else:
                _LOGGER.info("Mode event for unknown location %s: %s", location_id, mode)
            return
        if len(self.locations) == 1:
            next(iter(self.locations.values())).set_mode(mode, custom)
        elif len(self.locations) > 1:
            _LOGGER.debug(
                "Ambiguous mode push (no locationId) on multi-location account; ignoring"
            )

    def _log_subscribe_outcome(self) -> None:
        """Log the MQTT SUBACK summary in this (custom_components.eisenberg)
        namespace so HA's per-integration debug toggle surfaces grants,
        refusals and the user-topic verdict. The library-level eisenberg.mqtt
        grant logs sit in a namespace that toggle cannot reach.
        """
        if self._mqtt is None or self._mqtt.subscribe_outcome is None:
            return
        outcome = self._mqtt.subscribe_outcome
        _LOGGER.info(
            "MQTT SUBACK: %d granted, %d refused of %d",
            outcome.granted_count,
            outcome.refused_count,
            len(outcome.results),
        )
        if outcome.refused_topics:
            # DEBUG, not WARNING: partial refusals are expected on grantee/shared
            # or multi-base accounts (the broad d/{xCloudId}/out/# wildcard the
            # guest doesn't own gets refused), and per-device allowedMqttTopics
            # carry events regardless. Reachable via HA's debug toggle when
            # someone actually wants to inspect the granted/refused breakdown.
            _LOGGER.debug("MQTT refused topic filters: %s", outcome.refused_topics)
        user_topic = f"u/{self.client.user_id}/in/#"
        result = outcome.result_for(user_topic)
        verdict = "ABSENT" if result is None else ("GRANTED" if result.granted else "REFUSED")
        _LOGGER.info("MQTT user topic %s = %s", user_topic, verdict)
        # INFO, not DEBUG: whether the broker lets a doorbell's undeclared
        # cameras/<id> topic through decides whether its Motion is instant
        # or waits for the AI event, and one startup line should answer it.
        for device in self._devices:
            if not device.is_doorbell:
                continue
            result = outcome.result_for(device.camera_resource_filter)
            verdict = "ABSENT" if result is None else ("GRANTED" if result.granted else "REFUSED")
            _LOGGER.info(
                "MQTT doorbell %s camera topic %s = %s",
                device.device_name,
                device.camera_resource_filter,
                verdict,
            )

    def _sse_gap_resources(self, outcome: SubscribeOutcome) -> dict[str, str]:
        """Device resources no granted MQTT filter delivers, → their xCloudId.

        A device publishes its state as `cameras/<id>`, a doorbell also
        as `doorbells/<id>`, an all-in-one sensor as `sensors/<id>`. On
        accounts whose broker refuses the
        `d/{xCloudId}/out/#` wildcard, a resource missing from the device's
        allowedMqttTopics reaches nobody: the Gen2 doorbell's instant motion
        on `cameras/<id>` (issue #38). Those are the resources the SSE
        supplement exists for; anything MQTT delivers is left to MQTT.
        """
        granted = [r.topic for r in outcome.results if r.granted]
        gap: dict[str, str] = {}
        for device in self.cameras:
            resources = [f"cameras/{device.device_id}"]
            if device.is_doorbell:
                resources.append(f"doorbells/{device.device_id}")
            for resource in resources:
                topic = f"d/{device.x_cloud_id}/out/{resource}/is"
                if not any(topic_matches(f, topic) for f in granted):
                    gap[resource] = device.x_cloud_id
        for device in self.contact_sensors:
            resource = f"sensors/{device.device_id}"
            topic = f"d/{device.x_cloud_id}/out/{resource}/is"
            if not any(topic_matches(f, topic) for f in granted):
                gap[resource] = device.x_cloud_id
        return gap

    def _set_sse_resources(self, resources: dict[str, str]) -> None:
        """Fix the resources SSE may feed in, and the routes they take."""
        self._sse_resources = resources
        self._sse_router = TopicRouter()
        for pattern, handler in self._event_routes():
            self._sse_router.register(pattern, handler)

    async def _sync_sse(self) -> None:
        """Open or close the SSE supplement to match the latest SUBACK.

        Runs after every MQTT (re)connect: the broker's verdict can differ
        between connects, and SSE must only ever carry what MQTT cannot.
        """
        if self._mqtt is None or self._mqtt.subscribe_outcome is None:
            return
        gap = self._sse_gap_resources(self._mqtt.subscribe_outcome)
        self._set_sse_resources(gap)
        if not gap:
            if self._sse is not None:
                _LOGGER.info("MQTT now covers every device resource; closing SSE supplement")
                await self._sse.stop()
                self._sse = None
            return
        _LOGGER.info(
            "MQTT broker does not deliver %s; receiving them over SSE instead",
            sorted(gap),
        )
        if self._sse is None and self._http_session is not None:
            self._sse = SSEEventStream(
                url=EVENT_STREAM_URL,
                headers_factory=self.client.event_stream_headers,
                http_session=self._http_session,
                on_event=self._handle_sse_event,
                on_logout=self._handle_sse_logout,
                backoff=SSE_RECONNECT_BACKOFF,
                read_timeout=SSE_READ_TIMEOUT,
            )
            self._sse.start()

    async def _handle_sse_logout(self) -> None:
        """Arlo logged the SSE stream out; check the token before it reconnects.

        A logout follows our own token refresh, or a login elsewhere that
        killed the token. The stream would reconnect with a dead token and be
        refused on every retry. Re-reading the device list answers 2015 on a
        dead token, which re-logs in (review I3); on a live one it is a plain
        read.
        """
        await self._refresh_device_properties()

    async def _handle_sse_event(self, payload: dict[str, Any]) -> None:
        """Route one SSE frame through the MQTT handlers, if it fills a gap.

        SSE carries every account event; MQTT already delivers almost all of
        them, so everything outside _sse_resources is dropped unseen. An
        accepted frame gets the topic MQTT would have used — the payload is
        the same JSON either way, and `d/{x}/out/{resource}/{action}` is the
        shape for device resources.
        """
        resource = payload.get("resource")
        action = payload.get("action")
        if not isinstance(resource, str) or not isinstance(action, str):
            return
        x_cloud_id = self._sse_resources.get(resource)
        if x_cloud_id is None:
            return
        topic = f"d/{x_cloud_id}/out/{resource}/{action}"
        _LOGGER.debug("SSE recv topic=%s", topic)
        handlers = self._sse_router.match(topic)
        if not handlers:
            _LOGGER.info("Unhandled SSE topic %s: %s", topic, loggable(payload, 500))
            return
        for handler in handlers:
            result = handler(topic, payload)
            if asyncio.iscoroutine(result):
                await result

    async def async_set_active_mode(self, location_id: str, mode: str) -> None:
        """Set the security mode of one location via the v3 location API.

        Pushes the new mode + that location's revision counter, then stores the
        revision the server returns. MQTT publishes the change shortly after,
        but we update the location optimistically so the UI reflects the
        request immediately.

        On any failure (typically a stale revision after another client changed
        the mode), refetch the live revision and retry once. Beyond that,
        surface the original error.
        """
        location = self.locations.get(location_id)
        if location is None:
            raise RuntimeError(f"Unknown location {location_id} — cannot set mode")

        from eisenberg import APIError

        # `mode` is what the select offers: a standard mode, or a custom
        # mode's label, sent as "custom" plus the key each gateway runs (#39).
        custom: dict[str, str] | None = None
        if mode not in _STANDARD_MODES:
            custom = location.custom_target(mode)
            if not custom:
                raise ValueError(f"Unknown mode {mode!r} for location {location_id}")
            mode = CUSTOM_MODE

        async def _do_set() -> Any:
            return await self.client.set_active_mode(
                location_id, mode, location.mode_revision, custom
            )

        try:
            result = await self.call_with_session_retry("set_active_mode", _do_set)
        except APIError:
            _LOGGER.info("set_active_mode failed, refreshing revision and retrying once")
            state = await self.client.get_active_mode(location_id)
            location.mode_revision = state.revision or 1
            result = await self.call_with_session_retry("set_active_mode", _do_set)

        if result.revision:
            location.mode_revision = result.revision
        if result.properties is not None:
            location.set_mode(result.properties.mode, result.properties.custom)
        else:
            location.set_mode(mode, custom or {})
        self._push_to_entities()

    async def _save_cookies(self) -> None:
        """Persist trust cookies from the session to the config entry."""
        if self._http_session is None:
            return
        cookie_jar = self._http_session.cookie_jar
        cookies: list[dict[str, str]] = []
        for morsel in cookie_jar:
            if morsel.key.startswith(TRUST_COOKIE_PREFIX):
                cookies.append(
                    {
                        "name": morsel.key,
                        "value": morsel.value,
                        "domain": morsel["domain"],
                        "path": morsel["path"],
                    }
                )
        if cookies:
            new_data = {**self.entry.data, CONF_TRUST_COOKIE: cookies}
            self.hass.config_entries.async_update_entry(self.entry, data=new_data)
            _LOGGER.info("Persisted %d trust cookies", len(cookies))

    async def async_setup(self) -> None:
        """Initialize client and MQTT on first refresh."""

        from yarl import URL

        cookie_jar = aiohttp.CookieJar(unsafe=True)

        # Restore only the browser trust cookie — skip transient cookies
        # (__cf_bm, AWSALB, JSESSIONID) which expire quickly and cause issues
        saved_cookies: list[dict[str, str]] = self.entry.data.get(CONF_TRUST_COOKIE, [])
        for cookie_data in saved_cookies:
            if not cookie_data["name"].startswith(TRUST_COOKIE_PREFIX):
                continue
            domain = cookie_data.get("domain", "ocapi-app.arlo.com")
            if domain.startswith("."):
                domain = domain[1:]
            path = cookie_data.get("path", "/")
            # Value stays URL-encoded (e.g. %3D not =) to avoid http.cookies quoting
            cookie_jar.update_cookies(
                {cookie_data["name"]: cookie_data["value"]},
                URL(f"https://{domain}{path}"),
            )

        _LOGGER.info(
            "Restored %d cookies, trust cookie present: %s",
            len(saved_cookies),
            any(c["name"].startswith(TRUST_COOKIE_PREFIX) for c in saved_cookies),
        )

        self._http_session = aiohttp.ClientSession(cookie_jar=cookie_jar)
        self.client.set_http_session(self._http_session)

        # Anything but a verdict on the credentials must end in
        # ConfigEntryNotReady: HA retries that on its own backoff, while any
        # other exception is a permanent SETUP_ERROR that only a manual reload
        # clears. DNS that is not up yet at boot was enough to get there.
        try:
            await self._login_silent()
        except MfaRequired as err:
            raise ConfigEntryAuthFailed(
                "Trust cookie expired — re-authenticate to continue"
            ) from err
        except (AuthenticationError, RateLimitedError) as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ARLO_UNREACHABLE as err:
            # Arlo was not reached, or answered without a verdict. The
            # credentials are untested, so this is not a reauth.
            raise ConfigEntryNotReady(f"Arlo login failed: {err!r}") from err

        try:
            self._devices = await self.client.get_devices()
        except (*ARLO_UNREACHABLE, SessionExpiredError) as err:
            # A token rejected seconds after it was issued is Arlo's
            # problem, not the credentials': the next attempt logs in anew.
            raise ConfigEntryNotReady(f"Arlo device discovery failed: {err!r}") from err

        # Collect every distinct xCloudId — accounts with cameras on
        # multiple base stations need a subscription per base or events
        # from the others never reach us. Order is preserved (dict trick)
        # so MQTT logs stay stable across restarts.
        x_cloud_ids = list(dict.fromkeys(d.x_cloud_id for d in self._devices))
        _LOGGER.info(
            "Discovered %d device(s) across %d base(s): xCloudIds=%s",
            len(self._devices),
            len(x_cloud_ids),
            x_cloud_ids,
        )
        for device in self._devices:
            _LOGGER.info(
                "  device id=%s name=%r model=%s type=%s cloud=%s mqttTopics=%d",
                device.device_id,
                device.device_name,
                device.model_id,
                device.device_type,
                device.x_cloud_id,
                len(device.allowed_mqtt_topics),
            )
            # Full topic list at DEBUG — the map of which resources each
            # model (camera vs doorbell) actually publishes on.
            _LOGGER.debug(
                "  device %s allowedMqttTopics=%s",
                device.device_id,
                device.allowed_mqtt_topics,
            )
            # The properties block is where base-stationed cameras carry
            # battery and signal, so log it: when those entities stay
            # unknown, this line says whether the data was ever there.
            # Logged near-whole on purpose: truncating this to a couple of
            # hundred characters cuts off exactly the keys it exists to
            # reveal (the live payload puts signalStrength and
            # connectionState well past the 500th character).
            _LOGGER.debug(
                "  device %s properties=%s",
                device.device_id,
                loggable(device.properties or {}, 4000),
            )
        bases = [d for d in self._devices if d.is_base_station]
        if bases:
            _LOGGER.info(
                "Excluding %d base station(s) from camera entities (kept as "
                "gateways for mode/connectivity): %s",
                len(bases),
                [d.device_id for d in bases],
            )
        self._log_gateway_span()

        # Start MQTT. A failure here is not fatal to the account, only to this
        # attempt — surface it as ConfigEntryNotReady so HA retries setup on
        # its own backoff instead of leaving the entry up and deaf until the
        # first health tick half an hour later.
        if self.client.mqtt_url and self.client.user_id and self.client.token and x_cloud_ids:
            if not await self._ensure_mqtt():
                raise ConfigEntryNotReady("Could not connect to the Arlo event stream")
            # Old-style base stations publish nothing until this session
            # registers with them, and hold their children's battery, signal
            # and connectionState until asked. Do both now that the broker
            # subscription is live, so the reply has somewhere to land
            # (issue #27). No-op on base-less accounts.
            await self._bring_up_base_stations()
            # ...and keep the registration alive: it lapses within about
            # two minutes (issue #45).
            self._start_base_station_ping()
            # Read the device list once more now that the hub knows about
            # us: on base-stationed accounts the battery and signal values
            # only show up in that payload after registration (issue #27).
            if any(d.is_base_station for d in self._devices):
                await self._refresh_device_properties()

        # Discover location + current mode + revision via v3 endpoints.
        # This runs before snapshot requests so we can skip them when the
        # camera is disarmed (Arlo refuses with error 4006).
        try:
            self.locations = {}
            infos = relevant_locations(await self.client.get_locations(), self._devices)
            for info in infos:
                location = LocationState.from_info(info)
                try:
                    state = await self.client.get_active_mode(info.location_id)
                    location.mode_revision = state.revision or 1
                    if state.properties is not None:
                        location.set_mode(state.properties.mode, state.properties.custom)
                except Exception:
                    _LOGGER.warning(
                        "Could not fetch mode for location %s",
                        info.location_id,
                        exc_info=True,
                    )
                try:
                    location.custom_modes = await self.client.get_custom_modes(info.location_id)
                except Exception:
                    # Standard modes still work; only the custom ones go missing.
                    _LOGGER.warning(
                        "Could not fetch custom modes for location %s",
                        info.location_id,
                        exc_info=True,
                    )
                self.locations[info.location_id] = location
            if len(self.locations) > 1:
                _LOGGER.info(
                    "Discovered %d locations: %s",
                    len(self.locations),
                    {
                        loc.location_id: {
                            "mode": loc.active_mode,
                            "gateways": loc.gateway_device_ids,
                        }
                        for loc in self.locations.values()
                    },
                )
            elif self.locations:
                sole = next(iter(self.locations.values()))
                _LOGGER.info(
                    "Initial mode: %s (revision=%s, location=%s)",
                    sole.active_mode,
                    sole.mode_revision,
                    sole.location_id,
                )
        except Exception:
            _LOGGER.warning("Could not fetch initial locations/mode", exc_info=True)

        await self._request_initial_snapshots()

        # Restore the dashboard tile from the archive and clean up old
        # files. Both are no-ops when media archival is disabled.
        await self._seed_image_cache_from_disk()
        await self._prune_old_media()

    def _event_routes(self) -> list[tuple[str, EventHandler]]:
        """Topic pattern → handler table, shared by MQTT and the SSE supplement."""
        routes: list[tuple[str, EventHandler]] = []

        # Camera state updates
        routes.append(("d/+/out/cameras/+/is", self._handle_camera_state))

        # Full device-properties dump — carries spotlight, battery, WiFi,
        # motion zones etc. Topic name is misleading; same handler works
        # because `properties` is a superset of the partial-update shape.
        routes.append(("d/+/out/cameras/+/privacyZones/is", self._handle_camera_state))

        # Doorbell state updates. Video doorbells (e.g. FB1001A) are a
        # distinct `doorbells` resource — not `cameras` — and publish their
        # motionDetected/battery/signal on this topic. Same payload shape as
        # cameras, so the same handler parses it; topic part[4] is still the
        # deviceId. Without this, doorbell entities never update (issue #10).
        routes.append(("d/+/out/doorbells/+/is", self._handle_camera_state))
        routes.append(("d/+/out/doorbells/+/privacyZones/is", self._handle_camera_state))

        # Snapshot available — cameras and doorbells both emit this.
        routes.append(("d/+/out/cameras/+/fullFrameSnapshotAvailable", self._handle_snapshot))
        routes.append(("d/+/out/doorbells/+/fullFrameSnapshotAvailable", self._handle_snapshot))

        # Some models answer a snapshot request on `lastImageSnapshotAvailable`
        # instead — same image, different property name — even when the request
        # went out as a fullFrameSnapshot. Without this the reply falls through
        # as an Unhandled topic and the tile never refreshes (issue #26).
        routes.append(
            ("d/+/out/cameras/+/lastImageSnapshotAvailable", self._handle_last_image_snapshot)
        )
        routes.append(
            ("d/+/out/doorbells/+/lastImageSnapshotAvailable", self._handle_last_image_snapshot)
        )

        # All-in-one sensor (MS1001) state: contactState, batteryLevel.
        routes.append(("d/+/out/sensors/+/is", self._handle_sensor_state))

        # Siren state
        routes.append(("d/+/out/siren/+/is", self._handle_siren))

        # Feed notifications (motion events, mode changes)
        routes.append(("u/+/in/feed/live", self._handle_feed))

        # Media uploads
        routes.append(("u/+/in/library/add", self._handle_media_upload))

        # Mode changes
        routes.append(("u/+/in/automation/activeMode/is", self._handle_active_mode))
        routes.append(("u/+/in/automation/customModes/is", self._handle_custom_modes))

        # Connectivity
        routes.append(("d/+/out/basestation/connectivity/is", self._handle_connectivity))

        # Base station heartbeat (frequent, includes connectionState)
        routes.append(("d/+/out/basestation/is", self._handle_basestation))

        # Per-device states broadcast — activeMode mirrors the automation
        # topic in friendly name form, plus motionStart actions config.
        routes.append(("d/+/out/devices/+/states/is", self._handle_device_states))

        # A base station's answer to our `{action: get, resource: devices}`
        # pull. Arlo derives the topic from the reply's resource, so the
        # bare `devices` resource lands one segment up from the per-device
        # `devices/{id}/states` route above (issue #27). Deliberately a
        # narrow route, not a `devices/#` catch-all: an unexpected shape
        # must keep surfacing through the Unhandled MQTT topic log.
        routes.append(("d/+/out/devices/is", self._handle_devices_response))

        # The base station's acknowledgement of our event subscription.
        routes.append(("d/+/out/subscriptions/+/is", self._handle_subscription_ack))

        # Geofence configuration push — informational only, just absorb
        # the topic so it doesn't show up as Unhandled.
        routes.append(("u/+/in/automation/geofences/is", self._handle_geofences))

        # Which sensors would hold up each mode, i.e. which are open. The
        # same open/close arrives first-hand on `sensors/<id>`; absorb it.
        routes.append(("u/+/in/automation/exceptionSensors/is", self._handle_exception_sensors))

        return routes

    def _register_mqtt_handlers(self) -> None:
        """Register MQTT topic handlers."""
        if self._mqtt is None:
            return
        for pattern, handler in self._event_routes():
            self._mqtt.on(pattern, handler)

        # Reconnect handler. Bound to *this* stream: the callback fires from
        # the tail of a listen loop that may already have been replaced, and
        # an unbound one would then clear the handle to its own successor.
        stream = self._mqtt
        self._mqtt.on_disconnect(lambda: self._handle_mqtt_disconnect(stream))

    def _log_gateway_span(self) -> None:
        """Record how many Arlo gateways the account is spread across.

        A gateway is whatever an xCloudId belongs to: a base station, or a
        base-less camera, which is its own. This used to count xCloudIds and
        call them base stations at WARNING, so an account of three ordinary
        cameras was told it had three base stations and asked to go and
        check something that was never wrong (issue #29). Spanning several
        gateways is the normal shape of both kinds of account — worth
        stating, since it is the first thing to look at when one device's
        events never arrive, and not worth warning about.
        """
        x_cloud_ids = list(dict.fromkeys(d.x_cloud_id for d in self._devices))
        if len(x_cloud_ids) < 2:
            return
        bases = [d for d in self._devices if d.is_base_station]
        if bases:
            _LOGGER.info(
                "Account spans %d Arlo gateways (%d base station(s)) — subscribing "
                "to all. If a device's entities stay unknown, check its xCloudId is "
                "among those subscribed above.",
                len(x_cloud_ids),
                len(bases),
            )
        else:
            _LOGGER.info(
                "Account spans %d Arlo gateways — subscribing to all. With no hub "
                "each camera is its own gateway, so this is the expected shape. If "
                "a device's entities stay unknown, check its xCloudId is among "
                "those subscribed above.",
                len(x_cloud_ids),
            )

    async def _handle_camera_state(self, topic: str, payload: dict[str, Any]) -> None:
        """Handle camera device state updates."""
        # Extract device_id from topic: d/{xCloudId}/out/cameras/{deviceId}/is
        parts = topic.split("/")
        if len(parts) < 5:
            return
        device_id = parts[4]

        properties = payload.get("properties") or payload.get("states", {})
        try:
            state = DeviceState.model_validate(properties)
            # Merge, never replace: these frames are partial. A block
            # carrying only activityState must not wipe the battery and
            # signal a base station handed us moments earlier — on
            # hub-backed accounts that reply is the only source there is
            # (issue #24).
            self._merge_device_state(device_id, state)
            if DoorbellPress.model_validate(properties).button_pressed:
                self.doorbell_presses[device_id] = self.doorbell_presses.get(device_id, 0) + 1
                _LOGGER.info("Doorbell %s pressed", device_id)
            _LOGGER.debug(
                "Camera %s state: motion=%s activity=%s raw=%s",
                device_id,
                state.motion_detected,
                state.activity_state,
                loggable(properties, 4000),
            )
            raw_spot: Any = (
                cast("dict[str, Any]", properties).get("spotlight")
                if isinstance(properties, dict)
                else None
            )
            if isinstance(raw_spot, dict):
                spotlight_raw = cast("dict[str, Any]", raw_spot)
                try:
                    self.spotlight_states[device_id] = SpotlightState.model_validate(spotlight_raw)
                    _LOGGER.debug(
                        "Spotlight %s: enabled=%s intensity=%s",
                        device_id,
                        self.spotlight_states[device_id].enabled,
                        self.spotlight_states[device_id].intensity,
                    )
                except Exception:
                    _LOGGER.warning(
                        "Failed to parse spotlight for %s: %s",
                        device_id,
                        loggable(spotlight_raw, 200),
                    )
            # Surface Arlo's "Invalid camera activity state change" error
            # once at INFO so it's clear why disarmed snapshots are silent.
            err = payload.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message"))  # pyright: ignore[reportUnknownArgumentType,reportUnknownMemberType]
                _LOGGER.info("Camera %s rejected request: %s", device_id, msg)
            self._push_to_entities()
        except Exception:
            _LOGGER.warning(
                "Failed to parse camera state for %s: %s",
                device_id,
                loggable(payload, 500),
            )

    def _media_lock(self, device_id: str) -> asyncio.Lock:
        return self._media_locks.setdefault(device_id, asyncio.Lock())

    def _fetch_media_in_background(self, work: Coroutine[Any, Any, None], name: str) -> None:
        """Run media downloads off the event pipeline.

        The MQTT listen loop awaits each handler before it reads the next
        packet, so a handler that downloaded a clip held up every other
        camera's motion, a doorbell press, a mode change: for as long as the
        download took, up to aiohttp's five-minute default (review I5).
        """
        self.entry.async_create_background_task(self.hass, work, name=f"{DOMAIN}_{name}")

    def _store_snapshot(self, device_id: str, url: str) -> None:
        """Record a snapshot URL, then cache and archive it in the background.

        Shared by both snapshot topics so the two delivery paths cannot
        drift apart.
        """
        self.latest_snapshots[device_id] = url
        # Arlo's notice carries no capture time; it follows the request by a
        # second or two, so its arrival is the closest there is.
        arrived = datetime.now(UTC)
        self._fetch_media_in_background(
            self._download_snapshot(device_id, url, arrived), f"snapshot_{device_id}"
        )

    async def _download_snapshot(self, device_id: str, url: str, arrived: datetime) -> None:
        async with self._media_lock(device_id):
            # Cache bytes first — presigned URLs expire — and show them.
            await self._cache_image_bytes(device_id, url, PreviewSource.SNAPSHOT, arrived)
            self._push_to_entities()
            await self._archive_media(device_id, url, "snapshot", "jpg")

    async def _handle_snapshot(self, topic: str, payload: dict[str, Any]) -> None:
        """Handle snapshot available notification."""
        parts = topic.split("/")
        if len(parts) < 5:
            return
        device_id = parts[4]

        properties = payload.get("properties", {})
        try:
            snap = SnapshotAvailable.model_validate(properties)
            _LOGGER.debug("Snapshot available for %s", device_id)
            self._store_snapshot(device_id, snap.presigned_url)
        except Exception:
            _LOGGER.warning(
                "Failed to parse snapshot for %s: %s",
                device_id,
                loggable(payload, 500),
            )

    async def _handle_last_image_snapshot(self, topic: str, payload: dict[str, Any]) -> None:
        """Handle a snapshot delivered on the lastImageSnapshotAvailable topic."""
        parts = topic.split("/")
        if len(parts) < 5:
            return
        device_id = parts[4]

        properties = payload.get("properties", {})
        try:
            snap = LastImageSnapshotAvailable.model_validate(properties)
            _LOGGER.debug("Last-image snapshot available for %s", device_id)
            self._store_snapshot(device_id, snap.presigned_url)
        except Exception:
            _LOGGER.warning(
                "Failed to parse last-image snapshot for %s: %s",
                device_id,
                loggable(payload, 500),
            )

    async def _handle_siren(self, topic: str, payload: dict[str, Any]) -> None:
        """Handle siren state updates."""
        parts = topic.split("/")
        if len(parts) < 5:
            return
        device_id = parts[4]

        properties = payload.get("properties", {})
        try:
            state = SirenState.model_validate(properties)
            self.siren_states[device_id] = state
            _LOGGER.debug("Siren %s: %s", device_id, state.siren_state)
            self._push_to_entities()
        except Exception:
            _LOGGER.warning(
                "Failed to parse siren for %s: %s",
                device_id,
                loggable(payload, 500),
            )

    async def _handle_feed(self, topic: str, payload: dict[str, Any]) -> None:
        """Handle feed notifications (motion events, mode changes)."""
        feed_type = payload.get("type")

        if feed_type == "motion":
            try:
                event = MotionEvent.model_validate(payload)
            except Exception:
                _LOGGER.warning(
                    "Failed to parse motion event: %s",
                    loggable(payload, 500),
                )
                return
            self.motion_events[event.device_id] = event
            if event.thumbnail_url:
                self.latest_thumbnails[event.device_id] = event.thumbnail_url
            _LOGGER.debug(
                "Motion event: device=%s category=%s",
                event.device_id,
                event.obj_category,
            )
            # The detection sensors first: automations key on them and they
            # need nothing downloaded. The media follows in the background.
            self._push_to_entities()
            self._fetch_media_in_background(
                self._download_motion_media(event), f"motion_media_{event.device_id}"
            )

        elif feed_type == "modeChange":
            try:
                event = ModeChangeEvent.model_validate(payload)
                # A custom mode shows up here as one gateway's mode key, which
                # cannot say what the whole location runs; the activeMode
                # event that accompanies it does, so leave it to that (#39).
                if event.active_mode in _STANDARD_MODES:
                    self._apply_mode(event.location_id, event.active_mode, {})
                _LOGGER.debug(
                    "Mode change: location=%s mode=%s", event.location_id, event.active_mode
                )
                self._push_to_entities()
            except Exception:
                _LOGGER.warning(
                    "Failed to parse mode change: %s",
                    loggable(payload, 500),
                )
        else:
            _LOGGER.info(
                "Unknown feed type '%s': %s",
                feed_type,
                loggable(payload, 500),
            )

    async def _download_motion_media(self, event: MotionEvent) -> None:
        """Cache and archive a motion event's media, then fire eisenberg_media.

        The event fires once the archive is done, as it always has, so its
        file fields stay filled in.
        """
        category = (event.obj_category or "unknown").lower()
        clip: Path | None = None
        thumbnail: Path | None = None
        async with self._media_lock(event.device_id):
            if event.thumbnail_url:
                await self._cache_image_bytes(
                    event.device_id,
                    event.thumbnail_url,
                    PreviewSource.MOTION,
                    # Arlo's own capture time, in milliseconds.
                    from_epoch(event.utc_created_date / 1000),
                )
                self._push_to_entities()
                thumbnail = await self._archive_media(
                    event.device_id, event.thumbnail_url, f"motion_{category}_thumb", "jpg"
                )
            if event.content_url:
                clip = await self._archive_media(
                    event.device_id, event.content_url, f"motion_{category}", "mp4"
                )

            # Arlo's links are presigned: anyone holding one fetches the clip
            # without credentials, and every event lands in the recorder
            # database. Only the archived copies are named here.
            self.hass.bus.async_fire(
                EVENT_MEDIA,
                {
                    "device_id": event.device_id,
                    "type": "motion",
                    "category": event.obj_category,
                    "categories": event.obj_categories,
                    "duration": event.duration,
                    "timestamp": event.utc_created_date,
                    "content_file": str(clip) if clip else None,
                    "content_media_id": self._media_source_id(clip),
                    "thumbnail_file": str(thumbnail) if thumbnail else None,
                    "thumbnail_media_id": self._media_source_id(thumbnail),
                },
            )

    async def _handle_media_upload(self, topic: str, payload: dict[str, Any]) -> None:
        """Handle media upload notifications."""
        try:
            upload = MediaUpload.model_validate(payload)
            _LOGGER.debug(
                "Media upload for %s: stopped=%s",
                upload.device_id,
                upload.recording_stopped,
            )
        except Exception:
            _LOGGER.warning(
                "Failed to parse media upload: %s",
                loggable(payload, 500),
            )

    async def _handle_active_mode(self, topic: str, payload: dict[str, Any]) -> None:
        """Handle automation active mode updates."""
        properties = payload.get("properties", {})
        try:
            mode = ActiveMode.model_validate(properties)
            location_id = payload.get("locationId")
            self._apply_mode(
                location_id if isinstance(location_id, str) else None,
                mode.properties.mode,
                mode.properties.custom,
            )
            _LOGGER.debug("Active mode update: %s", mode.properties.mode)
            self._push_to_entities()
        except Exception:
            _LOGGER.warning(
                "Failed to parse active mode: %s",
                loggable(payload, 500),
            )

    async def _handle_custom_modes(self, topic: str, payload: dict[str, Any]) -> None:
        """Custom modes created, renamed or deleted in the Arlo app (#39)."""
        location_id = payload.get("locationId")
        location = self.locations.get(location_id) if isinstance(location_id, str) else None
        if location is None:
            _LOGGER.info("Custom modes for unknown location %s", location_id)
            return
        try:
            location.custom_modes = custom_mode_labels(payload["properties"]["properties"])
        except Exception:
            _LOGGER.warning("Failed to parse custom modes: %s", loggable(payload, 500))
            return
        _LOGGER.debug("Custom modes for %s: %s", location_id, location.custom_modes)
        self._push_to_entities()

    async def _handle_connectivity(self, topic: str, payload: dict[str, Any]) -> None:
        """Handle connectivity updates."""
        _LOGGER.debug("Connectivity update: %s", loggable(payload, 200))

    async def _handle_sensor_state(self, topic: str, payload: dict[str, Any]) -> None:
        """Handle an all-in-one sensor's state: d/{xCloudId}/out/sensors/{id}/is."""
        device_id = topic.split("/")[4]
        properties = payload.get("properties", {})
        try:
            state = DeviceState.model_validate(properties)
        except Exception:
            _LOGGER.warning(
                "Failed to parse sensor state for %s: %s",
                device_id,
                loggable(payload, 500),
            )
            return
        self._merge_device_state(device_id, state)
        _LOGGER.debug("Sensor %s state: contact=%s", device_id, state.contact_state)
        self._push_to_entities()

    async def _handle_devices_response(self, topic: str, payload: dict[str, Any]) -> None:
        """Handle a base station's answer to `{action: get, resource: devices}`.

        Shape: `{"resource": "devices", "devices": {deviceId: {props}}}` —
        one property block per gatewayed device, either flat or nested as
        `{"properties": {props}, "states": {...}}` (VMB4000, issue #42);
        pyaarlo reads both (super.py `event.get("properties", event)`).
        For cameras behind an
        old-style base station this is the ONLY way battery, signal strength
        and connectionState ever arrive: the hub never pushes them
        unsolicited (issue #27). pyaarlo dispatches the same shape in
        backend.py `_event_dispatcher` under `resource == 'devices'`.
        """
        if payload.get("resource") != "devices":
            return
        raw_devices: Any = payload.get("devices")
        if not isinstance(raw_devices, dict):
            return

        updated = 0
        for device_id, block in cast("dict[str, Any]", raw_devices).items():
            if not isinstance(block, dict):
                _LOGGER.warning(
                    "Base station reported a non-object state block for %s: %s",
                    device_id,
                    loggable(block, 200),
                )
                continue
            props: Any = cast("dict[str, Any]", block).get("properties", block)
            try:
                state = DeviceState.model_validate(props)
            except Exception:
                _LOGGER.warning(
                    "Failed to parse base station state for %s: %s",
                    device_id,
                    loggable(block, 300),
                )
                continue
            merged = self._merge_device_state(device_id, state)
            # Keyed by the device the block describes, so the base's own
            # entry lands under the gateway id the connectivity sensor
            # resolves against (parentId, per #14).
            if state.connection_state is not None:
                self.basestation_connection[device_id] = state.connection_state
            if merged:
                updated += 1

        if updated:
            _LOGGER.info("Base station reported state for %d device(s)", updated)
            self._push_to_entities()

    def _merge_device_state(self, device_id: str, incoming: DeviceState) -> bool:
        """Fold the non-null fields of `incoming` onto the stored state.

        State reaches us in partial blocks from several sources — a hub
        reply carrying only battery must not wipe the activity state MQTT
        delivered a second earlier.
        """
        updates = incoming.model_dump(exclude_none=True)
        if not updates:
            return False
        current = self.device_states.get(device_id)
        self.device_states[device_id] = (
            incoming if current is None else current.model_copy(update=updates)
        )
        return True

    async def _refresh_device_properties(self) -> None:
        """Re-read the REST device list and apply each device's properties.

        Cameras behind an old-style base station report battery and signal
        in this payload rather than pushing them over MQTT, and the values
        appear once the hub has populated them — so reading the list only at
        startup, as we did, can miss them forever (issue #27). pyaarlo
        re-reads it on a timer for exactly this reason (`_refresh_devices`),
        noting that newer devices carry state here and older ones do not.
        """
        if self._auth_is_dead:
            return
        try:
            devices = await self.call_with_session_retry("get_devices", self.client.get_devices)
        except ConfigEntryAuthFailed:
            # The user has been asked to re-authenticate; nothing to read.
            return
        except Exception:
            _LOGGER.warning("Could not re-read the device list", exc_info=True)
            return

        updated = 0
        for device in devices:
            props = device.properties
            if not props:
                continue
            try:
                state = DeviceState.model_validate(props)
            except Exception:
                _LOGGER.warning(
                    "Failed to parse device properties for %s: %s",
                    device.device_id,
                    loggable(props, 300),
                )
                continue
            if self._merge_device_state(device.device_id, state):
                updated += 1
            # The connectivity sensor reads a different map, keyed by the
            # device the state describes (its gateway, per #14). Without
            # this the value arrives, parses, and is filed where nothing
            # looks for it — which is why a base-less camera's sensor sat
            # at unknown while the answer was in the payload all along.
            if state.connection_state is not None:
                self.basestation_connection[device.device_id] = state.connection_state

        if updated:
            _LOGGER.debug("Refreshed properties for %d device(s)", updated)
            self._push_to_entities()

    async def _request_initial_snapshots(self) -> None:
        """Seed the tiles, for cameras only.

        Only when the camera's own location is armed — Arlo refuses with
        error 4006 ("Invalid camera activity state change") in standby, so
        asking just generates noise. Gating per-device (not on a single
        global mode) is what makes this correct on multi-location accounts.

        Base stations are excluded because they are not cameras: asking one
        for a snapshot earns an Arlo error 4000 ("Resource not found"),
        which is exactly what turned up in a reporter's log.
        """
        for device in self.cameras:
            mode = self.mode_for_device(device.device_id)
            if mode and mode != "standby":
                try:
                    await self.client.request_snapshot(device.device_id)
                    _LOGGER.debug("Requested initial snapshot for %s", device.device_id)
                except Exception:
                    _LOGGER.debug("Could not request snapshot for %s", device.device_id)

    async def _handle_subscription_ack(self, topic: str, payload: dict[str, Any]) -> None:
        """A base station confirming it will publish events to this session.

        Arrives after `register_event_subscription`. Beyond confirming the
        registration was honoured, it is the hub speaking to us directly, so
        it doubles as proof the hub is reachable (issue #27).

        Every client's registration is acknowledged on this topic, not just
        ours: the official app's arrives every ~20 s while it is open. Only
        `{userId}_web` is ours; logging the others as ours made a lapsed
        registration look alive (issue #46). Any ack still proves the hub
        is reachable.
        """
        base_id = payload.get("from")
        if not isinstance(base_id, str):
            return
        resource = payload.get("resource")
        subscriber = resource.removeprefix("subscriptions/") if isinstance(resource, str) else None
        if subscriber == f"{self.client.user_id}_web":
            _LOGGER.debug("Base station %s confirmed our event subscription", base_id)
        else:
            _LOGGER.debug(
                "Base station %s confirmed another client's event subscription (%s)",
                base_id,
                subscriber,
            )
        if self.basestation_connection.get(base_id) != "available":
            self.basestation_connection[base_id] = "available"
            self._push_to_entities()

    async def _maybe_renew_base_stations(self) -> None:
        """Renew the base-station registrations, unless one was just made.

        The health refresh fires seconds after startup has already brought
        the base stations up, and repeating it there registered and pulled
        twice on every boot.
        """
        if time.monotonic() - self._last_base_bringup < BASE_STATION_RENEW_INTERVAL:
            return
        await self._bring_up_base_stations()

    async def _bring_up_base_stations(self) -> None:
        """Register with every base station, then ask it for its state.

        Order matters and is the whole fix: an old-style base station
        publishes nothing to a session that has not registered with it, so
        asking first and registering later leaves the question unanswered —
        exactly what the field showed when only the pull shipped (#27).

        The registration is also the only round trip we make to the hub
        itself, so its outcome doubles as the connectivity signal: a reply
        means the hub is reachable. pyaarlo derives base availability the
        same way.

        Base-less cameras are their own gateway, are published to directly
        and already report battery and signal over REST — those accounts
        register with nobody and are untouched by any of this.
        """
        self._last_base_bringup = time.monotonic()
        for device in self._devices:
            if not device.is_base_station:
                continue
            base_id = device.device_id
            if not await self._register_with_base(base_id):
                # Nothing will answer, so don't bother asking.
                continue
            try:
                await self.call_with_session_retry(
                    "request_device_states",
                    functools.partial(self.client.request_device_states, base_id),
                )
                _LOGGER.debug("Requested device states from base station %s", base_id)
            except Exception:
                _LOGGER.warning(
                    "Could not pull device states from base station %s",
                    base_id,
                    exc_info=True,
                )

    def _start_base_station_ping(self) -> None:
        """Re-register with every base station every minute (issue #45).

        Tied to the config entry, so it stops on unload and also when a
        setup that fails after this point is retried. No-op on base-less
        accounts.
        """
        if not any(d.is_base_station for d in self._devices):
            return
        self.entry.async_on_unload(
            async_track_time_interval(
                self.hass,
                self._ping_base_stations,
                BASE_STATION_PING_INTERVAL,
                name="eisenberg base station ping",
                cancel_on_shutdown=True,
            )
        )

    async def _ping_base_stations(self, _now: datetime) -> None:
        """Renew this session's registration with every base station.

        Registration only: the device-state pull stays on the health tick,
        since battery and signal change slowly and it is the registration
        that lapses.

        Skipped while the session is known dead: the user has been asked to
        re-authenticate, and a minute-by-minute call would only fail.
        """
        if self._auth_is_dead:
            return
        for device in self._devices:
            if device.is_base_station:
                await self._register_with_base(device.device_id)

    async def _register_with_base(self, base_id: str) -> bool:
        """Register this session with one base station; True if it accepted.

        The outcome is the base's connectivity: a reply means the hub is
        reachable. A refusal warns once, when the base goes unavailable, not
        on every one-minute ping that follows.

        A rejected token is not the hub's doing. It is re-logged once (see
        call_with_session_retry), and if the session cannot be recovered the
        hub keeps the state it had: showing every hub unreachable because Arlo
        killed the session is what review I3 found.
        """
        try:
            await self.call_with_session_retry(
                "register_event_subscription",
                functools.partial(self.client.register_event_subscription, base_id),
            )
        except (ConfigEntryAuthFailed, SessionExpiredError) as err:
            _LOGGER.debug("Not registered with base station %s: %s", base_id, err)
            return False
        except Exception:
            if self.basestation_connection.get(base_id) == "unavailable":
                _LOGGER.debug(
                    "Base station %s still refuses our event subscription",
                    base_id,
                    exc_info=True,
                )
                return False
            _LOGGER.warning(
                "Base station %s did not accept our event subscription; "
                "it will not report device state",
                base_id,
                exc_info=True,
            )
            self.basestation_connection[base_id] = "unavailable"
            self._push_to_entities()
            return False

        if self.basestation_connection.get(base_id) != "available":
            self.basestation_connection[base_id] = "available"
            self._push_to_entities()
        return True

    async def _handle_device_states(self, topic: str, payload: dict[str, Any]) -> None:
        """Per-device state broadcast — currently we only care about activeMode.

        Topic: d/{xCloudId}/out/devices/{deviceId}/states/is. The states
        block carries the friendly activeMode (armAway/armHome/standby); we
        mirror it onto the broadcasting device's location so that location's
        select stays in sync if a different client changes it.
        """
        states = payload.get("states")
        if not isinstance(states, dict):
            return
        try:
            active_mode = states["activeMode"]  # pyright: ignore[reportUnknownVariableType]
        except (KeyError, TypeError):
            return
        # Custom modes arrive here as a mode key; activeMode is the authority (#39).
        if isinstance(active_mode, str) and active_mode in _STANDARD_MODES:
            # Topic: d/{xCloudId}/out/devices/{deviceId}/states/is — resolve the
            # broadcasting device to its location so multi-location accounts
            # update the right one. Falls back to the sole location otherwise.
            parts = topic.split("/")
            device_id = parts[4] if len(parts) > 4 else None
            device = (
                next((d for d in self._devices if d.device_id == device_id), None)
                if device_id is not None
                else None
            )
            location = self.location_for_device(device) if device is not None else None
            self._apply_mode(
                location.location_id if location is not None else None, active_mode, {}
            )
            self._push_to_entities()

    async def _handle_geofences(self, topic: str, payload: dict[str, Any]) -> None:
        """Geofence config push from the Arlo app — informational only."""
        _LOGGER.debug("Geofence update on %s", topic)

    async def _handle_exception_sensors(self, topic: str, payload: dict[str, Any]) -> None:
        """Open sensors per mode — redundant with `sensors/<id>`, logged only."""
        _LOGGER.debug("Exception sensors update: %s", loggable(payload, 500))

    async def _handle_basestation(self, topic: str, payload: dict[str, Any]) -> None:
        """Handle base station heartbeat / state.

        Topic shape: d/{xCloudId}/out/basestation/is. The `from` field
        identifies the gateway. Empty payloads are ack frames; ones with
        `properties.connectionState` carry the link state we surface as a
        binary sensor.
        """
        gateway_id = payload.get("from")
        if not isinstance(gateway_id, str):
            return
        properties: Any = payload.get("properties") or {}
        try:
            state = BasestationState.model_validate(properties)
        except Exception:
            _LOGGER.warning(
                "Failed to parse basestation state: %s",
                loggable(payload, 300),
            )
            return
        if state.connection_state is None:
            # ack-only frame; nothing to report
            return
        prev = self.basestation_connection.get(gateway_id)
        self.basestation_connection[gateway_id] = state.connection_state
        if prev != state.connection_state:
            _LOGGER.info(
                "Base station %s connectionState: %s",
                gateway_id,
                state.connection_state,
            )
        self._push_to_entities()

    async def _ensure_mqtt(self) -> bool:
        """Bring the MQTT stream up if it is down. True when it is up.

        The single place a stream gets built, shared by startup's successor
        (the health tick) and the post-disconnect backoff, and serialised by
        a lock so the two can never both build one. Idempotent by design: a
        caller that finds the stream already alive gets True and no side
        effects.

        A broker that refuses the token (CONNACK 4/5) is Arlo saying what a
        2015 says on REST, so the token is replaced once, as for any other
        call, and the connect tried again. Every backoff attempt used to
        present the dead token again (review I3).
        """
        async with self._mqtt_lock:
            if self._mqtt is not None:
                if self._mqtt.is_alive:
                    return True
                # Present but no longer reading: a stream whose listen loop
                # ended without reporting it. Discard it and build anew
                # rather than call it connected (review P2).
                _LOGGER.warning("MQTT stream found dead; reconnecting")
                stale, self._mqtt = self._mqtt, None
                await stale.disconnect()
            if not self.client.mqtt_url:
                return False
            x_cloud_ids = list(dict.fromkeys(d.x_cloud_id for d in self._devices))
            if not (
                self.client.user_id and self.client.token and self._http_session and x_cloud_ids
            ):
                return False

            token = self.client.token
            try:
                return await self._connect_mqtt(x_cloud_ids)
            except MQTTAuthError as err:
                _LOGGER.warning("%s", err)
            try:
                await self._recover_session("mqtt_connect", token)
            except ConfigEntryAuthFailed:
                return False
            except Exception:
                # Not reached, or an answer we do not model: no verdict, and
                # the health tick must go on to its other steps (#32). The
                # next attempt tries again.
                _LOGGER.warning("MQTT re-login failed; will retry", exc_info=True)
                return False
            try:
                return await self._connect_mqtt(x_cloud_ids)
            except MQTTAuthError as err:
                _LOGGER.error("%s, with a token from a fresh login", err)
                return False

    async def _connect_mqtt(self, x_cloud_ids: list[str]) -> bool:
        """Build one stream and connect it. Caller holds _mqtt_lock.

        A failed connect clears the handle again — a half-built stream left
        in place would make every later caller believe MQTT was connected
        while no packet ever arrived. MQTTAuthError propagates, for
        _ensure_mqtt to replace the token.
        """
        user_id, token, session = self.client.user_id, self.client.token, self._http_session
        mqtt_url = self.client.mqtt_url
        if not (user_id and token and session and mqtt_url):
            return False
        _LOGGER.info("Connecting MQTT")
        self._mqtt = MQTTEventStream(
            mqtt_url=mqtt_url,
            user_id=user_id,
            token=token,
            x_cloud_ids=x_cloud_ids,
            extra_topics=self._mqtt_extra_topics(),
            http_session=session,
        )
        self._register_mqtt_handlers()
        try:
            await self._mqtt.connect()
        except MQTTAuthError:
            self._mqtt = None
            raise
        except Exception:
            _LOGGER.exception("MQTT connect failed")
            self._mqtt = None
            return False
        self._log_subscribe_outcome()
        try:
            await self._sync_sse()
        except Exception:
            # The supplement is best-effort; MQTT is up and stays up.
            _LOGGER.warning("Could not set up the SSE supplement", exc_info=True)
        self._set_event_stream_up()
        if self._mqtt_connected_before:
            # Run apart from the lock and from whoever reconnected: it is a
            # handful of REST calls, and the tick must not wait on them.
            self.entry.async_create_background_task(
                self.hass,
                self._resync_after_reconnect(),
                name=f"{DOMAIN}_resync_after_reconnect",
            )
        self._mqtt_connected_before = True
        return True

    async def _resync_after_reconnect(self) -> None:
        """Re-read what the stream could not deliver while it was down.

        A mode changed in the Arlo app during the gap left the select, and
        request_snapshot's standby guard, wrong until the next mode event; a
        lost `motionDetected: false` left Motion on. The design spec's "On
        reconnect: re-subscribe, re-fetch device state via REST" (review I6).
        The siren has no REST read; its next frame corrects it.
        """
        for location in list(self.locations.values()):
            try:
                state = await self.call_with_session_retry(
                    "get_active_mode",
                    functools.partial(self.client.get_active_mode, location.location_id),
                )
            except ConfigEntryAuthFailed:
                return
            except Exception:
                _LOGGER.warning(
                    "Could not re-read the mode of location %s after reconnecting",
                    location.location_id,
                    exc_info=True,
                )
                continue
            location.mode_revision = state.revision or location.mode_revision
            if state.properties is not None:
                location.set_mode(state.properties.mode, state.properties.custom)
        await self._bring_up_base_stations()
        await self._refresh_device_properties()
        self._push_to_entities()

    async def _reconnect_mqtt_with_backoff(self) -> None:
        """Rebuild the dropped stream on an escalating backoff.

        Gives up after the last delay and leaves it to the health tick: at
        that point the outage is not a blip, and a loop that never ends would
        keep hitting an endpoint that is already refusing us — the exact way
        an account gets flagged (#32).
        """
        for delay in MQTT_RECONNECT_BACKOFF:
            await asyncio.sleep(delay)
            if self._mqtt is not None:
                return
            if await self._ensure_mqtt():
                _LOGGER.info("MQTT reconnected")
                return
        _LOGGER.warning(
            "MQTT still down after %d attempts; the %d-minute health check will keep trying",
            len(MQTT_RECONNECT_BACKOFF),
            int(HEALTH_CHECK_INTERVAL.total_seconds() // 60),
        )
        # No longer a blip: the entities' state is frozen, and for a camera
        # "nothing reported" reads as "all quiet". Say so (review I6).
        self.async_set_update_error(
            UpdateFailed(f"Arlo event stream down after {len(MQTT_RECONNECT_BACKOFF)} attempts")
        )

    async def _handle_mqtt_disconnect(self, stream: MQTTEventStream) -> None:
        """Handle MQTT disconnect — start reconnecting on a backoff.

        Waiting for the next health tick meant up to 30 minutes of silence
        for a socket that dropped a second ago, and forever when the tick
        itself was aborting early (#32).

        The reconnect runs as its own background task rather than inline:
        this callback is invoked from the tail of the dying listen loop, and
        connect() spawns a new one — building it from inside its predecessor
        is asking for the two to trip over each other. Background, not
        tracked, so a pending backoff cannot hold up an HA shutdown; the
        handle is kept so shutdown can cancel it.
        """
        if self._mqtt is not stream:
            # A stream we have already replaced, unwinding late. Clearing the
            # handle here would drop the live one on the floor.
            _LOGGER.debug("Ignoring disconnect from a superseded MQTT stream")
            return
        _LOGGER.warning("MQTT disconnected — reconnecting")
        self._mqtt = None
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = self.hass.async_create_background_task(
            self._reconnect_mqtt_with_backoff(),
            name=f"{DOMAIN}_mqtt_reconnect",
        )

    async def _archive_media(
        self,
        device_id: str,
        url: str,
        media_type: str,
        ext: str,
    ) -> Path | None:
        """Download media to configured storage; the archived file, or None.

        The URL is presigned, so neither it nor an exception that may quote it
        is logged: only the device and the media type.
        """
        media_path = self.media_path
        if media_path is None:
            return None

        from datetime import UTC, datetime

        now = datetime.now(UTC)
        date_dir = media_path / now.strftime("%Y-%m-%d")

        def _ensure_dir() -> None:
            date_dir.mkdir(parents=True, exist_ok=True)

        await self.hass.async_add_executor_job(_ensure_dir)

        timestamp = int(now.timestamp())
        filename = f"{timestamp}_{device_id}_{media_type}.{ext}"
        filepath = date_dir / filename

        try:
            if self._http_session is None:
                return None
            async with self._http_session.get(url) as resp:
                if resp.status != 200:
                    _LOGGER.warning(
                        "Failed to download %s for %s: HTTP %d",
                        media_type,
                        device_id,
                        resp.status,
                    )
                    return None
                content = await resp.read()

                def _write() -> None:
                    filepath.write_bytes(content)

                await self.hass.async_add_executor_job(_write)
                _LOGGER.debug("Archived %s to %s", media_type, filepath)
                return filepath
        except Exception as err:
            _LOGGER.warning(
                "Error archiving %s for %s: %s",
                media_type,
                device_id,
                type(err).__name__,
            )
            return None

    def _media_source_id(self, path: Path | None) -> str | None:
        """Media source id of an archived file, for players and notifications."""
        if path is None or not self.media_dir:
            return None
        root = Path(self.hass.config.media_dirs[self.media_dir])
        return f"media-source://media_source/{self.media_dir}/{path.relative_to(root)}"

    async def _async_update_data(self) -> dict[str, Any]:
        """Periodic health check: token refresh, MQTT reconnect, device sync.

        These steps are independent maintenance, not a pipeline, and are
        written to stay that way: one failing must not cancel the ones after
        it. Getting that wrong is issue #32 — the refresh ran first, an HTML
        403 from the WAF in front of ocapi escaped as an aiohttp
        ContentTypeError, and the reconnect below never ran again. A dead
        socket plus a failing refresh left the integration permanently deaf,
        one aborted tick every 30 minutes, until HA was restarted.
        """
        # Token refresh
        if self.client.token_needs_refresh():
            _LOGGER.info("Refreshing auth token")
            try:
                await self._login_shared()
            except MfaRequired as err:
                raise ConfigEntryAuthFailed(
                    "Trust cookie expired — re-authenticate to continue"
                ) from err
            except AuthenticationError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except RateLimitedError:
                # Not a verdict on the credentials either, and a reauth would
                # stop this tick for good (HA schedules no refresh after
                # ConfigEntryAuthFailed). The token is still good for a while;
                # the next try is a whole health interval away.
                _LOGGER.warning(
                    "Arlo is rate-limiting logins; keeping the current token "
                    "and retrying at the next health check"
                )
            except Exception:
                # Arlo never answered: a WAF block page, a timeout, a 5xx, a
                # body in a shape we do not model. None of that is a verdict
                # on the credentials, so it must not tear the entry down —
                # and it must not stop the reconnect below, which is the step
                # that decides whether a passing squall becomes an outage.
                # The token we hold is still good for a while; retry next tick.
                _LOGGER.warning(
                    "Token refresh failed; keeping the current token and "
                    "continuing the health check",
                    exc_info=True,
                )

        # MQTT reconnect. Runs before the housekeeping below, not after: the
        # event stream is the integration's only source of live state, so
        # nothing else in this tick gets to stand in front of it.
        await self._ensure_mqtt()

        # Prune old archived media on every health tick (cheap when empty).
        await self._prune_old_media()

        # Base-station event subscriptions expire, so renew them — a lapsed
        # one silently stops all device reporting (issue #27). Skipped when
        # startup has just done it. No-op on base-less accounts.
        await self._maybe_renew_base_stations()

        # Battery and signal for base-stationed cameras live in the REST
        # device list, which only tells us anything if we read it again.
        await self._refresh_device_properties()

        # Last, so every step above has run: with the event stream still
        # down after this tick's reconnect, the entities are not live, and
        # HA marks them unavailable until a connect succeeds (review I6).
        if self._mqtt_expected and self._mqtt is None:
            raise UpdateFailed("Arlo event stream is down")
        return {}

    async def async_shutdown(self) -> None:
        """Clean shutdown.

        Every step runs whatever happened to the one before: a failing MQTT
        disconnect used to skip stopping SSE and closing the HTTP session,
        and fail the unload with it (review P3). The first error still
        propagates once all of them have run.
        """
        async with contextlib.AsyncExitStack() as stack:
            # Callbacks run last-in, first-out.
            stack.push_async_callback(self._close_http_session)
            stack.push_async_callback(self._stop_sse)
            stack.push_async_callback(self._stop_mqtt)
            stack.push_async_callback(self._cancel_background_work)

    async def _cancel_background_work(self) -> None:
        for task in (self._reconnect_task, self._login_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._reconnect_task = None
        self._login_task = None

    async def _stop_mqtt(self) -> None:
        stream, self._mqtt = self._mqtt, None
        if stream is not None:
            await stream.disconnect()

    async def _stop_sse(self) -> None:
        sse, self._sse = self._sse, None
        if sse is not None:
            await sse.stop()

    async def _close_http_session(self) -> None:
        session, self._http_session = self._http_session, None
        if session is not None:
            await session.close()
