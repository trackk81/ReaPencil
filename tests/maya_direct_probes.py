"""mayapy -s -B tests/maya_direct_probes.py — sparse Maya graph fallback."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))


def reference(cmds, node, uv):
    """Sample only the four filter taps, using Maya's normal evaluation time."""
    x = np.clip(uv, 0., 1.) * 256. - .5
    x0 = np.floor(x)
    available = set()
    result = np.zeros((len(uv), 3))
    for dx, dy in ((0,0), (1,0), (0,1), (1,1)):
        centers = (np.clip(x0 + [dx,dy], 0, 255) + .5) / 256.
        available.update(map(tuple, centers))
        taps = cmds.colorAtPoint(node, output='RGB', u=centers[:,0].tolist(), v=centers[:,1].tolist())
        color = np.clip(np.asarray(taps, np.float32).reshape(-1, 3), 0., 1.)
        weight = (1.-np.abs(x-x0-[dx,dy])).prod(axis=1)
        result += color * weight[:,None]
    return result, available


def run():
    from maya import cmds
    import maya.api.OpenMaya as om
    from reatoon import direct_maps, direct_settings, maya_brush_maps

    def context_time():
        now = om.MDGContext.current()
        return None if now.isNormal() else now.getTime().asUnits(om.MTime.uiUnit())

    cmds.optionVar(intValue=(direct_settings._BAKE_OPTION, 0))
    points = np.array([[.25,.6],[.03,.9],[.4,.57],[.92,.14],[.03,.9],[-.1,.1],[1.,1.]])
    targets = [cmds.shadingNode(kind, asTexture=True) for kind in ('fractal', 'noise', 'grid')]
    cmds.select(targets[0], replace=True)
    recorded = []
    original = cmds.colorAtPoint

    def counted(node, **kw):
        assert threading.current_thread() is threading.main_thread()
        assert set(kw) == {'output', 'u', 'v'} and kw['output'] == 'RGB'
        assert len(kw['u']) == len(kw['v']) <= 4096
        recorded.extend(zip(kw['u'], kw['v']))
        return original(node, **kw)

    def forbid_tile(*args, **kwargs):
        raise AssertionError('Legacy brush map tile requested')

    with patch.object(maya_brush_maps, '_sample', forbid_tile), ThreadPoolExecutor(1) as worker:
        for target in targets:
            # Gain is animated, forcing different time-dependent RGB values
            # even on a texture with a stationary noise function.
            for time, gain in ((1,.18), (12,.92)):
                cmds.setKeyframe(target+'.colorGainR', time=time, value=gain)
            cmds.currentTime(1)
            expected, allowed = reference(cmds, target, points)
            cmds.currentTime(12)
            later, _ = reference(cmds, target, points)
            assert not np.allclose(expected, later), target
            selection = cmds.ls(selection=True)
            recorded.clear()
            previous = om.MDGContext.current()
            with patch.object(cmds, 'colorAtPoint', counted):
                context = om.MDGContext(om.MTime(1, om.MTime.uiUnit()))
                context.makeCurrent()
                try:
                    texture = direct_maps.capture(target, cmds)
                finally:
                    previous.makeCurrent()
                assert texture['sampling'] == 'maya-points' and texture['frame'] == 1
                assert texture['batch'] and not recorded and 'pixels' not in texture
                initial = context_time()
                scene = {'brush_map_textures': {'target': texture}}
                result = direct_maps.submit(worker, lambda s: direct_maps.sample(texture, points), scene)
                rgb = result.result(timeout=10)
                assert context_time() == initial
                assert cmds.currentTime(q=True) == 12 and cmds.ls(selection=True) == selection
                assert len(recorded) == len(allowed) and set(recorded) == allowed
                print(target, 'unique taps', len(allowed), 'max delta', float(np.max(abs(rgb-expected))))
                np.testing.assert_allclose(rgb, expected, atol=1.e-5)

            # A failed probe must restore the caller's non-default context.
            outer = om.MDGContext(om.MTime(6, om.MTime.uiUnit()))
            outer.makeCurrent()
            try:
                with patch.object(cmds, 'colorAtPoint', side_effect=RuntimeError('probe cancelled')):
                    try:
                        direct_maps.sample(texture, points)
                    except RuntimeError as exc:
                        assert str(exc) == 'probe cancelled'
                    else:
                        raise AssertionError('Probe error was hidden')
                assert context_time() == 6.
            finally:
                previous.makeCurrent()
            assert cmds.currentTime(q=True) == 12
    print('PASS sparse DG probes, batch dispatch, animated values, context and selection preservation')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='rp-direct-', ignore_cleanup_errors=True) as tmp:
        os.environ.update(MAYA_APP_DIR=str(Path(tmp)/'prefs'), MAYA_SKIP_USERSETUP_PY='1',
                          MAYA_DISABLE_CIP='1', MAYA_DISABLE_CER='1')
        from maya import standalone
        standalone.initialize(name='python')
        try:
            run()
        finally:
            standalone.uninitialize()
