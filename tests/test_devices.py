"""Device cameras: ``device://`` sensors, the host's backends and ``GET /devices``."""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from vcam import devices
from vcam.config import parse_stack_text
from vcam.devices import (
    V4L2,
    AVFoundation,
    Device,
    DeviceError,
    DeviceFormat,
    Devices,
    PatternBackend,
    choose_format,
    format_problem,
    has_input,
    parse_avfoundation_devices,
    parse_avfoundation_modes,
    parse_v4l2_formats,
    stream_video,
)
from vcam.errors import ConfigError
from vcam.ffmpeg import build_sensor_command, effective_mode
from vcam.model_v2 import InputSpec, StackV2, to_v1
from vcam.models import CameraSpec, SensorFormat, StreamMode, VideoSettings
from vcam.processes import DevicePublisher
from vcam.reconcile import AdmissionFailed, ChangePlan, preflight

LISTING = """\
[AVFoundation indev @ 0x1] AVFoundation video devices:
[AVFoundation indev @ 0x1] [0] MacBook Pro Camera  [uid:6C707041-05AC-0011-0008-000000000001]
[AVFoundation indev @ 0x1] [1] Desk View Camera [uid:6C707041-05AC-0011-0008-000000000002]
[AVFoundation indev @ 0x1] [2] USB Camera
[AVFoundation indev @ 0x1] [3] Capture screen 0
[AVFoundation indev @ 0x1] AVFoundation audio devices:
[AVFoundation indev @ 0x1] [0] MacBook Pro Microphone  [uid:BuiltInMicrophoneDevice]
Error opening input file .
"""

MODES = """\
[in#0 @ 0x9b8c14000] Selected video size (1x1) is not supported by the device.
[in#0 @ 0x9b8c14000] Supported modes:
[in#0 @ 0x9b8c14000]   640x480@[15.000000 30.000000]fps
[in#0 @ 0x9b8c14000]   1280x720@[15.000000 30.000000]fps
[in#0 @ 0x9b8c14000]   1760x1328@[15.000000 30.000000]fps
[in#0 @ 0x9b8c14000]   1920x1080@[15.000000 30.000000]fps
[in#0 @ 0x9b8c14000]   1080x1920@[15.000000 30.000000]fps
"""

V4L2_FORMATS = """\
[video4linux2,v4l2 @ 0x5] Compressed:  mjpeg : Motion-JPEG : 640x480 1280x720 1920x1080
[video4linux2,v4l2 @ 0x5] Raw       :  yuyv422 : YUYV 4:2:2 : 640x480 1280x720
"""

DEVICES_ON = """\
version: 2
devices: {enabled: true}
cameras:
  - id: desk
    sensors:
      - id: cam
        source: device://test-pattern
        format: {resolution: 1280x720, fps: 30}
    streams:
      - {name: main, sensor: cam}
      - {name: sub, sensor: cam, video: {resolution: 640x360, bitrate: 800k}}
"""


class FakeRun:
    """Answers ffmpeg by what it is asked: devices, a listing, a probe."""

    def __init__(self, listing: str = LISTING, modes: str = MODES, inputs: str = "") -> None:
        self.listing, self.modes, self.inputs = listing, modes, inputs
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if "-devices" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=self.inputs, stderr="")
        text = self.listing if "-list_devices" in argv else self.modes
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr=text)


class FakeBackend:
    """A host whose cameras the test sets."""

    name = "fake"

    def __init__(self, *found: Device, formats: list[DeviceFormat] | None = None) -> None:
        self.found = list(found)
        self.formats = formats if formats is not None else [DeviceFormat(1280, 720, 15, 30)]
        self.probes = 0
        self.listings = 0

    def list_devices(self) -> list[Device]:
        self.listings += 1
        return list(self.found)

    def probe(self, device: Device) -> list[DeviceFormat]:
        self.probes += 1
        return list(self.formats)

    def input_args(self, device: Device, fmt: SensorFormat) -> list[str]:
        return ["-f", "fake", "-i", device.locator]


CAMERA = Device("6C707041-0001", "MacBook Pro Camera", "0")
USB = Device("usb-cam", "USB Camera", "1")


@pytest.fixture
def host() -> Iterator[FakeBackend]:
    backend = FakeBackend(CAMERA, USB)
    before = devices.current()
    devices.use(Devices(backend))
    try:
        yield backend
    finally:
        devices.use(before)


@pytest.fixture
def pattern() -> Iterator[Devices]:
    before = devices.current()
    made = Devices(PatternBackend())
    devices.use(made)
    try:
        yield made
    finally:
        devices.use(before)


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------


