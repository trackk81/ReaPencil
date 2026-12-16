"""Host-free tests for the numeric OSL compiler and the RTX register ABI."""
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon.osl_compiler import GraphInput, Link, Texture, Unsupported, compile_shader, uniform_value


def sample(program, u=.25, v=.75, incident=(0, 0, -1), *, differentials=None, graph=None):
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
        if 90 <= op <= 97:
            regs[dst] = np.asarray(differentials[op], dtype=np.float32)
            continue
        operators = {
            1: lambda: [x, y, z], 4: lambda: [0, 0, 1], 5: lambda: incident,
            7: lambda: u, 8: lambda: v, 10: lambda: a + b, 11: lambda: a - b,
            12: lambda: a * b, 13: lambda: a / b, 15: lambda: -a,
            17: lambda: np.minimum(a, b), 18: lambda: np.maximum(a, b),
            16: lambda: np.power(a, b),
            19: lambda: abs(a), 20: lambda: np.sqrt(a), 21: lambda: np.floor(a),
            23: lambda: np.sin(a), 24: lambda: np.cos(a), 27: lambda: np.log(a),
            29: lambda: a @ b, 30: lambda: np.cross(a, b), 31: lambda: np.linalg.norm(a),
            32: lambda: a / np.linalg.norm(a), 34: lambda: a + c * (b - a),
            35: lambda: np.clip(a, b, c), 37: lambda: b >= a,
            38: lambda: [a[0], b[0], c[0]],
            39: lambda: a[0], 40: lambda: a[1], 41: lambda: a[2],
            42: lambda: b if a[0] else c, 43: lambda: a[0] < b[0],
            45: lambda: a[0] > b[0], 48: lambda: np.any(a != b),
            69: lambda: np.trunc(a), 89: lambda: np.where(c != 0, b, a),
            98: lambda: graph[x, y],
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

    def test_graph_inputs_cast_share_and_prune(self):
        source = """shader S(color Tint=0, vector Direction=0, float Gain=1, int Count=1,
                            float Spare=1, output color Ink=0, output float Mode=0) {
                        Ink=Tint*Gain+color(Direction)*Count;
                        Mode=.5;
                    }"""
        bindings = {'Tint': GraphInput(9), 'Direction': GraphInput(9),
                    'Gain': GraphInput(2, True), 'Count': GraphInput(2, True),
                    'Spare': GraphInput(1, True)}
        program = compile_shader(source, bindings, {0: ('Ink', None)})
        self.assertCountEqual([op[5:] for op in program if op[0] == 98], [(9,0,0), (2,0,0)])
        tint = np.array([.125, .25, .75])
        result = sample(program, graph={(9,0): tint, (2,0): -1.25})
        np.testing.assert_allclose(result[0], -2.25 * tint)
        self.assertIsNone(uniform_value(source, bindings, 'Ink'))
        self.assertEqual(uniform_value(source, bindings, 'Mode'), (.5,)*3)
        for bad in (GraphInput(-1), GraphInput(True), GraphInput(1.5), GraphInput(1 << 24),
                    GraphInput(1, 1)):
            with self.subTest(bad=bad), self.assertRaisesRegex(Unsupported, 'graph input'):
                compile_shader(source, {'Tint': bad}, {0: ('Ink', None)})
        for field in ('Gain', 'Count'):
            with self.subTest(field=field), self.assertRaisesRegex(Unsupported, 'expected scalar'):
                compile_shader(source, {field: GraphInput(0)}, {0: ('Ink', None)})

    def test_graph_input_derivatives_across_links(self):
        upstream = 'shader S(color In=0, output color Out=0){ Out=In*2; }'
        source = """shader D(color Ink=0, output color X=0, output color Y=0) {
                        X=Dx(Ink); Y=Dy(Ink);
                    }"""
        slot = (1 << 24) - 1
        bindings = {'Ink': Link(upstream, {'In': GraphInput(slot)}, 'Out')}
        program = compile_shader(source, bindings, {0: ('X', None), 5: ('Y', None)})
        self.assertCountEqual([op[5:] for op in program if op[0] == 98], [(slot,1,0), (slot,2,0)])
        dx, dy = np.array([.1, -.15, 0]), np.array([.3, 0, -.1])
        result = sample(program, graph={(slot,1): dx, (slot,2): dy})
        np.testing.assert_allclose(result[0], 2 * dx)
        np.testing.assert_allclose(result[5], 2 * dy)
        self.assertIsNone(uniform_value(source, bindings, 'X'))
        with self.assertRaisesRegex(Unsupported, 'nested'):
            compile_shader(source.replace('Dx(Ink)', 'Dx(Dy(Ink))'), bindings, {0: ('X', None)})

    def test_streamed_graph_reductions(self):
        for count in (9, 32, 95, 128):
            with self.subTest(count=count):
                names = [f'tint{i}' for i in range(count)]
                fields = ','.join(f'color {name}=0' for name in names)
                source = f'shader S({fields},output color Ink=0){{Ink={"+".join(names)};}}'
                bindings = {name: GraphInput(i) for i, name in enumerate(names)}
                values = {(i, 0): (i, 1, i % 7) for i in range(count)}
                program = compile_shader(source, bindings, {0: ('Ink', None)})
                self.assertEqual(len(program), 2 * count)
                self.assertEqual([row[5] for row in program if row[0] == 98], list(range(count)))
                self.assertLess(max(row[1] for row in program), 2)
                np.testing.assert_array_equal(sample(program, graph=values)[0], np.sum(list(values.values()), 0))

    def test_streamed_graph_over_128_sources_across_links(self):
        fields = [f'tint{i}' for i in range(72)]
        inputs = ','.join(f'color {name}=0' for name in fields)
        layer = f'shader L({inputs},output color Dye=0){{Dye={"+".join(fields)};}}'
        source = 'shader S(color Left=0, color Right=0, output color Ink=0){Ink=Left-Right;}'
        bindings = {name: Link(layer, {key: GraphInput(start+i) for i, key in enumerate(fields)}, 'Dye')
                    for name, start in (('Left', 0), ('Right', len(fields)))}
        values = {(i, 0): (i, 1, i*i) for i in range(2 * len(fields))}
        program = compile_shader(source, bindings, {0: ('Ink', None)})
        self.assertEqual(len(program), 288)
        self.assertEqual(sum(row[0] == 98 for row in program), 144)
        left, right = np.split(np.array(list(values.values())), 2)
        np.testing.assert_array_equal(sample(program, graph=values)[0], (left - right).sum(0))

    def test_streamed_graph_reverse_fanout_and_terminal_reload(self):
        names = [f'ink{i}' for i in range(80)]
        fields = ','.join(f'color {name}=0' for name in names)
        forward, reverse = '+'.join(names), '-'.join(reversed(names))
        source = f"""shader S({fields},output color A=0, output color B=0, output color C=0) {{
                        A={forward}; B={reverse}; C=ink39;
                    }}"""
        bindings = {name: GraphInput(i) for i, name in enumerate(names)}
        values = {(i, 0): (i, i*i, i % 5) for i in range(len(names))}
        targets = {0: ('A', None), 5: ('B', None), 6: ('C', None)}
        program = compile_shader(source, bindings, targets)
        self.assertEqual(program, compile_shader(source, bindings, dict(reversed(targets.items()))))
        self.assertGreater(sum(row[0] == 98 for row in program), len(names))
        self.assertEqual([row[0] for row in program[-3:]], [100, 105, 106])
        result = sample(program, graph=values)
        total = np.sum(list(values.values()), 0)
        np.testing.assert_array_equal(result[0], total)
        np.testing.assert_array_equal(result[5], 2 * np.array(values[79, 0]) - total)
        np.testing.assert_array_equal(result[6], values[39, 0])

    def test_streamed_graph_groups_differentials(self):
        names = [f'input{i}' for i in range(12)]
        fields = ','.join(f'color {name}=0' for name in names)
        # First use is Dy. Group all three fetches before this use, keeping
        # the same source live through the intermediate addition.
        expr = '+'.join(f'(Dy({x})+{x}-Dx({x}))' for x in names)
        source = f'shader S({fields},output color Ink=0){{Ink={expr};}}'
        bindings = {name: GraphInput(i) for i, name in enumerate(names)}
        values = {(i, axis): (i+axis, i*axis, axis) for i in range(len(names)) for axis in range(3)}
        program = compile_shader(source, bindings, {0: ('Ink', None)})
        for i in range(len(names)):
            pcs = [pc for pc, row in enumerate(program) if row[0] == 98 and row[5] == i]
            self.assertEqual(pcs, list(range(pcs[0], pcs[0] + 3)))
            self.assertEqual([program[pc][6] for pc in pcs], [0, 1, 2])
        expected = sum(np.array(values[i, 2]) + values[i, 0] - values[i, 1] for i in range(len(names)))
        np.testing.assert_array_equal(sample(program, graph=values)[0], expected)

    def test_streamed_graph_keeps_expression_and_register_guards(self):
        fields = ','.join(f'float item{i}={i}' for i in range(24))
        names = [f'item{i}' for i in range(24)]
        source = f"""shader S(color Ink=0,{fields},output color A=0) {{
                        A=Ink+({"+".join(names)})*({"+".join(reversed(names))});
                    }}"""
        with self.assertRaisesRegex(Unsupported, 'register limit'):
            compile_shader(source, {'Ink': GraphInput(0)}, {0: ('A',None)})
        # Dead graph bindings do not switch a large uniform program to streaming.
        unused = 'shader S(color In=0,output color A=0){' + 'A+=1.;' * 130 + '}'
        with self.assertRaisesRegex(Unsupported, 'instruction limit'):
            compile_shader(unused, {'In': GraphInput(0)}, {0: ('A', None)})
        too_large = """shader S(color In=0,output color A=0){
                        for (int i=0; i<16; ++i) {
                            for (int j=0; j<16; ++j) {
                                A=sin(cos(sin(cos(A+In))));
                            }
                        }
                     }"""
        with self.assertRaisesRegex(Unsupported, 'expression budget'):
            compile_shader(too_large, {'In': GraphInput(0)}, {0: ('A', None)})
        # This DAG fits the expression budget, yet repeated reads of 30
        # graph leaves require enough reloads to exceed the emitted budget.
        leaves = {f'g{i}': GraphInput(i) for i in range(30)}
        inputs = ','.join(f'color {key}=0' for key in leaves)
        body = ''.join(f'A+={key};' for key in leaves) * 2
        expanded = f'shader S({inputs},output color A=0){{for(int i=0;i<14;++i){{{body}}}}}'
        with self.assertRaisesRegex(Unsupported, 'instruction limit'):
            compile_shader(expanded, leaves, {0: ('A', None)})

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

    def test_screen_differentials_are_local_and_directional(self):
        source = """shader Steps(output vector X=0, output vector Y=0, output color Width=0) {
            X=Dx(P+10000000.0);
            Y=Dy(N)+Dy(I);
            Width=filterwidth(color(u,v,5));
        }"""
        program = compile_shader(source, {}, {0: ('X', None), 4: ('Y', None), 5: ('Width', None)})
        # No large translated positions survive, and no UV is required to
        # differentiate the default UV coordinate.
        self.assertFalse({3, 4, 5, 7, 8} & {row[0] for row in program})
        steps = {90: [.0001, .0002, 0], 93: [.4, 0, 0], 95: [0, .1, 0],
                 96: [3, 12, 0], 97: [4, -5, 0]}
        answer = sample(program, differentials=steps)
        np.testing.assert_allclose(answer[0], steps[90])
        np.testing.assert_allclose(answer[4], [.4, .1, 0])
        np.testing.assert_allclose(answer[5], [5, 13, 0])
        for expr, load, transform in (('Dx(transform("object",P))', 90, 61),
                                      ('Dy(transform("object",N))', 93, 62),
                                      ('Dx(transform("object","world",P))', 90, 64)):
            p = compile_shader('shader Step(output vector V=0){V='+expr+';}', {}, {4: ('V', None)})
            self.assertEqual([row[0] for row in p], [load, transform, 104])

    def test_derivative_chain_rule_and_composition(self):
        upstream = """shader Basis(output color Field=0) {
            Field=color(sin(u*v),pow(u+1.,v),u/(1.+v));
        }"""
        source = """shader Filter(color In=0,output color X=0,output vector Y=0) {
            X=Dx(In);
            Y=Dy(normalize(cross(vector(In),vector(0,0,1))));
        }"""
        program = compile_shader(source, {'In': Link(upstream, {}, 'Field')},
                                 {0: ('X', None), 4: ('Y', None)})
        # Compare with independent, central finite differences in double
        # precision. The GPU computes derivatives at the current point.
        def field(u, v):
            return np.array([np.sin(u*v), (u+1)**v, u/(1+v)])
        def direction(u, v):
            t = np.cross(field(u, v), [0., 0., 1.])
            return t / np.linalg.norm(t)
        def reference(fn, u, v, step):
            du, dv = np.array(step[:2]) * 1e-5
            return (fn(u+du, v+dv) - fn(u-du, v-dv)) / 2e-5
        steps = {96: [.125, -.3, 0], 97: [.5, .25, 0]}
        for u, v in ((.2, .7), (.6, .4), (.03, .08)):
            answer = sample(program, u, v, differentials=steps)
            np.testing.assert_allclose(answer[0], reference(field, u, v, steps[96]), atol=1e-6)
            np.testing.assert_allclose(answer[4], reference(direction, u, v, steps[97]), atol=1e-6)

    def test_derivative_piecewise_edges_uniforms_and_textures(self):
        code = """shader Bands(float Edge=.2, output color Ink=0) {
            Ink=color(Dx(smoothstep(Edge,1,u)), Dx(clamp(u,.25,.75)), Dy(floor(v)));
        }"""
        program = compile_shader(code, {}, {0: ('Ink', None)})
        self.assertNotIn(97, {row[0] for row in program})
        for u, want in ((.1, [0,0,0]), (.6, [1.875,1,0]), (1.2, [0,0,0])):
            got = sample(program, u, differentials={96: [1, 0, 0]})[0]
            np.testing.assert_allclose(got, want)
        paths = []
        mixed = """shader Image(color Tint=0, output color Edge=0) {
            Edge = Dx(Tint) + Dy(texture("file", u*2, 1-v));
        }"""
        program = compile_shader(mixed, {'Tint': Texture(7)}, {0: ('Edge', None)},
                                 texture_lookup=lambda path: paths.append(path) or 17)
        self.assertEqual(paths, ['file'])
        self.assertCountEqual([row[5:] for row in program if row[0] == 2], [(7,-1,0), (7,-1,1)])
        self.assertEqual([row[5] for row in program if row[0] == 75], [17, 17])
        scalar = 'shader T(output float R=0) { R=Dx(texture("a",u,v)); }'
        rows = compile_shader(scalar, {}, {2: ('R', None)}, texture_lookup=lambda path: 8)
        self.assertEqual([row[0] for row in rows[-3:]], [11, 39, 102])
        with self.assertRaisesRegex(Unsupported, 'nested'):
            compile_shader(mixed.replace('Dx(Tint)', 'Dx(Dy(Tint))'), {'Tint': Texture(7)},
                           {0: ('Edge', None)}, texture_lookup=lambda path: 17)

    def test_gradient_branch_selection_and_pruning(self):
        source = """shader Bands(float Gain=3, output color Relief=0, output float Switch=0) {
            float x = (u < .5) ? u*u : v;
            Relief=color(Dx(x), Dy(mix(u,v,v)), filterwidth(Gain));
            Switch=Gain;
        }"""
        program = compile_shader(source, {}, {0: ('Relief', None)})
        steps = {96: [2, 1, 0], 97: [-3, 4, 0]}
        for u in (.2, .8):
            answer = sample(program, u=u, v=.7, differentials=steps)
            # D mix(u,v,v) = du*(1-v) + dv*v + (v-u)*dv.
            np.testing.assert_allclose(answer[0], [4*u if u < .5 else 1, 4.7-4*u, 0], atol=1e-6)
        uniform_only = compile_shader(source, {}, {2: ('Switch', None)})
        self.assertEqual([row[0] for row in uniform_only], [1, 102])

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
            'Ink=trace(P,I);', 'Ink=Dx(Dy(P));', 'Ink=texture("map",u,v);',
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
