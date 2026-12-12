"""Camera model v2 phase 3b: capture replays as scene members (capability replay-scenes)."""

from __future__ import annotations

import time
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from captures import rtp_packet, write_udp_capture
from vcam import assets, replay_source
from vcam.model_v2 import StackV2, migrate_v1, to_v1
from vcam.models import CameraStack
from vcam.reconcile import AdmissionFailed, plan_changes, preflight
from vcam.rtsp_replay import ReplayServer
from vcam.supervisor import Supervisor, build_replay_command
from vcam.synchronized import CopySource


def _capture(path: Path, frames: int) -> Path:
    """One packet per frame at 25 fps, wall clock and RTP clock alike; an IDR first."""
    packets = [
        rtp_packet(
            sequence=1000 + index,
            timestamp=90000 + index * 3600,
            marker=True,
            payload=(b"\x65" if index == 0 else b"\x41") + bytes([index]) * 40,
        )
        for index in range(frames)
    ]
    write_udp_capture(path, packets=packets, interval=0.04)
    return path


def _clip(path: Path, frames: int, rate: int = 25) -> CopySource:
    frame = SimpleNamespace(data=b"x")
    return CopySource(path, Fraction(rate), (frame,) * frames, (0,), 3, "x")  # type: ignore[arg-type]


def _camera(camera_id: str, source: Path) -> dict[str, object]:
    return {
        "id": camera_id,
        "sensors": [{"id": "main", "source": str(source)}],
        "streams": [{"name": "main", "sensor": "main", "path": camera_id}],
    }


def _replay(replay_id: str, port: int, source: Path) -> dict[str, object]:
    return {"id": replay_id, "source": str(source), "port": port}


def _v2(**fields: object) -> StackV2:
    return StackV2.model_validate({"version": 2, **fields})


# -- configuration ----------------------------------------------------------------


def test_scene_replays_play_on_the_scene_clock(tmp_path: Path) -> None:
    stack = _v2(
        cameras=[_camera("front", tmp_path / "front.mp4")],
        replays=[
            _replay("rear", 8601, tmp_path / "lane.pcap"),
            _replay("loose", 8602, tmp_path / "lane.pcap"),
        ],
        scenes=[{"id": "lane", "cameras": ["front"], "replays": ["rear"]}],
    )
    runtime = to_v1(stack)
    # One camera and one replay make an active scene: both play on its clock.
    assert [c.sync_group for c in runtime.cameras] == ["lane"]
    assert {r.name: r.sync_group for r in runtime.replays} == {"rear": "lane", "loose": None}
    # And the scene round-trips through the v1 runtime shape.
    back = migrate_v1(runtime)
    assert [(s.id, s.cameras, s.replays) for s in back.scenes] == [("lane", ["front"], ["rear"])]

    replays_only = _v2(
        replays=[
            _replay("a", 8601, tmp_path / "lane.pcap"),
            _replay("b", 8602, tmp_path / "lane.pcap"),
        ],
        scenes=[{"id": "pair", "replays": ["a", "b"]}],
    )
    assert [r.sync_group for r in to_v1(replays_only).replays] == ["pair", "pair"]
    dormant = _v2(
        replays=[
            _replay("a", 8601, tmp_path / "lane.pcap"),
            {**_replay("b", 8602, tmp_path / "lane.pcap"), "enabled": False},
        ],
        scenes=[{"id": "pair", "replays": ["a", "b"]}],
    )
    assert [r.sync_group for r in to_v1(dormant).replays] == [None, None]


def test_v1_replays_on_a_clock_must_loop_in_real_time(tmp_path: Path) -> None:
    def stack(*replays: dict[str, object]) -> CameraStack:
        return CameraStack.model_validate({"replays": list(replays)})

    pair = [
        {"name": "a", "source": "a.pcap", "port": 8601, "sync_group": "pair"},
        {"name": "b", "source": "b.pcap", "port": 8602, "sync_group": "pair"},
    ]
    assert [r.sync_group for r in stack(*pair).replays] == ["pair", "pair"]
    with pytest.raises(ValidationError, match="at least two enabled cameras or replays"):
        stack(pair[0])
    for field, value in (("speed", 2.0), ("loop", False), ("rewrite_on_loop", False)):
        with pytest.raises(ValidationError, match="speed: 1"):
            stack({**pair[0], field: value}, pair[1])


