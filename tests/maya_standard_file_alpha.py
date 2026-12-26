"""Run with Maya 2025 mayapy. Exercise DG connections and the linear RGBA cache."""
import sys
from pathlib import Path
from unittest.mock import patch

import maya.standalone
import numpy as np

maya.standalone.initialize(name='python')
from maya import cmds
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import toon_viewport as vp


def check():
    cmds.loadPlugin('mtoa', quiet=True)
    f = cmds.createNode('file')
    cmds.setAttr(f+'.fileTextureName', 'alpha-test.png', type='string')
    source = np.array([[[.5, .4, .2, 1.], [.5, .4, .2, .25], [.5, .4, .2, 0.]]], np.float32)
    source.flags.writeable = False
    masks = []

    def upload(mask, key):
        masks.append(mask.copy())
        return 7

    with patch.object(vp, '_read_image_path_rgba', return_value=source), \
            patch.object(vp, '_upload_mask_r8_array', side_effect=upload):
        for kind in ('aiStandardSurface', 'standardSurface'):
            mat = cmds.createNode(kind)
            cmds.connectAttr(f+'.outTransparency', mat+'.opacity')
            for gain, offset, invert in [(1, 0, False), (.6, .2, False), (1, 0, True)]:
                cmds.setAttr(f+'.alphaGain', gain)
                cmds.setAttr(f+'.alphaOffset', offset)
                cmds.setAttr(f+'.invert', invert)
                assert vp._opacity_channel(mat, str)[:2] == (7, 1)
                alpha = source[..., 3] * gain + offset
                np.testing.assert_allclose(masks[-1], 1-alpha if invert else alpha, atol=2e-6)
            cmds.setAttr(f+'.invert', False)
            cmds.connectAttr(f+'.outColor', mat+'.opacity', force=True)
            vp._opacity_channel(mat, str)
            np.testing.assert_allclose(masks[-1], .5)

        original = vp._evaluate_color_source(f, out_plug='outColor')
        assert len(original[2]) == 4
        vp._tex_cache[('tex2d', original[2])] = (22, 1)
        assert vp._resident_file_texture(f) == 22
        for ev in (1., 2., -.5, 1.5, 0.):
            cmds.setAttr(f+'.exposure', ev)
            _, image, key = vp._evaluate_color_source(f, out_plug='outColor')
            np.testing.assert_allclose(image[..., :3], source[..., :3] * (2**ev))
            np.testing.assert_array_equal(image[..., 3], source[..., 3])
            assert (key == original[2]) == (ev == 0)
            assert vp._resident_file_texture(f) == (-1 if ev else 22)

        cmds.connectAttr(f+'.outTransparency', mat+'.opacity', force=True)
        tiles = {(0, 0): 'alpha-test.1001.png', (1, 0): 'alpha-test.1002.png'}
        with patch.object(vp, '_collect_udim_tiles_in_subgraph', return_value=tiles), \
                patch.object(vp, '_detect_udim_tiles', return_value=tiles), \
                patch.object(vp, '_upload_udim_set', return_value=701):
            count = len(masks)
            assert vp._opacity_channel(mat, str)[:2] == (701, 1)
            assert len(masks) == count + 2
            for mask in masks[count:]:
                np.testing.assert_allclose(mask, source[..., 3], atol=2e-6)
            assert vp._active_udim_tile is None
    print('PASS standard opacity, RGB control, gain/offset/invert, exposure, residency and UDIM')


try:
    check()
finally:
    maya.standalone.uninitialize()
