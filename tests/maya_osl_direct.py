"""Check direct OSL execution in a private Maya 2025 standalone process.

Run with mayapy -s -B tests/maya_osl_direct.py. The MtoA node graph,
external registration, shader parameters and image decoding are real.
Only the upload endpoint stands in for a running RTX device.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import MagicMock, patch

FILE = """
shader rea_direct_preview(color ink=0.2, float level=1, output color Ink_Output=0)
{
    Ink_Output = ink * level + color(u, v, 0);
}
"""

INLINE = """
shader ReaDirectSurface(color Tone=0, float Gain=1, string Image="direct.png",
    string Style="sky" [[string widget="popup", string options="sky|forest"]],
    output color Beauty=0, output float Rough=0)
{
    color inkSample = texture(Image, u*2, v, "wrap", "periodic");
    color tint = color("hsv", u, .6, .7);
    Beauty = (Style == "sky" ? tint : inkSample) * Gain + Tone;
    Rough = clamp(hypot(u,v), 0, 1);
}
"""


def check():
    from maya import cmds
    from PySide6.QtGui import QImage
    cmds.loadPlugin('mtoa', quiet=True)
    import mtoa.core
    mtoa.core.createOptions()
    from mtoa.osl import OSLSceneModel
    from reatoon import toon_viewport as tv, osl_gpu, osl_source, osl_preview

    assert osl_gpu.enabled() and not osl_preview.enabled()
    assert 'aiReaDirectPreview' in osl_source.external_types(refresh=True)
    folder = Path(os.environ['REA_DIRECT'])
    image = QImage(8, 8, QImage.Format_RGB32)
    image.fill(0xff0099aa)
    assert image.save(str(folder/'direct.png'))

    def create(code):
        node = cmds.createNode('aiOslShader')
        cmds.setAttr(node + '.code', code, type='string')
        model = OSLSceneModel(code, node)
        assert model.compileState, model.compilationErrors
        return node

    direct = create(INLINE)
    cmds.setAttr(direct+'.Image', (folder/'direct.png').as_posix(), type='string')
    external = cmds.createNode('aiReaDirectPreview')
    source = osl_source.discover(external)
    assert source.path.endswith('.oso') and not source.code
    out = external + '.' + source.output_plug('Ink_Output')
    cmds.connectAttr(out, direct + '.Tone')
    shader = cmds.createNode('aiStandardSurface')
    sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
    cmds.connectAttr(shader+'.outColor', sg+'.surfaceShader')
    cmds.connectAttr(direct+'.Beauty', shader+'.baseColor')
    cmds.connectAttr(direct+'.Rough', shader+'.specularRoughness')

    with patch.object(tv, '_library', MagicMock()), patch.object(tv, 'rtx_enabled', return_value=True), \
            patch.object(osl_preview, '_native', side_effect=AssertionError('Arnold bake')), \
            patch.object(osl_preview._baker, 'request', side_effect=AssertionError('Arnold worker')), \
            patch.object(osl_preview.osl_expression, 'evaluate', side_effect=AssertionError('UV grid')):
        with patch.object(tv, '_upload_texture_array', return_value=7) as uploaded:
            first = tv.extract_shading_engine(sg)
            assert 30 in osl_gpu._opcodes(first), first.get('rtx_proj_layers')
            uploaded.assert_not_called()
            cmds.setAttr(direct+'.Style', 1)
            second = tv.extract_shading_engine(sg)
            assert 30 in osl_gpu._opcodes(second)
            assert first['rtx_proj_layers'] != second['rtx_proj_layers']
            assert any(call.args[1][0] == 'osl-image' and call.args[0].shape == (8,8,4)
                       for call in uploaded.call_args_list)
        flat = cmds.createNode('aiFlat')
        cmds.connectAttr(out, flat+'.color')
        assert osl_gpu.material(flat, flat='color')[1] == {5}
        # aiUtility.color is the baseColor alias. It must write the
        # canonical base output, not aiFlat's emission slot.
        utility = cmds.createNode('aiUtility')
        utility_sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(utility+'.outColor', utility_sg+'.surfaceShader')
        cmds.connectAttr(out, utility+'.color')
        assert osl_gpu.material(utility, aliases=tv._ARNOLD_FIELDS['aiUtility'])[1] == {0}
        assert 30 in osl_gpu._opcodes(tv.extract_shading_engine(utility_sg))
        width = create('shader ReaWidth(output color Beauty=0) { Beauty=color(Dx(u),Dy(v),filterwidth(u+v)); }')
        cmds.connectAttr(width+'.Beauty', flat+'.color', force=True)
        layers, targets = osl_gpu.material(flat, flat='color')
        assert targets == {5} and layers[0][6] & 2
        unsupported = create('shader ReaNoNested(output color Beauty=0) { Beauty=color(Dx(Dy(u))); }')
        cmds.connectAttr(unsupported+'.Beauty', flat+'.color', force=True)
        assert osl_gpu.material(flat, flat='color') == ((), set())
        assert osl_preview.sample(unsupported, 'Beauty', 0)[1] is None
        assert cmds.isConnected(unsupported+'.Beauty', flat+'.color')
        assert any(node == unsupported for node, _ in osl_preview._reported)
        switch = create("""shader ReaMixed(float Gain=.4,output float Weight=0,output color UV=0)
                           { Weight=clamp(2*Gain, 0, 1); UV=color(u,v,0); }""")
        cmds.setAttr(switch+'.Gain', .25)
        assert osl_preview.sample(switch, 'Weight', 0)[:2] == ((.5, .5, .5), None)
        cmds.setAttr(switch+'.Gain', .5)
        assert osl_preview.sample(switch, 'Weight', 0)[:2] == ((1., 1., 1.), None)
        assert osl_preview.sample(switch, 'UV', 0)[1] is None
        # An unsupported port with a connected image may not turn that
        # connection into a new UV texture by evaluating its input graph.
        gaps = create("""shader ReaNoGrid(color Pigment=0, output color Beauty=0)
                         { Beauty=Pigment*Dx(Dy(u)); }""")
        file_node = cmds.shadingNode('file', asTexture=True)
        cmds.connectAttr(file_node+'.outColor', gaps+'.Pigment')
        with patch.object(tv, '_evaluate_color_source', side_effect=AssertionError('UV fallback')):
            assert osl_preview.sample(gaps, 'Beauty', 0)[1] is None
    print('PASS external OSL, inline graph, static switch, original texture, unsupported port, zero baking')


if __name__ == '__main__':
    if sys.argv[1:] != ['--worker']:
        with tempfile.TemporaryDirectory(prefix='rp-osl-direct-') as tmp:
            folder = Path(tmp)/'shaders'
            folder.mkdir()
            (folder/'rea_direct_preview.osl').write_text(FILE, encoding='utf-8')
            env = dict(os.environ, ARNOLD_PLUGIN_PATH=str(folder), REA_DIRECT=str(folder),
                       MAYA_APP_DIR=tmp, MAYA_SKIP_USERSETUP_PY='1', MAYA_DISABLE_CIP='1')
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
