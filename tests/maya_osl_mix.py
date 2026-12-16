"""Run with mayapy -s -B tests/maya_osl_mix.py (Maya 2025 + MtoA)."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import MagicMock, patch


SWITCH = """
shader ReaMixSwitch(float Strength = 0.2, float Inspect = 0, color Pigment = color(0.8),
                    output color Paint = 0, output float Metal = 0,
                    output color DisplayColour = 0, output float PreviewWeight = 0,
                    output float Stripe = 0)
{
    Paint = color(Strength, 0.25, 0.5);
    Metal = Strength;
    DisplayColour = color(0.6, 0.8, 0.1);
    PreviewWeight = Inspect;
    Stripe = u;
}
"""


def check():
    import numpy as np
    from maya import cmds
    cmds.loadPlugin('mtoa', quiet=True)
    import mtoa.core
    mtoa.core.createOptions()
    from mtoa.osl import OSLSceneModel
    from reatoon import toon_viewport as tv, osl_preview

    # Exercise the CPU branch sampler, including its pending-worker behavior.
    # Legacy CPU and Arnold texture evaluation now requires explicit opt-in.
    cmds.optionVar(intValue=('reaPencilOslBakeCompatibility', 1))
    cmds.optionVar(intValue=('reaPencilOslGpu', 0))
    osl = cmds.createNode('aiOslShader')
    cmds.setAttr(osl + '.code', SWITCH, type='string')
    model = OSLSceneModel(SWITCH, osl)
    assert model.compileState, model.compilationErrors
    ctrl = cmds.createNode('transform')
    for attr, value in (('Strength', .3), ('Inspect', 0.)):
        cmds.addAttr(ctrl, longName=attr, attributeType='float', defaultValue=value)
        cmds.connectAttr(ctrl + '.' + attr, osl + '.' + attr)
    base = cmds.createNode('aiStandardSurface')
    view = cmds.createNode('aiStandardSurface')
    cmds.setAttr(view + '.base', 0.)
    cmds.setAttr(view + '.emission', 1.)
    cmds.connectAttr(osl + '.Paint', base + '.baseColor')
    cmds.connectAttr(osl + '.Metal', base + '.metalness')
    cmds.connectAttr(osl + '.DisplayColour', view + '.emissionColor')
    mix = cmds.createNode('aiMixShader')
    cmds.connectAttr(base + '.outColor', mix + '.shader1')
    cmds.connectAttr(view + '.outColor', mix + '.shader2')
    cmds.connectAttr(osl + '.PreviewWeight', mix + '.mix')
    sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
    cmds.connectAttr(mix + '.outColor', sg + '.surfaceShader')

    # While the worker is busy the first branch should remain visible.
    with patch.object(osl_preview.osl_expression, 'evaluate', return_value=None), \
            patch.object(osl_preview, '_native', return_value=None):
        weight, mask, _ = tv._eval_scalar_input(mix, 'mix', .5)
        assert weight == 0. and mask is None

    with patch.object(tv, '_library', MagicMock()), patch.object(tv, 'rtx_enabled', return_value=True), \
            patch.object(osl_preview, 'sample', wraps=osl_preview.sample) as sample:
        def outputs():
            return [call.args[1] for call in sample.call_args_list]

        tv._register_sg_upstream(sg)
        try:
            spec = tv.extract_shading_engine(sg, include_maya_standard=True)
            assert spec['source_node'] == base and outputs()[0] == 'PreviewWeight'
            assert 'DisplayColour' not in outputs()
            np.testing.assert_allclose([spec['base_color'][0], spec['pbr_metalness']], [.3, .3])

            # Updating a transform control must refresh packed maps and color
            # through the incremental path, without a full scene extraction.
            cmds.setAttr(ctrl + '.Strength', .7)
            assert sg in tv._dirty_sgs_full
            assert tv._patch_material_channels(sg, spec, None)
            np.testing.assert_allclose([spec['base_color'][0], spec['pbr_metalness']], [.7, .7])

            sample.reset_mock()
            cmds.setAttr(ctrl + '.Inspect', 1.)
            assert tv._patch_material_channels(sg, spec, None)
            assert spec['source_node'] == view and outputs()[0] == 'PreviewWeight'
            assert 'DisplayColour' in outputs() and not {'Paint', 'Metal'}.intersection(outputs())
            np.testing.assert_allclose(spec['emission_color'], [.6, .8, .1])
        finally:
            tv._remove_callbacks(tv._node_callbacks)

        # A partial weight or spatial mask still needs both branches.
        cmds.setAttr(ctrl + '.Inspect', .25)
        spec = tv.extract_shading_engine(sg)
        np.testing.assert_allclose(spec['emission_weight'], .25)
        cmds.connectAttr(osl + '.Stripe', mix + '.mix', force=True)
        spec = tv.extract_shading_engine(sg)
        assert spec['source_node'] == mix and spec['base_tex_id'] >= 0
        np.testing.assert_allclose(spec['emission_weight'], .5)

        # A live facing-ratio layer must keep its dynamic DXR path.
        cmds.disconnectAttr(osl + '.Stripe', mix + '.mix')
        sampler = cmds.createNode('samplerInfo')
        cmds.connectAttr(sampler + '.facingRatio', mix + '.mix')
        spec = tv.extract_shading_engine(sg)
        assert spec['source_node'] == mix and spec['rtx_proj_layers']
        cmds.disconnectAttr(sampler + '.facingRatio', mix + '.mix')

        # Preserve the unconnected mix control and single-branch fallback.
        cmds.setAttr(mix + '.mix', .75)
        np.testing.assert_allclose(tv.extract_shading_engine(sg)['emission_weight'], .75)
        cmds.disconnectAttr(view + '.outColor', mix + '.shader2')
        cmds.connectAttr(osl + '.PreviewWeight', mix + '.mix')
        cmds.setAttr(ctrl + '.Inspect', 1.)
        assert tv.extract_shading_engine(sg)['source_node'] == base
        unsupported = cmds.createNode('multiplyDivide')
        cmds.connectAttr(unsupported + '.output', mix + '.shader2')
        assert tv.extract_shading_engine(sg)['source_node'] == base
    print('PASS OSL switch, transform edits, color and metalness, scalar and UV blends')


if __name__ == '__main__':
    if sys.argv[1:] != ['--worker']:
        with tempfile.TemporaryDirectory(prefix='rea-osl-mix-') as tmp:
            result = subprocess.run(
                [sys.executable, '-s', '-B', str(Path(__file__).resolve()), '--worker'],
                cwd=tmp, env=dict(os.environ, MAYA_APP_DIR=tmp, MAYA_SKIP_USERSETUP_PY='1'))
        sys.exit(result.returncode)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
    import maya.standalone
    maya.standalone.initialize(name='python')
    try:
        check()
    finally:
        maya.standalone.uninitialize()
