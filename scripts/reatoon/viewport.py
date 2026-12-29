"""Live Viewport 2.0 polygon lines for RevToon.

World-space line segments are sent directly to MUIDrawManager. Maya's VP2
scene depth tests visible lines. An optional dashed x-ray underlay is a fast
hidden-line preview, not the CPU renderer's visibility-split vector result.

Type ID 0x0007F7F7 is in Autodesk's site-local development range (0..0x7ffff).
It is NOT a globally allocated distribution ID and may collide with another
site's custom plug-in. This is a technical identity, not a licensing mechanism.

References:
https://help.autodesk.com/cloudhelp/2022/ENU/Maya-SDK/Maya-Python-API/Dependency-Graph-Plug-in-Basics/Dependency-Graph-Plug-ins.html
https://help.autodesk.com/cloudhelp/2026/ENU/MAYA-API-REF/cpp_ref/class_m_h_w_render_1_1_m_u_i_draw_manager.html
"""
import json
import math
import time
import os

from maya import cmds
from maya.api import OpenMaya as om
from maya.api import OpenMayaRender as omr
from maya.api import OpenMayaUI as omui
# Load our callback dependency before Maya enters scene-file security scope.
from .view_scope import is_display_set

NODE_NAME = "reaToonViewport"
TYPE_ID = om.MTypeId(0x0007F7F7)
DRAW_CLASSIFICATION = "drawdb/geometry/reaToonViewport"
DRAW_REGISTRANT = "ReaToonViewportDraw"
# Bound estimated resident Python geometry and native draw buffers, rather
# than rejecting a scene merely for exceeding an arbitrary triangle count.
MAX_GEOMETRY_BYTES = 512 * 1024 * 1024
MAX_DRAW_BYTES = 64 * 1024 * 1024
MAX_SEGMENTS = MAX_DRAW_BYTES // (2 * 4 * 8)

_registered = False
_callbacks = []
_node_callbacks = []
_watchers_stale = True
_generation = 1
_time_generation = 0
_ink_invalidate = None
_snapshot_generation = -1
_snapshot = None
_settings_key = None
_intersection_cache = None
_snapshot_ms = 0.0
_prepared_edges = None
_static_draw_cache = None
_last_report = {"state": "disabled", "segments": 0, "warnings": []}
_gpu_scene = None
_gpu_rebuild = True
_gpu_graph_dirty = True
_native_lib = None
_native_plugin = None
_native_last_groups = None
_refresh_pending=False
_exiting=False
_gpu_style_dirty=False
_graph_mode=False
_retained_native=False
_view_mesh_filter=None
_geometry_dirty_objects=set()
_geometry_dirty_all=False
_selection_callbacks=[]
_rig_drag_dirty=False
_smooth_rebuild_only=False
_visibility_dirty=False


_fast_target_revision=0
_alpha_dependency_hashes=set()
_alpha_shader_hashes=set()
_sg_member_snapshots={}
_scene_mesh_paths=set()
_watched_node_hashes=set()
_watched_display_set_hashes=set()
_incremental_mesh_dirty=False
_pending_watch_handles=[]
_incremental_changed_hashes=set()
_incremental_reexport_hashes=set()
_last_time_change_ts=0.0
_time_change_burst=0
_time_changed_only=False
_in_playback=False


def _is_internal_preview_geom(obj):
    """True for Maya Material Viewer / Hypershade shaderball / swatch internal nodes."""
    if obj is None or obj.isNull():
        return False
    try:
        fn = om.MFnDependencyNode(obj)
        is_def = getattr(fn, 'isDefaultNode', False)
        if is_def() if callable(is_def) else is_def:
            return True
        can_write = getattr(fn, 'canBeWritten', None)
        if can_write is not None and not (can_write() if callable(can_write) else can_write):
            return True
        lname = fn.name().lower()
        if any(tok in lname for tok in ('shaderball', 'materialviewer', 'swatch', 'hyperview')):
            return True
        if obj.hasFn(om.MFn.kDagNode):
            dag = om.MFnDagNode(obj)
            full_path = dag.fullPathName()
            if _scene_mesh_paths and full_path in _scene_mesh_paths:
                return False
            full_l = full_path.lower()
            if any(tok in full_l for tok in ('shaderball', 'materialviewer', 'swatch')):
                return True
            cur = obj
            check_hidden = bool(_scene_mesh_paths)
            for _ in range(16):
                if cur is None or cur.isNull() or cur.hasFn(om.MFn.kWorld):
                    break
                p_fn = om.MFnDependencyNode(cur)
                p_cw = getattr(p_fn, 'canBeWritten', None)
                if p_cw is not None and not (p_cw() if callable(p_cw) else p_cw):
                    return True
                if check_hidden:
                    try:
                        if p_fn.findPlug('hiddenInOutliner', False).asBool():
                            return True
                    except RuntimeError:
                        pass
                if not cur.hasFn(om.MFn.kDagNode):
                    break
                p_dag = om.MFnDagNode(cur)
                cur = p_dag.parent(0) if p_dag.parentCount() else None
    except RuntimeError:
        pass
    return False


def _sg_real_members(sg_obj):
    """Snapshot real (non-shaderball/swatch) DAG members of a shadingEngine/set deterministically."""
    members = []
    try:
        fn_set = om.MFnSet(sg_obj)
        sel = fn_set.getMembers(flatten=False)
        for i in range(sel.length()):
            try:
                dag, comp = sel.getComponent(i)
                node = dag.node()
                if _is_internal_preview_geom(node):
                    continue
                if comp.isNull():
                    comp_key = 0
                elif comp.hasFn(om.MFn.kSingleIndexedComponent):
                    elems = om.MFnSingleIndexedComponent(comp).getElements()
                    n_el = len(elems)
                    if n_el == 0:
                        comp_key = (comp.apiType(), 0)
                    elif n_el <= 8:
                        comp_key = (comp.apiType(), tuple(int(x) for x in elems))
                    else:
                        import numpy as _np
                        arr = _np.asarray(elems, dtype=_np.int32)
                        comp_key = (comp.apiType(), n_el, int(arr[0]), int(arr[-1]), hash(arr.tobytes()))
                else:
                    comp_key = comp.apiType()
                members.append((om.MObjectHandle(node).hashCode(), dag.instanceNumber(), comp_key))
            except (RuntimeError, TypeError):
                try:
                    dep = sel.getDependNode(i)
                    if not _is_internal_preview_geom(dep):
                        members.append((om.MObjectHandle(dep).hashCode(), -1, 0))
                except (RuntimeError, TypeError):
                    pass
                continue
    except (RuntimeError, TypeError):
        return None
    return frozenset(members)
def request_refresh(graph_changed=False,style_changed=False,ink_attr=None):
    global _fast_target_revision
    if graph_changed or style_changed:_fast_target_revision+=1
    if graph_changed:
        try:
            from . import toon_viewport
            if toon_viewport._library is not None:
                toon_viewport._library.rp_toon_set_python_dirty(1)
        except Exception:
            pass
    """Coalesce editor/DG changes; never redraw inside a DG deletion callback."""
    global _gpu_graph_dirty,_gpu_style_dirty
    _gpu_graph_dirty |= graph_changed;_gpu_style_dirty |= style_changed
    _invalidate(ink_attr=ink_attr)
    _request_redraw()


def _request_redraw():
    global _refresh_pending
    if _refresh_pending or _exiting or cmds.about(batch=True):return
    from maya import utils
    _refresh_pending=True
    def redraw():
        global _refresh_pending
        _refresh_pending=False
        if _exiting or not _registered:return
        nodes=helper_nodes()
        if any(cmds.getAttr(n+'.linePreviewEnabled') for n in nodes):cmds.refresh(force=True)
    utils.executeDeferred(redraw)


def _mark_visibility_dirty(*_):
    global _visibility_dirty
    _visibility_dirty = True
    try:
        from . import retained_viewport
        retained_viewport.mark_dirty()
    except Exception:
        pass
    try:
        from . import toon_viewport
        toon_viewport._invalidate_shadows()
    except Exception:
        pass


def _invalidate(*_, ink_attr=None, ink_selected=None):
    global _generation, _geometry_dirty_all, _time_changed_only
    _generation += 1
    if _ink_invalidate is not None:
        _ink_invalidate(_[0] if _ else ink_selected, ink_attr)
    if _ and isinstance(_[0],om.MObject):
        _geometry_dirty_objects.add(om.MObjectHandle(_[0]).hashCode())
    else:
        _geometry_dirty_all = True
        _time_changed_only = False
    try:
        from . import retained_viewport
        retained_viewport.mark_dirty()
    except Exception:
        pass


def _on_time_changed(*_):
    global _generation, _time_generation, _last_time_change_ts, _time_change_burst, _time_changed_only
    now = time.perf_counter()
    if now - _last_time_change_ts < 0.45:
        _time_change_burst = min(_time_change_burst + 1, 1000)
    else:
        _time_change_burst = 1
    _last_time_change_ts = now
    _time_generation += 1
    _generation += 1
    if not _geometry_dirty_all:
        _time_changed_only = True
    try:
        from . import retained_viewport
        retained_viewport.mark_dirty()
    except Exception:
        pass


def _on_playback_changed(state, *_):
    global _in_playback
    _in_playback = bool(state)
    if not _in_playback:
        try:
            from . import retained_viewport
            retained_viewport.on_playback_stop()
        except Exception:
            pass


def _poly_topology_changed(node, *_):
    """Guard against false-positive polyTopologyChanged on skinned/deforming meshes,
    and handle single-mesh topology edits / construction-history teardown incrementally."""
    global _incremental_mesh_dirty, _fast_target_revision
    if _gpu_scene is not None and not _gpu_rebuild and node is not None and not node.isNull():
        try:
            key = om.MObjectHandle(node).hashCode()
            idx = getattr(_gpu_scene, 'mesh_index_by_node', {}).get(key)
            if idx is not None:
                fn = om.MFnMesh(node)
                cur_counts = (fn.numVertices, fn.numPolygons, fn.numEdges)
                if cur_counts == _gpu_scene.topo_counts[idx]:
                    if _gpu_scene.deformable[idx] or _in_playback or (time.perf_counter() - _last_time_change_ts) < 0.5:
                        _invalidate(node,ink_attr='sameCounts')
                        return
            if _can_incremental_mesh_update():
                _incremental_reexport_hashes.add(key)
                _fast_target_revision += 1
                _incremental_mesh_dirty = True
                _invalidate(ink_selected=node,ink_attr='topology')
                return
        except RuntimeError:
            if _can_incremental_mesh_update():
                _fast_target_revision += 1
                _incremental_mesh_dirty = True
                _invalidate()
                return
    _scene_changed()


_VISIBILITY_ATTR_NAMES = frozenset((
    'visibility', 'lodVisibility', 'overrideVisibility', 'overrideEnabled', 'drawOverride',
))


