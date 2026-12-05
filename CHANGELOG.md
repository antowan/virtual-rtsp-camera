# Changelog

All notable changes to **vcam** are documented here.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

<!-- ─────────────────────────────────────────────────────────────────────────
  HOW TO ADD A RELEASE ENTRY
  ──────────────────────────
  1. Copy the [Unreleased] block, replace "Unreleased" with the new version and
     today's date: ## [1.2.3] - 2025-06-15
  2. Clear the copied [Unreleased] block, ready for the next cycle.
  3. Add a link at the bottom of the file.
  4. Tag the commit: git tag v1.2.3 && git push --tags
     → the Release workflow fires, extracts this block, and creates the GitHub
       Release with the wheel attached.

  Only include headings that have entries.  Standard headings:
    ### Added        — new features visible to users
    ### Changed      — changes to existing behaviour
    ### Deprecated   — features to be removed in a future version
    ### Removed      — features removed in this version
    ### Fixed        — bug fixes
    ### Security     — vulnerability fixes
──────────────────────────────────────────────────────────────────────────── -->

## [Unreleased]

### Added

- `ControlClientV2` (`vcam.control_client_v2`): a Python client for control API
  v2 with one method per resource and action, version discovery, dry runs, and
  disruption plans in errors. Reads record the config revision they saw
  (`seen_revision`) so a change can be made against exactly what was read.
- The `vcam` package ships `py.typed`, so type checkers see its annotations.
- On an engine that serves v2 and owns a `version: 2` config, `vcam camera` and
  `vcam config` use `/api/v2`: cameras by ID, `--dry-run` and
  `--allow-disruption` on changes. A new `vcam scene` group lists, sets,
  removes, starts, stops and restarts scenes. `vcam status` shows the API
  versions the engine serves. A v2 change is sent against the revision the
  command read, so a concurrent edit fails instead of being overwritten.
- Control API v2 lists and inspects media files (capability `assets`), so a
  client can pick a source without access to the engine's filesystem.
  `control.media_roots` names the directories it may list; a change to it
  needs no restart. `GET /api/v2/assets` lists the roots, or one directory of
  one root with each file's size, modification time and the `source` to put
  in a camera. `POST /api/v2/assets/probe` reports a video file's media
  details and whether it can play on a camera clock or in a scene. Paths
  outside a root, hidden entries and symbolic links leaving the root are
  refused or left out.
- `vcam replay --shared-timeline` plays one looping timeline for every reader
  instead of one copy per reader from packet 0, so readers that connect at
  different times see the same moment. A reader that connects mid-loop joins
  at the next H.264 IDR or H.265 IRAP keyframe, parameter sets included, and
  the `PLAY` response's `RTP-Info` gives that packet's sequence number and
  timestamp. Captures without such a keyframe are joined at the next loop
  start. It requires `--loop` and `--rewrite-on-loop`.

### Changed

- Waiting for an operation polls every 0.2 s at first, then backs off to once a
  second, instead of polling every 0.2 s until it settles.

### Fixed

- `ControlClientV2`:
  - Writes wait up to 60 s for an answer, since a change can probe media
    first. Before, a write that took more than 5 s was reported as
    "cannot reach control endpoint" although the engine went on to make it.
    Now a write with no answer fails with `outcome_unknown`.
  - Every change and action takes `idempotency_key=`, so a resent change
    returns the original operation instead of being made twice.
  - A change the client waited for records its new revision in
    `seen_revision`, so changes can be chained. The revision read just before
    a change sent without one is no longer recorded.
  - A failed or cancelled operation raises `OperationFailed`, a subclass of
    `ControlClientError`.
  - `probe()` refuses a source together with a camera, and `plan()` refuses a
    revision without a document.
- The `vcam` CLI:
  - keeps working on a config file that is broken on disk, with a warning,
    instead of failing every command;
  - counts v2 cameras in `vcam status`, and their streams separately;
  - refuses `vcam scene set --replay` up front, since this engine cannot put
    replays in scenes.
- Control API v2: when a scene needs PyAV and it is not installed, a change
  fails with `501 capability_unavailable` naming `vcam[sync]`, instead of
  `422 admission_failed` with "cannot read media".
- An action on one camera no longer reports every camera and stream on the same
  server as `unknown` and then reports them again. Only a publisher that was
  replaced is `unknown` until MediaMTX is read again; the others keep their
  state and send no event.
