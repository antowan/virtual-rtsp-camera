# Input catalog (camera model v2)

> **Status: partly implemented.** Setting the media roots through the API
> (`asset-roots`), simulator feeds (`ingest-feeds`), saved inputs
> (`network-inputs`) and ONVIF discovery (`onvif-discovery`) are
> implemented in the engine; the rest is proposed (see
> [Implementation status](#implementation-status)). It adds to the
> [camera model v2](camera-model.md) under four new capabilities,
> `asset-roots`, `ingest-feeds`, `network-inputs` and `onvif-discovery`,
> following its
> [compatibility rules](camera-model.md#compatibility): new optional fields,
> new endpoints, a new source scheme, no change to existing behaviour. It also
> places two designs that each cover one input,
> [capture cameras](capture-cameras.md) and
> [device cameras](device-cameras.md), in one plan.

## Implementation status

Implemented:

- **`asset-roots`.** `PUT /assets/roots`, described in
  [Assets](camera-model.md#assets), and `put_asset_roots()` and `assets()`
  in the Python client.
- **`ingest-feeds`.** `GET /ingest`, `POST /ingest/manifest`, `PUT /ingest`,
  `DELETE /ingest` and the `ingest` event, described in
  [Simulator ingest](camera-model.md#simulator-ingest); `ingest()`,
  `ingest_manifest()`, `put_ingest()` and `delete_ingest()` in the Python
  client; and `vcam ingest`. Three points differ from the first proposal
  and are marked below: the two writes, feeds listed while a camera reads
  them, and the address a manifest camera reads.

- **`network-inputs`.** The `inputs` section of a version 2 file, the
  `input://` source, the six `/inputs` endpoints and the `input` event,
  described in [Saved inputs](camera-model.md#saved-inputs); `inputs()`,
  `input()`, `create_input()`, `replace_input()`, `patch_input()` and
  `delete_input()` in the Python client; and `vcam inputs list`, `add` and
  `remove`. The points that differ from the first proposal are marked
  below, the main one being that the scan and the lookup moved to a
  capability of their own.
- **`onvif-discovery`.** `POST /inputs/scan`, `POST /inputs/describe` and
  the `scan_busy`, `scan_blocked` and three `onvif_` codes, described in
  [ONVIF discovery](camera-model.md#onvif-discovery); `scan_inputs()` and
  `describe_input()` in the Python client; and `vcam inputs scan` and
  `describe`. It is tested against a fake device on loopback; the spike
  against real cameras is not finished (see [Order of work](#order-of-work)).
  The points that differ from the first proposal are marked below.

Not yet:

- **Console and desktop app.** They live in the console repository and
  follow each engine release.

## Goal

A user who creates a virtual camera picks its input from what the engine can
reach, instead of typing a path or a URL. Each kind of input is found in its
own way, and all of them end as a sensor `source`:

| Input | Found by | Sensor `source` | Engine support in 0.8.0 |
| --- | --- | --- | --- |
| Video file | Listing the engine's media roots | `media/gate.mp4` | Plays and is listed; roots are set by hand |
| Network capture | Listing the engine's media roots | `media/lobby.pcap` | Listed and probed; plays only as a `replays:` entry. A sensor source from 0.9.0 |
| Simulator feed | Listing what publishes to the engine's ingest | `rtsp://127.0.0.1:8654/sim/…` | Plays as a relay; nothing lists the feeds |
| Network camera | ONVIF discovery, or an address | `input://north-gate` | Plays as a relay from a typed URL; no discovery |
| Local device | Listing the cameras of the engine's host | `device://…` | Not supported |

The catalog is what the console shows: one Inputs page with a tab for each
kind of input the engine offers, and one source step in the camera editor
that picks from it.

Out of scope:

- Uploading files through the API. It stays an
  [open question](camera-model.md#open-questions) of the model.
- ONVIF device emulation, where vcam answers as an ONVIF camera. That is the
  opposite direction (see [Alternatives considered](#alternatives-considered)).
- PTZ, events and audio of discovered cameras. Discovery reads stream URLs
  only.
- Ground truth and timing metadata of the simulator. vcam relays its video.

## How it works

- **The engine finds inputs, the console shows them.** An input must be
  reachable from the engine's host: a file on its disk, a camera on its
  network, a device on its USB bus. The console may run on another machine,
  in a browser that can do none of this. So every listing is an engine
  endpoint, and a console connected to a remote engine shows that engine's
  inputs.
- **One endpoint per kind, each behind a capability.** Files, feeds, network
  cameras and devices are found by different means and fail in different
  ways. The console shows them on one page, a tab per kind, and hides a
  kind whose capability is missing.
- **Nothing is found in the background.** The engine lists files and feeds
  when asked, scans the network only on a request, and opens a device only
  for a running camera.
- **A listed input gives the value to put in `source`.** The camera, sensor
  and stream model does not change. Only saved network cameras are
  referenced by ID, because they hold credentials
  (see [Network cameras](#network-cameras)).

## What exists today

Checked on the 0.8.0 release, on `main`, and on the unmerged branches named
below, before any part of this proposal was implemented.

| Input | Engine | Catalog | Console (VCam Studio 0.2.0) |
| --- | --- | --- | --- |
| Video file | `file` sensor | `GET /assets` and `POST /assets/probe` over `control.media_roots` (capability `assets`) | Media page and file picker |
| Network capture | `replays:` entries, read-only in the API. As a sensor source: on `main` for 0.9.0 (capability `capture-cameras`) | `/assets` lists and probes `.pcap` and `.pcapng` | Read-only Replays page; captures are left out of Media |
| Simulator feed | `ingest` section: a separate MediaMTX the simulator publishes to, and cameras that relay it | `vcam import-sim` reads the simulator's manifest; CLI only, writes a version 1 file | None |
| Network camera | Relay of `rtsp://` and `udp://` URLs | None | URL typed by hand |
| Local device | None. Proposed in [Device cameras](device-cameras.md), not implemented | None | None |

*Since then:* the console's Media and Replays pages became one Inputs page,
with a tab per kind (see [Console](#console-vcam-studio)). The table keeps
what VCam Studio 0.2.0 had.

Two findings shape the plan:

- **Files need no scanner.** The engine reads its media roots on each
  request, so a file copied into a root is listed at once, and a change of
  roots needs no restart. What is missing is a way to set the roots from
  the console.
- **The simulator's protocol is already fixed.** It publishes RTSP over TCP
  to the engine's ingest and describes its cameras in `sim-streams.json`
  (schema `eais-sim-streams/1`); see
  [Live sources and simulator ingest](configuration.md#live-sources-and-simulator-ingest).
  The engine tests this with a synthetic publisher, not with the Unity
  build.

## Video files

Capability `asset-roots`. Listing and probing stay as they are
([Assets](camera-model.md#assets)).

- **Setting the roots.** `PUT /assets/roots` with `{"roots": ["media",
  "/srv/vcam/clips"]}` replaces `control.media_roots`. It is a configuration
  change: it takes `If-Match` and `dry_run`, goes through the plan and
  restarts nothing. The roots are validated as in the file, with at most 64
  roots of at most 1024 characters each.
- **A root that does not exist** is accepted, and listed as unavailable. The
  folder can be created or mounted afterwards.
- **Removing a root** changes what is listed, not what plays. A sensor
  source is a path, so cameras that use files under a removed root keep
  playing.
- **Access.** A client that holds the control token can already apply a
  configuration with any root, so the endpoint gives it nothing new. Roots
  stay the only directories the API lists or probes.

Before `asset-roots`, the roots change only through a whole configuration
document (`/config/plan` and `/config/apply`) or by editing the file.

## Network captures

Nothing to add. [Capture cameras](capture-cameras.md) makes a capture a
sensor source (capability `capture-cameras`), and `/assets` already lists
and probes captures. The engine part is on `main` for 0.9.0; its
[implementation status](capture-cameras.md#implementation-status) lists
what is still to come. The console part is listed in that document; its
Inputs page already lists captures, and the legacy replays, in a *Captures*
tab.

## Simulator feeds

Capability `ingest-feeds`. The tollgate simulator (a Unity real-time 3D
engine) publishes each of its cameras to the engine's ingest:

```text
simulator ── RTSP/TCP ──▶ rtsp://sim:<password>@host:8654/sim/<camera-id>   ingest (MediaMTX)
camera sensor source      rtsp://127.0.0.1:8654/sim/<camera-id>             relayed like any live URL
```

- **`GET /ingest`** describes the ingest and what publishes to it now:

  ```json
  {
    "enabled": true,
    "host": "127.0.0.1",
    "rtsp_port": 8654,
    "publish_url": "rtsp://sim@127.0.0.1:8654/sim/<camera-id>",
    "password_set": false,
    "feeds": [
      {
        "id": "anpr-front",
        "path": "sim/anpr-front",
        "source": "rtsp://127.0.0.1:8654/sim/anpr-front",
        "ready": true,
        "tracks": ["H264"],
        "in_use_by": [{"camera": "anpr-front", "sensor": "cam"}]
      }
    ]
  }
  ```

  `feeds` comes from the ingest server's path list, which the engine
  already reads for its own cameras (`MediaMTXClient.list_paths`). `source` is
  the value to put in a sensor. The password is never returned. Without an
  `ingest` section the answer is `{"enabled": false, "feeds": []}`.
  - *As implemented:* a feed that a camera reads is listed even while it
    does not publish, with `ready: false`, so a client can show which feed
    a waiting camera is waiting for.
  - *As implemented:* an ingest that listens on every interface has no
    address of its own. `GET /ingest?host=` takes the address the simulator
    reaches the engine at, as `GET /urls` does, and uses it in `publish_url`.
- **Resolution and frame rate** of a feed come from
  `POST /diagnostics/probe` with its `source`, as for any live URL.
- **Events.** An `ingest` event, `{id, ready}`, says when a feed starts or
  stops publishing.
- **Manifest.** `POST /ingest/manifest` takes the content of
  `sim-streams.json` and returns the version 2 cameras it describes, one
  sensor and one `main` stream each, with the manifest's resolution, frame
  rate and codec as `video` settings. It creates nothing: the client sends
  the cameras it keeps to `POST /cameras`. It uses the validation of
  `vcam import-sim`.
  - *As implemented:* the manifest's `ingest_url` is the address the
    simulator publishes to, which the engine cannot always read (a
    container name, or the engine's address on the network, where only
    loopback may read without a password). A camera whose `ingest_url` is
    `sim/<id>` on this engine's ingest port gets the feed's `source`
    instead. Other URLs are kept.
- **A feed that is not publishing** can be used. Its camera is
  `waiting-for-source` and connects when the simulator starts, as a relay
  does today.
- **Turning the ingest on** is a configuration change (`ingest: {}`). Today
  it restarts every camera, and the plan says so
  (see [Open questions](#open-questions)).
  - *As implemented:* `PUT /ingest` makes that change, and `DELETE /ingest`
    undoes it. The first proposal had no write: a client would send a whole
    configuration document. It cannot, because the document it reads has
    its passwords redacted. `PUT /ingest?dry_run=true` with `{}` is the
    plan the console shows before turning the ingest on.

A simulator camera is a live relay: it has no timeline and cannot join a
scene. The simulator keeps its own cameras in step.

## Network cameras

Three parts: inputs saved in the configuration (capability
`network-inputs`), then a scan that finds ONVIF devices and a lookup that
reads a device's stream URLs (capability `onvif-discovery`).

*As implemented:* the first proposal had one capability for the three. A
client shows a feature when its capability is listed, and saved inputs
need no network code, so they came first under `network-inputs`. An engine
that lists it without `onvif-discovery` saves cameras from a typed URL
only.

### Saved inputs

A saved input is a network camera the engine knows by name:

```yaml
version: 2
inputs:
  - id: north-gate
    name: North gate
    url: rtsp://192.0.2.10/stream1
    auth: {username: operator, password: gate-pass}
    renditions:
      - {name: sub, url: rtsp://192.0.2.10/stream2}
    onvif: {service: "http://192.0.2.10/onvif/device_service", uuid: 5f5a69c2-e0ae-504f-829b-00408cdd5ab1}
cameras:
  - id: gate
    sensors: [{id: cam, source: input://north-gate}]
    streams:
      - {name: main, sensor: cam}
      - {name: sub, sensor: cam, source: input://north-gate/sub}
```

| Field | Default | Notes |
| --- | --- | --- |
| `id` | required | Unique among inputs, `[A-Za-z0-9][A-Za-z0-9_.-]*` |
| `name` | `id` | Display name |
| `url` | required | `rtsp://` or `udp://`, without user info |
| `auth` | none | `{username, password}` for `url` and every rendition |
| `renditions` | none | `[{name, url}]`: the device's other renditions, such as its sub stream |
| `onvif` | none | `{service, uuid}`: where the device was found. Kept for display and for a later lookup |

*As implemented:* `auth` needs an `rtsp://` `url` and is sent to the
`rtsp://` URLs of the input only; a UDP stream has no login. A username
and a password may hold any printable character, unlike a camera's own
`auth`, which is limited to what the media server accepts: these are
another device's credentials. An input has at most 16 renditions.

- **Reference.** A sensor names an input with `source: input://<id>`, and a
  stream names one of its renditions with `source: input://<id>/<name>`.
  This is the [upstream rendition](camera-model.md#relay) of the model, so a
  device with a main and a sub stream becomes one camera with one sensor.
- **Kind.** The sensor's `kind` stays `rtsp` or `udp`, from the input's URL.
  A read-only sensor field `input` gives the input's ID.
  - *As implemented:* only sensors that read an input have the field, and
    their `credentials` tells whether the input has `auth`.
- **Credentials** are stored once. Responses give `auth.username` and never
  the password; an `auth` without `password` keeps the stored one, as for
  [camera credentials](camera-model.md#addressing).
- **Changing an input.** A change of `url`, `auth` or a rendition restarts
  the cameras that use it, and the plan lists them. A change of `name`
  restarts nothing.
  - *As implemented:* those cameras are not the resource being edited, so
    the plan is disruptive and the write needs `allow_disruption=true`.
    Each carries the reason `input <id> changes`.
- **Removing an input** that a camera uses is refused with
  `409 input_in_use` and the list of cameras.
  - *As implemented:* `details` holds `cameras`, the IDs, and `in_use_by`,
    the `{camera, sensor}` pairs. Removing a rendition that a stream reads
    is refused as an unknown reference (`422 validation_failed`,
    `input_not_found`).
- **Typed URLs keep working.** A sensor with an `rtsp://` or `udp://`
  source behaves as today. Saving an input is optional.

A reference, not a copy, because the API never returns a stored password: a
console could not copy a saved URL into a sensor later. It also means a
camera's password is changed in one place.

### Discovery

`POST /inputs/scan` looks for ONVIF devices and returns what answered:

```json
{"devices": [{"uuid": "5f5a69c2-…", "name": "AXIS P1375", "hardware": "P1375",
              "address": "192.0.2.10",
              "service": "http://192.0.2.10/onvif/device_service",
              "input": null}]}
```

- **On the network.** With `{"timeout": 3}` (1 to 10 s) the engine sends one
  WS-Discovery probe for network video transmitters to `239.255.255.250:3702`
  and collects the answers. `name` and `hardware` come from the device's
  scopes. `input` is the saved input with the same `uuid`, if any.
- **By address.** With `{"address": "192.0.2.10"}` the engine probes that
  host alone, then tries its usual device service URL. This is the way when
  multicast does not reach the device: a routed network, or an engine in a
  Docker bridge network (see [Docker](#docker)).
- **On request only.** The engine never scans on its own and keeps no list.
  One scan runs at a time; a second one is refused with `429 scan_busy`, as
  a probe is when its workers are busy.

*As implemented:* the spike showed that a Windows PC answers a probe for
network video transmitters with its own WS-Discovery service, so answers
without that type and without ONVIF scopes are left out. `uuid` drops the
`urn:uuid:` prefix, as saved inputs keep it. A device listing several
service URLs, link-local IPv6 ones among them, is given the one at the
address that answered. A probe the system refuses to send is
`503 scan_blocked`, which is how a macOS denial of local network access
shows, so a client can explain it instead of showing an empty list. A
device found by address through its usual URL has no `uuid`, `name` or
`hardware`.

### Lookup

`POST /inputs/describe` with `{"service": "http://…/onvif/device_service",
"username": …, "password": …}` reads the device and returns its stream
URLs:

```json
{"device": {"manufacturer": "AXIS", "model": "P1375", "serial": "00408CDD5AB1"},
 "profiles": [
   {"token": "profile_1", "name": "main", "codec": "h264", "resolution": "1920x1080",
    "fps": 30, "url": "rtsp://192.0.2.10/stream1"},
   {"token": "profile_2", "name": "sub", "codec": "h264", "resolution": "640x360",
    "fps": 15, "url": "rtsp://192.0.2.10/stream2"}]}
```

- **Calls.** `GetSystemDateAndTime`, `GetDeviceInformation`,
  `GetCapabilities`, then `GetProfiles` and `GetStreamUri` on the media
  service. The Media2 service is used when the device has one, for H.265
  profiles.
- **Authentication.** WS-Security username token with a password digest,
  and HTTP digest when the device asks for it.
- **Credentials** are used for the call and are neither stored nor logged.
  Returned URLs carry no user info.
- **Errors.** `onvif_unreachable`, `onvif_unauthorized`, and
  `onvif_unsupported` for a device without a media service.

The client then saves an input with `POST /inputs`: the profile with the
largest picture as `url`, the others as `renditions`, and the credentials
it just used as `auth`. Cameras that do not speak ONVIF are saved the same
way from a typed URL.

*As implemented:*

- **Draft input.** The answer carries `input`, the input described above
  without `id` and `auth`, so the console and the CLI do not each build it.
  Renditions are named after their profiles and keep distinct RTSP URLs
  only. A `uuid` in the request, from the scan, is copied into its `onvif`.
- **Saved inputs.** `{"input": "north-gate"}` describes a saved input's
  device with its stored credentials, and the draft then carries the
  input's `id`, ready for a `PATCH`. This is the start of refreshing an
  input by `uuid` (see [Open questions](#open-questions)).
- **Calls.** GetServices finds the media services, with GetCapabilities
  for devices without it. Media2 is used alone when it answers, the Media
  service otherwise, so no profile is listed twice. `device` also gives
  `firmware`.
- **Status codes.** `onvif_unreachable` is `502`; `onvif_unauthorized` and
  `onvif_unsupported` are `422`, so that a client never takes a device's
  refusal for its own token being refused.
- **Transport.** Redirects and proxies are not followed, the whole lookup
  has 20 s, and certificates are not checked, as for a relay.

### Engine

- **Modules.** `discovery.py` sends the probe and parses the answers.
  `onvif_client.py` makes the calls above from fixed SOAP templates. Both
  run in the control process and need the `control` extra.
- **No SOAP library.** The lookup is five calls. A WSDL-based client would
  add its WSDL files and a large dependency to every install and to the
  frozen engine of VCam Studio.
- **Parsing.** Answers come from the network, so the XML parser refuses
  DTDs and entities, a response is read up to 1 MiB, each request has 5 s,
  and only `http://` and `https://` service URLs are called.
- **Resolving.** The supervisor replaces `input://` references with the
  input's URL and credentials when it builds a sensor's command. Logs and
  states show the reference, never the resolved URL.
  - *As implemented:* references are replaced earlier, when the version 2
    document becomes the stack the engine serves, so the supervisor, the
    plan and the probe need no knowledge of inputs: a changed input is a
    changed source. The password is percent-encoded into the URL. The API
    shows the reference; logs, states and the health file show the URL
    without its user info, as for a typed URL.

## Local devices

Nothing to add. [Device cameras](device-cameras.md) proposes `GET /devices`,
`POST /devices/probe` and the `device://` source (capabilities `encoders`
and `device-cameras`). It rests on the same rule as this proposal: a device
belongs to the engine's host. A console on a laptop connected to a remote
engine lists that engine's devices, not the laptop's webcam.

## Control API v2

Paths are relative to `/api/v2`. Writes take `If-Match`, `dry_run` and
`allow_disruption` like camera writes.

| Capability | Endpoint | Use |
| --- | --- | --- |
| `asset-roots` | `PUT /assets/roots` | Replace the media roots |
| `ingest-feeds` | `GET /ingest` | The ingest and the feeds publishing to it |
| `ingest-feeds` | `POST /ingest/manifest` | Cameras described by a simulator manifest; creates nothing |
| `ingest-feeds` | `PUT /ingest`, `DELETE /ingest` | Turn the ingest on, change it, or turn it off |
| `network-inputs` | `GET /inputs`, `GET /inputs/{id}` | Saved inputs, each with `in_use_by` |
| `network-inputs` | `POST /inputs`, `PUT /inputs/{id}`, `PATCH /inputs/{id}`, `DELETE /inputs/{id}` | Save, replace, change or remove an input |
| `onvif-discovery` | `POST /inputs/scan` | Find ONVIF devices on the network or at an address |
| `onvif-discovery` | `POST /inputs/describe` | A device's identity and stream URLs |

Additions to existing resources:

- **Sensors and streams** accept `input://` sources. Sensors gain the
  read-only field `input`.
- **Codes:** `input_not_found` for a reference to an unknown input or
  rendition, `input_in_use`, `scan_busy`, and the three `onvif_` errors of
  the lookup.
- **Plans** list the cameras restarted by a change to an input.
- **Events:** `ingest`, and `input` when a saved input is added, changed or
  removed.
  - *As implemented:* the `input` event carries `{id, change}`, with
    `added`, `changed` or `removed`.
- **Probe.** *As implemented:* `POST /diagnostics/probe` accepts an
  `input://` source and reads it with the stored password, so a client can
  check a saved input, or show its resolution, without knowing the password.

Engines without a capability keep the 0.8.0 behaviour: an `input://` source
is refused as an invalid source, and the endpoints answer `404`.

## Python client and CLI

- **Client.** `assets()`, `put_asset_roots(roots)`, `ingest()`,
  `ingest_manifest(data)`, `put_ingest()`, `delete_ingest()`, `inputs()`, `put_input()`, `delete_input()`,
  `scan_inputs()` and `describe_input()`.
  - *As implemented:* the writes are named as the camera writes are:
    `create_input()`, `replace_input()`, `patch_input()` and
    `delete_input()`, with `input()` for one input. There is no
    `put_input()`.
- **CLI.** `vcam inputs scan`, `vcam inputs describe SERVICE --username …`
  (the password is read from a prompt or an environment variable),
  `vcam inputs add` and `vcam inputs list`. `vcam ingest` lists the feeds.
  `vcam camera add input://north-gate` creates a camera with one stream
  per rendition. `vcam import-sim` keeps working.
  - *As implemented:* `vcam inputs describe SERVICE --username USER
    --save ID` saves the draft with those credentials, and
    `vcam inputs describe --input ID` describes a saved input.
  - *As implemented:* `vcam inputs list`, `add` and `remove`.
    `vcam inputs add ID URL --username … --rendition NAME=URL` reads the
    password from a prompt or from `VCAM_INPUT_PASSWORD`. `scan` and
    `describe` come with `onvif-discovery`.

## Console (VCam Studio)

These changes are in the console repository. Each part is shown only when
the engine lists its capability.

- **Inputs page** (`InputsPage.vue`, `inputKinds.ts`,
  `useMediaLibrary.ts`) is the catalog, at `/inputs`; it replaced the Media
  page, and `/media` redirects there. It has one tab per kind the engine
  offers, each with its count: *Video files*, *Captures*, *Network streams*
  and *Simulator*. The open tab is in the address
  (`?kind=files|captures|network|simulator`), and each tab has its own
  toolbar. Each entry says which cameras use it and offers *New camera*.
  *Local devices* gets a tab with [device cameras](device-cameras.md).
- ***Add input***, in the page header, lists the kinds the engine has and
  starts each one's flow: adding a folder, *Find cameras* (or the address
  dialog without `onvif-discovery`), or turning on the ingest.
- **Video files** (`assets`): the toolbar has *Media folders*, *Check for
  new files* and *Add folder*. *Media folders* opens a drawer
  (`FoldersDrawer.vue`) that lists `control.media_roots`, adds or removes a
  folder through `asset-roots`, and says how to add files
  (`AddFootageHelp.vue`). It replaces the instructions to edit
  `media_roots`.
- **Captures** (`capture-cameras`, or any legacy replay): the same folder
  toolbar. `vcamClient.getAssets` no longer leaves captures out, and the
  configuration's `replays:` entries are listed read-only as *Legacy
  replay* cards, as [capture cameras](capture-cameras.md#console-vcam-studio)
  describes.
- **Network streams** (`network-inputs`), the console's name for saved
  inputs, formerly *Network cameras*: *Find cameras* (`onvif-discovery`)
  runs a scan, or looks at one address, and lists the devices. Choosing one
  asks for its username and password, shows its profiles, and saves it.
  *Add by address* saves a stream typed by its URL, for a camera the search
  does not find. A saved input can be renamed, given new credentials, or
  removed when no camera uses it.
- **Simulator** (`ingest-feeds`): the feeds publishing now, with the
  address the simulator must publish to. *A camera for each feed* reuses
  the dialog that creates a camera for each file (`BulkCreateDialog.vue`).
  *Import manifest*, in the toolbar, reads a `sim-streams.json` chosen in
  the browser. When the ingest is off, the tab explains what turning it on
  does and shows the plan.
- **Source step** (`StepSensors.vue`, `SensorCard.vue`, `cameraEditor.ts`):
  one choice per kind, each with a picker fed by the catalog. The live
  choice lists *Saved network streams* first and keeps the URL field. A
  saved input with renditions offers a `sub` stream that relays the
  device's own.
- **Model** (`types.ts`, `utils/model.ts`): `sourceKind` reads `input://`
  as live. `camerasUsingSource` also matches references.
- **Demo engine and tests** (`server/demoEngine.ts`,
  `tests/fixtures/fake-engine`) serve the new endpoints with sample data,
  so the end-to-end tests cover each flow without a network or a simulator.

## Desktop app

These changes are in the console repository (`src-tauri/`, `desktop/`).

- **A folder from the start.** The default configuration
  (`DEFAULT_CONFIG` in `src-tauri/src/engine.rs`) names one media root, and
  the app creates that folder. Today it names none, so the *Video files* tab
  of a new install is empty until a folder is added. Existing profiles are
  not rewritten; their empty *Video files* tab offers *Add folder*.
- **Folder dialog.** A bridge route under `/__vcam/desktop/` opens the
  system's folder dialog from the shell and returns the chosen path. The
  console sends it to `PUT /assets/roots`. In a browser, *Add folder* takes
  a typed path.
- **Local network.** The app declares no privacy usage strings today.
  macOS asks before an app reaches devices on the local network, and the
  engine's scan and its relays of local cameras run as the app. The
  `Info.plist` gains `NSLocalNetworkUsageDescription`.
- **Camera.** As the device cameras proposal describes:
  `NSCameraUsageDescription`, the camera entitlement, and bridge routes for
  the permission.
- **Engine version.** `desktop/engine.json` pins the engine the app ships.
  Each step below needs an engine release and a new pin.

## Docker

- **Media roots** are folders mounted into the container, as today.
- **Ingest.** Publish its port and set a password when the simulator runs
  on another host, for example `-p 8654:8654`.
- **Discovery.** Multicast does not cross a bridge network, so a scan finds
  nothing there. On Linux, run the container with `--network host`.
  Elsewhere, add cameras by address: the lookup and the relay use ordinary
  outgoing connections.

## Compatibility

- **Files.** Every 0.8.0 file means the same. `inputs` is a new optional
  section, and `input://` a new source scheme that no earlier file can
  contain.
- **API.** The endpoints, fields, codes and events are additions allowed
  within v2. A client that does not know `input://` shows the source as
  text and, following the compatibility rules, edits the camera with
  `PATCH` and leaves the source alone.
- **Typed URLs** with user info stay valid in sensors. Nothing converts
  them to saved inputs.

## Limits

- **Discovery finds ONVIF devices only**, on the engine's own network
  segment. Other cameras are added by address or URL.
- **Stream URLs can change.** A device that gets a new address, or whose
  profiles are edited, keeps its saved input until someone looks it up
  again. The `uuid` lets the console match it after a new scan.
- **Simulator feeds are listed while they publish**, or while a camera
  reads them. A feed that never published is known only through the
  manifest.
- **Asset listings stay per directory**, at most 1000 entries each. The
  console walks at most 60 folders and lists 2000 files; beyond that a path
  is typed.

## Testing

- **Unit.** Roots replaced through the plan without a restart. `input://`
  resolution, unknown inputs and renditions, `input_in_use`, restarts
  planned for a changed input, passwords absent from responses, logs and
  states. Probe answers parsed, with malformed and oversized XML. SOAP
  calls against recorded answers of two vendors. Manifest conversion to
  version 2 cameras. Feeds listed from a path list.
- **Live.** A fake ONVIF device (a WS-Discovery responder and a device
  service with two profiles, each served by a test RTSP source) is found by
  a scan, described, saved, and played as a camera with `main` and `sub`.
  A synthetic publisher appears in `GET /ingest` and as an `ingest` event,
  then plays through a camera created from the feed.
- **Hardware.** The same scan and lookup against real cameras of at least
  two vendors, once, before release.
- **Console.** End-to-end against the demo engine: add a folder, find and
  save a camera, create a camera from a saved input with a sub stream,
  create a camera for each simulator feed.
- **Desktop.** The packaged smoke test adds a folder through the bridge
  and lists a file in it.

## Order of work

By readiness. Steps 1 and 2 are mostly console work, step 3 is a small
engine addition, and steps 4 and 5 each start with a spike.

1. **Video files in VCam Studio.** `asset-roots`, the default folder and
   the folder dialog.
2. **Captures.** Release 0.9.0, which holds the engine part, then the
   console part of [capture cameras](capture-cameras.md#console-vcam-studio).
3. **Simulator feeds.** `ingest-feeds` and the Simulator tab.
4. **Network cameras.** `network-inputs`: saved inputs first, which need no
   network code, then scan and lookup (`onvif-discovery`).
5. **Local devices.** The device cameras proposal: encoder detection, then
   devices, then the permission in the desktop app.

To settle before the step it blocks:

- **Step 1.** Which folder the app creates, and whether macOS asks for
  access when the engine lists a folder the user chose under Documents,
  Desktop, Downloads or an external volume.
- **Step 3.** With the simulator team: that the current Unity build
  publishes to the ingest and writes the manifest as described, and
  whether it needs another protocol. *Settled by reading the simulator's
  source:* it publishes H.264 over RTSP/TCP to
  `sim/<camera-id>` as user `sim`, only when it is given a stream URL, and
  writes `sim-streams.json` with schema `eais-sim-streams/1` and an
  `ingest_url` without credentials. It needs no other protocol today. A
  camera started after the manifest was written may be missing from it;
  `GET /ingest` lists it once it publishes.
- **Step 4.** A spike of the scan and the lookup against two real cameras,
  and the local network prompt of macOS in the signed app, including for
  the relays that exist today. *Partly settled:* one probe on the development
  network found no camera, as the cameras were on another network, and a
  Windows PC answered it (hence the filter above). The lookup against two
  vendors and the prompt are still to run, with the development build of
  VCam Studio: it is ad-hoc signed, so macOS may ask again after each
  build. The engine was built against a fake device meanwhile.
- **Step 5.** The five checks listed in the device cameras proposal.

## Alternatives considered

- **One `/catalog` endpoint for every kind.** One call for the console, but
  the kinds differ in how they are found, what they cost and how they
  fail: a directory listing, a three-second network scan, a device that may
  raise an OS prompt. One capability per kind lets each ship and be hidden
  on its own. Rejected.
- **Discovery in the console or the desktop shell.** A browser cannot send
  multicast, and a console often runs on another network than the engine.
  A camera found from the console's machine may be unreachable from the
  engine that must relay it. Rejected.
- **Copying a saved URL into the sensor**, as assets do. The API never
  returns a stored password, so the copy would lack it, and a password
  change would mean editing every camera. Rejected for saved inputs; kept
  for files, captures, feeds and devices, which hold no secret.
- **Scanning in the background** to keep the list fresh. It sends traffic
  nobody asked for on a network the engine may only be a guest on.
  Rejected.
- **Sharing code with ONVIF device emulation.** The plan on branch
  `antowan-onvif-camera-profiles` makes vcam answer as an ONVIF device,
  through a separate sidecar. It serves the calls this proposal makes, so
  it is a good test peer once it exists, but the two share no code.

## Open questions

- **Scoping the ingest.** Adding or removing `ingest` restarts the whole
  engine today (`reconcile.py`). Starting and stopping only the ingest
  server would let the console turn it on without interrupting cameras.
- **Other ingest protocols.** The ingest accepts RTSP over TCP only.
  MediaMTX can also take SRT, RTMP and WebRTC; whether to offer them
  depends on what the simulator can publish.
- **Push inputs other than the simulator.** The ingest accepts paths under
  `sim/` from the user `sim`. Other publishers, such as an encoder or a
  phone, would need their own paths and credentials.
- **Scanning an address range**, for networks without multicast.
- **Other discovery protocols**, such as mDNS, for cameras without ONVIF.
- **Refreshing a saved input** from its device when its address or profiles
  change, by `uuid`.
- **Saving a typed URL as an input** from the camera editor, and moving a
  sensor's stored credentials to it.
- **Searching assets** on the engine, for libraries larger than the
  console's limits.
