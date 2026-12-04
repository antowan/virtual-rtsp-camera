"""The control API v2 client and the CLI commands that use it, against a real listener."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from vcam import cli
from vcam.config import parse_stack_text
from vcam.config_store import ConfigStore
from vcam.control import Controller
from vcam.control_client import ControlClient, ControlClientError
from vcam.control_client_v2 import ControlClientV2, _path, served_versions
from vcam.probe import MediaInfo
from vcam.supervisor import Supervisor
from vcam.synchronized import CopySource

pytest.importorskip("fastapi")
from vcam.control_api import ControlServer

runner = CliRunner()

V2 = (
    "version: 2\n"
    "control: {enabled: true, port: 0}\n"
    "cameras:\n"
    "  - id: gate\n"
    "    name: North gate\n"
    "    enabled: false\n"
    "    sensors: [{id: cam, source: gate.mp4}]\n"
    "    streams: [{name: main, sensor: cam}]\n"
    "  - id: door\n"
    "    enabled: false\n"
    "    sensors: [{id: cam, source: door.mp4}]\n"
    "    streams: [{name: main, sensor: cam}]\n"
)

RUNNING = (
    "version: 2\n"
    "control: {enabled: true, port: 0}\n"
    "cameras:\n"
    "  - id: front\n"
    "    sensors: [{id: cam, source: front.mp4}]\n"
    "    streams: [{name: main, sensor: cam}]\n"
    "  - id: side\n"
    "    sensors: [{id: cam, source: side.mp4}]\n"
    "    streams: [{name: main, sensor: cam}]\n"
)

V1 = (
    "control: {enabled: true, port: 0}\n"
    "cameras: [{name: lobby, source: lobby.mp4, enabled: false}]\n"
)


class Engine:
    def __init__(self, owner: Controller, server: ControlServer, token_file: Path) -> None:
        self.owner = owner
        self.endpoint = server.endpoint
        self.token_file = token_file

    def client(self) -> ControlClientV2:
        return ControlClientV2.connect(self.endpoint, token=self.owner.token)

    def cli(self, *args: str) -> Any:
        return runner.invoke(
            cli.app, [*args, "--endpoint", self.endpoint, "--token-file", str(self.token_file)]
        )


@pytest.fixture
def media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Admit every .mp4 as 25 fps H.264, without ffprobe."""

    def admit(path: Path) -> CopySource:
        return CopySource(path, Fraction(25), (), (0,), 1, "x")

    monkeypatch.setattr("vcam.reconcile.probe", lambda p, **kw: MediaInfo(path=p, codec="h264"))
    monkeypatch.setattr("vcam.synchronized.admit_source", admit)
    for name in ("front.mp4", "side.mp4", "gate.mp4", "door.mp4"):
        (tmp_path / name).touch()


