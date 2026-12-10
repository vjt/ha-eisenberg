"""Arlo API client.

Typed async client for the Arlo REST API. Handles authentication
(both first-time push and trusted browser flows), session management,
and REST commands. Takes an aiohttp ClientSession via constructor
injection, or creates its own.

Cookie persistence for the browser trust cookie is handled externally
(by the HA integration config entry).
"""

from __future__ import annotations

import base64
import json
import logging
import time
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from types import TracebackType

from aiohttp import ClientResponse, ClientSession, ContentTypeError, CookieJar

from .exceptions import (
    APIError,
    AuthenticationError,
    AuthServiceError,
    MfaRequired,
    RateLimitedError,
    SessionExpiredError,
    TransientAPIError,
)
from .models import (
    ActiveModeState,
    AuthData,
    DeviceInfo,
    FactorType,
    LocationInfo,
    SecondFactor,
    StreamResponse,
    custom_mode_labels,
)
from .redact import loggable

_LOGGER = logging.getLogger(__name__)

OCAPI_BASE = "https://ocapi-app.arlo.com"
MYAPI_BASE = "https://myapi.arlo.com"
# Server-sent event stream: the same account events MQTT carries, no ACL.
EVENT_STREAM_URL = f"{MYAPI_BASE}/hmsweb/client/subscribe"

# Arlo error codes that mean "your token is bad — log in again". Other codes
# are operational (rate-limit, mode-conflict, etc.) and not auth-related.
_INVALID_TOKEN_CODES: frozenset[str] = frozenset({"2015"})

# The /api/auth meta code for rejected credentials. pyaarlo treats it as the
# only final answer and retries every other one; any other non-200 code says
# nothing about the password (AuthServiceError).
_CREDENTIALS_REJECTED = 401


# How much of a non-JSON body to quote back. Enough to recognise a WAF block
# page or a proxy error, short enough not to dump a whole HTML document into
# the log.
_BODY_SNIPPET = 200


async def _read_arlo_json(resp: ClientResponse) -> Any:
    """Decode an Arlo response body, or say plainly that it was not Arlo.

    Both Arlo hosts sit behind a WAF that intermittently answers with an
    HTML block page instead of JSON — natebrockert saw 403 text/html on
    ocapi's /api/auth while the same credentials worked before and after
    (#32). A bare `resp.json()` turns that into aiohttp.ContentTypeError,
    which leaks the transport out of this layer and, worse, matches none of
    the exceptions callers classify on, so it lands as an unhandled crash in
    whatever loop made the call.

    Parse at the boundary: anything that is not a decodable Arlo body
    becomes TransientAPIError, naming the endpoint, the status, the
    content type and a slice of what actually came back.
    """
    try:
        return await resp.json()
    except (ContentTypeError, ValueError) as err:
        # The body is already buffered by the failed read, so this is free.
        snippet = " ".join((await resp.text())[:_BODY_SNIPPET].split())
        raise TransientAPIError(
            f"{resp.method} {resp.url.path} returned {resp.status} "
            f"{resp.content_type}, not JSON: {snippet!r}"
        ) from err


def _arlo_meta(body: Any, resp: ClientResponse) -> dict[str, Any]:
    """Return the ocapi ``meta`` block, or say plainly that there was not one.

    Every ocapi response is supposed to carry ``meta.code``, and the
    rate-limit check is the first thing that reads it — so a body without
    ``meta`` blew up as ``KeyError: 'meta'`` from inside the very guard meant
    to detect a rate limit, and reached the user as "Failed to set up" or, in
    the reauth dialog, "Unknown error occurred" (#35). 0.4.2 typed the case
    where the body is not JSON at all; this is the same boundary one layer in.
    Valid JSON of a shape we do not model is still Arlo's edge failing to
    answer, not a verdict on the credentials — hence TransientAPIError, which
    callers already know not to treat as an auth failure.
    """
    if isinstance(body, dict):
        meta: Any = cast("dict[str, Any]", body).get("meta")
        if isinstance(meta, dict):
            return cast("dict[str, Any]", meta)
    snippet = " ".join(json.dumps(body)[:_BODY_SNIPPET].split())
    raise TransientAPIError(
        f"{resp.method} {resp.url.path} returned {resp.status} with no usable "
        f"'meta' block: {snippet}"
    )


def _raise_for_arlo_error(body: dict[str, Any], op: str) -> None:
    """Raise the right exception for a non-success Arlo REST response.

    Distinguishes Arlo's "Invalid Token" error (code 2015) from generic
    operational failures so callers can relogin-and-retry instead of
    bubbling a generic APIError up to the UI as a stack trace.
    """
    raw: Any = body.get("data")
    data: dict[str, Any] = cast("dict[str, Any]", raw) if isinstance(raw, dict) else {}
    err_code = str(data.get("error", "unknown"))
    message = str(data.get("message") or data.get("reason") or "")
    if err_code in _INVALID_TOKEN_CODES:
        raise SessionExpiredError(f"Arlo rejected token during {op}: {message or 'Invalid Token'}")
    raise APIError(code=err_code, message=f"{op} failed: {body}")


