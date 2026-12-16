"""mayapy -s -B tests/maya_dynamic_materials.py

Exercise the real preview bridge and Live packet layout across the old 8192-row
limit. No workstation scene, rendered textures or interactive Maya are required.
"""
import ctypes
import os
from pathlib import Path
import struct
import sys
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def verify_packet(path, expected):
    data = path.read_bytes()
    assert struct.unpack_from('<I', data)[0] == 0x52505604
    off = 932  # version + RtxFrameParams
    tables = []
    for stride in (112, 32, 4, 176, 144, 96, 64, 4, 256):
        count, = struct.unpack_from('<Q', data, off)
        off += 8
        assert count * stride <= len(data) - off
        tables.append(memoryview(data)[off:off+count*stride])
        off += count*stride
    layers, materials = tables[0], tables[-1]
    assert len(materials) == len(expected)*256
    start = 0
    for i, program in sorted(expected.items()):
        actual, size = struct.unpack_from('<II', materials, i*256+224)
        assert size == len(program), (i, size, len(program))
        if size:
            assert actual == start
        for j, row in enumerate(program):
            flag, = struct.unpack_from('<I', layers, (start+j)*112+92)
            assert flag == row[6], (i, j, flag, row[6])
        start += size
    assert len(layers) == start*112
    return start, layers.tobytes()


def run(folder):
    from maya import cmds
    from reatoon import direct_settings, osl_gpu, toon_viewport as vp

    cmds.loadPlugin('mtoa', quiet=True)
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

    assert not direct_settings.allow_bake()
    try:
        # A shared procedural input still creates independent renderer slots.
        ramp = cmds.createNode('ramp')
        for i in range(111):
            cmds.setAttr(f'{ramp}.colorEntryList[{i}].position', i / 110.)
            cmds.setAttr(f'{ramp}.colorEntryList[{i}].color', i / 110., .25, .5, type='float3')
        for i in range(76):
            shader = cmds.createNode('aiStandardSurface')
            sg = cmds.sets(name=f'largeSG{i:03d}', renderable=True, empty=True, noSurfaceShader=True)
            cube = cmds.polyCube(constructionHistory=False)[0]
            cmds.setAttr(cube+'.translateX', i*2)
            cmds.connectAttr(ramp+'.outColor', shader+'.baseColor')
            cmds.connectAttr(shader+'.outColor', sg+'.surfaceShader')
            cmds.sets(cube, edit=True, forceElement=sg)
        with patch.object(vp, '_live_owner', SimpleNamespace(changed=False)), \
                patch.object(vp, '_universal_sample_shading_node', side_effect=AssertionError('bake')) as bake:
            def capture(index):
                vp.sync(force=not index)
                bridge(10 if index else 0, index)
                slots = {vp._sg_bucket_indices(sg)[0]: spec.get('rtx_proj_layers', ())
                         for sg, spec in osl_gpu.current_specs().items()}
                return verify_packet(Path(folder)/f'look{index}', slots)
            initial, raw = capture(0)
            assert initial > 8192
            for i in range(85, 111):
                cmds.removeMultiInstance(f'{ramp}.colorEntryList[{i}]', b=True)
            small, _ = capture(1)
            assert 0 < small < 8192
            for i in range(85, 111):
                cmds.setAttr(f'{ramp}.colorEntryList[{i}].position', i / 110.)
                cmds.setAttr(f'{ramp}.colorEntryList[{i}].color', i / 110., .25, .5, type='float3')
            assert capture(2) == (initial, raw)
            cmds.setAttr(ramp+'.colorEntryList[90].colorR', .15)
            edited, revision = capture(3)
            assert edited == initial and revision[8192*112:] != raw[8192*112:]
            bake.assert_not_called()
            print('PASS full and edited material packets', initial, small, edited)
    finally:
        bridge(3, 0)
        vp.unregister()


if __name__ == '__main__':
    # Maya keeps mayaLog open until process exit on Windows.
    if len(sys.argv) == 1:
        with tempfile.TemporaryDirectory(prefix='rp-table-') as tmp:
            env = dict(os.environ, MAYA_APP_DIR=tmp, MAYA_SKIP_USERSETUP_PY='1',
                       MAYA_DISABLE_CIP='1', MAYA_VP2_DEVICE_OVERRIDE='VirtualDeviceGLCore')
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