def _serve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> Iterator[Engine]:
    monkeypatch.setenv("VCAM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("COLUMNS", "240")
    for name in ("VCAM_ENDPOINT", "VCAM_CONTROL_ENDPOINT", "VCAM_CONTROL_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "cameras.yaml"
    document = ConfigStore(config).commit(text, expected_revision=None)
    stack = parse_stack_text(text, config, allow_empty=True)
    runtime = Supervisor(stack, None, work_dir=tmp_path / "runtime", allow_empty=True)
    owner = Controller(
        runtime, config, effective=lambda s: s, spec=stack.control, revision=document.revision
    )
    owner.tick(runtime)
    token_file = tmp_path / "operator.token"
    token_file.touch(mode=0o600)
    token_file.write_text(owner.token + "\n")

    # The engine loop is not running: apply queued changes as it would.
    stop = threading.Event()

    def drain() -> None:
        while not stop.wait(0.02):
            runtime._drain_commands()

    worker = threading.Thread(target=drain, daemon=True)
    server = ControlServer(owner)
    server.start()
    worker.start()
    try:
        yield Engine(owner, server, token_file)
    finally:
        stop.set()
        worker.join()
        server.stop()


@pytest.fixture
def engine(tmp_path, monkeypatch, media) -> Iterator[Engine]:
    yield from _serve(tmp_path, monkeypatch, V2)


@pytest.fixture
def running(tmp_path, monkeypatch, media) -> Iterator[Engine]:
    yield from _serve(tmp_path, monkeypatch, RUNNING)


@pytest.fixture
def v1_engine(tmp_path, monkeypatch) -> Iterator[Engine]:
    yield from _serve(tmp_path, monkeypatch, V1)


def _yaml(engine: Engine) -> str:
    assert engine.owner.config_path is not None
    return engine.owner.config_path.read_text()


# -- discovery ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "versions"),
    [
        ({"api_version": 1, "api_versions": [1, 2]}, [1, 2]),
        ({"api_version": 1}, [1]),  # predates v2
        ({"api_version": 1, "api_versions": "1,2"}, []),
        ({"api_versions": [1, True, "2", 2]}, [1, 2]),
        (None, []),
    ],
)
def test_served_versions_reads_only_what_the_engine_reports(status, versions) -> None:
    assert served_versions(status) == versions


def test_connect_refuses_an_engine_that_serves_only_v1(monkeypatch) -> None:
    seen = []

    def request(_client, method, path, *args, **kwargs):
        seen.append((_client.base_url, method, path))
        return {"api_version": 1, "instance_id": "old"}

    monkeypatch.setattr(ControlClient, "request", request)
    with pytest.raises(ControlClientError) as failure:
        ControlClientV2.connect("http://127.0.0.1:9", token="t")
    assert failure.value.code == "unsupported_api"
    assert seen == [("http://127.0.0.1:9/api/v1", "GET", "status")]


def test_version_specific_clients_share_credentials_and_validate_endpoints() -> None:
    v1 = ControlClient("http://localhost:8080/api/v1/", token="t", timeout=3)
    v2 = v1.for_version(2)
    assert (v2.base_url, v2.api_version, v2.timeout) == ("http://localhost:8080/api/v2", 2, 3)
    assert v2._url("/api/v2/cameras/gate") == "http://localhost:8080/api/v2/cameras/gate"
    assert v1.for_version(1) is v1
    with pytest.raises(ValueError):
        ControlClient("http://localhost:8080/api/v3", token="t")
    with pytest.raises(ValueError):
        ControlClient("http://localhost:8080", token="t", api_version=3)


def test_query_flags_keep_zero_and_drop_only_none_and_false() -> None:
    assert (
        _path("logs", limit=0, since=None, level=False, follow=True) == "logs?limit=0&follow=true"
    )
    assert _path("cameras", dry_run=False, allow_disruption=None) == "cameras"


def test_waiting_backs_off_to_one_poll_a_second(monkeypatch) -> None:
    states = iter(["running"] * 8 + ["succeeded"])
    naps: list[float] = []
    monkeypatch.setattr(
        ControlClient, "request", lambda *a, **k: {"id": "op", "status": next(states)}
    )
    monkeypatch.setattr("vcam.control_client.time.sleep", naps.append)
    assert ControlClient("http://127.0.0.1:9", token="t").wait("op")["status"] == "succeeded"
    assert naps[0] == pytest.approx(0.2) and naps[-1] == pytest.approx(1.0)
    assert naps == sorted(naps)


def test_local_argument_checks_send_nothing(monkeypatch) -> None:
    monkeypatch.setattr(ControlClient, "request", lambda *a, **k: pytest.fail("sent a request"))
    client = ControlClientV2("http://127.0.0.1:9", token="t")
    with pytest.raises(ValueError):
        client.apply({"plan_id": "p"})  # no base_revision
    with pytest.raises(ValueError):
        client.probe("a.mp4", camera="gate", sensor="cam")
    with pytest.raises(ValueError):
        client.probe(camera="gate")


# -- the client ----------------------------------------------------------------------------


def test_client_creates_edits_and_removes_cameras_and_scenes(engine: Engine) -> None:
    client = engine.client()
    assert {"cameras", "scenes", "v2-writes"} <= client.capabilities
    assert client.config()["version"] == 2
    assert [c["id"] for c in client.cameras()] == ["gate", "door"]

    yard = {
        "id": "yard",
        "enabled": False,
        "sensors": [{"id": "cam", "source": "yard.mp4"}],
        "streams": [{"name": "main", "sensor": "cam"}],
    }
    before = _yaml(engine)
    plan = client.create_camera(yard, dry_run=True)
    assert {"id": "yard", "effect": "add"} in plan["cameras"] and not plan["disruptive"]
    assert _yaml(engine) == before  # a dry run changes nothing

    assert client.create_camera(yard)["status"] == "succeeded"
    assert client.camera("yard")["streams"][0]["path"] == "yard/main"
    client.patch_camera("yard", {"name": "Yard"})
    assert client.camera("yard")["name"] == "Yard"

    client.put_scene("entrance", {"cameras": ["gate", "door"]})
    assert client.scene("entrance")["cameras"] == ["gate", "door"]
    assert client.camera("gate")["scene"] == "entrance"
    client.delete_scene("entrance")
    assert client.scenes() == []

    client.delete_camera("yard")
    assert [c["id"] for c in client.cameras()] == ["gate", "door"]
    assert "yard" not in _yaml(engine)


def test_client_change_against_a_stale_revision_is_refused(engine: Engine) -> None:
    client = engine.client()
    stale = client.revision()
    client.patch_camera("gate", {"name": "Gate"})
    with pytest.raises(ControlClientError) as failure:
        client.patch_camera("door", {"name": "Door"}, revision=stale)
    assert (failure.value.status, failure.value.code) == (412, "revision_mismatch")
    assert "Door" not in _yaml(engine)


def test_reads_record_the_revision_a_change_can_be_made_against(engine: Engine) -> None:
    client = engine.client()
    assert client.seen_revision is None
    client.cameras()
    read = client.seen_revision
    assert read == client.revision()
    client.patch_camera("gate", {"name": "Gate"}, revision=read)
    client.camera("gate")
    assert client.seen_revision not in (None, read)


def test_client_can_return_before_an_operation_settles(engine: Engine) -> None:
    client = engine.client()
    op = client.patch_camera("gate", {"name": "Gate"}, wait=False)
    assert op["status"] in {"queued", "running", "succeeded"}
    assert client.wait(op["id"])["status"] == "succeeded"
    assert client.camera("gate")["name"] == "Gate"


def test_client_reports_the_plan_of_a_disruptive_change(running: Engine) -> None:
    client = running.client()
    before = _yaml(running)
    with pytest.raises(ControlClientError) as failure:
        client.put_scene("lane", {"cameras": ["front", "side"]})
    assert failure.value.code == "disruption_required"
    plan = failure.value.details["plan"]
    assert plan["disruptive"] and {"id": "lane", "effect": "form"} in plan["scenes"]
    assert _yaml(running) == before


def test_client_rejects_an_unknown_id_with_the_engine_error(engine: Engine) -> None:
    with pytest.raises(ControlClientError) as failure:
        engine.client().camera("nope")
    assert (failure.value.status, failure.value.code) == (404, "camera_not_found")
    with pytest.raises(ValueError):
        engine.client().camera("")


# -- the CLI ---------------------------------------------------------------------------------


def test_cli_status_says_it_changes_a_v2_config_through_v2(engine: Engine) -> None:
    result = engine.cli("status")
    assert result.exit_code == 0, result.stderr
    assert "v1, v2 (this CLI changes it through v2)" in result.stdout


def test_cli_manages_cameras_by_id_on_a_v2_config(engine: Engine) -> None:
    listed = engine.cli("camera", "list", "--json")
    assert listed.exit_code == 0, listed.stderr
    assert [c["id"] for c in json.loads(listed.stdout)["cameras"]] == ["gate", "door"]

    # By display name, as long as exactly one camera has it.
    shown = engine.cli("camera", "get", "North gate")
    assert shown.exit_code == 0 and json.loads(shown.stdout)["id"] == "gate"

    added = engine.cli("camera", "add", "yard.mp4", "--name", "yard", "--disabled")
    assert added.exit_code == 0, added.stderr
    assert "added yard to the running instance and its config" in added.stdout
    yard = engine.client().camera("yard")
    assert yard["sensors"][0]["source"] == "yard.mp4"  # sent as typed to a named endpoint
    assert [s["name"] for s in yard["streams"]] == ["main"]

    preview = engine.cli("camera", "edit", "yard", "--set", "name=Yard", "--dry-run")
    assert preview.exit_code == 0 and "dry run: nothing changed" in preview.stdout
    assert engine.client().camera("yard")["name"] == "yard"

    edited = engine.cli("camera", "edit", "yard", "--set", "name=Yard")
    assert edited.exit_code == 0 and "updated yard" in edited.stdout
    assert engine.client().camera("yard")["name"] == "Yard"

    removed = engine.cli("camera", "remove", "yard")
    assert removed.exit_code == 0 and "removed yard" in removed.stdout
    assert "yard" not in _yaml(engine)

    missing = engine.cli("camera", "get", "nope")
    assert missing.exit_code == 1 and "no camera with ID or name 'nope'" in missing.stderr


def test_cli_change_reads_the_config_once_and_writes_what_it_read(
    engine: Engine, monkeypatch
) -> None:
    sent: list[tuple[str, str]] = []
    real = ControlClient._open

    def counted(self, request, timeout):
        sent.append((request.get_method(), request.full_url.split("/api/", 1)[1]))
        return real(self, request, timeout)

    monkeypatch.setattr(ControlClient, "_open", counted)
    edited = engine.cli("camera", "edit", "gate", "--set", "name=Gate")
    assert edited.exit_code == 0, edited.stderr
    calls = [c for c in sent if not c[1].startswith("v2/operations/")]
    assert calls == [
        ("GET", "v1/status"),
        ("GET", "v2/status"),
        ("GET", "v2/config"),
        ("GET", "v2/cameras"),
        ("PATCH", "v2/cameras/gate"),
    ]


def test_cli_change_fails_when_the_config_changes_after_it_was_read(
    engine: Engine, monkeypatch
) -> None:
    other = engine.client()
    real = ControlClientV2.cameras

    def then_someone_edits(self):
        cameras = real(self)
        if self is not other:
            other.patch_camera("door", {"name": "Door"})
        return cameras

    monkeypatch.setattr(ControlClientV2, "cameras", then_someone_edits)
    refused = engine.cli("camera", "edit", "gate", "--set", "name=Gate")
    assert refused.exit_code == 2 and "run it again" in refused.stderr
    assert "Gate" not in _yaml(engine) and "Door" in _yaml(engine)


def test_cli_scene_commands_form_list_and_dissolve(engine: Engine) -> None:
    formed = engine.cli("scene", "set", "entrance", "--camera", "gate", "--camera", "door")
    assert formed.exit_code == 0, formed.stderr
    listed = engine.cli("scene", "list", "--json")
    assert json.loads(listed.stdout)["scenes"][0]["cameras"] == ["gate", "door"]
    table = engine.cli("scene", "list")
    assert "entrance" in table.stdout and "gate, door" in table.stdout

    removed = engine.cli("scene", "remove", "entrance")
    assert removed.exit_code == 0 and engine.client().scenes() == []
    assert engine.cli("scene", "set", "empty").exit_code == 2


def test_cli_refuses_an_unacknowledged_disruption_and_shows_the_plan(running: Engine) -> None:
    before = _yaml(running)
    refused = running.cli("scene", "set", "lane", "--camera", "front", "--camera", "side")
    assert refused.exit_code == 2 and not refused.stdout
    assert "form     scene lane" in refused.stderr
    assert "--allow-disruption" in refused.stderr
    assert _yaml(running) == before


def test_cli_plans_a_v2_document_through_v2(engine: Engine, tmp_path: Path) -> None:
    proposed = tmp_path / "proposed.yaml"
    proposed.write_text(V2.replace("name: North gate", "name: Gate"))
    planned = engine.cli("config", "plan", str(proposed))
    assert planned.exit_code == 0, planned.stderr
    assert "update   camera gate" in planned.stdout

    shown = engine.cli("config", "show")
    assert shown.exit_code == 0 and "id: gate" in shown.stdout


def test_cli_keeps_v1_on_a_v1_config(v1_engine: Engine) -> None:
    listed = v1_engine.cli("camera", "list", "--json")
    assert listed.exit_code == 0, listed.stderr
    assert json.loads(listed.stdout)["cameras"][0]["name"] == "lobby"
    assert "v1, v2" in v1_engine.cli("status").stdout
    assert "through v2" not in v1_engine.cli("status").stdout

    scenes = v1_engine.cli("scene", "list")
    assert scenes.exit_code == 2 and "needs a version 2 config" in scenes.stderr
    preview = v1_engine.cli("camera", "edit", "lobby", "--set", "loop=false", "--dry-run")
    assert preview.exit_code == 2 and "--dry-run needs a version 2 config" in preview.stderr
