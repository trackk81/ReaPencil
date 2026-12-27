"""Check the CPU / DXIL interface without requiring a DXR device."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
SH = ROOT / "scripts/reatoon/shaders"


class VertexPages(unittest.TestCase):
    def test_page_address_and_capacity(self):
        h = (ROOT/"native/rtx_engine.h").read_text(encoding="utf8")
        shader = (SH/"rtx_vertex_pages.hlsli").read_text(encoding="utf8")
        bits = int(re.search(r"kVertexPageSize = 1u << (\d+)", h)[1])
        count = int(re.search(r"kVertexPageCount = (\d+)u", h)[1])
        self.assertIn(f"gVertexPages[{count}] : register(t0, space3)", shader)
        self.assertIn(f"index >> {bits}u", shader)
        self.assertIn("NonUniformResourceIndex(page)", shader)
        size = 1 << bits
        self.assertIn(f"index & 0x{size-1:08x}u", shader)
        self.assertLess(size * 28, 2**31)
        self.assertGreater(size * count, 155130563 + 327680)
        for base in (0, size, 2 * size, 2**32 // 28, 155130563, size * count):
            for i in range(max(0, base-2), min(size*count, base+3)):
                page, slot = i >> bits, i & (size-1)
                self.assertLess(page, count)
                self.assertEqual(page * size * 28 + slot * 28, i * 28)

    def test_consumers_share_loader(self):
        for name in ("rtx_pathtracer", "rtx_osl_eval", "live_ink"):
            src = (SH/(name + ".hlsl")).read_text(encoding="utf8")
            self.assertIn('#include "rtx_vertex_pages.hlsli"', src)
            self.assertIn("readSceneVertex(", src)
            self.assertNotIn("gVertices[", src)
            self.assertNotIn("vertices.Load3(", src)

    def test_descriptor_ranges_and_growth(self):
        src = (ROOT/"native/rtx_engine.cpp").read_text(encoding="utf8")
        self.assertIn("kDescVertexPages + kVertexPageCount <= kDescBindlessBase", src)
        self.assertIn("sceneRanges[1].RegisterSpace = 3", src)
        self.assertIn("oslSceneRanges[2] = { rOslScene, sceneRanges[1] }", src)
        self.assertEqual(src.count("writeVertexPages();"), 2)
        self.assertIn("vbCapVerts - dynVertStart > kVertexPageSize", src)
        self.assertIn("uint64_t vbOff", src)
        self.assertIn("n ? local : 0u", src)
        self.assertIn("high ? start - kHighStart : start", src)
        self.assertNotRegex(src, r"CopyBufferRegion\(\s*vbBuf.Get\(")
        self.assertIn("!isDynamic || curVerts > kHighStart", src)
