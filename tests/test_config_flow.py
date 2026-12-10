# tests/test_config_flow.py
"""Tests for the form-driven MFA flow.

These exercise EisenbergClient.start_mfa and try_finish_auth (both PUSH and
EMAIL variants), which the config flow drives one-call-per-form-submit. We
can't spin up the full HA config flow in this repo (pytest-homeassistant-
custom-component is not a dep), so we cover the I/O-bearing surface that
the flow calls into.
"""

from __future__ import annotations

import asyncio
import base64
import re
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest
from aioresponses import aioresponses
from homeassistant.data_entry_flow import FlowResultType

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from aiohttp import CookieJar

from custom_components.eisenberg.config_flow import EisenbergConfigFlow
from custom_components.eisenberg.const import DOMAIN
from eisenberg.client import EisenbergClient
from eisenberg.exceptions import (
    AuthenticationError,
    AuthServiceError,
    MfaRequired,
    RateLimitedError,
    TransientAPIError,
)
from eisenberg.models import SecondFactor

OCAPI = "https://ocapi-app.arlo.com"
MYAPI = "https://myapi.arlo.com"

GET_FACTORS_RE = re.compile(rf"^{re.escape(OCAPI)}/api/getFactors.*")


def make_client(cookie_jar: CookieJar | None = None) -> EisenbergClient:
    return EisenbergClient(
        email="test@example.com",
        password="hunter2",
        device_id="test-device-uuid",
        cookie_jar=cookie_jar,
    )


_TWO_FACTORS_PAYLOAD = {
    "data": {
        "items": [
            {
                "factorId": "fid-push",
                "factorType": "PUSH",
                "displayName": "iPhone 16",
                "factorNickname": "iPhone 16",
                "factorRole": "PRIMARY",
            },
            {
                "factorId": "fid-email",
                "factorType": "EMAIL",
                "displayName": "test@example.com",
                "factorNickname": "test@example.com",
                "factorRole": "SECONDARY",
            },
        ],
    },
    "meta": {"code": 200},
}


def _push_factor() -> SecondFactor:
    return SecondFactor.model_validate(_TWO_FACTORS_PAYLOAD["data"]["items"][0])


def _email_factor() -> SecondFactor:
    return SecondFactor.model_validate(_TWO_FACTORS_PAYLOAD["data"]["items"][1])


def _stub_until_mfa(m: aioresponses) -> None:
    """Stub auth + getFactorId-rejected + getFactors so login() raises MfaRequired."""
    m.post(
        f"{OCAPI}/api/auth",
        payload={
            "data": {
                "token": "initial-token",
                "userId": "USER-123",
                "authCompleted": False,
            },
            "meta": {"code": 200},
        },
    )
    m.post(
        f"{OCAPI}/api/getFactorId",
        payload={"data": {}, "meta": {"code": 400, "error": "4012"}},
    )
    m.get(GET_FACTORS_RE, payload=_TWO_FACTORS_PAYLOAD)


