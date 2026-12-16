# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Unreleased

### Added

- **When and how the camera tile's image was taken** (#50). Each camera has
  the attributes `last_image_timestamp` and `last_image_source`
  (`snapshot`, `motion` or `stream`). Motion thumbnails carry Arlo's own
  capture time; snapshots and stream frames the time they arrived. They
  work with media archival off as well, and with it on an image restored
  from the archive keeps its time and source.
- **`eisenberg.refresh_preview`** (#50): refresh the tile from one frame of
  the live stream, also in standby, where Arlo refuses snapshots. The
  camera is awake for a few seconds; the action gives up after 30.

## 0.9.4 — 2026-12-10

### Fixed

- **Motion events were dropped while a custom mode was active.** A motion
  notification names the running mode the same way the mode-change
  notification does, as the custom mode's key, but it was checked against
  the three standard modes only. It failed to parse, so the Person, Vehicle
  and Animal sensors never fired, no clip or thumbnail was archived and no
  `eisenberg_media` event was sent for as long as the custom mode ran.
- **Setup gave up for good when Arlo could not be reached at boot.** A
  network error (DNS not up yet, a dropped connection, a timeout) during the
  login, or any failure of the device discovery, left the integration in
  "Failed to set up" until it was reloaded by hand. Home Assistant now
  retries the setup on its own.
- **A server error or a rate limit during the token refresh no longer asks
  for re-authentication.** Only Arlo's answer for rejected credentials (401)
  counts as a verdict on them now; any other login error, and a rate limit,
  is retried at the next health check. Asking for a reauth also stopped the
  health check until the user acted, and with it the token refresh, the MQTT
  reconnect and the base-station renewal.
- **Re-authentication and setup dialogs survive a passing network error.**
  Past the first step, a network error or Arlo's block page ended the dialog
  with "Unknown error occurred", and in the middle of the verification the
  user had to start over and get a new push or code. The step now shows
  "Cannot connect to Arlo servers" and can be submitted again. A dialog
  closed halfway through also no longer leaves its connection open.
- **A session killed by Arlo is replaced at once, not up to 90 minutes
  later.** When Arlo invalidates the session (typically after a login
  elsewhere), the one-minute base-station renewal, the device refresh, the
  MQTT reconnect and the SSE supplement kept presenting the dead token, and
  only an entity command or the token's age led to a new login.
  Meanwhile every base station showed as disconnected and its registration
  lapsed. All of them now log in again once, the same way entity commands
  do, and the renewal pauses while the user is asked to re-authenticate.
- **Concurrent requests share one re-login.** Opening several cameras right
  after a session was killed started one full login per camera, the burst
  of logins that can get an account rate-limited.
- **Entities go unavailable when the event stream is down for good, and
  catch up when it comes back.** A broker that stayed unreachable after the
  quick reconnect attempts left every entity "available" with frozen state,
  which for a camera reads as "all quiet". Entities now turn unavailable
  once those attempts are spent, and while a health check cannot reconnect.
  After any reconnect the security mode, the base-station state and the
  device properties are read again, so a mode changed in the Arlo app
  during the gap no longer stays wrong in the mode select until the next
  change.
- **A stalled MQTT handshake no longer freezes the integration.** The
  connect waited forever for the broker's answer. A connection that died
  mid-handshake hung setup, or stopped the health check and every later
  reconnect for good. The broker now gets 90 seconds, the same limit as
  for a connected stream.
- **The event stream no longer dies silently.** An unexpected error while
  reading it ended the reader without a word, and the integration stayed
  deaf until reloaded. It now reconnects, and a single malformed message is
  dropped on its own.
- **Unloading no longer fails on a connection the broker already dropped**,
  and every teardown step runs even if one fails, so the HTTP session is
  always closed.
- **Media downloads no longer hold up every other event.** On each motion
  event the clip and the thumbnail were downloaded before the Person,
  Vehicle and Animal sensors turned on, and the event stream read nothing
  else meanwhile: another camera's motion, a doorbell press or a mode change
  waited for the download, up to five minutes when Arlo's storage was slow.
  The sensors now update at once, and the downloads (snapshots included)
  run in the background, in order for each camera. `eisenberg_media` still
  fires once the archive is written.

## 0.9.3 — 2026-11-20

### Fixed

- **A second Arlo account lost its security-mode select.** Each Arlo account
  is its own config entry, but a single-location account's select had the
  fixed unique ID `eisenberg_security_mode`, so the second account's select
  was dropped ("Platform eisenberg does not generate unique IDs"). Every
  select's unique ID is now scoped by its location, and the existing select is
  migrated in place: same entity ID, history and automations (#43).

## 0.9.2 — 2026-11-20

### Fixed

- **"Base station … confirmed our event subscription" no longer claims
  another client's subscription.** Every client's registration is
  acknowledged on the same topic, and while the official Arlo app is open its
  own arrives every ~20 seconds; all of them were logged as ours, which made a
  lapsed registration of ours look alive in debug logs. The line now names
  the other subscriber (#46).

## 0.9.1 — 2026-11-20

### Fixed

- **Snapshots behind a base station were lost most of the time.** A base
  station publishes to the integration only while it holds its event
  registration, and the registration lapses within about two minutes; it was
  renewed only every 25–30 minutes. On a VMB4000 a snapshot request was
  answered 34 s and 92 s after a renewal and never from 161 s on, so for
  roughly 28 minutes out of every 30 the button was accepted and no picture
  came. The registration is now renewed every 60 seconds, as pyaarlo does.
  Motion, battery and signal never depended on it, which is why nothing else
  looked broken (#45).

## 0.9.0 — 2026-11-19

### Added

- **Doorbell button presses.** A video doorbell reports a press as
  `buttonPressed: true` in its state frame; it used to be logged and dropped,
  leaving doorbells with only camera entities. Each doorbell now gets an
  event entity *Doorbell* (device class `doorbell`, event type `ring`) and a
  binary sensor *Doorbell pressed* that turns off again after 10 seconds,
  since Arlo never reports the release.
  Contributed by @yannick80 (#44).

### Changed

- **New integration icon:** a crop of the repository's cover image (the skater
  on the rail) instead of the old aperture-and-hub drawing, so the integration
  looks the same in Home Assistant as on GitHub.

## 0.8.1 — 2026-11-17

### Fixed

- **VMB4000 base stations listed by Arlo only as their siren** (`deviceType:
  "siren"`, modelId `VMB4000-siren`) are recognised as base stations again.
  They used to become a camera of their own, were never registered with, and
  sent nothing: no snapshots, battery or signal for the cameras behind them.
  Any `VMB` model is now a base station whatever its device type (#42).
- **Battery, signal and camera on/off behind a VMB4000.** The base's
  `devices` reply nests each device's values under `properties`; both the
  nested and the flat shape are read now (#42).
- "Base station reported state for N device(s)" counts only the devices
  whose state was actually stored.

## 0.8.0 — 2026-11-11

### Changed

- **Breaking: the `eisenberg_media` event no longer carries `content_url` and
  `thumbnail_url`.** They were Arlo's presigned links: anyone holding one could
  fetch the recording without credentials until it expired, and every event is
  stored in the recorder database. The event now names the archived copies
  instead: `content_file` and `thumbnail_file` (paths), `content_media_id` and
  `thumbnail_media_id` (media source ids), all `null` when archival is off or
  the download failed. `device_id`, `category`, `categories`, `duration` and
  `timestamp` are unchanged. Automations that read the old fields need
  updating. Raised in the HACS review (hacs/default#13515).

### Security

- **No Arlo media or stream link reaches the log any more.** A failed archive
  download, a failed camera image fetch and every logged MQTT, SSE or
  `start_stream` payload used to print the presigned URL; they now log the
  device and the media type, and payload dumps show `<redacted>` in place of
  every link. Logs are shared in bug reports.

## 0.7.2 — 2026-11-06

Version alignment only: no change to the integration's behaviour. The
`pyeisenberg` library is published at 0.7.2 and the integration now requires
it, so the library, the integration and the release all carry the same
version again.

## 0.7.1 — 2026-11-06

Packaging only: no change to the integration's behaviour. The `pyeisenberg`
library is unchanged and stays at 0.7.0 on PyPI.

### Added

- **HACS and hassfest validation workflows** (`.github/workflows/validate.yaml`,
  `.github/workflows/hassfest.yaml`), run on every push, pull request and
  nightly, as required for the HACS default repository list (the catalog the
  Home Assistant Marketplace reads).
- **Integration category** `security_safety.cameras` in `manifest.json`, used by
  the Marketplace catalog.

### Removed

- **Unused state translations for the security mode select.** No entity
  pointed at them (the select has no translation key), and their camelCase
  keys (`armAway`, `armHome`) fail hassfest. The select shows the same states
  as before.

## 0.7.0 — 2026-11-04

### Added

- **Arlo All-in-One Sensors (MS1001) as contact sensors.** Each one gets a
  Contact binary sensor (on when open) and a Battery sensor, fed by the
  sensor's own `contactState`, over MQTT or Arlo's event stream, whichever
  delivers it on your account.

### Fixed

- **MS1001 sensors no longer show up as cameras.** They used to get stream,
  motion, AI detection, siren and camera switch entities that could never
  work. Those entities are gone after updating; remove them if HA keeps them
  as unavailable.

## 0.6.3 — 2026-10-28

### Fixed

- **Login no longer fails with "Cannot connect" when Arlo asks for MFA (#40).**
  Arlo's factor list also includes your trusted browsers, and their unknown
  type crashed the login. They are now left out of the factor picker. This
  bites anyone set up while Arlo had MFA switched off (0.5.x): those entries
  saved no trust cookie, so the next login goes through full MFA.

## 0.6.2 — 2026-10-28

### Fixed

- **Camera on/off switch now appears for cameras on a base station (#39).**
  Base-station accounts (e.g. VMB4000) report no camera properties at
  startup, so the switch was never created. It now is; its state shows as
  unknown until the camera first reports its on/off state.
- **Per-location security mode selects attach to a device in their own
  location (#39).** On multi-location accounts every select was attached to
  the first device, because Arlo prefixes gateway ids with the owner id.

## 0.6.1 — 2026-10-26

### Fixed

- **Gen2 doorbell Motion is no longer missed intermittently (#38).** Arlo's
  event stream sends nothing while idle, so its read timeout fired every
  five minutes; 0.5.2 treated that as a failure and waited up to five minutes
  before reconnecting, missing any motion in between, and logged
  `SSE event stream failed: Timeout on reading data from socket` each time.
  The stream now reconnects immediately and quietly after an idle timeout;
  only genuine failures back off.

## 0.6.0 — 2026-10-26

### Added

- **Custom modes in the security mode select (#39).** Modes you create in the
  Arlo app now appear after Arm Away, Arm Home and Standby, show as the
  current option when active, and can be selected from Home Assistant. The
  list follows the app live: create, rename or delete a mode and the select
  updates. Arlo's nameless `armed`/`disarmed` modes, carried over when an
  account is migrated to custom modes, are not offered.
- **Per-camera on/off switch (#39).** Cameras that support Arlo's privacy
  mode get a "Camera" switch: off turns the camera off, on brings it back.

### Fixed

- **Picking a custom mode in the Arlo app no longer leaves the select stuck
  (#39).** The mode event failed to parse (`Failed to parse active mode`) and
  the select kept showing the previous mode.

## 0.5.2 — 2026-10-22

### Fixed

- **Gen2 video doorbells get instant Motion again on restricted accounts (#38).**
  A Gen2 doorbell (AVD3001A) on direct WiFi publishes its instant
  `motionDetected` under the `cameras/<id>` resource, but declares only
  `doorbells/<id>/#` in its `allowedMqttTopics`. On accounts where Arlo's
  broker refuses the broad `d/{xCloudId}/out/#` wildcard nothing covered that
  topic, so Motion only caught up ~20 s later with the AI "Person" event.

  Doorbells now also subscribe to `cameras/<id>/#` explicitly. If the broker
  refuses that too, the integration opens Arlo's server-sent event stream —
  the channel AArlo/pyaarlo uses — and takes from it only the device resources
  MQTT cannot deliver, feeding them through the same handlers. Accounts whose
  broker grants everything (most of them) never open it. The startup log says
  which way it went: `MQTT doorbell <name> camera topic … = GRANTED|REFUSED`,
  and `receiving them over SSE instead` when the supplement is in use.

## 0.5.1 — 2026-10-06

### Fixed

- **Reauthenticating no longer throws away the browser trust cookie (#37).**
  The config flow's cookie serializer kept every cookie in the jar, not just
  the `browser_trust_` one, and the reauth/reconfigure step wrote that list
  over the stored cookie unconditionally. So a reauth persisted Arlo's
  transient session cookies — `__cf_bm`, `AWSALB`, `AWSALBCORS`, `JSESSIONID`,
  the exact ones the coordinator's restore code has always been careful to skip
  — and lost the one cookie that matters.

  Harmless while Arlo has MFA disabled service-side, because nothing issues a
  trust cookie in that state and nothing needs one. It stops being harmless the
  moment Arlo turns MFA back on: anyone who reauthenticated in between would
  have faced a full factor challenge, having silently lost the cookie that
  exists to prevent exactly that.

  The serializer now keeps only trust cookies, and the reauth step leaves a
  stored cookie alone when the new login minted none — the same guard the
  coordinator's own save path has always had. The prefix those three places
  agree on now lives in one constant instead of being spelled out at each site.

  Found by driving the setup and reauth flows end to end against a live Home
  Assistant rather than trusting that 0.5.0's login fix was the whole story.

## 0.5.0 — 2026-10-06

### Fixed

- **Login after Arlo disabled MFA service-wide (#37).** On 2026-10-06 Arlo
  turned two-step verification off across the service — the 2FA settings
  disappeared from the Arlo Secure app and from my.arlo.com, and every
  integration that authenticates the way this one does stopped working within
  the hour. `POST /api/auth` still answers `200` and still says
  `authCompleted: false`, but it now carries a new field, `MFA_State:
  DISABLED`, and both `getFactorId` and `getFactors` answer
  `9306 "Mfa disabled by service"`. There is no second factor left to satisfy
  and no browser-trust factor to mint, so the old flow could only fail:
  `Authentication failed while fetching eisenberg data: getFactors failed: 9306`.

  The access token `/api/auth` already issues in that state is fully usable —
  verified live against `session/v3` and the device list before any code was
  written. `login()` now recognises `MFA_State: DISABLED` and completes on that
  token, skipping the MFA endpoints entirely. `_establish_session()` still runs,
  so a token Arlo would not honour fails loudly there rather than being trusted
  blind.

  An `MFA_State` we have not seen — including Arlo re-enabling it — falls
  through to the existing factor-discovery flow rather than being read as
  "disabled", and the field is deliberately not parsed into an enum: a value we
  failed to predict must not crash the one call that gets us back in.

  Thanks to @hjwirken-rgb, who spotted that the 2FA settings had vanished from
  both the app and my.arlo.com and said so in the report — that was the clue
  that this was a service-side change and not a broken account — and to
  @AlexDevsTheWeb and @rddyck for confirming it inside the hour on their own
  installs.

### Changed

- **A failed `getFactors` now quotes Arlo's message, not just its error code.**
  Three reporters filed `getFactors failed: 9306` within hours of each other and
  the bare number explained nothing; `Mfa disabled by service` explains it.

## 0.4.10 — 2026-09-30

### Fixed

- **Live view on a camera that has a base station (#24).** `startStream` was
  addressed to the camera's own id. Arlo routes per-device commands through the
  controlling gateway, so a camera with a `parentId` was rejected with
  `2217 The device does not exist.` — the same class of refusal as the `4006`
  that #16 fixed for snapshots, siren and spotlight, on the one call that change
  missed. The request now targets the base station, exactly like every other
  per-device command and like pyaarlo, which has always addressed the parent
  here. The camera remains the subject of the request: `resource` and `cameraId`
  still carry its id, only the addressee moves. Base-less cameras are their own
  gateway, so nothing changes for them.

  Found by reading @eldbollen's log against @DirkWeber1972's, the second
  unrelated account to hit it — and it was visible only because 0.4.9 had
  started logging the outgoing request. I had ruled this cause out on 0.4.9 on
  the grounds that the reporter's other ten cameras streamed through the
  identical path; he had never said that, I inferred it from his silence.

## 0.4.9 — 2026-09-21

### Added

- **The device list and every startStream attempt are now logged at DEBUG
  (#24).** A camera that Arlo's own app streams fine has been rejected by
  `startStream` with `2217 The device does not exist.` — for a device id the
  REST device list had enumerated as a valid camera moments earlier. The
  exception carried Arlo's answer but not our question, and the device
  enumeration was logged at no level at all, so a reporter's debug log could
  not say which id Arlo was rejecting: the addressee, the resource, or the
  xCloudId routing the request.

  `get_devices()` now logs, per device, every field that decides how a
  per-device command is addressed — `modelId`, `deviceType`, `parentId`,
  `xCloudId`, the count of declared MQTT topics and the `properties` block.
  `start_stream()` logs the outgoing envelope together with the xCloudId
  header and the resolved parent id, then the raw reply. No behaviour change:
  the routing is untouched, because on the affected account ten other cameras
  stream through the identical code path. This is the evidence that was
  missing, not a guess at the fix.

## 0.4.8 — 2026-09-19

### Fixed

- **The icon is now where Home Assistant actually reads it (#36).** 0.4.7 put it
  at `brand/` in the repo root and said it would only appear once the PNGs were
  merged into `home-assistant/brands`. That was wrong on both counts. Since
  Home Assistant 2026.3 a custom integration serves brand images straight out of
  its own `custom_components/<domain>/brand/` directory, and those take priority
  over the brands CDN; `home-assistant/brands` no longer accepts icons for
  custom integrations at all. The assets moved to
  `custom_components/eisenberg/brand/`, which ships with the integration, so the
  icon appears on upgrade with nothing else to do. Thanks to @pallemannen, who
  asked for that exact path in the first place and corrected the claim.

## 0.4.7 — 2026-09-19

### Added

- **A brand icon (#36).** A camera iris at the hub with three cameras wired into
  it — one event stream fanning out to every camera on the account. Authored as
  SVG under `brand/`, with 256 and 512 PNGs rendered from it. No functional
  change: Home Assistant resolves integration logos from
  `brands.home-assistant.io`, so the icon only becomes visible once those PNGs
  are merged into `home-assistant/brands`. `brand/README.md` records the render
  command and why the files do nothing on their own.

## 0.4.6 — 2026-09-17

### Fixed

- **The periodic health check is no longer starved by MQTT traffic.** Home
  Assistant's `async_set_updated_data` is documented "notify listeners and
  *reset refresh interval*", and every MQTT frame called it — so the 30-minute
  check only ever ran after 30 minutes of total MQTT silence, and on an account
  with any traffic a base-station heartbeat alone deferred it indefinitely.
  Everything on that tick starved with it: the token refresh, the base-station
  subscription renewal, the media prune, the MQTT reconnect. Pushes now notify
  the entities without touching the schedule. Reported as an aside in #35 — a
  token refresh measured at 5,845s against a documented worst case of 90
  minutes — which turned out to be the reason the token in that same report had
  expired at all.
- **An authentication failure found outside the health check now asks for
  re-authentication (#35).** When Arlo rejected the session during a stream
  request and the silent re-login failed too, the error reached
  `camera.stream_source`, which catches everything and returns `None`. The
  entry went on reporting `loaded`, the user was never told the account needed
  them, and 72 stream rejections were logged in ten minutes — each one spending
  another login attempt, which is the retry loop that gets an Arlo account
  locked out. A dead session now starts the reauth flow from the one place
  every Arlo call passes through, and blocks further calls until a login
  succeeds, so the storm cannot happen from any caller. A WAF refusal still
  does not count as an auth verdict: it says nothing about the credentials.
- **A login response without a `meta` block no longer crashes with
  `KeyError` (#35).** The crash came from inside the client's own rate-limit
  check, so a probable rate limit or block page surfaced as "Failed to set up"
  and, in the reauth dialog, as "Unknown error occurred" — no reason to wait,
  and every retry another login attempt. 0.4.2 typed the case where the body is
  not JSON at all; this is the same boundary one layer in, and the hole named in
  that issue's own reply. Valid JSON of an unexpected shape is now the same
  typed, transient error, quoting the endpoint and what came back.

## 0.4.5 — 2026-09-16

### Fixed

- **A live view that fails no longer breaks every later one until a restart.**
  0.4.3 dropped the dead `Stream` when Arlo ended a session, but that hinged on
  a streaming-to-idle transition, and a stream that never starts never sends
  one — so the `Stream` built around the failed URL survived and Home Assistant
  handed that same object, source and all, to every later viewer. The fix
  closed the common case and left the failure case wearing it. A `Stream` is
  now refused at the one door every viewer comes through, `async_create_stream`,
  whenever it belongs to a session that is over: Arlo no longer reports the
  stream running, and the egress URL it was built around is older than the
  reuse window. A live view in progress is never torn down, and the pair of
  requests the frontend fires when live view opens still share one stream.

## 0.4.4 — 2026-09-16

### Fixed

- **A finished live view no longer freezes the camera tile on its last keyframe
  (#34).** `async_camera_image` preferred a keyframe from HA's stream worker
  whenever a `Stream` object existed — but one is built on the first live view
  and outlives the session, so "a stream exists" was never evidence that it was
  producing frames. Long after the session ended the tile kept serving whatever
  the converter had decoded last: a daylight frame at 20:01 while the
  neighbouring cameras were on night infrared, one of them 69 minutes old, with
  a newer snapshot already in the archive. The stale keyframe was then written
  over the fresher bytes in the coordinator's cache, so the snapshot was lost to
  every later reader too. The keyframe is now used only while Arlo reports the
  stream actually running; the final frame of a session still reaches the tile,
  via the path that already saves it on the streaming-to-idle transition.
- **Refreshing the tile no longer reopens a retired stream URL.**
  `Stream.async_get_image` calls `await self.start()`, which respawns the worker
  thread against the source the Stream was built with. Consulting a finished
  stream therefore reopened an Arlo egress URL that had died with its session —
  on every tile poll, once per camera — producing exactly the camera wake-ups
  and restart-backoff loops 0.4.3 was released to stop. Nothing calls into a
  stream that is not running any more.

## 0.4.3 — 2026-08-24

### Fixed

- **Home Assistant no longer wakes every camera each time it starts.** When a
  camera entity is added, HA calls `stream_source()` from
  `async_refresh_providers()` purely to read the URL's scheme and decide whether
  go2rtc can serve the camera. Answering that for real asked Arlo to start a
  live stream: the LED came on, the camera streamed for ~30s with nobody
  watching, and a clip landed in the Arlo library — on every restart, every
  reload and every options change, once per camera. The probe is now answered
  from the scheme alone, with Arlo untouched; a real viewer still gets a real
  stream.
- **Opening live view no longer asks Arlo for two streams at once.** The
  frontend starts the WebRTC offer and the HLS fallback within milliseconds of
  each other, so both reached `startStream`. Arlo refuses the second with 4006
  ("Invalid camera activity state change"), which killed whichever path drew
  it — usually WebRTC, leaving live view on the slower fallback. The call is now
  serialised per camera and its URL is reused for 10s, so the pair shares one
  stream.
- **A failed live view no longer breaks every later one until a restart.**
  Arlo's egress URL dies with the stream, but HA keeps the `Stream` object and
  the source it was built with, handing the same one to every later viewer —
  whose worker then retried a dead URL on a growing backoff while the player sat
  at 0:00 forever. The Stream is now stopped and dropped once Arlo ends the
  session, after the final keyframe is saved for the dashboard tile, so the next
  viewer gets a Stream built around a fresh URL.
- **The `ffmpeg_stream` option no longer costs you the HLS fallback.** The
  `ffmpeg:` prefix is go2rtc source syntax, but `stream_source()` handed it to
  every caller — including Home Assistant's own stream component, whose PyAV
  worker opens the URL itself and cannot parse it. An install that turned the
  option on to get a working go2rtc view was left with a dead fallback: the
  player sat at 0:00 while the worker retried a URL it could never read. The
  prefix is now applied per caller, so go2rtc gets the ffmpeg source and the
  HLS path gets the bare one. On a box where go2rtc's native RTSP client
  refuses Arlo ("RTSP wrong input"), that combination is the difference between
  a live view that errors and one that plays.
- **The provider probe can no longer hand its placeholder URL to a real
  viewer.** The probe holds its flag across an await — Home Assistant asks
  go2rtc for its supported schemes — and live view opened inside that window
  was served the placeholder instead of a stream, building a player around a
  host that does not resolve. The flag is now per-task, like the one deciding
  the `ffmpeg:` prefix.
- **The reused stream URL is dropped when Arlo ends the session.** The 10s
  reuse window outlived the stream it was cached from, so a viewer arriving
  just after a session ended was handed the retired egress URL and built a
  fresh player around it — the same dead-URL failure that dropping the Stream
  removes.

## 0.4.2 — 2026-08-22

### Fixed

- **A failed token refresh no longer leaves the event stream dead forever (#32).**
  The 30-minute health check ran the token refresh first and let anything that
  was not an auth verdict propagate, so the MQTT reconnect further down never
  ran. Arlo's WAF intermittently answers `ocapi-app.arlo.com/api/auth` with an
  HTML 403, which surfaced as `aiohttp.ContentTypeError` and matched none of the
  handled cases. With the socket down *and* the refresh failing, every tick
  aborted at step one and the integration stayed deaf until Home Assistant was
  restarted — natebrockert lost 42 hours of events to it. The health check's
  steps are independent maintenance and now behave that way: a refusal that is
  not a verdict on the credentials is logged, the current token is kept, and the
  reconnect still runs.
- **A dropped MQTT socket now reconnects in seconds, not at the next health tick.**
  Reconnection backs off 5s → 15s → 1m → 3m → 5m before handing back to the
  30-minute check, so an ordinary blip costs seconds of silence instead of half
  an hour. A late-unwinding stream can no longer clear the handle to the one
  that replaced it, and a failed connect at startup asks Home Assistant to retry
  setup rather than leaving the entry up and deaf.
- **Non-JSON replies from Arlo are named for what they are.** Both hosts sit
  behind a WAF; a block page, gateway error or truncated body now raises
  `TransientAPIError` carrying the endpoint, status, content type and a slice of
  the body, instead of leaking aiohttp's decode error. It is deliberately not an
  authentication error: a block page says nothing about the credentials, so it
  must never tear down a working config entry.

## 0.4.1 — 2026-08-07

### Fixed

- **The log no longer tells base-less accounts they have base stations (#29).**
  A line counting the account's distinct xCloudIds called them base stations and
  said so at WARNING — but a camera without a hub is its own gateway with its own
  xCloudId, so three ordinary cameras produced a warning announcing three base
  stations and asked the user to go and verify something that was never wrong. It
  now says gateways, names how many are actual base stations when there are any,
  and sits at INFO: spanning several gateways is the normal shape of both kinds of
  account.

## 0.4.0 — 2026-08-06

Base-stationed accounts have gone from unusable to working over 0.3.14–0.4.0 —
hub registration, child-state pull, repeated device-list reads, connectivity
routing, and now the fix that stops all of it from being thrown away moments
after it arrives. That is a different integration for those users than 0.3.13
was, so it gets a minor bump rather than a fifth patch.

### Fixed

- **Camera state updates no longer erase battery and signal (#24).** These frames
  are partial — a camera announcing `activityState: idle` sends that and nothing
  else — but they replaced the stored device state wholesale. On an account whose
  cameras sit behind a base station this is fatal: the hub's reply is the only
  place battery and signal ever come from (the REST device list returns an empty
  property block for every device there), and the first per-camera frame arriving
  a few hundred milliseconds later wiped it, before any entity had read it.
  Battery then stayed `unknown` indefinitely on most cameras. Partial state is now
  merged onto what is already known, as the device-list and hub paths already did.

### Changed

- Camera state frames are logged with their raw property block at DEBUG. The
  report that uncovered the bug above could not show what those frames carried:
  two parsed fields were logged and the payload discarded.

## 0.3.17 — 2026-07-26

### Fixed

- **Base-station connectivity no longer sits at `unknown` when the answer is
  already in the payload.** The device list reports a `connectionState` for each
  device, and since 0.3.16 the integration read and understood it — but stored it
  where the connectivity sensor does not look. On cameras that are their own
  gateway this left `binary_sensor.*_base_station_connectivity` reading `unknown`
  indefinitely, with the value present in every payload the whole time. It is now
  stored keyed by the device it describes, so a base station's entry resolves the
  cameras behind it and a base-less camera resolves itself.

## 0.3.16 — 2026-07-25

### Fixed

- **Battery is now read from the device list, repeatedly (#27).** With 0.3.15 the
  hub started talking and connectivity came alive, but battery stayed `unknown`:
  the request for the hub's stored device state drew no reply at all on a VMB5000,
  while every other request to the same hub was answered. Battery for these
  cameras lives in the REST device list instead — a list the integration read
  exactly once, at startup, and then never again, so a value the hub populates
  later could never arrive. It is now re-read on the periodic health check and
  once at startup after registering. Incoming state also merges rather than
  overwrites, so a block carrying only battery no longer wipes what was just
  received over MQTT.
- **The integration no longer asks base stations for a snapshot**, which earned
  an Arlo error 4000 ("Resource not found") on every startup. A base station is
  not a camera.
- **The base station's subscription acknowledgement is now understood** instead of
  being logged as an unhandled topic, and counts as proof the hub is reachable.
- **Startup no longer registers with each base station twice**, a second apart.
- Each device's properties block is logged when debug logging is on, so a camera
  whose battery never appears can be diagnosed from the payload itself.

## 0.3.15 — 2026-07-25

### Fixed

- **Base stations are now registered with before being asked anything (#27).**
  0.3.14 started asking hubs for their children's battery and connectivity, and
  got silence back: the request went out, Arlo accepted it, and nothing ever
  arrived. The missing half is that a base station publishes nothing at all to a
  session that has not registered with it — being granted the device topic is a
  subscription with Arlo's MQTT *broker*, not with the *hub*, so until the hub is
  told to send events our way it stays mute and every question goes unanswered.
  The integration now registers with each base station before asking it for
  anything, and renews that registration on the periodic health check, because it
  expires and a lapsed one silently stops all device reporting. The registration
  is also a round trip to the hub, so its outcome now feeds the base-station
  connectivity sensor directly. Accounts whose cameras are their own gateway
  register with nobody and are unaffected. Field-tested by @Kevinbull888.

## 0.3.14 — 2026-07-25

### Fixed

- **Battery and base-station connectivity no longer stay `unknown` on cameras
  behind a base station (#27).** Cameras that hang off a real base station
  (VMB5000 SmartHub and friends) keep their battery level, signal strength and
  connection state on the hub, and the hub reports them only when asked. The
  integration subscribed to the event stream and waited for a push that was
  never coming, so those entities sat at `unknown` forever — silently, with
  nothing in the log, because nothing was actually failing. Base stations are
  now asked for their children's state once the subscription is live, and the
  reply feeds the battery, signal and connectivity entities. Cameras that are
  their own gateway already report this over REST and are unaffected. Reported
  with a debug log that pinned it down by @Kevinbull888.

## 0.3.13 — 2026-07-23

### Fixed

- **On-demand snapshots now work on cameras that answer on
  `lastImageSnapshotAvailable` (#26).** Arlo delivers a requested snapshot on one
  of two MQTT topics depending on the model, and only one of them was subscribed.
  On the models that use the other one the reply fell through as an unhandled
  topic: the request succeeded and Arlo delivered the image, but the URL was never
  recorded, the bytes were never cached or archived, and the camera tile never
  refreshed — so both the `eisenberg.snapshot` service and the snapshot button
  looked like they did nothing. Both topics are now handled, for cameras and
  doorbells alike, and share one cache/archive path. Reported with a reproduction
  log and a working local patch by @torselden.

## 0.3.12 — 2026-07-17

### Fixed

- **Base stations no longer appear as bogus cameras (#24).** Arlo's device list
  returns base stations alongside cameras. The integration created a camera (and
  motion/detection/battery/snapshot/siren/spotlight) entity for *every* device,
  so a base station — which has no stream of its own — became a dead camera whose
  live view failed on every open (`Failed to start stream for <baseId>`, recurring
  in the log). Device type is now honoured: base stations (`basestation` /
  `arlobridge` / `hub`) are kept as gateways for security-mode, connectivity and
  MQTT, but no longer get camera or per-camera sensor entities. Accounts without a
  separate base station (the camera is its own base) are unaffected. The startup
  log now records each device's type and any base stations excluded.

## 0.3.11 — 2026-07-16

### Changed

- **MQTT subscription refusals no longer log at WARNING (#15).** On grantee/shared
  and multi-base accounts the broker refuses the broad `d/{xCloudId}/out/#`
  wildcard the guest doesn't own — expected and harmless, since each device's own
  `allowedMqttTopics` carry its events regardless. These partial refusals spammed
  the log at WARNING on every startup (6+ lines on large accounts), reading as a
  fault when nothing is wrong. They're now DEBUG — still reachable via the
  integration's "Enable debug logging" toggle when you want the granted/refused
  breakdown. A *total* refusal (the genuine "no events will arrive" failure) still
  logs at ERROR.

## 0.3.10 — 2026-07-16

### Fixed

- **Options flow forced local media storage on just to reach the ffmpeg toggle
  (#23).** The options form (Settings → Devices & Services → Eisenberg →
  Configure) keyed its "Disabled" media-storage choice as the empty string,
  which Home Assistant's form treats as an unset `Required` field — so the form
  refused to submit unless a real storage directory was picked, coupling two
  unrelated settings and blocking access to the new **Route live stream through
  ffmpeg** toggle. The options flow now uses the same non-empty `__disabled__`
  sentinel as the setup flow, shared through one helper so the two can't drift
  again; archival can be left disabled and the ffmpeg toggle set on its own.
  First test coverage of the options flow.

## 0.3.9 — 2026-07-15

### Added

- **Opt-in ffmpeg live streaming for cameras go2rtc can't read natively (#23).**
  On the 2K Essential XL 2nd-gen (VMC3052A), Home Assistant's bundled go2rtc
  can't read Arlo's RTSP stream with its native client ("RTSP wrong input" /
  "RTP header size insufficient") — the failed read tears down Arlo's
  single-use stream session and the live view stays black. A new **Route live
  stream through ffmpeg** option (Settings → Devices & Services → Eisenberg →
  Configure) routes the source through ffmpeg — the tolerant reader every
  mature Arlo integration uses — which handles the stream correctly. Off by
  default: cameras go2rtc already reads natively (e.g. the 1080p VMC2052A) keep
  the leaner, smoother native path unchanged (no video transcode either way).
  Enable it only if your live view is black.

## 0.3.8 — 2026-07-13

### Fixed

- **Security mode set silently no-ops on shared-device accounts (#21).** When
  a base station is shared to your account from another Arlo account, its
  devices live under `sharedLocations` in the locations API — a sibling of
  `userLocations` we were ignoring. Mode set/get landed on your own (empty,
  device-less) default location: the cloud returned `success: True` and the
  select flipped, but the physical base never changed (the Arlo app still
  showed the old mode). `get_locations` now unions owned **and** shared
  locations, and the coordinator resolves each device to the location that
  actually gateways it, so mode commands reach the real base. (If the owner
  grants you only view access, the command now fails loudly instead of
  pretending to succeed.)
- **Duplicate entities / "does not generate unique IDs" on base stations with
  a built-in siren (#21).** Arlo returns such a base as two device records
  sharing one deviceId (the siren twin's modelId suffixed `-siren`), so every
  entity collided on `{deviceId}_*` and Home Assistant dropped half of them.
  Discovery now collapses the twin into a single device (the siren switch
  still works — it targets the deviceId either way).

## 0.3.7 — 2026-07-09

### Added

- **Manual snapshot button (#8).** Each camera now exposes a
  `button.<camera>_snapshot` entity. Pressing it asks Arlo for a fresh
  full-frame snapshot; the image arrives over MQTT and refreshes the camera
  tile, exactly like motion-triggered snapshots. Handy for automations that
  feed a still to an AI/image-analysis step. The standby-guard (Arlo refuses
  cloud snapshots while disarmed → error 4006) and session-retry now live on
  the coordinator, shared by the button and the existing `eisenberg.snapshot`
  service. Verified live end-to-end on HAOS.

## 0.3.6 — 2026-06-28

### Fixed

- **Snapshot 4006 on base-stationed accounts (#16).** Per-device commands
  (snapshot, spotlight, siren) were addressed to the camera id. Arlo routes
  device commands through the controlling base station, so on accounts where
  a camera lives under a real base station (`parentId != deviceId`) the base
  rejected the `→ fullFrameSnapshot` transition with "Invalid camera activity
  state change" (4006) from a cold start. Commands now target the device's
  base station (its `parentId`, or its own id when base-less), and snapshots
  use Arlo's dedicated `fullFrameSnapshot` endpoint — mirroring pyaarlo. The
  0.3.5 per-location mode fix was necessary but not sufficient; this is the
  routing half. Base-less accounts (single camera = its own gateway) are
  unchanged.

## 0.3.5 — 2026-06-27

### Added

- **Per-location security modes (#16).** Modes, revisions and the
  security-mode select are tracked per Arlo location instead of a single
  global `locations[0]`. A device maps to its location via the location's
  `gatewayDeviceIds` (Arlo returns these as `{ownerId}_{deviceId}`; the
  resolver matches the suffix, mirroring pyaarlo). Snapshot gating and mode
  changes now respect each camera's own location. Multi-location accounts get
  one security-mode select per location; single-location accounts are
  unchanged (one select, original entity preserved). Fixes on-demand snapshots
  being rejected with error 4006 on multi-location accounts.
- **MQTT SUBACK observability (#15).** The coordinator logs a SUBACK summary —
  granted/refused counts, the refused topic filters, and the `u/{userId}/in/#`
  user-topic verdict — under the `custom_components.eisenberg` logger, so a
  standard "Enable debug logging" run surfaces it. Previously subscription
  grants were logged only on the `eisenberg.*` library logger, which the
  per-integration debug toggle cannot elevate, making partial broker refusals
  look like total failures.

### Fixed

- **MQTT WebSocket framing (#13).** Buffer inbound bytes and decode every MQTT
  packet per WebSocket frame, including the CONNACK/SUBACK handshake reads.
  Coalesced or split PUBLISHes (e.g. snapshot delivery) are no longer dropped.
- **Base station connectivity sensors (#14).** Resolve connectivity by the
  parent base station (`parentId`), falling back to the device's own id, so
  the `*_base_station_connectivity` sensors no longer stay `unknown` on
  accounts with real (separate) base stations.

## 0.3.4 — 2026-06-27

### Fixed

- **AI detection sensors no longer cross-fire across cameras.** The
  person/vehicle/animal binary sensors fired off stale events: HA
  broadcasts every coordinator update to all entities, and the last
  motion event per device stays in the coordinator forever, so any
  unrelated update from any camera re-triggered a sensor that had
  already auto-reset. On multi-camera setups one camera detecting a
  person lit up every other camera's "Person detected" sensor. Each
  sensor now tracks the key of the last event it acted on (`feedId`,
  falling back to `utcCreatedDate`) and ignores rebroadcasts of an
  already-handled event. Reported with a fix by @anthonytorretti (#11).

### Added

- Regression test for `DetectionSensor` event de-duplication — first
  test coverage of the HA integration layer.

## 0.3.3 — 2026-06-26

### Fixed

- **Doorbells now report state.** Video doorbells (e.g. FB1001A) publish
  on the `doorbells` MQTT resource, not `cameras` — only `cameras/+/is`
  was handled, so doorbell motion/battery/signal never updated. Added
  `doorbells/+/is`, `privacyZones/is` and snapshot handlers. Part of #10.

### Added

- **Subscribe to each device's declared `allowedMqttTopics`** on top of
  the `d/{xCloudId}/out/#` wildcards. Covers doorbells and base-less
  cameras whose events live under a topic root the wildcards miss.
- **SUBACK return codes are now checked.** A broker that refuses a topic
  filter (ACL) is logged at WARNING instead of failing silently — the
  likely cause of "entities never update" on some accounts.
- **More MQTT debug logging:** every received topic, and each device's
  `allowedMqttTopics` at startup. `manifest.json` now lists the
  `eisenberg` logger so HA's one-click debug toggle covers the library.

## 0.3.2 — 2026-06-19

### Fixed

- **Streaming, snapshot, spotlight and siren now work on every camera
  of a multi-base account, not just the first.** Each camera's xCloudId
  is its parent base station's, but every per-device REST call was sent
  with the *first* discovered device's xCloudId. On accounts whose
  cameras span multiple base stations (the standalone Essential cameras
  are each their own base), Arlo rejected the call for any other camera
  with `2217 — The device does not exist`, so live streaming never
  started (the camera entity reported "does not support play stream
  service"), and the siren and spotlight failed the same way.
  `get_devices()` now records each device's own xCloudId and per-device
  calls send the right one. Diagnosed and first patched by
  @anthonytorretti. Closes #7, finishes the streaming half of #2.

## 0.3.1 — 2026-05-13

### Fixed

- **Multi-base-station accounts no longer lose device state.** When an
  Arlo account spans more than one base station, each base has its own
  xCloudId — and we used to subscribe MQTT to only the first one we
  found. Battery, signal, connectivity, motion etc. for cameras on
  other bases never reached HA, leaving those entities stuck on
  `unknown`. `MQTTEventStream` now takes a list of xCloudIds and the
  coordinator computes the full set from the discovered devices.
  Closes #6.
- **Stale tokens now relogin instead of bubbling stack traces.** Arlo
  invalidates a token server-side as soon as the same account logs in
  somewhere else (typically the official Arlo app on a phone). The
  next REST call would come back with `{"error": "2015"}` and
  surfaced as a stack trace on mode change, or as a silent infinite
  spinner on live streaming. The client now raises `SessionExpiredError`
  distinctly for code 2015, and the coordinator runs every
  user-triggered call (snapshot, stream, mode change, siren,
  spotlight) through `call_with_session_retry`, which catches the
  error, relogins silently via the trust cookie, and retries once.
  Closes #2.

### Added

- More setup-time logging: device discovery now prints each camera's
  id, friendly name, model and xCloudId, plus a warning when more
  than one base station is in play. The silent-login start/complete
  is also logged so re-auth attempts are visible at INFO without
  needing `debug` on.

## 0.3.0 — 2026-05-13

### Added

- **Camera spotlight light entity.** Arlo cameras with an integrated
  spotlight (Essential XL HD and family) now expose a Home Assistant
  `light` entity with on/off and brightness control. HA's 0-255
  brightness maps to Arlo's 0-100 intensity. State is sourced from
  the MQTT device-properties dump on
  `cameras/{id}/privacyZones/is` plus any partial property update
  that carries a `spotlight` key. Closes #1.
- `SpotlightState` Pydantic model and `EisenbergClient.set_spotlight()`
  client method (resource `cameras/{id}`, same `notify` endpoint as
  the existing siren control).

## 0.2.0 — 2026-05-13

### Added

- **Multi-factor verification picker.** Arlo migrated its MFA backend
  to the PingOne SDK in early May 2026, and accounts can now have a
  mix of PUSH / EMAIL / SMS factors. The config flow discovers them
  via `GET /api/getFactors` (no side effect) and lets the user pick
  one. PUSH approves on phone; EMAIL/SMS shows an OTP-entry form.
  Single-factor accounts skip the picker. Closes #5 (push never
  arrived for users whose Arlo Secure app was outdated — they can
  now fall back to email/SMS).
- **Reconfigure step** on the integration card (Settings → Devices
  & Services → Eisenberg → ⋮ → Reconfigure). Re-runs the MFA picker
  on demand — no need to wait for trust-cookie expiry or trigger a
  reauth failure.

### Changed

- `PushApprovalRequired` → `MfaRequired(factors=[...])` exception.
  Carries the factor list so the caller can drive the picker.
- `EisenbergClient.start_push_login()` → `start_mfa(factor)`.
  `try_finish_auth(code, otp=None)` — pass `otp` for EMAIL/SMS,
  leave it out for PUSH polling.

## 0.1.3 — 2026-04-28

### Fixed

- Token-refresh threshold tightened from 90 min to 60 min. Arlo tokens
  live ~2 h; the coordinator polls every 30 min, and the previous 90
  min margin could land a refresh at +120 min in the worst-case
  alignment — exactly at token expiry. 60 min guarantees ≥30 min of
  headroom in any alignment.

## 0.1.2 — 2026-04-28

Hygiene release.

### Changed

- Test fixtures and design docs no longer carry the author's real
  Arlo device serial / xCloudId — replaced with synthetic well-formed
  values. Git history rewritten to scrub those identifiers from all
  prior commits before the repo went public. 0.1.0 / 0.1.1 tags and
  GitHub releases deleted as part of the rewrite. PyPI versions
  0.1.0 and 0.1.1 are clean (the published wheels never carried the
  test fixtures) but were superseded for version-numbering hygiene.

## 0.1.1 — 2026-04-28

Packaging-only fix.

### Fixed

- `pyproject.toml` was missing `readme = "README.md"`, so the PyPI
  project page rendered with no long description. 0.1.1 ships the
  same code as 0.1.0 plus the README inline on PyPI.

## 0.1.0 — 2026-04-28

First public release.

### Added

- Camera entity with snapshots, motion thumbnails and stream-keyframe
  caching. Tile survives HA restarts via on-disk archive and reseeds at
  boot. Sub-second live RTSPS streaming (forced TCP, ffmpeg low-delay).
- Binary sensors: motion (from MQTT `motionDetected`), AI-classified
  person/vehicle/animal detections, and base-station connectivity.
- Security mode select (armAway / armHome / standby) backed by Arlo's
  v3 location automation API with revision tracking and one-shot retry
  on revision conflict.
- Battery and signal-strength sensors. Siren switch.
- `eisenberg.snapshot` service for on-demand full-frame snapshots.
  Refuses with a clear error when the camera is in standby.
- Media archival to a configurable `media_dirs` location, with rolling
  retention (default 14 days, user-configurable 1–365).
- `eisenberg_media` HA event fired on motion detection with full
  metadata (categories, content URL, thumbnail URL, timestamp).

### Architecture

- Event-driven coordinator built on raw MQTT 3.1.1 over WebSocket — no
  polling, REST used only for commands and discovery.
- Form-driven push approval: each user click is a single `finishAuth`
  call, so the integration cannot rate-limit a user out by retrying.
- Trust cookie persisted to the config entry; silent re-login at every
  startup. Reauth flow re-uses stored credentials and only asks for a
  password if Arlo rejects the stored one.

### Tooling

- HACS metadata (`hacs.json`) and "Open in HACS" badge.
- pyright (strict on project sources), ruff lint + format, pytest with
  aioresponses; chained via `scripts/check.sh`.
- Deploy and release skills under `.claude/skills/`.
