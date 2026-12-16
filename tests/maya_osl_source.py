"""Run with mayapy -s -B tests/maya_osl_source.py. Uses only generated shaders."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

CODE = """
shader rea_named_probe(
    color tint_rgb = color(.1, .2, .3), vector shift = vector(0,1,0),
    int mode = 3, float amount = .5, string label = "wood",
    output color Result_RGB = 0, output vector Direction = 0,
    output float Signal = 0)
{
    Result_RGB = tint_rgb * amount;
    Direction = shift * mode;
    Signal = label == "wood" ? u : v;
}
"""
CLOSURE = """
surface rea_closure_probe(color Albedo=color(.2), output closure color Beam=0)
{ Beam = Albedo * diffuse(N); }
"""


def check():
    from maya import cmds
    cmds.loadPlugin('mtoa', quiet=True)
    import mtoa.core
    mtoa.core.createOptions()
    from mtoa.osl import OSLSceneModel
    from reatoon import osl_source as src

    def embedded(code):
        node = cmds.createNode('aiOslShader')
        cmds.setAttr(node + '.code', code, type='string')
        cmds.setAttr(node + '.codeCache', 'incomplete unrelated changes', type='string')
        model = OSLSceneModel(code, node)
        assert model.compileState, model.compilationErrors
        return node

    def check_ports(node):
        result = src.discover(node, node + '.Result_RGB')
        assert result.inputs == dict(tint_rgb='color', shift='vector', mode='int',
                                     amount='float', label='string'), result
        assert result.outputs == dict(Result_RGB='color', Direction='vector', Signal='float'), result
        assert result.output == 'Result_RGB' and result.output_type == 'color'
        assert result.channel is None
        assert src.discover(node, 'Result_RGBG').channel == 1
        assert src.discover(node, 'DirectionZ').channel == 2
        assert src.discover(node, 'Signal').output_type == 'float'
        assert src.discover(node).output == 'Result_RGB'
        for name in result.inputs:
            assert cmds.objExists(node + '.' + result.input_plug(name))
        return result

    # Embedded shader discovery must not access the file system or initialize Arnold.
    assert src.is_osl_type('aiOslShader')
    n = embedded(CODE.replace('rea_named_probe', 'ReaEmbedded'))
    embedded_source = check_ports(n)
    assert embedded_source.code == cmds.getAttr(n + '.code') and not embedded_source.path
    assert src.discover(n, 'paramResultRGBR').output == 'Result_RGB'
    assert src.discover(n, 'paramResultRGBR').channel == 0
    beam = embedded(CLOSURE.replace('rea_closure_probe', 'ReaEmbeddedClosure'))
    assert src.discover(beam, 'Beam').output_type == 'closure'
    assert src._external is None

    # MtoA discovers our .osl files on startup and registers their compiled
    # .oso as separate Maya node types. No matching source is required here.
    paths = src.external_types(refresh=True)
    assert 'aiReaNamedProbe' in paths and not src.is_osl_type('aiStandardSurface'), paths
    assert src.is_osl_type('aiReaClosureProbe')
    external = check_ports(cmds.createNode('aiReaNamedProbe'))
    assert not external.code and external.shader == 'rea_named_probe'
    expected = Path(os.environ['REA_TEST_SHADERS']) / 'rea_named_probe.oso'
    assert expected.is_file() and expected.samefile(external.path)
    assert Path(src.resolve_path('$REA_TEST_SHADERS/rea_named_probe.oso')).samefile(expected)
    assert src.resolve_path('missing-file.oso') == ''
    closure = cmds.createNode('aiReaClosureProbe')
    assert src.discover(closure, 'Beam').output_type == 'closure'

    by_name = cmds.createNode('aiOslShader')
    cmds.setAttr(by_name + '.shadername', external.shader, type='string')
    assert Path(src.discover(by_name).path).samefile(expected)
    assert src.discover(by_name, 'outValue').output == 'Result_RGB'
    cmds.setAttr(by_name + '.shadername', expected.as_posix(), type='string')
    assert Path(src.discover(by_name).path).samefile(expected)
    assert src.discover(by_name, 'outValue').output_type == 'color'
    print('PASS embedded OSL, external OSO registration, typed inputs, named outputs and component plugs')


if __name__ == '__main__':
    if sys.argv[1:] != ['--worker']:
        with tempfile.TemporaryDirectory(prefix='rea-osl-src-') as tmp:
            folder = Path(tmp) / 'shaders'
            folder.mkdir()
            (folder / 'rea_named_probe.osl').write_text(CODE, encoding='ascii')
            (folder / 'rea_closure_probe.osl').write_text(CLOSURE, encoding='ascii')
            env = dict(os.environ, MAYA_APP_DIR=tmp, MAYA_SKIP_USERSETUP_PY='1', MAYA_DISABLE_CIP='1',
                       ARNOLD_PLUGIN_PATH=str(folder), REA_TEST_SHADERS=str(folder))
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
