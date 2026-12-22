#!/usr/bin/env bash
# SPDX-License-Identifier: LGPL-2.1-or-later
# Full x86-64 BtbN-compatible build, isolated from host system development packages.
set -euo pipefail
[[ $# == 2 ]] || { echo "Usage: $0 EMPTY_WORK_DIRECTORY FINAL_ABSOLUTE_PREFIX" >&2; exit 2; }
src=$(cd -- "$(dirname -- "$0")/../.." && pwd -P)
mkdir -p -- "$1"; w=$(cd -- "$1" && pwd -P)
[[ $w != / && -z $(find "$w" -mindepth 1 -maxdepth 1 -print -quit) ]] ||
    { echo "Use an empty, dedicated work directory." >&2; exit 2; }
[[ $2 = /* && $(realpath -ms -- "$2") != / ]] ||
    { echo "Final prefix must be an absolute, non-root path." >&2; exit 2; }
prefix=$(realpath -ms -- "$2")
for tool in python3 tar bwrap git make pkg-config autoreconf autopoint libtoolize nasm; do
    command -v -- "$tool" >/dev/null || { echo "Required build tool is missing: $tool" >&2; exit 2; }
done
: "${NVCC:=${CUDA_HOME:+$CUDA_HOME/bin/}nvcc}"
nvcc=$(realpath -e -- "$(command -v -- "$NVCC")")
cuda=$(cd -- "$(dirname -- "$nvcc")/.." && pwd -P)
: "${NVCC_HOST_CXX:=g++}"
command -v -- "$NVCC_HOST_CXX" >/dev/null || { echo 'Select an NVCC-compatible host C++ compiler.' >&2; exit 2; }
if [[ -z ${CUDA_ARCH:-} ]]; then
    smi=$(command -v nvidia-smi || true)
    [[ -n $smi || ! -x /usr/lib/wsl/lib/nvidia-smi ]] || smi=/usr/lib/wsl/lib/nvidia-smi
    [[ -n $smi ]] || { echo 'Set CUDA_ARCH when building without an available GPU.' >&2; exit 2; }
    CUDA_ARCH=$("$smi" --query-gpu=compute_cap --format=csv,noheader | tr -d '.\r ' | sort -u)
fi
JOBS=${JOBS:-$(getconf _NPROCESSORS_ONLN)}
[[ $CUDA_ARCH =~ ^[0-9]+$ && $JOBS =~ ^[1-9][0-9]*$ ]] ||
    { echo 'Specify one CUDA architecture (e.g. 120) and a positive job count.' >&2; exit 2; }
offline=()
if [[ ${OFFLINE:-0} == 1 ]]; then
    offline=(--offline)
    [[ -n ${HEADERS_DIR:-} && -d $HEADERS_DIR ]] ||
        { echo 'OFFLINE=1 requires a local nv-codec-headers Git checkout.' >&2; exit 2; }
fi
python3 "$src/tools/dovi_btbn/fetch-inputs.py" "${DOWNLOAD_CACHE:-$w/downloads}" "$w/sdk" "${offline[@]}"
headers=eddcea9e27f6b772057c9b3f87de2cc1737faffc
git clone -q --no-checkout --no-hardlinks -- "${HEADERS_DIR:-https://github.com/FFmpeg/nv-codec-headers.git}" "$w/headers"
git -C "$w/headers" -c advice.detachedHead=false checkout -q --detach "$headers"

# The SDK's .pc files use /opt/ffbuild. The private mount namespace supplies that name,
# without modifying /opt on the host. No GPU access/network is needed during compilation.
mkdir -p "$w"/{home,build,zvbi-build}
bwrap --ro-bind / / --tmpfs /opt --tmpfs /tmp --dev /dev --proc /proc \
    --ro-bind "$w/sdk/opt/ct-ng" /opt/ct-ng --ro-bind "$w/sdk/opt/ffbuild" /opt/ffbuild \
    --ro-bind "$src" /opt/dovi-source --ro-bind "$cuda" /opt/dovi-cuda --bind "$w" /opt/dovi-work \
    --unshare-net --unshare-pid --die-with-parent --chdir /opt/dovi-work \
    --setenv HOME /opt/dovi-work/home --setenv CUDA_ARCH "$CUDA_ARCH" --setenv JOBS "$JOBS" \
    --setenv PREFIX "$prefix" --setenv NVCC_HOST_CXX "$NVCC_HOST_CXX" \
    --setenv PATH "/opt/dovi-work/sdk/usr/bin:/opt/ct-ng/bin:/opt/dovi-cuda/bin:$PATH" \
    -- bash -se <<'BUILD'
set -euo pipefail
w=/opt/dovi-work; src=/opt/dovi-source; triple=x86_64-ffbuild-linux-gnu
export PKG_CONFIG_LIBDIR=/opt/ffbuild/lib/pkgconfig:/opt/ffbuild/share/pkgconfig
export PKG_CONFIG_PATH="$w/zvbi/lib/pkgconfig:/opt/ffbuild/lib/pkgconfig"
export CC=$triple-gcc CXX=$triple-g++ AR=$triple-gcc-ar RANLIB=$triple-gcc-ranlib
(cd "$w/sdk/zvbi-0.2.44"; autoreconf -fiv)
(cd "$w/zvbi-build"
 CPPFLAGS=-I/opt/ffbuild/include CFLAGS='-O2 -fPIC' LDFLAGS=-L/opt/ffbuild/lib \
     "$w/sdk/zvbi-0.2.44/configure" --host="$triple" --prefix="$w/zvbi" --disable-shared \
     --enable-static --disable-nls --disable-tests --disable-examples --without-x --without-doxygen
 make -j"$JOBS" -C src; make -C src install; make install-pkgconfigDATA)
export BUILD_DIR="$w/build" DESTDIR="$w/stage" HEADERS_DIR="$w/headers" NVCC=/opt/dovi-cuda/bin/nvcc
export BASELINE_PROFILE="$src/tools/dovi_btbn/reference-20260824.json"
export CFLAGS="-I$BUILD_DIR/nvheaders/include -I/opt/ffbuild/include -static-libgcc -static-libstdc++ -O2 -pipe -fPIC -DPIC -D_FORTIFY_SOURCE=2 -fstack-protector-strong -fstack-clash-protection -pthread"
export CXXFLAGS="$CFLAGS"
export LDFLAGS="-L/opt/ffbuild/lib -static-libgcc -static-libstdc++ -O2 -pipe -fstack-protector-strong -fstack-clash-protection -Wl,-z,relro,-z,now -pthread -lm"
"$src/tools/build-dovi-production.sh" --arch=x86_64 --target-os=linux --cross-prefix="$triple-" \
    --pkg-config=pkg-config --pkg-config-flags=--static --disable-doc --ar="$AR" --ranlib="$RANLIB" \
    --nm="$triple-gcc-nm" --extra-cflags=-DLIBTWOLAME_STATIC '--extra-libs=-lgomp -ldl' \
    --extra-ldflags=-pthread --extra-ldexeflags=-pie --extra-version=custom-gpu-dovi
BUILD
printf 'Verified feature report: %s/build/feature-diff.json\nStaged (not deployed): %s/stage%s\n' "$w" "$w" "$prefix"
