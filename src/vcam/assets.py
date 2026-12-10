"""Media files under configured roots, for clients that pick a source (``/api/v2/assets``).

A root is named by its ``control.media_roots`` entry as written. Paths are
relative to a root, and nothing that resolves outside it, including through a
symbolic link, is listed or probed.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from .errors import ProbeError, VcamError
from .probe import probe
from .sources import CAPTURE_SUFFIXES, VIDEO_SUFFIXES

MAX_ENTRIES = 1000
MAX_PATH = 1024
KINDS = {
    **dict.fromkeys(VIDEO_SUFFIXES, "video"),
    **dict.fromkeys(CAPTURE_SUFFIXES, "capture"),
}


class AssetError(VcamError):
    """A request the API answers with ``status`` and ``code``; never names a real path."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class MediaRoot:
    name: str
    directory: Path

    @property
    def available(self) -> bool:
        return self.directory.is_dir()


def media_roots(names: list[str], base_dir: Path) -> list[MediaRoot]:
    roots = []
    for name in names:
        directory = Path(name).expanduser()
        if not directory.is_absolute():
            directory = base_dir / directory
        roots.append(MediaRoot(name, directory))
    return roots


def _find_root(roots: list[MediaRoot], name: str) -> MediaRoot:
    root = next((r for r in roots if r.name == name), None)
    if root is None:
        raise AssetError(404, "asset_root_not_found", f"no media root {name!r}")
    return root


def _relative(path: str) -> PurePosixPath:
    if len(path) > MAX_PATH or "\0" in path or "\\" in path or path.startswith("/"):
        raise AssetError(422, "invalid_asset_path", "expected a path relative to the media root")
    if path in ("", "."):
        return PurePosixPath()
    parts = path.split("/")
    if any(part in ("", ".", "..") or part.startswith(".") for part in parts):
        raise AssetError(
            422, "invalid_asset_path", "asset paths cannot contain empty, hidden or '..' segments"
        )
    return PurePosixPath(*parts)


def _inside(root: Path, candidate: Path) -> Path | None:
    """``candidate`` with links resolved, or ``None`` when missing or outside ``root``."""
    try:
        real = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    return real if real == root or real.is_relative_to(root) else None


@dataclass(frozen=True)
class _Found:
    root: MediaRoot
    base: Path  # the root with links resolved
    relative: PurePosixPath
    path: Path  # the asset with links resolved, inside ``base``


def _resolve(roots: list[MediaRoot], root_name: str, path: str) -> _Found:
    root = _find_root(roots, root_name)
    relative = _relative(path)
    try:
        base = root.directory.resolve(strict=True)
    except (OSError, RuntimeError):
        base = None
    found = _inside(base, root.directory / relative) if base is not None else None
    if base is None or found is None:
        raise AssetError(404, "asset_not_found", "no such asset under this media root")
    return _Found(root, base, relative, found)


def _source(root: MediaRoot, relative: PurePosixPath) -> str:
    return str(PurePosixPath(root.name) / relative)


def list_roots(roots: list[MediaRoot]) -> dict[str, Any]:
    return {"roots": [{"root": r.name, "available": r.available} for r in roots]}


