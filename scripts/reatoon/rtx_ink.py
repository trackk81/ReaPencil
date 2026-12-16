"""Settled CPU line layers and optional DXR strokes for ReaPencil Preview."""
import ctypes as c
from pathlib import Path
import time

from maya import cmds, OpenMaya as legacy_om
from maya.api import OpenMaya as om, OpenMayaUI as ui
from PySide6 import QtCore, QtWidgets
from . import gpu_line_engine as engine, live_viewer, line_graph, maya_scene, line_parity
from . import preview_settings as prefs, toon_viewport as toon, viewport

_instance = None
_shader = str(Path(__file__).parent/'shaders/live_ink.dxil')


def install(lib):
    global _instance
    if not hasattr(lib, 'rp_ink_packet') or _instance:
        return
    lib.rp_ink_packet.argtypes = [c.c_char_p,c.c_wchar_p,c.c_void_p,c.c_size_t,c.c_uint,c.c_uint,c.POINTER(c.c_float)]
    lib.rp_ink_packet.restype = None
    if hasattr(lib, 'rp_ink_view'):
        lib.rp_ink_view.argtypes = [c.POINTER(c.c_double)]
        lib.rp_ink_view.restype = None
    if hasattr(lib, 'rp_ink_exact_view'):
        lib.rp_ink_exact_view.argtypes = [c.c_char_p,c.c_double,c.POINTER(c.c_double)]
        lib.rp_ink_exact_view.restype = None
    if hasattr(lib,'rp_ink_points'):
        lib.rp_ink_points.argtypes = [c.c_uint,c.c_void_p,c.c_uint]
        lib.rp_ink_points.restype = c.c_int
    lib.rp_ink_styles.argtypes = [c.c_char_p,c.c_size_t]
    lib.rp_ink_styles.restype = None
    lib.rp_ink_objects.restype = c.c_char_p
    lib.rp_ink_screen_frames.restype = c.c_uint64
    lib.rp_ink_stats.restype = c.c_char_p
    lib.rp_ink_capture.argtypes = [c.c_wchar_p]
    lib.rp_ink_capture.restype = None
    _instance = Preview(lib)


def bound(destination):
    x = _instance
    return bool(x and x.panel==destination and x.published and not x.error
                and (not hasattr(x.lib,'rp_ink_bound') or x.lib.rp_ink_bound())
                and ((x.parity and hasattr(x.lib,'rp_ink_exact_view'))
                     or (toon.rtx_enabled() and x.lib.rp_toon_rtx_active()))
                and cmds.modelEditor(destination,q=True,rendererOverrideName=True)==toon.NAME)


def uninstall():
    global _instance
    if _instance:
        _instance.stop()
        _instance = None


def _panel_camera(camera, aspect, projection):
    """Use the actual VP2 film gate, including pan, zoom and off-axis views."""
    cam = maya_scene._camera(camera, aspect)
    if cam['projection'] == 'orthographic':
        # Orthographic offsets live in the translation row. No near scaling.
        offset_x, offset_y, scale = -projection[12], -projection[13], 1.
    else:
        offset_x, offset_y, scale = projection[8], projection[9], cam['near']
    cam['render_frustum'] = [scale*(offset_x+i)/projection[0] for i in (-1,1)] + [
        scale*(offset_y+i)/projection[5] for i in (-1,1)]
    return cam


