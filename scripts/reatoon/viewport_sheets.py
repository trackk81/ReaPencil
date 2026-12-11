"""Only opaque, normally displayed planar meshes may contribute exact depth to lines."""
import ctypes
import weakref

import numpy as np

from maya.api import OpenMaya as om

from . import mesh_surface


# These inputs can change shading or membership without moving any line vertices.
_INPUTS = frozenset((
    'surfaceShader', 'aiSurfaceShader', 'ai_surface_shader', 'volumeShader', 'aiVolumeShader',
    'displacementShader', 'aiDisplacementShader', 'dagSetMembers', 'instObjGroups', 'objectGroups',
    'opacity', 'transparency', 'outTransparency', 'transmission', 'transmissionWeight',
    'matte', 'aiMatte', 'aiOpaque', 'primaryVisibility', 'aiVisibleInCamera', 'holdOut',
    'intermediateObject', 'template', 'displayColors', 'doubleSided', 'backfaceCulling',
    'drawOverride', 'overrideEnabled', 'overrideDisplayType', 'overrideLevelOfDetail',
    'overrideShading', 'overrideVisibility',
    'lodVisibility', 'visibility', 'aiSubdivType', 'aiDispHeight', 'aiDispPadding',
    'ai_volume_shader', 'ai_displacement_shader', 'displaySmoothMesh',
))
_MATERIALS = frozenset(('lambert', 'blinn', 'phong', 'phongE', 'standardSurface',
                        'aiStandardSurface', 'aiMatte', 'aiToon', 'surfaceShader'))
_shader_upload = None
_live = None
_sheets = {}
_opaque = set()
_dirty = set()
_watchers = {}
_dependencies = {}
_uploaded = False


def bind(lib):
    global _shader_upload
    reset()
    _shader_upload = getattr(lib, 'rt_sheet_atlas', None)
    if _shader_upload is not None:
        _shader_upload.argtypes = [ctypes.c_void_p, ctypes.c_uint] * 3 + [ctypes.c_uint]
        _shader_upload.restype = None


def reset():
    global _live, _uploaded
    if _uploaded and _shader_upload is not None:
        _shader_upload(None, 0, None, 0, None, 0, 0)
    for callback, _ in _watchers.values():
        try:
            om.MMessage.removeCallback(callback)
        except RuntimeError:
            pass
    _watchers.clear()
    _dependencies.clear()
    _sheets.clear()
    _opaque.clear()
    _dirty.clear()
    _live = None
    _uploaded = False


def _changed(message, plug, other, key):
    events = (om.MNodeMessage.kAttributeSet | om.MNodeMessage.kConnectionMade
              | om.MNodeMessage.kConnectionBroken | om.MNodeMessage.kAttributeArrayAdded
              | om.MNodeMessage.kAttributeArrayRemoved)
    if not message & events or key not in _watchers:
        return
    names = plug.partialName(useLongNames=True, useFullAttributePath=True).split('.')
    if not any(name.split('[', 1)[0] in _INPUTS for name in names):
        return
    from . import retained_viewport, viewport
    _dirty.update(_watchers[key][1])
    retained_viewport.mark_dirty()
    viewport._request_redraw()


def _dependencies_for(owner, observed):
    previous = _dependencies.pop(owner, set())
    for key in previous - observed.keys():
        callback, owners = _watchers[key]
        owners.discard(owner)
        if not owners:
            try:
                om.MMessage.removeCallback(callback)
            except RuntimeError:
                pass
            del _watchers[key]
    for key in observed.keys() - previous:
        if key not in _watchers:
            callback = om.MNodeMessage.addAttributeChangedCallback(observed[key], _changed, key)
            _watchers[key] = (callback, set())
        _watchers[key][1].add(owner)
    if observed:
        _dependencies[owner] = set(observed)


def _connected(dep, attr):
    if not dep.hasAttribute(attr):
        return []
    return list(dep.findPlug(attr, False).connectedTo(True, False))


def _constant(dep, name, wanted):
    if not dep.hasAttribute(name):
        return True
    plug = dep.findPlug(name, False)
    parts = [plug.child(i) for i in range(plug.numChildren())] if plug.isCompound else [plug]
    ancestor = plug
    while ancestor.isChild:
        ancestor = ancestor.parent()
        if ancestor.isDestination:
            return False
    return not plug.isDestination and all(not p.isDestination and p.asDouble() == wanted for p in parts)


