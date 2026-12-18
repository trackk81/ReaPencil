"""World-space incident direction for Brush Studio. No callbacks or expression nodes."""

import math
from maya import cmds as c
from maya.api import OpenMaya as om


def _directional(light):
    names = c.ls(light, long=True) or []
    if len(names) != 1:
        raise ValueError("디렉셔널 라이트 하나를 선택하세요.")
    shape = names[0]
    if c.nodeType(shape) == "transform":
        children = c.listRelatives(shape, shapes=True, type="directionalLight", fullPath=True) or []
        if len(children) != 1:
            raise ValueError("디렉셔널 라이트 하나를 선택하세요.")
        shape = children[0]
    if c.nodeType(shape) != "directionalLight":
        raise ValueError("디렉셔널 라이트를 선택하세요.")
    path = om.MSelectionList().add(shape).getDagPath(0)
    return path.fullPathName() + ".worldMatrix[%d]" % path.instanceNumber()


def _relay(ctrl):
    if not c.objExists(ctrl + ".HatchDirection") or not c.objExists(ctrl + ".members"):
        return None
    src = c.connectionInfo(ctrl + ".HatchDirection", sourceFromDestination=True)
    if not src:
        return None
    node = src.split(".", 1)[0]
    members = (
        c.listConnections(ctrl + ".members", source=True, destination=False, type="vectorProduct") or []
    )
    if node in members and c.objExists(node + ".brushHatchLight"):
        return node
    return None


def current(ctrl):
    """Full path to the driving light transform or None if unbound."""
    node = _relay(ctrl)
    if not node:
        return None
    source = c.connectionInfo(node + ".matrix", sourceFromDestination=True)
    if not source:
        return None
    name, attr = source.split(".", 1)
    if c.nodeType(name) != "directionalLight" or not attr.startswith("worldMatrix["):
        return None
    instance = int(attr.split("[")[1].split("]")[0])
    obj = om.MSelectionList().add(name).getDependNode(0)
    for path in om.MDagPath.getAllPathsTo(obj):
        if path.instanceNumber() == instance:
            return path.fullPathName().rsplit("|", 1)[0]
    return None


def bind(ctrl, light):
    """Follow a directional light's +Z toward the source, including parent transforms."""
    matrix = _directional(light)
    dest = ctrl + ".HatchDirection"
    if not c.objExists(dest):
        raise ValueError("빗금이 지원되는 컨트롤을 선택하세요.")
    node = _relay(ctrl)
    if node:
        if not c.isConnected(matrix, node + ".matrix"):
            c.connectAttr(matrix, node + ".matrix", force=True)
        return current(ctrl)
    if c.connectionInfo(dest, isDestination=True) or not c.getAttr(dest, settable=True):
        raise RuntimeError("HatchDirection에 기존 연결 또는 잠금이 있습니다.")
    node = c.createNode("vectorProduct", name="BS_HatchDirection", skipSelect=True)
    try:
        c.addAttr(
            node, longName="brushHatchLight", attributeType="bool", hidden=True, defaultValue=True
        )
        c.setAttr(node + ".operation", 3)  # Vector Matrix Product omits translation.
        c.setAttr(node + ".input1", 0, 0, 1, type="float3")
        c.setAttr(node + ".normalizeOutput", True)
        c.connectAttr(matrix, node + ".matrix")
        if not c.objExists(ctrl + ".members"):
            c.addAttr(ctrl, longName="members", attributeType="message", multi=True, indexMatters=False)
        c.connectAttr(node + ".message", ctrl + ".members", nextAvailable=True)
        c.connectAttr(node + ".output", dest)
    except Exception:
        c.delete(node)
        raise
    return current(ctrl)


def unbind(ctrl):
    """Freeze the current normalized direction. Leave the light and material untouched."""
    node = _relay(ctrl)
    if not node:
        return
    dest = ctrl + ".HatchDirection"
    if c.getAttr(dest, lock=True):
        raise RuntimeError("HatchDirection 잠금을 해제하세요.")
    value = c.getAttr(dest)[0]
    magnitude = math.hypot(*value)
    value = tuple(x / magnitude for x in value) if magnitude > 1e-8 else (0.0, 1.0, 0.0)
    c.disconnectAttr(node + ".output", dest)
    c.setAttr(dest, *value, type=c.getAttr(dest, type=True))
    c.delete(node)