def modified_time(mtime: float) -> str:
    """A file's modification time as the API writes it: RFC 3339, UTC, to the second."""
    return datetime.fromtimestamp(mtime, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _is_text(name: str) -> bool:
    """False for a file name that is not valid UTF-8 (decoded with surrogate escapes)."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _entry(root: MediaRoot, child: PurePosixPath, real: Path) -> dict[str, Any] | None:
    """One listing entry: a directory or a media file; None for anything else."""
    if real.is_dir():
        return {"name": child.name, "kind": "directory", "path": str(child)}
    kind = KINDS.get(child.suffix.lower())
    if kind is None or not real.is_file():
        return None
    info = real.stat()
    return {
        "name": child.name,
        "kind": kind,
        "path": str(child),
        "size": info.st_size,
        "modified": modified_time(info.st_mtime),
        "source": _source(root, child),
    }


def list_directory(roots: list[MediaRoot], root_name: str, path: str = "") -> dict[str, Any]:
    found = _resolve(roots, root_name, path)
    root, relative, directory = found.root, found.relative, found.path
    if not directory.is_dir():
        raise AssetError(404, "asset_not_found", "no such directory under this media root")
    entries: list[dict[str, Any]] = []
    truncated = False
    try:
        listed = sorted(os.scandir(directory), key=lambda entry: entry.name)
    except OSError as exc:
        raise AssetError(404, "asset_not_found", "cannot read this directory") from exc
    for entry in listed:
        if entry.name.startswith(".") or "\\" in entry.name or not _is_text(entry.name):
            continue  # Hidden, or a name an asset path cannot address.
        real = _inside(found.base, Path(entry.path))
        if real is None:
            continue
        try:
            item = _entry(root, relative / entry.name, real)
        except OSError:
            continue  # Removed or made unreadable while listing.
        if item is None:
            continue
        if len(entries) == MAX_ENTRIES:
            truncated = True
            break
        entries.append(item)
    return {
        "root": root.name,
        "path": str(relative) if relative.parts else "",
        "entries": entries,
        "truncated": truncated,
    }


def _media_file(roots: list[MediaRoot], root_name: str, path: str) -> tuple[_Found, str]:
    resolved = _resolve(roots, root_name, path)
    relative, found = resolved.relative, resolved.path
    kind = KINDS.get(relative.suffix.lower()) if found.is_file() else None
    if not relative.parts or kind is None:
        raise AssetError(422, "unsupported_asset", "only media files can be probed")
    return resolved, kind


def media_file(roots: list[MediaRoot], root_name: str, path: str) -> tuple[Path, str]:
    """The file a root and a path name, and its kind, under the rules of a probe."""
    resolved, kind = _media_file(roots, root_name, path)
    return resolved.path, kind


def probe_asset(roots: list[MediaRoot], root_name: str, path: str, ffprobe: str) -> dict[str, Any]:
    """Describe one media file and whether it can play in a scene."""
    resolved, kind = _media_file(roots, root_name, path)
    root, relative, found = resolved.root, resolved.relative, resolved.path
    head = {"root": root.name, "path": str(relative), "source": _source(root, relative)}
    if kind == "capture":
        return {**head, "kind": kind, **probe_capture(found)}
    try:
        info = probe(found, ffprobe=ffprobe, timeout=20)
    except ProbeError:
        # Child stderr can quote the path. Never forward it to clients.
        raise AssetError(422, "probe_failed", "cannot probe this media file") from None
    media = asdict(info)
    del media["path"]
    return {**head, "kind": kind, "media": media, "scene": scene_eligibility(found)}


def probe_capture(path: Path) -> dict[str, Any]:
    """Describe a capture's tracks and whether it can replay in a scene."""
    from .replay_source import load
    from .replay_timeline import frame_interval, keyframes, scene_loop_length

    try:
        source = load(path)
    except (VcamError, OSError, ValueError):
        # Loader errors can quote the path. Never forward them to clients.
        raise AssetError(422, "probe_failed", "cannot read this capture") from None
    loop_period = scene_loop_length(source) if source.loop_period() > 0 else 0.0
    interval = frame_interval(source)
    media = {
        "duration": source.duration,
        "loop_period": loop_period,
        "frame_interval": interval,
        "packets": source.packet_count,
        "handshake": source.handshake_found,
        "tracks": [
            {
                "media": track.media_type,
                "encoding": track.media.encoding(track.payload_type),
                "clock_rate": track.clock_rate,
                "packets": len(track.packets),
            }
            for track in source.tracks
        ],
    }
    scene: dict[str, Any]
    if loop_period <= 0:
        scene = {
            "eligible": False,
            "code": "loop_too_short",
            "reason": "a scene replay needs a capture with at least two packets",
        }
    else:
        scene = {
            "eligible": True,
            "loop_period": loop_period,
            # Late readers join at a keyframe; without one, at the next loop.
            "keyframes": len(keyframes(source)),
        }
    return {"media": media, "scene": scene}


def scene_eligibility(path: Path) -> dict[str, Any] | None:
    """Admission for a camera clock or scene; ``None`` without synchronized playback."""
    from .errors import SupervisorError
    from .synchronized import SourceRejected, admit_source, media_backend

    try:
        media_backend()
    except SupervisorError:
        return None
    try:
        source = admit_source(path)
    except SourceRejected as exc:
        return {"eligible": False, "code": exc.code, "reason": exc.reason}
    return {"eligible": True, "fps": float(source.rate), "frame_count": source.frames}