# -- plans ------------------------------------------------------------------------


def test_replays_join_a_running_scene_and_follow_it_when_it_re_forms(tmp_path: Path) -> None:
    base = {
        "cameras": [
            _camera("front", tmp_path / "front.mp4"),
            _camera("side", tmp_path / "side.mp4"),
        ],
        "replays": [_replay("rear", 8601, tmp_path / "lane.pcap")],
    }
    without = to_v1(_v2(**base, scenes=[{"id": "lane", "cameras": ["front", "side"]}]))
    joined = to_v1(
        _v2(**base, scenes=[{"id": "lane", "cameras": ["front", "side"], "replays": ["rear"]}])
    )
    # A replay joining changes only itself: the scene keeps its epoch.
    plan = plan_changes(without, joined)
    assert plan.replays_updated == ((8601, "rear"),)
    assert plan.reformed == () and plan.restarted == () and not plan.disruptive

    # A camera leaving re-forms the scene, so its replay restarts on the new epoch.
    left = to_v1(
        _v2(
            **{
                **base,
                "cameras": [
                    _camera("front", tmp_path / "front.mp4"),
                    {**_camera("side", tmp_path / "side.mp4"), "enabled": False},
                ],
            },
            scenes=[{"id": "lane", "cameras": ["front", "side"], "replays": ["rear"]}],
        )
    )
    plan = plan_changes(joined, left)
    assert plan.reformed == ("lane",)
    assert plan.replays_restarted == ((8601, "rear"),)
    assert plan.disruptive_reasons == ("sync_group lane re-forms",)
    assert plan.to_dict()["replays"]["restarted"] == [{"port": 8601, "name": "rear"}]


# -- admission --------------------------------------------------------------------


def _replay_scene(tmp_path: Path, lengths: dict[str, int], camera_frames: int | None = None):
    replays = []
    for index, (name, packets) in enumerate(lengths.items()):
        _capture(tmp_path / f"{name}.pcap", packets)
        replays.append(_replay(name, 8601 + index, tmp_path / f"{name}.pcap"))
    cameras = [_camera("front", tmp_path / "front.mp4")] if camera_frames is not None else []
    stack = _v2(
        cameras=cameras,
        replays=replays,
        scenes=[{"id": "lane", "cameras": [c["id"] for c in cameras], "replays": list(lengths)}],
    )
    return to_v1(stack)


def test_scene_members_must_loop_at_one_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 50 packets 40 ms apart loop in two seconds; 51 is one frame longer.
    empty = CameraStack()
    matching = _replay_scene(tmp_path, {"a": 50, "b": 51})
    assert preflight(matching, plan_changes(empty, matching), "ffprobe").loops

    longer = _replay_scene(tmp_path, {"a": 50, "b": 53})
    with pytest.raises(AdmissionFailed) as caught:
        preflight(longer, plan_changes(empty, longer), "ffprobe")
    assert [(r.code, r.replay) for r in caught.value.rejections] == [
        ("loop_period_mismatch", (8602, "b"))
    ]
    assert "within one frame" in caught.value.rejections[0].reason

    # With a camera, its clip sets the length: 50 frames at 25 fps.
    (tmp_path / "front.mp4").touch()
    monkeypatch.setattr("vcam.reconcile.probe", lambda p, **_: SimpleNamespace(codec="h264"))
    clips = {"front.mp4": 50}
    monkeypatch.setattr(
        "vcam.synchronized.admit_source", lambda path: _clip(path, clips[path.name])
    )
    with_camera = _replay_scene(tmp_path, {"a": 50}, camera_frames=50)
    preflight(with_camera, plan_changes(empty, with_camera), "ffprobe")
    clips["front.mp4"] = 75
    with pytest.raises(AdmissionFailed) as caught:
        preflight(with_camera, plan_changes(empty, with_camera), "ffprobe")
    assert [r.code for r in caught.value.rejections] == ["loop_period_mismatch"]


def test_a_scene_replay_needs_two_packets(tmp_path: Path) -> None:
    stack = _replay_scene(tmp_path, {"a": 50, "b": 1})
    with pytest.raises(AdmissionFailed) as caught:
        preflight(stack, plan_changes(CameraStack(), stack), "ffprobe")
    assert [r.code for r in caught.value.rejections] == ["loop_too_short"]


# -- engine -----------------------------------------------------------------------


