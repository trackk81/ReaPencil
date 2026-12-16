"""Exercise direct shader lowering without a Maya process."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from reatoon import osl_compiler as compiler, osl_source


class DirectOSLTests(unittest.TestCase):
    def lower(self, text, params=None, inputs='', texture_lookup=None):
        code = 'shader Direct(' + inputs + 'output color Result=0) {' + text + '}'
        return compiler.compile_shader(code, params or {}, {0: ('Result', None)},
                                       texture_lookup=texture_lookup)

    def test_image_uses_per_hit_uv_and_single_original_asset(self):
        paths = []
        def resolve(path):
            paths.append(path)
            return 41
        ops = self.lower('color a = texture(File, u*4, v, "wrap", "periodic");'
                         'float mask = texture(File, 1-u, v); Result = a * mask;',
                         {'File':'a/β.png'}, 'string File="",', resolve)
        self.assertEqual(paths, ['a/β.png'])
        samples = [op for op in ops if op[0] == 75]
        self.assertEqual(len(samples), 2)
        self.assertEqual(samples[0][5:], (41, 1, 0))
        self.assertEqual(samples[1][5:], (41, 0, 0))
        self.assertIn(39, {row[0] for row in ops})  # first image channel for float result
        self.assertTrue({7,8,11,12} <= {row[0] for row in ops})
        for expr in ('texture("bad",u,v,"wrap","unknown")', 'texture("bad",u,v,"blur",1)',
                     'texture("bad",u,v)'):
            with self.assertRaises(compiler.Unsupported):
                self.lower('Result = '+expr+';', texture_lookup=lambda _: -1)

    def test_constant_popup_selects_only_active_output(self):
        body = 'Result = Mode == "ink" ? color(u,v,0) : color(P);'
        first = self.lower(body, {'Mode':'ink'}, 'string Mode="flat",')
        second = self.lower(body, {}, 'string Mode="flat",')
        self.assertEqual([op[0] for op in first], [7,8,1,38,100])
        self.assertEqual([op[0] for op in second], [3,100])
        idle = self.lower('Result = Mode == "off" ? color(u,v,0) : texture("",u,v);',
                          {}, 'string Mode="off",', lambda _: self.fail('unused texture read'))
        self.assertEqual([op[0] for op in idle], [7,8,1,38,100])

    def test_shader_math_and_colors(self):
        ops = self.lower("""
            vector F = faceforward(N,I);
            vector T = refract(I,F,0.75);
            color hue = transformc("hsv", color(T));
            color data = color("hsv", hue[0], 0.4, 0.9);
            float falloff = hypot(u, v, .5) * inversesqrt(2 + u);
            float amount = tanh(sinh(u) + cosh(v)) * fmod(falloff, 2);
            Result = select(data, hue, color(amount + log10(1+v))) + log(u, 3);
        """)
        self.assertTrue({31, 76, 77, 78, 79, 80, 81, 82, 83, 84, 85, 89} <= {x[0] for x in ops})

    def test_external_program_respects_source_name_and_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'test.osl'
            code = '#include <stdosl.h>\nshader test(output color Pigment=0) { Pigment=color(P); }'
            path.write_text(code, encoding='utf8')
            desc = osl_source.Source('', str(path), 'test', {}, {}, 'outValue', None, {})
            for suffix in ('.osl', '.oso'):
                src = osl_source.gpu_source(desc._replace(path=str(path.with_suffix(suffix))))
                self.assertEqual(src.output,'Pigment')
                self.assertNotIn('#include', src.code)
                self.assertEqual(compiler.compile_shader(src.code, {}, {0:(src.output, None)})[-1][0], 100)
            with self.assertRaisesRegex(ValueError, 'does not match'):
                osl_source.gpu_source(desc._replace(path=str(path.with_suffix('.oso')), shader='wrong'))
            with self.assertRaisesRegex(ValueError, 'output'):
                osl_source.gpu_source(desc._replace(output='wrong'))
            path.write_text('#include "unexpected.h"\n'+code, encoding='utf8')
            with self.assertRaises(compiler.Unsupported):
                compiler.compile_shader(osl_source.gpu_source(desc).code, {}, {0: ('Pigment',None)})

    def test_variable_integers(self):
        ops = self.lower('int i = int(3*u); Result = color((i % 2) == 0, i / 2, i*3);')
        self.assertTrue({69, 85, 47, 13, 12} <= {x[0] for x in ops})

    def test_uniform_switch_does_not_evaluate_sibling_uv_or_texture(self):
        code = """shader Mix(float Gain = 1, output color Beauty = 0,
                            output float Switch = 0, output color Control = 0) {
                     Beauty = texture("asset.png",u,v) * Gain + color(P);
                     Switch = Gain > .3 ? 1. : 0.;
                     Control = color(1, Gain, 1-Gain);
                 }"""
        self.assertIsNone(compiler.uniform_value(code, {}, 'Beauty'))
        self.assertEqual(compiler.uniform_value(code, {'Gain':.9}, 'Switch'), (1.,)*3)
        self.assertEqual(compiler.uniform_value(code, {'Gain':.25}, 'Switch'), (0.,)*3)
        self.assertEqual(compiler.uniform_value(code, {'Gain':.25}, 'Control'), (1., .25, .75))
        self.assertEqual(compiler.uniform_value(code, {'Gain':.25}, 'Control', 2), (.75,)*3)
        self.assertIsNone(compiler.uniform_value(code, {'Gain':compiler.Texture(1, 0)}, 'Switch'))


if __name__ == '__main__':
    unittest.main()
