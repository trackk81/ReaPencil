"""Direct UV evaluation for lines. No generated tile or frame-wide UV buffer.

A frozen graph is safe on renderer threads. Rare unsupported Maya 2D nodes
are evaluated at the requested UV positions on the Maya application thread.
"""
import threading

import numpy as np


def capture(node, cmds):
    from . import uv_graph
    try:
        graph = uv_graph.freeze(node, cmds)
    except uv_graph.Unsupported as exc:
        from . import direct_settings
        if direct_settings.allow_bake():
            from . import maya_brush_maps
            return maya_brush_maps._sample(node, cmds)
        # Keep the original, supported 2D domain. Don't pretend a 3D shader
        # can be reconstructed from the UV coordinates alone.
        from .maya_brush_maps import sources
        for upstream in sources(node, cmds):
            kind = cmds.nodeType(upstream)
            if kind in ('projection', 'place3dTexture') or cmds.getClassification(kind, satisfies='texture/3d'):
                raise ValueError('Brush maps require UV-based 2D textures: ' + node) from exc
            if kind == 'file' and cmds.getAttr(upstream + '.uvTilingMode'):
                raise ValueError('UDIM brush maps require a supported UV tile: ' + upstream) from exc
        import maya.api.OpenMaya as om
        ctx = om.MDGContext.current()
        frame = float(cmds.currentTime(query=True)) if ctx.isNormal() else ctx.getTime().asUnits(om.MTime.uiUnit())
        return dict(sampling='maya-points', source=node, frame=frame, detail=str(exc),
                    identity=(cmds.ls(node, uuid=True) or [node])[0], batch=cmds.about(batch=True),
                    resolution=256, repeat=False)
    return dict(sampling='direct', source=node, graph=graph, resolution=256, repeat=False)


def _maya_samples(texture, positions):
    """Run only the requested probes, preserving Maya's current time and selection."""
    def resolve():
        from maya import cmds
        import maya.api.OpenMaya as om
        nodes = cmds.ls(texture['identity'], long=True) or []
        if len(nodes) != 1:
            raise ValueError('Brush map disconnected: ' + texture['source'])
        previous = om.MDGContext.current()
        scoped = om.MDGContext(om.MTime(texture['frame'], om.MTime.uiUnit()))
        scoped.makeCurrent()
        try:
            rgb = np.empty((len(positions), 3), dtype=np.float32)
            for start in range(0, len(positions), 4096):
                uv = positions[start:start + 4096]
                values = cmds.colorAtPoint(nodes[0], output='RGB', u=uv[:,0].tolist(), v=uv[:,1].tolist())
                rgb[start:start + len(uv)] = np.asarray(values, np.float32).reshape(len(uv), 3)
            return rgb
        finally:
            previous.makeCurrent()
    if threading.current_thread() is threading.main_thread():
        return resolve()
    if texture.get('batch'):
        raise RuntimeError('Maya batch probes must be scheduled on the main thread')
    import maya.utils
    return maya.utils.executeInMainThreadWithResult(resolve)


def submit(worker, function, scene, *args):
    """Standalone Maya cannot service main-thread callbacks while awaiting a worker."""
    points = any(t.get('sampling') == 'maya-points' and t.get('batch')
                 for t in scene.get('brush_map_textures', {}).values())
    if not points:
        return worker.submit(function, scene, *args)
    from concurrent.futures import Future
    result = Future()
    try:
        result.set_result(function(scene, *args))
    except Exception as error:
        result.set_exception(error)
    return result


def sample(texture, uv):
    """Preserve the CPU pixel-centre convention using sparse, on-demand taps."""
    from . import uv_graph
    uv = np.asarray(uv, dtype=np.float64)
    if not np.isfinite(uv).all():
        raise ValueError('Non-finite brush UVs must use the unmapped brush')
    if not len(uv):
        return np.empty((0, 3), np.float64)
    graph = texture.get('graph')
    n = int(texture['resolution'])
    # The old CPU pass used clamp-to-edge and bilinear filtering. Evaluate
    # only the support of those filters. Do not materialize a UV texture.
    xy = np.clip(uv, 0., 1.) * n - .5
    xy0 = np.floor(xy).astype(np.int32)
    frac = xy - xy0
    lo = np.maximum(0, xy0)
    hi = np.minimum(n - 1, xy0 + 1)
    axis = None
    if graph is not None and len(graph['nodes']) == 1:
        root = graph['nodes'][graph['root']]
        if root['op'] == 'ramp' and not root.get('placement'):
            attrs = root['attrs']
            if attrs['type'] in (0, 1) and not any(attrs.get(k) for k in ('noise', 'uWave', 'vWave')):
                axis = 1 - attrs['type']
    if axis is not None:
        x = np.concatenate((lo[:,axis],hi[:,axis]))
        unique, remap = np.unique(x, return_inverse=True)
        probes = np.full((len(unique), 2), .5)
        probes[:,axis] = (unique + .5) / n
    else:
        keys = np.concatenate((lo[:,1]*n + lo[:,0], lo[:,1]*n + hi[:,0],
                               hi[:,1]*n + lo[:,0], hi[:,1]*n + hi[:,0]))
        unique, remap = np.unique(keys, return_inverse=True)
        probes = (np.column_stack((unique % n, unique // n)) + .5) / n
    rgb = uv_graph.evaluate(graph, probes) if graph is not None else _maya_samples(texture, probes)
    rgb = np.asarray(rgb, np.float32)
    if rgb.shape != (len(probes), 3) or not np.isfinite(rgb).all():
        raise ValueError('Non-finite brush map output: ' + texture['source'])
    colors = np.clip(rgb, 0., 1.)[remap]
    if axis is not None:
        a,b = colors.reshape(2, len(uv), 3)
        f = frac[:,axis,None]
        return a*(1.-f) + b*f
    a,b,c,d = colors.reshape(4, len(uv), 3)
    x,y = frac[:,0,None], frac[:,1,None]
    return (a*(1.-x)+b*x)*(1.-y) + (c*(1.-x)+d*x)*y
