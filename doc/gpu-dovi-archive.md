# Verified AV1/NVENC Dolby Vision archives (Linux / WSL)

This is a **separate path from color grading**. It converts a single-layer HEVC Dolby Vision 8.4 base layer (progressive 10-bit 4:2:0, limited-range BT.2020/HLG) to AV1 Profile 10.4 with NVENC. It carries the *meaning* of the RPU into AV1 T.35 metadata, not its original HEVC serialization; pixels are re-encoded, not lossless. It is not Dolby certified or a guarantee of support on a particular TV. Use the normal LUT path for a graded render, without reusing the original Dolby metadata.

## One file

    ffmpeg-dovi-archive original.mp4 archive.mp4
    ffmpeg-dovi-archive original.mp4 archive.mp4 --cq 20 --preset p5 --review-dir review

Defaults match the compression workflow: CQ 23, P7/UHQ, full-resolution VBR multipass, 32-frame lookahead, seven B frames with middle reference, GOP 60. Run `--help` for controlled overrides: no arbitrary filters, cuts or frame-rate conversion. CUDA/NVDEC decodes; AV1 NVENC encodes. Software FFprobe and the paired native RPU parser verify the result. A strict validation may be slower than encoding. Leave the source in place.

* Exit **0**: the named MP4 was published after all checks.
* Exit **3**: the source, encode, destination or verification did not meet the contract. Read stderr. A completed, unverified candidate is linked into `need_check/` (or `--review-dir`) under the output basename. A preflight/encode failure does not publish partial output. No source copy is created in either location. A disk error/race may preclude creating a review candidate; the program then reports the actual error.
* The destination directory must exist; the final and review directories must be distinct and support hard links from the temporary work directory and directory flock on the final directory. Use the same review-directory setting for concurrent invocations targeting the same destination. A short, kernel-released lock around the final recheck/link prevents racing good and review results; a crashed process leaves no lock file. Source, existing archive and existing review files are never overwritten. The final name is linked atomically only after verification. SIGKILL/power loss can leave a hidden scratch directory. Thresholds for whether a smaller file is worth keeping belong to the caller, not the codec.
* The installed launcher resolves FFmpeg, FFprobe and the comparator from its own installation prefix. `--ffmpeg`, `--ffprobe`, `--compare` and `DOVI_ARCHIVE_*` overrides are for integrations/testing. Use the intended pair; a probe unable to decode the stream fails closed.

## What is checked

- No LUT or automatic display rotation is applied. Every displayed frame (including AV1 hidden references/show-existing cases) is matched by exact rational PTS and full reconstructed Dolby data, including known extension blocks. The final hold, geometry, pixel format, colorimetry, chroma siting, display matrix and visible scan mode are checked. `-fps_mode passthrough -enc_time_base demux` keeps a variable timeline rather than synthesizing a fixed rate. Unknown or unsupported features cause review, not a heuristic match.
- Every mapped track is retained in original order. Ancillary audio, subtitles, data and covers are stream-copied where MP4 supports them; compare payload hashes, timing, flags and packet side data for every packet. Compare dispositions, codec extradata, chapters, track tags and demuxer-visible user metadata. Generated codec/brand/writer fields describe the new deliverable, not the original. MP4 does not expose all vendor-private boxes through FFmpeg: this is **not** a byte-exact box-preservation tool. Use the original for forensic or vendor-exclusive data. Re-muxing unsupported tracks, groups, timestamps or metadata triggers review rather than quietly publishing a subset.
- The MOV muxer's optional `mdta_exclude` keeps the original phone creation time parseable (no artificial duplicate in both mvhd and mdta) and avoids copying old codec brands into new custom tags. It has no effect on unrelated writers unless explicitly enabled.
- The GPU LUT deliberately strips color-dependent side data as the upstream software LUT does. Reattaching a pre-grade dynamic RPU to different pixels is incorrect.
- See [validator details and tests](../tools/dovi_validation/README.md). This is an archive format/timing test, not a VMAF/SSIM or target-device certification.

## Rebuild and stage before replacing an installation

Source baseline for this feature: fork `427913d525648c6618692099cce2667949d88d49` (upstream FFmpeg `98e92563a3b60dbf6d370fd3491d7f896398e4c1`). For an exact build select this feature's released commit, not moving master; the code is integrated, not an external untracked patch. Tested NVENC headers `eddcea9e27f6b772057c9b3f87de2cc1737faffc` (the production build helper checks HEAD and a clean tree). Prepare CUDA and the codec dependencies of the installed baseline: the small LUT developer build cannot replace a full FFmpeg.

    git clone https://github.com/FFmpeg/nv-codec-headers.git nv-codec-headers
    git -C nv-codec-headers checkout --detach eddcea9e27f6b772057c9b3f87de2cc1737faffc
    HEADERS_DIR="$PWD/nv-codec-headers" PREFIX=/opt/ffmpeg-gpu-dovi-current DESTDIR="$PWD/stage" \
      BASELINE_FFMPEG="$(command -v ffmpeg)" ./tools/build-dovi-production.sh

The staged DESTDIR+PREFIX must be empty. The compiled-in data directory uses the final PREFIX, and presets are installed under the staged share directory. The sample command does not write /opt. Use BASELINE_PROFILE instead of BASELINE_FFMPEG on a clean build host without an old binary. Configure uses the baseline's enable/disable feature selection, not its obsolete absolute paths. Provide matching dependencies, optional cross toolchain/C and linker flags separately, e.g. `./tools/build-dovi-production.sh --pkg-config-flags=--static --cross-prefix=...`; set `CC`, `CXX`, `NVCC_HOST_CXX`, `NVCC`, `PKG_CONFIG_PATH`, `BUILD_DIR`, `JOBS` and `CUDA_ARCH` if needed. With one compute capability across the build host's GPUs, the CUDA architecture is detected. The exact external library versions are provided by the selected SDK/sysroot, not downloaded at runtime. For the tested BtbN-compatible profile the Linux GPL dependency image for amd64 is pinned to OCI manifest `sha256:913c8efb36c289e91efd655d21fe510fc654a26b364fcaf98d38a17e9a2be96d`, with libzvbi 0.2.44 built for the same target. Use compatible platform headers/libraries; downloading that image alone does not install the toolchain or grant distribution rights. The NVCC/GPL/--enable-nonfree build is for local use, not binary redistribution.

For the actual Ubuntu/WSL x86-64 packaging procedure, see the [pinned BtbN-compatible build recipe](dovi-btbn-build.md).

For an equivalent existing static build, run `make DESTDIR=/your/staging install-progs install-data` in its build directory; `tools/install-dovi-archive.sh BUILD_DIR PREFIX` builds the companion parser with that same toolchain and static FFmpeg libraries. Both staging workflows keep system-wide pointers untouched. `tools/compare-ffmpeg-features.py OLD/ffmpeg NEW/ffmpeg` outputs the full inventory difference and returns failure on a loss or absent archive feature. Listings are not runtime tests: exercise full fixtures, such as:

    python3 -m unittest discover -s tools/dovi_validation -p 'test_verify.py'
    DOVI_TEST_CLI="$PWD/stage/opt/ffmpeg-gpu-dovi-current/bin/ffmpeg-dovi-archive" \
      DOVI_TEST_ORIGINAL="/path/to/local-dv-8.4-with-audio.mp4" \
      python3 tools/tests/test_dovi_archive.py -v

The optional end-to-end test uses an existing compatible FFmpeg (`DOVI_TEST_FIXTURE_FFMPEG`) to make a temporary rotated, two-audio, subtitled fixture, checks the production entry, no clobber and review routing. Do not add private media to the repository.
