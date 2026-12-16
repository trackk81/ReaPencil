"""Read an unambiguous world-space SG mesh for the Arnold UV camera.

One material map can describe multiple shapes only if all assigned faces
share a non-overlapping primary UV atlas in [0, 1]. Work limits apply before
copying Maya arrays and before testing UV pairs. On ambiguity the caller
can offer a flat preview or the full-scene Arnold IPR command.
"""
import numpy as np
from maya import cmds
from maya.api import OpenMaya as om

_MAX_MEMBERS = 128
_MAX_ELEMENTS = 640_000  # Combined input points, corners, normals and UVs.
_MAX_TRIANGLES = 160_000
_ATTRIBUTES = (('points', 'faces'), ('normals', 'normal_faces'), ('uv', 'uv_faces'))


def _eye(camera=None):
    try:
        if camera:
            from .osl_render import _camera_shape
            shape = _camera_shape(cmds, camera)
            path = om.MSelectionList().add(shape).getDagPath(0)
            return list(om.MFnCamera(path).eyePoint(om.MSpace.kWorld))[:3]
        if not cmds.about(batch=True):
            from maya.api import OpenMayaUI
            from .view_scope import active_model_panel
            panel = active_model_panel()
            if panel:
                path = OpenMayaUI.M3dView.getM3dViewFromModelPanel(panel).getCamera()
                return list(om.MFnCamera(path).eyePoint(om.MSpace.kWorld))[:3]
        cameras = [c for c in cmds.ls(type='camera', long=True) or []
                   if cmds.getAttr(c + '.renderable')]
        if len(cameras) == 1:
            path = om.MSelectionList().add(cameras[0]).getDagPath(0)
            return list(om.MFnCamera(path).eyePoint(om.MSpace.kWorld))[:3]
    except (RuntimeError, TypeError, ValueError):
        pass
    return None


def _opposite_edges(a, b):
    """Separating-axis test for CCW triangles. A shared edge has no area."""
    edge = np.roll(a, -1, axis=1) - a
    inside = np.zeros(a.shape[:2], bool)
    for i in range(3):
        delta = b[:, i:i + 1] - a
        inside |= edge[..., 0] * delta[..., 1] - edge[..., 1] * delta[..., 0] > 1e-13
    return inside.all(axis=1)


