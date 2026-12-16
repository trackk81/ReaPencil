"""Check the optional OSL fixture with mayapy -s -B tests/maya_osl_scene.py path/to/scene.mb.

The file is read without executing its script nodes. No geometry is exported
and no scene changes are saved. Texture uploads are mocked in this test.
"""
from collections import Counter
from pathlib import Path
import os
import subprocess
import sys
import tempfile
from unittest.mock import MagicMock


def verify(scene):
    from maya import cmds as c
    c.workspace(scene.parent.as_posix(), openWorkspace=True)
    c.loadPlugin('mtoa', quiet=True)
    c.file(scene.as_posix(), open=True, prompt=False, executeScriptNodes=False,
           loadReferenceDepth='none')
    from reatoon import toon_viewport as tv
    tv._library = MagicMock()
    tv.rtx_enabled = lambda: True
    programs = Counter()
    groups = 0
    mapped = 0
    flat_white = []
    inputs = []
    controller = None
    try:
        for sg in c.ls(type='shadingEngine'):
            material, _ = tv._source_node(sg, 'aiSurfaceShader')
            if not material or c.nodeType(material) != 'aiStandardSurface':
                continue
            paint, plug = tv._source_node(material, 'baseColor')
            assert plug == 'Painted' and c.nodeType(paint) == 'aiOslShader', material
            if controller is None:
                drivers = c.listConnections(paint, source=True, destination=False,
                                            type='transform', exactType=True)
                if drivers:
                    controller = (sg, set(drivers))
            s = tv.extract_shading_engine(sg, include_maya_standard=True)
            groups += 1
            main = s['rtx_proj_layers'][0]
            assert main[6] >> 24 == 28 and main[6] & 1, (material, main)
            assert s['highlight_tex_id'] == -1
            if s['base_tex_id'] >= 0:
                mapped += 1
            elif s['base_color'] == (1., 1., 1.):
                flat_white.append(material)
            for layer in s['rtx_proj_layers']:
                programs[layer[6] >> 24] += 1
            if tv._source_node(material, 'opacity')[0]:
                index = s['opacity_tex_id'] ^ 0x40000000
                mask = s['rtx_proj_layers'][index]
                assert mask[6] >> 24 == 29 and mask[3] >= 0, (material, mask)
                inputs.append(mask[2])
            if not tv._source_node(paint, 'Pigment')[0]:
                expected = c.getAttr(paint+'.Pigment')[0]
                assert max(abs(x-y) for x,y in zip(s['base_color'],expected)) < 1.e-5
        print('GPU programs', programs, 'mapped pigments', mapped, 'white', flat_white, 'air gaps', inputs)
        assert groups == programs[28] == 242 and programs[29] == 3
        assert len(flat_white) == 1 and mapped == 9 and sorted(inputs) == [0., 1., 1.]
        assert sum(programs.values()) <= 512
        # Test the custom controller links without modifying their values.
        assert controller is not None, 'Expected an OSL input connected to a transform'
        group, drivers = controller
        tv._register_sg_upstream(sg=group)
        assert drivers.issubset(tv._sg_upstream[group])
        print('PASS OSL paint, coverage, original colors and controller bindings')
    finally:
        tv._remove_callbacks(tv._node_callbacks)


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
    target = Path(sys.argv[1]).resolve(strict=True)
    if sys.argv[2:] != ['--worker']:
        with tempfile.TemporaryDirectory(prefix='osl-scene-') as profile:
            result = subprocess.run(
                [sys.executable, '-s', '-B', str(Path(__file__).resolve()), str(target), '--worker'],
                cwd=profile, env=dict(os.environ, MAYA_APP_DIR=profile,
                                      MAYA_SKIP_USERSETUP_PY='1', MAYA_DISABLE_CIP='1'),
            )
        sys.exit(result.returncode)
    import maya.standalone
    maya.standalone.initialize(name='python')
    try:
        verify(target)
    finally:
        maya.standalone.uninitialize()
