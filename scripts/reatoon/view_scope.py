"""Per-panel object visibility, independent of DG visibility and final renders."""
import numpy as np
_cache={}
_dag_path_cache_key=None
_dag_path_cache=()
_known_display_sets=set()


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
    if not members:
        return np.zeros(len(names), bool)
    prefixes = {s.split('.', 1)[0].rstrip('|') for s in members}
    out = np.zeros(len(names), bool)
    for i, name in enumerate(names):
        cur = name
        while cur:
            if cur in prefixes:
                out[i] = True
                break
            pos = cur.rfind('|')
            if pos <= 0:
                break
            cur = cur[:pos]
    return out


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
            if set_name:
                _known_display_sets.add(set_name)
            members=cmds.sets(set_name,q=True) or [] if set_name else []
            resolved=cmds.ls(members,long=True) or [] if members else []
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
        cached=_cache.get(panel)
        if cached is None or cached[0]!=key:
            visible=(dag_visible & member_mask(names,members)) if isolated else dag_visible.copy()
            if not polygons:visible[:]=False
            values=np.ascontiguousarray(np.r_[1,visible],np.float32)
            lib.rt_scope(panel.encode('utf-8'),c.c_void_p(values.ctypes.data),len(values))
            vis_count=int(visible.sum())
            _cache[panel]=(key,vis_count)
        else:
            vis_count=cached[1]
        counts[panel]=dict(isolated=isolated,visible_meshes=vis_count)
    return counts


def reset():
    global _dag_path_cache_key, _dag_path_cache
    _cache.clear()
    _dag_path_cache_key=None
    _dag_path_cache=()


def is_display_set(name):
    if not name:
        return False
    if name in _known_display_sets:
        return True
    # Maya names Isolate Select sets "<modelPanel>ViewSelectedSet" (and detaches
    # viewObjects BEFORE clearing/deleting the set on un-isolate, so querying
    # isolateSelect(q=True, viewObjects=True) misses both nodeAdded and un-isolate).
    if 'ViewSelectedSet' in name:
        from maya import cmds
        if cmds.objExists(name):
            if cmds.attributeQuery('reaToonKind', node=name, exists=True) or cmds.attributeQuery('revToonGraphOwned', node=name, exists=True):
                return False
        _known_display_sets.add(name)
        return True
    from maya import cmds
    for panel in cmds.getPanel(type='modelPanel') or []:
        try:
            view_set = cmds.isolateSelect(panel,q=True,viewObjects=True)
            if view_set:
                _known_display_sets.add(view_set)
                if view_set==name:
                    return True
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
