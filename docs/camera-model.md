# Camera model (v2)

> **Status: preview. Phases 1 to 4 shipped in 0.8.0 (scoped apply, rejoin,
> shared sensor pipeline, assets, scene replays, transcoding on clocks);
> phase 5 (device features) is in progress: per-camera credentials are
> implemented, the rest is proposed.**
> The engine serves `version: 2` files,
> including cameras with several sensors and streams, camera clocks and
> pre-encoded renditions. `vcam config migrate` converts v1 files. `/api/v2`
> reads and changes cameras and scenes, with plans, admission reason codes and
> events, starts, stops or restarts one clock or one scene member, and applies
> changes by restarting only what they affect. The streams of a sensor outside
> a clock share one ffmpeg, clients can list and probe media files under
> configured roots, capture replays can join scenes, and streams on a clock can
> transcode or carry effects (see [Phases](#phases)). Everything else here is the
> target contract for the engine refactor and for clients such as the web UI.
> v1 configurations keep loading; see [Migration from v1](#migration-from-v1).

## Why a new model

v1 has one entity: a camera entry is one RTSP path fed by one source. A client
that wants to show a device with main and sub streams, or a device with several
channels, has to guess the grouping from names. `sync_group` also mixes two
ideas: keeping renditions of one camera aligned, and keeping different cameras
that film one scene aligned.

v2 models what VCAM emulates: IP cameras.

```mermaid
flowchart LR
  F["File"] --> S1
  L["Live RTSP/UDP"] --> S2
  subgraph C["Camera (device)"]
    S1["Sensor: visible"] --> M1["Stream: main"]
    S1 --> U1["Stream: sub"]
    S2["Sensor: thermal"] --> M2["Stream: main"]
  end
  SC["Scene"] -. shared clock .-> C
```

## Concepts

| Concept | Represents | Real-world equivalent |
| --- | --- | --- |
| **Camera** | A virtual device: identity, RTSP port, enablement, its sensors and streams | An IP camera or a video encoder |
| **Sensor** | One video input with its timeline (loop, offset, pacing) and image effects | An image sensor, lens or encoder input (ONVIF video source) |
| **Stream** | One published rendition of one sensor at one RTSP path | A stream profile such as main or sub (ONVIF media profile) |
| **Scene** | A shared looping timeline across file cameras and capture replays | Cameras filming the same space, recorded together and replayed in step |
| **Replay** | A byte-for-byte RTSP replay of a capture on its own listener | A recorded camera, wire-exact |

A sensor source is a file on the engine host or a live `rtsp://` / `udp://` URL.
A sensor with a live source is a **relay**.

## Sensors and streams in practice

A **sensor** is one piece of footage. A **stream** is one way of publishing it.
Streams of one sensor always show the same picture; different footage is
always a different sensor.

**Real devices.** A typical dome or bullet camera has one image sensor and
publishes the same picture twice: a *main* stream (for example 1920×1080 at a
high bitrate, for recording) and a *sub* stream (640×360 at a low bitrate, for
live grids and analytics). That is one sensor with two streams. A
dual-spectrum camera has a colour lens and a thermal lens in one housing, with
one IP address and one RTSP port, and each lens has its own main and sub
streams: one camera, two sensors. Multi-lens panoramic cameras and video
encoders with several analogue inputs follow the same pattern.

**Sensor IDs are free names.** VCAM does not inspect what the footage shows.
`visible` and `thermal` in the examples mean "first and second video input of
this device"; `lens2` or `channel-2` work just as well.

**What a stream can be.** Every kind shows its sensor's footage:

| Stream | Produced by | Example |
| --- | --- | --- |
| Copy | The sensor's file or feed, republished unchanged | `main` = `gate-rgb.mp4` as is |
| Transcoded | VCAM re-encodes the sensor's footage (resolution, fps, bitrate, codec) | `sub` = the same file at 640×360, 800 kbit/s |
| Pre-encoded rendition | A second file holding the same footage already encoded differently, published unchanged and kept in step with the sensor | `sub` from `gate-rgb-640.mp4` |
| Upstream rendition | A relayed real camera's own rendition | `sub` from `rtsp://192.0.2.10/stream2` |

Image effects such as noise or freeze belong to the sensor, so every stream of
that sensor shows them.

In the [configuration example](#configuration), camera `gate` publishes three
URLs on one device: `rtsp://host:8554/gate/main` and `gate/sub` show the
colour picture, and `gate/main-ir` shows the thermal picture.

**Sensor or separate camera?**

- Inputs of one physical device: several sensors in one camera. VCAM keeps them
  in step automatically.
- Separate devices, such as the front and rear cameras of a toll lane: separate
  cameras, joined by a [scene](#scenes) when they must stay in step.
- Unrelated footage that should not be kept in step: separate cameras, or one
  camera with `sync_sensors: false`.

## Rules

1. **A stream renders exactly one sensor.** It never carries different footage.
   Different footage is a different sensor or a different camera.
2. **Device identity decides sensors versus cameras.** One physical multi-sensor
   device (visible + thermal, multi-lens, multi-channel encoder) is one camera
   with several sensors. Viewpoints that a consumer registers as separate devices
   are separate cameras, joined by a scene when they must stay aligned.
3. **Synchronization is never configured per stream.** Streams and sensors of
   one camera are aligned by the camera (see [Synchronization](#synchronization))
   unless it sets `sync_sensors: false`, and cameras are aligned only through a
   scene.
4. **A camera or replay belongs to at most one scene**, because it has only one
   timeline (see [Scenes](#scenes)). A scene with fewer than two enabled
   members is dormant: it is kept but runs no clock. Unlike v1, which
   rejects a group with exactly one enabled camera, disabling a member never
   requires editing the scene first.
5. **Live sources have no timeline.** A camera's sensors are either all files or
   all live. Live cameras cannot join a scene, loop, or start at an offset:
   only looping recorded footage (files and capture replays) is synchronized.
6. **A camera has one RTSP port.** All its streams use it; paths are unique per port.
7. **Identifiers are stable.** Camera, scene and replay IDs share one
   engine-wide namespace: no two of them are equal, whatever their kind.
   Sensor IDs and stream names are unique within their camera. Display names are
   free text and never change URLs.
8. **Every configuration change goes through one plan:** validation, media
   admission, impact, then apply. No endpoint bypasses it. Actions (start,
   stop, restart) are transient: they never change the configuration and
   affect only their target camera or the members of their target scene.

## Synchronization

All levels use one mechanism, the existing
[synchronized playback](synchronized-playback.md) engine: one scene epoch,
frame-locked loop wrap, and rejoin at a future IDR after a failure.

| Level | Aligned by | Configured by the user |
| --- | --- | --- |
| Streams of one sensor | The camera clock for pre-encoded and rendered streams; the shared sensor pipeline (capability `shared-pipeline`) for transcoded ones | Never |
| Sensors of one camera | The camera clock | Automatic for file cameras with more than one source; opt out with `sync_sensors: false` |
| Cameras | The scene clock | Yes, with `scenes:` |

A camera has a clock when it has more than one file source (sensors or
pre-encoded renditions) or belongs to an active scene. A scene merges its
members' clocks into one.

With `shared-pipeline`, the streams of a sensor outside a clock come from one
ffmpeg that reads the sensor's source once: copy streams pass it through, and
transcoded streams share one decode and the sensor's effects before each
scales and encodes its own picture. They start, loop and restart together on
one timeline. A change to one of them, or an action on one of them, restarts
the sensor's other streams too. On a clock, each stream is a member of the
clock instead.

A camera with `sync_sensors: false` has no clock: each sensor runs as its own
publisher, independent of the others, so sources may differ in length, frame
rate and codec, and effects, transcoding, audio and start offsets are allowed.
Such a camera cannot join a scene and cannot use pre-encoded renditions, since
nothing would keep them aligned. Use it for devices whose inputs do not need
frame alignment, such as a visible and thermal pair cut from unrelated clips.

### Scenes

A scene replays footage that was recorded together, such as the front and rear
cameras of one toll lane, so that every reader sees the same instant on every
member. It runs one looping timeline: every member starts at the same epoch and
wraps at the same moment, and a reader that connects late joins the running
timeline instead of starting from the beginning.

**Only looping recorded footage can join a scene.**

| Member | In a scene | Why |
| --- | --- | --- |
| File camera (`loop: true`, real time) | Yes | VCAM owns its timeline |
| Capture replay (`loop: true`, `speed: 1`) | Yes, capability `replay-scenes` | VCAM owns its timeline; readers share it |
| Live camera (`rtsp://`, `udp://`) | Never | The upstream owns the timeline; VCAM relays it as it arrives. Cameras filming live are already aligned by real time |
| Camera with `sync_sensors: false` | Never | It has no clock to share |
| Non-looping file camera or replay | Never | No loop to align |

Members must have the **same loop length**. File cameras need the same frame
rate and frame count. Replays need loop periods within one frame interval of
each other and of any file members; trim captures recorded together to the
same time window, for example with `editcap -A/-B`. A capture's loop length is
its video frame count times its frame interval, both read from its RTP clock;
without video timing it is the capture's duration plus its mean packet gap. VCAM aligns the start of
each loop; it cannot correct footage that was cut at different moments.

**A member belongs to at most one scene.** A member has one timeline, with one
epoch and one loop length, so two scenes would give it two conflicting clocks.
Membership is also transitive: if A must align with B and A with C, then B is
aligned with C, which is one scene of three. Configure that as one scene. To
show the same footage in two unrelated groupings, declare a second camera or
replay with the same source and its own ID and path; each copy joins one scene.

**Replays in a scene** (capability `replay-scenes`). A scene replay plays one
shared timeline anchored to the scene epoch instead of one timeline per
reader. A reader that connects mid-loop starts at the next keyframe on that
timeline (an H.264 IDR or H.265 IRAP access unit, with the parameter sets
before it), and the `PLAY` response's `RTP-Info` gives its first sequence
number and timestamp. Packets stay byte-identical, as in a standalone replay;
looping rewrites headers as with `rewrite_on_loop: true`, which a scene replay
requires.

- With file cameras in the scene, loop 0 of each replay starts with frame 0
  of their clock, and every loop lasts the clip's length, so a replay never
  drifts from the cameras by the small difference in loop lengths.
- A scene of replays alone takes its epoch when the engine starts and loops
  at the length of its first listed replay.
- A replay joins, leaves or changes on a running scene without re-forming it:
  it restarts alone, on the running epoch. When the scene re-forms, its
  replays restart with it on the new epoch.
- Stopping a scene stops its replays, which start again with the scene.
  Scene and camera actions do not address replays individually yet.

Every file a clock plays must pass today's admission rules (replays are
checked for loop length only, as described above). For a rendered stream (see
below) that file is its render, so its source needs only a constant frame rate
from 1 to 120 fps that ffmpeg can decode:

- exactly one video track: H.264 with MP4-style four-byte AVCC NAL lengths;
- constant, integral one-frame timing between 1 and 120 fps, every access unit
  timestamped, presentation starting at PTS 0, DTS advancing one frame per
  access unit, and limited decode reordering;
- closed GOPs starting with an IDR, with IDR spacing of at most 10 s;
- the **same frame rate and frame count as every other source on the clock**;
- at most 108,000 frames and 64 MiB of compressed video per source, and
  256 MiB per clock;
- sensor and stream settings: loop, real time, no start offset, no audio and
  TCP transport; transcoding and effects as described below.

**Pre-encoded renditions.** A stream can set its own `source`: the same footage
already encoded at another resolution or bitrate. VCAM publishes it unchanged
and locks it to the sensor's clock. VCAM checks timing, not content. This is
the main way to get frame-locked main and sub streams from files without
transcoding.

**Transcoded streams and effects on a clock** (capability `sync-transcode`). A
stream on a clock that sets `mode: transcode` or `video` settings, or whose
sensor has effects, is rendered once: ffmpeg decodes the stream's file,
applies the sensor's effects and the stream's scale, encoder, bitrate and GOP,
and writes an H.264 MP4 with the same frame rate and frame count. The clock
plays the render as it plays a pre-encoded rendition, so the stream stays
frame-locked and costs no CPU while it plays. Effects are computed once and
repeat on every loop.

- Renders are cached in `renders/` under VCAM's cache directory
  (`$VCAM_CACHE_DIR`, by default `~/Library/Caches/vcam` on macOS and
  `~/.cache/vcam` elsewhere), keyed by the source file and the full ffmpeg
  recipe. Restarts and unrelated changes reuse them, and streams with the same
  file and settings share one. A render unused for 30 days is removed when
  another render finishes.
- A change through the API renders before anything restarts, so the request
  takes as long as the render. Other changes and actions, such as an engine
  stop, do not wait for it; a change that lands meanwhile makes the rendering
  request fail with `412` if it no longer matches the file. A render that fails is rejected as
  `render_failed`; one whose frame count differs from the clock's, for example
  through a filter that drops frames, as `frame_count_mismatch`. `vcam run`
  renders while the clock starts.
- Without `gop`, a render has a keyframe every two seconds (every ten seconds
  for `degraded`), so late readers and a rejoining member start within two
  seconds.
- A stream on a clock cannot change the frame rate (`video.fps`), use H.265 or
  an encoder other than H.264, or use the timing effects `frozen`, `stutter`
  and `flaky`: these are rejected as `422 validation_failed`. A camera that
  needs them sets `sync_sensors: false` and leaves any scene.

Pre-encoded renditions stay the cheapest choice when the files exist.

**Actions and recovery.** With capability `camera-rejoin`, starting, stopping or
restarting one camera in a scene keeps the scene epoch: the rest of the scene
keeps playing, and the camera rejoins the running timeline at its next IDR. A
stopped member stays stopped, across scene and engine restarts and
configuration changes that keep it, until it is started again; starting a
member of a stopped scene marks it to start with the scene. Changing a scene's
membership or a member's media re-forms the scene: every member restarts with
a new epoch. Without `camera-rejoin`, a camera action on a scene member returns
`409 scene_action_required` and clients act on the scene.

Scene actions, and camera actions on a camera with its own clock, act on that
one clock; every other camera, scene and server keeps playing. `stop` stops
every stream on the clock. `start` starts them behind one barrier and releases
them on a new epoch, except members stopped on request, and `restart` does both. A start or restart holds other
control requests until the clock's streams line up (up to about 16 s). A
stopped clock stays stopped, across engine restarts and configuration changes
that keep it, until it is started again; changing its membership does not
start it. An action on a dormant scene acts on its one enabled camera as a
camera action would. An engine that cannot act on one clock omits capability
`scene-actions` and answers these actions with `501 capability_unavailable`;
clients then change the scene through a configuration plan, which reports the
engine-wide footprint.

## Relay

A relay sensor consumes an upstream camera, optionally transforms it, and
re-serves it.

- **Passthrough:** a `copy` stream republishes the upstream video unchanged.
- **Transform:** image effects, or a stream with `transcode` video settings
  (resolution, fps, bitrate, codec, GOP), decode and re-encode the feed.
- **Upstream renditions:** a stream can relay the upstream device's own
  rendition, such as its sub stream, by setting `source`. VCAM does not align it
  beyond what the upstream device provides.
- **Sessions:** with `shared-pipeline`, a sensor opens its upstream URL once
  and shares the session with all of its streams. A stream with its own
  upstream `source` owns a separate session, and two sensors relaying the same
  URL open one each. Without it, each stream opens its own.
- **Credentials:** API responses and logs show the URL without user info and
  with any query replaced by `[REDACTED]`; the read-only sensor field
  `credentials` tells whether user info is stored. A submitted URL replaces
  the stored one completely; submit a URL without user info to clear
  credentials. A value containing `[REDACTED]` is rejected with
  `422 redacted_input`, as in v1.
- **Keeping a stored source:** in `PUT` and `PATCH`, `sensors` and `streams`
  arrays replace the stored arrays whole, with one exception: a submitted
  sensor that matches a stored sensor by `id`, or a stream that matches by
  `name`, keeps the stored `source` when it omits `source`. This keeps user
  info and query options such as UDP `fifo_size` when a client round-trips a
  `GET` response with `source` removed.

## Configuration

A v2 document declares `version: 2`. Without it, the file is read as v1.

```yaml
version: 2
server:
  rtsp_port: 8554

cameras:
  - id: gate                           # multi-sensor device, aligned by its own clock
    name: North gate
    sensors:
      - id: visible
        source: media/gate-rgb.mp4
      - id: thermal
        source: media/gate-ir.mp4
    streams:
      - {name: main, sensor: visible}
      - {name: sub, sensor: visible, source: media/gate-rgb-640.mp4}   # pre-encoded rendition
      - {name: main-ir, sensor: thermal}

  - id: door
    auth: {username: operator, password: door-pass}   # readers log in like on the device
    sensors: [{id: cam, source: media/door.mp4}]
    streams: [{name: main, sensor: cam}]

  - id: lobby                          # relay with an effect and a transcoded sub stream
    port: 8555
    sensors:
      - id: cam
        source: rtsp://user:pass@192.0.2.10/stream1
        simulation: {mode: noise, noise_level: 20}
    streams:
      - {name: main, sensor: cam}
      - {name: sub, sensor: cam, mode: transcode, video: {resolution: 640x360, bitrate: 800k}}

scenes:
  - id: entrance
    cameras: [gate, door]
  - id: toll-lane-1                    # captures of one lane, recorded together
    replays: [lane1-front, lane1-rear]  # needs capability replay-scenes

replays:
  - {id: cam1-capture, source: captures/cam1.pcapng, port: 8600}
  - {id: lane1-front, source: captures/lane1-front.pcapng, port: 8601}
  - {id: lane1-rear, source: captures/lane1-rear.pcapng, port: 8602}
```

`server`, `ingest` and `control` keep their v1 meaning.

### Camera

| Field | Default | Notes |
| --- | --- | --- |
| `id` | required | Stable, engine-wide unique, `[A-Za-z0-9][A-Za-z0-9_.-]*` |
| `name` | `id` | Display name |
| `enabled` | `true` | Disabled cameras publish nothing |
| `port` | `server.rtsp_port` | RTSP port for every stream of the camera |
| `auth` | none | `{username, password}` readers of every stream of the camera need, in place of `server.auth`; see [Addressing](#addressing) |
| `sync_sensors` | `true` | `false` runs sensors and streams independently; see [Synchronization](#synchronization) |
| `sensors` | required | One or more |
| `streams` | required | One or more |

### Sensor

| Field | Default | Notes |
| --- | --- | --- |
| `id` | required | Unique within the camera |
| `source` | required on create | File path (relative to the config) or `rtsp://` / `udp://` URL; see [keeping a stored source](#relay) |
| `loop` | `true` | Files only |
| `realtime` | `true` | Pace files at their native rate; files only |
| `start_offset` | `0` | Seconds; files only, not on a clock |
| `source_timeout` | `5` | Live read timeout in seconds |
| `simulation` | `normal` | v1 [simulation modes](simulation-modes.md), applied to every stream of the sensor |

### Stream

| Field | Default | Notes |
| --- | --- | --- |
| `name` | required | Unique within the camera; for example `main`, `sub` |
| `sensor` | required | Sensor ID in the same camera |
| `path` | `<camera-id>/<name>` | RTSP path; one or more ID segments joined by `/` |
| `source` | none | Pre-encoded or upstream rendition of the sensor (see above) |
| `mode` | `auto` | `auto`, `copy` or `transcode`; effects force `transcode` |
| `video` | none | v1 video settings: codec, encoder, resolution, fps, bitrate, gop, preset |
| `audio` | `false` | Publish the audio track; not on a clock |
| `transport` | `tcp` | Transport from the publisher to the media server |

### Scene

| Field | Notes |
| --- | --- |
| `id` | Engine-wide unique |
| `cameras` | File camera IDs |
| `replays` | Capture replay IDs (capability `replay-scenes`) |

Each camera or replay is in at most one scene. A scene is active with two or
more enabled members in total, and dormant otherwise.

### Replay

v1 `ReplaySpec` fields, with `id` in place of `name` and an optional `path`
(default `id`). A replay serves `rtsp://<host>:<port>/<path>` on its own
listener and has no sensors, streams or effects. A replay in a scene must keep
`loop: true`, `speed: 1` and `rewrite_on_loop: true`.

## Addressing

A stream is served at `rtsp://<host>:<camera.port>/<path>`. The default path is
`<camera-id>/<stream-name>`, for example `rtsp://host:8554/gate/main`.

**Credentials** (capability `camera-credentials`). A camera with `auth` is
read with its own username and password, like a device with its own login;
the other cameras keep `server.auth`, or stay anonymous without it. Each pair
opens only its own camera's streams, even on a shared port. Once any camera
on a port has credentials, that port accepts publishers from loopback only,
as it does with `server.auth`. Replays keep `server.auth`. Credentials use
the characters `server.auth` accepts, and a version 1 file cannot set them.

A credentials change restarts nothing: the media server's reader list changes
in place and the camera's streams keep publishing. Readers connected to a
camera whose credentials are set or changed are disconnected and must
reconnect with the new ones; removing `auth` disconnects nobody.

## Control API v2

Paths are relative to `/api/v2`. Authentication, `ETag` / `If-Match` revisions
(`428` when missing, `412` when stale), `Idempotency-Key`, `202` operations,
the error envelope and authenticated SSE work as in
[v1](control-api.md#rest-contract). `/api/v1` keeps working during the
transition; [Changes from v1](#changes-from-v1) lists what differs.

**Discovery.** An engine that serves v2 also reports `api_versions: [1, 2]` in
`GET /api/v1/status`. Clients read it there instead of probing `/api/v2`; an
engine without the field serves v1 only.

| Endpoint | Use |
| --- | --- |
| `GET /status` | As v1, with `api_version: 2`, `api_versions` and `capabilities` |
| `GET /health`, `GET /ready`, `GET /schema/config` | As v1; the schema describes v2 documents |
| `POST /engine/actions` | As v1 |
| `GET /cameras`, `GET /cameras/{id}` | Definitions with observed state |
| `POST /cameras`, `PUT /cameras/{id}`, `PATCH /cameras/{id}`, `DELETE /cameras/{id}` | Create, replace, merge-patch (RFC 7396; arrays replace whole, except [stored sources](#relay)) or remove a camera. Removing a camera also removes it from its scene |
| `POST /cameras/{id}/actions` | `{"action":"start"\|"stop"\|"restart"}`, transient |
| `GET /scenes`, `GET /scenes/{id}` | Membership and clock state |
| `PUT /scenes/{id}`, `DELETE /scenes/{id}` | Create or replace membership; dissolve a scene |
| `POST /scenes/{id}/actions` | Start, stop or restart every member together (capability `scene-actions`) |
| `GET /replays`, `GET /replays/{id}` | Read-only; change replays with a configuration plan |
| `GET /urls` | `[{camera, stream, kind, url}]` and `[{replay, kind, url}]`, without credentials |
| `GET /config`, `POST /config/plan`, `/config/reload`, `/config/apply` | As v1, with v2 documents |
| `GET /operations/{id}`, `/logs`, `/events` | As v1 |
| `POST /diagnostics/doctor`, `/diagnostics/probe` | Probe accepts `{"source":…}` or `{"camera":id,"sensor":id}` |
| `GET /assets`, `POST /assets/probe` | Files under configured media roots (capability `assets`; see [Assets](#assets)) |

### Changes from v1

Everything not listed here behaves as in v1.

| v1 | v2 |
| --- | --- |
| Cameras addressed as `/cameras/{port}/{name}` | `/cameras/{id}` |
| `/sync-groups`, `/sync-groups/{name}` | `/scenes`, `/scenes/{id}`, writable |
| Path-style actions `/cameras/{port}/{name}/{action}`, `/engine/{action}` | Only the `/actions` form |
| Disruptive camera changes refused with `409 full_apply_required`; the client re-plans through `/config/plan` and `/config/apply` | `409 disruption_required` with the plan in `error.details.plan`; repeat the request with the `allow_disruption=true` query flag |
| Camera changes have no dry run | `dry_run=true` query flag |
| `allow_disruption` in the body of `/config/apply` and `/engine/actions`, `409 disruption_not_acknowledged` without it | Unchanged; the query flag applies only to camera and scene changes |
| `409 group_action_required` | `409 scene_action_required` |
| `422 invalid_config`, `422 invalid_camera` | `422 validation_failed`, with `details.errors` |
| `404 sync_group_not_found` | `404 scene_not_found` |
| `422 media_preflight_failed`, one generic message | `422 admission_failed`, with per-source reason codes |
| Capabilities `camera-crud`, `camera-actions` | `cameras` |

### Assets

Assets are the media files a client can pick as a source without typing a
path (capability `assets`). They live under media roots, a list of
directories in the `control` section:

```yaml
control:
  enabled: true
  media_roots: [media, /srv/vcam/clips]   # relative roots resolve next to the config file
```

A root is named by its entry exactly as written (`media`, `/srv/vcam/clips`).
Roots take effect on the next request, without restarting anything. With no
roots, `GET /assets` returns an empty list.

- `GET /assets` lists the roots: `{"roots": [{"root": "media", "available": true}]}`.
  `available` is false when the directory is missing.
- `GET /assets?root=media&path=day1` lists one directory, without recursing:
  `{"root", "path", "entries": [...], "truncated"}`. `path` defaults to the
  root itself. Entries are sorted by name, at most 1000 per directory.
  - A directory: `{"name", "kind": "directory", "path"}`.
  - A media file: `{"name", "kind", "path", "size", "modified", "source"}`,
    where `kind` is `video` (`.mp4`, `.m4v`, `.mov`, `.mkv`, `.ts`, `.mts`,
    `.avi`, `.webm`, `.h264`, `.264`) or `capture` (`.pcap`, `.pcapng`),
    `modified` is RFC 3339 UTC and `source` is the value to put in a sensor,
    stream or replay `source`: the root as written joined with `path`.
  - Other files and hidden entries (names starting with `.`) are left out.
- `POST /assets/probe` with `{"root": "media", "path": "day1/gate.mp4"}`
  describes one video file or capture: `{"root", "path", "source", "kind",
  "media", "scene"}`. For a video file:
  - `media`: `codec`, `width`, `height`, `fps`, `duration`, `bitrate`,
    `pix_fmt`, `has_audio`, as `/diagnostics/probe` reports them.
  - `scene`: whether the file can play on a clock (a camera clock or a scene),
    by the same admission rules: `{"eligible": true, "fps", "frame_count"}` or
    `{"eligible": false, "code", "reason"}` with an admission reason code, or
    `null` when the engine has no synchronized playback (PyAV) installed.
    Scene members must also agree with each other on `fps` and `frame_count`.
- For a capture (`kind: "capture"`):
  - `media`: `duration`, `loop_period` (the loop length a scene compares),
    `frame_interval` (seconds per video frame, or `null`), `packets`,
    `handshake` (whether the capture holds the RTSP session setup) and
    `tracks: [{media, encoding, clock_rate, packets}]`.
  - `scene`: `{"eligible": true, "loop_period", "keyframes"}`, where
    `keyframes` counts the access points late readers can join at (with
    none, they join at the next loop), or `{"eligible": false, "code":
    "loop_too_short", "reason"}` for a capture with fewer than two packets.
    Scene members must also agree with each other on the loop length.

`path` is relative to the root, uses `/` and must not contain `..`, empty or
hidden segments. A path that resolves outside its root, including through a
symbolic link, is reported as not found, and listings leave such links out.

### Impact and confirmation

Every configuration change (`POST`, `PUT`, `PATCH`, `DELETE` on cameras and
scenes) accepts two query flags:

- `dry_run=true` validates, runs media admission, and returns `200` with the
  plan. Nothing changes.
- `allow_disruption=true` is required when the plan is disruptive. Without it a
  disruptive change returns `409 disruption_required` with the plan in
  `error.details.plan`.

A change is **disruptive** when it restarts anything other than the cameras it
creates, edits or removes: another camera, a scene, a media server, or a replay.

The plan reports the real footprint. With capability `scoped-apply`, a changed
camera restarts alone; a clock that a camera joins, leaves or changes on
re-forms, restarting all its members behind one barrier on a new epoch, and
its replays with them; a changed replay restarts alone, and joins or leaves a
running scene without re-forming it; and only server or ingest settings restart the
whole engine. A held clock that re-forms stays stopped. A changed stream of a
sensor outside a clock restarts the sensor's other streams with it (capability
`shared-pipeline`), which is not disruptive: they belong to the edited camera.
So editing a camera
with its own clock is not disruptive, while forming a scene, or changing one of
its members, is: the other members restart with it. Without `scoped-apply`, a
change that touches a clock restarts the whole engine, as in v1, and the plan
lists every camera, server and replay.

Changing a camera's `auth` alone is an `update` that restarts nothing (see
[Addressing](#addressing)); in v1-shaped plans the camera's streams are listed
under `credentials_changed`, not `updated`.

Actions have no plan and no `dry_run`. A camera action affects only that
camera; a scene action affects exactly the scene's members, which clients list
from `GET /scenes/{id}` when asking for confirmation.

```json
{
  "plan_id": "c1f…",
  "base_revision": "rev-41",
  "disruptive": true,
  "cameras": [
    {"id": "gate", "effect": "restart"},
    {"id": "door", "effect": "restart", "reason": "scene entrance re-forms"}
  ],
  "scenes": [{"id": "entrance", "effect": "reform"}],
  "servers": [],
  "replays": [],
  "restart_required": []
}
```

Camera effects: `add`, `remove`, `restart`, `update` (no restart), `none`.
Scene effects: `form`, `reform`, `dissolve`, `none`. Server and replay effects:
`restart`, `none`. `reasons` lists why the plan is disruptive. A camera that
restarts only because of something else carries a `reason`. For a scene, the
reason follows the scene's effect: `scene entrance forms`, `scene entrance
re-forms` or `scene entrance dissolves`.

A dry run and a refused disruptive change both keep their plan: apply it with
`POST /config/apply` (`plan_id`, `allow_disruption`) instead of repeating the
request. Camera and scene changes need a `version: 2` file; on a v1 file they
return `409 config_version_mismatch`. Migrate the file, or plan a v2 document
through `POST /config/plan`.

**Writing back what you read.** A request body may include the read-only
fields of a response (`scene`, `clock`, `state`, sensor `kind` and
`credentials`); they are ignored. Responses show `auth` without its
password; an `auth` without `password` keeps the stored password, so a
round-tripped `GET` keeps the camera's credentials. Send `"auth": null` (or a
`PUT` without `auth`) to remove them. A reported `port` equal to the server default
and a stream `path` equal to `<camera>/<stream>` stay implicit, so the camera
keeps following those defaults. Edits keep the YAML comments on every node they
keep.

### Resources

```json
{
  "id": "gate",
  "name": "North gate",
  "enabled": true,
  "port": 8554,
  "auth": {"username": "operator"},
  "scene": "entrance",
  "clock": "scene",
  "sensors": [
    {"id": "visible", "kind": "file", "source": "media/gate-rgb.mp4",
     "credentials": false, "loop": true, "realtime": true, "start_offset": 0, "source_timeout": 5,
     "simulation": {"mode": "normal"}}
  ],
  "streams": [
    {"name": "main", "sensor": "visible", "path": "gate/main", "source": null,
     "mode": "auto", "video": null, "audio": false, "transport": "tcp"}
  ],
  "state": {
    "status": "running",
    "streams": [
      {"name": "main", "status": "running", "effective_mode": "copy",
       "url": "rtsp://host:8554/gate/main", "generation": 3, "restarts": 0,
       "last_error": null}
    ]
  }
}
```

`scene`, `clock` (`none`, `camera` or `scene`; always `none` with
`sync_sensors: false`), `kind` (`file`, `rtsp` or `udp`),
`credentials` and `state` are read-only. Scene membership is edited through `/scenes`.

Stream `status` is `starting`, `running`, `restarting`, `stopped`, `suspended`,
`waiting-for-source`, `failed` or `unknown`. The engine normalizes runtime
states: a synchronized publisher that is `waiting` is `starting`, `publishing`
is `running`, and `recovering` is `restarting`. `unknown` is not evidence of a
decoded frame.

Camera `status` is derived from its streams, first match wins:

| Camera status | Condition |
| --- | --- |
| `disabled` | The camera is disabled |
| `running` | Every stream is `running` |
| `degraded` | At least one stream is `running` |
| `failed` | Any stream is `failed` |
| `starting` | Any stream is `starting`, `restarting` or `waiting-for-source` |
| `stopped` | Every stream is `stopped` or `suspended` |
| `unknown` | Otherwise |

```json
{
  "id": "entrance",
  "cameras": ["gate", "door"],
  "state": {
    "status": "running",
    "epoch_ns": 1764470000000000000,
    "fps": 25,
    "frame_count": 7500,
    "lead_frames": 2,
    "members": [
      {"camera": "gate", "sensor": "visible", "stream": "main", "status": "running"}
    ]
  }
}
```

A replay member is reported as `{"replay": id, "status": …}`.

Scene `status`, first match wins: `dormant` (fewer than two enabled members),
`failed` (any member failed), `stopped` (every member stopped or suspended),
`forming` (no epoch yet), `running` (every member running or stopped on
request), otherwise `rejoining`.

### Errors

| HTTP | Code | When |
| --- | --- | --- |
| 404 | `camera_not_found`, `scene_not_found`, `replay_not_found` | Unknown ID |
| 404 | `asset_root_not_found`, `asset_not_found` | Unknown media root; missing asset, or one outside its root |
| 422 | `invalid_asset_path`, `unsupported_asset` | Malformed asset path; probing anything but a video file |
| 422 / 429 | `probe_failed` / `diagnostics_busy` | The file cannot be probed; all probe workers are busy |
| 409 | `disruption_required` | Disruptive plan without `allow_disruption=true` |
| 409 | `scene_action_required` | Per-camera action on a scene member, on an engine without `camera-rejoin` |
| 409 | `path_in_use`, `listener_unavailable`, `id_in_use` | Address or ID conflict |
| 409 | `config_version_mismatch` | v1 `/config/plan` given a v1 document while the file is v2 |
| 412 / 428 | `revision_mismatch` / `precondition_required` | Stale or missing `If-Match` |
| 422 / 409 | `idempotency_key_reused` / `idempotency_key_expired` | `Idempotency-Key` sent with a different request; its operation is no longer kept |
| 429 | `admission_busy` | All configuration admission workers are busy |
| 422 | `validation_failed` | `details.errors: [{path, code, message}]` |
| 422 | `redacted_input` | A submitted value contains `[REDACTED]` |
| 422 | `admission_failed` | `details.reasons: [{camera, sensor, stream, code, message}]`, or `{replay, code, message}` for a replay |
| 501 | `capability_unavailable` | Feature not offered by this engine |
| 503 | `engine_starting` | Before the first supervisor snapshot |

Admission reason codes: `unreadable_source`, `video_track_count`, `not_h264`,
`not_avcc`, `missing_timestamps`, `variable_frame_rate`, `fps_out_of_range`,
`not_starting_at_zero`, `irregular_dts`, `unsupported_reordering`,
`not_idr_start`, `open_gop`, `idr_interval_too_long`, `source_too_large`,
`clock_too_large`, `fps_mismatch`, `frame_count_mismatch`, `source_changed`,
`loop_period_mismatch`, `loop_too_short`, `replay_not_looping`, `render_failed`.
Messages never contain credentials.

### Events

| Event | Data |
| --- | --- |
| `engine` | `{state}` |
| `config` | `{revision}` |
| `camera` | `{id, status}`; `removed` when deleted |
| `stream` | `{camera, stream, status}` |
| `scene` | `{id, status, epoch_ns}` |
| `resync` | Refetch snapshots, then resubscribe |

### Capabilities

`GET /status` lists the features this engine offers. Clients hide or disable a
feature whose capability is missing; they do not probe for `404`.

| Capability | Feature |
| --- | --- |
| `cameras` | v2 cameras, sensors and streams |
| `v2-writes` | `POST`, `PUT`, `PATCH`, `DELETE` and actions on `/api/v2` resources (phase 1c); without it `/api/v2` is read-only |
| `scenes` | Scene resources |
| `scene-actions` | Scene actions, and actions on cameras with their own clock, without restarting anything else |
| `camera-rejoin` | Per-camera actions on scene members |
| `scoped-apply` | Changes restart only the affected cameras, scenes, servers and replays |
| `shared-pipeline` | One ffmpeg per sensor outside a clock: one read, one decode and one upstream session shared by the sensor's streams, which start and restart together |
| `sync-transcode` | Transcoded renditions and effects on synchronized sensors |
| `assets` | Media roots, file listing and asset probe |
| `config-plan`, `diagnostics`, `sse` | As v1 |
| `replay-scenes` | Capture replays as scene members, on one shared timeline |
| `camera-credentials` | Per-camera `auth`, changed without restarting streams |
| `network-faults`, `recordings`, `metrics` | Reserved for later phases |

An engine without `sync-transcode` (before phase 4) rejects a transcoded stream
or effect on a clock as `422 validation_failed`. An engine without
`assets` or `replay-scenes` (before phase 3) does not route `/assets` (`404`)
and answers a scene with replays with `501 capability_unavailable`.

## Migration from v1

A v1 file loads unchanged and is converted in memory. `vcam config migrate`
writes the v2 document and keeps the original as a backup. Conversion is
lossless and keeps every existing RTSP URL.

| v1 | v2 |
| --- | --- |
| Camera entry `name` | Camera `id` (allocation below) |
| `port`, `enabled` | Camera `port`, `enabled` |
| `source`, `loop`, `realtime`, `start_offset`, `source_timeout`, `simulation` | Sensor `main` |
| `mode`, `video`, `audio`, `transport` | Stream `main`, with `path: <name>` to keep the URL |
| `sync_group: X` | Scene `X` listing those cameras, dormant with fewer than two enabled members |
| Replay `name` | Replay `id` (allocation below), with `path: <name>` to keep the URL |
| Legacy top-level `streams:` list (an alias of `cameras:` in v1) | Read as v1 `cameras:`; in a `version: 2` document, `streams` exists only inside a camera |

IDs are allocated over scenes first, so a scene keeps its `sync_group` name,
then cameras in file order, then replays in file order: the v1 name if still
free, otherwise `<name>-<port>`, otherwise that value with `-2`, `-3` and so
on. A camera or replay that moves to a fallback ID keeps its URL through its
`path`.

During the transition `/api/v1` serves a camera only if it has one sensor, one
stream without `source`, and a single-segment path that is a valid v1 name;
that path is its v1 `name`. Other cameras are omitted from v1 listings, and v1
mutations never change them. `/api/v1/sync-groups` lists each active scene as a
group named by the scene ID, with only its v1-visible members.

While the configuration file is v2, v1 `/config/plan` accepts only v2
documents and rejects a v1 document with `409 config_version_mismatch`. A v1
document cannot describe the cameras v1 hides, so applying one would silently
remove them.

## Phases

1. **Model and API**, in four pull requests:
   - **1a. Model and read-only API.** v2 loader and validation, `vcam config
     migrate`, `api_versions` in `/api/v1/status`, and read-only `/api/v2`
     (`status`, `cameras`, `scenes`, `replays`, `urls`). While the file is v2,
     v1 camera changes and `vcam add` refuse to edit it with
     `409 config_version_mismatch`; edit the file and reload instead. Clients
     can build against v2 from here.
   - **1b. Camera clocks.** Every stream runs as its own publisher at its own
     path, so cameras can have several sensors and streams and default
     `<camera>/<stream>` paths. A camera clock or an active scene is one sync
     group. Pre-encoded renditions, upstream renditions and
     `sync_sensors: false` work. Scene `fps` and `frame_count`, stream
     `last_error`, and `/api/v2/events` are filled in.
   - **1c. Writes.** Camera and scene changes with `dry_run` and
     `allow_disruption`, v2 plans (`/config/plan`, `/config/reload`), admission
     reason codes, camera actions on cameras without a clock, the v1 endpoints
     listed as "As v1", and `PUT` in the control API's CORS methods (capability
     `v2-writes`). Plans report the engine-wide footprint of clock changes until
     `scoped-apply`. `GET /config` returns the declared v2 document; CLI
     overrides appear in `provenance.overridden`.
   - **1d. Per-clock restart** (capability `scene-actions`). `POST
     /scenes/{id}/actions` and camera actions on cameras with their own clock
     stop, start or restart that clock alone, on a new epoch; a stopped clock
     stays stopped until started.
2. **Scoped apply, rejoin and the shared sensor pipeline**, in three pull
   requests:
   - **2a. Scoped apply** (capability `scoped-apply`). A change restarts only
     what it affects: changed cameras, the clocks they are on, and changed
     replays. Server and ingest settings still restart the engine. v1 plans
     report `engine_restart`, `reformed_sync_groups`, `restarted` and
     `replays`; `reset_sync_groups` and `restart_replays` list only what
     restarts.
   - **2b. Rejoin** (capability `camera-rejoin`). Camera actions on scene
     members stop that camera alone or rejoin it on the scene's running epoch
     at its next IDR; a stopped member stays stopped until started. A scene
     with members stopped on request reports `running`.
   - **2c. Shared sensor pipeline** (capability `shared-pipeline`). The
     streams of a sensor outside a clock run as one ffmpeg with one output
     per stream: one read, one decode and one upstream session. In
     back-to-back runs on an M5 Pro, a 1080p25 sensor with a copy main and two
     transcoded streams used 12–38 % less CPU and about half the memory (one
     ffmpeg of 160–200 MB instead of three totalling 340–420 MB), from a file
     or a live source, and a live sensor opened one upstream session instead
     of three.
     Clocked streams already cost little (about 0.5 % of a core each) and stay
     as they are. A malformed key in the YAML file is reported as invalid
     YAML instead of a traceback.

   A live test runs 2a, 2b and 2c in one engine: a scene and a camera with a
   shared sensor. Editing or stopping the shared camera leaves the scene on its
   epoch, a scene member leaving and rejoining leaves the shared ffmpeg
   running, and re-forming the scene leaves the shared camera playing; each
   plan names only what it restarts.
3. **Assets and scene replays**, in two pull requests:
   - **3a. Assets** (capability `assets`). `control.media_roots`, `GET /assets`
     to list roots and one directory at a time, and `POST /assets/probe` for
     one video file, including whether it can play on a clock. Each listed
     file carries the `source` value to use, so cameras keep plain paths.
     Roots apply without a restart. Captures are listed, not probed.
   - **3b. Scene replays** (capability `replay-scenes`). Replays on a shared
     scene timeline that late readers join at a keyframe (also `vcam replay
     --shared-timeline` for a standalone replay), anchored to the scene's
     camera clock and loop length; admission checks that members loop at one
     length; `POST /assets/probe` describes captures too.
4. **Synchronized transcoding** (capability `sync-transcode`). Transcoded
   renditions and effects on synchronized sensors play from renders made once
   and cached; admission renders before a change applies. Rendering off the
   request path, with progress in status and events, can follow if long clips
   need it.
5. **Device features.**
   - **5a. Per-camera credentials** (capability `camera-credentials`). A
     camera's `auth` replaces `server.auth` for its streams through
     path-scoped MediaMTX reader permissions, changed through the MediaMTX API
     without restarting publishers.
   - **5b. Recordings** (capability `recordings`), proposed in
     [Recordings](recordings.md).
   - Proposed next: network faults, ONVIF identity.

**Runtime findings (v0.7.0).** These back the phase split above:

- *Camera clocks fit the existing engine.* A `SyncGroup` is a list of
  `(member, source, publish URL)` entries with one epoch, one start barrier
  and one rate/frame-count check (`compatible_sources`). A camera clock is a
  group whose members are the camera's copy streams; a scene is one group with
  the members of all its cameras. Members are keyed by camera name today, which
  is why v1 requires synchronized camera names to be unique across ports; v2
  keys them by stream.
- *Per-clock restart is missing but contained.* Granular apply already adds
  and removes MediaMTX paths one camera at a time, and a `SyncGroup` starts and
  stops independently of the rest of the engine. What is missing: a
  synchronized camera cannot be added granularly (`_add_camera` builds its
  runtime without group members), and `plan_changes` marks every sync change
  as disruptive. A group start blocks the command queue for its barrier
  (up to 15 s, plus a 1 s epoch lead).
- *Rejoin already exists for failures.* A failed member restarts at the group's
  current epoch and skips to the next IDR. Exposing it as a per-camera action
  needs a held state for members, which v0.7.0 has only for independent
  publishers; this does not depend on synchronized transcoding.

## Open questions

- Mixing live and file sensors in one camera.
- Audio on synchronized sensors.
- Uploading media through the API.