class TestTryFinishAuthPush:
    """Single-shot finishAuth: each call costs one rate-limit token."""

    async def test_returns_true_on_completion(self) -> None:
        with aioresponses() as m:
            _stub_until_mfa(m)
            m.post(
                f"{OCAPI}/api/startAuth",
                payload={
                    "data": {"factorAuthCode": "auth-code-xyz"},
                    "meta": {"code": 200},
                },
            )
            m.post(
                f"{OCAPI}/api/finishAuth",
                payload={
                    "data": {
                        "authCompleted": True,
                        "token": "final-token",
                        "browserAuthCode": "browser-pair-code",
                    },
                    "meta": {"code": 200},
                },
            )
            m.post(
                f"{OCAPI}/api/startPairingFactor",
                payload={"data": {}, "meta": {"code": 200}},
            )
            m.get(
                f"{MYAPI}/hmsweb/users/session/v3",
                payload={
                    "data": {"mqttUrl": "wss://mqtt.arlo.com:8084"},
                    "success": True,
                },
            )

            client = make_client()
            async with client:
                with pytest.raises(MfaRequired):
                    await client.login()
                code = await client.start_mfa(_push_factor())

                approved = await client.try_finish_auth(code)
                assert approved is True
                assert client.token == "final-token"
                assert client.mqtt_url == "wss://mqtt.arlo.com:8084"

    async def test_returns_false_when_pending(self) -> None:
        """Push not approved yet — return False, do NOT raise."""
        with aioresponses() as m:
            _stub_until_mfa(m)
            m.post(
                f"{OCAPI}/api/startAuth",
                payload={
                    "data": {"factorAuthCode": "auth-code-xyz"},
                    "meta": {"code": 200},
                },
            )
            m.post(
                f"{OCAPI}/api/finishAuth",
                payload={
                    "data": {"authCompleted": False},
                    "meta": {
                        "code": 401,
                        "message": "Authentication is not finished yet",
                    },
                },
            )

            client = make_client()
            async with client:
                with pytest.raises(MfaRequired):
                    await client.login()
                code = await client.start_mfa(_push_factor())

                approved = await client.try_finish_auth(code)
                assert approved is False

    async def test_raises_rate_limit(self) -> None:
        """`Too many requests` must raise RateLimitedError, not False."""
        with aioresponses() as m:
            _stub_until_mfa(m)
            m.post(
                f"{OCAPI}/api/startAuth",
                payload={
                    "data": {"factorAuthCode": "auth-code-xyz"},
                    "meta": {"code": 200},
                },
            )
            m.post(
                f"{OCAPI}/api/finishAuth",
                payload={
                    "data": {},
                    "meta": {"code": 429, "message": "Too many requests"},
                },
            )

            client = make_client()
            async with client:
                with pytest.raises(MfaRequired):
                    await client.login()
                code = await client.start_mfa(_push_factor())

                with pytest.raises(RateLimitedError):
                    await client.try_finish_auth(code)

    async def test_raises_on_expired_push(self) -> None:
        """Any other failure → AuthenticationError so the flow can abort."""
        with aioresponses() as m:
            _stub_until_mfa(m)
            m.post(
                f"{OCAPI}/api/startAuth",
                payload={
                    "data": {"factorAuthCode": "auth-code-xyz"},
                    "meta": {"code": 200},
                },
            )
            m.post(
                f"{OCAPI}/api/finishAuth",
                payload={
                    "data": {},
                    "meta": {"code": 400, "message": "Code expired"},
                },
            )

            client = make_client()
            async with client:
                with pytest.raises(MfaRequired):
                    await client.login()
                code = await client.start_mfa(_push_factor())

                with pytest.raises(AuthenticationError):
                    await client.try_finish_auth(code)


class TestTryFinishAuthEmail:
    """EMAIL factor flow: finishAuth carries an `otp` field."""

    async def test_email_otp_sent_in_body(self) -> None:
        """finishAuth(..., otp=...) must include the otp in the request body."""
        with aioresponses() as m:
            _stub_until_mfa(m)
            m.post(
                f"{OCAPI}/api/startAuth",
                payload={
                    "data": {"factorAuthCode": "email-code"},
                    "meta": {"code": 200},
                },
            )
            m.post(
                f"{OCAPI}/api/finishAuth",
                payload={
                    "data": {
                        "authCompleted": True,
                        "token": "final-token",
                    },
                    "meta": {"code": 200},
                },
            )
            m.get(
                f"{MYAPI}/hmsweb/users/session/v3",
                payload={
                    "data": {"mqttUrl": "wss://mqtt.arlo.com:8084"},
                    "success": True,
                },
            )

            client = make_client()
            async with client:
                with pytest.raises(MfaRequired):
                    await client.login()
                code = await client.start_mfa(_email_factor())

                approved = await client.try_finish_auth(code, otp="123456")
                assert approved is True

            # Verify the finishAuth payload carried otp
            finish_calls = [
                call
                for (method, url), calls in m.requests.items()
                if method == "POST" and "/api/finishAuth" in str(url)
                for call in calls
            ]
            assert finish_calls
            body = finish_calls[0].kwargs["json"]
            assert body["otp"] == "123456"
            assert body["factorAuthCode"] == "email-code"
            assert body["isBrowserTrusted"] is True

    async def test_bad_otp_raises_auth_error(self) -> None:
        with aioresponses() as m:
            _stub_until_mfa(m)
            m.post(
                f"{OCAPI}/api/startAuth",
                payload={
                    "data": {"factorAuthCode": "email-code"},
                    "meta": {"code": 200},
                },
            )
            m.post(
                f"{OCAPI}/api/finishAuth",
                payload={
                    "data": {},
                    "meta": {"code": 400, "message": "Invalid OTP"},
                },
            )

            client = make_client()
            async with client:
                with pytest.raises(MfaRequired):
                    await client.login()
                code = await client.start_mfa(_email_factor())

                with pytest.raises(AuthenticationError):
                    await client.try_finish_auth(code, otp="000000")