def test_scene_replays_are_spawned_on_the_scene_timeline(tmp_path: Path) -> None:
    stack = _replay_scene(tmp_path, {"a": 50, "b": 50})
    supervisor = Supervisor(stack, None, work_dir=tmp_path / "runtime", allow_empty=True)
    supervisor.stack = stack
    replay = supervisor._build_replay(stack.replays[0])
    assert "--epoch-ns" not in replay.process.command

    # A scene of replays keeps one epoch and loops at its first capture's length.
    before = time.monotonic_ns()
    epoch, period = supervisor._scene_timeline("lane")
    assert epoch >= before and supervisor._scene_timeline("lane") == (epoch, period)
    assert period == pytest.approx(replay_source.load(tmp_path / "a.pcap").loop_period())
    assert replay.process.before_start is not None
    replay.process.before_start()
    command = replay.process.command
    assert command[command.index("--epoch-ns") + 1] == str(epoch)
    assert float(command[command.index("--loop-period") + 1]) == period

    # A scene with cameras uses their clock, from frame 0 of the running epoch.
    clock = SimpleNamespace(
        name="lane",
        held=False,
        epoch_ns=10**12,
        lead=3,
        members=[SimpleNamespace(source=_clip(tmp_path / "front.mp4", 50))],
    )
    supervisor.sync_groups = [clock]  # type: ignore[list-item]
    assert supervisor._scene_timeline("lane") == (10**12 + 120_000_000, 2.0)
    clock.held = True
    assert supervisor._scene_timeline("lane") is None
    # While the clock is stopped the replay waits, held, instead of failing.
    assert supervisor._start_replay(replay) and replay.process.held
    assert replay.process.process is None


def test_the_replay_command_carries_the_timeline(tmp_path: Path) -> None:
    stack = _replay_scene(tmp_path, {"a": 50, "b": 50})
    command = build_replay_command(stack.replays[0], stack, host="127.0.0.1", timeline=(123, 2.0))
    assert command[command.index("--epoch-ns") + 1] == "123"
    assert command[command.index("--loop-period") + 1] == "2.0"


def test_a_scene_loop_length_replaces_the_capture_s_own(tmp_path: Path) -> None:
    source = replay_source.load(_capture(tmp_path / "a.pcap", 50))
    with (
        ReplayServer(source, host="127.0.0.1", port=0, epoch_ns=0) as own,
        ReplayServer(source, host="127.0.0.1", port=0, epoch_ns=0, loop_period=2.5) as scene,
    ):
        assert own.shared is not None and own.shared.period == pytest.approx(source.loop_period())
        assert scene.shared is not None and scene.shared.period == 2.5
        # The RTP clock follows the scene's loop length, so it never drifts.
        assert {step for _, step in scene.loop_steps} == {round(2.5 * 90000)}
    with pytest.raises(ValueError, match="loop_period"):
        ReplayServer(source, host="127.0.0.1", port=0, loop_period=2.0)


# -- assets -----------------------------------------------------------------------


def test_captures_are_probed_for_scenes(tmp_path: Path) -> None:
    media = tmp_path / "media"
    media.mkdir()
    _capture(media / "lane.pcap", 50)
    _capture(media / "blip.pcap", 1)
    roots = assets.media_roots(["media"], tmp_path)
    result = assets.probe_asset(roots, "media", "lane.pcap", "ffprobe")
    assert result["kind"] == "capture" and result["source"] == "media/lane.pcap"
    assert result["media"]["tracks"] == [
        {"media": "video", "encoding": "H264", "clock_rate": 90000, "packets": 50}
    ]
    assert result["media"]["handshake"] and result["media"]["packets"] == 50
    assert result["scene"]["eligible"] and result["scene"]["keyframes"] == 1
    assert result["scene"]["loop_period"] == pytest.approx(2.0)
    assert result["media"]["frame_interval"] == pytest.approx(0.04)
    short = assets.probe_asset(roots, "media", "blip.pcap", "ffprobe")
    assert short["scene"]["code"] == "loop_too_short" and not short["scene"]["eligible"]


# -- API --------------------------------------------------------------------------

pytest.importorskip("fastapi")


