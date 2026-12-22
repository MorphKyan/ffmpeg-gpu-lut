#!/usr/bin/env python3
# SPDX-License-Identifier: LGPL-2.1-or-later
"""Verified, no-clobber HEVC 8.4 -> NVENC AV1 10.4 MP4 archival transcode."""
import argparse
from contextlib import ExitStack, contextmanager
import fcntl
from fractions import Fraction
from itertools import zip_longest
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / "dovi_validation"))
from probe_stream import bounded_json, probe_chunks, records


class NeedsCheck(ValueError):
    """Source, candidate, or verification fell outside the preservation contract."""


def require(value, why):
    if not value:
        raise NeedsCheck(why)


def probe(exe, path, timeout):
    options = ["-show_format", "-show_streams", "-show_chapters", "-show_programs",
               "-show_stream_groups", "-show_data_hash", "sha256"]
    with probe_chunks(exe, options, path, timeout) as chunks:
        data = bounded_json(chunks)
    require(data.get("streams"), "no readable streams")
    require(not data.get("programs") and not data.get("stream_groups"),
            "program/stream-group preservation is not supported")
    return data


def dvd_config(s):
    configs = [d for d in s.get("side_data_list", []) if d.get("side_data_type") == "DOVI configuration record"]
    require(len(configs) == 1, "expected one Dolby Vision configuration record")
    return configs[0]


def source_video(src):
    streams = src["streams"]
    require([s["index"] for s in streams] == list(range(len(streams))), "non-contiguous track indices")
    video = [s for s in streams if s.get("codec_type") == "video"]
    primary = [s for s in video if not s.get("disposition", {}).get("attached_pic")]
    require(len(primary) == 1 and primary[0] is video[0], "expected exactly one primary video before any cover art")
    s = primary[0]
    require(s["codec_name"] == "hevc" and s.get("pix_fmt") == "yuv420p10le", "expected 10-bit HEVC 4:2:0")
    require((s.get("color_range"), s.get("color_primaries"), s.get("color_space"), s.get("color_transfer"))
            == ("tv", "bt2020", "bt2020nc", "arib-std-b67"), "expected limited-range BT.2020/HLG")
    require(s.get("chroma_location") in (None, "unspecified", "left", "topleft"),
            "source chroma sample location cannot be represented in AV1")
    require(s.get("field_order") in (None, "unknown", "progressive"), "interlaced source not supported")
    c = dvd_config(s)
    require(tuple(c.get(k) for k in ("dv_profile", "dv_bl_signal_compatibility_id", "bl_present_flag",
                                      "el_present_flag", "rpu_present_flag")) == (8, 4, 1, 0, 1),
            "only single-layer Dolby Vision 8.4 is supported")
    require(all(t.get("codec_name") and t.get("codec_type") in
                ("video", "audio", "subtitle", "data", "attachment") for t in streams),
            "unknown track type or codec")
    return s["index"]


def encode_command(exe, path, output, src, v, args):
    # -map 0 keeps every track in original order; only the selected video is encoded.
    # No user-controlled filters/autorotation: the source RPU must describe unchanged pixels.
    cmd = [exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-copyts",
           "-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-noautorotate", "-i", str(path),
           "-map", "0", "-map_metadata", "0", "-map_chapters", "0", "-c", "copy"]
    for opt, val in (("c", "av1_nvenc"), ("preset", args.preset), ("tune", args.tune), ("multipass", args.multipass),
                     ("rc", "vbr"), ("cq", str(args.cq)), ("b", "0"), ("spatial-aq", "1"), ("temporal-aq", "0"),
                     ("rc-lookahead", str(args.lookahead)), ("bf", str(args.b_frames)),
                     ("b_ref_mode", args.b_ref_mode), ("g", str(args.gop)),
                     ("fps_mode", "passthrough"), ("enc_time_base", "demux"), ("dolbyvision", "1")):
        cmd += [f"-{opt}:{v}", val]
    location = src["streams"][v].get("chroma_location")
    if location in ("left", "topleft"):
        cmd += [f"-chroma_sample_location:{v}", location]
    for t in src["streams"]:
        flags = "+".join(k for k, value in t.get("disposition", {}).items() if value)
        cmd += [f"-disposition:{t['index']}", flags or "0"]
    # ftyp is regenerated for AV1. Never re-emit the source brands as user
    # metadata; for a native, second-aligned mvhd time avoid a duplicate mdta key.
    excluded = ["major_brand", "minor_version", "compatible_brands"]
    time = src["format"].get("tags", {}).get("creation_time", "")
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}(?:\.0+)?Z", time):
        excluded.append("creation_time")
    return cmd + ["-avoid_negative_ts", "disabled", "-movflags", "+use_metadata_tags",
                  "-mdta_exclude", ",".join(excluded), "-write_btrt", "0",
                  "-strict", "unofficial", "-f", "mp4", "-n", str(output)]


