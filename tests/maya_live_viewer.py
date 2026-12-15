"""Run inside a disposable Maya 2025 session with a populated perspective panel."""
from pathlib import Path
from maya import cmds
from maya.api import OpenMayaUI
from PySide6 import QtCore
from reatoon import live_viewer


def check_preset_packets():
    """Validate the same raw buffer layout consumed by live_ink.hlsl in Maya."""
    from types import SimpleNamespace
    import numpy as np
    from reatoon import renderer, stroke_presets
    camera = renderer._camera(dict(position=[0, 0, 5], target=[0, 0, 0]), 128, 128)
    points = np.array([[[-1., 0., 0.], [0., 0., 0.]], [[0., 0., 0.], [1., 0., 0.]]])
    for kind, count in [('brush', 4), ('shape', 7)]:
        for index in range(1, count):
            style = stroke_presets.patch(kind, index)
            assert live_viewer._line_mode([style]) == 1
            assert live_viewer._line_mode([dict(feature_brushes={'intersection': style})]) == 1
            packed = SimpleNamespace(parts=[dict(count=2, settings=style, points=points, mesh_index=0)])
            raw = live_viewer._brush_packet(np.zeros((2,12), '<f4'), packed, {},
                                            np.arange(2), np.array([[0.,1.]]*2), camera)
            tag, n, end, offset = np.frombuffer(raw, '<u4', count=4)
            assert tag == 0x42525631 and n == 2 and raw.nbytes % 48 == 16
            assert offset == 16 + n*96 and end <= raw.nbytes
            params = np.frombuffer(raw, '<f4', count=24, offset=offset+48).reshape(2,12)
            assert params[0, 1] == params[1, 0] > 0
            assert (params[:, 3 if kind == 'brush' else 2] == index).all()
            if kind == 'brush':
                start, length = params.view('<u4')[0,9:11]
                knots = np.frombuffer(raw, '<f4', count=length, offset=start)
                expected = stroke_presets._noise(np.arange(length), index*97)
                np.testing.assert_allclose(knots, expected, atol=1e-6)
        assert live_viewer._line_mode([stroke_presets.patch(kind, count)]) == 2
    assert live_viewer._line_mode([dict(brush_preset=1, hidden_lines=True)]) == 2


def check_mesh_sync(session, mesh, operator, attr='translateY'):
    """Run on a disposable static shot with a polyMoveVertex history node.

    Exercise both notification paths without polling the EXE or saving Maya.
    Use a single action per event-loop turn so a previous dirty input cannot
    accidentally satisfy the next assertion.
    """
    import time
    path = cmds.ls(mesh,long=True)[0]
    plug = operator+'.'+attr
    initial = cmds.getAttr(plug)
    assert session.still_stream and session.auto and cmds.undoInfo(q=True,state=True)
    actions = iter([
        lambda: cmds.move(0,1,0,path,relative=True),
        cmds.undo,
        lambda: cmds.setAttr(plug,initial+1),
        cmds.undo,
        cmds.redo,
        cmds.undo,
    ])

    def step():
        action = next(actions,None)
        if action is None:
            assert cmds.getAttr(plug)==initial
            print('Live transform, history and undo revisions passed')
            return
        previous = session.shape_revision
        deadline = time.monotonic()+10
        action()
        cmds.refresh(force=True,currentView=True)

        def wait_for_viewer():
            assert session.process.poll() is None and not session.ink_error
            if session.shape_revision>previous and not (session.folder/f'shape{session.shape_revision}').exists():
                QtCore.QTimer.singleShot(250,step)
                return
            assert time.monotonic()<deadline, (action,previous,session.last_status)
            QtCore.QTimer.singleShot(50,wait_for_viewer)
        wait_for_viewer()
    step()


