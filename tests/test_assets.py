"""Camera model v2 phase 3a: media roots, asset listing and probe (/api/v2/assets)."""

import json
import os
import sys
from fractions import Fraction
from pathlib import Path

import pytest

from vcam import assets
from vcam.config import parse_stack_text
from vcam.errors import ConfigError, ProbeError, SupervisorError
from vcam.probe import MediaInfo
from vcam.reconcile import plan_changes
from vcam.synchronized import CopySource, SourceRejected


def _tree(tmp_path: Path) -> Path:
    media = tmp_path / "media"
    (media / "day1").mkdir(parents=True)
    for name in ("gate.mp4", "b.MOV", "lane.pcapng", "notes.txt", ".hidden.mp4", "a\\b.mp4"):
        (media / "day1" / name).write_bytes(b"x" * 3)
    (media / ".cache").mkdir()
    (media / "top.mkv").write_bytes(b"")
    return media


def _roots(tmp_path: Path, *names: str) -> list[assets.MediaRoot]:
    return assets.media_roots(list(names or ("media",)), tmp_path)


def _error(call, *args) -> tuple[int, str]:
    with pytest.raises(assets.AssetError) as caught:
        call(*args)
    return caught.value.status, caught.value.code


def test_roots_resolve_next_to_the_config_and_report_availability(tmp_path: Path) -> None:
    _tree(tmp_path)
    roots = _roots(tmp_path, "media", "missing", str(tmp_path / "media" / "day1"))
    assert assets.list_roots(roots) == {
        "roots": [
            {"root": "media", "available": True},
            {"root": "missing", "available": False},
            {"root": str(tmp_path / "media" / "day1"), "available": True},
        ]
    }
    assert assets.list_roots([]) == {"roots": []}


def test_listing_shows_directories_and_media_files_with_the_source_to_use(
    tmp_path: Path,
) -> None:
    _tree(tmp_path)
    top = assets.list_directory(_roots(tmp_path), "media")
    assert top["path"] == "" and not top["truncated"]
    assert [(e["name"], e["kind"]) for e in top["entries"]] == [
        ("day1", "directory"),
        ("top.mkv", "video"),
    ]
    day = assets.list_directory(_roots(tmp_path), "media", "day1")
    entries = {e["name"]: e for e in day["entries"]}
    assert list(entries) == ["b.MOV", "gate.mp4", "lane.pcapng"]
    gate = entries["gate.mp4"]
    assert gate["kind"] == "video" and gate["path"] == "day1/gate.mp4" and gate["size"] == 3
    assert gate["source"] == "media/day1/gate.mp4"
    assert gate["modified"].endswith("Z")
    assert entries["lane.pcapng"]["kind"] == "capture"
    # The source resolves to the same file the way a camera source does.
    config = tmp_path / "cameras.yaml"
    stack = parse_stack_text(
        f"cameras: [{{name: gate, source: {gate['source']}}}]\n", config, allow_empty=True
    )
    assert stack.cameras[0].source == (tmp_path / "media" / "day1" / "gate.mp4").resolve()

    absolute = str(tmp_path / "media")
    listed = assets.list_directory(_roots(tmp_path, absolute), absolute, "day1")
    assert listed["entries"][1]["source"] == f"{absolute}/day1/gate.mp4"


@pytest.mark.parametrize(
    "path", ["../media", "day1/../day1", "/etc", ".cache", "day1/.hidden.mp4", "a//b", "a\\b"]
)
def test_paths_must_stay_plain_and_relative(tmp_path: Path, path: str) -> None:
    _tree(tmp_path)
    assert _error(assets.list_directory, _roots(tmp_path), "media", path) == (
        422,
        "invalid_asset_path",
    )


