# -*- coding: utf-8 -*-
"""Read legacy Brush Studio assignments and isolate a clean shader for a new set."""
import importlib.util
import json
from pathlib import Path

from maya import cmds as c


_spec = importlib.util.spec_from_file_location("_setsource_light", str(Path(__file__).with_name("hatchlight.py")))
_light = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_light)

_NATIVE_ARNOLD = (
    "aiStandardSurface",
    "aiMatte",
    "aiFlat",
    "aiToon",
    "aiCarPaint",
    "aiStandardHair",
    "aiWireframe",
    "aiShadowMatte",
    "aiLayerShader",
    "aiMixShader",
    "aiTwoSided",
    "aiSwitch",
    "aiRaySwitch",
    "aiPassthrough",
    "aiWriteColor",
    "aiWriteFloat",
    "aiWriteInt",
    "aiWriteVector",
    "aiWriteRgba",
)
_SUPPORTED = _NATIVE_ARNOLD + (
    "standardSurface",
    "openPBRSurface",
    "lambert",
    "blinn",
    "phong",
    "phongE",
    "surfaceShader",
)
_CHANNELS = {
    "baseColor": ("Pigment", "Paint"),
    "color": ("Pigment", "Paint"),
    "fillColor": ("Pigment", "Paint"),
    "backgroundColor": ("Pigment", "Paint"),
    "normalCamera": ("InputNormal", "BrushNormal"),
    "specularRoughness": ("InputRoughness", "FinishRoughness"),
    "metalness": ("InputMetalness", "FinishMetalness"),
}


def _source(plug):
    return c.connectionInfo(plug, sourceFromDestination=True) if c.objExists(plug) else ""


def _node(plug):
    return _source(plug).split(".", 1)[0] or None


def _owner(osl, version):
    for ctrl in c.listConnections(osl + ".message", source=False, destination=True, type="transform") or []:
        if c.objExists(ctrl + "." + version):
            return c.ls(ctrl, long=True)[0]
    return None


def inspect(sg):
    """Follow message links and shader inputs, never names. Works with imported prefixes."""
    result = dict.fromkeys(("brush", "hatch", "shadow", "lines", "dabs", "light"))
    # If this SG is currently wrapped in-place by a Brush Studio Material layer, inspect its clean source shader.
    mat_owner = _node(sg + ".bsMatBinding")
    if mat_owner:
        orig_mat = _node(mat_owner + ".bsOrigShader")
        orig_slot = c.getAttr(mat_owner + ".bsOrigSlot") if c.objExists(mat_owner + ".bsOrigSlot") else "surfaceShader"
        if orig_mat and c.objExists(orig_mat):
            kind = c.nodeType(orig_mat)
            if kind not in _SUPPORTED:
                raise ValueError("지원하지 않는 재질입니다. " + orig_mat + " (" + kind + ")")
            result.update(slot=orig_slot, material=orig_mat, unlit=kind in ("surfaceShader", "aiMatte", "aiFlat"))
            return result
    for slot in ("aiSurfaceShader", "surfaceShader"):
        mat = _node(sg + "." + slot)
        if mat:
            break
    if not mat:
        raise ValueError("표면 재질이 연결되지 않았습니다. " + sg)
    # The 1.x brush preview can wrap either a raw surface or a hatch composite.
    if c.nodeType(mat) == "aiMixShader" and _source(mat + ".mix").endswith(".PreviewWeight"):
        preview = _node(mat + ".mix")
        if c.objExists(preview + ".brushOwner"):
            mat = _node(mat + ".shader1") or mat
    if c.nodeType(mat) == "aiMixShader" and c.objExists(mat + ".hatchMaterial"):
        lines = _node(mat + ".mix")
        ctrl = _owner(lines, "hatchVersion") if lines else None
        if not ctrl:
            raise ValueError("기존 빗금 컨트롤을 찾을 수 없습니다. " + sg)
        mode = c.getAttr(ctrl + ".HatchMode") if c.objExists(ctrl + ".HatchMode") else 0
        result.update(lines=lines, hatch=ctrl if mode != 1 else None, shadow=ctrl if mode else None,
                      light=_light.current(ctrl))
        mat = _node(mat + ".hatchMaterial") or mat
    kind = c.nodeType(mat)
    if kind not in _SUPPORTED:
        raise ValueError("지원하지 않는 재질입니다. " + mat + " (" + kind + ")")
    for key in ("baseColor", "color", "fillColor", "backgroundColor", "metalness", "specularRoughness"):
        if not c.objExists(mat + "." + key):
            continue
        osl = _node(mat + "." + key)
        if osl and c.objExists(osl + ".brushOwner") and _node(osl + ".brushOwner") == mat:
            brush = _owner(osl, "brushStudioVersion")
            if not brush:
                raise ValueError("기존 브러시 컨트롤을 찾을 수 없습니다. " + sg)
            result.update(dabs=osl, brush=brush)
            break
    result.update(slot=slot, material=mat, unlit=kind in ("surfaceShader", "aiMatte", "aiFlat"))
    return result


