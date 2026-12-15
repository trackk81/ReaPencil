"""Maya 2025 mayapy smoke tests for the material bridge shared by Preview and Live."""
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import maya.standalone
maya.standalone.initialize(name='python')
from maya import cmds
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import arnold_math, toon_viewport as vp


def assign(shader, output='outColor', destination='surfaceShader'):
    sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
    cmds.connectAttr(shader+'.'+output, sg+'.'+destination)
    return sg


def compile_sg(sg):
    spec = vp.extract_shading_engine(sg, include_maya_standard=True)
    assert spec is not None, sg
    assert vp._push_bucket_to_cpp(sg, spec, ''), sg
    return spec


def surfaces():
    tested = []
    for nt in sorted(cmds.listNodeTypes('shader/surface')):
        if not nt.startswith('ai') and nt not in vp._MAYA_SURFACES:
            continue  # Site-specific plugins.
        node = cmds.createNode(nt)
        sg = assign(node)
        if nt in ('aiMaterialXShader', 'aiAxfShader'):
            assert vp.extract_shading_engine(sg, include_maya_standard=True) is None
            continue  # External data required, covered in maya_arnold_materials.
        if nt == 'aiMixShader':
            for attr in ('shader1', 'shader2'):
                cmds.connectAttr(cmds.createNode('aiFlat')+'.outColor', node+'.'+attr)
        elif nt == 'aiLayerShader':
            cmds.connectAttr(cmds.createNode('aiStandardSurface')+'.outColor', node+'.input1')
        elif nt == 'layeredShader':
            cmds.setAttr(node+'.inputs[5].color', .2, .4, .6, type='float3')
            cmds.setAttr(node+'.inputs[5].transparency', 0., 0., 0., type='float3')
            cmds.setAttr(node+'.inputs[0].color', .7, .8, .9, type='float3')
            cmds.setAttr(node+'.inputs[0].transparency', .7, .7, .7, type='float3')
        elif nt == 'openPBRSurface':
            cmds.setAttr(node+'.baseWeight', .6)
            cmds.setAttr(node+'.baseMetalness', .3)
            cmds.setAttr(node+'.geometryOpacity', .45)
        elif nt == 'anisotropic':
            cmds.setAttr(node+'.transparency', .8, .8, .8, type='float3')
        spec = compile_sg(sg)
        if nt == 'openPBRSurface':
            np.testing.assert_allclose([spec['base_weight'], spec['pbr_metalness'],
                                        spec['pbr_scalar_opacity']], [.6, .3, .45])
        elif nt == 'layeredShader':
            layer = spec['rtx_proj_layers'][-1]
            np.testing.assert_allclose(layer[1], [.7, .8, .9])
            np.testing.assert_allclose(layer[2], .3)
            vp._active_sgs.add(sg)
            vp._register_sg_upstream(sg)
            cmds.setAttr(node+'.inputs[0].colorB', .25)
            assert vp._patch_material_channels(sg, spec, None)
            np.testing.assert_allclose(spec['rtx_proj_layers'][-1][1], [.7, .8, .25])
            assert vp._spec_sig(spec) == vp._spec_sig(compile_sg(sg))
        elif nt == 'rampShader':
            assert spec['base_ramp_id'] >= 0 and spec['spec_ramp_id'] >= 0
        elif nt == 'anisotropic':
            assert spec['spec_anisotropy'] > 0
            np.testing.assert_allclose(spec['pbr_scalar_opacity'], .2)
        elif nt == 'lambert':
            assert vp.extract_shading_engine(sg, include_maya_standard=False) is None
        tested.append(nt)
    print('PASS surface extraction', len(tested), tested, flush=True)
    for nt in ('lightFog', 'envFog', 'particleCloud', 'volumeFog', 'volumeShader', 'aiStandardVolume'):
        node = cmds.createNode(nt)
        spec = compile_sg(assign(node, destination='volumeShader'))
        assert spec['source_kind'] == nt and spec['pbr_thin_walled'] == 2, nt
    print('PASS procedural volumes', flush=True)


