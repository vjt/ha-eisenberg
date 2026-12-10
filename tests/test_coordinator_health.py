"""The health tick must keep the integration alive, not fail fast (#32).

natebrockert's log, 42 hours apart:

    02:45:11 WARNING [eisenberg.mqtt] MQTT WebSocket closed/error
    02:45:11 WARNING [...coordinator] MQTT disconnected, will reconnect on next refresh
    ...
    20:40:14 ERROR [...coordinator] Error requesting eisenberg data: 403,
      message='Attempt to decode JSON with unexpected mimetype: text/html',
      url='https://ocapi-app.arlo.com/api/auth'

The event stream died and never came back. `_async_update_data` ran the token
refresh first and let anything that wasn't MfaRequired / AuthenticationError /
RateLimitedError propagate, so the reconnect block further down never ran. A
WAF block page on ocapi is exactly such an exception. Once the socket was down
*and* the refresh was failing, every 30-minute tick aborted at step one and the
integration stayed permanently deaf until HA was restarted.

Two independent properties are asserted here:

1. A non-terminal refresh failure does not starve the rest of the tick. The
   health tick is a sequence of *independent* maintenance steps, so one
   failing must not cancel the others — and the reconnect is the one that
   turns a transient block into a permanent outage when it is skipped.
2. A dropped socket reconnects on its own backoff rather than waiting out a
   30-minute tick, so the deaf window is seconds, not half an hour.

Terminal auth verdicts still tear the entry down: a trust cookie that really
has expired must reach the user as a reauth flow, not be retried forever.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.eisenberg.coordinator import EisenbergCoordinator
from eisenberg import (
    AuthenticationError,
    AuthServiceError,
    DeviceInfo,
    MfaRequired,
    RateLimitedError,
)
from eisenberg.exceptions import MQTTAuthError, TransientAPIError

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

CLOUD = "A92ZBCN6-2400-115-112185863"
CAM = "5GG39A71A13BD"


def _camera() -> DeviceInfo:
    return DeviceInfo.model_validate(
        {
            "deviceId": CAM,
            "deviceName": "Front",
            "modelId": "VMC2052A",
            "deviceType": "camera",
            "xCloudId": CLOUD,
            "parentId": CAM,
        }
    )


class _FakeClient:
    """Client boundary: does the token need refreshing, and does that work?"""

    def __init__(self, *, refresh_error: BaseException | None = None) -> None:
        self.mqtt_url = "wss://mqtt-cluster-z1-1.arloxcld.com:8084"
        self.user_id = "USER-123"
        self.token = "a-token"
        self.refresh_error = refresh_error
        self.login_calls = 0

    def token_needs_refresh(self) -> bool:
        return True

    async def login(self) -> None:
        self.login_calls += 1
        if self.refresh_error is not None:
            raise self.refresh_error


class _FakeHass:
    """Just enough hass to run background tasks and executor jobs."""

    def __init__(self) -> None:
        self.tasks: list[asyncio.Task[Any]] = []

    def async_create_background_task(
        self,
        target: Coroutine[Any, Any, Any],
        name: str,
        eager_start: bool = True,
    ) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(target, name=name)
        self.tasks.append(task)
        return task

    async def async_add_executor_job(self, func: Callable[..., Any], *args: Any) -> Any:
        return func(*args)


class _LiveStream:
    """A connected MQTT stream, as far as the coordinator can tell."""

    is_alive = True
    subscribe_outcome = None

    def __init__(self, **_kwargs: Any) -> None:
        self.disconnected = False

    def on(self, *args: Any) -> None:
        pass

    def on_disconnect(self, *args: Any) -> None:
        pass

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        self.disconnected = True


class _Entry:
    def __init__(self, hass: _FakeHass) -> None:
        self._hass = hass
        self.reauths = 0

    def async_create_background_task(
        self, hass: Any, target: Coroutine[Any, Any, Any], name: str
    ) -> asyncio.Task[Any]:
        return self._hass.async_create_background_task(target, name)

    def async_start_reauth(self, hass: Any) -> None:
        self.reauths += 1


def _coordinator(client: _FakeClient) -> Any:
    """A coordinator with only the HA and network boundaries stubbed."""
    coord = EisenbergCoordinator.__new__(EisenbergCoordinator)
    coord.hass = _FakeHass()  # type: ignore[assignment]
    coord.entry = _Entry(coord.hass)  # type: ignore[assignment]
    # DataUpdateCoordinator state that __init__ would have set.
    coord.name = "eisenberg"
    coord.logger = logging.getLogger("custom_components.eisenberg.coordinator")
    coord._listeners = {}
    coord.last_update_success = True
    coord.last_exception = None
    coord._mqtt_connected_before = False
    coord.client = client  # type: ignore[assignment]
    coord._devices = [_camera()]
    coord._mqtt = None
    coord._http_session = object()  # type: ignore[assignment]
    coord._mqtt_lock = asyncio.Lock()
    coord._reconnect_task = None
    coord._auth_is_dead = False
    coord._login_task = None
    coord._sse = None
    coord._sse_resources = {}
    coord._last_base_bringup = 0.0
    coord.device_states = {}
    coord.basestation_connection = {}
    coord.locations = {}
    coord.data = {}
    coord._push_to_entities = lambda: None  # type: ignore[method-assign]

    # The other health-tick steps are exercised by their own suites; here they
    # only need to not be the thing under test.
    async def _noop() -> None:
        return None

    coord._prune_old_media = lambda *args, **kwargs: _noop()  # type: ignore[method-assign]
    coord._maybe_renew_base_stations = _noop  # type: ignore[method-assign]
    coord._refresh_device_properties = _noop  # type: ignore[method-assign]
    coord._save_cookies = _noop  # type: ignore[method-assign]
    return coord


def _record_ensure_mqtt(coord: Any) -> list[int]:
    """Replace the reconnect with a counter, so the tick's reach is visible."""
    calls: list[int] = []

    async def _ensure() -> bool:
        calls.append(1)
        coord._mqtt = _LiveStream()
        return True

    coord._ensure_mqtt = _ensure  # type: ignore[method-assign]
    return calls


