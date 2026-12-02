"""Camera model v2: cameras with sensors and streams, scenes and replays.

See ``docs/camera-model.md``. Phase 1a loads and validates v2 documents and
converts between v1 and v2. The runtime still serves a v1 :class:`CameraStack`,
so :func:`to_v1` accepts only what v1 can represent.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .errors import ConfigError
from .models import (
    CAMERA_NAME_RE,
    CameraSpec,
    CameraStack,
    ControlSpec,
    IngestSpec,
    ReplaySpec,
    ServerSpec,
    SimulationSpec,
    StreamMode,
    Transport,
    VideoSettings,
)
from .sources import LIVE_READ_TIMEOUT, is_live_source, parse_source

#: One or more ID segments joined by ``/``.
PATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*(/[A-Za-z0-9][A-Za-z0-9_.-]*)*$")


def _check_id(value: str, what: str) -> str:
    if not CAMERA_NAME_RE.fullmatch(value):
        raise ValueError(f"{what} {value!r} must match [A-Za-z0-9][A-Za-z0-9_.-]*")
    return value


class SensorSpec(BaseModel):
    """One video input of a camera, with its timeline and image effects."""

    model_config = ConfigDict(extra="forbid")

    id: str
    source: Path | str
    loop: bool = True
    realtime: bool = True
    start_offset: float = Field(default=0.0, ge=0)
    source_timeout: float = Field(default=LIVE_READ_TIMEOUT, gt=0, le=60)
    simulation: SimulationSpec = Field(default_factory=SimulationSpec)

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        return _check_id(value, "sensor id")

    @field_validator("source", mode="before")
    @classmethod
    def _parse_source(cls, value: Path | str) -> Path | str:
        return parse_source(value)

    @property
    def is_live(self) -> bool:
        return is_live_source(self.source)


class StreamSpec(BaseModel):
    """One published rendition of one sensor at one RTSP path."""

    model_config = ConfigDict(extra="forbid")

    name: str
    sensor: str
    path: str | None = None
    source: Path | str | None = None
    mode: StreamMode = StreamMode.AUTO
    video: VideoSettings | None = None
    audio: bool = False
    transport: Transport = Transport.TCP

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return _check_id(value, "stream name")

    @field_validator("path")
    @classmethod
    def _check_path(cls, value: str | None) -> str | None:
        if value is not None and not PATH_RE.fullmatch(value):
            raise ValueError(f"stream path {value!r} must be ID segments joined by '/'")
        return value

    @field_validator("source", mode="before")
    @classmethod
    def _parse_source(cls, value: Path | str | None) -> Path | str | None:
        return None if value is None else parse_source(value)


class CameraV2(BaseModel):
    """A virtual device: identity, RTSP port, sensors and streams."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str | None = None
    enabled: bool = True
    port: int | None = Field(default=None, gt=0, le=65535)
    sync_sensors: bool = True
    sensors: list[SensorSpec] = Field(min_length=1)
    streams: list[StreamSpec] = Field(min_length=1)

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        return _check_id(value, "camera id")

    @model_validator(mode="after")
    def _check_parts(self) -> CameraV2:
        sensors = [sensor.id for sensor in self.sensors]
        if len(set(sensors)) != len(sensors):
            raise ValueError(f"camera {self.id!r}: sensor ids must be unique")
        names = [stream.name for stream in self.streams]
        if len(set(names)) != len(names):
            raise ValueError(f"camera {self.id!r}: stream names must be unique")
        for stream in self.streams:
            if stream.sensor not in sensors:
                raise ValueError(
                    f"camera {self.id!r}: stream {stream.name!r} uses unknown sensor "
                    f"{stream.sensor!r}"
                )
        paths = [self.stream_path(stream) for stream in self.streams]
        if len(set(paths)) != len(paths):
            raise ValueError(f"camera {self.id!r}: stream paths must be unique")
        if len({sensor.is_live for sensor in self.sensors}) > 1:
            raise ValueError(f"camera {self.id!r}: sensors must be all files or all live")
        if self.is_live:
            for sensor in self.sensors:
                if sensor.start_offset:
                    raise ValueError(
                        f"camera {self.id!r}: start_offset is only supported for file sources"
                    )
        return self

    @property
    def display_name(self) -> str:
        return self.name or self.id

    @property
    def is_live(self) -> bool:
        return self.sensors[0].is_live

    def stream_path(self, stream: StreamSpec) -> str:
        return stream.path or f"{self.id}/{stream.name}"

    def sensor(self, sensor_id: str) -> SensorSpec:
        return next(sensor for sensor in self.sensors if sensor.id == sensor_id)


class SceneSpec(BaseModel):
    """A shared looping timeline across file cameras and capture replays."""

    model_config = ConfigDict(extra="forbid")

    id: str
    cameras: list[str] = Field(default_factory=list)
    replays: list[str] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        return _check_id(value, "scene id")


