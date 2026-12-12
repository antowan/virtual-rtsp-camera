"""Tests for the v2 camera model, its loader and v1 conversion."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from vcam.config import ConfigError, load_stack, parse_stack_text
from vcam.model_v2 import NotServableError, StackV2, migrate_v1, to_v1
from vcam.models import CameraSpec, CameraStack, ReplaySpec, StreamMode


def v2(**fields: object) -> StackV2:
    return StackV2.model_validate({"version": 2, **fields})


def camera(camera_id: str, source: str = "a.mp4", **fields: object) -> dict[str, object]:
    return {
        "id": camera_id,
        "sensors": [{"id": "cam", "source": source}],
        "streams": [{"name": "main", "sensor": "cam"}],
        **fields,
    }


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------


def test_doc_example_validates() -> None:
    stack = v2(
        cameras=[
            {
                "id": "gate",
                "name": "North gate",
                "sensors": [
                    {"id": "visible", "source": "media/gate-rgb.mp4"},
                    {"id": "thermal", "source": "media/gate-ir.mp4"},
                ],
                "streams": [
                    {"name": "main", "sensor": "visible"},
                    {"name": "sub", "sensor": "visible", "source": "media/gate-rgb-640.mp4"},
                    {"name": "main-ir", "sensor": "thermal"},
                ],
            },
            camera("door"),
        ],
        scenes=[{"id": "entrance", "cameras": ["gate", "door"]}],
        replays=[{"id": "cam1-capture", "source": "captures/cam1.pcapng", "port": 8600}],
    )
    gate = stack.cameras[0]
    assert [gate.stream_path(s) for s in gate.streams] == ["gate/main", "gate/sub", "gate/main-ir"]
    assert stack.scene_of("door") is stack.scenes[0]


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"streams": [{"name": "main", "sensor": "nope"}]}, "unknown sensor"),
        (
            {
                "sensors": [{"id": "cam", "source": "a.mp4"}, {"id": "cam", "source": "b.mp4"}],
            },
            "sensor ids must be unique",
        ),
        (
            {
                "streams": [
                    {"name": "main", "sensor": "cam"},
                    {"name": "main", "sensor": "cam"},
                ]
            },
            "stream names must be unique",
        ),
        (
            {
                "sensors": [
                    {"id": "cam", "source": "a.mp4"},
                    {"id": "ir", "source": "rtsp://192.0.2.1/ir"},
                ]
            },
            "all files or all live",
        ),
        ({"streams": [{"name": "main", "sensor": "cam", "path": "/bad"}]}, "ID segments"),
    ],
)
def test_camera_rejects_inconsistent_parts(fields: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        v2(cameras=[camera("cam1", **fields)])


def test_ids_share_one_namespace() -> None:
    with pytest.raises(ValidationError, match="must be unique"):
        v2(
            cameras=[camera("lobby")],
            replays=[{"id": "lobby", "source": "c.pcap", "port": 8600}],
        )


def test_stream_paths_unique_per_port() -> None:
    clash = {"streams": [{"name": "main", "sensor": "cam", "path": "shared"}]}
    with pytest.raises(ValidationError, match="duplicate stream path"):
        v2(cameras=[camera("a", **clash), camera("b", **clash)])
    v2(cameras=[camera("a", **clash), camera("b", port=8555, **clash)])


def test_member_belongs_to_one_scene() -> None:
    with pytest.raises(ValidationError, match="at most one scene"):
        v2(
            cameras=[camera("a"), camera("b"), camera("c")],
            scenes=[{"id": "s1", "cameras": ["a", "b"]}, {"id": "s2", "cameras": ["a", "c"]}],
        )


@pytest.mark.parametrize(
    ("cameras", "message"),
    [
        ([camera("a", source="rtsp://192.0.2.1/x")], "live camera"),
        ([camera("a", sync_sensors=False)], "sync_sensors: false"),
        ([], "unknown camera"),
    ],
)
def test_scene_rejects_unsuitable_cameras(cameras: list[object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        v2(cameras=cameras, scenes=[{"id": "s", "cameras": ["a"]}])


def test_scene_replay_must_loop_at_normal_speed() -> None:
    with pytest.raises(ValidationError, match="speed: 1"):
        v2(
            replays=[{"id": "r", "source": "c.pcap", "port": 8600, "speed": 2}],
            scenes=[{"id": "s", "replays": ["r"]}],
        )


# ---------------------------------------------------------------------------
# v1 -> v2 migration
# ---------------------------------------------------------------------------


def test_migration_keeps_urls_and_settings(video_file: Path) -> None:
    v1 = CameraStack(
        cameras=[
            CameraSpec(name="lobby", source=video_file, start_offset=3, audio=True),
            CameraSpec(name="lobby", source=video_file, port=8555),
            CameraSpec(name="dock", source="rtsp://192.0.2.10/stream1"),
        ],
        replays=[ReplaySpec(name="dock", source=video_file, port=8600)],
    )
    migrated = migrate_v1(v1)

    assert [c.id for c in migrated.cameras] == ["lobby", "lobby-8555", "dock"]
    assert [r.id for r in migrated.replays] == ["dock-8600"]
    lobby = migrated.cameras[0]
    assert lobby.sensors[0].start_offset == 3
    assert lobby.streams[0].audio is True
    assert lobby.stream_path(lobby.streams[0]) == "lobby"
    assert to_v1(migrated).model_dump() == v1.model_dump()


def test_migration_turns_sync_groups_into_scenes(video_file: Path) -> None:
    v1 = CameraStack(
        cameras=[
            CameraSpec(name="scene", source=video_file, sync_group="scene"),
            CameraSpec(name="rear", source=video_file, sync_group="scene"),
        ]
    )
    migrated = migrate_v1(v1)
    # The scene keeps the group's name; the camera keeps its URL under a new ID.
    assert [(s.id, s.cameras) for s in migrated.scenes] == [("scene", ["scene-8554", "rear"])]
    assert [c.stream_path(c.streams[0]) for c in migrated.cameras] == ["scene", "rear"]
    assert to_v1(migrated).model_dump() == v1.model_dump()


# ---------------------------------------------------------------------------
# v2 -> v1 runtime conversion
# ---------------------------------------------------------------------------


def test_dormant_scene_runs_unsynchronized() -> None:
    def flat(camera_id: str, **fields: object) -> dict[str, object]:
        streams = [{"name": "main", "sensor": "cam", "path": camera_id}]
        return camera(camera_id, streams=streams, **fields)

    stack = v2(
        cameras=[flat("a"), flat("b", enabled=False)],
        scenes=[{"id": "s", "cameras": ["a", "b"]}],
    )
    assert all(c.sync_group is None for c in to_v1(stack).cameras)


GATE = {
    "id": "gate",
    "sensors": [
        {"id": "visible", "source": "rgb.mp4"},
        {"id": "thermal", "source": "ir.mp4"},
    ],
    "streams": [
        {"name": "main", "sensor": "visible"},
        {"name": "sub", "sensor": "visible", "source": "rgb-640.mp4"},
        {"name": "main-ir", "sensor": "thermal"},
    ],
}


def publishers(stack: StackV2) -> dict[str, tuple[str, str | None]]:
    return {c.name: (Path(c.source).name, c.sync_group) for c in to_v1(stack).cameras}


def test_runtime_runs_one_publisher_per_stream_on_the_camera_clock() -> None:
    stack = v2(cameras=[GATE])
    assert stack.clock_of(stack.cameras[0]) == "camera"
    assert publishers(stack) == {
        "gate/main": ("rgb.mp4", "gate"),
        "gate/sub": ("rgb-640.mp4", "gate"),
        "gate/main-ir": ("ir.mp4", "gate"),
    }


def test_active_scene_merges_camera_clocks() -> None:
    stack = v2(cameras=[GATE, camera("door")], scenes=[{"id": "lane", "cameras": ["gate", "door"]}])
    assert {group for _, group in publishers(stack).values()} == {"lane"}
    assert stack.clock_of(stack.cameras[1]) == "scene"


def test_dormant_scene_member_keeps_its_camera_clock() -> None:
    stack = v2(
        cameras=[GATE, camera("door", enabled=False)],
        scenes=[{"id": "lane", "cameras": ["gate", "door"]}],
    )
    assert publishers(stack)["gate/main"] == ("rgb.mp4", "gate")
    assert stack.clock_of(stack.cameras[0]) == "camera"


def test_single_source_camera_runs_independent_streams() -> None:
    sub = {"name": "sub", "sensor": "cam", "video": {"resolution": "640x360"}}
    stack = v2(cameras=[camera("lobby", streams=[{"name": "main", "sensor": "cam"}, sub])])
    runtime = to_v1(stack).cameras
    assert [(c.name, c.sync_group) for c in runtime] == [("lobby/main", None), ("lobby/sub", None)]
    assert runtime[1].video.resolution == "640x360"
    assert stack.clock_of(stack.cameras[0]) == "none"


@pytest.mark.parametrize(
    ("source", "stream", "mode"),
    [
        # `video` settings ask for a re-encode, as a clock renders and a capture derives.
        ("a.mp4", {"video": {"resolution": "640x360"}}, StreamMode.TRANSCODE),
        ("rtsp://192.0.2.1/stream1", {"video": {"bitrate": "800k"}}, StreamMode.TRANSCODE),
        # Without them, `auto` still picks copy or transcode from the source.
        ("a.mp4", {}, StreamMode.AUTO),
        # Settings that only repeat the defaults ask for nothing, as on a clock.
        ("a.mp4", {"video": {}}, StreamMode.AUTO),
        # A mode the stream names is kept.
        ("a.mp4", {"mode": "copy", "video": {"resolution": "640x360"}}, StreamMode.COPY),
    ],
)
def test_video_settings_make_an_auto_stream_transcode_without_a_clock(
    source: str, stream: dict[str, object], mode: StreamMode
) -> None:
    streams = [{"name": "main", "sensor": "cam", **stream}]
    stack = v2(cameras=[camera("lobby", source, streams=streams)])
    assert stack.clock_of(stack.cameras[0]) == "none"
    assert to_v1(stack).cameras[0].mode is mode


def test_a_stream_on_a_clock_keeps_its_mode_since_the_clock_renders_it() -> None:
    sub = {"name": "small", "sensor": "visible", "video": {"resolution": "640x360"}}
    gate = {**GATE, "streams": [*GATE["streams"], sub]}
    runtime = {c.name: c for c in to_v1(v2(cameras=[gate])).cameras}
    assert runtime["gate/small"].sync_group == "gate"
    assert runtime["gate/small"].mode is StreamMode.AUTO


def test_sync_sensors_false_runs_every_stream_independently() -> None:
    sensors = [{"id": "rgb", "source": "a.mp4"}, {"id": "ir", "source": "b.mp4", "start_offset": 3}]
    streams = [
        {"name": "rgb", "sensor": "rgb", "mode": "transcode", "video": {"fps": 10}},
        {"name": "ir", "sensor": "ir", "audio": True},
    ]
    stack = v2(cameras=[camera("pair", sensors=sensors, streams=streams, sync_sensors=False)])
    assert all(group is None for _, group in publishers(stack).values())
    assert stack.clock_of(stack.cameras[0]) == "none"


def media_paths(stack: StackV2) -> dict[str, str]:
    return {
        camera.stream_path(stream): stack.media_path(camera, stream)
        for camera in stack.cameras
        for stream in camera.streams
    }


def test_a_stream_names_the_media_path_that_serves_it() -> None:
    sub = {"name": "sub", "sensor": "cam", "video": {"resolution": "640x360"}}
    capture = {
        "id": "dock",
        "sensors": [{"id": "cam", "source": "/media/dock.pcap"}],
        "streams": [{"name": "main", "sensor": "cam"}, sub],
    }
    stack = v2(
        cameras=[
            GATE,
            camera("lobby", streams=[{"name": "main", "sensor": "cam"}, sub]),
            camera("door"),
            camera("yard"),
            camera("relay", "rtsp://192.0.2.1/stream1"),
            capture,
        ],
        scenes=[{"id": "lane", "cameras": ["door", "yard"]}],
    )
    assert media_paths(stack) == {
        # A camera clock and a scene clock publish through the clock's publishers.
        "gate/main": "clock",
        "gate/sub": "clock",
        "gate/main-ir": "clock",
        "door/main": "clock",
        "yard/main": "clock",
        # Without a clock, ffmpeg publishes, transcoded or not, file or live.
        "lobby/main": "ffmpeg",
        "lobby/sub": "ffmpeg",
        "relay/main": "ffmpeg",
        # The exact stream is the capture server's; a derived one is ffmpeg's.
        "dock/main": "capture",
        "dock/sub": "ffmpeg",
    }


def test_a_dormant_scene_leaves_its_members_off_a_clock() -> None:
    stack = v2(
        cameras=[camera("door"), camera("yard", enabled=False)],
        scenes=[{"id": "lane", "cameras": ["door", "yard"]}],
    )
    assert media_paths(stack) == {"door/main": "ffmpeg", "yard/main": "ffmpeg"}


def test_a_setting_a_clock_refuses_points_at_the_media_paths() -> None:
    sensors = [{"id": "rgb", "source": "a.mp4"}, {"id": "ir", "source": "b.mp4"}]
    streams = [{"name": "rgb", "sensor": "rgb", "audio": True}, {"name": "ir", "sensor": "ir"}]
    with pytest.raises(ValidationError, match=r"cannot use audio.*see Media paths in docs/camera"):
        v2(cameras=[camera("pair", sensors=sensors, streams=streams)])
    # A member of a dormant scene keeps the clock's rules, and the refusal says why.
    with pytest.raises(ValidationError, match=r"is in scene 'lane', whose clock cannot use audio"):
        v2(
            cameras=[
                camera("door", streams=[{"name": "main", "sensor": "cam", "audio": True}]),
                camera("yard", enabled=False),
            ],
            scenes=[{"id": "lane", "cameras": ["door", "yard"]}],
        )


def test_live_camera_relays_upstream_renditions() -> None:
    streams = [
        {"name": "main", "sensor": "cam"},
        {"name": "sub", "sensor": "cam", "source": "rtsp://192.0.2.1/stream2"},
    ]
    stack = v2(cameras=[camera("door", source="rtsp://192.0.2.1/stream1", streams=streams)])
    runtime = to_v1(stack).cameras
    assert [str(c.source) for c in runtime] == [
        "rtsp://192.0.2.1/stream1",
        "rtsp://192.0.2.1/stream2",
    ]
    assert all(c.sync_group is None for c in runtime)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"video": {"fps": 10}}, "video fps"),
        ({"video": {"codec": "h265"}}, "codec h265"),
        ({"audio": True}, "audio"),
        ({"transport": "udp"}, "transport udp"),
    ],
)
def test_clock_refuses_what_it_cannot_render(change: dict[str, object], message: str) -> None:
    gate = {**GATE, "streams": [{**GATE["streams"][0], **change}, *GATE["streams"][1:]]}
    with pytest.raises(ValidationError, match=f"{message}.*sync_sensors: false"):
        v2(cameras=[gate])


def test_clock_rejects_timing_effects() -> None:
    sensors = [{**GATE["sensors"][0], "simulation": {"mode": "stutter"}}, GATE["sensors"][1]]
    with pytest.raises(ValidationError, match="simulation stutter"):
        v2(cameras=[{**GATE, "sensors": sensors}])


def test_clock_renders_transcoded_streams_and_effects() -> None:
    sensors = [{**GATE["sensors"][0], "simulation": {"mode": "noise"}}, GATE["sensors"][1]]
    sub = {"name": "low", "sensor": "visible", "mode": "transcode"}
    sub["video"] = {"resolution": "640x360", "bitrate": "800k"}
    gate = {**GATE, "sensors": sensors, "streams": [*GATE["streams"], sub]}
    runtime = {c.name: c for c in to_v1(v2(cameras=[gate])).cameras}
    rendered = runtime["gate/low"]
    assert rendered.sync_group == GATE["id"]
    assert rendered.video.resolution == "640x360"
    assert rendered.simulation.mode.value == "noise"


def test_scene_member_refuses_what_it_cannot_render() -> None:
    sub = {"name": "sub", "sensor": "cam", "video": {"fps": 10}}
    door = camera("door", streams=[{"name": "main", "sensor": "cam"}, sub])
    with pytest.raises(ValidationError, match="video fps") as caught:
        v2(cameras=[door, camera("lobby")], scenes=[{"id": "s", "cameras": ["door", "lobby"]}])
    assert "sync_sensors" not in str(caught.value)


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        (
            {
                "sync_sensors": False,
                "streams": [{"name": "main", "sensor": "cam", "source": "b.mp4"}],
            },
            "needs the camera clock",
        ),
        (
            {"streams": [{"name": "main", "sensor": "cam", "source": "rtsp://192.0.2.1/x"}]},
            "must be a file",
        ),
        (
            {
                "sensors": [{"id": "cam", "source": "rtsp://192.0.2.1/x"}],
                "streams": [{"name": "main", "sensor": "cam", "source": "b.mp4"}],
            },
            "must be an upstream URL",
        ),
    ],
)
def test_rendition_sources(fields: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        v2(cameras=[camera("a", **fields)])


def test_clocked_paths_unique_across_ports() -> None:
    other = {**GATE, "id": "gate2", "port": 8555}
    with pytest.raises(ValidationError, match="unique across ports"):
        v2(
            cameras=[
                {**GATE, "streams": [{**s, "path": f"x/{s['name']}"} for s in GATE["streams"]]},
                {**other, "streams": [{**s, "path": f"x/{s['name']}"} for s in GATE["streams"]]},
            ]
        )


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        (
            {"replays": [{"id": "r", "source": "c.pcap", "port": 8600, "path": "a/b"}]},
            "multi-segment path 'a/b'",
        ),
    ],
)
def test_runtime_rejects_what_the_engine_cannot_serve(
    fields: dict[str, object], message: str
) -> None:
    with pytest.raises(NotServableError, match=message):
        to_v1(v2(**fields))


def test_loader_reads_version_2(tmp_path: Path, video_file: Path) -> None:
    path = tmp_path / "cameras.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "cameras": [
                    {
                        "id": "lobby",
                        "sensors": [{"id": "cam", "source": video_file.name}],
                        "streams": [{"name": "main", "sensor": "cam", "path": "lobby"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / video_file.name).write_bytes(video_file.read_bytes())
    stack = load_stack(path)
    assert [c.name for c in stack.cameras] == ["lobby"]
    assert stack.cameras[0].source == (tmp_path / video_file.name).resolve()


def test_loader_explains_unservable_v2() -> None:
    replay = {"id": "r", "source": "c.pcap", "port": 8600, "path": "a/b"}
    text = yaml.safe_dump({"version": 2, "replays": [replay]})
    with pytest.raises(ConfigError, match="cannot serve yet"):
        parse_stack_text(text, None)


def test_version_1_names_stay_one_segment() -> None:
    text = yaml.safe_dump({"cameras": [{"name": "a/b", "source": "a.mp4"}]})
    with pytest.raises(ConfigError, match="one path segment"):
        parse_stack_text(text, None)


@pytest.mark.parametrize("version", [1, 3])
def test_loader_version_field(version: int, video_file: Path) -> None:
    text = yaml.safe_dump(
        {"version": version, "cameras": [{"name": "a", "source": str(video_file)}]}
    )
    if version == 1:
        assert parse_stack_text(text, None).cameras[0].name == "a"
    else:
        with pytest.raises(ConfigError, match="unsupported config version"):
            parse_stack_text(text, None)


def test_all_disabled_group_round_trips(video_file: Path) -> None:
    v1 = CameraStack(
        cameras=[
            CameraSpec(name="a", source=video_file, sync_group="g", enabled=False),
            CameraSpec(name="b", source=video_file, sync_group="g", enabled=False),
        ]
    )
    assert to_v1(migrate_v1(v1)).model_dump() == v1.model_dump()


@pytest.mark.parametrize(
    ("enabled", "streams", "expected"),
    [
        (False, ["running"], "disabled"),
        (True, ["running", "running"], "running"),
        (True, ["running", "failed"], "degraded"),
        (True, ["failed", "starting"], "failed"),
        (True, ["waiting-for-source"], "starting"),
        (True, ["stopped", "suspended"], "stopped"),
        (True, [], "unknown"),
    ],
)
def test_camera_status_first_match_wins(enabled: bool, streams: list[str], expected: str) -> None:
    from vcam.control_v2 import camera_status

    assert camera_status(enabled, streams) == expected


def test_v2_view_of_a_v1_stack_maps_runtime_state(video_file: Path) -> None:
    from vcam.control_v2 import V2Views

    target = CameraStack(cameras=[CameraSpec(name="lobby", source=video_file)])
    snapshot = {
        "engine": "running",
        "cameras": [{"port": 8554, "name": "lobby", "state": "publishing", "mode": "copy"}],
    }
    view = V2Views(migrate_v1(target), target, snapshot).cameras()[0]
    assert view["id"] == "lobby"
    assert view["state"]["status"] == "running"
    assert view["state"]["streams"][0]["effective_mode"] == "copy"
    assert view["state"]["streams"][0]["url"] == "rtsp://127.0.0.1:8554/lobby"