def test_avfoundation_lists_cameras_without_screens_or_microphones() -> None:
    found = parse_avfoundation_devices(LISTING)
    assert [(d.id, d.name, d.locator) for d in found] == [
        ("6C707041-05AC-0011-0008-000000000001", "MacBook Pro Camera", "0"),
        ("6C707041-05AC-0011-0008-000000000002", "Desk View Camera", "1"),
        ("usb-camera", "USB Camera", "2"),
    ]
    assert found[0].source == "device://6C707041-05AC-0011-0008-000000000001"


def test_avfoundation_reads_the_modes_an_unsupported_size_prints() -> None:
    modes = parse_avfoundation_modes(MODES)
    assert [m.resolution for m in modes] == [
        "640x480",
        "1280x720",
        "1760x1328",
        "1920x1080",
        "1080x1920",
    ]
    assert (modes[0].min_fps, modes[0].max_fps) == (15.0, 30.0)


def test_avfoundation_commands_never_turn_a_camera_on_to_list_or_probe() -> None:
    run = FakeRun()
    backend = AVFoundation("ffmpeg", run)
    camera = backend.list_devices()[0]
    assert backend.probe(camera)[1].resolution == "1280x720"
    listing, probe = run.calls
    assert listing[-4:] == ["-list_devices", "true", "-i", ""]
    assert probe[-4:] == ["-video_size", "1x1", "-i", "0:none"]


def test_avfoundation_always_sets_a_rate() -> None:
    backend = AVFoundation("ffmpeg", FakeRun())
    assert backend.input_args(CAMERA, SensorFormat()) == [
        "-f", "avfoundation", "-framerate", "30", "-i", "0:none",
    ]  # fmt: skip
    args = backend.input_args(
        CAMERA, SensorFormat(resolution="1280x720", fps=15, pixel_format="nv12")
    )
    assert args == [
        "-f", "avfoundation", "-framerate", "15", "-video_size", "1280x720",
        "-pixel_format", "nv12", "-i", "0:none",
    ]  # fmt: skip


def test_v4l2_keeps_capture_nodes_and_names_them_by_id(tmp_path: Path) -> None:
    sysfs, by_id, dev = tmp_path / "sys", tmp_path / "by-id", tmp_path / "dev"
    for node, name, index in (("video0", "HD Webcam", "0"), ("video1", "HD Webcam", "1"),
                              ("video2", "Capture Card", "0")):  # fmt: skip
        (sysfs / node).mkdir(parents=True)
        (sysfs / node / "name").write_text(name + "\n")
        (sysfs / node / "index").write_text(index + "\n")
    dev.mkdir()
    for node in ("video0", "video1", "video2"):
        (dev / node).touch()
    by_id.mkdir()
    (by_id / "usb-046d_HD_Webcam_ABC-video-index0").symlink_to(dev / "video0")
    captures = {"video0": True, "video1": False, "video2": None}
    backend = V4L2(
        "ffmpeg", FakeRun(), sysfs=sysfs, by_id=by_id, dev=dev,
        capture=lambda node: captures[node.name],
    )  # fmt: skip
    found = backend.list_devices()
    assert [(d.id, d.name, Path(d.locator).name) for d in found] == [
        ("usb-046d_HD_Webcam_ABC-video-index0", "HD Webcam", "video0"),
        ("capture-card", "Capture Card", "video2"),  # index 0, so a capture node
    ]


def test_v4l2_formats_group_pixel_formats_by_size() -> None:
    formats = {f.resolution: f.pixel_formats for f in parse_v4l2_formats(V4L2_FORMATS)}
    assert formats == {
        "640x480": ("mjpeg", "yuyv422"),
        "1280x720": ("mjpeg", "yuyv422"),
        "1920x1080": ("mjpeg",),
    }
    assert V4L2().input_args(USB, SensorFormat(resolution="640x480", pixel_format="mjpeg")) == [
        "-f", "v4l2", "-video_size", "640x480", "-input_format", "mjpeg", "-i", "1",
    ]  # fmt: skip


def test_the_device_input_is_read_from_ffmpegs_device_list() -> None:
    listing = " D. = Demuxing supported\n ---\n D  avfoundation    AVFoundation input device\n"
    assert has_input("ffmpeg", AVFoundation(), FakeRun(inputs=listing))
    assert not has_input("ffmpeg", V4L2(), FakeRun(inputs=listing))
    assert has_input("ffmpeg", V4L2(), FakeRun(inputs=" DE video4linux2,v4l2 Video4Linux2\n"))
    assert has_input("ffmpeg", PatternBackend(), FakeRun())


