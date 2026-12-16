"""mayapy -s -B tests/maya_uv_graph.py — direct 2D brush graph regression."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
import os
import sys
import tempfile

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


def run(folder):
    from maya import cmds
    from PySide6.QtGui import QImage
    from reatoon import direct_maps, maya_brush_maps as maps, uv_graph

    rng = np.random.default_rng(1136)
    xy = (rng.integers(0, 256, (4096, 2)) + .5) / 256.
    checked = []

    def compare(node, label, old_ramp=False):
        reference = maps._sample_fast_ramp(node, cmds, 256) if old_ramp else None
        if reference is not None:
            ix, iy = (xy * 256).astype(int).T
            expected = reference[iy, ix]
        else:
            values = cmds.colorAtPoint(node, output='RGB', u=xy[:, 0].tolist(), v=xy[:, 1].tolist())
            expected = np.asarray(values, dtype=np.float32).reshape(-1, 3)
        with patch.object(cmds, 'colorAtPoint', side_effect=AssertionError('Unexpected Maya probe')), \
                patch.object(maps, '_sample', side_effect=AssertionError('Unexpected tile generation')):
            texture = direct_maps.capture(node, cmds)
            assert texture['sampling'] == 'direct', texture
            assert 'pixels' not in texture
            with ThreadPoolExecutor(1) as pool:
                actual = pool.submit(direct_maps.sample, texture, xy).result()
        diff = np.max(np.abs(np.rint(actual * 255) - np.rint(np.clip(expected, 0., 1.) * 255)), axis=1)
        score = (diff == 0.).mean() * 100.
        assert score >= 99., (label, score, diff.max())
        checked.append(score)

    def place(node):
        p = cmds.shadingNode('place2dTexture', asUtility=True)
        cmds.connectAttr(p+'.outUV', node+'.uvCoord')
        cmds.connectAttr(p+'.outUvFilterSize', node+'.uvFilterSize')
        return p

    ramp = cmds.shadingNode('ramp', asTexture=True)
    for i, (pos, color) in enumerate([(0., (.1,.23,.82)), (1., (.81,.26,.04)), (.322,(.5,.2,.72))]):
        attr = ramp + '.colorEntryList[%d]' % i
        cmds.setAttr(attr+'.position', pos)
        cmds.setAttr(attr+'.color', *color, type='double3')
    for kind in range(9):
        cmds.setAttr(ramp+'.type', kind)
        compare(ramp, 'ramp %d' % kind, True)
    cmds.setAttr(ramp+'.type', 1)
    for mode in range(7):
        cmds.setAttr(ramp+'.interpolation', mode)
        compare(ramp, 'interpolation %d' % mode)
    cmds.setAttr(ramp+'.interpolation', 1)
    image = QImage(8, 8, QImage.Format_RGB32)
    for y in range(8):
        for x in range(8):
            image.setPixel(x, y, 0xff000000 | (x*35 << 16) | (y*32 << 8) | 0x80)
    path = str(folder/'source.png')
    assert image.save(path)
    file_node = maps.create_file_texture(path, cmds)
    checker = cmds.shadingNode('checker', asTexture=True)
    for node in (ramp, checker, cmds.shadingNode('bulge', asTexture=True),
                 cmds.shadingNode('grid', asTexture=True), file_node):
        p = cmds.listConnections(node+'.uvCoord', source=True, destination=False)
        p = p[0] if p else place(node)
        compare(node, node+' placed')
        cmds.setAttr(p+'.repeatUV', 2., 3., type='double2')
        compare(node, node+' repeat')
        cmds.setAttr(p+'.offsetU', .27)
        compare(node, node+' offset')
        cmds.setAttr(p+'.rotateUV', 32.)
        compare(node, node+' rotated')
        cmds.setAttr(p+'.rotateUV', 0.)
        cmds.setAttr(p+'.mirrorU', True)
        compare(node, node+' mirror')

    # Compare a connected graph with the same expression over independent
    # DG samples. A controller edit must not mutate an in-flight snapshot.
    blend = cmds.shadingNode('blendColors', asUtility=True)
    cmds.connectAttr(ramp+'.outColor', blend+'.color1')
    cmds.connectAttr(file_node+'.outColor', blend+'.color2')
    cmds.connectAttr(checker+'.outColorR', blend+'.blender')
    rev = cmds.shadingNode('reverse', asUtility=True)
    cmds.connectAttr(blend+'.outputR', rev+'.inputX')
    cmds.connectAttr(blend+'.outputB', rev+'.inputZ')
    cmds.setAttr(rev+'.inputY', .375)
    old = uv_graph.freeze(rev, cmds)
    samples = uv_graph.evaluate(old, xy)
    ref = []
    for node in (ramp, file_node, checker):
        vals = cmds.colorAtPoint(node, output='RGB', u=xy[:, 0].tolist(), v=xy[:, 1].tolist())
        ref.append(np.asarray(vals).reshape(-1, 3))
    expected = 1.-(ref[0]*ref[2][:, :1]+ref[1]*(1.-ref[2][:, :1]))
    expected[:, 1] = .625
    assert np.mean(np.all(np.isclose(samples, expected, atol=1.e-4), axis=1)) >= .99
    cmds.setAttr(checker+'.contrast', .12)
    new = uv_graph.freeze(rev, cmds)
    assert not np.array_equal(samples, uv_graph.evaluate(new, xy))
    np.testing.assert_array_equal(samples, uv_graph.evaluate(old, xy))
    print('PASS UV graph', len(checked), 'x', len(xy), 'probes, minimum', min(checked),
          'percent, plus immutable connected graph')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='rp-uv-', ignore_cleanup_errors=True) as tmp:
        os.environ.update(MAYA_APP_DIR=str(Path(tmp)/'prefs'), MAYA_SKIP_USERSETUP_PY='1',
                          MAYA_DISABLE_CIP='1', MAYA_DISABLE_CER='1')
        from maya import standalone
        standalone.initialize(name='python')
        try:
            run(Path(tmp))
        finally:
            standalone.uninitialize()
