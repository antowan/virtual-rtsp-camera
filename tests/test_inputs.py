"""Saved inputs: the ``inputs`` section, ``input://`` and file inputs.

Network cameras come with capability ``network-inputs``, video files and
captures with ``file-inputs``.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from vcam.config import parse_stack_text
from vcam.control_v2 import changed_inputs
from vcam.errors import ConfigError
from vcam.model_v2 import InputSpec, StackV2, dump_v2, to_v1
from vcam.sources import parse_input_ref, with_credentials

PASSWORD = "g@te/pa:ss #1"
INPUT: dict[str, Any] = {
    "id": "north-gate",
    "name": "North gate",
    "url": "rtsp://192.0.2.10/stream1",
    "auth": {"username": "operator", "password": PASSWORD},
    "renditions": [{"name": "sub", "url": "rtsp://192.0.2.10/stream2"}],
    "onvif": {
        "service": "http://192.0.2.10/onvif/device_service",
        "uuid": "5f5a69c2-e0ae-504f-829b-00408cdd5ab1",
    },
}
CAMERA: dict[str, Any] = {
    "id": "gate",
    "sensors": [{"id": "cam", "source": "input://north-gate"}],
    "streams": [
        {"name": "main", "sensor": "cam"},
        {"name": "sub", "sensor": "cam", "source": "input://north-gate/sub"},
    ],
}


def _document(*, inputs: list[dict[str, Any]] | None = None, cameras: Any = None) -> dict[str, Any]:
    return {
        "version": 2,
        "inputs": [INPUT] if inputs is None else inputs,
        "cameras": [CAMERA] if cameras is None else cameras,
    }


def _camera(sensor: str, *streams: dict[str, Any], camera_id: str = "gate") -> dict[str, Any]:
    return {
        "id": camera_id,
        "sensors": [{"id": "cam", "source": sensor}],
        "streams": [{"name": "main", "sensor": "cam"}, *streams],
    }


def _errors(document: dict[str, Any]) -> list[tuple[str, str]]:
    with pytest.raises(ValidationError) as caught:
        StackV2.model_validate(document)
    return [(error["type"], error["msg"]) for error in caught.value.errors()]


def test_a_reference_is_read_at_the_input_url_with_its_credentials() -> None:
    stack = StackV2.model_validate(_document())
    served = {camera.name: camera.source for camera in to_v1(stack).cameras}
    # FFmpeg decodes the user info, so every reserved character is percent-encoded.
    assert served == {
        "gate/main": "rtsp://operator:g%40te%2Fpa%3Ass%20%231@192.0.2.10/stream1",
        "gate/sub": "rtsp://operator:g%40te%2Fpa%3Ass%20%231@192.0.2.10/stream2",
    }
    gate = stack.cameras[0]
    assert gate.is_live and gate.kind == "live"
    # The document keeps the reference: the URL and password live in one place.
    assert gate.sensors[0].source == "input://north-gate"
    assert stack.input_users("north-gate") == [{"camera": "gate", "sensor": "cam"}]
    assert stack.input_users("other") == []


def test_an_input_without_auth_or_over_udp_is_read_as_it_is() -> None:
    inputs = [
        {"id": "open", "url": "rtsp://192.0.2.11:8554/live"},
        {"id": "multicast", "url": "udp://239.0.0.1:5000"},
    ]
    cameras = [_camera("input://open", camera_id="a"), _camera("input://multicast", camera_id="b")]
    stack = StackV2.model_validate(_document(inputs=inputs, cameras=cameras))
    assert [camera.source for camera in to_v1(stack).cameras] == [
        "rtsp://192.0.2.11:8554/live",
        "udp://239.0.0.1:5000",
    ]
    assert stack.inputs[0].display_name == "open"


def test_references_and_credentials_helpers() -> None:
    assert parse_input_ref("input://north-gate") == ("north-gate", None)
    assert parse_input_ref("input://north-gate/sub") == ("north-gate", "sub")
    for bad in ("input://", "input:///sub", "input://a/b/c", "input://a b", "input://a/"):
        with pytest.raises(ValueError, match="input://<id>"):
            parse_input_ref(bad)
    assert with_credentials("rtsp://old:pw@[::1]:554/s?x=1", "u ser", "p@ss") == (
        "rtsp://u%20ser:p%40ss@[::1]:554/s?x=1"
    )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"url": "rtsp://operator:pw@192.0.2.10/stream1"}, "in auth, not in the URL"),
        ({"url": "http://192.0.2.10/stream1"}, "rtsp:// or udp://"),
        ({"url": "media/gate.mp4"}, "rtsp:// or udp://"),
        ({"url": "udp://239.0.0.1:5000"}, "auth is for an rtsp:// URL"),
        ({"id": "north gate"}, "input id"),
        ({"auth": {"username": "operator"}}, "Field required"),
        ({"auth": {"username": "operator", "password": "a\nb"}}, "String should match"),
        ({"renditions": [{"name": "sub", "url": "rtsp://u:p@192.0.2.10/s"}]}, "in auth"),
        (
            {
                "renditions": [
                    {"name": "sub", "url": "rtsp://h/a"},
                    {"name": "sub", "url": "rtsp://h/b"},
                ]
            },
            "rendition names must be unique",
        ),
        ({"onvif": {"service": "ftp://192.0.2.10/onvif"}}, "String should match"),
        ({"port": 554}, "Extra inputs are not permitted"),
    ],
)
def test_an_invalid_input_is_refused(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        InputSpec.model_validate({**INPUT, **change})


def test_a_document_checks_its_references() -> None:
    assert _errors(_document(inputs=[INPUT, INPUT])) == [
        ("value_error", "Value error, input ids must be unique: ['north-gate']")
    ]
    assert _errors(_document(cameras=[_camera("input://south-gate")])) == [
        ("input_not_found", "camera 'gate': sensor 'cam' names unknown input 'south-gate'")
    ]
    hd = {"name": "hd", "sensor": "cam", "source": "input://north-gate/hd"}
    assert _errors(_document(cameras=[_camera("input://north-gate", hd)])) == [
        (
            "input_not_found",
            "camera 'gate': stream 'hd' names unknown rendition 'hd' of input 'north-gate'",
        )
    ]
    # A sensor names the input, a stream one of its renditions.
    assert (
        "a rendition is a stream source"
        in _errors(_document(cameras=[_camera("input://north-gate/sub")]))[0][1]
    )
    whole = {"name": "sub", "sensor": "cam", "source": "input://north-gate"}
    assert (
        "a stream names a rendition"
        in _errors(_document(cameras=[_camera("input://north-gate", whole)]))[0][1]
    )


def test_an_input_camera_is_a_live_camera() -> None:
    mixed = {
        "id": "gate",
        "sensors": [
            {"id": "cam", "source": "input://north-gate"},
            {"id": "file", "source": "media/gate.mp4"},
        ],
        "streams": [{"name": "main", "sensor": "cam"}, {"name": "file", "sensor": "file"}],
    }
    assert "sensors must be all files or all live" in _errors(_document(cameras=[mixed]))[0][1]
    # A typed URL and a saved input mix, as two live sensors do.
    typed = {**mixed, "sensors": [mixed["sensors"][0], {"id": "file", "source": "rtsp://h/s"}]}
    StackV2.model_validate(_document(cameras=[typed]))
    file_stream = {"name": "sub", "sensor": "cam", "source": "media/sub.mp4"}
    assert (
        "source must be an upstream URL"
        in _errors(_document(cameras=[_camera("input://north-gate", file_stream)]))[0][1]
    )
    scene = {**_document(), "scenes": [{"id": "yard", "cameras": ["gate"]}]}
    assert "live camera 'gate' cannot join a scene" in _errors(scene)[0][1]


def test_a_document_is_written_with_its_inputs_before_its_cameras() -> None:
    stack = StackV2.model_validate(_document())
    written = dump_v2(stack)
    assert written.index("inputs:") < written.index("cameras:")
    assert StackV2.model_validate(yaml.safe_load(written)) == stack
    assert "inputs" not in dump_v2(StackV2.model_validate({"version": 2}))


def test_a_version_1_file_cannot_name_an_input(tmp_path: Path) -> None:
    text = "cameras:\n  - name: gate\n    source: input://north-gate\n"
    with pytest.raises(ConfigError, match="rtsp:// or udp://"):
        parse_stack_text(text, tmp_path / "cameras.yaml")


def test_changed_inputs_are_told_apart() -> None:
    before = StackV2.model_validate(
        _document(inputs=[INPUT, {"id": "old", "url": "rtsp://h/old"}], cameras=[])
    )
    renamed = {**INPUT, "name": "North"}
    after = StackV2.model_validate(
        _document(inputs=[renamed, {"id": "new", "url": "rtsp://h/new"}], cameras=[])
    )
    assert changed_inputs(before, after) == {
        "old": "removed",
        "north-gate": "changed",
        "new": "added",
    }
    assert changed_inputs(before, before) == {}


FILE_INPUT: dict[str, Any] = {"id": "gate-clip", "name": "Gate", "path": "media/gate.mp4"}
CAPTURE_INPUT: dict[str, Any] = {"id": "lane", "path": "captures/lane.pcapng"}


def test_a_file_input_names_a_path_and_takes_its_kind_from_the_extension() -> None:
    clip = InputSpec.model_validate(FILE_INPUT)
    assert (clip.kind, clip.path, clip.url) == ("file", Path("media/gate.mp4"), None)
    assert InputSpec.model_validate(CAPTURE_INPUT).kind == "capture"
    assert InputSpec.model_validate({"id": "raw", "path": "/srv/clips/A.H264"}).kind == "file"
    assert InputSpec.model_validate(INPUT).kind == "network"
    # A path is written as a sensor source is: `~` is the home directory.
    assert InputSpec.model_validate({"id": "home", "path": "~/a.mkv"}).path == Path.home() / "a.mkv"
    # A file has no address to resolve and no credentials to add.
    assert clip.url_of(None) is None and clip.play_url(None) is None


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"id": "a"}, "give either url"),
        ({"id": "a", "url": "rtsp://h/s", "path": "a.mp4"}, "give either url"),
        ({"id": "a", "path": "notes.txt"}, "video file or a capture"),
        ({"id": "a", "path": "media"}, "video file or a capture"),
        ({"id": "a", "path": ""}, "video file or a capture"),
        ({"id": "a", "path": "rtsp://h/s.mp4"}, "names a file"),
        ({"id": "a", "path": "http://h/s.mp4"}, "names a file"),
        ({"id": "a", "path": 7}, "names a file"),
        ({**FILE_INPUT, "auth": INPUT["auth"]}, "a file input cannot set auth"),
        ({**FILE_INPUT, "renditions": INPUT["renditions"]}, "cannot set renditions"),
        ({**FILE_INPUT, "onvif": INPUT["onvif"]}, "cannot set onvif"),
    ],
)
def test_an_invalid_file_input_is_refused(values: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        InputSpec.model_validate(values)


def test_a_file_input_is_played_by_its_path_not_by_reference() -> None:
    by_path = _camera("media/gate.mp4")
    stack = StackV2.model_validate(_document(inputs=[INPUT, FILE_INPUT], cameras=[by_path]))
    # Nothing changes in how the sensor is read or served.
    assert stack.cameras[0].kind == "file"
    assert [camera.source for camera in to_v1(stack).cameras] == [Path("media/gate.mp4")]
    assert stack.input_users("gate-clip") == []
    assert _errors(_document(inputs=[FILE_INPUT], cameras=[_camera("input://gate-clip")])) == [
        (
            "input_is_file",
            "camera 'gate': sensor 'cam' names input 'gate-clip', which is a file; "
            "a file input is played by its path, as source: media/gate.mp4",
        )
    ]
    again = {"id": "other", "path": "./media/gate.mp4"}
    assert _errors(_document(inputs=[FILE_INPUT, again], cameras=[])) == [
        ("value_error", "Value error, input paths must be unique: ['media/gate.mp4']")
    ]
    written = dump_v2(stack)
    assert "path: media/gate.mp4" in written
    assert StackV2.model_validate(yaml.safe_load(written)) == stack


def test_the_sensors_that_play_a_file_are_found_whatever_the_spelling(tmp_path: Path) -> None:
    rendition = {"name": "sub", "sensor": "cam", "source": "media/gate-640.mp4"}
    cameras = [
        _camera("media/gate.mp4", rendition, camera_id="relative"),
        _camera(str(tmp_path / "media" / ".." / "media" / "gate.mp4"), camera_id="absolute"),
        _camera("media/door.mp4", camera_id="door"),
        _camera("input://north-gate", camera_id="live"),
    ]
    users = StackV2.model_validate(_document(cameras=cameras)).file_users(tmp_path)
    base = tmp_path.resolve()
    assert users == {
        base / "media" / "gate.mp4": [
            {"camera": "relative", "sensor": "cam"},
            {"camera": "absolute", "sensor": "cam"},
        ],
        # A pre-encoded rendition plays its file too.
        base / "media" / "gate-640.mp4": [{"camera": "relative", "sensor": "cam"}],
        base / "media" / "door.mp4": [{"camera": "door", "sensor": "cam"}],
    }


pytest.importorskip("fastapi")

FILE = """\
version: 2
# cameras are added from the console
cameras: []
"""


def _fail(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


def _issues(response) -> list[tuple[str, str]]:
    assert _fail(response) == (422, "validation_failed"), response.json()
    return [(e["path"], e["code"]) for e in response.json()["error"]["details"]["errors"]]


def _saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str = FILE):
    from test_control_v2_writes import _owner

    return _owner(tmp_path, monkeypatch, text)


def test_api_saves_an_input_and_never_returns_its_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _applied, _client

    owner = _saved(tmp_path, monkeypatch)
    config = owner.config_path
    assert config is not None
    with _client(owner) as client:
        assert "network-inputs" in client.get("status").json()["capabilities"]
        listed = client.get("inputs")
        assert listed.json() == {"revision": owner.expected_revision, "inputs": []}
        assert listed.headers["etag"] == f'"{owner.expected_revision}"'
        assert _fail(client.get("inputs/north-gate")) == (404, "input_not_found")

        # Saving an input touches no camera, so its plan asks for nothing.
        preview = client.post("inputs", params={"dry_run": True}, json=INPUT)
        assert preview.status_code == 200, preview.json()
        assert not preview.json()["disruptive"] and preview.json()["cameras"] == []
        assert config.read_text() == FILE

        _applied(owner, client, client.post("inputs", json=INPUT))
        written = config.read_text()
        assert written.index("inputs:") < written.index("cameras:")
        assert "# cameras are added from the console" in written
        assert yaml.safe_load(written)["inputs"] == [INPUT]

        expected = {
            "id": "north-gate",
            "name": "North gate",
            "kind": "network",
            "url": "rtsp://192.0.2.10/stream1",
            "path": None,
            "auth": {"username": "operator"},
            "renditions": [{"name": "sub", "url": "rtsp://192.0.2.10/stream2"}],
            "onvif": INPUT["onvif"],
            "in_use_by": [],
        }
        assert client.get("inputs").json()["inputs"] == [expected]
        one = client.get("inputs/north-gate")
        assert one.json() == {"revision": owner.expected_revision, "input": expected}
        assert _fail(client.post("inputs", json=INPUT)) == (409, "id_in_use")

        # The smallest input: an ID and a URL. Its name is its ID.
        _applied(owner, client, client.post("inputs", json={"id": "open", "url": "rtsp://h/s"}))
        assert client.get("inputs/open").json()["input"] == {
            "id": "open",
            "name": "open",
            "kind": "network",
            "url": "rtsp://h/s",
            "path": None,
            "auth": None,
            "renditions": [],
            "onvif": None,
            "in_use_by": [],
        }
        assert yaml.safe_load(config.read_text())["inputs"][1] == {
            "id": "open",
            "url": "rtsp://h/s",
        }

        _applied(owner, client, client.post("cameras", json=CAMERA))
        for path in ("inputs", "inputs/north-gate", "cameras", "cameras/gate", "config", "urls"):
            text = client.get(path).text
            assert PASSWORD not in text and "g%40te" not in text, path
        declared = client.get("config").json()["declared"]
        assert declared["inputs"][0]["auth"] == {"username": "operator", "password": "[REDACTED]"}


def test_api_camera_reads_a_saved_input(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_control_v2_writes import _applied, _client

    owner = _saved(tmp_path, monkeypatch)
    with _client(owner) as client:
        # A camera cannot name an input that is not saved.
        assert _issues(client.post("cameras", json=CAMERA)) == [("", "input_not_found")]
        _applied(owner, client, client.post("inputs", json=INPUT))
        _applied(owner, client, client.post("cameras", json=CAMERA))

        camera = client.get("cameras/gate").json()["camera"]
        sensor = camera["sensors"][0]
        assert (sensor["kind"], sensor["source"], sensor["credentials"], sensor["input"]) == (
            "rtsp",
            "input://north-gate",
            True,
            "north-gate",
        )
        assert [stream["source"] for stream in camera["streams"]] == [
            None,
            "input://north-gate/sub",
        ]
        assert client.get("inputs/north-gate").json()["input"]["in_use_by"] == [
            {"camera": "gate", "sensor": "cam"}
        ]
        served = {c.name: c.source for c in owner.target_stack.cameras}
        assert served["gate/main"].startswith("rtsp://operator:g%40te%2Fpa%3Ass%20%231@192.0.2.10/")
        assert served["gate/sub"].endswith("@192.0.2.10/stream2")

        # What was read can be sent back: the read-only fields are dropped.
        _applied(owner, client, client.put("cameras/gate", json={**camera, "name": "Gate"}))
        assert client.get("cameras/gate").json()["camera"]["sensors"][0]["input"] == "north-gate"

        # A typed URL has no input, as before.
        typed = {
            "id": "typed",
            "sensors": [{"id": "cam", "source": "rtsp://192.0.2.20/s"}],
            "streams": [{"name": "main", "sensor": "cam"}],
        }
        _applied(owner, client, client.post("cameras", json=typed))
        assert "input" not in client.get("cameras/typed").json()["camera"]["sensors"][0]


def test_api_changing_an_input_restarts_the_cameras_that_read_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _applied, _client

    owner = _saved(tmp_path, monkeypatch)
    config = owner.config_path
    assert config is not None
    with _client(owner) as client:
        _applied(owner, client, client.post("inputs", json=INPUT))
        _applied(owner, client, client.post("cameras", json=CAMERA))
        other = {
            "id": "door",
            "sensors": [{"id": "cam", "source": "rtsp://192.0.2.30/s"}],
            "streams": [{"name": "main", "sensor": "cam"}],
        }
        _applied(owner, client, client.post("cameras", json=other))

        def effects(plan: dict[str, Any]) -> dict[str, tuple[str, str | None]]:
            return {c["id"]: (c["effect"], c.get("reason")) for c in plan["cameras"]}

        # A new name restarts nothing.
        renamed = client.patch("inputs/north-gate", params={"dry_run": True}, json={"name": "N"})
        assert renamed.status_code == 200, renamed.json()
        assert not renamed.json()["disruptive"]
        assert effects(renamed.json()) == {"gate": ("none", None), "door": ("none", None)}
        _applied(owner, client, client.patch("inputs/north-gate", json={"name": "North"}))
        assert client.get("inputs/north-gate").json()["input"]["name"] == "North"

        # A new address restarts the camera that reads it, and only that one.
        moved = {"url": "rtsp://192.0.2.99/stream1"}
        refused = client.patch("inputs/north-gate", json=moved)
        assert _fail(refused) == (409, "disruption_required")
        plan = refused.json()["error"]["details"]["plan"]
        assert effects(plan) == {
            "gate": ("restart", "input north-gate changes"),
            "door": ("none", None),
        }
        assert plan["reasons"] == ["input north-gate changes"]
        _applied(
            owner,
            client,
            client.patch("inputs/north-gate", params={"allow_disruption": True}, json=moved),
        )
        served = {c.name: c.source for c in owner.target_stack.cameras}
        assert served["gate/main"] == "rtsp://operator:g%40te%2Fpa%3Ass%20%231@192.0.2.99/stream1"

        # A username alone keeps the stored password; so does an untouched auth.
        allowed = {"allow_disruption": True}
        body = {"auth": {"username": "viewer"}}
        _applied(owner, client, client.patch("inputs/north-gate", params=allowed, json=body))
        stored = yaml.safe_load(config.read_text())["inputs"][0]
        assert stored["auth"] == {"username": "viewer", "password": PASSWORD}
        read = client.get("inputs/north-gate").json()["input"]
        _applied(owner, client, client.put("inputs/north-gate", params=allowed, json=read))
        assert yaml.safe_load(config.read_text())["inputs"][0] == stored

        # `auth: null` removes the credentials.
        _applied(
            owner, client, client.patch("inputs/north-gate", params=allowed, json={"auth": None})
        )
        assert "auth" not in yaml.safe_load(config.read_text())["inputs"][0]
        assert client.get("cameras/gate").json()["camera"]["sensors"][0]["credentials"] is False
        served = {c.name: c.source for c in owner.target_stack.cameras}
        assert served["gate/main"] == "rtsp://192.0.2.99/stream1"

        # A rendition a stream reads cannot be taken away.
        gone = client.patch("inputs/north-gate", params=allowed, json={"renditions": []})
        assert _issues(gone) == [("", "input_not_found")]


def test_api_removes_an_input_no_camera_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _applied, _client

    owner = _saved(tmp_path, monkeypatch)
    config = owner.config_path
    assert config is not None

    def told() -> list[dict[str, Any]]:
        return [e["data"] for e in owner.events_v2.since(0) if e["event"] == "input"]

    with _client(owner) as client:
        _applied(owner, client, client.post("inputs", json=INPUT))
        _applied(owner, client, client.post("cameras", json=CAMERA))
        refused = client.delete("inputs/north-gate")
        assert _fail(refused) == (409, "input_in_use")
        assert refused.json()["error"]["details"] == {
            "cameras": ["gate"],
            "in_use_by": [{"camera": "gate", "sensor": "cam"}],
        }
        assert _fail(client.delete("inputs/south-gate")) == (404, "input_not_found")

        _applied(owner, client, client.patch("inputs/north-gate", json={"name": "North"}))
        _applied(owner, client, client.delete("cameras/gate"))
        _applied(owner, client, client.delete("inputs/north-gate"))
        assert client.get("inputs").json()["inputs"] == []
        written = config.read_text()
        assert "inputs" not in written and "# cameras are added from the console" in written
        assert told() == [
            {"id": "north-gate", "change": "added"},
            {"id": "north-gate", "change": "changed"},
            {"id": "north-gate", "change": "removed"},
        ]


def test_api_refuses_invalid_input_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_control_v2_writes import _applied, _client

    owner = _saved(tmp_path, monkeypatch)
    with _client(owner) as client:
        assert _issues(client.post("inputs", json={"url": "rtsp://h/s"})) == [("id", "missing")]
        assert _issues(client.post("inputs", json={"id": "a"})) == [("url", "missing")]
        with_user = {"id": "a", "url": "rtsp://u:p@192.0.2.10/s"}
        assert _issues(client.post("inputs", json=with_user)) == [("url", "value_error")]
        assert _issues(client.post("inputs", json={"id": "a", "url": "rtsp://h/s", "port": 1})) == [
            ("port", "extra_forbidden")
        ]
        masked = {**INPUT, "auth": {"username": "operator", "password": "[REDACTED]"}}
        assert _fail(client.post("inputs", json=masked)) == (422, "redacted_input")
        assert client.get("inputs").json()["inputs"] == []

        _applied(owner, client, client.post("inputs", json=INPUT))
        assert _fail(client.put("inputs/other", json=INPUT)) == (422, "validation_failed")
        missing = {"id": "south-gate", "url": "rtsp://h/s"}
        assert _fail(client.put("inputs/south-gate", json=missing)) == (404, "input_not_found")
        assert _fail(client.patch("inputs/north-gate", json={})) == (422, "invalid_request")
        assert _issues(client.patch("inputs/north-gate", json={"url": "media/a.mp4"})) == [
            ("url", "value_error")
        ]
        stale = client.patch("inputs/north-gate", json={"name": "N"}, headers={"If-Match": "old"})
        assert _fail(stale) == (412, "revision_mismatch")


def test_api_probes_a_saved_input_at_its_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _applied, _client

    owner = _saved(tmp_path, monkeypatch)
    probed: list[str] = []

    def media_probe(camera, base, ffprobe) -> dict[str, Any]:
        probed.append(str(camera.source))
        return {"source": "input", "codec": "h264"}

    monkeypatch.setattr("vcam.diagnostics.media_probe", media_probe)
    with _client(owner) as client:
        _applied(owner, client, client.post("inputs", json=INPUT))
        _applied(owner, client, client.post("cameras", json=CAMERA))
        by_source = client.post("diagnostics/probe", json={"source": "input://north-gate/sub"})
        assert by_source.status_code == 200, by_source.json()
        by_sensor = client.post("diagnostics/probe", json={"camera": "gate", "sensor": "cam"})
        assert by_sensor.status_code == 200, by_sensor.json()
        assert probed == [
            "rtsp://operator:g%40te%2Fpa%3Ass%20%231@192.0.2.10/stream2",
            "rtsp://operator:g%40te%2Fpa%3Ass%20%231@192.0.2.10/stream1",
        ]
        unknown = client.post("diagnostics/probe", json={"source": "input://south-gate"})
        assert _fail(unknown) == (404, "input_not_found")
        assert _fail(client.post("diagnostics/probe", json={"source": "input://a/b/c"})) == (
            404,
            "input_not_found",
        )


def test_api_saves_inputs_only_in_a_version_2_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _client

    owner = _saved(tmp_path, monkeypatch, "cameras: []\n")
    with _client(owner) as client:
        assert client.get("inputs").json()["inputs"] == []
        assert _fail(client.post("inputs", json=INPUT)) == (409, "config_version_mismatch")


def _plays(camera_id: str, source: str) -> dict[str, Any]:
    # Disabled, so that no media admission reads the file.
    return {**_camera(source, camera_id=camera_id), "enabled": False}


def test_api_saves_file_and_capture_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_control_v2_writes import _applied, _client

    owner = _saved(tmp_path, monkeypatch)
    config = owner.config_path
    assert config is not None
    (tmp_path / "media").mkdir()
    (tmp_path / "media" / "gate.mp4").write_bytes(b"x" * 5)
    with _client(owner) as client:
        assert "file-inputs" in client.get("status").json()["capabilities"]
        preview = client.post("inputs", params={"dry_run": True}, json=FILE_INPUT)
        assert preview.status_code == 200, preview.json()
        assert not preview.json()["disruptive"] and config.read_text() == FILE

        _applied(owner, client, client.post("inputs", json=FILE_INPUT))
        _applied(owner, client, client.post("inputs", json=CAPTURE_INPUT))
        _applied(owner, client, client.post("inputs", json={"id": "open", "url": "rtsp://h/s"}))
        assert yaml.safe_load(config.read_text())["inputs"] == [
            FILE_INPUT,
            CAPTURE_INPUT,
            {"id": "open", "url": "rtsp://h/s"},
        ]

        clip, lane, network = client.get("inputs").json()["inputs"]
        modified = clip.pop("modified")
        assert modified.endswith("Z") and len(modified) == len("2026-01-01T00:00:00Z")
        assert clip == {
            "id": "gate-clip",
            "name": "Gate",
            "kind": "file",
            "url": None,
            "path": "media/gate.mp4",
            "auth": None,
            "renditions": [],
            "onvif": None,
            "in_use_by": [],
            "available": True,
            "size": 5,
        }
        # A file that is not there yet is saved, and says so.
        assert lane == {
            "id": "lane",
            "name": "lane",
            "kind": "capture",
            "url": None,
            "path": "captures/lane.pcapng",
            "auth": None,
            "renditions": [],
            "onvif": None,
            "in_use_by": [],
            "available": False,
            "size": None,
            "modified": None,
        }
        assert (network["kind"], network["path"]) == ("network", None)
        assert "available" not in network
        one = client.get("inputs/gate-clip").json()
        assert one == {"revision": owner.expected_revision, "input": {**clip, "modified": modified}}

        # Cameras play the file by its path, however they spell it.
        _applied(owner, client, client.post("cameras", json=_plays("relative", "media/gate.mp4")))
        spelled = str(tmp_path / "media" / "gate.mp4")
        _applied(owner, client, client.post("cameras", json=_plays("absolute", spelled)))
        _applied(owner, client, client.post("cameras", json=_plays("other", "media/door.mp4")))
        assert client.get("inputs/gate-clip").json()["input"]["in_use_by"] == [
            {"camera": "relative", "sensor": "cam"},
            {"camera": "absolute", "sensor": "cam"},
        ]
        assert client.get("inputs/lane").json()["input"]["in_use_by"] == []
        sensor = client.get("cameras/relative").json()["camera"]["sensors"][0]
        assert (sensor["kind"], sensor["source"]) == ("file", "media/gate.mp4")
        assert "input" not in sensor

        # A camera names the file, never the input.
        by_reference = _plays("by-reference", "input://gate-clip")
        assert _issues(client.post("cameras", json=by_reference)) == [("", "input_is_file")]
        probed = client.post("diagnostics/probe", json={"source": "input://gate-clip"})
        assert _fail(probed) == (422, "input_is_file")


def test_api_changing_a_file_input_restarts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _applied, _client

    owner = _saved(tmp_path, monkeypatch)
    config = owner.config_path
    assert config is not None

    def told() -> list[dict[str, Any]]:
        return [e["data"] for e in owner.events_v2.since(0) if e["event"] == "input"]

    with _client(owner) as client:
        _applied(owner, client, client.post("inputs", json=FILE_INPUT))
        _applied(owner, client, client.post("cameras", json=_plays("gate", "media/gate.mp4")))

        # A new name or a new path restarts nothing: the camera names the path.
        for change in ({"name": "North gate"}, {"path": "media/gate-v2.mp4"}):
            plan = client.patch("inputs/gate-clip", params={"dry_run": True}, json=change)
            assert plan.status_code == 200, plan.json()
            assert not plan.json()["disruptive"]
            assert plan.json()["cameras"] == [{"id": "gate", "effect": "none"}]
            _applied(owner, client, client.patch("inputs/gate-clip", json=change))
        moved = client.get("inputs/gate-clip").json()["input"]
        assert (moved["name"], moved["path"], moved["in_use_by"]) == (
            "North gate",
            "media/gate-v2.mp4",
            [],
        )
        assert client.get("cameras/gate").json()["camera"]["sensors"][0]["source"] == (
            "media/gate.mp4"
        )

        # What was read can be sent back: the read-only fields are dropped.
        stored = yaml.safe_load(config.read_text())["inputs"]
        assert stored == [{"id": "gate-clip", "name": "North gate", "path": "media/gate-v2.mp4"}]
        _applied(owner, client, client.put("inputs/gate-clip", json=moved))
        assert yaml.safe_load(config.read_text())["inputs"] == stored

        # An input keeps its kind.
        for change in ({"url": "rtsp://h/s"}, {"url": "rtsp://h/s", "path": None}):
            assert _issues(client.patch("inputs/gate-clip", json=change)) == [("url", "immutable")]
        as_camera = {"id": "gate-clip", "url": "rtsp://h/s"}
        assert _issues(client.put("inputs/gate-clip", json=as_camera)) == [("url", "immutable")]
        _applied(owner, client, client.post("inputs", json={"id": "open", "url": "rtsp://h/s"}))
        as_file = client.patch("inputs/open", json={"path": "media/a.mp4", "url": None})
        assert _issues(as_file) == [("path", "immutable")]
        assert _issues(client.patch("inputs/gate-clip", json={"path": None})) == [
            ("url", "missing")
        ]
        with_auth = client.patch("inputs/gate-clip", json={"auth": INPUT["auth"]})
        assert _issues(with_auth) == [("", "value_error")]
        assert _issues(client.patch("inputs/gate-clip", json={"path": "notes.txt"})) == [
            ("path", "value_error")
        ]

        # One file is saved once, whatever its spelling.
        spelled = str(tmp_path / "media" / "gate-v2.mp4")
        assert _issues(client.post("inputs", json={"id": "twin", "path": spelled})) == [
            ("path", "duplicate_path")
        ]
        _applied(owner, client, client.post("inputs", json={"id": "twin", "path": "media/b.mp4"}))
        assert _issues(client.patch("inputs/twin", json={"path": spelled})) == [
            ("path", "duplicate_path")
        ]

        # Removed only when no sensor plays its path.
        _applied(owner, client, client.patch("inputs/gate-clip", json={"path": "media/gate.mp4"}))
        refused = client.delete("inputs/gate-clip")
        assert _fail(refused) == (409, "input_in_use")
        assert refused.json()["error"]["details"] == {
            "cameras": ["gate"],
            "in_use_by": [{"camera": "gate", "sensor": "cam"}],
        }
        _applied(owner, client, client.delete("cameras/gate"))
        _applied(owner, client, client.delete("inputs/gate-clip"))
        assert [item["id"] for item in client.get("inputs").json()["inputs"]] == ["open", "twin"]
        assert [e for e in told() if e["id"] == "gate-clip"] == [
            {"id": "gate-clip", "change": "added"},
            {"id": "gate-clip", "change": "changed"},
            {"id": "gate-clip", "change": "changed"},
            {"id": "gate-clip", "change": "changed"},
            {"id": "gate-clip", "change": "removed"},
        ]
