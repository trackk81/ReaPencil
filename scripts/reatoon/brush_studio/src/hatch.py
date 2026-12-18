"""Directional hatching for Maya + MtoA. No scene callbacks. Inputs stay connected."""

from pathlib import Path
from maya import cmds as c
import importlib.util

HERE = Path(__file__).resolve().parent


def _module(name):
    spec = importlib.util.spec_from_file_location("_bs_" + name, str(HERE / (name + ".py")))
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


brush = _module("brush")
sun = _module("hatchlight")
src = brush.source
link = brush.link
controls = {
    "HatchAmount": (0.97, 0, 1),
    "HatchSpacing": (0.58, 0.06, 3),
    "HatchWidth": (0.216, 0.02, 0.56),
    "HatchAngle": (36.0, -180, 180),
    "CrossAngle": (-43.0, -180, 180),
    "HatchStart": (0.37, -1, 1),
    "HatchSoftness": (0.2, 0.005, 0.8),
    "CrossStart": (-0.11, -1, 1),
    "CrossAmount": (0.89, 0, 1),
    "HatchWobble": (0.9, 0, 1.5),
    "FollowNormal": (1.0, 0, 1),
    "RimWidth": (0.0, 0, 0.42),
}


def make_ctrl(mode=0):
    ctrl = c.createNode("transform", name="Shadow_CTRL" if mode else "Hatch_CTRL", skipSelect=True)
    brush.info(ctrl, "hatchVersion", "1.2")
    for attr in ["tx", "ty", "tz", "rx", "ry", "rz", "sx", "sy", "sz", "v"]:
        c.setAttr(ctrl + "." + attr, lock=True, keyable=False, channelBox=False)
    for name, (d, lo, hi) in controls.items():
        c.addAttr(ctrl, ln=name, at="double", dv=d, min=lo, max=hi, keyable=True)
    for name, choices in [
        ("HatchSpace", "Object:Camera axes:UV:Ground XZ"),
        (
            "HatchInspect",
            "Beauty:Ink on paper:Light response" + (":Cast mask:Proximity" if mode else ""),
        ),
    ]:
        c.addAttr(ctrl, ln=name, at="enum", enumName=choices, keyable=True)
    for name, axes, values in [
        ("HatchDirection", "XYZ", (-0.43836, 0.73135, 0.52244)),
        ("InkColor", "RGB", (0.009, 0.006, 0.014)),
    ]:
        c.addAttr(ctrl, ln=name, at="float3", usedAsColor=axes == "RGB", hidden=axes == "XYZ")
        for axis, val in zip(axes, values):
            c.addAttr(ctrl, ln=name + axis, at="float", parent=name, dv=val)
        c.setAttr(ctrl + "." + name, *values, type="float3")
    if mode:
        c.addAttr(
            ctrl, ln="HatchMode", at="enum", enumName="Surface:Cast only:Both", dv=mode, keyable=True
        )
        c.addAttr(ctrl, ln="CastEdge", at="enum", enumName="Light angle:Manual", dv=0, keyable=True)
        c.addAttr(ctrl, ln="CastLightAngle", at="double", hidden=True, dv=0.0)
        for k, (d, low, high) in shadow_controls.items():
            c.addAttr(ctrl, ln=k, at="double", dv=d, min=low, max=high, keyable=True)
        if mode == 1:
            c.setAttr(ctrl + ".HatchSpace", 3)
    return ctrl


shadow_controls = {
    "CastAmount": (1.0, 0.0, 1.0),
    "CastCross": (0.86, 0.0, 1.0),
    "CastNearRange": (2.0, 0.001, 100000.0),
    "CastSpread": (0.0, 0.0, 0.15),
    "CastDistance": (10000.0, 0.01, 1000000.0),
}


