"""Small tests for the bounded OSL path and transform-aware ASS bakes."""
import unittest
from dataclasses import replace
from types import SimpleNamespace

import numpy as np

from reatoon import osl_sources, osl_vm as vm, proxy_field as pf


class TestBoundedOpacity(unittest.TestCase):
    def test_limits_keep_nonlocal_dependencies_out_of_hit_loop(self):
        p = vm.CompiledOslProgram(
            'mask', '', [(vm.OP_NOISE | (3 << 16), vm.GLOBAL_BASE, 0, 0)]*96,
            [], [], {}, {'mask': (0, 'float')}, 12)
        hit = lambda program: osl_sources._hit_compatible(program, 'mask')
        self.assertTrue(hit(p))
        self.assertFalse(hit(replace(p, instrs=p.instrs*2)))
        self.assertFalse(hit(replace(p, num_regs=13)))
        self.assertFalse(hit(replace(p, uses_derivatives=True)))
        self.assertFalse(hit(replace(p, warnings=['unresolved binding'])))
        self.assertFalse(hit(replace(p, instrs=[(vm.OP_JZ, 0, 4, 0)])))
        self.assertFalse(hit(replace(p, instrs=[(vm.OP_ASSIGN, vm.GLOBAL_BASE+19, 0, 0)])))
        self.assertFalse(hit(replace(p, instrs=[(vm.OP_TRANSFORM_P | (3 << 16), 0, 0, 0)])))
        self.assertFalse(hit(replace(p, instrs=[(vm.OP_NOISE | (3 << 16) | (4 << 19), 0, 0, 0)])))

    @unittest.skipUnless(vm.find_oslc(), 'Arnold oslc required')
    def test_compiled_programs(self):
        def shader(expr):
            return vm.compile_osl_source('shader Target(output float mask=0){mask='+expr+';}')
        for expr in ('noise("uperlin",P)', 'snoise(u,v)', 'cellnoise(P)', 'noise("hash",v)'):
            with self.subTest(expr=expr):
                p = shader(expr)
                self.assertTrue(osl_sources._hit_compatible(p, 'mask'), (p.instrs,p.warnings))
        for expr in ('noise("simplex", P)', 'noise(P, u)', 'cellnoise(P, v)'):
            with self.subTest(expr=expr):
                self.assertFalse(osl_sources._hit_compatible(shader(expr), 'mask'))


class TestProxyFields(unittest.TestCase):
    def test_products_require_at_most_one_varying_operand(self):
        a = {'x': 2., 'z': -1.}
        b = {'y': np.array([1., -1., 3.])}
        ab = pf._mul(a, b)
        np.testing.assert_array_equal(ab['xy'], [2, -2, 6])
        np.testing.assert_array_equal(ab['yz'], [-1, 1, -3])
        with self.assertRaises(pf.Unsupported):
            pf._mul(b, b)
        with self.assertRaises(pf.Unsupported):
            pf._mul(a, ab)
        with self.assertRaises(pf.Unsupported):
            pf._number(b)

    def test_project_without_wrapping_before_rotation(self):
        rng = np.random.default_rng(79)
        xyz = np.column_stack([rng.uniform(-3000, 3000, (70, 3)), np.ones(70)])
        axes = np.array([[.035, -.08, 0., 123.0], [.2, .07, .05, -97.2]])
        repeat, offset = (4., 3.), (.05, -.25)
        uv = (xyz @ axes.T + 1.) * .5
        for angle in (-37., 0., 90.):
            r = np.deg2rad(angle)
            rot = np.array([[np.cos(r), -np.sin(r)], [np.sin(r), np.cos(r)]])
            expected = (uv * repeat + offset - .5) @ rot.T + .5
            projected = pf._project_uv(axes, repeat, offset, angle)
            np.testing.assert_allclose((xyz @ projected.T + 1.) * .5, expected, atol=1e-10)
            hi = projected.astype(np.float16).astype(np.float32)
            lo = (projected-hi).astype(np.float16).astype(np.float32)
            np.testing.assert_allclose((xyz @ (hi+lo).T + 1.) * .5, expected, atol=.0003)

    def test_layer_expansion_requires_full_weight(self):
        # Partial weight changes the entire inner blend, not each input.
        ai = SimpleNamespace(AiNodeGetBool=lambda *_: False)
        g = SimpleNamespace(kind=lambda _: 'uv_projection', value=lambda *_:.7, ai=ai)
        entries = [(1,'input1',2,-1,None),(1,'mix1',None,-1,None)]
        self.assertIs(pf._expand_base(g, entries), entries)

    def test_interpolation_commutes_with_uniform_light_direction(self):
        # An object-space vector is transformed once per hit, not per vertex.
        rng = np.random.default_rng(2)
        weights = rng.normal(size=(3, len(pf._TERMS)))
        bary = np.array([.13, .30, .57])
        for scale in ([1., 1., 1.], [-1., 2., .33], [.1, 20., -3.]):
            L = np.array([-.8, .3, .5]) / scale
            x, y, z = L/np.linalg.norm(L)
            factors = np.array([1,x,y,z,x*x,y*y,z*z,x*y,y*z,x*z])
            self.assertAlmostEqual(bary @ (weights @ factors), (bary @ weights) @ factors)
