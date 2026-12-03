"""Read-only views for ``/api/v2`` (camera model v2, phase 1a).

The runtime still serves the v1 stack produced by :func:`vcam.model_v2.to_v1`.
These helpers present that runtime through the v2 model: the declared v2
document when the file is ``version: 2``, otherwise the v1 stack migrated in
memory. Each v2 stream maps to the v1 camera at the same port and path.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from .config import text_version
from .model_v2 import CameraV2, ReplayV2, SceneSpec, SensorSpec, StackV2, StreamSpec, migrate_v1
from .models import CameraSpec, CameraStack
from .sources import display_source, is_live_source

API_VERSIONS = [1, 2]
#: Phase 1a: v2 resources are readable; writes ship with capability ``v2-writes``.
CAPABILITIES = ["cameras", "scenes", "sse"]

STREAM_STATUSES = frozenset(
    {
        "starting",
        "running",
        "restarting",
        "stopped",
        "suspended",
        "waiting-for-source",
        "failed",
        "unknown",
    }
)
_NORMALISED = {
    "waiting": "starting",
    "publishing": "running",
    "recovering": "restarting",
    "pending": "starting",
}


def declared_v2(text: str | None, target: CameraStack) -> StackV2:
    """The v2 view of the configuration the engine converges to."""
    if text is not None and text_version(text) == 2:
        return StackV2.model_validate(yaml.safe_load(text))
    return migrate_v1(target)


def stream_status(state: str | None) -> str:
    status = _NORMALISED.get(state or "", state or "unknown")
    return status if status in STREAM_STATUSES else "unknown"


def camera_status(enabled: bool, streams: list[str]) -> str:
    """Derive a camera status from its streams; first match wins."""
    if not enabled:
        return "disabled"
    if streams and all(s == "running" for s in streams):
        return "running"
    if any(s == "running" for s in streams):
        return "degraded"
    if any(s == "failed" for s in streams):
        return "failed"
    if any(s in {"starting", "restarting", "waiting-for-source"} for s in streams):
        return "starting"
    if streams and all(s in {"stopped", "suspended"} for s in streams):
        return "stopped"
    return "unknown"


class V2Views:
    """Builds v2 resources from one declared document and one runtime snapshot."""

    def __init__(
        self, stack: StackV2, target: CameraStack, snapshot: dict[str, Any], host: str | None = None
    ) -> None:
        self.stack, self.target, self.snapshot = stack, target, snapshot
        self.host = host or target.display_host()
        self.engine_running = snapshot.get("engine") == "running"
        self.live = {(c["port"], c["name"]): c for c in snapshot.get("cameras", [])}
        self.live_replays = {(r["port"], r["name"]): r for r in snapshot.get("replays", [])}
        self.v1_cameras = {(target.effective_port(c), c.name): c for c in target.cameras}

    # -- helpers ------------------------------------------------------------------

    def port(self, camera: CameraV2) -> int:
        return camera.port or self.target.server.rtsp_port

    def url(self, port: int, path: str) -> str:
        return f"rtsp://{self.host}:{port}/{path}"

    def v1_camera(self, camera: CameraV2, stream: StreamSpec) -> CameraSpec | None:
        return self.v1_cameras.get((self.port(camera), camera.stream_path(stream)))

    def active(self, scene: SceneSpec) -> bool:
        enabled = {c.id for c in self.stack.cameras if c.enabled}
        enabled |= {r.id for r in self.stack.replays if r.enabled}
        return len(enabled.intersection([*scene.cameras, *scene.replays])) >= 2

    def stream_state(self, camera: CameraV2, stream: StreamSpec) -> dict[str, Any]:
        port, path = self.port(camera), camera.stream_path(stream)
        live = self.live.get((port, path))
        if not camera.enabled:
            status = "stopped"
        elif live is not None:
            status = stream_status(live.get("state"))
        else:
            status = "starting" if self.engine_running else "stopped"
        return {
            "name": stream.name,
            "status": status,
            "effective_mode": live.get("mode") if live else None,
            "url": self.url(port, path),
            "generation": live.get("generation") if live else None,
            "restarts": live.get("restarts", 0) if live else 0,
            "last_error": None,
        }

    # -- resources ----------------------------------------------------------------

    def camera(self, camera: CameraV2) -> dict[str, Any]:
        scene = self.stack.scene_of(camera.id)
        file_sources = (
            0
            if camera.is_live
            else len(camera.sensors) + sum(1 for s in camera.streams if s.source is not None)
        )
        if scene is not None and self.active(scene):
            clock = "scene"
        elif camera.sync_sensors and file_sources > 1:
            clock = "camera"
        else:
            clock = "none"
        streams = [self.stream_state(camera, s) for s in camera.streams]
        return {
            "id": camera.id,
            "name": camera.display_name,
            "enabled": camera.enabled,
            "port": self.port(camera),
            "sync_sensors": camera.sync_sensors,
            "scene": scene.id if scene is not None else None,
            "clock": clock,
            "sensors": [_sensor(s) for s in camera.sensors],
            "streams": [_stream(camera, s) for s in camera.streams],
            "state": {
                "status": camera_status(camera.enabled, [s["status"] for s in streams]),
                "streams": streams,
            },
        }

    def cameras(self) -> list[dict[str, Any]]:
        return [self.camera(camera) for camera in self.stack.cameras]

    def scene(self, scene: SceneSpec) -> dict[str, Any]:
        cameras = {c.id: c for c in self.stack.cameras}
        replays = {r.id: r for r in self.stack.replays}
        members: list[dict[str, Any]] = []
        groups: set[str] = set()
        for camera_id in scene.cameras:
            camera = cameras[camera_id]
            for stream in camera.streams:
                state = self.stream_state(camera, stream)
                members.append(
                    {
                        "camera": camera.id,
                        "sensor": stream.sensor,
                        "stream": stream.name,
                        "status": state["status"],
                    }
                )
                v1 = self.v1_camera(camera, stream)
                if v1 is not None and v1.sync_group is not None:
                    groups.add(v1.sync_group)
        for replay_id in scene.replays:
            members.append(
                {"replay": replay_id, "status": self.replay(replays[replay_id])["state"]["status"]}
            )
        group = next(
            (g for g in self.snapshot.get("sync_groups", []) if g.get("name") in groups), None
        )
        epoch = group.get("epoch_ns") if group else None
        statuses = [m["status"] for m in members]
        if not self.active(scene):
            status = "dormant"
        elif any(s == "failed" for s in statuses):
            status = "failed"
        elif statuses and all(s in {"stopped", "suspended"} for s in statuses):
            status = "stopped"
        elif not epoch:
            status = "forming"
        elif all(s == "running" for s in statuses):
            status = "running"
        else:
            status = "rejoining"
        return {
            "id": scene.id,
            "cameras": list(scene.cameras),
            "replays": list(scene.replays),
            "state": {
                "status": status,
                "epoch_ns": epoch,
                "fps": None,
                "frame_count": None,
                "lead_frames": group.get("lead_frames") if group else None,
                "members": members,
            },
        }

    def scenes(self) -> list[dict[str, Any]]:
        return [self.scene(scene) for scene in self.stack.scenes]

    def replay(self, replay: ReplayV2) -> dict[str, Any]:
        live = self.live_replays.get((replay.port, replay.effective_path))
        if not replay.enabled:
            status = "stopped"
        elif live is not None:
            status = stream_status(live.get("state"))
        else:
            status = "starting" if self.engine_running else "stopped"
        return {
            "id": replay.id,
            "path": replay.effective_path,
            "port": replay.port,
            "enabled": replay.enabled,
            "source": str(replay.source),
            "loop": replay.loop,
            "speed": replay.speed,
            "scene": (scene.id if (scene := self.stack.scene_of(replay.id)) else None),
            "url": self.url(replay.port, replay.effective_path),
            "state": {"status": status, "restarts": live.get("restarts", 0) if live else 0},
        }

    def replays(self) -> list[dict[str, Any]]:
        return [self.replay(replay) for replay in self.stack.replays]

    def urls(self, include_disabled: bool) -> list[dict[str, Any]]:
        links: list[dict[str, Any]] = []
        for camera in self.stack.cameras:
            if camera.enabled or include_disabled:
                links += [
                    {
                        "camera": camera.id,
                        "stream": stream.name,
                        "kind": "camera",
                        "url": self.url(self.port(camera), camera.stream_path(stream)),
                    }
                    for stream in camera.streams
                ]
        links += [
            {
                "replay": replay.id,
                "kind": "replay",
                "url": self.url(replay.port, replay.effective_path),
            }
            for replay in self.stack.replays
            if replay.enabled or include_disabled
        ]
        return links


def _kind(source: Path | str) -> str:
    if not is_live_source(source):
        return "file"
    return "rtsp" if str(source).startswith("rtsp://") else "udp"


def _credentials(source: Path | str) -> bool:
    return is_live_source(source) and bool(urlsplit(str(source)).username)


def _sensor(sensor: SensorSpec) -> dict[str, Any]:
    return {
        "id": sensor.id,
        "kind": _kind(sensor.source),
        "source": display_source(sensor.source),
        "credentials": _credentials(sensor.source),
        "loop": sensor.loop,
        "realtime": sensor.realtime,
        "start_offset": sensor.start_offset,
        "source_timeout": sensor.source_timeout,
        "simulation": sensor.simulation.model_dump(mode="json"),
    }


def _stream(camera: CameraV2, stream: StreamSpec) -> dict[str, Any]:
    return {
        "name": stream.name,
        "sensor": stream.sensor,
        "path": camera.stream_path(stream),
        "source": display_source(stream.source) if stream.source is not None else None,
        "mode": stream.mode.value,
        "video": stream.video.model_dump(mode="json") if stream.video else None,
        "audio": stream.audio,
        "transport": stream.transport.value,
    }
