"""Maya 2025 tests for OSL controller drags in a private, unsaved scene."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import os
import subprocess
import sys
import tempfile


def check():
    import numpy as np
    from maya import cmds
    from PySide6 import QtCore, QtWidgets
    from reatoon import toon_viewport as vp, osl_preview
    cmds.loadPlugin('mtoa', quiet=True)
    import mtoa.core
    mtoa.core.createOptions()
    from mtoa.osl import OSLSceneModel
    code = """shader SliderTest(float Intensity=.4, color Tint=.2,
                  output color Dye=0, output float Roughness=0)
              { Dye = Tint * Intensity; Roughness = u * Intensity; }"""
    ctrl = cmds.createNode('transform')
    unused = cmds.createNode('transform')
    cmds.addAttr(ctrl, longName='Strength', attributeType='double', defaultValue=.4)
    osl = cmds.createNode('aiOslShader')
    cmds.setAttr(osl + '.code', code, type='string')
    model = OSLSceneModel(code, osl)
    assert model.compileState, model.compilationErrors
    cmds.connectAttr(ctrl + '.Strength', osl + '.Intensity')
    cmds.addAttr(osl, longName='author', attributeType='message')
    cmds.connectAttr(unused + '.message', osl + '.author')
    mat = cmds.createNode('aiStandardSurface')
    cmds.connectAttr(osl + '.Dye', mat + '.baseColor')
    cmds.connectAttr(osl + '.Roughness', mat + '.specularRoughness')
    groups = []
    for _ in range(2):
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(mat + '.outColor', sg + '.surfaceShader')
        groups.append(sg)
        vp._register_sg_upstream(sg)
    assert not vp._active_osl_drivers()
    vp._active_sgs.update(groups)
    assert vp._active_osl_drivers() == {ctrl: ('Strength',)}, vp._active_osl_drivers()
    cmds.select(clear=True)
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    vp._library = MagicMock()
    vp._live_owner = owner = SimpleNamespace(changed=False)
    vp.rtx_enabled = lambda: True
    with patch.object(cmds, 'about', return_value=False):
        vp._install_live_drag()
        defer = osl_preview._dispatcher()
    drag = vp._drag_filter

    def press():
        drag.eventFilter(app, QtCore.QEvent(QtCore.QEvent.MouseButtonPress))

    def release():
        drag.eventFilter(app, QtCore.QEvent(QtCore.QEvent.MouseButtonRelease))

    def tick():
        with patch.object(app, 'mouseButtons', return_value=QtCore.Qt.LeftButton):
            drag.tick()

    try:
        press()
        assert ctrl in drag.snapshots and unused not in drag.snapshots
        # Results must reach the UI thread while the slider is still held.
        import threading
        deliveries = []
        def on_result(value):
            deliveries.append((value, threading.get_ident()))
        thread = threading.Thread(target=defer, args=(on_result, 7))
        thread.start()
        thread.join(timeout=3)
        assert not deliveries
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.MetaCall)
        assert deliveries == [(7, threading.get_ident())], (deliveries, threading.get_ident())
        assert drag.timer.isActive()
        tick()
        release()
        assert not owner.changed and not vp._drag_nodes
        press()
        cmds.setAttr(ctrl + '.Strength', .6)
        assert ctrl in vp._drag_nodes and vp._drag_sgs == set(groups)
        assert owner.changed
        owner.changed = False
        tick()
        assert not owner.changed, 'a polled callback should not publish twice'
        release()
        assert owner.changed and not vp._drag_nodes and not vp._drag_sgs

        # attrFieldSliderGrp can defer kAttributeSet until mouse release.
        # Suppress attribute callbacks and test the polling path alone.
        vp._remove_callbacks(vp._node_callbacks)
        vp._watched_node_keys.clear()
        owner.changed = False
        press()
        cmds.setAttr(ctrl + '.Strength', .8)
        assert not owner.changed
        tick()
        assert owner.changed and vp._drag_sgs == set(groups)
        owner.changed = False
        tick()
        assert not owner.changed
        release()
        assert owner.changed and not drag.timer.isActive() and not vp._drag_nodes
        owner.changed = False
        cmds.select(osl)
        press()
        cmds.setAttr(osl + '.Tint', .3, .5, .7, type='float3')
        tick()
        assert owner.changed and osl in vp._drag_nodes
        release()

        # An OSL shader shared by objects needs independent preview slots.
        def sample(node, port, depth):
            arr = np.ones((8, 8, 4), np.float32)
            arr[:4, :, :3] = cmds.getAttr(ctrl + '.Strength')
            return (1., 1., 1.), arr, ('osl-uv', (node, port, vp._compiling_sg), arr[0, 0, 0])

        def slots(group):
            with patch.object(vp, '_compiling_sg', group):
                _, pixels, sig = vp._evaluate_color_source(osl, out_plug='Dye')
                color = vp._upload_texture_array(pixels, ('tex2d', sig))
                packed = vp._packed_channels(None, None, osl, 'Roughness', None, None, None, None)[0]
                return color, packed

        with patch.object(vp, '_preview_cpu', True), patch.object(osl_preview, 'sample', sample):
            a, b = map(slots, groups)
            assert len(set(a + b)) == 4, (a, b)
            cmds.setAttr(ctrl + '.Strength', .2)
            assert slots(groups[0]) == a and slots(groups[1]) == b
        cmds.disconnectAttr(ctrl + '.Strength', osl + '.Intensity')
        for group in groups:
            vp._register_sg_upstream(group)
        assert not vp._active_osl_drivers()
        print('PASS pinned and selected OSL sliders, polling, release, Live redraw and per-SG texture reuse')
    finally:
        drag.stop()
        app.removeEventFilter(drag)
        vp._remove_callbacks(vp._node_callbacks)


if __name__ == '__main__':
    if sys.argv[1:] != ['--worker']:
        with tempfile.TemporaryDirectory(prefix='rea-osl-drag-') as tmp:
            result = subprocess.run(
                [sys.executable, '-s', '-B', str(Path(__file__).resolve()), '--worker'],
                cwd=tmp, env=dict(os.environ, MAYA_APP_DIR=tmp, MAYA_SKIP_USERSETUP_PY='1'))
        sys.exit(result.returncode)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
    import maya.standalone
    maya.standalone.initialize(name='python')
    try:
        check()
    finally:
        maya.standalone.uninitialize()
