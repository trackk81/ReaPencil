"""Optional Maya 2025 regression for a shared Brush Studio Sets material.

    mayapy -s -B tests/maya_shared_osl.py path/to/AllLayers_Sets.ma

Run in a private standalone process. Observe the real RTX bridge while
editing the sample in memory. Never save the scene or launch a viewer.
"""
import ctypes
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SG = 'BS_Paper_IvorySG'
CTRL = 'main_set_Settings'
SWITCHES = ('BrushEnabled', 'HatchEnabled', 'ShadowEnabled')
SHAPES = {'|Ivory_Orb|Ivory_OrbShape', '|Ground|GroundShape'}


def uploads(stack, vp, lib):
    """Mirror actual slots, retaining targets during in-place updates."""
    slots = {}
    begin, edit = lib.rp_toon_begin, lib.rp_toon_begin_material_update
    send = vp._push_bucket_to_cpp
    pending = None

    def reset():
        nonlocal pending
        slots.clear()
        pending = None
        return begin()

    def update(index):
        nonlocal pending
        pending = index
        return edit(index)

    def push(name, spec, targets):
        nonlocal pending
        ok = send(name, spec, targets)
        if ok:
            if pending is None:
                index = len(slots)
            else:
                index, pending = pending, None
                assert name == slots[index][0] and not targets
                targets = slots[index][1]
            slots[index] = name, targets, tuple(spec.get('rtx_proj_layers') or ())
        return ok

    stack.enter_context(patch.object(lib, 'rp_toon_begin', reset))
    stack.enter_context(patch.object(lib, 'rp_toon_begin_material_update', update))
    stack.enter_context(patch.object(vp, '_push_bucket_to_cpp', push))
    return slots