def color_controls():
    # The production asset shares one network node between differently colored
    # cards. All colors must resolve independently during the same sync.
    node = cmds.createNode('network')
    controls = {'base': (.87, .86, .83), 'blue': (.28, .48, .65), 'highlight': (1., 1., .647)}
    vp._in_sync_eval = True
    try:
        with patch.object(vp, '_universal_sample_shading_node', side_effect=AssertionError):
            for attr, color in controls.items():
                cmds.addAttr(node, longName=attr, attributeType='float3', usedAsColor=True)
                for ch in 'RGB':
                    cmds.addAttr(node, longName=attr+ch, attributeType='float', parent=attr)
                cmds.setAttr(node+'.'+attr, *color, type='float3')
                mat = cmds.createNode('aiStandardSurface')
                cmds.connectAttr(node+'.'+attr, mat+'.baseColor')
                cmds.connectAttr(node+'.'+attr, mat+'.emissionColor')
                cmds.setAttr(mat+'.emission', .6)
                sg = assign(mat)
                spec = compile_sg(sg)
                np.testing.assert_allclose(spec['base_color'], color)
                np.testing.assert_allclose(spec['emission_color'], color)
            vp._active_sgs.add(sg)
            vp._register_sg_upstream(sg)
            cmds.setAttr(node+'.highlightB', .15)
            vp._sync_eval_cache.clear()
            assert sg in vp._dirty_sgs and vp._patch_material_channels(sg, spec, None)
            np.testing.assert_allclose(spec['base_color'], [1., 1., .15])
            assert vp._spec_sig(spec) == vp._spec_sig(compile_sg(sg))
    finally:
        vp._in_sync_eval = False
        vp._sync_eval_cache.clear()
        vp._sync_dep_cache.clear()
    print('PASS independent network colors and live updates', flush=True)


def utilities():
    for nt in arnold_math.INPUTS:
        node = cmds.createNode(nt)
        color, pixels, sig = vp._evaluate_color_source(node)
        assert np.isfinite(color).all() and pixels is None and sig[0] == nt, (nt, color)
    node = cmds.createNode('aiPow')
    cmds.setAttr(node+'.base', .2, .5, 2., type='float3')
    cmds.setAttr(node+'.exponent', 2., 2., 2., type='float3')
    np.testing.assert_allclose(vp._evaluate_color_source(node)[0], [.04, .25, 4.])
    checker = cmds.createNode('aiCheckerboard')
    cmds.connectAttr(checker+'.outColor', node+'.base')
    pixels = vp._evaluate_color_source(node)[1]
    assert pixels is not None and np.ptp(pixels[..., 0]) > .9
    assert compile_sg(assign(node))['highlight_tex_id'] >= 0
    ctrl = cmds.createNode('aiColorConvert')
    cmds.setAttr(ctrl+'.input', 0., 1., 0., type='float3')
    cmds.setAttr(ctrl+'.to', 1)
    np.testing.assert_allclose(vp._evaluate_color_source(ctrl)[0], [1./3., 1., 1.])
    cvt = cmds.createNode('aiCompare')
    cmds.setAttr(cvt+'.input1', .3)
    cmds.setAttr(cvt+'.input2', .6)
    for index, expected in enumerate((0., 1., 1., 0., 1., 0.)):
        cmds.setAttr(cvt+'.test', index)
        assert vp._evaluate_color_source(cvt)[0] == (expected,)*3
    uv = cmds.createNode('aiUvTransform')
    cmds.connectAttr(checker+'.outColor', uv+'.passthrough')
    cmds.setAttr(uv+'.flipV', True)
    np.testing.assert_allclose(vp._evaluate_color_source(uv)[1], pixels[::-1])
    maya_checker = cmds.createNode('checker')
    assert compile_sg(assign(maya_checker))['highlight_tex_id'] >= 0
    rgb = vp._evaluate_color_source(maya_checker, out_plug='outColor')[1]
    alpha = vp._evaluate_color_source(maya_checker, out_plug='outAlpha')[1]
    assert np.ptp(rgb[..., 0]) > .9
    if alpha is not None:
        np.testing.assert_array_equal(alpha[..., 0], alpha[..., 3])
    md = cmds.createNode('multiplyDivide')
    cmds.setAttr(md+'.input1', .1, .2, .3, type='float3')
    rev = cmds.createNode('reverse')
    cmds.connectAttr(md+'.outputY', rev+'.inputZ')
    np.testing.assert_allclose(vp._evaluate_color_source(rev)[0], [1., 1., .8])
    cmds.setAttr(rev+'.inputX', .4)
    np.testing.assert_allclose(vp._evaluate_color_source(rev)[0], [.6, 1., .8])
    color = cmds.createNode('aiFloatToRgba')
    cmds.setAttr(color+'.a', .42)
    np.testing.assert_allclose(vp._evaluate_color_source(color, out_plug='outAlpha')[0], [.42]*3)
    state = cmds.createNode('aiStateVector')
    dot = cmds.createNode('aiDot')
    cmds.connectAttr(state+'.N', dot+'.input1')
    assert vp._extract_world_proj_chain(dot)['dyn_flags'] == 131072
    noise = cmds.createNode('aiCellNoise')
    cmds.setAttr(noise+'.octaves', 4)
    assert np.isfinite(vp._evaluate_color_source(noise)[1]).all()
    print('PASS utility and texture extraction', flush=True)


try:
    cmds.loadPlugin('mtoa', quiet=True)
    vp.rtx_enabled = lambda: True
    vp._library = MagicMock()
    surfaces()
    color_controls()
    utilities()
finally:
    vp._remove_callbacks(vp._node_callbacks)
    maya.standalone.uninitialize()
