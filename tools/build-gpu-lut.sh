#!/usr/bin/env bash
# Build this FFmpeg checkout. Dependency versions are selected by the caller.
set -euo pipefail

ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
CUDA_HOME=${CUDA_HOME:-/usr/local/cuda}
NVCC=${NVCC:-$CUDA_HOME/bin/nvcc}
CC=${CC:-gcc}
CXX=${CXX:-g++}
CUDA_ARCH=${CUDA_ARCH:-120}
JOBS=${JOBS:-$(getconf _NPROCESSORS_ONLN)}
BUILD_DIR=${BUILD_DIR:-$ROOT/build/gpu-lut}
PREFIX=${PREFIX:-$ROOT/install}
HEADERS_DIR=${HEADERS_DIR:-$ROOT/.local/nv-codec-headers}
DEPS_PREFIX=${DEPS_PREFIX:-$ROOT/.local/prefix}

if [[ ! $CUDA_ARCH =~ ^[0-9]+$ || ! $JOBS =~ ^[1-9][0-9]*$ ]]; then
    echo 'CUDA_ARCH must be numeric (e.g. 120); JOBS must be a positive integer.' >&2
    exit 1
fi
for executable in "$CC" "$CXX" "$NVCC" make pkg-config; do
    command -v "$executable" >/dev/null || { echo "Missing tool: $executable" >&2; exit 1; }
done

# Resolve paths before entering the build directory.
mkdir -p "$BUILD_DIR" "$PREFIX" "$DEPS_PREFIX"
BUILD_DIR=$(cd -- "$BUILD_DIR" && pwd)
PREFIX=$(cd -- "$PREFIX" && pwd)
DEPS_PREFIX=$(cd -- "$DEPS_PREFIX" && pwd)
if [[ $BUILD_DIR == "$ROOT" ]]; then
    echo 'Use a separate build directory.' >&2
    exit 1
fi
export PATH="$CUDA_HOME/bin:$PATH"
export PKG_CONFIG_PATH="$DEPS_PREFIX/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
if [[ -f $HEADERS_DIR/Makefile ]]; then
    make -C "$HEADERS_DIR" install PREFIX="$DEPS_PREFIX" LIBDIR=lib
elif ! pkg-config --exists ffnvcodec; then
    echo "Install nv-codec-headers or set HEADERS_DIR to its checkout." >&2
    exit 1
fi

cd -- "$BUILD_DIR"
"$ROOT/configure" \
    --prefix="$PREFIX" \
    --disable-autodetect --disable-everything --disable-doc --enable-nonfree \
    --disable-vulkan --disable-libplacebo \
    --enable-ffmpeg --enable-ffprobe --enable-cuda-nvcc --enable-ffnvcodec \
    --enable-nvdec --enable-nvenc \
    --enable-decoder=h264,hevc,av1 --enable-encoder=av1_nvenc,hevc_nvenc \
    --enable-hwaccel=h264_nvdec,hevc_nvdec \
    --enable-demuxer=mov --enable-muxer=mp4,null \
    --enable-parser=h264,hevc,av1 --enable-protocol=file,pipe \
    --enable-filter=lut3d_fp32_cuda,scale_cuda,setparams,null \
    --cc="$CC" --cxx="$CXX" --nvcc="$NVCC" \
    --nvccflags="-ccbin $CXX -gencode arch=compute_$CUDA_ARCH,code=sm_$CUDA_ARCH -O2" \
    "$@"
make -j"$JOBS"
make install
"$PREFIX/bin/ffmpeg" -hide_banner -h filter=lut3d_fp32_cuda
printf '\nInstalled FFmpeg: %s/bin/ffmpeg\n' "$PREFIX"