def cast_masks(ctrl):
    direction = brush._utility(ctrl, "aiMultiply", "Shadow_WorldDirection")
    c.setAttr(direction + ".input2", 1.0, 1.0, 1.0, type="float3")
    link(ctrl + ".HatchDirection", direction + ".input1")
    # Distant light angular diameter (degrees) -> directional AO cone spread.
    angle = brush._utility(ctrl, "multDoubleLinear", "Shadow_Angle")
    c.setAttr(angle + ".input2", 1.0 / 180.0)
    link(ctrl + ".CastLightAngle", angle + ".input1")
    edge = brush._utility(ctrl, "blendTwoAttr", "Shadow_Edge")
    link(angle + ".output", edge + ".input[0]")
    link(ctrl + ".CastSpread", edge + ".input[1]")
    link(ctrl + ".CastEdge", edge + ".attributesBlender")
    masks = {}
    for key, dist, decay in [("Blocked", "CastDistance", 0.0), ("Proximity", "CastNearRange", 1.0)]:
        ao = brush._utility(ctrl, "aiAmbientOcclusion", "Shadow_" + key)
        c.setAttr(ao + ".black", 1.0, 1.0, 1.0, type="float3")
        c.setAttr(ao + ".white", 0.0, 0.0, 0.0, type="float3")
        c.setAttr(ao + ".samples", 2 if key == "Blocked" else 1)
        c.setAttr(ao + ".nearClip", 0.0001)
        c.setAttr(ao + ".falloff", decay)
        c.setAttr(ao + ".spread", 0.0)
        if key == "Blocked":
            link(edge + ".output", ao + ".spread")
        link(ctrl + "." + dist, ao + ".farClip")
        link(direction + ".outColor", ao + ".normalCamera")
        masks[key] = ao + ".outColor"
    return masks


def bind(ctrl, light):
    result = sun.bind(ctrl, light)
    if c.objExists(ctrl + ".HatchMode"):
        shape = sun._directional(light).split(".")[0]
        if c.objExists(ctrl + ".CastLightAngle") and not c.isConnected(
            shape + ".aiAngle", ctrl + ".CastLightAngle"
        ):
            link(shape + ".aiAngle", ctrl + ".CastLightAngle")
        # MtoA tries to export direct light->OSL links as shader connections.
        # Evaluate scalar light settings on the Maya controller first.
        targets = [n for n in brush.owned(ctrl) if c.objExists(n + ".KeyShadow")]
        for source, port in [
            (shape + ".aiCastShadows", "KeyShadow"),
            (shape + ".intensity", "KeyStrength"),
            (shape + ".visibility", "KeyVisible"),
            (result + ".visibility", "KeyParentVisible"),
        ]:
            name = "Cast" + port
            relay = ctrl + "." + name
            if not c.objExists(relay):
                c.addAttr(ctrl, ln=name, at="float", hidden=True, dv=1.0)
            # MtoA follows direct pass-through plugs. Use a Maya DG math node
            # so the exporter receives a computed float instead of a light.
            driver = src(relay).split(".")[0]
            if not driver or c.nodeType(driver) != "multDoubleLinear" or driver not in brush.owned(ctrl):
                driver = brush._utility(ctrl, "multDoubleLinear", "Shadow_" + port)
                c.setAttr(driver + ".input2", 1.0)
                link(driver + ".output", relay)
            if c.objExists(source) and not c.isConnected(source, driver + ".input1"):
                link(source, driver + ".input1")
            for n in targets:
                if not c.isConnected(relay, n + "." + port):
                    link(relay, n + "." + port)
    return result


def compile_node(ctrl, name, program="BrushHatch.osl"):
    from mtoa.osl import OSLSceneModel

    code = (HERE / program).read_text(encoding="utf8")
    # Expand here so .ma files also render on machines without our include path.
    token = '#include "BrushMarks.h"'
    if token in code:
        code = code.replace(token, (HERE / "BrushMarks.h").read_text(encoding="utf8"))
    osl = brush.node("aiOslShader", name)
    c.setAttr(osl + ".code", code, type="string")
    model = OSLSceneModel(code, osl)
    if not model.compileState:
        raise RuntimeError(str(model.compilationErrors))
    if not c.objExists(osl + ".compileStatus"):
        c.addAttr(
            osl,
            ln="compileStatus",
            sn="cmpSts",
            at="enum",
            enumName="Needs (Re)Compile:Compile Success:Compile Warnings:Compile Failure",
            hidden=True,
        )
    c.setAttr(osl + ".compileStatus", 1)
    return osl


def shader(ctrl, kind, name):
    return brush._bind(ctrl, c.shadingNode(kind, asShader=True, name=name))


def emission(ctrl, name, values):
    m = shader(ctrl, "aiStandardSurface", name)
    for k, v in [("base", 0), ("specular", 0), ("emission", 1)]:
        c.setAttr(m + "." + k, v)
    c.setAttr(m + ".emissionColor", *values, type="float3")
    return m