def test_unknown_roots_and_missing_or_escaping_paths_are_not_found(tmp_path: Path) -> None:
    media = _tree(tmp_path)
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "key.mp4").write_bytes(b"")
    os.symlink(secret, media / "escape")
    os.symlink(secret / "key.mp4", media / "day1" / "link.mp4")
    os.symlink(media / "day1" / "gate.mp4", media / "inside.mp4")
    roots = _roots(tmp_path)
    assert _error(assets.list_directory, roots, "other") == (404, "asset_root_not_found")
    assert _error(assets.list_directory, roots, "media", "nope") == (404, "asset_not_found")
    assert _error(assets.list_directory, roots, "media", "escape") == (404, "asset_not_found")
    assert _error(assets.list_directory, roots, "media", "top.mkv") == (404, "asset_not_found")
    missing = _roots(tmp_path, "missing")
    assert _error(assets.list_directory, missing, "missing") == (404, "asset_not_found")
    names = [e["name"] for e in assets.list_directory(roots, "media")["entries"]]
    assert "escape" not in names and "inside.mp4" in names
    names = [e["name"] for e in assets.list_directory(roots, "media", "day1")["entries"]]
    assert "link.mp4" not in names
    with pytest.raises(assets.AssetError) as caught:
        assets.probe_asset(roots, "media", "day1/link.mp4", "ffprobe")
    assert caught.value.code == "asset_not_found" and str(secret) not in caught.value.message


def test_listing_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _tree(tmp_path)
    monkeypatch.setattr(assets, "MAX_ENTRIES", 2)
    listed = assets.list_directory(_roots(tmp_path), "media", "day1")
    assert len(listed["entries"]) == 2 and listed["truncated"]


@pytest.fixture
def probed(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    calls: list[Path] = []

    def fake_probe(path: Path, **_: object) -> MediaInfo:
        calls.append(path)
        return MediaInfo(path=path, codec="h264", width=320, height=240, fps=25.0)

    monkeypatch.setattr(assets, "probe", fake_probe)
    monkeypatch.setattr("vcam.synchronized.media_backend", lambda: object())
    return calls


def test_probe_reports_media_and_scene_eligibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probed: list[Path]
) -> None:
    media = _tree(tmp_path)
    monkeypatch.setattr(
        "vcam.synchronized.admit_source",
        lambda path: CopySource(path, Fraction(25), (), (0,), 1, "x"),
    )
    result = assets.probe_asset(_roots(tmp_path), "media", "day1/gate.mp4", "ffprobe")
    assert probed == [(media / "day1" / "gate.mp4").resolve()]
    assert result["source"] == "media/day1/gate.mp4" and result["kind"] == "video"
    assert result["media"]["codec"] == "h264" and "path" not in result["media"]
    assert result["scene"] == {"eligible": True, "fps": 25.0, "frame_count": 0}

    def rejected(path: Path) -> CopySource:
        raise SourceRejected("open_gop", "closed GOPs are required", f"{path} is open")

    monkeypatch.setattr("vcam.synchronized.admit_source", rejected)
    result = assets.probe_asset(_roots(tmp_path), "media", "day1/gate.mp4", "ffprobe")
    assert result["scene"] == {
        "eligible": False,
        "code": "open_gop",
        "reason": "closed GOPs are required",
    }

    def no_pyav() -> object:
        raise SupervisorError("PyAV missing")

    monkeypatch.setattr("vcam.synchronized.media_backend", no_pyav)
    assert assets.probe_asset(_roots(tmp_path), "media", "top.mkv", "ffprobe")["scene"] is None


def test_probe_refuses_directories_other_files_and_unreadable_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probed: list[Path]
) -> None:
    _tree(tmp_path)
    roots = _roots(tmp_path)
    for path in ("day1", "day1/notes.txt"):
        assert _error(assets.probe_asset, roots, "media", path, "ffprobe") == (
            422,
            "unsupported_asset",
        )
    assert not probed
    with pytest.raises(assets.AssetError) as caught:
        assets.probe_asset(roots, "media", "day1/lane.pcapng", "ffprobe")
    assert caught.value.code == "probe_failed" and str(tmp_path) not in caught.value.message

    def broken(path: Path, **_: object) -> MediaInfo:
        raise ProbeError(f"ffprobe failed on {path}: invalid data")

    monkeypatch.setattr(assets, "probe", broken)
    with pytest.raises(assets.AssetError) as caught:
        assets.probe_asset(roots, "media", "day1/gate.mp4", "ffprobe")
    assert caught.value.code == "probe_failed" and str(tmp_path) not in caught.value.message


