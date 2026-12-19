"""Brush Studio for Maya. Changes only selected Standard Surface input plugs.
Data and code are embedded in the saved scene. No run-time callbacks.
"""

from pathlib import Path
import json, re
from maya import cmds as c

VERSION = "1.0"
HERE = Path(__file__).resolve().parent
CONTROLS = {
    "Amount": (1, 0, 1),
    "BrushSize": (0.52, 0.0001, 100000.0),
    "Aspect": (2.2, 0.25, 6),
    "Rotation": (34, -360, 360),
    "DirectionJitter": (0.83, 0, 3),
    "Seed": (17, 0, 10000),
    "Dryness": (0.76, 0, 1.5),
    "Feather": (0.1, 0, 1),
    "NormalPaint": (0.99, 0, 2),
    "NormalRadius": (0.0, 0, 100000),
    "PlaneJitter": (0.13, 0, 0.85),
    "ColourJitter": (0.36, 0, 1.5),
    "Temperature": (0.47, 0, 2),
    "RoughnessPaint": (0.21, 0, 1),
    "MetalPaint": (0, -1, 1),
    "Wash": (0.51, 0, 1),
    "WashSpan": (8, 0.0001, 100000),
    "WashCentre": (0, -100000, 100000),
    "WashAngle": (0, -360, 360),
    "PaintedLight": (0, 0, 1),
    "SunYaw": (-42, -180, 180),
    "SunHeight": (48, -90, 90),
    "Edges": (0.52, 0, 1),
    "Cavities": (0.66, 0, 1),
    "MapMix": (0, 0, 1),
    "Impasto": (0.0, 0.0, 2.0),
    "Swirl": (0.0, 0.0, 2.0),
    "WetGloss": (0.0, 0.0, 1.0),
}
IMPASTO_CONTROLS = ("Impasto", "Swirl", "WetGloss")
STYLES = {
    "Gouache": dict(
        Aspect=2.25,
        Rotation=36,
        DirectionJitter=0.89,
        Dryness=0.78,
        Feather=0.11,
        NormalPaint=1.0,
        PlaneJitter=0.135,
        ColourJitter=0.36,
        Temperature=0.52,
        RoughnessPaint=0.20,
        MetalPaint=0,
        Wash=0.49,
        Edges=0.56,
        Cavities=0.65,
        Impasto=0.0,
        Swirl=0.0,
        WetGloss=0.0,
    ),
    "DryBrush": dict(
        Aspect=3.4,
        Rotation=57,
        DirectionJitter=1.25,
        Dryness=1.34,
        Feather=0.035,
        NormalPaint=1.14,
        PlaneJitter=0.185,
        ColourJitter=0.53,
        Temperature=0.74,
        RoughnessPaint=0.32,
        MetalPaint=0,
        Wash=0.62,
        Edges=0.71,
        Cavities=0.72,
        Impasto=0.0,
        Swirl=0.0,
        WetGloss=0.0,
    ),
    "SoftWash": dict(
        Aspect=1.62,
        Rotation=19,
        DirectionJitter=0.78,
        Dryness=0.28,
        Feather=0.86,
        NormalPaint=0.62,
        PlaneJitter=0.085,
        ColourJitter=0.24,
        Temperature=0.38,
        RoughnessPaint=0.11,
        MetalPaint=0,
        Wash=0.72,
        Edges=0.39,
        Cavities=0.57,
        Impasto=0.0,
        Swirl=0.0,
        WetGloss=0.0,
    ),
    "Impasto": dict(
        Aspect=2.4,
        Rotation=28,
        DirectionJitter=0.45,
        Dryness=0.05,
        Feather=0.45,
        NormalPaint=1.25,
        PlaneJitter=0.06,
        ColourJitter=0.22,
        Temperature=0.18,
        RoughnessPaint=0.08,
        MetalPaint=0,
        Wash=0.18,
        Edges=0.28,
        Cavities=0.42,
        Impasto=1.15,
        Swirl=1.05,
        WetGloss=0.92,
    ),
}
CHANNELS = {
    "baseColor": ("Pigment", "Paint"),
    "specularRoughness": ("InputRoughness", "FinishRoughness"),
    "metalness": ("InputMetalness", "FinishMetalness"),
    "normalCamera": ("InputNormal", "BrushNormal"),
}