def check_animated_look(session, sg, done):
    """Exercise the real EXE in a disposable animated Maya session (test=True)."""
    import re
    import time
    folder = session.scene_dir or session.folder
    stamp = {path: path.stat().st_mtime_ns for path in folder.glob('frame*')}
    assert len(stamp) == session.last - session.first + 1 > 1
    assert not session.follow and not session.pending
    before = session.scene_version, session.generation, cmds.currentTime(q=True)
    plug = sg + ('.aiSurfaceShader' if cmds.objExists(sg+'.aiSurfaceShader') else '.surfaceShader')
    original = cmds.connectionInfo(plug, sourceFromDestination=True)
    flat = cmds.shadingNode('aiFlat', asShader=True)
    noise = cmds.shadingNode('aiNoise', asTexture=True)
    steps = iter([
        ('surface', lambda: cmds.connectAttr(flat+'.outColor', plug, force=True)),
        ('color', lambda: cmds.setAttr(flat+'.color', 1., 0., 1., type='double3')),
        ('connect', lambda: cmds.connectAttr(noise+'.outColor', flat+'.color')),
        ('edit', lambda: cmds.setAttr(noise+'.color1', 0., 1., 0., type='double3')),
        ('disconnect', lambda: cmds.disconnectAttr(noise+'.outColor', flat+'.color')),
    ])
    def advance():
        step = next(steps, None)
        if not step:
            if original:
                cmds.connectAttr(original, plug, force=True)
            cmds.delete(flat, noise)
            done()
            return
        label, action = step
        revision = session.revision + 1
        start = time.time_ns() // 1000
        action()
        def poll():
            assert session.process.poll() is None
            assert before == (session.scene_version, session.generation, cmds.currentTime(q=True))
            assert not session.pending and not session.motion and not session.scene_due
            assert time.time_ns() // 1000 - start < 5000000, label
            text = (session.folder/'viewer.log').read_text(errors='replace')
            hit = re.search(r'look presented %d frame ([0-9]+) us ([0-9]+)' % revision, text)
            if not hit:
                QtCore.QTimer.singleShot(10, poll)
                return
            assert all(path.stat().st_mtime_ns == modified for path, modified in stamp.items())
            print(label, (int(hit.group(2))-start)/1000, 'ms to present')
            QtCore.QTimer.singleShot(50, advance)
        QtCore.QTimer.singleShot(10, poll)
    advance()


def check(panel='modelPanel4'):
    """Capture the playback range, then verify the independent renderer and a light edit."""
    check_preset_packets()
    view = OpenMayaUI.M3dView.getM3dViewFromModelPanel(panel)
    first = int(cmds.playbackOptions(q=True, minTime=True))
    last = int(cmds.playbackOptions(q=True, maxTime=True))
    saved = cmds.currentTime(q=True)
    undo = cmds.undoInfo(q=True, state=True)
    light = next(n for n in cmds.ls(type='directionalLight')
                 if cmds.getAttr(n + '.intensity', settable=True))
    plug = light + '.intensity'
    original = cmds.getAttr(plug)
    session = live_viewer.launch(panel, view.getCamera().fullPathName(), first, last,
                                 view.portWidth(), view.portHeight(), test=True)
    folder = Path(session.folder)
    assert saved == cmds.currentTime(q=True)
    assert undo == cmds.undoInfo(q=True, state=True)
    still=(folder/'still').exists()
    assert len(list(folder.glob('frame*'))) == (1 if still else last - first + 1)
    if still:
        assert session.still_stream or (folder/'instanceHold').is_file()
        assert not session.follow
        assert int((folder/'still').read_text())==round(saved)
    timer = QtCore.QElapsedTimer()
    timer.start()

    prefix = 'lines'
    line_requested = False

    def poll():
        nonlocal line_requested, prefix
        try:
            assert session.process.poll() is None
            assert timer.elapsed() < 360000
            assert saved == cmds.currentTime(q=True)
            path = folder / 'viewer.log'
            log = path.read_text(errors='replace') if path.exists() else ''
            if still and not line_requested:
                assert 'loop ' not in log and not session.generation
            if ('fps revision 0' in log or (still and 'still frame ' in log)) and not session.revision and cmds.getAttr(plug) == original:
                if not line_requested:
                    # Only toggle the disposable EXE, never another open viewer.
                    import ctypes as c
                    from ctypes import wintypes as wt
                    user = c.windll.user32
                    targets = []

                    @c.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
                    def collect(hwnd, _):
                        pid = wt.DWORD()
                        user.GetWindowThreadProcessId(wt.HWND(hwnd), c.byref(pid))
                        if pid.value == session.process.pid:
                            name = c.create_unicode_buffer(128)
                            user.GetClassNameW(wt.HWND(hwnd), name, len(name))
                            if name.value == 'ReaPencilLive':
                                targets.append(hwnd)
                        return True

                    user.EnumWindows(collect, 0)
                    assert len(targets) == 1
                    if still:
                        assert user.PostMessageW(wt.HWND(targets[0]), 0x100, 32, 0)
                    assert user.PostMessageW(wt.HWND(targets[0]), 0x100, ord('L'), 0)
                    line_requested = True
                elif 'GPU line frame' in log:
                    mode = int((folder/'lineMode').read_text())
                    if mode:
                        assert session.ink_active and session.ink_vector == (mode == 1)
                        assert session.ink_done and not session.ink_error
                    else:
                        assert not session.ink_active and session.ink_job is None
                        assert not session.ink_done
                    prefix = 'vector' if mode == 1 else 'lines'
                    assert any(p.stat().st_size == session.width * session.height * 4
                               for p in folder.glob(prefix + '_0_fx*.rgba'))
                    cmds.setAttr(plug, original + 1)
            if 'fps revision 1' in log:
                assert any(folder.glob(f'{prefix}_1_fx*_{first}.rgba'))
                print('Live Viewer passed', log.splitlines()[-4:])
                cmds.setAttr(plug, original)
                session.close()
                return
            QtCore.QTimer.singleShot(250, poll)
        except Exception:
            cmds.setAttr(plug, original)
            session.close()
            raise

    poll()
    return session


