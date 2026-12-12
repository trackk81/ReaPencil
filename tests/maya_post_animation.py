"""Run with Maya 2025 mayapy from the repository root."""
from pathlib import Path
import sys
import tempfile

import maya.standalone

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
maya.standalone.initialize()
from maya import cmds
from reatoon import post_process as pp, post_animation as anim


def check_playback_options():
    from unittest.mock import Mock, patch
    from reatoon import toon_viewport as vp

    # Use an isolated optionVar so tests never overwrite artist preferences.
    option = 'reaPencilTestPlaybackMode'
    overlap = 'reaPencilTestPlaybackOverlap'
    wave = 'reaPencilTestWavePlayback'
    with patch.object(vp, 'PLAYBACK_MODE_OPTION', option), patch.object(
            vp, 'PLAYBACK_OVERLAP_OPTION', overlap), patch.object(
            vp, 'WAVE_OPTION', wave), patch.object(vp, '_library', Mock()) as lib:
        cmds.optionVar(remove=wave)
        cmds.optionVar(remove=overlap)
        cmds.optionVar(remove=option)
        original_dlss = vp.rtx_dlss_mode()
        try:
            assert vp.playback_mode() == 0
            assert vp.wave_playback() == 0
            for mode in (1, 2, 3, 4, -1, 5, 0):
                vp.set_wave_playback(mode)
                expected = mode if 1 <= mode <= 4 else 0
                assert vp.wave_playback() == expected
                lib.rp_toon_wave_mode.assert_called_with(expected)
            assert vp.playback_overlap()
            vp.set_playback_overlap(False)
            lib.rp_toon_set_playback_overlap.assert_called_with(0)
            for requested, expected in ((1, 1), (2, 2), (3, 2), (-1, 0)):
                vp.set_playback_mode(requested)
                assert vp.playback_mode() == expected
                lib.rp_toon_set_playback_mode.assert_called_with(expected)
            vp.set_playback_performance(True)
            assert vp.playback_mode() == 2
            vp.set_playback_performance(False)
            assert vp.playback_mode() == 0
            assert vp.rtx_dlss_mode() == original_dlss
            assert not vp.playback_overlap()
            vp.set_playback_overlap(True)
            lib.rp_toon_set_playback_overlap.assert_called_with(1)
        finally:
            cmds.optionVar(remove=option)
            cmds.optionVar(remove=overlap)
            cmds.optionVar(remove=wave)
    print('PASS playback quality default, preset selection and saved DLSS mode')


def check():
    check_playback_options()
    cmds.file(new=True, force=True)
    cmds.currentTime(1)
    pp.sync_from_scene()
    cfg = pp.get_settings()
    cfg['enabled'] = True
    pp.apply_settings(cfg)
    node = pp.find_scene_node()
    assert not anim.plugs('exposure')
    assert pp.load_from_scene() == (cfg, True)
    for k in cfg:
        if k != 'version':
            anim.key_channels(anim.plugs(k, True))
    cmds.currentTime(11)
    cmds.autoKeyframe(state=True)
    pp.apply_settings(dict(cfg, exposure=3., gain=[2., 2., 2.], fog_enabled=True))
    cmds.autoKeyframe(state=False)
    path = anim.plugs('exposure')[0]
    assert cmds.keyframe(path, q=True, vc=True) == [0., 3.]
    cmds.currentTime(6)
    assert abs(pp.get_settings()['exposure'] - 1.5) < 1.e-5
    assert abs(pp.get_settings()['gain'][1] - 1.5) < 1.e-5
    assert not pp.get_settings()['fog_enabled']
    anim.key_channels([path])
    assert cmds.keyframe(path, q=True, keyframeCount=True) == 3
    anim.key_channels([path], remove=True)
    assert cmds.keyframe(path, q=True, keyframeCount=True) == 2

    camera, shape = cmds.camera()
    target = cmds.spaceLocator()[0]
    focus = shape + '.focusDistance'
    cmds.setAttr(focus, 12.)
    anim.key_channels([focus])
    cmds.setAttr(target + '.tz', -55.)
    anim.follow(focus, target)
    assert abs(cmds.getAttr(focus) - 55.) < .001
    cmds.setAttr(camera + '.tz', 10.)
    assert abs(cmds.getAttr(focus) - 65.) < .001
    with tempfile.TemporaryDirectory() as tmp:
        scene = str(Path(tmp) / 'animated.ma')
        cmds.file(rename=scene)
        cmds.file(save=True, type='mayaAscii')
        cmds.file(new=True, force=True)
        assert not anim.plugs('gain')
        cmds.file(scene, open=True, force=True)
        assert anim.plugs('exposure') == [path]
        cmds.currentTime(11)
        assert abs(pp.get_settings()['exposure'] - 3.) < .001
        assert pp.get_settings()['fog_enabled']
        assert abs(cmds.getAttr(focus) - 65.) < .001
        anim.follow(focus)
        assert cmds.keyframe(focus, q=True, vc=True) == [12.]
        assert not cmds.ls('reaFocus*')
        cmds.file(new=True, force=True)
    print('PASS post keys, RGB, stepped flags, Auto Key, scene roundtrip, focus follow and restore')


try:
    check()
finally:
    anim.uninstall()
    maya.standalone.uninitialize()

