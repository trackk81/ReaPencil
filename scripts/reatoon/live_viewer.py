"""ReaPencil Live. Maya owns evaluation during capture only."""
import ctypes
from itertools import chain
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import math
import os
from maya.api import OpenMayaAnim as oma
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time

from maya import cmds
from maya.api import OpenMaya as om
from PySide6 import QtCore, QtWidgets

from . import line_parity, toon_viewport as vp

_session = None


def _line_mode(styles, merged=False, width=640):
    """0 screen, 1 GPU vectors, 2 full Pencil brush compositor."""
    mode = 0
    for style in styles:
        if style.get('output_to_elements_only'):
            continue
        scale = width / 640. if style.get('relative_line_size') else 1.
        size = float(style.get('line_width', 1.5)) * float(style.get('brush_size_scale', 1.)) * scale
        if (any(style.get(k) for k in ('hidden_lines', 'width_profile', 'alpha_profile',
                'alpha_depth_reduction', 'width_depth_reduction',
                'dash_length', 'blend_mode', 'taper',
                'distance_reduction', 'width_variation')) or
                style.get('brush_preset') == 4 or style.get('line_pattern') == 7 or
                (merged and style.get('merge_groups', True)) or size > 12):
            return 2
        if style.get('brush_size_scale', 1.) != 1.:
            mode = 1
        if any(style.get(k) for k in ('brush_preset', 'line_pattern', 'crease_edges', 'wireframe', 'self_intersections',
                                      'feature_brushes', 'brush_maps', 'relative_line_size')):
            mode = 1
        for child in style.get('feature_brushes', {}).values():
            overrides = dict(child)
            overrides.setdefault('relative_line_size', style.get('relative_line_size', False))
            overrides.setdefault('line_width', style.get('line_width', 1.5))
            mode = max(mode, _line_mode([overrides], merged, width))
    return mode


def _map_nodes(styles):
    from . import maya_brush_maps
    for style in styles:
        for channel,binding in style.get('brush_maps', {}).items():
            if channel in ('width','color') and maya_brush_maps.active(binding):
                yield maya_brush_maps.resolve_node(binding, cmds)
        yield from _map_nodes(style.get('feature_brushes', {}).values())
        if style.get('hidden_style'):
            yield from _map_nodes([style['hidden_style']])


def _preferred_line_mode(styles, merged, width):
    """Respect an explicit fast preference without dropping CPU-only styles."""
    if line_parity.enabled():
        return 2
    mode = _line_mode(styles, merged, width)
    if mode == 1:
        # Some maps need an arbitrary DG or a composite of multiple graphs.
        # Keep those on the exact path even if fast display was requested.
        from . import brush_program, direct_maps
        try:
            for node in set(_map_nodes(styles)):
                if not brush_program.supported(direct_maps.capture(node, cmds)):
                    return 2
        except (ValueError, RuntimeError):
            return 2
    return mode


def _shader_buckets(name):
    """All native material slots for a Maya shader, including object-space variants."""
    return tuple(sorted(index for sg in vp._node_to_sgs.get(name, ())
                        for index in vp._sg_bucket_indices(sg)))


def _line_revision():
    # Timeline changes alone are not edits. They must not invalidate the
    # entire animated line cache during playback or timed DG evaluation.
    from . import viewport
    return (line_parity.revision(), getattr(viewport, '_fast_target_revision', 0),
            getattr(viewport, '_visibility_generation', 0))


from .gpu_line_engine import _brush_packet, vector_packet, VectorLayout, routing_key


