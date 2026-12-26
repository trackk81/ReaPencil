"""Persistent VP2 buffers, current-camera GPU silhouettes, legacy feature fallback."""
import ctypes as c,json,os,time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import numpy as np
from maya import cmds
from maya.api import OpenMaya as om
from . import gpu_line_engine, viewport as vp,maya_scene,line_graph,renderer,retained_geometry,viewport_sheets
from .gpu_viewport import LiveScene

INTERSECTIONS_OPTION='reaPencilPreviewIntersections'

_key=None
_library=None
_passes=None
_geometry_style_key=None
_mode=None
_fallback_generation=-1
_fallback_reason=''
_device_error=None
_last_api=None
_deferred_entries=[]
_deferred_camera_key=None
_fixed_pass_ranges=[]
_fixed_segments=0
_fixed_batches=0
_intersections_deferred=False
_flush_intersections=False
_visibility_dirty_deferred=False
_settle_timer_pending=False
_cand_pool=None


def _get_cand_pool():
    global _cand_pool
    if _cand_pool is None:
        _cand_pool = ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4))
    return _cand_pool


def _is_playback_or_scrub():
    if getattr(vp, '_in_playback', False):
        return True
    try:
        if cmds.play(q=True, state=True):
            return True
    except Exception:
        pass
    if getattr(vp, '_time_change_burst', 0) >= 2 and (time.perf_counter() - getattr(vp, '_last_time_change_ts', 0.0)) < 0.45:
        return True
    return False


def viewport_intersections_enabled():
    """Viewport intersection lines default OFF (toggleable); CPU/Arnold final renders are unaffected."""
    try:
        from . import preview_settings
        return preview_settings.intersections_enabled()
    except Exception:
        return False


def set_viewport_intersections(enabled):
    """Toggle real-time viewport intersection lines on/off without affecting final render."""
    from . import preview_settings
    cmds.optionVar(intValue=(preview_settings.INTERSECTIONS_DEFAULT_MIGRATED, 1))
    preview_settings.set_option(INTERSECTIONS_OPTION, bool(enabled))
    return bool(enabled)


def mark_dirty():
    if _library is not None and hasattr(_library, 'rt_set_dirty'):
        try:
            _library.rt_set_dirty(1)
        except Exception:
            pass


def _defer_intersections_active():
    try:
        if cmds.optionVar(exists='reaPencilDeferDragIntersections') and not cmds.optionVar(q='reaPencilDeferDragIntersections'):
            return False
    except Exception:
        pass
    if _is_playback_or_scrub():
        return True
    try:
        from maya.api import OpenMayaRender as omr
        return bool(omr.MFrameContext.inUserInteraction())
    except Exception:
        return False


def _queue_settled_refresh():
    global _settle_timer_pending
    if _settle_timer_pending or cmds.about(batch=True):
        return
    from PySide6.QtCore import QTimer
    _settle_timer_pending = True
    QTimer.singleShot(500, _finish_when_idle)


def _finish_when_idle():
    global _settle_timer_pending
    _settle_timer_pending = False
    if (vp._exiting or not vp._registered or vp._gpu_scene is None
            or not (_intersections_deferred or _visibility_dirty_deferred)):
        return
    from PySide6.QtWidgets import QApplication
    # MFrameContext describes the last draw. Query live input here so that a
    # single time step also finishes when Maya sends no DragRelease event.
    if _is_playback_or_scrub() or QApplication.mouseButtons():
        _queue_settled_refresh()
    else:
        on_playback_stop()


def on_drag_release(*_):
    global _intersections_deferred,_flush_intersections
    if not _intersections_deferred:
        return
    _intersections_deferred=False
    _flush_intersections=True
    mark_dirty()
    vp._request_redraw()


def on_playback_stop(*_):
    global _visibility_dirty_deferred
    need_refresh = False
    if _visibility_dirty_deferred:
        _visibility_dirty_deferred = False
        vp._visibility_dirty = True
        need_refresh = True
    if _intersections_deferred:
        on_drag_release()
        need_refresh = False
    if need_refresh:
        vp.request_refresh()
_group_segment_counts={}
MAX_RETAINED_GROUP_SEGMENTS=262144
_profile_payload=None
_fixed_profile_payload=None
_surface_neighbor_payload=None
_map_uv_payload=None


def _gpu_brush(style):
    pat = int(style.get('line_pattern', 0))
    bpr = int(style.get('brush_preset', 0))
    has_pat = pat in (1, 2, 3, 4, 5, 6) and hasattr(_library, 'rt_style_pattern')
    has_bpr = bpr in (1, 2, 3, 4) and (bpr != 4 or bool(style.get('brush_image')))
    return (hasattr(_library, 'rt_style_brush')
            and (pat == 0 or has_pat)
            and (has_pat or has_bpr)
            and not any(style.get(k) for k in ('width_profile', 'alpha_profile', '_surface_stroke')))


def _preview_preset_active(style):
    from .stroke_presets import active
    return active(style) and not _gpu_brush(style)


def _preview_width(style):
    if style.get('_png_preview_scaled'):
        return float(style.get('line_width', 1.5))
    return float(style.get('_profile_source_width', style.get('line_width', 1.5)))


def _set_style(style_id,width,color):
    _library.rt_style(style_id,width,color)
    style=next((p['styles'][style_id-p['retained_style_offset']] for p in (_passes or []) if p.get('retained_style_offset',-1)<=style_id<p.get('retained_style_offset',-1)+len(p['styles'])),{})
    from . import preview_maps
    preview_maps.set_style(style_id,style)
    _library.rt_style_surface(style_id,bool(style.get('_surface_stroke')))
    gpu_brush = _gpu_brush(style)
    if hasattr(_library, 'rt_style_brush'):
        from .png_pattern import mask
        pattern,bpr,period,amp,rough,density,scale = gpu_line_engine.brush_parameters(style)
        image = mask(style['brush_image']) if gpu_brush and bpr == 4 else None
        params = (c.c_float*4)(bpr if (gpu_brush and bpr in (1, 2, 3, 4)) else 0,
                              rough, density,
                              style.get('brush_stamp_spacing', 24.))
        _library.rt_style_brush(style_id, params, scale,
                                style.get('line_opacity', 1.), None if image is None else image.ctypes.data,
                                0 if image is None else image.shape[1], 0 if image is None else image.shape[0])
    if hasattr(_library, 'rt_style_pattern') and hasattr(_library, 'rt_style_brush'):
        pat = pattern if gpu_brush else 0
        dl = float(style.get('dash_length', 0.))
        dg = float(style.get('dash_gap', -1.))
        dash_ratio = (dl / max(dl + dg, 1e-4)) if (pat == 1 and dl > 0. and dg >= 0.) else 0.6
        if pat == 1 and dl > 0. and dg >= 0.:
            period = max(dl + dg, 1.)
        _library.rt_style_pattern(style_id, float(pat), period, amp, float(dash_ratio))
    curve=style.get('width_depth_reduction',[])
    if curve and not style.get('width_reduction_origin'):
        from .depth_reduction import validate
        values=validate(curve)
    else:values=[0.,0.,1.,1.]
    _library.rt_style_depth(style_id,(c.c_float*4)(*values))
    alpha=style.get('alpha_depth_reduction',[])
    if alpha and not style.get('alpha_reduction_origin'):
        from .depth_reduction import validate
        alpha=validate(alpha)
    else:alpha=[0.,0.,1.,1.]
    _library.rt_style_alpha_depth(style_id,(c.c_float*4)(*alpha))
    from .brush_profiles import profile_table
    active=not _gpu_brush(style) and bool(style.get('width_profile') or style.get('alpha_profile') or style.get('line_opacity',1.)!=1.)
    identity=[[0,0,1,0,1,0,1],[0,1,1,1,1,1,1]]
    width_table=profile_table(style.get('width_profile') or identity)
    alpha_table=profile_table(style.get('alpha_profile') or identity).copy();alpha_table[:,1]*=float(style.get('line_opacity',1.))
    count=max(len(width_table),len(alpha_table));values=np.zeros((count,4),np.float32)
    values[:len(width_table),:2]=width_table;values[:len(alpha_table),2:]=alpha_table
    angles=(c.c_double*3)(style.get('profile_direction',-30.),style.get('profile_split_angle',90.),style.get('profile_loop_direction',0))
    _library.rt_style_profiles(style_id,active,values.ctypes.data,len(width_table),len(alpha_table),angles,int(style.get('outline',False)))


def _begin_pass():
    _library.rt_begin_pass();_group_segment_counts.clear()


