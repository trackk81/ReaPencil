"""Run with Maya 2025 mayapy after tools/build_toon.ps1. No viewport required."""
import ctypes as c
from pathlib import Path
import struct
import sys
import tempfile

import maya.standalone


def check(folder):
    from maya import cmds
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / 'scripts'))
    from reatoon import toon_viewport as vp

    # Use Maya's plugin lifecycle so that uninitializePlugin joins the
    # mesh worker threads before mayapy tears down the native runtime.
    path = root / 'plug-ins' / cmds.about(version=True) / 'reaPencilToon.mll'
    vp._plugin = cmds.loadPlugin(str(path), quiet=True)[0]
    lib = c.PyDLL(str(path))
    vp._bind_abi(lib)
    vp._library = lib
    vp.rtx_enabled = lambda: True
    lib.rp_toon_set_rtx_enabled(1)
    live = lib.rp_live
    live.argtypes = [c.c_wchar_p, c.c_char_p, c.c_char_p, c.c_int, c.c_int, c.c_double]
    live.restype = c.c_char_p

    def send(phase, frame=1):
        err = live(str(folder), b'', b'|persp|perspShape', phase, frame, 16 / 9)
        assert not err, err

    def material():
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        node = cmds.shadingNode('standardSurface', asShader=True)
        cmds.connectAttr(node + '.outColor', sg + '.surfaceShader')
        return sg

    plane = cmds.polyPlane(sx=200, sy=200, ch=False)[0]
    cmds.polySoftEdge(plane, angle=0, ch=False)
    cube = cmds.polyCube(ch=False)[0]
    moving = cmds.polyCube(ch=False)[0]
    cmds.sets([plane, cube, moving], edit=True, forceElement=material())
    cmds.sets(cube + '.f[0]', edit=True, forceElement=material())
    for frame, x in ((1, 0), (2, 5)):
        cmds.setKeyframe(moving, attribute='translateX', time=frame, value=x)
    cmds.currentTime(1)
    vp.sync(True)
    try:
        send(0)
        for frame in (1, 2):
            cmds.currentTime(frame)
            send(1, frame)
    finally:
        send(3)

    # Two complete 32K blocks plus a remainder. Exclude open borders.
    edges = struct.Struct('<3fI3fI')
    data = (folder / 'hardStatic').read_bytes()
    version, count = struct.unpack_from('<IQ', data)
    assert version == 0x52505604 and count == 2 * 200 * 199 + 12
    assert len(data) == 12 + edges.size * count
    # The four edges bordering the cube's separately assigned face keep
    # both material IDs through capture.
    assert sum(a != b for _, _, _, a, _, _, _, b in edges.iter_unpack(data[12:])) == 4

    # Moving edges follow the camera, vertex and instance vectors in frame v4.
    tail = 12 * edges.size
    for frame, x in ((1, 0), (2, 5)):
        data = (folder / f'frame{frame}').read_bytes()
        assert struct.unpack_from('<Q', data, -tail - 8) == (12,)
        assert {e[i] for e in edges.iter_unpack(data[-tail:]) for i in (0, 4)} == {x - .5, x + .5}
    print('PASS live static edge blocks, material seams and animated edges')


if __name__ == '__main__':
    maya.standalone.initialize()
    try:
        with tempfile.TemporaryDirectory() as directory:
            check(Path(directory))
    finally:
        try:
            from reatoon import toon_viewport as vp
            vp.unregister()
        finally:
            maya.standalone.uninitialize()
