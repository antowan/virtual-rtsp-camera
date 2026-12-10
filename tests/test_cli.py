"""Tests for the Typer command line interface."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from typer.testing import CliRunner

from vcam.cli import _run_ntp_sync, app
from vcam.config import load_stack
from vcam.control_client import ControlClient

runner = CliRunner()


@pytest.fixture(autouse=True)
def wide_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop Rich from wrapping output mid-token, which breaks substring assertions."""
    monkeypatch.setenv("COLUMNS", "400")
    monkeypatch.setenv("TERM", "dumb")


def invoke(*args: str):
    return runner.invoke(app, list(args))


# ---------------------------------------------------------------------------
# smoke
# ---------------------------------------------------------------------------


def test_help() -> None:
    result = invoke("--help")
    assert result.exit_code == 0
    assert "virtual RTSP cameras" in result.output


def test_version() -> None:
    """The reported version must be the real one, not merely present.

    This used to assert only that the word "vcam" appeared, so it stayed green
    while `__version__` sat two releases behind pyproject.toml.
    """
    from importlib.metadata import version as distribution_version

    result = invoke("--version")
    assert result.exit_code == 0
    assert result.output.strip() == f"vcam {distribution_version('vcam')}"


def test_the_packaged_version_is_the_one_in_pyproject() -> None:
    """Guards against going back to a hand-maintained copy of the version."""
    tomllib = pytest.importorskip("tomllib")  # 3.11+; the check is enough there

    from vcam import __version__

    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    declared = tomllib.loads(pyproject.read_text())["project"]["version"]
    assert __version__ == declared


# ---------------------------------------------------------------------------
# init / add / list / urls
# ---------------------------------------------------------------------------


def test_init_writes_a_loadable_config(tmp_path: Path) -> None:
    path = tmp_path / "cameras.yaml"
    result = invoke("init", str(path))

    assert result.exit_code == 0
    assert path.is_file()
    payload = yaml.safe_load(path.read_text())
    assert len(payload["cameras"]) >= 2


def test_init_seeds_from_sources(tmp_path: Path, video_file: Path) -> None:
    path = tmp_path / "cameras.yaml"
    result = invoke("init", str(path), "--source", str(video_file))

    assert result.exit_code == 0
    stack = load_stack(path)
    assert [camera.name for camera in stack.cameras] == ["clip"]


def test_init_refuses_to_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "cameras.yaml"
    path.write_text("cameras: []\n", encoding="utf-8")

    result = invoke("init", str(path))
    assert result.exit_code == 1
    assert "already exists" in result.output


def test_add_appends_a_camera(tmp_path: Path, video_file: Path) -> None:
    path = tmp_path / "cameras.yaml"
    invoke("init", str(path), "--source", str(video_file))

    result = invoke(
        "add", str(video_file), "--config", str(path), "--name", "extra", "--port", "8600"
    )
    assert result.exit_code == 0

    stack = load_stack(path)
    assert [camera.name for camera in stack.cameras] == ["clip", "extra"]
    assert stack.cameras[1].port == 8600


def test_add_rejects_duplicate_names(tmp_path: Path, video_file: Path) -> None:
    path = tmp_path / "cameras.yaml"
    invoke("init", str(path), "--source", str(video_file))

    result = invoke("add", str(video_file), "--config", str(path), "--name", "clip")
    assert result.exit_code == 1
    assert "duplicate camera path" in result.output


def test_add_refuses_a_version_2_file(tmp_path: Path, video_file: Path) -> None:
    path = tmp_path / "cameras.yaml"
    text = yaml.safe_dump(
        {
            "version": 2,
            "cameras": [
                {
                    "id": "lobby",
                    "sensors": [{"id": "cam", "source": str(video_file)}],
                    "streams": [{"name": "main", "sensor": "cam", "path": "lobby"}],
                }
            ],
        }
    )
    path.write_text(text, encoding="utf-8")

    result = invoke("add", str(video_file), "--config", str(path), "--name", "extra")
    assert result.exit_code == 1
    assert "version 2" in result.output
    assert path.read_text(encoding="utf-8") == text


def test_list_shows_urls(tmp_path: Path, video_file: Path) -> None:
    path = tmp_path / "cameras.yaml"
    invoke("init", str(path), "--source", str(video_file))

    result = invoke("list", "--config", str(path))
    assert result.exit_code == 0
    assert "rtsp://127.0.0.1:8554/clip" in result.output