class TestRefreshFailureDoesNotStarveReconnect:
    """A refresh that never reached Arlo must not cancel the reconnect."""

    @pytest.mark.parametrize(
        "error",
        [
            TransientAPIError("POST /api/auth returned 403 text/html, not JSON"),
            aiohttp.ClientError("connection reset"),
            TimeoutError(),
            KeyError("meta"),
            AuthServiceError("Auth failed: 500 9999 oops"),
            RateLimitedError("Arlo is rate-limiting requests."),
        ],
        ids=[
            "waf-block-page",
            "client-error",
            "timeout",
            "unexpected-shape",
            "auth-service-error",
            "rate-limited",
        ],
    )
    async def test_tick_still_reconnects_mqtt(self, error: BaseException) -> None:
        """None of these is a verdict on the credentials, so none is a reauth:
        HA schedules no further refresh after ConfigEntryAuthFailed, and token
        refresh, reconnect and hub renewal would all stop until the user acts.
        A rate limit in particular must be waited out, not answered with a
        login form."""
        client = _FakeClient(refresh_error=error)
        coord = _coordinator(client)
        calls = _record_ensure_mqtt(coord)

        await coord._async_update_data()

        assert client.login_calls == 1
        assert calls, f"{type(error).__name__} aborted the tick before the MQTT reconnect"

    async def test_failure_is_logged_with_the_reason(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A silent skip is how this stayed invisible for 42 hours."""
        client = _FakeClient(
            refresh_error=TransientAPIError("POST /api/auth returned 403 text/html, not JSON")
        )
        coord = _coordinator(client)
        _record_ensure_mqtt(coord)

        with caplog.at_level("WARNING", logger="custom_components.eisenberg.coordinator"):
            await coord._async_update_data()

        assert "403" in caplog.text

    async def test_current_token_is_kept(self) -> None:
        """Nothing about a block page invalidates the token we already hold."""
        client = _FakeClient(refresh_error=TransientAPIError("blocked"))
        coord = _coordinator(client)
        _record_ensure_mqtt(coord)

        await coord._async_update_data()

        assert client.token == "a-token"


class TestTerminalAuthFailuresStillSurface:
    """The reauth flow is the only way a user fixes an expired trust cookie."""

    @pytest.mark.parametrize(
        "error",
        [
            MfaRequired(factors=[]),
            AuthenticationError("Auth failed: bad credentials"),
        ],
        ids=["mfa-required", "auth-failed"],
    )
    async def test_raises_config_entry_auth_failed(self, error: BaseException) -> None:
        coord = _coordinator(_FakeClient(refresh_error=error))
        calls = _record_ensure_mqtt(coord)

        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()

        assert not calls, "a terminal auth verdict must stop the tick, not continue it"


class TestEnsureMqttIsIdempotent:
    async def test_no_second_stream_when_one_is_already_up(self) -> None:
        coord = _coordinator(_FakeClient())
        existing = _LiveStream()
        coord._mqtt = existing

        assert await coord._ensure_mqtt() is True
        assert coord._mqtt is existing

    async def test_reports_failure_without_leaving_a_dead_stream_behind(self) -> None:
        """A half-built stream would make the next tick think it is connected."""
        coord = _coordinator(_FakeClient())

        class _Boom:
            def __init__(self, **kwargs: Any) -> None:
                pass

            def on(self, *args: Any) -> None:
                pass

            def on_disconnect(self, *args: Any) -> None:
                pass

            async def connect(self) -> None:
                raise ConnectionError("broker said no")

        import custom_components.eisenberg.coordinator as module

        original = module.MQTTEventStream
        module.MQTTEventStream = _Boom  # type: ignore[assignment]
        try:
            assert await coord._ensure_mqtt() is False
        finally:
            module.MQTTEventStream = original
        assert coord._mqtt is None


class TestReconnectBackoff:
    """The 30-minute tick is a floor on the deaf window; a drop deserves better."""

    async def test_disconnect_starts_a_reconnect_attempt(self) -> None:
        coord = _coordinator(_FakeClient())
        stream = object()
        coord._mqtt = stream
        attempts = _record_ensure_mqtt(coord)

        # Collapse the backoff so the test doesn't sleep through it.
        import custom_components.eisenberg.coordinator as module

        original = module.MQTT_RECONNECT_BACKOFF
        module.MQTT_RECONNECT_BACKOFF = (0.0,)
        try:
            await coord._handle_mqtt_disconnect(stream)
            assert coord._mqtt is None
            assert coord._reconnect_task is not None
            await coord._reconnect_task
        finally:
            module.MQTT_RECONNECT_BACKOFF = original

        assert attempts, "a dropped socket must not wait for the next health tick"

    async def test_a_second_disconnect_does_not_stack_reconnect_loops(self) -> None:
        coord = _coordinator(_FakeClient())

        started = 0

        async def _slow() -> None:
            nonlocal started
            started += 1
            await asyncio.sleep(0.2)

        coord._reconnect_mqtt_with_backoff = _slow  # type: ignore[method-assign]

        await coord._handle_mqtt_disconnect(None)
        await coord._handle_mqtt_disconnect(None)
        await asyncio.sleep(0)  # let the scheduled loop reach its first await
        assert coord._reconnect_task is not None
        coord._reconnect_task.cancel()
        await asyncio.gather(coord._reconnect_task, return_exceptions=True)

        assert started == 1
        assert len(coord.hass.tasks) == 1

    async def test_shutdown_cancels_a_pending_reconnect(self) -> None:
        coord = _coordinator(_FakeClient())

        async def _forever() -> None:
            await asyncio.sleep(3600)

        coord._reconnect_mqtt_with_backoff = _forever  # type: ignore[method-assign]
        await coord._handle_mqtt_disconnect(None)
        task = coord._reconnect_task
        assert task is not None

        coord._http_session = None
        await coord.async_shutdown()

        assert task.cancelled() or task.done()

    async def test_a_superseded_stream_does_not_clear_the_live_one(self) -> None:
        """The callback fires from the tail of a loop that may already be dead.

        A stream that dropped, was replaced, and only then finishes unwinding
        must not null out its own successor — that would leave the coordinator
        believing MQTT is down while a perfectly good socket is delivering.
        """
        coord = _coordinator(_FakeClient())
        dead, live = object(), object()
        coord._mqtt = live

        await coord._handle_mqtt_disconnect(dead)

        assert coord._mqtt is live
        assert coord._reconnect_task is None


class TestMqttPushesDoNotStarveTheHealthCheck:
    """#35.3: the 30-minute tick must be a schedule, not a hope.

    peteramelang measured a token refresh at 5,845s when the documented worst
    case is 90 minutes, and supposed the next tick was scheduled relative to
    the previous one. It is sharper than that. HA's `async_set_updated_data`
    is documented "Manually update data, notify listeners and **reset refresh
    interval**" — it unsubscribes the pending refresh and schedules a fresh
    full interval. Every MQTT push called it, and MQTT is this integration's
    primary data source, so on an account with any traffic the health check
    only ever fired after 30 minutes of total silence.

    Everything on that tick starves with it: the token refresh (an expired
    token is where #35.1 begins), the base-station subscription renewal that
    #27 exists for, and the MQTT reconnect from #32.
    """

    def _pushing_coordinator(self) -> tuple[Any, list[str]]:
        events: list[str] = []
        coord = EisenbergCoordinator.__new__(EisenbergCoordinator)
        coord.data = {}
        coord.device_states = {}
        coord.basestation_connection = {}
        coord.locations = {}
        coord._devices = []

        def _reset_interval(data: Any) -> None:
            events.append("timer-reset")

        def _notify() -> None:
            events.append("listeners-notified")

        coord.async_set_updated_data = _reset_interval  # type: ignore[method-assign]
        coord.async_update_listeners = _notify  # type: ignore[method-assign]
        return coord, events

    async def test_a_camera_frame_notifies_without_resetting_the_timer(self) -> None:
        coord, events = self._pushing_coordinator()
        await coord._handle_camera_state(
            "d/CLOUD/out/cameras/CAM/is", {"properties": {"activityState": "idle"}}
        )
        assert "listeners-notified" in events, "entities still have to update"
        assert "timer-reset" not in events, "an MQTT push must not defer the health check"

    async def test_a_basestation_heartbeat_does_not_reset_the_timer(self) -> None:
        """The heartbeat is frequent and unsolicited — the worst offender."""
        coord, events = self._pushing_coordinator()
        await coord._handle_basestation(
            "d/CLOUD/out/basestation/is",
            {"from": "BASE", "properties": {"connectionState": "available"}},
        )
        assert "listeners-notified" in events
        assert "timer-reset" not in events


class TestBrokerRefusingTheToken:
    """Review I3: CONNACK 4/5 is Arlo rejecting the token, like a 2015.

    Every one of the five backoff attempts used to present the same dead
    token and give up; nothing re-logged in until the token aged out.
    """

    @staticmethod
    def _broker(accepts: str, tokens_seen: list[str]) -> type:
        class _Stream:
            is_alive = True

            def __init__(self, **kwargs: Any) -> None:
                self.token = kwargs["token"]
                self.subscribe_outcome = None

            def on(self, *args: Any) -> None:
                pass

            def on_disconnect(self, *args: Any) -> None:
                pass

            async def connect(self) -> None:
                tokens_seen.append(self.token)
                if self.token != accepts:
                    raise MQTTAuthError(5)

        return _Stream

    async def test_relogs_in_and_connects_with_the_new_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _FakeClient()
        coord = _coordinator(client)
        tokens_seen: list[str] = []
        import custom_components.eisenberg.coordinator as module

        monkeypatch.setattr(module, "MQTTEventStream", self._broker("fresh", tokens_seen))

        async def _login() -> None:
            client.login_calls += 1
            client.token = "fresh"

        client.login = _login  # type: ignore[method-assign]

        assert await coord._ensure_mqtt() is True
        assert tokens_seen == ["a-token", "fresh"]
        assert client.login_calls == 1
        assert coord._mqtt is not None

    async def test_a_session_that_cannot_be_recovered_asks_the_user(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _FakeClient(refresh_error=MfaRequired(factors=[]))
        coord = _coordinator(client)
        reauths: list[int] = []
        coord.entry.async_start_reauth = lambda hass: reauths.append(1)
        tokens_seen: list[str] = []
        import custom_components.eisenberg.coordinator as module

        monkeypatch.setattr(module, "MQTTEventStream", self._broker("fresh", tokens_seen))

        assert await coord._ensure_mqtt() is False
        assert tokens_seen == ["a-token"], "no second connect with the dead token"
        assert reauths == [1]
        assert coord._mqtt is None


class TestEntitiesFollowTheEventStream:
    """Review I6: an MQTT outage never showed in HA.

    Nothing set last_update_success to False, and every pushed frame forced it
    back to True, so a broker that was gone for good left every entity
    "available" with frozen state: for a security camera, "all quiet".
    """

    async def test_giving_up_the_backoff_marks_entities_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        coord = _coordinator(_FakeClient())
        notified: list[int] = []
        coord._listeners = {object(): (lambda: notified.append(1), None)}

        async def _down() -> bool:
            return False

        coord._ensure_mqtt = _down  # type: ignore[method-assign]
        import custom_components.eisenberg.coordinator as module

        monkeypatch.setattr(module, "MQTT_RECONNECT_BACKOFF", (0.0, 0.0))
        await coord._reconnect_mqtt_with_backoff()
        assert coord.last_update_success is False
        assert notified, "entities must be told to re-read their availability"

    async def test_a_pushed_frame_does_not_make_them_available_again(self) -> None:
        coord = _coordinator(_FakeClient())
        del coord._push_to_entities  # the real one
        coord.last_update_success = False
        await coord._handle_basestation(
            "d/CLOUD/out/basestation/is",
            {"from": "BASE", "properties": {"connectionState": "available"}},
        )
        assert coord.last_update_success is False

    async def test_a_tick_that_cannot_reconnect_fails_after_its_other_steps(self) -> None:
        coord = _coordinator(_FakeClient())
        steps: list[str] = []

        async def _down() -> bool:
            steps.append("reconnect")
            return False

        async def _refresh() -> None:
            steps.append("refresh")

        coord._ensure_mqtt = _down  # type: ignore[method-assign]
        coord._refresh_device_properties = _refresh  # type: ignore[method-assign]
        coord.client.token_needs_refresh = lambda: False  # type: ignore[method-assign]
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()
        assert steps == ["reconnect", "refresh"]

    async def test_reconnecting_makes_them_available(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        coord = _coordinator(_FakeClient())
        coord.last_update_success = False
        import custom_components.eisenberg.coordinator as module

        monkeypatch.setattr(module, "MQTTEventStream", _LiveStream)
        assert await coord._ensure_mqtt() is True
        assert coord.last_update_success is True


class TestResyncAfterReconnect:
    """Review I6: nothing was re-read after a reconnect.

    A mode changed in the Arlo app during the gap stayed wrong in the select
    (and in request_snapshot's standby guard) until the next mode event.
    """

    async def test_first_connect_reads_nothing_later_ones_resync(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from eisenberg.models import ActiveModeState, LocationState

        client = _FakeClient()
        coord = _coordinator(client)
        location = LocationState(
            location_id="LOC", gateway_device_ids=[CAM], active_mode="armAway"
        )
        coord.locations = {"LOC": location}
        reads: list[str] = []

        async def _get_active_mode(location_id: str) -> ActiveModeState:
            reads.append(location_id)
            return ActiveModeState.model_validate(
                {"properties": {"mode": "standby"}, "revision": 7}
            )

        client.get_active_mode = _get_active_mode  # type: ignore[attr-defined]
        import custom_components.eisenberg.coordinator as module

        monkeypatch.setattr(module, "MQTTEventStream", _LiveStream)

        assert await coord._ensure_mqtt() is True
        await asyncio.gather(*coord.hass.tasks)
        assert reads == [], "setup reads everything itself right after the first connect"

        coord._mqtt = None  # the stream dropped
        assert await coord._ensure_mqtt() is True
        await asyncio.gather(*coord.hass.tasks)
        assert reads == ["LOC"]
        assert location.active_mode == "standby"
        assert location.mode_revision == 7


class TestDeadStreamIsRebuilt:
    async def test_a_stream_that_stopped_reading_is_replaced(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review P2: a non-None handle was the only liveness test."""
        coord = _coordinator(_FakeClient())
        dead = _LiveStream()
        dead.is_alive = False  # type: ignore[misc]
        coord._mqtt = dead
        import custom_components.eisenberg.coordinator as module

        monkeypatch.setattr(module, "MQTTEventStream", _LiveStream)
        assert await coord._ensure_mqtt() is True
        assert dead.disconnected
        assert coord._mqtt is not dead


class TestShutdownRunsEveryStep:
    async def test_a_failing_mqtt_disconnect_still_stops_sse_and_the_session(self) -> None:
        """Review P3: the first failing step aborted the rest of the teardown."""
        coord = _coordinator(_FakeClient())
        stopped: list[str] = []

        class _BrokenStream(_LiveStream):
            async def disconnect(self) -> None:
                raise aiohttp.ClientConnectionResetError("Cannot write to closing transport")

        class _SSE:
            async def stop(self) -> None:
                stopped.append("sse")

        class _Session:
            async def close(self) -> None:
                stopped.append("session")

        coord._mqtt = _BrokenStream()
        coord._sse = _SSE()
        coord._http_session = _Session()
        with pytest.raises(aiohttp.ClientConnectionResetError):
            await coord.async_shutdown()
        assert stopped == ["sse", "session"]
        assert coord._mqtt is None
        assert coord._http_session is None
