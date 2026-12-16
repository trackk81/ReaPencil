"""mayapy -s -B tests/maya_material_switch.py (Maya 2025 and MtoA)."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import MagicMock, patch


SWITCH = """
shader BranchSelect(float Enabled = 1, output float Weight = 0, output float HitValue = 0)
{
    Weight = Enabled;
    HitValue = u;
}
"""


def check():
    from maya import cmds
    cmds.loadPlugin('mtoa', quiet=True)
    from mtoa.osl import OSLSceneModel
    from reatoon import osl_bake, osl_gpu, toon_viewport as tv

    control = cmds.createNode('network')
    cmds.addAttr(control, longName='Enabled', attributeType='float', defaultValue=1.)
    gate = cmds.createNode('condition')
    cmds.setAttr(gate + '.secondTerm', 1.)
    cmds.setAttr(gate + '.colorIfTrueR', 1.)
    cmds.setAttr(gate + '.colorIfFalseR', 0.)
    cmds.connectAttr(control + '.Enabled', gate + '.firstTerm')
    osl = cmds.createNode('aiOslShader')
    cmds.setAttr(osl + '.code', SWITCH, type='string')
    model = OSLSceneModel(SWITCH, osl)
    assert model.compileState, model.compilationErrors
    cmds.connectAttr(control + '.Enabled', osl + '.Enabled')

    inactive = cmds.createNode('aiStandardSurface')
    active = cmds.createNode('aiStandardSurface')
    cmds.setAttr(active + '.emission', 1.)
    cmds.setAttr(inactive + '.emission', 0.)
    top = active
    for signal in (None, gate + '.outColorR', osl + '.Weight', control + '.Enabled') * 7:
        mix = cmds.createNode('aiMixShader')
        cmds.connectAttr(inactive + '.outColor', mix + '.shader1')
        cmds.connectAttr(top + '.outColor', mix + '.shader2')
        if signal:
            cmds.connectAttr(signal, mix + '.mix')
        else:
            cmds.setAttr(mix + '.mix', 1.)
        top = mix
    sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
    cmds.connectAttr(top + '.outColor', sg + '.surfaceShader')

    with patch.object(tv, '_library', MagicMock()), patch.object(tv, 'rtx_enabled', return_value=True), \
            patch.object(osl_bake, 'run', side_effect=AssertionError('unexpected bake')), \
            patch.object(tv, '_upload_texture_array', side_effect=AssertionError('unexpected upload')), \
            patch.object(tv, '_extract_standard_surface', wraps=tv._extract_standard_surface) as sample:
        tv._register_sg_upstream(sg)
        try:
            assert 'Enabled' in tv._osl_drag_drivers[sg][control]
            for value, expected in ((1., active), (0., inactive), (1., active)):
                cmds.setAttr(control + '.Enabled', value)
                sample.reset_mock()
                assert tv.extract_shading_engine(sg)['source_node'] == expected
                assert [call.args[0] for call in sample.call_args_list] == [expected]
            assert osl_gpu.mix_value(osl, 'HitValue') is None

            # No endpoint folding for spatial masks, fractional values or add mode.
            knob = cmds.createNode('network')
            cmds.addAttr(knob, longName='Weight', attributeType='float', defaultValue=.25)
            cmds.connectAttr(knob + '.Weight', top + '.mix', force=True)
            assert abs(tv.extract_shading_engine(sg)['emission_weight'] - .25) < 1e-6
            cmds.setAttr(knob + '.Weight', 1.)
            cmds.setAttr(top + '.mode', 1)
            assert tv._mix_switch_chain(top) == (top, None)
            cmds.setAttr(top + '.mode', 0)
            sampler = cmds.createNode('samplerInfo')
            for port, flag in (('facingRatio', 2048), ('flippedNormal', 65536)):
                cmds.connectAttr(sampler + '.' + port, top + '.mix', force=True)
                assert tv._mix_switch_chain(top) == (top, None)
                spec = tv.extract_shading_engine(sg)
                row = spec['rtx_proj_layers'][-1]
                assert row[6] & flag and row[4] == -1
            cmds.connectAttr(sampler + '.facingRatio', gate + '.firstTerm', force=True)
            cmds.connectAttr(gate + '.outColorR', top + '.mix', force=True)
            assert tv._mix_switch_chain(top) == (top, None)

            # Guard malformed graphs without authoring a Maya cycle.
            def cyclic(node, attr):
                return (node, 'outColor') if attr.startswith('shader') else (None, None)
            with patch.object(tv, '_source_node', side_effect=cyclic), patch.object(tv, '_get_float', return_value=0.):
                assert tv._mix_switch_chain(top) == (None, None)
        finally:
            tv._remove_callbacks(tv._node_callbacks)
    print('PASS deep material switches, independent OSL outputs, DG drivers, lazy hit masks and cycle guard')


if __name__ == '__main__':
    if sys.argv[1:] != ['--worker']:
        with tempfile.TemporaryDirectory(prefix='rea-switch-') as tmp:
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