def test_list_shows_the_exact_streams_of_capture_cameras(tmp_path: Path) -> None:
    path = tmp_path / "cameras.yaml"
    sensor = {"id": "cam", "source": str(tmp_path / "lobby.pcap")}
    sub = {"name": "sub", "sensor": "cam", "video": {"resolution": "640x360"}}
    path.write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "cameras": [
                    {
                        "id": "lobby",
                        "sensors": [sensor],
                        "streams": [{"name": "main", "sensor": "cam"}, sub],
                    },
                    {"id": "door", "sensors": [sensor], "streams": [sub]},
                ],
            }
        ),
        encoding="utf-8",
    )

    result = invoke("list", "--config", str(path))
    assert result.exit_code == 0, result.output
    assert "Capture cameras (exact streams)" in result.output
    assert "rtsp://127.0.0.1:8600/lobby/main" in result.output
    assert "rtsp://127.0.0.1:8554/lobby/sub" in result.output
    assert "rtsp://127.0.0.1:8554/door/sub" in result.output
    assert "_vcam" not in result.output.split("Capture cameras")[1]
    assert "Capture replays" not in result.output


def test_urls_prints_one_per_line(tmp_path: Path, video_file: Path) -> None:
    path = tmp_path / "cameras.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "cameras": [
                    {"name": "a", "source": str(video_file)},
                    {"name": "b", "source": str(video_file), "port": 8555},
                    {"name": "c", "source": str(video_file), "enabled": False},
                ]
            }
        ),
        encoding="utf-8",
    )

    result = invoke("urls", "--config", str(path))
    assert result.exit_code == 0
    assert result.output.split() == [
        "rtsp://127.0.0.1:8554/a",
        "rtsp://127.0.0.1:8555/b",
    ]


def test_urls_all_includes_disabled(tmp_path: Path, video_file: Path) -> None:
    path = tmp_path / "cameras.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "cameras": [
                    {"name": "a", "source": str(video_file)},
                    {"name": "c", "source": str(video_file), "enabled": False},
                ]
            }
        ),
        encoding="utf-8",
    )

    result = invoke("urls", "--config", str(path), "--all")
    assert len(result.output.split()) == 2


def test_urls_uses_the_requested_host(tmp_path: Path, video_file: Path) -> None:
    path = tmp_path / "cameras.yaml"
    invoke("init", str(path), "--source", str(video_file))

    result = invoke("urls", "--config", str(path), "--host", "10.0.0.5")
    assert result.output.strip() == "rtsp://10.0.0.5:8554/clip"


def test_missing_config_is_reported(tmp_path: Path) -> None:
    result = invoke("list", "--config", str(tmp_path / "nope.yaml"))
    assert result.exit_code == 1
    assert "not found" in result.output


def test_camera_remove_refuses_ambiguous_name_and_targets_selected_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = tmp_path / "operator.token"
    token.touch(mode=0o600)
    token.write_text("fixture-token\n")
    writes = []

    def request(_client, method, path, payload=None, **headers):
        if (method, path) == ("GET", "status"):
            return {"api_version": 1, "instance_id": "engine"}
        if (method, path) == ("GET", "cameras"):
            return {
                "revision": "current",
                "cameras": [{"name": "shared", "port": p} for p in (8554, 8555)],
            }
        writes.append((method, path, headers.get("revision")))
        return {"id": "removal", "status": "queued"}

    monkeypatch.setattr(ControlClient, "request", request)
    args = (
        "camera", "remove", "shared", "--endpoint", "http://127.0.0.1:8765",
        "--token-file", str(token), "--no-wait", "--json",
    )  # fmt: skip
    refused = invoke(*args)
    assert refused.exit_code != 0 and not refused.stdout
    assert "--port" in refused.stderr and not writes
    accepted = invoke(*args, "--port", "8555")
    assert accepted.exit_code == 0
    assert json.loads(accepted.stdout) == {"id": "removal", "status": "queued"}
    assert writes == [("DELETE", "cameras/8555/shared", "current")]


# ---------------------------------------------------------------------------
# run --dry-run
# ---------------------------------------------------------------------------


def test_dry_run_emits_server_config_and_publishers(video_file: Path) -> None:
    result = invoke("run", "--camera", f"cam1={video_file}", "--dry-run")

    assert result.exit_code == 0
    assert "rtspAddress: ':8554'" in result.output or "rtspAddress: :8554" in result.output
    assert "rtsp://127.0.0.1:8554/cam1" in result.output
    assert "-stream_loop -1" in result.output


