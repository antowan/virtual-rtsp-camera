"""Capture cameras: a network capture as a sensor source (docs/capture-cameras.md)."""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from captures import rtp_series, write_udp_capture
from test_rtsp_replay import RtspClient
from vcam import replay_source
from vcam.capture_server import CaptureServer, read_json, spec_hash, write_json
from vcam.control_v2 import V2Views, admission_reasons, impact
from vcam.model_v2 import StackV2, to_v1
from vcam.models import AuthSpec, CameraStack, ReplaySpec, ServerSpec, StreamMode
from vcam.reconcile import ChangePlan, Rejection, plan_changes
from vcam.rtsp_messages import RtspMessage
from vcam.rtsp_replay import Program, ReplayServer, Route, _Connection
from vcam.supervisor import CaptureHost, CaptureProgram, ManagedProcess, Supervisor


def stack(*cameras: dict[str, Any], **extra: Any) -> StackV2:
    return StackV2.model_validate({"version": 2, "cameras": list(cameras), **extra})


def capture(camera_id: str = "lobby", *streams: dict[str, Any], **sensor: Any) -> dict[str, Any]:
    return {
        "id": camera_id,
        "sensors": [{"id": "cam", "source": f"/media/{camera_id}.pcap", **sensor}],
        "streams": list(streams) or [{"name": "main", "sensor": "cam"}],
    }


SUB = {"name": "sub", "sensor": "cam", "video": {"resolution": "640x360"}}


# -- schema --------------------------------------------------------------------


def test_the_source_decides_the_sensor_kind() -> None:
    doc = stack(
        capture("lobby"),
        {
            "id": "gate",
            "sensors": [{"id": "cam", "source": "/media/gate.mp4"}],
            "streams": [{"name": "main", "sensor": "cam"}],
        },
        {
            "id": "door",
            "sensors": [{"id": "cam", "source": "rtsp://10.0.0.5/live"}],
            "streams": [{"name": "main", "sensor": "cam"}],
        },
    )
    assert [camera.kind for camera in doc.cameras] == ["capture", "file", "live"]
    assert stack(capture("lobby", sdp="/media/x.sdp")).cameras[0].sensors[0].kind == "capture"
    pcapng = {"id": "cam", "source": "/media/a.PCAPNG"}
    assert stack({**capture(), "sensors": [pcapng]}).cameras[0].kind == "capture"


def test_capture_fields_are_for_captures_only() -> None:
    with pytest.raises(ValidationError, match="sdp and speed are for capture sources only"):
        stack(
            {
                "id": "gate",
                "sensors": [{"id": "cam", "source": "/media/gate.mp4", "speed": 2}],
                "streams": [{"name": "main", "sensor": "cam"}],
            }
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [("loop", False), ("realtime", False), ("start_offset", 2.0), ("source_timeout", 9.0)],
)
def test_a_capture_always_loops_in_real_time(field: str, value: Any) -> None:
    with pytest.raises(ValidationError, match="always loops in real time"):
        stack(capture(**{field: value}))


def test_a_capture_sensor_accepts_the_defaults_a_client_reads_back() -> None:
    doc = stack(capture(loop=True, realtime=True, start_offset=0, source_timeout=5.0))
    assert doc.cameras[0].kind == "capture"


def test_a_capture_camera_cannot_mix_sensor_kinds() -> None:
    camera = capture()
    camera["sensors"].append({"id": "ir", "source": "/media/ir.mp4"})
    with pytest.raises(ValidationError, match="sensors must all be captures"):
        stack(camera)


def test_exact_and_derived_streams() -> None:
    doc = stack(capture("lobby", {"name": "main", "sensor": "cam"}, SUB), captures={"port": 8700})
    camera = doc.cameras[0]
    main, sub = camera.streams
    assert camera.is_exact(main) and not camera.is_exact(sub)
    assert camera.derived_streams() == [sub]
    assert doc.stream_port(camera, main) == 8700
    assert doc.stream_port(camera, sub) == 8554


def test_effects_make_every_stream_derived() -> None:
    doc = stack(capture("lobby", simulation={"mode": "noise"}))
    camera = doc.cameras[0]
    assert not camera.is_exact(camera.streams[0])
    assert doc.stream_port(camera, camera.streams[0]) == 8554