def retain_tags(before, after, ignore, context):
    ours, theirs = before.get("tags", {}), after.get("tags", {})
    for key, value in ours.items():
        if key not in ignore:
            require(theirs.get(key) == value, f"{context}: metadata tag {key!r} changed or was lost")


def qtime(s, key):
    return Fraction(s["time_base"]) * int(s[key])


def validate_manifest(src, dst, v):
    require(len(src["streams"]) == len(dst["streams"]), "track count changed")
    # Container brands/revision and writing encoder describe the new file, not user metadata.
    retain_tags(src["format"], dst["format"], {"major_brand", "minor_version", "compatible_brands", "encoder"}, "container")
    sch, dch = src.get("chapters", []), dst.get("chapters", [])
    require(len(sch) == len(dch), "chapter count changed")
    for a, b in zip(sch, dch):
        require(all(qtime(a, k) == qtime(b, k) for k in ("start", "end")), "chapter timeline changed")
        retain_tags(a, b, set(), "chapter")
    for i, (a, b) in enumerate(zip(src["streams"], dst["streams"])):
        ctx = f"track {i}"
        require(a["index"] == b["index"] == i and a["codec_type"] == b["codec_type"], ctx + ": track order/type changed")
        require(a.get("disposition", {}) == b.get("disposition", {}), ctx + ": disposition changed")
        retain_tags(a, b, {"encoder", "vendor_id"} if i == v else set(), ctx)
        if i == v:
            require(b.get("codec_name") == "av1" and b.get("codec_tag_string") == "av01", "not AV1 in MP4")
            for k in ("width", "height", "pix_fmt", "color_range",
                      "color_primaries", "color_space", "color_transfer", "chroma_location"):
                require(a.get(k) == b.get(k), ctx + f": video geometry/color {k} changed")
            # Unsignalled SAR has the same display geometry as square pixels;
            # unknown field_order is resolved by the verifier's decoded-frame scan.
            sar = lambda s: Fraction(s["sample_aspect_ratio"].replace(":", "/")) if s.get("sample_aspect_ratio") not in (None, "N/A", "0:1") else Fraction(1)
            require(sar(a) == sar(b), ctx + ": pixel aspect ratio changed")
            require(b.get("field_order") in (None, "unknown", "progressive"), "interlaced output")
            ac, bc = a.get("side_data_list", []), b.get("side_data_list", [])
            require([d for d in ac if d.get("side_data_type") != "DOVI configuration record"]
                    == [d for d in bc if d.get("side_data_type") != "DOVI configuration record"],
                    ctx + ": display matrix or non-Dolby side data changed")
        else:
            for k in ("codec_name", "codec_tag_string", "profile", "sample_rate", "channels", "channel_layout",
                      "width", "height", "pix_fmt", "extradata_size", "extradata_hash", "side_data_list"):
                require(a.get(k) == b.get(k), ctx + f": copied {k} changed")


@contextmanager
def packets(ffprobe, path, track, timeout):
    # Compare every copied packet, including decoded timing units, bytes and
    # its structured side data (e.g. AAC skip samples). Use bounded records.
    options = ["-select_streams", str(track["index"]), "-show_packets", "-show_entries",
               "packet=pts,dts,duration,flags,size,data_hash:packet_side_data", "-show_data_hash", "sha256"]
    with probe_chunks(ffprobe, options, path, timeout) as chunks:
        def normalized():
            for packet in records(chunks, "packets"):
                require("data_hash" in packet and packet.get("pts") not in (None, "N/A"),
                        "unverifiable copied packet")
                for k in ("pts", "dts", "duration"):
                    if k in packet and packet[k] != "N/A":
                        packet[k] = Fraction(track["time_base"]) * int(packet[k])
                yield packet
        yield normalized()


