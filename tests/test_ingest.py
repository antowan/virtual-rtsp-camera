"""Simulator feeds (capability ``ingest-feeds``): /api/v2/ingest and its manifest."""

import time
from pathlib import Path
from typing import Any

import pytest

from vcam import ingest
from vcam.control import _IngestPaths
from vcam.model_v2 import StackV2
from vcam.models import IngestSpec

PATHS = {
    "sim/anpr-front": {"name": "sim/anpr-front", "ready": True, "tracks": ["H264"]},
    "sim/overview": {"name": "sim/overview", "ready": False, "tracks": None},
    "sim/": {"name": "sim/", "ready": True},
    "other/cam": {"name": "other/cam", "ready": True, "tracks": ["H264"]},
}


def _stack(*sources: str, port: int = 8554) -> StackV2:
    return StackV2.model_validate(
        {
            "version": 2,
            "cameras": [
                {
                    "id": f"cam{index}",
                    "port": port,
                    "sensors": [{"id": "cam", "source": source}],
                    "streams": [{"name": "main", "sensor": "cam"}],
                }
                for index, source in enumerate(sources)
            ],
        }
    )


def _manifest(*cameras: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"schema": "eais-sim-streams/1", "cameras": list(cameras), **extra}


def _camera(camera_id: str = "anpr-front", **fields: Any) -> dict[str, Any]:
    return {
        "id": camera_id,
        "label": "ANPR front",
        "ingest_url": f"rtsp://127.0.0.1:8654/sim/{camera_id}",
        "codec": "h264",
        "width": 1920,
        "height": 1080,
        "fps": 30,
        "gop": 30,
        "stream": {"state": "publishing"},
        **fields,
    }


def test_feeds_are_the_sim_paths_of_the_path_list() -> None:
    assert ingest.published_feeds(PATHS) == {
        "anpr-front": {"ready": True, "tracks": ["H264"]},
        "overview": {"ready": False, "tracks": []},
    }
    assert ingest.published_feeds({}) == {}
    # Whatever the server reports as tracks, a feed lists names.
    odd = {"sim/a": {"ready": 1, "tracks": ["H264", {"codec": "Opus"}, 3]}}
    assert ingest.published_feeds(odd) == {"a": {"ready": True, "tracks": ["H264"]}}


def test_view_without_an_ingest_lists_nothing() -> None:
    assert ingest.ingest_view(None, ingest.published_feeds(PATHS), _stack()) == {
        "enabled": False,
        "feeds": [],
    }


def test_view_describes_the_ingest_and_who_reads_each_feed() -> None:
    stack = _stack(
        "rtsp://127.0.0.1:8654/sim/anpr-front",
        "rtsp://localhost:8654/sim/anpr-front",
        "rtsp://127.0.0.1:8654/sim/silent",
        "rtsp://camera.example:8654/sim/anpr-front",
        "rtsp://127.0.0.1:9000/sim/anpr-front",
        "rtsp://127.0.0.1:8654/live/anpr-front",
    )
    view = ingest.ingest_view(
        IngestSpec(password="secret"), ingest.published_feeds(PATHS), stack, "10.0.0.5"
    )
    assert "secret" not in str(view)
    assert {key: value for key, value in view.items() if key != "feeds"} == {
        "enabled": True,
        "host": "127.0.0.1",
        "rtsp_port": 8654,
        # An ingest on loopback is published to on loopback, whoever asks.
        "publish_url": "rtsp://sim@127.0.0.1:8654/sim/<camera-id>",
        "password_set": True,
    }
    assert view["feeds"] == [
        {
            "id": "anpr-front",
            "path": "sim/anpr-front",
            "source": "rtsp://127.0.0.1:8654/sim/anpr-front",
            "ready": True,
            "tracks": ["H264"],
            "in_use_by": [
                {"camera": "cam0", "sensor": "cam"},
                {"camera": "cam1", "sensor": "cam"},
            ],
        },
        {
            "id": "overview",
            "path": "sim/overview",
            "source": "rtsp://127.0.0.1:8654/sim/overview",
            "ready": False,
            "tracks": [],
            "in_use_by": [],
        },
        # A feed a camera reads is listed while it does not publish.
        {
            "id": "silent",
            "path": "sim/silent",
            "source": "rtsp://127.0.0.1:8654/sim/silent",
            "ready": False,
            "tracks": [],
            "in_use_by": [{"camera": "cam2", "sensor": "cam"}],
        },
    ]