def _dedupe_devices(devices: list[DeviceInfo]) -> list[DeviceInfo]:
    """Collapse device records that share a deviceId (issue #21).

    A base station with a built-in siren is returned as TWO records with the
    same deviceId — the siren twin carries a modelId suffixed "-siren". Both
    would emit entities keyed `{deviceId}_*`, colliding on unique_id so HA drops
    the twin ("does not generate unique IDs"). Keep one record per deviceId,
    preferring the real device over the "-siren" twin; every per-device command
    (incl. the siren switch) targets the deviceId, which is identical either
    way. Order is otherwise preserved.
    """
    kept: dict[str, DeviceInfo] = {}
    for device in devices:
        existing = kept.get(device.device_id)
        # First record for this id, or a real device replacing a "-siren" twin.
        if existing is None or (
            existing.model_id.endswith("-siren") and not device.model_id.endswith("-siren")
        ):
            kept[device.device_id] = device
    return list(kept.values())


# Mobile UA to get RTSP URLs from startStream (not DASH)
_MOBILE_UA = "Arlo/4.0 (iPhone; iOS 18.0)"
# pyaarlo's default ("arlo") user agent, the one its SSE backend is heard with.
_SSE_UA = "(iPhone15,2 18_1_1) iOS Arlo 5.4.3"
_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/146.0.0.0 Safari/537.36"
)


