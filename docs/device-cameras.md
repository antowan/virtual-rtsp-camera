# Device cameras and encoder detection (camera model v2)

> **Status: partly implemented.** Encoder detection (`encoders`) is
> implemented, as [Encoders](camera-model.md#encoders) describes; device
> cameras (`device-cameras`) are proposed (#106). It adds to the
> [camera model v2](camera-model.md) under two new capabilities, `encoders`
> and `device-cameras`, following its
> [compatibility rules](camera-model.md#compatibility): a new `kind` value,
> new optional fields, new endpoints, no change to existing behaviour.

## Goal

A camera can publish a camera attached to the engine's host: the built-in
webcam of a Mac running the engine, or a USB camera on a Linux workstation.
It attaches like the other inputs:

| Input | Sensor `source` | Sensor `kind` | What the camera plays |
| --- | --- | --- | --- |
| Video file | `media/gate.mp4` | `file` | The file, looped |
| Live URL | `rtsp://…`, `udp://…` | `rtsp` or `udp` | An upstream device, relayed |
| Network capture | `media/lobby.pcap` | `capture` | A recorded camera, replayed ([capture cameras](capture-cameras.md)) |
| Local device | `device://…` | `device` | A camera attached to the engine's host |

The name is `device`, not "capture": in vcam a capture is a network capture.

A device delivers raw frames, so every device stream is encoded. The engine
therefore learns which encoders its ffmpeg can really use, hardware ones
included, and can pick one. That part (`encoders`) is useful for every
transcoded stream and ships first.

Out of scope:

- Microphones and audio. Device streams are video only.
- Screen capture. ffmpeg lists screens next to cameras on macOS; they need
  another OS permission and are left for later.
- Windows. The design leaves room for a DirectShow backend.
- Capturing in the browser, and image transforms on the feed (see
  [Alternatives considered](#alternatives-considered)).

## How it works

- **The device belongs to the engine's host**, not to the client. The
  engine lists the devices it can open, and a client shows that list. A
  client connected to a headless engine shows that engine's devices, or
  none. A client offers the source when the engine lists `device-cameras`.
- **ffmpeg opens the device** with its platform input: `avfoundation` on
  macOS, `v4l2` on Linux. The engine adds no native code.
- **One ffmpeg per device sensor** reads the device once, applies the
  sensor's effects, then scales and encodes each stream and publishes it
  through MediaMTX on the camera's port. This is the existing shared sensor
  pipeline (`shared-pipeline`, `build_sensor_command` in `ffmpeg.py`).
- **A device sensor is live.** It has no timeline: no loop, no offset, no
  scene. Rule 5 of the model already says so for live URLs.
- **Everything after the encoder is unchanged.** Paths, ports, credentials
  (5a), actions and [recordings](proposals/recordings.md) (5b) work as for any stream
  MediaMTX serves. Recording a device camera and using the recording as a
  file source turns a webcam into repeatable footage.

### Feasibility

Checked on an Apple silicon Mac with Homebrew ffmpeg 9.1:

- `ffmpeg -f avfoundation -list_devices true -i ""` lists the cameras without
  opening them and without an OS prompt. It printed `MacBook Pro Camera` and
  `MacBook Pro Desk View Camera`, each with a `uid`, and `Capture screen 0`.
- A 30-frame 640x360 test encode from `testsrc2` succeeded with
  `h264_videotoolbox` and `hevc_videotoolbox` in 0.2 s each.
- `h264_videotoolbox` offers `-realtime` and `-constant_bit_rate`; the
  `avfoundation` input offers `-framerate`, `-video_size`, `-pixel_format`
  and `-video_device_index`.

Checks run by spikes before implementation (#105; the hardware part of check 5 is still open, #125):

1. **Opening the camera** through the engine, with a main and a sub stream.
   *Settled* on the MacBook Pro Camera: one ffmpeg read
   `-f avfoundation -framerate 30 -video_size 1280x720 -pixel_format nv12`,
   split it, and published a 1280x720 main with `h264_videotoolbox` and a
   640x360 sub with `libx264` through MediaMTX. Both were readable after
   5 s and 10 s, and 60 of 60 frames decoded on each.
2. **Permission under a macOS app.** That a signed, hardened app that runs
   the engine, with the camera usage string and entitlement, gets the
   prompt under its own name when Homebrew's ffmpeg, started by the engine,
   opens the camera.
   *Settled* on macOS 26.6 with ffmpeg 9.1, with test apps signed ad hoc
   with the hardened runtime (no Developer ID was available). Each app ran
   a Python process that starts ffmpeg as the supervisor does, and ffmpeg
   read 60 frames of the MacBook Pro Camera. The prompts and their answers
   were read from the TCC log (`log show`, process `tccd`):
   - **The prompt names the app.** macOS attributes ffmpeg's request to the
     app responsible for the process tree, through the engine's Python. An
     app with `NSCameraUsageDescription` and
     `com.apple.security.device.camera` got the prompt under its own name
     when only ffmpeg asked, and ffmpeg waited until it was answered, then
     ran (first frame 4.3 s after start, including the click). When the app
     asked first (`AVCaptureDevice.requestAccess`), the prompt also named
     the app and ffmpeg's first frame came 0.7 s after start.
   - **Without the entitlement**, a hardened app gets no prompt. The app
     run had neither the entitlement nor the usage string; macOS denied the
     request ("Prompting policy for hardened runtime … requires
     entitlement"), but ffmpeg was not told. It waited for access until
     killed, and ignored `SIGTERM` while waiting.
   - **A refusal fails at once.** Once the user clicked Don't Allow, ffmpeg
     exited in 0.13 s with code 251 and `Failed to create AV capture input
     device: Cannot use MacBook Pro Camera`, on that run and on the next
     one, which asked nothing.
   - **Under `launchd`**, an engine started directly (as
     [`vcam service install`](service.md) does) is its own responsible
     process: the prompt asks for its interpreter (`python3.14`), and an
     Allow grants the camera to that interpreter, for every script it runs
     as a service. A launchd job whose program is the executable inside an
     app that has access inherits the app's access, without a prompt.

   So:
   - The engine stops a device ffmpeg with `SIGKILL` after a deadline, in
     probe and at start, and reports `device_unavailable`. A device ffmpeg
     that exits before its first frame, as on a refusal, gets the same
     reason with ffmpeg's last message, so the engine needs no matching of
     ffmpeg's text.
   - An app that runs the engine declares the usage string and the
     entitlement, and asks for access itself before it turns devices on
     (see [Apps that run the engine](#apps-that-run-the-engine)): the prompt
     then comes on the user's click instead of in the middle of a start,
     where it would count against the deadline.
   - A Developer ID signature should change only how macOS keys the grant
     (team and bundle ID rather than the code hash of an ad hoc build), not
     which app the prompt names. That was not run.
3. **Listing a device's formats on macOS.** ffmpeg prints them only when an
   open fails on an unsupported format. Whether that needs camera access
   decides how [probe](#control-api-v2) behaves. *Settled:* it needs no
   access. With camera access never asked for:
   - An unsupported `-video_size` (`1x1`) makes ffmpeg print the sizes and
     frame-rate ranges and exit at once, without turning the camera on:
     `640x480`, `1280x720`, `1920x1080`, `1080x1920`, `1760x1328`,
     `1328x1760` and `1552x1552`, each at 15 to 30 fps.
   - A supported size with an unsupported `-pixel_format` prints the pixel
     formats (`uyvy422`, `yuyv422`, `nv12`, `0rgb`, `bgr0`), but ffmpeg
     then goes on to open the camera, so probe must kill it once the list is
     printed.

   The device list also shows `MacBook Pro Desk View Camera`, a second
   device of the same camera, and `Capture screen 0`, which the backend
   drops.
4. **Rate control and keyframes** of the VideoToolbox encoders against the
   settings a stream can set (`bitrate`, `gop`). *Settled* on an Apple
   silicon Mac with ffmpeg 9.1, with 10 s of a 720p30 test
   pattern, clean and with noise, at 800k, 2M and 4M:
   - Keyframes fall exactly every `gop` frames with `-g` and `-keyint_min`,
     as with libx264.
   - With `-maxrate` equal to `-b:v`, as libx264 gets, VideoToolbox lands at
     about 70 % of the bitrate (1.40 Mb/s for 2M).
   - With `-b:v` alone the average is on target, but a noisy picture peaks
     at about twice the bitrate over one second.
   - With `-maxrate` and `-bufsize` at 1.5x the bitrate, the average is on
     target and the one-second peak is 1.2x to 1.4x the bitrate, against
     1.1x to 1.2x for libx264. `-constant_bit_rate 1` peaks higher.

   So VideoToolbox gets `-maxrate` and `-bufsize` at 1.5x the bitrate.
5. **v4l2** in the Docker image with a USB camera passed in, and
   `h264_nvenc` on the Linux workstation.
   *Partly settled,* in the image only, built from `main` on Docker
   Desktop (arm64):
   - Its ffmpeg (Debian 7.1) has the `video4linux2` input and lists
     `h264_nvenc` and `hevc_nvenc`. Without a GPU, `h264_nvenc` is listed
     and fails to open, as [Detection](#detection) expects.
   - The image runs as the user `vcam`, which is in no `video` group, so a
     passed-in device needs `--group-add` with the device's group (see
     [Docker](#docker)).

   Opening a USB camera with `v4l2` in the image, and `h264_nvenc` on a host
   with an NVIDIA GPU, are still to run on hardware (#125). Until then the
   NVENC row of [Options per encoder](#options-per-encoder) stays
   provisional.

## Encoders

Capability `encoders`. Today a transcoded stream uses `libx264` or `libx265`
unless `video.encoder` names another ffmpeg encoder, and the engine does not
know whether that encoder works. MediaMTX does not encode, so it needs
nothing.

### Detection

On first need (`GET /encoders`, a plan, or a stream with `encoder: auto`) the engine tests each candidate that its ffmpeg lists:

| Platform | H.264 | H.265 |
| --- | --- | --- |
| macOS | `h264_videotoolbox` | `hevc_videotoolbox` |
| Linux (usable only with an NVIDIA GPU) | `h264_nvenc` | `hevc_nvenc` |
| Any | `libx264` | `libx265` |

The test encodes 30 frames of `testsrc2` at 640x360 to `null`, with the
options the engine would use, and has 10 s to finish. Being listed by
`ffmpeg -encoders` is not enough: an NVENC build without a GPU lists
`h264_nvenc` and fails to open it. Results are kept while the engine runs,
and `POST /diagnostics/doctor` runs the tests again. Other encoders (VA-API,
Quick Sync, AMF) join the table once a live test covers them; until then
they stay available by name.

### `encoder: auto`

`video.encoder` accepts `auto`: the usable hardware encoder for the stream's
`codec`, or the software encoder when there is none. It is resolved when the
change is planned, and the plan and the stream's state name the result.

- **Default.** Unset keeps meaning the software encoder for file, live and
  capture sensors, so existing files produce the same bitstream. Device
  streams, which are new, default to `auto`.
- **On a clock.** A stream rendered on a camera or scene clock
  (`sync-transcode`) resolves `auto` to the software encoder. Renders must
  loop frame-locked, and no hardware encoder has been checked for that.
- **Failure.** A hardware encoder that fails while running fails its stream
  like any publisher error. The engine does not switch encoder on its own.
- **Named encoders.** Any other value is passed to ffmpeg as today. The plan
  warns with `encoder_unusable` when detection tested it and it failed.

### Options per encoder

| Encoder | Options added | Notes |
| --- | --- | --- |
| `libx264`, `libx265` | `-preset <preset> -tune zerolatency` | As today |
| `*_videotoolbox` | `-realtime 1 -bf 0`, and `-maxrate` and `-bufsize` at 1.5x `bitrate` | `preset` does not apply (check 4) |
| `*_nvenc` | None; `-maxrate` at `bitrate` and `-bufsize` at 2x | `preset` does not apply; to revisit after check 5 |

`bitrate`, `gop` and `-pix_fmt yuv420p` apply to every encoder as today;
only VideoToolbox gets a different rate cap.

## Configuration

```yaml
version: 2
devices:
  enabled: true               # default false; see Privacy
cameras:
  - id: desk
    sensors:
      - id: cam
        source: device://default
        format: {resolution: 1280x720, fps: 30}
    streams:
      - {name: main, sensor: cam}
      - {name: sub, sensor: cam, video: {resolution: 640x360, bitrate: 800k}}
```

The shortest form, one sensor with `source: device://default` and one `main`
stream, is what `vcam camera add device://default --name desk` writes.

### Source

`device://<id>` names a device of the engine's host. The kind comes from the
scheme.

- `id` is the value `GET /devices` returns: the device's unique ID when
  ffmpeg reports one (macOS with a recent ffmpeg, `/dev/v4l/by-id` names on
  Linux), otherwise a slug of its name, such as `macbook-pro-camera`.
- A hand-written slug is accepted when it matches exactly one device.
- `device://default` is the first camera the host lists.
- The engine resolves the ID to the host's current device index or path
  each time it starts the sensor, so replugging a camera does not break the
  configuration.

### Sensor fields

Device sensors keep the common fields `id`, `source`, `source_timeout` and
`simulation`, and add one:

| Field | Default | Notes |
| --- | --- | --- |
| `format` | chosen by the engine | `{resolution, fps, pixel_format}`, each optional; must be a format the device offers |

Without `format`, the engine picks the device's largest format up to
1920x1080 at the rate closest to 30 fps. `loop`, `realtime` and
`start_offset` are refused, as for live URLs.

### Stream rules

- **Always encoded.** `mode: auto` resolves to `transcode`, and `mode: copy`
  is refused with `validation_failed`.
- **Defaults.** A stream without `video` settings is encoded at the sensor's
  format, with `encoder: auto`, a keyframe every 2 s, and a bitrate of 4M at
  1080p, 2M at 720p and 800k below.
- **No rendition source and no audio.** A stream of a device sensor cannot
  set `source` or `audio`.
- **Effects** apply as on a relay, to every stream of the sensor.

### Model rules

- **Rule 5** counts device sensors as live. A camera can have several device
  sensors, or device and URL sensors together, and cannot join a scene.
- **One sensor per device.** Two sensors of the engine cannot name the same
  device (`device_in_use`). On Linux a device has one reader; one rule for
  every platform keeps a configuration portable.

### Privacy

A device camera puts what a room's camera sees on the network. Three things
keep that deliberate:

- `devices.enabled` is `false` by default. While it is off, `GET /devices`
  lists nothing and a device sensor is refused with `devices_disabled`.
  Turning it on is a configuration change, with a plan like any other, and
  restarts nothing.
- The engine never creates a device camera on its own, and
  `device://default` is resolved only for a camera a user created.
- A device is open only while its camera is enabled and running. Stopping or
  disabling the camera closes the device, and the host's camera indicator
  goes off.

The camera's streams are served on `server.host` like every stream, which is
`0.0.0.0` by default. Camera credentials (5a) protect them.

## Engine

- **Backends** (`devices.py`): `avfoundation` and `v4l2`, each with three
  functions: list the devices, probe one, and build ffmpeg's input options.
  The macOS backend keeps video devices and drops screens. The Linux backend
  keeps capture-capable nodes only; a UVC camera also exposes a metadata
  node.
- **Start.** The supervisor resolves the ID, then starts the sensor's
  ffmpeg with the device's index or path, `format` as input options, and the
  shared sensor pipeline after it.
- **Missing device.** A device that is not attached is admitted with a
  warning, like a relay whose upstream is down. Its streams are
  `waiting-for-source` and the engine retries with the relay backoff.
  Unplugging a running device ends ffmpeg, and the streams go back to
  `waiting-for-source`.
- **Access refused.** When the OS refuses the device, ffmpeg cannot open it,
  and the engine treats it like a missing device: `waiting-for-source`, with
  the reason `device_unavailable` and ffmpeg's message in the stream's
  state. A refusal by the user ends ffmpeg at once (`Cannot use <device>`);
  access that is never granted leaves ffmpeg waiting, and the engine kills
  it after its deadline (check 2). The engine cannot read the OS permission
  itself; the app that runs it can (see
  [Apps that run the engine](#apps-that-run-the-engine)).
- **Admission** refuses a `format` the device does not offer
  (`device_format_unsupported`) when the device's formats are known.
- **Test backend.** With `VCAM_DEVICE_BACKEND=test` the engine lists one
  device, `test-pattern`, read from ffmpeg's `testsrc2`. It delivers raw
  frames like a device, so the whole path runs on machines without a camera.

## Control API v2

Capability `encoders`:

- `GET /encoders` returns each tested encoder as `{name, codec, hardware,
  usable}`, and `auto`, the encoder `auto` resolves to per codec.
- `POST /diagnostics/doctor` runs detection again and includes the result.
- Stream state gains a read-only `encoder`, the encoder in use.

Capability `device-cameras`, listed when the engine's ffmpeg has a device
input for the host's platform, whether or not `devices.enabled` is on:

- `GET /devices` returns `{enabled, backend, devices}`. Each device is
  `{id, name, source, present, in_use_by}`, where `source` is the value to
  put in a sensor. `in_use_by` is a list of `{camera, sensor}`, as for the
  feeds and inputs of the [input catalog](input-catalog.md). A device has
  at most one entry, because one sensor can use it.
- `POST /devices/probe` with `{"source": "device://…"}` returns the device's
  formats as `[{resolution, fps, pixel_formats}]`. It may open the device
  for a moment, so the camera indicator can blink. Results are kept until
  the device is unplugged.
- **Sensors.** `kind` gains the value `device`, read-only and derived from
  `source`. Device sensors carry `format` and a read-only
  `device: {name, present}`.
- **Validation codes:** `devices_disabled`, `device_in_use`,
  `device_not_found` for a slug that matches several devices or a malformed
  ID. **Admission reason code:** `device_format_unsupported`.
- **Plans** show what `auto` resolves to for each stream that sets it
  (device streams default to it), and warn when a device is not attached.

Engines without `device-cameras` refuse a `device://` source as an invalid
source, as 0.8.0 does.

## Python client and CLI

- **Client.** `devices()`, `probe_device(source)` and `encoders()`. A device
  camera is created with `create_camera()`.
- **CLI.** `vcam devices` lists the host's devices and whether they are
  enabled. `vcam camera add device://…` creates a device camera and says how
  to turn `devices.enabled` on when it is off. `vcam doctor` lists the
  encoders and which one `auto` picks.

## Clients

What a client gets from the engine to offer device cameras. Each part
applies only when the engine lists its capability.

- **Source.** With `device-cameras`, a client can offer a local device as a
  source: `GET /devices` lists the devices with the `source` to put in a
  sensor, and `POST /devices/probe` gives the formats a sensor's `format`
  may name. While `enabled` is `false`, turning devices on is a
  configuration change, so a client can show its plan before applying it.
- **Streams.** Device streams are always encoded; a client does not offer
  `mode: copy` for them. Stream state's `encoder` names the encoder in use.
- **Encoders.** With `encoders`, `GET /encoders` gives the values a client
  can offer for `video.encoder`: `auto`, each usable encoder, and any other
  name typed by the user.
- **Live cameras.** `kind: device` is live, like `rtsp` and `udp`: a camera
  whose sensors are all of these kinds has no timeline.
- **Missing or refused.** A device that is not attached, or that the OS
  refuses, leaves its streams `waiting-for-source` with the reason
  `device_unavailable`, and the sensor's `device.present` tells the two
  apart.

## Apps that run the engine

An app that starts the engine on a Mac, such as a desktop app that bundles
a frozen engine, owns the camera permission (check 2):

- **Permission.** macOS asks the app responsible for the engine's process,
  not ffmpeg. The app declares `NSCameraUsageDescription` in its
  `Info.plist` and is signed with `com.apple.security.device.camera`.
  Under the hardened runtime, an app without the entitlement gets no
  prompt and ffmpeg waits forever; the engine reports `device_unavailable`
  after its deadline.
- **Asking.** The app asks for camera access itself, on the user's click,
  before it turns `devices.enabled` on, and can open System Settings on the
  camera privacy pane when access is denied. If it does not, the prompt
  still names the app, but comes when ffmpeg first opens the camera, and
  the time the user takes counts against the engine's deadline.
- **ffmpeg.** The ffmpeg the engine starts runs with the app's camera
  access. After a refusal, it fails at once.
- **Running as a service.** A launchd job whose program is inside the app
  (for example a frozen engine in the app's bundle) has the app's camera
  access. A launchd job that starts the engine from a Python outside the
  app does not: macOS asks for that Python instead.
- **Tests.** CI runners have no camera. An app's tests use the engine's
  test backend (`VCAM_DEVICE_BACKEND=test`).

## Docker

On Linux, pass the device and its group, and turn devices on:

```bash
docker run --device /dev/video0 --group-add "$(stat -c %g /dev/video0)" … vcam
```

The image runs as the user `vcam`. `--group-add video` names the `video`
group of the image, which matches the host only when both use the same
group ID; the host's group ID always does.

Docker Desktop on macOS and Windows cannot pass a camera into a container.
On a Mac, device cameras need the engine running natively: in an app that
bundles it, or with `vcam run`.

## Compatibility

- **Files.** Every existing file means the same. `devices` is a new optional
  section, `device://` a new source scheme and `format` a new optional
  field.
- **Encoders.** No existing stream changes encoder: `auto` is used only
  where a file asks for it, and by device streams.
- **API.** `kind: "device"`, the new endpoints, codes and state fields are
  additions allowed within v2.

## Limits

- **Video only**, and no timeline: a device camera cannot loop, start at an
  offset or join a scene.
- **Hardware encoders** produce a different bitstream from `libx264` at the
  same settings, and less quality at low bitrates. Tests that compare
  encoded output should name their encoder.
- **ffmpeg is the user's.** The engine does not bundle it, so the device
  input and the encoders depend on the installed build. Detection reports
  what that build can do.
- **macOS services.** An engine started by `launchd`
  ([service](service.md)) makes macOS ask for camera access in the name of
  its Python interpreter, and an Allow applies to everything that
  interpreter runs as a service. Prefer running device cameras in an app
  that holds the permission, or with `vcam run` from a terminal that has
  it.

## Testing

- **Unit.** Kind inference from `device://`. Validation: refused timeline
  fields, copy mode, rendition source and audio; `devices_disabled`;
  `device_in_use`; ID matching by unique ID and by slug. Parsing of the
  device lists of both backends, with screens and metadata nodes dropped.
  `auto` resolution per codec, on and off a clock. The ffmpeg command for
  one and for several streams.
- **Live.** The test backend with a main and a sub stream: both decode at
  their sizes. Detection on the host. `auto` on a file camera's transcoded
  stream. An unplugged device (the test backend removed) goes to
  `waiting-for-source` and comes back.
- **Hardware, opt-in.** A real camera on macOS and on Linux, through the
  same checks.

## Alternatives considered

- **Capturing in the browser** (`getUserMedia`, sent to MediaMTX over
  WebRTC). It captures the viewer's machine, not the engine's, stops when
  the window closes while the engine keeps streaming, and needs WebRTC
  ingest turned on. It may come back as a separate feature, "send this
  browser's camera to a remote engine".
- **A native capture helper in an app that runs the engine.** It gives
  full control of AVFoundation, but splits the feature between the engine
  and that app, leaves headless and Linux engines without it, and adds a
  second media pipeline.
- **Publishing through ingest by hand.** With `ingest: {}`, a user can run
  their own ffmpeg against the device and relay the result. That needs no
  new code, and gives no listing, no supervision, no permission flow and
  nothing for a client to list.
