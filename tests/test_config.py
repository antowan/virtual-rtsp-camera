"""Tests for configuration models, loading and URL construction."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from vcam.config import (
    CapturePortTaken,
    ConfigError,
    dump_stack,
    find_default_config,
    load_stack,
    parse_stack_text,
    replays_to_cameras,
    save_stack,
)
from vcam.model_v2 import StackV2
from vcam.models import AuthSpec, CameraSpec, CameraStack, ServerSpec, StreamMode


def write_config(tmp_path: Path, payload: dict, name: str = "cameras.yaml") -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["cam 1", "cam/", "/cam", "a//b", "-cam", "", "cam?1"])
def test_invalid_camera_names_rejected(video_file: Path, name: str) -> None:
    with pytest.raises(ValidationError):
        CameraSpec(name=name, source=video_file)


@pytest.mark.parametrize("name", ["cam1", "cam-north", "cam_north", "cam.1", "A1", "gate/main"])
def test_valid_camera_names_accepted(video_file: Path, name: str) -> None:
    assert CameraSpec(name=name, source=video_file).name == name


def test_duplicate_camera_names_on_same_port_rejected(video_file: Path) -> None:
    with pytest.raises(ValidationError, match="duplicate camera path"):
        CameraStack(
            cameras=[
                CameraSpec(name="cam1", source=video_file),
                CameraSpec(name="cam1", source=video_file),
            ]
        )


def test_same_name_on_different_ports_allowed(video_file: Path) -> None:
    stack = CameraStack(
        cameras=[
            CameraSpec(name="cam1", source=video_file),
            CameraSpec(name="cam1", source=video_file, port=8555),
        ]
    )
    assert len(stack.cameras) == 2


@pytest.mark.parametrize("resolution", ["1280", "1280*720", "hd", "1280x"])
def test_invalid_resolution_rejected(resolution: str) -> None:
    with pytest.raises(ValidationError):
        CameraSpec(name="cam1", source=Path("a.mp4"), video={"resolution": resolution})


@pytest.mark.parametrize("bitrate", ["2Mb", "fast", "2 M"])
def test_invalid_bitrate_rejected(bitrate: str) -> None:
    with pytest.raises(ValidationError):
        CameraSpec(name="cam1", source=Path("a.mp4"), video={"bitrate": bitrate})


def test_negative_offset_rejected(video_file: Path) -> None:
    with pytest.raises(ValidationError):
        CameraSpec(name="cam1", source=video_file, start_offset=-1)


def test_unknown_key_rejected(video_file: Path) -> None:
    with pytest.raises(ValidationError):
        CameraSpec(name="cam1", source=video_file, framerate=30)  # type: ignore[call-arg]


@pytest.mark.parametrize("password", ["with space", "with:colon", "with/slash", "tab\there"])
def test_credentials_outside_mediamtx_charset_rejected(password: str) -> None:
    with pytest.raises(ValidationError, match="MediaMTX"):
        AuthSpec(username="reader", password=password)


@pytest.mark.parametrize("password", ["s3cr3t!", "A-b_c.d", "p@ssw0rd#1", "{braces}"])
def test_valid_credentials_accepted(password: str) -> None:
    assert AuthSpec(username="reader", password=password).password == password


def test_invalid_log_level_rejected() -> None:
    with pytest.raises(ValidationError):
        ServerSpec(log_level="verbose")


# ---------------------------------------------------------------------------
# URLs
# ---------------------------------------------------------------------------


def test_cameras_share_one_port_with_distinct_paths(stack: CameraStack) -> None:
    urls = [stack.read_url(camera) for camera in stack.cameras]
    assert urls == [
        "rtsp://127.0.0.1:8554/cam1",
        "rtsp://127.0.0.1:8554/cam2",
    ]


def test_camera_port_override_changes_url(video_file: Path) -> None:
    stack = CameraStack(cameras=[CameraSpec(name="cam1", source=video_file, port=8600)])
    assert stack.read_url(stack.cameras[0]) == "rtsp://127.0.0.1:8600/cam1"


def test_wildcard_bind_address_displays_as_loopback(stack: CameraStack) -> None:
    stack.server.host = "0.0.0.0"
    assert stack.read_url(stack.cameras[0]).startswith("rtsp://127.0.0.1:")


def test_explicit_host_is_used(stack: CameraStack) -> None:
    assert stack.read_url(stack.cameras[0], "10.0.0.5") == "rtsp://10.0.0.5:8554/cam1"


def test_publish_url_is_always_loopback_and_anonymous(stack: CameraStack) -> None:
    stack.server.host = "10.0.0.5"
    stack.server.auth = AuthSpec(username="reader", password="s3cr3t")
    assert stack.publish_url(stack.cameras[0]) == "rtsp://127.0.0.1:8554/cam1"


def test_read_url_embeds_credentials(stack: CameraStack) -> None:
    stack.server.auth = AuthSpec(username="reader", password="p@ss")
    assert stack.read_url(stack.cameras[0]) == "rtsp://reader:p%40ss@127.0.0.1:8554/cam1"


def test_read_url_can_omit_credentials(stack: CameraStack) -> None:
    stack.server.auth = AuthSpec(username="reader", password="p@ss")
    url = stack.read_url(stack.cameras[0], with_credentials=False)
    assert url == "rtsp://127.0.0.1:8554/cam1"


def test_enabled_cameras_filter(video_file: Path) -> None:
    stack = CameraStack(
        cameras=[
            CameraSpec(name="on", source=video_file),
            CameraSpec(name="off", source=video_file, enabled=False),
        ]
    )
    assert [camera.name for camera in stack.enabled_cameras] == ["on"]


# ---------------------------------------------------------------------------
# loading
# ---------------------------------------------------------------------------


def test_load_minimal_config(tmp_path: Path, video_file: Path) -> None:
    path = write_config(tmp_path, {"cameras": [{"name": "cam1", "source": str(video_file)}]})
    stack = load_stack(path)

    assert stack.server.rtsp_port == 8554
    assert stack.cameras[0].mode is StreamMode.AUTO
    assert stack.cameras[0].loop is True


def test_relative_sources_resolve_next_to_the_config(tmp_path: Path) -> None:
    media = tmp_path / "videos"
    media.mkdir()
    (media / "clip.mp4").write_bytes(b"0")
    path = write_config(tmp_path, {"cameras": [{"name": "cam1", "source": "videos/clip.mp4"}]})

    stack = load_stack(path)
    assert stack.cameras[0].source == (media / "clip.mp4").resolve()


def test_legacy_streams_manifest_is_accepted(tmp_path: Path, video_file: Path) -> None:
    path = write_config(
        tmp_path,
        {
            "streams": [
                {"name": "cam-day", "source": str(video_file), "offset_seconds": 12},
                {"name": "cam-night", "source": str(video_file), "enabled": False},
            ]
        },
        name="streams.yaml",
    )
    stack = load_stack(path)

    assert [camera.name for camera in stack.cameras] == ["cam-day", "cam-night"]
    assert stack.cameras[0].start_offset == 12
    assert stack.cameras[1].enabled is False


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_stack(tmp_path / "nope.yaml")


def test_empty_config_raises(tmp_path: Path) -> None:
    path = tmp_path / "cameras.yaml"
    path.write_text("cameras: []\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="no cameras"):
        load_stack(path)


def test_invalid_config_reports_field_path(tmp_path: Path, video_file: Path) -> None:
    path = write_config(
        tmp_path,
        {"cameras": [{"name": "bad name", "source": str(video_file)}]},
    )
    with pytest.raises(ConfigError, match=r"cameras\.0\.name"):
        load_stack(path)


def test_broken_yaml_raises(tmp_path: Path) -> None:
    path = tmp_path / "cameras.yaml"
    path.write_text("cameras: [\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_stack(path)


def test_find_default_config(tmp_path: Path) -> None:
    assert find_default_config(tmp_path) is None
    path = tmp_path / "cameras.yaml"
    path.write_text("cameras: []\n", encoding="utf-8")
    assert find_default_config(tmp_path) == path


# ---------------------------------------------------------------------------
# round trip
# ---------------------------------------------------------------------------


def test_save_and_reload_preserves_settings(tmp_path: Path, video_file: Path) -> None:
    original = CameraStack(
        server=ServerSpec(rtsp_port=9000, auth=AuthSpec(username="reader", password="s3cr3t")),
        cameras=[
            CameraSpec(
                name="cam1",
                source=video_file,
                mode=StreamMode.TRANSCODE,
                start_offset=4,
                port=9001,
                video={"resolution": "640x360", "fps": 10, "bitrate": "600k"},
            )
        ],
    )
    path = tmp_path / "out.yaml"
    save_stack(original, path)
    reloaded = load_stack(path)

    assert reloaded.server.rtsp_port == 9000
    assert reloaded.server.auth is not None
    assert reloaded.server.auth.password == "s3cr3t"
    camera = reloaded.cameras[0]
    assert camera.mode is StreamMode.TRANSCODE
    assert camera.start_offset == 4
    assert camera.port == 9001
    assert camera.video.resolution == "640x360"
    assert camera.video.fps == 10


def test_dump_is_valid_yaml(stack: CameraStack) -> None:
    payload = yaml.safe_load(dump_stack(stack))
    assert [camera["name"] for camera in payload["cameras"]] == ["cam1", "cam2"]


# ---------------------------------------------------------------------------
# vcam config migrate --replays-to-cameras
# ---------------------------------------------------------------------------

REPLAYS = """\
version: 2
# lane cameras
cameras:
  - id: front  # north gate
    sensors: [{id: cam, source: front.mp4}]
    streams: [{name: main, sensor: cam}]
  - id: dock
    sensors: [{id: cam, source: dock.mp4}]
    streams: [{name: main, sensor: cam}]