- A plan's reason for a camera that restarts with a scene now follows the
  scene's effect: `scene lane forms`, `scene lane re-forms` or `scene lane
  dissolves`. It used to say `re-forms` in all three cases.
- Control API v2:
  - a change to `control.media_roots` alone is applied without a restart, as
    documented, instead of being refused as `restart_required`;
  - a document the engine cannot serve, such as a replay on the RTSP port,
    gets `422 validation_failed` instead of `500 internal_error`;
  - an asset listing leaves out file names that are not valid UTF-8 and files
    removed while it is read, instead of failing with `500`.
- The control API limits `PUT` bodies to 1 MiB and requires JSON, as it does for
  `POST` and `PATCH`.
- Starting the engine no longer waits 20 s for the cameras of a stopped clock.
- An apply the engine refuses no longer forgets which cameras and clocks were
  stopped, so they stay stopped after the next restart.

## [0.7.0] - 2026-11-25

### Added

- `vcam run --control` starts an authenticated HTTP API for managing cameras
  and watching engine events. The CLI can add, edit, start, or stop an
  individual camera without restarting the other streams. Install `vcam[control]`
  to enable the server; ordinary runs open no control listener.

### Changed

- The `sync` and `prototype` extras now require PyAV 17.1 or later in the
  17.x series (previously 16.x). The `replay` extra now requires Scapy 2.8
  or later. Neither library is required by the base CLI.

### Fixed

- MediaMTX readiness checks no longer route loopback API calls through
  `HTTP_PROXY`/`ALL_PROXY` environment proxies.

### Security

- Update the default MediaMTX download from `v1.20.1` to `v1.21.4`, which
  includes `golang.org/x/net` `v0.62.0`.

## [0.6.0] - 2026-10-09

### Added

- Live RTSP/TCP and UDP sources with low-latency, timeout-bounded input,
  clean-stream copy forwarding, per-camera faults and source-outage recovery.
- `waiting-for-source` health state, credential-redacted live sources, and an
  opt-in synthetic stream contract test covering format, CPU and recovery.

## [0.5.0] - 2026-10-06

### Added

- Synchronized playback application tests now map RTCP Sender Reports and RTP
  timestamps back to decoded fixture frames across baseline and publisher
  recovery, and verify cross-camera scene-start alignment within one frame.

### Changed

- Clarify that native Linux containers share the host kernel clock and that
  granting `CAP_SYS_TIME` can affect the host; clock adjustment is safe only
  in an isolated VM or when changing the host clock is explicitly intended.
- Document the related RTCP-SR timestamp correction in
  [edge-ai/aibox-webserver-backend-ms3#905](https://github.com/edge-ai/aibox-webserver-backend-ms3/pull/905).

---

---

## [0.4.1] - 2026-10-05

### Changed

- Update the Ruff development dependency from 0.16.8 to 0.16.9 (#24).
- Update the Docker Hub description GitHub Action from v4 to v5 (#21).
- Retain the synchronized H.264 playback integration released in 0.4.0.

---

## [0.4.0] - 2026-10-05

### Added

- Opt-in synchronized H.264 copy playback through `sync_group` in the VCAM
  package, configuration and supervisor. Compatible constant-frame-rate assets
  share a monotonic scene clock across loops and recover isolated publishers at
  admitted IDR points without restarting healthy peers.
- Source admission, bounded indexing, startup barriers, progress watchdogs and
  per-member synchronization health diagnostics. Install `vcam[sync]` for the
  optional Python backend; Docker includes it.
- Controlled 44-second application tests covering ten scene wraps, late joins,
  reconnects, B-frame worker exits and suspended-worker recovery. The decoded
  receipt spread gate remains 33.333 ms; this is not a universal skew SLA.

### Changed

- README reorganized as a landing page with dedicated configuration, Docker,
  service and testing guides.

### Fixed

- Synchronized worker shutdown uses isolated command pipes instead of shared
  stop-event locks that could deadlock after a worker was killed.
- Startup readiness waits continue servicing active synchronization groups.
- Diagnostic telemetry is drained before watchdog evaluation and final evidence
  collection.

Controlled local application tests and Docker runtime smoke passed.
Representative workloads, networks and deployment environments require
separate qualification; these results are not a universal synchronization SLA.

---

## [0.3.1] - 2026-09-24

### Fixed

- Replay now matches UDP RTP packets against the source and destination
  endpoints negotiated in the RTSP handshake, preventing unrelated
  colliding-port traffic from contaminating a track.
- `SETUP` requests for an unknown track URI now return `404` instead of
  silently configuring the first track.

---

## [0.3.0] - 2026-09-15

### Added

- Optional Toxiproxy Docker Compose profile for TCP network chaos testing,
  including runtime latency, bandwidth, timeout, and disconnect scenarios.
- `vcam doctor` reports the optional Toxiproxy CLI or API when available.

---

## [0.2.0] - 2026-08-30

### Added

- `vcam replay` serves a captured RTSP/RTP session back byte for byte, over
  interleaved TCP or UDP, preserving the original payloads and inter-packet
  timing. Captures are recorded with `tcpdump`; see docs/capture-replay.md for the workflow.

### Changed

- The capture size limit is now 256 MB, down from 512 MB. Loading a capture
  costs about 6x the file size in memory at roughly 15 MB/s, so the old limit
  quietly allowed a ~3 GB resident set. The refusal message states the memory a
  load would need.
- Replay warns when the host could not keep pace with the capture. Late packets
  were counted but never reported, and absolute deadlines keep the stream in
  sync regardless, so the operator had no way to see it.

### Fixed

- `--sdp` descriptions were modified in place while a capture was being
  matched, dropping any media block the capture had no stream for.
- `vcam --version` reported the wrong version. It was hardcoded in
  `vcam/__init__.py` and had drifted two releases behind `pyproject.toml`; it is
  now read from the installed distribution.
- `ReplayServer.shutdown()` could return while a reader was still being sent
  RTP. Two separate races: callers of `stop_player` after the first returned
  without waiting, and a connection was unregistered before it was closed, so
  shutdown could not see it.
- A capture played with `--no-loop` never hung up when it ran out, leaving
  clients waiting on a silent connection.
- The MediaMTX API port preflight probed `0.0.0.0` while MediaMTX binds
  `127.0.0.1`, so a taken port looked free and startup failed later with a
  message blaming the RTSP port.

### Security

- Container security updates were being served from a stale build cache, so
  `apt-get upgrade` had frozen at the packages current when the cache was
  written. The layer is now keyed on the build date and refreshes daily.

---

## [0.1.4] - 2026-08-26

### Added

- `vcam generate` — interactive wizard that scans a directory for video files
  and guides the user through building a `cameras.yaml` without writing YAML by
  hand. For each discovered file it asks whether to include it, confirms or
  overrides the camera name (auto-derived from the file stem), probes the file
  with ffprobe to recommend `copy` vs `transcode`, and accepts a start offset.
  Server settings (RTSP port, optional auth) are collected at the end. Supports
  `--scan <dir>` to target a specific folder and `--force` to overwrite an
  existing config.

---

## [0.1.3] - 2026-08-25

### Added

- Repository governance baseline for public collaboration with low maintainer
  overhead:
  - MIT `LICENSE`
  - `CONTRIBUTING.md` with scope boundaries and issue-first policy
  - `CODE_OF_CONDUCT.md` (Contributor Covenant 2.1)
  - GitHub issue templates for bug reports and feature requests
  - pull request template with focused review checklist
  - stale workflow to auto-manage inactive issues/PRs
- README badges and a contribution policy summary to improve discoverability and
  set contribution expectations on the landing page.

---

## [0.1.2] - 2026-08-25

### Added

- Demo entrypoint for zero-config Docker usage:
  `scripts/entrypoint.sh` now auto-generates a ready-to-run `cameras.yaml` from
  mounted sample videos when no config is provided, so container users can start
  streaming with minimal setup.

### Changed

- Bump GitHub Actions to current majors via Dependabot (#5):
  `actions/checkout` v4 -> v7, `actions/upload-artifact` v4 -> v7,
  `actions/download-artifact` v4 -> v8, `astral-sh/setup-uv` v5 -> v7,
  `docker/setup-qemu-action` v3 -> v4, `docker/setup-buildx-action` v3 -> v4,
  `docker/login-action` v3 -> v4, `docker/build-push-action` v6 -> v7,
  `docker/metadata-action` v5 -> v6, `softprops/action-gh-release` v2 -> v3.
- Bump `typer` 0.27.0 -> 0.27.1 via Dependabot (#3). This also raised the
  declared floor from `typer>=0.12` to `typer>=0.27.1`.

---

## [0.1.1] - 2026-08-25

### Security

- Bump the bundled MediaMTX from `v1.19.3` to `v1.20.1`. The v1.19.3 binary was
  built with Go 1.26.5 and carried 9 fixable HIGH advisories in the Go standard
  library (CVE-2026-39821, -33818, -46600, -56853, -56858, -56859, -56860,
  -56862) plus CVE-2026-71556 in `go-git`; v1.20.1 is built with Go 1.26.6.
- Runtime image: `apt-get upgrade` during build so `trixie-security` updates
  published after the base image was cut are picked up.
- Runtime image: remove `perl-base`. Nothing in the image needs it (ffmpeg and
  CPython both verified working without it) and it shipped CVE-2026-12087,
  -13221 and -48959, none of which have a fixed package in Debian trixie.
- Runtime image: uninstall `pip` after the wheel is installed. It is unused at
  runtime and carried 7 known advisories.
- CI: Docker builds now run with `pull: true` so a cached stale base image
  cannot silently reintroduce patched vulnerabilities.

  Net effect: fixable CRITICAL/HIGH findings in the published image drop from
  9 to 0.

  Known accepted risk: `libcjson1` CVE-2026-67215 / -29036 / -67216 remain.
  The package is a hard dependency of `librist4`, which Debian's (and Alpine's)
  `ffmpeg` is linked against, so it cannot be removed without a custom ffmpeg
  build. No fixed version is available upstream.

### Added

- `.github/dependabot.yml` — weekly update checks for uv, Docker and GitHub
  Actions dependencies.
- CI now fails on *fixable* CRITICAL/HIGH image vulnerabilities via Trivy.
  Unfixable findings are ignored so the pipeline is not permanently blocked.
- Publish wheel to GitHub Packages (PyPI registry) on every release.
  (Removed later in this same release — see Fixed.)
- Push `konekuto/vcam:main` to Docker Hub on every merge to `main`.

### Fixed

- CI: pinned the Trivy scan step to `aquasecurity/trivy-action@v0.36.0`; the
  previously referenced `@0.28.0` was missing the `v` prefix and could not be
  resolved, failing every Docker build job.
- CI release pipeline: removed the "Publish to GitHub Packages" job. GitHub
  Packages has no PyPI registry (only npm, RubyGems, Maven, Gradle, Docker and
  NuGet), so `https://pypi.pkg.github.com/...` always returned 404. Because
  `release` declared `needs: [build, publish, docker]`, that failure skipped
  the "Create GitHub Release" job and blocked every release. The wheel and
  sdist are still attached to the GitHub Release as assets.
