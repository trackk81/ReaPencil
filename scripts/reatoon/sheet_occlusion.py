"""Compact world-space occluders for opaque, planar, open triangle meshes."""
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Sheet:
    owner: int
    lo: np.ndarray
    hi: np.ndarray
    center: np.ndarray
    normal: np.ndarray
    error: float
    axis: int
    uv_error: float
    edges: np.ndarray


def _fit(points):
    center = np.mean(points, axis=0, dtype=np.float64)
    delta = points - center
    # This tall-and-narrow operation must not invoke threaded OpenBLAS.
    cov = np.einsum('ni,nj->ij', delta, delta, optimize=False)
    values, axes = np.linalg.eigh(cov)
    if values[2] <= 0 or values[1] <= values[2] * 1e-14:
        return None
    return center, axes[:, 0]


def make_sheet(vertices, triangles, owner):
    """Return a conservative planar sheet, or None for unsupported topology.

    Coordinates are evaluated world-space positions. Only the caller knows
    whether these triangles are actually opaque, displayed depth writers.
    """
    v = np.asarray(vertices)
    t = np.asarray(triangles)
    if (v.ndim != 2 or v.shape[1] != 3 or len(v) < 3
            or t.ndim != 2 or t.shape[1] != 3 or not len(t)):
        return None
    if not np.issubdtype(t.dtype, np.integer):
        return None
    sample = v[np.linspace(0, len(v) - 1, min(len(v), 56), dtype=np.intp)]
    if not np.isfinite(sample).all():
        return None
    rough = _fit(sample)
    eps = np.finfo(np.float32).eps
    if rough is not None:
        c, n = rough
        distance = np.einsum('ij,j->i', sample - c, n, optimize=False)
        if np.max(np.abs(distance)) > 16 * eps * np.max(np.abs(sample)):
            return None
    if not np.isfinite(v).all() or np.min(t) < 0 or np.max(t) >= len(v):
        return None
    exact = _fit(v)
    if exact is None:
        return None
    center, normal = exact
    lo, hi = np.min(v, axis=0), np.max(v, axis=0)
    scale = float(np.max(np.maximum(np.abs(lo), np.abs(hi))))
    # Eligibility follows the precision of the float world positions supplied
    # to VP2. The measured slab below, not this eligibility bound, governs hits.
    center = center.astype(np.float32)
    normal = normal.astype(np.float32)
    relative = v.astype(np.float64, copy=False) - center.astype(np.float64)
    distances = np.einsum('ij,j->i', relative, normal, optimize=False)
    deviation = float(np.max(np.abs(distances)))
    if deviation > 8 * eps * scale:
        return None
    axis = int(np.argmax(np.abs(normal)))
    dims = tuple(i for i in range(3) if i != axis)
    uv = np.ascontiguousarray(relative[:, dims], dtype=np.float32)
    p = uv[t].astype(np.float64)
    du, dv = p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]
    area = du[:, 0] * dv[:, 1] - du[:, 1] * dv[:, 0]
    if np.all(area < 0):
        t = t[:, ::-1]
    elif not np.all(area > 0):
        return None
    start = t[:, (0, 1, 2)].reshape(-1).astype(np.int64)
    end = t[:, (1, 2, 0)].reshape(-1).astype(np.int64)
    undirected = np.minimum(start, end) * len(v) + np.maximum(start, end)
    order = np.argsort(undirected, kind='stable')
    keys = undirected[order]
    first = np.r_[0, 1 + np.flatnonzero(keys[1:] != keys[:-1])]
    counts = np.diff(np.r_[first, len(keys)])
    if np.any(counts > 2):
        return None
    interior = first[counts == 2]
    if np.any(start[order[interior]] != end[order[interior + 1]]):
        return None
    boundary = order[first[counts == 1]]
    if not len(boundary):
        return None
    if not np.array_equal(np.sort(start[boundary]), np.sort(end[boundary])):
        return None
    edges = np.ascontiguousarray(np.column_stack((uv[start[boundary]], uv[end[boundary]])), dtype=np.float32)
    # Float conversion, vertex evaluation, and local-coordinate subtraction.
    world_roundoff = float(2 * eps * scale)
    gap = float(np.nextafter(np.float32(deviation + world_roundoff), np.float32(np.inf)))
    low = np.nextafter(np.asarray(lo - world_roundoff, np.float32), np.float32(-np.inf))
    high = np.nextafter(np.asarray(hi + world_roundoff, np.float32), np.float32(np.inf))
    return Sheet(int(owner), low, high, center, normal, gap, axis, world_roundoff, edges)


def pack_sheets(sheets):
    """Pack stackless BVH nodes (2 texels), sheets (3), and directed edges (1).

    A BVH miss jumps to the escape index. An internal hit advances to the
    next node. A leaf's second w contains the one-based index of its sheet.
    """
    sheets = [s for s in sheets if s is not None]
    n = len(sheets)
    edge_count = sum(len(s.edges) for s in sheets)
    if n and (2*n - 1 >= 2**24 or edge_count >= 2**24 or
              any(s.owner < 0 or s.owner >= 2**24 for s in sheets)):
        raise ValueError("Sheet atlas index exceeds float32 integer precision")
    if len({s.owner for s in sheets}) != n:
        raise ValueError("Each retained mesh owner must occur once")
    nodes = np.empty((max(0, 2*n-1), 2, 4), dtype=np.float32)
    planes = np.empty((n, 3, 4), dtype=np.float32)
    edges = np.empty((edge_count, 4), dtype=np.float32)
    cursor = 0
    for idx, s in enumerate(sheets):
        planes[idx, 0, :3] = s.center
        planes[idx, 0, 3] = s.owner
        planes[idx, 1, :3] = s.normal
        planes[idx, 1, 3] = s.error
        planes[idx, 2] = cursor, len(s.edges), s.axis, s.uv_error
        edges[cursor:cursor + len(s.edges)] = s.edges
        cursor += len(s.edges)
    if not n:
        return nodes, planes, edges
    lo = np.stack([s.lo for s in sheets])
    hi = np.stack([s.hi for s in sheets])
    centers = (lo.astype(np.float64) + hi) * .5
    pos = 0
    def emit(ids):
        nonlocal pos
        here = pos
        pos += 1
        nodes[here, 0, :3] = lo[ids].min(axis=0)
        nodes[here, 1, :3] = hi[ids].max(axis=0)
        if len(ids) == 1:
            nodes[here, 1, 3] = int(ids[0]) + 1
        else:
            nodes[here, 1, 3] = 0
            axis = int(np.argmax(np.ptp(centers[ids], axis=0)))
            ordered = ids[np.argsort(centers[ids, axis], kind='stable')]
            half = len(ids)//2
            emit(ordered[:half])
            emit(ordered[half:])
        nodes[here, 0, 3] = pos
    emit(np.arange(n))
    return nodes, planes, edges