def _set(plug, value):
    if isinstance(value, list):
        value = value[0]
    ptype = c.getAttr(plug, type=True)
    if ptype in ("float3", "double3"):
        if not isinstance(value, (tuple, list)):
            value = (float(value), float(value), float(value))
        c.setAttr(plug, *value, type=ptype)
    else:
        if isinstance(value, (tuple, list)):
            value = sum(float(x) for x in value[:3]) / max(1, len(value[:3]))
        c.setAttr(plug, value)


def _copy(source, dest):
    incoming = _source(source)
    if incoming:
        c.connectAttr(incoming, dest, force=True)
        return
    _set(dest, c.getAttr(source))
    if c.getAttr(source, type=True) not in ("float3", "double3"):
        return
    # Preserve individual R/G/B connections as well as compound inputs.
    a, b = (c.attributeQuery(p.split(".")[1], node=p.split(".")[0], listChildren=True) or []
            for p in (source, dest))
    for left, right in zip(a, b):
        plug = _source(source.split(".")[0] + "." + left)
        if plug:
            c.connectAttr(plug, dest.split(".")[0] + "." + right, force=True)


def _unpaint(mat, dabs):
    saved = json.loads(c.getAttr(dabs + ".savedValues") or "{}") if c.objExists(dabs + ".savedValues") else {}
    normal = _node(dabs + ".normalRelay")
    for channel, (incoming, output) in _CHANNELS.items():
        dst = mat + "." + channel
        if not c.objExists(dst):
            continue
        upstream = _source(dst)
        if upstream != dabs + "." + output and not (
            channel == "normalCamera" and normal and upstream == normal + ".outColor"
        ):
            continue
        c.disconnectAttr(upstream, dst)
        if not _source(dabs + "." + incoming) and channel in saved:
            _set(dst, saved[channel])
        else:
            _copy(dabs + "." + incoming, dst)


def _standard(mat, out):
    for key in c.listAttr(mat, write=True, connectable=True) or []:
        if "." in key or "[" in key or key in ("caching", "frozen", "isHistoricallyInteresting", "nodeState"):
            continue
        if c.attributeQuery(key, node=mat, listParent=True):
            continue
        dest = key[2].lower() + key[3:] if key.startswith("ai") and len(key) > 2 else key
        target = out + "." + dest
        if not c.attributeQuery(dest, node=out, exists=True):
            continue
        if c.getAttr(target, type=True) in ("float", "double", "float3", "double3", "long", "short", "enum", "bool"):
            _copy(mat + "." + key, target)


def _has_input(plug):
    """A compound plug may have only one of its channels driven."""
    if _source(plug):
        return True
    node, attr = plug.split(".", 1)
    return any(_source(node + "." + child)
               for child in c.attributeQuery(attr, node=node, listChildren=True) or [])


def _opacity(transparency, out, utility):
    # Maya stores RGB transparency, Arnold expects RGB coverage. Feed the
    # original upstream signal to keep alpha inversions and animation intact.
    dest = out + ".opacity"
    if _has_input(transparency):
        inv = utility("reverse", "BS_Opacity")
        _copy(transparency, inv + ".input")
        c.connectAttr(inv + ".output", dest)
    else:
        _set(dest, tuple(1.0 - x for x in c.getAttr(transparency)[0]))


def _surface(mat, out, utility):
    # A Maya surfaceShader is unlit. Never route the image through diffuse.
    for key, value in (("base", 0), ("specular", 0), ("emission", 1)):
        c.setAttr(out + "." + key, value)
    _copy(mat + ".outColor", out + ".emissionColor")
    _opacity(mat + ".outTransparency", out, utility)


