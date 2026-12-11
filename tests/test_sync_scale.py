"""The analysis of the synchronized-playback scale harness (scripts/sync_prototype/scale.py)."""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts.sync_prototype.scale import (
    FRAMES,
    RATE,
    _percentiles,
    clip_path,
    make_clip,
    read_marker,
    scene_frames,
)

EPOCH = 1_000_000_000_000
LEAD = 3


def _due(frame: int) -> int:
    """When ``frame`` is due on the scene clock, in monotonic nanoseconds."""
    return EPOCH + round((frame + LEAD) * 1e9 / RATE)


def test_scene_frames_place_a_reader_in_the_loop_the_clock_is_in() -> None:
    # A reader that joins in the third loop, 2 ms late on every frame.
    first = 2 * FRAMES + 10
    samples = [
        (frame % FRAMES, (frame - first) / RATE + 7.0, _due(frame) + 2_000_000)
        for frame in range(first, first + 20)
    ]
    frames, mismatched = scene_frames(samples, EPOCH, LEAD)
    assert sorted(frames) == list(range(first, first + 20)) and mismatched == 0
    assert frames[first] == _due(first) + 2_000_000


def test_scene_frames_leave_out_a_marker_that_disagrees_with_its_timestamp() -> None:
    samples = [(frame % FRAMES, frame / RATE, _due(frame)) for frame in range(10)]
    samples[4] = (99, samples[4][1], samples[4][2])
    frames, mismatched = scene_frames(samples, EPOCH, LEAD)
    assert 4 not in frames and len(frames) == 9 and mismatched == 1


def test_percentiles() -> None:
    assert _percentiles([]) == {"count": 0}
    report = _percentiles([float(value) for value in range(1, 101)])
    assert report == {"count": 100, "p50": 51.0, "p95": 96.0, "p99": 100.0, "max": 100.0}


def test_the_marker_clip_reads_back_and_is_cached_by_its_parameters(tmp_path: Path) -> None:
    av = pytest.importorskip("av")
    path = clip_path(tmp_path, 384, 192)
    assert "384x192" in path.name and f"{RATE}fps" in path.name
    make_clip(path, 384, 192)
    assert path.exists() and not list(tmp_path.glob(".*"))
    with av.open(str(path)) as source:
        assert [read_marker(frame) for frame in source.decode(video=0)] == list(range(FRAMES))


def test_the_long_run_proxy_counts_rtp_timestamp_wraps_per_session() -> None:
    from scripts.sync_prototype.long import _watching_proxy

    from captures import rtp_packet

    proxy = _watching_proxy(1)  # Nothing connects: only its counter is used.
    try:
        steps = [2**32 - 6000, 2**32 - 3000, 0, 3000]  # Forward across 2^32.
        for sequence, timestamp in enumerate(steps):
            proxy.record(rtp_packet(sequence=sequence, timestamp=timestamp, ssrc=7))
        assert proxy.wraps == 1
        # Another SSRC keeps its own last timestamp; a small step back is no wrap.
        proxy.record(rtp_packet(sequence=9, timestamp=5_000_000, ssrc=8))
        proxy.record(rtp_packet(sequence=10, timestamp=4_999_000, ssrc=8))
        assert proxy.wraps == 1
        # A new session starts from a new base: forgotten, so not counted.
        proxy.last.clear()
        proxy.record(rtp_packet(sequence=11, timestamp=10, ssrc=7))
        assert proxy.wraps == 1
    finally:
        proxy.stop.set()
        proxy.thread.join(2)
