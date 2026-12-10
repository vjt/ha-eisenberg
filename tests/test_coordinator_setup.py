"""Setup must end in a retry, not a dead entry, when Arlo is not reachable.

HA retries a config entry only when its setup raises ConfigEntryNotReady;
any other exception leaves it in SETUP_ERROR until the user reloads it by
hand. The login and the device discovery let transport errors (DNS not up
yet at boot, a reset connection, a timeout) and Arlo-side errors from the
discovery escape as plain exceptions, so a router that came up a few
seconds after Home Assistant was enough to leave the integration dead.
"""

from __future__ import annotations

from typing import Any

import aiohttp
import pytest
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

from custom_components.eisenberg.const import CONF_DEVICE_ID
from custom_components.eisenberg.coordinator import EisenbergCoordinator
from eisenberg import (
    APIError,
    AuthenticationError,
    AuthServiceError,
    MfaRequired,
    RateLimitedError,
    SessionExpiredError,
    TransientAPIError,
)


class _Entry:
    data: dict[str, Any] = {  # noqa: RUF012
        CONF_USERNAME: "user@example.com",
        CONF_PASSWORD: "pw",
        CONF_DEVICE_ID: "eisenberg-test",
    }
    options: dict[str, Any] = {}  # noqa: RUF012


class _Client:
    """The Arlo boundary: login and discovery, each failing on request."""

    def __init__(
        self, login_error: BaseException | None, devices_error: BaseException | None
    ) -> None:
        self.login_error = login_error
        self.devices_error = devices_error
        self.mqtt_url = ""

    def set_http_session(self, session: aiohttp.ClientSession) -> None:
        self.session = session

    async def login(self) -> None:
        if self.login_error is not None:
            raise self.login_error

    async def get_devices(self) -> list[Any]:
        if self.devices_error is not None:
            raise self.devices_error
        return []


async def _setup(
    login_error: BaseException | None = None, devices_error: BaseException | None = None
) -> None:
    coord = EisenbergCoordinator.__new__(EisenbergCoordinator)
    coord.entry = _Entry()  # type: ignore[assignment]
    coord.client = _Client(login_error, devices_error)  # type: ignore[assignment]
    coord._http_session = None
    try:
        await coord.async_setup()
    finally:
        if coord._http_session is not None:
            await coord._http_session.close()


UNREACHABLE = [
    aiohttp.ClientOSError(-3, "Temporary failure in name resolution"),
    aiohttp.ServerDisconnectedError(),
    TimeoutError(),
    TransientAPIError("GET /hmsweb/v2/users/devices returned 403 text/html, not JSON"),
]
UNREACHABLE_IDS = ["dns-not-up", "server-disconnected", "timeout", "waf-block-page"]


class TestLoginNotReady:
    @pytest.mark.parametrize(
        "error",
        [*UNREACHABLE, AuthServiceError("Auth failed: 500 9999 oops"), APIError("1", "x")],
        ids=[*UNREACHABLE_IDS, "auth-service-error", "session-api-error"],
    )
    async def test_login_that_never_got_a_verdict_is_retried(self, error: BaseException) -> None:
        with pytest.raises(ConfigEntryNotReady):
            await _setup(login_error=error)

    @pytest.mark.parametrize(
        "error",
        [
            MfaRequired(factors=[]),
            AuthenticationError("Auth failed: 1006"),
            RateLimitedError("Too many requests"),
        ],
        ids=["mfa-required", "bad-credentials", "rate-limited"],
    )
    async def test_a_verdict_still_asks_the_user(self, error: BaseException) -> None:
        with pytest.raises(ConfigEntryAuthFailed):
            await _setup(login_error=error)


class TestDiscoveryNotReady:
    @pytest.mark.parametrize(
        "error",
        [*UNREACHABLE, APIError("500", "get_devices failed"), SessionExpiredError("2015")],
        ids=[*UNREACHABLE_IDS, "arlo-error", "token-rejected-right-after-login"],
    )
    async def test_discovery_failure_is_retried(self, error: BaseException) -> None:
        with pytest.raises(ConfigEntryNotReady):
            await _setup(devices_error=error)
