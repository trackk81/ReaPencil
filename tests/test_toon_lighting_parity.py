import os
import re
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]


class ToonLightingParityContractTests(unittest.TestCase):
    def test_hlsl_toon_uses_unified_lights_linking_blockers_and_stratified_area(self):
        src = (ROOT / "scripts" / "reatoon" / "shaders" / "rtx_pathtracer.hlsl").read_text(encoding="utf-8")
        # traceToonShadowFast must accept maxDist so finite-distance area/point/spot lights do not over-occlude
        self.assertRegex(src, r"float\s+traceToonShadowFast\s*\([^)]*maxDist")
        # evalSingleToonLight must honor light linking, blockers, and per-light shadows
        m_fn = re.search(r"bool\s+evalSingleToonLight\s*\(([\s\S]*?)^\}", src, re.M)
        self.assertIsNotNone(m_fn, "evalSingleToonLight helper missing")
        fn_body = m_fn.group(1)
        self.assertIn("isLightLinked(objId, li)", fn_body)
        self.assertIn("evalLightBlockers(lt,", fn_body)
        self.assertIn("traceToonShadowFast(", fn_body)
        self.assertIn("for (uint k = 0u; k < 4u; ++k)", fn_body)
        # evalToonSurface must pass hit.objId and rng and guard deterministic early-exit on stochastic area lights
        self.assertIn("evalToonSurface(toonMat, td, hit.pos, toonN, hit.geomN, hit.uv, hit.uv1, -rayDir, hitDistFromCam, hit.objId, rng, toonStochastic)", src)
        self.assertIn("sampleWasPureToon && !toonUsedStochasticLight", src)

    def test_cpp_disk_area_light_sets_roundness(self):
        src = (ROOT / "native" / "viewport_preview_toon.cpp").read_text(encoding="utf-8")
        self.assertIn('trPlug.asString() == "disk"', src)
        self.assertIn("slot.quadRoundness = 1.0f;", src)

    def test_python_term_b_alpha_is_luminance_and_layer_shader_sync(self):
        src = (ROOT / "scripts" / "reatoon" / "toon_viewport.py").read_text(encoding="utf-8")
        # _resolve_toon_term_b must honor alphaIsLuminance via _extract_plug_scalar
        m_tb = re.search(r"def _resolve_toon_term_b\([\s\S]*?\n(?=def )", src)
        self.assertIsNotNone(m_tb)
        tb_body = m_tb.group(0)
        self.assertIn("alphaIsLuminance", tb_body)
        self.assertIn("_extract_plug_scalar", tb_body)
        self.assertIn("_upload_mask_r8_array", tb_body)
        # _collect_layered_texture must skip alpha when blendMode == 0
        m_clt = re.search(r"def _collect_layered_texture\([\s\S]*?\n(?=def )", src)
        self.assertIsNotNone(m_clt)
        self.assertIn("if bm == 0:", m_clt.group(0))
        # _extract_layer_shader must sync rtx_proj_layers shadow layer with blended shd_tid
        m_ls = re.search(r"def _extract_layer_shader\([\s\S]*?\n(?=# ---|def )", src)
        self.assertIsNotNone(m_ls)
        self.assertIn("if base_spec.get('rtx_proj_layers'):", m_ls.group(0))

    def test_volume_shadow_imager_and_sss_parity(self):
        hlsl = (ROOT / "scripts" / "reatoon" / "shaders" / "rtx_pathtracer.hlsl").read_text(encoding="utf-8")
        wf = (ROOT / "scripts" / "reatoon" / "shaders" / "wavefront.hlsli").read_text(encoding="utf-8")
        cpp = (ROOT / "native" / "viewport_preview_toon.cpp").read_text(encoding="utf-8")

        # 1. Shadow ray honors active mesh volume ONLY when it casts shadows (bit 31) and never clamps to 500 cm
        m_shd = re.search(r"float3\s+traceShadowTransmittanceRGB\s*\(([\s\S]*?)^\}", hlsl, re.M)
        self.assertIsNotNone(m_shd)
        shd_body = m_shd.group(1)
        self.assertIn("bool startInVol = false, uint startVolMatId = 0u", shd_body)
        self.assertIn("startInVol && ((startVolMatId & 0x80000000u) != 0u)", shd_body)
        self.assertIn("gMaterials[startVolMatId & 0xFFFFu]", shd_body)
        self.assertNotIn("min(seg, 500.0f)", shd_body)
        self.assertIn("probeVolMeshCastsShadow", hlsl)
        self.assertIn("traceShadowTransmittanceRGB(orig,work.direction,work.distance,paths[id].inVolMesh,paths[id].volMeshMatId)", wf)
        self.assertIn("probeVolMeshCastsShadow", wf)

        # 2. Random-Walk SSS boundary query skips volume meshes, filters to source object, and guards inward entry
        m_sss = re.search(r"SssBoundaryHit\s+traceSssBoundary\s*\(([\s\S]*?)^\}", hlsl, re.M)
        self.assertIsNotNone(m_sss)
        sss_body = m_sss.group(1)
        self.assertIn("uint srcObjId", sss_body)
        self.assertIn("(gMaterials[cMatId].flags & 128u) != 0u", sss_body)
        self.assertIn("if (srcObjId != 0u && cObjId != srcObjId) continue;", sss_body)
        self.assertIn("sqrt(max(em.sssMfp,", hlsl)
        self.assertIn("dot(walkDir, -hit.geomN) <= 1e-4f", hlsl)
        self.assertIn("evalSssExitDirect(exitHit.pos, exitHit.outGeomN, exitHit.outShadN, hit.objId, inVolMesh, volMeshMatId, rng)", hlsl)

        # 3. Viewport VolFog applies Arnold imager exposure, hides Maya grey bg for camera=0 SkyDome + volumes,
        #    and kelvinToLinearRgb matches MtoA direct RGB export without an extra Rec.709->ACEScg shift
        self.assertIn("gRtxGlVolFogLocImagerExposure", cpp)
        self.assertIn("blackVolBg", cpp)
        self.assertNotIn("gWorkspaceIsAcescg", cpp)


if __name__ == "__main__":
    unittest.main()
