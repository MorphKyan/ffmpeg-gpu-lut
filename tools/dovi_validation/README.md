# Verifying a Dolby Vision archive

`verify.py --ffprobe PATH --compare HELPER SOURCE.mp4 ENCODED.mp4`
is the archive command's read-only video acceptance test. Use a full FFprobe
that can software-decode HEVC and AV1 and expose per-frame Dolby Vision side
data (e.g. a build with libdav1d). Build the small compare helper against this
checkout's libavcodec/libavutil; its private parser ABI is **not** a system ABI.

Only single-layer, progressive, limited-range 10-bit BT.2020 HLG HEVC 8.4 to
AV1 10.4 is supported. The gate compares every displayed frame's timestamp at
rational precision, the final hold, picture format and decoded Dolby metadata.
It also reads the underlying MP4 samples. Each AV1 displayed frame (including a
show-existing frame) must have exactly one immediately preceding Dolby metadata
OBU on the same layer; a hidden frame must not consume one. Demux-order events
are joined to decoded frames by sample offset (a FIFO for repeated edit-list
extents). The helper checks RPU CRC and compares complete normalized FFmpeg
metadata, including extension blocks; parser warnings are an error. This is a
semantic comparison of supported metadata, not bitwise HEVC/AV1 equivalence,
pixel identity or certification for a particular player. The archive command
separately checks the other tracks and their metadata.

**Displayed-frame metadata.** We compare all text frame tags and the *effective*
values of full 3×3 display matrices (not just a rotation angle), mastering
primaries/luminance, content-light levels, ambient viewing environment and
active format. A decoded frame may inherit these static values from its stream
or repeat them explicitly. HEVC's extra raw Dolby buffer marker may be absent
on AV1: the sample parser and C helper already check the actual payload for
each display event. Only motion vectors, codec encoding parameters and
packet/stream quality/CPB diagnostics are exempt as coding internals.

Any other FFprobe-visible side data on the primary video is unsupported.
Examples are unregistered user SEI, captions, ICC, EXIF, other dynamic-HDR
schemes, film grain, stereo metadata, and future unknown types. A type label,
name or byte count never proves that a payload survived, even when both sides
print the same label. Unmatched packet-local metadata is also rejected rather
than guessed across reordered or hidden frames. When the archive gate rejects
a candidate, it remains in `need_check`, with the displayed PTS or packet
offset where applicable. This contract covers displayed metadata exposed by
the specified decoders, plus the independently parsed Dolby RPU; it is not
a preservation claim for private bitstream extensions those decoders do not
expose.

The verifier keeps one packet and a bounded decoder reorder window per input,
plus current probe records and the two RPU contexts. An oversized packet or
reorder window fails rather than being skipped. `--threads`,
`--max-packet-bytes`, `--max-pending` and the subprocess inactivity
`--timeout` are configurable. These bounds describe our validator, not
FFprobe's own codec buffers or the MP4 demuxer's sample index. No duration limit
or sampling interval is applied.

## Tests

Run the dependency-free unit suite in this directory:
`python3 -B -m unittest -v test_verify`. To test the real MP4 negative cases:

```sh
python3 test_mp4_negatives.py --ffprobe "$FFPROBE" --compare "$COMPARE" "$SOURCE" "$ENCODED"
```

That optional fixture writer is intentionally narrow: it accepts a short,
non-fragmented MP4 pair with one video, stco/co64 + stsz sample tables,
and two different equal-length output Dolby OBUs. All mutations are written
only into a temporary directory. Four output mutations exercise duplicated,
missing, misplaced and exchanged Dolby metadata. A fifth case injects a
valid HEVC prefix SEI (type 5, UUID and opaque user bytes) at the first source
video sample. The unmodified AV1 cannot account for it and must be rejected
with its concrete metadata type.

To measure verifier memory independently of GPU encoding and decoder speed,
replay the first real packet/frame pair of a matching sample. The benchmark
requires the two test fixtures to use the same time base:

```sh
for n in 1800 108000; do
  python3 bench_validation.py --frames "$n" --ffprobe "$FFPROBE" --compare "$COMPARE" "$SOURCE" "$ENCODED"
done
```

The row parser, raw packet extraction, metadata comparison and C helper run for
**every** repeated pair. Reported peak RSS is for Python on Linux, and the
timing excludes full-length video decoding. A real long clip can be validated
with the regular verify command. No media fixtures or private paths are stored
in the repository.