class Preview(live_viewer.Session):
    edit_delay = 0

    def __init__(self, lib):
        super().__init__('', '', 0, 0, 1, 1)
        self.lib = lib
        self.ink_camera = 0
        self.ink_vector = True
        self.parity = False
        self._panel_request = self._panel_snapshot = None
        self._map_revision = 0
        self.signature = self.frozen_style = self.frozen = self.view_key = None
        self.geometry = -1
        self.graph = self.base = None
        self.request = None
        self.next_check = self.settle = 0
        self.published = self.running = self.stopped = False
        self.error = ''
        self.was_playing = False
        self.edit_nodes = {}
        self.edit_attrs = set()
        self.edit_global = True
        self.edit_ts = 0.
        self.point_generation = -1
        self.point_updates = 0
        viewport._ink_invalidate = self.invalidate
        self.world_strokes = False
        self.animation_static = False
        self.snapshot_time_generation = -1
        self.motion_count = 0
        self.callbacks = [om.MSceneMessage.addCallback(event,self.reset) for event in
                          (om.MSceneMessage.kBeforeOpen,om.MSceneMessage.kBeforeNew)]
        self.timer.start(150)

    def invalidate(self, node, attr=None):
        # Maya DG callbacks must never read mesh data or traverse the DAG.
        if not self.frozen or self.edit_global:
            return
        self.edit_ts = time.monotonic()
        self.edit_attrs.add(attr)
        if attr=='undo':
            return
        try:
            if isinstance(node,om.MObject) and (node.hasFn(om.MFn.kMesh) or node.hasFn(om.MFn.kTransform)):
                handle = om.MObjectHandle(node)
                self.edit_nodes[handle.hashCode()] = handle
                return
        except RuntimeError:
            pass
        self.edit_global = True

    def edited_paths(self):
        if self.edit_global or not self.edit_nodes or self.snapshot_time_generation!=viewport._time_generation:
            return None
        previous = self.frozen[0]
        if previous.get('merge_groups'):
            return None
        names = {mesh['name'] for mesh in previous['meshes']}
        paths = set()
        structure = 'topology' in self.edit_attrs
        if structure:
            # A delete or undo can invalidate the original handle. Resolve
            # additions, replacements and removals from the current DAG.
            current = self.dag_meshes()
            paths.update(name for name in current.keys() | self.previous_dag.keys()
                         if current.get(name)!=self.previous_dag.get(name))
        for handle in self.edit_nodes.values():
            if not handle.isValid() or not handle.isAlive():
                if structure:
                    continue
                return None
            obj = handle.object()
            for dag in om.MDagPath.getAllPathsTo(obj):
                name = dag.fullPathName()
                if obj.hasFn(om.MFn.kMesh):
                    paths.add(name)
                else:
                    # Group/rig controls can affect meshes outside their DAG.
                    if not self.animation_static:
                        fn = om.MFnDagNode(dag)
                        if any(not fn.child(i).hasFn(om.MFn.kMesh) for i in range(fn.childCount())):
                            return None
                    children = {p for p in names if p.startswith(name+'|')}
                    if not children:
                        return None
                    paths.update(children)
        return paths if paths and (structure or paths<=names) else None

    @staticmethod
    def dag_meshes():
        result = {}
        it = om.MItDag(om.MItDag.kDepthFirst,om.MFn.kMesh)
        while not it.isDone():
            dag = it.getPath()
            if not om.MFnDagNode(dag).isIntermediateObject:
                result[dag.fullPathName()] = om.MObjectHandle(dag.node()).hashCode()
            it.next()
        return result

    @staticmethod
    def moved_points(mesh):
        # Read Maya's already evaluated points. Keep topology, crease ancestry,
        # face routing and UV lookups immutable for the pending worker.
        import numpy as np
        if mesh.get('_cpu_alpha') or mesh.get('surface_lines'):
            return None
        selection = legacy_om.MSelectionList()
        selection.add(mesh['name'])
        path = legacy_om.MDagPath()
        selection.getDagPath(0,path)
        source = legacy_om.MFnMesh(path)
        if (source.numVertices()!=mesh['base_vertex_count'] or
                source.numEdges()!=mesh['base_edge_count'] or
                source.numPolygons()!=mesh['base_face_count']):
            return None
        fn = source
        if mesh['smooth_level']:
            if (source.findPlug('displaySmoothMesh').asInt()==0 or
                    source.findPlug('smoothLevel').asInt()!=mesh['smooth_level']):
                return None
            data = source.findPlug('outSmoothMesh').asMObject()
            if data.isNull():
                return None
            fn = legacy_om.MFnMesh(data)
        n = fn.numVertices()
        if not n or n!=len(mesh['vertices']) or fn.numPolygons()!=len(mesh['faces']):
            return None
        ptr = int(fn.getRawPoints())
        if not ptr:
            return None
        pts = np.frombuffer(c.string_at(ptr,12*n),np.float32).reshape(n,3)
        matrix = path.inclusiveMatrix()
        world = np.array([[matrix(i,j) for j in range(3)] for i in range(4)])
        # GPU point ranges are float32. Avoid a full float64 promotion and
        # a second conversion on every manipulator event.
        world=world.astype(np.float32)
        points = pts @ world[:3]
        points += world[3]
        result = dict(mesh,vertices=points)
        result.pop('_render_geometry',None)
        return result

    def points_only(self):
        attrs = self.edit_attrs - {'undo'}
        if attrs & {'inMesh','sameCounts'}:
            # Equal counts alone do not prove unchanged connectivity. Only
            # accept known point operators, never bevels, UV or crease edits.
            for handle in self.edit_nodes.values():
                if not handle.isValid() or not handle.isAlive():
                    return False
                obj = handle.object()
                if obj.hasFn(om.MFn.kMesh):
                    src = om.MFnDependencyNode(obj).findPlug('inMesh',False).source()
                    if src.isNull or om.MFnDependencyNode(src.node()).typeName not in (
                            'polyMoveVertex','polyMoveEdge','polyMoveFacet','polyTweak','tweak'):
                        return False
            # Maya dirties both set lists on insertion of a point operator.
            if {'sameCounts','inMesh','uvSet','colorSet'} <= attrs:
                attrs = attrs - {'uvSet','colorSet'}
        return bool(attrs) and all(a and (a.startswith(('translate','rotate','scale','shear'))
                or a in ('pt','pnts','pntx','pnty','pntz','controlPoints','xValue','yValue','zValue',
                         'worldMatrix','matrix','worldMesh','outMesh','boundingBox','tweaks','sameCounts','inMesh'))
                for a in attrs)

    def update_points(self):
        import numpy as np
        layout = self._layout
        if (not layout or not layout.point_ranges or not self.edit_nodes or
                not self.points_only() or self.point_generation==viewport._generation):
            return
        paths = self.edited_paths()
        if not paths:
            return
        meshes = {m['name']:m for m in self.frozen[0]['meshes']}
        for path in paths:
            if path not in layout.point_ranges:
                return
            try:
                updated = self.moved_points(meshes[path])
            except (RuntimeError,TypeError,ValueError,KeyError):
                return
            if updated is None:
                return
            offset,count = layout.point_ranges[path]
            data = np.ascontiguousarray(updated['vertices'],dtype='<f4')
            if count*12!=data.nbytes or not self.lib.rp_ink_points(offset,data.ctypes.data,data.nbytes):
                return
            layout.packet[offset:offset+data.nbytes] = data.view(np.uint8).ravel()
            self.point_updates += 1
        self.point_generation = viewport._generation
        ui.M3dView.getM3dViewFromModelPanel(self.panel).scheduleRefresh()

    def mesh_snapshot(self, frame, paths):
        if paths and 'topology' in self.edit_attrs:
            restored=self.topology_undo(self.frozen[0],paths,'undo' in self.edit_attrs)
            if restored:
                scene,settings=self.frozen
                meshes=[restored if m['name'] in paths else m for m in scene['meshes']]
                return dict(scene,meshes=meshes),settings
        else:
            self.undo_mesh=None
        if paths and self.points_only():
            scene, settings = self.frozen
            try:
                meshes = [self.moved_points(m) if m['name'] in paths else m for m in scene['meshes']]
                if all(m is not None for m in meshes):
                    return dict(scene,meshes=meshes),settings
            except (RuntimeError,TypeError,ValueError,KeyError):
                pass
        if paths:
            partial, options = self.snapshot_ink(frame,mesh_filter=paths)
            updates = {m['name']:m for m in partial['meshes']}
            if 'topology' in self.edit_attrs and not partial.get('merge_groups'):
                meshes = [updates.pop(m['name'],m) for m in self.frozen[0]['meshes']
                          if m['name'] not in paths or m['name'] in updates]
                meshes.extend(updates.values())
                return dict(partial,meshes=meshes),options
            if updates.keys()==paths and not partial.get('merge_groups'):
                meshes = [updates.get(m['name'],m) for m in self.frozen[0]['meshes']]
                return dict(partial,meshes=meshes),options
        return self.snapshot_ink(frame)

    def ink_settings(self):
        return self.base

    def send_styles(self,graph,base):
        self.object_slots = {}
        for row in self.lib.rp_ink_objects().decode('utf8').splitlines():
            slot,_,path = row.partition(' ')
            for name in (path,path.rsplit('|',1)[0]):
                self.object_slots.setdefault(name,[]).append(int(slot))
        legacy = [(n,cmds.sets(n,q=True) or [],maya_scene._json_attr(n,'reaToonOverrides'))
                  for n in maya_scene._tagged('lineSet','objectSet')] if not graph else []
        data = self.encode_styles(base,graph,legacy)
        self.lib.rp_ink_styles(bytes(data),len(data))

    def reset(self,*_):
        if self.ink_job is not None:
            self.ink_job.cancel()
            self.ink_job = None
        self._panel_request = self._panel_snapshot = None
        self.next_check = self.settle = 0.
        self.world_strokes = self.animation_static = False
        self.edit_nodes.clear()
        self.edit_global = True
        self._watch_brushes([])
        self.graph = self.base = None
        self._changed_maps.clear()
        self.request = self.frozen_style = self.frozen = self.view_key = self.signature = self._layout = None
        self.ink_signature = None
        self.geometry = -1
        self.disable()

    def disable(self):
        if self.published:
            self.lib.rp_ink_packet(None,None,None,0,0,0,None)
            self.published = False
            self.signature = None

    def _reset_panel(self):
        """Timer only: redraw a panel that has just lost its cached overlay."""
        previous = self.panel if self.published else ''
        self.reset()
        if previous:
            try:
                ui.M3dView.getM3dViewFromModelPanel(previous).scheduleRefresh()
            except RuntimeError:  # Maya may already have closed this panel.
                pass

    def stop(self):
        viewport._ink_invalidate = None
        self.stopped = True
        self.timer.stop()
        self.reset()
        for cb in self.callbacks:
            om.MMessage.removeCallback(cb)
        self.worker.shutdown(wait=False,cancel_futures=True)

    def _flush_map(self):
        self._map_scheduled = False
        if self.ink_signature is None:
            self.tick()

    def tick(self):
        if self.running or self.stopped or viewport._exiting or not toon._library or legacy_om.MFileIO.isReadingFile():
            return
        self.running = True
        try:
            precise = line_parity.enabled()
            if precise != self.parity:
                self._reset_panel()
                self.parity = precise
            if precise:
                self.advance_cpu()
            else:
                self.advance()
        except Exception as exc:
            self.disable()
            self.timer.setInterval(500)
            self.next_check = time.monotonic()+.5
            if str(exc)!=self.error:
                self.error = str(exc)
                cmds.warning('ReaPencil preview lines: '+self.error)
        finally:
            self.running = False

    def publish_packet(self, data, camera, key, layout):
        eye = (c.c_float*3)(*camera['position']) if layout is not None else None
        self.motion_count = self.lib.rp_ink_screen_frames()
        if self.parity and hasattr(self.lib,'rp_ink_exact_view'):
            self.lib.rp_ink_exact_view(key[0][0].encode('utf8'),key[1][1],
                                       (c.c_double*32)(*key[0][3],*key[0][4]))
        elif hasattr(self.lib,'rp_ink_view'):
            self.lib.rp_ink_view((c.c_double*32)(*key[0][3],*key[0][4]))
        self.lib.rp_ink_packet(self.panel.encode(),_shader,data.ctypes.data,data.nbytes,self.width,self.height,eye)
        self.error = ""
        self.published = True
        self.signature = key
        self._layout = None
        if layout and 0 < data.nbytes <= 384*1024**2:
            layout.packet = data
            layout.owners.clear()
            self._layout = layout
        ui.M3dView.getM3dViewFromModelPanel(self.panel).scheduleRefresh()

    def _snapshot_panel(self, view_key, state):
        """Freeze Maya arrays and maps once, then reuse them for camera moves."""
        name, w, h, _, projection = view_key
        camera = _panel_camera(name, w/h, projection)
        if self._panel_snapshot is not None and self._panel_snapshot[0] == state:
            _, scene, settings = self._panel_snapshot
            return dict(scene,camera=camera), settings
        self._panel_snapshot = None
        from . import view_scope
        # The retained helper can skip its prepare() while an exact texture
        # is resident. Attach callbacks to new sets, settings and DAG nodes
        # before freezing the next layer even in that case.
        if viewport._watchers_stale:
            viewport._watch_scene()
        isolate, polygons, members = state[-1]
        subset = None
        if not polygons:
            subset = ()
        elif isolate:
            names = tuple(self.dag_meshes())
            mask = view_scope.member_mask(names,members)
            subset = tuple(name for name,keep in zip(names,mask) if keep)
        base = maya_scene.load_settings()
        targets = [t for line in line_graph.snapshot() for t in line['sets']]
        styles = [dict(base, **t['settings']) for t in targets]
        if not targets:
            styles = [dict(base, **(maya_scene._json_attr(n,'reaToonOverrides') or {}))
                      for n in maya_scene._tagged('lineSet','objectSet')]
        self._watch_brushes([base,*styles],targets)
        scene, settings = line_parity.snapshot(name, w, h, w/h, camera_override=camera,
                                               mesh_filter=subset, base=base)
        self._panel_snapshot = state, scene, settings
        return scene, settings

    def advance_cpu(self):
        """Coalesce drags, keep the retained navigation path, reject stale jobs."""
        from . import view_scope
        now = time.monotonic()
        if cmds.play(q=True,state=True):
            self.was_playing = True
            self.disable()
            return
        if self.was_playing:
            self.was_playing = False
            self._panel_request = None
        if now >= self.next_check:
            panels = [p for p in cmds.getPanel(type='modelPanel') or []
                      if cmds.modelEditor(p,q=True,rendererOverrideName=True)==toon.NAME]
            # An older native module can still upload exact packets to its
            # perspective RTX pass until Maya is restarted after an upgrade.
            available = hasattr(self.lib,'rp_ink_exact_view') or toon.rtx_enabled()
            if not (panels and available and prefs.lines_enabled() and viewport.helper_ready()
                    and toon._scene_has_reapencil_lines()):
                if self.panel:
                    self._reset_panel()
                    self.panel = ''
                self.timer.setInterval(150)
                return
            focus = view_scope.active_model_panel()
            panel = focus if focus in panels else self.panel if self.panel in panels else panels[0]
            if self.panel != panel:
                self._reset_panel()
                self.panel = panel
            self.next_check = now+.2
            if self.timer.interval()!=33:
                self.timer.setInterval(33)
        if not self.panel:
            return
        view = ui.M3dView.getM3dViewFromModelPanel(self.panel)
        camera = view.getCamera()
        w,h = view.portWidth(),view.portHeight()
        if min(w,h)<16 or (not hasattr(self.lib,'rp_ink_exact_view') and om.MFnCamera(camera).isOrtho()):
            self.disable()
            self._panel_request = None
            return
        self.poll_brush_files()
        if self.ink_signature is None or self._changed_maps:
            self._map_revision += 1
            self._changed_maps.clear()
            self.ink_signature = True
        key = (camera.fullPathName(),w,h,tuple(camera.inclusiveMatrix()),tuple(view.projectionMatrix()))
        scope = view_scope.snapshots(self.panel,fast_panel_only=True).get(self.panel)
        if scope is None:
            self.disable()
            self._panel_request = None
            return
        state = (viewport._generation,cmds.currentTime(q=True),viewport._visibility_generation,
                 viewport._fast_target_revision,line_parity.revision(),self._map_revision,w,h,scope)
        signature = key,state
        if self._panel_request != signature:
            # Never leave a frozen silhouette over edited objects. While the
            # artist drags, VP2 continues drawing inexpensive retained strokes.
            if self.published:
                self.disable()
                view.scheduleRefresh()
            moved = self._panel_request and self._panel_request[0]!=key
            self._panel_request = signature
            self.settle = now+(.14 if moved else .06)
        if self.ink_job is not None:
            if not self.ink_job.done():
                return
            job,self.ink_job = self.ink_job,None
            request,self.request = self.request,None
            if request==signature:
                data = job.result()
                if data.shape!=(h,w,4) or data.dtype!='uint8' or not data.flags.c_contiguous:
                    raise ValueError('Expected a contiguous premultiplied RGBA8 line layer')
                self.publish_packet(data,None,signature,None)
                return
        if self.published and self.signature==signature:
            fields = self.lib.rp_ink_stats().decode(errors='replace').split(maxsplit=5)
            if len(fields)>5:
                raise RuntimeError(fields[5])
            return
        if now<self.settle or QtWidgets.QApplication.mouseButtons()!=QtCore.Qt.NoButton:
            return
        self.width,self.height,self.aspect = w,h,w/h
        self.cameras = [key[0]]
        scene,settings = self._snapshot_panel(key,state)
        self.request = signature
        from .direct_maps import submit
        self.ink_job = submit(self.worker,line_parity.render,scene,settings)

    def advance(self):
        now = time.monotonic()
        if cmds.play(q=True,state=True):
            self.was_playing = True
            return
        if self.was_playing:
            self.was_playing = False
            self.settle = now+.15
            if self.animation_static and self.signature and self.lib.rp_ink_screen_frames()==self.motion_count and self.ink_signature is not None:
                state = (viewport._generation,*self.signature[1][1:])
                self.signature = (self.signature[0],state,*self.signature[2:])
                self.geometry = state
                self.snapshot_time_generation = viewport._time_generation
        if now>=self.next_check:
            self.next_check = now+.25
            panels = [p for p in cmds.getPanel(type='modelPanel') or []
                      if cmds.modelEditor(p,q=True,rendererOverrideName=True)==toon.NAME]
            if not (panels and toon.rtx_enabled() and prefs.lines_enabled() and viewport.helper_ready()
                    and toon._scene_has_reapencil_lines()):
                if self.panel:
                    self.reset()
                    self.panel = ''
                self.timer.setInterval(150)
                return
            focus = cmds.getPanel(withFocus=True)
            panel = focus if focus in panels else self.panel if self.panel in panels else panels[0]
            if self.panel!=panel:
                self.reset()
                self.panel = panel
            if self.timer.interval()!=33:self.timer.setInterval(33)
        if not self.panel:
            return
        view = ui.M3dView.getM3dViewFromModelPanel(self.panel)
        camera = view.getCamera()
        w,h = view.portWidth(),view.portHeight()
        if w<1 or h<1 or om.MFnCamera(camera).isOrtho() or cmds.isolateSelect(self.panel,q=True,state=True):
            self.disable()
            self.request = None
            return
        projection = view.projectionMatrix()
        name = camera.fullPathName()
        key = (name,w,h,tuple(camera.inclusiveMatrix()),tuple(projection))
        if self.world_strokes and self.view_key and self.view_key[:3]==key[:3]:
            key = self.view_key
        moved = self.view_key!=key
        if moved:
            self.settle = now+(.20 if self.published else .09)
            self.view_key = key
        if self.published:
            fields = self.lib.rp_ink_stats().decode(errors='replace').split(maxsplit=5)
            if len(fields)>5:
                raise RuntimeError(fields[5])
        if self._layout and getattr(self._layout,'freeze',None):
            if not self._layout.freeze.done():
                return
            self._layout.freeze=None
        if self.published and self.edit_nodes:
            self.update_points()
        if self.ink_job:
            if not self.ink_job.done():
                return
            job,self.ink_job = self.ink_job,None
            request,self.request = self.request,None
            if request and request[0]==key and request[1]==viewport._generation and self.ink_signature is not None:
                self.publish_packet(job.result(),*request[2:])
            else:
                self.signature = None
        # A short orbit can land back on the original camera before the debounce expires.
        # Its resident packet already fits, so allow immediate map edits.
        if now<self.settle and not (self.signature and self.signature[0]==key and
                                    (self._changed_maps or self.ink_signature is None)):
            return
        state = (viewport._generation,prefs.intersections_enabled(),prefs.value(prefs.PROFILES,True),
                 prefs.value(prefs.SMOOTH,True))
        # Follow seeks in a verified still range only change the Maya clock.
        # A non-time invalidation must always force a fresh snapshot.
        live = live_viewer._session
        # Live cache evaluation temporarily visits other times then restores
        # the current pose. Never rebuild the same restored viewport snapshot.
        restored = (live and self.frozen and self.geometry!=state and
                    self.frozen[0].get('frame')==cmds.currentTime(q=True))
        if (live and (restored or (live.ink_shared and not live.motion and not live.pending
                and not live.ink_cache_revised and self.animation_static)) and self.signature
                and self.geometry == self.signature[1] and self.geometry[1:] == state[1:]
                and state[0] != self.geometry[0] and self.ink_signature is not None
                and state[0]-self.geometry[0] == viewport._time_generation-self.snapshot_time_generation):
            self.geometry = state
            self.snapshot_time_generation = viewport._time_generation
            self.signature = (self.signature[0],state,*self.signature[2:])
        # Undo/Redo also fires for selection-only commands. Real edits
        # register the affected nodes independently from that notification.
        if (self.edit_attrs=={'undo'} and not self.edit_nodes and not self.edit_global
                and self.signature and self.frozen and self.geometry[1:]==state[1:]
                and self.snapshot_time_generation==viewport._time_generation and self.animation_static):
            self.geometry = state
            self.signature = (self.signature[0],state,*self.signature[2:])
            self.edit_attrs.clear()
        if self.signature and self.signature[:2]==(key,state) and self.ink_signature is not None:
            return
        if self.edit_attrs and self.geometry!=state and not self._changed_maps and now-self.edit_ts<.09:
            return
        self.width,self.height,self.aspect = w,h,w/h
        self.cameras = [name]
        if (self._changed_maps and self._layout and self.signature and
                self.signature[:2]==(key,state) and self.frozen):
            data = self._layout.update(self.graph,self._changed_maps,cmds,False,self.base)
            if data is not None:
                self.frozen[0]['brush_map_textures'].update(self._layout.samples)
                self._changed_maps.clear()
                self.ink_signature = True
                self._line_patches += 1
                self.publish_packet(data,self.frozen[0]['camera'],self.signature,self._layout)
                return
        graph,base = line_graph.snapshot(),prefs.load()
        self.graph,self.base = graph,base
        targets = [target for line in graph for target in line['sets']]
        styles = [dict(base,**t['settings']) for t in targets] or [base]
        self._watch_brushes(styles,targets)
        route = engine.routing_key(graph,base) if targets else None
        signature = (key,state,repr(graph),repr(base),route)
        old = self.signature
        dirty = self._changed_maps
        self._changed_maps = set()
        self.ink_signature = True
        if old and old[0]==key and old[1][1:]==state[1:] and self._layout and old[3:]==signature[3:]:
            changed = old[2]!=signature[2]
            if (changed and route) or (dirty and not changed):
                data = self._layout.update(graph,dirty,cmds,changed,base)
                if data is not None:
                    self._line_patches+=1
                    self.publish_packet(data,self.frozen[0]['camera'],signature,self._layout)
                    scene,settings = self.frozen
                    if dirty:
                        scene['brush_map_textures'].update(self._layout.samples)
                    for target in targets:
                        dest = scene['line_sets'][target['node']]
                        source = target['settings']
                        for field in ('line_width','line_color'):
                            dest[field] = source.get(field,base[field])
                        for feature,child in source.get('feature_brushes',{}).items():
                            for field in ('line_width','line_color'):
                                dest['feature_brushes'][feature][field] = child.get(field,dest[field])
                    self.geometry = state
                    self.snapshot_time_generation = viewport._time_generation
                    self.frozen_style = signature[2:]
                    if changed:
                        self.send_styles(graph,base)
                    return
        if QtWidgets.QApplication.mouseButtons()!=QtCore.Qt.NoButton:
            self.ink_signature = None
            self._changed_maps.update(dirty)
            return
        # Discarding a stale camera job does not invalidate the Maya mesh snapshot.
        if not self.frozen or self.geometry!=state or dirty or self.frozen_style!=signature[2:]:
            paths = self.edited_paths() if (self.frozen and self.geometry[1:]==state[1:]
                    and not dirty and self.frozen_style==signature[2:]) else None
            scene,settings = self.mesh_snapshot(cmds.currentTime(q=True),paths)
            if not paths or 'topology' in self.edit_attrs:
                self.previous_dag = self.dag_meshes()
            self.edit_nodes.clear()
            self.edit_attrs.clear()
            self.edit_global = False
            self.frozen = scene,settings
            self.frozen_style = signature[2:]
            self.animation_static = not (cmds.ls(type=('animCurve','cacheFile'))
                or ('AlembicNode' in cmds.allNodeTypes() and cmds.ls(type='AlembicNode'))
                or any(cmds.listConnections(n,source=False,destination=True)
                       for n in cmds.ls(type='expression')))
            self.geometry = state
            self.snapshot_time_generation = viewport._time_generation
        scene,settings = self.frozen
        cam = maya_scene._camera(name,self.aspect)
        near = cam['near']
        cam['render_frustum'] = [near*(projection[8]+i)/projection[0] for i in (-1,1)]+[near*(projection[9]+i)/projection[5] for i in (-1,1)]
        scene = dict(scene,camera=cam)
        settings = dict(settings,width=w,height=h,_preview_intersections=state[1],_preview_profiles=state[2])
        self.frozen = scene,settings
        layout = engine.VectorLayout()
        self.request = key,viewport._generation,cam,signature,layout
        self.send_styles(graph,base)
        from . import renderer
        from . import brush_program
        self.world_strokes = (live_viewer._line_mode(styles,bool(scene.get('merge_groups')),w)!=2
                             and all(brush_program.supported(t)
                                     for t in scene.get('brush_map_textures',{}).values()))
        if not self.world_strokes:
            self.request = key,viewport._generation,cam,signature,None
            from .direct_maps import submit
            self.ink_job = submit(self.worker,renderer.render,scene,None,settings)
        else:
            self.ink_job = self.worker.submit(engine.vector_packet,scene,dict(settings,_world_strokes=True,_edit_points=hasattr(self.lib,'rp_ink_points')),layout)