scenes:
  - id: lane
    cameras: [front]
    replays: [lobby]
replays:
  - id: lobby
    source: media/lobby.pcap
    port: 8600
  - id: dock-8601  # migrated from v1, where a camera was also named dock
    path: dock
    source: media/dock.pcapng
    sdp: media/dock.sdp
    port: 8601
    enabled: false
    speed: 2
"""


def test_replays_become_exact_only_capture_cameras(tmp_path: Path) -> None:
    conversion = replays_to_cameras(REPLAYS, tmp_path / "cameras.yaml")

    assert conversion.cameras == ("lobby", "dock-8601")
    assert "# lane cameras" in conversion.text and "# north gate" in conversion.text
    data = yaml.safe_load(conversion.text)
    assert "replays" not in data and "captures" not in data
    assert data["cameras"][2:] == [
        {
            "id": "lobby",
            "sensors": [{"id": "cam", "source": "media/lobby.pcap"}],
            "streams": [{"name": "main", "sensor": "cam"}],
        },
        {
            "id": "dock-8601",
            "enabled": False,
            "sensors": [
                {
                    "id": "cam",
                    "source": "media/dock.pcapng",
                    "sdp": "media/dock.sdp",
                    "speed": 2,
                }
            ],
            "streams": [{"name": "main", "sensor": "cam"}],
        },
    ]
    assert data["scenes"] == [{"id": "lane", "cameras": ["front", "lobby"]}]

    # The engine serves one program per camera on the capture port, at <id>/main,
    # with sources still beside the config.
    served = parse_stack_text(conversion.text, tmp_path / "cameras.yaml")
    programs = {replay.name: replay for replay in served.replays}
    assert {name: (p.port, p.path) for name, p in programs.items()} == {
        "lobby/cam": (8600, "lobby/main"),
        "dock-8601/cam": (8600, "dock-8601/main"),
    }
    assert programs["lobby/cam"].sync_group == "lane"
    assert programs["dock-8601/cam"].source == tmp_path / "media" / "dock.pcapng"
    assert programs["dock-8601/cam"].sdp == tmp_path / "media" / "dock.sdp"
    assert programs["dock-8601/cam"].speed == 2 and not programs["dock-8601/cam"].enabled


def test_the_conversion_lists_what_changes_for_readers() -> None:
    text = REPLAYS.replace("    speed: 2\n", "    loop: false\n    rewrite_on_loop: false\n")
    changes = {c.subject: c for c in replays_to_cameras(text, None).changes}

    lobby = changes["replay 'lobby'"]
    # The replay held 8600 itself: its readers keep the port and change path.
    assert (lobby.before, lobby.after) == (
        "rtsp://127.0.0.1:8600/lobby",
        "rtsp://127.0.0.1:8600/lobby/main",
    )
    assert lobby.notes == ("stays on the timeline of scene 'lane'",)

    dock = changes["replay 'dock-8601'"]
    assert (dock.before, dock.after) == (
        "rtsp://127.0.0.1:8601/dock",
        "rtsp://127.0.0.1:8600/dock-8601/main",
    )
    assert dock.notes[0].startswith("readers share one timeline")
    assert any("now loops" in note for note in dock.notes)
    assert any("rewrite_on_loop: false is dropped" in note for note in dock.notes)


def test_a_dormant_scene_gives_no_shared_timeline_note() -> None:
    text = REPLAYS.replace("  - id: front  # north gate\n", "  - id: front\n    enabled: false\n")
    lobby = replays_to_cameras(text, None).changes[0]
    assert lobby.notes[0].startswith("readers share one timeline")


@pytest.mark.parametrize(
    ("extra", "holder"),
    [
        ("    port: 8600\n", "camera 'front'"),
        ("server: {api_port: 8600}\n", "server.api_port"),
    ],
)
def test_a_capture_port_taken_by_what_stays_is_refused(extra: str, holder: str) -> None:
    text = (
        "version: 2\n"
        "cameras:\n"
        "  - id: front\n"
        "    sensors: [{id: cam, source: front.mp4}]\n"
        "    streams: [{name: main, sensor: cam}]\n"
        "replays: [{id: lobby, source: lobby.pcap, port: 8555}]\n"
    )
    if extra.startswith("server"):
        text = text.replace("version: 2\n", "version: 2\n" + extra)
    else:
        text = text.replace("    streams:", extra + "    streams:")
    with pytest.raises(CapturePortTaken) as refused:
        replays_to_cameras(text, None)
    assert (refused.value.port, refused.value.holder) == (8600, holder)

    moved = replays_to_cameras(text, None, capture_port=8700)
    data = yaml.safe_load(moved.text)
    assert data["captures"] == {"port": 8700}
    assert list(data).index("captures") < list(data).index("cameras")
    assert moved.changes[0].after.endswith(":8700/lobby/main")


def test_a_new_capture_port_moves_the_existing_capture_cameras() -> None:
    text = (
        "version: 2\n"
        "captures: {port: 8600}  # published by docker run -p\n"
        "cameras:\n"
        "  - id: hall\n"
        "    sensors: [{id: cam, source: hall.pcap}]\n"
        "    streams: [{name: main, sensor: cam}]\n"
        "replays: [{id: lobby, source: lobby.pcap, port: 8555}]\n"
    )
    conversion = replays_to_cameras(text, None, capture_port=8700)
    assert "captures: {port: 8700}  # published by docker run -p" in conversion.text
    hall = conversion.changes[-1]
    assert (hall.subject, hall.before, hall.after) == (
        "camera 'hall'",
        "rtsp://127.0.0.1:8600/hall/main",
        "rtsp://127.0.0.1:8700/hall/main",
    )


def test_an_inline_document_converts_to_a_valid_one() -> None:
    text = (
        "version: 2\n"
        "cameras: []\n"
        "scenes: [{id: pair, replays: [a, b]}]\n"
        "replays: [{id: a, source: a.pcap, port: 8555}, {id: b, source: b.pcap, port: 8556}]\n"
    )
    conversion = replays_to_cameras(text, None)
    stack = StackV2.model_validate(yaml.safe_load(conversion.text))
    assert [camera.id for camera in stack.cameras] == ["a", "b"]
    assert [(s.id, s.cameras, s.replays) for s in stack.scenes] == [("pair", ["a", "b"], [])]
    assert "  - id: a\n" in conversion.text  # block style, not one long inline list


def test_nothing_to_convert_returns_the_document_unchanged() -> None:
    text = "version: 2\ncameras: []\n"
    conversion = replays_to_cameras(text, None)
    assert (conversion.text, conversion.cameras, conversion.changes) == (text, (), ())


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (
            "replays: [{name: a, source: a.pcap, port: 8555}]\n",
            "migrate it with `vcam config migrate` first",
        ),
        ("version: 3\n", "unsupported config version 3"),
        ("version: 2\nreplays: [{id: a, source: a.bin, port: 8555}]\n", ".pcap or .pcapng"),
        ("version: 2\nreplays: [{id: a, port: 8555}]\n", "replays.0.source"),
        (
            "version: 2\n"
            "cameras:\n"
            "  - id: hall\n"
            "    sensors: [{id: cam, source: hall.mp4}]\n"
            "    streams: &main [{name: main, sensor: cam}]\n"
            "  - id: yard\n"
            "    sensors: [{id: cam, source: yard.mp4}]\n"
            "    streams: *main\n"
            "replays: [{id: a, source: a.pcap, port: 8555}]\n",
            "uses YAML aliases",
        ),
        (
            "version: 2\n"
            "cameras:\n"
            "  - id: hall\n"
            "    sensors: [{id: cam, source: hall.pcap}]\n"
            "    streams: [{name: main, sensor: cam, path: a/main}]\n"
            "replays: [{id: a, source: a.pcap, port: 8555}]\n",
            "duplicate stream path",
        ),
    ],
)
def test_conversions_that_are_refused(text: str, message: str) -> None:
    with pytest.raises(ConfigError, match=re.escape(message)):
        replays_to_cameras(text, None)