def _node_dirty_plug(node, plug, *_):
    base_name = None
    global _gpu_rebuild, _smooth_rebuild_only
    try:
        if plug is not None and not plug.isNull:
            base_name = plug.partialName(useLongNames=True).split('.', 1)[0].split('[', 1)[0]
            if base_name in _VISIBILITY_ATTR_NAMES:
                _mark_visibility_dirty()
                return
            if base_name in _IGNORED_ATTR_NAMES:
                return
            if _in_playback:
                return
            kind = om.MFnDependencyNode(node).typeName
            # Maya wires the tool handle to a transform's worldMatrix. Moving
            # the handle does not change the mesh or its hard/soft edge flags.
            if kind == 'polySoftEdge' and base_name == 'manipMatrix':
                return
            if kind in ('polyCrease', 'polySoftEdge') or 'crease' in base_name.lower():
                _gpu_rebuild = True
                _smooth_rebuild_only = False
            if node.hasFn(om.MFn.kMesh) and base_name in ('pnts', 'pt', 'outMesh', 'inMesh', 'tweaks'):
                if _gpu_scene is not None and hasattr(_gpu_scene, 'mark_deformable_node'):
                    _gpu_scene.mark_deformable_node(om.MObjectHandle(node).hashCode())
    except RuntimeError:
        pass
    _invalidate(node,ink_attr=base_name)


def _scene_changed(*_):
    global _fast_target_revision
    _fast_target_revision+=1
    global _watchers_stale, _gpu_rebuild, _gpu_graph_dirty,_smooth_rebuild_only
    _smooth_rebuild_only=False
    _watchers_stale = True
    _gpu_rebuild = True
    _gpu_graph_dirty = True
    _invalidate()


_IGNORED_NODE_TYPES = frozenset((
    'nodeGraphEditorInfo', 'nodeGraphEditorBookmarkInfo', 'hyperLayout', 'hyperView',
    'hyperGraphInfo', 'materialInfo', 'defaultViewColorManager', 'renderView',
    'script', 'selectionListOperator', 'time', 'displayLayer', 'displayLayerManager',
    'renderLayer', 'renderLayerManager', 'lightLinker', 'partition', 'dagPose',
    'shadingMap', 'swatch', 'renderTarget',
))
_IGNORED_ATTR_NAMES = frozenset((
    'caching', 'frozen', 'nodeState', 'isHistoricallyInteresting', 'binMembership',
    'message', 'hyperLayout', 'swatch', 'hardwareShader', 'materialInfo',
    'raySampler', 'pointCamera', 'pointCameraX', 'pointCameraY', 'pointCameraZ',
    'normalCamera', 'normalCameraX', 'normalCameraY', 'normalCameraZ',
    'triangleNormalCamera', 'refPointCamera', 'rayDirection', 'rayOrigin',
    'rayDepth', 'lightData', 'lightDataArray', 'tangentUCamera', 'tangentVCamera',
    'objectId', 'pixelCenter', 'matrixEyeToWorld', 'matrixWorldToEye',
    'uvCoord', 'uvFilterSize', 'outColor', 'outColorR', 'outColorG', 'outColorB',
    'outTransparency', 'outTransparencyR', 'outTransparencyG', 'outTransparencyB',
    'outAlpha', 'outValue',
    'selectionChildHighlighting', 'template',
    'drawOverride', 'overrideEnabled', 'overrideDisplayType', 'overrideColor',
    'overrideRGBColors', 'overrideColorRGB', 'overrideShading', 'overrideTexturing',
    'overridePlayback', 'overrideVisibility', 'ghosting', 'useObjectColor', 'wireColorRGB',
    'uvPivot', 'uvPivotX', 'uvPivotY',
    'displayHandle', 'selectHandle', 'selectHandleX', 'selectHandleY', 'selectHandleZ',
    'displayRotatePivot', 'displayScalePivot', 'displayLocalAxis',
    'displayBorders', 'displayEdges', 'displayTriangles', 'displayNormal',
    'displayCenter', 'displayVertices', 'displayUVs', 'displayMapBorders',
    'displayCreaseEdges', 'displayCreaseVertices', 'displayInvisibleFaces',
    'displayNonPlanar', 'displayNonManifold', 'displayItemNumbers',
    'displayTangent', 'displaySubdComps', 'displayImmediate',
    'backfaceCulling', 'vertexSize', 'normalSize', 'normalType',
    'borderWidth', 'edgeWidth', 'activeComponentsXray',
))
_ALPHA_SHADER_ATTRS = frozenset((
    'opacity', 'opacityR', 'opacityG', 'opacityB',
    'transparency', 'transparencyR', 'transparencyG', 'transparencyB',
    'cutoutOpacity', 'alpha',
))


_NON_GEOM_MFNS = tuple(
    getattr(om.MFn, _n)
    for _n in ('kManipulator', 'kManip2D', 'kManip3D', 'kManipContainer', 'kLight', 'kCamera')
    if hasattr(om.MFn, _n)
)


def _has_mesh_descendant(node):
    try:
        if node.hasFn(om.MFn.kMesh):
            return True
        if not node.hasFn(om.MFn.kDagNode):
            return False
        fn = om.MFnDagNode(node)
        for i in range(fn.childCount()):
            if _has_mesh_descendant(fn.child(i)):
                return True
    except RuntimeError:
        return True
    return False


def _is_non_geometry_node(node, kind):
    if kind in _IGNORED_NODE_TYPES:
        return True
    if kind.endswith(('Manip', 'Manip2D', 'Manip3D', 'ManipContainer', 'Manipulator',
                      'Context', 'Tool', 'Manager', 'Globals', 'Info', 'Driver', 'Filter')):
        return True
    try:
        for fn_type in _NON_GEOM_MFNS:
            if node.hasFn(fn_type):
                return True
        if kind == 'transform' and not _has_mesh_descendant(node):
            return True
    except RuntimeError:
        pass
    return False


def _can_incremental_mesh_update():
    return bool(_retained_native and _gpu_scene is not None and not _gpu_rebuild and not _gpu_scene.empty)


def _record_incremental_mesh_change(node, added=False):
    global _incremental_mesh_dirty, _fast_target_revision
    _fast_target_revision += 1
    _incremental_mesh_dirty = True
    try:
        _incremental_changed_hashes.add(om.MObjectHandle(node).hashCode())
        if node.hasFn(om.MFn.kDagNode):
            it = om.MItDag(om.MItDag.kDepthFirst, om.MFn.kMesh)
            it.reset(node, om.MItDag.kDepthFirst, om.MFn.kMesh)
            while not it.isDone():
                _incremental_changed_hashes.add(om.MObjectHandle(it.currentItem()).hashCode())
                it.next()
    except RuntimeError:
        pass
    if added:
        try:
            _pending_watch_handles.append(om.MObjectHandle(node))
        except RuntimeError:
            pass
    _invalidate(ink_selected=node,ink_attr='topology')


def _flush_incremental_watchers():
    """Attach lightweight callbacks to newly added meshes/ancestors without tearing down all scene watchers."""
    handles = _pending_watch_handles[:]
    _pending_watch_handles.clear()
    if not handles:
        return
    from .mesh_surface import mesh_function, surface_input_changed
    large_scene = len(_watched_node_hashes) > 1024
    new_names = set()
    for handle in handles:
        try:
            if not handle.isValid() or not handle.isAlive():
                continue
            obj = handle.object()
            if obj.isNull() or _is_internal_preview_geom(obj) or not obj.hasFn(om.MFn.kDagNode):
                continue
            it = om.MItDag(om.MItDag.kDepthFirst, om.MFn.kMesh)
            it.reset(obj, om.MItDag.kDepthFirst, om.MFn.kMesh)
            while not it.isDone():
                try:
                    m_path = it.getPath()
                    m_node = m_path.node()
                    if not _is_internal_preview_geom(m_node):
                        fp = m_path.fullPathName()
                        _scene_mesh_paths.add(fp)
                        new_names.add(fp)
                        parent = fp.rsplit("|", 1)[0]
                        while parent:
                            new_names.add(parent)
                            parent = parent.rsplit("|", 1)[0]
                except RuntimeError:
                    pass
                it.next()
        except RuntimeError:
            continue
    for name in new_names:
        try:
            sel = om.MSelectionList()
            sel.add(name)
            obj = sel.getDependNode(0)
            key = om.MObjectHandle(obj).hashCode()
            if key in _watched_node_hashes:
                continue
            _watched_node_hashes.add(key)
            if (not large_scene) or _node_needs_dirty_plug_cb(obj):
                _node_callbacks.append(om.MNodeMessage.addNodeDirtyPlugCallback(obj, _node_dirty_plug))
            _node_callbacks.append(om.MNodeMessage.addAttributeChangedCallback(obj, _attribute_changed))
            if obj.hasFn(om.MFn.kMesh):
                _node_callbacks.append(om.MPolyMessage.addPolyTopologyChangedCallback(obj, _poly_topology_changed))
                if mesh_function(om.MDagPath.getAPathTo(obj)) is None:
                    _node_callbacks.append(om.MNodeMessage.addAttributeChangedCallback(obj, surface_input_changed))
        except RuntimeError:
            continue


def _parent_changed(child, parent, *_):
    global _incremental_mesh_dirty, _fast_target_revision
    try:
        if child.isValid():
            if _is_internal_preview_geom(child.node()) or not _has_mesh_descendant(child.node()):
                return
            if _can_incremental_mesh_update():
                _record_incremental_mesh_change(child.node(), added=True)
                return
        elif _can_incremental_mesh_update():
            # Top-level DAG node removed from world during Delete (child already invalid):
            # let incremental mesh sync tombstone the deleted mesh without rebuilding the whole scene!
            _fast_target_revision += 1
            _incremental_mesh_dirty = True
            _invalidate()
            return
    except RuntimeError:
        if _can_incremental_mesh_update():
            _fast_target_revision += 1
            _incremental_mesh_dirty = True
            _invalidate()
            return
    _scene_changed()


def _node_added(node,*_):
    _node_changed(node, added=True)


def _node_removed(node,*_):
    _node_changed(node, added=False)


