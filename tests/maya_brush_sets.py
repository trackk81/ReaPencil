"""Optional Brush Studio Sets 1.3 regression with an isolated Maya 2025 profile.

    mayapy -s -B tests/maya_brush_sets.py path/to/toon.ma

Use the original 24-material postbox sample. This checks the parameters sent
to the native RTX bridge. It never saves the sample or launches a viewer.
"""
import ctypes
import hashlib
import os
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
CTRL = 'main_set_Settings.'
SWITCHES = ('BrushEnabled', 'HatchEnabled', 'ShadowEnabled')


def check(scene):
    from maya import cmds
    from reatoon import osl_bake, osl_gpu, osl_preview, toon_viewport as vp

    cmds.loadPlugin('mtoa', quiet=True)
    cmds.file(scene.as_posix(), open=True, force=True, prompt=False, executeScriptNodes=False,
              loadReferenceDepth='none')
    cmds.undoInfo(state=True)
    assert tuple(cmds.getAttr(CTRL + attr) for attr in SWITCHES) == (True, False, False)
    assert cmds.getAttr(CTRL + 'NormalRadius') == 0
    assert cmds.getAttr(CTRL + 'NormalPaint') == 1
    dll = ROOT / 'plug-ins/2025/reaPencilToon.mll'
    vp._plugin = cmds.loadPlugin(str(dll), quiet=True)[0]
    vp._library = lib = ctypes.CDLL(str(dll))
    vp._bind_abi(lib)
    lib.rp_toon_shader_progress(0)
    lib.rp_toon_set_shader(str(ROOT / 'scripts/reatoon/shaders/ai_toon_surface.ogsfx').encode())
    lib.rp_toon_set_enabled(1)
    vp._apply_rtx_options()
    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(vp, '_live_owner', SimpleNamespace(changed=False)))
            # This scene contains no image nodes. Even a failed bake attempt
            # or a swallowed exception in a fallback branch must fail here.
            guards = []
            for obj, name in ((osl_bake, 'run'), (osl_preview, '_native'),
                              (osl_preview._baker, 'request'), (vp, '_upload_texture_array'),
                              (vp, '_universal_sample_shading_node'), (cmds, 'colorAtPoint')):
                guard = stack.enter_context(patch.object(obj, name, side_effect=AssertionError(name)))
                guards.append(guard)
            vp.sync(True)
            exercise(cmds, vp, osl_gpu)
            for guard in guards:
                guard.assert_not_called()
            assert vp._next_tex_id == 0
    finally:
        vp.unregister()