def _unique_uv(mesh):
    # Maya polyUVOverlap tests large selections quadratically. Use a bounded
    # uniform grid of open triangle bounds and exact edge tests on candidates.
    uv = mesh['uv']
    if not np.isfinite(uv).all() or uv.min() < -1e-6 or uv.max() > 1.000001:
        return False
    tri = uv[mesh['uv_faces']].astype(np.float64)
    x, y = tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]
    area = x[:, 0] * y[:, 1] - x[:, 1] * y[:, 0]
    if (np.abs(area) < 1e-13).any() or np.abs(area).sum() > 2.00001:
        return False
    tri[area < 0] = tri[area < 0, ::-1]
    size = max(1, int(np.sqrt(len(tri))))
    lo, hi = tri.min(axis=1), tri.max(axis=1)
    start = np.maximum(np.floor(lo * size).astype(np.int32), 0)
    span = np.maximum(1, np.ceil(hi * size).astype(np.int32) - start)
    count = span[:, 0] * span[:, 1]
    if count.sum() > 1_000_000:
        return False
    ids = np.repeat(np.arange(len(tri), dtype=np.int32), count)
    offset = np.arange(len(ids), dtype=np.int32) - (np.cumsum(count, dtype=np.int32) - count)[ids]
    bins = (start[ids, 0] + offset % span[ids, 0] +
            (start[ids, 1] + offset // span[ids, 0]) * size)
    counts = np.bincount(bins)
    if counts.max() > 256 or np.sum(counts * (counts - 1)) > 5_000_000:
        return False
    # Only compare each pair in its first shared cell.
    order = ids[np.argsort(bins)]
    base = np.cumsum(counts) - counts
    for n in np.unique(counts[counts > 1]):
        left, right = np.triu_indices(n, 1)
        cells = np.flatnonzero(counts == n)
        step = max(1, 65536 // len(left))
        for i in range(0, len(cells), step):
            tile = cells[i:i + step, None]
            a, b = order[base[tile] + left], order[base[tile] + right]
            first = np.maximum(start[a], start[b])
            keep = (first[..., 0] + first[..., 1] * size == tile)
            keep &= ((lo[a] < hi[b]) & (lo[b] < hi[a])).all(axis=-1)
            if keep.any():
                u, v = tri[a[keep]], tri[b[keep]]
                if (_opposite_edges(u, v) & _opposite_edges(v, u)).any():
                    return False
    return True


def _piece(fn, matrix, component, uv_set, remaining):
    # getTriangleOffsets indexes polygon corners, preserving UV seams, locked
    # normals and Maya's actual triangulation of concave polygons.
    counts, vertices = map(np.asarray, fn.getVertices())
    normal_counts, normals = map(np.asarray, fn.getNormalIds())
    uv_counts, uv_ids = map(np.asarray, fn.getAssignedUVs(uv_set))
    selected = np.ones(len(counts), bool)
    if not component.isNull():
        if not component.hasFn(om.MFn.kMeshPolygonComponent):
            return None
        polygons = om.MFnSingleIndexedComponent(component)
        if not polygons.isComplete:
            selected[:] = False
            selected[np.asarray(polygons.getElements(), np.int32)] = True
    if not selected.any() or ((counts != uv_counts) & selected).any() or (counts != normal_counts).any():
        return None
    triangles, offsets = map(np.asarray, fn.getTriangleOffsets())
    if not 0 < triangles[selected].sum() <= remaining:
        return None
    mask = np.repeat(selected, triangles)
    corners = offsets.reshape(-1, 3)[mask]
    if matrix.det3x3() < 0:
        corners = corners[:, ::-1]
    # Unmapped polygons outside this SG consume no entries in getAssignedUVs.
    skipped = np.cumsum(counts - uv_counts)
    uv_corners = corners - np.repeat(skipped, triangles)[mask, None]
    mesh = {}
    for (key, idx), indices, values in (
            (_ATTRIBUTES[0], vertices[corners], fn.getFloatPoints(om.MSpace.kWorld)),
            (_ATTRIBUTES[1], normals[corners], fn.getNormals(om.MSpace.kWorld)),
            (_ATTRIBUTES[2], uv_ids[uv_corners], np.column_stack(fn.getUVs(uv_set)))):
        unique, inverse = np.unique(indices, return_inverse=True)
        if unique[0] < 0 or unique[-1] >= len(values):
            return None
        mesh[key] = np.ascontiguousarray(np.asarray(values, np.float32)[unique, :3])
        mesh[idx] = inverse.reshape(-1, 3).astype(np.uint32)
    return mesh


def collect(sg, camera=None):
    """Snapshot UV geometry and the Live Viewer, active or renderable eye."""
    try:
        obj = om.MSelectionList().add(sg).getDependNode(0)
        members = om.MFnSet(obj).getMembers(False)
        if not 0 < members.length() <= _MAX_MEMBERS:
            return None, None
        parts, matrices = [], []
        total = 0
        remaining = _MAX_TRIANGLES
        for index in range(members.length()):
            path, component = members.getComponent(index)
            if not path.node().hasFn(om.MFn.kMesh):
                return None, None
            fn = om.MFnMesh(path)
            if fn.isIntermediateObject:
                continue
            # Match ReaPencil RTX's first non-empty set, not the UV Editor's selection.
            uv_set = next((name for name in fn.getUVSetNames() if fn.numUVs(name)), None)
            if uv_set is None:
                return None, None
            total += fn.numFaceVertices + fn.numVertices + fn.numNormals + fn.numUVs(uv_set)
            if total > _MAX_ELEMENTS:
                return None, None
            matrix = path.inclusiveMatrix()
            mesh = _piece(fn, matrix, component, uv_set, remaining)
            if mesh is None:
                return None, None
            remaining -= len(mesh['faces'])
            parts.append(mesh)
            matrices.append(matrix)
        if not parts:
            return None, None
        if len(parts) > 1:
            for key, idx in _ATTRIBUTES:
                offset = 0
                for part in parts:
                    part[idx] += offset
                    offset += len(part[key])
            mesh = {k: np.concatenate([part[k] for part in parts]) for k in parts[0]}
        else:
            mesh = parts[0]
        if _unique_uv(mesh):
            # Points and normals stay in world space. A single Arnold mesh
            # can restore OSL object space only if all parts share a transform.
            if all(m == matrices[0] for m in matrices[1:]):
                matrix = np.asarray(tuple(matrices[0]), np.float32).reshape(4, 4)
                if np.isfinite(matrix).all() and np.linalg.det(matrix[:3, :3]) != 0:
                    mesh['object_matrix'] = matrix
            return mesh, _eye(camera)
    except (RuntimeError, TypeError, ValueError, IndexError, OverflowError):
        pass
    return None, None