def _add_bounded(points,parameters,style_id,width,color):
    """Keep every segment while bounding native VP2 draw-item vertex counts.

    Maya can silently omit oversized retained items. Bound both a single large
    submission and accumulation of many small meshes into the same style item.
    Splitting creates ordered draw items; it does not simplify or discard lines.
    """
    for first in range(0,len(points),MAX_RETAINED_GROUP_SEGMENTS):
        p=points[first:first+MAX_RETAINED_GROUP_SEGMENTS]
        q=parameters[first:first+MAX_RETAINED_GROUP_SEGMENTS]
        if _group_segment_counts.get(style_id,0)+len(p)>MAX_RETAINED_GROUP_SEGMENTS:_begin_pass()
        if not _library.rt_add_retained(p.ctypes.data,q.ctypes.data,len(p),width,color):
            raise retained_geometry.UnsupportedRetained('Retained GPU buffer transfer failed')
        if _map_uv_payload is not None:
            uv=np.ascontiguousarray(_map_uv_payload[first:first+len(p)],np.float32)
            _library.rt_map_uv(uv.ctypes.data,len(p))
        if _surface_neighbor_payload is not None:
            neighbors=np.ascontiguousarray(_surface_neighbor_payload[first:first+len(p)],np.float64)
            _library.rt_surface_neighbors(neighbors.ctypes.data,len(p))
        if _profile_payload is not None:
            vertices,flags=_profile_payload
            ids=np.ascontiguousarray(vertices[first:first+len(p)],np.int64)
            bits=np.ascontiguousarray(flags[first:first+len(p)],np.int64)
            if _fixed_profile_payload is not None:bits=bits|1024
            _library.rt_profile_metadata(p.ctypes.data,ids.ctypes.data,bits.ctypes.data,len(p))
            if _fixed_profile_payload is not None:
                fixed=np.ascontiguousarray(_fixed_profile_payload[first:first+len(p)],np.float32)
                _library.rt_profile_fixed(fixed.ctypes.data,len(p))
        _group_segment_counts[style_id]=_group_segment_counts.get(style_id,0)+len(p)

def bind(lib):
    global _library,_mode,_key,_device_error,_fallback_generation
    from . import preview_brush_navigation
    preview_brush_navigation.reset()
    _mode=None;_key=None;_device_error=None;_fallback_generation=-1
    _library=lib
    from . import viewport_alpha_gpu,preview_maps
    viewport_alpha_gpu.bind(lib);preview_maps.bind(lib)
    viewport_sheets.bind(lib)
    lib.rt_effect.argtypes=[c.c_char_p];lib.rt_effect.restype=None
    lib.rt_add_retained.argtypes=[c.c_void_p,c.c_void_p,c.c_uint,c.c_float,c.POINTER(c.c_float)]
    lib.rt_add_retained.restype=c.c_int
    lib.rt_begin_pass.argtypes=[];lib.rt_begin_pass.restype=None
    lib.rt_style.argtypes=[c.c_uint,c.c_float,c.POINTER(c.c_float)];lib.rt_style.restype=None
    lib.rt_style_surface.argtypes=[c.c_uint,c.c_int];lib.rt_style_surface.restype=None
    lib.rt_surface_neighbors.argtypes=[c.c_void_p,c.c_uint];lib.rt_surface_neighbors.restype=None
    lib.rt_surface_effect.argtypes=[c.c_char_p,c.c_char_p];lib.rt_surface_effect.restype=None
    lib.rt_surface_effect(str(Path(__file__).parent/'shaders/surface_lines192.ogsfx').encode('utf8'),str(Path(__file__).parent/'shaders/surface_profiles192.ogsfx').encode('utf8'))
    lib.rt_style_depth.argtypes=[c.c_uint,c.POINTER(c.c_float)];lib.rt_style_depth.restype=None
    lib.rt_style_alpha_depth.argtypes=[c.c_uint,c.POINTER(c.c_float)];lib.rt_style_alpha_depth.restype=None
    lib.rt_mode.argtypes=[c.c_int];lib.rt_mode.restype=None
    if hasattr(lib,'rt_reuse'):
        lib.rt_reuse.argtypes=[c.c_uint,c.c_uint];lib.rt_reuse.restype=None
        lib.rt_group_count.argtypes=[];lib.rt_group_count.restype=c.c_uint
        lib.rt_edge_positions.argtypes=[c.c_void_p,c.c_void_p,c.c_uint,c.c_void_p,c.c_void_p];lib.rt_edge_positions.restype=None
    if hasattr(lib,'rt_transform_edges'):
        lib.rt_transform_edges.argtypes=[c.c_void_p,c.c_void_p,c.c_uint,c.c_void_p,c.c_void_p,c.c_void_p]
        lib.rt_transform_edges.restype=None
    if hasattr(lib,'rt_edge_positions_crease'):
        lib.rt_edge_positions_crease.argtypes=[
            c.c_void_p,c.c_void_p,c.c_void_p,c.c_void_p,c.c_uint,
            c.c_void_p,c.c_void_p,c.c_void_p,c.c_void_p,c.c_void_p,c.c_void_p,
            c.c_uint,c.c_void_p,c.c_void_p,c.c_void_p,c.c_void_p]
        lib.rt_edge_positions_crease.restype=None
    lib.rt_add.argtypes=[c.c_void_p,c.c_uint,c.c_float,c.POINTER(c.c_float),c.c_int,c.POINTER(c.c_float),c.c_int]
    lib.rt_add.restype=c.c_int
    lib.rt_style_profiles.argtypes=[c.c_uint,c.c_int,c.c_void_p,c.c_uint,c.c_uint,c.POINTER(c.c_double),c.c_int]
    lib.rt_profile_metadata.argtypes=[c.c_void_p,c.c_void_p,c.c_void_p,c.c_uint]
    if hasattr(lib,'rt_profile_fixed'):
        lib.rt_profile_fixed.argtypes=[c.c_void_p,c.c_uint];lib.rt_profile_fixed.restype=None
    lib.rt_profile_effect.argtypes=[c.c_char_p,c.c_wchar_p]
    lib.rt_profile_effect(str(Path(__file__).parent/'shaders/retained_profiles175.ogsfx').encode('utf8'),str(Path(__file__).parents[2]/'plug-ins/2025/reaPencilBrush125.dll'))
    if hasattr(lib, 'rt_style_brush'):
        lib.rt_style_brush.argtypes=[c.c_uint,c.POINTER(c.c_float),c.c_float,c.c_float,c.c_void_p,c.c_uint,c.c_uint]
        lib.rt_style_brush.restype=None
        lib.rt_brush_effect.argtypes=[c.c_char_p]
        lib.rt_brush_effect.restype=None
        lib.rt_brush_effect(str(Path(__file__).parent/'shaders/retained_brush206.ogsfx').encode('utf-8'))
    if hasattr(lib, 'rt_style_pattern'):
        lib.rt_style_pattern.argtypes=[c.c_uint,c.c_float,c.c_float,c.c_float,c.c_float]
        lib.rt_style_pattern.restype=None
    lib.rt_effect(str(Path(__file__).parent/'shaders/retained_lines174.ogsfx').encode('utf-8'))
    if hasattr(lib,'rt_scope'):
        lib.rt_scope.argtypes=[c.c_char_p,c.c_void_p,c.c_uint];lib.rt_scope.restype=None
        from . import view_scope
        view_scope.reset()
    if hasattr(lib,'rt_set_dirty'):
        lib.rt_set_dirty.argtypes=[c.c_int];lib.rt_set_dirty.restype=None
        lib.rt_set_dirty(1)

def _evaluate_edges(mesh,data):
    v=np.ascontiguousarray(mesh['vertices'],np.float64)
    _library.rt_edge_positions(v.ctypes.data,data['topology'].ctypes.data,len(data['owners']),data['points'].ctypes.data,data['parameters'].ctypes.data)


def _evaluate_rigid(mesh,data):
    mat=mesh['_world_matrix']
    if not mat.flags.c_contiguous or mat.dtype!=np.float64:
        mat=np.ascontiguousarray(mat,np.float64)
    _library.rt_transform_edges(
        data['local_points'].ctypes.data,data['local_params'].ctypes.data,
        len(data['owners']),mat.ctypes.data,
        data['points'].ctypes.data,data['parameters'].ctypes.data)


