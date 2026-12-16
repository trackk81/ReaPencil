"""End-to-end CPU OSL preview with isolated MtoA and generated shader fixtures.

Run with mayapy -s -B tests/maya_osl_native.py. Both material evaluation and
the child Arnold renderer are real. The spy only counts worker invocations.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch


RAMP = """
shader ReaProbeRamp(output color Stripe = 0, output float Mask = 0)
{
    Stripe = color(0.125 + u * 0.25, v * 0.15, 0.20);
    Mask = 0.2 + 0.25 * v;
}
"""

LAYER = """
float accumulate_sample(float x, int count)
{
    float sum = 0;
    for (int i = 0; i < count; i += 1) { sum += x; }
    return sum;
}

shader ReaProbeLayer(color Tint = color(0), float Ramp = 0, float Gain = 1,
    int Count = 2,
    string Style = "sky" [[string widget="popup", string options="sky|forest"]],
    output color Brush = 0, output float Signal = 0, output float Pattern = 0)
{
    float tone = Style == "forest" ? 0.55 : 0.15;
    Brush = color(accumulate_sample(Tint[0], Count) * Gain, Ramp * Gain, tone + Tint[2]);
    Signal = (Ramp + Tint[0]) * 0.5;
    Pattern = noise("perlin", u * 3.5, v * 5.25);
}
"""

EXTERNAL = """
shader rea_probe_external(color Ink = 0, float Level = 0, float gain_factor = 1,
                          output color Ink_Output = 0)
{
    Ink_Output = color(Ink[1], Level * gain_factor, Ink[2]);
}
"""


def check():
    import numpy as np
    from maya import cmds
    cmds.loadPlugin('mtoa', quiet=True)
    import mtoa.core
    mtoa.core.createOptions()
    from mtoa.osl import OSLSceneModel
    from reatoon import osl_bake, osl_source, toon_viewport as tv

    # Legacy CPU and Arnold texture evaluation now requires explicit opt-in.
    cmds.optionVar(intValue=('reaPencilOslBakeCompatibility', 1))
    cmds.optionVar(intValue=('reaPencilOslResolution', 64))

    def create(code):
        node = cmds.createNode('aiOslShader')
        cmds.setAttr(node + '.code', code, type='string')
        model = OSLSceneModel(code, node)
        assert model.compileState, model.compilationErrors
        return node

    def sample(node, attr):
        rgb, rgba, signature = tv._evaluate_color_source(node, out_plug=attr)
        assert rgba is not None, (node, attr, rgb, signature)
        assert rgba.ndim == 3 and rgba.shape[-1] == 4 and rgba.dtype == np.float32
        assert np.isfinite(rgba).all()
        return rgba, signature

    ramp, layer = create(RAMP), create(LAYER)
    cmds.connectAttr(ramp + '.Stripe', layer + '.Tint')
    cmds.connectAttr(ramp + '.Mask', layer + '.Ramp')
    cmds.setAttr(layer + '.Style', 1)
    cmds.setAttr(layer + '.Gain', .75)
    assert cmds.getAttr(layer + '.Style', asString=True) == 'forest'
    assert osl_source.discover(layer, 'Brush').inputs['Style'] == 'string'

    with patch.object(osl_bake, 'run', wraps=osl_bake.run) as worker:
        brush, before = sample(layer, 'Brush')
        assert worker.called, 'Expected Arnold to evaluate an unfamiliar OSL function'
        h, w = brush.shape[:2]
        v, u = np.indices((h, w), dtype=np.float32)
        u, v = (u + .5) / w, (v + .5) / h
        red = .125 + u * .25
        mask = .2 + v * .25
        # Upstream UV maps may be sampled from a different resolution.
        np.testing.assert_allclose(brush[..., 0], 2 * red * .75, atol=.01)
        np.testing.assert_allclose(brush[..., 1], mask * .75, atol=.01)
        np.testing.assert_allclose(brush[..., 2], .75, atol=.001)

        worker.reset_mock()
        cached, key = sample(layer, 'Brush')
        worker.assert_not_called()
        np.testing.assert_array_equal(cached, brush)
        assert before == key
        cmds.setAttr(layer + '.Gain', .5)
        edited, key = sample(layer, 'Brush')
        assert worker.called and key != before
        np.testing.assert_allclose(edited[..., 0], red, atol=.01)
        np.testing.assert_allclose(edited[..., 1], mask * .5, atol=.01)
        np.testing.assert_allclose(brush[..., 1], mask * .75, atol=.01)

        rgb, mapped, _ = tv._evaluate_color_source(layer, out_plug='BrushG')
        _, green = tv._extract_plug_scalar(mapped, rgb, layer, 'BrushG')
        np.testing.assert_allclose(green, mask * .5, atol=.01)
        signal, _ = sample(layer, 'Signal')
        np.testing.assert_allclose(signal[..., 0], (red + mask) * .5, atol=.01)
        np.testing.assert_array_equal(signal[..., 0], signal[..., 2])
        pattern, _ = sample(layer, 'Pattern')
        assert np.ptp(pattern[..., 0]) > .1, 'Noise output is unexpectedly flat'
        np.testing.assert_array_equal(pattern[..., 0], pattern[..., 1])

        # Registered OSO nodes have different Maya names. Their OSL parameter
        # "gain_factor" is a short name for the Maya long name "gainFactor".
        external = cmds.createNode('aiReaProbeExternal')
        source = osl_source.discover(external, 'Ink_Output')
        assert Path(source.path).suffix.lower() == '.oso'
        cmds.connectAttr(layer + '.Brush', external + '.Ink')
        cmds.connectAttr(layer + '.Signal', external + '.Level')
        cmds.setAttr(external + '.gainFactor', .6)
        worker.reset_mock()
        ink, old_ink = sample(external, 'Ink_Output')
        assert worker.call_count == 1
        request = worker.call_args.args[0].data
        assert len(request['programs']) == 2
        assert request['params']['Ink'] == {'program': 1, 'output': 'Brush'}
        assert request['params']['Level'] == {'program': 1, 'output': 'Signal'}
        np.testing.assert_allclose(ink[..., 0], mask * .5, atol=.01)
        np.testing.assert_allclose(ink[..., 1], (red + mask) * .3, atol=.01)
        np.testing.assert_allclose(ink[..., 2], .75, atol=.001)
        worker.reset_mock()
        assert sample(external, 'Ink_Output')[1] == old_ink
        worker.assert_not_called()

        # Editing an upstream string menu must invalidate the dependent texture.
        cmds.setAttr(layer + '.Style', 0)
        changed, new_ink = sample(external, 'Ink_Output')
        assert worker.called and new_ink != old_ink
        np.testing.assert_allclose(changed[..., 2], .35, atol=.001)
        # A transformed object, normal relay, scalar and two Arnold utilities
        # must all use the same shading context and a single worker process.
        probe = create("""
            shader WideOutput(color Edge=0, color Contact=1, float InputRoughness=0.38,
                              output color Dye=0, output vector Relief=0,
                              output float SurfaceRoughness=0) {
                point obj = transform("object", P);
                Dye = color(0.5 + 0.1*obj[0], u, v) + 0.001*(Edge + Contact);
                Relief = normalize(vector(N) + 0.2*normalize(dPdu));
                SurfaceRoughness = InputRoughness + u*0.1;
            }""")
        material = cmds.createNode('aiStandardSurface')
        relay = cmds.createNode('aiMultiply')
        cmds.setAttr(relay + '.input2', 1, 1, 1, type='float3')
        cmds.connectAttr(probe + '.Relief', relay + '.input1')
        cmds.connectAttr(relay + '.outColor', material + '.normalCamera')
        cmds.connectAttr(probe + '.Dye', material + '.baseColor')
        cmds.connectAttr(probe + '.SurfaceRoughness', material + '.specularRoughness')
        for nt, field in [('aiAmbientOcclusion', 'Contact'), ('aiCurvature', 'Edge')]:
            utility = cmds.createNode(nt)
            cmds.setAttr(utility + '.samples', 1)
            cmds.connectAttr(utility + '.outColor', probe + '.' + field)
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        plane = cmds.polyPlane(w=2, h=2, sx=1, sy=1, ch=False)[0]
        cmds.setAttr(plane + '.translateX', 9)
        cmds.sets(plane, edit=True, forceElement=group)
        worker.reset_mock()
        with patch.object(tv, '_compiling_sg', group), patch.object(tv, '_live_texture', return_value=123) as upload:
            dye, _ = sample(probe, 'Dye')
            roughness, _ = sample(probe, 'SurfaceRoughness')
            assert tv._extract_normal_map_impl(material) == (123, 1.)
            assert worker.call_count == 1
            req = worker.call_args.args[0].data
            assert req['params']['Contact']['utility'] == 'ambient_occlusion'
            assert req['params']['Edge']['utility'] == 'curvature'
            assert dye[..., 0].min() > .39 and dye[..., 0].max() < .61
            np.testing.assert_allclose(roughness[..., 0], .38 + u*.1, atol=.002)
            normal = upload.call_args.args[1]
            np.testing.assert_allclose(normal[..., 0], .5 + .1/np.sqrt(1.04), atol=.003)
            np.testing.assert_allclose(normal[..., 2], .5 + .5/np.sqrt(1.04), atol=.003)
        print(f'PASS native OSL {w}x{h}, loops, noise, named ports, linked masks, '
              'registered OSO, cache reuse, multi-output, normals and upstream invalidation')


if __name__ == '__main__':
    if sys.argv[1:] != ['--worker']:
        with tempfile.TemporaryDirectory(prefix='rea-osl-native-') as tmp:
            folder = Path(tmp) / 'shaders'
            folder.mkdir()
            (folder / 'rea_probe_external.osl').write_text(EXTERNAL, encoding='ascii')
            env = dict(os.environ, MAYA_APP_DIR=tmp, MAYA_SKIP_USERSETUP_PY='1',
                       MAYA_DISABLE_CIP='1', ARNOLD_PLUGIN_PATH=str(folder))
            result = subprocess.run([sys.executable, '-s', '-B', str(Path(__file__).resolve()), '--worker'],
                                    cwd=tmp, env=env)
        sys.exit(result.returncode)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
    import maya.standalone
    maya.standalone.initialize(name='python')
    try:
        check()
    finally:
        maya.standalone.uninitialize()
