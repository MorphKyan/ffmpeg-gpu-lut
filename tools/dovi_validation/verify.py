#!/usr/bin/env python3
# SPDX-License-Identifier: LGPL-2.1-or-later
"""Strict, bounded verification of displayed DV HLG frames (HEVC 8.4 -> AV1 10.4)."""

import argparse
from collections import defaultdict, deque
from contextlib import ExitStack, closing, contextmanager
from fractions import Fraction
from functools import partial
from itertools import zip_longest
import math
import os
from pathlib import Path
import select
import struct
import subprocess
import sys

# Support the isolated (-I) archive launcher, including installed copies.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from dovi_packets import Av1Events, hevc_events, require
from probe_stream import bounded_json, probe_chunks, records
from side_data import check_packet_metadata, frame_metadata, stream_defaults

HLG = {"color_range": "tv", "color_space": "bt2020nc", "color_transfer": "arib-std-b67",
       "color_primaries": "bt2020", "pix_fmt": "yuv420p10le"}
PICTURE = ("width", "height", *HLG)
STREAM_FIELDS = ",".join((*PICTURE, "codec_name", "codec_tag_string", "time_base",
                          "sample_aspect_ratio", "chroma_location", "extradata", "extradata_size"))
FRAME_FIELDS = ("packet=pos,size:packet_tags:packet_side_data:frame=pts,pkt_pos,flags,duration,interlaced_frame,chroma_location,"
                + ",".join(PICTURE) + ":frame_side_data:frame_tags")


def extradata(stream):
    """Undo ffprobe's documented hex/ASCII dump without consuming the ASCII column."""
    data = bytearray()
    for line in stream["extradata"].splitlines():
        if not line.strip():
            continue
        addr, sep, body = line.partition(": ")
        require(sep and int(addr, 16) == len(data), "invalid ffprobe extradata offset")
        data.extend(bytes.fromhex(body.split("  ", 1)[0]))
    require(len(data) == int(stream["extradata_size"]), "truncated ffprobe extradata")
    return data


def stream_info(ffprobe, path, codec, timeout):
    opts = ["-select_streams", "v:0", "-show_streams", "-show_data", "-show_entries",
            "stream=" + STREAM_FIELDS + ":stream_side_data"]
    with probe_chunks(ffprobe, opts, path, timeout) as chunks:
        doc = bounded_json(chunks)
    streams = doc.get("streams", [])
    require(len(streams) == 1, f"{path.name}: expected video stream")
    s = streams[0]
    cfg = [c for c in s.get("side_data_list", []) if c.get("side_data_type") == "DOVI configuration record"]
    expected = (8 if codec == "hevc" else 10, 4, 1, 0, 1)
    fields = ("dv_profile", "dv_bl_signal_compatibility_id", "rpu_present_flag", "el_present_flag", "bl_present_flag")
    require(len(cfg) == 1 and tuple(cfg[0].get(k) for k in fields) == expected,
            f"{path.name}: expected single-layer DV profile {expected[0]}.4")
    require(s.get("codec_name") == codec and all(s.get(k) == v for k, v in HLG.items()),
            f"{path.name}: unsupported codec or HLG picture format")
    raw = extradata(s)
    if codec == "hevc":
        require(len(raw) >= 23 and raw[0] == 1, "invalid hvcC")
        length_size = 1 + (raw[21] & 3)
        require(length_size != 3, "reserved HEVC NAL length size")
        parse = partial(hevc_events, length_size=length_size)
    else:
        require(s.get("codec_tag_string") == "av01", "expected AV1 sample entry av01")
        parse = Av1Events(raw)
    tb = Fraction(s["time_base"])
    require(tb > 0, f"{path.name}: invalid time base")
    return s, tb, parse


