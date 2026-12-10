"""The video of a capture as an Annex B elementary stream.

A capture holds RTP packets, which no decoder reads from a file. Its H.264 or
H.265 video track is rebuilt here as the byte stream a decoder does read: the
NAL units of the RTP payloads (single units, aggregation packets and
fragmentation units, RFC 6184 and RFC 7798), each behind a start code, from an
access point on. Parameter sets come from the SDP description when it has
them, and from the stream itself otherwise.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass

from . import rtp, sdp
from .replay_source import ReplaySource, ReplayTrack
from .replay_timeline import (
    _H264_FU_A,
    _H264_STAP_A,
    _H265_AP,
    _H265_FU,
    _aggregated,
    frame_interval,
    keyframes,
)

START_CODE = b"\x00\x00\x00\x01"
#: The FFmpeg demuxer that reads the stream of each encoding.
FORMATS = {"H264": "h264", "H265": "hevc", "HEVC": "hevc"}
#: Used when the capture does not tell its frame rate.
DEFAULT_FPS = 25.0
_SPROP = ("sprop-vps", "sprop-sps", "sprop-pps", "sprop-parameter-sets")


class AnnexBError(ValueError):
    """The capture has no video this module can rebuild."""


@dataclass(frozen=True)
class ElementaryStream:
    """An Annex B stream that starts at an access point."""

    format: str
    """The FFmpeg demuxer that reads it: ``h264`` or ``hevc``."""
    data: bytes
    fps: float


def video_track(source: ReplaySource) -> ReplayTrack | None:
    """The first H.264 or H.265 video track, the one access points are read from."""
    return next(
        (
            track
            for track in source.tracks
            if track.media_type == "video"
            and (track.media.encoding(track.payload_type) or "") in FORMATS
        ),
        None,
    )


def parameter_sets(media: sdp.MediaDescription, payload_type: int) -> list[bytes]:
    """The parameter sets of the SDP ``a=fmtp`` line, in decoding order."""
    prefix = f"a=fmtp:{payload_type} "
    values: dict[str, str] = {}
    for line in media.lines:
        if not line.startswith(prefix):
            continue
        for part in line[len(prefix) :].split(";"):
            name, found, value = part.strip().partition("=")
            if found:
                values[name.strip().lower()] = value.strip()
    units: list[bytes] = []
    for name in _SPROP:
        for item in values.get(name, "").split(","):
            try:
                unit = base64.b64decode(item, validate=True)
            except (binascii.Error, ValueError):
                continue
            if unit:
                units.append(unit)
    return units


def payload_of(packet: bytes) -> tuple[rtp.RtpHeader, bytes] | None:
    """The RTP header and the payload of a packet, without its padding."""
    header = rtp.parse(packet)
    if header is None:
        return None
    end = len(packet)
    if packet[0] & 0x20 and end > header.header_length:
        end -= packet[-1]
    return header, packet[header.header_length : end]


class Depacketizer:
    """Collects the NAL units of RTP payloads fed in sequence order."""

    def __init__(self, encoding: str) -> None:
        self.h265 = FORMATS[encoding] == "hevc"
        self.units: list[bytes] = []
        self._fragment: bytearray | None = None
        self._sequence: int | None = None

    def push(self, header: rtp.RtpHeader, payload: bytes) -> None:
        if self._sequence is not None and header.sequence != (self._sequence + 1) & 0xFFFF:
            # A packet is missing: the unit being reassembled cannot be completed.
            self._fragment = None
        self._sequence = header.sequence
        if len(payload) < (2 if self.h265 else 1):
            return
        if self.h265:
            self._push_h265(payload)
        else:
            self._push_h264(payload)

    def _push_h264(self, payload: bytes) -> None:
        kind = payload[0] & 0x1F
        if 1 <= kind <= 23:
            self.units.append(payload)
        elif kind == _H264_STAP_A:
            self.units.extend(_aggregated(payload, 1))
        elif kind == _H264_FU_A and len(payload) > 2:
            header = bytes([(payload[0] & 0xE0) | (payload[1] & 0x1F)])
            self._fragmented(header, payload[1], payload[2:])

    def _push_h265(self, payload: bytes) -> None:
        kind = (payload[0] >> 1) & 0x3F
        if kind == _H265_AP:
            self.units.extend(_aggregated(payload, 2))
        elif kind == _H265_FU and len(payload) > 3:
            header = bytes([(payload[0] & 0x81) | ((payload[2] & 0x3F) << 1), payload[1]])
            self._fragmented(header, payload[2], payload[3:])
        elif kind < _H265_AP:
            self.units.append(payload)

    def _fragmented(self, header: bytes, flags: int, data: bytes) -> None:
        if flags & 0x80:  # start
            self._fragment = bytearray(header)
        if self._fragment is None:
            return
        self._fragment += data
        if flags & 0x40:  # end
            self.units.append(bytes(self._fragment))
            self._fragment = None


def rebuild(source: ReplaySource, *, start: float = 0.0, seconds: float) -> ElementaryStream:
    """``seconds`` of the capture's video, from the last access point at or before ``start``.

    ``start`` and ``seconds`` count from the first packet of the capture.
    Without an access point that early, the stream starts at the first one.
    """
    track = video_track(source)
    if track is None:
        raise AnnexBError("this capture has no H.264 or H.265 video track")
    points = keyframes(source)
    if not points:
        raise AnnexBError("this capture has no keyframe to start decoding at")
    timeline = source.timeline
    first = max(
        (point for point in points if timeline[point].offset <= start),
        default=points[0],
    )
    end = timeline[first].offset + seconds
    encoding = track.media.encoding(track.payload_type) or ""
    reader = Depacketizer(encoding)
    for entry in timeline[first:]:
        if entry.offset > end:
            break
        if entry.track_index != track.index:
            continue
        found = payload_of(entry.data)
        if found is not None and found[0].payload_type == track.payload_type:
            reader.push(*found)
    if not reader.units:
        raise AnnexBError("this capture has no video that could be rebuilt")
    units = [*parameter_sets(track.media, track.payload_type), *reader.units]
    interval = frame_interval(source)
    fps = 1 / interval if interval and 1 <= 1 / interval <= 240 else DEFAULT_FPS
    return ElementaryStream(
        format=FORMATS[encoding],
        data=b"".join(START_CODE + unit for unit in units),
        fps=fps,
    )