def test_dry_run_derives_names_from_bare_paths(video_file: Path) -> None:
    result = invoke("run", "--camera", str(video_file), "--dry-run")
    assert result.exit_code == 0
    assert "rtsp://127.0.0.1:8554/clip" in result.output


def test_dry_run_multiplexes_several_cameras(video_file: Path) -> None:
    result = invoke(
        "run",
        "--camera",
        f"a={video_file}",
        "--camera",
        f"b={video_file}",
        "--dry-run",
    )

    assert result.exit_code == 0
    assert "rtsp://127.0.0.1:8554/a" in result.output
    assert "rtsp://127.0.0.1:8554/b" in result.output
    assert result.output.count("mediamtx-8554.yml") == 1


def test_dry_run_honours_transcode_overrides(video_file: Path) -> None:
    result = invoke(
        "run",
        "-s",
        str(video_file),
        "-n",
        "cam",
        "--mode",
        "transcode",
        "--resolution",
        "640x360",
        "--fps",
        "10",
        "--bitrate",
        "600k",
        "--dry-run",
    )

    assert result.exit_code == 0
    assert "scale=640:360,fps=10" in result.output
    assert "-b:v 600k" in result.output


def test_dry_run_with_auth_embeds_credentials(video_file: Path) -> None:
    result = invoke(
        "run",
        "-s",
        str(video_file),
        "-n",
        "cam",
        "--username",
        "reader",
        "--password",
        "s3cr3t",
        "--dry-run",
    )

    assert result.exit_code == 0
    assert "rtsp://reader:s3cr3t@127.0.0.1:8554/cam" in result.output
    # The publisher itself must stay anonymous.
    assert "-f rtsp -rtsp_transport tcp rtsp://127.0.0.1:8554/cam" in result.output


def test_password_without_username_is_rejected(video_file: Path) -> None:
    result = invoke("run", "-s", str(video_file), "--password", "s3cr3t", "--dry-run")
    assert result.exit_code == 1
    assert "must be provided together" in result.output


def test_invalid_password_characters_are_reported(video_file: Path) -> None:
    result = invoke("run", "-s", str(video_file), "-u", "reader", "-P", "bad pass", "--dry-run")
    assert result.exit_code == 1
    assert "MediaMTX" in result.output


def test_config_and_inline_cameras_are_mutually_exclusive(tmp_path: Path, video_file: Path) -> None:
    path = tmp_path / "cameras.yaml"
    invoke("init", str(path), "--source", str(video_file))

    result = invoke("run", "--config", str(path), "-s", str(video_file), "--dry-run")
    assert result.exit_code == 1
    assert "not both" in result.output


def test_dry_run_overrides_apply_to_config_cameras(tmp_path: Path, video_file: Path) -> None:
    path = tmp_path / "cameras.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "cameras": [
                    {"name": "a", "source": str(video_file)},
                    {"name": "b", "source": str(video_file)},
                ]
            }
        ),
        encoding="utf-8",
    )

    result = invoke("run", "-c", str(path), "--port", "9000", "--no-loop", "--dry-run")
    assert result.exit_code == 0
    assert "rtsp://127.0.0.1:9000/a" in result.output
    assert "rtsp://127.0.0.1:9000/b" in result.output
    assert "-stream_loop" not in result.output


def test_dry_run_plans_one_server_per_port(tmp_path: Path, video_file: Path) -> None:
    path = tmp_path / "cameras.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "cameras": [
                    {"name": "a", "source": str(video_file)},
                    {"name": "b", "source": str(video_file), "port": 8600},
                ]
            }
        ),
        encoding="utf-8",
    )

    result = invoke("run", "-c", str(path), "--dry-run")
    assert result.exit_code == 0
    assert "mediamtx-8554.yml" in result.output
    assert "mediamtx-8600.yml" in result.output


def test_bad_camera_argument_is_rejected(video_file: Path) -> None:
    result = invoke("run", "--camera", f"=%{video_file}", "--dry-run")
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# generate (interactive wizard)
# ---------------------------------------------------------------------------


