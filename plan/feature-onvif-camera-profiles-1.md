---
goal: Add optional ONVIF device emulation and phased simulated and digital PTZ to virtual RTSP cameras
version: '1.0'
date_created: 2026-10-15
last_updated: 2026-10-15
owner: antowan/virtual-rtsp-camera maintainers
status: 'Planned'
tags: [feature, onvif, ptz, interoperability, camera-profiles]
---

# Introduction

![Status: Planned](https://img.shields.io/badge/status-Planned-blue)

Add selectable capabilities to the existing CLI/YAML camera configuration without replacing MediaMTX or changing the RTSP-only default. This is feasible: an ONVIF server can advertise existing RTSP streams, while a separate PTZ controller implements either simulated movement or an image-changing crop/zoom transform.

**User-confirmed scope:** simulated PTZ first, digital image-changing PTZ afterward. EdgeAI Station does not yet implement ONVIF/PTZ; validate VCAM with independent clients first. Station implementation and integration are separate future work. This document is a plan, not an implementation, deployment, or claim of interoperability.

**Recommended reuse:** prototype a pinned adaptation of `0x524a/onvif-go` as a small ONVIF sidecar. It offers permissive licensing, configurable device identities, a shared discovery responder, and externally supplied RTSP URIs. It is not ready to adopt unchanged: inspected code lacks several PTZ discovery/configuration handlers, complete movement timing, and demonstrated client interoperability. Phase 1 is a bounded acceptance gate; failure blocks this implementation rather than silently substituting another library.

Three different meanings of “profile” must remain distinct:

| Term | Meaning in this feature |
|------|-------------------------|
| VCAM capability preset | A CLI convenience that populates explicit YAML fields: RTSP-only, ONVIF static, ONVIF simulated PTZ, and later ONVIF digital PTZ. |
| ONVIF Media profile | A stable token linking a camera's video source, encoder configuration, and optional PTZ configuration. Initially one Media profile per virtual device. |
| ONVIF Profile S / T | Formal interoperability/conformance specifications. Implementing selected operations does not establish certification or full conformance. |

The release label is **experimental ONVIF-compatible device emulation**. Do not name presets `profile-s` or `profile-t`.

## 1. Requirements & Constraints

### Requirements

- **REQ-001**: Existing configurations remain RTSP-only unless ONVIF is explicitly enabled per camera. Existing CLI defaults, legacy configuration loading, RTSP URLs, and copy-mode performance remain unchanged.
- **REQ-002**: Provide CLI capability presets `rtsp`, `onvif`, and `onvif-ptz-simulated` after their phases pass. Add `onvif-ptz-digital` only after the digital gate passes. Persist the resulting fields, not a second competing preset field.
- **REQ-003**: An ONVIF-enabled `CameraSpec` represents one virtual device, with a stable UUID, stable service URLs, stable Media profile/source/configuration tokens, and its existing RTSP stream. Disabled cameras do not advertise or accept device requests.
- **REQ-004**: Support multiple virtual devices on one host. Camera identity must distinguish the existing supported combination of camera name and effective RTSP port; names alone are not unique. An explicit UUID overrides derived identity, and duplicate UUIDs are rejected.
- **REQ-005**: Implement Device and Media1 operations required by the baseline client workflow defined below, WS-Discovery Hello/Probe/Resolve/Bye, and manual device-service URL access. Do not advertise unimplemented services, PTZ, Media2, events, or snapshots.
- **REQ-006**: Simulated PTZ updates position, movement status, presets, limits, and timeout state without modifying the video or forcing a transcode. Help/output must identify it as state-only simulation.
- **REQ-007**: Digital PTZ changes the outgoing image using crop/zoom before fixed-output scaling. It must not restart FFmpeg for each command or require the reader to reconnect. It cannot reveal scene content outside the source frame.
- **REQ-008**: Report media and ONVIF readiness independently. A source outage does not remove the ONVIF device; return the stable stream URI and mark media unavailable. A control-sidecar failure does not kill otherwise healthy RTSP publishers.
- **REQ-009**: Add camera-creation flags, configuration documentation, dry-run diagnostics, status output, and dependency/network checks. Preserve the existing machine-consumable `vcam urls` default output; expose ONVIF URLs through an explicit option.
- **REQ-010**: Persist identity namespace, named presets, and home positions separately from transient health data. Preserve state across child-process recovery within a running supervisor. On a full application start, load persisted presets/home, start at home, and never resume a saved velocity.
- **REQ-011**: Validate independent discovery, SOAP authentication, Media profile enumeration, stream acquisition/playback, and PTZ behavior on Linux amd64 and arm64. Initial acceptance must not depend on EdgeAI Station ONVIF/PTZ support.

### Security and networking

- **SEC-001**: Keep ONVIF credentials distinct from existing RTSP credentials. Require per-request WS-Security UsernameToken digest validation, freshness checks, and replay protection for protected operations. Default maximum timestamp age is 300 seconds with 60 seconds future skew. Document a private, trusted test-LAN deployment boundary; HTTP does not provide transport confidentiality.
- **SEC-002**: Allow unauthenticated `GetSystemDateAndTime` for clock bootstrap and network discovery. Require authentication for other SOAP operations in the initial contract. Verify this policy with both chosen clients; incompatibility blocks Phase 1 pending a documented policy revision. Never weaken authentication silently or cache authorization by client IP.
- **SEC-003**: `GetStreamUri` must return a reachable, credential-free URI. RTSP authentication remains the existing MediaMTX policy; ONVIF credentials do not automatically authorize RTSP. Never emit passwords, UsernameToken material, or credential-bearing source URLs in health, logs, discovery, errors, or dry-run output.
- **SEC-004**: Bind private sidecar/controller IPC to an owner-only Unix-domain socket inside a mode-0700 runtime directory. Bind digital filter control to distinct loopback endpoints; never expose arbitrary FFmpeg commands or private control ports on the LAN. Do not interpolate requests into shell commands.
- **SEC-005**: Use an XML parser configured against DTD/external entities, reject oversized SOAP bodies above 1 MiB, apply a 5-second request deadline, and bound concurrent requests to 32 per sidecar. Limit stored WS-Security replay entries to 10,000; reject additional authenticated requests while full rather than evicting unexpired replay protection. Add malformed XML, overload, and credential-isolation tests.
- **SEC-006**: Store generated secret-bearing runtime configuration with mode 0600; obtain ONVIF passwords from explicitly named environment variables, not CLI password arguments. Fail enabled ONVIF startup if a referenced secret is missing. Defaults must not include usable credentials.
- **CON-001**: Keep MediaMTX as the media server and retain one ordinary FFmpeg publisher per camera. Do not use a candidate library's bundled RTSP server or FFmpeg/media management.
- **CON-002**: Preserve existing Python >=3.10 support, non-root container execution, offline runtime, and Linux amd64/arm64 images. ONVIF-disabled runs must not require a sidecar binary, additional credentials, multicast sockets, or digital-PTZ dependencies.
- **CON-003**: The first interoperable media target is H.264 using Media1. Reject ONVIF enablement for known non-H.264 output; defer live-source codec validation until probing succeeds and mark that device unready until confirmed. Existing non-ONVIF H.265/copy operation remains supported. Media2/H.265 ONVIF support is a separate extension, not an implicit Profile T claim.
- **CON-004**: ONVIF static and simulated PTZ may wrap supported file, live, and synchronized H.264 streams without changing media generation. Reject digital PTZ with `sync_group` or explicit `mode: copy`. `mode: auto` plus digital PTZ selects transcoding. Capture replay remains outside this feature because `ReplaySpec` uses a separate RTSP fidelity path.
- **CON-005**: Initial discovery support is IPv4 on one explicitly selected interface: UDP 3702 and multicast 239.255.255.250 using the ONVIF WS-Discovery dialect. IPv6 discovery and automatic multi-interface routing are deferred. Implement Resolve for compatibility even though the inspected ONVIF Core text describes ResolveMatches with a “should”.
- **CON-006**: Require a routable advertised host when ONVIF is enabled; never derive it from a wildcard bind host or the existing loopback display URL. Docker bridge/manual-XAddr mode must not be presented as validated multicast discovery. Validate Linux host networking separately; do not assume UDP port publishing carries discovery multicast.
- **CON-007**: No new live deployment, shared-host network changes, runner changes, container restarts, or camera reconfiguration are authorized by this plan. Live test provisioning requires separate approval and scoped resources that do not collide with existing ICO500 or Jetson services.
- **GUD-001**: Extend existing `extra="forbid"` Pydantic schemas, configuration roundtrips, supervisor retry policy, argv-based process launch, and atomic secret-free health output. Avoid unrelated refactoring.
- **GUD-002**: Treat the public option names and numerical defaults below as proposed design choices until implementation approval. Once approved, use them consistently in schema, CLI, documentation, and tests; a failed feasibility gate requires revising this plan before implementation continues.
- **PAT-001**: Use one shared ONVIF sidecar per VCAM stack and one authoritative Python PTZ controller per stack. The sidecar translates discovery/SOAP to typed private requests; Python owns PTZ state, persistence, and media integration. Do not maintain competing mutable positions in both processes.

### Proposed configuration and CLI contract

This is proposed syntax, not configuration accepted by the current application. Add `CameraStack.onvif` and `CameraSpec.onvif` with different typed schemas. Global settings only activate when at least one enabled camera has ONVIF enabled.

```yaml
server:
  host: 0.0.0.0
  rtsp_port: 8554

onvif:
  bind_host: 0.0.0.0
  http_port: 8080
  advertised_host: 192.0.2.10
  discovery:
    enabled: true
    interface: eth0
  state_dir: .vcam/onvif

cameras:
  - name: entrance
    source: ./videos/entrance.mp4
    mode: auto
    onvif:
      enabled: true
      username: operator
      password_env: VCAM_ENTRANCE_ONVIF_PASSWORD
      ptz:
        mode: simulated
  - name: static
    source: ./videos/static.mp4
    onvif:
      enabled: true
      username: operator
      password_env: VCAM_STATIC_ONVIF_PASSWORD
```

`192.0.2.10` is a documentation-only address; replace it with the reachable host address. `eth0` is an example, not an automatically selected interface. `state_dir` resolves relative to the configuration file; Compose mounts it as a writable volume, separate from read-only configuration/videos. Effective defaults: HTTP 8080, discovery disabled until explicitly enabled with an interface, PTZ `none`, digital `max_zoom: 4.0`, and home pan/tilt/zoom `(0, 0, 0)`. No default advertised host or credentials. An optional camera `onvif.uuid` pins identity across renames or RTSP port changes.

```sh
# Proposed commands; flags do not exist yet.
vcam add ./videos/entrance.mp4 --name entrance \
  --capabilities onvif-ptz-simulated \
  --onvif-host 192.0.2.10 \
  --onvif-username operator \
  --onvif-password-env VCAM_ENTRANCE_ONVIF_PASSWORD
vcam urls --onvif
vcam doctor
```

`--onvif-host` populates the stack advertised host when absent, accepts the same existing value, and rejects a conflicting value instead of rewriting other devices. Advanced HTTP, discovery, identity, and digital settings remain YAML options. Preset `rtsp` leaves ONVIF disabled; `onvif` enables it with PTZ `none`; the two PTZ presets set the respective mode. Reject ONVIF-specific flags combined with `rtsp` rather than ignoring them. Secrets are resolved when running, not required when editing configuration.

### Runtime architecture and compatibility contract

```text
ONVIF client -- UDP discovery / SOAP HTTP --> one ONVIF sidecar
                                               |
                                      owner-only typed IPC
                                               |
                                     Python PTZ controller
                                               |
                              digital mode only: FFmpeg control
                                               |
file / live source --> FFmpeg (or unchanged sync path) --> MediaMTX --> RTSP client
```

The Python controller runs a dedicated worker with a monotonic 20 Hz movement clock; it must not depend on the supervisor's 1-second monitoring loop. Sidecar commands use typed operations, device UUID, profile/configuration token, request ID, and validated numeric values, with a protocol version and a 1-second IPC deadline. Reject requests for the wrong device/token. On controller loss, return SOAP faults rather than mutate sidecar-local state. Retried request IDs must not apply a RelativeMove twice. Stop movement when sidecar connectivity is lost; never resume velocity after reconnect.

Use a persistent installation namespace UUID and UUIDv5 over a canonical encoding of `(effective RTSP port, camera name)` for default device identity. Reordering cameras does not change identity; rename/port changes do unless `onvif.uuid` is set. Copying a state directory intentionally clones identities; document that independently running clones require a new namespace. Acquire an exclusive state-directory lock to reject concurrent local instances sharing mutable identity/preset state. Media profile/source/encoder/PTZ tokens are derived from the device UUID with fixed type suffixes, never list indexes.

Proposed shared HTTP paths are `/onvif/<uuid>/device_service`, `/media_service`, and optional `/ptz_service` under the same device prefix. WS-Discovery XAddrs point to that device's device-service path. Per-device service routing, authentication, metadata and state must remain isolated even when HTTP and RTSP ports are shared. Use the configured advertised host for credential-free stream URLs with the camera's effective RTSP port; never call the existing credential-bearing `read_url` directly for SOAP responses.

Reserve the ONVIF HTTP listener in the same plan as RTSP/replay/ingest/API ports before process startup. Reserve private digital control endpoints as well; detect TCP/UDP/address conflicts by protocol and bind scope rather than assuming equal numbers always collide. One discovery socket owns UDP 3702 per selected interface; report an existing conflicting responder as an actionable failure, not a random-port fallback.

| Camera/media condition | Static ONVIF | Simulated PTZ | Digital PTZ |
|------------------------|--------------|---------------|-------------|
| Normal H.264 file/live publishing | Supported | Supported, unchanged pixels | Transcode after Phase 5 |
| Explicit copy mode | Supported | Supported | Configuration error |
| Synchronized H.264 file playback | Supported | Supported, unchanged sync path | Configuration error |
| Capture replay entry | Out of scope | Out of scope | Out of scope |
| Disabled camera | No endpoint/discovery | No endpoint/discovery | No endpoint/discovery |
| Temporary live outage or media fault simulation | Control stays available; media not ready | State remains usable | Stop motion; preserve position; reapply after media recovery |
| Sidecar failure | Media continues; control not ready | Stop motion; keep position/presets | Stop motion; retain last applied crop |

### Baseline SOAP operation contract

Implement schema-valid responses and ONVIF faults, not empty success stubs. Advertise only this implemented subset. The client spike may reveal required additional operations; record and implement them before passing the gate.

| Service | Baseline operations and behavior |
|---------|----------------------------------|
| Device | `GetSystemDateAndTime`, `GetDeviceInformation`, `GetServices`, `GetCapabilities`, `GetScopes`, `GetHostname`, `GetNetworkInterfaces`. Return real configured identity/address data; do not advertise unsupported network setters. |
| Media1 | `GetProfiles`, `GetProfile`, `GetVideoSources`, `GetVideoSourceConfigurations`, `GetVideoSourceConfiguration`, `GetVideoEncoderConfigurations`, `GetVideoEncoderConfiguration`, `GetVideoEncoderConfigurationOptions`, `GetStreamUri`. Return actual output codec, dimensions and rate; do not invent unknown bitrate/rate. Return configuration faults for unsupported modification requests. |
| PTZ, when enabled | `GetNodes`, `GetNode`, `GetConfigurations`, `GetConfiguration`, `GetConfigurationOptions`, `GetStatus`, `AbsoluteMove`, `RelativeMove`, `ContinuousMove`, `Stop`, `GetPresets`, `SetPreset`, `RemovePreset`, `GotoPreset`, `SetHomePosition`, `GotoHomePosition`. Include PTZ configuration references in Media profiles only for enabled devices. |
| Discovery | `Hello`, `Probe`/`ProbeMatches`, `Resolve`/`ResolveMatches`, `Bye`; stable endpoint UUID, reachable XAddr, correct namespaces/scopes and matching, message correlation, and no PTZ scope on static devices. |

Simulated PTZ contract: pan/tilt positions and translations use ONVIF generic normalized spaces; position limits are `[-1, 1]` for pan/tilt and `[0, 1]` for zoom. Continuous velocity components use `[-1, 1]`; explicit absolute/relative speed components use `[0, 1]`. Use the exact ONVIF space URIs and advertise them in node/configuration options. Validate types, finiteness, space URIs, and bounds; reject invalid arguments with protocol faults. Clamp relative targets and integrated movement to position limits. Omitted axes remain unchanged. Absolute/relative moves use default speed 0.5 when absent, maximum full-range traversal of 1 range/second at speed 1, and report MOVING until reaching target; zero speed leaves that axis stationary. ContinuousMove defaults to a 1-second timeout, accepts 0.1–10 seconds, and stops automatically at its deadline or axis limit. A new command supersedes prior movement for its specified axes. `Stop` honors per-axis flags and stops all axes when flags are omitted. Store at most 32 presets per device; updating an existing token replaces it, unknown tokens fault. Use a fake clock for deterministic tests.

For digital PTZ, normalized zoom maps linearly to magnification from 1 to `max_zoom` (default 4, validated range 1–16). Crop width/height are source dimensions divided by magnification, aligned to the encoder's chroma requirements; pan/tilt select a bounded crop center over the remaining source area. Define pan -1/+1 as left/right and tilt -1/+1 as bottom/top. At zoom 1, pan/tilt have no visible effect because the full frame is already shown; document this rather than inventing extra pixels. Keep output dimensions and frame rate fixed. Report applied state only after the filter command succeeds; retain the previous applied state and expose an error on failure.

## 2. Implementation Steps

All tasks are unimplemented. Empty completion/date cells are intentional. Dependencies below are execution prerequisites, not merely suggested ordering. Tasks within a phase with no task-specific dependency may run independently after that phase's prerequisites. New paths below are proposed implementation files.

### Implementation Phase 1 — Backend feasibility and selection gate

- **GOAL-001**: Establish that the recommended sidecar can serve two independent virtual devices and an authenticated Media/PTZ client workflow without taking ownership of RTSP.

Prerequisites: none. Time box: three engineering days for the Go adapter spike, excluding environment provisioning. Passing this gate selects the pinned Go adapter; failing or exhausting the time box stops dependent phases and requires a revised backend decision. Do not begin a broad fork automatically.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-001 | Create isolated prototype `tools/onvif-prototype/main.go` and `tools/onvif-prototype/go.mod`, pin `0x524a/onvif-go` revision `70aa86aaa08d2bd19ff89e366000c7c6e71c70cc`, and implement `buildDevices()` for two UUIDs, separate service paths/credentials and existing RTSP URIs. Disable its media-server ownership. Record transitive licenses and required patches in this plan's Alternatives section; never include credentials. | | |
| TASK-002 | After TASK-001, exercise a pinned `python-onvif-zeep` client and one independent Node `onvif` client in `tests/integration/test_onvif_clients.py` and `tests/integration/onvif-client/`. Pin the tested Node/Python client versions in their manifests. Verify manual-XAddr bootstrap, SOAP auth, GetProfiles/GetStreamUri, actual H.264 RTSP playback, and PTZ node/configuration discovery. Record exact versions, commands, faults, and supported/absent operations in this plan. Do not accept a test that treats SOAP namespace failure as success. | | |
| TASK-003 | After TASK-001, add prototype discovery/auth/IPC probes in `tests/integration/test_onvif_clients.py`: two-device Probe and Resolve, same-name/different-RTSP-port identities, cross-credential rejection, per-request replay checks, and a typed callback path for PTZ. Confirm all missing baseline handlers can be added without replacing core SOAP dispatch or embedding another media stack. Build and smoke-run both Linux architectures; native execution evidence is required, cross-compilation alone is insufficient. | | |
| TASK-004 | After TASK-002 and TASK-003, update this document with the operation coverage matrix, fork/patch inventory, architecture run results, dependency/license findings, and PASS/BLOCKED gate result. PASS requires every static baseline operation, client bootstrap/auth, two-device isolation/discovery, and a functioning PTZ callback boundary; list remaining PTZ motion work for Phase 4. On failure, compare ALT-002/ALT-005 against measured missing work and seek approval for a revised plan; do not continue dependent phases. | | |

Completion gate: both independent clients can enumerate two devices, authenticate, acquire credential-free stream URIs, and decode video; a negative-auth client cannot access protected operations; both architectures execute; no bundled RTSP server is started; required adapter work is bounded and documented.

### Implementation Phase 2 — Configuration, identity, and endpoint contracts

- **GOAL-002**: Add backwards-compatible optional schemas and deterministic per-device configuration without changing media generation.

Prerequisite: GOAL-001 passes.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-005 | In `src/vcam/models.py`, add `OnvifServerSpec`, `OnvifDiscoverySpec`, `CameraOnvifSpec`, and `PtzSpec`; extend `CameraStack` and `CameraSpec` with default-disabled fields. Implement validators for advertised host, ports, username/password-env, UUID uniqueness, PTZ mode/limits, digital copy/sync incompatibility, and known output codec constraints. Test disabled entries without requiring runtime secrets. | | |
| TASK-006 | After TASK-005, extend `src/vcam/config.py` load/dump behavior and `tests/test_config.py`: resolve the state directory relative to YAML, omit new default fields, preserve legacy streams/offset conversion, roundtrip explicit settings, and prove RTSP-only fixtures dump unchanged. Do not persist environment secret values. | | |
| TASK-007 | After TASK-005, create `src/vcam/onvif/identity.py` with `load_namespace()`, `device_id()` and `media_tokens()`, and `src/vcam/onvif/state.py` with `load_state()`/`save_state()`. Implement canonical compound identity, explicit UUID validation, state schema versioning, lock ownership, atomic mode-0600 writes, and fail-on-corrupt-state diagnostics instead of silently changing identities. Add `tests/test_onvif_identity.py`. | | |
| TASK-008 | After TASK-005 and TASK-007, add `src/vcam/onvif/config.py:build_device_descriptors()` and extend `src/vcam/mediamtx.py:plan_instances()` reservations. Produce reachable per-device SOAP and credential-free RTSP URLs, stable tokens, enabled-device filtering, and checked HTTP/discovery/private endpoints. Do not change the existing public `read_url` contract. Add duplicate-name and port/bind-scope tests. | | |

Completion gate: existing configuration tests pass; no ONVIF runtime resources are allocated for old configs; two identically named cameras on different RTSP ports retain separate stable identities across reorder/restart; conflicting UUIDs/ports and unsafe digital combinations fail with actionable errors.

### Implementation Phase 3 — Static ONVIF runtime and first usable preset

- **GOAL-003**: Release an opt-in static-camera ONVIF preset with supervised control/discovery and unchanged RTSP streaming.

Prerequisite: GOAL-002 passes. Static ONVIF is independently releasable before simulated or digital PTZ.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-009 | Promote the accepted prototype into `onvif-sidecar/go.mod`, `onvif-sidecar/cmd/vcam-onvif/main.go`, and `onvif-sidecar/internal/device/`. Implement `NewServer()` and per-device routing with the complete baseline Device/Media1 operation set, schema-valid faults, truthful metadata, and auth/XML/request limits. Remove `tools/onvif-prototype/` after migration. Pin all dependencies and retain notices. | | |
| TASK-010 | After TASK-009, implement `onvif-sidecar/internal/discovery/` with `Start()`, `Register()`, `Unregister()` and `Close()`: selected-interface multicast, two-device Probe/Resolve handling, Hello only after endpoints are usable, and Bye on orderly removal/shutdown. Reject a conflicting responder; support explicitly disabled discovery with manual XAddr. Add sidecar discovery tests using loopback transport substitutes for unit tests. | | |
| TASK-011 | After TASK-009, add `src/vcam/onvif/runtime.py:OnvifRuntime` and integrate `Supervisor.prepare`, `_serve`, `_monitor`, `_all_processes`, `shutdown`, and `health_snapshot` in `src/vcam/supervisor.py`. Start the endpoint/control plane independently of source readiness; register devices when their required metadata is valid. Use ManagedProcess-style backoff for the sidecar, add bounded readiness probes, and clean temporary config/socket files while preserving state. Media-only failure must not tear down control; control failure must not restart FFmpeg. | | |
| TASK-012 | After TASK-010 and TASK-011, update `src/vcam/cli.py:add`, dry-run, ready/table output, `urls`, and `doctor` for `rtsp`/`onvif` presets and the proposed flags. Validate all options before saving. Preserve `urls` default output and show explicit ONVIF URLs only with `--onvif`. Extend `tests/test_cli.py` and `tests/test_supervisor.py` for missing binary/secret, unavailable port, unknown live codec, disabled camera, outage, clean shutdown and restart. | | |
| TASK-013 | After TASK-012, update `Dockerfile`, `docker-compose.yml`, `pyproject.toml`, `src/vcam/binaries.py`, and `.github/workflows/ci.yml` for a pinned optional sidecar artifact, checksum verification, license notices, non-root HTTP, writable state volume, and opt-in discovery configuration. Preserve RTSP-only startup/health behavior. Ship sidecar artifacts for Linux amd64/arm64; doctor must clearly report unsupported/missing host artifacts rather than downloading at runtime. Run TEST-001 through TEST-005 and TEST-010. | | |

Completion gate: both independent clients discover/add two static cameras and play their streams; no PTZ service/scope is advertised; wrong credentials/replays fail; same-name devices remain isolated; live outage and sidecar recovery match REQ-008; both container architectures pass and old RTSP-only tests remain green.

### Implementation Phase 4 — Simulated PTZ

- **GOAL-004**: Provide truthful state-only movement, timeout, Stop, preset and home behavior without changing copy-mode media.

Prerequisite: GOAL-003 passes.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-014 | Add `src/vcam/onvif/ptz.py:PtzController` with `absolute_move()`, `relative_move()`, `continuous_move()`, `stop()`, `tick()`, and `get_status()`. Implement the normalized spaces, movement/axis/limit/speed semantics, monotonic worker clock and timeout contract above; inject a clock for tests. Serialize state changes and isolate controllers by UUID, not camera name. Add fake-clock/concurrency tests in `tests/test_onvif_ptz.py`. | | |
| TASK-015 | After TASK-014, add preset/home methods to `PtzController` and integrate `src/vcam/onvif/state.py`: stable preset tokens, 32-preset bound, atomic update/removal, persisted home and startup-at-home policy. Test full restart versus sidecar-only recovery, missing/unknown tokens, concurrent writes, failed persistence, and invalid state schema. Failed writes return an error and do not falsely report persisted success. | | |
| TASK-016 | After TASK-014 and TASK-015, add `src/vcam/onvif/ipc.py:ControlServer` and `onvif-sidecar/internal/control/client.go`. Define a versioned JSON request/response protocol over the owner-only Unix socket with explicit operation allowlist, per-device token checks, request IDs and bounded duplicate suppression. Wire all baseline PTZ SOAP handlers to the Python authority; remove upstream-local movement-state mutations. Fault on timeout/controller loss; never acknowledge unsupported moves. Test IPC disconnect and duplicate RelativeMove. | | |
| TASK-017 | After TASK-016, extend `OnvifRuntime`, `Supervisor.shutdown`, CLI capability mapping and `health_snapshot` for `onvif-ptz-simulated`. Stop all movement on control-plane disconnect/shutdown; preserve position and presets through sidecar recovery. Update `docs/configuration.md` and `README.md` to state that pixels do not move. Run TEST-006 and TEST-007 plus static regression tests with both independent clients. | | |

Completion gate: timed movement, axis-specific Stop, bounded continuous timeout, limits, presets/home and restart policies pass deterministic tests and real client SOAP calls; static cameras reject PTZ; simultaneous commands cannot cross devices; FFmpeg argv/PID and decoded output remain unchanged by simulated movement in copy mode.

### Implementation Phase 5 — Digital PTZ feasibility and media integration

- **GOAL-005**: Add image-changing PTZ only when live filter changes preserve decoding and output shape without publisher restarts.

Prerequisite: GOAL-004 passes. Time box TASK-018 to two engineering days. A failed digital gate leaves static/simulated presets supported and does not block their release. Do not expose the digital preset until all tasks in this phase pass.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-018 | Create `tools/digital-ptz-prototype.py` to probe the exact packaged FFmpeg for runtime crop commands and `zmq` support, then send named-filter width/height/x/y updates while a continuous RTSP reader decodes a grid fixture. Test enlargement/shrink ordering, even-dimension alignment, rapid updates, errors, and constant output dimensions after scaling. Record command/reply latency, process PID, output frame timestamps and visual results in this plan. Block digital work if partial crop updates cannot be made consistently valid or a reader must reconnect. | | |
| TASK-019 | After TASK-018 passes, add `src/vcam/onvif/digital.py:DigitalPtzAdapter` with `crop_for_position()`, `apply_crop()` and `reapply_state()`. Convert normalized coordinates to bounded aligned source crops; sequence/coalesce private filter commands at up to 20 Hz, consume replies with 100 ms deadlines, and preserve last applied status on error. Add the selected Python ZMQ client only as an optional dependency in `pyproject.toml`, update `uv.lock` through the package manager, and load it lazily. Add deterministic geometry/control-failure tests in `tests/test_onvif_digital.py`. | | |
| TASK-020 | After TASK-019, extend `src/vcam/ffmpeg.py` command/filter builders and `LivePublisher` in `src/vcam/supervisor.py`: digital auto mode transcodes, explicit copy rejects, PTZ crop precedes output scale/FPS and existing simulation stages in a tested fixed order, and each publisher receives a private named control filter. Determine fixed output shape at successful initial probe. Revalidate/reapply crop against new input geometry on reconnect while preserving output shape; pause digital motion during media outages and reject new moves with a meaningful SOAP fault until ready. | | |
| TASK-021 | After TASK-020, add the `onvif-ptz-digital` preset and digital settings to CLI/docs/doctor. Extend Docker packaging for the verified FFmpeg build and optional control dependency without requiring them for RTSP-only installs. Add visual/live regressions to `tests/test_live_integration.py` and `tests/test_onvif_digital.py`; run TEST-008 and TEST-009 on both architectures. Record measured CPU/frame-rate costs rather than promising hardware acceleration. | | |

Completion gate: a continuous RTSP reader stays connected for a 60-second sequence of at least 100 moves; FFmpeg PID and encoded output dimensions stay unchanged; test-grid crops visibly match commanded positions within two source pixels after chroma alignment; no decode errors occur; on a 640x360/15 fps test fixture, local command-to-observed-frame p95 is at most 500 ms. Both architectures pass; no per-command process restarts or input reconnections are accepted. If runtime crop resizing fails, retain simulated PTZ and revise this phase for a separately tested in-process frame pipeline; do not conceal failure with process restarts.

### Implementation Phase 6 — Documentation and independent interoperability acceptance

- **GOAL-006**: Publish a reproducible capability matrix and validation fixture for future Station client development.

Prerequisites: GOAL-003 for static acceptance; GOAL-004 for simulated acceptance; GOAL-005 only for digital acceptance. This phase can be executed incrementally at each independently releasable capability level.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-022 | After the relevant capability gate, finish `docs/onvif.md`, `docs/configuration.md`, `README.md`, and new `examples/onvif-cameras.yaml`: exact supported operations, simulated versus digital behavior, client steps, credential separation, identity persistence/cloning, health meanings, offline installation, networking/interface constraints, unsupported replay/sync-digital modes, and cleanup. Do not include functioning passwords or claims of certification. | | |
| TASK-023 | After TASK-022, run `tests/integration/test_onvif_clients.py` and the pinned Node client harness against an isolated two-device stack on Linux amd64 and arm64. Test discovery on an approved same-L2 host-network deployment and manual XAddr on bridge networking separately. Record actual client/runtime versions, exact commands, pass/fail/skipped outcomes, topology and resource costs in `docs/onvif.md`. A missing live architecture/topology test is a blocker for that claim, not a pass. | | |
| TASK-024 | After TASK-023, execute the regression commands in Section 6 for the released capability set, update this plan's completion cells only with recorded evidence, and provide a future Station integration recipe using those validated endpoints and credentials supplied separately. Do not implement Station client code or modify a station deployment. | | |

Completion gate: reproducible evidence exists for each advertised capability/architecture/topology; docs clearly distinguish verified behavior from unsupported or untested configurations; old RTSP-only behavior remains validated. A manual third-party GUI/NVR smoke test is useful supplementary evidence, not a substitute for the two automated clients.

## 3. Alternatives

Research observations below are source inspection as of 2026-10-15, not successful builds, runtime tests, security certifications, or a complete transitive-license audit. “PTZ support” in an upstream README does not prove complete configuration/status/movement behavior.

| Candidate | License / inspected revision | Useful existing pieces | Gaps and fit |
|-----------|------------------------------|------------------------|--------------|
| `0x524a/onvif-go` | MIT; `70aa86aaa08d2bd19ff89e366000c7c6e71c70cc`; v1.2.0 observed | Explicit UUID/seed, per-device state/auth, shared discovery responder, external RTSP URI, UsernameToken digest/freshness/replay checks | Missing inspected Media2 and PTZ GetNodes/GetConfigurations/GetConfigurationOptions/SetPreset handlers; ContinuousMove flags do not integrate position and parsed timeout is unused; Resolve absent. Best bounded adapter candidate, not ready-made PTZ. |
| `roleoroleo/onvif_simple_server` | GPLv3 root; `95c17f7ef00f16dcaef938951cdf3e28357247f8`; latest observed release 0.0.4 | External main/sub RTSP URLs, UsernameToken, upstream Media1/Media2 claims, external-command PTZ hooks | CGI/process packaging; discovery UUID derived from interface MAC with no inspected override, so same-interface virtual devices can collide. GPL distribution obligations and native build/runtime validation required. |
| `KoynovStas/onvif_srvd` | GPLv2 root; `df09d0ac77b1f6540a32a5fab92e1226ad2a2f9d`; observed release v1.1 | External RTSP URI, companion discovery, optional WS-Security build | Several PTZ methods are empty, including inspected GetStatus/AbsoluteMove; movement hooks invoke shell commands. Reference/template rather than ready emulator. |
| `BigTonyTones/Tonys-Onvf-RTSP-Server` | MIT root; `f15c6047a0eb9b3fc3361b2e65c005315c05a868`; observed release v9.2.5 | Python, persistent camera UUIDs, RTSP URL plumbing, Docker platform recipes | Full application with media/network ownership; no PTZ found in inspected service registration. Inspected authentication caches success by source IP for 30 minutes. Do not inherit that behavior. Dependency/provenance review required. |
| `daniela-hase/onvif-server` | MIT root; `7aa2c541b67b1a2760887a1706d7a5e45e5ae1a4`; no releases returned | Node SOAP Device/Media, configurable UUID/URLs | No registered PTZ service despite a hardcoded PTZ scope; SOAP authentication not established by inspection. More implementation burden than recommended adapter. |
| HappyTime ONVIF server / multi-server | Commercial comparison; acceptable redistribution terms not established | Packaged server and multiple-device product offerings | Requires separate license/EULA review and verified integration/architecture behavior. Not a default redistributable OSS dependency. |

- **ALT-001**: Recommended: a pinned Go adapter with a narrow SOAP/discovery boundary and Python-owned PTZ. Select only after GOAL-001; its amd64/arm64 build-script targets are not execution evidence. Carry explicit patches and notices instead of assuming upstream methods satisfy the baseline.
- **ALT-002**: `onvif_simple_server` is the strongest C alternative if Media2 becomes a priority, but multi-device identity, CGI packaging, GPL obligations and PTZ state callbacks require work. Reconsider only through a revised plan if the preferred spike fails or Media2 scope changes.
- **ALT-003**: `onvif_srvd`, the Python application, and the Node server are useful references, not lower-effort substitutes for this feature's authenticated multi-device PTZ contract. Reject unconditional adoption for the concrete gaps above.
- **ALT-004**: A commercial simulator may suit a separately provisioned QA fixture. Do not bundle it without verified licensing and offline architecture support; it does not automatically add capabilities to VCAM-created cameras.
- **ALT-005**: A deliberately limited Python SOAP/discovery facade avoids Go packaging but transfers protocol, XML, authentication and interoperability maintenance into this repository. Evaluate measured cost against the Go patch set only if Phase 1 blocks. Client packages such as `python-onvif-zeep` are not server implementations.
- **ALT-006**: Starting with Media2/H.265 or claiming Profile T broadens the scope beyond streaming/PTZ and does not follow from a few successful SOAP calls. Defer until the Media1 baseline is verified and a new operation/conformance matrix is approved.
- **ALT-007**: Restarting FFmpeg to apply each move is rejected because existing RTSP readers can stall or lose continuity. If runtime FFmpeg control cannot satisfy GOAL-005, a separate persistent decoded-frame implementation needs a new benchmarked plan; keep state-only PTZ available.
- **ALT-008**: One IP/container per camera may improve compatibility with some NVRs but adds provisioning and network ownership. Start with multiple UUIDs and per-device paths on one host; the two-client acceptance gate must verify that topology. Do not silently add macvlan or host aliases to shared systems.

## 4. Dependencies

- **DEP-001**: Phase dependencies are GOAL-001 → GOAL-002 → GOAL-003 → GOAL-004 → GOAL-005; GOAL-006 runs per supported level as specified. Digital failure does not invalidate the static/simulated release.
- **DEP-002**: Pin the selected server revision, Go toolchain compatible with its `go.mod`, transitive modules and built-artifact checksums after Phase 1. No floating branch or network fetch at runtime. Root MIT/GPL labels do not replace dependency and distribution review.
- **DEP-003**: Test-only `python-onvif-zeep`, Node `onvif`, and XML/WSDL fixtures must be version-pinned, with permitted fixture licenses and reproducible local WSDL resolution. Do not add test clients to the production image.
- **DEP-004**: Digital PTZ requires an FFmpeg build exposing runtime crop commands and the `zmq` filter, plus a lazily imported Python control client. Check the actual packaged build; distro package names alone do not establish these capabilities.
- **DEP-005**: Independent native Linux amd64/arm64 test capacity, an approved same-L2 multicast test network, explicit reachable addresses, and a writable persistent state directory are required before claiming full supported deployment coverage. Existing shared hosts require separate authorization for changes.
- **DEP-006**: Existing MediaMTX, publisher source-probe results, Pydantic configuration, ManagedProcess lifecycle and atomic health output remain dependencies; no Station ONVIF implementation is required for this plan.

## 5. Files

Existing paths are modification targets; paths marked new do not exist as part of this plan-only change.

- **FILE-001**: `src/vcam/models.py`, `src/vcam/config.py` — optional schemas, validation, relative state directory, compatibility and serialization.
- **FILE-002**: `src/vcam/cli.py` — add/init/generate integration where applicable, explicit capability flags, list/show/ready/dry-run/urls/doctor output. Existing defaults remain intact.
- **FILE-003**: `src/vcam/supervisor.py` — runtime lifecycle, source-ready descriptors, independent health, reconnect and shutdown behavior.
- **FILE-004**: `src/vcam/mediamtx.py`, `src/vcam/ffmpeg.py`, `src/vcam/binaries.py` — listener reservations, digital filter commands, optional pinned sidecar lookup/checksums.
- **FILE-005**: `src/vcam/onvif/__init__.py`, `config.py`, `identity.py`, `state.py`, `runtime.py`, `ptz.py`, `ipc.py`, `digital.py` under that package (new) — typed device descriptors, stable identity, persistence, runtime control and pixel transforms.
- **FILE-006**: `onvif-sidecar/go.mod`, `go.sum`, `cmd/vcam-onvif/main.go`, `internal/device/`, `internal/discovery/`, `internal/control/` under that directory (new) — isolated pinned Go adapter and colocated Go unit tests. `tools/onvif-prototype/` is temporary and removed after promotion; `tools/digital-ptz-prototype.py` is a reproducible diagnostic harness (new).
- **FILE-007**: `pyproject.toml`, `uv.lock`, `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml` — optional dependencies, both architecture artifacts, non-root writable state, test jobs and opt-in network setup. Add distribution notices for vendored/adapted code.
- **FILE-008**: `tests/test_config.py`, `tests/test_cli.py`, `tests/test_supervisor.py`, `tests/test_ffmpeg_builder.py`, `tests/test_live_integration.py`, `tests/test_synchronized.py` — targeted extension and compatibility coverage, not wholesale rewrites.
- **FILE-009**: `tests/test_onvif_identity.py`, `tests/test_onvif_ptz.py`, `tests/test_onvif_digital.py`, `tests/test_onvif_runtime.py`, `tests/integration/test_onvif_clients.py`, `tests/integration/onvif-client/` (new) — deterministic component tests and opt-in real-client harnesses.
- **FILE-010**: `README.md`, `docs/configuration.md`; `docs/onvif.md`, `examples/onvif-cameras.yaml` (new) — setup, capability/operation matrix, proposed syntax promoted only after implementation, network limitations and recorded validation evidence.

## 6. Testing

- **TEST-001**: Configuration compatibility: old fixtures/legacy keys/default omission, no new dependency for disabled ONVIF, schema rejection of unknown/invalid settings, compound identity, UUID collision, relative state paths, corrupt/locked state, unchanged existing auth URLs, and credential-free ONVIF URI construction.
- **TEST-002**: CLI: preset expansion, conflicting global host rejection, disabled/copy/sync constraints, dry-run redaction, unchanged default `urls`, opt-in ONVIF output, missing artifact/environment diagnostics, and no mutation of unrelated camera entries.
- **TEST-003**: Runtime: independent control/media readiness, delayed live probe, codec rejection, sidecar crash/retry exhaustion, media outage/recovery, two same-name cameras, disabled devices, listener conflicts, source fault simulation, Hello/Bye ordering, controller loss and cleanup after partial startup failure.
- **TEST-004**: Protocol/auth: XML schema/namespace handling; each baseline operation and fault; service-token isolation; bad credentials, missing/old/future timestamps, nonce replay, cross-device credentials, malformed/oversized XML, external entities, concurrency limits, request deadlines, replay-cache exhaustion and missing secrets. Inspect logs/health to confirm no secret disclosure.
- **TEST-005**: Discovery/client workflow: two identities on one HTTP listener, stable Probe/Resolve matches across restart, manual XAddr, correct service/profile selection, actual RTSP decode and negative-auth checks through both independently implemented clients. Test same-L2 discovery and bridged manual access as different topologies.
- **TEST-006**: Simulated PTZ: fake-clock absolute/relative/continuous motion, omitted axes, signed/unsigned speed spaces, timeout bounds, axis limit/Stop behavior, finite-value rejection, preset create/update/remove/cap, home persistence, full restart policy, IPC duplicate suppression, concurrent per-camera commands, and sidecar disconnect stopping motion.
- **TEST-007**: Stream-copy preservation: compare before/after FFmpeg arguments and publisher PID; movement must not introduce filters, reencoding or reader reconnection. Confirm synchronized media remains on its existing path with simulated PTZ and rejects digital PTZ. Preserve existing packet/copy regression expectations.
- **TEST-008**: Digital geometry: deterministic grid with landmarks, all pan/tilt extremes, zoom bounds and default, chroma alignment, fixed output aspect/dimensions, crop-command ordering, no invalid intermediate crop, error/reply timeout, delayed commands/coalescing, source-resolution change and last-applied status consistency.
- **TEST-009**: Digital continuity/performance: enforce the Phase 5 60-second/100-move reader/PID/dimension/decode/latency gates. Exercise file and live sources, reapply position after publisher reconnect, reject movement while unavailable, stop on IPC loss, and record CPU/frame-rate costs on both architectures. Do not extrapolate one-camera performance to a capacity guarantee.
- **TEST-010**: Packaging and regression: offline startup, non-root image, state-volume permissions, missing optional sidecar/digital dependencies, native amd64/arm64 execution, unchanged RTSP-only health, and existing unit/live/sync suites. No approved environment means deployment tests are explicitly not run, not implicitly successful.

Use existing commands for implementation validation, starting with the smallest relevant selectors:

```sh
uv run pytest tests/test_config.py tests/test_cli.py
uv run pytest tests/test_supervisor.py tests/test_ffmpeg_builder.py tests/test_synchronized.py
# After the new unit test files exist:
uv run pytest tests/test_onvif_identity.py tests/test_onvif_ptz.py tests/test_onvif_runtime.py
uv run pytest tests/test_onvif_digital.py
uv run ruff check .
uv run ruff format --check .
uv run mypy
# Full Python regression after focused suites pass:
uv run --extra prototype pytest
# Existing opt-in live suite; provision its documented prerequisites first:
VCAM_LIVE_TESTS=1 uv run pytest tests/test_live_integration.py -s
# New opt-in real-client harness; tests must skip unless explicitly enabled:
VCAM_ONVIF_TESTS=1 uv run pytest tests/integration/test_onvif_clients.py -s
# After the sidecar module exists:
(cd onvif-sidecar && go test ./...)
```

TASK-002 must make the Python integration harness invoke the pinned Node client harness and document its dependency-install command, so both clients are covered by the explicit opt-in suite. Network/multicast tests must not bind production ports or contact shared hosts during ordinary `pytest`. Add a tested opt-in dependency extra for ONVIF integration clients; document its exact invocation when versions are pinned. Install/restore dependencies only when changing manifests or after a missing-dependency failure.

**This plan-only change:** validate Markdown/front matter, mandatory sections, unique identifier declarations, local existing-path references and whitespace/diff. Do not install candidate dependencies or run media/code suites solely to validate this document. No implementation tests or interoperability runs have been performed by writing this plan.

## 7. Risks & Assumptions

- **RISK-001**: Small server projects may overstate protocol coverage. The Go candidate's inspected movement test can tolerate namespace failures, and its release build script may continue after target failures; neither is adequate acceptance evidence. Phase 1 tests actual client calls and executable artifacts.
- **RISK-002**: SOAP dialect/auth bootstrap differences can break otherwise correct-looking servers. Preserve strict auth by default, test both clients, and revise the explicit policy before supporting exceptions; do not make unauthenticated access a hidden compatibility fallback.
- **RISK-003**: Multicast and NAT differ across Docker Desktop, Linux bridge, host networking and VLANs. Advertised host and discovery interface are separate controls; manual XAddr support is required. Only tested topologies may be called supported.
- **RISK-004**: Clients may assume one IP per camera or one conventional device-service path. If the two-client same-host/multiple-path gate fails, stop and scope a different endpoint layout; do not consume shared IP addresses automatically.
- **RISK-005**: Digital PTZ forces decode/encode and may substantially reduce camera density, especially on arm64. No hardware acceleration or camera-count guarantee is included. Benchmark and publish measured costs before enabling the preset.
- **RISK-006**: FFmpeg w/h/x/y updates are separate commands and can yield transient invalid geometry; runtime dimension changes can disturb downstream filters/encoding. GOAL-005 explicitly tests these cases; availability of crop commands alone is insufficient.
- **RISK-007**: Live streams can disappear or change dimensions/codec. Delay truthful metadata until probe results exist, keep stable device identity, stop unavailable digital motion and reapply position only after successful media reconstruction.
- **RISK-008**: Persistence creates operational identity and permission concerns. Stable namespace plus explicit UUIDs avoids list-order drift; exclusive locking and atomic writes protect local state, while copied deployments require documented namespace management.
- **RISK-009**: A Go sidecar adds release artifacts and cross-language IPC. The bounded adapter and single authoritative state model limit scope; failure of the spike requires a new decision rather than an open-ended protocol rewrite.
- **RISK-010**: Profile S is in deprecation transition; the official page gives March 31, 2027 as the final product-conformance submission date. This plan targets experimental interoperability, not certification. Future product claims require reassessing Profile T and the formal conformance process.
- **ASSUMPTION-001**: The user wants an optional VCAM test capability, not physical camera motor control, a new frontend, or formal ONVIF certification. Camera creation currently occurs through CLI/YAML.
- **ASSUMPTION-002**: Initial client testing can use an isolated trusted LAN and H.264 test sources. Internet exposure, HTTPS certificate management, device user administration, recording/events, audio control, snapshots, tours, and Media2 are outside the initial contract.
- **ASSUMPTION-003**: State-only PTZ is useful to develop future Station discovery/control behavior, but does not validate visual tracking or camera actuation. Digital PTZ is required for tests that assert image movement.
- **ASSUMPTION-004**: Independent-client success is necessary but does not guarantee future Station compatibility. Station integration must later repeat the same workflow against its actual implementation and supported auth/network choices.

## 8. Related Specifications / Further Reading

### Standards and media control

- [ONVIF specifications index](https://www.onvif.org/profiles/specifications/) — authoritative service specifications and WSDLs.
- [ONVIF Core specification](https://www.onvif.org/specs/core/ONVIF-Core-Specification.pdf) — inspected 26.06: §7.3.1 stable endpoint identity, §§7.3.2–7.3.5 Hello/Probe/Resolve/Bye and §8.1.2.2 service addresses. Re-check revision before implementing.
- [Device WSDL](https://www.onvif.org/ver10/device/wsdl/devicemgmt.wsdl), [Media1 WSDL](https://www.onvif.org/ver10/media/wsdl/media.wsdl), [Media2 WSDL](https://www.onvif.org/ver20/media/wsdl/media.wsdl), [PTZ WSDL](https://www.onvif.org/ver20/ptz/wsdl/ptz.wsdl).
- [Media1 service specification](https://www.onvif.org/specs/srv/media/ONVIF-Media-Service-Spec.pdf), [Media2 service specification](https://www.onvif.org/specs/srv/media/ONVIF-Media2-Service-Spec.pdf), [PTZ service specification](https://www.onvif.org/specs/srv/ptz/ONVIF-PTZ-Service-Spec.pdf), [Streaming specification](https://www.onvif.org/specs/stream/ONVIF-Streaming-Spec.pdf).
- [OASIS WS-Discovery 1.1](https://docs.oasis-open.org/ws-dd/discovery/1.1/os/wsdd-discovery-1.1-spec-os.html) — discovery concepts; do not substitute its namespaces for ONVIF's older 2005/04 dialect without checking Core.
- [Profile S and deprecation information](https://www.onvif.org/profiles/profile-s/), [Profile T](https://www.onvif.org/profiles/profile-t/), [conformance](https://www.onvif.org/profiles/conformance/), [conformant products](https://www.onvif.org/conformant-products/).
- [FFmpeg full documentation](https://ffmpeg.org/ffmpeg-all.html) — `crop` runtime commands, `zmq` filter, named filter instances and command/reply protocol. Verify actual build with `ffmpeg -filters` and `ffmpeg -h filter=crop`; runtime-command support and libzmq are build-dependent.

### Pinned implementation evidence

- [Go server types and identity](https://github.com/0x524a/onvif-go/blob/70aa86aaa08d2bd19ff89e366000c7c6e71c70cc/server/types.go#L51-L124), [external stream URI](https://github.com/0x524a/onvif-go/blob/70aa86aaa08d2bd19ff89e366000c7c6e71c70cc/server/media.go#L267-L304), [SOAP dispatch](https://github.com/0x524a/onvif-go/blob/70aa86aaa08d2bd19ff89e366000c7c6e71c70cc/server/soap/handler.go#L122-L189), [PTZ motion implementation](https://github.com/0x524a/onvif-go/blob/70aa86aaa08d2bd19ff89e366000c7c6e71c70cc/server/ptz.go#L206-L315), [discovery responder](https://github.com/0x524a/onvif-go/blob/70aa86aaa08d2bd19ff89e366000c7c6e71c70cc/discovery/responder.go#L105-L153), [movement test](https://github.com/0x524a/onvif-go/blob/70aa86aaa08d2bd19ff89e366000c7c6e71c70cc/server/ptz_test.go#L426-L465).
- [C simple server](https://github.com/roleoroleo/onvif_simple_server/tree/95c17f7ef00f16dcaef938951cdf3e28357247f8), [MAC-derived discovery identity](https://github.com/roleoroleo/onvif_simple_server/blob/95c17f7ef00f16dcaef938951cdf3e28357247f8/wsd_simple_server.c#L313-L328), [PTZ hooks](https://github.com/roleoroleo/onvif_simple_server/blob/95c17f7ef00f16dcaef938951cdf3e28357247f8/ptz_service.c#L708-L846).
- [C++ server PTZ implementation](https://github.com/KoynovStas/onvif_srvd/blob/df09d0ac77b1f6540a32a5fab92e1226ad2a2f9d/src/ServicePTZ.cpp#L287-L409).
- [Python application service/authentication](https://github.com/BigTonyTones/Tonys-Onvf-RTSP-Server/blob/f15c6047a0eb9b3fc3361b2e65c005315c05a868/app/onvif_service.py#L600-L635), [service registration](https://github.com/BigTonyTones/Tonys-Onvf-RTSP-Server/blob/f15c6047a0eb9b3fc3361b2e65c005315c05a868/app/onvif_service.py#L443-L456).
- [Node server service registration](https://github.com/daniela-hase/onvif-server/blob/7aa2c541b67b1a2760887a1706d7a5e45e5ae1a4/main.js#L90-L94), [server implementation](https://github.com/daniela-hase/onvif-server/blob/7aa2c541b67b1a2760887a1706d7a5e45e5ae1a4/src/onvif-server.js).
- [Python ONVIF client](https://github.com/FalkTannhaeuser/python-onvif-zeep), [Node ONVIF client](https://github.com/agsh/onvif) — validation clients, not server dependencies.
- [HappyTime ONVIF server](https://www.happytimesoft.com/products/onvif-server/index.html), [multi-server](https://www.happytimesoft.com/products/multi-onvif-server/index.html) — commercial comparisons only.

### Local architecture references

- [Models](../src/vcam/models.py), [configuration](../src/vcam/config.py), [CLI](../src/vcam/cli.py), [supervisor](../src/vcam/supervisor.py), [MediaMTX planning](../src/vcam/mediamtx.py), [FFmpeg builder](../src/vcam/ffmpeg.py).
- [Configuration guide](../docs/configuration.md), [Docker image](../Dockerfile), [Compose](../docker-compose.yml), [package/dependency configuration](../pyproject.toml), [CI](../.github/workflows/ci.yml).
- [Existing capture/replay plan](feature-pcap-capture-replay-1.md) — separate fidelity-oriented media path; not automatically covered by adding fields to `CameraSpec`.