@pytest.mark.parametrize(
    ("host", "asked", "publish", "source"),
    [
        (
            "0.0.0.0",
            None,
            "rtsp://sim@127.0.0.1:9000/sim/<camera-id>",
            "rtsp://127.0.0.1:9000/sim/a",
        ),
        (
            "0.0.0.0",
            "sim-host.lan",
            "rtsp://sim@sim-host.lan:9000/sim/<camera-id>",
            "rtsp://127.0.0.1:9000/sim/a",
        ),
        (
            "::",
            "[fd00::5]",
            "rtsp://sim@[fd00::5]:9000/sim/<camera-id>",
            "rtsp://127.0.0.1:9000/sim/a",
        ),
        ("::1", "10.0.0.5", "rtsp://sim@[::1]:9000/sim/<camera-id>", "rtsp://[::1]:9000/sim/a"),
        (
            "192.168.1.20",
            "10.0.0.5",
            "rtsp://sim@192.168.1.20:9000/sim/<camera-id>",
            "rtsp://192.168.1.20:9000/sim/a",
        ),
    ],
)
def test_addresses_follow_where_the_ingest_listens(
    host: str, asked: str | None, publish: str, source: str
) -> None:
    spec = IngestSpec(host=host, rtsp_port=9000, password="secret")
    view = ingest.ingest_view(spec, {"a": {"ready": True, "tracks": []}}, _stack(source), asked)
    assert view["publish_url"] == publish
    assert view["feeds"][0]["source"] == source
    assert view["feeds"][0]["in_use_by"] == [{"camera": "cam0", "sensor": "cam"}]


def test_manifest_becomes_version_2_cameras() -> None:
    manifest = _manifest(
        _camera(),
        _camera("overview", codec="hevc", width=1280, height=720, fps=12.5),
        _camera("far", ingest_url="rtsp://sim-host.lan:8654/sim/far"),
        _camera("udp", ingest_url="udp://127.0.0.1:5000"),
        generated_at="2026-12-01T00:00:00Z",
    )
    cameras = ingest.manifest_cameras(manifest, IngestSpec(host="0.0.0.0", password="secret"))
    assert cameras[0] == {
        "id": "anpr-front",
        "sensors": [{"id": "cam", "source": "rtsp://127.0.0.1:8654/sim/anpr-front"}],
        "streams": [
            {
                "name": "main",
                "sensor": "cam",
                "video": {"codec": "h264", "resolution": "1920x1080", "fps": 30},
            }
        ],
    }
    assert cameras[1]["streams"][0]["video"] == {
        "codec": "h265",
        "resolution": "1280x720",
        "fps": 12.5,
    }
    # The simulator publishes to this engine by another name: the camera reads it locally.
    assert cameras[2]["sensors"][0]["source"] == "rtsp://127.0.0.1:8654/sim/far"
    assert cameras[3]["sensors"][0]["source"] == "udp://127.0.0.1:5000"
    # Each one is a camera the engine accepts.
    StackV2.model_validate({"version": 2, "cameras": cameras})


def test_manifest_urls_are_kept_when_they_are_not_this_ingest() -> None:
    manifest = _manifest(_camera("far", ingest_url="rtsp://sim-host.lan:8654/sim/far"))
    for spec in (None, IngestSpec(rtsp_port=9000)):
        assert ingest.manifest_cameras(manifest, spec)[0]["sensors"][0]["source"] == (
            "rtsp://sim-host.lan:8654/sim/far"
        )


@pytest.mark.parametrize(
    ("manifest", "path", "code"),
    [
        ({"schema": "eais-sim-streams/2", "cameras": [_camera()]}, "schema", "literal_error"),
        (_manifest(), "cameras", "too_short"),
        ({"schema": "eais-sim-streams/1"}, "cameras", "missing"),
        (_manifest(_camera(width=0)), "cameras.0.width", "greater_than"),
        (_manifest(_camera(width=1920.5)), "cameras.0.width", "int_type"),
        (_manifest(_camera(fps="30")), "cameras.0.fps", "float_type"),
        (_manifest(_camera(codec="av1")), "cameras.0.codec", "literal_error"),
        (_manifest(_camera(ingest_url="/tmp/clip.mp4")), "cameras.0.ingest_url", "value_error"),
        (_manifest(_camera(), _camera("bad id")), "cameras.1.id", "value_error"),
        (_manifest(_camera(), _camera()), "cameras.1.id", "duplicate_id"),
        (
            _manifest(*(_camera(f"c{index}") for index in range(257))),
            "cameras",
            "too_long",
        ),
    ],
)
def test_manifest_errors_name_the_field(manifest: dict[str, Any], path: str, code: str) -> None:
    with pytest.raises(ingest.ManifestError) as caught:
        ingest.manifest_cameras(manifest, IngestSpec())
    assert (path, code) in [(e["path"], e["code"]) for e in caught.value.errors]


