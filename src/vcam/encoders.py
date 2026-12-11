"""Which video encoders the engine's ffmpeg can really use (capability ``encoders``).

Being listed by ``ffmpeg -encoders`` is not enough: an NVENC build without a
GPU lists ``h264_nvenc`` and fails to open it. So each candidate the build
lists is tested with a short encode of a test pattern, with the options the
engine would use. Detection runs on first need (``GET /encoders``, a stream
with ``encoder: auto``) and again on ``POST /diagnostics/doctor``; its result
is kept while the engine runs.

``encoder: auto`` picks the usable hardware encoder for the stream's codec, or
the software one when there is none. A stream rendered on a clock always gets
the software encoder: renders must loop frame-locked, and no hardware encoder
has been checked for that.
"""

from __future__ import annotations

import re
import subprocess
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from .models import ENCODER_BY_CODEC, VideoCodec, VideoSettings

AUTO = "auto"
SOFTWARE_ENCODERS = frozenset(ENCODER_BY_CODEC.values())
#: Seconds a test encode may take before its encoder counts as unusable.
TEST_TIMEOUT = 10.0
#: The test encode: 30 frames of a moving pattern, small enough to take ~0.2 s.
TEST_SOURCE = "testsrc2=size=640x360:rate=30"
TEST_FRAMES = 30
TEST_BITRATE = "800k"
TEST_GOP = 60
#: VideoToolbox lands at about 70 % of ``-b:v`` when ``-maxrate`` equals it.
#: A cap and buffer of 1.5x keep the average on target and the peaks close to
#: libx264's (measured on macOS 26 with ffmpeg 9.1, 800k to 4M).
VIDEOTOOLBOX_RATE_HEADROOM = 1.5


@dataclass(frozen=True)
class Candidate:
    """An encoder detection tests, and the platforms it is tried on."""

    name: str
    codec: VideoCodec
    hardware: bool
    platforms: tuple[str, ...] | None = None  # None: every platform

    def applies_to(self, platform: str) -> bool:
        return self.platforms is None or any(platform.startswith(p) for p in self.platforms)


#: Hardware first: ``auto`` takes the first usable one for the codec.
CANDIDATES: tuple[Candidate, ...] = (
    Candidate("h264_videotoolbox", VideoCodec.H264, True, ("darwin",)),
    Candidate("hevc_videotoolbox", VideoCodec.H265, True, ("darwin",)),
    Candidate("h264_nvenc", VideoCodec.H264, True, ("linux",)),
    Candidate("hevc_nvenc", VideoCodec.H265, True, ("linux",)),
    Candidate("libx264", VideoCodec.H264, False),
    Candidate("libx265", VideoCodec.H265, False),
)


@dataclass(frozen=True)
class EncoderResult:
    name: str
    codec: VideoCodec
    hardware: bool
    usable: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "codec": self.codec.value,
            "hardware": self.hardware,
            "usable": self.usable,
        }


@dataclass(frozen=True)
class Detection:
    """The tested encoders of one ffmpeg, in candidate order."""

    results: tuple[EncoderResult, ...]

    def usable(self, name: str) -> bool | None:
        """Whether ``name`` passed its test; None when detection did not test it."""
        for result in self.results:
            if result.name == name:
                return result.usable
        return None

    def auto(self, codec: VideoCodec) -> str:
        """The encoder ``auto`` resolves to for ``codec`` off a clock."""
        for result in self.results:
            if result.codec is codec and result.hardware and result.usable:
                return result.name
        return ENCODER_BY_CODEC[codec]

    def to_dict(self) -> dict[str, Any]:
        return {
            "encoders": [result.to_dict() for result in self.results],
            "auto": {codec.value: self.auto(codec) for codec in VideoCodec},
        }


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------


def scale_bitrate(bitrate: str, factor: float) -> str:
    """``bitrate`` times ``factor``, keeping its k/M suffix."""
    suffix = ""
    value = bitrate
    if bitrate and bitrate[-1] in "kKmM":
        suffix = bitrate[-1]
        value = bitrate[:-1]
    try:
        scaled = float(value) * factor
    except ValueError:
        return bitrate
    return f"{_format_number(scaled)}{suffix}"


def _format_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.3f}".rstrip("0").rstrip(".")


def encoder_args(encoder: str, *, preset: str, bitrate: str | None, gop: int | None) -> list[str]:
    """``-c:v`` and the rate and keyframe options for ``encoder``.

    The pixel format is left to the caller. ``preset`` only applies to the
    software encoders.
    """
    cmd = ["-c:v", encoder]
    videotoolbox = encoder.endswith("_videotoolbox")
    if encoder in SOFTWARE_ENCODERS:
        cmd += ["-preset", preset, "-tune", "zerolatency"]
    elif videotoolbox:
        # Encode as frames arrive, and without B-frames, as zerolatency does for x264.
        cmd += ["-realtime", "1", "-bf", "0"]
    if bitrate:
        if videotoolbox:
            cap = scale_bitrate(bitrate, VIDEOTOOLBOX_RATE_HEADROOM)
            cmd += ["-b:v", bitrate, "-maxrate", cap, "-bufsize", cap]
        else:
            cmd += ["-b:v", bitrate, "-maxrate", bitrate, "-bufsize", scale_bitrate(bitrate, 2)]
    if gop:
        cmd += ["-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0"]
    return cmd


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