class TestStartMfaRateLimit:
    async def test_start_mfa_raises_rate_limit(self) -> None:
        with aioresponses() as m:
            _stub_until_mfa(m)
            m.post(
                f"{OCAPI}/api/startAuth",
                payload={
                    "data": {},
                    "meta": {"code": 429, "message": "Too many requests"},
                },
            )

            client = make_client()
            async with client:
                with pytest.raises(MfaRequired):
                    await client.login()
                with pytest.raises(RateLimitedError):
                    await client.start_mfa(_push_factor())


class TestAuthPayloadEncoding:
    """The /api/auth payload encodes password as base64."""

    async def test_auth_body_uses_b64_password(self) -> None:
        with aioresponses() as m:
            _stub_until_mfa(m)

            client = make_client()
            async with client:
                with pytest.raises(MfaRequired):
                    await client.login()

            auth_calls = [
                call
                for (method, url), calls in m.requests.items()
                if method == "POST" and "/api/auth" in str(url) and "/getFactorId" not in str(url)
                for call in calls
            ]
            assert auth_calls, "expected at least one /api/auth call"
            body = auth_calls[0].kwargs["json"]
            assert body["password"] == base64.b64encode(b"hunter2").decode()


class TestMediaDirOptions:
    """Media-dir selection encodes 'Disabled' as a non-empty sentinel.

    Regression for issue #23: the options flow keyed 'Disabled' as the empty
    string, which HA's form treats as "nothing selected", so a Required field
    could never submit disabled — the user was forced to enable local storage
    just to reach the ffmpeg toggle. The setup and options flows now share one
    encoding, so they cannot drift.
    """

    def test_disabled_is_a_non_empty_selectable_value(self) -> None:
        from custom_components.eisenberg.config_flow import (
            MEDIA_DIR_DISABLED,
            _media_dir_choices,
        )

        choices = _media_dir_choices({"media": "/media"})

        # the disabled option must be selectable under a non-empty key...
        assert MEDIA_DIR_DISABLED in choices
        assert choices[MEDIA_DIR_DISABLED] == "Disabled"
        assert MEDIA_DIR_DISABLED != ""
        # ...and the empty string must never be an offered option value.
        assert "" not in choices

    def test_real_media_dirs_are_listed_with_paths(self) -> None:
        from custom_components.eisenberg.config_flow import _media_dir_choices

        choices = _media_dir_choices({"media": "/media", "usb": "/mnt/usb"})

        assert choices["media"] == "media (/media)"
        assert choices["usb"] == "usb (/mnt/usb)"

    def test_selecting_disabled_persists_as_empty_string(self) -> None:
        from custom_components.eisenberg.config_flow import (
            MEDIA_DIR_DISABLED,
            _stored_media_dir,
        )

        assert _stored_media_dir(MEDIA_DIR_DISABLED) == ""

    def test_selecting_a_real_dir_persists_verbatim(self) -> None:
        from custom_components.eisenberg.config_flow import _stored_media_dir

        assert _stored_media_dir("media") == "media"

    def test_stored_empty_defaults_the_form_to_disabled(self) -> None:
        from custom_components.eisenberg.config_flow import (
            MEDIA_DIR_DISABLED,
            _media_dir_default,
        )

        # a previously-disabled entry (stored "") shows 'Disabled' selected,
        # not a blank/invalid Required field.
        assert _media_dir_default("") == MEDIA_DIR_DISABLED

    def test_stored_real_dir_defaults_the_form_to_itself(self) -> None:
        from custom_components.eisenberg.config_flow import _media_dir_default

        assert _media_dir_default("media") == "media"

    def test_disabled_round_trips_through_form_and_back(self) -> None:
        from custom_components.eisenberg.config_flow import (
            _media_dir_default,
            _stored_media_dir,
        )

        # stored "" -> form default (sentinel) -> submit -> stored "" again.
        assert _stored_media_dir(_media_dir_default("")) == ""


