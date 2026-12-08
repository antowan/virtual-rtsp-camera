# Destinations (camera model v2)

> **Status: proposed.** Nothing here is implemented yet. It adds to the
> [camera model v2](camera-model.md) under a new capability, `destinations`,
> following its [compatibility rules](camera-model.md#compatibility): a new
> optional section, new endpoints, no change to existing behaviour.
> Target: after [device cameras](device-cameras.md). It depends on none of
> the proposed features, so it can move earlier.

## Goal

Today a client fetches a stream from vcam over RTSP. A destination is the
other direction: vcam sends one stream to a service outside the engine, such
as a YouTube live stream or any RTMP server.

| Output | Who connects | Use |
| --- | --- | --- |
| RTSP stream | The client, to vcam | Systems under test, VMS, players on the network |
| Destination | vcam, to the service | Publishing a camera to YouTube or to an RTMP ingest |

A user sets a destination up once, chooses which stream it sends, and starts
and stops it. A stream can feed several destinations at once.

Out of scope:

- **Encoding for the destination.** A destination sends a stream as it is.
  Footage that needs another resolution, bitrate or keyframe interval gets
  its own stream on the camera (see [What is sent](#what-is-sent)).
- **The platform's own API.** vcam does not sign in to YouTube, create a
  broadcast, or read its health. The user copies a stream key from YouTube
  Studio.
- **Other protocols**: SRT, RTSP push, HLS and WHIP ingest (see
  [Open questions](#open-questions)).
- **Capture replays and the exact stream of a
  [capture camera](capture-cameras.md).** They run their own RTSP server,
  not MediaMTX.
- **Serving other protocols** from vcam, such as HLS or WebRTC for a preview
  in the console. That is a different feature.

## How it works

- **One ffmpeg per running destination.** It reads the stream from MediaMTX
  over loopback RTSP, like any reader, and sends it to the destination over
  RTMP or RTMPS. The camera's publisher does not change.
- **Video is copied.** The destination's ffmpeg never encodes video, so a
  running destination costs little CPU.
- **Audio.** The stream's audio is passed on. A stream without audio gets a
  silent AAC track, because platforms expect one.
- **Starting is an action**, like starting a camera. A destination that is
  not started sends nothing. One with `autostart: true` starts with the
  engine.
- **A destination never affects its camera.** A slow or failing destination
  ends its own ffmpeg. Readers of the stream and other destinations notice
  nothing.
- **A camera can interrupt its destination.** When the stream restarts or
  stops, the destination waits and reconnects when the stream is back.

```mermaid
flowchart LR
  S["Sensor"] --> P["Publisher (ffmpeg)"]
  P --> M["MediaMTX"]
  M -->|RTSP| R["Readers"]
  M -->|"RTSP, loopback"| D["Destination (ffmpeg)"]
  D -->|RTMPS| Y["YouTube"]
```

### Feasibility

Checked on a MacBook Pro with Homebrew ffmpeg 9.1 and MediaMTX v1.22.1:

- ffmpeg lists the `rtmp` and `rtmps` protocols and the `flv` muxer.
- **Push.** A 640x360 H.264 stream without audio, served by MediaMTX, was
  read by a second ffmpeg over loopback RTSP, copied, given a silent AAC
  track from `anullsrc`, and sent over RTMP to a MediaMTX with RTMP turned
  on, standing in for a platform. The receiving side served H.264 video and
  44.1 kHz AAC audio. The same worked with an H.265 stream.
- **Source stops.** With `-shortest`, the push ended at once, with exit
  code 0, when the stream's publisher stopped. Without it, the push kept
  running and sent silence only.
- **Destination refuses.** ffmpeg exited after 1.7 s with a non-zero code.
  With the key passed as `-rtmp_playpath`, its error named the URL without
  the key.
- **The key is in ffmpeg's arguments.** ffmpeg cannot read it from a file:
  `-/rtmp_playpath <file>` is rejected, and a preset file (`-fpre`) is
  accepted but ignored for this option.

YouTube's requirements, read from its help pages on 8 December 2026:

| Setting | YouTube asks for |
| --- | --- |
| Protocol | RTMP or RTMPS; RTMPS recommended |
| Video codec | H.264, H.265 or AV1, up to 60 fps |
| Keyframes | Every 2 s recommended, 4 s at most |
| Audio | AAC or MP3; 44.1 kHz stereo at 128 kbit/s |
| Rate control | Constant bitrate, with a minimum and a recommended bitrate per resolution |

A stream key is the stream's address and password together. It can be
reused for later streams and reset in YouTube Studio.

Not checked yet, and to settle with a spike before implementation:

1. **A real push to YouTube** over RTMPS with a real key. It needs a
   YouTube account and puts footage online, so it was not run here.
2. **YouTube's URL.** YouTube Studio shows it. `a.rtmps.youtube.com`
   resolves from this machine, but the default below,
   `rtmps://a.rtmps.youtube.com/live2`, is written from memory.
3. **Video without audio.** YouTube's page does not say whether an audio
   track is required; user reports say a stream without one is not accepted.
   That decides whether the silent track can be optional for YouTube.
4. **H.265 to YouTube** from ffmpeg's `flv` muxer.
5. **Hours of running.** Timestamps when a looping file wraps, and drift
   between the copied video and the generated silence.
6. **Reading a protected stream** from loopback (see [Engine](#engine)).
7. **RTMPS in the Docker image**, whose ffmpeg is Debian's.
8. **The local network prompt of macOS** in the signed app, for a
   destination on the local network (see [Desktop app](#desktop-app)).

## Configuration

```yaml
version: 2
cameras:
  - id: desk
    sensors: [{id: cam, source: media/desk.mp4}]
    streams:
      - {name: main, sensor: cam}
      - {name: live, sensor: cam, mode: transcode,
         video: {resolution: 1280x720, bitrate: 3M, gop: 50}}

destinations:
  - id: youtube
    kind: youtube
    key: abcd-efgh-ijkl-mnop-qrst    # written, never read back
    camera: desk
    stream: live
  - id: studio
    name: Studio ingest
    kind: rtmp
    url: rtmps://ingest.example.com/live
    key: desk-feed
    camera: desk
    stream: main
    autostart: true
```

`destinations` is a new optional top-level section. A version 1 file cannot
have one.

### Destination

| Field | Default | Notes |
| --- | --- | --- |
| `id` | required | Engine-wide unique, in the namespace cameras, scenes and replays share (rule 7) |
| `name` | `id` | Display name |
| `kind` | required | `youtube` or `rtmp` |
| `enabled` | `true` | A disabled destination cannot be started |
| `url` | by kind | `rtmp://` or `rtmps://` URL, without the key. Required for `rtmp`; `rtmps://a.rtmps.youtube.com/live2` for `youtube` |
| `key` | none | Stream key. Write-only; see [Secrets](#secrets) |
| `camera` | none | Camera whose stream is sent |
| `stream` | the camera's first stream | Stream name in that camera |
| `autostart` | `false` | Start with the engine, and after every engine restart |
| `audio` | `auto` | `auto`: the stream's audio, or silence when it has none. `none`: video only, for `rtmp` |

- **A destination may have no camera.** It keeps its URL and key, and cannot
  be started until it has one. Choosing what a destination sends is a change
  to `camera` and `stream`.
- **One stream, several destinations.** Each destination names one stream.
  Several destinations can name the same one.
- **One destination per key.** Two enabled destinations cannot share a URL
  and key: the service would see two encoders on one stream.
- **`kind: youtube`** is `rtmp` with YouTube's URL as the default and
  YouTube's checks. Other platforms that take RTMP, such as Twitch, are
  `kind: rtmp` with their own URL; the console offers their URLs as presets.

### What is sent

A destination sends the picture readers of the stream get, with the
sensor's effects. It does not scale or re-encode.

- **The stream is the unit of encoding.** When the main stream does not suit
  a platform, add a stream to the camera with the settings the platform
  asks for, as `live` above, and point the destination at it.
- **Checks.** The plan warns, and does not refuse, when the engine knows the
  stream does not meet the kind's requirements:
  `destination_codec_unsupported` for a codec the kind does not take, and
  `destination_keyframe_interval` for keyframes more than 4 s apart with
  `kind: youtube`. The engine knows the keyframe interval of transcoded and
  rendered streams and of files admitted on a clock, not of other copied
  streams.
- **`rtmp://`** sends the key and the footage unencrypted. The plan warns
  with `destination_unencrypted`.
- **Bitrate** is not checked. Platforms publish their own tables and change
  them.

### Secrets

The key is a password for the user's channel.

- **Write-only.** Responses, plans, events and `GET /config` leave `key`
  out. The read-only `has_key` tells whether one is stored.
- **Round trips.** A `PUT` or `PATCH` without `key` keeps the stored key, as
  an `auth` without `password` does. `"key": null` removes it.
- **URL.** User info and query strings in `url` are shown as for relay
  sources: without user info, and with the query replaced by `[REDACTED]`.
- **Logs.** The engine passes the key to ffmpeg as `-rtmp_playpath`, so
  ffmpeg's messages name the URL without it. The engine also replaces the
  key by `[REDACTED]` in any output it keeps, and extends the log redaction
  of URLs to `rtmp://` and `rtmps://`.
- **In the file**, the key is stored as written, like `auth.password`.

### Privacy

A destination sends footage out of the user's network, possibly to the
public.

- **Nothing starts on its own.** A destination sends only after a `start`
  action, or with `autostart: true`, which a user sets.
- **Started state is not stored.** A destination started by an action is
  stopped again after the engine process ends. Only `autostart` survives.
- **The engine never creates a destination**, and no default configuration
  has one.

A [device camera](device-cameras.md) with a destination puts a room's camera
on the internet. Both are off by default, and each needs its own decision.

## Engine

- **Command.** For a stream without audio:

  ```bash
  ffmpeg -rtsp_transport tcp -i rtsp://127.0.0.1:8554/desk/live \
    -f lavfi -i anullsrc=r=44100:cl=stereo \
    -map 0:v:0 -map 1:a:0 -c:v copy -c:a aac -b:a 128k -shortest \
    -f flv -rtmp_playpath <key> rtmps://a.rtmps.youtube.com/live2
  ```

  A stream with audio maps its own track and copies it; streams vcam
  publishes with `audio: true` already carry AAC.
- **Supervision.** A destination's ffmpeg is a supervised child like a
  publisher, with the same backoff (1 s to 30 s). It runs only while the
  destination is started and its stream is `running`.
- **Stream not running.** The destination is `waiting-for-stream` and starts
  when the stream is `running` again. The engine stops the ffmpeg itself and
  also passes `-shortest`, so a push never outlives its stream.
- **Destination unreachable or refusing.** ffmpeg ends, the destination is
  `reconnecting`, and the engine retries with the backoff. An exit with
  code 0 while the destination should be sending is a failure too. There is
  no retry limit: a started destination keeps trying until it is stopped.
- **Reading a protected stream.** With `server.auth` or camera credentials,
  readers must authenticate. Each MediaMTX instance gets an internal reader
  for destinations: loopback only, with a password generated at each start.
  It is never shown and cannot be used from the network.
- **Detection.** The capability is listed when the engine's ffmpeg has the
  `rtmp` protocol and the `flv` muxer. `POST /diagnostics/doctor` says
  whether `rtmps` is available too; without it, an `rtmps://` destination
  is refused with `destination_protocol_unavailable`.

## Control API v2

Capability `destinations`. Paths are relative to `/api/v2`.

| Endpoint | Use |
| --- | --- |
| `GET /destinations`, `GET /destinations/{id}` | Definitions with observed state |
| `POST /destinations`, `PUT /destinations/{id}`, `PATCH /destinations/{id}`, `DELETE /destinations/{id}` | Create, replace, merge-patch or remove a destination, with `dry_run` and `allow_disruption` as for cameras |
| `POST /destinations/{id}/actions` | `{"action":"start"\|"stop"\|"restart"}`, transient |

```json
{
  "id": "youtube",
  "name": "youtube",
  "kind": "youtube",
  "enabled": true,
  "url": "rtmps://a.rtmps.youtube.com/live2",
  "has_key": true,
  "camera": "desk",
  "stream": "live",
  "autostart": false,
  "audio": "auto",
  "state": {
    "status": "live",
    "since": "2026-12-08T09:30:00Z",
    "restarts": 0,
    "audio": "silent",
    "last_error": null
  }
}
```

- **Status** is `stopped`, `starting`, `live`, `waiting-for-stream`,
  `reconnecting` or `disabled`. `live` means ffmpeg is connected and
  sending. It does not mean the platform shows the stream (see
  [Limits](#limits)).
- **Stream state** gains a read-only `destinations`: the IDs of the
  destinations that name the stream, each with its status.
- **Events.** A `destination` event carries `{id, status}`; `removed` when
  deleted.
- **Plans** gain two lists. `destinations` holds `{id, effect}`, with the
  effects `add`, `remove`, `update`, `restart` and `interrupt`. `warnings`
  holds `{code, message}`; the [device cameras](device-cameras.md) proposal
  uses the same list.
  - A change to `url`, `key`, `camera`, `stream` or `audio` restarts a
    started destination. Other changes restart nothing.
  - A camera change that restarts or removes a stream **interrupts** the
    started destinations that name it. Such a plan is disruptive: it reaches
    past the camera being edited, to a stream an audience may be watching.
  - Removing a camera or a stream clears `camera` and `stream` on the
    destinations that named it, as removing a camera removes it from its
    scene. The destinations are kept.
- **Actions.** `start` on a started destination and `stop` on a stopped one
  succeed and change nothing. Camera, scene and engine actions do not start
  or stop destinations; they only interrupt them.
- **Errors.** `404 destination_not_found`. `409 destination_not_ready` for a
  `start` without a camera or a key, and `409 destination_disabled`.
  Validation codes: `destination_stream_not_found`, `destination_duplicate`,
  `destination_protocol_unavailable`.

Engines without `destinations` refuse the section as an unknown field, as
0.8.0 does.

## Python client and CLI

- **Client.** `destinations()`, `get_destination(id)`,
  `put_destination(...)`, `patch_destination(...)`,
  `delete_destination(id)` and `destination_action(id, action)`.
- **CLI.** `vcam destinations` lists them with their status.
  `vcam destination add youtube --kind youtube --stream desk/live` creates
  one and reads the key from a prompt or from standard input, never from an
  argument, so it stays out of the shell history.
  `vcam destination start|stop youtube` runs the actions.

## Console (VCam Studio)

- **Destinations page** (a new page next to *Cameras* and *Scenes*): one
  card per destination with its status, the stream it sends, and *Go live*
  or *Stop*.
- **Editor**: the kind, the URL with presets, the key as a password field
  that shows *Key stored* and never the key, and a picker for the camera
  and stream. Plan warnings appear under the picker.
- **Go live** asks for confirmation. The dialog names the camera, the stream
  and the destination, and says the footage leaves this machine.
- **Cameras** (`CameraCard.vue`, `StreamRow.vue`): a *Live* tag on a stream
  that a destination is sending, and *Send to…* in the stream's menu.
- **Changes** (`PlanSummary.vue`, `DisruptionDialog.vue`): the destinations
  a change interrupts.
- **Overview** (`AttentionList.vue`): destinations that are `reconnecting`
  or `waiting-for-stream`.

Each part is shown only when the engine lists `destinations`.

## Desktop app

- **Permission.** A destination on the internet, such as YouTube, needs
  none: the app is not sandboxed, and ffmpeg makes the outbound
  connection. A destination on the local network, such as an RTMP server
  in the same building, comes under the local network permission of
  macOS, because the engine's ffmpeg runs as the app. The
  [input catalog](input-catalog.md#desktop-app) adds the usage string for
  it, `NSLocalNetworkUsageDescription`.
- **ffmpeg.** Homebrew's ffmpeg has `rtmps`.
- **Quitting while live.** Quitting VCam Studio stops the engine, and so
  every destination. The app asks before it quits while a destination is
  `live`.

## Docker

A destination needs outbound access from the container and nothing else: no
published port, no volume. The key is in the configuration file, so mount
that file from a place only its owner can read.

## Compatibility

- **Files.** Every existing file means the same. `destinations` is a new
  optional section.
- **IDs.** Destinations join the namespace of cameras, scenes and replays.
  No existing file has a destination, so no existing ID can collide.
- **API.** The endpoints, the `destination` event, the plan lists, the codes
  and the stream state field are additions allowed within v2.
- **Plans.** A camera change becomes disruptive only when it interrupts a
  started destination, which no existing configuration has.

## Limits

- **`live` is the engine's side.** Whether viewers see the stream depends on
  the platform: with YouTube, on the broadcast and its auto-start setting.
  vcam does not read the platform's state.
- **The key is visible in the host's process list** while a destination
  runs, as the credentials of a relay URL are today. ffmpeg cannot take it
  another way.
- **Video is copied.** A codec the platform does not take, or keyframes too
  far apart, need a transcoded stream on the camera.
- **Effects reach the audience.** A `flaky` or `frozen` sensor sends its
  dropouts and freezes to the destination too.
- **Interruptions.** A stream that restarts interrupts its destinations for
  a few seconds. Whether the platform continues the same broadcast after a
  reconnect is the platform's choice.
- **Upload bandwidth** is the stream's bitrate for each destination, on top
  of what RTSP readers use.

## Testing

- **Unit.** Validation and defaults per kind. The key never appears in
  responses, plans, events, logs or error messages. Round trips keep and
  clear the key. The ffmpeg command with and without stream audio. Plan
  effects: restart, interrupt, cleared references, and when a plan is
  disruptive. The status of a destination from its stream and its ffmpeg.
- **Live.** The engine's own MediaMTX binary with RTMP turned on stands in
  for a platform, as in the feasibility check. Start a destination and
  decode what the server received. Stop the camera: the destination is
  `waiting-for-stream`, then `live` again. Stop the server: `reconnecting`,
  then `live` again. A stream with credentials is sent too.
- **Opt-in.** A real YouTube stream, with the key from the environment.
- **Console.** e2e against the demo engine: create a destination, go live
  through the confirmation, see the *Live* tag, stop.
- **Docker.** The live check in the arm64 image, with `rtmps`.

## Alternatives considered

- **A second output of the camera's ffmpeg.** The publisher could send to
  MediaMTX and to the destination at once. A slow destination would then
  stall the camera's RTSP stream, starting or stopping a destination would
  restart the camera, and streams on a clock, which ffmpeg does not
  publish, would need another path.
- **Encoder settings on the destination.** It gives one place to tune for a
  platform, but adds a second encoding model next to streams. A stream
  already is one rendition of a sensor; a rendition for YouTube is one more
  stream.
- **MediaMTX starting the push** (`runOnReady`). MediaMTX can run a command
  when a path is ready. The key would then be in its generated
  configuration, and vcam would lose the supervision, the state and the
  redaction of that process.
- **Started state in the configuration** (`live: true`). Going live would
  then be a file change with a plan, and a stream would go public again
  after a restart because of a line someone forgot. `autostart` keeps that
  choice explicit.
- **Sending from the console or the desktop shell.** Headless and Docker
  engines would not have it, and the stream would stop with the window.

## Open questions

- **Other protocols.** SRT, RTSP push to another media server, HLS and WHIP
  ingest, each as a `kind`. Homebrew's ffmpeg has no `srt` protocol.
- **Keeping the key out of the process list**, and out of the file: a key
  file, an environment variable, or the macOS Keychain in VCam Studio.
- **A connection test** that does not go public. With YouTube's auto-start
  on, connecting is going live.
- **YouTube's API**: signing in, picking a broadcast, fetching the key, and
  reading the stream's health.
- **Bandwidth and bitrate** of a running destination in its state, read
  from ffmpeg's progress output.
- **A backup URL**, sent at the same time, which YouTube offers.
- **A time limit** after which a started destination stops on its own.
- **A virtual camera device** on the engine's host as a destination kind,
  so that video-call apps can use a vcam stream. It needs native code in
  VCam Studio.
