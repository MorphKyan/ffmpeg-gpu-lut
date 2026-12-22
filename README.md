# ffmpeg-gpu-lut

A custom FFmpeg fork with the `lut3d_fp32_cuda` filter for an
NVDEC → CUDA FP32 3D LUT → NVENC pipeline. Video pixels remain on the GPU.
The filter is integrated directly into `libavfilter`; no source installation
script is required. The rest of the FFmpeg source tree and history are retained.

## Dolby Vision archive (separate from LUT grading)

Use `ffmpeg-dovi-archive INPUT.mp4 OUTPUT.mp4` for a validated single-layer
HEVC DV 8.4 → AV1 NVENC DV 10.4 archive. CQ defaults to 23. It preserves VFR
and ancillary tracks, or reports why it could not. A graded image must not
reuse its old Dolby metadata. See [supported inputs, production build, review
files and verification](doc/gpu-dovi-archive.md). The developer LUT-only
binary is not a general-purpose FFmpeg replacement.

## GPU LUT filter

- CUDA P010 (10-bit 4:2:0) or P210 (10-bit 4:2:2) input, and CUDA P010 output,
  with even width and height. P210 retains full-height chroma until after the LUT.
- Requires an explicit BT.709 YUV matrix, limited or full range, and left
  chroma location on every frame. Input primaries and transfer characteristics
  are interpreted by the selected LUT, not required to be BT.709.
- `out_range=auto` (default) follows each input frame's range; `limited` and
  `full` select an explicit output range. Quantization and metadata agree.
- RGB `.cube` 3D LUTs, size 2..129, finite values, unit domain `[0,1]`;
  1D shapers are not supported.
- FP32 tetrahedral interpolation; RGB lookup coordinates and preconverted
  floating-point YUV output nodes. Final output is quantized to P010.
- Default bilinear chroma reconstruction and 3×2 chroma reduction use a
  fused CUDA kernel. Optional Catmull–Rom/Lanczos2 paths use GPU scratch storage.
- `async=0` synchronizes each frame. `async=1:depth=4` retains input and output
  frames until CUDA events complete (depth 1..8).

The filter preserves primaries and transfer metadata; set the LUT's target
primaries/transfer after it. It does not apply an additional log or gamut
conversion. RGB LUT coordinates are clamped to [0,1]; intermediate values stay
FP32 and are only clamped to the storage range and quantized at P010 output.

## Build

Use FFmpeg's normal `configure` and `make`, or the optional Linux/WSL helper:

```sh
git clone https://github.com/FFmpeg/nv-codec-headers.git .local/nv-codec-headers
# Select the dependency revision you want before building.
git -C .local/nv-codec-headers checkout <tag-or-commit>
CUDA_HOME=/usr/local/cuda-13.3 CC=gcc-15 CXX=g++-15 CUDA_ARCH=120 JOBS=6 \
  ./tools/build-gpu-lut.sh
```

The helper installs headers into `.local/prefix`, builds in `build/gpu-lut`,
and installs to `install/`. Set `HEADERS_DIR`, `DEPS_PREFIX`, `BUILD_DIR`,
`PREFIX` or `NVCC` to override these paths. Already installed headers can also
be discovered through `pkg-config`. Additional arguments are passed to
`configure`; the helper's default configuration enables only the video
components needed for this pipeline. Audio is supported through stream copy.

Build prerequisites: a C/C++ toolchain compatible with your CUDA Toolkit,
GNU Make, pkg-config, NASM for this x86 build, and nv-codec-headers. Running the
pipeline also requires a compatible NVIDIA GPU and driver.

The original verified setup used CUDA 13.3, GCC/G++ 15 and `sm_120` (RTX 5060),
FFmpeg base `98e9256` and nv-codec-headers `eddcea9`. Other versions need validation.
NVCC builds use `--enable-nonfree`; see the upstream licensing information below.
The helper produces Linux binaries under WSL, not Windows `.exe` files.

## Use from an external workflow

Point your transcoding scripts at `install/bin/ffmpeg` and `install/bin/ffprobe`,
or the installation directory selected with `PREFIX`. Workflow scripts such as
those in `D:\CompressWorkflow` live outside this fork. A Windows workflow can
invoke a WSL build through `wsl`; a native Windows executable requires a separate
Windows build setup.
Workflows must select `lut3d_fp32_cuda` with CUDA hardware frames. An existing
Vulkan/libplacebo filter graph needs to be adapted to this filter; changing the
executable path alone is insufficient for that graph.