class TestTrustCookiePersistence:
    """Only the browser trust cookie belongs in the config entry (#37).

    The coordinator has always filtered on the `browser_trust_` prefix when
    saving and when restoring — its own comment names `__cf_bm`, `AWSALB` and
    `JSESSIONID` as the transient cookies to skip. The config flow's
    serializer never got the filter, so a reauth wrote all five of those into
    the entry *and replaced the trust cookie with them*.

    Latent while Arlo has MFA disabled service-side, because nothing issues a
    browser-trust cookie in that state and nothing needs one. It stops being
    latent the moment Arlo turns MFA back on: every user who reauthenticated
    in between would face a full factor challenge, having silently lost the
    cookie that exists to prevent exactly that.
    """

    @staticmethod
    def _jar() -> CookieJar:
        from yarl import URL

        jar = aiohttp.CookieJar(unsafe=True)
        jar.update_cookies(
            {"browser_trust_USER-123": "the-real-trust-cookie"},
            URL("https://ocapi-app.arlo.com/"),
        )
        for junk in ("__cf_bm", "AWSALB", "AWSALBCORS", "JSESSIONID"):
            jar.update_cookies({junk: "transient"}, URL("https://myapi.arlo.com/"))
        return jar

    async def test_only_the_trust_cookie_is_serialized(self) -> None:
        from custom_components.eisenberg.config_flow import _serialize_cookies

        names = [c["name"] for c in _serialize_cookies(self._jar())]
        assert names == ["browser_trust_USER-123"]

    async def test_trust_cookie_value_survives_serialization(self) -> None:
        from custom_components.eisenberg.config_flow import _serialize_cookies

        (cookie,) = _serialize_cookies(self._jar())
        assert cookie["value"] == "the-real-trust-cookie"
        assert cookie["domain"] == "ocapi-app.arlo.com"

    async def test_a_jar_with_no_trust_cookie_serializes_to_nothing(self) -> None:
        """What Arlo hands back with MFA disabled: transient cookies only.

        Serializing those as "the trust cookie" is what overwrote the real
        one. Nothing to save must mean nothing to save.
        """
        from yarl import URL

        from custom_components.eisenberg.config_flow import _serialize_cookies

        jar = aiohttp.CookieJar(unsafe=True)
        jar.update_cookies({"__cf_bm": "transient"}, URL("https://myapi.arlo.com/"))
        assert _serialize_cookies(jar) == []


class _FlakyClient:
    """The flow's client, with Arlo out of reach on every call."""

    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.closed = False

    async def __aenter__(self) -> _FlakyClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        self.closed = True

    async def login(self) -> None:
        raise self.error

    async def start_mfa(self, factor: SecondFactor) -> str:
        raise self.error

    async def try_finish_auth(self, factor_auth_code: str, otp: str | None = None) -> bool:
        raise self.error