def test_the_test_backend_reads_a_paced_pattern() -> None:
    backend = PatternBackend()
    (device,) = backend.list_devices()
    assert device.source == "device://test-pattern"
    assert backend.input_args(device, SensorFormat(resolution="640x480", fps=10)) == [
        "-re", "-f", "lavfi", "-i", "testsrc2=size=640x480:rate=10",
    ]  # fmt: skip


def test_the_backend_follows_the_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(devices.BACKEND_ENV, raising=False)
    assert isinstance(devices.backend_for("ffmpeg", "darwin"), AVFoundation)
    assert isinstance(devices.backend_for("ffmpeg", "linux"), V4L2)
    assert devices.backend_for("ffmpeg", "win32") is None
    monkeypatch.setenv(devices.BACKEND_ENV, "test")
    assert isinstance(devices.backend_for("ffmpeg", "win32"), PatternBackend)


# ---------------------------------------------------------------------------
# IDs, formats and defaults
# ---------------------------------------------------------------------------


def test_an_id_matches_by_unique_id_by_slug_or_as_default(host: FakeBackend) -> None:
    found = devices.current()
    assert found.find("device://default") == CAMERA
    assert found.find("device://6C707041-0001") == CAMERA
    assert found.find("device://usb-camera") == USB
    assert found.find("device://unplugged") is None
    with pytest.raises(DeviceError) as malformed:
        found.find("device://bad id")
    assert malformed.value.code == "device_not_found"
    host.found.append(Device("other", "USB Camera", "2"))
    with pytest.raises(DeviceError, match="2 devices are named"):
        found.find("device://usb-camera", fresh=True)


def test_a_listing_is_kept_briefly_and_a_probe_until_the_device_goes(host: FakeBackend) -> None:
    now = [0.0]
    found = Devices(host, clock=lambda: now[0])
    found.list_devices()
    found.list_devices()
    assert host.listings == 1
    now[0] += devices.LIST_TTL
    found.list_devices()
    assert host.listings == 2
    found.formats(CAMERA)
    found.formats(CAMERA)
    assert host.probes == 1
    host.found.remove(CAMERA)
    found.list_devices(fresh=True)
    assert found.known_formats(CAMERA) is None


def test_without_a_format_the_largest_up_to_1080p_at_30_fps_is_chosen() -> None:
    formats = parse_avfoundation_modes(MODES)
    assert choose_format(formats, None) == SensorFormat(resolution="1920x1080", fps=30)
    assert choose_format(formats, SensorFormat(resolution="640x480")).fps == 30
    slow = [DeviceFormat(1280, 720, 5, 15)]
    assert choose_format(slow, None) == SensorFormat(resolution="1280x720", fps=15)
    assert choose_format([], SensorFormat(fps=10)) == SensorFormat(fps=10)
    v4l2 = parse_v4l2_formats(V4L2_FORMATS)
    assert choose_format(v4l2, None) == SensorFormat(resolution="1920x1080")


def test_a_format_the_device_does_not_offer_is_explained() -> None:
    formats = parse_avfoundation_modes(MODES)
    assert format_problem(formats, SensorFormat(resolution="1280x720", fps=30)) is None
    assert "no 800x600 format" in str(format_problem(formats, SensorFormat(resolution="800x600")))
    assert "no 60 fps" in str(format_problem(formats, SensorFormat(fps=60)))
    v4l2 = parse_v4l2_formats(V4L2_FORMATS)
    problem = format_problem(v4l2, SensorFormat(resolution="1920x1080", pixel_format="yuyv422"))
    assert problem is not None and "yuyv422" in problem
    assert format_problem([], SensorFormat(resolution="1x1")) is None


def test_a_device_stream_gets_a_bitrate_by_height_and_a_keyframe_every_2_s() -> None:
    fmt = SensorFormat(resolution="1920x1080", fps=30)
    main = stream_video(VideoSettings(encoder="auto"), fmt)
    assert (main.bitrate, main.gop) == ("4M", 60)
    sub = stream_video(VideoSettings(resolution="1280x720", fps=15), fmt)
    assert (sub.bitrate, sub.gop) == ("2M", 30)
    low = stream_video(VideoSettings(resolution="640x360"), fmt)
    assert low.bitrate == "800k"
    own = stream_video(VideoSettings(bitrate="1M", gop=10), fmt)
    assert (own.bitrate, own.gop) == ("1M", 10)


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------


