"""Simulator feeds: what publishes to the engine's ingest (capability ``ingest-feeds``).

The simulator publishes each of its cameras to ``sim/<camera-id>`` on the
ingest listener. A feed is one of those paths. This module turns the ingest
server's path list into feeds, says which sensors read each feed, and converts
the simulator's manifest into version 2 cameras.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError

from .model_v2 import CameraV2, StackV2
from .models import LOOPBACK_HOSTS, IngestSpec
from .sim_manifest import SimManifest

FEED_PREFIX = "sim/"
PUBLISH_USER = "sim"
MAX_MANIFEST_CAMERAS = 256
SENSOR_ID = "cam"
STREAM_NAME = "main"

_WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", ""})
_RTSP_PORT = 554


class ManifestError(ValueError):
    """A simulator manifest the engine cannot turn into cameras."""

    def __init__(self, errors: list[dict[str, str]]) -> None:
        super().__init__("invalid simulator manifest")
        self.errors = errors


def _in_url(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def local_host(ingest: IngestSpec) -> str:
    """The address a camera on the engine's machine reads the ingest at."""
    return "127.0.0.1" if ingest.host in _WILDCARD_HOSTS else ingest.host


def feed_source(ingest: IngestSpec, feed_id: str) -> str:
    """The sensor ``source`` that relays a feed."""
    return f"rtsp://{_in_url(local_host(ingest))}:{ingest.rtsp_port}/{FEED_PREFIX}{feed_id}"


def publish_url(ingest: IngestSpec, host: str | None = None) -> str:
    """Where the simulator publishes a camera, without the password.

    An ingest on every interface has no address of its own: ``host`` is the one
    the caller reaches the engine at.
    """
    shown = (host or "127.0.0.1") if ingest.host in _WILDCARD_HOSTS else ingest.host
    return f"rtsp://{PUBLISH_USER}@{_in_url(shown)}:{ingest.rtsp_port}/{FEED_PREFIX}<camera-id>"


def _feed_path(source: object, port: int) -> tuple[str, str] | None:
    """The host and feed ID of an RTSP URL that reads ``sim/<id>`` on ``port``."""
    if not isinstance(source, str):
        return None
    try:
        url = urlsplit(source)
        url_port = url.port
    except ValueError:
        return None
    path = url.path.removeprefix("/")
    if (
        url.scheme != "rtsp"
        or (url_port or _RTSP_PORT) != port
        or not path.startswith(FEED_PREFIX)
        or len(path) == len(FEED_PREFIX)
    ):
        return None
    return url.hostname or "", path[len(FEED_PREFIX) :]


def feed_of(source: object, ingest: IngestSpec) -> str | None:
    """The feed a source reads from this engine's ingest, if it reads one."""
    found = _feed_path(source, ingest.rtsp_port)
    if found is None or found[0] not in LOOPBACK_HOSTS | {local_host(ingest).lower()}:
        return None
    return found[1]


