"""Eisenberg exception hierarchy.

All exceptions derive from EisenbergError. Auth errors form a sub-tree
so callers can catch broadly or narrowly.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import SecondFactor


class EisenbergError(Exception):
    """Base exception for all eisenberg errors."""


class AuthenticationError(EisenbergError):
    """Authentication failed (wrong credentials, expired token, etc.)."""


class MfaRequired(AuthenticationError):  # noqa: N818
    """Browser trust expired — caller must drive MFA.

    Carries the list of factors Arlo offered for this account so the
    caller (config flow) can let the user pick one. No challenge has
    been fired yet — call start_mfa(factor) to do that, then
    try_finish_auth() with the OTP (or empty for PUSH polling).
    """

    def __init__(self, factors: list[SecondFactor]) -> None:
        self.factors = factors
        super().__init__(f"MFA required: {len(factors)} factor(s) available")


class SessionExpiredError(AuthenticationError):
    """Token expired, re-auth needed."""


class AuthServiceError(EisenbergError):
    """Arlo's /api/auth answered with an error that is no verdict.

    Any JSON error code other than 401, the one answer Arlo gives for
    rejected credentials and the only one pyaarlo does not retry: a server
    fault, not a ruling on the password. Like TransientAPIError it is
    deliberately NOT under AuthenticationError, so a passing fault does not
    tear the config entry down into a reauth.
    """


class RateLimitedError(EisenbergError):
    """Arlo is rate-limiting requests. Back off and retry later."""


class TransientAPIError(EisenbergError):
    """Arlo's edge answered with something that is not an Arlo response.

    A WAF block page, a gateway error, a truncated or proxy-mangled body:
    the request never reached the API, so the answer carries no verdict
    about credentials, session validity or device state. Deliberately NOT
    under AuthenticationError — classifying an HTML 403 as an auth failure
    is what turns a passing squall into a torn-down config entry (#32).
    Callers should log it and retry on their next cycle.
    """


class APIError(EisenbergError):
    """Arlo API returned an error response."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"Arlo API error {code}: {message}")


class MQTTConnectionError(EisenbergError):
    """Failed to connect or maintain MQTT WebSocket connection."""


class MQTTAuthError(MQTTConnectionError):
    """The broker refused the session: CONNACK 4 or 5.

    The MQTT password is the Arlo token, so this is Arlo's broker answering
    the same thing a 2015 answers on REST: the token is no longer valid.
    """

    def __init__(self, return_code: int) -> None:
        self.return_code = return_code
        super().__init__(f"MQTT broker refused the token (CONNACK rc={return_code})")