def _document(sensor: dict[str, Any], *streams: dict[str, Any], enabled: bool = True) -> dict:
    return {
        "version": 2,
        "devices": {"enabled": enabled},
        "cameras": [
            {
                "id": "desk",
                "sensors": [{"id": "cam", **sensor}],
                "streams": list(streams) or [{"name": "main", "sensor": "cam"}],
            }
        ],
    }


def _codes(document: dict[str, Any]) -> list[str]:
    with pytest.raises(ValidationError) as caught:
        StackV2.model_validate(document)
    return [error["type"] for error in caught.value.errors()]


def test_a_device_sensor_is_live_and_its_kind_comes_from_the_scheme() -> None:
    stack = StackV2.model_validate(yaml.safe_load(DEVICES_ON))
    camera = stack.cameras[0]
    assert camera.sensors[0].kind == "device"
    assert camera.is_live and not camera.has_own_clock


def test_devices_are_off_unless_turned_on() -> None:
    assert _codes(_document({"source": "device://default"}, enabled=False)) == ["devices_disabled"]
    assert StackV2.model_validate({"version": 2}).devices.enabled is False


def test_one_sensor_reads_a_device() -> None:
    document = _document({"source": "device://default"})
    document["cameras"].append({**document["cameras"][0], "id": "other"})
    assert _codes(document) == ["device_in_use"]


@pytest.mark.parametrize(
    ("sensor", "stream", "message"),
    [
        ({"loop": False}, {}, "cannot set loop: false"),
        ({"start_offset": 2}, {}, "cannot set start_offset"),
        ({"realtime": False}, {}, "cannot set realtime: false"),
        ({}, {"mode": "copy"}, "cannot set mode: copy"),
        ({}, {"audio": True}, "cannot set audio"),
        ({}, {"source": "rtsp://cam/sub"}, "cannot set source"),
        ({"format": {"resolution": "720p"}}, {}, "resolution must look like"),
    ],
)
def test_what_a_device_sensor_and_its_streams_cannot_set(
    sensor: dict[str, Any], stream: dict[str, Any], message: str
) -> None:
    document = _document(
        {"source": "device://default", **sensor}, {"name": "main", "sensor": "cam", **stream}
    )
    with pytest.raises(ValidationError, match=message):
        StackV2.model_validate(document)


def test_format_is_for_device_sensors_only() -> None:
    document = _document({"source": "rtsp://cam/main", "format": {"fps": 10}})
    with pytest.raises(ValidationError, match="format is for device:// sources only"):
        StackV2.model_validate(document)


def test_a_camera_can_mix_device_and_url_sensors_but_not_join_a_scene() -> None:
    document = _document({"source": "device://default"})
    document["cameras"][0]["sensors"].append({"id": "net", "source": "rtsp://cam/main"})
    StackV2.model_validate(document)
    document["scenes"] = [{"id": "lobby", "cameras": ["desk"]}]
    with pytest.raises(ValidationError, match="live camera 'desk' cannot join a scene"):
        StackV2.model_validate(document)


def test_a_device_stream_always_encodes_with_auto_unless_named() -> None:
    stack = to_v1(StackV2.model_validate(yaml.safe_load(DEVICES_ON)))
    main, sub = stack.cameras
    assert main.mode is StreamMode.TRANSCODE and main.video.encoder == "auto"
    assert sub.video.resolution == "640x360" and sub.video.encoder == "auto"
    assert main.device_format == SensorFormat(resolution="1280x720", fps=30)
    assert main.sensor == sub.sensor == "desk/cam"
    assert effective_mode(main, None) is StreamMode.TRANSCODE
    named = _document(
        {"source": "device://default"},
        {"name": "main", "sensor": "cam", "video": {"encoder": "libx264"}},
    )
    assert to_v1(StackV2.model_validate(named)).cameras[0].video.encoder == "libx264"


def test_device_sources_and_formats_are_version_2_only(tmp_path: Path) -> None:
    text = "cameras:\n  - {name: desk, source: 'device://default'}\n"
    with pytest.raises(ConfigError, match="device:// is not a version 1 source"):
        parse_stack_text(text, tmp_path / "cameras.yaml")
    with pytest.raises(ValidationError, match="device_format is for device:// sources only"):
        CameraSpec(name="cam", source="rtsp://cam/main", device_format=SensorFormat(fps=5))


def test_a_saved_input_cannot_be_a_device() -> None:
    with pytest.raises(ValidationError, match="must start with rtsp:// or udp://"):
        InputSpec(id="desk", url="device://default")


# ---------------------------------------------------------------------------
# Command and publisher
# ---------------------------------------------------------------------------


