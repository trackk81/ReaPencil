"""CPU counterpart of shaders/rtx_osl_noise.hlsli.

OSL noise uses a Jenkins lookup3 lattice, dimension-dependent gradients and
distinct rules for vector Perlin and vector cell/hash values. Keep the integer
math modulo 2**32 even on hosts with wider integers.
"""
import math
import struct

_MASK = 0xffffffff


def _rotate(x, amount):
    return ((x << amount) | (x >> (32 - amount))) & _MASK


def _lattice(key):
    seed = 0xdeadbeef + 13 + len(key) * 4
    v = [seed, seed, seed]
    for i, x in enumerate(key[:3]):
        v[i] = (v[i] + x) & _MASK
    if len(key) == 4:  # Three coordinates and the channel for color cell/hash.
        for i, shift in enumerate((4, 6, 8, 16, 19, 4)):
            left, right, prev = i % 3, (i + 1) % 3, (i + 2) % 3
            v[left] = ((v[left] - v[prev]) & _MASK) ^ _rotate(v[prev], shift)
            v[prev] = (v[prev] + v[right]) & _MASK
        v[0] = (v[0] + key[3]) & _MASK
    for i, shift in enumerate((14, 11, 25, 16, 4, 14, 24)):
        dest = (i + 2) % 3
        other = v[dest - 1]
        v[dest] = ((v[dest] ^ other) - _rotate(other, shift)) & _MASK
    return v[2]


def _grad(h, d):
    if len(d) == 1:
        return (1 + (h & 7)) * (-d[0] if h & 8 else d[0])
    if len(d) == 2:
        a, b = d[::-1] if h & 4 else d
        b *= 2
    else:
        i = h & 15
        a = d[int(i >= 8)]
        b = d[1 if i < 4 else 0 if i in (12, 14) else 2]
    return (-a if h & 1 else a) + (-b if h & 2 else b)


def _perlin(p, rgb):
    dim = len(p)
    origin = tuple(math.floor(x) for x in p)
    f = tuple(x - o for x, o in zip(p, origin))
    fade = [x*x*x*(10 + x*(6*x - 15)) for x in f]
    channels = [[] for _ in range(3 if rgb else 1)]
    for i in range(1 << dim):
        offset = tuple((i >> axis) & 1 for axis in range(dim))
        h = _lattice(tuple(x + k for x, k in zip(origin, offset)))
        d = tuple(x - k for x, k in zip(f, offset))
        for c, values in enumerate(channels):
            values.append(_grad(h >> (8*c), d))
    scale = (0.25, 0.6616, 0.982)[dim - 1]
    for row in channels:
        for t in fade:
            row = [a + t*(b-a) for a, b in zip(row[::2], row[1::2])]
        yield scale * row[0]


def evaluate(p, kind, rgb):
    """Evaluate one 1D, 2D or 3D coordinate with the VM's noise kind."""
    # VM arithmetic can retain Python doubles. OSL passes float coordinates:
    # rounding after floor() can put large world positions in a different cell.
    fmt = f"<{len(p)}f"
    packed = struct.pack(fmt, *p)
    if kind != 5:
        p = struct.unpack(fmt, packed)
    if kind in (2, 5):
        if kind == 2:
            key = tuple(math.floor(x) for x in p)
        else:
            key = struct.unpack(f"<{len(p)}I", packed)
        values = [_lattice(key + (i,)) / _MASK for i in range(3)] if rgb else [_lattice(key) / _MASK]
    else:
        values = list(_perlin(p, rgb))
        if kind in (1, 4):
            values = [0.5 + 0.5*x for x in values]
    return values if rgb else values * 3