def test_api_puts_replays_in_scenes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_control_v2_writes import _applied, _client, _owner

    for name in ("front.mp4", "side.mp4"):
        (tmp_path / name).touch()
    monkeypatch.setattr("vcam.reconcile.probe", lambda p, **_: SimpleNamespace(codec="h264"))
    monkeypatch.setattr("vcam.synchronized.admit_source", lambda path: _clip(path, 50))
    _capture(tmp_path / "rear.pcap", 50)
    _capture(tmp_path / "long.pcap", 75)
    owner = _owner(
        tmp_path,
        monkeypatch,
        "version: 2\n"
        "control: {enabled: true, port: 0}\n"
        "cameras:\n"
        "  - {id: front, sensors: [{id: main, source: front.mp4}],"
        " streams: [{name: main, sensor: main}]}\n"
        "  - {id: side, sensors: [{id: main, source: side.mp4}],"
        " streams: [{name: main, sensor: main}]}\n"
        "replays:\n"
        "  - {id: rear, source: rear.pcap, port: 8601}\n"
        "  - {id: long, source: long.pcap, port: 8602}\n"
        "scenes:\n"
        "  - {id: lane, cameras: [front, side]}\n",
    )
    with _client(owner) as client:
        assert "replay-scenes" in client.get("status").json()["capabilities"]
        body = {"cameras": ["front", "side"], "replays": ["rear"]}
        _applied(owner, client, client.put("scenes/lane", json=body))
        scene = client.get("scenes/lane").json()["scene"]
        assert scene["replays"] == ["rear"]
        assert [m.get("replay") for m in scene["state"]["members"]][-1] == "rear"
        assert client.get("replays/rear").json()["replay"]["scene"] == "lane"

        # A capture of another length is refused, naming the replay.
        refused = client.put("scenes/lane", json={**body, "replays": ["rear", "long"]})
        assert refused.status_code == 422, refused.json()
        error = refused.json()["error"]
        assert error["code"] == "admission_failed"
        assert error["details"]["reasons"] == [
            {
                "replay": "long",
                "code": "loop_period_mismatch",
                "message": "scene members need the same loop length, within one frame; "
                "trim captures recorded together to the same time window",
            }
        ]


def test_api_asks_before_a_camera_edit_restarts_a_scene_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    from rich.console import Console

    from test_control_v2_writes import _applied, _client, _owner
    from vcam.control_cli_plan import print_plan_v2

    for name in ("front.mp4", "front2.mp4"):
        (tmp_path / name).touch()
    monkeypatch.setattr("vcam.reconcile.probe", lambda p, **_: SimpleNamespace(codec="h264"))
    monkeypatch.setattr("vcam.synchronized.admit_source", lambda path: _clip(path, 50))
    _capture(tmp_path / "rear.pcap", 50)
    owner = _owner(
        tmp_path,
        monkeypatch,
        "version: 2\n"
        "control: {enabled: true, port: 0}\n"
        "cameras:\n"
        "  - {id: front, sensors: [{id: main, source: front.mp4}],"
        " streams: [{name: main, sensor: main}]}\n"
        "replays: [{id: rear, source: rear.pcap, port: 8601}]\n"
        "scenes: [{id: lane, cameras: [front], replays: [rear]}]\n",
    )
    body = {"sensors": [{"id": "main", "source": "front2.mp4"}]}
    with _client(owner) as client:
        # Editing the scene's camera re-forms the scene, which restarts its
        # replay: the change does not edit the replay, so it needs confirming.
        refused = client.patch("cameras/front", json=body)
        assert refused.status_code == 409, refused.json()
        error = refused.json()["error"]
        assert error["code"] == "disruption_required"
        plan = error["details"]["plan"]
        assert plan["cameras"] == [{"id": "front", "effect": "restart"}]
        assert plan["replays"] == [
            {"id": "rear", "effect": "restart", "reason": "scene lane re-forms"}
        ]
        assert plan["disruptive"] and plan["reasons"] == ["scene lane re-forms"]

        out = io.StringIO()
        print_plan_v2(plan, Console(file=out, width=80))
        assert out.getvalue().splitlines() == [
            "  restart  camera front",
            "           stream main: clock",
            "  reform   scene lane",
            "  restart  replay rear (scene lane re-forms)",
            "disruptive: scene lane re-forms",
        ]

        confirmed = client.patch("cameras/front", json=body, params={"allow_disruption": True})
        _applied(owner, client, confirmed)
        assert "front2.mp4" in owner.config_path.read_text()
