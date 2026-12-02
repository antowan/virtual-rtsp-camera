#!/usr/bin/env bash
# Build the standalone macOS vcam engine: a frozen `vcam` CLI plus the pinned
# MediaMTX binary, with no Python installation required.
#
#   packaging/macos/build-engine.sh            # build for the host architecture
#   VCAM_ENGINE_EXTRAS=control packaging/macos/build-engine.sh
#
# Output (in dist/engine/):
#   vcam-engine-<version>-macos-<arch>/        unpacked bundle
#   vcam-engine-<version>-macos-<arch>.tar.gz  release asset
#   vcam-engine-<version>-macos-<arch>.tar.gz.sha256
#
# The desktop app (VCam Studio) consumes this tarball. ffmpeg is NOT bundled:
# it is resolved from PATH (Homebrew) at run time. See docs/macos-engine.md.
set -euo pipefail

[[ "$(uname -s)" == "Darwin" ]] || { echo "error: macOS only" >&2; exit 1; }

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$root"

# Extras frozen into the engine. `replay` (scapy, GPL-2.0) is deliberately
# left out of the default so the redistributed bundle stays permissively
# licensed; opt in explicitly if you accept that.
extras="${VCAM_ENGINE_EXTRAS:-control,sync}"
pyinstaller_version="${PYINSTALLER_VERSION:-6.22.3}"
python_version="${VCAM_ENGINE_PYTHON:-3.12}"

case "$(uname -m)" in
    arm64) arch=arm64 ;;
    x86_64) arch=x64 ;;
    *) echo "error: unsupported architecture $(uname -m)" >&2; exit 1 ;;
esac
if [[ "$(sysctl -n sysctl.proc_translated 2>/dev/null || echo 0)" == 1 ]]; then
    echo "error: running under Rosetta; build natively for each architecture" >&2
    exit 1
fi

version="$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml | head -1)"
[[ -n "$version" ]] || { echo "error: cannot read version from pyproject.toml" >&2; exit 1; }

name="vcam-engine-${version}-macos-${arch}"
out="$root/dist/engine"
work="$root/build/engine-${arch}"
bundle="$out/$name"
rm -rf "$work" "$bundle" "$out/$name.tar.gz" "$out/$name.tar.gz.sha256"
mkdir -p "$work" "$out"

echo "==> building $name (extras: $extras, Python $python_version)"

# An isolated, locked environment: same resolution as CI, plus PyInstaller.
venv="$work/venv"
extra_args=()
IFS=',' read -ra extra_list <<< "$extras"
for extra in "${extra_list[@]}"; do
    [[ -n "$extra" ]] && extra_args+=(--extra "$extra")
done
UV_PROJECT_ENVIRONMENT="$venv" uv sync --frozen --no-dev --python "$python_version" \
    "${extra_args[@]}"
uv pip install --python "$venv/bin/python" "pyinstaller==$pyinstaller_version"

collect=(--collect-submodules vcam --collect-submodules rich --copy-metadata vcam)
if [[ ",$extras," == *",control,"* ]]; then
    collect+=(--collect-submodules uvicorn --collect-submodules fastapi)
fi
if [[ ",$extras," == *",sync,"* ]]; then
    collect+=(--collect-all av)
fi

"$venv/bin/pyinstaller" \
    --noconfirm --clean --onedir --console \
    --name vcam \
    --distpath "$work/dist" \
    --workpath "$work/pyinstaller" \
    --specpath "$work" \
    "${collect[@]}" \
    packaging/macos/vcam_entry.py

mkdir -p "$bundle/LICENSES"
cp -R "$work/dist/vcam" "$bundle/vcam"
cp LICENSE "$bundle/LICENSES/vcam-LICENSE.txt"

# MediaMTX (MIT): the pinned, checksum-verified release vcam itself uses.
cache="$work/cache"
VCAM_CACHE_DIR="$cache" "$bundle/vcam/vcam" install-server
mediamtx="$(find "$cache/mediamtx" -type f -name mediamtx | head -1)"
[[ -x "$mediamtx" ]] || { echo "error: MediaMTX download failed" >&2; exit 1; }
cp "$mediamtx" "$bundle/mediamtx"
mediamtx_version="$(basename "$(dirname "$(dirname "$mediamtx")")")"
cat > "$bundle/LICENSES/mediamtx-NOTICE.txt" <<EOF
MediaMTX $mediamtx_version — https://github.com/bluenviron/mediamtx
Licensed under the MIT License.
EOF

"$venv/bin/python" - "$bundle/engine.json" "$version" "$arch" "$extras" \
    "$mediamtx_version" "$python_version" <<'PY'
import json, sys
path, version, arch, extras, mediamtx, python = sys.argv[1:]
manifest = {
    "schema": 1,
    "name": "vcam-engine",
    "version": version,
    "platform": "macos",
    "arch": arch,
    "extras": [e for e in extras.split(",") if e],
    "mediamtx": mediamtx,
    "python": python,
    "entrypoint": "vcam/vcam",
    "mediamtx_binary": "mediamtx",
}
with open(path, "w") as fh:
    json.dump(manifest, fh, indent=2)
    fh.write("\n")
PY

# The frozen CLI must report the source version, not "0+unknown".
reported="$("$bundle/vcam/vcam" --version)"
[[ "$reported" == *"$version"* ]] || {
    echo "error: frozen CLI reports '$reported', expected $version" >&2
    exit 1
}

tar -C "$out" -czf "$out/$name.tar.gz" "$name"
(cd "$out" && shasum -a 256 "$name.tar.gz" > "$name.tar.gz.sha256")

echo "==> $out/$name.tar.gz"
cat "$out/$name.tar.gz.sha256"