def exercise(cmds, vp, gpu, slots):
    def value(attr):
        return cmds.getAttr(CTRL + '.' + attr)

    def inverse(path):
        matrix = vp.om.MSelectionList().add(path).getDagPath(0).inclusiveMatrix()
        return tuple(vp.om.MMatrix() if matrix.isSingular() else matrix.inverse())

    original_groups = set(cmds.ls(type='shadingEngine'))
    assert all(map(value, SWITCHES))

    def verify():
        assert set(cmds.ls(type='shadingEngine')) == original_groups
        assert set(cmds.ls(cmds.sets(SG, query=True), long=True)) == SHAPES
        assert set(gpu.current_specs()) == {SG}
        brush, hatch, shadow = map(value, SWITCHES)
        expected = (31,) * brush + (34,) * (hatch + shadow)
        indices = vp._sg_bucket_indices(SG)
        active = {i for i, (_, targets, _) in slots.items() if targets != '__TOMBSTONE__'}
        assert active == set(indices) and len(active) == len(indices), (indices, active)
        if expected:
            assert SG in vp._object_space_sgs
            if len(set(map(inverse, SHAPES))) > 1:
                assert len(indices) == 2, indices
        names = {slots[i][0] for i in indices}
        assert SG in names and len(names) == len(indices), names
        seen = set()
        for i in indices:
            name, targets, layers = slots[i]
            headers = [row for row in layers if row[6] >> 24 in (31, 34)]
            actual = tuple(row[6] >> 24 for row in headers)
            assert actual == expected, (name, actual, expected)
            if brush:
                assert abs(layers[1][0][1] - value('BrushSize')) < 1e-6, name
            for path in targets.splitlines():
                assert path in SHAPES and path not in seen, (name, path)
                seen.add(path)
                matrix = inverse(path)
                for row in headers:
                    assert len(row[0]) == 16
                    assert max(abs(a - b) for a, b in zip(row[0], matrix)) < 1e-6, (
                        name, path, row[6] >> 24, row[0], matrix)
        assert seen == SHAPES
        return indices

    vp.sync(True)
    initial = verify()

    # Exercise controller polling and in-place updates of every native slot.
    fields = vp._active_osl_drivers()
    assert 'BrushSize' in fields[CTRL]
    with patch.object(vp._library, 'rp_toon_begin', side_effect=AssertionError('unneeded rebuild')):
        for size in (.17, .24, .15):
            old = vp._drag_snapshot(CTRL, 'network', fields)
            cmds.setAttr(CTRL + '.BrushSize', size)
            assert vp._drag_snapshot(CTRL, 'network', fields) != old
            vp._live_owner.changed = False
            vp._note_drag(CTRL)
            assert SG in vp._dirty_sgs and vp._live_owner.changed
            vp.sync()
            assert verify() == initial
    vp._finish_live_drag()
    vp.sync()
    verify()

    # Turn all three layers off, then rebuild them in the opposite order.
    for on, keys in ((False, SWITCHES), (True, reversed(SWITCHES))):
        for key in keys:
            cmds.setAttr(CTRL + '.' + key, on)
            assert SG in vp._dirty_sgs, key
            vp.sync()
            verify()
        if not on:
            # Reopening with every layer off has no object-space layout yet.
            vp.sync(True)
            verify()

    # The two paths coincide temporarily, then diverge again. Non-uniform
    # scale and rotation also expose transpose or stale inverse errors.
    assert SG not in vp._dirty_sgs
    cmds.setAttr('Ivory_Orb.translateY', 0.)
    assert SG in vp._dirty_sgs, 'missing world-matrix callback'
    vp.sync()
    verify()
    for plug, val in (('Ivory_Orb.translateY', 2.75), ('Ground.scaleX', -1.7),
                      ('Ground.rotateZ', 24.), ('Ground.translateX', -.35)):
        cmds.setAttr(plug, val)
        vp._refresh_object_spaces()
        vp.sync()
        verify()

    # Ground is the first SG member. Its singular pose must not replace the
    # orb's object-space shader while compiling a fresh graph.
    cmds.setAttr('Ground.scaleX', 0.)
    vp.sync(True)
    verify()
    cmds.setAttr('Ground.scaleX', 1.)
    vp._refresh_object_spaces()
    vp.sync()
    verify()

    for frame, y in ((1, 1.), (2, 3.)):
        cmds.setKeyframe('Ivory_Orb.translateY', time=frame, value=y)
    for frame, y in ((2, 3.), (1, 1.)):
        cmds.currentTime(frame)
        assert cmds.getAttr('Ivory_Orb.translateY') == y
        vp._refresh_object_spaces()
        vp.sync()
        verify()

    # Remove and restore a member without forcing a scan. Old slots must
    # stay out of the live shader target set while the member is detached.
    cmds.sets('GroundShape', edit=True, forceElement='initialShadingGroup')
    vp.sync()
    remaining = vp._sg_bucket_indices(SG)
    assert len(remaining) == 1 and slots[remaining[0]][1] == '|Ivory_Orb|Ivory_OrbShape'
    cmds.sets('GroundShape', edit=True, forceElement=SG)
    vp.sync()
    verify()

    # Exceed the previous 512-layer limit without introducing any new SGs.
    # The native query now exposes addressability, not initial allocation.
    assert gpu._layer_limit() > 8192
    for i in range(54):
        mesh = cmds.polyCube(constructionHistory=False)[0]
        cmds.setAttr(mesh + '.translateX', i + 1.)
        cmds.sets(mesh, edit=True, forceElement=SG)
    vp.sync(True)
    indices = vp._sg_bucket_indices(SG)
    assert len(indices) == 56
    assert 512 < sum(len(slots[i][2]) for i in indices) <= gpu._layer_limit()
    for i in indices:
        _, path, layers = slots[i]
        headers = [row for row in layers if row[6] >> 24 in (31, 34)]
        assert len(headers) == 3 and all(row[0] == inverse(path) for row in headers)


def check(scene):
    from maya import cmds
    from reatoon import osl_bake, osl_gpu, osl_preview, toon_viewport as vp

    cmds.loadPlugin('mtoa', quiet=True)
    cmds.file(scene.as_posix(), open=True, force=True, prompt=False,
              executeScriptNodes=False, loadReferenceDepth='none')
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
            slots = uploads(stack, vp, lib)
            guards = []
            for obj, name in ((osl_bake, 'run'), (osl_preview, '_native'),
                              (osl_preview._baker, 'request'), (vp, '_upload_texture_array'),
                              (vp, '_universal_sample_shading_node'), (cmds, 'colorAtPoint')):
                guards.append(stack.enter_context(patch.object(obj, name, side_effect=AssertionError(name))))
            exercise(cmds, vp, osl_gpu, slots)
            for guard in guards:
                guard.assert_not_called()
            assert vp._next_tex_id == 0
    finally:
        vp.unregister()


if __name__ == '__main__':
    if len(sys.argv) == 2:
        path = Path(sys.argv[1]).resolve(strict=True)
        digest = hashlib.sha256(path.read_bytes()).digest()
        with tempfile.TemporaryDirectory(prefix='rea-shared-osl-') as tmp:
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
    print('PASS shared SG, independent brush and hatch spaces, drags, switches, transforms, keys, reassignment, no bake')