def exercise(cmds, vp, gpu):
    groups = set(gpu.current_specs())
    assert len(groups) == 24, groups
    assert {'BS_Postbox_Postal_PlasterSG', 'BS_Postbox_Postal_VermilionSG'} <= groups

    def value(name):
        return cmds.getAttr(CTRL + name)

    def verify():
        brush, hatch, shadow = map(value, SWITCHES)
        specs = gpu.current_specs()
        assert set(specs) == groups
        expected = (31,) * brush + (34,) * (hatch + shadow)
        uv = (hatch and value('HatchSpace') == 2) or (shadow and value('ShadowHatchSpace') == 2)
        for sg, spec in specs.items():
            assert spec, sg
            layers = spec.get('rtx_proj_layers') or ()
            ops = tuple(row[6] >> 24 for row in layers if (row[6] >> 24) in (31, 34))
            assert ops == expected, (sg, ops, expected)
            assert len(layers) == 5 * brush + 2 * hatch + 3 * shadow, (sg, len(layers))
            if layers:
                assert (layers[-1][6] >> 24 == 35) == uv
            if brush:
                flags = layers[0][6]
                assert (flags & 7) == value('Inspect')
                assert bool(flags & 8) == (value('NormalRadius') <= .0001)
                for index, key in ((0, 'Amount'), (1, 'BrushSize'), (8, 'NormalPaint'),
                                   (9, 'NormalRadius'), (10, 'PlaneJitter')):
                    assert abs(layers[1][0][index] - value(key)) < 1e-5, (sg, key, layers[1][0])
            offset = 5 * brush
            for prefix, enabled in (('', hatch), ('Shadow', shadow)):
                if not enabled:
                    continue
                header, params = layers[offset:offset + 2]
                flags = header[6]
                view = value(prefix + 'HatchInspect')
                assert (flags & 3) == value(prefix + 'HatchSpace')
                assert ((flags >> 7) & 3) == int(bool(prefix))
                assert ((flags >> 2) & 7) == view and bool(flags & 32) == bool(view)
                assert bool(flags & 64) == (brush and not prefix)
                assert header[1] == value(prefix + 'InkColor')[0]
                assert abs(params[0][6] - value(prefix + 'HatchWidth')) < 1e-5
                if prefix:
                    mask = layers[offset + 2][0]
                    assert mask[2] == value('CastKeyShadow')
                    assert abs(mask[0] - value('CastAmount')) < 1e-5
                offset += 3 if prefix else 2

    def sync(label):
        missing = groups - vp._dirty_sgs
        assert not missing, ('missing callbacks', label, missing)
        vp.sync()
        verify()

    def set_value(name, new):
        plug = name if '.' in name else CTRL + name
        if isinstance(new, tuple):
            cmds.setAttr(plug, *new, type='float3')
        else:
            cmds.setAttr(plug, new)

    def edit(name, new):
        set_value(name, new)
        sync(name)

    verify()
    for key, new in (('NormalPaint', .43), ('NormalRadius', 1.8), ('NormalRadius', 0.),
                     ('NormalPaint', 1.), ('BrushSize', .61), ('PlaneJitter', .12), ('Amount', .6)):
        edit(key, new)
    for mode in (1, 2, 3, 4, 5, 0):
        edit('Inspect', mode)

    # Visit every three-switch combination, changing only one input per edit.
    states = set()
    for key in ('BrushEnabled', 'HatchEnabled', 'BrushEnabled', 'ShadowEnabled',
                'BrushEnabled', 'HatchEnabled', 'BrushEnabled', 'ShadowEnabled'):
        edit(key, not value(key))
        states.add(tuple(map(value, SWITCHES)))
    assert len(states) == 8
    cmds.undo()
    sync('undo')
    assert value('ShadowEnabled')
    cmds.redo()
    sync('redo')
    assert not value('ShadowEnabled')

    edit('HatchEnabled', True)
    edit('ShadowEnabled', True)
    for key, new in (('InkColor', (.25, .5, .125)), ('ShadowInkColor', (.5, .125, .25)),
                     ('HatchWidth', .23), ('ShadowHatchWidth', .13),
                     ('HatchSpace', 2), ('HatchSpace', 0), ('ShadowHatchSpace', 2),
                     ('ShadowHatchSpace', 3), ('HatchInspect', 1), ('HatchInspect', 0),
                     ('ShadowHatchInspect', 3), ('ShadowHatchInspect', 0), ('CastAmount', .54),
                     ('Inspect', 1), ('Inspect', 5), ('Inspect', 0),
                     ('Postbox_Postal_Bounce_Shape0.aiCastShadows', True)):
        edit(key, new)

    # Simulate polling an unselected controller while the panel is pinned.
    fields = vp._active_osl_drivers()
    node = CTRL.rstrip('.')
    controls = {*SWITCHES, 'NormalRadius', 'NormalPaint', 'BrushSize', 'HatchWidth',
                'ShadowHatchWidth', 'Amount', 'InkColor', 'ShadowInkColor'}
    missing = controls.difference(fields[node])
    assert not missing, ('missing drag controls', missing)
    for key, new in (('NormalRadius', .42), ('NormalRadius', 0.), ('Amount', .76),
                     ('ShadowInkColor', (.125, .25, .5))):
        before = vp._drag_snapshot(node, 'network', fields)
        set_value(key, new)
        assert vp._drag_snapshot(node, 'network', fields) != before, key
        vp._live_owner.changed = False
        vp._note_drag(node)
        assert vp._live_owner.changed
        sync('drag ' + key)
    vp._finish_live_drag()
    sync('drag release')

    # The standalone profile has no model panel. Dispatch the same time
    # callback as a visible preview, without forcing a whole scene rebuild.
    from reatoon import preview_renderers
    with patch.object(preview_renderers, 'any_override_active', return_value=True):
        for frame, on in ((101, 1), (102, 0)):
            cmds.setKeyframe(CTRL + 'BrushEnabled', time=frame, value=on)
        vp.sync()
        for frame in (102, 101):
            cmds.currentTime(frame)
            vp._on_time_changed()
            sync(frame)
            assert value('BrushEnabled') == (frame == 101)


if __name__ == '__main__':
    if len(sys.argv) == 2:
        path = Path(sys.argv[1]).resolve(strict=True)
        digest = hashlib.sha256(path.read_bytes()).digest()
        with tempfile.TemporaryDirectory(prefix='rea-sets-') as tmp:
            env = dict(os.environ, MAYA_APP_DIR=tmp, MAYA_SKIP_USERSETUP_PY='1',
                       MAYA_DISABLE_CIP='1', MAYA_VP2_DEVICE_OVERRIDE='VirtualDeviceGLCore')
            result = subprocess.run([sys.executable, '-s', '-B', str(Path(__file__).resolve()),
                                     '--worker', str(path)], cwd=tmp, env=env)
            assert hashlib.sha256(path.read_bytes()).digest() == digest
        sys.exit(result.returncode)
    if len(sys.argv) != 3 or sys.argv[1] != '--worker':
        sys.exit(__doc__)
    sys.path.insert(0, str(ROOT / 'scripts'))
    import maya.standalone
    maya.standalone.initialize(name='python')
    try:
        check(Path(sys.argv[2]))
    finally:
        maya.standalone.uninitialize()
    print('PASS Brush Studio Sets with 24 materials, 8 switch combinations, drags, undo, keys, no bake')
