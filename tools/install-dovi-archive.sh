#!/usr/bin/env bash
# Install the archival tools alongside a, possibly staged, FFmpeg build.
# The target prefix is explicit. No system symlink or active installation is changed.
set -euo pipefail
if [[ $# != 2 ]]; then echo "Usage: $0 BUILD_DIRECTORY DESTINATION_PREFIX" >&2; exit 2; fi
root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
build=$(cd -- "$1" && pwd -P)
mkdir -p -- "$2"
prefix=$(cd -- "$2" && pwd -P)
if [[ ! -f $build/ffbuild/config.mak || ! -x $prefix/bin/ffmpeg || ! -x $prefix/bin/ffprobe ]]; then
    echo 'Need an existing build directory and a staged pair of FFmpeg/FFprobe binaries.' >&2; exit 1
fi
# Refuse accidentally linking private symbols from another checkout.
recorded=$(sed -n 's/^SRC_PATH=//p' "$build/ffbuild/config.mak")
[[ -n $recorded ]] && [[ $recorded = /* ]] || recorded="$build/$recorded"
[[ $(realpath -e -- "$recorded") == "$root" ]] || {
    echo 'Build directory does not belong to this source checkout.' >&2; exit 1; }
make -C "$build" tools/dovi_validation/compare
dest=$prefix/libexec/ffmpeg-dovi
install -d -- "$dest/dovi_validation"
install -m 755 -- "$root/tools/dovi-archive.py" "$dest/ffmpeg-dovi-archive"
for file in verify.py probe_stream.py dovi_packets.py side_data.py; do
    install -m 644 -- "$root/tools/dovi_validation/$file" "$dest/dovi_validation/$file"
done
install -m 755 -- "$build/tools/dovi_validation/compare" "$dest/dovi_validation/compare"
ln -sfn -- ../libexec/ffmpeg-dovi/ffmpeg-dovi-archive "$prefix/bin/ffmpeg-dovi-archive"