def test_generate_writes_config_from_video_files(tmp_path: Path) -> None:
    """Wizard accepts all defaults and produces a loadable config."""
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"\x00" * 64)
    out = tmp_path / "cameras.yaml"

    # Input: include file (y), accept name (clip), accept mode (auto),
    #        accept offset (0), accept port (8554), no auth (n)
    result = runner.invoke(
        app,
        ["generate", str(out), "--scan", str(tmp_path)],
        input="y\nclip\nauto\n0\n8554\nn\n",
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert out.is_file()
    stack = load_stack(out)
    assert len(stack.cameras) == 1
    assert stack.cameras[0].name == "clip"


def test_generate_skips_excluded_files(tmp_path: Path) -> None:
    """Files answered 'n' are not added to the config."""
    (tmp_path / "a.mp4").write_bytes(b"\x00" * 64)
    (tmp_path / "b.mp4").write_bytes(b"\x00" * 64)
    out = tmp_path / "cameras.yaml"

    # skip first file (n), include second (y), then defaults
    result = runner.invoke(
        app,
        ["generate", str(out), "--scan", str(tmp_path)],
        input="n\ny\nb\nauto\n0\n8554\nn\n",
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    stack = load_stack(out)
    assert [c.name for c in stack.cameras] == ["b"]


def test_generate_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    out = tmp_path / "cameras.yaml"
    out.write_text("cameras: []\n", encoding="utf-8")

    result = runner.invoke(app, ["generate", str(out), "--scan", str(tmp_path)], input="")
    assert result.exit_code == 1
    assert "already exists" in result.output


def test_generate_with_force_overwrites(tmp_path: Path) -> None:
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"\x00" * 64)
    out = tmp_path / "cameras.yaml"
    out.write_text("cameras: []\n", encoding="utf-8")

    result = runner.invoke(
        app,
        ["generate", str(out), "--scan", str(tmp_path), "--force"],
        input="y\nclip\nauto\n0\n8554\nn\n",
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    stack = load_stack(out)
    assert stack.cameras[0].name == "clip"


def test_generate_exits_when_no_video_files_found(tmp_path: Path) -> None:
    out = tmp_path / "cameras.yaml"
    result = runner.invoke(app, ["generate", str(out), "--scan", str(tmp_path)], input="")
    assert result.exit_code != 0
    assert "No video files found" in result.output


def test_generate_sets_custom_rtsp_port(tmp_path: Path) -> None:
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"\x00" * 64)
    out = tmp_path / "cameras.yaml"

    result = runner.invoke(
        app,
        ["generate", str(out), "--scan", str(tmp_path)],
        input="y\nclip\nauto\n0\n9000\nn\n",
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    stack = load_stack(out)
    assert stack.server.rtsp_port == 9000


def test_generate_with_auth(tmp_path: Path) -> None:
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"\x00" * 64)
    out = tmp_path / "cameras.yaml"

    result = runner.invoke(
        app,
        ["generate", str(out), "--scan", str(tmp_path)],
        input="y\nclip\nauto\n0\n8554\ny\nadmin\nsecret\n",
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    stack = load_stack(out)
    assert stack.server.auth is not None
    assert stack.server.auth.username == "admin"


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def test_doctor_reports_toxiproxy_status(monkeypatch: pytest.MonkeyPatch) -> None:
    # When neither cli nor api is available
    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/ffmpeg" if "ff" in cmd else None)
    result = invoke("doctor")
    assert "toxiproxy: not detected" in result.output

    # When toxiproxy-cli is present
    monkeypatch.setattr(
        "shutil.which",
        lambda cmd: "/usr/local/bin/toxiproxy-cli" if "toxi" in cmd else "/usr/bin/ffmpeg",
    )
    result = invoke("doctor")
    assert "OK   toxiproxy: cli: /usr/local/bin/toxiproxy-cli" in result.output


def test_config_migrate_keeps_urls_relative_paths_and_a_backup(tmp_path: Path) -> None:
    (tmp_path / "media").mkdir()
    (tmp_path / "media" / "a.mp4").write_bytes(b"\x00" * 64)
    path = tmp_path / "cameras.yaml"
    original = yaml.safe_dump(
        {
            "cameras": [
                {"name": "front", "source": "media/a.mp4", "sync_group": "scene"},
                {"name": "rear", "source": "media/a.mp4", "sync_group": "scene"},
                {"name": "lobby", "source": "media/a.mp4"},
                {"name": "lobby", "source": "media/a.mp4", "port": 8555},
            ]
        }
    )
    path.write_text(original, encoding="utf-8")
    before = load_stack(path)

    preview = invoke("config", "migrate", "--config", str(path), "--dry-run")
    assert preview.exit_code == 0, preview.output
    assert path.read_text(encoding="utf-8") == original

    result = invoke("config", "migrate", "--config", str(path))
    assert result.exit_code == 0, result.output
    assert (tmp_path / "cameras.yaml.v1.bak").read_text(encoding="utf-8") == original
    migrated = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert migrated["version"] == 2
    assert migrated["cameras"][0]["sensors"][0]["source"] == "media/a.mp4"
    assert [c["id"] for c in migrated["cameras"]] == ["front", "rear", "lobby", "lobby-8555"]
    assert migrated["scenes"] == [{"id": "scene", "cameras": ["front", "rear"]}]
    after = load_stack(path)
    assert [(after.effective_port(c), c.name) for c in after.cameras] == [
        (before.effective_port(c), c.name) for c in before.cameras
    ]

    again = invoke("config", "migrate", "--config", str(path))
    assert again.exit_code == 1 and "already version 2" in again.output


def test_config_migrate_keeps_a_group_named_like_its_camera(tmp_path: Path) -> None:
    (tmp_path / "a.mp4").write_bytes(b"\x00" * 64)
    path = tmp_path / "cameras.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "cameras": [
                    {"name": "lobby", "source": "a.mp4", "sync_group": "lobby"},
                    {"name": "hall", "source": "a.mp4", "sync_group": "lobby"},
                ]
            }
        ),
        encoding="utf-8",
    )
    result = invoke("config", "migrate", "--config", str(path))
    assert result.exit_code == 0, result.output
    migrated = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert migrated["scenes"] == [{"id": "lobby", "cameras": ["lobby-8554", "hall"]}]
    assert [c.sync_group for c in load_stack(path).cameras] == ["lobby", "lobby"]