def _evaluate_crease(mesh,data):
    v=np.ascontiguousarray(mesh['vertices'],np.float64)
    _library.rt_edge_positions_crease(
        v.ctypes.data,
        data['face_starts'].ctypes.data,data['face_counts'].ctypes.data,data['face_flat'].ctypes.data,
        len(data['face_counts']),
        data['topology10'].ctypes.data,data['static_base'].ctypes.data,data['crease_eligible'].ctypes.data,
        data['owners'].ctypes.data,data['cos_min'].ctypes.data,data['cos_max'].ctypes.data,
        len(data['owners']),
        data['points'].ctypes.data,data['parameters'].ctypes.data,
        data['static_flags'].ctypes.data,data['dynamic'].ctypes.data)

def _switch(mode):
    global _mode,_key,_passes,_geometry_style_key,_deferred_entries,_deferred_camera_key
    if _mode!=mode:
        viewport_sheets.reset()
        if vp._gpu_scene is not None:vp._gpu_scene.close()
        vp._gpu_scene=None;vp._gpu_rebuild=True;vp._native_last_groups=None
        _key=None;_passes=None;_geometry_style_key=None;_mode=mode
        _deferred_entries=[];_deferred_camera_key=None
    _library.rt_mode(mode=='retained')

def _fallback(camera_name,aspect,reason,destination=''):
    global _fallback_generation,_fallback_reason
    from . import preview_brush_navigation
    from . import preview_maps
    if preview_maps.configured([s for p in (_passes or []) for s in p['styles']]):
        preview_maps.warn('Brush maps require the retained OpenGL normal preview; this legacy preview mode does not display maps ('+str(reason)+'). CPU maps remain active.')
    preview_brush_navigation.reset()
    _switch('legacy');vp._native_prepare(camera_name,aspect,destination)
    _fallback_generation=vp._generation;_fallback_reason=reason
    vp._last_report['retained_fallback_reason']=reason

def _has_newly_visible_mesh():
    """Return True if any non-intermediate mesh that was hidden at LiveScene build time is now visible."""
    live=vp._gpu_scene
    if live is None:
        return False
    known=getattr(live,'initially_visible_meshes',None)
    if known is None:
        known=frozenset(m['name'] for m in live.scene['meshes'])
    it=om.MItDag(om.MItDag.kDepthFirst,om.MFn.kMesh)
    while not it.isDone():
        path=it.getPath()
        name=path.fullPathName()
        if name not in known:
            try:
                fn=om.MFnDagNode(path)
                if not fn.isIntermediateObject and path.isVisible() and not vp._is_internal_preview_geom(path.node()):
                    if om.MFnMesh(path).numPolygons > 0:
                        return True
            except RuntimeError:
                pass
        it.next()
    return False


def prepare(camera_name,aspect,draw_api=4,destination=''):
    global _last_api,_fallback_generation,_visibility_dirty_deferred
    # Only skip CPU preparation when this panel is using the DX12 pass.
    # No change to normal VP2 or the fallback during the first packet build.
    import sys
    shared = sys.modules.get(__package__+'.rtx_ink')
    if shared and shared.bound(destination):
        return
    api_changed=_last_api!=draw_api
    if api_changed:_fallback_generation=-1;_last_api=draw_api
    if not camera_name or not cmds.objExists(camera_name):
        _library.rt_begin();_library.rt_end();return
    if draw_api!=4:return _fallback(camera_name,aspect,'Retained drawing requires OpenGL Core Profile',destination)
    if _device_error:return _fallback(camera_name,aspect,_device_error,destination)
    if vp._visibility_dirty:
        vp._visibility_dirty=False
        if _mode=='legacy':
            vp._gpu_rebuild=True
        elif vp._gpu_scene is not None and not vp._gpu_rebuild:
            if _is_playback_or_scrub():
                _visibility_dirty_deferred=True
                _queue_settled_refresh()
            elif _has_newly_visible_mesh():
                if vp._retained_native and not vp._gpu_scene.empty and _passes is not None:
                    vp._incremental_mesh_dirty=True
                    vp._generation+=1
                else:
                    vp._smooth_rebuild_only=True
                    vp._gpu_rebuild=True
    # Vertex animation does not turn non-manifold topology into manifold
    # topology. Keep its live GPU scene instead of rebuilding both backends.
    if _mode=='legacy' and not api_changed and not (vp._gpu_rebuild or vp._gpu_graph_dirty or vp._gpu_style_dirty):
        return _fallback(camera_name,aspect,_fallback_reason,destination)
    _switch('retained')
    try:
        _prepare(camera_name,aspect,destination)
        if hasattr(_library,'rt_scope') and vp._gpu_scene is not None:
            t_sc0=time.perf_counter()
            from . import view_scope
            names_tuple=getattr(vp._gpu_scene,'_mesh_name_tuple',None)
            if names_tuple is None:
                names_tuple=tuple(m['name'] for m in vp._gpu_scene.scene['meshes'])
                vp._gpu_scene._mesh_name_tuple=names_tuple
            vp._last_report['view_scopes']=view_scope.sync(_library,names_tuple,destination,live=vp._gpu_scene)
            vp._last_report['t_scope_ms']=(time.perf_counter()-t_sc0)*1000.0
            vp._last_report['draw_destination']=destination
        if hasattr(_library,'rt_set_dirty'):
            from . import preview_maps as _pm
            clean_static = (
                _mode == 'retained'
                and not _deferred_entries
                and not _flush_intersections
                and not vp._gpu_rebuild
                and not vp._gpu_graph_dirty
                and not vp._gpu_style_dirty
                and not vp._visibility_dirty
                and not vp._incremental_mesh_dirty
                and not _pm.has_dirty()
                and not (_key and _key[-1] is not None)
                and not (vp._gpu_scene and getattr(vp._gpu_scene, '_has_surface_strokes', False))
            )
            if clean_static:
                _library.rt_set_dirty(0)
    except retained_geometry.UnsupportedRetained as error:
        _fallback(camera_name,aspect,str(error),destination)

def _draw_deferred(camera, entries):
    """Upload only exceptional silhouette edges; retain all ordinary GPU data."""
    global _profile_payload,_map_uv_payload
    total=batches=0
    _begin_pass()
    for data,styles,offset,mesh_id in entries:
        visible=retained_geometry.deferred_camera_mask(data,camera)
        for owner in np.unique(data['owners'][visible]):
            selected=visible&(data['owners']==owner)
            points=np.ascontiguousarray(data['points'][selected],np.float64)
            parameters=np.zeros((len(points),2,4),np.float32)
            parameters[:,0,:3]=data['normal0'][selected];parameters[:,1,:3]=data['normal1'][selected]
            parameters[:,:,3]=2*(mesh_id+1)
            from . import preview_maps
            item=next(p for p in _passes if p['retained_style_offset']==offset)
            target=item.get('_map_routes',{}).get(int(owner),{}).get('outline',int(owner))
            style=styles[target]
            try:_map_uv_payload=preview_maps.edge_uv(vp._gpu_scene.scene['meshes'][mesh_id],dict(edge_ids=data['edge_ids'][selected]),style)
            except (ValueError,RuntimeError) as e:
                preview_maps.warn(e);_map_uv_payload=None;target=preview_maps.unmapped_style(item,target);style=styles[target]
            width=_preview_width(style)
            color=(c.c_float*3)(*style.get('line_color',[.04,.04,.07]))
            _set_style(offset+target,width,color)
            if style.get('width_profile') or style.get('alpha_profile'):
                _profile_payload=(np.full((len(points),2),-1,np.int64),np.full(len(points),4,np.int64))
            try:_add_bounded(points,parameters,offset+target,width,color)
            finally:_profile_payload=None;_map_uv_payload=None
            total+=len(points);batches+=1
    return total,batches


