"""mayapy -s -B tests/maya_osl_graph_inputs.py

Exercise the Maya DG, OSL compiler and native Live packets in an isolated
process. No scene files, viewer window or rendered maps are needed.
"""
from contextlib import ExitStack
import ctypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from maya_dynamic_materials import verify_packet
from maya_osl_gpu import unpack

ROOT = Path(__file__).resolve().parents[1]
SHADER = """
shader ReaGraphTest(color Pigment = 0, float Strength = 1,
                    output color Paint = 0) {
    Paint = Pigment * Strength + Dx(Pigment) + Dy(Pigment);
}
"""


def run(folder):
    from maya import cmds
    import maya.OpenMayaRender as omr
    from reatoon import direct_settings, osl_bake, osl_gpu, osl_preview, toon_viewport as vp

    cmds.loadPlugin('mtoa', quiet=True)
    import mtoa.core
    from mtoa.osl import OSLSceneModel
    mtoa.core.createOptions()
    dll = ROOT/'plug-ins/2025/reaPencilToon.mll'
    vp._plugin = cmds.loadPlugin(str(dll), quiet=True)[0]
    lib = vp._library = ctypes.CDLL(str(dll))
    vp._bind_abi(lib)
    lib.rp_toon_shader_progress(0)
    lib.rp_toon_set_shader(str(ROOT/'scripts/reatoon/shaders/ai_toon_surface.ogsfx').encode())
    lib.rp_toon_set_enabled(1)
    vp._apply_rtx_options()
    send = ctypes.PyDLL(str(dll)).rp_live
    send.argtypes = [ctypes.c_wchar_p, ctypes.c_char_p, ctypes.c_char_p,
                     ctypes.c_int, ctypes.c_int, ctypes.c_double]
    send.restype = ctypes.c_char_p

    def bridge(phase, index):
        error = send(folder, b'', b'|persp|perspShape', phase, index, 1.)
        assert not error, error

    def texture(kind):
        node = cmds.createNode(kind)
        place = cmds.createNode('place2dTexture')
        cmds.connectAttr(place+'.outUV', node+'.uvCoord')
        cmds.connectAttr(place+'.outUvFilterSize', node+'.uvFilterSize')
        return node, place

    try:
        assert not direct_settings.allow_bake()
        osl = cmds.createNode('aiOslShader')
        cmds.setAttr(osl+'.code', SHADER, type='string')
        model = OSLSceneModel(SHADER, osl)
        assert model.compileState, model.compilationErrors
        flat = cmds.createNode('aiFlat')
        sg = cmds.sets(renderable=True, empty=True, noSurfaceShader=True)
        cmds.connectAttr(osl+'.Paint', flat+'.color')
        cmds.connectAttr(flat+'.outColor', sg+'.surfaceShader')
        mesh = cmds.polyCube(constructionHistory=False)[0]
        cmds.sets(mesh, edit=True, forceElement=sg)

        ramp, place = texture('ramp')
        for i in (0, 1):
            cmds.setAttr(f'{ramp}.colorEntryList[{i}].position', float(i))
            cmds.setAttr(f'{ramp}.colorEntryList[{i}].color', i, 1-i, .25, type='float3')
        mask, mask_place = texture('checker')
        cmds.connectAttr(ramp+'.outColor', osl+'.Pigment')
        cmds.connectAttr(mask+'.outColorG', osl+'.Strength')

        with ExitStack() as ctx:
            ctx.enter_context(patch.object(vp, '_live_owner', SimpleNamespace(changed=False)))
            guards = [ctx.enter_context(patch.object(owner, name, side_effect=AssertionError(name)))
                      for owner, name in ((osl_bake, 'run'), (osl_preview, '_native'),
                                          (vp, '_universal_sample_shading_node'),
                                          (omr.MRenderUtil, 'sampleShadingNetwork'))]
            revision = 0

            def capture(split=False):
                nonlocal revision
                if revision:
                    assert sg in vp._dirty_sgs, (revision, vp._dirty_sgs)
                vp.sync(force=revision == 0)
                bridge(10 if revision else 0, revision)
                specs = osl_gpu.current_specs()
                slots = {vp._sg_bucket_indices(key)[0]: spec.get('rtx_proj_layers', ())
                         for key, spec in specs.items()}
                _, raw = verify_packet(Path(folder)/f'look{revision}', slots)
                revision += 1
                layers = specs[sg]['rtx_proj_layers']
                flags = [row[6] for row in layers]
                ops = [flag >> 24 for flag in flags]
                assert ops.count(36) == 1 and ops.count(37) == 2, ops
                rgb, strength = [f for f in flags if f >> 24 == 37]
                assert (rgb & 48) == 48 and (strength & 48) == 0, flags
                # All four values are live just before the first multiply.
                regs = {rgb & 15, (rgb >> 12) & 15, (rgb >> 16) & 15, strength & 15}
                assert len(regs) == 4
                assert any(f >> 24 == 32 and (f >> 20) & 7 == 2 for f in flags)
                header = ops.index(30)
                if split:
                    patches = [row[0][0] for row in layers if row[6] >> 24 == 32 and row[6] & 127 == 27]
                    assert patches == [0, 2], patches
                bytecode = unpack(layers[header:])
                # Input loads are now direct register writes from the material
                # interpreter. No arithmetic opcode can index a separate array.
                assert not any(x[0] == 98 for x in bytecode)
                assert set(bytecode[0][2:4]) == {rgb & 15, strength & 15}
                assert bytecode[-1][0] == 105  # aiFlat emission
                assert vp._next_tex_id == 0 and not direct_settings._warnings
                return raw

            def edit(attr, value, original):
                old = cmds.getAttr(attr)
                cmds.setAttr(attr, value)
                assert capture() != original, attr
                cmds.setAttr(attr, old)
                assert capture() == original, attr

            # These nodes have no non-OSL route to a material.
            initial = capture()
            for node in (ramp, place, mask, mask_place):
                assert sg in vp._node_to_sgs.get(node, ()), node
            edit(ramp+'.colorEntryList[1].colorR', .375, initial)
            edit(place+'.repeatU', 2., initial)
            edit(mask_place+'.offsetV', .25, initial)

            # Change the size of the program, then restore identical bytes.
            knot = ramp+'.colorEntryList[2]'
            cmds.setAttr(knot+'.position', .4)
            cmds.setAttr(knot+'.color', 1., .25, .75, type='float3')
            assert len(capture()) == len(initial) + 112
            cmds.removeMultiInstance(knot, b=True)
            assert capture() == initial

            # Rewire to a separate nested graph after the initial scan. The
            # placement and arithmetic controls must now own live callbacks.
            other, other_place = texture('checker')
            multiply = cmds.createNode('multiplyDivide')
            cmds.connectAttr(other+'.outColor', multiply+'.input1')
            cmds.connectAttr(multiply+'.output', osl+'.Pigment', force=True)
            changed = capture()
            assert changed != initial
            for node in (other, other_place, multiply):
                assert sg in vp._node_to_sgs.get(node, ()), node
            assert sg not in vp._node_to_sgs.get(place, ())
            edit(multiply+'.input2X', .5, changed)
            edit(other_place+'.repeatV', 4., changed)
            cmds.connectAttr(ramp+'.outColor', osl+'.Pigment', force=True)
            assert capture() == initial
            assert sg not in vp._node_to_sgs.get(other_place, ())
            # Individual child connections must not overwrite the unlinked G.
            cmds.disconnectAttr(ramp+'.outColor', osl+'.Pigment')
            cmds.connectAttr(ramp+'.outColorB', osl+'.PigmentR')
            cmds.setAttr(osl+'.PigmentG', .25)
            cmds.connectAttr(mask+'.outColorR', osl+'.PigmentB')
            split = capture(split=True)
            assert split != initial
            cmds.setAttr(osl+'.PigmentG', .5)
            assert split != capture(split=True)
            cmds.disconnectAttr(ramp+'.outColorB', osl+'.PigmentR')
            cmds.disconnectAttr(mask+'.outColorR', osl+'.PigmentB')
            cmds.connectAttr(ramp+'.outColor', osl+'.Pigment')
            assert capture() == initial
            # A layered color is one graph result at the OSL boundary.
            combined = cmds.createNode('layeredTexture')
            second, _ = texture('ramp')
            for j, src in enumerate((ramp, second)):
                cmds.connectAttr(src+'.outColor', f'{combined}.inputs[{j}].color')
            cmds.setAttr(combined+'.inputs[0].alpha', .55)
            cmds.connectAttr(combined+'.outColor', osl+'.Pigment', force=True)
            layered = capture()
            assert layered != initial
            edit(combined+'.inputs[0].alpha', .2, layered)
            # Bypass the OSL entirely with the same two ramps.
            surface = cmds.createNode('aiStandardSurface')
            cmds.connectAttr(combined+'.outColor', surface+'.baseColor')
            cmds.connectAttr(surface+'.outColor', sg+'.surfaceShader', force=True)
            vp.sync()
            direct = osl_gpu.current_specs()[sg]['rtx_proj_layers']
            assert sum(row[6] >> 24 == 32 and (row[6] & 127) == 1 for row in direct) == 2
            assert all(row[6] >> 24 not in (30, 31, 37) for row in direct)
            print('PASS two ramps via layeredTexture: 1 color graph plus strength, 0 OSL reads for direct baseColor')

            # Cross both the old input limit and the per-block instruction
            # count on a single OSL node. Reuse the actual native Live bridge.
            many = cmds.createNode('aiOslShader')
            names = ['C%d' % i for i in range(128)]
            args = ','.join('color ' + key + '=0' for key in names)
            code = 'shader Many(' + args + ',output color Dye=0){Dye=(' + '+'.join(names) + ')/128.0;}'
            cmds.setAttr(many+'.code', code, type='string')
            model = OSLSceneModel(code, many)
            assert model.compileState, model.compilationErrors
            ramps = []
            for i, name in enumerate(names):
                source = cmds.createNode('ramp')
                ramps.append(source)
                cmds.setAttr(source+'.colorEntryList[0].color', i/128., .3, .2, type='float3')
                cmds.connectAttr(source+'.outColor', many+'.'+name)
            cmds.connectAttr(many+'.Dye', flat+'.color', force=True)
            cmds.connectAttr(flat+'.outColor', sg+'.surfaceShader', force=True)

            def stress(count):
                nonlocal revision
                assert sg in vp._dirty_sgs
                vp.sync()
                bridge(10, revision)
                specs = osl_gpu.current_specs()
                slots = {vp._sg_bucket_indices(key)[0]: spec.get('rtx_proj_layers', ())
                         for key, spec in specs.items()}
                _, raw = verify_packet(Path(folder)/f'look{revision}', slots)
                revision += 1
                rows = specs[sg]['rtx_proj_layers']
                assert sum(r[6] >> 24 == 37 for r in rows) == count
                assert vp._next_tex_id == 0 and not direct_settings._warnings
                return raw

            full = stress(128)
            field = ramps[-1]+'.colorEntryList[0].colorR'
            old = cmds.getAttr(field)
            with patch.object(osl_gpu, '_program', side_effect=AssertionError('unnecessary full recompile')):
                cmds.setAttr(field, .17)
                assert stress(128) != full
                cmds.setAttr(field, old)
                assert stress(128) == full
            for name in names[8:]:
                cmds.connectAttr(ramps[0]+'.outColor', many+'.'+name, force=True)
            compact = stress(8)
            cmds.connectAttr(ramps[8]+'.outColor', many+'.'+names[8], force=True)
            assert len(compact) < len(stress(9)) < len(full)
            for i in range(9, len(names)):
                cmds.connectAttr(ramps[i]+'.outColor', many+'.'+names[i], force=True)
            assert stress(128) == full
            print('PASS dynamic OSL graph 128 -> 8 -> 9 -> 128, last source, incremental edits')
            for guard in guards:
                guard.assert_not_called()
            print('PASS Maya graph inputs, derivatives, Live packets and rewires', revision)
    finally:
        bridge(3, 0)
        vp.unregister()


if __name__ == '__main__':
    if len(sys.argv) == 1:
        # Maya keeps its log open until the worker exits.
        with tempfile.TemporaryDirectory(prefix='rp-graph-') as tmp:
            env = dict(os.environ, MAYA_APP_DIR=tmp, MAYA_SKIP_USERSETUP_PY='1',
                       MAYA_DISABLE_CIP='1', MAYA_VP2_DEVICE_OVERRIDE='VirtualDeviceGLCore',
                       PYTHONPATH=str(ROOT/'scripts'))
            sys.exit(subprocess.call([sys.executable, '-s', '-B', str(Path(__file__).resolve()),
                                      '--worker'], env=env, cwd=tmp))
    assert sys.argv[1:] == ['--worker']
    sys.path.insert(0, str(ROOT/'scripts'))
    import maya.standalone
    maya.standalone.initialize(name='python')
    try:
        with tempfile.TemporaryDirectory(prefix='rp-look-') as folder:
            run(folder)
    finally:
        maya.standalone.uninitialize()