class Session:
    def __init__(self, panel, camera, first, last, width, height):
        self.panel, self.camera = panel, camera
        self.first, self.last = first, last
        self.aspect = float(cmds.getAttr('defaultResolution.deviceAspectRatio'))
        if not math.isfinite(self.aspect) or self.aspect<=0:
            self.aspect = width / height
        self.width = max(1, min(width, round(height*self.aspect)))
        self.height = max(1, min(height, round(width/self.aspect)))
        self.fx_version = self.ink_serial = 0
        self.ink_frame = first
        self.previous_fx = self.ink_job = self.ink_signature = None
        self.fx_dirty = True
        self.fx_samples = None
        self.fx_fields = None
        self.fx_curves = set()
        self.fx_animated = {}
        self.ink_active = self.ink_error = self.ink_playing = False
        self.ink_camera = -1
        self.ink_vector = False
        self.missing_alpha = set()
        self.style_version = self.style_check = 0
        self.render_defaults_check = 0
        self.render_defaults_sig = None
        self.view_lut_sig = None
        self.style_signature = self.object_slots = None
        self._hard_edges = False
        self._stale_edges = set()
        self.object_paths = set()
        self.ink_done = set()
        self._ink_next = first
        self._line_revision = None
        self.ink_check = 0.
        self.ink_shared = False
        self.ink_cache_revised = False
        self._ink_has_alpha = False
        self._export_ink = None
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ReaPencilLine')
        self._pending_state = {}
        self._layout = self._layout_key = self._build_layout = None
        self._changed_maps = set()
        self._line_patches = 0
        self._map_scheduled = False
        self._file_watch = None
        self._file_check = 0.
        self._layout_graph = None
        self.timer = QtCore.QTimer()
        self.timer.timeout.connect(self.tick)
        self.callbacks = []
        self.look_callbacks = {}
        self.material_handles = {}
        self.brush_callbacks = []
        self.brush_nodes = set()
        self.process = self.folder = None
        self.scene_dir = None
        self.scene_version = 0
        self._object_layout_revision = vp._object_layout_revision
        self.members_patch = None
        self.scene_due = 0
        self.force_scene = False
        self.scene_reason = ''
        self.visibility_state = {}
        self.visibility_pending = {}
        self.draft_checks = {}
        self.draft_nodes = {}
        self.draft_frames = set()
        self.draft_rebuild = False
        self.camera_members_dirty = False
        self.smooth_dirty = set()
        self.light_due = 0
        self.lighting_changed = False
        self.imager_changed = False
        self.imager_reconnect = False
        self.animated_imagers = False
        self.imager_nodes = set()
        self.async_look=getattr(vp,"_async_look",0)
        self.assignment_changed = False
        self.assignment_nodes = {}
        self.mesh_set_changed=False
        self.mesh_events={}
        self.samples={}
        self.mesh_sizes={}
        self.direct_mesh=set()
        self.motion_kinds={}
        self.requires_view_time=False
        self.replaced_shapes=set()
        self.plain_lights=False
        self.map_refresh=False
        self.reconnect=False
        self.light_parents={}
        self.light_motion = None
        self.light_time_dirty = False
        self.light_handles=set()
        self.light_inputs=set()
        self.camera_check=0
        self.camera_ids=[]
        self.retired_scenes = []
        self.changed = False
        self.revision = self.generation = 0
        self.busy = self.pose = self.motion = self.follow = self.manual = self.full = False
        self.auto = self.live_pose = True
        self.last_status = None
        self.pending, self.staged, self.curves = set(), set(), set()
        self.keys = {}
        self.patch_slots = None
        self.object_frames = 0
        self.curve_samples = {}
        self.previewed_frames = set()
        self.force_pose = False
        self.camera_nodes = {}
        self.focus_nodes = {}
        self.focus_helpers = set()
        self.focus_dirty = True
        self.focus_callbacks = {}
        self.shape_nodes = {}
        self.shape_dirty = set()
        self.history_dirty = set()
        self.undo_mesh=None
        self.undo_pending=False
        self.finish_drag=False
        self.shape_due = 0
        self.last_shape_sync=0
        self.shape_revision = 0
        self.refit = None
        self.ink_io = None
        self.still_stream = None
        self.camera_dirty = set()
        self.lens_dirty = set()
        self.camera_revision = self.seek_revision = 0
        self.camera_settle = 0
        self.camera_overrides = set()
        self.seek_dirty = False
        self.line_snapshot = None
        self.cameras = [camera]
        self.executable = Path(__file__).resolve().parents[2] / 'plug-ins' / str(cmds.about(version=True)) / 'ReaPencilViewer.exe'

    def send(self, phase, index, path=None):
        error = self.bridge(str(path or self.scene_dir or self.folder), self.panel.encode(), '\n'.join(self.cameras).encode(),
                            phase, index, self.aspect)
        if error:
            raise RuntimeError(error.decode('utf8', 'replace'))
        if phase == 0:
            self._object_layout_revision = vp._object_layout_revision

    def reuse_motion(self, previous):
        """Keep the existing frame files only for identical animated layouts."""
        import filecmp
        dest = self.scene_dir
        if not previous or (previous/'still').exists() or next(previous.glob('variant*'), None) is not None:
            return False
        try:
            # Compare actual bytes, not file size or a timestamp. The first
            # packet includes camera, instance and animated hard-edge data.
            for name in ('motionLayout','objects','cameraIds','lineLayout'):
                if not filecmp.cmp(previous/name, dest/name, shallow=False):
                    return False
            # Camera packets also contain the current environment rotation,
            # which the viewer replaces from Look. Compare only geometry.
            offset=12+len(self.cameras)*int((dest/'lineLayout').read_text())
            with (previous/f'frame{self.first}').open('rb') as a, (dest/f'frame{self.first}').open('rb') as b:
                a.seek(offset)
                b.seek(offset)
                if a.read()!=b.read():
                    return False
            for i in range(self.first+1,self.last+1):
                name=f'frame{i}'
                (dest/name).hardlink_to(previous/name)
            return True
        except OSError:
            # Never overwrite a linked frame when falling back to extraction.
            for linked in dest.glob('frame*'):
                if linked.name!=f'frame{self.first}':
                    linked.unlink()
            return False

    def sample_curve(self, name, frame=None):
        try:
            node = om.MSelectionList().add(name).getDependNode(0)
            fn = oma.MFnAnimCurve(node)
            if not fn.isTimeInput:
                return None
            sources = fn.findPlug('input', False).connectedTo(True, False)
            if sources and sources[0].name() != 'time1.outTime':
                return None
            unit = om.MTime.uiUnit()
            if frame is not None:
                return fn.evaluate(om.MTime(frame, unit))
            return tuple(fn.evaluate(om.MTime(t, unit)) for t in range(self.first, self.last+1))
        except (RuntimeError, ValueError, TypeError):
            return None

    def shared_frames(self):
        # A hold is proven only when every clock consumer is accounted for.
        self.curve_samples = {}
        self.capture_shared = 0
        try:
            names = cmds.ls(type='animCurve')
            if (not names or len(names)*(self.last-self.first+1) > 300000
                    or cmds.ls(type='time') != ['time1'] or cmds.ls(type='cacheFile')
                    or cmds.getAttr('time1.enableTimewarp')
                    or any(cmds.listConnections(n, s=False, d=True) for n in cmds.ls(type='expression'))):
                return set()
            consumers = set(cmds.listConnections('time1', s=False, d=True) or [])
            if consumers.difference(names).difference(cmds.ls(type='expression')):
                return set()
            holds = set(range(self.first+1, self.last+1))
            for name in names:
                values = self.sample_curve(name)
                if values is None:
                    return set()
                self.curve_samples[name] = values
                holds = {t for t in holds if values[t-self.first] == values[t-self.first-1]}
            return holds
        except (RuntimeError, ValueError, TypeError):
            return set()

    def curve_slots(self):
        if (self.pending or self.staged or self.full or not self.curves or not self.object_slots
                or self.manual or self.direct_mesh or self.scene_due
                or (self.generation and (self.folder / f'batch{self.generation}').exists())
                or not hasattr(self.lib, 'rp_live_object_frames')):
            return None
        slots, visited = set(), set()
        deadline = time.monotonic() + .025
        try:
            stack = [om.MSelectionList().add(n).getDependNode(0) for n in self.curves]
            while stack:
                node = stack.pop()
                key = om.MObjectHandle(node).hashCode()
                if key in visited:
                    continue
                visited.add(key)
                if time.monotonic() > deadline:
                    return None
                for path in self.shape_nodes.get(key, ()):
                    slots.update(self.object_slots[path])
                if node.hasFn(om.MFn.kTransform):
                    dag = om.MFnDagNode(node)
                    stack.extend(dag.child(i) for i in range(dag.childCount()))
                fn = om.MFnDependencyNode(node)
                if fn.typeName in ('shadingEngine', 'objectSet', 'displayLayer'):
                    continue
                for plug in fn.getConnections():
                    if plug.isSource and not plug.attribute().hasFn(om.MFn.kMessageAttribute):
                        stack.extend(dst.node() for dst in plug.destinations())
            if not slots or not slots < set(self.motion_kinds):
                return None
            return slots
        except (KeyError, RuntimeError, ValueError, TypeError):
            return None

    @staticmethod
    def _clock_free():
        # Check all time outputs, including unwarpedTime. Ignore only Maya's
        # orphan expressions which have no consumers in the scene.
        if cmds.ls(type=('animCurve', 'cacheFile')):
            return False
        if any(cmds.listConnections(node, s=False, d=True) for node in cmds.ls(type='expression')):
            return False
        return not any(cmds.nodeType(dst) != 'expression'
                       for node in cmds.ls(type='time')
                       for dst in cmds.listConnections(node, s=False, d=True) or [])

    @staticmethod
    def _static_ass_proxies():
        # proxy_scene_signature rows for aiStandIn include useFrameExtension
        # at slot 3. A cache, instancer or file sequence needs normal sampling.
        return all(len(row) >= 4 and row[1] == 'aiStandIn' and not row[3]
                   and row[2].lower().endswith(('.ass', '.ass.gz'))
                   for row in vp._last_proxy_sig or ())

    def _hold_instances(self, root):
        """Share the camera and static ASS transforms without treating them as baked mesh spans."""
        if not vp._last_proxy_sig or not self._static_ass_proxies():
            return False
        try:
            stride = int((root/'lineLayout').read_text())
            if not 320 <= stride <= 16384:
                return False
            path = root/f'frame{self.first}'
            with path.open('rb') as stream:
                if struct.unpack('<IQ', stream.read(12)) != (0x52505604, len(self.cameras)):
                    return False
                stream.seek(len(self.cameras)*stride, 1)
                vertices, instances = struct.unpack('<QQ', stream.read(16))
                if vertices or not 0 < instances <= len(vp._last_proxy_sig):
                    return False
                # live_packet.h v4 and the Windows RtxInstanceDesc ABI.
                stream.seek(instances * struct.calcsize('<I12fB3xi'), 1)
                if stream.read(9) != bytes(8):  # no animated hard edges or extra data
                    return False
            # The viewer atomically replaces frame files on pose, key and undo.
            # Keep the initial packet independent even when frame one changes.
            temp = root/'instanceHold.tmp'
            shutil.copyfile(path, temp)
            temp.replace(root/'instanceHold')
            return True
        except (OSError, ValueError, struct.error):
            return False

    def capture(self, reuse=None):
        saved = cmds.currentTime(q=True)
        undo = cmds.undoInfo(q=True, state=True)
        # Own the dialog explicitly. Maya progressWindow can return None
        # even when the modal window and its busy cursor were created.
        progress = None
        try:
            cmds.undoInfo(stateWithoutFlush=False)
            cmds.refresh(suspend=True)
            if saved!=self.first:
                cmds.currentTime(self.first)
            clock_free = self._clock_free()
            # Reuse the native buckets from a clean RTX Preview. Membership
            # rebuilds and any unresolved edits still require a fresh scan.
            warm = (self.scene_dir is None and vp._last_cpp_sync_sig is not None
                    and vp._last_include_maya_std and vp._scene_extras_synced
                    and not (vp._dirty or vp._watchers_stale or vp._drag_nodes)
                    and (saved == self.first or (clock_free and self._static_ass_proxies())))
            vp.sync(not warm)
            # The VP2 compiler skips image lighting for scenes without a
            # PBR material. Live still needs its environment/background.
            if not vp._light_tex_nodes and 'aiSkyDomeLight' in cmds.allNodeTypes() and cmds.ls(type='aiSkyDomeLight'):
                vp._sync_sky_dome_ibl()
            from . import maya_scene
            if maya_scene.load_settings().get('enabled_smooth_mesh'):
                ((self.scene_dir or self.folder)/'lineSmooth').touch()
            self.send(0, 0)
            self.patch_slots = None
            holds = self.shared_frames()
            root = self.scene_dir or self.folder
            previous = None
            for frame in range(self.first, self.last + 1):
                if frame!=self.first:
                    if progress is None:
                        progress=QtWidgets.QProgressDialog('지오메트리 캐시','취소',0,self.last-self.first+1)
                        progress.setWindowTitle('ReaPencil Live')
                        progress.setWindowModality(QtCore.Qt.WindowModal)
                        progress.setMinimumDuration(350)
                    progress.setValue(frame-self.first)
                    if progress.wasCanceled():
                        raise RuntimeError('캐시 생성을 취소했습니다.')
                    if frame in holds and previous is not None:
                        try:
                            os.link(previous, root / f'frame{frame}')
                            self.capture_shared += 1
                            continue
                        except OSError:
                            pass
                    cmds.currentTime(frame)
                try:
                    self.send(1, frame)
                    previous = root / f'frame{frame}'
                except RuntimeError as exc:
                    if 'Changing topology' not in str(exc):
                        raise
                    previous = None
                    self.send(4, frame)
                if frame == self.first:
                    if clock_free and previous is not None:
                        baked = self._static_line_range(geometry=True, probe=True)
                        if baked or self._hold_instances(root):
                            (root/'still').write_text(str(round(saved)), encoding='ascii')
                            # Only a fully baked shot can use phase 9 for all
                            # geometry edits. Instances retain motion bindings.
                            self.still_stream = baked
                            break
                    if reuse and self.reuse_motion(reuse):
                        break
                    need = ((self.scene_dir or self.folder) / f'frame{frame}').stat().st_size * (self.last - frame)
                    need -= len(holds) * (root / f'frame{frame}').stat().st_size
                    if need > shutil.disk_usage(self.folder).free:
                        raise RuntimeError('로컬 캐시 디스크 공간이 부족합니다.')
        finally:
            try:
                if cmds.currentTime(q=True)!=saved:
                    cmds.currentTime(saved)
            finally:
                if progress is not None:
                    progress.close()
                    progress.deleteLater()
                cmds.refresh(suspend=False)
                cmds.undoInfo(stateWithoutFlush=undo)

    def update_render_defaults(self):
        def _attr(name, default):
            try:
                return cmds.getAttr(name)
            except Exception:
                return default
        width = max(16, min(8192, int(round(float(_attr('defaultResolution.width', self.width) or self.width)))))
        height = max(16, min(8192, int(round(float(_attr('defaultResolution.height', self.height) or self.height)))))
        animation = 1 if bool(_attr('defaultRenderGlobals.animation', False)) else 0
        start = int(round(float(_attr('defaultRenderGlobals.startFrame', self.first))))
        end = int(round(float(_attr('defaultRenderGlobals.endFrame', self.last))))
        if end < start:
            start, end = end, start
        padding = max(1, min(8, int(_attr('defaultRenderGlobals.extensionPadding', 4) or 4)))
        try:
            root_dir = cmds.workspace(q=True, rootDirectory=True) or ''
            images_rule = cmds.workspace(fileRuleEntry='images') or 'images'
            out_dir = Path(root_dir) / images_rule if root_dir else (Path.home() / 'Documents')
        except Exception:
            out_dir = Path.home() / 'Documents'
        raw_prefix = str(_attr('defaultRenderGlobals.imageFilePrefix', '') or '').strip()
        if not raw_prefix:
            try:
                scene_path = cmds.file(q=True, sceneName=True) or ''
                raw_prefix = Path(scene_path).stem if scene_path else 'ReaPencil'
            except Exception:
                raw_prefix = 'ReaPencil'
        # Strip Maya tokens like <Scene>, <RenderLayer> gracefully and sanitize filename
        cleaned = raw_prefix.replace('\\', '/')
        if '/' in cleaned:
            rel_parent, leaf = cleaned.rsplit('/', 1)
            safe_parts = [p for p in rel_parent.split('/') if p and p not in ('.', '..') and '<' not in p and '>' not in p]
            if safe_parts:
                out_dir = out_dir.joinpath(*safe_parts)
            raw_prefix = leaf
        for bad in '<>:"/\\|?*':
            raw_prefix = raw_prefix.replace(bad, '')
        prefix = raw_prefix.strip(' .') or 'ReaPencil'
        payload = (
            f'width {width}\n'
            f'height {height}\n'
            f'animation {animation}\n'
            f'start {start}\n'
            f'end {end}\n'
            f'padding {padding}\n'
            f'dir {str(out_dir)}\n'
            f'prefix {prefix}\n'
        )
        if payload == self.render_defaults_sig:
            return
        self.render_defaults_sig = payload
        temp = self.folder / 'renderDefaults.tmp'
        temp.write_text(payload, encoding='utf-8')
        self._pending_state.setdefault('renderDefaults', time.monotonic())
        self._publish_state('renderDefaults')

    @staticmethod
    def _standard_srgb_view(data, size, k, limit, acescg):
        """Use the analytical display path only for matching OCIO transforms."""
        import numpy as np
        knots = k * (np.power(1.0 + limit / k, np.linspace(0., 1., size)) - 1.0)
        b, g, r = np.meshgrid(knots, knots, knots, indexing='ij', sparse=True)
        if acescg:
            r, g, b = (1.70505*r - .62179*g - .08326*b,
                       -.13026*r + 1.14080*g - .01055*b,
                       -.02400*r - .12897*g + 1.15297*b)
        lut = np.frombuffer(data, dtype=np.float32).reshape(size, size, size, 4)
        for i, linear in enumerate((r, g, b)):
            v = np.clip(linear, 0., 1.)
            srgb = np.where(v <= .0031308, v*12.92, 1.055*np.power(v, 1./2.4) - .055)
            if not np.allclose(lut[..., i], srgb, atol=.002, rtol=0):
                return False
        return True

    def update_view_lut(self):
        def _cm_pref(flag, default):
            try:
                return cmds.colorManagementPrefs(q=True, **{flag: True})
            except Exception:
                return default

        cm_enabled = bool(_cm_pref('cmEnabled', False))
        rs_name = str(_cm_pref('renderingSpaceName', '') or '')
        disp_name = str(_cm_pref('displayName', '') or '')
        view_name = str(_cm_pref('viewName', '') or '')
        vt_name = str(_cm_pref('viewTransformName', '') or '')
        cfg_path = str(_cm_pref('configFilePath', '') or '')
        sig = (cm_enabled, rs_name, disp_name, view_name, vt_name, cfg_path)
        if sig == self.view_lut_sig:
            return
        self.view_lut_sig = sig

        magic = 0x54554C56  # "VLUT"
        version = 1
        size = 33
        shaper_k = 0.006
        shaper_max = 64.0
        temp = self.folder / 'viewLut.tmp'
        if not cm_enabled:
            temp.write_bytes(struct.pack('<IIIIff', magic, version, 0, 0, shaper_k, shaper_max))
            self._pending_state.setdefault('viewLut', time.monotonic())
            self._publish_state('viewLut')
            return

        baked = None
        lib = self.lib or getattr(vp, '_library', None)
        if lib is not None and hasattr(lib, 'rp_toon_bake_view_transform_lut'):
            try:
                fn = lib.rp_toon_bake_view_transform_lut
                fn.argtypes = [ctypes.c_int, ctypes.c_float, ctypes.c_float, ctypes.c_void_p]
                fn.restype = ctypes.c_int
                arr = (ctypes.c_float * (size * size * size * 4))()
                if fn(size, shaper_k, shaper_max, ctypes.byref(arr)) == 1:
                    baked = bytes(arr)
            except Exception:
                baked = None

        if baked is None:
            # Analytic fallback if native Maya OCIO baker is unavailable (e.g. headless/mocked)
            import numpy as np
            u = np.linspace(0.0, 1.0, size, dtype=np.float64)
            knots = shaper_k * (np.power(1.0 + shaper_max / shaper_k, u) - 1.0)
            b_g, g_g, r_g = np.meshgrid(knots, knots, knots, indexing='ij')
            acescg = 'acescg' in rs_name.lower()
            vlabel = (view_name or vt_name).lower()
            if 'raw' in vlabel:
                out_r, out_g, out_b = np.clip(r_g, 0.0, 1.0), np.clip(g_g, 0.0, 1.0), np.clip(b_g, 0.0, 1.0)
            else:
                if acescg:
                    sr =  1.70505 * r_g - 0.62179 * g_g - 0.08326 * b_g
                    sg = -0.13026 * r_g + 1.14080 * g_g - 0.01055 * b_g
                    sb = -0.02400 * r_g - 0.12897 * g_g + 1.15297 * b_g
                else:
                    sr, sg, sb = r_g, g_g, b_g
                if 'aces' in vlabel and 'un-tone' not in vlabel:
                    a0 = 0.59719 * sr + 0.35458 * sg + 0.04823 * sb
                    a1 = 0.07600 * sr + 0.90834 * sg + 0.01566 * sb
                    a2 = 0.02840 * sr + 0.13383 * sg + 0.83777 * sb
                    def _rrt(v):
                        return (v * (v + 0.0245786) - 0.000090537) / (v * (0.983729 * v + 0.4329510) + 0.238081)
                    b0, b1, b2 = _rrt(a0), _rrt(a1), _rrt(a2)
                    lr = np.clip( 1.60475 * b0 - 0.53108 * b1 - 0.07367 * b2, 0.0, 1.0)
                    lg = np.clip(-0.10208 * b0 + 1.10813 * b1 - 0.00605 * b2, 0.0, 1.0)
                    lb = np.clip(-0.00327 * b0 - 0.07276 * b1 + 1.07602 * b2, 0.0, 1.0)
                else:
                    lr, lg, lb = np.clip(sr, 0.0, 1.0), np.clip(sg, 0.0, 1.0), np.clip(sb, 0.0, 1.0)
                def _oetf(v):
                    return np.where(v <= 0.0031308, v * 12.92, 1.055 * np.power(v, 1.0 / 2.4) - 0.055)
                out_r, out_g, out_b = _oetf(lr), _oetf(lg), _oetf(lb)
            rgba = np.empty((size, size, size, 4), dtype=np.float32)
            rgba[..., 0] = np.clip(out_r, 0.0, 1.0)
            rgba[..., 1] = np.clip(out_g, 0.0, 1.0)
            rgba[..., 2] = np.clip(out_b, 0.0, 1.0)
            rgba[..., 3] = 1.0
            baked = rgba.tobytes()

        # Interpolating already-clipped display values bleeds red into
        # saturated blues. The display/export shaders can transform linear
        # RGB exactly. Preserve custom OCIO views and workspace changes.
        acescg = rs_name.lower() == 'acescg'
        if not hasattr(self, '_viewer_acescg'):
            self._viewer_acescg = vp._is_acescg_workspace()
        direct = (disp_name.lower() == 'srgb' and view_name.lower() == 'un-tone-mapped'
                  and rs_name.lower() in ('acescg', 'scene-linear rec.709-srgb')
                  and acescg == self._viewer_acescg
                  and self._standard_srgb_view(baked, size, shaper_k, shaper_max, acescg))
        if direct:
            baked = b''
        header = struct.pack('<IIIIff', magic, version, int(not direct), 0 if direct else size, shaper_k, shaper_max)
        temp.write_bytes(header + baked)
        self._pending_state.setdefault('viewLut', time.monotonic())
        self._publish_state('viewLut')

    def update_status(self, percent, label):
        value = (percent, label)
        if value == self.last_status:
            return
        self.atomic_text('status', f'{percent} {label}')
        self.last_status = value

    def atomic_text(self, name, value):
        temp = self.folder / (name + '.tmp')
        temp.write_text(value, encoding='ascii')
        self._pending_state.setdefault(name, time.monotonic())
        self._publish_state(name)

    def _publish_state(self, name):
        # Older viewers and file scanners can briefly deny a rename. Keep the
        # newest complete snapshot and retry on the next Qt tick, never sleep
        # on Maya's main thread or cancel animation jobs over a sharing conflict.
        try:
            (self.folder / (name+'.tmp')).replace(self.folder / name)
        except PermissionError as error:
            if getattr(error, 'winerror', None) not in (5, 32, 33):
                raise
            since = self._pending_state[name]
            if since and time.monotonic()-since >= 3:
                self._pending_state[name] = 0
                cmds.warning('ReaPencil Live: waiting for access to '+str(self.folder/name))
            return
        del self._pending_state[name]

    def update_post(self):
        from . import post_process as pp
        cfg = pp.get_settings()
        packed = pp.pack_floats(cfg)
        options=(int(vp.lines_before_effects()),int(vp.dof_enabled()))
        from array import array
        cache_valid = not self.fx_dirty and self.fx_fields is pp.anim._fields and self.previous_fx is not None
        if cache_valid:
            if (packed, options) == self.previous_fx:
                return
            # Scrubbing evaluates keyed controls in Maya. The viewer already
            # owns these rows. Compare at the exact precision sent to DX12.
            if self.fx_samples is not None and options == self.previous_fx[1]:
                frame = cmds.currentTime(q=True)
                if self.first <= frame <= self.last and frame == int(frame):
                    offset = (int(frame) - self.first) * len(packed)
                    if self.fx_samples[offset:offset+len(packed)] == array('f', packed):
                        self.previous_fx = (packed, options)
                        self.fx_animated = {key: cfg[key] for key in self.fx_animated}
                        return
        count = self.last - self.first + 1
        if (cache_valid and self.fx_samples is not None
                and all(cfg[k] == v for k, v in self.fx_animated.items())):
            # A static slider or colour edit can patch just those columns in
            # every cached row. Keep the other channels' exact keyed samples.
            values = self.fx_samples[:]
            for i, (before, after) in enumerate(zip(self.previous_fx[0], packed)):
                if before != after:
                    values[i::len(packed)] = array('f', [after]) * count
            animated, curves = self.fx_animated, self.fx_curves
        else:
            values = array('f')
            animated = {}
            curves = set()
            for key, paths in pp.anim._fields.items():
                sources = cmds.keyframe(paths, q=True, name=True) or []
                if sources:
                    curves.update(sources)
                    animated[key] = paths
            if animated:
                for frame in range(self.first, self.last + 1):
                    row = cfg.copy()
                    for key, paths in animated.items():
                        samples = [cmds.getAttr(plug, time=frame) for plug in paths]
                        row[key] = samples if len(paths)>1 else samples[0]
                    values.extend(pp.pack_floats(row))
            else:
                values = array('f', packed) * count
        self.fx_version += 1
        (self.folder/f'fx{self.fx_version}').write_bytes(values.tobytes())
        self.atomic_text('fxVersion', f'{self.fx_version} {options[0]} {options[1]}')
        self.fx_fields = pp.anim._fields
        self.fx_curves = curves
        self.fx_animated = {key: cfg[key] for key in animated}
        self.fx_samples = values if animated else None
        self.fx_dirty = False
        self.previous_fx = (packed,options)
        if self.fx_version > 3:
            try:
                (self.folder/f'fx{self.fx_version-3}').unlink(missing_ok=True)
            except PermissionError:
                pass

    def _brush_changed(self, msg, plug, other, identities):
        flags = om.MNodeMessage
        if not self.busy and msg & (flags.kAttributeSet | flags.kConnectionMade |
                flags.kConnectionBroken | flags.kAttributeArrayAdded | flags.kAttributeArrayRemoved):
            if msg & (flags.kConnectionMade | flags.kConnectionBroken):
                self._layout = None
            self._invalidate_maps(identities)

    def _invalidate_maps(self, identities):
        self._changed_maps.update(identities)
        self.ink_signature = None
        self.ink_error = False
        if self._layout is None:
            self.style_signature = None
            self.style_check = 0
        if not self._map_scheduled:
            self._map_scheduled = True
            QtCore.QTimer.singleShot(self.edit_delay, self._flush_map)

    def poll_brush_files(self):
        """Catch disk replacements without a Maya attribute edit."""
        now = time.monotonic()
        if self._file_watch is None or now < self._file_check or self.busy:
            return
        self._file_check = now + .5
        dirty = self._file_watch.poll(cmds)
        if dirty:
            self._invalidate_maps(dirty)

    edit_delay = 16

    def _flush_map(self):
        self._map_scheduled = False
        if (self._changed_maps or self.ink_signature is None) and self.folder and self.process and self.process.poll() is None:
            self.tick()

    def _style_changed(self, msg, plug, *_):
        if not self.busy and msg & om.MNodeMessage.kAttributeSet and plug.partialName(useLongNames=True) in (
                'overrides', 'reaToonOverrides', 'active', 'renderPriority', 'outputToRE', 'bindings'):
            self.style_check = 0
            self.ink_signature = None
            if not self._map_scheduled:
                self._map_scheduled = True
                QtCore.QTimer.singleShot(self.edit_delay, self._flush_map)

    def _watch_brushes(self, styles, targets=()):
        from . import maya_brush_maps
        if self._file_watch is None:
            self._file_watch = maya_brush_maps.FileWatch()
        self._file_watch.reset(styles, cmds)
        dependencies = {}
        for root in set(_map_nodes(styles)):
            ident = (cmds.ls(root,uuid=True) or [root])[0]
            for name in [root]+(cmds.listHistory(root, pruneDagObjects=True) or []):
                dependencies.setdefault(name,set()).add(ident)
        nodes = set(dependencies)
        for target in targets:
            dependencies.setdefault(target['node'],set())
        if dependencies == getattr(self, '_dependencies', {}):
            return
        for cb in self.brush_callbacks:
            om.MMessage.removeCallback(cb)
        self.brush_callbacks.clear()
        self.brush_nodes = set()
        for name in sorted(dependencies):
            obj = om.MSelectionList().add(name).getDependNode(0)
            self.brush_callbacks.append(om.MNodeMessage.addAttributeChangedCallback(obj, self._brush_changed if name in nodes else self._style_changed, dependencies[name]))
        self.brush_nodes = nodes
        self._dependencies = dependencies

    def update_line_styles(self):
        """Send only the style table. Geometry and camera stay resident in DXR."""
        from . import line_graph, maya_scene
        base = maya_scene.load_settings()
        graph = line_graph.snapshot()
        # objectSet also matches shading groups. Query the tag directly in
        # OpenMaya instead of issuing attributeQuery per SG on every poll.
        legacy_sets=[]
        it=om.MItDependencyNodes(om.MFn.kSet)
        while not it.isDone():
            fn=om.MFnDependencyNode(it.thisNode())
            if fn.hasAttribute('reaToonKind') and fn.findPlug('reaToonKind',False).asString()=='lineSet':
                legacy_sets.append(fn.name())
            it.next()
        legacy = [(node, cmds.sets(node, q=True) or [],
                   maya_scene._json_attr(node, 'reaToonOverrides'))
                  for node in sorted(legacy_sets)]
        # A graph rewire only changes the line table for shader targets
        # whose assigned bucket set actually changed.
        shader_targets=tuple((name, _shader_buckets(name))
                             for line in graph for target in line['sets']
                             for name in target['shaders'])
        groups = tuple((group, tuple(line_graph.get_merge_targets(group)))
                       for group in line_graph.list_merge_groups())
        signature = repr((base, graph, legacy, shader_targets, groups, line_graph.list_lines(),
                          line_parity.enabled(), line_parity.revision(), self.width, self.height, self.aspect))
        if self.style_signature == signature:
            return
        self.ink_signature = None
        targets = [z for line in graph for z in line['sets']]
        styles = ([dict(base, **z['settings']) for z in targets] +
                  [dict(base, **(v or {})) for _, _, v in legacy]) or [base]
        mode = _preferred_line_mode(styles, bool(groups), self.width)
        if any('.e[' in name or '.f[' in name for z in targets for name in z['objects']):
            mode = max(mode, 1)
        try:
            watched = targets + [dict(node=line['line']) for line in graph if 'line' in line]
            watched.extend(dict(node=node) for node in legacy_sets)
            self._watch_brushes(styles, watched)
        except ValueError as error:
            # A deleted texture should not prevent launching the viewer.
            self._watch_brushes([])
            cmds.warning('ReaPencil Live Line: ' + str(error))
        if self.object_slots is None:
            self.object_slots = {}
            self.object_paths.clear()
            self.motion_kinds={}
            motion=(self.scene_dir or self.folder)/'motionKinds'
            if motion.exists():
                self.motion_kinds=dict(tuple(map(int,line.split())) for line in motion.read_text().splitlines())
            self.replaced_shapes = set()
            self.requires_view_time = False
            for line in ((self.scene_dir or self.folder)/'objects').read_text(encoding='utf8').splitlines():
                slot, _, path = line.partition(' ')
                self.object_paths.add(path)
                # Maya's VP2 smooth geometry extractor reads the normal context.
                if not self.requires_view_time and self.motion_kinds.get(int(slot)) == 2:
                    self.requires_view_time = bool(cmds.objExists(path+'.displaySmoothMesh')
                                                   and cmds.getAttr(path+'.displaySmoothMesh'))
                for key in (path, path.rsplit('|', 1)[0]):
                    self.object_slots.setdefault(key, []).append(int(slot))

        data = self.encode_styles(base,graph,legacy)
        self.style_version += 1
        (self.folder/f'styles{self.style_version}').write_bytes(data)
        self.atomic_text('lineMode', str(mode))
        self.atomic_text('styleVersion', str(self.style_version))
        self.style_signature = signature
        self._hard_edges = any(mask & 16 for *_, mask, _angle in struct.iter_unpack('<I6fIf', data))
        if self._hard_edges:
            self.shape_dirty.update(self._stale_edges)
        if self.style_version > 3:
            try:
                (self.folder/f'styles{self.style_version-3}').unlink(missing_ok=True)
            except PermissionError:
                pass

    def encode_styles(self,base,graph,legacy):
        import struct
        from . import line_graph
        def encode(settings):
            if settings is None or settings.get('output_to_elements_only'):
                return bytes(32)
            cfg = dict(base, **settings)
            mask = (int(bool(cfg.get('outline') or cfg.get('open_edges'))) |
                    (2 if cfg.get('material_boundaries') else 0) |
                    (4 if cfg.get('intersections') else 0) |
                    (8 if cfg.get('crease') else 0) |
                    (16 if cfg.get('hard_edges') else 0))
            color = cfg.get('line_color', (.04,.04,.07))
            width = max(0.,min(float(cfg.get('line_width',1.5)),12.))
            return struct.pack('<6fIf', *color[:3], width,
                               math.cos(math.radians(float(cfg.get('crease_angle',40)))),
                               float(cfg.get('line_opacity',1)), mask,
                               math.cos(math.radians(float(cfg.get('crease_angle_max',180)))))

        table = {}
        for line in graph:
            for target in line['sets']:
                record = encode(target['settings'])
                for name in target['objects']:
                    for index in self.object_slots.get(name, ()):
                        table.setdefault(index, record)
                for shader in target['shaders']:
                    for bucket in _shader_buckets(shader):
                        if 0 <= bucket < 65536:
                            table.setdefault(65536+bucket,record)
        for _, members, overrides in legacy:
            record = encode(overrides or {})
            for name in (cmds.ls(members, long=True) or []) if members else []:
                for index in self.object_slots.get(name, ()):
                    table.setdefault(index, record)
        fallback = encode(None if line_graph.list_lines() else {})
        data = bytearray(struct.pack('<I', len(table)) + fallback)
        for index, record in table.items():
            data.extend(struct.pack('<I', index))
            data.extend(record)
        return data

    def _static_line_range(self, geometry=False, probe=False):
        """Share a single vector or CPU line layer only for a verified hold."""
        import struct
        if ((not geometry and (self.ink_camera < 0 or self.first == self.last))
                or self.ink_cache_revised or self.pending or self.pose or self.motion):
            return False
        if not geometry and not self.ink_vector and not self._clock_free():
            return False
        if cmds.ls(type='animCurve') or any(cmds.listConnections(n, source=False, destination=True)
                                             for n in cmds.ls(type='expression')):
            return False
        for node in self.brush_nodes:
            if cmds.nodeType(node) == 'time' or (cmds.objExists(node+'.useFrameExtension')
                                                and cmds.getAttr(node+'.useFrameExtension')):
                return False
        try:
            if not geometry and ((self.scene_dir or self.folder)/'instanceHold').exists():
                return True
            stride = int(((self.scene_dir or self.folder)/'lineLayout').read_text())
            if stride < 320 or stride > 16384:
                return False
            # Stream v4: version, camera array, then dynamic vertices,
            # instances and animated hard edges. All three must be empty.
            size = 12 + len(self.cameras)*stride + 24
            start = 12 + max(self.ink_camera,0)*stride
            reference = None
            frames = (self.first,) if probe or ((self.scene_dir or self.folder)/'still').exists() else range(self.first,self.last+1)
            for frame in frames:
                path = (self.scene_dir or self.folder)/f'frame{frame}'
                if path.stat().st_size != size:
                    return False
                data = path.read_bytes()
                if (struct.unpack_from('<IQ',data) != (0x52505604,len(self.cameras))
                        or data[-24:] != bytes(24)):
                    return False
                # First five 4x4 matrices are the camera, excluding unrelated
                # lighting state and native struct padding.
                matrices = data[start:start+320]
                if reference is not None and reference != matrices:
                    return False
                reference = matrices
        except (OSError, ValueError, struct.error):
            return False
        return True

    def ink_status(self):
        count = -1 if self.ink_error else len(self.ink_done)
        self.atomic_text('inkState', f'{self.ink_serial} {self.ink_camera} {count} {int(self.ink_vector)} {int(self.ink_shared)} {self.scene_version}')

    def reset_ink(self, patch=False):
        # A reader may still be consuming the preceding generation.
        if self.ink_serial > 1:
            self.worker.submit(shutil.rmtree,self.folder/f'ink{self.ink_serial-1}',ignore_errors=True)
        self.refit = None
        self.line_snapshot = None
        if not (patch and self.ink_shared and self.still_stream and not self.ink_cache_revised
                and not self.pending and not self.motion):
            self.ink_shared = self._static_line_range()
        self.ink_serial += 1
        self.ink_done.clear()
        self._ink_next = self.ink_frame
        self.ink_error = False
        if not patch:
            self.ink_status()

    def ink_settings(self):
        from . import maya_scene
        return maya_scene.load_settings()

    def _snapshot_cpu(self, frame, camera, width, height, mesh_filter=None):
        with self.sample_time(frame, geometry=True):
            scene, settings = line_parity.snapshot(
                self.cameras[camera], width, height, self.aspect,
                mesh_filter=mesh_filter, base=self.ink_settings())
            scene['frame'] = float(frame)
            return scene, settings

    def snapshot_ink(self, frame, mesh_filter=None):
        from . import maya_scene
        if not self.ink_vector:
            scene, settings = self._snapshot_cpu(frame, self.ink_camera, self.width, self.height, mesh_filter)
            self._ink_has_alpha = any(mesh.get('alpha_boundary') or mesh.get('cpu_alpha_warning')
                                      for mesh in scene.get('meshes', ()))
            return scene, settings
        with self.sample_time(frame):
            camera = self.cameras[self.ink_camera]
            settings = dict(self.ink_settings(), width=self.width, height=self.height)
            def vector_alpha(name, source, shading_engines):
                from . import alpha_boundary
                import os
                try:
                    config = alpha_boundary.render_configuration(name, source)
                    if not config:
                        return None
                    missing = [r['path'] for r in config['sources'].values()
                               if not Path(os.path.expandvars(r['path'])).is_file()]
                    if not missing:
                        return config
                    path = missing[0]
                except ValueError as error:
                    # A missing sequence cannot provide the CPU cutout. Keep
                    # the mesh visible and explicitly report the approximation.
                    label = ': animated textures and UDIM require baking'
                    node, sep, _ = str(error).partition(label)
                    if not sep or not cmds.objExists(node+'.fileTextureName'):
                        raise
                    path = cmds.getAttr(node+'.fileTextureName')
                    if Path(os.path.expandvars(path)).is_file():
                        raise
                if path not in self.missing_alpha:
                    cmds.warning('ReaPencil GPU Vector uses opaque geometry for missing alpha map ' + path)
                    self.missing_alpha.add(path)
                return None

            scene = maya_scene.export_scene(camera, settings, mesh_filter=mesh_filter,
                alpha_configuration=vector_alpha if self.ink_vector else None, live_edit=True,
                camera_override=maya_scene._camera(camera, self.aspect),
                include_normals=False, include_materials=False, as_arrays=True, allow_empty=True)
            settings.update(scene.get('settings', {}))
            settings.update(line_sets=scene['line_sets'], line_only=True, auxiliary_outputs=False,
                            exact_visibility=True, triangle_outlines=True)
            return scene, settings

    @staticmethod
    def write_packet(tmp, target, data):
        tmp.write_bytes(memoryview(data).cast("B") if data.size else b"")
        tmp.replace(target)

    def export_line_tick(self, playing=False):
        """Answer an F9 render request without changing the viewport or playback cache."""
        request = self.folder/'lineRequest'
        if self._export_ink:
            if not self._export_ink.done():
                return
            job, self._export_ink = self._export_ink, None
            job.result()
        if not request.exists():
            return
        message = self.folder/'lineRequest.read'
        try:
            request.replace(message)
        except FileNotFoundError:  # User cancelled during the poll.
            return
        token, version, camera, frame, width, height = map(int, message.read_text().split())
        output = self.folder/f'lineResult{token}'
        error = output.with_suffix('.error')

        def render_frame(scene, settings):
            try:
                pixels = line_parity.render(scene, settings)
                if pixels.nbytes != width*height*4:
                    raise ValueError('Incorrect line buffer size')
                self.write_packet(output.with_suffix('.tmp'), output, pixels)
            except Exception:
                error.touch()
                raise

        try:
            if playing or version != self.scene_version or not 0 <= camera < len(self.cameras):
                raise ValueError('Stop Maya playback and refresh the Live scene before rendering')
            if not (self.first <= frame <= self.last and 16 <= width <= 8192 and 16 <= height <= 8192):
                raise ValueError('Invalid Live export dimensions or frame')
            if shutil.disk_usage(self.folder).free < width*height*4:
                raise RuntimeError('라인 캐시 디스크 공간이 부족합니다.')
            scene, settings = self._snapshot_cpu(frame, camera, width, height)
            from .direct_maps import submit
            self._export_ink = submit(self.worker,render_frame,scene,settings)
        except Exception:
            error.touch()
            raise

    def _commit_ink(self, frame, pixels, shared_layout=None):
        directory = self.folder/f'ink{self.ink_serial}'
        directory.mkdir(exist_ok=True)
        tmp = directory/'next'
        if shutil.disk_usage(self.folder).free < pixels.nbytes:
            raise RuntimeError('라인 캐시 디스크 공간이 부족합니다.')
        target = directory/str(self.first if self.ink_shared else frame)
        if self.ink_shared and pixels.nbytes>8*1024**2:
            # The GUI may patch this array on the next point or ramp edit.
            # Serialize disk writes and retirement using immutable snapshots.
            if shared_layout is not None:
                # Freeze in the worker. Only edits to this exact packet need
                # to wait for the copy, never for the subsequent disk write.
                frozen=self.worker.submit(pixels.copy)
                shared_layout.freeze=frozen
                self.ink_io=self.ink_serial,self.worker.submit(
                    lambda: self.write_packet(tmp,target,frozen.result()))
            else:
                self.ink_io = self.ink_serial,self.worker.submit(self.write_packet,tmp,target,pixels.copy())
            return
        self.write_packet(tmp,target,pixels)
        if self.ink_shared:
            self.ink_done.update(range(self.first, self.last+1))
        else:
            self.ink_done.add(frame)
        self.ink_status()

    def ink_tick(self):
        from . import line_graph, maya_scene
        if self.ink_active:
            self.poll_brush_files()
        revision = _line_revision()
        if revision != self._line_revision:
            self._line_revision = revision
            self.ink_signature = None
            self._layout = None
            self.style_check = 0
        if self.ink_io:
            serial, future = self.ink_io
            if not future.done():
                return
            self.ink_io = None
            if serial==self.ink_serial and self.ink_signature is not None:
                future.result()
                self.ink_done.update(range(self.first,self.last+1))
                self.ink_status()
        pencil = self.folder/'pencil'
        if pencil.exists():
            message = self.folder/'pencil.read'
            pencil.replace(message)
            fields=list(map(int,message.read_text().split()))
            if len(fields)>4 and fields[4]!=self.scene_version:
                return
            camera, self.ink_frame, self.ink_playing, vector = fields[:4]
            if camera>=len(self.cameras):
                return
            if bool(vector) != self.ink_vector:
                self.ink_vector = bool(vector)
                self.ink_signature = None
                self._layout = None
                self.members_patch = None
                self.finish_drag = False
            if camera >= 0 and camera != self.ink_camera:
                self.ink_camera = camera
                self.ink_signature = None
                self._layout = None
            self.ink_active = camera >= 0
        if self.camera_settle:
            if time.monotonic() < self.camera_settle:
                return
            self.camera_settle = 0
            # A formerly static camera may now be keyed. Its old projection
            # is invalid, but the cached geometry at the same time is usable.
            if self.ink_shared and not self.ink_vector:
                self.ink_shared = self._static_line_range()
        if self.ink_job and self.ink_job.done():
            job, self.ink_job = self.ink_job, None
            if self.ink_target[0] == self.ink_serial and self.ink_signature is not None:
                pixels = job.result()
                if self._build_layout is not None and 0 < pixels.nbytes <= 384*1024**2:
                    self._layout = self._build_layout
                    self._layout.packet = pixels
                    self._layout.owners.clear()
                self._build_layout = None
                self._commit_ink(self.ink_target[1], pixels)
                if self.ink_io:
                    return
        if not self.ink_active or self.pose or ((self.motion or self.pending) and self.auto):
            return
        now = time.monotonic()
        if self.ink_signature is None or now >= self.ink_check:
            self.ink_check = now + .75
            legacy = [(name, cmds.getAttr(name+'.reaToonOverrides'), cmds.sets(name, q=True))
                      for name in maya_scene._tagged('lineSet', 'objectSet')
                      if cmds.objExists(name+'.reaToonOverrides')]
            graph, base = line_graph.snapshot(), maya_scene.load_settings()
            signature = repr((graph, legacy, base, self.width, self.height, self.aspect,
                              self.ink_camera, self.ink_vector, revision))
            if signature != self.ink_signature:
                self.ink_signature = signature
                route = routing_key(graph, base) if graph and not legacy and self.ink_vector else None
                key = (self.ink_camera, route or repr(graph), repr(base), repr(legacy))
                reusable = (self.ink_vector and self._layout is not None and self._layout_key == key
                            and self.ink_shared and not self.ink_job and not self.ink_cache_revised)
                dirty, self._changed_maps = self._changed_maps, set()
                styles_changed = self._layout_graph != repr(graph)
                self._layout_graph = repr(graph)
                self._layout_key = key
                patch = reusable and bool(dirty or styles_changed)
                self.reset_ink(patch)
                if patch and self.ink_shared:
                    try:
                        data = self._layout.update(graph, dirty, cmds, styles_changed, base)
                    except (ValueError, RuntimeError, TypeError, KeyError):
                        data = None
                    if data is not None:
                        self._line_patches += 1
                        self.ink_target = self.ink_serial, self.first
                        self._build_layout = None
                        self._commit_ink(self.first, data)
                        return
                if patch:
                    self.ink_status()
                self._layout = None
        if self.ink_error or self.ink_job or QtWidgets.QApplication.mouseButtons()!=QtCore.Qt.NoButton:
            return
        frame = self.ink_frame
        if frame in self.ink_done:
            if not self.ink_playing or len(self.ink_done) == self.last-self.first+1:
                return
            # Prefetch sequentially without re-scanning the whole cached
            # prefix for every frame of a long playback range.
            frame = next((i for i in chain(range(self._ink_next,self.last+1), range(self.first,self._ink_next))
                          if i not in self.ink_done), None)
            if frame is None:
                return
        self._ink_next = self.first if frame == self.last else frame + 1
        if shutil.disk_usage(self.folder).free < self.width*self.height*4:
            raise RuntimeError('라인 캐시 디스크 공간이 부족합니다.')
        # Retain the unrelated meshes and their UV/crease data on membership changes.
        if self.ink_vector and self.members_patch:
            previous,added,removed,signature=self.members_patch
            self.members_patch=None
            if self.ink_shared and self.ink_signature==signature and not self.line_snapshot:
                _,source,options=previous
                meshes=[m for m in source['meshes'] if m['name'] not in removed|added]
                if added:
                    partial,options=self.snapshot_ink(frame,mesh_filter=added)
                    meshes.extend(partial['meshes'])
                    source=dict(partial,brush_map_textures={**source.get('brush_map_textures',{}),
                                                            **partial.get('brush_map_textures',{})})
                self.line_snapshot=frame,dict(source,meshes=meshes),options
        # Camera motion only changes projection. Keep geometry and brush samples.
        if self.ink_vector and self.ink_shared and self.line_snapshot is None:
            from . import rtx_ink, viewport
            preview = rtx_ink._instance
            if (preview and preview.frozen and preview.animation_static and preview.signature
                    and preview.signature[1][0] == viewport._generation
                    and preview.signature[2:4] == (repr(line_graph.snapshot()),repr(maya_scene.load_settings()))
                    and preview.ink_signature is not None and not preview._changed_maps):
                source, options = preview.frozen
                opts = dict(options,width=self.width,height=self.height)
                opts.pop('_preview_intersections',None)
                opts.pop('_preview_profiles',None)
                self.line_snapshot = frame, dict(source,brush_map_textures=dict(source.get('brush_map_textures',{}))), opts
        if self.line_snapshot and (self.ink_shared or self.line_snapshot[0] == frame):
            _, scene, settings = self.line_snapshot
            with self.sample_time(frame):
                scene = dict(scene, frame=float(frame),
                             camera=maya_scene._camera(self.cameras[self.ink_camera],self.aspect))
        else:
            scene, settings = self.snapshot_ink(frame)
            self.line_snapshot = frame, scene, settings
        self.ink_target = self.ink_serial, frame
        if self.ink_vector:
            self._build_layout = VectorLayout() if self.ink_shared else None
            self.ink_job = self.worker.submit(vector_packet, scene, dict(settings,_world_strokes=True,_edit_points=self.ink_shared), self._build_layout)
        else:
            self._build_layout = None
            from .direct_maps import submit
            self.ink_job = submit(self.worker,line_parity.render,scene,settings)

    def curve_data(self, name):
        # Time/value alone cannot distinguish tangent edits from a drag
        # returned to its original position. Compare the actual curve shape.
        try:
            fn = oma.MFnAnimCurve(om.MSelectionList().add(name).getDependNode(0))
            if (not fn.isTimeInput or fn.preInfinityType != fn.kConstant
                    or fn.postInfinityType != fn.kConstant):
                return {}  # Driven keys and repeating segments can affect any frame.
            unit = om.MTime.uiUnit()
            weighted = fn.isWeighted
            return {fn.input(i).asUnits(unit): (
                        fn.value(i), weighted, fn.inTangentType(i), fn.outTangentType(i),
                        fn.getTangentXY(i, True), fn.getTangentXY(i, False))
                    for i in range(fn.numKeys)}
        except (RuntimeError, TypeError, ValueError):
            return {}

    lens_attrs=('aiEnableDOF','aiFocusDistance','aiApertureSize','aiApertureBlades',
                'aiApertureRotation','aiApertureBladeCurvature','aiApertureAspectRatio',
                'depthOfField','focusDistance','focusRegionScale','fStop')

    # Unassigned Hypershade graphs are absent from the active SG index.
    # Never infer that a light, proxy, instancer or DAG node is a spare shader.
    spare_shader_types = (frozenset(vp._TOON_NODE_TYPES) - vp._LIGHT_NODE_TYPES
                          - vp._MAYA_LIGHT_TYPES - vp._PROXY_INST_NODE_TYPES
                          - vp._IMAGER_NODE_TYPES - {'aiGobo', 'shadingEngine'})

    def route_material_key(self, plug):
        # Editing an existing key need not produce kAttributeSet on the shader.
        node = plug.node()
        name = om.MFnDependencyNode(node).name()
        groups = vp._node_to_sgs.get(name)
        if node.hasFn(om.MFn.kDagNode):
            return False
        if groups and groups & vp._active_sgs:
            vp._attr_changed(om.MNodeMessage.kAttributeSet, plug)
            self.changed = True
        # Utilities can also drive a rig. Only suppress motion when every
        # non-message output stays in the look graph up to the shading set.
        todo = [node]
        seen = set()
        while todo:
            fn = om.MFnDependencyNode(todo.pop())
            if fn.name() in seen:
                continue
            seen.add(fn.name())
            if fn.name() not in vp._node_to_sgs and fn.typeName not in self.spare_shader_types:
                return False
            for output in fn.getConnections():
                if not output.isSource or output.attribute().hasFn(om.MFn.kMessageAttribute):
                    continue
                for dst in output.destinations():
                    child = dst.node()
                    if child.hasFn(om.MFn.kShadingEngine):
                        # A newly assigned graph can predate index refresh.
                        sg = om.MFnDependencyNode(child).name()
                        if sg in vp._active_sgs and (not groups or sg not in groups):
                            return False
                        continue
                    if child.hasFn(om.MFn.kDagNode):
                        return False
                    todo.append(child)
        return True

    def on_curves(self, curves, *_):
        if self.busy:
            return
        from . import post_animation
        post_node = post_animation._node
        geometry_edit = False
        for obj in curves:
            try:
                fn = om.MFnDependencyNode(obj)
                if fn.name() in self.fx_curves:
                    self.fx_dirty = True
                destinations=fn.findPlug('output', False).destinations()
                geometry=False
                for dst in destinations:
                    if post_node and om.MFnDependencyNode(dst.node()).name()==post_node:
                        self.fx_dirty = True
                        continue
                    if om.MFnDependencyNode(dst.node()).typeName in vp._IMAGER_NODE_TYPES:
                        if om.MObjectHandle(dst.node()).hashCode() in self.imager_nodes:
                            self.imager_changed = self.changed = True
                        continue
                    if self.route_material_key(dst):
                        continue
                    lamp = self.route_light_edit(dst)
                    if self.route_camera_edit(dst) or lamp:
                        continue
                    visibility = dst.partialName(useLongNames=True) == 'visibility'
                    if not self.guide_only(dst.node(), visibility=visibility):
                        geometry=True
                if not geometry and (destinations or fn.name() in self.fx_curves):
                    continue
                geometry_edit = True
                self.curves.add(fn.name())
            except RuntimeError:
                self.fx_dirty = True
                self.full = geometry_edit = True
        if geometry_edit:
            self.still_stream = False
            # A key edit can arrive while an explicit mesh patch is waiting.
            # Static geometry is not present in the frame stream.
            self.shape_dirty.intersection_update(self.direct_mesh)
            self.history_dirty.intersection_update(self.direct_mesh)
            self.motion_reason='animation curves'
            self.note_motion(curve_edit=True)

    camera_transform_attrs = ('translate', 'rotate', 'scale', 'shear', 'offsetParentMatrix',
                              'inheritsTransform', 'jointOrient')
    camera_film_attrs = ('focalLength', 'nearClipPlane', 'farClipPlane', 'horizontalFilm',
                         'verticalFilm', 'cameraScale', 'overscan', 'filmFit', 'lensSqueeze')

    def focus_only_branch(self, node):
        # A locator is often nested under animated offset groups. Only skip
        # geometry sampling if the whole branch exclusively drives focus.
        pending = [node]
        seen = set()
        while pending:
            current = pending.pop()
            identity = om.MObjectHandle(current).hashCode()
            if identity in seen:
                continue
            seen.add(identity)
            if identity in self.shape_nodes:
                return False
            if current.hasFn(om.MFn.kTransform):
                if identity not in self.focus_nodes:
                    return False
            elif not current.hasFn(om.MFn.kLocator):
                return False
            dag = om.MFnDagNode(current)
            for output in dag.getConnections():
                if output.isSource and any(
                        om.MObjectHandle(dst.node()).hashCode() not in self.focus_helpers
                        for dst in output.destinations()):
                    return False
            pending.extend(dag.child(i) for i in range(dag.childCount()))
        return True

    def route_camera_edit(self, plug):
        node = plug.node()
        identity = om.MObjectHandle(node).hashCode()
        indices = self.camera_nodes.get(identity)
        targets = self.focus_nodes.get(identity)
        if not indices and not targets:
            return False
        attr = plug.partialName(useLongNames=True)
        if targets and attr.startswith(self.camera_transform_attrs):
            self.lens_dirty.update(targets)
        if not indices:
            if attr != 'visibility' and not attr.startswith(self.camera_transform_attrs):
                return False
            return self.focus_only_branch(node)
        if node.hasFn(om.MFn.kCamera):
            if attr in self.lens_attrs:
                self.lens_dirty.update(indices)
            elif attr.startswith(self.camera_film_attrs):
                self.camera_dirty.update(indices)
            return True
        if attr == 'visibility':
            return identity not in self.shape_nodes
        if not attr.startswith(self.camera_transform_attrs):
            return False
        self.camera_dirty.update(indices)
        # A common parent can also move the set or character meshes.
        return identity not in self.shape_nodes

    def guide_only(self, node, *, visibility=False):
        # Blocking markers and empty offsets are invisible to the renderer.
        # Check live connections, even on descendants: an animator may have
        # just turned a guide into a constraint, focus or expression driver.
        if not node.hasFn(om.MFn.kDagNode):
            return False
        stack = [node]
        seen = set()
        while stack:
            current = stack.pop()
            key = om.MObjectHandle(current).hashCode()
            if key in seen:
                continue
            if key in self.shape_nodes or key in self.focus_nodes:
                return False
            seen.add(key)
            dag = om.MFnDagNode(current)
            if dag.typeName not in ('transform', 'locator', 'nurbsCurve'):
                return False
            # Control curves are Maya overlays. Hiding a controller does not
            # change its constraint outputs, but a linked visibility plug
            # can hide a renderable object outside this hierarchy.
            if visibility:
                if dag.findPlug('visibility', False).isSource:
                    return False
            elif any(p.isSource for p in dag.getConnections()):
                return False
            stack.extend(dag.child(i) for i in range(dag.childCount()))
        return True

    def check_drafts(self):
        # Maya allows a manipulator to override an animated channel until S,
        # undo or a user time change. Switching time even once loses that
        # override. Read the DG on idle, never inside the setter callback.
        previous = self.draft_nodes
        if not previous and not self.draft_checks:
            return ()
        checks, self.draft_checks = self.draft_checks, {}
        current = {}
        for key, handle in (previous | checks).items():
            if not handle.isValid():
                continue
            fn = om.MFnDependencyNode(handle.object())
            for plug in fn.getConnections():
                if not plug.isDestination or not plug.isKeyable or plug.isCompound:
                    continue
                try:
                    source = plug.sourceWithConversion()
                    if not source.isNull and not math.isclose(
                            plug.asDouble(), source.asDouble(), rel_tol=1e-9, abs_tol=1e-10):
                        current[key] = handle
                        break
                except (RuntimeError, TypeError):
                    # Non-numeric custom channels are not manipulator values.
                    continue
        self.draft_nodes = current
        if previous and not current and self.draft_rebuild:
            self.draft_rebuild = False
            self.request_scene(self.scene_reason or 'deferred during pose')
        if previous and not current and self.draft_frames:
            # A preview replaced these frame files. Re-evaluate only those
            # frames unless an actual key edit already needs a larger range.
            self.patch_slots = None
            self.pending.update(self.draft_frames)
            self.staged.difference_update(self.draft_frames)
            self.draft_frames.clear()
        return previous.keys() | current.keys()

    def on_transform(self, msg, plug, *_):
        if self.busy or not msg & om.MNodeMessage.kAttributeSet:
            return
        if plug.isDestination or plug.isCompound:
            handle = om.MObjectHandle(plug.node())
            self.draft_checks[handle.hashCode()] = handle
        lamp = self.route_light_edit(plug)
        if self.route_camera_edit(plug) or lamp:
            return
        if om.MObjectHandle(plug.node()).hashCode() in self.look_callbacks:
            return
        attr = plug.partialName(useLongNames=True)
        if attr.startswith(('translate','rotate','scale','shear','visibility')) or (plug.isKeyable and plug.isSource):
            if attr=='visibility':
                self.defer_visibility(plug)
                return
            if self.still_stream is False and attr.startswith(('translate','rotate','scale','shear')):
                handle=om.MObjectHandle(plug.node())
                self.transform_pending[handle.hashCode()]=handle
                return
            if self.still_stream is not False and attr.startswith(('translate','rotate','scale','shear')) and self.defer_shape(plug):
                return
            if self.guide_only(plug.node()):
                return
            self.motion_reason=plug.name()
            self.note_motion()

    def flush_transforms(self, drafts=()):
        # Manipulators may write and restore a channel in the same interaction.
        # Only sample the touched transforms, after Maya has completed the edit.
        pending,self.transform_pending=self.transform_pending,{}
        for key,handle in pending.items():
            if not handle.isValid():
                continue
            fn=om.MFnTransform(handle.object())
            matrix=fn.transformation().asMatrix()
            previous=self.transform_state.get(key)
            if previous is not None and matrix.isEquivalent(previous,1e-10):
                continue
            self.transform_state[key]=matrix
            if self.queue_static_transforms(key,fn) or self.guide_only(handle.object()):
                continue
            if key in drafts:
                self.pose = self.force_pose = self.live_pose or self.follow
                continue
            self.motion_reason='transform '+fn.name()
            self.note_motion()

    def queue_static_transforms(self, key, fn):
        # The animation stream carries only deforming and instanced geometry.
        # Resampling it cannot move a prop baked into the static base.
        paths = self.shape_nodes.get(key)
        if not paths or not self.object_slots:
            return False
        static = set()
        for path in paths:
            slots = self.object_slots.get(path)
            if slots and len(slots)==1 and self.motion_kinds.get(slots[0])==0:
                static.add(path)
        if not static:
            return False
        if not self.shape_dirty:
            # flush_transforms already coalesces writes once per UI tick.
            self.shape_due = self.last_shape_sync + .016
        self.direct_mesh.update(static)
        self.shape_dirty.update(static)
        self.history_dirty.update(static)
        # Mixed hierarchies and rig drivers still need animation evaluation.
        if static != paths:
            return False
        # A prop can have several nested offset groups. Only consume the
        # transform if every child is accounted for by static geometry and
        # no transform also drives a constraint or another part of the rig.
        stack = [fn]
        seen = set()
        while stack:
            parent = stack.pop()
            if any(p.isSource for p in parent.getConnections()):
                return False
            for i in range(parent.childCount()):
                child = parent.child(i)
                if child.hasFn(om.MFn.kTransform):
                    identity = om.MObjectHandle(child).hashCode()
                    if identity not in self.shape_nodes:
                        return False
                    if identity not in seen:
                        seen.add(identity)
                        stack.append(om.MFnDagNode(child))
                elif child.hasFn(om.MFn.kMesh):
                    for plug in om.MFnDependencyNode(child).getConnections():
                        if plug.isSource and plug.partialName(useLongNames=True).startswith(
                                ('outMesh','worldMesh','worldMatrix','parentMatrix')):
                            return False
                else:
                    return False
        return True

    def defer_shape(self, plug):
        paths = self.shape_nodes.get(om.MObjectHandle(plug.node()).hashCode())
        if not paths:
            return False
        if not self.shape_dirty:
            self.shape_due = max(time.monotonic()+.045,self.last_shape_sync+.12)
        self.shape_dirty.update(paths)
        return True

    def on_shape_dirty(self,node,plug,*_):
        # History operators dirty the final input without setting a tweak.
        # Never evaluate the mesh from inside a dirty callback.
        if self.busy:
            return
        attr=plug.partialName(useLongNames=True).split('[',1)[0]
        if attr=='inMesh' and self.still_stream is False:
            # Rig evaluation dirties downstream meshes in bulk on SG edits.
            paths=self.shape_nodes.get(om.MObjectHandle(node).hashCode(),())
            if not self.direct_mesh.intersection(paths):
                return
        if attr in ('inMesh','displaySmoothMesh','smoothLevel','useSmoothPreviewForRender','renderSmoothLevel'):
            if self.defer_shape(plug):
                paths=self.shape_nodes[om.MObjectHandle(node).hashCode()]
                self.history_dirty.update(paths)
                if attr!='inMesh':
                    self.smooth_dirty.update(paths)

    def on_points(self,msg,plug,*_):
        if not self.busy and msg & (om.MNodeMessage.kAttributeSet |
                om.MNodeMessage.kAttributeArrayAdded | om.MNodeMessage.kAttributeArrayRemoved):
            if plug.partialName(useLongNames=True) in ('visibility','primaryVisibility','castsShadows'):
                self.defer_visibility(plug)
            elif plug.partialName(useLongNames=True) in (
                    'displaySmoothMesh','smoothLevel','useSmoothPreviewForRender','renderSmoothLevel'):
                self.on_shape_dirty(plug.node(),plug)
            elif plug.partialName(useLongNames=True).startswith(('pnts','pt[','controlPoints','tweaks')):
                self.defer_shape(plug)
            elif (not self.ink_vector and self.ink_camera >= 0 and
                  plug.partialName(useLongNames=True).startswith(('uvSet', 'uvpt', 'reaPencilAlphaBoundary'))):
                self.ink_signature = None

    def share_strokes(self, preview):
        # The two renderers use the same world-coordinate packet. A geometry
        # edit must not start another full edge build in the Live worker.
        layout = preview._layout
        if (not self.ink_shared or not self.ink_vector or not preview.world_strokes
                or not layout or not layout.view_independent or not layout.point_ranges
                or not all(preview.geometry[1:3]) or preview._changed_maps):
            return False
        # Retain a matching snapshot when switching back to standard VP2.
        if preview.frozen and not preview.ink_job and preview.signature:
            self.remember_preview(preview)
        self._commit_ink(self.first,layout.packet,layout)
        return True

    def remember_preview(self,preview):
        source,options=preview.frozen
        options=dict(options,width=self.width,height=self.height)
        options.pop('_preview_intersections',None)
        options.pop('_preview_profiles',None)
        self.line_snapshot=self.ink_frame,dict(source,brush_map_textures=dict(source.get('brush_map_textures',{}))),options

    def on_mesh_undo(self,*_):
        self.undo_pending=bool(self.shape_dirty)

    def topology_undo(self,scene,paths,undo):
        # Keep only the immediately preceding mesh. A valid undo must
        # reconnect the exact original DG output, not merely match counts.
        saved,self.undo_mesh=self.undo_mesh,None
        if not scene or scene.get('merge_groups') or len(paths)!=1:
            return None
        name=next(iter(paths))
        old=next((m for m in scene['meshes'] if m['name']==name),None)
        if not old:
            return None
        try:
            dag=om.MSelectionList().add(name).getDagPath(0)
            shape=om.MFnMesh(dag)
            src=shape.findPlug('inMesh',False).source()
            if src.isNull:
                return None
            if undo and saved:
                mesh,handle,attr,style=saved
                if (mesh['name']==name and handle.isValid() and handle.isAlive()
                        and handle.object()==src.node() and attr==src.name()
                        and style==self.ink_signature and old['base_vertex_count']!=shape.numVertices):
                    from .rtx_ink import Preview
                    return Preview.moved_points(mesh)
            if not undo and old['base_vertex_count']!=shape.numVertices:
                operator=om.MFnDependencyNode(src.node())
                if operator.typeName in ('polyExtrudeFace','polyExtrudeEdge','polyExtrudeVertex','polyBevel3'):
                    upstream=operator.findPlug('inputPolymesh',False).source()
                    if not upstream.isNull and om.MFnMesh(upstream.asMObject()).numVertices==old['base_vertex_count']:
                        self.undo_mesh=old,om.MObjectHandle(upstream.node()),upstream.name(),self.ink_signature
        except (RuntimeError,TypeError,ValueError,KeyError):
            pass
        return None

    def refit_snapshot(self,previous,paths,history):
        # VP2 can remain the active editor. Live owns its last CPU scene
        # and can reuse its immutable topology independently of RTX.
        if not previous or not self.ink_shared or previous[1].get('merge_groups'):
            return False
        from .rtx_ink import Preview
        frame,scene,settings=previous
        meshes=[]
        try:
            for mesh in scene['meshes']:
                name=mesh['name']
                if name in paths:
                    if name in history:
                        source=cmds.listConnections(name+'.inMesh',source=True,destination=False) or []
                        if not source or cmds.nodeType(source[0]) not in (
                                'polyMoveVertex','polyMoveEdge','polyMoveFacet','polyTweak','tweak'):
                            return False
                    mesh=Preview.moved_points(mesh)
                    if mesh is None:
                        return False
                meshes.append(mesh)
        except (RuntimeError,KeyError,TypeError,ValueError):
            return False
        self.line_snapshot=frame,dict(scene,meshes=meshes),settings
        return True

    def sync_shapes(self):
        if self.still_stream is None and ((self.scene_dir or self.folder)/'lineLayout').exists():
            self.still_stream = self._static_line_range(geometry=True)
        if self.ink_io:
            return
        if self.refit and not self.shape_dirty:
            from . import rtx_ink,viewport
            preview = rtx_ink._instance
            if not preview or self.refit!=viewport._generation:
                self.refit = None
            elif not preview.ink_job and preview.geometry!=-1 and preview.geometry[0]==viewport._generation:
                self.refit = None
                if preview.signature and preview.signature[1][0]==viewport._generation:
                    self.reset_ink(patch=True)
                    if preview.frozen:
                        self.remember_preview(preview)
                    if not self.share_strokes(preview):
                        self.ink_status()
        if (self.finish_drag and not self.shape_dirty
                and QtWidgets.QApplication.mouseButtons()==QtCore.Qt.NoButton):
            self.finish_drag=False
            previous=self.line_snapshot
            self.reset_ink(patch=True)
            self.line_snapshot=previous
            self._layout=None
            self.ink_status()
        if not self.shape_dirty or not (self.auto or self.live_pose or self.follow):
            return
        if self.still_stream is None or time.monotonic()<self.shape_due:
            return
        # A topology or per-face replacement may have retired the original
        # static range. Moving it through phase 9 would resurrect that range.
        replaced = self.shape_dirty & self.replaced_shapes if self.still_stream else set()
        if replaced:
            if not self.patch_objects(replaced,replaced):
                if self.force_scene:
                    return
                raise RuntimeError('Cannot update replaced mesh')
            self.last_shape_sync=time.monotonic()
            if self.ink_active and self.ink_vector:
                self.reset_ink(patch=True)
            if not self.shape_dirty:
                return
        # Phase 9 moves vertices only. Phase 12 also recaptures the
        # world-space hard edges, including after a style is re-enabled.
        refresh_edges = self.still_stream and self._hard_edges
        if refresh_edges or self.history_dirty or self.smooth_dirty or (not self.still_stream and not self.motion):
            paths=set(self.shape_dirty)
            if self.patch_objects(paths,paths):
                self.last_shape_sync=time.monotonic()
                if self.ink_active and self.ink_vector:
                    self.reset_ink(patch=True)
                return
            if self.force_scene:
                return
            if refresh_edges:
                self.request_scene('hard-edge geometry')
                return
        if not self.still_stream or self.ink_cache_revised or self.motion:
            if self.smooth_dirty:
                self.force_scene=True
                self.scene_due=time.monotonic()+.1
                return
            self.shape_dirty.clear()
            self.history_dirty.clear()
            self.note_motion()
            return
        from . import rtx_ink,viewport
        preview = rtx_ink._instance
        current = bool(preview and preview.published and preview.geometry!=-1)
        moving = current and preview.point_generation==viewport._generation
        if current and preview.geometry[0]!=viewport._generation and not moving:
            # A long drag can outlive any fixed timeout. Never start a second
            # full Maya export while the shared renderer is still refitting.
            if preview.edit_nodes or preview.edit_global or preview.ink_job or preview.running:
                return
            if QtWidgets.QApplication.mouseButtons()!=QtCore.Qt.NoButton or time.monotonic()<self.shape_due+.8:
                return
        dragging = QtWidgets.QApplication.mouseButtons()!=QtCore.Qt.NoButton
        if dragging and self.smooth_dirty:
            return
        if dragging and not current and self.ink_camera>=0:
            # Avoid repeated subdivision exports when the topology changes.
            # Position changes can patch a resident packet during a drag.
            if not self._layout or not self._layout.point_ranges or not self.line_snapshot:
                return
            if not self.refit_snapshot(self.line_snapshot,self.shape_dirty,self.history_dirty):
                return
        undo,self.undo_pending=self.undo_pending,False
        paths,self.shape_dirty = self.shape_dirty,set()
        history,self.history_dirty = self.history_dirty,set()
        error = self.bridge(str(self.scene_dir or self.folder),self.panel.encode(),'\n'.join(sorted(paths)).encode(),9,0,self.aspect)
        if error:
            if b'Rebuild viewer cache' in error:
                self.force_scene=True
                self.scene_due=time.monotonic()+.1
                self.shape_dirty.update(paths)
                return
            raise RuntimeError(error.decode('utf8','replace'))
        smooth,self.smooth_dirty=self.smooth_dirty,set()
        ((self.scene_dir or self.folder)/'shape.tmp').replace((self.scene_dir or self.folder)/f'shape{self.shape_revision+1}')
        self.shape_revision += 1
        self._stale_edges.update(paths)
        self.last_shape_sync=time.monotonic()
        if self.ink_camera>=0:
            previous=self.line_snapshot
            if not self.ink_vector:
                # Positions, topology, painted UVs and smooth provenance are
                # a single CPU snapshot. Never patch it with a vector mesh.
                self.finish_drag = False
                self.reset_ink()
                self.update_status(100,'LIVE')
                return
            if dragging and not current:
                import numpy as np
                layout=self._layout
                for mesh in previous[1]['meshes']:
                    name=mesh['name']
                    if name not in paths or name not in layout.point_ranges:
                        continue
                    offset,count=layout.point_ranges[name]
                    data=np.ascontiguousarray(mesh['vertices'],dtype='<f4')
                    if count*12==data.nbytes:
                        layout.packet[offset:offset+data.nbytes]=data.view(np.uint8).ravel()
                self.reset_ink(patch=True)
                self.line_snapshot=previous
                self._commit_ink(self.first,layout.packet)
                self.finish_drag=True
                return
            self.finish_drag=False
            self._layout = None
            self.reset_ink(patch=True)
            if (current and preview.frozen and (moving or preview.geometry[0]==viewport._generation)
                    and preview.base==self.ink_settings() and preview.animation_static):
                self.remember_preview(preview)
                if (not preview.ink_job or preview.point_generation==viewport._generation) and self.share_strokes(preview):
                    if preview.ink_job or preview.geometry[0]!=viewport._generation:
                        self.refit = viewport._generation
                    self.update_status(100,'LIVE')
                    return
            elif previous and self.ink_shared:
                restored=self.topology_undo(previous[1],paths,undo) if history else None
                if not history:
                    self.undo_mesh=None
                if restored:
                    meshes=[restored if m['name'] in paths else m for m in previous[1]['meshes']]
                    self.line_snapshot=self.ink_frame,dict(previous[1],meshes=meshes),previous[2]
                elif (smooth or not self.refit_snapshot(previous,paths,history)) and not previous[1].get('merge_groups'):
                    partial,opts=self.snapshot_ink(self.ink_frame,mesh_filter=paths)
                    changed={m['name']:m for m in partial['meshes']}
                    if changed.keys()==paths and not partial.get('merge_groups'):
                        meshes=[changed.get(m['name'],m) for m in previous[1]['meshes']]
                        self.line_snapshot=self.ink_frame,dict(partial,meshes=meshes),opts
            self.ink_status()
        self.update_status(100,'LIVE')

    def camera_has_motion(self, name):
        # A one-row camera override replaces the entire cached shot. Check
        # parent rigs, constraints and matrix inputs as well as direct keys.
        path = om.MSelectionList().add(name).getDagPath(0)
        while path.length():
            node = path.node()
            shape = node.hasFn(om.MFn.kCamera)
            for plug in om.MFnDependencyNode(node).getConnections():
                if not plug.isDestination:
                    continue
                attr = plug.partialName(useLongNames=True)
                if shape:
                    if attr in self.lens_attrs or attr.startswith(self.camera_film_attrs):
                        return True
                elif attr.startswith(self.camera_transform_attrs):
                    return True
            path.pop()
        return False

    def send_camera(self, index, lens=False):
        path = self.folder/'cameraStage'
        path.mkdir(exist_ok=True)
        if index >= 0:
            name=self.cameras[index]
            # A lens sample also depends on camera scale, focal length
            # and the near plane, which can themselves be animated.
            animated=self.camera_has_motion(name)
            payload=f'{self.first} {self.last}\n{name}' if animated else name
            self.busy=True
            try:
                error=self.bridge(str(path),self.panel.encode(),payload.encode(),
                                  15 if animated else 8,index,self.aspect)
            finally:
                self.busy=False
            if error:
                raise RuntimeError(error.decode('utf8','replace'))
            if not lens:
                self.camera_overrides.add(index)
        else:
            self.camera_overrides.clear()
        (path/'index').write_text(f'{index} {int(lens)}',encoding='ascii')
        path.rename(self.folder/f'camera{self.camera_revision+1}')
        self.camera_revision += 1

    def sync_focus_targets(self):
        # Rea Focus Target is a blendTwoAttr driven by the target's world
        # matrix. Target edits do not set a camera attribute in Maya.
        from . import post_animation
        targets = {}
        helpers = set()
        for index, name in enumerate(self.cameras):
            for attr in ('aiFocusDistance', 'focusDistance'):
                plug = name+'.'+attr
                if not cmds.objExists(plug):
                    continue
                driver = post_animation.focus_driver(plug)
                if not driver:
                    continue
                matrices = cmds.listConnections(driver+'.rpFocusNodes', s=True, d=False,
                                                type='multMatrix') or []
                for matrix in matrices:
                    source = cmds.connectionInfo(matrix+'.matrixIn[0]', sourceFromDestination=True)
                    if not source:
                        continue
                    helper = om.MSelectionList().add(matrix).getDependNode(0)
                    helpers.add(om.MObjectHandle(helper).hashCode())
                    world = om.MSelectionList().add(source).getPlug(0)
                    paths = om.MDagPath.getAllPathsTo(world.node())
                    path = next((p for p in paths if p.instanceNumber()==world.logicalIndex()), None)
                    while path and path.length():
                        node = path.node()
                        identity = om.MObjectHandle(node).hashCode()
                        targets.setdefault(identity,set()).add(index)
                        # Newly created locators did not exist at watch time.
                        if ((identity,'visibility') not in self.visibility_state and
                                identity not in self.focus_callbacks):
                            self.focus_callbacks[identity] = om.MNodeMessage.addAttributeChangedCallback(
                                node,self.on_transform)
                        path.pop()
        for identity in set(self.focus_callbacks)-set(targets):
            om.MMessage.removeCallback(self.focus_callbacks.pop(identity))
        self.focus_helpers = helpers
        self.focus_nodes = targets
        self.focus_dirty = False

    def sync_view(self):
        if self.focus_dirty:
            self.sync_focus_targets()
        if not (self.camera_dirty or self.lens_dirty):
            return
        # The EXE consumes numbered packets in order and removes each after
        # reading it. Keep the latest edits dirty until it has caught up,
        # especially when minimised or when an animated shot needs all keys.
        if self.camera_revision and (self.folder/f'camera{self.camera_revision}').exists():
            return
        # Full camera packets already carry the latest lens.
        self.lens_dirty.difference_update(self.camera_dirty)
        for index in tuple(self.lens_dirty):
            self.send_camera(index,lens=True)
            self.lens_dirty.discard(index)
        if not self.camera_dirty:
            return
        if not self.ink_vector and self.ink_camera in self.camera_dirty:
            if not self.camera_settle:
                if self.ink_serial > 1:
                    self.worker.submit(shutil.rmtree,self.folder/f'ink{self.ink_serial-1}',ignore_errors=True)
                self.ink_serial += 1
                self.ink_done.clear()
                self._ink_next = self.ink_frame
                self.ink_error = False
                self._layout = None
                self.ink_status()
            self.camera_settle = time.monotonic()+.18
        for index in tuple(self.camera_dirty):
            self.send_camera(index)
            self.camera_dirty.discard(index)

    def on_time(self, *_):
        if not self.busy:
            self.scrub_until = time.monotonic() + .35
            self.light_time_dirty = True
            if self.animated_imagers:
                self.imager_changed = self.changed = True
            # Live can run with the regular RTX panel disabled. In that case
            # Maya time changes alone do not publish a look packet.
            for sg, inputs in vp._animated_sg_inputs.items():
                if sg in vp._active_sgs:
                    vp._edited_plugs.setdefault(sg, set()).update(inputs)
                    vp._channel_edits.setdefault(sg, set()).update(n for n, _ in inputs)
                    vp._dirty_sgs.add(sg)
                    vp._dirty_sgs_full.add(sg)
                    vp.mark_dirty()
                    self.changed = True
            if self.follow:
                self.seek_dirty = True

    def note_motion(self, curve_edit=False):
        if not curve_edit:
            self.patch_slots = None
            self.force_pose = True
        self.last_edit = time.monotonic()
        # During automatic curve edits animate() pauses staging until we
        # know the affected range. Keep unrelated completed samples on disk.
        if self.staged and (not curve_edit or not self.auto or self.manual):
            self.pending.update(self.staged)
            self.staged.clear()
        self.pose = self.live_pose or self.follow
        self.motion = True

    def curve_ranges(self, before, after):
        if not before or not after:
            yield self.first, self.last
            return
        times = sorted(before.keys() | after.keys())
        for i,t in enumerate(times):
            if before.get(t) == after.get(t):
                continue
            # Tangents only influence adjacent segments. Value/time edits
            # can also move the adjacent keys' automatic tangents.
            tangent = t in before and t in after and before[t][0] == after[t][0]
            radius = 1 if tangent else 2
            low = self.first if i < radius else math.floor(times[i - radius])
            high = self.last if i + radius >= len(times) else math.ceil(times[i + radius])
            yield max(self.first, low), min(self.last, high)

    def needs_pose(self, frame):
        # A preview packet seeks the EXE and interrupts playback for 450 ms.
        # Independent playback should continue when editing a distant key.
        if (self.force_pose or self.follow or self.full or not self.curves
                or frame in self.previewed_frames):
            return True
        for name in self.curves:
            before = self.keys.get(name)
            if not before or not cmds.objExists(name):
                return True
            samples = getattr(self, 'curve_samples', {}).get(name)
            if samples and not cmds.getAttr('time1.enableTimewarp'):
                if self.sample_curve(name, frame) == samples[frame-self.first]:
                    continue
                return True
            if any(lo <= frame <= hi for lo,hi in self.curve_ranges(before, self.curve_data(name))):
                return True
        return False

    def affected_frames(self):
        frames = set()
        full = self.full or not self.curves
        for name in self.curves:
            if not cmds.objExists(name):
                self.keys.pop(name, None)
                getattr(self, "curve_samples", {}).pop(name, None)
                full = True
                continue
            before = self.keys.get(name)
            after = self.keys[name] = self.curve_data(name)
            old = getattr(self, 'curve_samples', {}).pop(name, None)
            if old is not None and not cmds.getAttr('time1.enableTimewarp'):
                new = self.sample_curve(name)
                if new is not None and len(old) == len(new):
                    self.curve_samples[name] = new
                    frames.update(self.first+i for i, (a,b) in enumerate(zip(old,new)) if a != b)
                    continue
            for lo,hi in self.curve_ranges(before, after):
                frames.update(range(lo, hi+1))
        # An intermediate pose may already have replaced a cache file before
        # an undo or a scrub to a different frame. Restore those files too.
        frames.update(self.previewed_frames)
        self.previewed_frames.clear()
        self.force_pose = False
        self.curves.clear()
        self.full = self.motion = False
        return set(range(self.first, self.last + 1)) if full else frames

    def queue(self, frames, manual=False):
        self.trace_sync(f"animation frames={len(frames)} manual={manual} cause={getattr(self,'motion_reason','')}")
        self.pending.update(frames)
        if manual or self.manual:
            self.patch_slots = None
            self.pending.update(self.staged)
        # A re-edited frame is overwritten in staging before atomic publish.
        self.staged.difference_update(self.pending)
        self.manual |= manual

    def publish(self, path, frames, preview):
        (path / 'frames').write_text(' '.join(map(str, [int(preview), *frames])), encoding='ascii')
        path.rename(self.folder / f'batch{self.generation+1}')
        self.generation += 1
        self._layout = None
        self.line_snapshot = None
        self.ink_cache_revised = True
        if self.ink_camera >= 0:
            if self.ink_shared:
                self.reset_ink()
                return
            if self.ink_job and self.ink_target[1] in frames:
                self.ink_target = (-1, self.ink_target[1])
            for frame in frames:
                if frame in self.ink_done:
                    self.ink_done.discard(frame)
                    (self.folder/f'ink{self.ink_serial}'/str(frame)).unlink(missing_ok=True)
            self.ink_status()

    @contextmanager
    def sample_time(self, frame, *, pose=False, geometry=False):
        busy, self.busy = self.busy, True
        try:
            saved = cmds.currentTime(q=True)
            if pose or frame == saved:
                yield
            elif geometry and self.requires_view_time:
                # MGeometryExtractor can silently return the current smooth
                # cage in a timed MDGContext. Keep the time controls frozen
                # only inside this synchronous evaluation, never across ticks.
                from shiboken6 import isValid
                slider = getattr(self, '_slider', None)
                if slider is None or not isValid(slider):
                    self._slider = slider = next((w for w in QtWidgets.QApplication.allWidgets()
                                                   if w.objectName() == 'TimeSlider'), None)
                freeze = slider is not None and slider.updatesEnabled()
                undo = cmds.undoInfo(q=True, state=True)
                if freeze:
                    slider.setUpdatesEnabled(False)
                try:
                    cmds.undoInfo(stateWithoutFlush=False)
                    cmds.refresh(suspend=True)
                    try:
                        cmds.currentTime(frame)
                        yield
                    finally:
                        cmds.currentTime(saved)
                finally:
                    try:
                        cmds.refresh(suspend=False)
                        cmds.undoInfo(stateWithoutFlush=undo)
                    finally:
                        if freeze and isValid(slider):
                            slider.setUpdatesEnabled(True)
            else:
                previous = om.MDGContext.current()
                context = om.MDGContext(om.MTime(frame, om.MTime.uiUnit()))
                context.makeCurrent()
                try:
                    yield
                finally:
                    previous.makeCurrent()
        finally:
            self.busy = busy

    def evaluate_frame(self, frame, output, *, pose=False):
        with self.sample_time(frame, pose=pose, geometry=True):
            if not pose and self.patch_slots:
                error = self.bridge(str(output), '\n'.join(self.cameras).encode(),
                                    ' '.join(map(str, self.patch_slots)).encode(), 16, frame, self.aspect)
                if not error:
                    self.object_frames += 1
                    return
                self.trace_sync(f'object sampling fallback {error!r}')
                if not (self.scene_dir or self.folder).joinpath(f'variant{frame}').exists():
                    self.patch_slots = None
            self.send(6, frame, output)

    def sync_transport(self):
        """Publish only the latest seek during playback, without evaluating geometry."""
        flags = self.folder / 'settings'
        if flags.exists():
            snapshot = self.folder / 'settings.read'
            flags.replace(snapshot)
            self.live_pose, self.auto, self.follow = (x == '1' for x in snapshot.read_text().split())
            snapshot.unlink()
            if self.follow:
                self.seek_dirty = True
            elif not self.auto and self.pending:
                self.update_status(0, 'PAUSED')
        if self.seek_dirty:
            if self.follow:
                self.seek_revision += 1
                self.atomic_text('followFrame', f'{self.seek_revision} {round(cmds.currentTime(q=True))}')
            self.seek_dirty = False

    def animate(self):
        self.sync_view()
        self.sync_shapes()
        for code in range(1, 5):
            marker = self.folder / f'request{code}'
            if not marker.exists():
                continue
            marker.unlink()
            if code == 4:
                QtCore.QTimer.singleShot(0, lambda: launch(self.panel, self.camera, self.first, self.last,
                                                          self.width, self.height) if self is _session else None)
                return
            if code == 1:
                self.force_pose = self.pose = True
            else:
                low, high = self.first, self.last
                if code == 2:
                    from maya import mel
                    slider = mel.eval('$reaLiveSlider=$gPlayBackSlider')
                    a, b = cmds.timeControl(slider, q=True, rangeArray=True)
                    low, high = max(low, int(a)), min(high, int(b)-1)
                self.queue(range(low, high+1), True)
        if self.pose:
            self.pose = False
            # Coalesce rapid drag edits while the EXE is starting or presenting.
            if self.generation and (self.folder / f'batch{self.generation}').exists():
                self.pose = True
                return
            frame = round(cmds.currentTime(q=True))
            if self.first <= frame <= self.last and self.needs_pose(frame):
                self.force_pose = False
                path = self.folder / 'pose'
                path.mkdir(exist_ok=True)
                self.evaluate_frame(frame, path, pose=True)
                self.publish(path, [frame], True)
                if self.draft_nodes:
                    self.draft_frames.add(frame)
                elif self.motion:
                    self.previewed_frames.add(frame)
                self.update_status(0 if self.motion and not self.draft_nodes else 100, 'POSE')
                return
        if self.draft_nodes:
            self.update_status(100, 'POSE')
            return
        if self.motion and self.auto and time.monotonic() - self.last_edit > .65:
            # Never merge from a frame which is still being replaced.
            self.patch_slots = self.curve_slots()
            frames = self.affected_frames()
            if frames:
                self.queue(frames)
            elif not self.pending:
                self.update_status(100, 'LIVE')
        if not self.pending or not (self.auto or self.manual):
            if self.motion:
                self.update_status(0, 'EDIT')
            return
        if (self.motion and self.auto) or QtWidgets.QApplication.mouseButtons() != QtCore.Qt.NoButton:
            return
        if time.monotonic() < getattr(self, 'scrub_until', 0) or oma.MAnimControl.isScrubbing():
            return
        path = self.folder / "staging"
        path.mkdir(exist_ok=True)
        frame = min(self.pending)
        self.evaluate_frame(frame, path)
        self.pending.remove(frame)
        self.staged.add(frame)
        self.update_status(int(100*len(self.staged)/(len(self.pending)+len(self.staged))), 'SYNC')
        if not self.pending:
            self.patch_slots = None
            self.publish(path, sorted(self.staged), False)
            self.staged.clear()
            self.manual = False
            self.update_status(100, 'LIVE')

    def trace_sync(self,reason):
        # Keep a bounded diagnostic even after the viewer temp directory is closed.
        try:
            path=Path(tempfile.gettempdir())/'ReaPencilLiveSync.log'
            mode='w' if path.exists() and path.stat().st_size>262144 else 'a'
            with path.open(mode,encoding='utf8') as stream:
                stream.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {self.folder.name} {reason}\n")
        except OSError:
            pass

    def defer_visibility(self,plug):
        # Selection tools can write the same flag or restore it before idle.
        # Never query the DG while a setter or an undo is still executing.
        handle=om.MObjectHandle(plug.node())
        key=(handle.hashCode(),plug.partialName(useLongNames=True))
        self.visibility_pending[key]=handle
        self.scene_due=time.monotonic()+.08

    def flush_visibility(self):
        pending,self.visibility_pending=self.visibility_pending,{}
        for key,handle in pending.items():
            if not handle.isValid():
                continue
            fn=om.MFnDependencyNode(handle.object())
            try:
                value=fn.findPlug(key[1],False).asBool()
            except RuntimeError:
                continue
            if self.visibility_state.get(key)==value:
                continue
            if key not in self.visibility_state and not handle.object().hasFn(om.MFn.kMesh):
                if not cmds.listRelatives(om.MFnDagNode(handle.object()).fullPathName(),
                                          allDescendents=True,type='mesh'):
                    continue
            self.visibility_state[key]=value
            if key[1]=='visibility' and self.guide_only(handle.object(), visibility=True):
                continue
            self.force_scene=True
            self.scene_reason='visibility '+fn.name()+'.'+key[1]

    def request_scene(self,reason='shader connection'):
        self.scene_reason=reason
        self.force_scene=True
        self.scene_due=time.monotonic()+.08

    def camera_list(self):
        paths=[n for n in cmds.ls(type='camera',long=True) or []
               if n==self.camera or not cmds.getAttr(n+'.orthographic')]
        if self.camera in paths:
            paths.remove(self.camera)
            paths.insert(0,self.camera)
        return paths,[om.MFnDependencyNode(om.MSelectionList().add(n).getDependNode(0)).uuid().asString()
                      for n in paths]

    def write_cameras(self):
        target=self.scene_dir or self.folder
        labels=cmds.ls(self.cameras,long=False)
        (target/'cameras').write_text('\n'.join(labels),encoding='utf8')
        (target/'cameraIds').write_text('\n'.join(self.camera_ids),encoding='ascii')

    def on_connection(self,src,dst,made,*_):
        if self.busy or not self.folder:
            return
        try:
            node=dst.node()
            identity = om.MObjectHandle(node).hashCode()
            if identity in self.light_parents or identity in self.live_lamps:
                self.light_motion = None
                if identity in self.light_parents and dst.partialName(useLongNames=True).startswith(
                        self.camera_transform_attrs + ('visibility',)):
                    self.changed = self.lighting_changed = True
            if self.route_camera_edit(dst):
                if node.hasFn(om.MFn.kCamera) and dst.partialName(useLongNames=True) in self.lens_attrs:
                    self.focus_dirty = True
                return
            if node.hasFn(om.MFn.kMesh) and dst.partialName(useLongNames=True)=='inMesh':
                if om.MFnDependencyNode(src.node()).typeName.startswith('poly') and self.defer_shape(dst):
                    self.direct_mesh.update(self.shape_nodes[om.MObjectHandle(node).hashCode()])
                    self.history_dirty.update(self.direct_mesh)
                return
            if node.hasFn(om.MFn.kShadingEngine):
                attr=dst.partialName(useLongNames=True).split('[',1)[0]
                if attr=='dagSetMembers':
                    self.assignment_changed=True
                    handle=om.MObjectHandle(src.node())
                    self.assignment_nodes[handle.hashCode()]=handle
                    self.scene_due=time.monotonic()+.012
                    # After reassignment the old SG is absent from getConnectedShaders.
                    # Remember a removed object-space binding while it is still known.
                    if (not made and handle.hashCode() in self.shape_nodes
                            and om.MFnDependencyNode(node).name() in vp._object_space_sgs):
                        self.request_scene('object-space material removal')
                elif attr in vp._SG_SHADER_PLUGS:
                    if not self.ink_vector and self.ink_camera >= 0 and attr=='surfaceShader':
                        self.ink_signature = None
                    sg=om.MFnDependencyNode(node).name()
                    if sg in vp._sg_to_bucket_idx and attr in ('surfaceShader','aiSurfaceShader','ai_surface_shader','miMaterialShader','aiVolumeShader','volumeShader'):
                        # The triangle -> bucket mapping is unchanged. Recompile
                        # this destination with exactly the RTX preview compiler.
                        vp._dirty_sgs.add(sg)
                        vp._dirty_sgs_full.add(sg)
                        vp._dirty_sgs_has_conn.add(sg)
                        vp._dirty_sgs_has_file.add(sg)
                        vp.mark_dirty()
                        self.reconnect=self.changed=True
                    elif sg in vp._active_sgs:
                        self.request_scene()
                return
            fn=om.MFnDependencyNode(node)
            from . import post_animation
            if post_animation._node and fn.name() == post_animation._node:
                self.fx_dirty = True
                return
            if (fn.typeName in vp._IMAGER_NODE_TYPES or
                    (fn.name()=='defaultArnoldRenderOptions' and dst.partialName(useLongNames=True).split('[')[0]=='imagers')):
                self.imager_reconnect=self.imager_changed=self.changed=True
            elif (node.hasFn(om.MFn.kLight) or fn.typeName in vp._LIGHT_NODE_TYPES or
                    (fn.name() == 'defaultArnoldRenderOptions' and
                     dst.partialName(useLongNames=True) == 'atmosphere') or
                    fn.name() in self.light_inputs):
                self.map_refresh=True
                self.light_due=time.monotonic()+.016
            elif fn.name() in vp._node_to_sgs:
                if (not self.ink_vector and self.ink_camera >= 0 and
                        (fn.typeName in ('file','reverse','place2dTexture') or
                         dst.partialName(useLongNames=True).startswith(('transparency','opacity')))):
                    self.ink_signature = None
                self.reconnect=self.changed=True
        except RuntimeError:
            pass

    def on_model_op(self,msg,plug,*_):
        if self.busy or not msg & om.MNodeMessage.kAttributeSet:
            return
        fn=om.MFnDependencyNode(plug.node())
        try:
            for dst in fn.findPlug('output',False).destinations():
                if dst.node().hasFn(om.MFn.kMesh) and self.defer_shape(dst):
                    paths=self.shape_nodes[om.MObjectHandle(dst.node()).hashCode()]
                    self.direct_mesh.update(paths)
                    self.history_dirty.update(paths)
        except RuntimeError:
            pass

    def on_membership(self,obj,*_):
        if self.busy or not self.folder:
            return
        try:
            if obj.hasFn(om.MFn.kCamera):
                # A transient camera from a selection tool may be gone by idle.
                self.camera_check=0
                self.camera_members_dirty=True
            elif obj.hasFn(om.MFn.kMesh):
                self.mesh_set_changed=True
                handle=om.MObjectHandle(obj)
                self.mesh_events[handle.hashCode()]=handle
                self.scene_due=time.monotonic()+.025
            elif (obj.hasFn(om.MFn.kLight) or om.MFnDependencyNode(obj).typeName in
                  (vp._LIGHT_NODE_TYPES | vp._MAYA_LIGHT_TYPES)):
                handle=om.MObjectHandle(obj)
                if hasattr(self,'live_lamps') and om.MFnDependencyNode(obj).typeName!='aiGobo':
                    self.live_lamps[handle.hashCode()]=handle
                if om.MFnDependencyNode(obj).typeName in ('aiSkyDomeLight','aiMeshLight','aiGobo'):
                    self.map_refresh=True
                else:
                    self.plain_lights=True
                self.light_due=time.monotonic()+.012
        except RuntimeError:
            pass

    @staticmethod
    def mesh_members():
        return frozenset((p,om.MObjectHandle(om.MSelectionList().add(p).getDependNode(0)).hashCode())
                         for p in cmds.ls(type='mesh',long=True,noIntermediate=True) or [])

    def send_edit(self, phase, payload):
        error=self.bridge(str(self.scene_dir or self.folder),self.panel.encode(),payload.encode(),
                          phase,self.revision+1,self.aspect)
        if error:
            raise RuntimeError(error.decode('utf8','replace'))

    def sample_one(self):
        if not self.samples or self.changed or self.shape_dirty or self.scene_due or self.pending or self.motion:
            return
        if QtWidgets.QApplication.mouseButtons()!=QtCore.Qt.NoButton:
            return
        path=next(iter(self.samples))
        directory,revision,slot,frame=self.samples.pop(path)
        if directory!=(self.scene_dir or self.folder):
            return
        self.busy=True
        try:
            payload=f'{frame} {frame}\n{slot} 2 -2 {path}'
            error=self.bridge(str(directory),self.panel.encode(),payload.encode(),14,revision,self.aspect)
            if error:
                raise RuntimeError(error.decode('utf8','replace'))
            if frame<self.last:
                self.samples[path]=(directory,revision,slot,frame+1)
        finally:
            self.busy=False

    def patch_objects(self, paths, topology):
        before=self.busy
        self.busy=True
        try:
            return self._patch_objects(paths, set(topology))
        finally:
            self.busy=before

    def _patch_objects(self, paths, topology):
        if not self.motion_kinds or not paths:
            return False
        rows=[f'{self.first} {self.last}']
        records=[]
        required=set()
        for path in sorted(paths):
            slots=self.object_slots.get(path)
            if not slots or len(slots)!=1 or slots[0] not in self.motion_kinds:
                return False
            dag=om.MSelectionList().add(path).getDagPath(0)
            fn=om.MFnMesh(dag)
            sizes=(fn.numVertices,fn.numPolygons,fn.numEdges)
            if self.assignment_changed and path not in self.direct_mesh and self.mesh_sizes.get(path,sizes)==sizes and path not in self.smooth_dirty:
                topology.discard(path)
            self.mesh_sizes[path]=sizes
            groups,_=fn.getConnectedShaders(dag.instanceNumber())
            names=[om.MFnDependencyNode(group).name() for group in groups]
            if not names:
                return False
            # Phases 12/14 look up an SG by name, so they cannot pick the
            # mesh-specific slot of a split material. Re-export its face map.
            for name in names:
                if name in vars(vp).get('_object_space_sgs', ()):
                    if self.assignment_changed:
                        return False
                    if len(vp._sg_bucket_indices(name)) > 1:
                        self.request_scene('object-space topology')
                        return False
            required.update(names)
            records.append((path,slots[0],names))
        # The preview compiler preserves bucket indices across edits. Populate
        # new entries independently; leave VP2's own membership invalidation intact.
        for name in sorted(required):
            if name in vp._active_sgs and name in vp._sg_to_bucket_idx:
                continue
            spec=vp.extract_shading_engine(name,include_maya_standard=True)
            if spec is None:
                return False
            if vp._object_space_material(spec):
                # New assignments require the full path list before binding.
                if not self.assignment_changed:
                    self.request_scene('object-space material assignment')
                return False
            idx=vp._sg_to_bucket_idx.get(name)
            if idx is None:
                idx=len(vp._sg_order)
                if not vp._push_bucket_to_cpp(name,spec,'__TOMBSTONE__'):
                    return False
                vp._sg_order.append(name)
                vp._sg_to_bucket_idx[name]=idx
            else:
                if not vp._library.rp_toon_begin_material_update(idx):
                    return False
                try:
                    if not vp._push_bucket_to_cpp(name,spec,''):
                        return False
                finally:
                    vp._library.rp_toon_end_materials_only()
            vp._active_sgs.add(name)
            vp._register_sg_upstream(name)
            for pending in (vp._dirty_sgs,vp._dirty_sgs_full,vp._dirty_sgs_has_file,vp._dirty_sgs_has_conn):
                pending.discard(name)
            vp._sg_spec_cache[(name,vp._last_include_maya_std,())]=spec
            vp._reset_cpp_sync_sig()
        for path,slot,names in records:
            index=-2 if path in topology else (-1 if len(names)>1 else vp._sg_to_bucket_idx[names[0]])
            rows.append(f'{slot} {self.motion_kinds[slot]} {index} {path}')
        self.send_edit(12,'\n'.join(rows))
        self.revision+=1
        for path,slot,names in records:
            if self.motion_kinds[slot]==0 and (path in topology or len(names)>1):
                self.replaced_shapes.add(path)
            if path in topology and self.motion_kinds[slot]==2:
                self.samples[path]=(self.scene_dir or self.folder,self.revision,slot,self.first)
        self._stale_edges.difference_update(topology)
        self.direct_mesh.difference_update(paths)
        self.shape_dirty.difference_update(paths)
        self.history_dirty.difference_update(paths)
        self.smooth_dirty.difference_update(paths)
        if not self.ink_vector and self.ink_camera >= 0:
            # Also covers material reassignments without topology changes.
            self.ink_signature = None
            self.line_snapshot = None
            self.style_signature = None
            self.style_check = 0
        self.watch_materials()
        return True

    def refresh_members(self):
        if self.retired_scenes and (self.folder/f'sceneReady{self.scene_version}').exists():
            for previous in self.retired_scenes:
                self.worker.submit(shutil.rmtree,previous,ignore_errors=True)
            self.retired_scenes.clear()
        now=time.monotonic()
        if self.camera_members_dirty or (now>=self.camera_check and not (self.scene_due or self.light_due or self.changed or self.shape_dirty)):
            self.camera_members_dirty=False
            self.camera_check=now+.35
            paths,ids=self.camera_list()
            if paths and set(zip(paths,ids))!=set(zip(self.cameras,self.camera_ids)):
                self.request_scene('camera membership')
        if self.light_due and now>=self.light_due:
            self.light_due=0
            self.lighting_changed=True
            if self.map_refresh:
                vp._sky_dirty=vp._dirty=True
                self.reconnect=True
            vp._invalidate_lights_only()
            self.changed=True
        if not self.scene_due:
            return False
        if now<self.scene_due or self.ink_io or QtWidgets.QApplication.mouseButtons()!=QtCore.Qt.NoButton:
            return True
        self.scene_due=0
        self.flush_visibility()
        # Maya inserts intermediate shapes for construction history. They
        # are not new visible objects and do not require a full DAG walk.
        history_only=False
        if self.mesh_events:
            known=self.member_ids
            history_only=all(i not in known and (not h.isValid() or om.MFnDagNode(h.object()).isIntermediateObject)
                             for i,h in self.mesh_events.items())
        self.mesh_events.clear()
        if self.scene_reason=='camera membership' and set(zip(*self.camera_list()))==set(zip(self.cameras,self.camera_ids)):
            self.force_scene=False
            self.scene_reason=''
        members=(self.members if (history_only or not self.mesh_set_changed)
                 and not self.force_scene else self.mesh_members())
        self.mesh_set_changed=False
        force,self.force_scene=self.force_scene,False
        if not force and members==self.members:
            if not self.assignment_changed:
                return False
            paths=set()
            for handle in self.assignment_nodes.values():
                if handle.isValid() and handle.object().hasFn(om.MFn.kMesh):
                    paths.update(p.fullPathName() for p in om.MFnMesh(handle.object()).getAllPaths()
                                 if p.fullPathName() in self.object_slots)
            # Swatches and transient shading assignments can outlive the
            # temporary DAG path. A missing target is not a failed patch.
            if not paths:
                self.assignment_nodes.clear()
                self.assignment_changed=False
                return False
            if self.patch_objects(paths,self.shape_dirty):
                self.assignment_nodes.clear()
                self.assignment_changed=False
                self.changed=self.reconnect=self.lighting_changed or bool(vp._dirty_sgs & vp._active_sgs)
                return True
        if self.draft_nodes:
            # capture() also walks the global timeline. Keep camera and
            # live pose updates running until the pending rebuild is safe.
            self.draft_rebuild = True
            return False
        reason=self.scene_reason or ('mesh membership' if members!=self.members else
                 'assignment fallback' if self.assignment_changed else 'mesh layout')
        self.scene_reason=''
        self.trace_sync(f"scene {self.scene_version+1} {reason} added={len(members-self.members)} removed={len(self.members-members)}")
        # Build a separate complete snapshot before switching the running
        # process. Never mix offsets from two different object tables.
        old=self.scene_dir
        paths,ids=self.camera_list()
        if not paths:
            raise RuntimeError('No perspective camera available')
        old_cameras=self.camera,self.cameras,self.camera_ids,self.ink_camera
        self.camera,self.cameras,self.camera_ids=paths[0],paths,ids
        if self.ink_camera>=0:
            previous_id=old_cameras[2][self.ink_camera]
            self.ink_camera=ids.index(previous_id) if previous_id in ids else 0
        version=self.scene_version+1
        stage=self.folder/f'scene{version}'
        stage.mkdir()
        self.scene_dir=stage
        self.busy=True
        try:
            self.write_cameras()
            reuse=None
            if (self.assignment_changed and not self.still_stream and members==self.members
                    and not (self.motion or self.pose or self.pending or self.staged or self.shape_dirty
                             or self.smooth_dirty or self.camera_dirty or self.camera_overrides)
                    and not (self.folder/f'batch{self.generation}').exists()):
                reuse=old or self.folder
            self.assignment_changed=False
            self.assignment_nodes.clear()
            self.still_stream=None
            self.ink_cache_revised=False
            self.pending.clear()
            self.staged.clear()
            self.motion=self.pose=self.manual=self.full=self.force_pose=False
            self.previewed_frames.clear()
            self.curves.clear()
            self.capture(reuse)
            self.send(5,0)
        except Exception:
            self.scene_dir=old
            self.camera,self.cameras,self.camera_ids,self.ink_camera=old_cameras
            shutil.rmtree(stage,ignore_errors=True)
            raise
        finally:
            self.busy=False
        if old:
            self.retired_scenes.append(old)
        # Camera packets live outside the versioned scene directories. A
        # queued override for an old index must not mask this new capture.
        if self.camera_revision and (self.folder/f'camera{self.camera_revision}').exists():
            self.send_camera(-1)
        self.camera_dirty.clear()
        self.lens_dirty.clear()
        self.camera_overrides.clear()
        self.scene_version=version
        self.members_patch=None
        if (self.ink_vector and self.ink_shared and self.still_stream and self.line_snapshot and self.ink_active
                and not self.line_snapshot[1].get('merge_groups') and not self._changed_maps):
            removed={p for p,_ in self.members-members}
            added={p for p,_ in members-self.members} | (self.shape_dirty-removed)
            self.members_patch=self.line_snapshot,added,removed,self.ink_signature
        self.samples.clear()
        self.direct_mesh.clear()
        self.members=members
        self.smooth_dirty.clear()
        self.revision=self.shape_revision=0
        self._stale_edges.clear()
        self.shape_dirty.clear()
        self.history_dirty.clear()
        self.lighting_changed=self.finish_drag=self.changed=self.reconnect=False
        self.undo_mesh=self.refit=self.object_slots=self.style_signature=None
        self._layout=self.line_snapshot=self.ink_signature=None
        self.ink_error=False
        self.keys={n:self.curve_data(n) for n in cmds.ls(type='animCurve')}
        self.atomic_text('sceneVersion',f'{version} {self.generation}')
        self.update_line_styles()
        self.watch()
        self.update_status(100,'LIVE')
        return True

    def route_light_edit(self, plug):
        node = plug.node()
        key = om.MObjectHandle(node).hashCode()
        if key in self.live_lamps:
            self.changed = self.lighting_changed = True
            return True
        if key not in self.light_parents:
            return False
        attr = plug.partialName(useLongNames=True)
        if attr != 'visibility' and not attr.startswith(self.camera_transform_attrs):
            return False
        self.changed = self.lighting_changed = True
        # A shared rig must still move its meshes and evaluate its drivers.
        if key in self.shape_nodes:
            return False
        stack = [node]
        while stack:
            dag = om.MFnDagNode(stack.pop())
            # Maya connects a lamp transform to defaultLightSet by default.
            if any(p.isSource and p.partialName(useLongNames=True).split('[', 1)[0] != 'instObjGroups'
                   for p in dag.getConnections()):
                return False
            for i in range(dag.childCount()):
                child = dag.child(i)
                cid = om.MObjectHandle(child).hashCode()
                if cid in self.light_parents:
                    stack.append(child)
                elif cid not in self.live_lamps:
                    return False
        return True

    def on_light_parent(self, msg, plug, *_):
        # Includes groups created after watch() installed transform callbacks.
        if not self.busy and msg & om.MNodeMessage.kAttributeSet:
            attr = plug.partialName(useLongNames=True)
            if attr == 'visibility' or attr.startswith(self.camera_transform_attrs):
                self.changed = self.lighting_changed = True

    def on_light_reparent(self, child, parent, *_):
        if self.busy or not child.length():
            return
        key = om.MObjectHandle(child.node()).hashCode()
        if key in self.light_parents or key in self.live_lamps:
            self.plain_lights = True
            self.light_due = time.monotonic() + .012

    def sync_light_time(self):
        # Called once on idle after a timeline change, never during capture.
        # Animation on an ancestor does not emit kAttributeSet on the lamp.
        if not self.light_time_dirty:
            return
        self.light_time_dirty = False
        if self.light_motion is None:
            self.light_motion = any(
                h.isValid() and oma.MAnimUtil.isAnimated(h.object(), False)
                for h in self.live_lamps.values()
            ) or any(
                p.isDestination and p.partialName(useLongNames=True).startswith(
                    self.camera_transform_attrs + ('visibility',))
                for h, _ in self.light_parents.values() if h.isValid()
                for p in om.MFnDependencyNode(h.object()).getConnections()
            )
        if self.light_motion:
            self.changed = self.lighting_changed = True

    def watch_light_parents(self):
        self.light_motion = None
        active = set()
        for handle in self.live_lamps.values():
            if not handle.isValid():
                continue
            for path in om.MDagPath.getAllPathsTo(handle.object()):
                path.pop()
                while path.length():
                    node = path.node()
                    h = om.MObjectHandle(node)
                    key = h.hashCode()
                    active.add(key)
                    old = self.light_parents.get(key)
                    if not old or not old[0].isValid():
                        if old:
                            om.MMessage.removeCallback(old[1])
                        self.light_parents[key] = (h, om.MNodeMessage.addAttributeChangedCallback(
                            node, self.on_light_parent))
                    path.pop()
        for key in self.light_parents.keys() - active:
            om.MMessage.removeCallback(self.light_parents.pop(key)[1])

    def watch_lights(self):
        # A light without a map has no upstream texture dependency to rebuild.
        lights=[]
        for identity,handle in tuple(self.live_lamps.items()):
            if not handle.isValid() or not handle.object().hasFn(om.MFn.kDagNode):
                del self.live_lamps[identity]
                continue
            dag=om.MDagPath.getAPathTo(handle.object())
            lights.append(dag.fullPathName())
            node = dag.node()
            handle=om.MObjectHandle(node)
            identity=handle.hashCode()
            self.light_handles.add(identity)
            if identity not in self.look_callbacks:
                self.look_callbacks[identity]=(handle,
                    om.MNodeMessage.addAttributeChangedCallback(node,self.on_edit))
        for identity in tuple(self.light_handles):
            entry=self.look_callbacks.get(identity)
            if entry and not entry[0].isValid():
                om.MMessage.removeCallback(entry[1])
                del self.look_callbacks[identity]
                self.light_handles.discard(identity)
        self.watch_light_parents()
        return lights

    def active_imagers(self):
        # Follow only the render options chain used by _sync_arnold_imagers.
        # A spare animated node in Hypershade should not dirty every scrub.
        self.animated_imagers = False
        self.imager_nodes.clear()
        root = 'defaultArnoldRenderOptions.imagers'
        if not cmds.objExists(root):
            return
        pending = cmds.listConnections(root, source=True, destination=False) or []
        visited = set()
        while pending:
            name = pending.pop()
            if name in visited:
                continue
            visited.add(name)
            if cmds.nodeType(name) in vp._IMAGER_NODE_TYPES:
                node = om.MSelectionList().add(name).getDependNode(0)
                self.imager_nodes.add(om.MObjectHandle(node).hashCode())
                if oma.MAnimUtil.isAnimated(node, False):
                    self.animated_imagers = True
                yield name
            if cmds.objExists(name+'.input'):
                pending.extend(cmds.listConnections(name+'.input', source=True, destination=False) or [])

    def watch_look(self):
        # Rewiring one graph must not reinstall callbacks on every mesh and
        # transform. Retain live handles and remove detached branches.
        previous=self.look_callbacks.copy()
        current={}
        names = set(vp._light_tex_nodes)
        lights = set(cmds.ls(lights=True, long=True) or [])
        lights.update(cmds.ls(type=sorted(vp._LIGHT_NODE_TYPES.intersection(cmds.allNodeTypes())),long=True) or [])
        self.live_lamps={}
        for path in sorted(lights):
            node=om.MSelectionList().add(path).getDependNode(0)
            if node.hasFn(om.MFn.kDagNode) and om.MFnDependencyNode(node).typeName!='aiGobo':
                handle=om.MObjectHandle(node)
                self.live_lamps[handle.hashCode()]=handle
        self.light_handles.clear()
        self.light_inputs=set(vp._light_tex_nodes)
        # Atmosphere is a DG input on Arnold's options, not a DAG lamp.
        atmosphere = 'defaultArnoldRenderOptions.atmosphere'
        if cmds.objExists(atmosphere):
            self.light_inputs.update(cmds.listConnections(atmosphere, source=True,
                                                         destination=False) or ())
        for light in lights:
            for source in cmds.listHistory(light,pruneDagObjects=True) or []:
                if cmds.nodeType(source) not in vp._UNWATCHABLE_NODE_TYPES:
                    self.light_inputs.add(source)
        names.update(self.light_inputs)
        names.update(lights)
        self.watch_light_parents()
        light_names=names.copy()
        names.update(self.active_imagers())
        names.update(vp._node_to_sgs)
        self.material_handles.clear()
        selection = om.MSelectionList()
        for name in names:
            try:
                selection.add(name)
            except RuntimeError:
                continue
        watched=set()
        for i in range(selection.length()):
            node = selection.getDependNode(i)
            identity=om.MObjectHandle(node).hashCode()
            if identity in watched:
                continue
            watched.add(identity)
            fn=om.MFnDependencyNode(node)
            if fn.name() in vp._node_to_sgs:
                self.material_handles[fn.name()]=identity
            if (fn.name() in light_names or fn.typeName in vp._LIGHT_NODE_TYPES or node.hasFn(om.MFn.kLight)
                    or (node.hasFn(om.MFn.kTransform) and om.MFnDagNode(node).fullPathName() in light_names)):
                self.light_handles.add(om.MObjectHandle(node).hashCode())
            entry=previous.pop(identity,None)
            if entry and not entry[0].isValid():
                om.MMessage.removeCallback(entry[1])
                entry=None
            current[identity]=entry or (om.MObjectHandle(node),
                om.MNodeMessage.addAttributeChangedCallback(node,self.on_edit))
        for _,cb in previous.values():
            om.MMessage.removeCallback(cb)
        self.look_callbacks=current
        return watched

    def watch_materials(self):
        # Shader edits only change the upstream dependency set. Do not walk
        # the entire DAG or rebuild light histories on every connection.
        names=vp._node_to_sgs.keys()
        for name in self.material_handles.keys()-names:
            identity=self.material_handles.pop(name)
            if identity not in self.light_handles:
                entry=self.look_callbacks.pop(identity,None)
                if entry:
                    om.MMessage.removeCallback(entry[1])
        for name in names-self.material_handles.keys():
            try:
                node=om.MSelectionList().add(name).getDependNode(0)
            except RuntimeError:
                continue
            handle=om.MObjectHandle(node)
            identity=handle.hashCode()
            if identity not in self.look_callbacks:
                self.look_callbacks[identity]=(handle,
                    om.MNodeMessage.addAttributeChangedCallback(node,self.on_edit))
            self.material_handles[name]=identity

    def clear_focus_targets(self):
        for cb in self.focus_callbacks.values():
            om.MMessage.removeCallback(cb)
        self.focus_callbacks.clear()
        self.focus_nodes.clear()
        self.focus_helpers.clear()
        self.focus_dirty = True

    def watch(self):
        self.clear_focus_targets()
        for cb in self.callbacks:
            om.MMessage.removeCallback(cb)
        self.callbacks.clear()
        watched=self.watch_look()
        self.callbacks.append(om.MDagMessage.addParentAddedCallback(self.on_light_reparent))
        self.callbacks.append(om.MDagMessage.addParentRemovedCallback(self.on_light_reparent))
        self.callbacks.append(om.MEventMessage.addEventCallback('Undo',self.on_mesh_undo))
        self.shape_nodes.clear()
        self.visibility_pending.clear()
        self.visibility_state.clear()
        self.transform_state={}
        self.transform_pending={}
        self.member_ids={i for _,i in self.members}
        # object_slots contains both shapes and their parent aliases. Register
        # once per exported shape and walk its ancestors only from that path.
        for name in self.object_paths:
            try:
                dag = om.MSelectionList().add(name).getDagPath(0)
                shape = dag.node()
                if not shape.hasFn(om.MFn.kMesh):
                    continue
                identity = om.MObjectHandle(shape).hashCode()
                if identity not in self.shape_nodes:
                    fn=om.MFnDependencyNode(shape)
                    for attr in ('visibility','primaryVisibility','castsShadows'):
                        self.visibility_state[identity,attr]=fn.findPlug(attr,False).asBool()
                    self.callbacks.append(om.MNodeMessage.addAttributeChangedCallback(shape,self.on_points))
                    self.callbacks.append(om.MNodeMessage.addNodeDirtyPlugCallback(shape,self.on_shape_dirty))
                path=dag.fullPathName()
                while dag.length():
                    self.shape_nodes.setdefault(om.MObjectHandle(dag.node()).hashCode(),set()).add(path)
                    dag.pop()
            except RuntimeError:
                continue
        self.camera_nodes.clear()
        for index, name in enumerate(self.cameras):
            selection = om.MSelectionList()
            selection.add(name)
            dag = selection.getDagPath(0)
            while dag.length():
                identity = om.MObjectHandle(dag.node()).hashCode()
                self.camera_nodes.setdefault(identity, set()).add(index)
                dag.pop()
        for kind in (om.MFn.kTransform, om.MFn.kCamera):
            it = om.MItDependencyNodes(kind)
            while not it.isDone():
                obj = it.thisNode()
                if kind==om.MFn.kTransform:
                    identity=om.MObjectHandle(obj).hashCode()
                    fn=om.MFnTransform(obj)
                    self.visibility_state[identity,'visibility']=fn.findPlug('visibility',False).asBool()
                    if self.still_stream is not True:
                        self.transform_state[identity]=fn.transformation().asMatrix()
                if om.MObjectHandle(obj).hashCode() not in watched or om.MObjectHandle(obj).hashCode() in self.camera_nodes:
                    self.callbacks.append(om.MNodeMessage.addAttributeChangedCallback(obj, self.on_transform))
                it.next()
        self.callbacks.append(om.MDGMessage.addConnectionCallback(self.on_connection))
        def add_op(node,*_):
            if not self.busy and om.MFnDependencyNode(node).typeName.startswith('poly'):
                self.callbacks.append(om.MNodeMessage.addAttributeChangedCallback(node,self.on_model_op))
        if self.still_stream is not True and hasattr(om.MFn,'kPolyModifier'):
            # Existing construction history operators can also be edited
            # without making a new inMesh connection.
            it=om.MItDependencyNodes(om.MFn.kPolyModifier)
            while not it.isDone():
                add_op(it.thisNode())
                it.next()
        self.callbacks.append(om.MDGMessage.addNodeAddedCallback(add_op,'dependNode'))
        self.callbacks.append(om.MDGMessage.addNodeAddedCallback(self.on_membership,'dependNode'))
        self.callbacks.append(om.MDGMessage.addNodeRemovedCallback(self.on_membership,'dependNode'))
        self.callbacks.append(oma.MAnimMessage.addAnimCurveEditedCallback(self.on_curves))
        self.callbacks.append(om.MEventMessage.addEventCallback('timeChanged', self.on_time))
        for event in (om.MSceneMessage.kBeforeNew, om.MSceneMessage.kBeforeOpen, om.MSceneMessage.kMayaExiting):
            self.callbacks.append(om.MSceneMessage.addCallback(event, self.close))

    def on_edit(self, msg, plug, *_):
        if self.busy:
            return
        if plug.node().hasFn(om.MFn.kShadingEngine) and plug.partialName(
                useLongNames=True).split('[',1)[0] in ('dagSetMembers','groupNodes'):
            # Set member array changes are handled once by on_connection.
            # A disappearing swatch must not run a full shader sync.
            return
        if plug.node().hasFn(om.MFn.kTime):
            return
        if msg & (om.MNodeMessage.kConnectionMade | om.MNodeMessage.kConnectionBroken):
            # MDGMessage already handles the destination once.
            return
        if msg & (om.MNodeMessage.kAttributeSet | om.MNodeMessage.kAttributeArrayAdded |
                  om.MNodeMessage.kAttributeArrayRemoved):
            kind = om.MFnDependencyNode(plug.node()).typeName
            # Live can run without the viewport's alpha dependency watchers.
            # Shader sliders and light changes do not invalidate CPU strokes.
            if (not self.ink_vector and self.ink_camera >= 0 and (self._ink_has_alpha or self.ink_error)
                    and kind in ('file','place2dTexture')):
                self.ink_signature = None
            if kind in vp._IMAGER_NODE_TYPES:
                self.imager_changed=True
            if om.MObjectHandle(plug.node()).hashCode() in self.light_handles:
                self.lighting_changed=True
                if om.MFnDependencyNode(plug.node()).name() in self.light_inputs:
                    self.map_refresh=True
                    self.light_due=time.monotonic()+.015
            self.changed = True

    def sync_quality(self, initial=False):
        # A revision prevents a delayed Viewer edit from undoing newer Maya
        # settings. Never write back a change just read from the other side.
        now = time.monotonic()
        if initial:
            self._quality_version = 0
            self._last_quality = None
        elif now < self._quality_check:
            return
        self._quality_check = now + 0.15
        current = (vp.rtx_upscaler(), vp.upscale_quality(),
                   vp.rtx_denoise_mode(), vp.rtx_target_samples())
        if current != self._last_quality:
            self._quality_version += 1
            self.atomic_text('previewQuality', ' '.join(map(str, (*current, self._quality_version))))
            self._last_quality = current
            return
        incoming = self.folder / 'liveQuality'
        if not incoming.exists():
            return
        try:
            path = incoming.replace(self.folder / 'liveQuality.read')
            provider, scale, denoise, samples, version = map(int, path.read_text(encoding='ascii').split())
        except (FileNotFoundError, PermissionError, ValueError):
            return
        if (version != self._quality_version or provider not in range(3) or scale not in range(6)
                or denoise not in range(4) or samples not in vp.RTX_SAMPLE_TARGETS):
            return
        quality = provider, scale, denoise, samples
        if quality == current:
            return
        scale_option = (vp.RTX_DLSS_MODE_OPTION, vp.RTX_FSR_QUALITY_OPTION,
                        vp.RTX_XESS_QUALITY_OPTION)[provider]
        for key, value in ((scale_option, scale), (vp.RTX_DENOISE_MODE_OPTION, denoise),
                           (vp.RTX_DENOISE_OPTION, int(denoise != 0)), (vp.RTX_SAMPLES_OPTION, samples)):
            cmds.optionVar(intValue=(key, value))
        vp.set_rtx_upscaler(provider)  # apply the entire snapshot once
        self._last_quality = quality
        if not cmds.about(batch=True):
            from . import preview_settings
            if cmds.window(preview_settings.WINDOW, exists=True):
                preview_settings.show()
            cmds.refresh(force=True)

    def tick(self):
        if self.busy or self.folder is None:
            return
        for name in tuple(self._pending_state):
            self._publish_state(name)
        if self.process.poll() is not None:
            if self.process.returncode:
                path = self.folder / 'viewer.log'
                cmds.warning(path.read_text(errors='replace')[-600:] if path.exists() else 'Live Viewer failed')
            self.close()
            return
        if hasattr(self, '_quality_check'):
            try:
                self.sync_quality()
            except (OSError, RuntimeError, ValueError) as exc:
                cmds.warning('ReaPencil Live Quality: ' + str(exc))
        # During Maya playback the viewer already owns the cached frames.
        # A seek is safe here, even while geometry work is paused.
        try:
            self.sync_transport()
        except (OSError, RuntimeError, ValueError) as exc:
            cmds.warning('ReaPencil Live Follow: ' + str(exc))
        if self.busy:
            return
        playing = cmds.play(q=True, state=True)
        try:
            self.export_line_tick(playing)
        except Exception as exc:
            cmds.warning('ReaPencil Live export: ' + str(exc))
        if playing:
            return
        try:
            drafts = self.check_drafts()
            if self.transform_pending:
                self.flush_transforms(drafts)
            # A simultaneous VP2 sync may already have replaced the triangle
            # routing, even when the number of material slots did not change.
            if self._object_layout_revision != vp._object_layout_revision and not self.force_scene:
                self.request_scene('object-space material layout')
            if not self.refresh_members():
                self.animate()
        except Exception as exc:
            self.motion = self.pose = self.manual = self.force_pose = False
            self.previewed_frames.clear()
            self.pending.clear()
            self.staged.clear()
            shutil.rmtree(self.folder / 'staging', ignore_errors=True)
            self.update_status(-1, 'Rebuild')
            cmds.warning('ReaPencil Live Sync: ' + str(exc))
        try:
            self.sample_one()
        except Exception as exc:
            # A stale history node should not cancel unrelated animation jobs.
            cmds.warning('ReaPencil Live Mesh Sample: ' + str(exc))
        try:
            self.update_post()
        except Exception as exc:
            cmds.warning('ReaPencil Live FX: ' + str(exc))
        try:
            now_rd = time.monotonic()
            if now_rd >= self.render_defaults_check:
                self.render_defaults_check = now_rd + 1.0
                self.update_render_defaults()
                self.update_view_lut()
        except Exception:
            pass
        try:
            if (time.monotonic() >= self.style_check and not (self.light_due or self.scene_due)
                    and (not self.changed or time.monotonic()-self.style_check>.35)):
                self.style_check = time.monotonic() + .35
                self.update_line_styles()
            self.ink_tick()
        except Exception as exc:
            if not self.ink_error:
                self.ink_error = True
                self.ink_status()
                cmds.warning('ReaPencil Live Line: ' + str(exc))
        try:
            self.sync_light_time()
        except RuntimeError:
            # A removed light can remain in the registry until watch_lights.
            self.light_motion = None
            self.changed = self.lighting_changed = True
        # Read final DAG matrices on idle, never from a Maya dirty callback.
        # This also covers Live-only sessions without an active VP2 panel.
        if not self.scene_due and vp._object_space_sgs and vp._refresh_object_spaces():
            self.changed = True
        # Completed AxF imports do not emit a Maya attribute-change event.
        if self.async_look!=getattr(vp,"_async_look",0):
            self.async_look=vp._async_look
            self.changed=True
        if self.scene_due or self.light_due or not self.changed:
            return
        self.changed = False
        try:
            reconnect = self.reconnect or bool(vp._dirty_sgs_has_conn or vp._watchers_stale)
            self.reconnect=False
            plain=self.plain_lights and not self.map_refresh
            if vp._dirty and (not plain or vp._dirty_sgs & vp._active_sgs):
                geom=vp._geom_dirty
                try:
                    if geom and vp._dirty_sgs & vp._active_sgs and not self.mesh_set_changed:
                        vp._geom_dirty=False
                    vp.sync()
                finally:
                    if geom:
                        vp._geom_dirty=vp._dirty=True
            if self._object_layout_revision != vp._object_layout_revision:
                self.request_scene('object-space material layout')
                return
            if self.imager_changed:
                vp._sync_arnold_imagers()
            lights=self.lighting_changed
            if plain:
                light_paths=self.watch_lights()
                self.send_edit(13, '\n'.join(light_paths))
            else:
                self.send(2 if lights else 10, self.revision + 1)
            self.plain_lights=self.map_refresh=self.lighting_changed=False
            self.revision += 1
            self.imager_changed=False
            # Scalar exposure edits do not change the watched graph.
            if self.imager_reconnect:
                self.imager_reconnect=False
                self.watch_look()
            elif reconnect:
                if lights and not plain:
                    self.watch_look()
                else:
                    self.watch_materials()
        except Exception as exc:
            if 'Material layout changed' in str(exc):
                self.request_scene('material layout')
            else:
                cmds.warning('ReaPencil Live: ' + str(exc))

    def start(self, test=False):
        if cmds.play(q=True, state=True):
            cmds.play(state=False)
        if not self.executable.exists() or not vp.register():
            raise RuntimeError('ReaPencil Live 설치 및 Maya OpenGL Core 설정을 확인하세요.')
        if not vp.rtx_enabled():
            raise RuntimeError('ReaPencil RTX를 켜고 다시 실행하세요.')
        self.lib = ctypes.PyDLL(vp._library._name)
        self.bridge = self.lib.rp_live
        self.bridge.argtypes = [ctypes.c_wchar_p, ctypes.c_char_p, ctypes.c_char_p,
                                ctypes.c_int, ctypes.c_int, ctypes.c_double]
        self.bridge.restype = ctypes.c_char_p
        self.folder = Path(tempfile.mkdtemp(prefix='ReaLive_'))
        start = time.monotonic()
        self.camera = (cmds.ls(self.camera, long=True) or [self.camera])[0]
        self.cameras,self.camera_ids=self.camera_list()
        self.write_cameras()
        self.atomic_text('aspect', str(self.aspect))
        if not test:
            self.sync_quality(initial=True)
        self.update_render_defaults()
        self.update_view_lut()
        from . import post_process as pp
        if pp.find_scene_node() and not pp.anim._fields:
            pp.sync_from_scene(refresh_window=False)
        self.update_post()
        self.update_status(100, 'LIVE')
        vp._live_owner = self
        self.capture()
        self.send(5, 0)
        self.update_line_styles()
        self.keys = {n: self.curve_data(n) for n in cmds.ls(type='animCurve')}
        self.members=self.mesh_members()
        print('ReaPencil Live cache %.2fs' % (time.monotonic() - start))
        self.watch()
        rate = om.MTime(1, om.MTime.kSeconds).asUnits(om.MTime.uiUnit())
        args = [self.executable, self.folder, self.first, self.last, self.width, self.height, rate]
        from . import i18n
        if i18n.language() == 'en':
            args.append('en')
        if vp._is_acescg_workspace():
            args.append('acescg')
        startup=subprocess.STARTUPINFO()
        startup.dwFlags |= 0x00000080  # STARTF_FORCEOFFFEEDBACK
        self.process = subprocess.Popen(list(map(str, args)) + (['test'] if test else []),
                                        startupinfo=startup,cwd=str(self.executable.parent))
        self.timer.start(16)

    def close(self, *_):
        global _session
        self.timer.stop()
        self.clear_focus_targets()
        if vp._live_owner is self:
            vp._live_owner = None
            from . import preview_renderers
            preview_renderers.schedule_release_gpu()
        self.worker.shutdown(wait=self.ink_io is not None, cancel_futures=True)
        self._watch_brushes([])
        for _,cb in self.look_callbacks.values():
            om.MMessage.removeCallback(cb)
        self.look_callbacks.clear()
        for _,cb in self.light_parents.values():
            om.MMessage.removeCallback(cb)
        self.light_parents.clear()
        for cb in self.callbacks:
            om.MMessage.removeCallback(cb)
        self.callbacks.clear()
        if self.folder:
            if self.process and self.process.poll() is None:
                (self.folder / 'stop').touch()
                try:
                    self.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    self.process.wait()
            self.send(3, 0)
            shutil.rmtree(self.folder, ignore_errors=True)
            self.folder = None
        if _session is self:
            _session = None


