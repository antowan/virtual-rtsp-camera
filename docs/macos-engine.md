# Standalone macOS engine

Each release attaches a self-contained engine bundle per Mac architecture:

| Asset | For |
| --- | --- |
| `vcam-engine-<version>-macos-arm64.tar.gz` | Apple Silicon |
| `vcam-engine-<version>-macos-x64.tar.gz` | Intel Macs |

Each bundle holds a frozen `vcam` CLI (no Python installation needed), the
pinned MediaMTX server it was tested with, `engine.json` describing the
build, and `LICENSES/`. The **VCam Studio** desktop app ships this bundle;
you can also use it directly:

```bash
shasum -a 256 -c vcam-engine-0.7.0-macos-arm64.tar.gz.sha256
tar -xzf vcam-engine-0.7.0-macos-arm64.tar.gz
cd vcam-engine-0.7.0-macos-arm64
VCAM_MEDIAMTX_BIN="$PWD/mediamtx" ./vcam/vcam run --source ~/Movies/clip.mp4
```

`ffmpeg`/`ffprobe` are **not** bundled. Install them with `brew install ffmpeg`.
Bundles are ad-hoc signed only. A browser download is quarantined, so either
clear it (`xattr -dr com.apple.quarantine <dir>`) or use the notarized
desktop app.

## What is inside

The default build freezes the `control` and `sync` extras: the control API
and synchronized playback. `replay` (scapy, GPL-2.0) is left out so the
redistributed bundle stays permissively licensed.

## Building and gating

```bash
packaging/macos/build-engine.sh                       # native arch only
packaging/macos/smoke-engine.sh dist/engine/vcam-engine-*-macos-arm64
```

`VCAM_ENGINE_EXTRAS` (default `control,sync`), `VCAM_ENGINE_PYTHON` (default
`3.12`) and `PYINSTALLER_VERSION` tune the build. PyInstaller cannot
cross-compile, so build on each architecture. Under Rosetta the script refuses
to run.

The smoke test is the release gate, and CI runs it on every pull request
(arm64). Both release builds run it too. It uses only the bundle: no Python
and no MediaMTX download. It covers these checks:

1. `vcam --version` reports the source version and `doctor` finds MediaMTX.
2. A daemon with the control API starts from an empty YAML, accepts an
   authenticated `vcam add`, preserves YAML comments and decodes the stream.
3. A `sync_group` pair decodes, which proves frozen spawn publishers work.

A failing smoke test keeps that release's assets off GitHub.
