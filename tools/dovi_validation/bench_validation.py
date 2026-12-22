#!/usr/bin/env python3
"""Replay one real packet/frame pair per side. Measures verifier scaling, not decode speed."""
import argparse
from contextlib import ExitStack, closing
from itertools import islice
import json
from pathlib import Path
import resource
from time import monotonic
from verify import FRAME_FIELDS, compare_frames, compare_process, display_frames, records, stream_info
from probe_stream import probe_chunks


def capture(ffprobe, path):
    opts = ["-threads", "1", "-select_streams", "v:0", "-show_packets", "-show_frames",
            "-show_entries", FRAME_FIELDS]
    first_packets = {}
    with probe_chunks(ffprobe, opts, path, 120) as chunks:
        for row in islice(records(chunks), 256):
            if row["type"] == "packet":
                first_packets[int(row["pos"])] = row
            elif row["type"] == "frame":
                return first_packets[int(row["pkt_pos"])], row
    raise ValueError("no first pair in decoder window")


def replay(packet, frame, total):
    yield b'{"packets_and_frames":['
    packet_json = json.dumps(packet, separators=(",", ":")).encode() + b","
    body = dict(frame)
    body.pop("pts")
    body["duration"] = 1
    frame_json = json.dumps(body, separators=(",", ":"))[:-1].encode()
    for i in range(total):
        if i:
            yield b","
        yield packet_json + frame_json + b',"pts":' + str(i).encode() + b"}"
    yield b"]}"


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("input", type=Path); ap.add_argument("output", type=Path)
    ap.add_argument("--frames", type=int, required=True)
    ap.add_argument("--ffprobe", default="ffprobe"); ap.add_argument("--compare", required=True)
    a=ap.parse_args()
    with ExitStack() as stack:
        sides, clocks=[],[]
        for path, codec in ((a.input, "hevc"), (a.output, "av1")):
            info, tb, parse = stream_info(a.ffprobe,path,codec,120)
            clocks.append(tb)
            packet,frame = capture(a.ffprobe,path)
            media = stack.enter_context(path.open("rb"))
            frames = display_frames(records(replay(packet,frame,a.frames)),media,parse,info,128<<20,256)
            sides.append(stack.enter_context(closing(frames)))
        if clocks[0]!=clocks[1]:
            raise ValueError("benchmark needs identical input/output time bases")
        write=stack.enter_context(compare_process(a.compare,120))
        start=monotonic()
        count=compare_frames(*sides,*clocks,write)
    print(f"{count} frame pairs; verifier peak RSS = {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss} KiB; "
          f"wall = {monotonic()-start:.2f} s (replay, excluding decoding)")


if __name__=="__main__":
    main()