def test_one_ffmpeg_opens_the_device_once_for_every_stream() -> None:
    stack = to_v1(StackV2.model_validate(yaml.safe_load(DEVICES_ON)))
    outputs = [(camera, f"rtsp://127.0.0.1:8554/{camera.name}") for camera in stack.cameras]
    with pytest.raises(ValueError, match="input options of its backend"):
        build_sensor_command(outputs)
    fmt = SensorFormat(resolution="1280x720", fps=30)
    cmd = build_sensor_command(
        [(c.model_copy(update={"video": stream_video(c.video, fmt)}), u) for c, u in outputs],
        input_args=["-f", "fake", "-i", "0"],
    )
    assert cmd.count("-i") == 1 and cmd[cmd.index("-i") + 1] == "0"
    assert "split=2" in cmd[cmd.index("-filter_complex") + 1]
    assert cmd.count("-b:v") == 2
    # Each output keeps the device's capture times (#149).
    assert cmd.count("-fps_mode") == 2 and cmd[cmd.index("-fps_mode") + 1] == "passthrough"
    single = build_sensor_command(outputs[:1], input_args=["-f", "fake", "-i", "0"])
    assert single[single.index("-fps_mode") : single.index("-f", single.index("-fps_mode"))] == [
        "-fps_mode",
        "passthrough",
    ]


def test_a_file_stream_keeps_ffmpeg_s_default_timing() -> None:
    camera = CameraSpec(name="gate", source="videos/gate.mp4", mode=StreamMode.TRANSCODE)
    assert "-fps_mode" not in build_sensor_command([(camera, "rtsp://127.0.0.1:8554/gate")])


def _publisher(
    command: list[str], *, delivering: bool = False, timeout: float = 0.5
) -> DevicePublisher:
    camera = CameraSpec(name="desk/main", source="device://default", source_timeout=timeout)
    publisher = DevicePublisher(
        camera,
        "rtsp://127.0.0.1:8554/desk/main",
        devices=devices.current(),
        delivering=lambda: delivering,
        ffmpeg="ffmpeg",
        log_level="warning",
        max_restarts=None,
    )
    publisher._command = lambda: command  # type: ignore[method-assign]
    return publisher


def _tick_until(publisher: DevicePublisher, done: Any, limit: float = 5.0) -> None:
    deadline = time.monotonic() + limit
    while not done() and time.monotonic() < deadline:
        publisher.tick(time.monotonic())
        time.sleep(0.02)
    assert done()


def test_a_device_that_never_delivers_is_killed_and_reported(host: FakeBackend) -> None:
    # Ignores SIGTERM, as a device ffmpeg waiting for camera access does.
    script = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    publisher = _publisher([sys.executable, "-c", script])
    publisher.start()
    _tick_until(publisher, lambda: publisher.running)
    process = publisher.process
    _tick_until(publisher, lambda: publisher.reason is not None)
    assert process is not None and process.returncode == -9  # SIGKILL
    assert publisher.state == "waiting-for-source"
    assert publisher.reason == "device_unavailable"
    assert "no frame within 0.5 s" in str(publisher.last_error)
    assert publisher.failed_restarts == 0 and publisher.source_failures == 1


def test_a_device_ffmpeg_that_exits_first_reports_its_last_lines(host: FakeBackend) -> None:
    script = "print('Failed to create AV capture input device: Cannot use Camera', flush=True)"
    publisher = _publisher([sys.executable, "-c", f"{script}; raise SystemExit(251)"], timeout=10)
    publisher.start()
    _tick_until(publisher, lambda: publisher.reason is not None)
    assert publisher.state == "waiting-for-source"
    assert publisher.last_error == "Failed to create AV capture input device: Cannot use Camera"
    assert publisher.failed_restarts == 0


def test_a_device_that_is_not_attached_waits_for_it(host: FakeBackend) -> None:
    host.found.clear()
    publisher = _publisher([sys.executable, "-c", "import time; time.sleep(60)"], timeout=10)
    publisher.start()
    _tick_until(publisher, lambda: publisher.reason is not None)
    assert (publisher.state, publisher.last_error) == (
        "waiting-for-source",
        "the device is not attached",
    )
    assert publisher.process is None
    host.found.append(CAMERA)
    publisher.retry_at = 0
    publisher.tick(time.monotonic())
    _tick_until(publisher, lambda: publisher.running)
    assert publisher.opened is not None and publisher.opened.device == CAMERA
    publisher.stop()


