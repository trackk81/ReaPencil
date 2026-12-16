"""Replay outputs of maya_line_parity.py through the Windows Live DX12 viewer.

Run python tests/native_live_line_parity.py MATRIX_DIR --cache LIVE_CACHE.
Supply a local Live scene cache with a valid frame1 and look0. Its private
copy supplies GPU geometry only. All ink packets and CPU reference PNGs
come from MATRIX_DIR. No cache or user settings are changed.
"""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.compare_live_ink import line_scores, on_white


def stage(folder, source, cache, width, height, frames):
    # Never copy stale captures, settings or stop markers. "still" would
    # force pause on the first frame instead of exercising actual playback.
    for name in ('base', 'cameraIds', 'cameras', 'hardStatic', 'lineLayout', 'look0',
                 'motionKinds', 'motionLayout', 'objects', 'styles1', 'viewLut'):
        if (cache/name).is_file():
            shutil.copyfile(cache/name, folder/name)
    for path in cache.glob('tex0_*'):
        shutil.copyfile(path, folder/path.name)
    for name in ('base', 'look0', 'styles1'):
        if not (folder/name).is_file():
            raise ValueError(f'Missing {cache/name}')
    (folder/'ink1').mkdir()
    for frame in frames:
        packet = source/'ink1'/str(frame)
        if packet.stat().st_size != width*height*4:
            raise ValueError(f'Wrong packet size for {packet}')
        shutil.copyfile(packet, folder/'ink1'/str(frame))
        shutil.copyfile(cache/'frame1', folder/f'frame{frame}')
    fx = (cache/'fx1').read_bytes()[:46*4]
    if len(fx) != 46*4:
        raise ValueError('Expected one Live FX row')
    (folder/'fx1').write_bytes(fx*len(frames))
    (folder/'aspect').write_text(str(width/height))
    (folder/'fxVersion').write_text('1 1 1')
    (folder/'styleVersion').write_text('1')
    (folder/'lineMode').write_text('2')
    (folder/'inkState').write_text(f'1 0 {len(frames)} 0 0 0')


def replay(viewer, folder, width, height, frames, timeout):
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    args = [str(viewer), str(folder), str(frames[0]), str(frames[-1]),
            str(width), str(height), '24', 'compareExact']
    log = folder/'viewer.log'
    start = time.monotonic()
    # Launch from the same directory as Session.start. A driver helper can
    # otherwise keep the temporary working directory open after viewer exit.
    proc = subprocess.Popen(args, cwd=viewer.parent, startupinfo=startup,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        last = folder/f'lines_0_fx1_{frames[-1]}.ink'
        while proc.poll() is None and time.monotonic()-start < timeout:
            try:
                if last.exists() and last.stat().st_size == width*height*4:
                    break
            except PermissionError:
                pass  # D3D readback not closed yet.
            time.sleep(.05)
    finally:
        (folder/'stop').touch()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)
    events = log.read_text(errors='replace') if log.exists() else ''
    if proc.returncode or not last.is_file():
        raise RuntimeError(f'Live replay failed (exit {proc.returncode}, {time.monotonic()-start:.1f}s)\n'
                           + events[-1800:])
    return time.monotonic()-start


def measure(source, folder, case, width, height, captures):
    frame = case['frame']
    stem = folder/f'lines_0_fx1_{frame}'
    ink_file, rgba_file = stem.with_suffix('.ink'), stem.with_suffix('.rgba')
    shape = height, width, 4
    ink = np.fromfile(ink_file, np.uint8).reshape(shape)
    screen = np.fromfile(rgba_file, np.uint8).reshape(shape)
    packet = np.fromfile(source/'ink1'/str(frame), np.uint8).reshape(shape)
    if captures:
        for path in (ink_file, rgba_file):
            shutil.copyfile(path, captures/path.name)
    with Image.open(source/f'ref{frame:03d}_beauty.png') as image:
        cpu = np.asarray(image.convert('RGBA'))
    # DXGI swap-chain alpha is opaque. Verify it and use the independently
    # captured bound SRV for coverage when scoring the actual displayed RGB.
    if not (screen[..., 3] == 255).all():
        raise AssertionError(f'Non-opaque viewer output at frame {frame}')
    screen[..., 3] = ink[..., 3]
    background = (cpu[..., 3] == 0) & (ink[..., 3] == 0)
    return dict(frame=frame, name=case['name'],
                changed_packet_bytes=int(np.count_nonzero(ink != packet)),
                background_errors=int(np.count_nonzero(np.any(screen[background, :3] != 255, axis=1))),
                ink=line_scores(cpu, on_white(ink)), display=line_scores(cpu, screen))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, help='Matrix folder produced by maya_line_parity.py')
    parser.add_argument('--cache', required=True, type=Path)
    parser.add_argument('--viewer', type=Path, default=ROOT/'plug-ins/2025/ReaPencilViewer.exe')
    parser.add_argument('--timeout', type=float, default=180)
    parser.add_argument('--captures', type=Path, help='Keep raw .ink and .rgba readback files here')
    args = parser.parse_args()
    source = args.source.resolve()
    matrix = json.loads((source/'matrix.json').read_text())
    width, height, cases = matrix['width'], matrix['height'], matrix['cases']
    frames = [case['frame'] for case in cases]
    if not frames or frames != list(range(1, len(cases)+1)):
        raise ValueError('Expected consecutive case numbers from 1')
    if args.captures:
        args.captures.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='ReaLiveParity_') as temp:
        folder = Path(temp)
        stage(folder, source, args.cache, width, height, frames)
        elapsed = replay(args.viewer.resolve(), folder, width, height, frames, args.timeout)
        rows = [measure(source, folder, c, width, height, args.captures) for c in cases]
    minimum = min(row[layer]['score'] for row in rows for layer in ('ink', 'display'))
    failures = [row['name'] for row in rows if row['changed_packet_bytes'] or row['background_errors']
                or min(row['ink']['score'], row['display']['score']) < 99.]
    report = dict(width=width, height=height, frames=len(frames), seconds=elapsed, minimum=minimum,
                  failures=failures, cases=rows)
    path = source/'live_gpu.json'
    path.write_text(json.dumps(report, indent=2))
    print(f'Live DX12 {len(frames)} frames, {elapsed:.2f}s, minimum {minimum:.6f}%, '
          f'{len(failures)} failed. {path}')
    if failures:
        raise SystemExit(f'Failed cases: {failures[:10]}')


if __name__ == '__main__':
    main()