def published_feeds(paths: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Feeds by ID from the ingest server's path list (``MediaMTXClient.list_paths``)."""
    feeds: dict[str, dict[str, Any]] = {}
    for name, item in paths.items():
        if not name.startswith(FEED_PREFIX) or len(name) == len(FEED_PREFIX):
            continue
        tracks = item.get("tracks")
        feeds[name[len(FEED_PREFIX) :]] = {
            "ready": bool(item.get("ready")),
            "tracks": [t for t in tracks if isinstance(t, str)] if isinstance(tracks, list) else [],
        }
    return feeds


def ingest_view(
    ingest: IngestSpec | None,
    feeds: Mapping[str, Mapping[str, Any]],
    stack: StackV2,
    host: str | None = None,
) -> dict[str, Any]:
    """``GET /ingest``: the ingest, and the feeds that publish or that a camera reads."""
    if ingest is None:
        return {"enabled": False, "feeds": []}
    users: dict[str, list[dict[str, str]]] = {}
    for camera in stack.cameras:
        sources: list[tuple[str, object]] = [(s.id, s.source) for s in camera.sensors]
        sources += [(stream.sensor, stream.source) for stream in camera.streams]
        for sensor_id, source in sources:
            feed_id = feed_of(source, ingest)
            user = {"camera": camera.id, "sensor": sensor_id}
            if feed_id is not None and user not in users.setdefault(feed_id, []):
                users[feed_id].append(user)
    return {
        "enabled": True,
        "host": ingest.host,
        "rtsp_port": ingest.rtsp_port,
        "publish_url": publish_url(ingest, host),
        "password_set": bool(ingest.password),
        "feeds": [
            {
                "id": feed_id,
                "path": FEED_PREFIX + feed_id,
                "source": feed_source(ingest, feed_id),
                "ready": bool(feeds.get(feed_id, {}).get("ready")),
                "tracks": list(feeds.get(feed_id, {}).get("tracks", [])),
                "in_use_by": users.get(feed_id, []),
            }
            for feed_id in sorted({*feeds, *users})
        ],
    }


def _errors(exc: ValidationError, prefix: str = "") -> list[dict[str, str]]:
    return [
        {
            "path": ".".join(str(part) for part in (*([prefix] if prefix else []), *error["loc"])),
            "code": error["type"],
            "message": error["msg"],
        }
        for error in exc.errors(include_url=False, include_input=False)
    ]


def manifest_cameras(data: Any, ingest: IngestSpec | None) -> list[dict[str, Any]]:
    """The version 2 cameras a simulator manifest (``sim-streams.json``) describes.

    One sensor and one ``main`` stream each, with the manifest's resolution,
    frame rate and codec. A camera that publishes to this engine's ingest gets
    the address the engine reads the feed at, whatever host the simulator
    publishes to. Nothing is created.
    """
    try:
        # As `vcam import-sim` reads it: from JSON, so whole numbers stay whole.
        manifest = SimManifest.model_validate_json(json.dumps(data))
    except ValidationError as exc:
        raise ManifestError(_errors(exc)) from exc
    except (TypeError, ValueError) as exc:
        raise ManifestError(
            [{"path": "", "code": "json_invalid", "message": "expected a JSON object"}]
        ) from exc
    if len(manifest.cameras) > MAX_MANIFEST_CAMERAS:
        raise ManifestError(
            [
                {
                    "path": "cameras",
                    "code": "too_long",
                    "message": f"at most {MAX_MANIFEST_CAMERAS} cameras",
                }
            ]
        )
    cameras: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, camera in enumerate(manifest.cameras):
        source = camera.ingest_url
        if ingest is not None:
            found = _feed_path(source, ingest.rtsp_port)
            if found is not None:
                source = feed_source(ingest, found[1])
        fps = int(camera.fps) if camera.fps == int(camera.fps) else camera.fps
        document = {
            "id": camera.id,
            "sensors": [{"id": SENSOR_ID, "source": source}],
            "streams": [
                {
                    "name": STREAM_NAME,
                    "sensor": SENSOR_ID,
                    "video": {
                        "codec": "h265" if camera.codec == "hevc" else "h264",
                        "resolution": f"{camera.width}x{camera.height}",
                        "fps": fps,
                    },
                }
            ],
        }
        try:
            CameraV2.model_validate(document)
        except ValidationError as exc:
            # Paths name the manifest: only `id` has the same place in both.
            errors += [
                {**error, "path": f"cameras.{index}" + (".id" if error["path"] == "id" else "")}
                for error in _errors(exc)
            ]
            continue
        if camera.id in seen:
            errors.append(
                {
                    "path": f"cameras.{index}.id",
                    "code": "duplicate_id",
                    "message": f"camera {camera.id!r} is listed twice",
                }
            )
        seen.add(camera.id)
        cameras.append(document)
    if errors:
        raise ManifestError(errors)
    return cameras
