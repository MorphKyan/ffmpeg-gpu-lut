# CUDA LUT validation

Requires an NVIDIA CUDA device, NVCC, Python 3 and NumPy. Run from the repository
root. All generated media/builds are placed in the ignored `build/` directory.
The test runner raises on any failed CUDA launch, numerical mismatch, corrupted
output guard/pitch padding, metadata mismatch or unexpectedly accepted input.

## Independent kernel reference and regression

```sh
mkdir -p build/p210-validation
# Save the pre-change kernel before applying an update, or select its Git ref:
git show 0ba036a01f:libavfilter/vf_lut3d_fp32_cuda.cu > build/p210-validation/kernel-before.cu
/usr/local/cuda-13.3/bin/nvcc -ccbin g++-15 -arch=sm_120 -O2 \
  tools/tests/gpu_lut_kernel.cu -o build/p210-validation/kernel
/usr/local/cuda-13.3/bin/nvcc -ccbin g++-15 -arch=sm_120 -O2 -DBASELINE \
  "-DLUT_SOURCE=\"$PWD/build/p210-validation/kernel-before.cu\"" \
  tools/tests/gpu_lut_kernel.cu -o build/p210-validation/kernel-before
python3 tools/tests/test_gpu_lut.py \
  --kernel build/p210-validation/kernel \
  --baseline build/p210-validation/kernel-before \
  --output build/p210-validation/kernel-results
```

The independent NumPy float64 reference interpolates the original RGB LUT
vertices, then transforms to YUV. It analytically generates the Lanczos weights.
The production implementation preconverts LUT nodes to FP32 YUV. The allowed
final error is one 10-bit code value; this is a numerical test before encoding.
Coverage includes LUT sizes 2/17/65/129, identity and random extended-range LUT
values, all pixels of 2x2/34x10/66x18 images, alternating P210 chroma rows, random
10-bit values, independent input/output pitches and sentinel padding. P010
limited results must exactly match the saved kernel. Fused and two-kernel
bilinear/original paths must exactly agree.

## FFmpeg integration

Build a separate validation binary using the normal helper, adding:

```sh
# Supply CUDA_HOME/CC/CXX/HEADERS_DIR/DEPS_PREFIX for your environment.
BUILD_DIR="$PWD/build/p210-validation/ffmpeg" \
PREFIX="$PWD/build/p210-validation/install" \
  ./tools/build-gpu-lut.sh \
  --enable-decoder=rawvideo --enable-demuxer=rawvideo \
  --enable-muxer=rawvideo,nut --enable-encoder=rawvideo,wrapped_avframe \
  --enable-filter=hwupload_cuda,hwdownload,format,showinfo
python3 tools/tests/test_gpu_lut.py \
  --ffmpeg build/p210-validation/install/bin/ffmpeg \
  --output build/p210-validation/integration-results
```

Integration covers P010/P210, limited/full input, auto/limited/full output and
all four sampling combinations. Nine input frames are compared against the
reference and repeated with asynchronous depths 1/4/8, including output that
ends after one frame. Output range and left chroma metadata are checked;
non-BT.709 primaries/transfer must be preserved. Missing/wrong matrix, missing
range, wrong chroma location, NV12 and odd width must fail explicitly.
Hardware upload/download is used only by the test to inspect uncompressed
pixels; the production NVDEC/LUT/NVENC path stays on the device. Downloads
synchronize, so separately exercise async pipelines with a hardware-frame null
sink to check lifetime handling without per-frame downloads:

```sh
python3 tools/tests/test_gpu_lut.py \
  --ffmpeg build/p210-validation/install/bin/ffmpeg \
  --lifetime-sample /mnt/e/sample/C0886.MP4 \
  --output build/p210-validation/lifetime-results
```

This mode supplements the known BT.709 matrix and tests all sampling modes,
depths 1/4/8, and early completion at one/nine frames. Input must have an
explicit range and left chroma location. It checks successful completion,
frame counts and bounded queue occupancy; it is not a CUDA sanitizer.

The runner stores a JSON summary under the chosen output directory. For a
real clip, also verify the decoder's hardware frame format in verbose logs,
encode all frames, and probe/decode the output to check its frame count,
bit depth, color metadata and timestamps. A real-clip encode is not evidence
that numerical output is identical to the original CPU workflow.