def preset(controller, name):
    for attr, value in STYLES[name].items():
        plug = controller + "." + attr
        if not c.objExists(plug) and attr in CONTROLS:
            dv, lo, hi = CONTROLS[attr]
            c.addAttr(controller, longName=attr, at="double", dv=dv, min=lo, max=hi, keyable=True)
        if c.objExists(plug):
            c.setAttr(plug, value)


def source(plug):
    return c.connectionInfo(plug, sfd=True)


def link(a, b):
    c.connectAttr(a, b, force=True)


def node(kind, name):
    return c.shadingNode(kind, asUtility=True, name=name)


def info(n, s, v):
    c.addAttr(n, longName=s, dataType="string", hidden=True)
    c.setAttr(n + "." + s, v, type="string")


def compile_osl(name):
    from mtoa.osl import OSLSceneModel

    code = (HERE / "BrushStudio.osl").read_text(encoding="utf-8-sig")
    osl = node("aiOslShader", name)
    c.setAttr(osl + ".code", code, type="string")
    model = OSLSceneModel(code, osl)
    if not model.compileState:
        c.delete(osl)
        raise RuntimeError(str(model.compilationErrors))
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


def _controller(prefix, preset_name, sz, span, centre):
    ctrl = c.createNode("transform", name=prefix + "_CTRL", skipSelect=True)
    info(ctrl, "brushStudioVersion", VERSION)
    for name in ("tx", "ty", "tz", "rx", "ry", "rz", "sx", "sy", "sz", "v"):
        c.setAttr(ctrl + "." + name, lock=True, keyable=False, channelBox=False)
    for name, (value, lo, hi) in CONTROLS.items():
        val = {"BrushSize": sz, "WashSpan": span, "WashCentre": centre}.get(name, value)
        c.addAttr(ctrl, longName=name, at="double", dv=val, min=lo, max=hi, keyable=True)
    c.addAttr(
        ctrl,
        longName="BrushSpace",
        at="enum",
        enumName="Object (Real Scale):Object (With Scale):World",
        dv=0,
        keyable=True,
    )
    c.addAttr(
        ctrl,
        longName="Inspect",
        at="enum",
        enumName="Beauty:Object normals:Stroke ID:Gradient:Convex and concave:Mask",
        keyable=True,
    )
    preset(ctrl, preset_name)
    return ctrl


def _bind(ctrl, obj):
    if not c.objExists(ctrl + ".members"):
        c.addAttr(ctrl, ln="members", at="message", multi=True, indexMatters=False)
    c.connectAttr(obj + ".message", ctrl + ".members", nextAvailable=True)
    return obj


def owned(ctrl):
    return c.listConnections(ctrl + ".members", s=True, d=False) or []


def _utility(ctrl, kind, name):
    return _bind(ctrl, node(kind, name))


def _check_hatch(mat):
    if mat and any(
        c.objExists(n + ".hatchOriginal")
        for n in (c.listConnections(mat + ".outColor", s=False, d=True) or [])
    ):
        raise ValueError(
            "노멀 연결을 유지하려면 먼저 빗금을 제거하고, 붓결 설정 후 다시 적용하세요. " + mat
        )


