"""Phase 5a: per-camera credentials (v2 ``cameras[].auth``)."""

from pathlib import Path

import pytest
import yaml

from vcam.config import parse_stack_text
from vcam.errors import ConfigError
from vcam.mediamtx import ServerInstance, build_auth_users, render_server_config
from vcam.model_v2 import StackV2, to_v1
from vcam.models import AuthSpec, CameraSpec, CameraStack, ReplaySpec, ServerSpec
from vcam.reconcile import plan_changes

pytest.importorskip("fastapi")
from test_control_v2_writes import _applied, _client, _owner

LOCAL = ["127.0.0.1", "::1"]
OP = AuthSpec(username="op", password="pw1")

PROTECTED = (
    "version: 2\n"
    "control: {enabled: true, port: 0}\n"
    "cameras:\n"
    "  - id: gate\n"
    "    enabled: false\n"
    "    auth: {username: op, password: pw1}  # device login\n"
    "    sensors: [{id: cam, source: gate.mp4}]\n"
    "    streams: [{name: main, sensor: cam}, {name: sub, sensor: cam}]\n"
    "  - id: yard\n"
    "    enabled: false\n"
    "    sensors: [{id: cam, source: yard.mp4}]\n"
    "    streams: [{name: main, sensor: cam}]\n"
)


def _camera(name: str, auth: AuthSpec | None = None) -> CameraSpec:
    return CameraSpec(name=name, source=Path("clip.mp4"), auth=auth)


def _reads(users: list[dict], user: str) -> set[str]:
    return {
        p["path"]
        for u in users
        if u["user"] == user
        for p in u["permissions"]
        if p["action"] == "read"
    }


# ---------------------------------------------------------------------------
# MediaMTX reader list
# ---------------------------------------------------------------------------


def test_without_camera_credentials_the_reader_list_is_unchanged() -> None:
    for server in (ServerSpec(), ServerSpec(auth=OP)):
        assert build_auth_users(server, [_camera("a"), _camera("b")]) == build_auth_users(server)


def test_camera_credentials_scope_reads_to_paths_and_publishing_to_loopback() -> None:
    users = build_auth_users(ServerSpec(), [_camera("a"), _camera("b/main", OP)])
    assert users[0] == {
        "user": "any",
        "pass": "",
        "ips": LOCAL,
        "permissions": [{"action": "publish"}],
    }
    anonymous = [u for u in users if u["user"] == "any" and u["ips"] == []]
    assert len(anonymous) == 1
    assert {p["action"] for p in anonymous[0]["permissions"]} == {"read", "playback"}
    assert _reads(users, "any") == {"a"}
    assert _reads(users, "op") == {"b/main"}
    assert users[-1]["permissions"][0] == {"action": "api"}


def test_camera_credentials_replace_the_servers_for_that_camera() -> None:
    server = ServerSpec(auth=AuthSpec(username="viewer", password="pw0"))
    users = build_auth_users(server, [_camera("a"), _camera("b", OP), _camera("c", OP)])
    assert _reads(users, "viewer") == {"a"}
    assert [u["user"] for u in users].count("op") == 1  # one entry per credential pair
    assert _reads(users, "op") == {"b", "c"}
    other = AuthSpec(username="op", password="pw2")
    users = build_auth_users(server, [_camera("b", OP), _camera("c", other)])
    assert "viewer" not in {u["user"] for u in users}  # no open path left for it
    assert sorted((u["pass"], *_reads([u], "op")) for u in users if u["user"] == "op") == [
        ("pw1", "b"),
        ("pw2", "c"),
    ]


def test_the_server_config_carries_the_cameras_credentials(tmp_path: Path) -> None:
    instance = ServerInstance(8554, 9997, cameras=[_camera("a"), _camera("b", OP)])
    config = render_server_config(instance, ServerSpec())
    assert _reads(config["authInternalUsers"], "op") == {"b"}


# ---------------------------------------------------------------------------
# Model, URLs and planning
# ---------------------------------------------------------------------------


