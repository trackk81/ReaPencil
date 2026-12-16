"""Run via mayapy -s -B tests/maya_line_map_edits.py. Uses a private scene only."""
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'scripts'), str(ROOT)]


def exercise(folder,app):
    from maya import cmds
    from PySide6.QtGui import QImage
    from reatoon import brush_ui, line_editor, line_graph as graph
    from reatoon import maya_brush_maps as maps, preset_editor, direct_maps

    cmds.loadPlugin(str(ROOT/'plug-ins'/'reaPencil.py'), quiet=True)
    cmds.undoInfo(state=True)
    path = folder/'ink.png'

    def write(rgb):
        image = QImage(8, 8, QImage.Format_RGB32)
        image.fill(rgb)
        assert image.save(str(path))

    write(0xffff0000)
    node = maps.create_file_texture(str(path), cmds)
    descriptor = maps.binding(node, cmds, .7, 'map1')
    assert direct_maps.sample(direct_maps.capture(node, cmds), [[.5,.5]])[0,0] > .9
    line = graph.create_line()
    target = graph.create_line_set(line, overrides=dict(
        brush_preset=1, line_pattern=2, hidden_lines=True, hidden_style=dict(
            line_color=[.1,.2,.3], brush_preset=2, brush_maps={'width':descriptor},
            feature_brushes={'crease':dict(line_width=4., brush_maps={'color':descriptor})})))
    watch = maps.FileWatch()
    watch.reset([graph.get_settings(target)], cmds)
    cmds.file(rename=str(folder/'map.ma'))
    cmds.file(save=True, type='mayaAscii', force=True)
    assert not cmds.file(q=True, modified=True)
    write(0xff00ff00)
    # Guarantee a metadata change even on filesystems with coarse timestamps.
    stamp = path.stat().st_mtime + 2
    os.utime(path, (stamp,stamp))
    assert watch.poll(cmds) == {descriptor['uuid']}
    assert not cmds.file(q=True, modified=True), 'watching files must not edit the scene'
    assert maps.reload_map(descriptor, cmds) == descriptor['uuid']
    assert direct_maps.sample(direct_maps.capture(node, cmds), [[.5,.5]])[0,1] > .9
    print('PASS file replacement, read-only watch, explicit reload and Maya pixel check')

    assert brush_ui._resolved(target,True,'crease')['brush_preset'] == 2
    changed = []
    gallery = preset_editor.Gallery(target,lambda:changed.append(True),None,True,'crease')
    preset_editor._windows[target] = gallery
    assert len(gallery.cards) == len(preset_editor.presets.SHAPES)+len(preset_editor.presets.BRUSHES)
    gallery.tabs.setCurrentIndex(1)
    gallery.cards['brush',3].click()
    assert changed and brush_ui._resolved(target,True,'crease')['brush_preset'] == 3
    assert brush_ui._resolved(target,True)['brush_preset'] == 2
    assert brush_ui._resolved(target)['brush_preset'] == 1
    cmds.undo()
    gallery._on_undo()  # Maya scriptJobs are disabled in standalone.
    assert brush_ui._resolved(target,True,'crease')['brush_preset'] == 2
    assert gallery.cards['brush',2].isChecked()
    cmds.redo()
    gallery._on_undo()
    assert brush_ui._resolved(target,True,'crease')['brush_preset'] == 3
    assert gallery.cards['brush',3].isChecked()
    before = len(changed)
    control = gallery.brush_controls['brush_density']
    with patch.object(preset_editor.library,'load',wraps=preset_editor.library.load) as reads:
        control.sliderPressed.emit()
        control.setValue(.7)
        control.setValue(.3)
        control.sliderReleased.emit()
        reads.assert_not_called()
    assert len(changed) == before+1
    assert gallery.values()['brush_density'] == .3
    cmds.undo()
    assert gallery.values()['brush_density'] == 1.
    cmds.redo()
    assert gallery.values()['brush_density'] == .3
    gallery.reject()
    assert target not in preset_editor._windows
    app.processEvents()
    print('PASS real Qt cards, nested preset targeting, numeric slider, undo/redo and gallery cleanup')

    line_editor._nested_setting(target,True,'crease','profile_split_angle',55.)
    brush_ui.set_independent_hidden(target,False)
    assert not graph.get_settings(target).get('hidden_style')
    renamed = cmds.rename(node,'renamedInk')
    brush_ui.set_independent_hidden(target,True)
    for feature,channel in [(None,'width'),('crease','color')]:
        restored = brush_ui._resolved(target,True,feature)['brush_maps'][channel]
        assert restored == dict(descriptor,node=renamed), restored
    assert brush_ui._resolved(target,True,'crease')['profile_split_angle'] == 55.
    brush_ui.set_specific(target,True,'crease',False,{})
    brush_ui.set_specific(target,True,'crease',True,{})
    assert brush_ui._resolved(target,True,'crease')['brush_preset'] == 3
    assert brush_ui._resolved(target,True,'crease')['brush_maps']['color']['node'] == renamed
    print('PASS hidden and feature toggles retain profile controls, presets and renamed Maya texture links')


def main():
    with tempfile.TemporaryDirectory(prefix='ReaPencil-Map-',ignore_cleanup_errors=True) as tmp:
        folder = Path(tmp)
        os.environ.update(MAYA_APP_DIR=str(folder/'maya'), MAYA_SKIP_USERSETUP_PY='1',
                          MAYA_DISABLE_CIP='1', QT_QPA_PLATFORM='offscreen')
        # Standalone installs a non-widget QCoreApplication if initialized first.
        from PySide6 import QtWidgets
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        from maya import standalone
        standalone.initialize(name='python')
        try:
            exercise(folder,app)
        finally:
            standalone.uninitialize()


if __name__=='__main__':
    main()