def install(materials, prefix="Brush", preset="Gouache", size=0.52, span=8.0, centre=0.0, edges=True):
    c.loadPlugin("mtoa", quiet=True)
    prefix = re.sub("[^a-zA-Z0-9_]+", "_", prefix)
    if not prefix or prefix[0].isdigit():
        prefix = "Brush_" + prefix
    if isinstance(materials, str):
        materials = [materials]
    mats = list(dict.fromkeys(materials))
    if not mats:
        raise ValueError("Select an Arnold Standard Surface.")
    if preset not in STYLES or not (
        0.0001 <= size <= 1e5 and 0.0001 <= span <= 1e5 and abs(centre) <= 1e5
    ):
        raise ValueError("Invalid size, gradient or preset.")
    for mat in mats:
        if c.nodeType(mat) != "aiStandardSurface":
            raise ValueError(mat)
        if c.referenceQuery(mat, isNodeReferenced=True):
            raise ValueError("Referenced material: " + mat)
        _check_hatch(mat)
        for channel in CHANNELS:
            p = mat + "." + channel
            if c.getAttr(p, lock=True):
                raise ValueError("Locked input: " + p)
            upstream = source(p)
            if upstream and c.objExists(upstream.split(".")[0] + ".brushOwner"):
                raise ValueError("Already painted: " + mat)
            if not upstream and c.connectionInfo(p, isDestination=True):
                raise ValueError("Component connection: " + p)
    proto = compile_osl(prefix + "_OSL")
    ctrl = _controller(prefix, preset, size, span, centre)
    nodes = []
    if edges:
        radius = _utility(ctrl, "multDoubleLinear", prefix + "_Spread")
        c.setAttr(radius + ".input2", 0.66)
        link(ctrl + ".BrushSize", radius + ".input1")
        mask = []
        for i, name in enumerate(("Convex", "Concave")):
            a = _utility(ctrl, "aiCurvature", prefix + "_" + name)
            c.setAttr(a + ".output", i)
            c.setAttr(a + ".samples", 2)
            c.setAttr(a + ".multiply", 1.7)
            link(radius + ".output", a + ".radius")
            mask.append(a)
        ao = _utility(ctrl, "aiAmbientOcclusion", prefix + "_Contact")
        c.setAttr(ao + ".samples", 2)
        c.setAttr(ao + ".nearClip", 0.001)
        link(ctrl + ".BrushSize", ao + ".farClip")
    for i, mat in enumerate(mats):
        label = prefix + "_" + mat.replace(":", "_")
        osl = _bind(ctrl, c.duplicate(proto, name=label + "_Dabs")[0])
        nodes.append(osl)
        c.addAttr(osl, ln="brushOwner", at="message")
        link(mat + ".message", osl + ".brushOwner")
        for k in list(CONTROLS) + ["BrushSpace", "Inspect"]:
            if c.objExists(ctrl + "." + k) and c.objExists(osl + "." + k):
                link(ctrl + "." + k, osl + "." + k)
        if edges:
            for util, attr in zip([*mask, ao], ["EdgeMap", "CavityMap", "Contact"]):
                link(util + ".outColor", osl + "." + attr)
        # MtoA 5.4 may resolve a direct OSL multi-output -> normalCamera
        # connection to the first (albedo) output. A single-output relay
        # forces evaluation of the named vector, including negative values.
        relay = _utility(ctrl, "aiMultiply", label + "_Normal")
        c.setAttr(relay + ".input2", 1.0, 1.0, 1.0, type="float3")
        c.addAttr(osl, ln="normalRelay", at="message")
        link(relay + ".message", osl + ".normalRelay")
        original = {}
        for channel, (incoming, outgoing) in CHANNELS.items():
            plug = mat + "." + channel
            upstream = source(plug)
            if upstream:
                link(upstream, osl + "." + incoming)
            elif channel == "normalCamera":
                original[channel] = c.getAttr(plug)
            else:
                value = c.getAttr(plug)
                original[channel] = value
                if isinstance(value, list):
                    c.setAttr(osl + "." + incoming, *value[0], type="float3")
                else:
                    c.setAttr(osl + "." + incoming, value)
            if channel == "normalCamera":
                link(osl + "." + outgoing, relay + ".input1")
                link(relay + ".outColor", plug)
            else:
                link(osl + "." + outgoing, plug)
        info(osl, "savedValues", json.dumps(original))
        # Preview paths display the object normal or mask without scene lighting.
        destinations = [
            s
            for s in (c.listConnections(mat + ".outColor", s=False, d=True, p=True) or [])
            if s.endswith((".aiSurfaceShader", ".surfaceShader"))
        ]
        if destinations:
            flat = _bind(
                ctrl, c.shadingNode("aiStandardSurface", asShader=True, name=label + "_Preview")
            )
            for channel, value in [("base", 0), ("specular", 0), ("emission", 1)]:
                c.setAttr(flat + "." + channel, value)
            mix = _bind(ctrl, c.shadingNode("aiMixShader", asShader=True, name=label + "_Viewer"))
            link(osl + ".DisplayColour", flat + ".emissionColor")
            link(mat + ".outColor", mix + ".shader1")
            link(flat + ".outColor", mix + ".shader2")
            link(osl + ".PreviewWeight", mix + ".mix")
            for plug in destinations:
                link(mix + ".outColor", plug)
    c.delete(proto)
    return ctrl, nodes


def object_map(controller, absolutePath, strength=1.0):
    path = Path(absolutePath).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    ns = owned(controller)
    tex = next((n for n in ns if c.nodeType(n) == "aiImage" and c.objExists(n + ".brushMap")), None)
    if tex is None:
        tex = _utility(controller, "aiImage", "BS_ArtistNormal")
        info(tex, "brushMap", "object")
    c.setAttr(tex + ".filename", path.as_posix(), type="string")
    c.setAttr(tex + ".ignoreColorSpaceFileRules", True)
    c.setAttr(tex + ".colorSpace", "Raw", type="string")
    for n in ns:
        if c.nodeType(n) == "aiOslShader" and source(n + ".ObjectMap") != tex + ".outColor":
            link(tex + ".outColor", n + ".ObjectMap")
    c.setAttr(controller + ".MapMix", max(0.0, min(1.0, strength)))
    return tex


