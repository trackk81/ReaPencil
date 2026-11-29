"""Per-panel object visibility, independent of DG visibility and final renders."""
import numpy as np
_cache={}
_dag_path_cache_key=None
_dag_path_cache=()

def dag_visibility_mask(names):
    """Fast OpenMaya DAG visibility check (covers .visibility, ancestors, lodVisibility & display layers)."""
    global _dag_path_cache_key, _dag_path_cache
    from maya.api import OpenMaya as om
    sig = tuple(names)
    if _dag_path_cache_key != sig:
        paths = []
        for name in sig:
            try:
                sel = om.MSelectionList()
                sel.add(name)
                paths.append(sel.getDagPath(0))
            except RuntimeError:
                paths.append(None)
        _dag_path_cache = tuple(paths)
        _dag_path_cache_key = sig
    out = np.ones(len(sig), bool)
    for i, path in enumerate(_dag_path_cache):
        if path is None:
            out[i] = False
            continue
        try:
            if not path.isValid() or not path.isVisible():
                out[i] = False
        except RuntimeError:
            out[i] = False
    return out

def member_mask(names,members):
    prefixes={s.split('.',1)[0].rstrip('|') for s in members}
    return np.asarray([any(name==p or name.startswith(p+'|') for p in prefixes) for name in names],bool)

def panel_for_destination(destination):
    from maya import cmds
    panels=cmds.getPanel(type='modelPanel') or []
    if destination in panels:return destination
    for p in panels:
        if cmds.modelPanel(p,q=True,modelEditor=True)==destination:return p
    focused=cmds.getPanel(withFocus=True)
    return focused if focused in panels else None

def snapshots(destination=''):
    from maya import cmds
    result={}
    for panel in cmds.getPanel(type='modelPanel') or []:
        try:
            enabled=bool(cmds.isolateSelect(panel,q=True,state=True))
            set_name=cmds.isolateSelect(panel,q=True,viewObjects=True) if enabled else ''
            members=cmds.sets(set_name,q=True) or [] if set_name else []
            resolved=[]
            for member in members:
                resolved.extend(cmds.ls(member,long=True) or [])
            polygons=bool(cmds.modelEditor(panel,q=True,polymeshes=True))
            result[panel]=(enabled,polygons,tuple(sorted(resolved)))
        except RuntimeError:continue
    selected=panel_for_destination(destination)
    if destination and destination not in result and selected in result:result[destination]=result[selected]
    return result

def sync(lib,names,destination=''):
    import ctypes as c
    signature=tuple(names)
    dag_visible=dag_visibility_mask(names)
    dag_key=dag_visible.tobytes()
    states=snapshots(destination)
    states['__all__']=(False,True,())
    counts={}
    for panel,state in states.items():
        isolated,polygons,members=state
        key=(signature,dag_key,state)
        visible=None
        if _cache.get(panel)!=key:
            visible=(dag_visible & member_mask(names,members)) if isolated else dag_visible.copy()
            if not polygons:visible[:]=False
            values=np.ascontiguousarray(np.r_[1,visible],np.float32)
            lib.rt_scope(panel.encode('utf-8'),c.c_void_p(values.ctypes.data),len(values))
            _cache[panel]=key
        if visible is None:
            visible=(dag_visible & member_mask(names,members)) if isolated else dag_visible
            vis_count=int(visible.sum()) if polygons else 0
        else:
            vis_count=int(visible.sum())
        counts[panel]=dict(isolated=isolated,visible_meshes=vis_count)
    return counts

def reset():
    global _dag_path_cache_key, _dag_path_cache
    _cache.clear()
    _dag_path_cache_key=None
    _dag_path_cache=()

def is_display_set(name):
    from maya import cmds
    for panel in cmds.getPanel(type='modelPanel') or []:
        try:
            if cmds.isolateSelect(panel,q=True,viewObjects=True)==name:return True
        except RuntimeError:pass
    return False

def export_filter(destination=''):
    """Legacy backend: exclude hidden objects from both strokes and blockers."""
    from maya import cmds
    states=snapshots(destination);panel=destination if destination in states else panel_for_destination(destination)
    if panel not in states:return None
    isolated,polygons,members=states[panel]
    if not polygons:return ()
    if not isolated:return None
    names=cmds.ls(type='mesh',long=True,allPaths=True) or []
    mask=member_mask(names,members)
    return tuple(n for n,visible in zip(names,mask) if visible)
