"""Render transcoded streams and effects on a clock once, into a cache.

A clock publishes copy streams: one admitted H.264 clip per member, scheduled
packet by packet against the clock epoch. A stream on a clock that transcodes,
or whose sensor has effects, is rendered once with ffmpeg into an H.264 MP4
that keeps the sensor's frame rate and frame count, then admitted and played
like a pre-encoded rendition. The picture is computed once, so it costs no CPU
while playing and stays frame-locked to the clock, and readers that join late
or a member that rejoins starts at a keyframe as on any other clock.

Renders are cached by source file identity and the full ffmpeg recipe, so a
restart or an unrelated change does not render again.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import tempfile
import time
from fractions import Fraction
from pathlib import Path

from . import encoders
from .binaries import cache_dir
from .ffmpeg import _effective_bitrate, simulation_filters
from .models import (
    CameraSpec,
    SimulationMode,
    SimulationSpec,
    StreamMode,
    VideoSettings,
)
from .synchronized import SourceRejected, media_backend

logger = logging.getLogger("vcam")

#: Keyframe spacing of a render when the stream sets no `gop`, in seconds.
DEFAULT_GOP_SECONDS = 2
#: Longest keyframe spacing clock admission accepts, in seconds.
MAX_GOP_SECONDS = 10
#: Renders unused for this long are removed when another render finishes.
RENDER_TTL_SECONDS = 30 * 24 * 3600
#: Upper bound for one render; admission caps a clock source at 108,000 frames.
RENDER_TIMEOUT_SECONDS = 1800.0


def needs_render(camera: CameraSpec) -> bool:
    """Whether a stream on a clock is rendered instead of published as is."""
    return (
        camera.mode is StreamMode.TRANSCODE
        or camera.video != VideoSettings()
        or camera.simulation != SimulationSpec()
    )


def render_dir() -> Path:
    return cache_dir() / "renders"


def source_rate(path: Path) -> Fraction:
    """The source's native frame rate, which every render keeps."""
    av = media_backend()
    try:
        with av.open(str(path)) as source:
            if len(source.streams.video) != 1:
                raise SourceRejected("video_track_count", "exactly one video stream is required")
            rate = Fraction(source.streams.video[0].average_rate or 0)
    except (OSError, ValueError, av.error.FFmpegError) as exc:
        raise SourceRejected(
            "unreadable_source", "cannot read the video", f"Cannot render {path}: {exc}"
        ) from exc
    if not 1 <= rate <= 120:
        raise SourceRejected(
            "fps_out_of_range", "a constant native frame rate from 1 to 120 is required"
        )
    return rate


def render_recipe(camera: CameraSpec, rate: Fraction) -> list[str]:
    """ffmpeg options from the decoded source to the encoded render.

    Every decoded frame becomes one output frame with timestamps renumbered
    from zero, so the render has the source's frame count and starts with an
    IDR. ``encoder: auto`` takes the software encoder, or a hardware one when
    this ffmpeg has no usable software encoder (:class:`SourceRejected`
    ``render_failed`` when it has none at all), with the rate control a live
    stream gives it. The time base is set to exactly one frame and frames are numbered in
    integers: ``setpts=N/FRAME_RATE/TB`` is computed in floating point and
    some ffmpeg releases (7.1) truncate it a tick early, which admission
    rejects; ``scripts/smoke-render-container.sh`` checks the packaged
    image's ffmpeg in CI. Closed GOPs without B-frames keep every keyframe a
    clean join point.
    """
    video = camera.video
    filters = []
    size = video.scale_size()
    if size is not None:
        filters.append(f"scale={size[0]}:{size[1]}")
    filters += simulation_filters(camera.model_copy(update={"video": VideoSettings()}))
    filters += [f"settb={rate.denominator}/{rate.numerator}", "setpts=N"]
    gop = video.gop or (
        int(MAX_GOP_SECONDS * rate)
        if camera.simulation.mode is SimulationMode.DEGRADED
        else max(1, round(DEFAULT_GOP_SECONDS * rate))
    )
    try:
        encoder = encoders.resolve(video, on_clock=True)
    except encoders.NoUsableEncoder as exc:
        detail = f"Cannot render {camera.name}: {exc}"
        raise SourceRejected("render_failed", str(exc), detail) from exc
    # Frames already arrive one per tick, so constant-rate output neither drops
    # nor repeats any; it makes the muxer record the exact rate, which some
    # ffmpeg releases (7.1) otherwise derive without the last frame.
    output_rate = f"{rate.numerator}/{rate.denominator}"
    recipe = ["-map", "0:v:0", "-vf", ",".join(filters), "-fps_mode", "cfr", "-r", output_rate]
    recipe += encoders.encoder_args(
        encoder, preset=video.preset, bitrate=_effective_bitrate(camera), gop=gop
    )
    if "-bf" not in recipe:
        recipe += ["-bf", "0"]
    return [*recipe, "-flags", "+cgop", "-pix_fmt", "yuv420p", "-an", "-sn", "-dn"]


