"""Camera model v2 phase 3b: one shared replay timeline that late readers join at a keyframe."""

from __future__ import annotations

import struct
import time
from pathlib import Path

import pytest

from captures import rtp_packet, write_interleaved_capture
from test_rtsp_replay import RtspClient
from vcam import replay_source, rtp
from vcam.replay_timeline import Join, SharedTimeline, access_points, is_keyframe
from vcam.rtsp_replay import ReplayServer

SPS, PPS, IDR, SLICE = b"\x67\x42", b"\x68\xce", b"\x65\x88", b"\x41\x9a"


def _stap(*units: bytes) -> bytes:
    return b"\x18" + b"".join(struct.pack("!H", len(unit)) + unit for unit in units)


def _fu(kind: int, *, start: bool) -> bytes:
    return bytes([0x7C, (0x80 if start else 0x40) | kind]) + b"\x00" * 8


def _packet(payload: bytes, *, padding: int = 0) -> bytes:
    packet = rtp_packet(sequence=1, timestamp=0, payload=payload)
    if not padding:
        return packet
    return bytes([packet[0] | 0x20]) + packet[1:] + b"\x00" * (padding - 1) + bytes([padding])


@pytest.mark.parametrize(
    ("encoding", "payload", "expected"),
    [
        ("H264", IDR, True),
        ("h264", IDR, True),
        ("H264", SLICE, False),
        ("H264", SPS, False),
        ("H264", _stap(SPS, PPS, IDR), True),
        ("H264", _stap(SPS, PPS), False),
        ("H264", _fu(5, start=True), True),
        ("H264", _fu(5, start=False), False),
        ("H264", _fu(1, start=True), False),
        ("H265", bytes([19 << 1, 1]), True),  # IDR_W_RADL
        ("H265", bytes([1 << 1, 1]), False),  # TRAIL_R
        ("H265", bytes([49 << 1, 1, 0x80 | 21]), True),  # FU starting a CRA
        ("H265", bytes([48 << 1, 1, 0, 2, 32 << 1, 1, 0, 2, 20 << 1, 1]), True),  # AP: VPS, IDR
        ("MP4V-ES", IDR, False),
    ],
)
def test_keyframes_are_found_in_every_packetization(
    encoding: str, payload: bytes, expected: bool
) -> None:
    assert is_keyframe(encoding, _packet(payload)) is expected


def test_padding_is_not_read_as_payload() -> None:
    assert is_keyframe("H264", _packet(IDR, padding=4))
    assert not is_keyframe("H264", _packet(b"", padding=4))
    assert not is_keyframe("H264", b"\x00" * 4)


def _units(*kinds: str) -> list[bytes]:
    """One H.264 access unit per entry; ``K`` is SPS + PPS + IDR in three packets."""
    packets: list[bytes] = []
    for frame, kind in enumerate(kinds):
        payloads = [SPS, PPS, IDR] if kind == "K" else [SLICE]
        for payload in payloads:
            packets.append(
                rtp_packet(
                    sequence=1000 + len(packets),
                    timestamp=90000 + frame * 3000,
                    marker=payload in (IDR, SLICE),
                    payload=payload + bytes([len(packets)]) * 20,
                )
            )
    return packets


def _source(tmp_path: Path, packets: list[bytes], interval: float = 0.01):
    path = tmp_path / "scene.pcap"
    write_interleaved_capture(path, packets=packets, interval=interval)
    return replay_source.load(path)


def test_access_points_start_at_the_parameter_sets_of_each_idr(tmp_path: Path) -> None:
    # Positions: K=0..2, P=3, P=4, K=5..7, P=8.
    source = _source(tmp_path, _units("K", "P", "P", "K", "P"))
    assert access_points(source) == (0, 5)
    assert access_points(_source(tmp_path, _units("P", "P", "P"))) == (0,)


