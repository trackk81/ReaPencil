import os
import sys
import unittest
import ctypes as c
import numpy as np

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPTS_DIR = os.path.normpath(os.path.join(TESTS_DIR, "..", "scripts"))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from reatoon import rtx_proxy_loader as rpl


class _FakeRGB:
    def __init__(self, r, g, b):
        self.r, self.g, self.b = float(r), float(g), float(b)


class _FakeRGBA:
    def __init__(self, r, g, b, a):
        self.r, self.g, self.b, self.a = float(r), float(g), float(b), float(a)


class _FakeNode:
    def __init__(self, name, entry_name, params=None, links=None):
        self.name = name
        self.entry_name = entry_name
        self.params = dict(params or {})
        self.links = dict(links or {})


class _FakeArnold:
    AI_TYPE_FLOAT = 1
    AI_TYPE_RGB = 2
    AI_TYPE_RGBA = 3
    AI_TYPE_STRING = 4
    AI_TYPE_BOOLEAN = 5

    def __init__(self):
        self._nodes = {}

    def add(self, node):
        ptr = c.c_void_p(id(node))
        self._nodes[ptr.value] = node
        return ptr

    def _deref(self, ptr):
        if ptr is None:
            return None
        val = ptr.value if isinstance(ptr, c.c_void_p) else int(c.cast(ptr, c.c_void_p).value or 0)
        return self._nodes.get(val)

    def AiNodeGetNodeEntry(self, ptr):
        n = self._deref(ptr)
        return n

    def AiNodeEntryGetName(self, entry):
        return entry.entry_name if entry else ""

    def AiNodeGetName(self, ptr):
        n = self._deref(ptr)
        return n.name if n else ""

    def AiNodeEntryLookUpParameter(self, entry, pname):
        if not entry:
            return None
        if pname in entry.params or pname in entry.links or any(k.startswith(pname + ".") for k in entry.links):
            return (entry, pname)
        return None

    def AiParamGetType(self, p):
        entry, pname = p
        val = entry.params.get(pname)
        if isinstance(val, _FakeRGBA):
            return self.AI_TYPE_RGBA
        if isinstance(val, _FakeRGB):
            return self.AI_TYPE_RGB
        if isinstance(val, bool):
            return self.AI_TYPE_BOOLEAN
        if isinstance(val, str):
            return self.AI_TYPE_STRING
        return self.AI_TYPE_FLOAT

    def AiNodeIsLinked(self, ptr, pname):
        n = self._deref(ptr)
        if not n:
            return False
        return pname in n.links or any(k.startswith(pname + ".") for k in n.links)

    def AiNodeGetLink(self, ptr, pname, comp_ptr=None):
        n = self._deref(ptr)
        if not n or pname not in n.links:
            return None
        target = n.links[pname]
        if isinstance(target, tuple):
            tptr, comp = target
        else:
            tptr, comp = target, -1
        if comp_ptr is not None:
            comp_ptr._obj.value = comp
        return tptr

    def AiNodeGetFlt(self, ptr, pname):
        return float(self._deref(ptr).params.get(pname, 0.0))

    def AiNodeGetRGB(self, ptr, pname):
        v = self._deref(ptr).params.get(pname)
        if isinstance(v, _FakeRGB):
            return v
        if isinstance(v, _FakeRGBA):
            return _FakeRGB(v.r, v.g, v.b)
        return _FakeRGB(0.0, 0.0, 0.0)

    def AiNodeGetRGBA(self, ptr, pname):
        v = self._deref(ptr).params.get(pname)
        if isinstance(v, _FakeRGBA):
            return v
        if isinstance(v, _FakeRGB):
            return _FakeRGBA(v.r, v.g, v.b, 1.0)
        return _FakeRGBA(0.0, 0.0, 0.0, 1.0)

    def AiNodeGetStr(self, ptr, pname):
        return str(self._deref(ptr).params.get(pname, ""))

    def AiNodeGetBool(self, ptr, pname):
        return bool(self._deref(ptr).params.get(pname, False))


