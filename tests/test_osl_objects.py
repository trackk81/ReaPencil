"""Material slot layout without a running Maya session."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import osl_objects as objects


def layer(opcode, flags=0):
    return ((0.,) * 16, (1., 1., 1.), .7, 3, -1, -1, (opcode << 24) | flags, .1)


class ObjectSpaceTests(unittest.TestCase):
    def test_face_ranges_and_instance_paths(self):
        path = '|a|mesh'
        other = '|b|mesh'
        targets = [other, path + '.f[0:3]', path + '.f[9]']
        result = objects.split_targets('ns:SG', targets)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0], ('ns:SG', path, targets[1:]))
        self.assertEqual(result[1][1:], (other, [other]))
        self.assertNotEqual(result[1][0], result[0][0])
        self.assertEqual(objects.split_targets('ns:SG', targets[1:] + targets[:1]), result)

    def test_mixed_program_rebinds_headers_only(self):
        layers = (layer(31, 8), layer(0), layer(0), layer(0), layer(0),
                  layer(34), layer(0), layer(34), layer(0), layer(35),
                  layer(30, 3 | (4 << 8)), layer(0), layer(0), layer(27))
        spec = dict(rtx_proj_layers=layers, base_tex_id=41)
        inverse, forward = (2.,) * 16, (3.,) * 16
        self.assertTrue(objects.required(spec))
        variant = objects.rebind(spec, (inverse, forward))
        rebound = variant['rtx_proj_layers']
        self.assertEqual(variant['base_tex_id'], 41)
        for i, entry in enumerate(rebound):
            if i in (0, 5, 7, 10, 11):
                self.assertEqual(entry[0], forward if i == 11 else inverse)
                self.assertEqual(entry[1:], layers[i][1:])
            else:
                self.assertIs(entry, layers[i])
        self.assertIs(spec['rtx_proj_layers'], layers)
        self.assertIs(objects.rebind(variant, (inverse, forward)), variant)

    def test_sampler_info_rebinds_only_object_points_during_motion(self):
        coord, y = 1 << 18, 2 << 20
        layers = (layer(9, coord | y | 2), layer(9, coord | y), layer(9, 1 << 17),
                  layer(32, coord | y | 2), layer(30, 1), layer(0))
        self.assertEqual(list(objects.matrix_slots(layers)), [(0, 0), (4, 0), (5, 1)])
        spec = dict(rtx_proj_layers=layers)
        for frame in (1., 2., -1.):
            inverse, forward = (-frame,) * 16, (frame,) * 16
            spec = objects.rebind(spec, (inverse, forward))
            changed = spec['rtx_proj_layers']
            self.assertEqual(changed[0][0], inverse)
            self.assertEqual(changed[0][1:], layers[0][1:])
            self.assertEqual(changed[1:4], layers[1:4])
            self.assertEqual(changed[4][0], inverse)
            self.assertEqual(changed[5][0], forward)

    def test_uv_and_world_programs_are_not_split(self):
        for layers in ((), (layer(30, (4 << 8) | 2), layer(0)), (layer(27),)):
            spec = dict(rtx_proj_layers=layers)
            self.assertFalse(objects.required(spec))
            self.assertIs(objects.rebind(spec, (None, None)), spec)


if __name__ == '__main__':
    unittest.main()
