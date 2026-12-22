# Rebuilding the full Linux x86-64 NVENC/LUT/Dolby Vision package

This is the **full-feature local build**, not the small GPU-LUT developer preset.
It rebuilds the checked-out FFmpeg source and the native per-frame verifier, retains
the reference build's codec/filter/format capabilities and stages a matching FFmpeg,
FFprobe, presets and archival CLI. It does not install anything on the system. The
GPL + NVCC configuration uses `--enable-nonfree`; do not redistribute the binary.

## From a clean directory

Use an x86-64 GNU/Linux build host (including WSL2) with a filesystem that supports
Unix permissions and symlinks, several GiB of space, an NVIDIA CUDA toolkit with
`nvcc`, and a host C++ compiler supported by that toolkit. Runtime GPU tests also
require a compatible NVIDIA driver/NVENC-capable GPU. The tested host used Ubuntu
26.04, CUDA 13.3, host `g++-15`, and an RTX 5060 (compute capability 12.0).
The SDK's x86-64 GCC 16.2 cross compiler and the NVCC **host** compiler are separate.

1. Check out the fork's **reviewed release commit**. Do not substitute latest FFmpeg
   upstream or a different CUDA-LUT prototype. Install host build tools if not already
   available; e.g. Debian/Ubuntu packages `build-essential nasm pkg-config git python3
   bubblewrap autoconf automake libtool gettext autopoint ca-certificates tar`.
   Use Python 3.11+ and GNU tar; configure any distro restrictions on bubblewrap
   through your administrator. The script never installs packages or requires Docker.
2. Start in the checkout, as an ordinary user on a system allowing bubblewrap.
   Point `CUDA_HOME` and `NVCC_HOST_CXX` at your actual installations:

   ```bash
   work=$(mktemp -d "$HOME/ffmpeg-full.XXXXXXXX")
   export CUDA_HOME=/usr/local/cuda NVCC_HOST_CXX=g++-15
   # Optional: CUDA_ARCH=120 if building specifically for compute capability 12.0.
   # Without an override the build requires one distinct GPU capability from nvidia-smi.
   JOBS=8 ./tools/dovi_btbn/build.sh "$work" /opt/ffmpeg-gpu-dovi-current
   stage="$work/stage/opt/ffmpeg-gpu-dovi-current"
   ```

   Supply an **empty work directory** and an absolute, stable **intended runtime prefix**.
   `DESTDIR` is the separate stage under `$work/stage`. The host's `/opt`, its default
   `ffmpeg` and the source checkout are not modified. The compiler may contain the
   runtime prefix (for preset lookup); use the same prefix at deployment. `JOBS`
   controls parallelism. `NVCC` overrides discovery; point it at the toolkit executable.
3. Inspect `$work/build/feature-diff.json`. Every `lost` and `missing_required` list
   must be empty. The comparator checks the actual candidate, not merely configure flags.
   For comparison against **your own** previously installed version, run:

   ```bash
   python3 tools/compare-ffmpeg-features.py /absolute/path/to/old/ffmpeg "$stage/bin/ffmpeg"
   "$stage/bin/ffmpeg" -version
   "$stage/bin/ffprobe" -version
   "$stage/bin/ffmpeg-dovi-archive" --help
   ldd "$stage/bin/ffmpeg"
   ```

   A minimal GPU smoke test (no personal media) exercises software H.264 encoding,
   hardware decoding, NVENC AV1 and FFprobe; the expected frame count is 12:

   ```bash
   scratch=$(mktemp -d)
   "$stage/bin/ffmpeg" -nostdin -v error -f lavfi -i testsrc2=s=320x192:r=12:d=1 \
       -c:v libx264 -preset ultrafast "$scratch/h264.mp4"
   "$stage/bin/ffmpeg" -nostdin -v error -hwaccel cuda -hwaccel_output_format cuda \
       -i "$scratch/h264.mp4" -c:v av1_nvenc -preset p1 "$scratch/av1.mp4"
   "$stage/bin/ffprobe" -v error -select_streams v:0 -count_frames \
       -show_entries stream=codec_name,nb_read_frames "$scratch/av1.mp4"
   ```

   For a real acceptance test, supply a copy or read-only path to a supported HEVC
   Profile 8.4 input and a **new** MP4 name in a scratch directory. Run
   `"$stage/bin/ffmpeg-dovi-archive" "$sample" "$scratch/verified.mp4"`; an unsupported
   input must not be published. Use [the preservation contract](gpu-dovi-archive.md)
   for the exact criteria, including timestamps, metadata and other streams.
