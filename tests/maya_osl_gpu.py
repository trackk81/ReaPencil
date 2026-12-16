"""Verify Maya's OSL graph → RTX instruction upload boundary without a viewer.

Run with mayapy -s -B tests/maya_osl_gpu.py. MtoA compiles real nodes. The
native viewer interface and the unsupported-program bake are test doubles.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import MagicMock, patch


FIELD = """
shader ReaGpuField(float Strength=0.5, output color Ink=0, output float Mask=0) {
    point q = transform("object", P);
    Ink = color(q[0], q[1], Strength);
    Mask = Strength * 0.75;
}
"""

SURFACE = """
shader ReaGpuSurface(color Dye=0, float Level=0, output color Paint=0,
                     output float Rough=0, output vector Relief=0) {
    Paint = Dye * Level;
    Rough = Level * 0.8;
    Relief = normalize(vector(N) + vector(-0.125, Level, 0));
}
"""

OUTPUTS = {0: ('Paint', None), 1: ('Paint', 0), 2: ('Rough', None),
           3: ('Paint', 1), 4: ('Relief', None), 5: ('Paint', None), 6: ('Paint', None)}


def unpack(layers):
    """Decode the same float32 records consumed by the HLSL interpreter."""
    import numpy as np
    flags = layers[0][6]
    assert flags >> 24 == 30
    count = (flags >> 8) & 255
    start = 1 + (flags & 1)
    assert 0 < count <= 128 and len(layers) == start + (count + 3) // 4
    rows = np.array([row[0] for row in layers[start:]], np.float32).reshape(-1, 4)
    assert not np.any(rows[count:])
    result = []
    for instruction, x, y, z in rows[:count]:
        word = int(instruction)
        assert word == instruction and 0 < word < 1 << 23
        result.append((word & 127, (word >> 7) & 15, (word >> 11) & 15,
                       (word >> 15) & 15, (word >> 19) & 15, x, y, z))
    return result


def check():
    import numpy as np
    from maya import cmds
    from maya.api import OpenMaya as om
    cmds.loadPlugin('mtoa', quiet=True)
    import mtoa.core
    mtoa.core.createOptions()
    from mtoa.osl import OSLSceneModel
    from reatoon import osl_compiler, osl_gpu, osl_preview, toon_viewport as tv

    def create(code):
        node = cmds.createNode('aiOslShader')
        cmds.setAttr(node + '.code', code, type='string')
        model = OSLSceneModel(code, node)
        assert model.compileState, model.compilationErrors
        return node

    def assign(shader):
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(shader + '.outColor', sg + '.surfaceShader')
        return sg

    ctrl = cmds.createNode('transform')
    cmds.addAttr(ctrl, longName='Strength', attributeType='float', defaultValue=.375)
    field, surface = create(FIELD), create(SURFACE)
    cmds.connectAttr(ctrl + '.Strength', field + '.Strength')
    cmds.connectAttr(field + '.Ink', surface + '.Dye')
    cmds.connectAttr(field + '.Mask', surface + '.Level')
    shader = cmds.createNode('aiStandardSurface')
    sg = assign(shader)
    cmds.setAttr(shader + '.emission', .25)
    for src, dst in (('Paint', 'baseColor'), ('PaintR', 'metalness'),
                     ('Rough', 'specularRoughness'), ('PaintG', 'specular'),
                     ('Paint', 'emissionColor'), ('Paint', 'specularColor')):
        cmds.connectAttr(surface + '.' + src, shader + '.' + dst)
    relay = cmds.createNode('aiMultiply')
    cmds.setAttr(relay + '.input2', 1, 1, 1, type='float3')
    cmds.connectAttr(surface + '.Relief', relay + '.input1')
    cmds.connectAttr(relay + '.outColor', shader + '.normalCamera')

    # Object-space shaders must work even on a mesh without UV coordinates.
    mesh = cmds.polyCube(constructionHistory=False)[0]
    path = om.MSelectionList().add(mesh).getDagPath(0)
    path.extendToShape()
    fn = om.MFnMesh(path)
    fn.clearUVs()
    assert fn.numUVs() == 0
    cmds.setAttr(mesh + '.translate', 4., 3., -7., type='double3')
    cmds.setAttr(mesh + '.rotate', 17., -11., 34., type='double3')
    cmds.setAttr(mesh + '.scale', -2., .75, 1.5, type='double3')
    cmds.sets(mesh, edit=True, forceElement=sg)

    def verify(spec, strength):
        layers = spec['rtx_proj_layers']
        assert layers[0][6] & 1
        world = np.array(cmds.xform(mesh, query=True, worldSpace=True, matrix=True)).reshape(4, 4)
        np.testing.assert_allclose(layers[0][0], np.linalg.inv(world).ravel(), atol=1e-6)
        np.testing.assert_allclose(layers[1][0], world.ravel(), atol=1e-6)
        inputs = {'Strength': strength}
        bindings = {'Dye': osl_compiler.Link(FIELD, inputs, 'Ink'),
                    'Level': osl_compiler.Link(FIELD, inputs, 'Mask')}
        expected = osl_compiler.compile_shader(SURFACE, bindings, OUTPUTS)
        actual = unpack(layers)
        assert {op[0] for op in actual if op[0] >= 100} == set(range(100, 107))
        np.testing.assert_array_equal(np.array(actual), np.array(expected, np.float32))
        assert spec['emission_weight'] == .25
        for key in ('base_tex_id', 'pbr_maps_tex_id', 'normal_tex_id', 'highlight_tex_id'):
            assert spec[key] == -1, key

    with patch.object(tv, '_library', MagicMock()), patch.object(tv, 'rtx_enabled', return_value=True):
        assert osl_gpu.available()
        with patch.object(osl_preview, 'sample') as cpu, patch.object(osl_preview, '_native') as native:
            tv._register_sg_upstream(sg)
            tv._active_sgs.add(sg)
            try:
                spec = tv.extract_shading_engine(sg)
                verify(spec, .375)
                cmds.setAttr(ctrl + '.Strength', .625)
                tv._note_drag(ctrl)
                assert sg in tv._dirty_sgs_full
                assert tv._patch_material_channels(sg, spec, None)
                verify(spec, .625)
                cmds.setAttr(mesh + '.translateX', 1.)
                verify(tv.extract_shading_engine(sg), .625)
            finally:
                tv._active_sgs.discard(sg)
                tv._remove_callbacks(tv._node_callbacks)
            cpu.assert_not_called()
            native.assert_not_called()

        with patch.object(tv, '_compiling_sg', sg):
            # A non-identity relay cannot be silently dropped.
            cmds.setAttr(relay + '.input2', .5, 1, 1, type='float3')
            assert osl_gpu.material(shader)[1] == set(OUTPUTS) - {4}
            cmds.setAttr(relay + '.input2', 1, 1, 1, type='float3')
            # One shared program gets both directions of the transform per path.
            second = cmds.polyCube(constructionHistory=False)[0]
            cmds.sets(second, edit=True, forceElement=sg)
            layers, handled = osl_gpu.material(shader)
            assert handled == set(OUTPUTS)
            template = {'rtx_proj_layers': layers}
            assert tv._object_space_material(template)
            for transform in (mesh, second):
                dag = om.MSelectionList().add(transform).getDagPath(0)
                rebound = tv.osl_objects.rebind(template, tv._object_matrix(dag))['rtx_proj_layers']
                world = np.asarray(cmds.xform(transform, q=True, ws=True, matrix=True)).reshape(4, 4)
                np.testing.assert_allclose(rebound[0][0], np.linalg.inv(world).ravel(), atol=1e-6)
                np.testing.assert_allclose(rebound[1][0], world.ravel(), atol=1e-6)
                assert rebound[2:] == layers[2:]

        flat = cmds.createNode('aiFlat')
        flat_sg = assign(flat)
        basic = create('shader ReaGpuFlat(output color Tone=0) { Tone=color(u, v, 0.25); }')
        cmds.connectAttr(basic + '.Tone', flat + '.color')
        layers = tv.extract_shading_engine(flat_sg)['rtx_proj_layers']
        assert not layers[0][6] & 1 and unpack(layers)[-1][0] == 105
        specs = {flat_sg: {'rtx_proj_layers': layers},
                 'reserved': {'rtx_proj_layers': [((0,)*16, (), 1, -1, -1, -1, 0, 0)] * 511}}
        assert osl_gpu.exceeds_budget(specs)
        assert not osl_gpu.exceeds_budget({flat_sg: specs[flat_sg]})
        assert osl_gpu.exceeds_budget({flat_sg: specs[flat_sg]}, {flat_sg: 512})
        with patch.object(tv, '_sg_spec_cache', {}), patch.object(osl_preview, '_notice'), \
                patch.object(osl_preview, 'sample', wraps=osl_preview.sample) as cpu:
            osl_gpu.enforce_budget(specs, {}, True)
            assert cpu.called and not osl_gpu.exceeds_budget(specs)
            assert tv._sg_spec_cache[(flat_sg, True, ())] is specs[flat_sg]
        with osl_gpu.fallback():
            with osl_gpu.fallback():
                assert not osl_gpu.available()
            assert not osl_gpu.available()
        assert osl_gpu.available()
        with patch.object(tv, '_library', object()):
            assert not osl_gpu.available()
        with patch.object(tv, 'rtx_enabled', return_value=False):
            assert not osl_gpu.available()
        # Legacy CPU and Arnold texture evaluation now requires explicit opt-in.
        cmds.optionVar(intValue=('reaPencilOslBakeCompatibility', 1))
        cmds.optionVar(intValue=('reaPencilOslGpu', 0))
        with patch.object(osl_preview, 'sample', wraps=osl_preview.sample) as cpu:
            spec = tv.extract_shading_engine(flat_sg)
            assert cpu.called and spec['highlight_tex_id'] >= 0
            assert not spec['rtx_proj_layers']
        cmds.optionVar(intValue=('reaPencilOslGpu', 1))

        # First-order expressions use on-hit derivatives even when Arnold
        # compatibility is enabled and the output is driven by a flat shader.
        derivative = create("""shader ReaGpuDx(output color Tone=0) {
            Tone = color(Dx(u*u), Dy(sin(v)), filterwidth(dot(I, N)));
        }""")
        cmds.connectAttr(derivative + '.Tone', flat + '.color', force=True)
        with patch.object(osl_preview, '_native', side_effect=AssertionError('unexpected bake')):
            layers = tv.extract_shading_engine(flat_sg)['rtx_proj_layers']
            assert (layers[0][6] & 3) == 2
            assert {92, 93, 94, 95, 96, 97} <= {row[0] for row in unpack(layers)}
        # Nested derivatives need higher-order geometry. Leave this port
        # connected and preserve the explicit compatibility fallback.
        nested = create('shader ReaNested(output color Tone=0) { Tone=color(Dx(Dy(u))); }')
        cmds.connectAttr(nested + '.Tone', flat + '.color', force=True)
        value = np.array([[[.25, .5, .75]]], np.float32)
        with patch.object(osl_preview, '_native', return_value=value) as native:
            spec = tv.extract_shading_engine(flat_sg)
            assert native.call_args.args[0] == nested and native.call_args.args[1].output == 'Tone'
            assert not spec['rtx_proj_layers']
            np.testing.assert_allclose(spec['emission_color'], value[0, 0])
            assert cmds.isConnected(nested + '.Tone', flat + '.color')
    print('PASS RTX OSL packed graph, seven outputs, live controls, no-UV object, normal and fallback')


if __name__ == '__main__':
    if sys.argv[1:] != ['--worker']:
        with tempfile.TemporaryDirectory(prefix='rea-osl-gpu-') as tmp:
            result = subprocess.run([sys.executable, '-s', '-B', str(Path(__file__).resolve()), '--worker'],
                                    cwd=tmp, env=dict(os.environ, MAYA_APP_DIR=tmp,
                                                      MAYA_SKIP_USERSETUP_PY='1', MAYA_DISABLE_CIP='1'))
        sys.exit(result.returncode)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
    import maya.standalone
    maya.standalone.initialize(name='python')
    try:
        check()
    finally:
        maya.standalone.uninitialize()