def destinations(mat):
    out = []
    if c.nodeType(mat) != "aiStandardSurface":
        raise ValueError(mat)
    if c.referenceQuery(mat, isNodeReferenced=True):
        raise ValueError("참조 재질은 로컬 복사본으로 작업하세요.")
    for p in c.listConnections(mat + ".outColor", s=False, d=True, p=True) or []:
        n = p.split(".")[0]
        if c.objExists(n + ".hatchOriginal"):
            raise ValueError("이미 빗금이 연결되었습니다. " + mat)
        if p.endswith((".surfaceShader", ".aiSurfaceShader")) or (
            c.nodeType(n) == "aiMixShader"
            and p.endswith(".shader1")
            and src(n + ".mix").endswith(".PreviewWeight")
        ):
            if c.getAttr(p, lock=True):
                raise ValueError("잠긴 재질 연결 " + p)
            out.append(p)
    if not out:
        raise ValueError("직접 할당된 aiStandardSurface 또는 Brush Studio 재질을 선택하세요. " + mat)
    return out


def install(mats, light, unit=0.15, mode=0):
    c.loadPlugin("mtoa", quiet=True)
    mats = list(dict.fromkeys(mats))
    if not mats:
        raise ValueError("빗금을 적용할 재질이 없습니다.")
    dst = {m: destinations(m) for m in mats}
    sun._directional(light)
    ctrl = make_ctrl(mode)
    masks = cast_masks(ctrl) if mode else {}
    ink = emission(ctrl, "Hatch_Ink", (0.009, 0.006, 0.014))
    link(ctrl + ".InkColor", ink + ".emissionColor")
    paper = emission(ctrl, "Hatch_Paper", (1.0, 1.0, 1.0))
    switch = brush._utility(ctrl, "condition", "Hatch_ShowPaper")
    c.setAttr(switch + ".operation", 2)
    c.setAttr(switch + ".colorIfTrueR", 1)
    c.setAttr(switch + ".colorIfFalseR", 0)
    link(ctrl + ".HatchInspect", switch + ".firstTerm")
    proto = compile_node(ctrl, "HatchTemplate")
    for m in mats:
        label = "Hatch_" + m.replace(":", "_")
        n = brush._bind(ctrl, c.duplicate(proto, name=label + "_Lines")[0])
        for k in [*controls, "HatchDirection", "HatchSpace", "HatchInspect"]:
            link(ctrl + "." + k, n + "." + k)
        if mode:
            for port, output in masks.items():
                link(output, n + "." + port)
            for k in ["HatchMode", "CastAmount", "CastCross"]:
                link(ctrl + "." + k, n + "." + k)
        normal = src(m + ".normalCamera")
        if normal:
            link(normal, n + ".PaintedNormal")
        colour = src(m + ".baseColor").split(".")[0]
        if colour and c.objExists(colour + ".brushOwner") and c.objExists(colour + ".BrushSize"):
            upstream = src(colour + ".BrushSize")
            if upstream:
                link(upstream, n + ".BrushUnit")
            else:
                c.setAttr(n + ".BrushUnit", c.getAttr(colour + ".BrushSize"))
        else:
            c.setAttr(n + ".BrushUnit", max(0.0001, float(unit)))
        select = shader(ctrl, "aiMixShader", label + "_Page")
        c.addAttr(select, ln="hatchOriginal", at="message")
        link(m + ".message", select + ".hatchOriginal")
        link(m + ".outColor", select + ".shader1")
        link(paper + ".outColor", select + ".shader2")
        link(switch + ".outColorR", select + ".mix")
        mix = shader(ctrl, "aiMixShader", label + "_Composite")
        c.addAttr(mix, ln="hatchMaterial", at="message")
        link(m + ".message", mix + ".hatchMaterial")
        link(select + ".outColor", mix + ".shader1")
        link(ink + ".outColor", mix + ".shader2")
        link(n + ".Coverage", mix + ".mix")
        for plug in dst[m]:
            link(mix + ".outColor", plug)
    c.delete(proto)
    bind(ctrl, light)
    return ctrl


def remove(ctrl):
    if not c.objExists(ctrl + ".hatchVersion"):
        raise ValueError(ctrl)
    nodes = brush.owned(ctrl)
    for n in nodes:
        if not c.objExists(n + ".hatchMaterial"):
            continue
        m = src(n + ".hatchMaterial").split(".")[0]
        for dst in c.listConnections(n + ".outColor", s=False, d=True, p=True) or []:
            if m:
                link(m + ".outColor", dst)
    c.delete(nodes + [ctrl])