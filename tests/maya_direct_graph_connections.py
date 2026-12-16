"""mayapy -s -B tests/maya_direct_graph_connections.py

Build small Maya networks with actual nested plugs. Verify that the compiler
retains child programs, output channels and edits without texture generation.
"""
from contextlib import ExitStack
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


def target(row):
    return ((row[6] >> 8) & 7) | ((row[6] >> 4) & 8)


def check():
    from maya import cmds
    from reatoon import toon_viewport as tv, direct_settings
    cmds.loadPlugin('mtoa', quiet=True)
    cmds.optionVar(intValue=('reaPencilAllowLegacyTextureBake', 0))

    def compile_output(node, port, dst=1):
        rows = tv._gpu_chain(node, port, dst, None)
        assert rows, (node, port)
        assert [target(r) for r in rows if target(r)] == [dst], rows
        assert all(r[3:6] == (-1, -1, -1) for r in rows)
        return rows

    def headers(rows, kind):
        return [i for i,r in enumerate(rows) if r[6] >> 24 == 32 and r[6] & 127 == kind]

    def ramp():
        n = cmds.createNode('ramp')
        cmds.setAttr(n+'.colorEntryList[0].position', .85)
        cmds.setAttr(n+'.colorEntryList[1].position', .15)
        return n

    with ExitStack() as guards:
        guards.enter_context(patch.object(tv, '_library', MagicMock()))
        guards.enter_context(patch.object(tv, 'rtx_enabled', return_value=True))
        for obj, method in ((tv, '_live_texture'), (cmds, 'colorAtPoint'), (tv, '_upload_texture_array'),
                            (tv, '_universal_sample_shading_node'), (direct_settings, 'unsupported')):
            guards.enter_context(patch.object(obj, method, side_effect=AssertionError(method)))

        # Two live children on an unsorted color ramp, itself a layered alpha.
        child = cmds.createNode('checker')
        n = ramp()
        remap = cmds.createNode('remapValue')
        cmds.connectAttr(child+'.outAlpha', remap+'.inputValue')
        cmds.connectAttr(child+'.outColor', n+'.colorEntryList[0].color')
        cmds.connectAttr(remap+'.outColor', n+'.colorEntryList[1].color')
        layered = cmds.createNode('layeredTexture')
        cmds.connectAttr(n+'.outAlpha', layered+'.inputs[0].alpha')
        seq = compile_output(layered, 'outColor')
        i, = headers(seq, 1)
        assert seq[i][6] & 2048 and seq[i][2] == 2 and seq[i][6] >> 20 & 7 == 4
        assert [r[6] & 7 for r in seq[i+3:i+5]] == [2, 1]
        assert len(headers(seq, 2)) == 2 and len(headers(seq, 9)) == 1
        assert len(headers(seq, 18)) == 1
        cmds.setAttr(child+'.contrast', .37)
        assert seq != compile_output(layered, 'outColor')
        cmds.setAttr(n+'.colorEntryList[0].position', .05)
        changed = compile_output(layered, 'outColor')
        assert [r[6] & 7 for r in changed[i+3:i+5]] == [1, 2]

        # A remap input used downstream is pre-remap color, unlike outColor.
        hsv = cmds.createNode('remapHsv')
        cmds.connectAttr(child+'.outColor', hsv+'.color')
        for swizzle, ch in enumerate('RGB', 1):
            tapped = compile_output(hsv, 'color'+ch, 13)
            assert headers(tapped, 26) and not headers(tapped, 11)
            assert tapped[-1][6] >> 20 & 7 == swizzle
            assert headers(compile_output(hsv, 'outColor'+ch), 11)

        # U and V ramp masks wired to scalar children of multiplyDivide.
        mult = cmds.createNode('multiplyDivide')
        u, v = ramp(), ramp()
        cmds.connectAttr(u+'.outColorR', mult+'.input1X')
        cmds.connectAttr(v+'.outColorR', mult+'.input2X')
        cmds.connectAttr(mult+'.outputX', layered+'.inputs[0].alpha', force=True)
        seq = compile_output(layered, 'outColor')
        assert len(headers(seq, 1)) == 2 and len(headers(seq, 14)) == 1
        assert sum(r[6] >> 24 == 14 for r in seq) == 3
        assert headers(seq, 18) and all(seq[i][6] >> 20 & 7 == 1 for i in headers(seq, 1))
        assert len(headers(compile_output(mult, 'output'), 27)) == 2
        cmds.setAttr(v+'.colorEntryList[1].position', .25)
        assert seq != compile_output(layered, 'outColor')

        # One alpha replicated over three reverse inputs takes one sample.
        rev = cmds.createNode('reverse')
        for ch in 'XYZ':
            cmds.connectAttr(child+'.outAlpha', rev+'.input'+ch)
        seq = compile_output(rev, 'output', 13)
        assert len(headers(seq, 2)) == 1 and seq[-1][6] >> 24 == 2
        facing = cmds.createNode('samplerInfo')
        f = ramp()
        cmds.connectAttr(facing+'.facingRatio', f+'.vCoord')
        seq = compile_output(f, 'outAlpha', 12)
        assert seq[0][6] >> 24 == 9 and seq[0][6] & 2049 == 2049
        assert seq[1][6] >> 20 & 7 == 4 and seq[1][0][6] == 1
        assert tv._ray_program(seq)
        for kind in ('aiNoise', 'aiCellNoise'):
            seq = compile_output(cmds.createNode(kind), 'outColorR', 14)
            assert seq[0][6] >> 24 == 9 and seq[0][6] & 32768
            assert seq[1][6] >> 20 & 7 == 1
        # The shader-specific consumers must preserve graph offsets even
        # when a variable-sized color program precedes a ray query.
        lambert = cmds.createNode('lambert')
        cmds.connectAttr(f+'.outColor', lambert+'.transparency')
        cmds.connectAttr(layered+'.outColor', lambert+'.color')
        spec = tv._extract_maya_standard_shader(lambert, 'lambert')
        tag = spec['opacity_tex_id']
        assert tag & 0x60000000 == 0x60000000
        start = tag & 0x1fffffff
        assert start and spec['rtx_proj_layers'][start][6] & 2049 == 2049
        assert any(target(r) == 13 for r in spec['rtx_proj_layers'][start:])

        surface = cmds.createNode('surfaceShader')
        cmds.connectAttr(hsv+'.outColor', surface+'.outColor')
        spec = tv._extract_maya_standard_shader(surface, 'surfaceShader')
        assert any(target(r) == 7 for r in spec['rtx_proj_layers'])
        assert spec['highlight_tex_id'] == -1
        arn = cmds.createNode('aiStandardSurface')
        bump = cmds.createNode('aiBump2d')
        cmds.connectAttr(layered+'.outAlpha', bump+'.bumpMap')
        cmds.connectAttr(bump+'.outValue', arn+'.normalCamera')
        cmds.connectAttr(f+'.outAlpha', arn+'.transmission')
        for height in (.05, -.03):
            cmds.setAttr(bump+'.bumpHeight', height)
            spec = tv._extract_standard_surface(arn)
            rows = spec['rtx_proj_layers']
            assert spec['normal_tex_id'] == -1
            assert rows[spec['pbr_trans_proj_local_idx']][6] & 2049 == 2049
            i, = [i for i,r in enumerate(rows) if r[6] >> 24 == 36]
            assert abs(rows[i][2]-height) < 1.e-6
            assert any(target(r) == 14 for r in rows[i+1:])
        # Light ramps transmit explicit controls and knots, never sampled UVs.
        with patch.object(tv, '_live_texture', return_value=13) as upload:
            assert tv._gobo_ramp(u, 'gobo', 1., 1., (0., 0.), 0.) == 0x2000000d
            table = upload.call_args.args[1]
            assert table.shape == (1, 13, 4)
            assert abs(table[0,11,0]-.15) < 1.e-6
    print('PASS connected knots, nested UV masks, remap taps, scalar channels, facing, noise, bump and gobo')


if __name__ == '__main__':
    private = tempfile.mkdtemp(prefix='rp-connections-', dir=os.environ.get('RP_TEST_ROOT'))
    os.environ.update(MAYA_APP_DIR=private, MAYA_SKIP_USERSETUP_PY='1', MAYA_DISABLE_CIP='1')
    from maya import standalone
    standalone.initialize(name='python')
    try:
        check()
    finally:
        standalone.uninitialize()

