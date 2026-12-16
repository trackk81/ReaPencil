"""Run with mayapy -B tests/maya_osl_materials.py (Maya 2025 + MtoA)."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]

SWATCH = """
shader ReaTestSwatch(
    color Pigment = color(0.2, 0.4, 0.8), float Weight = 0.25,
    output color Shaded = 0, output float Signal = 0, output color MapUV = 0,
    output float Alpha = 0)
{
    float amount = clamp(Weight * 2.0, 0.0, 1.0);
    Shaded = mix(Pigment, color(1, 0, 0), amount);
    Signal = amount * amount;
    MapUV = color(u, v, amount);
    Alpha = u;
}
"""

PROCEDURAL = """
shader ReaTestProcedural(color Pigment = color(0.3), output color Ink = 0)
{
    float grain = noise("perlin", u, v);
    Ink = Pigment * grain;
}
"""


def create_osl(code):
    from maya import cmds
    from mtoa.osl import OSLSceneModel

    node = cmds.createNode("aiOslShader")
    cmds.setAttr(node + ".code", code, type="string")
    model = OSLSceneModel(code, node)
    assert model.compileState, model.compilationErrors
    return node


def check():
    import numpy as np
    from maya import cmds
    cmds.loadPlugin("mtoa", quiet=True)
    import mtoa.core
    mtoa.core.createOptions()
    from reatoon import toon_viewport as tv

    # This suite verifies the CPU texture upload path, including RTX fallback.
    # Legacy CPU and Arnold texture evaluation now requires explicit opt-in.
    cmds.optionVar(intValue=('reaPencilOslBakeCompatibility', 1))
    cmds.optionVar(intValue=('reaPencilOslGpu', 0))

    def constant(node, plug, expected):
        assert cmds.objExists(node + "." + plug), plug
        rgb, pixels, sig = tv._evaluate_color_source(node, out_plug=plug)
        assert pixels is None, sig
        np.testing.assert_allclose(rgb, expected, atol=1e-6, err_msg=plug)
        return sig

    swatch = create_osl(SWATCH)
    # Distinct outputs must stay independent in one cached evaluation pass.
    with patch.object(tv, "_in_sync_eval", True), patch.object(tv, "_sync_eval_cache", {}):
        before = constant(swatch, "Shaded", (.6, .2, .4))
        constant(swatch, "Signal", (.25,) * 3)
    cmds.setAttr(swatch + ".Weight", .75)
    constant(swatch, "Shaded", (1, 0, 0))
    cmds.setAttr(swatch + ".Weight", .125)
    cmds.setAttr(swatch + ".Pigment", .1, .3, .7, type="float3")
    assert constant(swatch, "Shaded", (.325, .225, .525)) != before
    constant(swatch, "Signal", (.0625,) * 3)
    linked = create_osl(SWATCH)
    cmds.connectAttr(swatch + ".Signal", linked + ".Weight")
    constant(linked, "Signal", (.015625,) * 3)

    _, pixels, _ = tv._evaluate_color_source(swatch, out_plug="MapUV")
    h, w, channels = pixels.shape
    assert h > 1 and w > 1 and channels == 4 and pixels.dtype == np.float32
    y, x = np.indices((h, w))
    np.testing.assert_allclose(pixels[..., 0], (x + .5) / w, atol=1e-6)
    np.testing.assert_allclose(pixels[..., 1], (y + .5) / h, atol=1e-6)
    np.testing.assert_allclose(pixels[..., 2], .25)
    np.testing.assert_allclose(pixels[..., 3], 1.)
    col, mask, _ = tv._evaluate_color_source(swatch, out_plug="Alpha")
    _, alpha = tv._extract_plug_scalar(mask, col, swatch, "Alpha")
    np.testing.assert_allclose(alpha, (x + .5) / w, atol=1e-6)

    material = cmds.createNode("aiStandardSurface")
    sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
    cmds.connectAttr(material + ".outColor", sg + ".surfaceShader")
    cmds.connectAttr(swatch + ".MapUV", material + ".baseColor")
    with patch.object(tv, "_library", MagicMock()) as library:
        spec = tv.extract_shading_engine(sg)
        slot = spec["base_tex_id"]
        assert slot >= 0 and any(
            c.args[0] == slot and c.args[2:4] == (w, h)
            for c in library.rp_toon_set_texture.call_args_list
        ), spec

    # Color Balance on the sky must apply only once and keep file alpha intact.
    sky = cmds.shadingNode('file', asTexture=True)
    cmds.setAttr(sky + '.colorGain', .25, .5, .75, type='float3')
    cmds.setAttr(sky + '.colorOffset', .1, .15, .2, type='float3')
    raw = np.full((2, 2, 4), .5, dtype=np.float32)
    with patch.object(tv, '_resolve_node_tile_path', return_value='test_sky.exr'), \
            patch.object(tv, '_read_image_path_rgba', return_value=raw), \
            patch.object(tv, '_tex_cache', {}):
        _, sky_pixels, key = tv._evaluate_color_source(sky, out_plug='outColor')
        np.testing.assert_allclose(sky_pixels[0, 0], [.225, .4, .575, .5], atol=1e-6)
        np.testing.assert_array_equal(raw, .5)
        tv._tex_cache[('tex2d', key)] = (123,)
        assert tv._resident_file_texture(sky) == 123
        cmds.setAttr(sky + '.colorGain', 1., 1., 1., type='float3')
        assert tv._resident_file_texture(sky) == -1
        _, changed, new_key = tv._evaluate_color_source(sky, out_plug='outColor')
        assert key != new_key
        np.testing.assert_allclose(changed[0, 0], [.6, .65, .7, .5], atol=1e-6)

    from reatoon import osl_preview, osl_bake
    procedural = create_osl(PROCEDURAL)
    cmds.setAttr(procedural + ".Pigment", .25, .6, .45, type="float3")
    cmds.optionVar(intValue=('reaPencilOslResolution', 64))
    _, baked, _ = tv._evaluate_color_source(procedural, out_plug="Ink")
    assert baked is not None and baked.shape == (64, 64, 4)
    assert np.ptp(baked[..., 0]) > .01
    np.testing.assert_allclose(baked[..., 0]*2.4, baked[..., 1], atol=.002)
    osl_preview.clear()
    with patch.object(osl_bake, "run", side_effect=RuntimeError("expected worker failure")):
        constant(procedural, "Ink", (.25, .6, .45))
    print(f"PASS MtoA OSL parameters, named outputs, {w}x{h} UV upload, noise and worker fallback")


if __name__ == "__main__":
    # Maya keeps mayaLog open until exit on Windows. Use its own Python
    # packages and let the parent retire the temporary profile afterwards.
    if sys.argv[1:] != ["--worker"]:
        with tempfile.TemporaryDirectory(prefix="rea-osl-") as profile:
            result = subprocess.run(
                [sys.executable, "-s", "-B", str(Path(__file__).resolve()), "--worker"],
                cwd=profile, env=dict(os.environ, MAYA_APP_DIR=profile),
            )
        sys.exit(result.returncode)
    sys.path.insert(0, str(ROOT / "scripts"))
    import maya.standalone
    maya.standalone.initialize(name="python")
    try:
        check()
    finally:
        maya.standalone.uninitialize()