def _is_opaque(live, owner, observed):
    def observe(obj):
        observed[om.MObjectHandle(obj).hashCode()] = obj
        return om.MFnDependencyNode(obj)

    path = om.MDagPath(live.paths[owner])
    shape = observe(path.node())
    # Visibility and isolate membership are masked per owner at draw time. Exclude
    # local drawing overrides and unknown layer-driven modes even when currently solid.
    for name, expected in (('intermediateObject', 0), ('displayColors', 0), ('doubleSided', 1),
                           ('backfaceCulling', 0), ('primaryVisibility', 1), ('aiVisibleInCamera', 1),
                           ('holdOut', 0), ('aiMatte', 0), ('aiOpaque', 1), ('aiSubdivType', 0)):
        if not _constant(shape, name, expected):
            return False
    while path.length():
        dep = observe(path.node())
        if not _constant(dep, 'template', 0) or not _constant(dep, 'overrideEnabled', 0):
            return False
        path.pop()
    engines, _ = mesh_surface.connected_shaders(live.paths[owner], live.fast_functions[owner], need_face_ids=False)
    if not engines:
        return False
    for engine in engines:
        dep = observe(engine)
        for name in ('displacementShader', 'aiDisplacementShader', 'ai_displacement_shader',
                     'volumeShader', 'aiVolumeShader', 'ai_volume_shader'):
            if _connected(dep, name):
                return False
        maya_material = _connected(dep, 'surfaceShader')
        if len(maya_material) != 1:
            return False
        materials = maya_material + list(_connected(dep, 'aiSurfaceShader')) + list(_connected(dep, 'ai_surface_shader'))
        for source in materials:
            shader = observe(source.node())
            if shader.typeName not in _MATERIALS:
                return False
            for name, wanted in (('opacity', 1), ('transparency', 0), ('transmission', 0),
                                 ('transmissionWeight', 0), ('matte', 0)):
                if not _constant(shader, name, wanted):
                    return False
            if shader.typeName == 'surfaceShader' and not _constant(shader, 'outTransparency', 0):
                return False
    return True


def _check(live, owner):
    observed = {}
    try:
        eligible = _is_opaque(live, owner, observed)
        _dependencies_for(owner, observed)
        return eligible
    except (RuntimeError, ValueError, TypeError, IndexError):
        return False


def _upload(live):
    global _uploaded
    sheet_count = len(_opaque)
    owner_count = len(live.scene['meshes'])
    # The shader indexes one RGBA texel per owner, two per BVH node, three
    # per plane and one per boundary edge in its 4096 x 4096 R32G32B32A32 atlas.
    texels = owner_count + 2 * max(0, 2 * sheet_count - 1) + 3 * sheet_count
    texels += sum(len(_sheets[i].edges) for i in _opaque)
    if sheet_count < 2 or texels > 4096 * 4096:
        if _uploaded:
            _shader_upload(None, 0, None, 0, None, 0, 0)
        _uploaded = False
        return
    from .sheet_occlusion import pack_sheets
    try:
        nodes, planes, edges = pack_sheets(_sheets[i] for i in sorted(_opaque))
    except (ValueError, MemoryError):
        # The normal VP2 depth test still works if the atlas cannot be represented.
        if _uploaded:
            _shader_upload(None, 0, None, 0, None, 0, 0)
        _uploaded = False
        return
    _shader_upload(nodes.ctypes.data, len(nodes), planes.ctypes.data, len(planes),
                   edges.ctypes.data, len(edges), len(live.scene['meshes']))
    _uploaded = bool(len(planes))


def refresh_materials():
    if not _dirty or _live is None:
        return
    live = _live()
    if live is None:
        reset()
        return
    changed = False
    for i in tuple(_dirty):
        _dirty.discard(i)
        if i in _sheets:
            before = i in _opaque
            if _check(live, i):
                _opaque.add(i)
            else:
                _opaque.discard(i)
            changed |= before != (i in _opaque)
    if changed:
        _upload(live)


