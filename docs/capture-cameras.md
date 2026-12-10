# Capture cameras (camera model v2, 0.9.0)

> **Status: shipped in vcam 0.9.0** (engine and schema); the console and
> some parts below are still to come (see [Implementation status](#implementation-status)).
> It adds to the [camera model v2](camera-model.md) under the new capability
> `capture-cameras`, following its [compatibility rules](camera-model.md#compatibility):
> a new `kind` value, new optional fields, no change to existing behaviour.
> It shipped with per-camera credentials (5a); [recordings](recordings.md)
> (5b) are still proposed.

## Implementation status

Implemented, with capability `capture-cameras`:

- Capture sensors (`kind: "capture"`, from a `.pcap` or `.pcapng` source)
  with `sdp` and `speed`, the stream rules, `captures.port`, and scenes of
  exact-only capture cameras.
- One `vcam capture-server` process per capture port, following a programs
  file the supervisor rewrites; a change to one camera touches only its
  program. A change to credentials alone keeps the program's timeline and its
  readers.
- Derived streams relayed from the loopback-only internal path, programs
  started before the publishers that read them, and camera actions on
  programs.
- `/api/v2`: `exact` and `port` on streams, capture URLs, exact-stream state
  (`status`, `readers`, `late_packets`), plans and admission rejections mapped
  to the camera. Unreadable captures are refused with `unreadable_source`, as
  for replays, and the existing capture size limit (`VCAM_MAX_CAPTURE_BYTES`)
  applies.

Changed from the proposal:

- **Internal paths have no generated credential.** They answer loopback
  readers only and return `404` to anyone else, as MediaMTX does for its own
  publishers. A process on the host can read them, as it can read the
  capture file itself.

Not yet implemented, each a later addition:

- `captures.host`, `captures.max_memory` and the plan's memory estimate.
- The sensor field `track`: derived streams decode the capture's first video
  track.
- The reason codes `capture_too_large` and `capture_no_video`, and `loops` in
  exact-stream state.
- `vcam config migrate --replays-to-cameras`.
- The console changes in [Console](#console-vcam-studio).

## Goal

A camera has three kinds of input, and all three attach the same way:

| Input | Sensor `source` | Sensor `kind` | What the camera plays |
| --- | --- | --- | --- |
| Video file | `media/gate.mp4` | `file` | The file, looped, on its own clock or a scene's |
| Live URL | `rtsp://…`, `udp://…` | `live` | An upstream device, relayed |
| Network capture | `media/lobby.pcap` | `capture` | A recorded camera, replayed packet for packet |

Today a capture is not an input. It is a separate `replays:` entry with its own
port, no streams, no effects and no place in the camera list, the console's
camera editor or `vcam camera add`. With this proposal a capture is a sensor
source like the other two. The camera keeps everything a camera has: an ID,
streams, a sub stream, effects, credentials, actions and a place in scenes.

Out of scope for 0.9.0:

- Removing `replays:`. It keeps working (see [Compatibility](#compatibility)).
- Derived streams of a capture camera in a scene (see [Scenes](#scenes)).
- Audio in derived streams, and multi-track sync (see [Limits](#limits)).

## How it works

A capture sensor has two kinds of stream:

- **The exact stream** (`main` by default) is the capture as recorded: the same
  RTP payloads, SSRC, sequence numbers and fragmentation, re-timed to the wall
  clock. vcam's own RTSP replay server sends it, because MediaMTX re-packetizes
  everything it serves: new sequence numbers and SSRC, new fragmentation, and
  malformed packets dropped. The point of a capture is to keep exactly those.
- **Derived streams** (a `sub`, a stream with effects) are re-encoded. ffmpeg
  reads the exact stream over loopback and publishes the result through
  MediaMTX on the camera's port, like any transcoded stream of a file or relay.

Only one process can own a port, so exact streams cannot share 8554 with
MediaMTX. They share one engine-wide **capture port**, 8600 by default, and are
told apart by path, as on 8554:

```text
rtsp://host:8600/lobby/main    exact, from the capture server
rtsp://host:8554/lobby/sub     derived, from MediaMTX
```

### Feasibility

The model was checked on a 0.8.0 engine in Docker, using what exists today. A
12.2 s capture of a 720p H.264 camera (378 RTP packets, one track, 15 MB) was
replayed on its own port. A camera then relayed it, with a `copy` main and a
640x360 `transcode` sub.

- The relay started as `waiting-for-source` before the replay was up, then
  connected on its own.
- `main` and `sub` each decoded 100 frames. `main` was h264 1280x720.
- The replay warned that 15 packets were sent late. That is the pacing of
  the existing server, and it is reported in [state](#control-api-v2).
- `vcam config plan` listed the new camera but not the new replay. That is a
  planning gap in 0.8.0, fixed as part of this work.

## Configuration

A capture camera is written like any other camera. The kind comes from the
source: a `.pcap` or `.pcapng` file is a capture.

```yaml
version: 2
captures:
  port: 8600                  # the capture port; default shown
cameras:
  - id: lobby
    sensors: [{id: cam, source: media/lobby.pcap}]
    streams:
      - {name: main, sensor: cam}                          # exact, on 8600
      - {name: sub, sensor: cam, video: {resolution: 640x360}}  # derived, on 8554
```

The shortest form, `sensors: [{id: cam, source: media/lobby.pcap}]` with one
`main` stream, is what `vcam camera add media/lobby.pcap --name lobby` writes.

### Sensor fields

Capture sensors keep the common fields `id`, `source` and `simulation`, and
add three optional fields that only a capture sensor accepts:

| Field | Default | Notes |
| --- | --- | --- |
| `sdp` | none | SDP file describing the tracks when the capture has no RTSP `DESCRIBE` |
| `speed` | `1` | Playback rate. Must be `1` when the camera has derived streams or is in a scene |
| `track` | first video track | The track derived streams decode, by SDP control or index |

The file-sensor timeline fields do not apply: `loop` is always `true`,
`realtime` always `true`, and `start_offset` and `source_timeout` are refused.
Captures are always replayed with `rewrite_on_loop` on, which keeps sequence
numbers and timestamps increasing across the loop; it is not a sensor field.

### Stream rules

- **Exact streams.** A `copy` stream, or an `auto` stream that resolves to copy,
  is the exact stream. A capture sensor has at most one. It cannot set `video`,
  `audio` or `source`: it is the capture.
- **Derived streams.** Any stream with `video` settings, or any stream when the
  sensor has effects, is derived and served on the camera's `port`.
- **Effects.** `simulation` modes and filters force every stream of the sensor to
  `transcode`, as for files and relays. A capture camera with effects therefore
  has no exact stream, and the plan shows `main` changing from exact to
  transcode. Keeping an exact `main` next to a noisy `sub` needs stream-level
  effects (see [Open questions](#open-questions)).
- **One kind per camera.** A capture sensor cannot share its camera with file
  or live sensors. Mixing kinds is already an [open question](camera-model.md#open-questions)
  of the model.

### Ports

Rule 6 of the model, "A camera has one RTSP port", becomes:

> A camera's streams share its `port`, except exact streams, which are served on
> the engine's capture port. Paths are unique per port.

| Field | Default | Notes |
| --- | --- | --- |
| `captures.port` | `8600` | Must differ from every camera, server and replay port |
| `captures.host` | `server.host` | The capture server also listens on loopback, for derived streams |
| `captures.max_memory` | `2GB` | Cap on the parsed captures the capture server holds |

`captures` is a top-level section, not part of `server`, so changing it
restarts only the capture cameras and never the engine. The capture server
starts only when an enabled capture camera exists. Exact stream paths follow
the usual default, `<camera-id>/<stream-name>`, and may set `path` with any
number of segments.

### Scenes

A capture camera with only an exact stream can join a scene's `cameras`. It
plays on the scene's timeline, like a scene replay today (`replay-scenes`),
and so needs `speed: 1`.

A capture camera with derived streams is refused in a scene with
`422 validation_failed` for 0.9.0. Its derived streams would follow the exact
stream through a relay, which adds a delay that is not frame-locked. Whether
to align them is left for later.

## Engine

- **One capture server.** The supervisor runs one `vcam capture-server`
  process for all capture cameras, listening on the capture port. It holds
  one *program* per capture sensor: the parsed capture, its shared timeline,
  and the path of its exact stream. The supervisor adds, replaces and removes
  programs by rewriting a programs file (mode `0600`) that the server follows,
  and waits for the server's status file to report each change applied, so a
  change to one capture camera disconnects only that camera's readers. The server dispatches each
  request by its URL path. Today's `ReplayServer` serves one path per process
  (`rtsp_replay.py`); the per-program state moves into a program object, and
  the listener and dispatch stay shared.
- **Shared timeline, always.** Every program plays one timeline for all of
  its readers, like a real camera: a reader that connects late joins at
  "now", not at the start of the capture. The server already does this for
  scene replays (`epoch_ns`). Outside a scene, each program gets its own epoch
  when it starts.
- **Derived streams** read their program at an internal path,
  `rtsp://127.0.0.1:<captures.port>/_vcam/<camera>/<sensor>`, which the server
  accepts from loopback only. The program exists even when the camera has no
  exact stream, for example with effects.
- **Start order.** Capture programs start before the publishers that read
  them. Today replays start last (`supervisor.py`), and a relay that finds no
  source backs off for up to 30 s. A program that restarts also restarts its
  derived streams, which get a fresh session instead of a timeout.
- **Admission** probes the capture with `probe_capture`, as `/api/v2/assets`
  already does. It refuses a file that cannot be parsed (`invalid_capture`), a
  file over the existing capture size limit (`capture_too_large`), and a
  capture with no video track when the camera has derived streams
  (`capture_no_video`).
- **Memory.** The server keeps every capture parsed in RAM, about six times
  its file size. The plan reports the estimate, and admission refuses a
  change that would take the capture server over `captures.max_memory`.
- **Failure.** If the capture server crashes, every exact stream drops and
  every program restarts with the server. The supervisor restarts it with the
  same backoff as MediaMTX. A derived stream that fails `max_restarts` times
  ends `failed`, as today.

### Credentials

A capture camera's `auth` (5a) protects its exact streams on the capture port
and its derived streams on its own port. The capture server checks
credentials per path, with Basic authentication like today's replay server,
and changes them in place: readers of a camera whose credentials change are
disconnected, as on MediaMTX. Without camera `auth`, `server.auth` applies.
The internal loopback paths answer loopback readers only (see
[Implementation status](#implementation-status)).

## Control API v2

Capability `capture-cameras`. Engines without it keep the 0.8.0 behaviour: a
`.pcap` sensor source is read as a video file and refused at admission with
`unreadable_source`.

- **Sensors.** `kind` gains the value `capture`. It stays read-only and derived
  from `source`. Capture sensors carry `sdp`, `speed` and `track`.
- **Streams.** A read-only `exact: true` marks the exact stream. Its `port` is
  the capture port, and `GET /urls` lists it with that port.
- **State.** `state.streams[]` of an exact stream gives the program's
  `status`, `readers`, `loops` and `late_packets`, the count the replay server
  already logs as a warning.
- **Actions.** `start`, `stop` and `restart` on a capture camera act on its
  program and its derived streams. They still affect only their target camera.
- **Plans** list the program of each capture camera that is added, changed or
  removed, its memory estimate, and a change of `captures.port` as a restart
  of every capture camera. A stream changing between exact and derived is an
  `update` with a `restart`, and the plan says why.
- **Assets.** `/api/v2/assets` already lists captures with `kind: "capture"`
  and probes their tracks. Nothing changes.
- **Replays.** `GET /replays` stays read-only and keeps listing `replays:`
  entries.

## Python client and CLI

- **Client.** No new method: a capture camera is created with
  `put_camera`/`post_camera` and a capture `source`. `urls()` returns each
  stream's real port. Scripts check `"capture-cameras" in status["capabilities"]`.
- **CLI.** `vcam camera add SOURCE` accepts a capture and reports both URLs
  when the camera has an exact and a derived stream. `vcam camera list` marks
  the exact stream. `vcam replay` stays for standalone use, without an engine.
- **Conversion.** `vcam config migrate --replays-to-cameras` rewrites every
  `replays:` entry as a capture camera with one exact `main`, and lists what
  changes for readers: the port becomes the capture port, the path becomes
  `<id>/main`, and readers share one timeline.

## Console (VCam Studio)

The camera editor gets one source step for all three kinds, in place of the
old split between cameras and the read-only Replays page. The console has
since folded that page into its Inputs page.

- **Source step** (`StepSensors.vue`, `SensorPanel.vue`): three choices, *Video
  file*, *Live URL* and *Network capture*, each with its own picker. The
  capture picker lists the captures of the Inputs page with their probed
  tracks, and shows `sdp`, `speed` and `track` under *Advanced*.
- **Streams step** (`StepStreams.vue`, `StreamCard.vue`): the exact stream
  shows an *Exact* badge and its capture-port URL, and its video settings are
  disabled. Adding a sub stream shows that it is re-encoded and served on the
  camera's port.
- **Simulation step** (`StepSimulation.vue`): turning on an effect for a
  capture camera warns that `main` stops being exact.
- **Model** (`types.ts`, `utils/model.ts`): `SensorKind` gains `capture`.
  `isLiveCamera` checks `kind === "live"` instead of "not a file", which today
  would class a capture as live.
- **Scenes** (`sceneRules.ts`): capture cameras with only an exact stream can be
  picked; those with derived streams are listed as unavailable, with the reason.
- **Lists** (`CameraCard.vue`, `StreamRow.vue`): a capture icon on the
  camera, and the exact badge on its stream.
- **Legacy replays** (`LegacyReplayCard.vue`). *Shipped:* there is no
  Replays page. The configuration's `replays:` entries are listed read-only
  as *Legacy replay* cards in the *Captures* tab of the Inputs page, each
  with its address and *Open the configuration*, and `/replays` opens that
  tab. *Still planned:* a *Convert to camera* action.
- **Captures tab** of the Inputs page (`vcamClient.getAssets`). *Shipped:*
  the listing no longer filters to video, so captures can be picked and
  probed.
- **Locale**: `common.sensorKind.capture` and the new messages.

Each part is shown only when the engine lists `capture-cameras`. The
*Captures* tab is also shown, for its legacy replays, when the configuration
has any.

## Docker

Publish the capture port next to RTSP, for example `-p 8600:8600`. The image
adds `EXPOSE 8600`.

## Compatibility

- **Files.** Every 0.8.0 file means the same in 0.9.0. `replays:` keeps its
  per-reader timelines, its own ports and its `loop`, `speed` and
  `rewrite_on_loop` fields. It is deprecated in the docs and stays until a
  new file format version.
- **API.** `kind: "capture"`, `exact`, the new sensor fields and the new
  reason codes are additions allowed within v2. A client that does not know
  them follows the compatibility rules: an unknown `kind` is shown as such,
  and a camera it cannot edit is left alone.
- **Ports.** The capture port must not collide with existing ports. A 0.8.0
  file whose replays or cameras already use 8600 keeps working until it adds
  a capture camera; then validation asks for another `captures.port`.

## Limits

- **Pacing.** The replay server sends some packets late under load (15 of 378
  in the test above). The exact stream keeps payloads and order; timing is as
  good as the server's pacing.
- **Audio and multiple tracks.** The exact stream serves every track of the
  capture. Derived streams are video only: captures carry no RTCP Sender
  Reports to align audio with video.
- **Corrupt captures** that parse but decode badly pass admission. Their
  derived streams then fail and end `failed`; the exact stream still plays.

## Testing

- **Unit.** Kind inference from `source`. Validation: one exact stream per
  sensor, capture-only fields, refused timeline fields, no mixed kinds,
  derived streams refused in scenes, `speed: 1` rules, capture-port
  collisions. Planning: exact ↔ derived, effects turning off the exact stream,
  `captures.port` changes, memory estimates. The capture server's dispatch by
  path, loopback-only internal paths, and per-path credentials.
- **Live.** Two capture cameras on the capture port with different paths,
  each read by two clients: payloads, SSRC and sequence numbers equal to the
  capture's, one timeline per camera. A derived 640x360 `sub` decodes. Stopping
  one camera leaves the other's readers connected. A capture camera with only
  an exact stream in a scene with a file camera loops frame-locked with it.
  Credentials changed in place.
- **Docker.** The same live check in the arm64 image with port 8600 published.
- **Console.** e2e: create a capture camera with a sub stream, see both URLs,
  convert a legacy replay.

## Alternatives considered

- **A port per capture camera** (today's replays). No new server, but every
  capture needs its own port published and forwarded, and a camera's URLs
  depend on which ports were free. Rejected for the user experience.
- **A front proxy on 8554** that routes capture paths to the capture server and
  the rest to MediaMTX. One port for everything, but it puts vcam's code in
  the path of every stream, adds a hop and a failure point to all of them, and
  must understand RTSP interleaving and UDP setup for both back ends.
  Rejected for the risk to the streams that work today.
- **Publishing the capture through MediaMTX.** One port, but MediaMTX
  re-packetizes, which defeats the point of a capture.
- **Running the capture server inside the supervisor.** Saves a process, but
  packet pacing would share the supervisor's interpreter and a crash would
  take the engine down.

## Open questions

- **Stream-level effects**, so a capture camera keeps an exact `main` and has
  a noisy or degraded `sub`. That is also useful for file and relay cameras.
- **Digest authentication** on the capture port. MediaMTX offers it; the
  replay server only offers Basic.
- **Derived streams in scenes**: aligning them on the scene clock instead of
  following the exact stream.
- **`speed` other than 1** on a shared timeline: the replay server supports it
  per reader, and it needs a live check before it is offered with derived
  streams.
- **`start_offset`** for captures, to start two cameras from the same capture
  at different points.
