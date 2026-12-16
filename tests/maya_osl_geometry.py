"""Run mayapy -s -B tests/maya_osl_geometry.py. Uses only synthetic meshes."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def check():
    import numpy as np
    from maya import cmds as c
    from maya.api import OpenMaya as om
    from reatoon import osl_geometry as geo

    def assign(target, group=None):
        if not group:
            group = c.sets(renderable=True, noSurfaceShader=True, empty=True)
        c.sets(target, edit=True, forceElement=group)
        return group

    def plane(**kw):
        return c.polyPlane(sx=kw.get('sx', 1), sy=1, constructionHistory=False)[0]

    def snapshot(group):
        selected = c.ls(selection=True, long=True)
        names = set(c.ls(long=True))
        arrays, eye = geo.collect(group)
        assert c.ls(selection=True, long=True) == selected
        assert set(c.ls(long=True)) == names
        assert arrays is not None and len(eye) == 3, group
        for name, idx in (('points', 'faces'), ('normals', 'normal_faces'), ('uv', 'uv_faces')):
            values, indices = arrays[name], arrays[idx]
            assert values.dtype == np.float32 and values.flags.c_contiguous
            assert indices.dtype == np.uint32 and indices.flags.c_contiguous
            assert indices.max() < len(values) and indices.shape == arrays['faces'].shape
        return arrays, eye

    c.setAttr('persp.translate', 1., 2., 3., type='double3')
    obj = c.polyCube(constructionHistory=False)[0]
    c.setAttr(obj + '.translate', 4., 5., 6., type='double3')
    c.setAttr(obj + '.rotate', 13.5, -21., 42., type='double3')
    c.setAttr(obj + '.scale', -2., .75, 1.5, type='double3')
    sg = assign(obj)
    data, eye = snapshot(sg)
    matrix = data['object_matrix']
    assert matrix.dtype == np.float32 and matrix.flags.c_contiguous
    expected = np.array(c.xform(obj, query=True, worldSpace=True, matrix=True), np.float32)
    np.testing.assert_array_equal(matrix, expected.reshape(4, 4))
    path = om.MSelectionList().add(obj).getDagPath(0)
    path.extendToShape()
    fn = om.MFnMesh(path)
    local = np.asarray(fn.getFloatPoints(om.MSpace.kObject))[:, :3]
    world = local @ matrix[:3, :3] + matrix[3, :3]
    np.testing.assert_allclose(data['points'], world, atol=1e-6)
    local = np.asarray(fn.getNormals(om.MSpace.kObject))
    world = local @ np.linalg.inv(matrix[:3, :3]).T
    world /= np.linalg.norm(world, axis=1, keepdims=True)
    np.testing.assert_allclose(data['normals'], world, atol=1e-6)
    np.testing.assert_allclose(eye, [1, 2, 3])
    cam, shape = c.camera()
    c.setAttr(cam + '.translate', 5., 3., -1., type='double3')
    for path in (cam, c.ls(shape, long=True)[0]):
        _, viewer_eye = geo.collect(sg, camera=path)
        np.testing.assert_allclose(viewer_eye, [5, 3, -1])
    c.setAttr(shape + '.renderable', False)
    # Only invalidate a view-dependent bake once the camera or transform
    # has settled. The timer is advanced manually in Maya standalone.
    from types import SimpleNamespace
    from reatoon import osl_preview as preview, toon_viewport as tv
    slot = ('probe', 'out', sg, None)
    with patch.object(tv, '_library', object()), patch.object(tv, '_active_sgs', {sg}), \
            patch.object(tv, '_live_owner', SimpleNamespace(camera=cam)), \
            patch.object(preview, '_finish') as complete:
        preview._watch_mesh(slot, viewer_eye, True)
        preview._settled()
        c.setAttr(cam + '.translateX', 12.)
        preview._settled()
        complete.assert_not_called()
        preview._settled()
        complete.assert_called_once_with({slot}, None)
        c.setAttr(obj + '.translateX', 8.)
        preview._settled()
        preview._settled()
        assert complete.call_count == 2
        c.setAttr(obj + '.translateX', 4.)
        preview.clear()
        print('PASS settled camera and object transform updates')
    np.testing.assert_allclose(data['points'].mean(axis=0), [4, 5, 6], atol=1e-6)
    assert len(data['faces']) == 12 and len(data['points']) == 8
    assert len(data['uv']) > 8 and len(data['normals']) > 8
    xyz = data['points'][data['faces']]
    normal = data['normals'][data['normal_faces'][:, 0]]
    axis = np.cross(xyz[:, 1] - xyz[:, 0], xyz[:, 2] - xyz[:, 0])
    assert ((normal * axis).sum(axis=1) > 0).all()
    with patch.object(geo, '_MAX_TRIANGLES', 3):
        assert geo.collect(sg) == (None, None)
    with patch.object(geo, '_MAX_ELEMENTS', 3):
        assert geo.collect(sg) == (None, None)
    print('PASS object matrix, world positions, camera, seams, reflected hard normals and budgets')

    sphere = c.polySphere(radius=3.88, sx=64, sy=40, constructionHistory=False)[0]
    c.setAttr(sphere + '.translate', -9.12, 3.88, 0., type='double3')
    data, _ = snapshot(assign(sphere))
    np.testing.assert_allclose(data['object_matrix'][3, :3], [-9.12, 3.88, 0.])
    assert len(data['faces']) == 2 * 64 * 39
    v = data['uv'][data['uv_faces'], 1]
    assert (v == 0.).any(axis=1).sum() == 64 and (v == 1.).any(axis=1).sum() == 64
    print('PASS translated UV sphere with both complete pole fans')

    split = plane(sx=2)
    second = assign(split + '.f[1]')
    data, _ = snapshot(second)
    assert len(data['faces']) == 2
    assert data['points'][:, 0].min() >= 0 and data['uv'][:, 0].min() == .5
    path = om.MSelectionList().add(split).getDagPath(0)
    path.extendToShape()
    fn = om.MFnMesh(path)
    fn.clearUVs()
    fn.setUVs([0., 1., 1., 0.], [0., 0., 1., 1.])
    fn.assignUVs([0, 4], [0, 1, 2, 3])
    data, _ = snapshot(second)
    assert len(data['uv']) == 4
    assert geo.collect(assign(split + '.f[0]')) == (None, None)
    print('PASS face assignment with missing UVs outside the material')

    a, b = plane(), plane()
    atlas = assign(a)
    assign(b, atlas)
    assert geo.collect(atlas) == (None, None)
    for name in (a, b):
        c.polyEditUV(name + '.map[*]', pivotU=0., pivotV=0., scaleU=.5, scaleV=1.)
    c.polyEditUV(b + '.map[*]', uValue=.5, vValue=0.)
    data, _ = snapshot(atlas)
    assert len(data['faces']) == 4 and len(data['points']) == 8
    np.testing.assert_array_equal(data['object_matrix'], np.eye(4))
    c.setAttr(b + '.translateY', 2.)
    data, _ = snapshot(atlas)
    assert 'object_matrix' not in data
    c.polyEditUV(b + '.map[*]', uValue=.5, vValue=0.)
    assert geo.collect(atlas) == (None, None)
    single = plane()
    group = assign(single)
    instance = c.instance(single)[0]
    c.setAttr(instance + '.translateY', 9.)
    assign(instance, group)
    assert geo.collect(group) == (None, None)
    assert geo.collect(c.sets(renderable=True, noSurfaceShader=True, empty=True)) == (None, None)
    print('PASS disjoint atlas, overlapped and instanced UV rejection')


if __name__ == '__main__':
    if sys.argv[1:] != ['--worker']:
        with tempfile.TemporaryDirectory(prefix='rp-uvmesh-') as folder:
            result = subprocess.run(
                [sys.executable, '-s', '-B', str(Path(__file__).resolve()), '--worker'],
                cwd=folder, env=dict(os.environ, MAYA_APP_DIR=folder,
                                     MAYA_SKIP_USERSETUP_PY='1', MAYA_DISABLE_CIP='1'),
            )
        sys.exit(result.returncode)
    sys.path.insert(0, str(ROOT / 'scripts'))
    import maya.standalone
    maya.standalone.initialize(name='python')
    try:
        check()
    finally:
        maya.standalone.uninitialize()