def display_frames(items, media, parse, info, max_packet, max_pending):
    """Match demux-order events to decoder display order by packet position.

    Edit lists can legally deliver the same file extent twice; keep a FIFO per
    position and erase it immediately on consumption. Hidden-only packets create
    no entry. A bounded reorder window fails closed on unsupported streams.
    """
    pending = defaultdict(deque)
    count = 0
    previous_pts = None
    file_size = os.fstat(media.fileno()).st_size
    defaults = stream_defaults(info.get("side_data_list", ()))
    side = info.get("codec_name", "video")
    for item in items:
        if item["type"] == "packet":
            pos, size = int(item["pos"]), int(item["size"])
            require(0 <= pos and 0 < size <= max_packet and pos + size <= file_size,
                    "unsupported or truncated MP4 sample extent")
            try:
                check_packet_metadata(item, defaults)
            except ValueError as exc:
                raise ValueError(f"{side} packet at byte {pos}: {exc}") from exc
            media.seek(pos)
            packet = media.read(size)
            require(len(packet) == size, "short MP4 packet read")
            for rpu in parse(packet):
                require(count < max_pending, "decoder reorder window exceeded")
                pending[pos].append(rpu)
                count += 1
            del packet
        elif item["type"] == "frame":
            pos, pts = int(item["pkt_pos"]), int(item["pts"])
            require(pos in pending, "no packet display event for decoded frame")
            rpu = pending[pos].popleft()
            count -= 1
            if not pending[pos]:
                del pending[pos]
            require("DISCARD" not in str(item.get("flags", "")).upper(),
                    "discard-flagged frame needs manual review")
            require(previous_pts is None or pts > previous_pts, "non-increasing display PTS")
            require(all(item.get(k) == info[k] for k in PICTURE), "picture format changed mid-stream")
            require(item.get("interlaced_frame") == 0 and "INTERLAC" not in str(item.get("flags", "")).upper(),
                    "interlaced frame or unknown scan mode")
            # Different ffprobe builds omit unspecified siting or print its name.
            require(item.get("chroma_location", "unspecified") == info.get("chroma_location", "unspecified"),
                    "chroma siting changed mid-stream")
            previous_pts = pts
            try:
                metadata = frame_metadata(item, defaults)
            except ValueError as exc:
                raise ValueError(f"{side} frame at PTS {pts}: {exc}") from exc
            duration = item.get("duration")
            if duration is not None:
                duration = int(duration)
                require(duration > 0, "invalid frame duration")
            yield pts, duration, metadata, rpu
        else:
            raise ValueError("unexpected ffprobe record")
    require(not pending, "unconsumed packet display event")


@contextmanager
def compare_process(binary, timeout):
    # No output pipe: diagnostics cannot deadlock a waiting stdin writer.
    p = subprocess.Popen([binary], stdin=subprocess.PIPE, bufsize=0)
    try:
        fd = p.stdin.fileno()
        os.set_blocking(fd, False)

        def write_pair(a, b):
            data = memoryview(struct.pack("<I", len(a)) + a + struct.pack("<I", len(b)) + b)
            while data:
                if not select.select([], [fd], [], timeout)[1]:
                    raise TimeoutError("RPU compare helper stalled")
                try:
                    size = os.write(fd, data)
                except BlockingIOError:
                    continue
                if not size:
                    raise BrokenPipeError("RPU compare helper did not accept input")
                data = data[size:]

        yield write_pair
        p.stdin.close()
        if p.wait(timeout) != 0:
            raise ValueError(f"full decoded RPU comparison failed (exit {p.returncode})")
    finally:
        if p.poll() is None:
            p.kill()
        p.stdin.close()
        p.wait()