def remove(controller):
    if not c.objExists(controller + ".brushStudioVersion"):
        raise ValueError(controller)
    ns = owned(controller)
    for n in ns:
        if c.objExists(n + ".brushOwner"):
            _check_hatch(source(n + ".brushOwner").split(".")[0])
    for n in ns:
        if c.nodeType(n) == "aiMixShader":
            src = source(n + ".shader1")
            for dst in c.listConnections(n + ".outColor", s=False, d=True, p=True) or []:
                if src:
                    link(src, dst)
        if c.nodeType(n) != "aiOslShader":
            continue
        owner = source(n + ".brushOwner").split(".")[0]
        initial = json.loads(c.getAttr(n + ".savedValues")) if c.objExists(n + ".savedValues") else {}
        for k, (a, b) in CHANNELS.items():
            dst = owner + "." + k
            current = n + "." + b
            if k == "normalCamera" and c.objExists(n + ".normalRelay"):
                current = source(n + ".normalRelay").split(".")[0] + ".outColor"
            if not c.objExists(dst) or source(dst) != current:
                continue
            c.disconnectAttr(current, dst)
            orig = source(n + "." + a)
            if orig:
                link(orig, dst)
            else:
                if k == "normalCamera":
                    val = initial.get(k, [c.attributeQuery(k, node=owner, listDefault=True)])
                else:
                    val = initial.get(k, c.getAttr(n + "." + a))
                if isinstance(val, list):
                    c.setAttr(dst, *val[0], type=c.getAttr(dst, type=True))
                else:
                    c.setAttr(dst, val)
    c.delete(ns + [controller])


def bake_normals(controller, folder, resolution=1024):
    """Render the selected mesh in UV space, displaying the same normals as Inspect 1."""
    from tempfile import mkdtemp

    if not c.objExists(controller + ".brushStudioVersion"):
        raise ValueError(controller)
    if c.getAttr("defaultRenderGlobals.currentRenderer") != "arnold":
        raise ValueError("Arnold 렌더러를 선택하세요.")
    sel = c.ls(sl=True, long=True) or []
    shapes = c.ls(sl=True, long=True, dag=True, noIntermediate=True, type="mesh") or []
    if len(shapes) != 1:
        raise ValueError("UV가 있는 메시를 한 개만 선택하세요.")
    shape = shapes[0]
    if not c.polyEvaluate(shape, uvcoord=True):
        raise ValueError("선택한 메시의 UV가 비었습니다.")
    materials = set(owned(controller))
    groups = set(
        c.listConnections(shape + ".instObjGroups", d=True, s=False, type="shadingEngine") or []
    )
    for sg in groups:
        ai = source(sg + ".aiSurfaceShader") if c.objExists(sg + ".aiSurfaceShader") else ""
        shader = (ai or source(sg + ".surfaceShader")).split(".")[0]
        if shader not in materials or c.nodeType(shader) != "aiMixShader":
            raise ValueError("모든 면에 현재 컨트롤의 재질을 적용하세요.")
    if not groups:
        raise ValueError("재질이 있는 메시를 선택하세요.")
    plug = controller + ".Inspect"
    if not c.getAttr(plug, settable=True) or source(plug):
        raise ValueError("Inspect 속성의 잠금이나 연결을 확인하세요.")
    prev = c.getAttr(plug)
    path = Path(mkdtemp(prefix="BrushNormal_", dir=str(folder)))
    try:
        c.setAttr(plug, 1)
        c.select(shape, r=True)
        c.arnoldRenderToTexture(
            folder=path.as_posix(),
            resolution=int(resolution),
            aa_samples=2,
            extend_edges=True,
            filter="gaussian",
            filter_width=1.5,
            enable_aovs=False,
        )
    finally:
        c.setAttr(plug, prev)
        c.select(sel, r=True)
    files = [p for p in path.rglob("*.exr") if p.stat().st_size]
    if len(files) != 1:
        raise IOError("EXR 파일을 확인하세요. " + str(path))
    return files[0]
