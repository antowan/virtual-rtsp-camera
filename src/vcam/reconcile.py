"""Classify the difference between the running stack and a desired one.

A camera is identified by its effective RTSP port and name, so the same name
on two ports is two cameras, and moving a camera to another port is a removal
plus an addition.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .errors import ProbeError, SupervisorError, VcamError
from .mediamtx import _port_is_free
from .models import CameraSpec, CameraStack
from .probe import MediaInfo, probe
from .synchronized import CopySource

CameraKey = tuple[int, str]


def camera_key(stack: CameraStack, camera: CameraSpec) -> CameraKey:
    return (stack.effective_port(camera), camera.name)


def enabled_by_key(stack: CameraStack) -> dict[CameraKey, CameraSpec]:
    return {camera_key(stack, camera): camera for camera in stack.enabled_cameras}


@dataclass(frozen=True)
class ChangePlan:
    """What applying a desired stack does to the running one.

    Changes are scoped: ``added``/``removed``/``updated`` cameras and replays
    restart alone, and a clock (``sync_group``) with a changed member re-forms
    on a new epoch, restarting its unchanged members (``restarted``) with it.
    A shared sensor restarts its unchanged streams (``restarted``) too: one
    ffmpeg publishes them all. Everything else keeps playing.
    ``engine_reasons`` lists changes only a full engine restart applies;
    ``disruptive_reasons`` lists every reason a change restarts more than it
    edits; ``restart_required`` lists settings only a new ``vcam run`` picks up.
    """

    added: tuple[CameraKey, ...] = ()
    removed: tuple[CameraKey, ...] = ()
    updated: tuple[CameraKey, ...] = ()
    disruptive_reasons: tuple[str, ...] = ()
    restart_required: tuple[str, ...] = ()
    engine_reasons: tuple[str, ...] = ()
    reformed: tuple[str, ...] = ()
    restarted: tuple[CameraKey, ...] = ()
    replays_added: tuple[CameraKey, ...] = ()
    replays_removed: tuple[CameraKey, ...] = ()
    replays_updated: tuple[CameraKey, ...] = ()

    @property
    def disruptive(self) -> bool:
        return bool(self.disruptive_reasons)

    @property
    def full(self) -> bool:
        """True when only an engine restart applies the change."""
        return bool(self.engine_reasons)

    @property
    def empty(self) -> bool:
        return not (
            self.added
            or self.removed
            or self.updated
            or self.disruptive_reasons
            or self.replays_added
            or self.replays_removed
            or self.replays_updated
        )

    def to_dict(self) -> dict[str, Any]:
        def refs(keys: tuple[CameraKey, ...]) -> list[dict[str, Any]]:
            return [{"port": port, "name": name} for port, name in keys]

        return {
            "added": refs(self.added),
            "removed": refs(self.removed),
            "updated": refs(self.updated),
            "disruptive": self.disruptive,
            "disruptive_reasons": list(self.disruptive_reasons),
            "restart_required": list(self.restart_required),
            "engine_restart": self.full,
            "reformed_sync_groups": list(self.reformed),
            "restarted": refs(self.restarted),
            "replays": {
                "added": refs(self.replays_added),
                "removed": refs(self.replays_removed),
                "updated": refs(self.replays_updated),
            },
        }


def file_stamp(path: Path) -> tuple[int, int, int, int]:
    if not path.is_file():
        raise SupervisorError("media source must be a readable regular file")
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def check_listeners(target: CameraStack, owned: set[int], control_port: int | None) -> None:
    ports = {target.effective_port(c): target.server.host for c in target.enabled_cameras}
    ports.update({r.port: target.server.host for r in target.enabled_replays})
    if target.ingest:
        ports[target.ingest.rtsp_port] = target.ingest.host
    for port, host in ports.items():
        # On BSD, probing a wildcard alone can miss an existing loopback bind.
        # Our local publishers must also be able to reach this listener on loopback.
        hosts: tuple[str, ...] = (host, "127.0.0.1") if host in {"", "0.0.0.0"} else (host,)
        if host == "::":
            hosts = (host, "::1", "127.0.0.1")
        if port == control_port or (
            port not in owned and not all(_port_is_free(port, host=h) for h in hosts)
        ):
            raise SupervisorError(f"RTSP listener port {port} is unavailable")


@dataclass
class MediaAdmission:
    stamps: dict[Path, tuple[int, int, int, int]] = field(default_factory=dict)
    media: dict[Path, MediaInfo] = field(default_factory=dict)
    synchronized: dict[Path, CopySource] = field(default_factory=dict)


@dataclass(frozen=True)
class Rejection:
    """Why admission refused one publisher (``camera``) or one replay.

    ``reason`` is safe to show API clients: it names no path or credential.
    """

    code: str
    reason: str
    camera: CameraKey | None = None
    replay: CameraKey | None = None


class AdmissionFailed(SupervisorError):
    def __init__(self, rejections: list[Rejection]) -> None:
        self.rejections = tuple(rejections)
        super().__init__("; ".join(r.reason for r in rejections))


def preflight(target: CameraStack, plan: ChangePlan, ffprobe: str) -> MediaAdmission:
    """Admit changed media before committing or interrupting a running publisher.

    Every source is checked; :class:`AdmissionFailed` lists all rejections.
    """
    from .replay_source import load
    from .synchronized import SourceRejected, admit_source, compatible_sources

    changed = set(plan.added + plan.updated + plan.restarted)
    groups: dict[str, list[tuple[CameraKey, CopySource]]] = {}
    admission = MediaAdmission()
    rejections: list[Rejection] = []
    refused: dict[Path, Rejection] = {}
    for camera in target.enabled_cameras:
        key = camera_key(target, camera)
        if not plan.full and key not in changed:
            continue
        if not isinstance(camera.source, Path):
            continue  # An offline live source can be admitted and retried later.
        path = camera.source
        try:
            if path in refused:
                raise SourceRejected(refused[path].code, refused[path].reason)
            if path not in admission.stamps:
                try:
                    stamp = file_stamp(path)
                    info = probe(path, ffprobe=ffprobe, timeout=20)
                except (SupervisorError, ProbeError, OSError) as exc:
                    raise SourceRejected("unreadable_source", "cannot read the source") from exc
                if not info.codec:
                    raise SourceRejected("video_track_count", "the source has no video track")
                admission.stamps[path] = stamp
                admission.media[path] = info
            if camera.sync_group:
                if path not in admission.synchronized:
                    admission.synchronized[path] = admit_source(path)
                groups.setdefault(camera.sync_group, []).append((key, admission.synchronized[path]))
        except SourceRejected as exc:
            rejection = Rejection(exc.code, exc.reason, camera=key)
            refused.setdefault(path, rejection)
            rejections.append(rejection)
    for members in groups.values():
        try:
            compatible_sources([source for _, source in members])
        except SourceRejected as exc:
            first = members[0][1]
            attribute = {"fps_mismatch": "rate", "frame_count_mismatch": "frames"}.get(exc.code)
            rejections += [
                Rejection(exc.code, exc.reason, camera=key)
                for key, source in members
                if attribute is None or getattr(source, attribute) != getattr(first, attribute)
            ]
    replays = set(plan.replays_added + plan.replays_updated)
    for replay in target.enabled_replays:
        if plan.full or (replay.port, replay.name) in replays:
            try:
                if replay.source not in admission.stamps:
                    admission.stamps[replay.source] = file_stamp(replay.source)
                if replay.sdp and replay.sdp not in admission.stamps:
                    admission.stamps[replay.sdp] = file_stamp(replay.sdp)
                load(replay.source, sdp_override=replay.sdp)
            except (VcamError, OSError, ValueError):
                rejections.append(
                    Rejection(
                        "unreadable_source",
                        "cannot read the capture",
                        replay=(replay.port, replay.name),
                    )
                )
    if rejections:
        raise AdmissionFailed(rejections)
    return admission


def _dump(model: Any) -> Any:
    return model.model_dump(mode="json") if model is not None else None


def plan_changes(current: CameraStack, target: CameraStack) -> ChangePlan:
    engine: list[str] = []
    restart: list[str] = []
    if _dump(current.server) != _dump(target.server):
        engine.append("server settings changed")
    if current.server.ntp_server != target.server.ntp_server:
        restart.append("clock configuration takes effect on the next `vcam run`")
    if _dump(current.ingest) != _dump(target.ingest):
        engine.append("ingest settings changed")
    # Media roots are read on each /assets request; they need no restart.
    if current.control.model_dump(mode="json", exclude={"media_roots"}) != (
        target.control.model_dump(mode="json", exclude={"media_roots"})
    ):
        restart.append("control settings take effect on the next `vcam run`")

    before = enabled_by_key(current)
    after = enabled_by_key(target)
    old_replays = {(r.port, r.name): r for r in current.enabled_replays}
    new_replays = {(r.port, r.name): r for r in target.enabled_replays}
    return scope(
        ChangePlan(
            added=tuple(key for key in after if key not in before),
            removed=tuple(key for key in before if key not in after),
            updated=tuple(
                key for key in after if key in before and _dump(before[key]) != _dump(after[key])
            ),
            restart_required=tuple(restart),
            engine_reasons=tuple(engine),
            replays_added=tuple(key for key in new_replays if key not in old_replays),
            replays_removed=tuple(key for key in old_replays if key not in new_replays),
            replays_updated=tuple(
                key
                for key in new_replays
                if key in old_replays and _dump(old_replays[key]) != _dump(new_replays[key])
            ),
        ),
        current,
        target,
    )


def scope(plan: ChangePlan, current: CameraStack, target: CameraStack) -> ChangePlan:
    """Fill in the clocks ``plan`` re-forms and the unchanged cameras restarting with them.

    A clock re-forms when a camera joins, leaves or changes on it: every
    member restarts behind one barrier on a new epoch. A shared sensor whose
    streams change restarts all of its streams, which belong to one v2 camera
    the change edits, so they are not a disruptive reason.
    """
    before = enabled_by_key(current)
    after = enabled_by_key(target)
    changed = {*plan.added, *plan.removed, *plan.updated}
    touched = [
        camera
        for key in changed
        for camera in (before.get(key), after.get(key))
        if camera is not None
    ]
    reformed = sorted({c.sync_group for c in touched if c.sync_group is not None})
    sensors = {c.sensor for c in touched if c.sensor is not None}
    restarted = tuple(
        key
        for key, camera in after.items()
        if key not in changed and (camera.sync_group in reformed or camera.sensor in sensors)
    )
    bystanders = sorted(
        {g for key in restarted if (g := after[key].sync_group) is not None}, key=str
    )
    reasons = (*plan.engine_reasons, *(f"sync_group {group} re-forms" for group in bystanders))
    return replace(
        plan, reformed=tuple(reformed), restarted=restarted, disruptive_reasons=tuple(reasons)
    )
