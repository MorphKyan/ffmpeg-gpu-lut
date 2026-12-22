# SPDX-License-Identifier: LGPL-2.1-or-later
"""Parse only the supported single-layer MP4 sample layouts; do not decode pictures."""

from collections.abc import Iterator
import re

DOLBY = bytes.fromhex("b5 00 3b 00 00 08 00")
# Bound of the supported Dolby Vision RPU representation.
MAX_RPU = 8191
BAD_EBSP = re.compile(rb"\x00\x00(?:[\x00-\x02]|\x03(?:[\x04-\xff]|$))")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def leb(data, pos):
    value = 0
    for shift in range(0, 56, 7):
        require(pos < len(data), "truncated AV1 LEB128")
        byte = data[pos]
        pos += 1
        value |= (byte & 127) << shift
        if not byte & 128:
            return value, pos
    raise ValueError("invalid AV1 LEB128")


def obus(packet):
    packet = memoryview(packet)
    pos = 0
    while pos < len(packet):
        head = packet[pos]
        pos += 1
        require(head & 0x83 == 2, "invalid or unsized AV1 OBU")
        ext = None
        if head & 4:
            require(pos < len(packet), "short AV1 OBU extension")
            ext = packet[pos]
            pos += 1
            # This validator does not implement spatial layering.
            require(not ext & 0x1F, "unsupported AV1 spatial layer or reserved bits")
        size, pos = leb(packet, pos)
        require(size <= len(packet) - pos, "truncated AV1 OBU")
        yield (head >> 3) & 15, ext, packet[pos:pos + size]
        pos += size


def unwrap(data):
    require(len(data) <= 4 * MAX_RPU and data[-1:] == b"\x80", "bad Dolby OBU trailer or size")
    body = data[len(DOLBY):-1]
    value = int.from_bytes(body, "big")
    remaining = len(body) * 8

    def read(n):
        nonlocal remaining
        require(0 <= n <= remaining, "truncated Dolby EMDF")
        remaining -= n
        return (value >> remaining) & ((1 << n) - 1)

    require(read(27) == 0x01BE6841, "unrecognized Dolby EMDF header")
    size = read(8)
    while read(1):
        size = ((size + 1) << 8) + read(8)
        require(size <= MAX_RPU, "oversized Dolby RPU")
    require(0 < size <= MAX_RPU, "invalid Dolby RPU size")
    result = read(size * 8).to_bytes(size, "big")
    require(read(17) == 0x400 and remaining < 8, "invalid Dolby EMDF trailer")
    padding = remaining
    require(read(padding) == (1 << padding) - 1, "invalid Dolby EMDF padding")
    return result


def hevc_events(packet, length_size) -> Iterator[bytes]:
    packet = memoryview(packet)
    pos = 0
    rpu = None
    while pos < len(packet):
        require(pos + length_size <= len(packet), "truncated HEVC NAL length")
        n = int.from_bytes(packet[pos:pos + length_size], "big")
        pos += length_size
        require(2 <= n <= len(packet) - pos, "invalid HEVC NAL size")
        nal = packet[pos:pos + n]
        pos += n
        require(not nal[0] & 0x80 and nal[1] & 7, "invalid HEVC NAL header")
        if (nal[0] >> 1) & 63 != 62:
            continue
        require(not (nal[0] & 1 or nal[1] >> 3), "unsupported HEVC RPU layer")
        require(rpu is None and n <= 2 * MAX_RPU + 4, "duplicate or oversized HEVC RPU")
        require(BAD_EBSP.search(nal[2:]) is None, "invalid emulation prevention in HEVC RPU")
        data = bytes(nal[2:]).replace(b"\x00\x00\x03", b"\x00\x00")
        require(data[:1] == b"\x19" and 1 < len(data) <= MAX_RPU + 1, "invalid HEVC RPU")
        rpu = data[1:]
    require(rpu is not None, "HEVC sample missing RPU")
    yield rpu


class Av1Events:
    def __init__(self, extradata):
        require(len(extradata) >= 4 and extradata[0] == 0x81, "invalid av1C")
        self.sequence = False
        for typ, _, body in obus(extradata[4:]):
            if typ == 1:
                self._sequence(body)
            else:
                require(typ in (5, 15), "unexpected av1C configuration OBU")
                if typ == 5:
                    kind, off = leb(body, 0)
                    require(kind != 4 or body[off:off + len(DOLBY)] != DOLBY,
                            "frame-specific Dolby OBU in av1C")

    def _sequence(self, body):
        require(body and not body[0] & 8, "unsupported AV1 reduced sequence header")
        self.sequence = True

    def __call__(self, packet) -> Iterator[bytes]:
        pending = None
        for typ, ext, body in obus(packet):
            if typ == 5:
                kind, off = leb(body, 0)
                if kind == 4 and body[off:off + len(DOLBY)] == DOLBY:
                    require(pending is None, "duplicate Dolby OBU")
                    pending = ext, unwrap(body[off:])
                    continue
            if typ == 1:
                self._sequence(body)
            if typ in (3, 6):
                require(self.sequence and body, "missing AV1 sequence or frame header")
                # In non-reduced headers bit 7 is show_existing_frame;
                # otherwise bit 4 follows frame_type and is show_frame.
                if body[0] & 0x90:
                    require(pending is not None, "visible AV1 frame without preceding Dolby OBU")
                    require(pending[0] == ext, "Dolby/frame OBU layer mismatch")
                    yield pending[1]
                    pending = None
                    continue
            require(pending is None, "Dolby OBU not immediately before visible frame")
        require(pending is None, "orphan Dolby OBU at end of packet")
