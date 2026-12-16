"""Run without Maya via python -B -m unittest discover -s tests -p test_osl_expression.py."""

import importlib.util
from pathlib import Path
import unittest

import numpy as np


# Load just the interpreter so package initializers cannot pull in Maya.
_FILE = Path(__file__).resolve().parents[1] / "scripts" / "reatoon" / "osl_expression.py"
_SPEC = importlib.util.spec_from_file_location("osl_expression", _FILE)
_OSL = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_OSL)
evaluate = _OSL.evaluate


def _expression(expression, resolution=4):
    code = "shader S(output color out = 0) { out = " + expression + "; }"
    return evaluate(code, "out", {}.get, resolution)


class OSLExpressionTests(unittest.TestCase):
    def assert_constant(self, value, expected):
        self.assertIsNotNone(value)
        self.assertEqual(value.shape, (1, 1, 3))
        self.assertEqual(value.dtype, np.float32)
        np.testing.assert_allclose(value[0, 0], expected, atol=1e-6)

    def test_defaults_overrides_metadata_and_named_outputs(self):
        code = """
            shader blend [[ string help = "Tint // does not start a comment" ]] (
                color base = color(1, .5, 0),
                color dye = color(0) [[ string label = "Dye" ]],
                float gain = .5,
                output color result = 0,
                output float mask = 0)
            {
                // A result larger than one must survive the viewport helper.
                float amount = clamp(gain, 0, 1), scale = 2;
                color c; c = mix(base, dye, amount);
                c *= scale;
                result = c; /* mask = 0; */
                mask = c.b - c[0];
            }
        """
        names = []

        def lookup(name):
            names.append(name)
            return {"dye": (0, 0, 1), "gain": .75}.get(name)

        self.assert_constant(evaluate(code, "result", lookup), [.5, .25, 1.5])
        self.assertEqual(names, ["base", "dye", "gain"])
        self.assert_constant(evaluate(code, "mask", lookup), [1, 1, 1])
        self.assert_constant(evaluate(code, "result", {}.get), [1, .5, 0])
        self.assertIsNone(evaluate(code, "base", lookup))
        self.assertIsNone(evaluate(code, "unknown", lookup))

    def test_rgb_and_math(self):
        checks = [
            ('color("rgb", -2 + 3 * 4, (2+3)*4, 1e-2)', [10, 20, .01]),
            ("color(1/2, float(1)/2, (int)-2.5)", [0, .5, -2]),
            ("color(mod(-.25,1), fmod(-.25,1), round(-.5))", [.75, -.25, -1]),
            ("color(pow(-2,.5), sqrt(-1), 2.0/0)", [0, 0, 0]),
            ("color(sin(M_PI_2), cos(M_PI), pow(4,-.5))", [1, -1, .5]),
            ("color(smoothstep(0,1,.5), step(1,1), step(1,0))", [.5, 1, 0]),
            ("normalize(vector(3,4,0))", [.6, .8, 0]),
            ("dot(vector(1,2,3), vector(1,0,1))", [4, 4, 4]),
            ("luminance(color(0,1,0))", [.7152] * 3),
        ]
        for expression, expected in checks:
            with self.subTest(expression=expression):
                self.assert_constant(_expression(expression), expected)

    def test_uv_centers_and_conditional(self):
        source = "surface S(output vector UV = 0) {UV = vector(u, v, u > .5 && v < .5 ? 1 : 0);}"
        grid = evaluate(source, "UV", {}.get, resolution=2)
        np.testing.assert_allclose(grid, [
            [[.25, .25, 0], [.75, .25, 1]],
            [[.25, .75, 0], [.75, .75, 0]],
        ])

    def test_upstream_grid_and_non_mutating_operations(self):
        tex = np.arange(18, dtype=np.float32).reshape(2, 3, 3)
        original = tex.copy()
        source = """
            shader modulate(color tex=0, float mask=1, output color out=0) {
                out = tex;
                out *= mask;
                out += color(u,v,0);
            }
        """
        mask = np.full_like(tex, .5)
        out = evaluate(source, "out", {"tex": tex, "mask": mask}.get, resolution=7)
        expected = original * .5
        expected[..., 0] += [1/6, .5, 5/6]
        expected[..., 1] += [[.25], [.75]]
        np.testing.assert_allclose(out, expected, atol=1e-6)
        self.assertFalse(np.shares_memory(out, tex))
        np.testing.assert_array_equal(tex, original)
        bad = source.replace("out = tex;", "out = sin(tex, tex);")
        self.assertIsNone(evaluate(bad, "out", {"tex": tex}.get))
        np.testing.assert_array_equal(tex, original)

    def test_fails_closed(self):
        for expression in ("texture(\"map\",u,v)", "P", "unknown(1)", "u.__class__",
                           "color(0)[3]", "color(0,1)", "1; while(1) out=2",
                           "1; out = bogus", "1e999", "clamp(1e999,0,1)", "1 +"):
            with self.subTest(expression=expression):
                self.assertIsNone(_expression(expression))
        code = "shader S(color tex=0, output color out=0){out=tex;}"
        for bad in (np.zeros((3, 2)), np.ones((1025, 2, 3)), np.nan, np.inf):
            self.assertIsNone(evaluate(code, "out", {"tex": bad}.get))
        self.assertIsNone(evaluate(code + " garbage", "out", {}.get))

    def test_limits(self):
        for resolution in (0, -1, 1025, 1.5):
            self.assertIsNone(_expression("u", resolution))
        for expression in ("(" * 100 + "1" + ")" * 100, "1+" * 600 + "1", "1" * 33000):
            self.assertIsNone(_expression(expression))


if __name__ == "__main__":
    unittest.main()
