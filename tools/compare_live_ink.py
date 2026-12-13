"""Compare premultiplied CPU line_only RGBA and Live Viewer compareInk output."""
from pathlib import Path
import argparse
import numpy as np


def compare(cpu, gpu):
    a, b = [x[..., 3].astype(np.float32)/255 for x in (cpu, gpu)]
    area = max(float(a.sum()+b.sum()), 1e-9)

    def expand(x):
        padded = np.pad(x, 1)
        return np.maximum.reduce([padded[i:i+x.shape[0], j:j+x.shape[1]]
                                  for i in range(3) for j in range(3)])

    def excess(x, y):
        return float(np.maximum(x-y, 0).sum())

    missing = excess(a, b)
    added = excess(b, a)
    return dict(cpu_px=round(float(a.sum())), gpu_px=round(float(b.sum())),
                missing_pct=round(100*missing/area, 3),
                added_pct=round(100*added/area, 3),
                error_pct=round(100*(missing+added)/area, 3),
                within_1px_error_pct=round(100*(excess(a, expand(b))+excess(b, expand(a)))/area, 3))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('variant')
    parser.add_argument('--width', type=int, default=903)
    parser.add_argument('--height', type=int, default=640)
    args = parser.parse_args()
    for path in sorted((args.folder/args.variant).glob('lines_*.ink')):
        frame = path.stem.split('_')[-1]
        reference = args.folder/f'cpu{frame}.rgba'
        if not reference.exists():
            continue
        cpu, gpu = [np.fromfile(p, np.uint8).reshape(args.height, args.width, 4)
                    for p in (reference, path)]
        print(frame, compare(cpu, gpu))

