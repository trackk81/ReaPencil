"""Set-local Arnold layers for Brush Studio. Maya 2025 / MtoA.

A set owns one network node for all artist-facing values. Per material, the
clean surface remains available as a true bypass. Each switch is evaluated
by Arnold, independent of the panel and without altering the saved settings.
"""
from pathlib import Path
import importlib.util

from maya import cmds as c


def _load():
    path = Path(__file__).resolve().with_name("hatch.py")
    spec = importlib.util.spec_from_file_location("_studio_set_hatch", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hatch = _load()
brush = hatch.brush
current = hatch.sun.current
link = brush.link

TINTS = {
    "BottomTint": (.56, .68, 1.18),
    "TopTint": (1.15, 1.035, .84),
    "LightTint": (1., .78, .43),
    "CavityTint": (.35, .28, .58),
    "EdgeTint": (1., .79, .48),
}
INK = (.009, .006, .014)
PATTERNS = ["원형 망점", "빗금", "교차 빗금", "마름모", "사각 망점", "별빛", "짧은 붓선"]
_PATTERN_NAMES = "Dots:Hatch:Crosshatch:Diamond:Squares:Stars:Brush ticks"
KEYS = ("KeyShadow", "KeyStrength", "KeyVisible", "KeyParentVisible")


def _vector(ctrl, name, values, color=True):
    c.addAttr(ctrl, ln=name, at="float3", usedAsColor=color, hidden=not color)
    for axis, v in zip("RGB" if color else "XYZ", values):
        c.addAttr(ctrl, ln=name + axis, at="float", parent=name, dv=v)
    c.setAttr(ctrl + "." + name, *values, type="float3")


def setup(ctrl):
    """Add the public controls. Create expensive shader nodes on first use."""
    c.loadPlugin("mtoa", quiet=True)
    if not c.objExists(ctrl + ".members"):
        c.addAttr(ctrl, ln="members", at="message", multi=True, indexMatters=False)

    def number(name, data):
        val, lo, hi = data
        c.addAttr(ctrl, ln=name, at="double", dv=val, min=lo, max=hi, keyable=True)

    def menu(name, items, default=0):
        c.addAttr(ctrl, ln=name, at="enum", enumName=items, dv=default, keyable=True)

    for name in ("BrushEnabled", "HatchEnabled", "ShadowEnabled"):
        c.addAttr(ctrl, ln=name, at="bool", dv=False, keyable=True)
    for name, data in brush.CONTROLS.items():
        number(name, data)
    for name, values in TINTS.items():
        _vector(ctrl, name, values)
    menu("BrushSpace", "Object (Real Scale):Object (With Scale):World", 0)
    menu("Inspect", "Beauty:Object normals:Stroke ID:Gradient:Convex and concave:Mask")
    brush.preset(ctrl, "Gouache")
    _vector(ctrl, "HatchDirection", (-.43836, .73135, .52244), color=False)
    for prefix in ("", "Shadow"):
        for name, data in hatch.controls.items():
            number(prefix + name, data)
        _vector(ctrl, prefix + "InkColor", INK)
        menu(prefix + "HatchSpace", "Object:Camera axes:UV:Ground XZ", 3 if prefix else 0)
        menu(prefix + "HatchInspect",
             "Beauty:Ink on paper:Light response" + (":Cast mask:Proximity" if prefix else ""))
    number("HatchUnit", (.15, .0001, 100000.))
    number("ShadowUnit", (.16, .0001, 100000.))
    for name, data in hatch.shadow_controls.items():
        number(name, data)
    menu("CastEdge", "Light angle:Manual")
    c.addAttr(ctrl, ln="CastLightAngle", at="double", hidden=True, dv=0.)
    # hatch.bind handles the Maya light's visibility, intensity and angular diameter.
    c.addAttr(ctrl, ln="HatchMode", at="long", hidden=True, dv=1)
    return ctrl


def _save(ctrl, tag, node):
    name = "bsGraph" + tag
    if not c.objExists(ctrl + "." + name):
        c.addAttr(ctrl, ln=name, at="message", hidden=True)
    link(node + ".message", ctrl + "." + name)
    return node


def _lookup(ctrl, tag):
    plug = ctrl + ".bsGraph" + tag
    return brush.source(plug).split(".")[0] if c.objExists(plug) else ""


def bind(ctrl, light):
    return hatch.bind(ctrl, light)


def freeze(ctrl):
    """Hold the light and mask settings together at their evaluated values."""
    hatch.sun.unbind(ctrl)
    for name in ["CastLightAngle"] + ["Cast" + k for k in KEYS]:
        plug = ctrl + "." + name
        if not c.objExists(plug):
            continue
        src = brush.source(plug)
        if src and src.split(".")[0] in brush.owned(ctrl) and name != "CastLightAngle":
            plug = src.split(".")[0] + ".input1"
            src = brush.source(plug)
        if src:
            val = c.getAttr(plug)
            c.disconnectAttr(src, plug)
            c.setAttr(plug, val)


def object_map(ctrl, path):
    """Raw object-space RGB normal. All materials in a set share the map."""
    filename = Path(path).expanduser().resolve()
    if not filename.is_file():
        raise FileNotFoundError(filename)
    tex = _lookup(ctrl, "NormalMap")
    if not tex:
        tex = _save(ctrl, "NormalMap", brush._utility(ctrl, "aiImage", "BS_ObjectNormal"))
        brush.info(tex, "brushMap", "object")
        c.setAttr(tex + ".ignoreColorSpaceFileRules", True)
        c.setAttr(tex + ".colorSpace", "Raw", type="string")
        # Every paint node, including future ones, receives this set's map.
        for node in c.listConnections(ctrl + ".MapMix", s=False, d=True, type="aiOslShader") or []:
            link(tex + ".outColor", node + ".ObjectMap")
    c.setAttr(tex + ".filename", filename.as_posix(), type="string")
    c.setAttr(ctrl + ".MapMix", 1.)
    return tex


def _lines(ctrl, osl, shadow):
    prefix = "Shadow" if shadow else ""
    for name in [*hatch.controls, "HatchSpace", "HatchInspect"]:
        link(ctrl + "." + prefix + name, osl + "." + name)
    link(ctrl + ".HatchDirection", osl + ".HatchDirection")
    link(ctrl + (".ShadowUnit" if shadow else ".HatchUnit"), osl + ".BrushUnit")
    c.setAttr(osl + ".HatchMode", int(shadow))
    selector = ctrl + (".ShadowPattern" if shadow else ".HatchPattern")
    if c.objExists(selector) and c.objExists(osl + ".Pattern"):
        link(selector, osl + ".Pattern")


def _shared(ctrl):
    """Cache shared AO, ink and projection networks once per set."""
    if _lookup(ctrl, "Dabs"):
        return
    radius = brush._utility(ctrl, "multDoubleLinear", "BS_Radius")
    c.setAttr(radius + ".input2", .66)
    link(ctrl + ".BrushSize", radius + ".input1")
    for i, tag in enumerate(("EdgeMap", "CavityMap")):
        node = _save(ctrl, tag, brush._utility(ctrl, "aiCurvature", "BS_" + tag))
        c.setAttr(node + ".output", i)
        c.setAttr(node + ".samples", 2)
        c.setAttr(node + ".multiply", 1.7)
        link(radius + ".output", node + ".radius")
    ao = _save(ctrl, "Contact", brush._utility(ctrl, "aiAmbientOcclusion", "BS_Contact"))
    c.setAttr(ao + ".samples", 2)
    c.setAttr(ao + ".nearClip", .001)
    link(ctrl + ".BrushSize", ao + ".farClip")
    amount = _save(ctrl, "Amount", brush._utility(ctrl, "multDoubleLinear", "BS_Amount"))
    link(ctrl + ".Amount", amount + ".input1")
    link(ctrl + ".BrushEnabled", amount + ".input2")
    _save(ctrl, "Paper", hatch.emission(ctrl, "BS_Paper", (1., 1., 1.)))
    for prefix in ("", "Shadow"):
        ink = _save(ctrl, prefix + "Ink", hatch.emission(ctrl, "BS_" + prefix + "Ink", INK))
        link(ctrl + "." + prefix + "InkColor", ink + ".emissionColor")
        white = brush._utility(ctrl, "condition", "BS_" + prefix + "Paper")
        _save(ctrl, prefix + "Show", white)
        c.setAttr(white + ".operation", 2)
        c.setAttr(white + ".colorIfTrueR", 1)
        c.setAttr(white + ".colorIfFalseR", 0)
        link(ctrl + "." + prefix + "HatchInspect", white + ".firstTerm")

    # Cast-only ink depends on the receiver position and light, not its pigment.
    cast = brush._bind(ctrl, hatch.compile_node(ctrl, "BS_Cast"))
    _save(ctrl, "Cast", cast)
    _lines(ctrl, cast, True)
    for name, output in hatch.cast_masks(ctrl).items():
        link(output, cast + "." + name)
    for name in ("CastAmount", "CastCross"):
        link(ctrl + "." + name, cast + "." + name)
    for key in KEYS:
        if c.objExists(ctrl + ".Cast" + key):
            link(ctrl + ".Cast" + key, cast + "." + key)
    # Compile once per set, then duplicate the ports for each material.
    _save(ctrl, "Dabs", brush._bind(ctrl, brush.compile_osl("BS_PaintTemplate")))


def _mix(owner, label, first, second, factor):
    node = hatch.shader(owner, "aiMixShader", label)
    link(first + ".outColor", node + ".shader1")
    link(second + ".outColor", node + ".shader2")
    link(factor, node + ".mix")
    return node


_COMPOSITE_SLOTS = {
    "aiLayerShader": tuple("input%d" % i for i in range(1, 9)),
    "aiMixShader": ("shader1", "shader2"),
    "aiTwoSided": ("front", "back"),
    "aiSwitch": tuple("input%d" % i for i in range(20)),
    "aiRaySwitch": ("camera", "shadow", "diffuseReflection", "diffuseTransmission",
                    "specularReflection", "specularTransmission", "volume"),
    "aiPassthrough": ("passthrough",),
    "aiWriteColor": ("beauty",),
    "aiWriteFloat": ("beauty",),
    "aiWriteInt": ("beauty",),
    "aiWriteVector": ("beauty",),
    "aiWriteRgba": ("beauty",),
}


def _paint_channels(node, unlit=False):
    nt = c.nodeType(node)
    if nt == "aiStandardSurface":
        return (
            ("emissionColor" if unlit else "baseColor", "Pigment", "Paint"),
            ("normalCamera", "InputNormal", "BrushNormal"),
            ("specularRoughness", "InputRoughness", "FinishRoughness"),
            ("metalness", "InputMetalness", "FinishMetalness"),
        )
    if nt in ("aiMatte", "aiFlat"):
        return (("color", "Pigment", "Paint"),)
    if nt in ("aiToon", "aiCarPaint"):
        return (
            ("baseColor", "Pigment", "Paint"),
            ("normalCamera", "InputNormal", "BrushNormal"),
            ("specularRoughness", "InputRoughness", "FinishRoughness"),
        )
    if nt == "aiStandardHair":
        return (("baseColor", "Pigment", "Paint"),)
    if nt == "aiWireframe":
        return (("fillColor", "Pigment", "Paint"),)
    if nt == "aiShadowMatte":
        return (
            ("backgroundColor", "Pigment", "Paint"),
            ("specularRoughness", "InputRoughness", "FinishRoughness"),
        )
    return ()


def _opacity_source_node(mat, depth=0):
    if not mat or not c.objExists(mat) or depth > 4:
        return None
    if c.attributeQuery("opacity", node=mat, exists=True):
        return mat
    nt = c.nodeType(mat)
    for attr in {"aiPassthrough": ("passthrough",), "aiRaySwitch": ("camera",),
                 "aiWriteColor": ("beauty",), "aiWriteFloat": ("beauty",),
                 "aiWriteInt": ("beauty",), "aiWriteVector": ("beauty",),
                 "aiWriteRgba": ("beauty",)}.get(nt, ()):
        src = brush.source(mat + "." + attr)
        if src:
            found = _opacity_source_node(src.split(".", 1)[0], depth + 1)
            if found:
                return found
    return None


def _layer_surfaces(ctrl, owner, mat, view):
    """Give every shading branch the same cutout as the clean material.

    Full-opacity materials can reuse the set's inks and paper. Never edit
    those shared nodes when just one mesh has a decal, mask or opacity ramp.
    """
    layers = {tag: _lookup(ctrl, tag) for tag in ("Paper", "Ink", "ShadowInk")}
    op_node = _opacity_source_node(mat)
    if not op_node:
        return layers
    plug = op_node + ".opacity"
    source = brush.source(plug)
    if source:
        channels = ()
    else:
        values = c.getAttr(plug)[0]
        channels = [(key, brush.source(op_node + "." + key)) for key in
                    c.attributeQuery("opacity", node=op_node, listChildren=True) or []]
        if not any(path for _, path in channels) and all(v == 1. for v in values):
            return layers
    for tag, node in layers.items():
        copy = c.duplicate(node, name="BS_Cutout" + tag, inputConnections=True)[0]
        layers[tag] = brush._bind(owner, copy)
    for node in [view, *layers.values()]:
        if source:
            link(source, node + ".opacity")
        else:
            c.setAttr(node + ".opacity", *values, type="float3")
            for key, path in channels:
                if path:
                    link(path, node + "." + key)
    return layers


def _ink(ctrl, owner, base, lines, prefix, layers):
    label = "BS_" + (prefix or "Hatch")
    page = _mix(owner, label + "Paper", base, layers["Paper"],
                _lookup(ctrl, prefix + "Show") + ".outColorR")
    art = _mix(owner, label + "Composite", page, layers[prefix + "Ink"],
               lines + ".Coverage")
    return _mix(owner, label + "Switch", base, art,
                ctrl + "." + (prefix or "Hatch") + "Enabled")


def _feed(paint, osl, channel, incoming):
    plug = paint + "." + channel
    dest = osl + "." + incoming
    source = brush.source(plug)
    if source:
        link(source, dest)
        return
    if channel != "normalCamera":
        val = c.getAttr(plug)
        if isinstance(val, list):
            c.setAttr(dest, *val[0], type="float3")
        else:
            c.setAttr(dest, val)
    # Preserve component-level upstream connections on color/vector inputs.
    if channel in ("normalCamera", "baseColor", "emissionColor", "color", "fillColor", "backgroundColor"):
        inputs = c.attributeQuery(channel, node=paint, listChildren=True) or []
        outputs = c.attributeQuery(incoming, node=osl, listChildren=True) or []
        for a, b in zip(inputs, outputs):
            source = brush.source(paint + "." + a)
            if source:
                link(source, osl + "." + b)
                c.disconnectAttr(source, paint + "." + a)


def _make_dabs(ctrl, owner):
    osl = brush._bind(owner, c.duplicate(_lookup(ctrl, "Dabs"), name="BS_Dabs")[0])
    for k in [*brush.CONTROLS, *TINTS, "BrushSpace", "Inspect"]:
        if k != "Amount" and c.objExists(ctrl + "." + k) and c.objExists(osl + "." + k):
            link(ctrl + "." + k, osl + "." + k)
    # When only hatch is on, its normal must also lose the paint contribution.
    link(_lookup(ctrl, "Amount") + ".output", osl + ".Amount")
    for key in ("EdgeMap", "CavityMap", "Contact"):
        link(_lookup(ctrl, key) + ".outColor", osl + "." + key)
    tex = _lookup(ctrl, "NormalMap")
    if tex:
        link(tex + ".outColor", osl + ".ObjectMap")
    # A one-output vector relay avoids MtoA resolving a multi-output OSL
    # normal as the shader's first (color) output.
    relay = brush._utility(owner, "aiMultiply", "BS_PaintedNormal")
    c.setAttr(relay + ".input2", 1., 1., 1., type="float3")
    link(osl + ".BrushNormal", relay + ".input1")
    return osl, relay


def _paint_tree(ctrl, owner, node, unlit, created, depth=0):
    if not node or not c.objExists(node) or depth > 6:
        return node
    chans = _paint_channels(node, unlit=unlit)
    if chans:
        paint = brush._bind(owner, c.duplicate(node, name="BS_Painted", inputConnections=True)[0])
        osl, relay = _make_dabs(ctrl, owner)
        created.append((osl, relay))
        for channel, incoming, outgoing in chans:
            if not c.attributeQuery(channel, node=paint, exists=True):
                continue
            _feed(paint, osl, channel, incoming)
            output = relay + ".outColor" if channel == "normalCamera" else osl + "." + outgoing
            link(output, paint + "." + channel)
        return paint
    slots = _COMPOSITE_SLOTS.get(c.nodeType(node))
    if slots:
        paint = brush._bind(owner, c.duplicate(node, name="BS_Painted", inputConnections=True)[0])
        for attr in slots:
            if not c.objExists(paint + "." + attr):
                continue
            src = brush.source(paint + "." + attr)
            if not src:
                continue
            child = src.split(".", 1)[0]
            painted_child = _paint_tree(ctrl, owner, child, unlit=False, created=created, depth=depth + 1)
            if painted_child and painted_child != child:
                link(painted_child + ".outColor", paint + "." + attr)
        return paint
    return brush._bind(owner, c.duplicate(node, name="BS_Painted", inputConnections=True)[0])


def build(ctrl, mat, sg, slot, owner, unlit=False):
    """Compose an isolated surface (Arnold or converted Maya) in brush, hatch, cast order."""
    _shared(ctrl)
    # A separate clean branch gives an exact original when all effects are off.
    created = []
    paint = _paint_tree(ctrl, owner, mat, unlit, created)
    osl, relay = created[0] if created else _make_dabs(ctrl, owner)
    view = hatch.emission(owner, "BS_Inspect", (1., 1., 1.))
    layers = _layer_surfaces(ctrl, owner, mat, view)
    link(osl + ".DisplayColour", view + ".emissionColor")
    preview = _mix(owner, "BS_Preview", paint, view, osl + ".PreviewWeight")
    base = _mix(owner, "BS_BrushSwitch", mat, preview, ctrl + ".BrushEnabled")
    lines = brush._bind(owner, c.duplicate(_lookup(ctrl, "Cast"), name="BS_Lines")[0])
    _lines(ctrl, lines, False)
    link(relay + ".outColor", lines + ".PaintedNormal")
    ink = _ink(ctrl, owner, base, lines, "", layers)
    result = _ink(ctrl, owner, ink, _lookup(ctrl, "Cast"), "Shadow", layers)
    link(result + ".outColor", sg + "." + slot)
    return result


# HighAmount and HighSpark are separate so neither effect requires the other.
HIGHLIGHT = {
    "HighAmount": (.87, 0., 1.), "HighThreshold": (.35, 0., 1.),
    "HighFeather": (.38, .01, 1.), "HighRim": (.24, 0., 1.), "HighSides": (0., 0., 1.),
    "HighSpacing": (10., 2., 100.), "HighSize": (.32, .01, .49),
    "HighAngle": (45., -180., 180.), "HighUnit": (.045, .0001, 10000.),
    "HighNormal": (.38, 0., 1.), "HighSpark": (.97, 0., 1.),
    "HighFocus": (18., 1., 150.), "HighPitch": (5.5, 1., 15.),
    "HighLength": (.36, .06, .40), "HighHalo": (.52, 0., 1.),
}


def high_setup(ctrl):
    """Add on first activation only, including when reading a 1.3 set."""
    if c.objExists(ctrl + ".HighlightEnabled"):
        return
    c.addAttr(ctrl, ln="HighlightEnabled", at="bool", dv=False, keyable=True)
    for name,(v,lo,hi) in HIGHLIGHT.items():
        c.addAttr(ctrl, ln=name, at="double", dv=v, min=lo, max=hi, keyable=True)
    c.addAttr(ctrl, ln="HighPattern", at="enum", enumName=_PATTERN_NAMES, dv=0, keyable=True)
    _vector(ctrl, "HighColor", (1., .952, .87))
    for name, items in [("HighSpace", "Screen:Object:UV"), ("HighInspect", "Beauty:Light mask:Dots and glints")]:
        c.addAttr(ctrl, ln=name, at="enum", enumName=items, keyable=True)


def high_preset(ctrl, name):
    """Keep the artist's projection, pitch, angle, colour and other layers intact."""
    amount, spark = {"Hatch": (.92,0.), "Dots": (.87,0.), "Glints": (0.,1.), "Both": (.87,.97)}[name]
    c.setAttr(ctrl + ".HighPattern", 1 if name == "Hatch" else 0)
    c.setAttr(ctrl + ".HighAmount", amount)
    c.setAttr(ctrl + ".HighSpark", spark)
    c.setAttr(ctrl + ".HighInspect", 0)


def _high_template(ctrl):
    node = _lookup(ctrl, "HighTemplate")
    if node:
        return node
    node = hatch.compile_node(ctrl, "BS_HighlightTemplate", "BrushHighlight.osl")
    _save(ctrl, "HighTemplate", brush._bind(ctrl, node))
    # Always provide all four relays, even if the light is picked AFTER a mesh.
    for key in KEYS:
        if not c.objExists(ctrl + ".Cast" + key):
            c.addAttr(ctrl, ln="Cast" + key, at="float", hidden=True, dv=1.)
    for name in [*HIGHLIGHT, "HighPattern", "HighSpace", "HighInspect", "HatchDirection"]:
        link(ctrl + "." + name, node + "." + name)
    for key in KEYS:
        link(ctrl + ".Cast" + key, node + "." + key)
    mask = brush.source(_lookup(ctrl, "Cast") + ".Blocked")
    if not mask:
        raise RuntimeError("Hatch Shadow의 차광 마스크 연결을 확인하세요.")
    link(mask, node + ".Blocked")
    # In either inspection mode, show neutral white marks over black.
    cond = _save(ctrl, "HighView", brush._utility(ctrl, "condition", "BS_HighView"))
    c.setAttr(cond + ".operation", 2)
    link(ctrl + ".HighInspect", cond + ".firstTerm")
    c.setAttr(cond + ".colorIfTrue", 1.,1.,1.,type="float3")
    c.setAttr(cond + ".colorIfFalse", 0.,0.,0.,type="float3")
    tone = _save(ctrl, "HighTone", brush._utility(ctrl, "blendColors", "BS_HighTone"))
    c.setAttr(tone + ".color1", 1.,1.,1.,type="float3")
    link(ctrl + ".HighColor", tone + ".color2")
    link(cond + ".outColorR", tone + ".blender")
    return node


def _copy_alpha(mat, targets):
    op_node = _opacity_source_node(mat)
    if not op_node:
        return
    src = brush.source(op_node + ".opacity")
    for t in targets:
        if src:
            link(src, t + ".opacity")
            continue
        c.setAttr(t + ".opacity", *c.getAttr(op_node + ".opacity")[0], type="float3")
        for channel in c.attributeQuery("opacity", node=op_node, listChildren=True) or []:
            origin = brush.source(op_node + "." + channel)
            if origin:
                link(origin, t + "." + channel)


def add_highlight(ctrl, owner, mat, sg):
    """Append once, using message connections instead of names or selection."""
    existing = _lookup(owner, "HighSwitch")
    if existing:
        return existing
    nodes = set(brush.owned(owner))
    # Never replace an artist's override on a converted shading group.
    for slot in ("aiSurfaceShader", "surfaceShader"):
        plug = sg + "." + slot
        base = brush.source(plug).split(".")[0] if c.objExists(plug) else ""
        if base in nodes and base == _lookup(owner, "OutlineWriter"):
            plug = base + ".beauty"
            base = brush.source(plug).split(".")[0]
        if base in nodes and c.nodeType(base) == "aiMixShader" and c.isConnected(ctrl + ".ShadowEnabled", base + ".mix"):
            break
    else:
        raise RuntimeError("셋의 기존 셰이더 출력을 찾지 못했습니다. " + sg)
    normals = [brush.source(x + ".PaintedNormal") for x in nodes
               if c.nodeType(x) == "aiOslShader" and c.objExists(x + ".PaintedNormal")]
    if not any(normals):
        raise RuntimeError("브러시 노멀 연결을 찾지 못했습니다. " + sg)
    tmpl = _high_template(ctrl)
    osl = brush._bind(owner, c.duplicate(tmpl, inputConnections=True, name="BS_Highlight")[0])
    link(next(filter(bool, normals)), osl + ".PaintedNormal")
    bright = hatch.emission(owner, "BS_HighlightInk", (1.,1.,1.))
    black = hatch.emission(owner, "BS_HighlightBlack", (0.,0.,0.))
    _copy_alpha(mat, [bright, black])
    link(_lookup(ctrl, "HighTone") + ".output", bright + ".emissionColor")
    page = _mix(owner, "BS_HighlightPage", base, black, _lookup(ctrl, "HighView") + ".outColorR")
    art = _mix(owner, "BS_HighlightArt", page, bright, osl + ".Coverage")
    result = _mix(owner, "BS_HighlightSwitch", base, art, ctrl + ".HighlightEnabled")
    _save(owner, "HighSwitch", result)
    link(result + ".outColor", plug)
    return result


def _port_upgrade(old, template, owner, tag, is_high):
    """Move only Brush Studio's OSL evaluator. Preserve each material's source plugs."""
    fresh = brush._bind(owner, c.duplicate(template, name="BS_" + tag)[0])
    incoming = c.listConnections(old, s=True, d=False, connections=True, plugs=True) or []
    for dest, src in zip(incoming[::2], incoming[1::2]):
        param = dest.split(".",1)[1]
        if c.objExists(fresh + "." + param):
            link(src, fresh + "." + param)
    if not is_high:
        c.setAttr(fresh + ".HatchMode", c.getAttr(old + ".HatchMode"))
    for dst in c.listConnections(old + ".Coverage", d=True, s=False, plugs=True) or []:
        link(fresh + ".Coverage", dst)
    return fresh


def install_patterns(ctrl, owners, high):
    """Upgrade a pre-pattern set once, preserving the old cross-ink settings."""
    keys = ("HighPattern",) if high else ("HatchPattern","ShadowPattern")
    for key in keys:
        if not c.objExists(ctrl + "." + key):
            default=0
            if not high:
                amount=(".CrossAmount" if key=="HatchPattern" else ".ShadowCrossAmount")
                default=2 if c.getAttr(ctrl + amount)>0. else 1
            c.addAttr(ctrl,ln=key,at="enum",enumName=_PATTERN_NAMES,dv=default,keyable=True)
    if not high and _lookup(ctrl, "UnifiedStrokes"):
        link(ctrl + ".ShadowPattern", _lookup(ctrl, "UnifiedStrokes") + ".Pattern")
    tag = "HighTemplate" if high else "Cast"
    shared = _lookup(ctrl,tag)
    if not shared:
        return
    port = ".HighPattern" if high else ".Pattern"
    old_nodes = []
    if not c.objExists(shared + port):
        program = "BrushHighlight.osl" if high else "BrushHatch.osl"
        template = hatch.compile_node(ctrl,"BS_Migrate",program)
        old_nodes.extend([shared,template])
        shared = _save(ctrl,tag,_port_upgrade(shared,template,ctrl,tag,high))
    link(ctrl + (".HighPattern" if high else ".ShadowPattern"), shared + port)
    # Only surface hatching and highlights have a separate per-material normal.
    for owner in owners:
        for node in list(brush.owned(owner)):
            if c.nodeType(node)!="aiOslShader" or not c.objExists(node+".PaintedNormal"):
                continue
            if c.objExists(node + ".HighSpace")!=high:
                continue
            if not c.objExists(node + port):
                old_nodes.append(node)
                node = _port_upgrade(node,shared,owner,"Highlight" if high else "Lines",high)
            link(ctrl + (".HighPattern" if high else ".HatchPattern"), node + port)
    if old_nodes:
        c.delete(old_nodes)


def _upgrade_dabs_node(old, template, owner, ctrl):
    """Replace an older BrushStudio OSL evaluator while preserving every material plug."""
    fresh = brush._bind(owner, c.duplicate(template, name="BS_Dabs")[0])
    for attr in ("Pigment", "InputRoughness", "InputMetalness", "InputNormal"):
        src_plug = old + "." + attr
        dst_plug = fresh + "." + attr
        if c.objExists(src_plug) and c.objExists(dst_plug) and not brush.source(src_plug):
            val = c.getAttr(src_plug)
            if isinstance(val, list):
                c.setAttr(dst_plug, *val[0], type="float3")
            else:
                c.setAttr(dst_plug, val)
    incoming = c.listConnections(old, s=True, d=False, connections=True, plugs=True) or []
    for dest, src in zip(incoming[::2], incoming[1::2]):
        param = dest.split(".", 1)[1]
        if c.objExists(fresh + "." + param):
            link(src, fresh + "." + param)
    outgoing = c.listConnections(old, s=False, d=True, connections=True, plugs=True) or []
    for src, dst in zip(outgoing[::2], outgoing[1::2]):
        param = src.split(".", 1)[1]
        if param == "message":
            continue
        if c.objExists(fresh + "." + param):
            link(fresh + "." + param, dst)
    for key in (*brush.IMPASTO_CONTROLS, "BrushSpace"):
        if c.objExists(ctrl + "." + key) and c.objExists(fresh + "." + key):
            link(ctrl + "." + key, fresh + "." + key)
    return fresh


def install_impasto(ctrl, owners):
    """Lazily upgrade a pre-Impasto / pre-BrushSpace set in older scenes."""
    for key in brush.IMPASTO_CONTROLS:
        if not c.objExists(ctrl + "." + key):
            val, lo, hi = brush.CONTROLS[key]
            c.addAttr(ctrl, ln=key, at="double", dv=val, min=lo, max=hi, keyable=True)
    if not c.objExists(ctrl + ".BrushSpace"):
        # Legacy sets defaulted to raw Object space (1) before Real-Scale Object (0) was added.
        c.addAttr(
            ctrl,
            ln="BrushSpace",
            at="enum",
            enumName="Object (Real Scale):Object (With Scale):World",
            dv=1,
            keyable=True,
        )
    shared = _lookup(ctrl, "Dabs")
    if not shared:
        return
    old_nodes = []
    if not c.objExists(shared + ".Impasto") or not c.objExists(shared + ".BrushSpace"):
        old_nodes.append(shared)
        shared = _save(ctrl, "Dabs", brush._bind(ctrl, brush.compile_osl("BS_PaintTemplate")))
    for owner in owners:
        for node in list(brush.owned(owner)):
            if c.nodeType(node) != "aiOslShader" or not c.objExists(node + ".Pigment"):
                continue
            if not c.objExists(node + ".Impasto") or not c.objExists(node + ".BrushSpace"):
                old_nodes.append(node)
                node = _upgrade_dabs_node(node, shared, owner, ctrl)
            else:
                for key in (*brush.IMPASTO_CONTROLS, "BrushSpace"):
                    if not c.isConnected(ctrl + "." + key, node + "." + key):
                        link(ctrl + "." + key, node + "." + key)
    if old_nodes:
        c.delete(old_nodes)


# Pencil is installed lazily, including on sets saved before 1.7. Keep the
# existing cast evaluator intact so user patterns and line animation survive.
PENCIL_COLOR = (.018, .036, .056)
PENCIL = {
    "PencilAmount": (1., 0., 1.),
    "PencilRoughEdge": (.89, 0., 1.),
    "PencilTooth": (.80, 0., 1.),
    "PencilGrainScale": (1.22, .1, 100000.),
    "PencilBrushAngle": (0., -180., 180.),
    "PencilInkDensity": (.82, 0., 1.),
    "PencilEdgeSpread": (.218, .01, .65),
    "PencilEdgeInk": (.92, 0., 1.),
}


def pencil_setup(ctrl):
    for name, value in (("PencilEnabled", False), ("PencilHatch", True)):
        c.addAttr(ctrl, ln=name, at="bool", dv=value, keyable=True)
    for name, (v, low, high) in PENCIL.items():
        c.addAttr(ctrl, ln=name, at="double", dv=v, min=low, max=high, keyable=True)
    c.addAttr(ctrl, ln="PencilSpace", at="enum", keyable=True,
              enumName="Object:Camera axes:UV:Ground XZ")
    _vector(ctrl, "PencilColor", PENCIL_COLOR)


def pencil_preset(ctrl, name):
    # Leave the artist's scale, angle, projection, colour and hatch unchanged.
    values = {
        "Soft": (.79, .42, .45, .58, .15, .33),
        "Pencil": (1., .89, .80, .82, .218, .92),
        "Dry": (1., 1., 1., .93, .34, .99),
    }[name]
    for key, val in zip(("Amount", "RoughEdge", "Tooth", "InkDensity", "EdgeSpread", "EdgeInk"), values):
        c.setAttr(ctrl + ".Pencil" + key, val)


def _pencil_mask(ctrl):
    """One additional directional cone and one curvature map per set."""
    mask = _lookup(ctrl, "PencilMask")
    if mask:
        return mask
    blocked = brush.source(_lookup(ctrl, "Cast") + ".Blocked")
    direction = brush.source(blocked.split(".")[0] + ".normalCamera") if blocked else ""
    if not direction:
        raise RuntimeError("Hatch Shadow의 라이트 방향과 차광 마스크 연결을 확인하세요.")
    mask = brush._bind(ctrl, hatch.compile_node(ctrl, "BS_PencilMask", "BrushPencil.osl"))
    for key in KEYS:
        if not c.objExists(ctrl + ".Cast" + key):
            c.addAttr(ctrl, ln="Cast" + key, at="float", hidden=True, dv=1.)
        link(ctrl + ".Cast" + key, mask + "." + key)
    for key in [*PENCIL, "PencilSpace", "HatchDirection"]:
        if key != "PencilEdgeSpread":
            link(ctrl + "." + key, mask + "." + key)
    link(blocked, mask + ".Blocked")

    feather = brush._utility(ctrl, "aiAmbientOcclusion", "BS_PencilFeather")
    c.setAttr(feather + ".black", 1., 1., 1., type="float3")
    c.setAttr(feather + ".white", 0., 0., 0., type="float3")
    c.setAttr(feather + ".nearClip", .0001)
    c.setAttr(feather + ".samples", 6)
    link(direction, feather + ".normalCamera")
    link(ctrl + ".CastDistance", feather + ".farClip")
    link(ctrl + ".PencilEdgeSpread", feather + ".spread")
    link(feather + ".outColor", mask + ".Penumbra")

    radius = brush._utility(ctrl, "multDoubleLinear", "BS_PencilRadius")
    c.setAttr(radius + ".input2", .059 / 1.22)
    link(ctrl + ".PencilGrainScale", radius + ".input1")
    lip = brush._utility(ctrl, "aiCurvature", "BS_PencilEdge")
    c.setAttr(lip + ".output", 0)
    c.setAttr(lip + ".samples", 5)
    c.setAttr(lip + ".multiply", 1.46)
    link(radius + ".output", lip + ".radius")
    link(lip + ".outColor", mask + ".Lip")

    # Light response, cast and proximity inspection must show the raw masks.
    gate = _save(ctrl, "PencilGate", brush._utility(ctrl, "condition", "BS_PencilGate"))
    c.setAttr(gate + ".operation", 4)  # Less than
    c.setAttr(gate + ".secondTerm", 2)
    c.setAttr(gate + ".colorIfFalseR", 0.)
    link(ctrl + ".ShadowHatchInspect", gate + ".firstTerm")
    link(ctrl + ".PencilEnabled", gate + ".colorIfTrueR")
    return _save(ctrl, "PencilMask", mask)


def add_pencil(ctrl, owner):
    """Insert inside the existing Shadow switch, below highlight and outline."""
    installed = _lookup(owner, "PencilSwitch")
    if installed:
        return installed
    nodes = set(brush.owned(owner))
    switches = [n for n in nodes if c.nodeType(n) == "aiMixShader"
                and c.isConnected(ctrl + ".ShadowEnabled", n + ".mix")]
    if len(switches) != 1:
        raise RuntimeError("Hatch Shadow의 활성 스위치를 확인하세요. " + owner)
    dest = switches[0] + ".shader2"
    original = brush.source(dest).split(".")[0]
    if original not in nodes or c.nodeType(original) != "aiMixShader":
        raise RuntimeError("기존 그림자 출력을 유지하기 위해 설치를 중지했습니다. " + owner)
    page, ink, coverage = [brush.source(original + "." + p) for p in ("shader1", "shader2", "mix")]
    if not page or not ink or coverage != _lookup(ctrl, "Cast") + ".Coverage":
        raise RuntimeError("Hatch Shadow의 원본 빗금 연결을 확인하세요. " + owner)
    mask = _pencil_mask(ctrl)
    pigment = hatch.emission(owner, "BS_PencilInk", PENCIL_COLOR)
    link(ctrl + ".PencilColor", pigment + ".emissionColor")
    # Match the cutout of this material, including individual channel maps.
    _copy_alpha(ink.split(".")[0], [pigment])
    fill = _mix(owner, "BS_PencilFill", page.split(".")[0], pigment, mask + ".Coverage")
    over = _mix(owner, "BS_PencilOver", fill, ink.split(".")[0], coverage)
    style = _mix(owner, "BS_PencilStyle", fill, over, ctrl + ".PencilHatch")
    switch = _mix(owner, "BS_PencilSwitch", original, style, _lookup(ctrl, "PencilGate") + ".outColorR")
    _save(owner, "PencilSwitch", switch)
    link(switch + ".outColor", dest)
    return switch