Runner = Callable[..., Any]

_ENCODER_LINE = re.compile(r"^\s*V[.A-Z]{5}\s+(\S+)")


def listed_encoders(ffmpeg: str, run: Runner = subprocess.run) -> set[str]:
    """The video encoders ``ffmpeg -encoders`` lists; empty when it cannot run."""
    try:
        result = run(
            [ffmpeg, "-hide_banner", "-nostdin", "-encoders"],
            capture_output=True,
            text=True,
            timeout=TEST_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if result.returncode != 0:
        return set()
    return {
        match.group(1)
        for line in result.stdout.splitlines()
        if (match := _ENCODER_LINE.match(line))
    }


def trial_command(ffmpeg: str, encoder: str) -> list[str]:
    """The test encode for ``encoder``: a pattern, the engine's options, no output."""
    return [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        TEST_SOURCE,
        "-frames:v",
        str(TEST_FRAMES),
        *encoder_args(encoder, preset="veryfast", bitrate=TEST_BITRATE, gop=TEST_GOP),
        "-pix_fmt",
        "yuv420p",
        "-f",
        "null",
        "-",
    ]


def _passes(ffmpeg: str, encoder: str, run: Runner) -> bool:
    try:
        result = run(
            trial_command(ffmpeg, encoder),
            capture_output=True,
            timeout=TEST_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def detect(ffmpeg: str, *, platform: str = sys.platform, run: Runner = subprocess.run) -> Detection:
    """Test every candidate of ``platform`` that ``ffmpeg`` lists; the tests run in parallel."""
    candidates = [c for c in CANDIDATES if c.applies_to(platform)]
    listed = listed_encoders(ffmpeg, run)
    tested = [c for c in candidates if c.name in listed]
    with ThreadPoolExecutor(max_workers=max(1, len(tested))) as pool:
        passed = dict(
            zip(tested, pool.map(lambda c: _passes(ffmpeg, c.name, run), tested), strict=True)
        )
    return Detection(
        tuple(EncoderResult(c.name, c.codec, c.hardware, passed.get(c, False)) for c in candidates)
    )


class Detector:
    """Runs detection once for one ffmpeg and keeps the result."""

    def __init__(
        self, ffmpeg: str = "ffmpeg", *, platform: str = sys.platform, run: Runner = subprocess.run
    ) -> None:
        self.ffmpeg, self.platform, self.run = ffmpeg, platform, run
        self._lock = threading.Lock()
        self._detection: Detection | None = None

    def known(self) -> Detection | None:
        """The last result, without running detection."""
        return self._detection

    def detection(self) -> Detection:
        """The kept result, detecting on first use."""
        with self._lock:
            if self._detection is None:
                self._detection = detect(self.ffmpeg, platform=self.platform, run=self.run)
            return self._detection

    def refresh(self) -> Detection:
        """Run detection again, as ``POST /diagnostics/doctor`` does."""
        with self._lock:
            self._detection = detect(self.ffmpeg, platform=self.platform, run=self.run)
            return self._detection


_detector = Detector()
_detector_lock = threading.Lock()


def configure(ffmpeg: str) -> Detector:
    """Use ``ffmpeg`` for detection; the kept result stays when the path is the same."""
    global _detector
    with _detector_lock:
        if _detector.ffmpeg != ffmpeg:
            _detector = Detector(ffmpeg)
        return _detector


def use(detector: Detector) -> None:
    """Replace the process's detector (tests)."""
    global _detector
    with _detector_lock:
        _detector = detector


def current() -> Detector:
    return _detector


def resolve(video: VideoSettings, *, on_clock: bool = False) -> str:
    """The ffmpeg encoder a stream with ``video`` runs; ``auto`` is resolved here."""
    if video.encoder != AUTO:
        return video.ffmpeg_encoder
    if on_clock:
        return ENCODER_BY_CODEC[video.codec]
    return current().detection().auto(video.codec)


def resolve_known(video: VideoSettings, *, on_clock: bool = False) -> str | None:
    """As :func:`resolve`, from the kept detection only: never runs or waits for one.

    For readers on the monitor thread, which a doctor's detection must not stall.
    None when ``auto`` cannot be resolved because nothing was detected yet.
    """
    if video.encoder != AUTO or on_clock:
        return resolve(video, on_clock=on_clock)
    known = current().known()
    return known.auto(video.codec) if known is not None else None


def unusable(video: VideoSettings) -> bool:
    """Whether a named encoder failed its test; False when detection has not tested it."""
    if video.encoder is None or video.encoder == AUTO:
        return False
    detection = current().known()
    return detection is not None and detection.usable(video.encoder) is False