def test_only_an_exact_only_capture_may_change_speed() -> None:
    assert stack(capture("lobby", speed=2)).cameras[0].sensors[0].speed == 2
    with pytest.raises(ValidationError, match="need speed: 1"):
        stack(capture("lobby", {"name": "main", "sensor": "cam"}, SUB, speed=2))


def test_a_capture_sensor_has_one_exact_stream() -> None:
    with pytest.raises(ValidationError, match="more than one exact stream"):
        stack(
            capture("lobby", {"name": "main", "sensor": "cam"}, {"name": "copy", "sensor": "cam"})
        )


@pytest.mark.parametrize(
    ("stream", "message"),
    [
        ({"name": "main", "sensor": "cam", "source": "/media/b.pcap"}, "cannot set source"),
        (
            {"name": "main", "sensor": "cam", "mode": "copy", "video": {"resolution": "640x360"}},
            "copy is the exact capture",
        ),
        ({"name": "main", "sensor": "cam", "audio": True}, "cannot set audio or transport"),
        ({"name": "main", "sensor": "cam", "transport": "udp"}, "cannot set audio or transport"),
    ],
)
def test_stream_rules_of_capture_cameras(stream: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        stack(capture("lobby", stream))


def test_exact_streams_share_the_capture_port_by_path() -> None:
    doc = stack(capture("lobby"), capture("door"))
    assert {doc.stream_port(c, c.streams[0]) for c in doc.cameras} == {8600}
    with pytest.raises(ValidationError, match="duplicate stream path"):
        stack(
            capture("lobby", {"name": "main", "sensor": "cam", "path": "x/main"}),
            capture("door", {"name": "main", "sensor": "cam", "path": "x/main"}),
        )


def test_an_exact_path_may_repeat_a_path_on_the_camera_port() -> None:
    stack(
        capture("lobby", {"name": "main", "sensor": "cam", "path": "same"}),
        {
            "id": "gate",
            "sensors": [{"id": "cam", "source": "/media/gate.mp4"}],
            "streams": [{"name": "main", "sensor": "cam", "path": "same"}],
        },
    )


@pytest.mark.parametrize(
    ("extra", "taken"),
    [
        ({"captures": {"port": 8554}}, "camera .lobby."),
        ({"captures": {"port": 9997}}, "server.api_port"),
        ({"replays": [{"id": "r", "source": "/m/r.pcap", "port": 8600}]}, "replay 'r'"),
    ],
)
def test_the_capture_port_is_its_own(extra: dict[str, Any], taken: str) -> None:
    with pytest.raises(ValidationError, match=f"captures.port .* {taken}"):
        stack(capture(), **extra)


def test_the_capture_port_is_free_while_no_capture_camera_needs_it() -> None:
    stack(replays=[{"id": "r", "source": "/m/r.pcap", "port": 8600}])


def test_scenes_take_capture_cameras_with_exact_streams_only() -> None:
    stack(capture("lobby"), capture("door"), scenes=[{"id": "s", "cameras": ["lobby", "door"]}])
    with pytest.raises(ValidationError, match="re-encoded streams, which cannot join a scene"):
        stack(
            capture("lobby", {"name": "main", "sensor": "cam"}, SUB),
            capture("door"),
            scenes=[{"id": "s", "cameras": ["lobby", "door"]}],
        )
    with pytest.raises(ValidationError, match="must keep speed: 1"):
        stack(
            capture("lobby", speed=2),
            capture("door"),
            scenes=[{"id": "s", "cameras": ["lobby", "door"]}],
        )


# -- runtime stack ---------------------------------------------------------------


def test_to_v1_makes_one_program_per_sensor_and_one_relay_per_derived_stream() -> None:
    auth = {"username": "viewer", "password": "secret"}
    doc = stack(
        {
            **capture(
                "lobby",
                {"name": "main", "sensor": "cam"},
                SUB,
                {"name": "low", "sensor": "cam", "video": {"resolution": "320x180"}},
                speed=1,
            ),
            "auth": auth,
            "port": 8555,
        }
    )
    runtime = to_v1(doc)
    (program,) = runtime.replays
    assert program.capture and program.name == "lobby/cam"
    assert (program.port, program.path, program.internal) == (8600, "lobby/main", True)
    assert program.auth == AuthSpec(**auth)
    assert program.internal_path == "_vcam/lobby/cam"
    assert [c.name for c in runtime.cameras] == ["lobby/sub", "lobby/low"]
    for relay in runtime.cameras:
        assert relay.source == "rtsp://127.0.0.1:8600/_vcam/lobby/cam"
        assert relay.mode is StreamMode.TRANSCODE
        assert relay.port == 8555 and relay.auth == AuthSpec(**auth)
        # Two derived streams of one sensor share one ffmpeg reading the capture once.
        assert relay.sensor == "lobby/cam"


def test_an_exact_only_camera_needs_no_internal_path() -> None:
    (program,) = to_v1(stack(capture())).replays
    assert (program.path, program.internal) == ("lobby/main", False)
    assert to_v1(stack(capture())).cameras == []


def test_capture_programs_follow_their_scene() -> None:
    doc = stack(
        capture("lobby"), capture("door"), scenes=[{"id": "s", "cameras": ["lobby", "door"]}]
    )
    assert {r.sync_group for r in to_v1(doc).replays} == {"s"}


def test_programs_share_one_port_but_not_with_other_replays() -> None:
    program = {"source": "/m/a.pcap", "port": 8600, "capture": True}
    CameraStack(
        replays=[
            ReplaySpec(name="a/cam", path="a/main", **program),
            ReplaySpec(name="b/cam", path="b/main", **program),
        ]
    )
    with pytest.raises(ValidationError, match="claimed by"):
        CameraStack(
            replays=[
                ReplaySpec(name="a/cam", path="a/main", **program),
                ReplaySpec(name="r", source=Path("/m/r.pcap"), port=8600),
            ]
        )
    with pytest.raises(ValidationError, match="not a valid RTSP path segment"):
        ReplaySpec(name="a/b", source=Path("/m/r.pcap"), port=8601)


def test_a_capture_program_change_is_planned_as_a_replay_update() -> None:
    before = to_v1(stack(capture()))
    after = to_v1(stack(capture("lobby", speed=2)))
    plan = plan_changes(before, after)
    assert plan.replays_updated == ((8600, "lobby/cam"),)
    assert not (plan.added or plan.removed or plan.updated)


# -- capture server ----------------------------------------------------------------


@pytest.fixture
def capture_file(tmp_path: Path) -> Path:
    path = tmp_path / "cam.pcap"
    write_udp_capture(path, packets=rtp_series(6), interval=0.01)
    return path


@pytest.fixture
def server() -> Any:
    server = ReplayServer(host="127.0.0.1", port=0)
    server.start()
    yield server
    server.shutdown()


def program(path: Path, name: str, *routes: Route) -> Program:
    return Program(replay_source.load(path), name=name, routes=routes, epoch_ns=0)


def test_one_listener_serves_several_programs_by_path(server: Any, capture_file: Path) -> None:
    server.add_program(program(capture_file, "lobby/cam", Route.build("lobby/main")))
    server.add_program(program(capture_file, "door/cam", Route.build("door/main")))
    for path in ("lobby/main", "door/main"):
        client = RtspClient("127.0.0.1", server.port, path)
        try:
            response = client.request("DESCRIBE")
            assert response.status == 200
            assert response.headers["content-base"] == f"{client.url}/"
            assert (
                client.request(
                    "SETUP", f"{client.url}/trackID=0", Transport="RTP/AVP/TCP;interleaved=0-1"
                ).status
                == 200
            )
            assert client.request("PLAY").status == 200
            assert client.interleaved(2)
        finally:
            client.close()
    client = RtspClient("127.0.0.1", server.port, "lobby")
    try:
        # Exact paths: a prefix of a path is not the path.
        assert client.request("DESCRIBE").status == 404
    finally:
        client.close()


def test_routes_have_their_own_credentials(server: Any, capture_file: Path) -> None:
    server.add_program(
        program(capture_file, "lobby/cam", Route.build("lobby/main", "viewer", "secret"))
    )
    anonymous = RtspClient("127.0.0.1", server.port, "lobby/main")
    allowed = RtspClient("127.0.0.1", server.port, "lobby/main", "viewer:secret")
    try:
        assert anonymous.request("DESCRIBE").status == 401
        assert allowed.request("DESCRIBE").status == 200
    finally:
        anonymous.close()
        allowed.close()


def test_internal_routes_answer_loopback_readers_only(capture_file: Path) -> None:
    server = ReplayServer(host="127.0.0.1", port=0)
    try:
        route = Route.build("_vcam/lobby/cam", loopback_only=True)
        server.add_program(program(capture_file, "lobby/cam", route))
        uri = f"rtsp://host:{server.port}/_vcam/lobby/cam"
        message = RtspMessage(f"DESCRIBE {uri} RTSP/1.0", {"cseq": "1"})
        for peer, status in (("10.0.0.9:5555", b"404"), ("127.0.0.1:5555", b"200")):
            left, right = socket.socketpair()
            try:
                response, _ = server.handle_message(_Connection(left, server, peer), message)
                assert response.split(b" ", 2)[1] == status
            finally:
                left.close()
                right.close()
    finally:
        server.shutdown()


def test_removing_a_program_disconnects_only_its_readers(server: Any, capture_file: Path) -> None:
    server.add_program(program(capture_file, "lobby/cam", Route.build("lobby/main")))
    server.add_program(program(capture_file, "door/cam", Route.build("door/main")))
    readers = {}
    for path in ("lobby/main", "door/main"):
        client = RtspClient("127.0.0.1", server.port, path)
        client.request("DESCRIBE")
        client.request("SETUP", f"{client.url}/trackID=0", Transport="RTP/AVP/TCP;interleaved=0-1")
        client.request("PLAY")
        client.interleaved(1)
        readers[path] = client
    try:
        server.remove_program("lobby/cam")
        assert server.readers("door/cam") == 1
        assert readers["door/main"].interleaved(1)
        with pytest.raises((AssertionError, OSError)):
            while True:
                readers["lobby/main"].interleaved(1)
    finally:
        for client in readers.values():
            client.close()


def test_a_new_route_list_keeps_the_timeline_and_its_readers(
    server: Any, capture_file: Path
) -> None:
    first = program(capture_file, "lobby/cam", Route.build("lobby/main"))
    server.add_program(first)
    client = RtspClient("127.0.0.1", server.port, "lobby/main")
    try:
        client.request("DESCRIBE")
        client.request("SETUP", f"{client.url}/trackID=0", Transport="RTP/AVP/TCP;interleaved=0-1")
        client.request("PLAY")
        client.interleaved(1)
        internal = Route.build("_vcam/lobby/cam", loopback_only=True)
        server.add_program(
            Program(first.source, name="lobby/cam", routes=(*first.routes, internal), epoch_ns=0)
        )
        assert server.readers("lobby/cam") == 1
        assert client.interleaved(1)
    finally:
        client.close()


def test_new_credentials_disconnect_the_readers_of_their_route(
    server: Any, capture_file: Path
) -> None:
    first = program(capture_file, "lobby/cam", Route.build("lobby/main"))
    server.add_program(first)
    client = RtspClient("127.0.0.1", server.port, "lobby/main")
    try:
        client.request("DESCRIBE")
        client.request("SETUP", f"{client.url}/trackID=0", Transport="RTP/AVP/TCP;interleaved=0-1")
        client.request("PLAY")
        client.interleaved(1)
        locked = Route.build("lobby/main", "user", "secret")
        server.add_program(Program(first.source, name="lobby/cam", routes=(locked,), epoch_ns=0))
        deadline = time.monotonic() + 5
        while server.readers("lobby/cam") and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.readers("lobby/cam") == 0
    finally:
        client.close()


def test_the_capture_server_follows_its_programs_file(tmp_path: Path, capture_file: Path) -> None:
    programs, status = tmp_path / "programs.json", tmp_path / "status.json"
    replay = ReplayServer(host="127.0.0.1", port=0)
    host = CaptureServer(replay, programs, status)
    spec = {"name": "lobby/cam", "source": str(capture_file), "routes": [{"path": "lobby/main"}]}
    broken = {"name": "door/cam", "source": str(tmp_path / "missing.pcap"), "routes": []}
    try:
        write_json(programs, {"programs": [spec, broken]})
        assert host.reload()
        assert not host.reload(), "an unchanged file is not applied twice"
        host.write_status()
        report = read_json(status)
        assert report is not None
        assert report["programs"]["lobby/cam"] == {
            "status": "running",
            "spec": spec_hash(spec),
            "readers": 0,
            "late_packets": 0,
        }
        assert report["programs"]["door/cam"]["status"] == "failed"
        assert oct(programs.stat().st_mode & 0o777) == "0o600"

        timeline = replay.programs["lobby/cam"]
        write_json(programs, {"programs": [{**spec, "routes": [{"path": "lobby/main2"}]}]})
        assert host.reload()
        assert replay.programs["lobby/cam"].source is timeline.source, "routes alone: same capture"
        assert set(replay.programs) == {"lobby/cam"}

        write_json(programs, {"programs": []})
        assert host.reload()
        assert replay.programs == {}
    finally:
        replay.shutdown()


def test_the_capture_server_runs_until_stopped(tmp_path: Path, capture_file: Path) -> None:
    programs = tmp_path / "programs.json"
    write_json(
        programs,
        {
            "programs": [
                {"name": "a/cam", "source": str(capture_file), "routes": [{"path": "a/main"}]}
            ]
        },
    )
    replay = ReplayServer(host="127.0.0.1", port=0)
    stop = threading.Event()
    thread = threading.Thread(target=CaptureServer(replay, programs, None).run, args=(stop,))
    thread.start()
    try:
        client = RtspClient("127.0.0.1", replay.port, "a/main")
        try:
            # Programs load before the listener answers: no 404 at startup.
            assert client.request("DESCRIBE").status == 200
        finally:
            client.close()
    finally:
        stop.set()
        thread.join(timeout=5)
    assert not thread.is_alive()


# -- supervisor ----------------------------------------------------------------


class _Up:
    pid = 4242

    def poll(self) -> None:
        return None


def test_the_host_reports_a_program_once_its_spec_is_applied(tmp_path: Path) -> None:
    process = ManagedProcess(name="capture", command=["true"], kind="server")
    process.process = _Up()  # type: ignore[assignment]
    host = CaptureHost(8600, process, tmp_path / "p.json", tmp_path / "s.json")
    spec = {"name": "a/cam", "source": "/m/a.pcap", "routes": []}
    host.put("a/cam", spec)
    assert json.loads(host.programs_file.read_text()) == {"programs": [spec]}
    assert host.status("a/cam") is None, "nothing reported yet"
    write_json(
        host.status_file,
        {"pid": 4242, "programs": {"a/cam": {"status": "running", "spec": "stale"}}},
    )
    assert host.status("a/cam") is None, "the server still plays the previous spec"
    write_json(
        host.status_file,
        {"pid": 4242, "programs": {"a/cam": {"status": "running", "spec": spec_hash(spec)}}},
    )
    assert host.status("a/cam") == {"status": "running", "spec": spec_hash(spec)}
    host.drop("a/cam")
    assert json.loads(host.programs_file.read_text()) == {"programs": []}


def test_the_capture_server_runs_from_the_engines_own_install(
    tmp_path: Path, capture_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale `vcam` earlier on PATH (an old global install) is never launched."""
    stale = tmp_path / "bin"
    stale.mkdir()
    called = tmp_path / "stale-vcam-called"
    fake = stale / "vcam"
    fake.write_text(
        f"#!/bin/sh\ntouch {shlex.quote(str(called))}\necho 'No such command' >&2\nexit 2\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stale}{os.pathsep}{os.environ.get('PATH', '')}")
    assert shutil.which("vcam") == str(fake)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    stack = CameraStack(server=ServerSpec(host="127.0.0.1"))
    runtime = Supervisor(stack, None, work_dir=tmp_path / "runtime", allow_empty=True)
    host = runtime._capture_host(port)
    spec = {"name": "lobby/cam", "source": str(capture_file), "routes": [{"path": "lobby/main"}]}
    try:
        host.put("lobby/cam", spec)
        host.wait_applied({"lobby/cam"}, timeout=20, stop=threading.Event())
        assert not called.exists(), "the supervisor ran the vcam found on PATH"
        assert host.status("lobby/cam") == {
            "status": "running",
            "spec": spec_hash(spec),
            "readers": 0,
            "late_packets": 0,
        }
    finally:
        host.process.stop()


@pytest.mark.parametrize(
    ("reported", "logged"),
    [
        ({"status": "running"}, "lobby/cam: ready at rtsp://127.0.0.1:{port}/lobby/main"),
        (
            {"status": "failed", "error": "No module named 'scapy'"},
            "lobby/cam: capture failed: No module named 'scapy'",
        ),
        ({"status": "failed"}, "lobby/cam: capture failed: see the capture server log above"),
    ],
)
def test_the_supervisor_logs_a_capture_as_its_server_reports_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, reported: dict[str, Any], logged: str
) -> None:
    # The capture server's port opens whether or not it could serve a program.
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        source = tmp_path / "lobby.pcap"
        source.write_bytes(b"")
        doc = stack(
            capture("lobby", source=str(source)),
            server={"host": "127.0.0.1"},
            captures={"port": port},
        )
        supervisor = Supervisor(to_v1(doc), mediamtx_binary=None, work_dir=tmp_path / "work")
        supervisor.prepare()
        (replay,) = supervisor.replays
        program = replay.process
        assert isinstance(program, CaptureProgram) and program.host is not None
        host = program.host
        host.process.process = _Up()  # type: ignore[assignment]
        program.start()
        status = {**reported, "spec": spec_hash(host.programs["lobby/cam"])}
        write_json(host.status_file, {"pid": 4242, "programs": {"lobby/cam": status}})
        with caplog.at_level(logging.INFO, logger="vcam"):
            supervisor._verify_replays(timeout=2)
    assert logged.format(port=port) in caplog.text
    if reported["status"] == "failed":
        assert "ready at" not in caplog.text
        assert program.report() == {"state": "failed", "last_error": reported.get("error")}


# -- API views -------------------------------------------------------------------


def test_views_report_exact_streams_on_the_capture_port() -> None:
    doc = stack(capture("lobby", {"name": "main", "sensor": "cam"}, SUB))
    snapshot = {
        "engine": "running",
        "cameras": [{"port": 8554, "name": "lobby/sub", "state": "running", "mode": "transcode"}],
        "replays": [
            {
                "port": 8600,
                "name": "lobby/cam",
                "state": "running",
                "capture": True,
                "readers": 2,
                "late_packets": 3,
            }
        ],
    }
    views = V2Views(doc, to_v1(doc), snapshot, host="cams.local")
    camera = views.camera(doc.cameras[0])
    assert camera["sensors"][0]["kind"] == "capture"
    assert camera["sensors"][0]["speed"] == 1.0
    main, sub = camera["streams"]
    assert (main["port"], main["exact"]) == (8600, True)
    assert (sub["port"], sub["exact"]) == (8554, False)
    states = camera["state"]["streams"]
    assert states[0]["url"] == "rtsp://cams.local:8600/lobby/main"
    assert (states[0]["status"], states[0]["effective_mode"], states[0]["readers"]) == (
        "running",
        "exact",
        2,
    )
    assert states[1]["url"] == "rtsp://cams.local:8554/lobby/sub"
    assert camera["state"]["status"] == "running"
    assert [link["url"] for link in views.urls(False)] == [
        "rtsp://cams.local:8600/lobby/main",
        "rtsp://cams.local:8554/lobby/sub",
    ]


def test_a_file_sensor_reads_as_before() -> None:
    doc = stack(
        {
            "id": "gate",
            "sensors": [{"id": "cam", "source": "/media/gate.mp4"}],
            "streams": [{"name": "main", "sensor": "cam"}],
        }
    )
    sensor = V2Views(doc, to_v1(doc), {}).camera(doc.cameras[0])["sensors"][0]
    assert "speed" not in sensor and "sdp" not in sensor


def test_impact_restarts_a_capture_camera_whose_program_changes() -> None:
    before, after = stack(capture()), stack(capture("lobby", speed=2))
    plan = plan_changes(to_v1(before), to_v1(after))
    report = impact(before, after, plan, ports=(8554, 8554))
    assert report["cameras"] == [{"id": "lobby", "effect": "restart"}]
    assert report["replays"] == []
    assert not report["disruptive"]


def test_admission_names_the_capture_camera() -> None:
    doc = stack(capture())
    rejection = Rejection(
        "unreadable_source", "cannot read the capture", replay=(8600, "lobby/cam")
    )
    assert admission_reasons((rejection,), doc, 8554) == [
        {
            "camera": "lobby",
            "sensor": "cam",
            "stream": "main",
            "code": "unreadable_source",
            "message": "cannot read the capture",
        }
    ]


def test_capture_cameras_are_offered_as_a_capability() -> None:
    from vcam.control_v2 import CAPABILITIES

    assert "capture-cameras" in CAPABILITIES
    assert ChangePlan().empty