def _classic(mat, out, kind, utility):
    # The Maya Lambert coefficient can exceed aiStandardSurface.base's [0,1]
    # range. Keep color * diffuse by multiplying the pigment before painting.
    diffuse = mat + ".diffuse"
    color = mat + ".color"
    source = _source(diffuse)
    value = None if source else c.getAttr(diffuse)
    if source or value > 1.0:
        c.setAttr(out + ".base", 1.0)
        gain = utility("multiplyDivide", "BS_DiffuseGain")
        c.setAttr(gain + ".operation", 1)
        _copy(color, gain + ".input1")
        if source:
            for axis in "XYZ":
                c.connectAttr(source, gain + ".input2" + axis)
        else:
            c.setAttr(gain + ".input2", value, value, value, type="float3")
        c.connectAttr(gain + ".output", out + ".baseColor")
    else:
        _copy(color, out + ".baseColor")
        c.setAttr(out + ".base", max(0.0, value))
    _copy(mat + ".normalCamera", out + ".normalCamera")
    _copy(mat + ".incandescence", out + ".emissionColor")
    if _has_input(mat + ".incandescence") or any(c.getAttr(mat + ".incandescence")[0]):
        c.setAttr(out + ".emission", 1)
    if kind == "lambert":
        c.setAttr(out + ".specular", 0)
    else:
        _copy(mat + ".specularColor", out + ".specularColor")
        if kind == "blinn":
            _copy(mat + ".eccentricity", out + ".specularRoughness")
        elif kind == "phong":
            exponent = c.getAttr(mat + ".cosinePower")
            c.setAttr(out + ".specularRoughness", (2.0 / (2.0 + max(0, exponent))) ** 0.5)
        else:
            _copy(mat + ".roughness", out + ".specularRoughness")
    _opacity(mat + ".transparency", out, utility)


def _open_pbr(mat, out):
    mapping = (
        ("baseWeight", "base"),
        ("baseColor", "baseColor"),
        ("baseDiffuseRoughness", "diffuseRoughness"),
        ("baseMetalness", "metalness"),
        ("specularWeight", "specular"),
        ("specularColor", "specularColor"),
        ("specularRoughness", "specularRoughness"),
        ("specularIOR", "specularIOR"),
        ("specularRoughnessAnisotropy", "specularAnisotropy"),
        ("transmissionWeight", "transmission"),
        ("transmissionColor", "transmissionColor"),
        ("transmissionDepth", "transmissionDepth"),
        ("subsurfaceWeight", "subsurface"),
        ("subsurfaceColor", "subsurfaceColor"),
        ("subsurfaceRadiusScale", "subsurfaceScale"),
        ("coatWeight", "coat"),
        ("coatColor", "coatColor"),
        ("coatRoughness", "coatRoughness"),
        ("coatIOR", "coatIOR"),
        ("fuzzWeight", "sheen"),
        ("fuzzColor", "sheenColor"),
        ("fuzzRoughness", "sheenRoughness"),
        ("emissionLuminance", "emission"),
        ("emissionColor", "emissionColor"),
        ("geometryOpacity", "opacity"),
        ("geometryNormal", "normalCamera"),
    )
    for src_attr, dst_attr in mapping:
        if c.attributeQuery(src_attr, node=mat, exists=True) and c.attributeQuery(dst_attr, node=out, exists=True):
            src_plug = mat + "." + src_attr
            dst_plug = out + "." + dst_attr
            src_t = c.getAttr(src_plug, type=True)
            dst_t = c.getAttr(dst_plug, type=True)
            incoming = _source(src_plug)
            if incoming and src_t not in ("float3", "double3") and dst_t in ("float3", "double3"):
                for child in c.attributeQuery(dst_attr, node=out, listChildren=True) or []:
                    c.connectAttr(incoming, out + "." + child, force=True)
            else:
                _copy(src_plug, dst_plug)


def clone(info, name, owner=None):
    """Clone one isolated surface. The assignment owns its conversion helpers."""
    mat = info["material"]
    kind = c.nodeType(mat)
    helpers = []

    def utility(node_type, label):
        node = c.shadingNode(node_type, asUtility=True, name=label)
        helpers.append(node)
        if owner:
            if not c.objExists(owner + ".members"):
                c.addAttr(owner, ln="members", at="message", multi=True, indexMatters=False)
            c.connectAttr(node + ".message", owner + ".members", nextAvailable=True)
        return node

    if kind in _NATIVE_ARNOLD:
        out = c.duplicate(mat, name=name, inputConnections=True)[0]
    else:
        out = c.shadingNode("aiStandardSurface", asShader=True, name=name)
    try:
        if kind in _NATIVE_ARNOLD:
            if info.get("dabs"):
                _unpaint(out, info["dabs"])
        elif kind == "standardSurface":
            _standard(mat, out)
        elif kind == "openPBRSurface":
            _open_pbr(mat, out)
        elif kind == "surfaceShader":
            _surface(mat, out, utility)
        else:
            _classic(mat, out, kind, utility)
        return out
    except Exception:
        c.delete([out, *helpers])
        raise