def test_a_delivering_device_clears_its_reason(host: FakeBackend) -> None:
    publisher = _publisher([sys.executable, "-c", "import time; time.sleep(60)"], delivering=True)
    publisher.reason, publisher.last_error = "device_unavailable", "earlier"
    publisher.start()
    _tick_until(publisher, lambda: publisher.running)
    publisher.tick(time.monotonic())
    assert (publisher.reason, publisher.last_error, publisher.state) == (None, None, "running")
    time.sleep(0.6)
    publisher.tick(time.monotonic())
    assert publisher.running  # past the deadline, but delivering
    publisher.stop()
    assert not publisher.running


# ---------------------------------------------------------------------------
# Admission and views
# ---------------------------------------------------------------------------


def _stack(*sources: str, fmt: dict[str, Any] | None = None) -> StackV2:
    cameras = [
        {
            "id": f"cam{index}",
            "sensors": [{"id": "cam", "source": source, **({"format": fmt} if fmt else {})}],
            "streams": [{"name": "main", "sensor": "cam"}],
        }
        for index, source in enumerate(sources)
    ]
    return StackV2.model_validate({"version": 2, "devices": {"enabled": True}, "cameras": cameras})


def _admit(stack: StackV2) -> list[tuple[str, str | None]]:
    target = to_v1(stack)
    try:
        preflight(target, ChangePlan(engine_reasons=("start",)), "ffprobe")
    except AdmissionFailed as exc:
        return [(r.code, r.camera[1] if r.camera else None) for r in exc.rejections]
    return []


def test_admission_resolves_ids_to_find_a_device_read_twice(host: FakeBackend) -> None:
    assert _admit(_stack("device://default", "device://usb-camera")) == []
    assert _admit(_stack("device://default", "device://6C707041-0001")) == [
        ("device_in_use", "cam0/main"),
        ("device_in_use", "cam1/main"),
    ]
    assert _admit(_stack("device://unplugged")) == []  # admitted; it waits


def test_admission_refuses_a_format_the_device_does_not_offer(host: FakeBackend) -> None:
    assert _admit(_stack("device://default", fmt={"resolution": "1280x720"})) == []
    assert _admit(_stack("device://default", fmt={"resolution": "640x480"})) == [
        ("device_format_unsupported", "cam0/main")
    ]


def test_views_list_devices_and_warn_of_missing_ones(host: FakeBackend) -> None:
    from vcam.control_v2 import device_state, device_warnings, devices_document

    stack = _stack("device://default", "device://gone")
    document = devices_document(stack, devices.current())
    assert document["enabled"] is True and document["backend"] == "fake"
    by_source = {entry["source"]: entry for entry in document["devices"]}
    assert by_source["device://6C707041-0001"]["in_use_by"] == [{"camera": "cam0", "sensor": "cam"}]
    assert by_source["device://usb-cam"]["in_use_by"] == []
    assert by_source["device://gone"]["present"] is False
    assert device_state("device://default") == {"name": "MacBook Pro Camera", "present": True}
    assert device_state("device://gone") == {"name": None, "present": False}
    assert [w["code"] for w in device_warnings(stack)] == ["device_not_attached"]
    off = StackV2.model_validate({"version": 2})
    assert devices_document(off, devices.current())["devices"] == []


# ---------------------------------------------------------------------------
# API, client and CLI
# ---------------------------------------------------------------------------


def test_api_lists_and_probes_the_hosts_devices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pattern: Devices
) -> None:
    pytest.importorskip("fastapi")
    from test_control_v2_writes import _client, _owner

    monkeypatch.setattr(devices, "configure", lambda ffmpeg: pattern)
    owner = _owner(
        tmp_path,
        monkeypatch,
        DEVICES_ON.replace("version: 2\n", "version: 2\ncontrol: {enabled: true, port: 0}\n"),
    )
    with _client(owner) as client:
        assert "device-cameras" in client.get("status").json()["capabilities"]
        listed = client.get("devices").json()
        assert listed["backend"] == "test"
        assert listed["devices"][0]["in_use_by"] == [{"camera": "desk", "sensor": "cam"}]
        probed = client.post("devices/probe", json={"source": "device://test-pattern"}).json()
        assert [f["resolution"] for f in probed["formats"]] == ["640x480", "1280x720", "1920x1080"]
        missing = client.post("devices/probe", json={"source": "device://nothing"})
        assert (missing.status_code, missing.json()["error"]["code"]) == (404, "device_not_found")
        sensor = client.get("cameras/desk").json()["camera"]["sensors"][0]
        assert sensor["kind"] == "device"
        assert sensor["device"] == {"name": "Test pattern", "present": True}
        assert sensor["format"] == {"resolution": "1280x720", "fps": 30.0}
        stream = client.get("cameras/desk").json()["camera"]["state"]["streams"][0]
        assert stream["reason"] is None


