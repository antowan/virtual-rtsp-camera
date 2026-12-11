"""Decoded alignment of one synchronized scene at a given size, camera count and load.

Run with ``uv run --extra control --extra prototype python -m scripts.sync_prototype.scale``.

It starts ``vcam run`` with ``--cameras`` synchronized copy cameras of one
scene, each playing a ``--size`` clip that carries its frame number as a pixel
marker. One reader process per camera decodes its stream over RTSP/TCP and
timestamps each frame as it leaves the decoder. A second reader of the first
camera measures the readers' own spread: the measurement floor. ``--load``
keeps that many CPU cores busy for the whole run.

Spread is, for each scene frame every camera delivered, the time between the
first and the last camera's decoded frame. Lateness is a frame's decode time
after its deadline on the scene clock. The JSON report goes to ``--out``.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

RATE = 30
FRAMES = 120
GOP = 30
GRID = (192, 96)
"""The marker grid; it is scaled to the clip's size."""
BITS = 8
BLOCK = 16
BITRATES = {360: 1_000_000, 720: 2_500_000, 1080: 5_000_000, 2160: 15_000_000}


def _image(index: int, width: int, height: int) -> Any:
    import numpy as np

    rng = np.random.default_rng(index)
    # Texture that changes every frame, in 8x8 blocks, so the encoder spends a
    # camera-like bitrate; the marker blocks are large enough to survive it.
    texture = rng.integers(40, 216, (height // 8 + 1, width // 8 + 1, 3), dtype=np.uint8)
    image = np.repeat(np.repeat(texture, 8, axis=0), 8, axis=1)[:height, :width].copy()
    sx, sy = width / GRID[0], height / GRID[1]
    for bit in range(BITS):
        level = 232 if index & (1 << bit) else 16
        left, right = round((8 + bit * BLOCK) * sx), round((8 + (bit + 1) * BLOCK) * sx)
        image[round(16 * sy) : round(40 * sy), left:right] = level
        image[round(52 * sy) : round(76 * sy), left:right] = 248 - level
    return image


def read_marker(frame: Any) -> int:
    """The scene frame a decoded picture shows (its index modulo 256)."""
    image = frame.reformat(width=GRID[0], height=GRID[1], format="rgb24").to_ndarray()
    value = 0
    for bit in range(BITS):
        columns = slice(8 + bit * BLOCK + 4, 8 + (bit + 1) * BLOCK - 4)
        normal = float(image[20:36, columns].mean())
        inverse = float(image[56:72, columns].mean())
        if abs(normal - inverse) < 80:
            raise ValueError("undecodable marker")
        value |= int(normal > inverse) << bit
    return value


def bitrate(height: int) -> int:
    return BITRATES.get(height, 5_000_000)


def clip_path(cache: Path, width: int, height: int) -> Path:
    """The cached clip of this size; its name holds every encoding parameter."""
    name = f"marker-{width}x{height}-{RATE}fps-{FRAMES}f-gop{GOP}-{bitrate(height)}bps.mp4"
    return cache / name


def make_clip(path: Path, width: int, height: int) -> None:
    """Encode the marker clip to ``path``, in place only once its markers read back."""
    import av

    rate = bitrate(height)
    partial = path.with_name(f".{path.name}.{os.getpid()}.mp4")
    with av.open(str(partial), "w") as output:
        stream = output.add_stream("libx264", rate=RATE)
        stream.width, stream.height, stream.pix_fmt = width, height, "yuv420p"
        stream.options = {
            "preset": "veryfast",
            "x264-params": (
                f"keyint={GOP}:min-keyint={GOP}:scenecut=0:open-gop=0:bframes=0:"
                f"bitrate={rate // 1000}:vbv-maxrate={rate // 1000}:vbv-bufsize={rate // 1000}"
            ),
        }
        for index in range(FRAMES):
            frame = av.VideoFrame.from_ndarray(_image(index, width, height), format="rgb24")
            frame.pts, frame.time_base = index, Fraction(1, RATE)
            for packet in stream.encode(frame):
                output.mux(packet)
        for packet in stream.encode():
            output.mux(packet)
    with av.open(str(partial)) as source:
        markers = [read_marker(frame) for frame in source.decode(video=0)]
    if markers != list(range(FRAMES)):
        partial.unlink()
        raise ValueError(f"{path}: the markers do not read back")
    os.replace(partial, path)


def _reader(url: str, stop: Any, out: Any, name: str) -> None:
    import av

    samples: list[tuple[int, float, int]] = []
    error, unreadable = None, 0
    try:
        with av.open(
            url,
            options={"rtsp_transport": "tcp", "probesize": "32", "analyzeduration": "0"},
            timeout=(5.0, 5.0),
        ) as source:
            for frame in source.decode(video=0):
                arrival = time.monotonic_ns()
                if stop.is_set():
                    break
                if frame.pts is None:
                    continue
                try:
                    samples.append((read_marker(frame), float(frame.time or 0.0), arrival))
                except ValueError:
                    unreadable += 1  # A concealed picture: count it and go on.
    except Exception as exc:  # reported, not raised: the run goes on
        if not stop.is_set():
            error = f"{type(exc).__name__}: {exc}"
    out.put((name, samples, error, unreadable))


def _spin(stop: Any) -> None:
    while not stop.is_set():
        for _ in range(100_000):
            pass


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def scene_frames(
    samples: list[tuple[int, float, int]], epoch: int, lead: int
) -> tuple[dict[int, int], int]:
    """Scene frame -> decode time, the loop chosen from the scene clock.

    Also the number of samples whose marker disagrees with their timestamp,
    which are left out.
    """
    first_marker, first_pts, first_arrival = samples[0]
    origin = (
        first_marker
        + round(((first_arrival - epoch) / 1e9 * RATE - lead - first_marker) / FRAMES) * FRAMES
    )
    frames: dict[int, int] = {}
    mismatched = 0
    for marker, pts, arrival in samples:
        frame = origin + round((pts - first_pts) * RATE)
        if frame % FRAMES != marker:
            mismatched += 1
            continue
        frames.setdefault(frame, arrival)
    return frames, mismatched


def _percentiles(values: list[float]) -> dict[str, float | int]:
    if not values:
        return {"count": 0}
    ordered = sorted(values)

    def at(q: float) -> float:
        return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 3)

    return {"count": len(ordered), "p50": at(0.5), "p95": at(0.95), "p99": at(0.99), "max": at(1)}


def run(args: argparse.Namespace) -> dict[str, Any]:
    from vcam.binaries import resolve_binary
    from vcam.config import save_stack
    from vcam.models import CameraSpec, CameraStack, ServerSpec

    width, height = (int(v) for v in args.size.split("x"))
    cache = Path(args.cache).expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    clip = clip_path(cache, width, height)
    if not clip.exists():
        make_clip(clip, width, height)
    work = Path(tempfile.mkdtemp(prefix="vcam-scale-"))
    cameras = []
    for index in range(args.cameras):
        source = work / f"cam{index}.mp4"
        shutil.copyfile(clip, source)
        cameras.append(CameraSpec(name=f"cam{index}", source=source, sync_group="scene"))
    port = args.port or _free_port()
    server = ServerSpec(host="127.0.0.1", rtsp_port=port, api_port=_free_port(), rtp_port=24000)
    config, health = work / "cameras.yaml", work / "health.json"
    save_stack(CameraStack(server=server, cameras=cameras), config)
    binary = resolve_binary(allow_download=args.download)

    context = mp.get_context("spawn")
    stop, out = context.Event(), context.Queue()
    spinners = [context.Process(target=_spin, args=(stop,), daemon=True) for _ in range(args.load)]
    for spinner in spinners:
        spinner.start()
    log = (work / "run.log").open("w")
    command = [sys.executable, "-m", "vcam", "run", "--config", str(config)]
    command += ["--mediamtx-binary", str(binary), "--health-file", str(health)]
    engine = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
    readers: list[Any] = []
    loads: list[float] = []
    try:
        deadline = time.monotonic() + 120
        while not health.exists():
            if engine.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError((work / "run.log").read_text()[-2000:])
            time.sleep(0.05)
        while not json.loads(health.read_text()).get("sync_groups", [{}])[0].get("epoch_ns"):
            if engine.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError((work / "run.log").read_text()[-2000:])
            time.sleep(0.05)
        twins = [f"{c.name}-again" for c in (cameras if args.twins else cameras[:1])]
        names = [*(c.name for c in cameras), *twins]
        for name in names:
            path = name.removesuffix("-again")
            url = f"rtsp://127.0.0.1:{port}/{path}"
            readers.append(context.Process(target=_reader, args=(url, stop, out, name)))
        for reader in readers:
            reader.start()
        end = time.monotonic() + args.seconds
        while time.monotonic() < end:
            if engine.poll() is not None:
                raise RuntimeError((work / "run.log").read_text()[-2000:])
            loads.append(os.getloadavg()[0])
            time.sleep(1)
        snapshot = json.loads(health.read_text())
    finally:
        stop.set()
        results = {}
        for _ in readers:
            try:
                name, samples, error, unreadable = out.get(timeout=30)
                results[name] = (samples, error, unreadable)
            except Exception:
                break
        for process in [*readers, *spinners]:
            process.join(5)
            if process.is_alive():
                process.kill()
        engine.terminate()
        try:
            engine.wait(15)
        except subprocess.TimeoutExpired:
            engine.kill()
        log.close()
        shutil.rmtree(work, ignore_errors=True)

    group = snapshot["sync_groups"][0]
    epoch, lead = group["epoch_ns"], group["lead_frames"]
    errors = {name: error for name, (_, error, _) in results.items() if error}
    analysed = {
        name: scene_frames(samples, epoch, lead)
        for name, (samples, _, _) in results.items()
        if samples
    }
    frames = {name: found for name, (found, _) in analysed.items()}
    skipped = {
        name: {"unreadable": results[name][2], "mismatched": analysed.get(name, ({}, 0))[1]}
        for name in results
        if results[name][2] or analysed.get(name, ({}, 0))[1]
    }
    members = [c.name for c in cameras]
    common = sorted(set.intersection(*(set(frames.get(m, {})) for m in members)))
    # Skip the first second: readers join one after the other.
    common = [f for f in common if f >= min(common, default=0) + RATE]
    spread = [
        (max(frames[m][f] for m in members) - min(frames[m][f] for m in members)) / 1e6
        for f in common
    ]
    outliers = [
        {
            "frame": f,
            "scene_frame": f % FRAMES,
            "spread_ms": round(s, 3),
            "last": (last := max(members, key=lambda m: frames[m][f])),
            # Its twin reader late too: the delay is upstream of the readers.
            "twin_ms": (
                round((frames[f"{last}-again"][f] - min(frames[m][f] for m in members)) / 1e6, 3)
                if f in frames.get(f"{last}-again", {})
                else None
            ),
        }
        for f, s in zip(common, spread, strict=True)
        if s > 1000 / RATE / 2
    ]
    floor = [
        abs(frames["cam0"][f] - frames["cam0-again"][f]) / 1e6
        for f in common
        if f in frames.get("cam0-again", {})
    ]
    lateness = [
        (frames[m][f] - epoch) / 1e6 - (f + lead) * 1000 / RATE for m in members for f in common
    ]
    return {
        "host": f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs",
        "python": platform.python_version(),
        "size": args.size,
        "cameras": args.cameras,
        "load": args.load,
        "seconds": args.seconds,
        "bitrate": bitrate(height),
        "clip_bytes": clip.stat().st_size,
        "load_average": round(max(loads, default=0.0), 2),
        "frames_compared": len(common),
        "spread_ms": _percentiles(spread),
        "floor_ms": _percentiles(floor),
        "lateness_ms": _percentiles(lateness),
        "outliers": outliers,
        "members": [
            {k: m.get(k) for k in ("name", "state", "generation", "gop_skips")}
            for m in snapshot.get("cameras", [])
            if m.get("sync_group") == "scene"
        ],
        "errors": errors,
        "skipped_samples": skipped,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--size", default="1280x720")
    parser.add_argument("--cameras", type=int, default=4)
    parser.add_argument("--seconds", type=int, default=30)
    parser.add_argument("--load", type=int, default=0, help="CPU cores to keep busy")
    parser.add_argument("--port", type=int, default=0, help="RTSP port; a free one if 0")
    parser.add_argument("--twins", action="store_true", help="a second reader of every camera")
    parser.add_argument("--cache", default=os.path.join(tempfile.gettempdir(), "vcam-scale"))
    parser.add_argument("--download", action="store_true", help="allow a MediaMTX download")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    report = run(args)
    text = json.dumps(report, indent=2)
    if args.out:
        args.out.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
