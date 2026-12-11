"""File and live input handling shared by models, FFmpeg and ffprobe."""

import re
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

LIVE_READ_TIMEOUT = 5.0


#: File suffixes of network captures, which play as capture cameras.
CAPTURE_SUFFIXES = frozenset({".pcap", ".pcapng"})
#: File suffixes of the video files the engine lists and saves as inputs.
VIDEO_SUFFIXES = frozenset(
    {".mp4", ".m4v", ".mov", ".mkv", ".ts", ".mts", ".avi", ".webm", ".h264", ".264"}
)


def is_live_source(source: Path | str) -> bool:
    return isinstance(source, str) and source.startswith(("rtsp://", "udp://"))


#: Scheme of a reference to a saved input (docs/input-catalog.md).
INPUT_SCHEME = "input://"
_INPUT_REF = re.compile(
    r"input://([A-Za-z0-9][A-Za-z0-9_.-]*)(?:/([A-Za-z0-9][A-Za-z0-9_.-]*))?", re.ASCII
)


def is_input_ref(source: object) -> bool:
    """A reference to a saved input: ``input://<id>`` or ``input://<id>/<rendition>``."""
    return isinstance(source, str) and source.startswith(INPUT_SCHEME)


def parse_input_ref(source: str) -> tuple[str, str | None]:
    """The input ID and the rendition name, if any, of an ``input://`` reference."""
    match = _INPUT_REF.fullmatch(source)
    if match is None:
        raise ValueError("an input reference is input://<id> or input://<id>/<rendition>")
    return match.group(1), match.group(2)


def with_credentials(url: str, username: str, password: str) -> str:
    """``url`` with the user info FFmpeg reads, percent-encoded."""
    parsed = urlsplit(url)
    userinfo = f"{quote(username, safe='')}:{quote(password, safe='')}"
    return urlunsplit(parsed._replace(netloc=f"{userinfo}@{parsed.netloc.rsplit('@', 1)[-1]}"))


#: Scheme of a camera attached to the engine's host (docs/device-cameras.md).
DEVICE_SCHEME = "device://"
#: A device ID: a unique ID (macOS), a ``/dev/v4l/by-id`` name (Linux) or a slug.
DEVICE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", re.ASCII)


def is_device_source(source: object) -> bool:
    """A camera of the engine's host: ``device://<id>``."""
    return isinstance(source, str) and source.startswith(DEVICE_SCHEME)


def device_id(source: str) -> str:
    """The ID of a ``device://<id>`` source."""
    value = source.removeprefix(DEVICE_SCHEME)
    if not is_device_source(source) or not DEVICE_ID_RE.fullmatch(value):
        raise ValueError(
            "a device source is device://<id>, with the id GET /devices gives, "
            "a slug of the device's name, or default"
        )
    return value


def is_capture_source(source: Path | str) -> bool:
    """A network capture (.pcap, .pcapng), replayed packet for packet."""
    return isinstance(source, Path) and source.suffix.lower() in CAPTURE_SUFFIXES


def resolved_path(path: Path, base_dir: Path) -> Path:
    """The file a path names: a relative one is read beside the configuration."""
    return (path if path.is_absolute() else base_dir / path).resolve()


def parse_source(value: Path | str) -> Path | str:
    if not isinstance(value, (Path, str)):
        raise ValueError("source must be a file path or live URL")
    if isinstance(value, str) and "://" in value:
        if is_device_source(value):
            device_id(value)
            return value
        if not is_live_source(value):
            raise ValueError("live sources must use rtsp:// or udp://")
        parsed = urlsplit(value)
        if not parsed.hostname or parsed.port == 0:
            raise ValueError("live source URL requires a host and a valid port")
        if parsed.scheme == "udp" and parsed.port is None:
            raise ValueError("UDP source URL requires a port")
        return value
    try:
        return Path(value).expanduser()
    except RuntimeError as exc:
        raise ValueError("cannot resolve the home directory in the source path") from exc


def live_input_options(source: Path | str, timeout: float = LIVE_READ_TIMEOUT) -> list[str]:
    if not is_live_source(source):
        return []
    options = ["-rtsp_transport", "tcp"] if str(source).startswith("rtsp://") else []
    return [*options, "-fflags", "nobuffer", "-timeout", str(int(timeout * 1_000_000))]


def display_source(source: Path | str) -> str:
    """Keep URL credentials out of logs and health snapshots."""
    if not is_live_source(source):
        return str(source)
    parsed = urlsplit(str(source))
    return urlunsplit(
        parsed._replace(
            netloc=parsed.netloc.rsplit("@", 1)[-1],
            # Source-specific query fields can carry arbitrary secret names.
            query="[REDACTED]" if parsed.query else "",
            fragment="",
        )
    )


# Apostrophes are legal in URI userinfo; stopping there would leak the rest.
_LOG_URL = re.compile(r"""(?:rtsp|udp)://[^\s"<>]+""")
_LOG_AUTH = re.compile(r"(?i)\b(Bearer|Basic)\s+[^\s,;]+")


def redact_text(text: str) -> str:
    """Sanitize free-form child output before retaining or returning it."""

    def safe_url(match: re.Match[str]) -> str:
        try:
            return display_source(match.group())
        except ValueError:
            return "[REDACTED]"

    return _LOG_AUTH.sub(r"\1 [REDACTED]", _LOG_URL.sub(safe_url, text))