def test_api_lists_nothing_and_probes_nothing_while_devices_are_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pattern: Devices
) -> None:
    pytest.importorskip("fastapi")
    from test_control_v2_writes import ENABLED, _client, _owner

    monkeypatch.setattr(devices, "configure", lambda ffmpeg: pattern)
    owner = _owner(tmp_path, monkeypatch, ENABLED)
    with _client(owner) as client:
        assert client.get("devices").json() == {"enabled": False, "backend": "test", "devices": []}
        refused = client.post("devices/probe", json={"source": "device://test-pattern"})
        assert (refused.status_code, refused.json()["error"]["code"]) == (409, "devices_disabled")
        camera = {
            "id": "desk",
            "sensors": [{"id": "cam", "source": "device://default"}],
            "streams": [{"name": "main", "sensor": "cam"}],
        }
        added = client.post("cameras", json=camera)
        assert added.status_code == 422
        codes = [e["code"] for e in added.json()["error"]["details"]["errors"]]
        assert "devices_disabled" in codes


def test_api_turns_devices_on_and_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pattern: Devices
) -> None:
    pytest.importorskip("fastapi")
    from test_control_v2_writes import ENABLED, _applied, _client, _owner

    monkeypatch.setattr(devices, "configure", lambda ffmpeg: pattern)
    owner = _owner(tmp_path, monkeypatch, "# my cameras\n" + ENABLED)
    config = tmp_path / "cameras.yaml"
    with _client(owner) as client:
        stale = client.headers["If-Match"]
        plan = client.put("devices", json={"enabled": True}, params={"dry_run": True})
        assert plan.status_code == 200, plan.json()
        assert not plan.json()["disruptive"]
        assert all(c["effect"] == "none" for c in plan.json()["cameras"])
        assert "devices" not in config.read_text(), "a dry run writes nothing"

        _applied(owner, client, client.put("devices", json={"enabled": True}))
        text = config.read_text()
        assert text.startswith("# my cameras\nversion: 2\n"), "comments are kept"
        # After the settings that lead the document, before the cameras.
        assert "control: {enabled: true, port: 0}\ndevices:\n  enabled: true\ncameras:" in text
        assert client.get("devices").json()["enabled"] is True

        # The revision check: a change based on an older document is refused.
        old = client.put("devices", json={"enabled": False}, headers={"If-Match": stale})
        assert (old.status_code, old.json()["error"]["code"]) == (412, "revision_mismatch")

        camera = {
            "id": "desk",
            "sensors": [{"id": "cam", "source": "device://test-pattern"}],
            "streams": [{"name": "main", "sensor": "cam"}],
        }
        _applied(owner, client, client.post("cameras", json=camera))
        camera["id"], camera["enabled"] = "door", False
        camera["sensors"][0]["source"] = "device://other"
        _applied(owner, client, client.post("cameras", json=camera))
        # Off is refused while any camera, enabled or not, reads a device.
        refused = client.put("devices", json={"enabled": False})
        error = refused.json()["error"]
        assert (refused.status_code, error["code"]) == (409, "device_in_use")
        assert error["details"] == {"cameras": ["desk", "door"]}
        assert "delete them" in error["message"]
        _applied(owner, client, client.delete("cameras/door"))

        _applied(owner, client, client.delete("cameras/desk"))
        _applied(owner, client, client.put("devices", json={"enabled": False}))
        assert "enabled: false" in config.read_text()
        assert client.get("devices").json() == {"enabled": False, "backend": "test", "devices": []}

        for body in ({}, {"enabled": "yes"}, {"enabled": True, "extra": 1}):
            bad = client.put("devices", json=body)
            assert bad.status_code == 422, body


def test_api_turning_devices_off_writes_nothing_when_they_were_never_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pattern: Devices
) -> None:
    pytest.importorskip("fastapi")
    from test_control_v2_writes import ENABLED, _applied, _client, _owner

    monkeypatch.setattr(devices, "configure", lambda ffmpeg: pattern)
    owner = _owner(tmp_path, monkeypatch, ENABLED)
    with _client(owner) as client:
        _applied(owner, client, client.put("devices", json={"enabled": False}))
    assert (tmp_path / "cameras.yaml").read_text() == ENABLED