def validate_copies(ffprobe, path, output, src, dst, v, timeout):
    for i, (a, b) in enumerate(zip(src["streams"], dst["streams"])):
        if i == v:
            continue
        with packets(ffprobe, path, a, timeout) as left, packets(ffprobe, output, b, timeout) as right:
            for n, (x, y) in enumerate(zip_longest(left, right)):
                require(x == y, f"track {i}, packet {n}: payload, timing, flags or side data changed")


@contextmanager
def directory_fd(path, *, nofollow=False):
    # Closing the fd also releases an attached flock on every exit, even SIGKILL.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
    fd = os.open(path, flags | (os.O_NOFOLLOW if nofollow else 0))
    try:
        yield fd
    finally:
        os.close(fd)


def absent(fd, name):
    if fd is not None:
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)  # includes dangling symlinks
        except FileNotFoundError:
            return True
        return False
    return True


def publish(temp, dest, review, *, verified):
    # Both publication routes share this inode. Lock only the recheck/link
    # critical section: independent encodes and all verification remain parallel.
    with ExitStack() as stack:
        archive_fd = stack.enter_context(directory_fd(dest.parent))
        fcntl.flock(archive_fd, fcntl.LOCK_EX)
        if not verified:
            review.parent.mkdir(exist_ok=True)
        try:
            review_fd = stack.enter_context(directory_fd(review.parent, nofollow=True))
        except FileNotFoundError:
            if not verified:
                raise
            review_fd = None
        if review_fd is not None:
            require(not os.path.samestat(os.fstat(review_fd), os.fstat(archive_fd)),
                    "archive and review directories resolve to the same location")
        require(absent(archive_fd, dest.name), f"destination already exists: {dest}")
        require(absent(review_fd, review.name), f"existing review candidate: {review}")
        # External non-cooperating writers cannot be overwritten even if a name
        # appears after the recheck. Do not fall back to a replacing rename().
        os.link(temp, dest.name, dst_dir_fd=archive_fd if verified else review_fd)


def checked_child(argv, stage, redact=()):
    """Keep a bounded first/tail diagnostic; never stringify an entire command line."""
    limit = 4096
    first, tail = bytearray(), bytearray()
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE) as child:
        try:
            with child.stderr:
                for chunk in iter(lambda: child.stderr.read(8192), b""):
                    first.extend(chunk[:limit - len(first)])
                    tail.extend(chunk)
                    if len(tail) > limit:
                        del tail[:-limit]
            rc = child.wait()
        except BaseException:
            child.kill()
            raise
    if rc == 0:
        return
    lines = []
    for region in (first, tail):
        for raw in region.decode("utf-8", "replace").splitlines():
            line = " ".join("".join(ch if ch.isprintable() else " " for ch in raw).split())
            for value, label in redact:
                if str(value):
                    line = line.replace(str(value), label)
            if line and line not in lines:
                lines.append(line)
    # The verifier terminates with a human-readable cause. Prefer it over
    # generic exit text; optionally retain a more specific native-parser error.
    priority = [x[len("DV verification failed:"):].strip() for x in lines
                if x.startswith("DV verification failed:")]
    other = [x for x in lines if not x.startswith("DV verification failed:")]
    reason = "; ".join((priority[-1:] + other[:1]) if priority else other[:1])
    raise NeedsCheck(f"{stage} failed (exit {rc}): {reason[:512] or 'no diagnostic output'}")


