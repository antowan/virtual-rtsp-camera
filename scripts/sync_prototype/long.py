"""A synchronized scene for hours: RTP timestamp wrap, reconnects and server failures.

Run with ``uv run --extra control --extra prototype python -m scripts.sync_prototype.long``.

It starts ``vcam run`` with ``--cameras`` synchronized copy cameras and keeps
one reader per camera connected for ``--hours``, each through a loopback proxy
that watches the RTP timestamps it forwards and counts their wraps. Every
``--join-every`` minutes a short-lived reader joins one camera for 20 seconds.
At each hour listed in ``--kill-server`` the MediaMTX process is killed, as a
shared server failure; the default comes after the first 13.3 hours, so the
first reader sessions cross the wrap before any reconnect. A reader that
loses its stream reconnects and counts it.

Every minute one JSON line goes to ``--out``: decoded frames, scene-frame
spread between the cameras, lateness against the scene clock, RTP wraps,
reconnects and the engine's health.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import multiprocessing as mp
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .scale import FRAMES, RATE, _free_port, _percentiles, clip_path, make_clip, read_marker

WRAP = 1 << 32


def _watching_proxy(target_port: int) -> Any:
    """A proxy that counts RTP timestamp wraps per SSRC, keeping no packet records."""
    from vcam import rtp

    from .proxy import Proxy

    class Watcher(Proxy):
        def __init__(self, port: int) -> None:
            self.last: dict[int, int] = {}
            self.wraps = 0
            self.reports = 0
            super().__init__(port, inspect=True)

        def bridge(self, client: Any, server: Any) -> None:
            self.last.clear()  # A new session has a new timestamp base.
            super().bridge(client, server)

        def record(self, data: bytes) -> None:
            header = rtp.parse(data)
            if header is not None:
                before = self.last.get(header.ssrc)
                # A forward step across 2^32 shows as a drop of more than half the range.
                if before is not None and before - header.timestamp > WRAP // 2:
                    self.wraps += 1
                self.last[header.ssrc] = header.timestamp
            elif len(data) >= 28 and data[1] == 200:
                self.reports += 1

    return Watcher(target_port)


def _reader(name: str, path: str, port: int, stop: Any, out: Any, once: float | None) -> None:
    """Decode ``path`` until stopped, reconnecting; send samples once a second."""
    import av

    proxy = _watching_proxy(port)
    session, reconnects, batch = 0, 0, []
    errors: list[str] = []
    last_sent = time.monotonic()
    started = time.monotonic()
    try:
        while not stop.is_set():
            try:
                with av.open(
                    f"rtsp://127.0.0.1:{proxy.port}/{path}",
                    options={"rtsp_transport": "tcp", "probesize": "32", "analyzeduration": "0"},
                    timeout=(5.0, 5.0),
                ) as source:
                    for frame in source.decode(video=0):
                        arrival = time.monotonic_ns()
                        if frame.pts is not None:
                            pts = float(frame.time or 0.0)
                            batch.append((session, read_marker(frame), pts, arrival))
                        now = time.monotonic()
                        if now - last_sent >= 1:
                            out.put((name, batch, proxy.wraps, proxy.reports, reconnects, errors))
                            batch, errors, last_sent = [], [], now
                        if stop.is_set() or (once is not None and now - started > once):
                            return
            except Exception as exc:
                errors.append(f"{time.strftime('%H:%M:%S')} {type(exc).__name__}: {exc}"[:200])
            if once is not None:
                return
            session += 1
            reconnects += 1
            time.sleep(1)
    finally:
        out.put((name, batch, proxy.wraps, proxy.reports, reconnects, errors))
        proxy.stop.set()
        proxy.thread.join(2)


def _health(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _scene_frame(sample: tuple[int, int, float, int], origin: tuple[float, int]) -> int:
    first_pts, first_frame = origin
    return first_frame + round((sample[2] - first_pts) * RATE)


def run(args: argparse.Namespace) -> None:
    from vcam.binaries import resolve_binary
    from vcam.config import save_stack
    from vcam.models import CameraSpec, CameraStack, ServerSpec

    width, height = (int(v) for v in args.size.split("x"))
    cache = Path(args.cache).expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    clip = clip_path(cache, width, height)
    if not clip.exists():
        make_clip(clip, width, height)
    work = Path(tempfile.mkdtemp(prefix="vcam-long-"))
    cameras = []
    for index in range(args.cameras):
        shutil.copyfile(clip, work / f"cam{index}.mp4")
        cameras.append(
            CameraSpec(name=f"cam{index}", source=work / f"cam{index}.mp4", sync_group="scene")
        )
    port = _free_port()
    server = ServerSpec(host="127.0.0.1", rtsp_port=port, api_port=_free_port(), rtp_port=26000)
    config, health = work / "cameras.yaml", work / "health.json"
    save_stack(CameraStack(server=server, cameras=cameras), config)
    command = [sys.executable, "-m", "vcam", "run", "--config", str(config)]
    command += ["--mediamtx-binary", str(resolve_binary(allow_download=args.download))]
    command += ["--health-file", str(health), "--max-restarts", "1000"]
    log = (work / "run.log").open("w")
    engine = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
    report = args.out.open("a")
    context = mp.get_context("spawn")
    stop, out = context.Event(), context.Queue()
    readers: dict[str, Any] = {}
    origins: dict[tuple[str, int], tuple[float, int]] = {}
    totals: dict[str, dict[str, Any]] = {}
    kills = sorted(args.kill_server)
    start = time.monotonic()
    try:
        deadline = start + 120
        while not _health(health).get("sync_groups", [{}])[0].get("epoch_ns"):
            if engine.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError((work / "run.log").read_text()[-2000:])
            time.sleep(0.1)
        for camera in cameras:
            readers[camera.name] = context.Process(
                target=_reader, args=(camera.name, camera.name, port, stop, out, None)
            )
            readers[camera.name].start()
        minute, joins = 0, 0
        while time.monotonic() - start < args.hours * 3600:
            minute += 1
            window: dict[str, list[tuple[int, int, float, int]]] = {}
            end = start + minute * 60
            while time.monotonic() < end:
                try:
                    name, batch, wraps, reports, reconnects, errors = out.get(timeout=1)
                except queue.Empty:
                    continue
                window.setdefault(name, []).extend(batch)
                entry = totals.setdefault(name, {"frames": 0, "errors": []})
                entry.update(wraps=wraps, reports=reports, reconnects=reconnects)
                entry["frames"] += len(batch)
                entry["errors"] = (entry["errors"] + errors)[-20:]
            snapshot = _health(health)
            group = (snapshot.get("sync_groups") or [{}])[0]
            epoch, lead = group.get("epoch_ns"), group.get("lead_frames", 0)
            frames: dict[str, dict[int, int]] = {}
            for name, samples in window.items():
                for sample in samples:
                    key = (name, sample[0])
                    if key not in origins and epoch:
                        # The loop this session started in, from the scene clock.
                        due = (sample[3] - epoch) / 1e9 * RATE - lead
                        frame = sample[1] + round((due - sample[1]) / FRAMES) * FRAMES
                        origins[key] = (sample[2], frame)
                    if key in origins:
                        frame = _scene_frame(sample, origins[key])
                        if frame % FRAMES == sample[1]:
                            frames.setdefault(name, {}).setdefault(frame, sample[3])
            members = [c.name for c in cameras]
            common = set.intersection(*(set(frames.get(m, {})) for m in members))
            spread = [
                (max(frames[m][f] for m in members) - min(frames[m][f] for m in members)) / 1e6
                for f in common
            ]
            lateness = [
                (frames[m][f] - epoch) / 1e6 - (f + lead) * 1000 / RATE
                for m in members
                for f in common
                if epoch
            ]
            line = {
                "minute": minute,
                "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "epoch_ns": epoch,
                "frames": {name: len(samples) for name, samples in window.items()},
                "spread_ms": _percentiles(spread),
                "lateness_ms": _percentiles(lateness),
                "readers": totals,
                "engine": {
                    "cameras": [
                        {k: c.get(k) for k in ("name", "state", "generation", "gop_skips")}
                        for c in snapshot.get("cameras", [])
                    ],
                    "servers": [
                        {k: s.get(k) for k in ("name", "running", "pid", "restarts")}
                        for s in snapshot.get("servers", [])
                    ],
                },
            }
            if args.join_every and minute % args.join_every == 0:
                joins += 1
                name = f"join{joins}"
                context.Process(
                    target=_reader,
                    args=(name, cameras[joins % len(cameras)].name, port, stop, out, 20.0),
                    daemon=True,
                ).start()
                line["joined"] = name
            if kills and (time.monotonic() - start) / 3600 >= kills[0]:
                kills.pop(0)
                pids = [s["pid"] for s in _health(health).get("servers", []) if s.get("pid")]
                for pid in pids:
                    name = subprocess.run(
                        ["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True
                    ).stdout
                    if "mediamtx" in name:
                        with contextlib.suppress(ProcessLookupError):
                            os.kill(int(pid), signal.SIGKILL)
                line["killed_mediamtx"] = pids
            report.write(json.dumps(line) + "\n")
            report.flush()
            if engine.poll() is not None:
                raise RuntimeError("the engine exited: " + (work / "run.log").read_text()[-2000:])
    finally:
        stop.set()
        for process in readers.values():
            process.join(10)
            if process.is_alive():
                process.kill()
        engine.terminate()
        try:
            engine.wait(20)
        except subprocess.TimeoutExpired:
            engine.kill()
        log.close()
        shutil.copyfile(work / "run.log", args.out.with_suffix(".engine.log"))
        report.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--size", default="1280x720")
    parser.add_argument("--cameras", type=int, default=3)
    parser.add_argument("--hours", type=float, default=14.0)
    parser.add_argument("--join-every", type=int, default=10, help="minutes; 0 for none")
    # Late, so the first reader sessions run long enough to cross the wrap.
    parser.add_argument("--kill-server", type=float, nargs="*", default=[13.5, 13.9])
    parser.add_argument("--cache", default=os.path.join(tempfile.gettempdir(), "vcam-scale"))
    parser.add_argument("--download", action="store_true", help="allow a MediaMTX download")
    parser.add_argument("--out", type=Path, required=True)
    run(parser.parse_args())


if __name__ == "__main__":
    main()