def test_api_cannot_turn_devices_on_without_a_device_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("fastapi")
    from test_control_v2_writes import ENABLED, _applied, _client, _owner

    monkeypatch.setattr(devices, "configure", lambda ffmpeg: Devices(None))
    on = ENABLED.replace("version: 2\n", "version: 2\ndevices: {enabled: true}\n")
    owner = _owner(tmp_path, monkeypatch, on)
    with _client(owner) as client:
        refused = client.put("devices", json={"enabled": True})
        assert (refused.status_code, refused.json()["error"]["code"]) == (
            501,
            "capability_unavailable",
        )
        # A file left with devices on can still be turned off.
        _applied(owner, client, client.put("devices", json={"enabled": False}))
    assert "devices: {enabled: false}" in (tmp_path / "cameras.yaml").read_text()


def test_api_without_a_device_input_does_not_offer_devices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("fastapi")
    from test_control_v2_writes import ENABLED, _client, _owner

    monkeypatch.setattr(devices, "configure", lambda ffmpeg: Devices(None))
    owner = _owner(tmp_path, monkeypatch, ENABLED)
    with _client(owner) as client:
        assert "device-cameras" not in client.get("status").json()["capabilities"]
        refused = client.get("devices")
        assert (refused.status_code, refused.json()["error"]["code"]) == (
            501,
            "capability_unavailable",
        )


def test_client_and_cli_list_devices_and_explain_how_to_turn_them_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pattern: Devices
) -> None:
    pytest.importorskip("fastapi")
    from test_control_client_v2 import V2, _serve

    monkeypatch.setattr(devices, "configure", lambda ffmpeg: pattern)
    for engine in _serve(tmp_path, monkeypatch, V2):
        client = engine.client()
        assert client.devices()["enabled"] is False
        planned = client.set_devices(True, dry_run=True)
        assert planned["disruptive"] is False and client.devices()["enabled"] is False
        client.set_devices(True)
        assert client.devices()["enabled"] is True
        client.set_devices(False)
        assert client.devices()["enabled"] is False
        result = engine.cli("devices")
        assert result.exit_code == 0, result.output
        assert "Devices are off on this engine" in result.output
        refused = engine.cli("camera", "add", "device://default", "--name", "desk")
        assert refused.exit_code == 2, refused.output
        assert "devices: {enabled: true}" in refused.output


# ---------------------------------------------------------------------------
# Review findings
# ---------------------------------------------------------------------------


def test_a_stream_cannot_read_a_device_as_its_source() -> None:
    document = _document(
        {"source": "rtsp://cam/main"},
        {"name": "main", "sensor": "cam", "source": "device://default"},
        enabled=False,
    )
    with pytest.raises(ValidationError, match="reads a device through its sensor"):
        StackV2.model_validate(document)


def test_admission_finds_a_device_read_twice_whichever_camera_changed(host: FakeBackend) -> None:
    target = to_v1(_stack("device://default", "device://6C707041-0001"))
    first = (target.effective_port(target.cameras[0]), target.cameras[0].name)
    with pytest.raises(AdmissionFailed) as caught:
        preflight(target, ChangePlan(added=(first,)), "ffprobe")
    assert [(r.code, r.camera) for r in caught.value.rejections] == [("device_in_use", first)]


def test_identical_cameras_without_a_unique_id_get_numbered_ids(host: FakeBackend) -> None:
    host.found.append(Device("usb-cam", "USB Camera", "2"))
    found = devices.current().list_devices(fresh=True)
    assert [d.id for d in found] == ["6C707041-0001", "usb-cam", "usb-cam-2"]
    assert devices.current().find("device://usb-cam-2").locator == "2"


def test_a_rate_without_a_size_picks_a_size_that_offers_it() -> None:
    formats = [DeviceFormat(1920, 1080, 1, 30), DeviceFormat(1280, 720, 1, 60)]
    assert choose_format(formats, SensorFormat(fps=60)) == SensorFormat(
        resolution="1280x720", fps=60
    )
    v4l2 = parse_v4l2_formats(V4L2_FORMATS)
    assert choose_format(v4l2, SensorFormat(pixel_format="yuyv422")).resolution == "1280x720"


def test_an_engine_that_cannot_open_devices_refuses_device_streams() -> None:
    before = devices.current()
    devices.use(Devices(None))
    try:
        assert _admit(_stack("device://default")) == [("capability_unavailable", "cam0/main")]
    finally:
        devices.use(before)


def test_an_inline_run_cannot_publish_a_device(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from vcam.cli import app

    result = CliRunner().invoke(app, ["run", "--source", "device://default"])
    assert result.exit_code != 0
    assert "device:// needs a version 2 file" in result.output