def _node_changed(node,*_,added=False):
    global _watchers_stale,_graph_mode
    try:kind=om.MFnDependencyNode(node).typeName
    except RuntimeError:return _scene_changed()
    if kind=='displayLayer':
        _watchers_stale=True
        _mark_visibility_dirty()
        return
    if _is_non_geometry_node(node, kind) or _is_internal_preview_geom(node):
        return
    if kind=='objectSet':
        set_name = om.MFnDependencyNode(node).name()
        if is_display_set(set_name):
            # Attach a lightweight set-member callback directly to the new Isolate
            # Select set without invalidating all scene watchers or rebuilding GPU!
            key = om.MObjectHandle(node).hashCode()
            if added and key not in _watched_display_set_hashes:
                try:
                    _node_callbacks.append(om.MObjectSetMessage.addSetMembersModifiedCallback(node, _targets_changed))
                    _watched_display_set_hashes.add(key)
                except RuntimeError:
                    pass
            elif not added:
                _watched_display_set_hashes.discard(key)
            _mark_visibility_dirty()
            return
        _watchers_stale=True
        request_refresh(graph_changed=True)
        return
    if kind in ('revToonLine','revToonLineSet','revToonRenderElement','revToonRenderSettings'):
        _watchers_stale=True
        if kind=='revToonLine':_graph_mode=True
        request_refresh(graph_changed=True)
        return
    if kind=='shadingEngine':
        # Newly created shadingEngine in Hypershade has 0 members: attach lightweight
        # callbacks directly instead of triggering a full scene/GPU rebuild!
        try:
            key = om.MObjectHandle(node).hashCode()
            if added:
                snap = _sg_real_members(node)
                _sg_member_snapshots[key] = snap if snap is not None else frozenset()
                _node_callbacks.append(om.MNodeMessage.addAttributeChangedCallback(node, _attribute_changed))
                _node_callbacks.append(om.MObjectSetMessage.addSetMembersModifiedCallback(node, _targets_changed))
                return
            prev_snap = _sg_member_snapshots.pop(key, None)
            if prev_snap is not None and not prev_snap:
                return
        except RuntimeError:
            pass
        _scene_changed()
        return
    if kind=='mesh' or node.hasFn(om.MFn.kMesh):
        if _can_incremental_mesh_update():
            _record_incremental_mesh_change(node, added=added)
            return
        _scene_changed()
        return
    if kind in ('instancer','polyCrease','polySoftEdge'):
        _scene_changed()
        return
    if kind=='transform' and _has_mesh_descendant(node):
        if _can_incremental_mesh_update():
            _record_incremental_mesh_change(node, added=added)
            return
        _scene_changed()
        return
    if kind=='network':
        try:
            if cmds.attributeQuery('reaPencilSurfaceStroke',node=om.MFnDependencyNode(node).name(),exists=True):
                _scene_changed()
        except RuntimeError:
            pass


def _line_graph_uses_shader_targets():
    """True only when at least one revToonLineSet explicitly targets a shader via .shaderTargets."""
    try:
        if 'revToonLineSet' not in (cmds.allNodeTypes() or ()):
            return False
        for node in cmds.ls(type='revToonLineSet') or ():
            if cmds.listConnections(node + '.shaderTargets', source=True, destination=False):
                return True
    except RuntimeError:
        return True
    return False


def _attribute_changed(message, *args):
    global _gpu_rebuild, _gpu_graph_dirty, _smooth_rebuild_only, _incremental_mesh_dirty, _fast_target_revision
    flags = (om.MNodeMessage.kAttributeSet | om.MNodeMessage.kConnectionMade |
             om.MNodeMessage.kConnectionBroken | om.MNodeMessage.kAttributeArrayAdded |
             om.MNodeMessage.kAttributeArrayRemoved | om.MNodeMessage.kAttributeAdded |
             om.MNodeMessage.kAttributeRemoved)
    if message & flags:
        if args:
            plug=args[0]
            name=plug.partialName(useLongNames=True)
            base_name=name.split('.',1)[0].split('[',1)[0]
            if base_name in ('visibility', 'lodVisibility', 'overrideVisibility', 'overrideEnabled'):
                _mark_visibility_dirty()
                return
            if base_name == 'drawOverride':
                if message & (om.MNodeMessage.kConnectionMade | om.MNodeMessage.kConnectionBroken):
                    _mark_visibility_dirty()
                return
            if base_name in _IGNORED_ATTR_NAMES:
                return
            kind=om.MFnDependencyNode(plug.node()).typeName
            if kind == 'polySoftEdge' and base_name == 'manipMatrix':
                return
            if kind=='displayLayer':
                return
            if kind=='objectSet' and is_display_set(om.MFnDependencyNode(plug.node()).name()):
                _mark_visibility_dirty()
                return
            if kind=='shadingEngine' and base_name in ('dagSetMembers','dnSetMembers','groupNodes','memberWireframeColor'):
                # Never call MFnSet.getMembers() synchronously inside addAttributeChangedCallback:
                # querying set members mid-connection breaks Maya's per-face `sets -e -fe` assignment.
                # Real membership edits are safely handled by _targets_changed (addSetMembersModifiedCallback).
                return
            if kind=='shadingEngine':
                node_hash = None
                try:
                    node_hash = om.MObjectHandle(plug.node()).hashCode()
                    prev_sg_snap = _sg_member_snapshots.get(node_hash)
                    if prev_sg_snap is not None and not prev_sg_snap:
                        # Unassigned shadingEngine being wired in Hypershade: zero scene impact!
                        return
                except RuntimeError:
                    pass
                is_conn = bool(message & (om.MNodeMessage.kConnectionMade | om.MNodeMessage.kConnectionBroken))
                if node_hash is not None and node_hash in _alpha_dependency_hashes:
                    _invalidate(plug.node())
                    _gpu_rebuild=True;_smooth_rebuild_only=False
                    if is_conn:_scene_changed()
                    request_refresh()
                    return
                if name=='revToonMergeGroup':
                    _invalidate(plug.node())
                    _gpu_graph_dirty=True
                    request_refresh(graph_changed=True)
                    return
                if base_name=='surfaceShader' and is_conn and _line_graph_uses_shader_targets():
                    # line_graph.refresh_scene updates per-shader LineSet targets in-place
                    # without rebuilding all scene meshes / subdivision buffers.
                    _invalidate(plug.node())
                    _gpu_graph_dirty=True
                    request_refresh(graph_changed=True)
                    return
                # All other shadingEngine edits/connections (aiSurfaceShader, volumeShader,
                # displacementShader, Hypershade Solo, materialInfo, etc.) do not change
                # polygon geometry or per-face SG assignments — skip costly line rebuilds!
                return
            node_hash = om.MObjectHandle(plug.node()).hashCode()
            if node_hash in _alpha_shader_hashes and node_hash not in _alpha_dependency_hashes:
                # Surface shaders are watched solely to detect opacity/transparency edits or connections.
                # Ignore all non-opacity plugs (raySampler swatch eval, color, diffuse, outColor, etc.)!
                if base_name not in _ALPHA_SHADER_ATTRS:
                    return
                _invalidate(plug.node())
                _gpu_rebuild=True;_smooth_rebuild_only=False
                if message & (om.MNodeMessage.kConnectionMade|om.MNodeMessage.kConnectionBroken):_scene_changed()
                request_refresh()
                return
            _invalidate(plug.node(),ink_attr=base_name)
            if kind == 'mesh' and base_name in ('pnts', 'pt', 'outMesh', 'inMesh', 'tweaks'):
                if _gpu_scene is not None and hasattr(_gpu_scene, 'mark_deformable_node'):
                    _gpu_scene.mark_deformable_node(node_hash)
            if (kind == 'mesh' and base_name in ('pnts', 'pntx', 'pnty', 'pntz',
                                                  'controlPoints', 'xValue', 'yValue', 'zValue')
                    and message & (om.MNodeMessage.kConnectionMade | om.MNodeMessage.kConnectionBroken)
                    and _gpu_scene is not None and not _gpu_scene.empty):
                _gpu_scene.refresh_tweak_connections(node_hash)
            if (message & om.MNodeMessage.kConnectionMade) and (base_name in _DRIVEN_TRANSFORM_PLUGS or base_name == 'inMesh'):
                try:
                    n_obj = plug.node()
                    if _gpu_scene is not None and hasattr(_gpu_scene, 'mark_dynamic_node'):
                        _gpu_scene.mark_dynamic_node(om.MObjectHandle(n_obj).hashCode())
                    _node_callbacks.append(om.MNodeMessage.addNodeDirtyPlugCallback(n_obj, _node_dirty_plug))
                except RuntimeError:
                    pass
            if node_hash in _alpha_dependency_hashes:
                _gpu_rebuild=True;_smooth_rebuild_only=False
                if message & (om.MNodeMessage.kConnectionMade|om.MNodeMessage.kConnectionBroken):_scene_changed()
                request_refresh()
            if kind in ('revToonLine','revToonLineSet') and name=='overrides':
                request_refresh(style_changed=True)
            elif kind in ('revToonLine','revToonLineSet','revToonRenderElement','objectSet') or name=='revToonMergeGroup':
                _gpu_graph_dirty=True
                request_refresh(graph_changed=True)
            if kind=='network' and cmds.attributeQuery('reaPencilSurfaceStroke',node=om.MFnDependencyNode(plug.node()).name(),exists=True):_scene_changed()
            if kind=='objectSet' and cmds.attributeQuery('reaToonKind',node=om.MFnDependencyNode(plug.node()).name(),exists=True):
                _gpu_rebuild=True;_smooth_rebuild_only=False
            if kind in ('polyCrease','polySoftEdge') or 'crease' in name.lower():
                _gpu_rebuild=True;_smooth_rebuild_only=False
                request_refresh()
            # A new mesh input can have identical point and face counts but
            # different connectivity, normals, materials or UV assignments.
            input_replaced = (kind == 'mesh' and base_name == 'inMesh'
                              and message & (om.MNodeMessage.kConnectionMade | om.MNodeMessage.kConnectionBroken))
            if input_replaced or name in ('reaPencilAlphaBoundary','uvSet','intermediateObject','edgeSmoothing','enabledSmoothMesh',
                        'displaySmoothMesh','smoothLevel','renderSmoothLevel','useSmoothPreviewForRender',
                        'smoothDrawType','useGlobalSmoothDrawType','boundaryRule','keepHardEdge',
                        'keepBorder','propagateEdgeHardness','keepMapBorders','smoothUVs') or name.startswith(('osd','uvSet')):
                if kind == 'mesh' and (base_name == 'uvSet' or name.startswith('uvSet')):
                    # UV edits (and Preserve-UVs vertex drags) only affect Pencil lines if this mesh
                    # uses alpha-boundary lines or an active pass has UV-mapped brush maps.
                    uv_needed = False
                    if _gpu_scene is not None and not _gpu_scene.empty:
                        m_idx = getattr(_gpu_scene, 'mesh_index_by_node', {}).get(node_hash)
                        if m_idx is not None and m_idx < len(_gpu_scene.scene['meshes']):
                            m_dict = _gpu_scene.scene['meshes'][m_idx]
                            if m_dict.get('alpha_boundary') or m_dict.get('_gpu_alpha'):
                                uv_needed = True
                    else:
                        uv_needed = True
                    if not uv_needed:
                        from . import retained_viewport as _rv
                        if any(p.get('_maps_configured') for p in (_rv._passes or ())):
                            uv_needed = True
                    if not uv_needed:
                        return
                if kind == 'mesh' and name != 'reaPencilAlphaBoundary' and _can_incremental_mesh_update():
                    # Single-mesh uvSet/smooth/hard-edge edit (or polyCube history disconnect during Delete):
                    # handle incrementally instead of rebuilding all 1,000+ scene meshes!
                    _incremental_reexport_hashes.add(node_hash)
                    _fast_target_revision += 1
                    _incremental_mesh_dirty = True
                    return
                smooth_change=name in ('displaySmoothMesh','smoothLevel','renderSmoothLevel','useSmoothPreviewForRender','smoothDrawType','useGlobalSmoothDrawType','boundaryRule','keepHardEdge','keepBorder','propagateEdgeHardness','keepMapBorders','smoothUVs') or name.startswith('osd')
                if not _gpu_rebuild:_smooth_rebuild_only=smooth_change
                elif not smooth_change:_smooth_rebuild_only=False
                _gpu_rebuild=True
                if name=='reaPencilAlphaBoundary':request_refresh()
        else:
            _invalidate(None)