def test_path_reads_keep_the_last_answer_and_forget_a_replaced_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: list[dict[str, dict[str, Any]] | None] = []
    monkeypatch.setattr(_IngestPaths, "_read", staticmethod(lambda url: answers.pop(0)))
    monkeypatch.setattr(_IngestPaths, "RETRY_S", 0.0)
    paths = _IngestPaths()

    def settle(target: tuple[str, int | None] | None) -> dict[str, dict[str, Any]]:
        deadline = time.monotonic() + 2
        paths.sample(target)
        while paths.pending is not None and not paths.pending.done():
            assert time.monotonic() < deadline
            time.sleep(0.005)
        return paths.sample(target) if paths.pending is not None else paths.paths

    try:
        assert paths.sample(None) == {}
        first = ("http://127.0.0.1:9997", 100)
        answers[:] = [{"sim/a": {"ready": True}}, None, None]
        assert settle(first) == {"sim/a": {"ready": True}}
        # The server did not answer: what it last said still stands.
        assert settle(first) == {"sim/a": {"ready": True}}
        # A new server process has no publisher until one connects.
        assert paths.sample(("http://127.0.0.1:9997", 200)) == {}
        assert paths.sample(None) == {}
    finally:
        paths.close()


pytest.importorskip("fastapi")

INGEST_FILE = """\
version: 2
# the simulator publishes here
ingest: {}
cameras:
  - id: gate
    sensors:
      - id: cam
        source: rtsp://127.0.0.1:8654/sim/anpr-front
    streams:
      - {name: main, sensor: cam}
"""