- CI release pipeline: fixed duplicate workflow content causing YAML parse error.
- CI release pipeline: release body now written via Python to avoid shell
  interpolation of backtick-quoted text in CHANGELOG entries.
- CI: Docker Hub push jobs now reference the `dockerhub` environment so
  `DOCKERHUB_USERNAME` / `DOCKERHUB_TOKEN` secrets are correctly injected.


---

## [0.1.0] - 2025-08-25

### Added

- `vcam run` — start one or more looping RTSP cameras from local video files,
  multiplexed over a single port via MediaMTX (auto-downloaded, SHA-256 verified).
- `vcam init / add / list / urls / show` — configuration file management
  (`cameras.yaml`).
- `vcam probe` — inspect a video file and show which stream mode `auto` would pick.
- `vcam doctor` — check that ffmpeg, ffprobe and MediaMTX are present.
- `vcam install-server` — pre-fetch the MediaMTX binary into the local cache.
- `vcam service install / start / stop / status / uninstall / logs` — register
  the stack as a **systemd user unit** (Linux) or **launchd LaunchAgent** (macOS),
  no root required.
- `python -m vcam` entry-point so service units work even when `vcam` is not on
  the system `PATH`.
- Fault-simulation modes: `noise`, `degraded`, `frozen`, `blackout`, `flaky`,
  `stutter` (useful for testing downstream analytics pipelines).
- Linux `aarch64` support (downloads the `linux_arm64` MediaMTX build).
- macOS Apple Silicon support with Rosetta detection.

---

<!-- version diff links ────────────────────────────────────────────────────── -->
[Unreleased]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.7.0...HEAD
[0.7.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/antoine-em/virtual-rtsp-camera/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/antoine-em/virtual-rtsp-camera/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/antoine-em/virtual-rtsp-camera/compare/v0.1.4...v0.2.0
[0.1.4]: https://github.com/antoine-em/virtual-rtsp-camera/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/antoine-em/virtual-rtsp-camera/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/antoine-em/virtual-rtsp-camera/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/antoine-em/virtual-rtsp-camera/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/antoine-em/virtual-rtsp-camera/releases/tag/v0.1.0