_pending_target_handles = []
_target_flush_scheduled = False


def _flush_targets_changed():
    global _target_flush_scheduled
    global _fast_target_revision
    global _gpu_rebuild,_gpu_graph_dirty,_smooth_rebuild_only,_incremental_mesh_dirty
    _target_flush_scheduled = False
    handles = _pending_target_handles[:]
    _pending_target_handles.clear()
    changed = False
    inc_reexport = set()
    seen = set()
    inc_hashes = _incremental_changed_hashes
    can_inc = _can_incremental_mesh_update()
    inc_active = bool(inc_hashes and can_inc)
    for handle in handles:
        try:
            if not handle.isValid() or not handle.isAlive():
                changed = True
                continue
            sg_key = handle.hashCode()
            if sg_key in seen:
                continue
            seen.add(sg_key)
            obj = handle.object()
            if obj.hasFn(om.MFn.kSet):
                prev_members = _sg_member_snapshots.get(sg_key)
                cur_members = _sg_real_members(obj)
                if prev_members is not None and cur_members is not None and cur_members == prev_members:
                    continue
                if cur_members is not None:
                    _sg_member_snapshots[sg_key] = cur_members
                if prev_members is not None and cur_members is not None:
                    diff = prev_members ^ cur_members
                    diff_hashes = {m[0] for m in diff}
                    if inc_active and diff_hashes and diff_hashes.issubset(inc_hashes):
                        # Only newly duplicated/added or deleted meshes entered/left this set:
                        # incremental mesh sync handles them without a full 1000+ mesh rebuild!
                        continue
                    if (can_inc and obj.hasFn(om.MFn.kShadingEngine)
                            and diff_hashes and len(diff_hashes) <= 32
                            and _gpu_scene is not None
                            and all(h in _gpu_scene.mesh_index_by_node or h in inc_hashes for h in diff_hashes)):
                        # Small shader reassignment on 1..32 meshes: tombstone & re-export only those meshes!
                        inc_reexport.update(h for h in diff_hashes if h in _gpu_scene.mesh_index_by_node)
                        continue
            changed = True
        except (RuntimeError, TypeError):
            changed = True
    if not _incremental_mesh_dirty:
        _incremental_changed_hashes.clear()
    if not changed:
        if inc_reexport:
            _incremental_reexport_hashes.update(inc_reexport)
            _fast_target_revision += 1
            _incremental_mesh_dirty = True
            request_refresh()
        return
    _fast_target_revision += 1
    _gpu_rebuild = True
    _smooth_rebuild_only = False
    _gpu_graph_dirty = True
    request_refresh(graph_changed=True)


def _targets_changed(*_):
    global _target_flush_scheduled
    global _fast_target_revision
    global _gpu_rebuild,_gpu_graph_dirty,_smooth_rebuild_only
    obj = _[0] if _ else None
    if obj is not None:
        try:
            set_name = om.MFnDependencyNode(obj).name()
            if is_display_set(set_name):
                _mark_visibility_dirty()
                return
            if set_name in ('defaultLightSet', 'defaultObjectSet'):
                return
        except (RuntimeError, TypeError):
            pass
    # Never call MFnSet.getMembers() synchronously inside addSetMembersModifiedCallback:
    # querying set members mid-`sets -e -fe` causes Maya to drop per-face shader assignments.
    if obj is not None and not cmds.about(batch=True):
        try:
            _pending_target_handles.append(om.MObjectHandle(obj))
            if not _target_flush_scheduled:
                _target_flush_scheduled = True
                from maya import utils
                utils.executeDeferred(_flush_targets_changed)
            return
        except (RuntimeError, TypeError):
            pass
    _fast_target_revision+=1
    # Maya set membership edits do not reliably emit attributeChanged.
    # Rebuild material-boundary metadata as well as the per-face target map.
    _gpu_rebuild=True
    _smooth_rebuild_only=False
    _gpu_graph_dirty=True
    request_refresh(graph_changed=True)


def _remove_callbacks(callbacks):
    while callbacks:
        callback = callbacks.pop()
        try:
            om.MMessage.removeCallback(callback)
        except RuntimeError:
            pass


_DRIVEN_TRANSFORM_PLUGS = (
    'translate', 'translateX', 'translateY', 'translateZ',
    'rotate', 'rotateX', 'rotateY', 'rotateZ',
    'scale', 'scaleX', 'scaleY', 'scaleZ',
    'offsetParentMatrix', 'visibility', 'lodVisibility',
)


def _node_needs_dirty_plug_cb(obj):
    """True if a mesh/transform has incoming DG connections that bypass attributeChanged."""
    try:
        dep = om.MFnDependencyNode(obj)
        if obj.hasFn(om.MFn.kMesh):
            if dep.findPlug('inMesh', False).isDestination:
                return True
            if dep.findPlug('visibility', False).isDestination:
                return True
            return False
        if obj.hasFn(om.MFn.kTransform):
            for pname in _DRIVEN_TRANSFORM_PLUGS:
                try:
                    if dep.findPlug(pname, False).isDestination:
                        return True
                except RuntimeError:
                    pass
            return False
    except RuntimeError:
        return True
    return True


def _watch_scene():
    """Watch evaluated geometry, its ancestors and persistent style nodes."""
    global _watchers_stale
    from . import maya_scene
    from .mesh_surface import mesh_function,surface_input_changed
    _remove_callbacks(_node_callbacks)
    # Saved helpers can already be enabled when a scene is opened, so the
    # renderer need not call enable() again before its first frame.
    _silence_referenced_helpers()
    for helper in helper_nodes():
        _protect_helper_selection(helper)
    names = set()
    _scene_mesh_paths.clear()
    _watched_node_hashes.clear()
    _pending_watch_handles.clear()
    _sg_member_snapshots.clear()
    _watched_display_set_hashes.clear()
    _alpha_dependency_hashes.clear()
    _alpha_shader_hashes.clear()
    alpha_names=set()
    alpha_shader_names=set()
    from . import alpha_boundary, viewport_alpha
    va_enabled = viewport_alpha.enabled()
    va_sg_cache = {}
    seen_mesh_nodes = set()
    it_mesh = om.MItDag(om.MItDag.kDepthFirst, om.MFn.kMesh)
    while not it_mesh.isDone():
        try:
            m_path = it_mesh.getPath()
            m_node = m_path.node()
            if not _is_internal_preview_geom(m_node):
                mesh = m_path.fullPathName()
                _scene_mesh_paths.add(mesh)
                names.add(mesh)
                parent = mesh.rsplit("|", 1)[0]
                while parent:
                    names.add(parent)
                    parent = parent.rsplit("|", 1)[0]
                h_key = om.MObjectHandle(m_node).hashCode()
                if h_key not in seen_mesh_nodes:
                    seen_mesh_nodes.add(h_key)
                    if not om.MFnDagNode(m_path).isIntermediateObject:
                        if va_enabled:
                            try:
                                s_deps, o_deps = viewport_alpha.split_dependencies(mesh, sg_cache=va_sg_cache)
                                alpha_shader_names.update(s_deps)
                                alpha_names.update(o_deps)
                            except RuntimeError:pass
                        elif om.MFnDependencyNode(m_node).hasAttribute(alpha_boundary.ATTRIBUTE):
                            try:sources=alpha_boundary.material_sources(mesh)
                            except (ValueError,RuntimeError):sources={}
                            for source in sources.values():
                                alpha_shader_names.add(source['shader'])
                                alpha_names.add(source['file_node'])
                                alpha_names.update(cmds.listConnections(source['file_node'],source=True,destination=False,type='place2dTexture') or [])
        except RuntimeError:
            pass
        it_mesh.next()
    from . import surface_lines
    surface_nodes=set(surface_lines.nodes())
    names.update(surface_nodes)
    names.update(alpha_shader_names)
    names.update(alpha_names)
    names.update(cmds.ls(type="shadingEngine") or [])
    # A merge group can contain existing/nested sets whose membership changes
    # independently of the registered wrapper set.
    object_sets = set(cmds.ls(type="objectSet") or [])
    names.update(object_sets)
    names.update(cmds.ls(type=("polyCrease", "polySoftEdge")) or [])
    for node_type in ('revToonLine','revToonLineSet','revToonRenderElement','revToonRenderSettings'):
        if node_type in cmds.allNodeTypes():names.update(cmds.ls(type=node_type) or [])
    names.update(cmds.ls('*.revToonGraphOwned',objectsOnly=True) or [])
    names.update(cmds.ls("*.reaToonKind", objectsOnly=True,recursive=True) or [])
    display_layers = set(cmds.ls(type='displayLayer') or [])
    large_scene = len(names) > 1024
    seen = set()
    for name in names:
        try:
            if name in object_sets:
                if is_display_set(name):
                    sel_ds = om.MSelectionList(); sel_ds.add(name)
                    ds_obj = sel_ds.getDependNode(0)
                    ds_key = om.MObjectHandle(ds_obj).hashCode()
                    if ds_key not in _watched_display_set_hashes:
                        _node_callbacks.append(om.MObjectSetMessage.addSetMembersModifiedCallback(ds_obj, _targets_changed))
                        _watched_display_set_hashes.add(ds_key)
                    continue
            selection = om.MSelectionList()
            selection.add(name)
            obj = selection.getDependNode(0)
            key = om.MObjectHandle(obj).hashCode()
            if key in seen:
                continue
            seen.add(key)
            _watched_node_hashes.add(key)
            if name in alpha_shader_names:_alpha_shader_hashes.add(key)
            if name in alpha_names:_alpha_dependency_hashes.add(key)
            if name in surface_nodes:_node_callbacks.append(om.MNodeMessage.addNodePreRemovalCallback(obj,_scene_changed))
            if not obj.hasFn(om.MFn.kShadingEngine) and (name not in alpha_shader_names or name in alpha_names):
                if (not large_scene) or (name in alpha_names) or (name in surface_nodes) or _node_needs_dirty_plug_cb(obj):
                    _node_callbacks.append(om.MNodeMessage.addNodeDirtyPlugCallback(obj, _node_dirty_plug))
            _node_callbacks.append(om.MNodeMessage.addAttributeChangedCallback(obj, _attribute_changed))
            if obj.hasFn(om.MFn.kMesh):
                _node_callbacks.append(om.MPolyMessage.addPolyTopologyChangedCallback(obj, _poly_topology_changed))
                if mesh_function(om.MDagPath.getAPathTo(obj)) is None:
                    _node_callbacks.append(om.MNodeMessage.addAttributeChangedCallback(obj,surface_input_changed))
            if obj.hasFn(om.MFn.kSet):
                snap = _sg_real_members(obj)
                if snap is not None:
                    _sg_member_snapshots[key] = snap
                _node_callbacks.append(om.MObjectSetMessage.addSetMembersModifiedCallback(obj,_targets_changed))
        except RuntimeError:
            continue
    for layer_name in display_layers:
        try:
            sel_dl = om.MSelectionList(); sel_dl.add(layer_name)
            dl_obj = sel_dl.getDependNode(0)
            key = om.MObjectHandle(dl_obj).hashCode()
            if key in seen:
                continue
            seen.add(key)
            _watched_node_hashes.add(key)
            _node_callbacks.append(om.MNodeMessage.addAttributeChangedCallback(dl_obj, _attribute_changed))
        except RuntimeError:
            continue
    _watchers_stale = False


