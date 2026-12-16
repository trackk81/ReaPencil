"""Maya 2025 regression test for the user's optional BrushHatch sample.

Run with mayapy -s -B tests/maya_brush_hatch.py path/to/Hatch_IPR.ma.
Uses an isolated Maya profile and the real ReaPencil native material bridge.
"""
import ctypes
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def check(path):
    from maya import cmds
    from reatoon import osl_gpu as gpu, osl_bake, toon_viewport as vp
    cmds.loadPlugin('mtoa', quiet=True)
    cmds.file(path.as_posix(), open=True, force=True, prompt=False, executeScriptNodes=False,
              loadReferenceDepth='none')
    dll = ROOT / 'plug-ins' / '2025' / 'reaPencilToon.mll'
    vp._plugin = cmds.loadPlugin(str(dll), quiet=True)[0]
    vp._library = lib = ctypes.CDLL(str(dll))
    vp._bind_abi(lib)
    lib.rp_toon_shader_progress(0)
    lib.rp_toon_set_shader(str(ROOT / 'scripts/reatoon/shaders/ai_toon_surface.ogsfx').encode())
    lib.rp_toon_set_enabled(1)
    vp._apply_rtx_options()
    try:
        # Headless Live export leaves device creation to the separate viewer.
        with patch.object(vp, '_live_owner', SimpleNamespace(changed=False)), \
                patch.object(osl_bake, 'run', side_effect=AssertionError('unexpected OSL bake')) as bake:
            vp.sync(True)
            assert {31, 34} <= gpu._opcodes(gpu.current_specs()['IvorySG'])
            assert 'InkColor' in vp._osl_drag_drivers['IvorySG']['Hatch_CTRL']
            assert 'Hatch_Key' in vp._sg_upstream['IvorySG']
            exercise(vp, cmds, gpu)
            assert not bake.called and vp._next_tex_id == 0
    finally:
        vp.unregister()


def exercise(vp, cmds, gpu):
    def spec():
        return gpu.current_specs()['IvorySG']['rtx_proj_layers']

    def change(plug, value):
        before = spec()
        if isinstance(value, tuple):
            cmds.setAttr(plug, *value, type='float3')
        else:
            cmds.setAttr(plug, value)
        assert 'IvorySG' in vp._dirty_sgs, ('missing edit notification', plug)
        vp.sync()
        assert before != spec(), ('stale GPU parameters', plug)

    keys = ('HatchAmount', 'HatchSpacing', 'BrushSize', 'HatchWidth', 'HatchAngle',
            'CrossAngle', 'HatchStart', 'HatchSoftness', 'CrossStart', 'CrossAmount',
            'HatchWobble', 'FollowNormal', 'RimWidth')
    values = (.51, .64, .12, .18, 43, -21, .41, .29, -.31, .3, .45, .36, .02)
    for j, (key, value) in enumerate(zip(keys, values), 3):
        plug = ('Brush_CTRL.' if key == 'BrushSize' else 'Hatch_CTRL.') + key
        saved = cmds.getAttr(plug)
        change(plug, value)
        assert abs(spec()[-1][0][j] - value) < 1e-5, key
        change(plug, saved)
    for key in ('HatchSpace', 'HatchInspect'):
        for value in (1, 2, 0):
            change('Hatch_CTRL.' + key, value)
            flags = spec()[-2][6]
            assert flags >> 24 == 34
            assert (flags & 3 if key == 'HatchSpace' else (flags >> 2) & 7) == value
            assert bool(flags & 32) == (key == 'HatchInspect' and value > 0)
            assert (spec()[-1][6] >> 24 == 35) == (key == 'HatchSpace' and value == 2)
    ink = cmds.getAttr('Hatch_CTRL.InkColor')[0]
    change('Hatch_CTRL.InkColor', (.5, .25, .125))
    assert spec()[-2][1] == (.5, .25, .125)
    change('Hatch_CTRL.InkColor', ink)
    for value in (40, -40):
        change('Hatch_Key.rotateY', value)
        assert abs(spec()[-1][0][0] - value * .50652355 / 40) < .001
    for value in (1, 2, 3, 4, 5, 0):
        change('Brush_CTRL.Inspect', value)
        assert (34 in gpu._opcodes(gpu.current_specs()['IvorySG'])) == (not value)
    for light in ('Hatch_Cool_Fill', 'Hatch_Key'):
        cmds.connectAttr(light + 'Shape.worldMatrix[0]', 'BS_HatchDirection.matrix', force=True)
        assert 'IvorySG' in vp._dirty_sgs
        vp.sync()
        assert light in vp._sg_upstream['IvorySG']
        assert abs(spec()[-1][0][0] - cmds.getAttr('Hatch_CTRL.HatchDirection')[0][0]) < 1e-5
    # Different, valid OSL sharing the output name must not inherit hatch math.
    import reatoon.osl_preview as preview
    with patch.object(preview, '_source', return_value=preview._source('Hatch_Ivory_Lines', 'Coverage')
                      ._replace(code='shader Other(output float Coverage=0){Coverage=1;}')):
        assert gpu.hatch_mix('Hatch_Ivory_Lines', 'Coverage', None, None, None) is None


if __name__ == '__main__':
    if sys.argv[1] != '--worker':
        scene = Path(sys.argv[1]).resolve(strict=True)
        digest = hashlib.sha256(scene.read_bytes()).digest()
        # Maya may retain the log file until the worker process exits.
        with tempfile.TemporaryDirectory(prefix='rea-hatch-') as tmp:
            result = subprocess.run(
                [sys.executable, '-s', '-B', str(Path(__file__).resolve()), '--worker', str(scene)],
                cwd=tmp, env=dict(os.environ, MAYA_APP_DIR=tmp, MAYA_SKIP_USERSETUP_PY='1',
                                  MAYA_DISABLE_CIP='1', MAYA_VP2_DEVICE_OVERRIDE='VirtualDeviceGLCore'))
            assert digest == hashlib.sha256(scene.read_bytes()).digest()
        sys.exit(result.returncode)
    sys.path.insert(0, str(ROOT / 'scripts'))
    import maya.standalone
    maya.standalone.initialize(name='python')
    try:
        check(Path(sys.argv[2]))
    finally:
        maya.standalone.uninitialize()
    print('PASS BrushHatch controls, light rebinding, Inspect, shader identity, no bake')

