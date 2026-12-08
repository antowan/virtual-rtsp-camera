"""Saved inputs (capability ``network-inputs``): the ``inputs`` section and ``input://``."""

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
            "url": "rtsp://192.0.2.10/stream1",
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
            "url": "rtsp://h/s",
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