class ReplayV2(BaseModel):
    """A capture replayed byte for byte on its own listener."""

    model_config = ConfigDict(extra="forbid")

    id: str
    path: str | None = None
    source: Path
    port: int = Field(gt=0, le=65535)
    enabled: bool = True
    loop: bool = True
    speed: float = Field(default=1.0, gt=0, le=100)
    rewrite_on_loop: bool = True
    sdp: Path | None = None

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        return _check_id(value, "replay id")

    @field_validator("path")
    @classmethod
    def _check_path(cls, value: str | None) -> str | None:
        if value is not None and not PATH_RE.fullmatch(value):
            raise ValueError(f"replay path {value!r} must be ID segments joined by '/'")
        return value

    @property
    def effective_path(self) -> str:
        return self.path or self.id


class StackV2(BaseModel):
    """A ``version: 2`` configuration document."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[2]
    server: ServerSpec = Field(default_factory=ServerSpec)
    ingest: IngestSpec | None = None
    control: ControlSpec = Field(default_factory=ControlSpec)
    cameras: list[CameraV2] = Field(default_factory=list)
    scenes: list[SceneSpec] = Field(default_factory=list)
    replays: list[ReplayV2] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_references(self) -> StackV2:
        ids = [
            *(camera.id for camera in self.cameras),
            *(scene.id for scene in self.scenes),
            *(replay.id for replay in self.replays),
        ]
        duplicates = sorted({value for value in ids if ids.count(value) > 1})
        if duplicates:
            raise ValueError(f"camera, scene and replay ids must be unique: {duplicates}")

        seen: set[tuple[int, str]] = set()
        for camera in self.cameras:
            port = self.effective_port(camera)
            for stream in camera.streams:
                key = (port, camera.stream_path(stream))
                if key in seen:
                    raise ValueError(f"duplicate stream path: rtsp://...:{key[0]}/{key[1]}")
                seen.add(key)

        cameras = {camera.id: camera for camera in self.cameras}
        replays = {replay.id: replay for replay in self.replays}
        member_of: dict[str, str] = {}
        for scene in self.scenes:
            for member in [*scene.cameras, *scene.replays]:
                if member in member_of:
                    raise ValueError(
                        f"{member!r} is in scenes {member_of[member]!r} and {scene.id!r}; "
                        "a camera or replay belongs to at most one scene"
                    )
                member_of[member] = scene.id
            for camera_id in scene.cameras:
                member_camera = cameras.get(camera_id)
                if member_camera is None:
                    raise ValueError(f"scene {scene.id!r}: unknown camera {camera_id!r}")
                if member_camera.is_live:
                    raise ValueError(
                        f"scene {scene.id!r}: live camera {camera_id!r} cannot join a scene"
                    )
                if not member_camera.sync_sensors:
                    raise ValueError(
                        f"scene {scene.id!r}: camera {camera_id!r} sets sync_sensors: false"
                    )
            for replay_id in scene.replays:
                replay = replays.get(replay_id)
                if replay is None:
                    raise ValueError(f"scene {scene.id!r}: unknown replay {replay_id!r}")
                if not (replay.loop and replay.speed == 1 and replay.rewrite_on_loop):
                    raise ValueError(
                        f"scene {scene.id!r}: replay {replay_id!r} must keep loop: true, "
                        "speed: 1 and rewrite_on_loop: true"
                    )
        return self

    def effective_port(self, camera: CameraV2) -> int:
        return camera.port or self.server.rtsp_port

    def scene_of(self, member: str) -> SceneSpec | None:
        return next(
            (scene for scene in self.scenes if member in (*scene.cameras, *scene.replays)),
            None,
        )


# ---------------------------------------------------------------------------
# v1 -> v2
# ---------------------------------------------------------------------------


def _allocate(preferred: str, fallback: str, taken: set[str]) -> str:
    """Return ``preferred`` if free, else ``fallback``, else ``fallback-2``, ``-3``…"""
    for candidate in (preferred, fallback):
        if candidate not in taken:
            taken.add(candidate)
            return candidate
    index = 2
    while f"{fallback}-{index}" in taken:
        index += 1
    taken.add(f"{fallback}-{index}")
    return f"{fallback}-{index}"


def migrate_v1(stack: CameraStack) -> StackV2:
    """Convert a v1 stack losslessly, keeping every RTSP URL.

    IDs are allocated over cameras in file order, then replays, then scenes.
    """
    taken: set[str] = set()
    cameras: list[CameraV2] = []
    camera_ids: list[str] = []
    for camera in stack.cameras:
        port = stack.effective_port(camera)
        camera_id = _allocate(camera.name, f"{camera.name}-{port}", taken)
        camera_ids.append(camera_id)
        cameras.append(
            CameraV2(
                id=camera_id,
                enabled=camera.enabled,
                port=camera.port,
                sensors=[
                    SensorSpec(
                        id="main",
                        source=camera.source,
                        loop=camera.loop,
                        realtime=camera.realtime,
                        start_offset=camera.start_offset,
                        source_timeout=camera.source_timeout,
                        simulation=camera.simulation,
                    )
                ],
                streams=[
                    StreamSpec(
                        name="main",
                        sensor="main",
                        path=camera.name,
                        mode=camera.mode,
                        video=None if camera.video == VideoSettings() else camera.video,
                        audio=camera.audio,
                        transport=camera.transport,
                    )
                ],
            )
        )

    replays = [
        ReplayV2(
            id=_allocate(replay.name, f"{replay.name}-{replay.port}", taken),
            path=replay.name,
            source=replay.source,
            port=replay.port,
            enabled=replay.enabled,
            loop=replay.loop,
            speed=replay.speed,
            rewrite_on_loop=replay.rewrite_on_loop,
            sdp=replay.sdp,
        )
        for replay in stack.replays
    ]

    groups: dict[str, list[str]] = {}
    for camera, camera_id in zip(stack.cameras, camera_ids, strict=True):
        if camera.sync_group is not None:
            groups.setdefault(camera.sync_group, []).append(camera_id)
    scenes = [
        SceneSpec(id=_allocate(name, f"{name}-scene", taken), cameras=members)
        for name, members in groups.items()
    ]

    return StackV2(
        version=2,
        server=stack.server,
        ingest=stack.ingest,
        control=stack.control,
        cameras=cameras,
        scenes=scenes,
        replays=replays,
    )


# ---------------------------------------------------------------------------
# v2 -> v1 (phase 1a runtime)
# ---------------------------------------------------------------------------


class NotServableError(ConfigError):
    """A valid v2 document uses features the current runtime cannot serve."""


def _v1_problems(stack: StackV2) -> list[str]:
    problems: list[str] = []
    for camera in stack.cameras:
        label = f"camera {camera.id!r}"
        if len(camera.sensors) != 1 or len(camera.streams) != 1:
            problems.append(f"{label}: several sensors or streams need camera clocks")
            continue
        stream = camera.streams[0]
        path = camera.stream_path(stream)
        if stream.source is not None:
            problems.append(f"{label}: stream renditions with their own source")
        if not CAMERA_NAME_RE.fullmatch(path):
            problems.append(f"{label}: multi-segment path {path!r}")
        if not camera.sync_sensors:
            problems.append(f"{label}: sync_sensors: false")
    for replay in stack.replays:
        if not CAMERA_NAME_RE.fullmatch(replay.effective_path):
            problems.append(f"replay {replay.id!r}: multi-segment path {replay.effective_path!r}")
    for scene in stack.scenes:
        if scene.replays:
            problems.append(f"scene {scene.id!r}: replays in scenes (capability replay-scenes)")
    return problems


def to_v1(stack: StackV2) -> CameraStack:
    """Build the v1 stack the current runtime serves for a v2 document."""
    problems = _v1_problems(stack)
    if problems:
        raise NotServableError(
            "this engine cannot serve yet:\n" + "\n".join(f"  - {p}" for p in problems)
        )
    enabled = {camera.id for camera in stack.cameras if camera.enabled}
    # v1 rejects a group with exactly one enabled camera; v2 keeps it dormant.
    # A group with no enabled camera is valid in v1 and kept, so migration
    # round-trips.
    active = {scene.id for scene in stack.scenes if len(enabled.intersection(scene.cameras)) != 1}
    cameras: list[CameraSpec] = []
    for camera in stack.cameras:
        sensor, stream = camera.sensors[0], camera.streams[0]
        scene = stack.scene_of(camera.id)
        cameras.append(
            CameraSpec(
                name=camera.stream_path(stream),
                source=sensor.source,
                source_timeout=sensor.source_timeout,
                enabled=camera.enabled,
                loop=sensor.loop,
                realtime=sensor.realtime,
                mode=stream.mode,
                start_offset=sensor.start_offset,
                transport=stream.transport,
                audio=stream.audio,
                port=camera.port,
                video=stream.video or VideoSettings(),
                simulation=sensor.simulation,
                sync_group=scene.id if scene is not None and scene.id in active else None,
            )
        )
    replays = [
        ReplaySpec(
            name=replay.effective_path,
            source=replay.source,
            port=replay.port,
            enabled=replay.enabled,
            loop=replay.loop,
            speed=replay.speed,
            rewrite_on_loop=replay.rewrite_on_loop,
            sdp=replay.sdp,
        )
        for replay in stack.replays
    ]
    return CameraStack(
        server=stack.server,
        ingest=stack.ingest,
        control=stack.control,
        cameras=cameras,
        replays=replays,
    )


def dump_v2(stack: StackV2) -> str:
    """Serialise a v2 stack to YAML, omitting defaults for readability."""
    payload = stack.model_dump(mode="json", exclude_defaults=True, exclude_none=True)
    payload = {"version": 2, **payload}
    for key in ("server", "control", "scenes", "replays"):
        if not payload.get(key):
            payload.pop(key, None)
    payload.setdefault("cameras", [])
    return yaml.safe_dump(payload, sort_keys=False, default_flow_style=False)
