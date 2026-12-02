#!/usr/bin/env bash
# Release gate for the standalone macOS engine bundle.
#
#   packaging/macos/smoke-engine.sh dist/engine/vcam-engine-<ver>-macos-<arch>
#
# Proves, using only the bundle (no Python, no MediaMTX download):
#   1. the frozen CLI starts and `doctor` finds the bundled MediaMTX;
#   2. a controlled daemon starts from an empty config and accepts an
#      authenticated `vcam add`, persisting it to YAML;
#   3. the published RTSP stream decodes;
#   4. a synchronized group (spawned publishers) decodes, when the bundle
#      includes the `sync` extra.
# Requires ffmpeg/ffprobe on PATH (the bundle does not ship them).
set -euo pipefail

bundle="$(cd "${1:?usage: smoke-engine.sh <bundle-dir>}" && pwd)"
vcam="$bundle/vcam/vcam"
[[ -x "$vcam" ]] || { echo "error: $vcam is not executable" >&2; exit 1; }
command -v ffmpeg >/dev/null || { echo "error: ffmpeg is required for the smoke test" >&2; exit 1; }

work="$(mktemp -d)"
engine=""
cleanup() {
    if [[ -n "$engine" ]]; then
        kill -TERM "$engine" 2>/dev/null || true
        wait "$engine" 2>/dev/null || true
    fi
    rm -rf "$work"
}
trap cleanup EXIT
trap '[[ -f "$work/engine.log" ]] && { echo "--- engine.log"; cat "$work/engine.log"; } >&2' ERR

# Never touch the developer's state or cache, and never download MediaMTX.
export VCAM_STATE_DIR="$work/state"
export VCAM_CACHE_DIR="$work/empty-cache"
export VCAM_MEDIAMTX_BIN="$bundle/mediamtx"
cd "$work"

# wait_for <seconds> <command...>: poll until the command succeeds.
wait_for() {
    local deadline=$((SECONDS + $1))
    shift
    until "$@" >/dev/null 2>&1; do
        ((SECONDS < deadline)) || return 1
        sleep 0.2
    done
}

decodes() {
    ffmpeg -nostdin -v error -rtsp_transport tcp -timeout 2000000 \
        -i "$1" -map 0:v:0 -frames:v 1 -f null -
}

echo "==> version: $("$vcam" --version)"
"$vcam" doctor > doctor.txt 2>&1 || { cat doctor.txt >&2; exit 1; }
grep -qi mediamtx doctor.txt

ffmpeg -nostdin -v error -f lavfi -i testsrc2=size=160x120:rate=12 \
    -t 2 -c:v libx264 -pix_fmt yuv420p -g 12 clip.mp4

cat > cameras.yaml <<'YAML'
# keep this comment
control: {enabled: true, port: 0}
server: {host: 127.0.0.1, rtsp_port: 18554, api_port: 19997}
cameras: []
YAML
"$vcam" run -c cameras.yaml > engine.log 2>&1 &
engine=$!

wait_for 30 "$vcam" status -c cameras.yaml --json
"$vcam" add clip.mp4 --name live -c cameras.yaml --json > operation.json
python3 - <<'PY'
import json
op = json.load(open("operation.json"))
assert op["status"] == "succeeded" and op["config_persisted"] and op["applied"], op
PY
grep -Fq '# keep this comment' cameras.yaml
grep -Fq 'name: live' cameras.yaml
wait_for 30 decodes rtsp://127.0.0.1:18554/live
echo "==> controlled daemon published and decoded rtsp://127.0.0.1:18554/live"

kill -TERM "$engine"
wait "$engine" || true
engine=""

if python3 -c 'import json,sys; sys.exit("sync" not in json.load(open(sys.argv[1]))["extras"])' \
    "$bundle/engine.json"; then
    cat > sync.yaml <<'YAML'
server: {host: 127.0.0.1, rtsp_port: 18555, api_port: 19998}
cameras:
  - {name: left, source: clip.mp4, sync_group: rig}
  - {name: right, source: clip.mp4, sync_group: rig}
YAML
    "$vcam" run -c sync.yaml > engine.log 2>&1 &
    engine=$!
    wait_for 45 decodes rtsp://127.0.0.1:18555/left
    wait_for 15 decodes rtsp://127.0.0.1:18555/right
    echo "==> synchronized group decoded (frozen spawn publishers work)"
fi

echo "OK: $(basename "$bundle") passed the engine smoke test"
