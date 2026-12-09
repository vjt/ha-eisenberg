"""Pydantic models for all Arlo API and MQTT payloads.

These are the parsing boundary. JSON from the Arlo API/MQTT gets
validated here. If parsing fails, it blows up here with a
ValidationError. Inside the codebase, types guarantee correctness.

Field aliases map camelCase JSON keys to snake_case Python attributes.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class ArloMode(StrEnum):
    """Arlo security modes."""

    ARM_AWAY = "armAway"
    ARM_HOME = "armHome"
    STANDBY = "standby"


# activeMode.mode while a location runs custom modes; which one each gateway
# runs is in activeMode.custom (gateway id → custom mode key) — see #39.
CUSTOM_MODE = "custom"

# Name Arlo gives a migrated pre-v3 mode; like an empty name, it means "use
# the key" (mirrors pyaarlo's location._parse_custom_modes).
_UNNAMED_CUSTOM_MODE = "__DEFAULT_DISARMED__"


class CustomModeEntry(BaseModel):
    """One custom mode under customModes.properties.<gatewayId>.<key>."""

    model_config = {"extra": "ignore"}

    name: str = ""


def custom_mode_labels(raw: dict[str, Any]) -> dict[str, dict[str, str]]:
    """customModes.properties → gateway id → mode key → name, named modes only.

    Arlo migrates the pre-v3 modes in as `armed`/`disarmed` with no name. The
    Arlo app offers the standard modes plus the ones the user named; the
    nameless pair would only sit beside Arm Away and Standby as duplicates.
    """
    labels: dict[str, dict[str, str]] = {}
    for gateway_id, modes in raw.items():
        entries = {k: CustomModeEntry.model_validate(v) for k, v in dict(modes).items()}
        labels[gateway_id] = {
            key: entry.name
            for key, entry in entries.items()
            if entry.name not in ("", _UNNAMED_CUSTOM_MODE)
        }
    return labels


class FactorType(StrEnum):
    """MFA second-factor types Arlo exposes via PingOne SDK."""

    PUSH = "PUSH"
    EMAIL = "EMAIL"
    SMS = "SMS"
    # A trusted browser getFactors lists alongside the real factors (#40).
    # Nothing can be sent to it, so it is never offered as a challenge.
    BROWSER = "BROWSER"


class MfaState(StrEnum):
    """Service-side MFA availability, from /api/auth's `MFA_State`.

    Only DISABLED is listed because it is the only value ever observed:
    Arlo turned MFA off service-wide on 2026-10-06 and started sending it
    (issue #37). Whatever it says when MFA is live is unknown, so
    AuthData types the field as a plain string and compares against this
    — never parses into this enum. A state we have not seen must fall
    through to the factor flow, not crash the login that is our only way
    back in.
    """

    DISABLED = "DISABLED"


class AuthData(BaseModel):
    """The `data` block of POST /api/auth.

    `auth_completed` decides whether the token is usable as issued, so it
    is required: defaulting it would silently turn a malformed response
    into "not authenticated" and send us down the MFA path for no reason.
    """

    model_config = {"populate_by_name": True, "extra": "ignore"}

    token: str
    user_id: str = Field(alias="userId")
    auth_completed: bool = Field(alias="authCompleted")
    # Absent until 2026-10-06; absent again if Arlo drops it.
    mfa_state: str | None = Field(None, alias="MFA_State")

    @property
    def mfa_disabled_by_service(self) -> bool:
        """True when Arlo says the account has no second factor to satisfy.

        getFactorId and getFactors both answer 9306 "Mfa disabled by
        service" in this state, so there is nothing to discover and no
        browser-trust factor to mint — but the token above already works.
        """
        return self.mfa_state == MfaState.DISABLED


class SecondFactor(BaseModel):
    """One MFA factor as returned by /api/getFactors or /api/startAuth.

    factor_role is "PRIMARY" for the user's preferred factor and
    "SECONDARY" for fallbacks. display_name is what the picker UI
    renders to the user (a device nickname for PUSH, a masked address
    like "ma****@example.com" for EMAIL).
    """

    model_config = {"populate_by_name": True, "extra": "ignore"}

    factor_id: str = Field(alias="factorId")
    factor_type: FactorType = Field(alias="factorType")
    display_name: str = Field(alias="displayName")
    factor_nickname: str | None = Field(None, alias="factorNickname")
    factor_role: str = Field(alias="factorRole")


class DeviceState(BaseModel):
    """Camera device state update from MQTT.

    These arrive as partial updates — only changed fields are present.
    All fields are optional because any subset can appear.
    """

    model_config = {"populate_by_name": True}

    motion_detected: bool | None = Field(None, alias="motionDetected")
    activity_state: str | None = Field(None, alias="activityState")
    date_started: int | None = Field(None, alias="dateStarted")
    signal_strength: int | None = Field(None, alias="signalStrength")
    battery_level: int | None = Field(None, alias="batteryLevel")
    charging_state: str | None = Field(None, alias="chargingState")
    connection_state: str | None = Field(None, alias="connectionState")
    # Arlo's privacy mode: True means the camera is switched off (#39).
    privacy_active: bool | None = Field(None, alias="privacyActive")
    # An all-in-one sensor's (MS1001) door/window contact: True means open,
    # as in pyaarlo's ArloSensor.is_open.
    contact_state: bool | None = Field(None, alias="contactState")


class DoorbellPress(BaseModel):
    """The button half of a doorbell's state frame.

    A video doorbell reports a press as `{"buttonPressed": true}` in the same
    `doorbells/<id>/is` / `cameras/<id>/is` block that carries motion and
    activity. Arlo never sends a matching release, so the press is an event,
    not a state: it is counted by the integration and must never be merged
    into DeviceState, where it would stay `true` forever. pyaarlo reads the
    same key (doorbell.py, BUTTON_PRESSED_KEY) and resets it on a timer.
    """

    model_config = {"populate_by_name": True}

    button_pressed: bool | None = Field(None, alias="buttonPressed")


class MediaMeta(BaseModel):
    """Video metadata from a motion recording."""

    model_config = {"populate_by_name": True}

    codec_tag_string: str | None = Field(None, alias="codec_tag_string")
    height: str | None = None
    width: str | None = None
    bit_rate: str | None = Field(None, alias="bit_rate")


class MotionEvent(BaseModel):
    """Motion detection event with AI classification and media URLs.

    From u/{userId}/in/feed/live with type="motion".
    """

    model_config = {"populate_by_name": True}

    type: str
    device_id: str = Field(alias="deviceId")
    obj_category: str | None = Field(None, alias="objCategory")
    obj_categories: list[str] | None = Field(None, alias="objCategories")
    obj_region: str | None = Field(None, alias="objRegion")
    duration: str | None = None
    content_url: str | None = Field(None, alias="contentUrl")
    thumbnail_url: str | None = Field(None, alias="thumbnailUrl")
    content_type: str | None = Field(None, alias="contentType")
    media_meta: MediaMeta | None = Field(None, alias="mediaMeta")
    # A standard mode, or one gateway's custom mode key, as on the modeChange
    # event from the same feed (#39). Typed as the three standard modes, a
    # custom mode made every motion event fail to parse and get dropped.
    active_mode: str | None = Field(None, alias="activeMode")
    utc_created_date: int = Field(alias="utcCreatedDate")
    date: str | None = None
    time_zone: str | None = Field(None, alias="timeZone")
    resource: str | None = None
    owner_id: str | None = Field(None, alias="ownerId")
    user_id: str | None = Field(None, alias="userId")
    feed_object_count: int | None = Field(None, alias="feedObjectCount")
    media_object_count: int | None = Field(None, alias="mediaObjectCount")
    location_id: str | None = Field(None, alias="locationId")
    feed_id: str | None = Field(None, alias="feedId")
    unique_id: str | None = Field(None, alias="uniqueId")
    model_id: str | None = Field(None, alias="modelId")
    state: str | None = None
    action: str | None = None
    donated: bool | None = None


class ModeChangeEvent(BaseModel):
    """Mode change feed event.

    From u/{userId}/in/feed/live with type="modeChange".
    """

    model_config = {"populate_by_name": True}

    type: str
    # A standard mode, or one gateway's custom mode key (#39).
    active_mode: str = Field(alias="activeMode")
    device_id: str = Field(alias="deviceId")
    utc_created_date: int = Field(alias="utcCreatedDate")
    date: str | None = None
    time_zone: str | None = Field(None, alias="timeZone")
    resource: str | None = None
    owner_id: str | None = Field(None, alias="ownerId")
    user_id: str | None = Field(None, alias="userId")
    feed_object_count: int | None = Field(None, alias="feedObjectCount")
    media_object_count: int | None = Field(None, alias="mediaObjectCount")
    location_id: str | None = Field(None, alias="locationId")
    feed_id: str | None = Field(None, alias="feedId")
    unique_id: str | None = Field(None, alias="uniqueId")
    state: str | None = None
    action: str | None = None
    donated: bool | None = None


class LocationInfo(BaseModel):
    """One entry from GET /hmsdevicemanagement/users/{userId}/locations."""

    model_config = {"populate_by_name": True, "extra": "ignore"}

    location_id: str = Field(alias="locationId")
    location_name: str | None = Field(None, alias="locationName")
    # Gateway (base station) deviceIds belonging to this location. A device
    # maps to a location when its gateway — its parentId, or its own deviceId
    # when base-less — is in this list. Mirrors pyaarlo's location.py:44.
    gateway_device_ids: list[str] = Field(default_factory=list, alias="gatewayDeviceIds")


class LocationState(BaseModel):
    """Per-location runtime record: identity + gateway membership + the
    location's current security mode and revision.

    Modes are scoped per-location in the v3 automation API, so the coordinator
    keeps one of these per location rather than a single global mode.
    """

    location_id: str
    location_name: str | None = None
    gateway_device_ids: list[str] = Field(default_factory=list)
    active_mode: str | None = None
    # Gateway id → custom mode key, meaningful while active_mode is "custom".
    active_custom: dict[str, str] = Field(default_factory=dict)
    # Gateway id → custom mode key → label, from customModes (#39).
    custom_modes: dict[str, dict[str, str]] = Field(default_factory=dict)
    mode_revision: int = 1

    def set_mode(self, mode: str, custom: dict[str, str]) -> None:
        """Record the location's active mode as Arlo's activeMode states it."""
        self.active_mode = mode
        self.active_custom = custom if mode == CUSTOM_MODE else {}

    @property
    def mode_label(self) -> str | None:
        """The active mode as offered to users: standard key or custom label."""
        if self.active_mode != CUSTOM_MODE:
            return self.active_mode
        for gateway_id, key in self.active_custom.items():
            return self.custom_modes.get(gateway_id, {}).get(key, key)
        return None

    @property
    def mode_options(self) -> list[str]:
        """Standard modes, then each distinct named custom mode.

        A nameless migrated mode is listed only while it is the active one
        (shown by its key), so the select can always show what is running.
        """
        options = [m.value for m in ArloMode]
        for modes in self.custom_modes.values():
            for label in modes.values():
                if label not in options:
                    options.append(label)
        active = self.mode_label
        if active is not None and active not in options:
            options.append(active)
        return options

    def custom_target(self, label: str) -> dict[str, str]:
        """The activeMode `custom` map selecting `label` on every gateway that has it."""
        return {
            gateway_id: key
            for gateway_id, modes in self.custom_modes.items()
            for key, mode_label in modes.items()
            if mode_label == label
        }

    @classmethod
    def from_info(cls, info: LocationInfo) -> LocationState:
        return cls(
            location_id=info.location_id,
            location_name=info.location_name,
            gateway_device_ids=info.gateway_device_ids,
        )


class TopicResult(BaseModel):
    """One topic filter's SUBACK outcome. `granted` is the caller's verdict on
    `code` (the MQTT 0x80 failure sentinel lives in the protocol layer, not
    here)."""

    topic: str
    code: int
    granted: bool


class SubscribeOutcome(BaseModel):
    """Per-topic SUBACK results for one SUBSCRIBE, so the coordinator can log a
    grant/refuse/user-topic summary in a namespace the HA debug toggle reaches."""

    results: list[TopicResult]

    @property
    def granted_count(self) -> int:
        return sum(1 for r in self.results if r.granted)

    @property
    def refused_count(self) -> int:
        return sum(1 for r in self.results if not r.granted)

    @property
    def refused_topics(self) -> list[str]:
        return [r.topic for r in self.results if not r.granted]

    def result_for(self, topic: str) -> TopicResult | None:
        for r in self.results:
            if r.topic == topic:
                return r
        return None


class ActiveModeStateProperties(BaseModel):
    """Inner properties of the v3 activeMode REST response."""

    model_config = {"populate_by_name": True, "extra": "ignore"}

    mode: str
    custom: dict[str, str] = Field(default_factory=dict)


class ActiveModeState(BaseModel):
    """Response from GET/PUT /hmsweb/automation/v3/activeMode.

    Carries the current mode and the revision number we must echo back on
    the next PUT so concurrent updates don't clobber each other.
    """

    model_config = {"populate_by_name": True, "extra": "ignore"}

    properties: ActiveModeStateProperties | None = None
    revision: int = 0


class ActiveModeProperties(BaseModel):
    """Inner properties of an active mode update.

    `mode` is a standard ArloMode or "custom"; for "custom", `custom` names the
    mode key each gateway runs (#39).
    """

    mode: str
    custom: dict[str, str] = Field(default_factory=dict)


class ActiveMode(BaseModel):
    """Active mode state from MQTT automation topic."""

    properties: ActiveModeProperties
    revision: int


class SirenState(BaseModel):
    """Siren state from MQTT."""

    model_config = {"populate_by_name": True}

    siren_state: str = Field(alias="sirenState")
    siren_trigger: str | None = Field(None, alias="sirenTrigger")
    duration: int | None = None
    volume: int | None = None
    pattern: str | None = None
    siren_timestamp: int | None = Field(None, alias="sirenTimestamp")

    @property
    def is_on(self) -> bool:
        return self.siren_state == "on"


class SpotlightState(BaseModel):
    """Camera-integrated spotlight state.

    Appears under the `spotlight` key in camera property payloads
    (both the `cameras/{id}/is` partial updates and the full
    `cameras/{id}/privacyZones/is` device dump). intensity is on a
    0-100 scale.
    """

    model_config = {"populate_by_name": True}

    enabled: bool
    intensity: int | None = None


class SnapshotAvailable(BaseModel):
    """Snapshot URL notification from MQTT."""

    model_config = {"populate_by_name": True}

    presigned_url: str = Field(alias="presignedFullFrameSnapshotUrl")
    disable_privacy_zones: bool | None = Field(None, alias="disablePrivacyZones")


class LastImageSnapshotAvailable(BaseModel):
    """Snapshot URL notification from models that answer on
    `lastImageSnapshotAvailable` rather than `fullFrameSnapshotAvailable`.

    Same meaning as `SnapshotAvailable`, different property name. Some
    cameras/doorbells reply here even when the request went out as a
    fullFrameSnapshot (issue #26); pyaarlo keys off the same property.
    """

    model_config = {"populate_by_name": True}

    presigned_url: str = Field(alias="presignedLastImageUrl")


class MediaUpload(BaseModel):
    """Media upload notification from MQTT."""

    model_config = {"populate_by_name": True}

    resource: str
    device_id: str = Field(alias="deviceId")
    created_date: str | None = Field(None, alias="createdDate")
    owner_id: str | None = Field(None, alias="ownerId")
    media_object_count: int | None = Field(None, alias="mediaObjectCount")
    presigned_content_url: str | None = Field(None, alias="presignedContentUrl")
    presigned_thumbnail_url: str | None = Field(None, alias="presignedThumbnailUrl")
    presigned_last_image_url: str | None = Field(None, alias="presignedLastImageUrl")
    unique_id: str | None = Field(None, alias="uniqueId")
    recording_stopped: bool | None = Field(None, alias="recordingStopped")


class WifiInfo(BaseModel):
    """WiFi connection details."""

    model_config = {"populate_by_name": True}

    type: str | None = None
    connected: bool
    ssid: str | None = None
    wifi_rssi: int | None = Field(None, alias="wifiRssi")
    signal_strength: int | None = Field(None, alias="signalStrength")
    ip_addr: str | None = Field(None, alias="ipAddr")
    connection_state: str | None = Field(None, alias="connectionState")


class Connectivity(BaseModel):
    """Connectivity state from MQTT."""

    connectivity: list[WifiInfo]


class BasestationState(BaseModel):
    """Properties from MQTT topic d/{xCloudId}/out/basestation/is.

    The base periodically heartbeats with `connectionState: "available"`
    when reachable. Empty payloads (`properties: {}`) are also valid and
    indicate ack-only frames.
    """

    model_config = {"populate_by_name": True, "extra": "ignore"}

    connection_state: str | None = Field(None, alias="connectionState")


class StreamResponse(BaseModel):
    """Response from POST /hmsweb/users/devices/startStream."""

    model_config = {"populate_by_name": True}

    url: str
    sip_call_info: dict[str, Any] | None = Field(None, alias="sipCallInfo")
    ice_servers: dict[str, Any] | None = Field(None, alias="iceServers")


# Arlo deviceType values that denote base-station infrastructure — a hub that
# gateways cameras — NOT a camera in its own right. Mirrors pyaarlo
# (__init__.py): these never get a camera entity. Everything else (cameras,
# doorbells, all-in-one arloq units) is camera-capable. Matched lowercased.
_BASE_STATION_DEVICE_TYPES: frozenset[str] = frozenset({"basestation", "arlobridge", "hub"})

# Arlo base-station model prefix (VMB3010, VMB4000, VMB4540, VMB5000, …). Some
# accounts list a VMB4000 only as its siren — `deviceType: "siren"`, modelId
# "VMB4000-siren" — so the model is the one thing that still names it a base
# (issue #42). Matched uppercased.
_BASE_STATION_MODEL_PREFIX = "VMB"

# Arlo deviceType of a video doorbell. Matched lowercased.
_DOORBELL_DEVICE_TYPE = "doorbell"

# Arlo deviceType of an all-in-one sensor (MS1001). Matched lowercased.
_SENSOR_DEVICE_TYPE = "sensors"

# Arlo deviceType of a chime (Chime 2, AC2001A). Matched lowercased.
_CHIME_DEVICE_TYPE = "chime"


class DeviceInfo(BaseModel):
    """Device info from the devices list API."""

    model_config = {"populate_by_name": True}

    device_id: str = Field(alias="deviceId")
    device_name: str = Field(alias="deviceName")
    model_id: str = Field(alias="modelId")
    x_cloud_id: str = Field(alias="xCloudId")
    user_id: str | None = Field(None, alias="userId")
    # Arlo device class: "camera", "doorbell", "basestation", "arlobridge",
    # "arloq"/"arloqs", "hub", … Used to keep base stations out of the camera
    # platform (issue #24). Absent on some accounts — then treated as a camera.
    device_type: str | None = Field(None, alias="deviceType")
    # The controlling base station's deviceId. Base-station heartbeats
    # (d/{xCloudId}/out/basestation/is) carry the gateway id in `from`,
    # which equals this parentId — so connectivity is resolved by parent,
    # not the camera's own id. Absent for base-less cameras (the camera is
    # its own gateway), in which case callers fall back to device_id.
    parent_id: str | None = Field(None, alias="parentId")
    # Exact MQTT topic filters this device declares it will publish on.
    # Authoritative across device types (cameras, doorbells, base-less
    # cameras) and ACL-safe — the broker grants these even when a broad
    # `d/{xCloudId}/out/#` wildcard would be refused. Empty when absent.
    allowed_mqtt_topics: list[str] = Field(default_factory=list, alias="allowedMqttTopics")
    properties: dict[str, Any] | None = None
    connectivity: dict[str, Any] | None = None

    @property
    def is_base_station(self) -> bool:
        """True when this device is base-station infrastructure, not a camera.

        A base gateways cameras but has no camera stream/snapshot of its own,
        so enumerating it as a camera yields a bogus entity whose startStream
        always fails (issue #24). Absent deviceType → treated as a camera: never
        drop a real camera just because Arlo omitted the field. A VMB model is
        a base whatever its deviceType (issue #42).
        """
        return (self.device_type or "").lower() in _BASE_STATION_DEVICE_TYPES or (
            self.model_id.upper().startswith(_BASE_STATION_MODEL_PREFIX)
        )

    @property
    def is_doorbell(self) -> bool:
        """True when Arlo classifies this device as a video doorbell."""
        return (self.device_type or "").lower() == _DOORBELL_DEVICE_TYPE

    @property
    def is_sensor(self) -> bool:
        """True for an all-in-one sensor (MS1001): no camera, publishes its
        contact and battery state as resource `sensors/<id>`."""
        return (self.device_type or "").lower() == _SENSOR_DEVICE_TYPE

    @property
    def is_chime(self) -> bool:
        """True for a chime (AC2001A): an indoor speaker that rings for a
        doorbell and can sound a siren. No camera, no motion sensor, no
        spotlight, mains-powered; it publishes as resource `chimes/<id>`."""
        return (self.device_type or "").lower() == _CHIME_DEVICE_TYPE

    @property
    def camera_resource_filter(self) -> str:
        """MQTT filter for this device's `cameras/<id>` resource.

        A Gen2 doorbell (AVD3001A) publishes its instant `motionDetected`
        under `cameras/<id>` while declaring only `doorbells/<id>/#` in
        allowedMqttTopics, so on accounts where the broker refuses the
        `d/{xCloudId}/out/#` wildcard nothing else covers it (issue #38).
        """
        return f"d/{self.x_cloud_id}/out/cameras/{self.device_id}/#"
