#!/usr/bin/env bash
# Reproduce an installed FFmpeg's feature profile without installing systemwide.
# External codec development libraries and the CUDA toolkit must already exist.
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
: "${PREFIX:?Choose the intended absolute installation prefix}"
[[ $PREFIX = /* && $PREFIX != / ]] || { echo 'PREFIX must be absolute and not /.' >&2; exit 1; }
prefix=$(realpath -ms -- "$PREFIX")
: "${HEADERS_DIR:?Set HEADERS_DIR to the locked nv-codec-headers Git checkout}"
BASELINE_FFMPEG=${BASELINE_FFMPEG:-ffmpeg}
pin=eddcea9e27f6b772057c9b3f87de2cc1737faffc
pkg_config=${PKG_CONFIG:-pkg-config}
for arg in "$@"; do
    case $arg in --pkg-config=*) pkg_config=${arg#*=} ;; esac
done
for tool in git make "$pkg_config" python3; do command -v -- "$tool" >/dev/null; done
if [[ -n ${BASELINE_PROFILE:-} ]]; then
    profile=$(realpath -e -- "$BASELINE_PROFILE")
    ref=(--reference-profile "$profile")
else
    baseline=$(command -v -- "$BASELINE_FFMPEG"); baseline=$(realpath -- "$baseline")
    ref=("$baseline")
fi
headers=$(cd -- "$HEADERS_DIR" && pwd -P)
[[ $(git -C "$headers" rev-parse HEAD) == "$pin" && -z $(git -C "$headers" status --porcelain --untracked-files=all) ]] || {
    echo "Use a clean nv-codec-headers checkout at $pin" >&2; exit 1; }
: "${NVCC:=${CUDA_HOME:+$CUDA_HOME/bin/}nvcc}"
NVCC=$(command -v -- "$NVCC")
CC=${CC:-gcc}; CXX=${CXX:-g++}; NVCC_HOST_CXX=${NVCC_HOST_CXX:-$CXX}
for tool in "$CC" "$CXX" "$NVCC_HOST_CXX"; do command -v -- "$tool" >/dev/null; done
if [[ -z ${CUDA_ARCH:-} ]]; then
    command -v nvidia-smi >/dev/null || { echo 'Specify CUDA_ARCH for a build host without a GPU.' >&2; exit 1; }
    CUDA_ARCH=$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader | sed -e 's/[.\r ]//g' | sort -u)
fi
JOBS=${JOBS:-$(getconf _NPROCESSORS_ONLN)}
[[ $CUDA_ARCH =~ ^[0-9]+$ && $JOBS =~ ^[1-9][0-9]*$ ]] || {
    echo 'Specify one numeric CUDA_ARCH and a positive integer JOBS.' >&2; exit 1; }
destdir=
if [[ -n ${DESTDIR:-} ]]; then
    mkdir -p -- "$DESTDIR"
    destdir=$(cd -- "$DESTDIR" && pwd -P)
    [[ $destdir != / ]] || { echo 'Use an isolated DESTDIR.' >&2; exit 1; }
fi
staged="$destdir$prefix"
mkdir -p -- "$staged"
[[ -z $(find "$staged" -mindepth 1 -maxdepth 1 -print -quit) ]] || {
    echo 'DESTDIR+PREFIX must be an empty staged installation.' >&2; exit 1; }
build=${BUILD_DIR:-$root/build/dovi-production}
mkdir -p -- "$build"
build=$(cd -- "$build" && pwd -P)
[[ $build != "$root" && $build != "$staged" ]] || { echo 'Use a separate build directory.' >&2; exit 1; }
deps=$build/nvheaders
# These headers are a build input, not part of the staged FFmpeg package.
# A package-level DESTDIR must never relocate them or expose a fallback SDK.
make -C "$headers" install DESTDIR= PREFIX="$deps" LIBDIR=lib
pcdir=$deps/lib/pkgconfig
export PKG_CONFIG_PATH="$pcdir${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
expected_version=$(sed -n 's/^Version: *//p' "$headers/ffnvcodec.pc.in")
if [[ -z $expected_version || ! -s $pcdir/ffnvcodec.pc ]] ||
   ! cmp -s -- "$headers/include/ffnvcodec/nvEncodeAPI.h" "$deps/include/ffnvcodec/nvEncodeAPI.h" ||
   [[ $("$pkg_config" --variable=pcfiledir ffnvcodec) != "$pcdir" ||
      $("$pkg_config" --variable=prefix ffnvcodec) != "$deps" ||
      $("$pkg_config" --modversion ffnvcodec) != "$expected_version" ]]; then
    echo "Pinned ffnvcodec headers/pkg-config identity mismatch; refusing a fallback SDK." >&2
    exit 1
fi
printf 'Using ffnvcodec %s from %s (source %s)\n' "$expected_version" "$pcdir" "$pin"
if [[ -n ${profile:-} ]]; then
    python3 -I "$root/tools/compare-ffmpeg-features.py" --print-configure-flags "$profile" > "$build/reference-flags.txt"
else
    "$baseline" -hide_banner -buildconf > "$build/reference-buildconf.txt"
    sed -nE 's/^[[:space:]]+(--(enable|disable)-[^[:space:]]+)$/\1/p' "$build/reference-buildconf.txt" > "$build/reference-flags.txt"
fi
mapfile -t flags < "$build/reference-flags.txt"
(( ${#flags[@]} > 0 )) || { echo 'Could not read reference configure flags.' >&2; exit 1; }
cd -- "$build"
# Caller can supply an external cross prefix, extra linker flags, paths, etc.
# Put the archival requirements last so optional flags cannot disable them.
"$root/configure" "${flags[@]}" "$@" --prefix="$prefix" --pkg-config="$pkg_config" --cc="$CC" --cxx="$CXX" --nvcc="$NVCC" \
    --nvccflags="-ccbin $NVCC_HOST_CXX -gencode arch=compute_$CUDA_ARCH,code=sm_$CUDA_ARCH -O2" \
    --disable-cuda-llvm --enable-nonfree --enable-static --enable-cuda-nvcc --enable-ffnvcodec \
    --enable-nvdec --enable-nvenc --enable-decoder=hevc,libdav1d --enable-libdav1d \
    --enable-encoder=av1_nvenc --enable-ffmpeg --enable-ffprobe --enable-filter=lut3d_fp32_cuda
make -j"$JOBS" ffmpeg ffprobe
make DESTDIR="$destdir" install-progs install-data
"$root/tools/install-dovi-archive.sh" "$build" "$staged"
python3 -I "$root/tools/compare-ffmpeg-features.py" "${ref[@]}" "$staged/bin/ffmpeg" > "$build/feature-diff.json"
printf 'Staged %s; feature differences: %s/feature-diff.json\n' "$staged" "$build"