def _extend_passes_for_new_meshes(passes_list, live, added_indices):
    """Extend existing retained style passes in-place for newly appended meshes."""
    if not passes_list or not added_indices:
        return False
    if any(p.get('line') is None or any(s.get('_preset_child') for s in p.get('styles', ())) for p in passes_list):
        return False
    known_lines = {p['line'] for p in passes_list}
    meshes = live.scene['meshes']
    # Pre-validate that all newly added meshes only reference existing lines & style nodes
    per_pass_add = []
    for p_item in passes_list:
        line_name = p_item['line']
        style_nodes = p_item.get('style_nodes') or []
        # Use first (base) index for each style_node key (preview_maps.expand_passes appends child copies)
        indices = {}
        for i, key in enumerate(style_nodes):
            if key not in indices:
                indices[key] = i
        new_fsids = []
        new_sels = []
        for idx in added_indices:
            mesh = meshes[idx]
            for lp in mesh.get('line_passes', ()):
                if lp['line'] not in known_lines:
                    return False
            faces = len(mesh.get('faces', mesh.get('triangles', ())))
            lp = next((x for x in mesh.get('line_passes', ()) if x['line'] == line_name), None)
            values = lp['face_line_sets'] if lp else [None] * faces
            if len(values) != faces:
                return False
            unique = set(values)
            for k in unique:
                if k is not None and k not in indices:
                    return False
            sel_map = lp.get('selected_edges', {}) if lp else {}
            for k, pairs in sel_map.items():
                if pairs and k not in indices:
                    return False
            if len(unique) == 1:
                fsid = np.full(faces, indices.get(next(iter(unique)), -1), np.int32)
            else:
                fsid = np.asarray([indices.get(k, -1) for k in values], dtype=np.int32)
            new_fsids.append(fsid)
            new_sels.append({indices[k]: pairs for k, pairs in sel_map.items() if k in indices})
        per_pass_add.append((p_item, new_fsids, new_sels))
    for p_item, new_fsids, new_sels in per_pass_add:
        p_item['face_style_ids'].extend(new_fsids)
        if 'selected_edges' in p_item and p_item['selected_edges'] is not None:
            p_item['selected_edges'].extend(new_sels)
    return True


