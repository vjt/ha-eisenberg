"""Constants for the Eisenberg integration."""

import aiohttp

from eisenberg import APIError, AuthServiceError, TransientAPIError

DOMAIN = "eisenberg"

CONF_DEVICE_ID = "device_id"
CONF_TRUST_COOKIE = "trust_cookie"
CONF_MEDIA_DIR = "media_dir"
CONF_DETECTION_TIMEOUT = "detection_timeout"
CONF_MEDIA_RETENTION_DAYS = "media_retention_days"
CONF_FFMPEG_STREAM = "ffmpeg_stream"

# The only cookie worth persisting. Arlo's responses also carry transient
# session cookies (__cf_bm, AWSALB, AWSALBCORS, JSESSIONID) which expire fast
# and are worse than useless in the config entry: storing them as "the trust
# cookie" is what overwrote the real one (#37). Every reader and writer of
# CONF_TRUST_COOKIE must agree on this prefix, so it lives here rather than
# being spelled out at each site.
TRUST_COOKIE_PREFIX = "browser_trust_"

DEFAULT_DETECTION_TIMEOUT = 30
# Arlo reports a doorbell press but never its release; the "Doorbell pressed"
# binary sensor turns itself off again after this many seconds.
DOORBELL_PRESS_RESET_SECONDS = 10
# Event type fired by the doorbell event entity on every press.
DOORBELL_EVENT_RING = "ring"
DEFAULT_MEDIA_RETENTION_DAYS = 14
# Default off: go2rtc reads Arlo's rtsps natively (in-process, HEVC
# passthrough, smooth). Opt in only where go2rtc's native RTSP client
# can't read the stream (black live view, issue #23) — then we route the
# source through ffmpeg, which reads Arlo's TLS stream correctly at the
# cost of an extra remux hop. See EisenbergCamera.stream_source.
DEFAULT_FFMPEG_STREAM = False

EVENT_MEDIA = "eisenberg_media"

# What a login, the device discovery or a config-flow step can fail with when
# Arlo could not be reached or answered without a verdict on the credentials:
# DNS not up yet at boot, a dropped connection, a timeout, the WAF block page
# (#32), an Arlo-side error. Each of these is retried; none of them is a
# reason to ask the user to re-authenticate.
ARLO_UNREACHABLE: tuple[type[Exception], ...] = (
    TransientAPIError,
    AuthServiceError,
    APIError,
    aiohttp.ClientError,
    TimeoutError,
)

# unique_id suffixes (after "<device_id>_") of the entities a chime gets.
# Up to 0.9.4 a chime was set up as a camera; anything else of its in the
# entity registry is a leftover from then and is removed at setup.
CHIME_UNIQUE_ID_SUFFIXES = frozenset({"signal", "basestation_connectivity", "siren"})