def check_incremental_edits(session, actions, finished, timeout=20):
    """Run labelled edit callables on an isolated, already cached test viewer.

    Callers own scene setup and undo. Each action must change the rendered
    scene once. Check the viewer's actual Present and any pending mesh
    samples before starting another action.
    """
    import re
    import time
    folder = session.folder
    actions = iter(actions)
    def snapshot():
        return (session.generation, session.scene_version, cmds.currentTime(q=True),
                {p.name: p.stat().st_mtime_ns for p in folder.glob('frame*')})
    initial = snapshot()
    assert initial[-1] and not session.pending
    measured = []
    def advance():
        entry = next(actions, None)
        if entry is None:
            finished(measured)
            return
        label, action = entry
        expected = session.revision + 1
        start = time.time_ns() // 1000
        action()
        command_ms = (time.time_ns() // 1000 - start) / 1000
        def poll():
            assert session.process.poll() is None, label
            assert snapshot() == initial and not session.pending, label
            log = (folder/'viewer.log').read_text(errors='replace')
            hit = re.search(rf'look presented {expected} frame (\d+) us (\d+)', log)
            if hit and not session.samples:
                assert session.revision == expected, label
                measured.append((label, command_ms, (int(hit[2])-start)/1000, int(hit[1])))
                QtCore.QTimer.singleShot(250, advance)
                return
            assert time.time_ns() // 1000 - start < timeout * 1000000, label
            QtCore.QTimer.singleShot(75, poll)
        QtCore.QTimer.singleShot(100, poll)
    advance()


def check_live_fx(session, changes, done):
    """Run in a disposable viewer. Changes are (label, callable) pairs.

    Wait past the motion debounce after every edit, including selection-only
    events which must never enqueue a pose or animation capture.
    """
    folder = session.folder
    def snapshot():
        return (session.scene_version, session.generation, cmds.currentTime(q=True),
                {p.name:p.stat().st_mtime_ns for p in folder.glob('frame*')})
    initial = snapshot()
    assert initial[-1] and not session.pending
    actions = iter(changes)
    results = []

    def advance():
        pair = next(actions, None)
        if pair is None:
            done(results)
            return
        label, action = pair
        action()
        def verify():
            assert session.process.poll() is None, label
            assert session.folder == folder and snapshot() == initial, label
            assert not (session.pending or session.staged or session.motion or session.pose), label
            results.append((label, session.camera_revision, session.fx_version))
            QtCore.QTimer.singleShot(0, advance)
        QtCore.QTimer.singleShot(900, verify)
    advance()


def check_live_selection(session, objects, done):
    """Verify selection and transient DAG events in a disposable Maya session."""
    def temporary_nodes():
        camera = cmds.camera()[0]
        mesh = cmds.polyCube()[0]
        cmds.delete(camera, mesh)

    def restored(plug):
        value = cmds.getAttr(plug)
        cmds.setAttr(plug, not value if plug.endswith('.visibility') else value+1)
        cmds.setAttr(plug, value)

    changes = [('select '+obj, lambda obj=obj:cmds.select(obj, replace=True)) for obj in objects]
    changes += [('clear',lambda:cmds.select(clear=True)),('transient DAG',temporary_nodes)]
    for attr in ('visibility', 'translateX'):
        for obj in objects:
            plug = obj+'.'+attr
            if cmds.getAttr(plug,settable=True) and not cmds.connectionInfo(plug,isDestination=True):
                changes.append(('restore '+plug,lambda plug=plug:restored(plug)))
                break
    from reatoon import preview_renderers, toon_viewport
    slots = tuple(toon_viewport._sg_order)
    assert slots and toon_viewport._live_owner is session
    changes.append(('VP2 panel cleanup', preview_renderers.release_all_gpu))
    previous=session.revision
    def confirm(results):
        assert tuple(toon_viewport._sg_order)==slots, 'VP2 cleared Live material slots'
        assert session.revision==previous, 'selection triggered a material upload'
        done(results)
    check_live_fx(session,changes,confirm)


def check_transform_colors(folder, mixed, uniform):
    """Test-mode renders of an emissive red/blue cube, then an all-blue assignment."""
    import numpy as np
    for revision in [*mixed, *uniform]:
        path, = Path(folder).glob(f'{revision}_fx*.rgba')
        pixels = np.fromfile(path, dtype=np.uint8).reshape(-1,4).astype(int)
        red = (pixels[:,0] > pixels[:,2]+8).sum()
        blue = (pixels[:,2] > pixels[:,0]+8).sum()
        assert blue > 0 and (red > 0 if revision in mixed else red == 0), (revision,red,blue)


def check_cache_slider(session, frames):
    """Run synchronously in Maya after capture. Observe actual time-control paints."""
    import tempfile
    from PySide6 import QtWidgets
    from maya.api import OpenMaya
    start = cmds.currentTime(q=True)
    undo = cmds.undoInfo(q=True,state=True)
    slider = next(w for w in QtWidgets.QApplication.allWidgets() if w.objectName()=='TimeSlider')
    seen = []
    class Monitor(QtCore.QObject):
        def eventFilter(self, target, event):
            if event.type()==QtCore.QEvent.Paint:
                seen.append(cmds.currentTime(q=True))
            return False
    monitor = Monitor()
    controls = [slider]+slider.findChildren(QtWidgets.QWidget)
    for w in controls:
        w.installEventFilter(monitor)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            for frame in frames:
                session.evaluate_frame(frame,Path(tmp))
                assert (Path(tmp)/f'frame{frame}').stat().st_size > 4
                assert start == cmds.currentTime(q=True)
                assert OpenMaya.MDGContext.current().isNormal()
                assert undo == cmds.undoInfo(q=True,state=True)
                assert slider.updatesEnabled()
                slider.repaint()
        assert set(seen)=={start}, seen
    finally:
        for w in controls:
            w.removeEventFilter(monitor)


def check_hold_frames():
    """Run in a clean scene with a single linear hold."""
    node = cmds.createNode('transform')
    try:
        for t,v in ((1,0),(50,0),(100,5)):
            cmds.setKeyframe(node, at='translateX', t=t, v=v, itt='linear', ott='linear')
        name = cmds.listConnections(node+'.tx')[0]
        s = object.__new__(live_viewer.Session)
        s.first, s.last = 1, 100
        s.full = s.follow = s.force_pose = False
        s.previewed_frames = set()
        s.keys = {name:s.curve_data(name)}
        assert s.shared_frames() == set(range(2,51))
        cmds.setKeyframe(node, at='translateX', t=100, v=8, itt='linear', ott='linear')
        s.curves = {name}
        assert not s.needs_pose(1) and s.needs_pose(51)
        assert s.affected_frames() == set(range(51,101))
        cmds.connectAttr('time1.outTime', node+'.ty')
        assert not s.shared_frames()
    finally:
        cmds.delete(node)


def check_tangent_frames():
    """Verify the scheduled range covers every changed Maya sample."""
    node = cmds.createNode('transform')
    try:
        for t in range(1, 204, 5):
            cmds.setKeyframe(node, at='translateX', t=t, v=t % 7)
        name = cmds.listConnections(node+'.tx')[0]
        session = object.__new__(live_viewer.Session)
        session.first, session.last = 1, 203
        session.full = session.follow = session.force_pose = False
        session.previewed_frames = set()
        session.keys = {name:session.curve_data(name)}
        def samples():
            return [cmds.getAttr(node+'.tx', time=t) for t in range(1,204)]
        def check(action):
            before = samples()
            action()
            session.curves = {name}
            if action is distant:
                assert not session.needs_pose(10)
                assert session.needs_pose(100)
                session.follow = True
                assert session.needs_pose(10)
                session.follow = False
                session.force_pose = True
                assert session.needs_pose(10)
                session.force_pose = False
            frames = session.affected_frames()
            changed = {i for i,(a,b) in enumerate(zip(before,samples()),1) if abs(a-b)>1e-8}
            assert changed <= frames, (changed-frames, frames)
            return frames
        def distant():
            cmds.keyTangent(name,e=True,t=(101,101),outAngle=30)
        tangent = check(distant)
        assert tangent == set(range(96,107)), tangent
        assert not check(lambda:None)
        session.previewed_frames.add(19)
        assert check(lambda:None)=={19}
        assert not check(lambda:None)
        check(lambda:cmds.keyTangent(name,e=True,weightedTangents=True))
        check(lambda:cmds.keyTangent(name,e=True,t=(101,101),outWeight=2))
        check(lambda:cmds.keyTangent(name,e=True,t=(96,96),ott='step'))
        check(lambda:cmds.keyframe(name,e=True,t=(101,101),tc=102.5))
        check(lambda:cmds.cutKey(name,t=(102,103),clear=True))
        assert len(check(lambda:cmds.setInfinity(node+'.tx',poi='cycle')))==203
    finally:
        cmds.delete(node)


def check_unkeyed_pose():
    """Do not sample other times while any controller has an unkeyed override."""
    from maya.api import OpenMaya as om
    s = object.__new__(live_viewer.Session)
    s.draft_checks, s.draft_nodes = {}, {}
    s.draft_frames = set()
    s.draft_rebuild = False
    s.pending, s.staged = {9}, {1, 2}
    controls = [cmds.circle(ch=False)[0] for _ in range(2)]
    saved = cmds.currentTime(q=True)
    try:
        for node, attr in zip(controls, ('translateX', 'rotateY')):
            cmds.setKeyframe(node, attribute=attr, time=1, value=0)
            cmds.setKeyframe(node, attribute=attr, time=10, value=10)
        cmds.currentTime(1)
        for node, attr in zip(controls, ('translateX', 'rotateY')):
            cmds.setAttr(node+'.'+attr, 17)
            handle = om.MObjectHandle(om.MSelectionList().add(node).getDependNode(0))
            s.draft_checks[handle.hashCode()] = handle
        assert len(s.check_drafts()) == 2
        s.draft_frames.add(1)
        cmds.setKeyframe(controls[0], attribute='translateX')
        s.check_drafts()
        assert len(s.draft_nodes) == 1 and s.pending == {9}
        assert abs(cmds.getAttr(controls[1]+'.rotateY') - 17) < 1e-6
        cmds.currentTime(2)
        s.check_drafts()
        assert not s.draft_nodes and not s.draft_frames
        assert s.pending == {1,9} and s.staged == {2}
    finally:
        cmds.delete(controls)
        cmds.currentTime(saved)


def check_staging_invalidation():
    """A second curve edit must only invalidate affected staged frames."""
    def staged():
        session = object.__new__(live_viewer.Session)
        session.auto = True
        session.manual = session.live_pose = session.follow = False
        session.pending = {5,6}
        session.staged = {1,2,3,4}
        session.trace_sync = lambda reason:None
        return session

    s = staged()
    s.note_motion(curve_edit=True)
    s.queue({3,4,7,8})
    assert s.staged == {1,2} and s.pending == {3,4,5,6,7,8}
    s.note_motion(curve_edit=True)
    s.queue({9})
    assert s.staged == {1,2} and s.pending == set(range(3,10))
    s.note_motion()
    assert not s.staged and s.pending == set(range(1,10))
    s = staged()
    s.note_motion(curve_edit=True)
    s.queue({7},manual=True)
    assert not s.staged and s.pending == set(range(1,8))
    s = staged()
    s.auto = False
    s.note_motion(curve_edit=True)
    assert not s.staged and s.pending == set(range(1,7))


def check_keyed_post_scrub(session, frames):
    """Run on a disposable scene with direct post animation and integer times."""
    from reatoon import post_process as pp
    time = cmds.currentTime(q=True)
    session.update_post()
    assert session.fx_curves and session.fx_samples is not None
    initial = session.fx_version, session.generation, session.scene_version
    try:
        for frame in frames:
            cmds.currentTime(frame)
            pp.anim.evaluate()
            session.update_post()
            assert initial == (session.fx_version, session.generation, session.scene_version)
    finally:
        cmds.currentTime(time)
        pp.anim.evaluate()
        session.update_post()


def check_guide_motion():
    """A guide stops being cache-neutral as soon as it drives the scene."""
    from maya.api import OpenMaya as om
    session = object.__new__(live_viewer.Session)
    session.shape_nodes = {}
    session.focus_nodes = {}
    marker = cmds.spaceLocator()[0]
    offset = cmds.group(marker)
    cube = cmds.polyCube()[0]
    def obj(name):
        return om.MSelectionList().add(name).getDependNode(0)
    try:
        assert session.guide_only(obj(offset))
        curve = cmds.circle(constructionHistory=False)[0]
        cmds.parent(curve, offset)
        assert session.guide_only(obj(offset))
        cmds.setKeyframe(marker, attribute='translateX', time=1, value=3)
        assert session.guide_only(obj(offset))
        assert not session.guide_only(obj(cube))
        constraint = cmds.pointConstraint(marker, cube)
        assert not session.guide_only(obj(marker))
        assert not session.guide_only(obj(offset))
        assert session.guide_only(obj(offset), visibility=True)
        cmds.connectAttr(curve+'.visibility', cube+'.visibility')
        assert not session.guide_only(obj(offset), visibility=True)
        cmds.disconnectAttr(curve+'.visibility', cube+'.visibility')
        assert not session.guide_only(obj(cube), visibility=True)
        cmds.delete(constraint)
        assert session.guide_only(obj(offset))
        session.focus_nodes[om.MObjectHandle(obj(marker)).hashCode()] = {0}
        assert not session.guide_only(obj(offset))
    finally:
        cmds.delete(offset, cube)


def check_imager_motion():
    """An unconnected exposure key must not wake the geometry or look streams."""
    from maya.api import OpenMaya as om
    cmds.loadPlugin('mtoa', quiet=True)
    import mtoa.core
    mtoa.core.createOptions()
    session = object.__new__(live_viewer.Session)
    session.busy = session.changed = session.imager_changed = False
    session.fx_curves = set()
    session.imager_nodes = set()
    node = cmds.createNode('aiImagerExposure')
    root = 'defaultArnoldRenderOptions.imagers'
    slot = max(cmds.getAttr(root, multiIndices=True) or [-1]) + 1
    try:
        cmds.setKeyframe(node, attribute='exposure', time=1, value=1)
        curve = cmds.listConnections(node+'.exposure', source=True, destination=False)[0]
        obj = om.MSelectionList().add(curve).getDependNode(0)
        assert node not in set(session.active_imagers())
        session.on_curves([obj])
        assert not session.changed
        cmds.connectAttr(node+'.out', root+'[%d]' % slot)
        assert node in set(session.active_imagers()) and session.animated_imagers
        session.on_curves([obj])
        assert session.changed and session.imager_changed
    finally:
        cmds.delete(node)


def check_keyed_scalar_cache():
    """Editing keys at the current time must change both linked and nested results."""
    cmds.loadPlugin('mtoa', quiet=True)
    vp = live_viewer.vp
    shader = cmds.shadingNode('aiStandardSurface', asShader=True)
    reverse = cmds.createNode('reverse')
    try:
        time = cmds.currentTime(q=True)
        cmds.connectAttr(reverse+'.outputX', shader+'.metalness')
        for plug in (reverse+'.inputX', shader+'.coat', shader+'.opacityG'):
            cmds.setKeyframe(plug, time=time, value=.25)
        cmds.currentTime(time)
        def signature():
            return vp._linked_variant(shader, ('coat',), 'coat', shader)
        before = signature()
        assert vp._evaluate_color_source(reverse, out_plug='outputX')[0][0] == .75
        for plug in (reverse+'.inputX', shader+'.coat', shader+'.opacityG'):
            cmds.keyframe(plug, edit=True, time=(time,time), valueChange=.625)
        assert before != signature()
        assert vp._evaluate_color_source(reverse, out_plug='outputX')[0][0] == .375
        opacity = vp._opacity_channel(shader, lambda attr: attr)[-1]
        assert abs(opacity - .875) < 1e-6
    finally:
        cmds.delete(shader, reverse)


def check_material_key_motion():
    """Shader keys can bypass frame sampling only for look-only graphs."""
    from maya.api import OpenMaya as om
    from unittest.mock import patch
    vp = live_viewer.vp
    session = object.__new__(live_viewer.Session)
    session.changed = False
    shader = cmds.shadingNode('lambert', asShader=True)
    sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
    group = cmds.group(empty=True)
    try:
        cmds.connectAttr(shader+'.outColor', sg+'.surfaceShader')
        node = om.MSelectionList().add(shader).getDependNode(0)
        plug = om.MFnDependencyNode(node).findPlug('colorR', False)
        with patch.object(vp, '_active_sgs', set()), patch.object(
                vp, '_node_to_sgs', {}), patch.object(vp, '_attr_changed') as dirty:
            assert session.route_material_key(plug)
            assert not session.changed and not dirty.called
            cmds.connectAttr(shader+'.outColorR', group+'.scaleX')
            assert not session.route_material_key(plug)
            cmds.disconnectAttr(shader+'.outColorR', group+'.scaleX')
            vp._active_sgs.add(sg)
            assert not session.route_material_key(plug)
        with patch.object(vp, '_active_sgs', {sg}), patch.object(
                vp, '_node_to_sgs', {shader:{sg}}), patch.object(vp, '_attr_changed') as dirty:
            assert session.route_material_key(plug)
            assert session.changed and dirty.call_count == 1
            cmds.connectAttr(shader+'.outColorR', group+'.scaleX')
            session.changed = False
            assert not session.route_material_key(plug)
            assert session.changed and dirty.call_count == 2
    finally:
        cmds.delete(group, shader, sg)


def check_light_group_motion():
    """Nested lights use the look stream. A shared parent must still move meshes."""
    from maya.api import OpenMaya as om
    session = object.__new__(live_viewer.Session)
    session.light_parents = {}
    session.shape_nodes = {}
    session.busy = False
    group = cmds.group(empty=True)
    try:
        light = cmds.pointLight()
        cmds.parent(cmds.listRelatives(light, parent=True)[0], group)
        handle = om.MObjectHandle(om.MSelectionList().add(light).getDependNode(0))
        session.live_lamps = {handle.hashCode():handle}
        session.watch_light_parents()
        assert len(session.light_parents) == 2
        session.changed = session.lighting_changed = False
        session.light_time_dirty = True
        session.sync_light_time()
        assert not session.changed and not session.light_motion
        cmds.setKeyframe(light, attribute='intensity', time=1, value=3)
        session.watch_light_parents()
        session.light_time_dirty = True
        session.sync_light_time()
        assert session.changed and session.lighting_changed and session.light_motion
        session.changed = session.lighting_changed = False
        session.sync_light_time()
        assert not session.changed
        obj = om.MSelectionList().add(group).getDependNode(0)
        tx = om.MFnDependencyNode(obj).findPlug('translateX',False)
        session.changed = session.lighting_changed = False
        cmds.setAttr(group+'.translateX', 4)
        assert session.changed and session.lighting_changed
        assert session.route_light_edit(tx)
        cmds.cutKey(light, attribute='intensity', clear=True)
        cmds.setKeyframe(group, attribute='translateX', time=1, value=5)
        session.watch_light_parents()
        session.changed = session.lighting_changed = False
        session.light_time_dirty = True
        session.sync_light_time()
        assert session.changed and session.lighting_changed
        cube = cmds.polyCube()[0]
        cmds.parent(cube, group)
        assert not session.route_light_edit(tx)
        session.live_lamps.clear()
        session.watch_light_parents()
        assert not session.light_parents
    finally:
        for _,cb in session.light_parents.values():
            om.MMessage.removeCallback(cb)
        cmds.delete(group)


def check_parent_camera_motion():
    """Maya DAG camera sampling and shared-parent invalidation."""
    from maya.api import OpenMaya as om
    session = object.__new__(live_viewer.Session)
    rig = cmds.group(empty=True)
    try:
        transform,shape = cmds.camera()
        cmds.parent(transform,rig)
        shape = cmds.ls(shape,long=True)[0]
        assert not session.camera_has_motion(shape)
        cmds.setKeyframe(rig,attribute='translateX',time=1,value=0)
        cmds.setKeyframe(rig,attribute='translateX',time=10,value=5)
        assert session.camera_has_motion(shape)
        obj = om.MSelectionList().add(rig).getDependNode(0)
        identity = om.MObjectHandle(obj).hashCode()
        session.camera_nodes = {identity:{0,1}}
        session.focus_nodes = {}
        session.camera_dirty = set()
        session.shape_nodes = {}
        fn = om.MFnDependencyNode(obj)
        tx = fn.findPlug('translateX',False)
        assert session.route_camera_edit(tx)
        assert session.camera_dirty == {0,1}
        session.camera_dirty.clear()
        assert session.route_camera_edit(fn.findPlug('visibility',False))
        assert not session.camera_dirty
        session.shape_nodes[identity] = {'mesh'}
        assert not session.route_camera_edit(tx)
        assert session.camera_dirty == {0,1}
        assert not session.route_camera_edit(fn.findPlug('visibility',False))
    finally:
        cmds.delete(rig)


def check_live_focus_target():
    """A dedicated focus target moves the lens without queuing geometry."""
    from reatoon import post_animation
    from maya.api import OpenMaya as om
    camera,shape = cmds.camera()
    root = cmds.group(empty=True)
    offset = cmds.group(empty=True,parent=root)
    target = cmds.spaceLocator()[0]
    cmds.parent(target,offset)
    reader = cmds.createNode('decomposeMatrix')
    session = object.__new__(live_viewer.Session)
    session.cameras = [cmds.ls(shape,long=True)[0]]
    session.visibility_state = {}
    session.camera_nodes = {}
    session.focus_nodes = {}
    session.shape_nodes = {}
    session.focus_callbacks = {}
    session.focus_helpers = set()
    session.lens_dirty = set()
    session.busy = True
    try:
        post_animation.follow(shape+'.focusDistance',target)
        session.sync_focus_targets()
        tx = om.MSelectionList().add(target+'.translateX').getPlug(0)
        assert session.route_camera_edit(tx)
        assert session.lens_dirty == {0}
        parent = om.MSelectionList().add(root+'.translateX').getPlug(0)
        assert session.route_camera_edit(parent)
        sibling = cmds.group(empty=True,parent=root)
        assert not session.route_camera_edit(parent)
        cmds.delete(sibling)
        cmds.connectAttr(target+'.worldMatrix[0]',reader+'.inputMatrix')
        assert not session.route_camera_edit(parent)
        cmds.disconnectAttr(target+'.worldMatrix[0]',reader+'.inputMatrix')
        assert session.route_camera_edit(parent)
        session.shape_nodes[om.MObjectHandle(tx.node()).hashCode()] = {'mesh'}
        assert not session.route_camera_edit(tx)
        post_animation.follow(shape+'.focusDistance')
        session.sync_focus_targets()
        assert not session.focus_callbacks and not session.focus_nodes
    finally:
        session.clear_focus_targets()
        if post_animation.focus_driver(shape+'.focusDistance'):
            post_animation.follow(shape+'.focusDistance')
        cmds.delete(camera,root,reader)


def check_static_prop_in_animation():
    """Static props and their groups use object edits unless driving a rig."""
    from maya.api import OpenMaya as om
    cube = cmds.polyCube(ch=False)[0]
    offset = cmds.group(cube)
    root = cmds.group(offset)
    reader = cmds.createNode('decomposeMatrix')
    try:
        shape = cmds.listRelatives(cube,shapes=True,fullPath=True)[0]
        node = om.MSelectionList().add(cube).getDependNode(0)
        fn = om.MFnTransform(node)
        key = om.MObjectHandle(node).hashCode()
        s = object.__new__(live_viewer.Session)
        s.shape_nodes = {key:{shape}}
        s.object_slots = {shape:[10]}
        s.motion_kinds = {10:0}
        s.shape_dirty, s.history_dirty, s.direct_mesh = set(), set(), set()
        s.last_shape_sync = 0
        assert s.queue_static_transforms(key,fn)
        assert s.shape_dirty == s.history_dirty == s.direct_mesh == {shape}
        for path in (offset,root):
            group = om.MSelectionList().add(path).getDependNode(0)
            group_key = om.MObjectHandle(group).hashCode()
            s.shape_nodes[group_key] = {shape}
            group_fn = om.MFnTransform(group)
            assert s.queue_static_transforms(group_key,group_fn)
        cmds.connectAttr(offset+'.worldMatrix[0]',reader+'.inputMatrix')
        assert not s.queue_static_transforms(group_key,group_fn)
        cmds.disconnectAttr(offset+'.worldMatrix[0]',reader+'.inputMatrix')
        cmds.connectAttr(cube+'.worldMatrix[0]',reader+'.inputMatrix')
        assert not s.queue_static_transforms(group_key,group_fn)
        assert not s.queue_static_transforms(key,fn)
        cmds.disconnectAttr(cube+'.worldMatrix[0]',reader+'.inputMatrix')
        for mode in (1,2):
            s.shape_dirty.clear()
            s.motion_kinds[10] = mode
            assert not s.queue_static_transforms(key,fn)
            assert not s.shape_dirty
    finally:
        cmds.delete(root,reader)