```sh
./install/bin/ffmpeg \
  -hwaccel cuda -hwaccel_output_format cuda -i input.mp4 \
  -map 0:v:0 -vf 'lut3d_fp32_cuda=file=look.cube' \
  -c:v av1_nvenc -preset p7 -cq:v 23 -b:v 0 output.mp4
```

See `ffmpeg -h filter=lut3d_fp32_cuda` and `doc/filters.texi` for filter options.

### Sony S-Log3 10-bit 4:2:2

The helper enables H.264 and HEVC NVDEC. A GPU/driver supporting the source's
4:2:2 codec is required; the filter does not silently convert P210 to P010 on
input. For a source whose Sony XML confirms the Rec.709 YUV matrix and whose
selected LUT converts S-Log3/S-Gamut3.Cine to Rec.709 SDR:

```sh
./install/bin/ffmpeg \
  -hwaccel cuda -hwaccel_output_format cuda -i input.mp4 \
  -map 0:v:0 \
  -vf "setparams=colorspace=bt709,lut3d_fp32_cuda=file='look.cube':out_range=auto,setparams=color_primaries=bt709:color_trc=bt709" \
  -c:v av1_nvenc -preset p7 -tune uhq -multipass fullres \
  -rc vbr -cq:v 20 -b:v 0 -spatial-aq 1 -temporal-aq 0 \
  -rc-lookahead 32 -bf 7 -b_ref_mode middle -g 300 output.mp4
```

This supplements the known matrix without changing S-Log3 code values. Input
range must already be explicit; a full-range source produces full-range P010
by default. Use `out_range=limited` when that delivery range is required.
For testing, see `tools/tests/README.gpu-lut.md`.

## Manual updates

Keep this fork's GPU LUT changes committed before merging a selected upstream
FFmpeg revision. Build and validate after the merge: this filter uses internal
FFmpeg APIs, so upstream updates may require adaptation. Update nv-codec-headers
explicitly in its own checkout and rerun the build helper; the helper does not
fetch or change dependency revisions. Use a fresh `BUILD_DIR` when changing
FFmpeg, CUDA or compiler versions to avoid stale objects. Record the tested
FFmpeg/header commits and toolkit/driver versions with your release.

The upstream remote in the prepared local checkout is named `upstream`.
Add your own GitHub repository as `origin` when it is ready. A fresh clone of
your fork may instead require adding `upstream` explicitly:

```sh
git remote add upstream https://github.com/FFmpeg/FFmpeg.git
git fetch upstream
# Commit your local changes first, then select a revision to merge.
git merge <upstream-tag-or-commit>
```

`.local/`, `toolchain/`, `build/` and `install/` are ignored local storage.
Historical workflow scripts, media and research are not part of this fork.
Custom-fork changes belong in your own repository; the contribution instructions
below describe contributions to upstream FFmpeg.

---

# FFmpeg README

FFmpeg is a collection of libraries and tools to process multimedia content
such as audio, video, subtitles and related metadata.

## Libraries

* `libavcodec` provides implementation of a wider range of codecs.
* `libavformat` implements streaming protocols, container formats and basic I/O access.
* `libavutil` includes hashers, decompressors and miscellaneous utility functions.
* `libavfilter` provides means to alter decoded audio and video through a directed graph of connected filters.
* `libavdevice` provides an abstraction to access capture and playback devices.
* `libswresample` implements audio mixing and resampling routines.
* `libswscale` implements color conversion and scaling routines.

## Tools

* [ffmpeg](https://ffmpeg.org/ffmpeg.html) is a command line toolbox to
  manipulate, convert and stream multimedia content.
* [ffplay](https://ffmpeg.org/ffplay.html) is a minimalistic multimedia player.
* [ffprobe](https://ffmpeg.org/ffprobe.html) is a simple analysis tool to inspect
  multimedia content.
* Additional small tools such as `aviocat`, `ismindex` and `qt-faststart`.

## Documentation

The offline documentation is available in the **doc/** directory.

The online documentation is available in the main [website](https://ffmpeg.org)
and in the [wiki](https://trac.ffmpeg.org).

### Examples

Coding examples are available in the **doc/examples** directory.

## License

FFmpeg codebase is mainly LGPL-licensed with optional components licensed under
GPL. Please refer to the LICENSE file for detailed information.

## Contributing

Patches should be submitted to the ffmpeg-devel mailing list using
`git format-patch` or `git send-email`. Github pull requests should be
avoided because they are not part of our review process and will be ignored.