4. To deploy after approval, copy the **whole** staged prefix to a new versioned
   directory on the target, then atomically switch the stable prefix symlink to that
   release. Point the user-visible FFmpeg, FFprobe and archival commands at its
   `bin/`; the launcher locates its sibling tools. Preserve the previous installation
   and its original symlink targets for rollback. Do not copy the two binaries alone:
   the package also contains `share/ffmpeg` presets and `libexec/ffmpeg-dovi`.
   Never select a smaller FFmpeg silently if this build or the feature gate fails.

## What is locked and why

* [FFmpeg-Builds/BtbN](https://github.com/FFmpeg-Builds/FFmpeg-Builds) publishes
  [the Linux GPL SDK](https://github.com/FFmpeg-Builds/FFmpeg-Builds/blob/master/util/vars.sh).
  Build inputs are taken from the **amd64 manifest**
  `ghcr.io/ffmpeg-builds/ffmpeg-builds/linux64-gpl@sha256:913c8efb36c289e91efd655d21fe510fc654a26b364fcaf98d38a17e9a2be96d`,
  not a moving image tag. The fetcher verifies the raw manifest, sizes and complete
  SHA-256 of each selected archive, then extracts only these paths:

  | SDK member | Compressed bytes | SHA-256 |
  | --- | ---: | --- |
  | `opt/ct-ng`: cross compiler/sysroot | 140884800 | `45a7116848d8febde65e17f06d1778f6da23e859f88d2df9ab593d3b861966bd` |
  | `opt/ffbuild`: headers and static libraries | 151889321 | `0330cd4caca355dfa7cb3ff6a47d63d354fb58f3280a4a127e66f9804a526be1` |
  | `usr/bin/glslc`: SPIR-V compiler | 4198748 | `054dac6f75229e8598d2fb55a3c51d30b1bac78261560c0e12a5af4c3c6dffd9` |

  Only about 283.2 MiB of OCI layers are needed; no image entrypoint is executed.
  Bubblewrap supplies the absolute `/opt/ct-ng` and `/opt/ffbuild` expected by SDK
  pkg-config files *inside* the build namespace. Configuration and compilation then
  run with the network unshared, using the real static SDK instead of host codec packages.
* [FFmpeg nv-codec-headers](https://github.com/FFmpeg/nv-codec-headers/commit/eddcea9e27f6b772057c9b3f87de2cc1737faffc)
  is cloned and checked out at Git commit `eddcea9e27f6b772057c9b3f87de2cc1737faffc`.
  Matching headers take precedence over generic SDK headers. Their presence alone
  does not prove the GPU driver supports an encoder.
* The pinned SDK lacks the old binary's Teletext decoder dependency.
  [Ubuntu's libzvbi 0.2.44 source](https://archive.ubuntu.com/ubuntu/pool/universe/z/zvbi/zvbi_0.2.44.orig.tar.gz)
  (942350 bytes, SHA-256 `bca620ab670328ad732d161e4ce8d9d9fc832533cb7440e98c50e112b805ac5e`;
  [source descriptor](https://archive.ubuntu.com/ubuntu/pool/universe/z/zvbi/zvbi_0.2.44-1ubuntu2.dsc))
  is compiled for the **same sysroot**. The Ubuntu 26.04 development archive's
  already-built static library needs newer glibc symbols than this toolchain targets.
  It cannot safely substitute for that source build.
* [The reference profile](../tools/dovi_btbn/reference-20260824.json) is data, not an
  executable: the 79 explicit feature selections and ten runtime lists captured from
  BtbN FFmpeg `N-126262-g1019f8f036` (2026-08-24), executable SHA-256
  `0b3dc87e331de2e3671fe4801484a907c44a936df4c29baffd212408abc207d5`.
  The old executable is **not needed** to build. NVCC replaces the LLVM CUDA
  compilation path for this custom filter; arch/prefix/tool paths come from build inputs.
  The reference has 230 encoders, 557 decoders, 563 filters, 192 muxers, 373 demuxers,
  10 device names, 54 bitstream filters, 7 HW accelerators, 268 pixel formats and 77
  directional protocol entries. For the tested source all ten sets were preserved;
  this is not a guarantee that every third-party codec behaves bit-for-bit identically.
* Optional for repeat/offline builds: set `DOWNLOAD_CACHE=/path/to/blob-cache`; blob
  files are named by their raw SHA-256. Set `HEADERS_DIR=/path/to/local/nv-codec-headers`
  to use a Git clone containing the pinned commit. Use `OFFLINE=1` with both inputs to
  forbid downloading; missing or corrupt inputs stop the recipe. The default (no
  cache and no pre-existing headers checkout) reads public upstream inputs without
  account credentials. Pins reproduce the dependency/content selection, not host
  tool versions or byte-identical output across every host.