def _prepare(camera_name,aspect,destination=""):
    global _key,_passes,_geometry_style_key,_deferred_entries,_deferred_camera_key
    global _fixed_pass_ranges,_fixed_segments,_fixed_batches
    global _fixed_profile_payload
    global _surface_neighbor_payload
    global _intersections_deferred,_flush_intersections
    from . import surface_lines,preview_brush_navigation as navigation,preview_maps
    started=time.perf_counter()
    viewport_sheets.refresh_materials()
    flushing=_flush_intersections
    _flush_intersections=False
    key=(vp._generation,vp._gpu_rebuild,vp._gpu_graph_dirty,vp._gpu_style_dirty,surface_lines.preview_revision(),_preset_token(camera_name,aspect,destination))
    navigation.observe(key)
    if _passes is not None and preview_maps.has_dirty():
        preview_maps.refresh_dirty(_passes)
    if _key==key and not flushing:
        navigation.at_exact(key)
        vp._last_report['brush_detail_state']='exact'
    if _key==key and not flushing and not _deferred_entries:
        vp._last_report.update(prepare_ms=(time.perf_counter()-started)*1000,
                               geometry_updated=False,retained_geometry_reused=True)
        return
    path=maya_scene._dag(camera_name);camera=vp._camera_data(path,aspect)
    camera_key=(tuple(camera['position']),tuple(camera['target']),camera['projection'])
    preset_motion=_key is not None and _key[-1]!=key[-1]
    preset_camera=_preset_camera(camera,aspect,destination)
    navigating=(_key is not None and key!=_key and key[:-1]==_key[:-1]
                and navigation.reuse(key,_passes,preset_camera,destination))
    if navigating:
        vp._last_report.update(prepare_ms=(time.perf_counter()-started)*1000,geometry_updated=False,
                               retained_geometry_reused=True,brush_detail_state='navigation_cached',
                               brush_navigation_statistics=dict(navigation.stats))
    if navigating or (_key==key and not flushing):
        if not _deferred_entries or camera_key==_deferred_camera_key:
            vp._last_report.update(prepare_ms=(time.perf_counter()-started)*1000,
                                   geometry_updated=False,retained_geometry_reused=True)
            return
        _library.rt_begin()
        count=batches=0
        ranges=[]
        for first,groups,offset in _fixed_pass_ranges:
            new_first=_library.rt_group_count()
            ranges.append((new_first,groups,offset))
            if new_first!=first:
                item=next(p for p in _passes if p['retained_style_offset']==offset and p['styles'])
                item['edge_ranges']={i:(start+new_first-first,length,segments)
                                     for i,(start,length,segments) in item['edge_ranges'].items()}
                if 'cross_ranges' in item:
                    cf,cc,cs,cb,co,cr=item['cross_ranges']
                    item['cross_ranges']=(cf+new_first-first,cc,cs,cb,co,cr)
            _library.rt_reuse(first,groups)
            added,draws=_draw_deferred(camera,(e for e in _deferred_entries if e[2]==offset))
            count+=added;batches+=draws
        _library.rt_end();_deferred_camera_key=camera_key
        _fixed_pass_ranges=ranges
        vp._last_report.update(segments=_fixed_segments+count,submitted_segments=_fixed_segments+count,
            batches=_fixed_batches+batches,exceptional_visible_segments=count,retained_geometry_reused=True,
            prepare_ms=(time.perf_counter()-started)*1000)
        return
    lines=line_graph.list_lines()
    nodes=vp.helper_nodes()
    vp._graph_mode|=bool(lines) or any(cmds.getAttr(n+'.lineGraphMode') for n in nodes)
    if vp._graph_mode:
        for n in nodes:
            if not cmds.getAttr(n+'.lineGraphMode'):cmds.setAttr(n+'.lineGraphMode',True)
    if vp._graph_mode and not lines:
        viewport_sheets.reset()
        _library.rt_begin();_library.rt_end();_key=key
        navigation.reset()
        vp._last_report=dict(state='ready',backend='retained_gpu',segments=0,submitted_segments=0,reason='empty_line_graph')
        return
    if vp._watchers_stale:vp._watch_scene()
    from . import preview_settings
    settings=preview_settings.load()
    inc_added = []
    inc_removed = []
    inc_delete_only = False
    if vp._incremental_mesh_dirty and not vp._gpu_rebuild:
        vp._incremental_mesh_dirty = False
        if not vp._pending_target_handles:
            vp._incremental_changed_hashes.clear()
        vp._flush_incremental_watchers()
        if vp._gpu_scene is not None and not vp._gpu_scene.empty and _passes is not None and not vp._gpu_graph_dirty:
            inc = vp._gpu_scene.apply_incremental_mesh_changes(path, settings, camera)
            if inc is None:
                vp._gpu_rebuild = True
                vp._gpu_graph_dirty = True
                vp._watchers_stale = True
            else:
                inc_kind, inc_removed, inc_added = inc
                if inc_removed:
                    rem_set = set(inc_removed)
                    _deferred_entries = [e for e in _deferred_entries if e[3] not in rem_set]
                    for p_item in _passes:
                        dc = p_item.get('deferred_cache')
                        if dc:
                            for r_id in inc_removed:
                                dc.pop(r_id, None)
                        ec = p_item.get('edge_cache')
                        if ec:
                            for r_id in inc_removed:
                                ec.pop(r_id, None)
                        fsids = p_item.get('face_style_ids')
                        if fsids:
                            for r_id in inc_removed:
                                if 0 <= r_id < len(fsids):
                                    fsids[r_id] = np.full(len(fsids[r_id]), -1, np.int32)
                if inc_kind == 'appended':
                    if not _extend_passes_for_new_meshes(_passes, vp._gpu_scene, inc_added):
                        vp._gpu_rebuild = True
                        vp._gpu_graph_dirty = True
                        vp._watchers_stale = True
                        inc_added = []
                elif inc_kind == 'delete_only':
                    inc_delete_only = True
        else:
            vp._gpu_rebuild = True
            vp._gpu_graph_dirty = True
            vp._watchers_stale = True
    if vp._watchers_stale:vp._watch_scene()
    if vp._gpu_graph_dirty:
        from .surface_lines import nodes
        if nodes():vp._gpu_rebuild=True
    if vp._gpu_scene is not None and not vp._gpu_rebuild and not vp._gpu_scene.scene.get('_crease_edges_exported', True):
        if vp._gpu_style_dirty or vp._gpu_graph_dirty or maya_scene._style_uses_crease_edges(settings):
            need_crease = maya_scene._style_uses_crease_edges(settings) or any(
                maya_scene._style_uses_crease_edges(target['settings'])
                for line in line_graph.snapshot() for target in line['sets']
            )
            if need_crease:
                vp._gpu_rebuild = True
                vp._smooth_rebuild_only = False
    rebuilt=vp._gpu_scene is None or vp._gpu_rebuild
    if rebuilt:
        geometry_cache=(vp._gpu_scene.smooth_rebuild_cache() if vp._smooth_rebuild_only and vp._gpu_scene is not None and not vp._gpu_scene.empty else None)
        if vp._gpu_scene is not None:vp._gpu_scene.close()
        vp._gpu_scene=LiveScene(path,settings,camera,retained=True,geometry_cache=geometry_cache)
        vp._gpu_scene.generation=vp._generation;_passes=None
        vp._gpu_rebuild=False;vp._gpu_graph_dirty=False
        vp._smooth_rebuild_only=False
    live=vp._gpu_scene
    if getattr(live, '_stats_cached', None) is None:
        live._total_triangles = sum(len(m['triangles']) for m in live.scene['meshes'])
        live._smooth_mesh_count = sum(m.get('smooth_level', 0) > 0 for m in live.scene['meshes'])
        live._has_surface_strokes = any(m.get('_surface_strokes') for m in live.scene['meshes'])
        live._stats_cached = True
    changed=False
    t_update_ms=0.0
    if not live.empty and live.generation!=vp._generation:
        if live._has_surface_strokes:
            for mesh in live.scene['meshes']:
                if mesh.get('_surface_strokes'):
                    mesh['_surface_strokes']=[v for v in mesh['_surface_strokes'] if not v.get('_drawing_feedback')]
                    mesh.pop('_drawing_revision',None)
        intersections_active = viewport_intersections_enabled() and hasattr(live.gpu, 'intersections')
        defer_gpu_sync = (not intersections_active) or (not flushing and _defer_intersections_active())
        t_u0=time.perf_counter()
        try:
            changed=live.update(defer_gpu_sync=defer_gpu_sync);live.generation=vp._generation
        except ValueError:
            # Topology or smooth level changed (e.g. via Undo); rebuild cleanly.
            if vp._gpu_scene is not None:vp._gpu_scene.close()
            vp._gpu_scene=LiveScene(path,settings,camera,retained=True)
            vp._gpu_scene.generation=vp._generation;_passes=None
            live=vp._gpu_scene;rebuilt=True;changed=False
        t_update_ms=(time.perf_counter()-t_u0)*1000.0
    if changed and getattr(live, 'retriangulated_meshes', ()):
        # A Maya polygon can keep all its corners while changing its internal
        # diagonals. Templates index triangle vertices and must follow that edit.
        for item in _passes or ():
            for i in live.retriangulated_meshes:
                item.get('edge_cache', {}).pop(i, None)
                item.get('deferred_cache', {}).pop(i, None)
    if inc_added and not rebuilt:
        changed = True
        live.changed_meshes = list(set(getattr(live, 'changed_meshes', ())) | set(inc_added))
    has_active_cross = (
        viewport_intersections_enabled()
        and hasattr(live.gpu, 'intersections')
        and _passes is not None
        and any(s.get('intersections') or s.get('self_intersections') for p in _passes for s in p.get('styles', ()))
    )
    if inc_delete_only and has_active_cross and not rebuilt:
        changed = True
        live.changed_meshes = list(getattr(live, 'changed_meshes', ()))
    if inc_delete_only and not has_active_cross and not rebuilt and not changed and not vp._gpu_graph_dirty and not vp._gpu_style_dirty and not _deferred_entries:
        viewport_sheets.sync(live, removed=inc_removed)
        _key=(vp._generation,vp._gpu_rebuild,vp._gpu_graph_dirty,vp._gpu_style_dirty,surface_lines.preview_revision(),_preset_token(camera_name,aspect,destination))
        vp._last_report.update(geometry_generation=vp._generation,geometry_updated=False,retained_geometry_reused=True,
                              mesh_count=len(live.active_name_to_idx),triangles=live._total_triangles,
                              prepare_ms=(time.perf_counter()-started)*1000)
        return
    graph_dirty=vp._gpu_graph_dirty
    if graph_dirty:
        line_graph.refresh_scene(live.scene);_passes=None;vp._gpu_graph_dirty=False
        if live.scene.pop('_needs_provenance_rebuild',False):
            if vp._gpu_scene is not None:vp._gpu_scene.close()
            vp._gpu_scene=LiveScene(path,settings,camera,retained=True)
            vp._gpu_scene.generation=vp._generation;_passes=None
            live=vp._gpu_scene;rebuilt=True;changed=False
    old_style_passes = _passes if vp._gpu_style_dirty else None
    if vp._gpu_style_dirty:
        # Retain face target arrays on a brush-only edit.
        table={target['node']:target['settings'] for line in line_graph.snapshot() for target in line['sets']}
        live.scene['line_sets']=table
        if preview_maps.needs_routing(list(table.values())) or any(p.get('_map_routes') or p.get('_maps_configured') or p.get('_route_styles') for p in (_passes or [])):_passes=None
        if any(m.get('_surface_strokes') for m in live.scene['meshes']) or any(v.get('line_pattern') or v.get('brush_preset') for v in table.values()) or any(s.get('_preset_child') for p in (_passes or []) for s in p['styles']):_passes=None
        if _passes is not None:
            for item in _passes:
                base=dict(renderer.DEFAULTS,**settings)
                item['styles']=[dict(dict(base,**table.get(n,{})),**{k:v for k,v in old.items() if k.startswith('_')}) for old,n in zip(item['styles'],item['style_nodes'])]
        vp._gpu_style_dirty=False
    sheet_changes = getattr(live, 'changed_meshes', ()) if changed else ()
    viewport_sheets.sync(live, sheet_changes, inc_removed)
    drawing_dirty=surface_lines.sync_preview(live.scene)
    if drawing_dirty:
        live._has_surface_strokes = True
        previous_passes=_passes;_passes=None
    else:previous_passes=old_style_passes if _passes is None else None
    if _passes is None:
        _passes=renderer.line_style_passes(live.scene,settings)
        for item in _passes:
            nodes=line_graph.list_sets(item['line']) if item['line'] else []
            if 'style_nodes' not in item:item['style_nodes']=[nodes[int(s['_order'])] for s in item['styles']] if nodes else []
        preview_maps.expand_passes(_passes,live.scene,settings)
        for item in _passes:
            item['_maps_configured']=preview_maps.configured(item['styles'])
            item['_route_styles']=bool(item['_maps_configured'] or item.get('_map_routes'))
        preview_maps.watch([s for p in _passes for s in p['styles']])
    if previous_passes is not None:
        for item,old in zip(_passes,previous_passes):
            if item['line']==old['line'] and item['style_nodes']==old['style_nodes']:
                for name in ('edge_cache','edge_ranges','edge_counts','deferred_cache','_blocks_id','cross_ranges'):
                    if name in old:item[name]=old[name]
    for preset_pass in _passes:
        for preset_style in preset_pass['styles']:
            if preset_style.get('_png_band') and not preset_style.get('_png_preview_scaled'):
                preset_style['line_width']*=2.;preset_style['_png_preview_scaled']=True
    preview_settings.filter_passes(_passes)
    preset_camera=_preset_camera(camera,aspect,destination)
    if live.scene.get('merge_groups'):raise retained_geometry.UnsupportedRetained('Merge Groups use the legacy GPU viewport')
    if any(s.get(k) for item in _passes for s in item['styles'] for k in ('hidden_lines','distance_reduction')) or any(s.get('dash_length') and not item.get('_route_styles') for item in _passes for s in item['styles']):
        raise retained_geometry.UnsupportedRetained('Advanced brush styles use the legacy GPU viewport')
    geometry_style_key=json.dumps([[gpu_line_engine.geometry_key(style) for style in p['styles']]
                                   for p in _passes], sort_keys=True)
    style_offset=0
    for item in _passes:
        item['retained_style_offset']=style_offset
        for i,style in enumerate(item['styles']):
            color=(c.c_float*3)(*style.get('line_color',[.04,.04,.07]))
            _set_style(style_offset+i,_preview_width(style),color)
        style_offset+=len(item['styles'])
    if not flushing and not preset_motion and not drawing_dirty and not rebuilt and not changed and not graph_dirty and geometry_style_key==_geometry_style_key:
        styles_by_offset={p['retained_style_offset']:p['styles'] for p in _passes}
        _deferred_entries=[(d,styles_by_offset[o],o,i) for d,_,o,i in _deferred_entries]
        _key=(vp._generation,vp._gpu_rebuild,vp._gpu_graph_dirty,vp._gpu_style_dirty,surface_lines.preview_revision(),_preset_token(camera_name,aspect,destination))
        vp._last_report.update(geometry_generation=vp._generation,geometry_updated=False,retained_geometry_reused=True,
                              prepare_ms=(time.perf_counter()-started)*1000)
        return
    partial=hasattr(_library,'rt_reuse')
    # Large scenes reuse bounded blocks without retaining a second CPU copy
    # of every mesh's topology. Static and dynamic meshes are separated into
    # disjoint blocks so moving meshes never force static blocks to rebuild.
    meshes=live.scene['meshes']
    cache_topology=len(meshes)<=256
    block_size=1 if cache_topology else (8 if len(meshes)<=1024 else 64)
    blocks=getattr(live,'retained_blocks',None)
    if blocks is None:
        static_idx=getattr(live,'static_indices',None)
        dyn_idx=getattr(live,'dynamic_indices',None)
        if static_idx is not None and dyn_idx is not None and not cache_topology:
            dyn_block_size=1 if len(dyn_idx)<=32 else 512
            blocks=[static_idx[k:k+block_size] for k in range(0,len(static_idx),block_size)]
            blocks.extend(dyn_idx[k:k+dyn_block_size] for k in range(0,len(dyn_idx),dyn_block_size))
        else:
            blocks=[list(range(b,min(b+block_size,len(meshes)))) for b in range(0,len(meshes),block_size)]
        live.retained_blocks=blocks
    blocks_id=id(blocks)
    dirty=(set(live.changed_meshes) if changed else set())|drawing_dirty
    dirty.update(inc_removed)  # Reused ranges must not retain a removed mesh's edges.
    # Style refresh can replace pass dictionaries while retaining the same
    # geometry signature. Those fresh passes have no native range/cache map.
    reuse=(partial and (changed or bool(drawing_dirty) or flushing) and not rebuilt and not graph_dirty and not preset_motion and geometry_style_key==_geometry_style_key
           and all(p.get('_blocks_id')==blocks_id and all(k in p for k in ('edge_cache','edge_ranges','edge_counts','deferred_cache')) for p in _passes if p['styles']))
    # A camera-only worker result uses the same immutable inputs and pass order.
    # Surface strokes also carry transient neighbor data and use normal replay.
    cached_passes = (_passes if preset_motion and not (rebuilt or changed or graph_dirty or drawing_dirty)
                     and key[:-1] == _key[:-1] and navigation.ready_for(key)
                     and not getattr(live, '_has_surface_strokes', False) else None)
    previous_deferred = _deferred_entries
    navigation.begin(key,_passes)
    _library.rt_begin();total=0;edge_total=0;cross_total=0;batch_count=0;pass_reports=[]
    reused_meshes=rebuilt_meshes=0
    _deferred_entries=[]
    def submit(points,parameters,styles,owners,vertices=None,flags=None,outline_eligible=None,map_uv=None):
        global _profile_payload,_surface_neighbor_payload,_fixed_profile_payload,_map_uv_payload
        nonlocal total,batch_count
        if map_uv is not None:
            points,parameters,owners,vertices,flags,outline_eligible,preset_u,map_uv=preview_maps.expand_presets(points,parameters,owners,styles,preset_camera,vertices,flags,outline_eligible,map_uv,_fixed_profile_payload,_preview_preset_active)
        elif preset_camera is not None:
            points,parameters,owners,vertices,flags,outline_eligible,preset_u=navigation.expansion(_expand_presets,(points,parameters,owners,styles,preset_camera,vertices,flags,outline_eligible),_fixed_profile_payload)
        else:
            preset_u=None
        if not len(owners):
            return
        if len(styles)==1:
            unique=(0,)
        else:
            o_min=int(owners.min());o_max=int(owners.max())
            unique=(o_min,) if o_min==o_max else np.unique(owners)
        style_colors=item.get('_cached_colors')
        style_widths=item.get('_cached_widths')
        style_prof_flags=item.get('_cached_prof_flags')
        for owner in unique:
            oi=int(owner)
            style=styles[oi]
            if len(unique)==1:
                p=points if (points.flags.c_contiguous and points.dtype==np.float64) else np.ascontiguousarray(points,np.float64)
                q=parameters if (parameters.flags.c_contiguous and parameters.dtype==np.float32) else np.ascontiguousarray(parameters,np.float32)
            else:
                selected=owners==owner
                p=np.ascontiguousarray(points[selected],np.float64)
                q=np.ascontiguousarray(parameters[selected],np.float32)
            color=style_colors[oi] if style_colors is not None else (c.c_float*3)(*style.get('line_color',[.04,.04,.07]))
            width=style_widths[oi] if style_widths is not None else _preview_width(style)
            _library.rt_style(item['retained_style_offset']+oi,width,color)
            active=style_prof_flags[oi] if style_prof_flags is not None else (not _gpu_brush(style) and bool(style.get('width_profile') or style.get('alpha_profile') or style.get('line_opacity',1.)!=1.))
            if active:
                # A single incident face is an open edge, not a silhouette.
                # Repeat its plane in this profiled batch so both GPU facing
                # and native feature keys preserve that CPU distinction.
                if outline_eligible is not None:
                    eligible=outline_eligible if len(unique)==1 else outline_eligible[selected]
                    q=q.copy();q[~eligible,1,:3]=q[~eligible,0,:3]
                ids=np.full((len(points),2),-1,np.int64) if vertices is None else vertices
                bits=np.zeros(len(points),np.int64) if flags is None else flags
                ids=ids if len(unique)==1 else ids[selected]
                bits=np.array(bits if len(unique)==1 else bits[selected],dtype=np.int64,copy=True)
                from .preview_profiles import independent_edges
                independent,ids=independent_edges(ids,bits,bool(style.get('outline',False)),trace_vertices=True)
                bits[independent]|=512
                _profile_payload=(ids,bits)
            _map_uv_payload=None if map_uv is None else (map_uv if len(unique)==1 else map_uv[selected])
            old_neighbors,old_fixed=_surface_neighbor_payload,_fixed_profile_payload
            if preset_u is not None:
                _surface_neighbor_payload=None
                _fixed_profile_payload=np.ascontiguousarray(preset_u if len(unique)==1 else preset_u[selected],np.float64) if active else None
            try:_add_bounded(p,q,item['retained_style_offset']+oi,width,color)
            finally:_profile_payload=None;_surface_neighbor_payload=old_neighbors;_fixed_profile_payload=old_fixed;_map_uv_payload=None
            total+=len(p);batch_count+=1
    _fixed_pass_ranges=[]
    deferred_count=deferred_batches=0
    t_cand_ms=0.0;t_submit_ms=0.0
    if not live.empty:
        from .surface_strokes import for_pass
        from . import viewport_alpha_gpu
        dyn_set=getattr(live,'dynamic_set',())
        has_eval=hasattr(_library,'rt_edge_positions')
        has_rigid_eval=hasattr(_library,'rt_transform_edges')
        has_crease_eval=hasattr(_library,'rt_edge_positions_crease')
        defer_nm=hasattr(_library,'rt_reuse')
        for item in _passes:
            _begin_pass()
            styles=item['styles']
            if not styles:continue
            item['_cached_colors']=[(c.c_float*3)(*s.get('line_color',[.04,.04,.07])) for s in styles]
            item['_cached_widths']=[_preview_width(s) for s in styles]
            item['_cached_prof_flags']=[not _gpu_brush(s) and bool(s.get('width_profile') or s.get('alpha_profile') or s.get('line_opacity',1.)!=1.) for s in styles]
            pass_first=_library.rt_group_count()
            deferred_first=len(_deferred_entries)
            if cached_passes is not None and 'brush_request_range' in item:
                first_request, last_request, cross_count, edge_count, report = item['brush_request_range']
                for request in navigation.requests(first_request,last_request):
                    submit(request['points'],request['parameters'],styles,request['owners'],
                           request['vertices'],request['flags'],request['outline'])
                cross_total+=cross_count;edge_total+=edge_count;pass_reports.append(report)
                offset=item['retained_style_offset']
                _fixed_pass_ranges.append((pass_first,_library.rt_group_count()-pass_first,offset))
                entries=[(data,styles,offset,mesh_id) for data,_,old_offset,mesh_id in previous_deferred if old_offset==offset]
                _deferred_entries.extend(entries)
                if entries:
                    added,draws=_draw_deferred(camera,entries)
                    deferred_count+=added;deferred_batches+=draws
                item['edge_ranges'].clear();item.pop('cross_ranges',None)
                continue
            if not reuse:item['edge_cache']={};item['edge_ranges']={};item['edge_counts']={};item['deferred_cache']={};item.pop('cross_ranges',None)
            item['_blocks_id']=blocks_id
            first_request=navigation.request_count()
            first_edge=edge_total
            intersections_on = viewport_intersections_enabled() and hasattr(live.gpu, 'intersections')
            defer_cross=(intersections_on and reuse and not flushing and not drawing_dirty
                         and _defer_intersections_active())
            cross_first=_library.rt_group_count()
            cross_total_before=total;cross_batches_before=batch_count
            if not intersections_on:
                cross_owners_count=0;report={}
                item.pop('cross_ranges',None)
                pass_reports.append(report)
                _intersections_deferred=False
            elif defer_cross:
                cross_owners_count=0;report={}
                if changed:
                    # Geometry moved during active drag/playback: omit stale old-pose intersections until stop.
                    if 'cross_ranges' in item:
                        report=item['cross_ranges'][5]
                        item.pop('cross_ranges',None)
                    pass_reports.append(report)
                elif 'cross_ranges' in item:
                    old_cf,old_cc,old_cs,old_cb,cross_owners_count,report=item['cross_ranges']
                    _library.rt_reuse(old_cf,old_cc)
                    item['cross_ranges']=(cross_first,old_cc,old_cs,old_cb,cross_owners_count,report)
                    total+=old_cs;batch_count+=old_cb
                    cross_total+=cross_owners_count;pass_reports.append(report)
                else:
                    pass_reports.append(report)
                _intersections_deferred=True
                _queue_settled_refresh()
            else:
                if hasattr(live, 'sync_gpu_vertices'):
                    live.sync_gpu_vertices()
                gpu=live.gpu;gpu.configure_face_styles(item['face_style_ids'],len(styles),item.get('selected_edges'))
                gpu.set_camera(camera) # No viewport_clip: retain ALL pages and future views.
                cross,owners,report=gpu.intersections(styles,settings.get('intersection_tolerance',1e-7))
                parameters=gpu.cross_planes.copy();parameters[:,:,3]=(parameters[:,:,3]+1)*2
                cross_points=cross.reshape(-1,2,4)[:,:,:3]
                if item.get('_route_styles'):
                    for ids,target,uv in preview_maps.cross_uv(item,live.scene,cross_points,parameters,owners,sources=getattr(gpu,'cross_sources',None)):
                        submit(cross_points[ids],parameters[ids],styles,np.full(len(ids),target,np.int32),map_uv=uv)
                else:submit(cross_points,parameters,styles,owners)
                cross_owners_count=len(owners)
                cross_total+=cross_owners_count;pass_reports.append(report)
                if partial:
                    item['cross_ranges']=(cross_first,_library.rt_group_count()-cross_first,
                                          total-cross_total_before,batch_count-cross_batches_before,
                                          cross_owners_count,report)
                _intersections_deferred=False
            if hasattr(live, 'finish_topology_precompute'):
                live.finish_topology_precompute()
            # Pre-compute retained_geometry.candidates in parallel across dirty blocks
            # when rebuilding >= 8 meshes (NumPy/C++ release GIL -> multi-core speed!).
            precomputed_candidates={}
            dirty_mesh_jobs=[]
            has_profile_style=any(s.get('width_profile') or s.get('alpha_profile') or s.get('line_opacity',1.)!=1. for s in styles)
            for block_id,block_meshes in enumerate(blocks):
                if partial and reuse and dirty.isdisjoint(block_meshes) and block_id in item['edge_ranges']:
                    continue
                for i in block_meshes:
                    mesh=meshes[i]
                    if mesh.get('_tombstone'):
                        continue
                    faces=item['face_style_ids'][i]
                    selected=item.get('selected_edges')
                    selected=None if selected is None else selected[i]
                    if not np.any(faces>=0) and not selected and not mesh.get('_gpu_alpha'):
                        continue
                    lazy_cache=partial and (cache_topology or (i in dyn_set and len(item['edge_cache'])<4096) or (reuse and (i in item['edge_cache'] or len(item['edge_cache'])<1024)))
                    cache=item['edge_cache'].setdefault(i,{}) if lazy_cache else None
                    if cache is not None:
                        if has_eval:cache['evaluate']=_evaluate_edges
                        if has_rigid_eval:cache['evaluate_rigid']=_evaluate_rigid
                        if has_crease_eval:cache['evaluate_crease']=_evaluate_crease
                    f_arg=faces
                    if mesh.get('_gpu_alpha'):
                        f_arg=np.array(faces,copy=True);f_arg[mesh['_gpu_alpha']['faces']]=-1
                    dirty_mesh_jobs.append((i,mesh,f_arg,selected,cache))
            t_c0=time.perf_counter()
            n_jobs=len(dirty_mesh_jobs)
            if n_jobs>=2 and (n_jobs>=8 or sum(len(job[1]['triangles']) for job in dirty_mesh_jobs)>=8192):
                def _run_cand_chunk(chunk):
                    out=[]
                    for idx,m,f_arg,sel,c_dict in chunk:
                        out.append((idx,retained_geometry.candidates(m,f_arg,styles,sel,cache=c_dict,defer_nonmanifold=defer_nm)))
                    return out
                pool=_get_cand_pool()
                n_chunks=min(8,n_jobs)
                chunks=[dirty_mesh_jobs[k::n_chunks] for k in range(n_chunks)]
                for batch in pool.map(_run_cand_chunk,chunks):
                    for idx,data in batch:
                        precomputed_candidates[idx]=data
            t_cand_ms+=(time.perf_counter()-t_c0)*1000.0
            t_s0=time.perf_counter()
            for block_id,block_meshes in enumerate(blocks):
                if partial:
                    _begin_pass();first=_library.rt_group_count()
                    if reuse and dirty.isdisjoint(block_meshes) and block_id in item['edge_ranges']:
                        old,count,segments=item['edge_ranges'][block_id];_library.rt_reuse(old,count)
                        item['edge_ranges'][block_id]=(first,count,segments)
                        edges,batches=item['edge_counts'][block_id]
                        total+=segments;edge_total+=edges;batch_count+=batches
                        reused_meshes+=len(block_meshes)
                        for i in block_meshes:
                            if i in item['deferred_cache']:
                                _deferred_entries.append((item['deferred_cache'][i],styles,item['retained_style_offset'],i))
                        continue
                block_total,block_edges,block_batches=total,edge_total,batch_count
                rebuilt_meshes+=len(block_meshes)
                for i in block_meshes:
                    mesh=meshes[i]
                    if mesh.get('_tombstone'):
                        continue
                    faces=item['face_style_ids'][i];selected=item.get('selected_edges')
                    selected=None if selected is None else selected[i]
                    strokes=for_pass(mesh,item) if mesh.get('_surface_strokes') else ()
                    if not np.any(faces>=0) and not selected and not strokes and not mesh.get('_gpu_alpha'):continue
                    if mesh.get('_gpu_alpha'):
                        viewport_alpha_gpu.submit(mesh,faces,styles,item['retained_style_offset'],i,_set_style,item)
                    stroke_offset=len(mesh['vertices'])
                    for stroke,owner in strokes:
                        # Native neighbor buffers exist only on surface styles.
                        if not styles[owner].get('_surface_stroke'):
                            stroke_offset += len(stroke['points'])
                            continue
                        from .surface_strokes import preview_geometry
                        pairs, neighbors = preview_geometry(stroke, cache=(
                            i in drawing_dirty and not stroke.get('_drawing_feedback')))
                        points=stroke['points'][pairs];parameters=np.zeros((len(pairs),2,4),np.float32)
                        parameters[:,:,:3]=stroke['normals'][pairs];parameters[:,:,3]=2*(i+1)
                        _surface_neighbor_payload=neighbors
                        if '_input_u' in stroke:
                            if not hasattr(_library,'rt_profile_fixed'):raise retained_geometry.UnsupportedRetained('Surface pressure requires the updated general Preview module')
                            _fixed_profile_payload=stroke['_input_u'][pairs]
                        try:
                            try:uv=preview_maps.closest_uv(mesh,points,styles[owner])
                            except (ValueError,RuntimeError) as e:preview_maps.warn(e);uv=None;owner=preview_maps.unmapped_style(item,owner)
                            submit(points,parameters,styles,np.full(len(pairs),owner,np.int32),pairs+stroke_offset,np.full(len(pairs),64,np.int64),np.zeros(len(pairs),bool),map_uv=uv)
                        finally:_fixed_profile_payload=None;_surface_neighbor_payload=None
                        stroke_offset+=len(stroke['points']);edge_total+=len(pairs)
                    if i in precomputed_candidates:
                        data=precomputed_candidates.pop(i)
                    else:
                        lazy_cache=partial and (cache_topology or (i in dyn_set and len(item['edge_cache'])<4096) or (reuse and (i in item['edge_cache'] or len(item['edge_cache'])<1024)))
                        cache=item['edge_cache'].setdefault(i,{}) if lazy_cache else None
                        if cache is not None:
                            if has_eval:cache['evaluate']=_evaluate_edges
                            if has_rigid_eval:cache['evaluate_rigid']=_evaluate_rigid
                            if has_crease_eval:cache['evaluate_crease']=_evaluate_crease
                        if mesh.get('_gpu_alpha'):
                            faces=np.array(faces,copy=True);faces[mesh['_gpu_alpha']['faces']]=-1
                        try:data=retained_geometry.candidates(mesh,faces,styles,selected,cache=cache,
                                                             defer_nonmanifold=defer_nm)
                        except retained_geometry.UnsupportedRetained as error:
                            raise retained_geometry.UnsupportedRetained(mesh['name']+': '+str(error)) from error
                    parameters=data.get('parameters')
                    if parameters is None:
                        parameters=np.zeros((len(data['owners']),2,4),np.float32)
                        parameters[:,0,:3]=data['normal0'];parameters[:,1,:3]=data['normal1']
                    parameters[:,0,3]=2*(i+1)+data['dynamic'];parameters[:,1,3]=2*(i+1)
                    vertex_ids=None
                    if has_profile_style:
                        from .gpu_topology import prepare as topology
                        top=topology(mesh);vertex_ids=np.concatenate((top['pairs'],top['diagonal_pairs']))[data['edge_ids']]
                    if item.get('_route_styles'):
                        data['parameters']=parameters
                        if vertex_ids is not None:data['vertex_ids']=vertex_ids
                        for subset,target,uv in preview_maps.route_edges(item,mesh,data):
                            q=subset['parameters']
                            q[:,0,3]=2*(i+1) if subset.get('_dynamic_zero') else 2*(i+1)+subset['dynamic']
                            submit(subset['points'],q,styles,np.full(len(q),target,np.int32),subset.get('vertex_ids'),subset['static_flags'],subset['outline_eligible'],map_uv=uv)
                    else:submit(data['points'],parameters,styles,data['owners'],vertex_ids,data['static_flags'],data['outline_eligible'])
                    edge_total+=len(data['owners'])
                    item['deferred_cache'].pop(i,None)
                    if data.get('deferred') is not None:
                        item['deferred_cache'][i]=data['deferred']
                        _deferred_entries.append((data['deferred'],styles,item['retained_style_offset'],i))
                if partial:
                    item['edge_ranges'][block_id]=(first,_library.rt_group_count()-first,total-block_total)
                    item['edge_counts'][block_id]=(edge_total-block_edges,batch_count-block_batches)
            t_submit_ms+=(time.perf_counter()-t_s0)*1000.0
            item['brush_request_range']=(first_request,navigation.request_count(),cross_owners_count,edge_total-first_edge,report)
            offset=item['retained_style_offset']
            _fixed_pass_ranges.append((pass_first,_library.rt_group_count()-pass_first,offset))
            if len(_deferred_entries)>deferred_first:
                added,draws=_draw_deferred(camera,_deferred_entries[deferred_first:])
                deferred_count+=added;deferred_batches+=draws
    _fixed_segments=total;_fixed_batches=batch_count
    if not live.empty and not cache_topology:
        dyn_set=getattr(live,'dynamic_set',())
        for idx,m in enumerate(live.scene['meshes']):
            if idx not in dyn_set:
                m.pop('_gpu_topology', None)
    total+=deferred_count;batch_count+=deferred_batches;edge_total+=deferred_count
    _deferred_camera_key=camera_key
    native_groups=_library.rt_group_count();_library.rt_end()
    # Keep OpenCL pages resident within PagedGPUScene's VRAM budget so timeline/edit
    # frames avoid full disk freeze/thaw thrashing; pages are released on close/rebuild.
    _geometry_style_key=geometry_style_key
    _key=(vp._generation,vp._gpu_rebuild,vp._gpu_graph_dirty,vp._gpu_style_dirty,surface_lines.preview_revision(),_preset_token(camera_name,aspect,destination))
    navigation.end(_key,complete=not reuse)
    vp._last_report=dict(state='ready',backend='retained_gpu',segments=total,submitted_segments=total,
        edge_candidates=edge_total,intersection_segments=cross_total,batches=batch_count,
        mesh_count=len(live.scene['meshes'])-len(getattr(live,'deleted_slots',())),triangles=live._total_triangles,
        smooth_mesh_count=live._smooth_mesh_count,
        geometry_generation=vp._generation,geometry_updated=changed,reused_mesh_passes=reused_meshes,rebuilt_mesh_passes=rebuilt_meshes,update_block_size=block_size,prepare_ms=(time.perf_counter()-started)*1000,
        t_update_ms=t_update_ms,t_cand_ms=t_cand_ms,t_submit_ms=t_submit_ms,
        camera_classification='GPU shader on every frame',intersection_diagnostics=pass_reports,
        brush_detail_state='exact',brush_navigation_statistics=dict(navigation.stats),brush_map_statistics=dict(preview_maps.stats))
    if any(s.get(k,0) for item in _passes for s in item['styles'] for k in ('taper','width_variation')):
        vp._last_report['warnings']=['Taper and width variation are CPU render only; stroke profiles apply to normal preview.']
    vp._last_report.update(exceptional_edges=sum(len(d['owners']) for d,_,_,_ in _deferred_entries),
                           exceptional_visible_segments=deferred_count,retained_draw_groups=native_groups,
                           retained_group_segment_limit=MAX_RETAINED_GROUP_SEGMENTS)


