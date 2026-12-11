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
