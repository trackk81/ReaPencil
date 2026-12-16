"""Compare premultiplied CPU line_only RGBA and Live Viewer compareInk output."""
from pathlib import Path
import argparse
import numpy as np


def on_white(layer):
    """Convert a premultiplied display packet to the CPU PNG representation."""
    if layer.dtype != np.uint8 or layer.ndim != 3 or layer.shape[-1] != 4:
        raise ValueError('Expected uint8 RGBA')
    out = layer.copy()
    out[..., :3] = np.minimum(255, layer[..., :3].astype(np.uint16) + (255 - layer[..., 3:4]))
    return out


def line_scores(cpu_png, displayed_png):
    """No alignment tolerance. Exclude empty background from every score.

    Inputs are white-matte RGB plus independent coverage. Coverage uses a
    soft intersection/union. Color uses the largest RGB delta per pixel
    relative to the union of the two ink layers. Score each frame separately.
    """
    if (cpu_png.shape != displayed_png.shape or cpu_png.ndim != 3 or cpu_png.shape[-1] != 4
            or cpu_png.dtype != np.uint8 or displayed_png.dtype != np.uint8):
        raise ValueError('Expected matching uint8 RGBA frames')
    a, b = cpu_png[..., 3], displayed_png[..., 3]
    mask = (a != 0) | (b != 0)
    union = int(np.maximum(a, b).sum())
    if not union:
        raise ValueError('Empty line pair cannot demonstrate parity')
    delta = np.abs(cpu_png[mask].astype(np.int16) - displayed_png[mask])
    alpha = 100 * int(np.minimum(a, b).sum()) / union
    color = max(0., 100 * (1 - int(delta[:, :3].max(axis=1).sum()) / union))
    exact = 100 * float((delta.max(axis=1) == 0).mean())
    return dict(alpha_iou=alpha, color=color, exact_pixels=exact, score=min(alpha, color, exact),
                ink_pixels=int(mask.sum()), max_delta=int(delta.max()))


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