def _preset_view(destination):
    from maya.api import OpenMayaUI
    try:return OpenMayaUI.M3dView.getM3dViewFromModelPanel(destination)
    except RuntimeError:return OpenMayaUI.M3dView.active3dView()

def _preset_token(camera_name,aspect,destination):
    if not any(_preview_preset_active(s) for item in (_passes or []) for s in item['styles']):return None
    view=_preset_view(destination);path=maya_scene._dag(camera_name)
    return (json.dumps(vp._camera_data(path,aspect),sort_keys=True),view.portWidth(),view.portHeight())

def _preset_camera(camera,aspect,destination):
    if not any(_preview_preset_active(s) for item in (_passes or []) for s in item['styles']):return None
    view=_preset_view(destination)
    return renderer._camera(camera,max(1,view.portWidth()),max(1,view.portHeight()))

def _expand_presets(points,parameters,owners,styles,camera,vertices,flags,outline):
    from .stroke_presets import expand,domains,variant_owner
    active=_preview_preset_active
    if camera is None or not any(active(styles[int(i)]) for i in np.unique(owners)):
        return points,parameters,owners,vertices,flags,outline,None
    if any(styles[int(i)].get('line_pattern')!=7 and (int(styles[int(i)].get('brush_preset',0)) in (1,2,3) or styles[int(i)].get('line_pattern')==1 and not styles[int(i)].get('brush_preset')) for i in np.unique(owners)):
        from .preview_brush_batch import retained as batch
        expansion_styles=[dict(s, brush_preset=0) if _gpu_brush(s) else s for s in styles]
        return batch(points,parameters,owners,expansion_styles,camera,flags,outline,_fixed_profile_payload)
    spans={}
    for owner in np.unique(owners):
        ids=np.flatnonzero(owners==owner)
        if active(styles[int(owner)]):spans.update(zip(ids,domains(points[ids],camera)))
    out=[];params=[];new_owners=[];bits=[];eligible=[];output_domains=[]
    for i,(ends,owner) in enumerate(zip(points,owners)):
        style=styles[int(owner)];chunks=expand(ends,style,camera,phase=spans[i]) if active(style) else [(ends[None],np.array([[0.,1.]]),False)]
        for pairs,t,thin in chunks:
            n=len(pairs);out.append(pairs);params.append(np.repeat(parameters[i:i+1],n,axis=0));new_owners.extend([variant_owner(style,int(owner),thin)]*n)
            bits.extend([int(flags[i]) if flags is not None else 0]*n);eligible.extend([bool(outline[i]) if outline is not None else False]*n)
            uv=t
            if _fixed_profile_payload is not None:
                a,b=_fixed_profile_payload[i];uv=a+t*(b-a)
            output_domains.append(uv)
    if not out:
        return np.empty((0,2,3)),np.empty((0,2,4),np.float32),np.empty(0,np.int32),np.empty((0,2),np.int64),np.empty(0,np.int64),np.empty(0,bool),np.empty((0,2))
    count=len(new_owners)
    return np.concatenate(out),np.concatenate(params),np.asarray(new_owners,np.int32),np.arange(count*2,dtype=np.int64).reshape(-1,2),np.asarray(bits,np.int64),np.asarray(eligible,bool),np.concatenate(output_domains)