def _nonplanar_meshes(meshes, indices, deferred, deleted):
    # The scalar fitter is cheaper for an ordinary small edit.
    if len(indices) < 32:
        return set()
    owners = [i for i in indices if i not in deferred and i not in deleted
              and len(meshes[i]['vertices']) >= 3]
    rejected = set()
    samples_by_size = {}
    for start in range(0, len(owners), 256):
        batch = owners[start:start + 256]
        points = np.empty((len(batch), 56, 3), np.float64)
        for row, owner in enumerate(batch):
            vertices = meshes[owner]['vertices']
            size = len(vertices)
            if size not in samples_by_size:
                samples_by_size[size] = np.linspace(0, size - 1, 56, dtype=np.intp)
            points[row] = vertices[samples_by_size[size]]
        # Use witnesses from exactly the scalar fitter's sample. If all four points
        # fit inside a plane's tolerance, the absolute determinant of their edge
        # matrix is at most sqrt(3) * tolerance * its squared Frobenius norm.
        # Only reject a clear violation, leaving borderline cases to make_sheet.
        scale = np.max(np.abs(points), axis=(1, 2))
        edges = points - points[:, :1]
        row = np.arange(len(batch))
        length = np.einsum('nij,nij->ni', edges, edges)
        first = edges[row, length.argmax(axis=1)]
        cross = np.cross(first[:, None, :], edges)
        second = np.einsum('nij,nij->ni', cross, cross).argmax(axis=1)
        determinant = np.abs(np.einsum('nij,nj->ni', edges, cross[row, second]))
        third = determinant.argmax(axis=1)
        squared_norm = length.max(axis=1) + length[row, second] + length[row, third]
        tolerance = 16 * np.finfo(np.float32).eps * scale
        misses = determinant[row, third] > 4 * tolerance * squared_norm
        rejected.update(owner for owner, miss in zip(batch, misses) if miss)
    return rejected


def sync(live, changed=(), removed=()):
    global _live
    if _shader_upload is None:
        return
    fresh = _live is None or _live() is not live
    if not fresh and not changed and not removed:
        return
    from .sheet_occlusion import make_sheet
    if fresh:
        reset()
        _live = weakref.ref(live)
    meshes = live.scene['meshes']
    touched = range(len(meshes)) if fresh else changed
    deleted = getattr(live, 'deleted_slots', ())
    deferred = getattr(live, '_deferred_rigid_vertex_meshes', ())
    try:
        nonplanar = _nonplanar_meshes(meshes, touched, deferred, deleted)
    except (MemoryError, ValueError, TypeError, IndexError):
        nonplanar = set()
    dirty_atlas = False
    for owner in removed:
        dirty_atlas |= owner in _opaque
        _opaque.discard(owner)
        _sheets.pop(owner, None)
        _dependencies_for(owner, {})
    for i in touched:
        if i in deleted:
            continue
        m = meshes[i]
        before = i in _opaque
        sheet = None
        alpha = any(key in m for key in ('_gpu_alpha', '_alpha_binding', 'viewport_alpha_fallback'))
        if i not in nonplanar and not alpha and not m.get('alpha_boundary'):
            points = m['vertices']
            if i in deferred:
                # Only previously planar rigid meshes can become planar by rigid motion.
                if i not in _sheets:
                    continue
                from .gpu_viewport import _raw_world, _world_points
                if live.smooth_levels[i]:
                    local = live.smooth_local[i]
                    points = None if local is None else _world_points(local, live.world_matrices[i])
                else:
                    points = _raw_world(live.functions[i], live.paths[i])
            if points is not None:
                try:
                    sheet = make_sheet(points, m['triangles'], i)
                except (MemoryError, ValueError, OverflowError, np.linalg.LinAlgError):
                    # An unsuitable mesh must not suppress other retained lines.
                    sheet = None
        if sheet is None:
            _sheets.pop(i, None)
            _opaque.discard(i)
            _dependencies_for(i, {})
        else:
            new_owner = i not in _sheets
            _sheets[i] = sheet
            if new_owner or i in getattr(live, 'retriangulated_meshes', ()):
                if _check(live, i):
                    _opaque.add(i)
                else:
                    _opaque.discard(i)
        dirty_atlas |= before or i in _opaque
    if dirty_atlas or (changed and _uploaded and len(meshes) != getattr(live, '_sheet_owner_count', 0)):
        _upload(live)
    live._sheet_owner_count = len(meshes)