_TRS_ATTRS = frozenset(name + axis for name in ('translate', 'rotate', 'scale')
                       for axis in ('', 'X', 'Y', 'Z'))


def _simple_transform_id(plug, attr):
    if attr not in _TRS_ATTRS:
        return None
    try:
        obj = plug.node()
        fn = om.MFnDagNode(obj)
        if fn.typeName != 'transform' or fn.childCount() != 1 or fn.isInstanced(True):
            return None
        # A constraint, expression, rig driver or linked object can move
        # unselected meshes. These retain the general geometry invalidation.
        for output in fn.getConnections():
            if not output.isSource:
                continue
            source = output.partialName(useLongNames=True).split('[')[0]
            if source == 'message':
                continue
            # Isolate Select connects a transform to an object set. The
            # membership plug does not propagate TRS edits to another rig.
            if source == 'instObjGroups' and all(
                    om.MFnDependencyNode(dst.node()).typeName == 'objectSet'
                    and dst.partialName(useLongNames=True).startswith('dagSetMembers')
                    for dst in output.connectedTo(False, True)):
                continue
            return None
        return om.MObjectHandle(obj).hashCode()
    except (RuntimeError, TypeError):
        return None


def _on_selected_attr_changed(message, *args):
    global _rig_drag_dirty
    if not (message & om.MNodeMessage.kAttributeSet):
        return
    if args:
        try:
            plug = args[0]
            base_name = plug.partialName(useLongNames=True).split('.', 1)[0].split('[', 1)[0]
            if base_name in _VISIBILITY_ATTR_NAMES:
                _mark_visibility_dirty()
                return
            if base_name in _IGNORED_ATTR_NAMES:
                return
        except RuntimeError:
            return
    _rig_drag_dirty = True
    # Keep VP2's full rig invalidation but preserve the selected DAG object for DXR.
    _invalidate(ink_selected=args[0].node() if args else None,ink_attr=base_name if args else None)
    try:
        from . import toon_viewport
        transform_id = _simple_transform_id(args[0], base_name) if args else None
        toon_viewport._invalidate_shadows(transform_id=transform_id)
    except Exception:
        pass


def _watch_selection(*_):
    _remove_callbacks(_selection_callbacks)
    try:
        sel = om.MGlobal.getActiveSelectionList()
    except RuntimeError:
        return
    watched = 0
    for i in range(sel.length()):
        if watched >= 32:
            break
        try:
            obj = sel.getDependNode(i)
            if obj.isNull() or not obj.hasFn(om.MFn.kDagNode):
                continue
            if obj.hasFn(om.MFn.kCamera) or obj.hasFn(om.MFn.kLight):
                continue
            if obj.hasFn(om.MFn.kMesh):
                if len(_watched_node_hashes) > 1024:
                    _selection_callbacks.append(om.MNodeMessage.addNodeDirtyPlugCallback(obj, _node_dirty_plug))
                    watched += 1
                continue
            fn = om.MFnDagNode(obj)
            # Skip cameras/lights parent transforms and our own reaToonViewport helper
            if fn.name() in ('reaToonViewport', 'persp', 'top', 'front', 'side'):
                continue
            skip = False
            for ci in range(fn.childCount()):
                ch = fn.child(ci)
                if ch.hasFn(om.MFn.kCamera) or ch.hasFn(om.MFn.kLight):
                    skip = True
                    break
                if ch.hasFn(om.MFn.kMesh) and len(_watched_node_hashes) > 1024:
                    _selection_callbacks.append(om.MNodeMessage.addNodeDirtyPlugCallback(ch, _node_dirty_plug))
            if skip:
                continue
            _selection_callbacks.append(om.MNodeMessage.addAttributeChangedCallback(obj, _on_selected_attr_changed))
            watched += 1
        except (RuntimeError, TypeError):
            continue


def _on_drag_release(*_):
    global _rig_drag_dirty
    from . import retained_viewport
    if _rig_drag_dirty:
        _rig_drag_dirty = False
        _invalidate()
        try:
            from . import toon_viewport
            toon_viewport._invalidate_shadows()
        except Exception:
            pass
    retained_viewport.on_drag_release()


def _on_undo_redo(*_):
    # Maya already fires nodeAdded/Removed, parentAdded/Removed, topologyChanged,
    # nodeDirty, and attributeChanged callbacks synchronously during Undo/Redo.
    # Avoid throwing away the entire GPU scene cache on transform/selection Undo!
    from . import retained_viewport
    _mark_visibility_dirty()
    _invalidate(ink_attr='undo')
    retained_viewport.on_drag_release()
    request_refresh(ink_attr='undo')


def _start_callbacks():
    if _callbacks:
        return
    _callbacks.append(om.MEventMessage.addEventCallback("timeChanged", _on_time_changed))
    try:
        _callbacks.append(om.MConditionMessage.addConditionCallback("playingBack", _on_playback_changed))
    except RuntimeError:
        pass
    _callbacks.append(om.MEventMessage.addEventCallback("SelectionChanged", _watch_selection))
    _callbacks.append(om.MEventMessage.addEventCallback("DragRelease", _on_drag_release))
    _watch_selection()
    _callbacks.append(om.MDGMessage.addNodeAddedCallback(_node_added, "dependNode"))
    _callbacks.append(om.MDGMessage.addNodeRemovedCallback(_node_removed, "dependNode"))
    _callbacks.append(om.MDagMessage.addParentAddedCallback(_parent_changed))
    _callbacks.append(om.MDagMessage.addParentRemovedCallback(_parent_changed))
    _callbacks.append(om.MSceneMessage.addCallback(om.MSceneMessage.kAfterOpen, _scene_changed))
    _callbacks.append(om.MSceneMessage.addCallback(om.MSceneMessage.kAfterNew, _scene_changed))
    # Maya embeds Python and does not always run tempfile's atexit handlers.
    # Explicitly release private GPU paging files on scene replacement/exit.
    for event in (om.MSceneMessage.kBeforeOpen,om.MSceneMessage.kBeforeNew):
        _callbacks.append(om.MSceneMessage.addCallback(event,_release_gpu_scene))
    _callbacks.append(om.MSceneMessage.addCallback(om.MSceneMessage.kBeforeSave,_before_save))
    _callbacks.append(om.MSceneMessage.addCallback(om.MSceneMessage.kAfterSave,_after_save))
    _callbacks.append(om.MSceneMessage.addCallback(om.MSceneMessage.kMayaExiting,_on_exit))
    _callbacks.append(om.MEventMessage.addEventCallback("Undo", _on_undo_redo))
    _callbacks.append(om.MEventMessage.addEventCallback("Redo", _on_undo_redo))


def _release_gpu_scene(*_):
    global _gpu_scene,_gpu_rebuild,_native_last_groups,_graph_mode,_visibility_dirty,_incremental_mesh_dirty
    from . import preview_maps, retained_viewport, view_scope, viewport_sheets
    viewport_sheets.reset()
    preview_maps.reset_scene()
    view_scope.reset()
    _visibility_dirty = False
    _incremental_mesh_dirty = False
    _pending_watch_handles.clear()
    _incremental_changed_hashes.clear()
    _incremental_reexport_hashes.clear()
    retained_viewport._visibility_dirty_deferred = False
    retained_viewport._intersections_deferred = False
    retained_viewport._flush_intersections = False
    scene=_gpu_scene;_gpu_scene=None;_gpu_rebuild=True;_native_last_groups=None
    _graph_mode=False
    if scene is not None:scene.close()


def _on_exit(*_):
    global _exiting
    _exiting=True;_release_gpu_scene()


def _stop_callbacks():
    _remove_callbacks(_callbacks)
    _remove_callbacks(_node_callbacks)
    _remove_callbacks(_selection_callbacks)


def _camera_data(path, aspect):
    """Use the actual viewport camera, not the render-camera checkbox."""
    fn = om.MFnCamera(path)
    matrix = path.inclusiveMatrix()
    eye = om.MPoint(0, 0, 0) * matrix
    direction = (om.MVector(0, 0, -1) * matrix).normal()
    up = (om.MVector(0, 1, 0) * matrix).normal()
    # Silhouette classification needs position/direction only. A centered
    # angular approximation is sufficient; Maya projects the drawn geometry.
    return {"position": [eye.x, eye.y, eye.z],
            "target": [eye.x + direction.x, eye.y + direction.y, eye.z + direction.z],
            "up": list(up), "projection": "orthographic" if fn.isOrtho() else "perspective",
            "fov_y": math.degrees(fn.verticalFieldOfView()),
            "ortho_width": float(fn.orthoWidth), "near": float(fn.nearClippingPlane),
            "far": float(fn.farClippingPlane)}