def test_join_picks_the_next_access_point_on_the_shared_loop(tmp_path: Path) -> None:
    # 12 packets 10 ms apart; keyframes at positions 0 and 6 (offsets 0 and 60 ms).
    source = _source(tmp_path, _units("K", "P", "P", "P", "K", "P", "P", "P"))
    assert len(source.timeline) == 12
    assert access_points(source) == (0, 6)
    period = source.loop_period()
    assert period == pytest.approx(0.12)
    timeline = SharedTimeline.build(source, epoch_ns=10**12, speed=1.0)

    def at(seconds: float) -> Join:
        return timeline.join(10**12 + round(seconds * 1e9))

    assert at(-5) == Join(0, 0)
    assert at(0) == Join(0, 0)
    assert at(0.03) == Join(0, 6)
    assert at(0.07) == Join(1, 0)
    assert at(3 * period + 0.05) == Join(3, 6)
    offset = source.timeline[6].offset
    assert offset == pytest.approx(0.06)
    assert timeline.start_ns(Join(3, 6)) == 10**12 + round((3 * period + offset) * 1e9)
    assert timeline.first_packets(Join(3, 6)) == {0: (6, 3)}

    fast = SharedTimeline.build(source, epoch_ns=10**12, speed=2.0)
    assert fast.period == pytest.approx(period / 2)
    assert fast.join(10**12 + round(0.02 * 1e9)) == Join(0, 6)


def test_a_shared_timeline_needs_a_rewritten_loop(tmp_path: Path) -> None:
    source = _source(tmp_path, _units("K", "P"))
    for options in ({"loop": False}, {"rewrite_on_loop": False}):
        with pytest.raises(ValueError, match="shared timeline"):
            ReplayServer(source, host="127.0.0.1", port=0, epoch_ns=0, **options)  # type: ignore[arg-type]


def _play(server: ReplayServer) -> tuple[RtspClient, tuple[int, int]]:
    client = RtspClient("127.0.0.1", server.port, "replay")
    client.request("SETUP", f"{client.url}/trackID=0", Transport="RTP/AVP/TCP;interleaved=0-1")
    info = client.request("PLAY").headers["rtp-info"]
    fields = dict(part.split("=", 1) for part in info.split(";")[1:])
    return client, (int(fields["seq"]), int(fields["rtptime"]))


def test_late_readers_join_the_running_timeline_at_a_keyframe(tmp_path: Path) -> None:
    packets = _units("K", "P", "P", "P", "K", "P", "P", "P")
    source = _source(tmp_path, packets, interval=0.02)  # a 240 ms loop
    keyframe_payloads = {packets[0][12:], packets[6][12:]}
    server = ReplayServer(
        source, host="127.0.0.1", port=0, path="replay", epoch_ns=time.monotonic_ns()
    )
    server.start()
    first = second = None
    try:
        first, first_info = _play(server)
        time.sleep(0.33)  # mid-way through the second loop
        second, second_info = _play(server)
        early = first.interleaved(40)
        late = second.interleaved(12)
    finally:
        for client in (first, second):
            if client is not None:
                client.close()
        server.shutdown()

    # The late reader starts on an access point announced in RTP-Info, after loop 0.
    head = rtp.parse(late[0])
    assert late[0][12:] in keyframe_payloads
    assert (head.sequence, head.timestamp) == second_info
    assert second_info[0] >= 1000 + len(packets)
    assert rtp.parse(early[0]) is not None
    assert (rtp.parse(early[0]).sequence, rtp.parse(early[0]).timestamp) == first_info
    # Both readers see the same bytes, headers included, for the same moment.
    start = early.index(late[0])
    assert early[start : start + len(late)] == late
    # Payloads are untouched on every loop.
    payloads = {packet[12:] for packet in packets}
    assert {packet[12:] for packet in early + late} <= payloads


def test_replay_cli_passes_an_epoch_for_a_shared_timeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vcam.cli import app

    created: list[dict[str, object]] = []

    class _Server:
        def __init__(self, source, **options: object) -> None:
            created.append(options)

        def rtsp_url(self) -> str:
            return "rtsp://127.0.0.1:8554/scene"

        def serve_forever(self) -> None:
            pass

        def shutdown(self) -> None:
            pass

    monkeypatch.setattr("vcam.rtsp_replay.ReplayServer", _Server)
    path = tmp_path / "scene.pcap"
    write_interleaved_capture(path, packets=_units("K", "P"))
    runner = CliRunner()
    assert runner.invoke(app, ["replay", str(path)]).exit_code == 0
    before = time.monotonic_ns()
    result = runner.invoke(app, ["replay", str(path), "--shared-timeline"])
    assert result.exit_code == 0, result.output
    assert created[0]["epoch_ns"] is None
    assert isinstance(created[1]["epoch_ns"], int) and created[1]["epoch_ns"] >= before
