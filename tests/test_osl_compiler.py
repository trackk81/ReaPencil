"""Host-free tests for the numeric OSL compiler and the RTX register ABI."""
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon.osl_compiler import Link, Texture, Unsupported, compile_shader


def sample(program, u=.25, v=.75, incident=(0, 0, -1)):
    """Read-before-write model of the GPU instructions used by the fixtures."""
    regs = [None] * 16
    results = {}
    for op, dst, a, b, c, x, y, z in program:
        if not all(0 <= i < 16 for i in (dst, a, b, c)):
            raise AssertionError('Register overflow')
        a, b, c = regs[a], regs[b], regs[c]
        if op >= 100:
            results[op - 100] = a
            continue
        operators = {
            1: lambda: [x, y, z], 4: lambda: [0, 0, 1], 5: lambda: incident,
            7: lambda: u, 8: lambda: v, 10: lambda: a + b, 11: lambda: a - b,
            12: lambda: a * b, 13: lambda: a / b, 15: lambda: -a,
            17: lambda: np.minimum(a, b), 18: lambda: np.maximum(a, b),
            19: lambda: abs(a), 23: lambda: np.sin(a), 29: lambda: a @ b,
            32: lambda: a / np.linalg.norm(a), 34: lambda: a + c * (b - a),
            35: lambda: np.clip(a, b, c), 38: lambda: [a[0], b[0], c[0]],
            39: lambda: a[0], 40: lambda: a[1], 41: lambda: a[2],
            42: lambda: b if a[0] else c, 43: lambda: a[0] < b[0],
            45: lambda: a[0] > b[0], 48: lambda: np.any(a != b),
        }
        regs[dst] = np.broadcast_to(np.float32(operators[op]()), (3,))
    return results