def _snapshot_for(camera_path, settings):
    global _snapshot_generation, _snapshot, _settings_key, _intersection_cache, _snapshot_ms, _prepared_edges
    from . import maya_scene
    key = json.dumps(settings, sort_keys=True)
    if _watchers_stale:
        _watch_scene()
    if _snapshot is None or _snapshot_generation != _generation:
        # Reuses the same validated geometry contract as the offline renderer.
        # VP2 owns projection and supports shifted/asymmetric film gates.
        # Only camera position/direction are needed for edge classification.
        started = time.perf_counter()
        from . import viewport_alpha
        snapshot = maya_scene.export_scene(camera_path.fullPathName(), settings,
                                           camera_override=_camera_data(camera_path, 1.0), include_normals=False,alpha_configuration=viewport_alpha.configuration,alpha_transform=viewport_alpha.transform_mesh)
        estimated = sum(len(m["vertices"]) * 176 + len(m.get("triangles", [])) * 192
                        + sum(64 + 36 * len(face) for face in m["faces"])
                        + len(m.get("hard_edges", [])) * 144 for m in snapshot["meshes"])
        if estimated > MAX_GEOMETRY_BYTES:
            raise ValueError("Live line geometry estimate %.1f MiB exceeds memory budget %d MiB."
                             % (estimated / 1048576, MAX_GEOMETRY_BYTES // 1048576))
        snapshot["viewport_estimated_bytes"] = estimated
        _snapshot_ms = (time.perf_counter() - started) * 1000
        _snapshot = snapshot
        _snapshot_generation = _generation
        _settings_key = key
        _intersection_cache = None
        _prepared_edges = None
    return _snapshot


def _intersection_records(scene, settings):
    global _intersection_cache
    from . import renderer
    # Geometry intersections are independent of camera position. Cache them
    # until geometry/time/style membership changes, including on animation.
    styles = []
    for mesh in scene["meshes"]:
        style = dict(settings)
        style.update(settings.get("line_sets", {}).get(mesh.get("line_set"), {}))
        styles.append(style)
    mode_key = (any(s.get("intersections", False) for s in styles),
                any(s.get("self_intersections", False) for s in styles),
                settings.get("intersection_tolerance", 1e-7))
    if _intersection_cache is None or _intersection_cache[2] != mode_key:
        if any(style.get("intersections", False) or style.get("self_intersections", False) for style in styles):
            from .intersections import find_intersections
            diagnostics = {}
            records = find_intersections(scene["meshes"],
                                         self_intersections=any(style.get("self_intersections", False) for style in styles),
                                         tolerance=settings.get("intersection_tolerance", 1e-7),
                                         diagnostics=diagnostics)
            _intersection_cache = (records, diagnostics, mode_key)
        else:
            _intersection_cache = ([], {}, mode_key)
    records, diagnostics, _ = _intersection_cache
    return records, diagnostics


def _world_segments(scene, settings):
    from . import renderer
    records, diagnostics = _intersection_records(scene, settings)
    if hasattr(renderer, "world_line_segments"):
        result = renderer.world_line_segments(scene, settings, intersections=records)
        result["intersection_diagnostics"] = diagnostics
        return result
    # Compatibility during a staged update: edge drawing remains functional
    # even if the renderer module was imported before its new helper appeared.
    camera = renderer._camera(scene["camera"], settings["width"], settings["height"])
    segments = []
    for mesh_index, mesh in enumerate(scene["meshes"]):
        style = dict(settings)
        style.update(settings.get("line_sets", {}).get(mesh.get("line_set"), {}))
        for pair, features in renderer.classify_edges(mesh, camera, style):
            segments.append({"a": mesh["vertices"][pair[0]], "b": mesh["vertices"][pair[1]],
                             "mesh_index": mesh_index, "features": features, "settings": style})
    for record in records:
        style = dict(settings)
        index = record["mesh_indices"][0]
        style.update(settings.get("line_sets", {}).get(scene["meshes"][index].get("line_set"), {}))
        if style.get("intersections", False):
            segments.append(dict(record, mesh_index=index, settings=style))
    return {"segments": segments, "warnings": [], "intersection_diagnostics": diagnostics}


def _packed_groups(scene, settings):
    """Vectorized camera classification and bulk native point-array creation."""
    global _prepared_edges, _static_draw_cache
    import numpy as np
    from . import renderer
    if _prepared_edges is None:
        _prepared_edges = [renderer.prepare_edges(mesh) for mesh in scene["meshes"]]
    camera = renderer._camera(scene["camera"], settings["width"], settings["height"])
    styles = [dict(settings, **settings.get("line_sets", {}).get(mesh.get("line_set"), {}))
              for mesh in scene["meshes"]]
    batches = {}
    count = 0
    eye = np.asarray(scene["camera"]["position"])
    def append(points, style):
        nonlocal count
        if not len(points):
            return
        count += len(points) // 2
        if count > MAX_SEGMENTS:
            raise ValueError("Live line draw buffer exceeds %d MiB budget." % (MAX_DRAW_BYTES // 1048576))
        color = tuple(style.get("line_color", [.04, .04, .07]))
        hidden = bool(style.get("hidden_lines", False))
        hidden_color = tuple(style.get("hidden_color", [.5, .5, .6]))
        dashed = float(style.get("dash_length", 0)) > 0
        width = float(style.get("line_width", 1.5))
        reduction = float(style.get("distance_reduction", 0))
        if reduction:
            pairs = points.reshape(-1, 2, 3)
            distances = np.linalg.norm(pairs.mean(axis=1) - eye, axis=1)
            widths = np.maximum(.25, np.round(np.maximum(.1, width / (1 + reduction * distances)) * 4) / 4)
            for value in np.unique(widths):
                key = (color, float(value), hidden, hidden_color, dashed)
                batches.setdefault(key, []).append(pairs[widths == value].reshape(-1, 3))
        else:
            key = (color, max(.25, round(width * 4) / 4), hidden, hidden_color, dashed)
            batches.setdefault(key, []).append(points)
    if any('line_passes' in mesh for mesh in scene['meshes']):
        result=renderer.world_line_segments(scene,settings,prepared_edges=_prepared_edges)
        for record in result['segments']:
            append(np.asarray([record['a'],record['b']],dtype=float),record['settings'])
        groups=[(key,om.MPointArray(np.concatenate(arrays))) for key,arrays in batches.items()]
        styles=[style for item in renderer.line_style_passes(scene,settings) for style in item['styles']]
        return groups,count,result.get('intersection_diagnostics',{}),styles,result.get('warnings',[])
    classified = [renderer.classify_edge_indices(prepared, camera, style)
                  for prepared, style in zip(_prepared_edges, styles)]
    cacheable = not any(style.get("distance_reduction", 0) for style in styles)
    static_key = (_snapshot_generation, json.dumps(styles, sort_keys=True))
    cached = _static_draw_cache if cacheable and _static_draw_cache and _static_draw_cache[0] == static_key else None
    def pack():
        # Maya accepts ndarray sequences directly. Avoid transient nested
        # Python lists that otherwise trigger expensive whole-scene GC scans.
        return [(key, om.MPointArray(np.concatenate(arrays))) for key, arrays in batches.items()]
    if cached:
        _, static_groups, count, diagnostics, warnings = cached
    else:
        for prepared, style, (indices, flags) in zip(_prepared_edges, styles, classified):
            static_indices = indices[(flags[indices] & ~4) != 0]
            append(prepared["vertices"][prepared["pairs"][static_indices]].reshape(-1, 3), style)
        records, diagnostics = _intersection_records(scene, settings)
        intersection_batches = {}
        for record in records:
            owners = record["mesh_indices"]
            is_self = owners[0] == owners[1]
            for owner in dict.fromkeys(owners):
                if styles[owner].get("self_intersections" if is_self else "intersections", False):
                    intersection_batches.setdefault(owner, []).extend((record["a"], record["b"]))
                    break
        for owner, points in intersection_batches.items():
            append(np.asarray(points, dtype=float), styles[owner])
        static_groups = pack()
        warnings = ["Coplanar overlaps and point-only contacts are omitted from intersection lines."] if records else []
        if cacheable:
            _static_draw_cache = (static_key, static_groups, count, diagnostics, warnings)
    # Only silhouette edges lacking another enabled static feature change with
    # the camera. Native buffers for hard/crease/material/intersection edges
    # stay resident, avoiding Python allocations and cyclic GC stalls on orbit.
    batches = {}
    for prepared, style, (indices, flags) in zip(_prepared_edges, styles, classified):
        dynamic_indices = indices[flags[indices] == 4]
        append(prepared["vertices"][prepared["pairs"][dynamic_indices]].reshape(-1, 3), style)
    return static_groups + pack(), count, diagnostics, styles, list(warnings)


def build_draw_data(camera_path, old_data=None, aspect=1.0, clip=None):
    """Prepare renderable data; callable in mayapy for deterministic probes."""
    global _last_report, _gpu_scene, _gpu_rebuild, _gpu_graph_dirty,_graph_mode
    from . import maya_scene
    begin = time.perf_counter()
    data = old_data if isinstance(old_data, _DrawData) else _DrawData()
    if os.environ.get('REVTOON_VIEWPORT_BACKEND','gpu').lower() != 'cpu':
        try:
            from .gpu_viewport import LiveScene
            from . import line_graph, preview_settings, surface_lines
            lines=line_graph.list_lines()
            legacy_sets=maya_scene._tagged('lineSet', 'objectSet')
            # Active strokes require an owning line. Avoid reading every JSON
            # binding on every redraw when a line already enables the path.
            has_surface=not lines and not legacy_sets and bool(surface_lines.records())
            nodes=helper_nodes()
            _graph_mode |= bool(lines) or any(cmds.getAttr(n+'.lineGraphMode') for n in nodes)
            if _graph_mode:
                for n in nodes:
                    if not cmds.getAttr(n+'.lineGraphMode'):cmds.setAttr(n+'.lineGraphMode',True)
            # Never draw phantom lines when Line Preview master switch is OFF or ReaPencil Line Window is empty!
            if (not preview_settings.lines_enabled()) or (not lines and not legacy_sets and not has_surface):
                data.groups=[];data.report=dict(state='ready',backend='opencl_gpu',segments=0,submitted_segments=0,
                    reason='lines_disabled_or_empty',evaluated_frame=float(cmds.currentTime(query=True)))
                _last_report=dict(data.report)
                return data
            settings=preview_settings.load()
            camera=_camera_data(camera_path,aspect)
            if _view_mesh_filter is not None:camera['_viewport_mesh_filter']=_view_mesh_filter
            if clip is not None:camera['viewport_clip']=clip
            if _watchers_stale:
                _watch_scene()
            if _gpu_scene is not None and not _gpu_rebuild and not _gpu_scene.scene.get('_crease_edges_exported', True):
                if _gpu_style_dirty or _gpu_graph_dirty or maya_scene._style_uses_crease_edges(settings):
                    need_crease = maya_scene._style_uses_crease_edges(settings) or any(
                        maya_scene._style_uses_crease_edges(target['settings'])
                        for line in line_graph.snapshot() for target in line['sets']
                    )
                    if need_crease:
                        _gpu_rebuild = True
            if _gpu_scene is None or _gpu_rebuild:
                if _gpu_scene is not None:
                    _gpu_scene.close()
                _gpu_scene=None
                _gpu_scene=LiveScene(camera_path,settings,camera)
                # The constructor has just uploaded these evaluated positions.
                # Repeating subdivision on the first draw used to dominate startup.
                _gpu_scene.generation=_generation
                _gpu_graph_dirty=False
                _gpu_rebuild=False
            data.groups,data.report=_gpu_scene.draw(camera,settings,_generation,native=_native_lib is not None)
            data.report=dict(data.report,prepare_ms=(time.perf_counter()-begin)*1000)
        except Exception as error:
            # Explicit error, not an undisclosed slow CPU fallback or stale lines.
            import traceback
            data.groups=[]
            data.report=dict(state='error',backend='opencl_gpu',segments=0,error=str(error),traceback=traceback.format_exc(),warnings=[])
            _gpu_rebuild=True
        _last_report=dict(data.report)
        return data
    try:
        from . import preview_settings
        settings = preview_settings.load()
        snapshot = _snapshot_for(camera_path, settings)
        scene = preview_settings.filter_scene(dict(snapshot))
        scene["camera"] = _camera_data(camera_path, aspect)
        values = dict(settings, line_sets=scene.get("line_sets", {}))
        cache_key = (_snapshot_generation, json.dumps(values, sort_keys=True),
                     tuple(scene["camera"]["position"]), tuple(scene["camera"]["target"]),
                     scene["camera"]["projection"])
        if data.cache_key == cache_key:
            data.report = dict(data.report, prepare_ms=round((time.perf_counter() - begin) * 1000, 3),
                               draw_cache_hit=True)
            _last_report = dict(data.report)
            return data
        data.groups = []
        classify_start = time.perf_counter()
        data.groups, count, diagnostics, styles, warnings = _packed_groups(scene, values)
        classify_ms = (time.perf_counter() - classify_start) * 1000
        if any(style.get(key, 0) for style in styles for key in ("taper", "width_variation")):
            warnings.append("VP2 preview uses constant width per edge; taper/width variation are offline-only.")
        if any(style.get("hidden_lines") for style in styles):
            warnings.append("Hidden preview is a dashed x-ray underlay; exact hidden segmentation is offline-only.")
        data.report = {"state": "ready", "segments": count, "batches": len(data.groups),
                       "mesh_count": len(scene["meshes"]), "geometry_generation": _snapshot_generation,
                       "prepare_ms": round((time.perf_counter() - begin) * 1000, 3),
                       "draw_cache_hit": False, "export_ms": round(_snapshot_ms, 3),
                       "classify_and_pack_ms": round(classify_ms, 3),
                       "estimated_geometry_bytes": scene.get("viewport_estimated_bytes", 0),
                       "triangles": sum(len(m.get("triangles", [])) for m in scene["meshes"]),
                       "warnings": warnings, "intersection_diagnostics": diagnostics}
        data.cache_key = cache_key
    except Exception as error:
        data.groups = []
        data.cache_key = None
        data.report = {"state": "error", "segments": 0, "error": str(error), "warnings": []}
    _last_report = dict(data.report)
    return data


def _native_prepare(camera_name, aspect, destination=''):
    """Called synchronously by the native VP2 adapter, never on a worker thread."""
    global _native_last_groups,_view_mesh_filter,_gpu_rebuild,_snapshot
    import ctypes as c
    from . import maya_scene
    from .view_scope import export_filter
    current_filter=export_filter(destination)
    if current_filter!=_view_mesh_filter:
        _view_mesh_filter=current_filter;_gpu_rebuild=True;_snapshot=None;_invalidate()
    # VP2 may still invoke a locator while its view camera is being removed
    # during scene replacement. Never reuse strokes from the previous view.
    if not camera_name or not cmds.objExists(camera_name):
        _native_lib.rt_begin()
        _native_lib.rt_end()
        _native_last_groups=None
        return
    clip=None
    if hasattr(_native_lib,'rt_view_projection'):
        matrix=(c.c_double*16)();width=c.c_int();height=c.c_int()
        if _native_lib.rt_view_projection(matrix,c.byref(width),c.byref(height)):
            clip=dict(matrix=list(matrix),width=width.value,height=height.value)
    data=build_draw_data(maya_scene._dag(camera_name),aspect=aspect,clip=clip)
    if data.groups is _native_last_groups:
        return
    transfer_started=time.perf_counter()
    _native_lib.rt_begin()
    for (color,width,hidden,hidden_color,dashed),points in data.groups:
        colors=(c.c_float*3)(*color)
        hidden_colors=(c.c_float*3)(*hidden_color)
        # The native API bounds each submission, not the total frame. Large
        # forests can exceed one million strokes of the same style.
        for start in range(0,len(points),2097152):
            chunk=points[start:start+2097152]
            ok=_native_lib.rt_add(c.c_void_p(chunk.ctypes.data),len(chunk),width,colors,hidden,hidden_colors,dashed)
            if not ok:
                _native_lib.rt_begin()
                _native_lib.rt_end()
                raise RuntimeError('Native viewport buffer submission failed')
    _native_lib.rt_end()
    _native_last_groups=data.groups
    _last_report['native_transfer_ms']=(time.perf_counter()-transfer_started)*1000


class _DrawData(om.MUserData):
    def __init__(self):
        super(_DrawData, self).__init__(False)
        self.groups = []
        self.report = {}
        self.cache_key = None


class ViewportNode(omui.MPxLocatorNode):
    enabled = om.MObject()

    @staticmethod
    def creator():
        return ViewportNode()

    @staticmethod
    def initialize():
        attr = om.MFnNumericAttribute()
        ViewportNode.enabled = attr.create("linePreviewEnabled", "lpe", om.MFnNumericData.kBoolean, True)
        attr.keyable = True
        attr.storable = True
        ViewportNode.addAttribute(ViewportNode.enabled)
        attr=om.MFnNumericAttribute()
        mode=attr.create('lineGraphMode','lgm',om.MFnNumericData.kBoolean,False)
        attr.storable=True;attr.hidden=True
        ViewportNode.addAttribute(mode)

    def isBounded(self):
        return _retained_native

    def boundingBox(self):
        return om.MBoundingBox(om.MPoint(-1e8,-1e8,-1e8),om.MPoint(1e8,1e8,1e8))

    def getShapeSelectionMask(self):
        # The helper owns scene-wide line buffers and a deliberately huge bound;
        # it is not a selectable modeling object.
        return om.MSelectionMask()


class ViewportDrawOverride(omr.MPxDrawOverride):
    def __init__(self, obj):
        # Always-dirty ensures camera orbit and each animated redraw classify
        # current silhouettes; geometry/intersections have their own cache.
        super(ViewportDrawOverride, self).__init__(obj, None, True)

    @staticmethod
    def creator(obj):
        return ViewportDrawOverride(obj)

    def supportedDrawAPIs(self):
        return omr.MRenderer.kOpenGL | omr.MRenderer.kOpenGLCoreProfile | omr.MRenderer.kDirectX11

    def hasUIDrawables(self):
        return True

    def isBounded(self, obj_path, camera_path):
        return False

    def disableInternalBoundingBoxDraw(self):
        return True

    def transform(self, obj_path, camera_path):
        return om.MMatrix()  # line coordinates have already been transformed

    def prepareForDraw(self, obj_path, camera_path, frame_context, old_data):
        enabled = om.MFnDependencyNode(obj_path.node()).findPlug("linePreviewEnabled", False).asBool()
        if not enabled:
            data = old_data if isinstance(old_data, _DrawData) else _DrawData()
            data.groups = []
            return data
        aspect = 1.0
        if frame_context is not None:
            try:
                _, _, width, height = frame_context.getViewportDimensions()
                aspect = float(width) / max(height, 1)
            except (AttributeError, RuntimeError, TypeError):
                pass
        clip=None
        if frame_context is not None:
            try:
                clip=dict(matrix=list(frame_context.getMatrix(omr.MFrameContext.kViewProjMtx)),width=width,height=height)
            except (AttributeError,RuntimeError,TypeError):pass
        return build_draw_data(camera_path, old_data, aspect,clip)

    def addUIDrawables(self, obj_path, draw_manager, frame_context, data):
        if not isinstance(data, _DrawData):
            return
        draw_manager.beginDrawable(omr.MUIDrawManager.kNonSelectable)
        try:
            # Submit every underlay before the depth-tested visible strokes.
            # This is intentionally approximate x-ray preview, not CPU-style
            # visibility segmentation.
            if any(key[2] for key, _ in data.groups):
                draw_manager.beginDrawInXray()
                try:
                    for (color, width, hidden, hidden_color, dashed), points in data.groups:
                        if hidden:
                            draw_manager.setLineWidth(width)
                            draw_manager.setColor(om.MColor((*hidden_color, 1.0)))
                            draw_manager.setLineStyle(omr.MUIDrawManager.kDashed)
                            # Maya x-ray state affects mesh(kLines), not lineList.
                            draw_manager.mesh(omr.MUIDrawManager.kLines, points)
                finally:
                    draw_manager.endDrawInXray()
            for (color, width, hidden, hidden_color, dashed), points in data.groups:
                draw_manager.setLineWidth(width)
                draw_manager.setColor(om.MColor((*color, 1.0)))
                draw_manager.setLineStyle(omr.MUIDrawManager.kDashed if dashed else omr.MUIDrawManager.kSolid)
                draw_manager.setDepthPriority(omr.MRenderItem.sDormantWireDepthPriority)
                draw_manager.lineList(points, False)
        finally:
            draw_manager.endDrawable()


def register(plugin_fn):
    global _registered, _native_lib, _native_plugin, _retained_native, DRAW_CLASSIFICATION
    from pathlib import Path
    native_dir=Path(__file__).resolve().parents[2]/'plug-ins'/cmds.about(version=True)
    retained=native_dir/'reaPencilDraw227.mll'
    if not retained.is_file():retained=native_dir/'reaPencilDraw212.mll'
    if not retained.is_file():retained=native_dir/'reaPencilDraw206.mll'
    if not retained.is_file():retained=native_dir/'reaPencilDraw190.mll'
    if not retained.is_file():retained=native_dir/'reaPencilDraw088.mll'
    if not retained.is_file():retained=native_dir/'reaPencilDraw087.mll'
    if not retained.is_file():retained=native_dir/'reaPencilDraw084.mll'
    native_enabled=(os.environ.get('REVTOON_VIEWPORT_BACKEND','gpu')!='cpu' and os.environ.get('REVTOON_NATIVE_DRAW','1')!='0')
    _retained_native=bool(native_enabled and retained.is_file() and os.environ.get('REAPENCIL_RETAINED_VIEWPORT','1')!='0')
    DRAW_CLASSIFICATION='drawdb/subscene/reaToonViewport' if _retained_native else 'drawdb/geometry/reaToonViewport'
    plugin_fn.registerNode(NODE_NAME, TYPE_ID, ViewportNode.creator, ViewportNode.initialize,
                           om.MPxNode.kLocatorNode, DRAW_CLASSIFICATION)
    try:
        native=retained if _retained_native else native_dir/'revToonDraw081.mll'
        if not native.is_file():native=native.with_name('revToonDraw.mll')
        if (native.is_file() and os.environ.get('REVTOON_VIEWPORT_BACKEND','gpu')!='cpu'
                and os.environ.get('REVTOON_NATIVE_DRAW','1')!='0'):
            import ctypes as c
            if native.stem in ('reaPencilDraw087','reaPencilDraw088','reaPencilDraw090','reaPencilDraw163','reaPencilDraw170','reaPencilDraw171','reaPencilDraw172','reaPencilDraw180','reaPencilDraw190','reaPencilDraw206','reaPencilDraw212','reaPencilDraw227'):
                for previous in ('reaPencilDraw084','reaPencilDraw087','reaPencilDraw088','reaPencilDraw090','reaPencilDraw163','reaPencilDraw170','reaPencilDraw171','reaPencilDraw172','reaPencilDraw180','reaPencilDraw190','reaPencilDraw206','reaPencilDraw212','reaPencilDraw227'):
                    if previous==native.stem:continue
                    if cmds.pluginInfo(previous,q=True,registered=True) and cmds.pluginInfo(previous,q=True,loaded=True):
                        if not cmds.pluginInfo(previous,q=True,unloadOk=True):raise RuntimeError('Restart Maya to update the GPU viewport module.')
                        if cmds.pluginInfo(previous,q=True,autoload=True):
                            cmds.pluginInfo(previous,e=True,autoload=False);cmds.pluginInfo(savePluginPrefs=True)
                        cmds.unloadPlugin(previous)
            cmds.loadPlugin(str(native),quiet=True)
            _native_plugin=native.stem
            _native_lib=c.CDLL(str(native))
            _native_lib.rt_begin.argtypes=[]
            _native_lib.rt_begin.restype=None
            _native_lib.rt_add.argtypes=[c.c_void_p,c.c_uint,c.c_float,c.POINTER(c.c_float),c.c_int,c.POINTER(c.c_float),c.c_int]
            _native_lib.rt_add.restype=c.c_int
            _native_lib.rt_end.argtypes=[]
            _native_lib.rt_end.restype=None
            if _retained_native:
                from . import retained_viewport
                retained_viewport.bind(_native_lib)
            if hasattr(_native_lib,'rt_view_projection'):
                _native_lib.rt_view_projection.argtypes=[c.POINTER(c.c_double),c.POINTER(c.c_int),c.POINTER(c.c_int)]
                _native_lib.rt_view_projection.restype=c.c_int
        else:
            omr.MDrawRegistry.registerDrawOverrideCreator(DRAW_CLASSIFICATION, DRAW_REGISTRANT,
                                                         ViewportDrawOverride.creator)
        _start_callbacks()
    except Exception:
        _stop_callbacks()
        try:
            if _native_plugin:
                cmds.unloadPlugin(_native_plugin)
                _native_plugin=None
                _native_lib=None
            else:
                omr.MDrawRegistry.deregisterDrawOverrideCreator(DRAW_CLASSIFICATION, DRAW_REGISTRANT)
        except RuntimeError:
            pass
        plugin_fn.deregisterNode(TYPE_ID)
        raise
    _registered = True
    _scene_changed()


def unregister(plugin_fn):
    global _registered, _snapshot, _intersection_cache, _prepared_edges, _static_draw_cache, _gpu_scene
    global _native_plugin, _native_lib, _native_last_groups
    from . import viewport_sheets
    viewport_sheets.bind(None)
    _stop_callbacks()
    if _native_plugin:
        cmds.unloadPlugin(_native_plugin)
        _native_plugin=None
        _native_lib=None
        _native_last_groups=None
    else:
        omr.MDrawRegistry.deregisterDrawOverrideCreator(DRAW_CLASSIFICATION, DRAW_REGISTRANT)
    plugin_fn.deregisterNode(TYPE_ID)
    _registered = False
    _snapshot = None
    _intersection_cache = None
    _prepared_edges = None
    _static_draw_cache = None
    if _gpu_scene is not None:
        _gpu_scene.close()
        _gpu_scene=None


_restore_helper_after_save = False
_restore_graph_mode_after_save = False


def _is_referenced(node):
    try:
        return bool(cmds.referenceQuery(node, isNodeReferenced=True))
    except RuntimeError:
        return False


def helper_nodes():
    """Return only local (non-referenced) reaToonViewport helper shapes."""
    return [n for n in (cmds.ls(type=NODE_NAME, long=True) or []) if not _is_referenced(n)]


def helper_ready():
    """True when at least one local helper exists and all local helpers are enabled."""
    nodes = helper_nodes()
    return bool(nodes and all(cmds.getAttr(n + ".linePreviewEnabled") for n in nodes))


def _mark_transient(node):
    if not node or not cmds.objExists(node) or _is_referenced(node):
        return
    try:
        if cmds.attributeQuery("hiddenInOutliner", node=node, exists=True) and not cmds.getAttr(node + ".hiddenInOutliner"):
            cmds.setAttr(node + ".hiddenInOutliner", True)
    except RuntimeError:
        pass
    try:
        sel = om.MSelectionList()
        sel.add(node)
        om.MFnDependencyNode(sel.getDependNode(0)).setDoNotWrite(True)
    except RuntimeError:
        pass


def _silence_referenced_helpers():
    """Disable any referenced reaToonViewport from older assets without deleting it."""
    for node in cmds.ls(type=NODE_NAME, long=True) or []:
        if not _is_referenced(node):
            continue
        for attr, value in (("linePreviewEnabled", False), ("hiddenInOutliner", True)):
            try:
                if cmds.getAttr(node + "." + attr) != value:
                    cmds.setAttr(node + "." + attr, value)
            except RuntimeError:
                pass
        parent = (cmds.listRelatives(node, parent=True, fullPath=True) or [None])[0]
        if parent:
            try:
                if not cmds.getAttr(parent + ".hiddenInOutliner"):
                    cmds.setAttr(parent + ".hiddenInOutliner", True)
            except RuntimeError:
                pass


def _protect_helper_selection(node):
    if _is_referenced(node):
        return
    # Reference display keeps the helper visible but excludes it from viewport
    # picking, including retained/native render items. Touch only our shape,
    # never the scene-wide locator selection mask or an arbitrary parent.
    for attribute,value in (('overrideEnabled',True),('overrideDisplayType',2)):
        plug=node+'.'+attribute
        if cmds.getAttr(plug)!=value:cmds.setAttr(plug,value)
    _mark_transient(node)
    parent=(cmds.listRelatives(node,parent=True,fullPath=True) or [None])[0]
    if parent and cmds.attributeQuery("reaToonViewportOwner",node=parent,exists=True):
        _mark_transient(parent)


def _create_local_helper(graph_mode=False):
    selection = cmds.ls(selection=True, long=True) or []
    undo_enabled = cmds.undoInfo(query=True, state=True)
    if undo_enabled:
        cmds.undoInfo(stateWithoutFlush=False)
    try:
        node = cmds.createNode(NODE_NAME, name="reaToonViewportShape", skipSelect=True)
        transform = cmds.listRelatives(node, parent=True, fullPath=True)[0]
        transform = cmds.rename(transform, "reaToonViewport")
        cmds.addAttr(transform, longName="reaToonViewportOwner", dataType="string")
        cmds.setAttr(transform + ".reaToonViewportOwner", "ReaToon", type="string", lock=True)
        for channel in ("tx", "ty", "tz", "rx", "ry", "rz", "sx", "sy", "sz"):
            cmds.setAttr(transform + "." + channel, lock=True, keyable=False, channelBox=False)
        node = cmds.listRelatives(transform, shapes=True, fullPath=True)[0]
        if graph_mode:
            cmds.setAttr(node + ".lineGraphMode", True)
        _protect_helper_selection(node)
        if selection:
            cmds.select(selection, replace=True)
        else:
            cmds.select(clear=True)
    finally:
        if undo_enabled:
            cmds.undoInfo(stateWithoutFlush=True)
    return node


def _delete_local_helpers():
    nodes = helper_nodes()
    if not nodes:
        return 0
    selection = cmds.ls(selection=True, long=True) or []
    undo_enabled = cmds.undoInfo(query=True, state=True)
    if undo_enabled:
        cmds.undoInfo(stateWithoutFlush=False)
    try:
        for node in nodes:
            if not cmds.objExists(node):
                continue
            parent = (cmds.listRelatives(node, parent=True, fullPath=True) or [None])[0]
            children = cmds.listRelatives(parent, children=True, fullPath=True) if parent else []
            owned = parent and cmds.attributeQuery("reaToonViewportOwner", node=parent, exists=True)
            if owned and children == [node]:
                cmds.delete(parent)
            else:
                cmds.delete(node)
        retained = [item for item in selection if cmds.objExists(item)]
        cmds.select(retained, replace=True) if retained else cmds.select(clear=True)
    finally:
        if undo_enabled:
            cmds.undoInfo(stateWithoutFlush=True)
    return len(nodes)


def _before_save(*_):
    """Remove transient viewport helpers before save so neither node nor requires line is written."""
    global _restore_helper_after_save, _restore_graph_mode_after_save
    if _exiting or not _registered:
        return
    nodes = helper_nodes()
    if not nodes:
        _restore_helper_after_save = False
        _restore_graph_mode_after_save = False
        return
    _restore_helper_after_save = any(cmds.getAttr(n + ".linePreviewEnabled") for n in nodes)
    _restore_graph_mode_after_save = any(cmds.getAttr(n + ".lineGraphMode") for n in nodes)
    _delete_local_helpers()


def _after_save(*_):
    """Recreate the transient viewport helper after save without dirtying the scene or GPU cache."""
    global _restore_helper_after_save, _restore_graph_mode_after_save
    if not _restore_helper_after_save or _exiting or not _registered:
        _restore_helper_after_save = False
        _restore_graph_mode_after_save = False
        return
    graph_mode = _restore_graph_mode_after_save
    _restore_helper_after_save = False
    _restore_graph_mode_after_save = False
    was_modified = cmds.file(query=True, modified=True)
    try:
        if not helper_nodes():
            _create_local_helper(graph_mode=graph_mode)
    finally:
        if not was_modified:
            cmds.file(modified=False)


def enable(_from_renderer=False):
    """Create one tiny transient helper locator, preserving selection and Outliner cleanliness."""
    if not _from_renderer:
        from . import preview_renderers
        preview_renderers.select_precise()
    if not _registered:
        raise RuntimeError("RevToon viewport node is not registered; load the plug-in first.")
    was_modified = cmds.file(query=True, modified=True)
    _silence_referenced_helpers()
    nodes = helper_nodes()
    if nodes:
        undo_enabled = cmds.undoInfo(query=True, state=True)
        if undo_enabled:
            cmds.undoInfo(stateWithoutFlush=False)
        try:
            for node in nodes:
                _protect_helper_selection(node)
                cmds.setAttr(node + ".linePreviewEnabled", True)
                cmds.setAttr(node + ".visibility", True)
        finally:
            if undo_enabled:
                cmds.undoInfo(stateWithoutFlush=True)
            if not was_modified:
                cmds.file(modified=False)
        _invalidate()
        cmds.refresh(force=True)
        return nodes[0]
    try:
        node = _create_local_helper()
    finally:
        if not was_modified:
            cmds.file(modified=False)
    _scene_changed()
    cmds.refresh(force=True)
    return node


def disable():
    """Remove local viewport helper shapes/transforms and safely disable referenced ones."""
    global _gpu_scene, _native_last_groups
    was_modified = cmds.file(query=True, modified=True)
    _silence_referenced_helpers()
    removed = _delete_local_helpers()
    if not was_modified:
        cmds.file(modified=False)
    _scene_changed()
    if _gpu_scene is not None:
        _gpu_scene.close()
        _gpu_scene=None
    if _native_lib is not None:
        _native_lib.rt_begin()
        _native_lib.rt_end()
        _native_last_groups=None
    cmds.refresh(force=True)
    return removed


def status():
    nodes = helper_nodes() if _registered else []
    return dict(_last_report, registered=_registered, nodes=nodes,
                enabled=any(cmds.getAttr(node + ".linePreviewEnabled") for node in nodes),
                node_type_id="0x0007F7F7 (site-local development ID)",
                geometry_memory_budget=MAX_GEOMETRY_BYTES, draw_memory_budget=MAX_DRAW_BYTES,
                max_segments=MAX_SEGMENTS)
