"""Run in mayapy after building reaPencilToon.mll. No user scene or UI required."""
import ctypes as c
from pathlib import Path
import struct
import sys
import tempfile

import maya.standalone


def check_follow(s):
    from maya import cmds
    from maya.api import OpenMaya as om
    callback = om.MEventMessage.addEventCallback('timeChanged', s.on_time)
    try:
        seek = s.folder/'followFrame'
        cmds.currentTime(s.first)
        (s.folder/'settings').write_text('1 1 1')
        s.sync_transport()
        assert seek.read_text() == '1 101'
        for frame in (102, 103, 105):
            cmds.currentTime(frame)
        s.sync_transport()
        assert seek.read_text() == '2 105'
        cmds.currentTime(s.first)
        s.sync_transport()
        s.sync_transport()
        assert seek.read_text() == '3 101'
        (s.folder/'settings').write_text('1 1 0')
        s.sync_transport()
        cmds.currentTime(160)
        s.sync_transport()
        assert seek.read_text() == '3 101'
        print('PASS first frame, coalesced seek, loop and disabled follow')
    finally:
        om.MMessage.removeCallback(callback)


def check(folder):
    from maya import cmds
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / 'scripts'))
    from reatoon import live_viewer, toon_viewport as vp

    cmds.loadPlugin('mtoa', quiet=True)
    asset = folder/'triangle.ass'
    asset.write_text("""polymesh
{
 name /triangle
 nsides 1 1 UINT
 3
 vidxs 3 1 UINT
 0 1 2
 vlist 3 1 VECTOR
 0 0 0 1 0 0 0 1 0
}
""", encoding='ascii')
    shape = cmds.createNode('aiStandIn')
    transform = cmds.listRelatives(shape, parent=True)[0]
    cmds.setAttr(shape+'.dso', asset.as_posix(), type='string')
    cmds.polyCube(ch=False)
    cmds.currentTime(160)
    cmds.undoInfo(stateWithoutFlush=True)
    lib = c.PyDLL(str(root/'plug-ins'/cmds.about(version=True)/'reaPencilToon.mll'))
    vp._bind_abi(lib)
    vp._library = lib
    vp.rtx_enabled = lambda: True
    lib.rp_toon_set_rtx_enabled(1)
    camera, shape = cmds.camera(name='cam_camera1')
    path = live_viewer._perspective_shape(camera)
    assert path == live_viewer._perspective_shape(shape) == cmds.ls(shape, long=True)[0]
    s = live_viewer.Session('', path, 101, 1102, 640, 360)
    s.folder = folder
    s.lib = lib
    s.bridge = lib.rp_live
    s.bridge.argtypes = [c.c_wchar_p, c.c_char_p, c.c_char_p, c.c_int, c.c_int, c.c_double]
    s.bridge.restype = c.c_char_p
    try:
        s.capture()
        s.send(5, 0)
        assert not s.still_stream and (folder/'instanceHold').is_file()
        assert [p.name for p in folder.glob('frame*')] == ['frame101']
        assert cmds.currentTime(q=True) == 160 and cmds.undoInfo(q=True, state=True)
        baseline = (folder/'instanceHold').read_bytes()
        assert (folder/'frame101').read_bytes() == baseline
        stride = int((folder/'lineLayout').read_text())

        def position_x(path):
            data = path.read_bytes()
            pos = 12 + stride
            assert struct.unpack_from('<QQ', data, pos) == (0, 1)
            return struct.unpack_from('<I12fB3xi', data, pos + 16)[4]

        cmds.setAttr(transform+'.translateX', 4.)
        out = folder/'pose'
        out.mkdir()
        s.evaluate_frame(101, out, pose=True)
        (out/'frame101').replace(folder/'frame101')
        assert position_x(folder/'frame101') == 4
        assert position_x(folder/'instanceHold') == 0
        cmds.undo()
        s.evaluate_frame(101, out, pose=True)
        assert position_x(out/'frame101') == 0
        # A partial update at a previously unseen time must be able to
        # sample without a frame102 file, or a full sampling fallback.
        s.patch_slots = {int((folder/'objects').read_text().split()[0])}
        s.evaluate_frame(102, out)
        assert s.object_frames == 1 and position_x(out/'frame102') == 0
        assert (folder/'instanceHold').read_bytes() == baseline
        print('PASS static ASS sharing, first-frame edit, Undo and partial update')
        check_follow(s)
    finally:
        s.send(3, 0)
        s.worker.shutdown()


if __name__ == '__main__':
    maya.standalone.initialize()
    try:
        with tempfile.TemporaryDirectory() as directory:
            check(Path(directory))
    finally:
        maya.standalone.uninitialize()