class EisenbergClient:
    """Async client for the Arlo camera API."""

    def __init__(
        self,
        email: str,
        password: str,
        device_id: str,
        cookie_jar: CookieJar | None = None,
        http_session: ClientSession | None = None,
    ) -> None:
        self._email = email
        self._password = password
        self._device_id = device_id
        self._cookie_jar = cookie_jar  # lazily created in __aenter__ if None
        self._external_session = http_session is not None
        self._session = http_session
        self._owns_session = False

        self.token: str | None = None
        self.user_id: str | None = None
        self.mqtt_url: str | None = None
        self._x_cloud_id: str | None = None
        self._device_cloud_ids: dict[str, str] = {}
        # device_id -> controlling base-station id (its parentId), or its own
        # id when base-less. Per-device commands (snapshot, spotlight, siren)
        # must be routed to the base station, not the camera — see
        # _device_target. Populated by get_devices().
        self._device_parent_ids: dict[str, str] = {}
        self._token_issued_at: float = 0

    def set_http_session(self, session: ClientSession) -> None:
        """Inject an external HTTP session (coordinator uses this)."""
        self._session = session
        self._owns_session = False

    async def __aenter__(self) -> EisenbergClient:
        if self._session is None:
            if self._cookie_jar is None:
                self._cookie_jar = CookieJar(unsafe=True)
            self._session = ClientSession(cookie_jar=self._cookie_jar)
            self._owns_session = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    @property
    def session(self) -> ClientSession:
        if self._session is None:
            raise RuntimeError("Client not initialized. Use async with.")
        return self._session

    @property
    def x_cloud_id(self) -> str:
        if self._x_cloud_id is None:
            raise RuntimeError("x_cloud_id not set. Call get_devices() first.")
        return self._x_cloud_id

    def _ocapi_headers(self, token: str | None = None) -> dict[str, str]:
        """Headers for ocapi-app.arlo.com requests."""
        headers = {
            "Content-Type": "application/json; charset=UTF-8",
            "Accept": "application/json, text/plain, */*",
            "Source": "arloCamWeb",
            "Auth-Version": "2",
            "X-User-Device-Id": self._device_id,
            "X-User-Device-Type": "BROWSER",
            "X-User-Device-Automation-Name": base64.b64encode(b"BROWSER").decode(),
            "X-Service-Version": "v3",
            "Origin": "https://my.arlo.com",
            "Referer": "https://my.arlo.com/",
            "User-Agent": _BROWSER_UA,
        }
        if token:
            headers["Authorization"] = base64.b64encode(token.encode()).decode()
        return headers

    def _device_cloud_id(self, device_id: str) -> str:
        """The base-station xCloudId to send for device_id's REST calls.

        Accounts with cameras spread across multiple Arlo base stations
        have a distinct xCloudId per base. Sending the account-level
        default (the first device's xCloudId) for a device that lives on
        another base gets the request rejected with "no such device" even
        though the device id is correct. Populated by get_devices(); an
        unknown device_id means we're commanding a device we never
        discovered, which is a bug — crash rather than silently fall back
        to the wrong base's id and reintroduce the very failure.
        """
        if device_id not in self._device_cloud_ids:
            raise RuntimeError(f"Unknown device_id {device_id!r}; call get_devices() first")
        return self._device_cloud_ids[device_id]

    def _device_target(self, device_id: str) -> str:
        """The id a per-device command must be addressed to (`to` field + URL).

        Arlo routes device commands through the controlling base station, not
        the camera. A request addressed to the camera id is rejected by the
        base with "Invalid camera activity state change" (4006) on accounts
        where the camera lives under a real base station (parentId != deviceId).
        Base-less cameras are their own gateway, so this returns the device id.
        Mirrors pyaarlo, whose notify()/idle-snapshot always target parent_id.
        Unknown id is a bug — crash rather than guess the wrong base.
        """
        if device_id not in self._device_parent_ids:
            raise RuntimeError(f"Unknown device_id {device_id!r}; call get_devices() first")
        return self._device_parent_ids[device_id]

    def _myapi_headers(self, token: str) -> dict[str, str]:
        """Headers for myapi.arlo.com — raw token, not base64.

        Carries the account-level xCloudId, correct for account- and
        location-scoped calls. Per-device calls must override it with that
        device's own base-station id — see _device_headers.
        """
        return {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "Authorization": token,
            "Auth-Version": "2",
            "xCloudId": self._x_cloud_id or "",
            "Origin": "https://my.arlo.com",
            "Referer": "https://my.arlo.com/",
            "User-Agent": _BROWSER_UA,
        }

    def event_stream_headers(self) -> dict[str, str]:
        """Headers for EVENT_STREAM_URL, built from the current token.

        Called on every SSE (re)connect so a refreshed token is used. Same
        shape pyaarlo sends for its SSE backend.
        """
        if self.token is None:
            raise RuntimeError("Not logged in; no token for the event stream")
        return {
            "Authorization": self.token,
            "Auth-Version": "2",
            "SchemaVersion": "1",
            "Origin": "https://my.arlo.com",
            "Referer": "https://my.arlo.com/",
            "User-Agent": _SSE_UA,
        }

    def _device_headers(self, token: str, device_id: str) -> dict[str, str]:
        """myapi headers carrying device_id's own base-station xCloudId."""
        headers = self._myapi_headers(token)
        headers["xCloudId"] = self._device_cloud_id(device_id)
        return headers

    def _device_headers_mobile(self, token: str, device_id: str) -> dict[str, str]:
        """Device headers with mobile UA (for the RTSP startStream call)."""
        headers = self._device_headers(token, device_id)
        headers["User-Agent"] = _MOBILE_UA
        headers["x-user-device-type"] = "PHONE"
        return headers

    async def login(self) -> None:
        """Silent login. Sets self.token, self.user_id, self.mqtt_url.

        NEVER fires a push or otherwise contacts the user. If the browser
        trust cookie is missing/expired, calls /api/getFactors to discover
        the account's available MFA factors and raises MfaRequired with
        them. The caller (config flow) lets the user pick a factor, then
        calls start_mfa(factor) to fire it.

        Raises AuthenticationError on bad credentials.
        Raises AuthServiceError when /api/auth answers with an error that is
        no verdict on the credentials.
        Raises RateLimitedError if Arlo is rate-limiting requests.
        """
        password_b64 = base64.b64encode(self._password.encode()).decode()

        # Step 1: Initial auth
        async with self.session.post(
            f"{OCAPI_BASE}/api/auth",
            headers=self._ocapi_headers(),
            json={
                "email": self._email,
                "password": password_b64,
                "language": "en",
                "EnvSource": "prod",
            },
        ) as resp:
            body = await _read_arlo_json(resp)
            meta = _arlo_meta(body, resp)

        if meta.get("message") == "Too many requests":
            raise RateLimitedError(
                "Arlo is rate-limiting requests. Wait a few hours and try again."
            )
        if meta["code"] == _CREDENTIALS_REJECTED:
            raise AuthenticationError(f"Auth failed: {meta.get('error', 'unknown')}")
        if meta["code"] != 200:
            raise AuthServiceError(
                f"Auth failed: {meta['code']} {meta.get('error')} "
                f"{meta.get('message', '')}".rstrip()
            )

        auth = AuthData.model_validate(body["data"])
        token = auth.token
        self.user_id = auth.user_id

        if auth.auth_completed:
            self.token = token
            self._token_issued_at = time.monotonic()
            await self._establish_session()
            return

        # Arlo turned MFA off service-wide on 2026-10-06 (issue #37). It still
        # answers authCompleted=false, but getFactorId and getFactors both
        # return 9306 "Mfa disabled by service" — there is no factor to satisfy
        # and no browser-trust factor to mint, so entering the MFA flow can only
        # fail. The token issued above is already accepted by myapi, which
        # _establish_session() proves or disproves on the spot: a token Arlo
        # will not honour fails there, loudly, instead of being trusted blind.
        if auth.mfa_disabled_by_service:
            _LOGGER.info("Arlo reports MFA disabled service-side — using the issued token")
            self.token = token
            self._token_issued_at = time.monotonic()
            await self._establish_session()
            return

        # Step 2: Check browser trust
        async with self.session.post(
            f"{OCAPI_BASE}/api/getFactorId",
            headers=self._ocapi_headers(token),
            json={
                "factorType": "BROWSER",
                "factorData": "",
                "userId": self.user_id,
            },
        ) as resp:
            body = await _read_arlo_json(resp)
            meta = _arlo_meta(body, resp)

        _LOGGER.debug("getFactorId response: code=%s", meta["code"])
        if meta["code"] == 200:
            # Browser trusted — instant auth with factorId
            factor_id = body["data"]["factorId"]
            async with self.session.post(
                f"{OCAPI_BASE}/api/startAuth",
                headers=self._ocapi_headers(token),
                json={
                    "factorId": factor_id,
                    "factorType": "BROWSER",
                    "userId": self.user_id,
                },
            ) as resp:
                body = await _read_arlo_json(resp)
            meta = _arlo_meta(body, resp)

            if meta["code"] != 200:
                raise AuthenticationError(f"Trusted startAuth failed: {body['meta'].get('error')}")

            start_data = body["data"]
            if not start_data.get("authCompleted"):
                raise AuthenticationError("Trusted browser auth did not auto-complete")

            self.token = start_data["accessToken"]["token"]
            self._token_issued_at = time.monotonic()
            await self._establish_session()
            return

        # Browser not trusted — discover factors (no side effect) and let
        # the caller drive the picker.
        _LOGGER.info("Browser not trusted — discovering MFA factors")
        self.token = token
        factors = await self._get_factors(token)
        raise MfaRequired(factors=factors)

    async def _get_factors(self, token: str) -> list[SecondFactor]:
        """GET /api/getFactors — returns factor list without firing MFA."""
        async with self.session.get(
            f"{OCAPI_BASE}/api/getFactors?data={int(time.time())}",
            headers=self._ocapi_headers(token),
        ) as resp:
            body = await _read_arlo_json(resp)
            meta = _arlo_meta(body, resp)

        if meta.get("message") == "Too many requests":
            raise RateLimitedError(
                "Arlo is rate-limiting requests. Wait a few hours and try again."
            )
        if meta["code"] != 200:
            # Quote Arlo's own message, not just the number. Three reporters
            # filed "getFactors failed: 9306" within hours of each other and
            # the code alone explained nothing; "Mfa disabled by service" did
            # (issue #37).
            raise AuthenticationError(
                f"getFactors failed: {meta.get('error')} {meta.get('message', '')}".rstrip()
            )

        items = body["data"].get("items", [])
        factors = [SecondFactor.model_validate(item) for item in items]
        challengeable = [f for f in factors if f.factor_type != FactorType.BROWSER]
        if not challengeable:
            raise AuthenticationError(
                "getFactors returned no push, email or SMS factor to verify with"
            )
        return challengeable

    async def start_mfa(self, factor: SecondFactor) -> str:
        """Fire the MFA challenge for `factor`. Returns factorAuthCode.

        PUSH: sends a notification to the chosen device; finish_auth() then
        polls /api/finishAuth (no otp) until the user taps approve.

        EMAIL/SMS: Arlo delivers a one-time code to the chosen factor; the
        caller must collect the code from the user and pass it to
        try_finish_auth(code, otp=<code>).

        Requires self.token + self.user_id from a prior login().
        """
        if self.token is None or self.user_id is None:
            raise AuthenticationError("start_mfa called before login()")

        # PingOne PUSH wants factorType empty; EMAIL/SMS want factorType "BROWSER"
        # (matches pyaarlo's working flow against the same backend).
        request_factor_type = "" if factor.factor_type == FactorType.PUSH else "BROWSER"

        _LOGGER.info(
            "Firing MFA: factor_type=%s display=%s",
            factor.factor_type,
            factor.display_name,
        )
        async with self.session.post(
            f"{OCAPI_BASE}/api/startAuth",
            headers=self._ocapi_headers(self.token),
            json={
                "factorId": factor.factor_id,
                "factorType": request_factor_type,
                "userId": self.user_id,
            },
        ) as resp:
            body = await _read_arlo_json(resp)
            meta = _arlo_meta(body, resp)

        if meta.get("message") == "Too many requests":
            raise RateLimitedError(
                "Arlo is rate-limiting requests. Wait a few hours and try again."
            )
        if meta["code"] != 200:
            raise AuthenticationError(f"startAuth failed: {body['meta'].get('error')}")

        return body["data"]["factorAuthCode"]

    async def try_finish_auth(
        self,
        factor_auth_code: str,
        otp: str | None = None,
    ) -> bool:
        """Single finishAuth call. Returns True if approved, False if pending.

        For PUSH: call with otp=None. Returns False until the user taps
        approve on the phone, then True. Each call increments Arlo's
        rate-limit counter — never call in a loop. The UI drives retries.

        For EMAIL/SMS: call with otp=<code-from-user>. Returns True on
        success, raises AuthenticationError on a bad code.

        Raises RateLimitedError on "Too many requests".
        """
        payload: dict[str, Any] = {
            "factorAuthCode": factor_auth_code,
            "isBrowserTrusted": True,
        }
        if otp is not None:
            payload["otp"] = otp

        async with self.session.post(
            f"{OCAPI_BASE}/api/finishAuth",
            headers=self._ocapi_headers(self.token),
            json=payload,
        ) as resp:
            body = await _read_arlo_json(resp)
            meta = _arlo_meta(body, resp)

        meta = meta
        msg = meta.get("message", "")
        _LOGGER.info("finishAuth: code=%s msg=%s", meta["code"], msg)

        if msg == "Too many requests":
            raise RateLimitedError(
                "Arlo is rate-limiting requests. Wait a few hours and try again."
            )

        if meta["code"] == 200 and body["data"].get("authCompleted"):
            finish_data = body["data"]
            self.token = finish_data["token"]
            self._token_issued_at = time.monotonic()

            browser_auth_code = finish_data.get("browserAuthCode")
            if browser_auth_code:
                await self._pair_browser(browser_auth_code)

            await self._establish_session()
            return True

        if msg == "Authentication is not finished yet":
            return False

        raise AuthenticationError(f"finishAuth failed: {msg or meta.get('code')}")

    async def _pair_browser(self, browser_auth_code: str) -> None:
        """Register this browser as trusted (sets 14-day cookie)."""
        async with self.session.post(
            f"{OCAPI_BASE}/api/startPairingFactor",
            headers=self._ocapi_headers(self.token),
            json={
                "factorType": "BROWSER",
                "factorData": "",
                "factorAuthCode": browser_auth_code,
            },
        ) as resp:
            body = await _read_arlo_json(resp)
            meta = _arlo_meta(body, resp)

        if meta["code"] != 200:
            _LOGGER.warning("Failed to pair browser: %s", body)

    async def _establish_session(self) -> None:
        """Get session info (MQTT URL) from myapi."""
        if self.token is None:
            raise RuntimeError("Cannot establish session without token")

        async with self.session.get(
            f"{MYAPI_BASE}/hmsweb/users/session/v3",
            headers=self._myapi_headers(self.token),
        ) as resp:
            body = await _read_arlo_json(resp)

        if not body.get("success"):
            _raise_for_arlo_error(body, "establish_session")

        self.mqtt_url = body["data"].get("mqttUrl", "")

    def token_needs_refresh(self) -> bool:
        """Check if token is close to expiry.

        Arlo tokens live ~2 h. The HA coordinator polls this every 30 min,
        so refreshing at 60 min gives 30 min of headroom against the
        worst-case alignment (login fires just after a poll tick → next
        check at +30, refresh at +60-90, token still has ≥30 min left).
        """
        if self.token is None:
            return True
        elapsed = time.monotonic() - self._token_issued_at
        return elapsed > 3600  # 60 minutes

    async def get_devices(self) -> list[DeviceInfo]:
        """Fetch all devices. Sets x_cloud_id from first camera found."""
        if self.token is None:
            raise RuntimeError("Not authenticated")

        async with self.session.get(
            f"{MYAPI_BASE}/hmsweb/v2/users/devices",
            headers=self._myapi_headers(self.token),
        ) as resp:
            body = await _read_arlo_json(resp)

        if not body.get("success"):
            _raise_for_arlo_error(body, "get_devices")

        devices = _dedupe_devices([DeviceInfo.model_validate(d) for d in body["data"]])

        # Track every device's own xCloudId — needed for any per-device REST
        # call (start_stream, request_snapshot, set_spotlight, set_siren).
        # Accounts with cameras on multiple base stations have a different
        # xCloudId per camera; see _device_cloud_id.
        for d in devices:
            # Every field that decides how a per-device command is addressed.
            # Without it a "device does not exist" report (2217) can't be told
            # apart from a stale parentId, a stale xCloudId or an Arlo-side
            # fault — the failing account is the only place to read them, and
            # the enumeration was previously invisible at every log level.
            _LOGGER.debug(
                "device %s (%s) model=%s type=%s parentId=%s xCloudId=%s mqttTopics=%d state=%s",
                d.device_id,
                d.device_name,
                d.model_id,
                d.device_type,
                d.parent_id,
                d.x_cloud_id,
                len(d.allowed_mqtt_topics),
                d.properties,
            )
            self._device_cloud_ids[d.device_id] = d.x_cloud_id
            # Route per-device commands to the controlling base station. A
            # base-less camera is its own gateway, so fall back to its own id.
            self._device_parent_ids[d.device_id] = d.parent_id or d.device_id

        # Account-level default for calls not scoped to a single device
        # (e.g. session/v3, locations, mode changes scoped to a location).
        if devices and self._x_cloud_id is None:
            self._x_cloud_id = devices[0].x_cloud_id

        return devices

    async def request_snapshot(self, device_id: str) -> None:
        """Request a full-frame snapshot. Response comes via MQTT."""
        if self.token is None:
            raise RuntimeError("Not authenticated")

        # Dedicated idle-snapshot endpoint, addressed to the camera's base
        # station. Mirrors pyaarlo's _take_idle_snapshot: the base owns the
        # activityState transition, so a request addressed to the camera id
        # is rejected with 4006 on base-stationed accounts (issue #16).
        target = self._device_target(device_id)
        async with self.session.post(
            f"{MYAPI_BASE}/hmsweb/users/devices/fullFrameSnapshot",
            headers=self._device_headers(self.token, device_id),
            json={
                "from": f"{self.user_id}_web",
                "to": target,
                "action": "set",
                "resource": f"cameras/{device_id}",
                "publishResponse": True,
                "properties": {"activityState": "fullFrameSnapshot"},
                "transId": f"web!snapshot!{int(time.time())}",
            },
        ) as resp:
            body = await _read_arlo_json(resp)

        if not body.get("success"):
            _raise_for_arlo_error(body, "request_snapshot")

    async def start_stream(self, device_id: str) -> StreamResponse:
        """Start a live stream. Returns RTSP URL (uses mobile UA)."""
        if self.token is None:
            raise RuntimeError("Not authenticated")

        # Addressed to the controlling base station, like every other
        # per-device command since #16 — this was the one call that change
        # missed. A camera with a gateway is rejected with 2217 ("The device
        # does not exist.") when the request is addressed to its own id, the
        # same class of refusal as the 4006 that motivated #16, reported from
        # two unrelated accounts (issue #24). pyaarlo has always addressed the
        # parent here too. The camera stays the subject of the request:
        # `resource` and `cameraId` keep its id, only the addressee moves.
        headers = self._device_headers_mobile(self.token, device_id)
        target = self._device_target(device_id)
        payload = {
            "from": f"{self.user_id}_web",
            "to": target,
            "action": "set",
            "resource": f"cameras/{device_id}",
            "publishResponse": True,
            "transId": f"web!stream!{int(time.time())}",
            "properties": {
                "activityState": "startUserStream",
                "cameraId": device_id,
            },
        }
        # The exception carries Arlo's answer but not our question, so a 2217
        # told us nothing about which id Arlo was rejecting: the addressee, the
        # resource or the xCloudId routing it. Log all three with the raw reply.
        _LOGGER.debug(
            "start_stream request: xCloudId=%s payload=%s",
            headers["xCloudId"],
            payload,
        )

        async with self.session.post(
            f"{MYAPI_BASE}/hmsweb/users/devices/startStream",
            headers=headers,
            json=payload,
        ) as resp:
            body = await _read_arlo_json(resp)

        _LOGGER.debug("start_stream response: %s", loggable(body, 1000))

        if not body.get("success"):
            _raise_for_arlo_error(body, "start_stream")

        return StreamResponse.model_validate(body["data"])

    def _v3_mode_headers(self, token: str) -> dict[str, str]:
        """Headers for the v3 location-based automation endpoints.

        pyaarlo adds x-forwarded-user / x-user-device-id so the server
        accepts the request as coming from this user; without them the
        endpoint returns 403.
        """
        if self.user_id is None:
            raise RuntimeError("Not authenticated")
        headers = self._myapi_headers(token)
        headers["x-forwarded-user"] = self.user_id
        headers["x-user-device-id"] = self.user_id
        return headers

    async def get_locations(self) -> list[LocationInfo]:
        """List every location the user can see — owned AND shared.

        Modes are scoped to a location in the v3 automation API. Devices shared
        from another Arlo account live under `sharedLocations`, a sibling of
        `userLocations`, and the gatewayDeviceIds that map a base station to its
        location live only there — the user's own default location can be empty.
        Reading just `userLocations` strands shared devices on a phantom,
        device-less location so mode set/get never reaches the real base (issue
        #21). Merge all buckets, deduping by locationId (a location can appear
        in more than one bucket). pyaarlo unions owned + shared the same way.
        """
        if self.token is None or self.user_id is None:
            raise RuntimeError("Not authenticated")

        async with self.session.get(
            f"{MYAPI_BASE}/hmsdevicemanagement/users/{self.user_id}/locations",
            headers=self._myapi_headers(self.token),
        ) as resp:
            body = await _read_arlo_json(resp)

        _LOGGER.debug("get_locations response: %s", body)

        try:
            data: Any = body["data"]
        except (KeyError, TypeError):
            return []

        deduped: dict[str, LocationInfo] = {}
        for key in ("userLocations", "ownedLocations", "sharedLocations", "locations"):
            try:
                raw = data[key]
            except (KeyError, TypeError):
                continue
            if not isinstance(raw, list):
                continue
            for item in cast("list[Any]", raw):
                info = LocationInfo.model_validate(item)
                deduped.setdefault(info.location_id, info)

        return list(deduped.values())

    async def get_active_mode(self, location_id: str) -> ActiveModeState:
        """GET the current active mode + revision for a location."""
        if self.token is None:
            raise RuntimeError("Not authenticated")

        async with self.session.get(
            f"{MYAPI_BASE}/hmsweb/automation/v3/activeMode",
            headers=self._v3_mode_headers(self.token),
            params={"locationId": location_id},
        ) as resp:
            body = await _read_arlo_json(resp)

        _LOGGER.debug("get_active_mode response: %s", body)

        try:
            data: Any = body["data"]
        except (KeyError, TypeError):
            data = body
        return ActiveModeState.model_validate(data)

    async def get_custom_modes(self, location_id: str) -> dict[str, dict[str, str]]:
        """Custom modes of a location: gateway id → mode key → label (#39).

        Read from the location's v3 automation document, the same one pyaarlo
        parses. Empty when the account has never been migrated to custom modes.
        """
        if self.token is None:
            raise RuntimeError("Not authenticated")

        async with self.session.get(
            f"{MYAPI_BASE}/hmsweb/automation/v3",
            headers=self._v3_mode_headers(self.token),
            params={"locationId": location_id, "revisions": "false"},
        ) as resp:
            body = await _read_arlo_json(resp)

        if not body.get("success"):
            _raise_for_arlo_error(body, "get_custom_modes")
        section = body["data"].get("customModes")
        if section is None:
            return {}
        _LOGGER.debug("customModes for %s: %s", location_id, section)
        return custom_mode_labels(section["properties"])

    async def set_active_mode(
        self,
        location_id: str,
        mode: str,
        revision: int,
        custom: dict[str, str] | None,
    ) -> ActiveModeState:
        """Set the active mode for a location. Returns the new revision.

        Mirrors pyaarlo's set_mode: PUT activeMode?locationId=...&revision=N
        with body {"mode": "<name>"}, or {"mode": "custom", "custom":
        {gatewayId: modeKey}} for a custom mode (#39). The server returns a
        fresh revision which the caller must store for the next call.
        """
        if self.token is None:
            raise RuntimeError("Not authenticated")

        async with self.session.put(
            f"{MYAPI_BASE}/hmsweb/automation/v3/activeMode",
            headers=self._v3_mode_headers(self.token),
            params={"locationId": location_id, "revision": str(revision)},
            json={"mode": mode} if custom is None else {"mode": mode, "custom": custom},
        ) as resp:
            body = await _read_arlo_json(resp)

        _LOGGER.debug("set_active_mode response: %s", body)

        try:
            success = body["success"]
        except (KeyError, TypeError):
            success = True
        if success is False:
            _raise_for_arlo_error(body, "set_active_mode")

        try:
            data: Any = body["data"]
        except (KeyError, TypeError):
            data = body
        return ActiveModeState.model_validate(data)

    async def set_spotlight(
        self,
        device_id: str,
        *,
        on: bool,
        intensity: int | None = None,
    ) -> None:
        """Turn the camera spotlight on/off and optionally set brightness.

        intensity is on Arlo's 0-100 scale. Only sent when provided so
        on/off toggles don't reset whatever brightness the user picked
        last via the app.
        """
        if self.token is None:
            raise RuntimeError("Not authenticated")

        spotlight: dict[str, Any] = {"enabled": on}
        if intensity is not None:
            spotlight["intensity"] = intensity

        # Addressed to the base station (notify routes through the gateway),
        # not the camera id — same base-routing rule as request_snapshot (#16).
        target = self._device_target(device_id)
        async with self.session.post(
            f"{MYAPI_BASE}/hmsweb/users/devices/notify/{target}",
            headers=self._device_headers(self.token, device_id),
            json={
                "from": f"{self.user_id}_web",
                "to": target,
                "action": "set",
                "resource": f"cameras/{device_id}",
                "publishResponse": True,
                "transId": f"web!spotlight!{int(time.time())}",
                "properties": {"spotlight": spotlight},
            },
        ) as resp:
            body = await _read_arlo_json(resp)

        if not body.get("success"):
            _raise_for_arlo_error(body, "set_spotlight")

    async def register_event_subscription(self, base_id: str) -> None:
        """Tell a base station to publish events to this session.

        Being granted `d/{xCloudId}/out/#` by the MQTT broker is NOT enough:
        that is a subscription with Arlo's broker, not with the hub. An
        old-style base station publishes nothing at all — no device states,
        no heartbeat — until it has been told to send events to
        `{userId}_web`, so every request to it goes unanswered and the topic
        stays silent (issue #27). Mirrors pyaarlo's `ArloBase.ping()`.

        The registration expires, so this is a keepalive: call it again on
        the periodic health check, not just at startup.

        A base-less camera is its own gateway and is published to directly,
        which is why accounts without a base station never needed this.
        """
        if self.token is None:
            raise RuntimeError("Not authenticated")

        async with self.session.post(
            f"{MYAPI_BASE}/hmsweb/users/devices/notify/{base_id}",
            headers=self._device_headers(self.token, base_id),
            json={
                "from": f"{self.user_id}_web",
                "to": base_id,
                "action": "set",
                "resource": f"subscriptions/{self.user_id}_web",
                "publishResponse": False,
                "transId": f"web!subscribe!{int(time.time())}",
                "properties": {"devices": [base_id]},
            },
        ) as resp:
            body = await _read_arlo_json(resp)

        if not body.get("success"):
            _raise_for_arlo_error(body, "register_event_subscription")

    async def request_device_states(self, base_id: str) -> None:
        """Ask a base station to report the state of the devices it gateways.

        Cameras behind a real base station keep battery, signal strength and
        connectionState on the hub, and the hub publishes them only when
        asked — nothing arrives unsolicited (issue #27). Mirrors pyaarlo's
        `ArloBase.update_states()`, which sends this same notify to devices
        whose deviceType is basestation/arlobridge.

        The answer is not in this response body: it comes back over the event
        stream as `{"resource": "devices", "devices": {deviceId: props}}`,
        which is what publishResponse asks for.
        """
        if self.token is None:
            raise RuntimeError("Not authenticated")

        async with self.session.post(
            f"{MYAPI_BASE}/hmsweb/users/devices/notify/{base_id}",
            headers=self._device_headers(self.token, base_id),
            json={
                "from": f"{self.user_id}_web",
                "to": base_id,
                "action": "get",
                "resource": "devices",
                "publishResponse": True,
                "transId": f"web!states!{int(time.time())}",
            },
        ) as resp:
            body = await _read_arlo_json(resp)

        if not body.get("success"):
            _raise_for_arlo_error(body, "request_device_states")

    async def set_privacy(self, device_id: str, *, active: bool) -> None:
        """Switch a camera off (privacy active) or back on (#39).

        Mirrors pyaarlo's ArloCamera.turn_off/turn_on: a notify to the
        camera's gateway setting privacyActive on its `cameras/<id>` resource.
        """
        if self.token is None:
            raise RuntimeError("Not authenticated")

        target = self._device_target(device_id)
        async with self.session.post(
            f"{MYAPI_BASE}/hmsweb/users/devices/notify/{target}",
            headers=self._device_headers(self.token, device_id),
            json={
                "from": f"{self.user_id}_web",
                "to": target,
                "action": "set",
                "resource": f"cameras/{device_id}",
                "publishResponse": True,
                "transId": f"web!privacy!{int(time.time())}",
                "properties": {"privacyActive": active},
            },
        ) as resp:
            body = await _read_arlo_json(resp)

        if not body.get("success"):
            _raise_for_arlo_error(body, "set_privacy")

    async def set_siren(self, device_id: str, *, on: bool) -> None:
        """Turn siren on or off."""
        if self.token is None:
            raise RuntimeError("Not authenticated")

        properties: dict[str, Any] = {
            "sirenState": "on" if on else "off",
        }
        if on:
            properties["duration"] = 180
            properties["volume"] = 8
            properties["pattern"] = "alarm"

        # Addressed to the base station, same base-routing rule as snapshot (#16).
        target = self._device_target(device_id)
        async with self.session.post(
            f"{MYAPI_BASE}/hmsweb/users/devices/notify/{target}",
            headers=self._device_headers(self.token, device_id),
            json={
                "from": f"{self.user_id}_web",
                "to": target,
                "action": "set",
                "resource": f"siren/{device_id}",
                "publishResponse": True,
                "transId": f"web!siren!{int(time.time())}",
                "properties": properties,
            },
        ) as resp:
            body = await _read_arlo_json(resp)

        if not body.get("success"):
            _raise_for_arlo_error(body, "set_siren")