def test_media_roots_config_is_validated_and_needs_no_restart(tmp_path: Path) -> None:
    config = tmp_path / "cameras.yaml"

    def stack(control: str):
        return parse_stack_text(f"control: {control}\ncameras: []\n", config, allow_empty=True)

    before = stack("{enabled: true}")
    after = stack("{enabled: true, media_roots: [media/, ~/clips]}")
    assert after.control.media_roots == ["media", "~/clips"]
    assert plan_changes(before, after).restart_required == ()
    assert plan_changes(before, stack("{enabled: true, port: 1}")).restart_required
    with pytest.raises(ConfigError, match="listed twice"):
        stack("{media_roots: [media, media/]}")
    with pytest.raises(ConfigError):
        stack("{media_roots: ['']}")
    v2 = parse_stack_text(
        "version: 2\ncontrol: {media_roots: [media]}\ncameras: []\n", config, allow_empty=True
    )
    assert v2.control.media_roots == ["media"]


def test_listing_skips_names_that_are_not_utf8_and_files_that_vanish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media = _tree(tmp_path)
    try:
        (Path(os.fsdecode(bytes(media / "day1") + b"/caf\xe9.mp4"))).write_bytes(b"x")
    except OSError:
        # Filesystems that store names as Unicode (APFS) refuse such a name.
        assert not sys.platform.startswith("linux")
    original = Path.stat

    def stat(self: Path, *args, **kwargs):
        if self.name == "b.MOV":
            raise FileNotFoundError(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    listed = assets.list_directory(_roots(tmp_path), "media", "day1")
    names = [e["name"] for e in listed["entries"]]
    assert names == ["gate.mp4", "lane.pcapng"]
    json.dumps(listed).encode("utf-8")  # What the API sends must encode.


pytest.importorskip("fastapi")


def test_api_lists_and_probes_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probed: list[Path]
) -> None:
    from test_control_v2_writes import _client, _owner

    _tree(tmp_path)
    owner = _owner(
        tmp_path,
        monkeypatch,
        "version: 2\ncontrol: {enabled: true, port: 0, media_roots: [media, gone]}\ncameras: []\n",
    )
    monkeypatch.setattr(
        "vcam.synchronized.admit_source",
        lambda path: CopySource(path, Fraction(25), (), (0,), 1, "x"),
    )
    with _client(owner) as client:
        assert "assets" in client.get("status").json()["capabilities"]
        assert client.get("assets").json() == {
            "roots": [{"root": "media", "available": True}, {"root": "gone", "available": False}]
        }
        listed = client.get("assets", params={"root": "media", "path": "day1"}).json()
        assert [e["name"] for e in listed["entries"]] == ["b.MOV", "gate.mp4", "lane.pcapng"]
        result = client.post("assets/probe", json={"root": "media", "path": "day1/gate.mp4"})
        assert result.status_code == 200, result.json()
        assert result.json()["scene"]["eligible"] and result.json()["media"]["width"] == 320

        def error(response) -> tuple[int, str]:
            return response.status_code, response.json()["error"]["code"]

        assert error(client.get("assets", params={"root": "nope"})) == (
            404,
            "asset_root_not_found",
        )
        assert error(client.get("assets", params={"root": "media", "path": "../x"})) == (
            422,
            "invalid_asset_path",
        )
        assert error(client.post("assets/probe", json={"root": "media", "path": "day1"})) == (
            422,
            "unsupported_asset",
        )
        assert error(client.post("assets/probe", json={"root": "media", "extra": 1})) == (
            422,
            "invalid_request",
        )
        taken = 0
        while owner.media_slots.acquire(blocking=False):
            taken += 1
        try:
            busy = client.post("assets/probe", json={"root": "media", "path": "top.mkv"})
            assert error(busy) == (429, "diagnostics_busy")
        finally:
            for _ in range(taken):
                owner.media_slots.release()


def test_api_applies_a_media_roots_change_without_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _applied, _client, _owner

    _tree(tmp_path)
    text = "version: 2\ncontrol: {enabled: true, port: 0}\ncameras: []\n"
    owner = _owner(tmp_path, monkeypatch, text)
    with _client(owner) as client:
        assert client.get("assets").json() == {"roots": []}
        roots = text.replace("port: 0}", "port: 0, media_roots: [media]}")
        plan = client.post("config/plan", json={"text": roots}).json()
        assert plan["restart_required"] == [], plan
        _applied(owner, client, client.post("config/apply", json={"plan_id": plan["plan_id"]}))
        assert client.get("assets").json() == {"roots": [{"root": "media", "available": True}]}
        # Other control settings still only take effect on the next `vcam run`.
        moved = roots.replace("port: 0", "port: 1")
        assert client.post("config/plan", json={"text": moved}).json()["restart_required"]