def _fail(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


def test_api_lists_feeds_and_says_when_they_start_and_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _client, _owner

    owner = _owner(tmp_path, monkeypatch, INGEST_FILE)
    listed: dict[str, dict[str, Any]] = {}
    monkeypatch.setattr(owner._ingest_paths, "sample", lambda target: listed)

    def events() -> list[dict[str, Any]]:
        return [e["data"] for e in owner.events_v2.since(0) if e["event"] == "ingest"]

    with _client(owner) as client:
        assert "ingest-feeds" in client.get("status").json()["capabilities"]
        quiet = client.get("ingest").json()
        assert quiet["enabled"] and quiet["publish_url"] == (
            "rtsp://sim@127.0.0.1:8654/sim/<camera-id>"
        )
        assert [(f["id"], f["ready"]) for f in quiet["feeds"]] == [("anpr-front", False)]
        assert events() == []

        listed = dict(PATHS)
        owner.tick(owner.supervisor)
        feeds = client.get("ingest", params={"host": "10.0.0.5"}).json()["feeds"]
        assert [(f["id"], f["ready"], f["in_use_by"]) for f in feeds] == [
            ("anpr-front", True, [{"camera": "gate", "sensor": "cam"}]),
            ("overview", False, []),
        ]
        assert events() == [{"id": "anpr-front", "ready": True}]

        owner.tick(owner.supervisor)
        assert len(events()) == 1
        listed = {"sim/overview": {"ready": True, "tracks": ["H265"]}}
        owner.tick(owner.supervisor)
        assert events()[1:] == [
            {"id": "overview", "ready": True},
            {"id": "anpr-front", "ready": False},
        ]
        assert _fail(client.get("ingest", params={"host": "bad host"})) == (
            422,
            "invalid_display_host",
        )


def test_api_converts_a_manifest_and_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _client, _owner

    owner = _owner(tmp_path, monkeypatch, INGEST_FILE)
    config = owner.config_path
    assert config is not None
    with _client(owner) as client:
        manifest = _manifest(_camera("far", ingest_url="rtsp://sim-host.lan:8654/sim/far"))
        answer = client.post("ingest/manifest", json=manifest)
        assert answer.status_code == 200, answer.json()
        assert answer.json() == {
            "cameras": [
                {
                    "id": "far",
                    "sensors": [{"id": "cam", "source": "rtsp://127.0.0.1:8654/sim/far"}],
                    "streams": [
                        {
                            "name": "main",
                            "sensor": "cam",
                            "video": {"codec": "h264", "resolution": "1920x1080", "fps": 30},
                        }
                    ],
                }
            ]
        }
        assert config.read_text() == INGEST_FILE
        assert [c["id"] for c in client.get("cameras").json()["cameras"]] == ["gate"]

        refused = client.post("ingest/manifest", json=_manifest(_camera("bad id")))
        assert _fail(refused) == (422, "validation_failed")
        assert refused.json()["error"]["details"]["errors"][0]["path"] == "cameras.0.id"
        assert _fail(client.post("ingest/manifest", json=[1])) == (422, "invalid_request")


def test_api_turns_the_ingest_on_through_a_plan_that_restarts_the_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _applied, _client, _owner

    text = "version: 2\n# cameras are added from the console\ncameras: []\n"
    owner = _owner(tmp_path, monkeypatch, text)
    config = owner.config_path
    assert config is not None
    with _client(owner) as client:
        assert client.get("ingest").json() == {"enabled": False, "feeds": []}

        preview = client.put("ingest", params={"dry_run": True}, json={})
        assert preview.status_code == 200, preview.json()
        assert preview.json()["disruptive"]
        assert config.read_text() == text
        assert _fail(client.put("ingest", json={})) == (409, "disruption_required")
        assert config.read_text() == text

        _applied(owner, client, client.put("ingest", params={"allow_disruption": True}, json={}))
        written = config.read_text()
        assert "ingest: {}" in written and written.index("ingest:") < written.index("cameras:")
        assert "# cameras are added from the console" in written
        assert client.get("ingest").json()["rtsp_port"] == 8654

        # A password is stored, never read back, and kept by a change that leaves it out.
        allowed = {"allow_disruption": True}
        body = {"host": "0.0.0.0", "password": "s3cret-pass"}
        _applied(owner, client, client.put("ingest", params=allowed, json=body))
        _applied(owner, client, client.put("ingest", params=allowed, json={"rtsp_port": 9000}))
        view = client.get("ingest").json()
        assert (view["host"], view["rtsp_port"], view["password_set"]) == ("0.0.0.0", 9000, True)
        assert "s3cret-pass" not in str(view)
        assert owner.target_stack.ingest == IngestSpec(
            host="0.0.0.0", rtsp_port=9000, password="s3cret-pass"
        )

        _applied(owner, client, client.delete("ingest", params=allowed))
        assert "ingest" not in config.read_text()
        assert client.get("ingest").json() == {"enabled": False, "feeds": []}


@pytest.mark.parametrize(
    ("body", "path"),
    [
        ({"port": 8654}, "port"),
        ({"rtsp_port": 0}, "rtsp_port"),
        ({"rtsp_port": "8654x"}, "rtsp_port"),
        ({"host": "0.0.0.0"}, ""),
    ],
)
def test_api_refuses_invalid_ingest_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any], path: str
) -> None:
    from test_control_v2_writes import _client, _owner

    owner = _owner(tmp_path, monkeypatch, "version: 2\ncameras: []\n")
    with _client(owner) as client:
        refused = client.put("ingest", params={"allow_disruption": True}, json=body)
        assert _fail(refused) == (422, "validation_failed")
        assert refused.json()["error"]["details"]["errors"][0]["path"] == path
        assert client.get("ingest").json() == {"enabled": False, "feeds": []}


def test_api_changes_the_ingest_only_in_a_version_2_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _client, _owner

    owner = _owner(tmp_path, monkeypatch, "ingest: {}\ncameras: []\n")
    with _client(owner) as client:
        # Reading works on any file.
        assert client.get("ingest").json()["enabled"]
        assert _fail(client.put("ingest", params={"dry_run": True}, json={})) == (
            409,
            "config_version_mismatch",
        )
        assert _fail(client.delete("ingest", params={"dry_run": True})) == (
            409,
            "config_version_mismatch",
        )
        refused = client.put("ingest", json={"password": "[REDACTED]"})
        assert _fail(refused) == (422, "redacted_input")