def _perspective_shape(camera):
    path = om.MSelectionList().add(camera).getDagPath(0)
    if path.node().hasFn(om.MFn.kTransform):
        path.extendToShape()
    if not path.node().hasFn(om.MFn.kCamera) or om.MFnCamera(path).isOrtho():
        raise RuntimeError('ReaPencil Live: Select a perspective camera.')
    return path.fullPathName()


def launch(panel, camera, first, last, width, height, test=False):
    global _session
    # Normalize a public caller's camera transform to the shape IDs used by
    # camera_list before replacing any working session.
    camera = _perspective_shape(camera)
    if _session:
        _session.close()
    _session = Session(panel, camera, first, last, width, height)
    try:
        _session.start(test)
        return _session
    except Exception:
        _session.close()
        raise


def show():
    from maya.api import OpenMayaUI
    from .view_scope import active_model_panel
    panel = active_model_panel()
    if not panel:
        raise RuntimeError('ReaPencil Live: Open a perspective viewport.')
    view = OpenMayaUI.M3dView.getM3dViewFromModelPanel(panel)
    camera = view.getCamera().fullPathName()
    first, last = (int(cmds.playbackOptions(q=True, **{field: True})) for field in ('minTime', 'maxTime'))
    width, height = view.portWidth(), view.portHeight()
    return launch(panel, camera, first, last, width, height)