def render_key(path: Path, recipe: list[str]) -> str:
    info = path.stat()
    identity = {
        "source": str(path.resolve()),
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "inode": info.st_ino,
        "recipe": recipe,
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:32]


def render(camera: CameraSpec, ffmpeg: str = "ffmpeg") -> Path:
    """Return the cached render of ``camera``'s stream, rendering it if needed.

    Raises :class:`SourceRejected` (``render_failed``) when ffmpeg fails; the
    clock then rejects the stream as it would an inadmissible source.
    """
    source = Path(camera.source)
    if not source.is_file():
        raise SourceRejected("unreadable_source", "cannot read the source")
    recipe = render_recipe(camera, source_rate(source))
    directory = render_dir()
    target = directory / f"{render_key(source, recipe)}.mp4"
    if target.is_file():
        os.utime(target)  # Keeps it from being pruned while in use.
        return target
    directory.mkdir(parents=True, exist_ok=True)
    handle, partial = tempfile.mkstemp(prefix=".render-", suffix=".mp4", dir=directory)
    os.close(handle)
    command = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
    command += ["-i", str(source), *recipe, "-movflags", "+faststart", "-f", "mp4", partial]
    started = time.monotonic()
    logger.info("%s: rendering its stream for the clock", camera.name)
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=RENDER_TIMEOUT_SECONDS, check=False
        )
        if result.returncode != 0:
            detail = (result.stderr.strip().splitlines() or ["ffmpeg failed"])[-1]
            raise SourceRejected(
                "render_failed",
                "cannot render the stream with its video settings and effects",
                f"Cannot render {camera.name}: {detail}",
            )
        os.replace(partial, target)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SourceRejected(
            "render_failed",
            "cannot render the stream with its video settings and effects",
            f"Cannot render {camera.name}: {exc}",
        ) from exc
    finally:
        Path(partial).unlink(missing_ok=True)
    logger.info("%s: rendered in %.1f s", camera.name, time.monotonic() - started)
    prune(directory, keep=target)
    return target


def prune(directory: Path, keep: Path, ttl: float = RENDER_TTL_SECONDS) -> None:
    """Remove renders and leftovers no clock used for ``ttl`` seconds."""
    cutoff = time.time() - ttl
    for entry in directory.glob("*.mp4"):
        try:
            if entry != keep and entry.stat().st_mtime < cutoff:
                entry.unlink()
        except OSError:
            continue  # Another engine is using or removing it.
    for entry in directory.glob(".render-*"):
        try:
            if entry.stat().st_mtime < time.time() - RENDER_TIMEOUT_SECONDS:
                entry.unlink()
        except OSError:
            continue


def clock_input(camera: CameraSpec, ffmpeg: str = "ffmpeg") -> Path:
    """The clip a clock plays for ``camera``: its source, or its render."""
    return render(camera, ffmpeg) if needs_render(camera) else Path(camera.source)


__all__ = [
    "clock_input",
    "needs_render",
    "prune",
    "render",
    "render_dir",
    "render_recipe",
    "source_rate",
]