def compare_frames(left, right, ta, tb, write_pair):
    # Integer comparison in a single common clock, including VFR and edit lists.
    scale_a, scale_b = ta.numerator * tb.denominator, tb.numerator * ta.denominator
    missing = object()
    count = 0
    prev_durations = None
    for a, b in zip_longest(left, right, fillvalue=missing):
        require(a is not missing and b is not missing, f"display frame count differs at {count}")
        pa, da, ma, ra = a
        pb, db, mb, rb = b
        require(pa * scale_a == pb * scale_b, f"display PTS differs at frame {count}")
        # VFR timing is the displayed PTS sequence plus the final hold. FFprobe's
        # intermediate duration may be a decode-order packet duration (not the
        # inter-PTS distance), especially with edit lists and reordering.
        prev_durations = (None if da is None else da * scale_a,
                          None if db is None else db * scale_b)
        require(ma[0] == mb[0], f"decoded Dolby metadata differs at frame {count}")
        if ma[1] != mb[1]:
            changed = sorted(k for k in ma[1].keys() | mb[1].keys() if ma[1].get(k) != mb[1].get(k))
            raise ValueError(f"displayed-frame side data differs at frame {count}: {', '.join(changed)}")
        require(ma[2] == mb[2], f"displayed-frame metadata tags differ at frame {count}")
        write_pair(ra, rb)
        count += 1
    require(count, "no display frames")
    require(prev_durations[0] is not None and prev_durations[0] == prev_durations[1],
            "cannot match final display duration")
    return count


def verify(a):
    inputs = [x.resolve(strict=True) for x in (a.source, a.output)]
    require(all(x.is_file() for x in inputs), "expected regular, seekable MP4 files")
    def identity(path):
        s = path.stat()
        return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns
    before = [identity(p) for p in inputs]
    left, right = [stream_info(a.ffprobe, p, codec, a.timeout)
                   for p, codec in zip(inputs, ("hevc", "av1"))]
    def geometry(s):
        matrix = [d["displaymatrix"] for d in s.get("side_data_list", []) if d.get("side_data_type") == "Display Matrix"]
        return s["width"], s["height"], s.get("sample_aspect_ratio", "1:1"), matrix
    require(geometry(left[0]) == geometry(right[0]), "display geometry changed")
    opts = ["-threads", str(a.threads), "-select_streams", "v:0", "-show_packets",
            "-show_frames", "-show_entries", FRAME_FIELDS]
    with ExitStack() as stack:
        readers = []
        for path, (info, _, parser) in zip(inputs, (left, right)):
            media = stack.enter_context(path.open("rb"))
            chunks = stack.enter_context(probe_chunks(a.ffprobe, opts, path, a.timeout))
            readers.append(stack.enter_context(closing(display_frames(records(chunks), media, parser,
                                         info, a.max_packet_bytes, a.max_pending))))
        write = stack.enter_context(compare_process(a.compare, a.timeout))
        count = compare_frames(*readers, left[1], right[1], write)
    require(before == [identity(p) for p in inputs], "media changed during verification")
    return count


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("source", type=Path)
    ap.add_argument("output", type=Path)
    ap.add_argument("--ffprobe", default="ffprobe", help="full ffprobe with HEVC and AV1 software decoders")
    ap.add_argument("--compare", required=True, help="matching FFmpeg build's RPU comparison helper")
    ap.add_argument("--timeout", type=float, default=120, help="subprocess I/O inactivity timeout in seconds")
    ap.add_argument("--threads", type=int, default=2, help="software decode threads per file")
    ap.add_argument("--max-packet-bytes", type=int, default=128 << 20, help="largest supported media packet")
    ap.add_argument("--max-pending", type=int, default=256, help="maximum buffered display events per decoder")
    args = ap.parse_args()
    try:
        require(math.isfinite(args.timeout) and args.timeout > 0 and
                min(args.threads, args.max_packet_bytes, args.max_pending) > 0, "invalid verifier limits")
        count = verify(args)
    except (OSError, ValueError, TypeError, KeyError, TimeoutError, subprocess.SubprocessError) as exc:
        print(f"DV verification failed: {exc}", file=sys.stderr)
        return 1
    print(f"Verified {count} displayed frames: timing, picture format, frame side data, full Dolby metadata and RPU placement.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