def run(args):
    path = args.input.resolve(strict=True)
    source_stat = path.stat()
    def unchanged():
        now = path.stat()
        require((source_stat.st_dev, source_stat.st_ino, source_stat.st_size, source_stat.st_mtime_ns)
                == (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns), "source changed during verification")

    dest = args.output.absolute()
    require(path.is_file() and dest.suffix.lower() == ".mp4", "expected a regular input and an .mp4 destination")
    require(not os.path.lexists(dest), f"destination already exists: {dest}")
    review_dir = args.review_dir or dest.parent / "need_check"
    require(not review_dir.is_symlink() and review_dir.resolve() != dest.parent.resolve(),
            "review directory must be distinct from the final directory")
    review = review_dir / dest.name
    require(not os.path.lexists(review), f"existing review candidate: {review}")
    require(shutil.which(args.ffmpeg) and shutil.which(args.ffprobe), "FFmpeg or FFprobe not found")
    require(args.verify.is_file() and args.compare.is_file() and os.access(args.compare, os.X_OK),
            "Dolby verification tools not installed (set --compare if needed)")
    src = probe(args.ffprobe, path, args.timeout)
    primary = source_video(src)
    # Avoid overwriting third-party files on a race. A safe publication needs an
    # atomic no-replace hard link on this filesystem; never silently use rename().
    with tempfile.TemporaryDirectory(prefix=".dovi-archive-", dir=dest.parent) as tmpdir:
        temp = Path(tmpdir) / "candidate.mp4"
        private_paths = ((path, "<input>"), (temp, "<candidate>"), (args.compare, "<RPU helper>"),
                         (args.ffprobe, "<FFprobe>"), (args.ffmpeg, "<FFmpeg>"))
        checked_child(encode_command(args.ffmpeg, path, temp, src, primary, args), "encoding", private_paths)
        try:
            dst = probe(args.ffprobe, temp, args.timeout)
            validate_manifest(src, dst, primary)
            validate_copies(args.ffprobe, path, temp, src, dst, primary, args.timeout)
            checked_child([sys.executable, "-I", str(args.verify), "--timeout", str(args.timeout),
                           "--ffprobe", args.ffprobe, "--compare", str(args.compare), str(path), str(temp)],
                          "Dolby verification", private_paths)
            unchanged()
        except (NeedsCheck, subprocess.CalledProcessError, TimeoutError, OSError, KeyError, ValueError) as exc:
            publish(temp, dest, review, verified=False)
            raise NeedsCheck(f"{exc}; candidate saved for review: {dest.name}") from exc
        publish(temp, dest, review, verified=True)
    print(f"Verified and published: {dest}")


def parser():
    base = BASE / "dovi_validation"
    # Installed tools use their sibling binary pair even when another ffmpeg is on PATH.
    bindir = BASE.parent.parent / "bin" if BASE.parent.name == "libexec" else None
    def executable(name):
        return os.environ.get("DOVI_ARCHIVE_" + name.upper(), str(bindir / name) if bindir else name)

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--cq", type=int, choices=range(64), default=23, metavar="0..63", help="NVENC constant quality (default 23)")
    p.add_argument("--preset", choices=[f"p{i}" for i in range(1, 8)], default="p7")
    p.add_argument("--tune", choices=("hq", "uhq", "ll", "ull"), default="uhq")
    p.add_argument("--multipass", choices=("disabled", "qres", "fullres"), default="fullres")
    p.add_argument("--lookahead", type=int, choices=range(33), default=32, metavar="0..32")
    p.add_argument("--b-frames", type=int, choices=range(8), default=7, metavar="0..7")
    p.add_argument("--b-ref-mode", choices=("disabled", "each", "middle"), default="middle")
    p.add_argument("--gop", type=positive, default=60)
    p.add_argument("--ffmpeg", default=executable("ffmpeg"))
    p.add_argument("--ffprobe", default=executable("ffprobe"))
    p.add_argument("--compare", type=Path, default=os.environ.get("DOVI_ARCHIVE_COMPARE", base / "compare"))
    p.add_argument("--timeout", type=positive, default=120, help="seconds without verification progress (not a whole-file limit)")
    p.add_argument("--review-dir", type=Path, help="store a playable but unverified candidate here (default: OUTPUT_DIR/need_check)")
    p.set_defaults(verify=base / "verify.py")
    return p


def positive(text):
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def main():
    args = parser().parse_args()
    try:
        run(args)
    except (NeedsCheck, subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
        print(f"NEED_CHECK: {exc}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