def test_v2_auth_reaches_every_stream_and_its_read_urls() -> None:
    stack = to_v1(StackV2.model_validate(yaml.safe_load(PROTECTED)))
    by_name = {c.name: c for c in stack.cameras}
    assert by_name["gate/main"].auth == by_name["gate/sub"].auth == OP
    assert by_name["yard/main"].auth is None
    assert stack.read_url(by_name["gate/sub"]) == "rtsp://op:pw1@127.0.0.1:8554/gate/sub"
    assert "@" not in stack.read_url(by_name["gate/sub"], with_credentials=False)
    assert "@" not in stack.read_url(by_name["yard/main"])
    served = stack.model_copy(
        update={"server": ServerSpec(auth=AuthSpec(username="viewer", password="pw0"))}
    )
    assert served.read_url(by_name["yard/main"]).startswith("rtsp://viewer:pw0@")
    assert served.read_url(by_name["gate/main"]).startswith("rtsp://op:pw1@")
    replay = ReplaySpec(name="r", source=Path("c.pcap"), port=8700)
    assert served.replay_url(replay).startswith("rtsp://viewer:pw0@")  # replays: server's


def test_a_version_1_file_cannot_set_camera_credentials(tmp_path: Path) -> None:
    text = "cameras:\n  - {name: cam, source: clip.mp4, auth: {username: op, password: pw1}}\n"
    with pytest.raises(ConfigError, match="auth is not a version 1 camera setting"):
        parse_stack_text(text, tmp_path / "cameras.yaml")


def test_a_credentials_change_restarts_nothing() -> None:
    before = CameraStack(cameras=[_camera("a"), _camera("b")])
    after = CameraStack(cameras=[_camera("a"), _camera("b", OP)])
    plan = plan_changes(before, after)
    assert plan.credentials_changed == ((8554, "b"),)
    assert not (plan.updated or plan.restarted or plan.disruptive) and not plan.empty
    assert plan.to_dict()["credentials_changed"] == [{"port": 8554, "name": "b"}]
    assert plan_changes(after, after).empty


# ---------------------------------------------------------------------------
# Control API v2
# ---------------------------------------------------------------------------


def test_the_api_never_returns_a_camera_password(tmp_path, monkeypatch) -> None:
    owner = _owner(tmp_path, monkeypatch, PROTECTED)
    with _client(owner) as client:
        assert "camera-credentials" in client.get("status").json()["capabilities"]
        gate = client.get("cameras/gate")
        assert gate.json()["camera"]["auth"] == {"username": "op"}
        assert client.get("cameras/yard").json()["camera"]["auth"] is None
        for response in (
            gate,
            client.get("cameras"),
            client.get("config"),
            client.get("urls"),
            client.get("http://localhost/api/v1/config"),
            client.get("http://localhost/api/v1/cameras"),
        ):
            assert response.status_code == 200, response.json()
            assert "pw1" not in response.text
        assert client.get("config").json()["declared"]["cameras"][0]["auth"] == {
            "username": "op",
            "password": "[REDACTED]",
        }


def test_writing_back_a_camera_keeps_its_password(tmp_path, monkeypatch) -> None:
    owner = _owner(tmp_path, monkeypatch, PROTECTED)
    config = owner.config_path
    with _client(owner) as client:
        before = config.read_text()
        gate = client.get("cameras/gate").json()["camera"]
        _applied(owner, client, client.put("cameras/gate", json=gate))
        assert config.read_text() == before  # comment and password kept

        _applied(owner, client, client.patch("cameras/gate", json={"auth": {"username": "ops"}}))
        stored = StackV2.model_validate(yaml.safe_load(config.read_text()))
        assert stored.cameras[0].auth == AuthSpec(username="ops", password="pw1")

        rotated = {"auth": {"username": "ops", "password": "pw2"}}
        _applied(owner, client, client.patch("cameras/gate", json=rotated))
        assert "pw2" in config.read_text() and "pw1" not in config.read_text()

        redacted = {"auth": {"username": "ops", "password": "[REDACTED]"}}
        refused = client.patch("cameras/gate", json=redacted)
        assert refused.status_code == 422
        assert refused.json()["error"]["code"] == "redacted_input"

        # A camera with no stored credentials needs a password.
        missing = client.patch("cameras/yard", json={"auth": {"username": "op"}})
        assert missing.status_code == 422
        assert missing.json()["error"]["code"] == "validation_failed"

        _applied(owner, client, client.patch("cameras/gate", json={"auth": None}))
        assert "auth" not in config.read_text()
        assert client.get("cameras/gate").json()["camera"]["auth"] is None
