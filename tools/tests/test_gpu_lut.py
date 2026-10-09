#!/usr/bin/env python3
"""GPU LUT numerical and FFmpeg integration tests; requires CUDA and NumPy."""
import argparse
import itertools
import json
from pathlib import Path
import re
import subprocess
import numpy as np


def run(cmd, data=None, expect_error=None):
    p = subprocess.run(list(map(str, cmd)), input=data, capture_output=True, timeout=60)
    log = p.stderr.decode(errors='replace')
    if expect_error:
        assert p.returncode and expect_error in log, log
    elif p.returncode:
        raise RuntimeError(f'{cmd}:\n{log}')
    return p.stdout, log


def cubic(t):
    t = np.abs(t)
    return np.where(t < 1, (1.5*t-2.5)*t*t+1,
                    np.where(t < 2, ((-.5*t+2.5)*t-4)*t+2, 0))


def reference(raw, rgb_lut, w, h, is422, infull, outfull, up, down):
    """Float64 reference: RGB vertex interpolation BEFORE output YUV conversion."""
    y = raw[:h].astype(float) / 64
    uv = raw[h:].reshape(-1, w//2, 2).astype(float) / 64 - 512
    yy, xx = np.indices((h, w))
    fx, fy = xx/2, yy.astype(float) if is422 else (yy-.5)/2
    ix, iy = np.floor(fx).astype(int), np.floor(fy).astype(int)
    fx, fy = fx-ix, fy-iy
    reconstructed = np.zeros((h, w, 2))
    for j in ([0] if is422 else range(-1, 3) if up else range(2)):
        for i in (range(-1, 3) if up else range(2)):
            weight = (cubic(i-fx)*cubic(j-fy) if up else
                      (fx if i else 1-fx)*(fy if j else 1-fy))
            reconstructed += weight[..., None] * uv[
                np.clip(iy+j, 0, len(uv)-1), np.clip(ix+i, 0, w//2-1)]
    reconstructed /= 1023 if infull else 896
    y = y/1023 if infull else (y-64)/876
    u, v = reconstructed[..., 0], reconstructed[..., 1]
    rgb = np.stack([y+1.5748*v,
                    y-(.0722*1.8556/.7152)*u-(.2126*1.5748/.7152)*v,
                    y+1.8556*u], axis=-1)
    n = len(rgb_lut)
    coords = np.clip(rgb, 0, 1)*(n-1)
    base = np.minimum(coords.astype(int), n-2)
    frac = coords-base
    order = np.argsort(-frac, axis=-1, kind='stable')
    sorted_frac = np.take_along_axis(frac, order, -1)
    weights = np.stack([1-sorted_frac[..., 0],
                        sorted_frac[..., 0]-sorted_frac[..., 1],
                        sorted_frac[..., 1]-sorted_frac[..., 2],
                        sorted_frac[..., 2]], axis=-1)
    q = base.copy()
    result = weights[..., 0, None]*rgb_lut[q[..., 2], q[..., 1], q[..., 0]]
    for k in range(3):
        q += np.eye(3, dtype=int)[order[..., k]]
        result += weights[..., k+1, None]*rgb_lut[q[..., 2], q[..., 1], q[..., 0]]
    luma = result @ np.array([.2126, .7152, .0722])
    chroma = np.stack([(result[..., 2]-luma)/1.8556,
                       (result[..., 0]-luma)/1.5748], axis=-1)
    reduced = np.zeros((h//2, w//2, 2))
    cy, cx = np.indices((h//2, w//2))
    if down:
        dx, dy = np.arange(-3, 4), np.arange(-3, 5)
        wx = np.sinc(dx/2)*np.sinc(dx/4); wx /= wx.sum()
        wy = np.sinc((dy-.5)/2)*np.sinc((dy-.5)/4); wy /= wy.sum()
    else:
        dx, dy, wx, wy = [-1, 0, 1], [0, 1], [.25, .5, .25], [.5, .5]
    for j, b in zip(dy, wy):
        for i, a in zip(dx, wx):
            reduced += a*b*chroma[np.clip(2*cy+j, 0, h-1),
                                  np.clip(2*cx+i, 0, w-1)]
    quant = lambda v: np.rint(np.clip(v, 0, 1023)).astype(np.uint16) << 6
    return np.concatenate([quant(luma*1023 if outfull else 64+876*luma),
                           quant(512+(1023 if outfull else 896)*reduced).reshape(h//2, w)])


def pattern(w, h, is422, seed=1):
    rng = np.random.default_rng(seed)
    raw = rng.integers(0, 1024, (h+(h if is422 else h//2), w), dtype=np.uint16)
    # Alternating rows expose an accidental 4:2:0 interpretation of P210.
    raw[h::2, 0::2] = 128; raw[h+1::2, 0::2] = 896
    raw[h::2, 1::2] = 800; raw[h+1::2, 1::2] = 224
    raw[0, 0] = 0; raw[-1, -1] = 1023
    return raw << 6


def lut_data(n):
    if n == 2:
        b, g, r = np.indices((n, n, n))
        return np.stack([r, g, b], axis=-1).astype(np.float32)
    return np.random.default_rng(n).uniform(-.25, 1.25, (n, n, n, 3)).astype(np.float32)


def write_cube(path, lut):
    with path.open('w') as f:
        f.write(f'LUT_3D_SIZE {len(lut)}\n')
        np.savetxt(f, lut.reshape(-1, 3), fmt='%.9g')


def kernel_tests(args, root):
    count = regressions = fused_checks = max_error = 0
    for n, (w, h) in itertools.product([2, 17, 65, 129], [(2, 2), (34, 10), (66, 18)]):
        if n > 17 and w != 34:
            continue
        lut = lut_data(n); lut.tofile(root/'lut.bin')
        for is422, infull, outfull, up, down in itertools.product(range(2), repeat=5):
            raw = pattern(w, h, is422); raw.tofile(root/'input.bin')
            expected = reference(raw, lut.astype(float), w, h, is422, infull, outfull, up, down)
            for pad in [0, 11]:
                cmd = [args.kernel, root/'input.bin', root/'lut.bin', root/'out.bin',
                       w, h, n, is422, infull, outfull, up, down, pad, 0]
                run(cmd)
                actual = np.fromfile(root/'out.bin', dtype='<u2').reshape(expected.shape)
                error = np.abs((actual >> 6).astype(int)-(expected >> 6).astype(int))
                maximum = int(error.max()); max_error = max(max_error, maximum)
                assert maximum <= 1, (n, w, h, is422, infull, outfull, up, down, pad, maximum)
                count += 1
                if args.baseline and not (is422 or infull or outfull):
                    run([args.baseline, *cmd[1:3], root/'old.bin', *cmd[4:]])
                    old = np.fromfile(root/'old.bin', dtype='<u2').reshape(actual.shape)
                    assert np.array_equal(old, actual), 'P010 limited regression'
                    regressions += 1
                if not up and not down:
                    run([*cmd[:-1], 1])
                    two = np.fromfile(root/'out.bin', dtype='<u2').reshape(actual.shape)
                    assert np.array_equal(two, actual), 'fused/two-kernel mismatch'
                    fused_checks += 1
    return dict(kernel_cases=count, max_code_error=max_error,
                exact_baseline_cases=regressions, exact_fused_cases=fused_checks,
                output_canaries='passed')


def ffmpeg_command(args, w, h, pix, rang, graph, extra=()):
    return [args.ffmpeg, '-hide_banner', '-loglevel', 'info', '-init_hw_device', 'cuda=gpu',
            '-filter_hw_device', 'gpu', '-f', 'rawvideo', '-pixel_format', pix,
            '-video_size', f'{w}x{h}', '-framerate', '30', '-color_range', rang,
            '-colorspace', 'bt709', '-chroma_sample_location', 'left',
            '-color_primaries', 'bt2020', '-color_trc', 'smpte2084', '-i', 'pipe:0',
            '-an', '-vf', graph, *extra, '-c:v', 'rawvideo', '-threads:v', '1',
            '-f', 'rawvideo', 'pipe:1']


def integration_tests(args, root):
    w, h, n = 66, 18, 17
    lut = lut_data(n); cube = root/'test.cube'; write_cube(cube, lut)
    # Actual kernel parses decimal cube values as FP32.
    lut = np.loadtxt(cube, skiprows=1, dtype=np.float32).reshape(n, n, n, 3)
    count = async_checks = metadata_checks = 0
    for is422, infull, outmode, up, down in itertools.product(
            range(2), range(2), ['auto', 'limited', 'full'], range(2), range(2)):
        pix, rang = ('p210le' if is422 else 'p010le'), ('pc' if infull else 'tv')
        raw = pattern(w, h, is422); outfull = infull if outmode == 'auto' else outmode == 'full'
        expected = reference(raw, lut.astype(float), w, h, is422, infull, outfull, up, down)
        filters = f"hwupload_cuda,lut3d_fp32_cuda=file='{cube}':out_range={outmode}:chroma_up={up}:chroma_down={down}"
        cmd = ffmpeg_command(args, w, h, pix, rang, filters+',hwdownload,format=p010le,showinfo')
        actual, log = run(cmd, raw.tobytes()*9)
        values = np.frombuffer(actual, dtype='<u2').reshape(9, h*3//2, w)
        error = np.abs((values >> 6).astype(int)-(expected >> 6).astype(int))
        assert error.max() <= 1, (is422, infull, outmode, up, down, error.max())
        wanted = 'pc' if outfull else 'tv'
        assert f'color_range:{wanted}' in log and 'color_primaries:bt2020 color_trc:smpte2084' in log, log
        metadata_checks += 1
        assert f'fmt:p010le cl:left' in log, log
        for depth in [1, 4, 8]:
            async_graph = filters+f':async=1:depth={depth}'+',hwdownload,format=p010le'
            async_cmd = ffmpeg_command(args, w, h, pix, rang, async_graph)
            other, _ = run(async_cmd, raw.tobytes()*9)
            assert other == actual, (is422, infull, outmode, up, down, depth)
            # Closing a short output while more input surfaces are pending.
            early, _ = run(ffmpeg_command(args, w, h, pix, rang, async_graph, ['-frames:v', '1']), raw.tobytes()*9)
            assert early == actual[:expected.nbytes], 'early completion mismatch'
            async_checks += 2
        count += 1
    raw = pattern(w, h, 1).tobytes()
    base = f"hwupload_cuda,lut3d_fp32_cuda=file='{cube}',hwdownload,format=p010le"
    bad = ffmpeg_command(args, w, h, 'p210le', 'pc', base)
    for option, value in [('-colorspace', 'unknown'), ('-colorspace', 'bt2020nc'),
                          ('-color_range', 'unknown'), ('-chroma_sample_location', 'center')]:
        cmd = bad.copy(); cmd[cmd.index(option)+1] = value
        run(cmd, raw, 'Require explicit BT709 matrix')
    # Reject unsupported NV12 and odd dimensions at graph configuration.
    run(ffmpeg_command(args, w, h, 'nv12', 'tv', base), bytes(w*h*3//2),
        'Require CUDA P010/P210 input')
    run(ffmpeg_command(args, 65, h, 'p210le', 'pc', base), bytes(66*h*4),
        'Require CUDA P010/P210 input')
    return dict(integration_cases=count, async_and_early_checks=async_checks,
                metadata_cases=metadata_checks, rejected_inputs=6)


def lifetime_tests(args, root):
    """Drop GPU outputs directly, without hwdownload's implicit synchronization."""
    cube = root/'test.cube'; write_cube(cube, lut_data(17))
    observations = []
    for up, down, depth, frames in itertools.product(range(2), range(2), [1, 4, 8], [1, 9]):
        graph = (f"setparams=colorspace=bt709,lut3d_fp32_cuda=file='{cube}'"
                 f':chroma_up={up}:chroma_down={down}:async=1:depth={depth}')
        cmd = [args.ffmpeg, '-hide_banner', '-loglevel', 'verbose',
               '-hwaccel', 'cuda', '-hwaccel_output_format', 'cuda',
               '-i', args.lifetime_sample, '-map', '0:v:0', '-an', '-vf', graph,
               '-frames:v', frames, '-c:v', 'wrapped_avframe', '-f', 'null', '-']
        _, log = run(cmd)
        match = re.search(r'async_queue high_water=(\d+) capacity=(\d+) waits=(\d+)', log)
        assert match and 1 <= int(match[1]) <= depth and int(match[2]) == depth, log
        assert f'frame={frames:5d}' in log, log
        observations.append(dict(up=up, down=down, depth=depth, frames=frames,
                                 high_water=int(match[1]), waits=int(match[3])))
    return dict(hardware_sink_cases=len(observations), queues=observations)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--kernel', type=Path)
    p.add_argument('--baseline', type=Path)
    p.add_argument('--ffmpeg', type=Path)
    p.add_argument('--lifetime-sample', type=Path,
                   help='Run hardware-sink lifetime tests on a BT.709-matrix, left-chroma NVDEC clip')
    p.add_argument('--output', type=Path, required=True)
    args = p.parse_args(); args.output.mkdir(parents=True, exist_ok=True)
    args.output = args.output.resolve()
    for name in ['kernel', 'baseline', 'ffmpeg']:
        if getattr(args, name): setattr(args, name, getattr(args, name).resolve())
    result = {}
    if args.kernel:
        result.update(kernel_tests(args, args.output))
        print(json.dumps(result), flush=True)
    if args.ffmpeg:
        result.update(lifetime_tests(args, args.output) if args.lifetime_sample else
                      integration_tests(args, args.output))
    (args.output/'results.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    main()