def test_config_migrate_backups_never_block_a_retry(tmp_path: Path) -> None:
    import stat

    (tmp_path / "a.mp4").write_bytes(b"\x00" * 64)
    path = tmp_path / "cameras.yaml"
    original = yaml.safe_dump({"cameras": [{"name": "front", "source": "a.mp4"}]})
    path.write_text(original, encoding="utf-8")
    path.chmod(0o444)
    refused = invoke("config", "migrate", "--config", str(path))
    assert refused.exit_code == 1 and "read-only" in refused.output
    assert not list(tmp_path.glob("*.bak*"))  # nothing written, so nothing blocks a retry

    path.chmod(0o640)
    (tmp_path / "cameras.yaml.v1.bak").write_text("an older backup\n", encoding="utf-8")
    result = invoke("config", "migrate", "--config", str(path))
    assert result.exit_code == 0, result.output
    backup = tmp_path / "cameras.yaml.v1.bak.2"
    assert backup.read_text(encoding="utf-8") == original
    assert stat.S_IMODE(backup.stat().st_mode) == 0o640
    assert (tmp_path / "cameras.yaml.v1.bak").read_text(encoding="utf-8") == "an older backup\n"
    assert not list(tmp_path.glob(".*.bak*.vcam-lock"))


def test_config_group_keeps_control_commands_and_migrate() -> None:
    result = invoke("config", "--help")
    assert result.exit_code == 0
    for command in ("show", "plan", "apply", "reload", "migrate"):
        assert command in result.output


@pytest.mark.parametrize(
    ("offset", "shown", "logged"),
    [
        (0.0125, "+12.500 ms applied", "offset +12.500 ms applied via adjtimex"),
        (-0.1, "-100.000 ms applied", "offset -100.000 ms applied via adjtimex"),
        (0.5, "+500.000 ms applied", "offset +500.000 ms applied via clock_settime"),
    ],
)
def test_ntp_sync_reports_the_offset_as_applied(
    offset: float, shown: str, logged: str, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        patch("vcam.cli.running_in_container", return_value=True),
        patch("vcam.cli.measure_offset", return_value=(offset, 0.002)),
        patch("vcam.cli.has_sys_time_cap", return_value=True),
        patch("vcam.cli.apply_offset") as apply,
        patch("vcam.cli.console") as console,
        caplog.at_level(logging.INFO, logger="vcam"),
    ):
        _run_ntp_sync("time.example")

    apply.assert_called_once_with(offset)
    printed = " ".join(str(call.args[0]) for call in console.print.call_args_list)
    assert shown in printed
    assert "slewed" not in printed
    assert logged in caplog.text