class TestRtxProxyLoader(unittest.TestCase):
    def test_ambient_occlusion_complement_layer_rgba_not_black(self):
        """Regression for prox.ma rooftops: ambient_occlusion -> complement -> rgb_to_float -> layer_rgba multiply."""
        ai = _FakeArnold()
        ao = ai.add(_FakeNode("ao5", "ambient_occlusion", {"white": _FakeRGB(1.0, 1.0, 1.0), "black": _FakeRGB(0.0, 0.0, 0.0)}))
        rev = ai.add(_FakeNode("rev5", "complement", {"input": _FakeRGB(0.0, 0.0, 0.0)}, {"input": ao}))
        lum = ai.add(_FakeNode("lum123", "rgb_to_float", {"mode": "luminance", "input": _FakeRGB(0.0, 0.0, 0.0)}, {"input": rev}))
        layer = ai.add(_FakeNode(
            "lt80",
            "layer_rgba",
            {
                "enable1": True,
                "input1": _FakeRGBA(0.1724, 0.1816, 0.1910, 1.0),
                "mix1": 1.0,
                "operation1": "overwrite",
                "enable2": True,
                "input2": _FakeRGBA(0.0, 0.0, 0.0, 1.0),
                "mix2": 0.0,
                "operation2": "multiply",
                "enable3": False,
                "enable4": False,
                "enable5": False,
                "enable6": False,
                "enable7": False,
                "enable8": False,
            },
            {"mix2": lum},
        ))

        cv, tx = rpl._eval_arnold_node(ai, layer, "", {})
        self.assertIsNone(tx)
        self.assertAlmostEqual(cv[0], 0.1724, places=4)
        self.assertAlmostEqual(cv[1], 0.1816, places=4)
        self.assertAlmostEqual(cv[2], 0.1910, places=4)

    def test_linked_emission_mask_and_low_specular_ior(self):
        """Regression for prox.ma windows: linked 2D emission mask + low specular_IOR (<1) Fresnel preservation."""
        ai = _FakeArnold()
        u_node = ai.add(_FakeNode("su", "state_float", {"variable": "u"}))
        cmp_u = ai.add(_FakeNode("cmp_u", "compare", {"test": ">=", "input1": 0.0, "input2": 0.75}, {"input1": u_node}))
        sh = ai.add(_FakeNode(
            "glass_sh",
            "standard_surface",
            {
                "base": 1.0,
                "base_color": _FakeRGB(0.1, 0.1, 0.12),
                "specular": 0.2192,
                "specular_roughness": 0.1455,
                "specular_IOR": 0.2369668,
                "emission": 0.0,
                "emission_color": _FakeRGB(1.0, 1.0, 1.0),
            },
            {"emission": cmp_u},
        ))

        from reatoon import toon_viewport as tv
        uploaded = []
        orig_upload = tv._upload_texture_array
        orig_cache = dict(tv._tex_cache)
        try:
            def _fake_upload(arr, ck, replace=False):
                tid = 100 + len(uploaded)
                uploaded.append((tid, ck, arr.copy()))
                tv._tex_cache[ck] = (tid, 1)
                return tid

            tv._upload_texture_array = _fake_upload
            m = rpl._extract_arnold_material(ai, sh, base_dir="", eval_cache={}, asset_sig="unit_test_glass")
        finally:
            tv._upload_texture_array = orig_upload
            tv._tex_cache.clear()
            tv._tex_cache.update(orig_cache)

        # Low IOR 0.237 mapped to reciprocal ~4.22 so Fresnel F0 = ((n-1)/(n+1))^2 is preserved!
        self.assertAlmostEqual(m.specIOR, 1.0 / 0.2369668, places=3)
        # Linked emission mask baked and attached
        self.assertGreaterEqual(m.emissionTexIdx, 100)
        self.assertAlmostEqual(m.emissionWeight, 1.0, places=4)
        self.assertEqual(len(uploaded), 1)
        em_arr = uploaded[0][2]
        # Left 3/4 should be 0, right 1/4 should be 1
        self.assertAlmostEqual(float(em_arr[:, : em_arr.shape[1] // 2, 0].max()), 0.0, places=4)
        self.assertAlmostEqual(float(em_arr[:, -em_arr.shape[1] // 8 :, 0].min()), 1.0, places=4)

    def test_earclip_convex_returns_none_fast_path(self):
        angles = np.linspace(0.0, 2.0 * np.pi, 8, endpoint=False)
        pts = np.stack([np.cos(angles), np.zeros_like(angles), np.sin(angles)], axis=1).astype(np.float32)
        self.assertIsNone(rpl._triangulate_ngon_earclip(pts))

    def test_earclip_concave_l_shape_exact_area(self):
        # L-shaped rooftop in XZ plane (Y=10): 2x2 square minus 1x1 top-right notch -> area = 3.0
        pts = np.array([
            [0.0, 10.0, 0.0],
            [2.0, 10.0, 0.0],
            [2.0, 10.0, 1.0],
            [1.0, 10.0, 1.0],
            [1.0, 10.0, 2.0],
            [0.0, 10.0, 2.0],
        ], dtype=np.float32)
        tris = rpl._triangulate_ngon_earclip(pts)
        self.assertIsNotNone(tris)
        self.assertEqual(len(tris), len(pts) - 2)
        total_area = 0.0
        for i0, i1, i2 in tris:
            a, b, c_ = pts[i0], pts[i1], pts[i2]
            cr = np.cross(b - a, c_ - a)
            # Every triangle must have consistent sign along Y (no inverted triangles!)
            self.assertLess(cr[1], 0.0)
            total_area += 0.5 * float(np.linalg.norm(cr))
            # Centroid must NOT fall inside the cut-out notch (x > 1 and z > 1)
            cent = (a + b + c_) / 3.0
            self.assertFalse(cent[0] > 1.01 and cent[2] > 1.01)
        self.assertAlmostEqual(total_area, 3.0, places=4)

    def test_earclip_slit_connected_square_well_excludes_hole(self):
        # 4x4 rooftop with a 2x2 center square well connected via a slit at z=0..1, x=1 -> area = 16 - 4 = 12
        pts = np.array([
            [0.0, 0.0, 0.0],
            [4.0, 0.0, 0.0],
            [4.0, 0.0, 4.0],
            [0.0, 0.0, 4.0],
            [0.0, 0.0, 1.0],
            [1.0, 0.0, 1.0],
            [1.0, 0.0, 3.0],
            [3.0, 0.0, 3.0],
            [3.0, 0.0, 1.0],
            [1.0, 0.0, 1.0],
            [0.0, 0.0, 1.0],
        ], dtype=np.float32)
        tris = rpl._triangulate_ngon_earclip(pts)
        self.assertIsNotNone(tris)
        total_area = 0.0
        for i0, i1, i2 in tris:
            a, b, c_ = pts[i0], pts[i1], pts[i2]
            area = 0.5 * float(np.linalg.norm(np.cross(b - a, c_ - a)))
            if area > 1e-6:
                cent = (a + b + c_) / 3.0
                # No triangle centroid should fall strictly inside the 2x2 inner well [1..3] x [1..3]
                self.assertFalse(1.05 < cent[0] < 2.95 and 1.05 < cent[2] < 2.95)
            total_area += area
        self.assertAlmostEqual(total_area, 12.0, places=3)


if __name__ == "__main__":
    unittest.main()