class OSLCompilerTests(unittest.TestCase):
    def test_multiple_outputs_uv_view_and_control_changes(self):
        source = """
            shader Layer [[string help="A // B"]] (
                float Gain=.25, color Tint=1 [[string label="color"]],
                output color Dye=0, output float Gloss=0, output vector Relief=0) {
                color wave = color(u,v, Gain);
                float facing = abs(dot(normalize(I), N));
                if (u < .5 && v > .3) {
                    Dye = mix(wave, Tint, facing);
                } else Dye = wave;
                Gloss = clamp(Gain * 2.0, 0, 1);
                Relief = normalize(N + vector(.25,0,0));
            }
        """
        outputs = {0: ('Dye', None), 1: ('Dye', 1), 2: ('Gloss', None), 4: ('Relief', None)}
        for gain in (.15, .9):
            bindings = {'Gain': gain, 'Tint': (.125, .25, .5)}
            program = compile_shader(source, bindings, outputs)
            self.assertEqual(program, compile_shader(source, bindings, dict(reversed(outputs.items()))))
            center = sample(program)
            np.testing.assert_allclose(center[0], bindings['Tint'])
            np.testing.assert_allclose(center[1], .25)
            np.testing.assert_allclose(center[2], min(2 * gain, 1))
            np.testing.assert_allclose(center[4], np.array([.25, 0, 1])/np.sqrt(1.0625))
            np.testing.assert_allclose(sample(program, u=.6)[0], [.6, .75, gain])
            np.testing.assert_allclose(sample(program, incident=(1,0,0))[0], [.25, .75, gain])

    def test_helpers_loops_locals_and_component_write(self):
        source = """
            float terms(float x, int n) {
                float z=0;
                for (int i=1; i<=n; ++i) { z+=sin(x*i)/i; }
                return z;
            }
            shader Wave(output color Tone=0) {
                color ink = color(terms(u,3),terms(v,3),0);
                for (int i=1; i>=0; i-=1) { ink[2] += ink[i]; }
                Tone = v > u ? ink : color(0);
            }
        """
        program = compile_shader(source, {}, {0: ('Tone', None)})
        def reference(x):
            return sum(np.sin(i*x)/i for i in (1, 2, 3))
        a, b = reference(.25), reference(.75)
        np.testing.assert_allclose(sample(program)[0], [a,b,a+b], atol=2e-6)
        np.testing.assert_allclose(sample(program, v=.1)[0], 0)

    def test_texture_reads_and_dead_port_elimination(self):
        source = """shader Mask(color Paint=0, float Opacity=1, output color Ink=0, output float Alpha=0)
                    { Ink=Paint*Opacity; Alpha=Opacity; }"""
        bindings = {'Paint':Texture(47), 'Opacity':Texture(55,3)}
        program = compile_shader(source, bindings, {0:('Ink',None), 1:('Alpha',None)})
        self.assertCountEqual([op[5:] for op in program if op[0] == 2], [(47,-1,0), (55,3,0)])
        scalar_only = compile_shader(source, bindings, {2: ('Alpha',None)})
        self.assertEqual([op[0] for op in scalar_only], [2,102])

    def test_connected_outputs_and_binding_identity(self):
        source = """shader Source(float Gain=1, output color UV=0, output float Level=0) {
                        UV=color(Gain*u,v,.625); Level=Gain*v;
                    }"""
        blend = """shader Blend(color UV=0, float A=1, float B=1, output color Out=0) {
                       Out=UV*A+B;
                   }"""
        fields = {'Gain':.5}
        bindings = {'UV': Link(source, fields, 'UV'),
                    'A': Link(source, fields, 'UV', 0),
                    'B': Link(source, {'Gain':.75}, 'Level')}
        program = compile_shader(blend, bindings, {0: ('Out',None)})
        self.assertEqual(sum(row[0] == 38 for row in program), 1)
        np.testing.assert_allclose(sample(program)[0], np.array([.125,.75,.625])*.125 + .75**2)
        fields['Gain'] = 1.
        changed = compile_shader(blend, bindings, {0: ('Out',None)})
        np.testing.assert_allclose(sample(changed)[0], np.array([.25,.75,.625])*.25 + .75**2)
        for invalid in (Link(source, {}, 'Gain'), Link(source, {}, 'Level', 0),
                        Link(source, {}, 'UV'), Link(source, {}, 'UV', 3)):
            with self.assertRaises(Unsupported):
                compile_shader(blend, {'A':invalid}, {0: ('Out',None)})

    def test_bounded_graph_and_cycle(self):
        source = 'shader S(float A=1, output float R=0) { R=A + 1.; }'
        inputs = {}
        inputs['A'] = Link(source, inputs, 'R')
        with self.assertRaisesRegex(Unsupported, 'cyclic'):
            compile_shader(source, inputs, {2: ('R', None)})
        inputs = {}
        for _ in range(7):
            inputs = {'A': Link(source, inputs, 'R')}
        np.testing.assert_allclose(sample(compile_shader(source, inputs, {2: ('R',None)}))[2], 9)
        with self.assertRaisesRegex(Unsupported, 'graph limit'):
            compile_shader(source, {'A': Link(source, inputs, 'R')}, {2: ('R',None)})

    def test_coordinates_and_noise_overloads(self):
        source = """
            shader Spots(output vector Direction=0, output color Pigment=0, output float Grain=0) {
                point q=transform("object",P);
                color shade=cellnoise(q);
                float curve=cellnoise(q), view=noise("uperlin",q), ripple=noise("perlin",u,v);
                Direction=transform("object","common",normal(normalize(transform("object",Ng))));
                Pigment=shade * view;
                Grain=curve + ripple + cellnoise(u,v) + backfacing();
            }
        """
        ops = {o[0] for o in compile_shader(source, {}, {4: ('Direction',None), 0: ('Pigment',None),
                                                       2: ('Grain',None)})}
        self.assertTrue({3,6,7,8,9,50,52,54,60,62,65,73,74,100,102,104} <= ops)

    def test_reuse_and_limits(self):
        # More input parameters than registers, with only two live at once.
        inputs = ','.join(f'float item{i}={i}' for i in range(24))
        total = '+'.join(f'item{i}' for i in range(24))
        source = f'shader S({inputs},output color Ink=0) {{ Ink={total}; }}'
        program = compile_shader(source, {}, {0: ('Ink',None)})
        self.assertLess(max(row[1] for row in program), 2)
        np.testing.assert_allclose(sample(program)[0], sum(range(24)))
        pressure = f'shader S({inputs},output color Ink=0) {{ Ink=({total})*({total}+1); }}'
        # Force simultaneous uses with a different second reduction order.
        pressure = pressure.replace(f'*({total}+1)', '*(' + '+'.join(reversed(total.split('+'))) + ')')
        with self.assertRaises(Unsupported):
            compile_shader(pressure, {}, {0: ('Ink',None)})
        too_large = 'shader S(output color Ink=0){' + 'Ink+=1.0;' * 130 + '}'
        with self.assertRaises(Unsupported):
            compile_shader(too_large, {}, {0: ('Ink',None)})

    def test_reject_unsupported_programs_and_invalid_ports(self):
        for body in (
            'Ink=trace(P,I);', 'Ink=Dx(P);', 'Ink=texture("map",u,v);',
            'Ink=transform("camera",P);', 'Ink=noise("gabor",P);',
            'Ink=unknown;', 'Ink=P[3];', 'Ink=1e999;', 'Ink=16777217;',
            'Ink=1; while(1) Ink+=1;', 'for(int i=0;i<17;i++) Ink+=u;',
            'for(int i=0;i<3;--i) Ink+=u;', 'for(int i=0;i<3;i++) i=1;',
            'int end=3; for(int i=0;i<end;i++) { Ink+=u; end=0; }',
            'float m; if (u>v) m=.4; Ink=m;', 'Ink=' + 'P['*70 + '1' + ']'*70 + ';',
            'Tint=0;', 'Ink=__import__("os");',
        ):
            with self.subTest(body=body), self.assertRaises(Unsupported):
                compile_shader('shader S(color Tint=0,output color Ink=0){' + body + '}', {},
                               {0: ('Ink',None)})
        source = 'shader S(color Tint=0,output color Ink=0){Ink=Tint;}'
        for bad in (Texture(1<<24), Texture(0,4), [1,2], float('nan'), 'file'):
            with self.subTest(bad=bad), self.assertRaises(Unsupported):
                compile_shader(source, {'Tint':bad}, {0: ('Ink',None)})
        for ports in ({}, {0: ('Tint',None)}, {7: ('Ink',None)}, {2: ('Ink',None)}, {2: ('Ink',3)}):
            with self.subTest(ports=ports), self.assertRaises(Unsupported):
                compile_shader(source, {}, ports)
        recursion = 'float f(float v0){return f(v0);}' + source.replace('Ink=Tint;', 'Ink=f(u);')
        with self.assertRaises(Unsupported):
            compile_shader(recursion, {}, {0: ('Ink',None)})


if __name__ == '__main__':
    unittest.main()
