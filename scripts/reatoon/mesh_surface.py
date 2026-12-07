"""Recognize renderable polygon surfaces without treating empty shapes as errors."""
import numpy as np
from maya import cmds
from maya.api import OpenMaya as om


def connected_shaders(path, mesh_fn=None, need_face_ids=True):
    """O(F) direct instObjGroups/objectGroups shader lookup replacing MFnMesh.getConnectedShaders().

    Maya's MFnMesh.getConnectedShaders() exhibits an O(F^2) blowup (~75s on 400K faces)
    when a mesh has uncompacted groupParts.inputComponents (e.g. after Mesh > Separate
    with Construction History ON). Reading instObjGroups[inst] and objectGroups[k]
    directly is read-only, filters empty/overwritten slots identically to Maya, and runs
    in ~1ms even on 400K-face separated meshes.
    """
    fn = mesh_fn if mesh_fn is not None else om.MFnMesh(path)
    n_poly = fn.numPolygons
    if n_poly <= 0:
        return [], (np.empty(0, dtype=np.int32) if need_face_ids else None)

    node = path.node()
    inst = path.instanceNumber()
    dep = om.MFnDependencyNode(node)
    whole_sg = None
    og_entries = []

    try:
        iog_arr = dep.findPlug('instObjGroups', False)
        existing = iog_arr.getExistingArrayAttributeIndices()
        if inst in existing:
            iog_elem = iog_arr.elementByLogicalIndex(inst)
            for dst in iog_elem.connectedTo(False, True):
                dst_node = dst.node()
                if dst_node.hasFn(om.MFn.kShadingEngine):
                    whole_sg = dst_node
                    break
            og_arr = None
            try:
                og_attr = dep.attribute('objectGroups')
                og_arr = iog_elem.child(og_attr)
            except RuntimeError:
                if iog_elem.numChildren() >= 1:
                    og_arr = iog_elem.child(0)
            if og_arr is not None:
                try:
                    cl_attr = dep.attribute('objectGrpCompList')
                except RuntimeError:
                    cl_attr = None
                n_el = og_arr.evaluateNumElements()
                for k in range(n_el):
                    og = og_arr.elementByPhysicalIndex(k)
                    sg_obj = None
                    for dst in og.connectedTo(False, True):
                        dn = dst.node()
                        if dn.hasFn(om.MFn.kShadingEngine):
                            sg_obj = dn
                            break
                    if sg_obj is not None:
                        try:
                            comp_plug = og.child(cl_attr) if cl_attr is not None else og.child(0)
                        except RuntimeError:
                            continue
                        og_entries.append((sg_obj, comp_plug))
    except RuntimeError:
        pass

    # Fast path 1: whole-mesh SG only (no SG-connected objectGroups)
    if not og_entries:
        if whole_sg is not None:
            return [whole_sg], (np.zeros(n_poly, dtype=np.int32) if need_face_ids else None)
        return [], (np.full(n_poly, -1, dtype=np.int32) if need_face_ids else None)

    # Fast path 2: engines-only query on a single objectGroup SG with no whole-mesh SG (O(1)!)
    if not need_face_ids and len(og_entries) == 1 and whole_sg is None:
        sg_obj, comp_plug = og_entries[0]
        try:
            cl_obj = comp_plug.asMObject()
            if not cl_obj.isNull() and cl_obj.hasFn(om.MFn.kComponentListData):
                fn_cl = om.MFnComponentListData(cl_obj)
                for li in range(fn_cl.length()):
                    comp = fn_cl.get(li)
                    if comp.hasFn(om.MFn.kMeshPolygonComponent) and comp.hasFn(om.MFn.kSingleIndexedComponent):
                        sc = om.MFnSingleIndexedComponent(comp)
                        if sc.isComplete or sc.elementCount > 0:
                            return [sg_obj], None
        except RuntimeError:
            pass
        return [], None

    # Full O(F) resolution matching MFnMesh.getConnectedShaders()
    face_ids = np.full(n_poly, -1, dtype=np.int32)
    engines = []
    sg_to_slot = {}

    def _get_slot(sg_obj):
        h = om.MObjectHandle(sg_obj).hashCode()
        slot = sg_to_slot.get(h)
        if slot is not None and engines[slot] == sg_obj:
            return slot
        for idx, existing_sg in enumerate(engines):
            if existing_sg == sg_obj:
                return idx
        slot = len(engines)
        engines.append(sg_obj)
        sg_to_slot[h] = slot
        return slot

    for sg_obj, comp_plug in og_entries:
        try:
            cl_obj = comp_plug.asMObject()
        except RuntimeError:
            continue
        if cl_obj.isNull() or not cl_obj.hasFn(om.MFn.kComponentListData):
            continue
        fn_cl = om.MFnComponentListData(cl_obj)
        slot = None
        for li in range(fn_cl.length()):
            comp = fn_cl.get(li)
            if comp.hasFn(om.MFn.kMeshPolygonComponent) and comp.hasFn(om.MFn.kSingleIndexedComponent):
                sc = om.MFnSingleIndexedComponent(comp)
                if sc.isComplete:
                    if slot is None:
                        slot = _get_slot(sg_obj)
                    face_ids.fill(slot)
                elif sc.elementCount > 0:
                    elems = np.asarray(sc.getElements(), dtype=np.int32)
                    valid = elems[(elems >= 0) & (elems < n_poly)]
                    if valid.size > 0:
                        if slot is None:
                            slot = _get_slot(sg_obj)
                        face_ids[valid] = slot

    if whole_sg is not None:
        unassigned = (face_ids < 0)
        if np.any(unassigned):
            slot = _get_slot(whole_sg)
            face_ids[unassigned] = slot

    if len(engines) > 1:
        used_mask = np.zeros(len(engines), dtype=bool)
        assigned = face_ids[face_ids >= 0]
        if assigned.size > 0:
            used_mask[np.unique(assigned)] = True
        if not np.all(used_mask):
            remap = np.full(len(engines), -1, dtype=np.int32)
            new_engines = []
            for old_i, keep in enumerate(used_mask):
                if keep:
                    remap[old_i] = len(new_engines)
                    new_engines.append(engines[old_i])
            if need_face_ids:
                valid_f = (face_ids >= 0)
                face_ids[valid_f] = remap[face_ids[valid_f]]
            engines = new_engines

    return engines, (face_ids if need_face_ids else None)


def mesh_function(path):
    """Return the evaluated mesh function set, or None for a zero-face shape.

    Imported empty mesh data supports MFnMesh but shader queries fail. A newly
    created empty shape has no mesh data at all, so even MFnMesh rejects it.
    Only that constructor case uses the command fallback; real lookup failures
    and failures on nonempty geometry remain visible to the caller.
    """
    try:
        fn = om.MFnMesh(path)
    except ValueError:
        if path.node().hasFn(om.MFn.kMesh) and cmds.polyEvaluate(path.fullPathName(), face=True) == 0:
            return None
        raise
    return fn if fn.numPolygons else None


def surface_input_changed(message, plug, *_):
    """Invalidate an excluded placeholder when its first mesh data is supplied."""
    flags = om.MNodeMessage.kConnectionMade | om.MNodeMessage.kConnectionBroken | om.MNodeMessage.kAttributeSet
    if message & flags and plug.partialName(useLongNames=True) in ('inMesh', 'cachedInMesh', 'outMesh'):
        from . import viewport
        viewport._scene_changed()
        viewport.request_refresh(graph_changed=True)