class _Hass:
    def __init__(self) -> None:
        self.tasks: list[asyncio.Task[None]] = []

    def async_create_task(self, target: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.get_running_loop().create_task(target)
        self.tasks.append(task)
        return task


_UNREACHABLE = [
    TransientAPIError("POST /api/finishAuth returned 403 text/html, not JSON"),
    aiohttp.ClientOSError(-3, "Temporary failure in name resolution"),
    TimeoutError(),
    AuthServiceError("Auth failed: 500 9999 oops"),
]
_UNREACHABLE_IDS = ["waf-block-page", "dns", "timeout", "auth-service-error"]


def _flow(client: _FlakyClient) -> EisenbergConfigFlow:
    flow = EisenbergConfigFlow()
    flow.handler = DOMAIN
    flow.flow_id = "flow-1"
    flow.hass = _Hass()  # type: ignore[assignment]
    flow._client = client  # type: ignore[assignment]
    flow._factors = [_push_factor(), _email_factor()]
    flow._selected_factor = _push_factor()
    flow._factor_auth_code = "code"
    flow._new_client = lambda: None  # type: ignore[method-assign]
    return flow


class TestFlowStepsSurviveArloBeingUnreachable:
    """Only the first step had a catch-all; every later one let a transient
    error escape as "Unknown error occurred" (#35's symptom), and mid-MFA the
    user had to start over and fire a new challenge."""

    @pytest.mark.parametrize("error", _UNREACHABLE, ids=_UNREACHABLE_IDS)
    @pytest.mark.parametrize("step", ["push_approval", "reauth_push"])
    async def test_push_step_can_be_submitted_again(self, step: str, error: BaseException) -> None:
        client = _FlakyClient(error)
        flow = _flow(client)
        result = await getattr(flow, f"async_step_{step}")({})
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == step
        assert result["errors"] == {"base": "cannot_connect"}
        assert flow._client is client, "the pending challenge needs this session"

    @pytest.mark.parametrize("error", _UNREACHABLE, ids=_UNREACHABLE_IDS)
    @pytest.mark.parametrize("step", ["otp_entry", "reauth_otp"])
    async def test_otp_step_can_be_submitted_again(self, step: str, error: BaseException) -> None:
        client = _FlakyClient(error)
        flow = _flow(client)
        flow._selected_factor = _email_factor()
        result = await getattr(flow, f"async_step_{step}")({"otp": "123456"})
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == step
        assert result["errors"] == {"base": "cannot_connect"}
        assert flow._client is client

    @pytest.mark.parametrize("error", _UNREACHABLE, ids=_UNREACHABLE_IDS)
    @pytest.mark.parametrize(
        ("fire", "picker"),
        [("_fire_mfa", "pick_factor"), ("_fire_mfa_reauth", "reauth_pick_factor")],
    )
    async def test_challenge_not_sent_goes_back_to_the_picker(
        self, fire: str, picker: str, error: BaseException
    ) -> None:
        client = _FlakyClient(error)
        flow = _flow(client)
        result = await getattr(flow, fire)()
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == picker
        assert result["errors"] == {"base": "cannot_connect"}
        assert flow._client is client

    @pytest.mark.parametrize("error", _UNREACHABLE, ids=_UNREACHABLE_IDS)
    @pytest.mark.parametrize(
        ("step", "user_input"),
        [("reauth_confirm", {}), ("reauth_password", {"password": "pw"})],
    )
    async def test_reauth_login_shows_cannot_connect(
        self, step: str, user_input: dict[str, str], error: BaseException
    ) -> None:
        client = _FlakyClient(error)
        flow = _flow(client)
        result = await getattr(flow, f"async_step_{step}")(user_input)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == step
        assert result["errors"] == {"base": "cannot_connect"}
        assert client.closed


class TestAbandonedFlowClosesItsSession:
    async def test_removing_a_flow_mid_mfa_closes_the_client(self) -> None:
        client = _FlakyClient(TimeoutError())
        flow = _flow(client)
        flow.async_remove()
        await asyncio.gather(*flow.hass.tasks)  # type: ignore[attr-defined]
        assert client.closed
        assert flow._client is None

    async def test_a_finished_flow_has_nothing_left_to_close(self) -> None:
        flow = _flow(_FlakyClient(TimeoutError()))
        flow._client = None
        flow.async_remove()
        assert flow.hass.tasks == []  # type: ignore[attr-defined]
