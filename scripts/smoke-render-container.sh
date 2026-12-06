#!/usr/bin/env bash
# Run inside a disposable runtime image with --network none, not on a shared host.
# Renders a transcoded clock stream with the image's own ffmpeg and checks that
# the clock admits it: renders depend on ffmpeg's timestamp arithmetic.
set -euo pipefail
work="$(mktemp -d)"
cd "$work"
export VCAM_CACHE_DIR="$work/cache"
for rate in 25 30000/1001; do
    ffmpeg -nostdin -v error -y -f lavfi -i "testsrc2=size=320x240:rate=$rate" \
        -frames:v 150 -c:v libx264 -g 30 -bf 2 -pix_fmt yuv420p "clip.mp4"
    python - <<'PY'
from pathlib import Path

from vcam.models import CameraSpec
from vcam.render import render
from vcam.synchronized import admit_source, compatible_sources

camera = CameraSpec.model_validate(
    {
        "name": "gate/low",
        "source": "clip.mp4",
        "sync_group": "gate",
        "mode": "transcode",
        "video": {"resolution": "160x120", "bitrate": "300k"},
        "simulation": {"mode": "noise"},
    }
)
source, rendered = admit_source(Path("clip.mp4")), admit_source(render(camera))
compatible_sources([source, rendered])
print(f"render admitted: {rendered.frames} frames at {rendered.rate} fps")
PY
done
