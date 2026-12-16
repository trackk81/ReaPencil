"""Check the generated one-sample integrator and the DX12 resource contract."""
import importlib.util
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('build_wavefront', ROOT/'tools/build_wavefront.py')
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


class TestWavefront(unittest.TestCase):
    def test_shared_integrator(self):
        code = builder.generate()
        self.assertNotIn('@fields@', code)
        self.assertNotIn('for (uint s = 0u; s < spp;', code)
        self.assertEqual(code.count('reuseGI('), 1)
        self.assertEqual(code.count('reuseDI('), 1)
        for name in ('rng', 'prevN', 'rayDir', 'inMedium', 'inVolMesh',
                     'rayLambda', 'firstMotionVec', 'toonTransRemain'):
            self.assertIn('state.'+name+'='+name+';', code)
            self.assertIn(name+'=state.'+name+';', code)

    def test_resource_sizes(self):
        code = builder.generate() + (builder.SH/'wave_reservoir.hlsli').read_text(encoding='utf8')
        def size(name):
            body = code.split('struct '+name+' {', 1)[1].split('};', 1)[0]
            fields = re.findall(
                r'\b(?:float|bool|uint)([234]?)\s+(\w+(?:\s*,\s*\w+)*)\s*;', body)
            return sum(4*int(n or '1')*len(names.split(',')) for n, names in fields)
        self.assertLessEqual(size('State'), 496)
        # Check the native stride too, including both packed UV derivative pairs.
        hit_bytes = size('SurfaceHit')
        native = (ROOT/'native/rtx_engine.cpp').read_text(encoding='utf8')
        capacity = int(re.search(r'constexpr uint64_t bytes\[\] = \{496,(\d+),', native).group(1))
        self.assertEqual(hit_bytes, capacity)
        self.assertLessEqual(size('EvalMat')+4, 208)
        self.assertEqual(size('History'), 120)

    def test_queue_partition(self):
        code = builder.generate()
        kernels = dict(re.findall(
            r'void (\w+)\([^)]*SV_DispatchThreadID\) \{(.*?)(?=\n\[numthreads|\Z)', code, re.S))
        for operation, stage in [('traceSssBoundary(', 'Subsurface'),
                                 ('integrateMeshVolumeSegment(', 'Volume'),
                                 ('evalAtmosphericVolume(', 'Volume'),
                                 ('traceShadowTransmittanceRGB(', 'Shadow')]:
            self.assertEqual([k for k, v in kernels.items() if operation in v], [stage])
        self.assertEqual(kernels['Volume'].count('integrateMeshVolumeSegment('), 1)
        self.assertNotIn('hits[id]=hit;', kernels['Shade'])
        self.assertIn('if (gLightCount <= 32u)', code)
        self.assertIn('firstbitlow(candidates)', code)
        self.assertIn('enqueue(5,id)', kernels['Scatter'])
        self.assertIn('enqueue(3,id)', kernels['Intersect'])
        self.assertIn('shadowSlot(id,j)', kernels['Scatter'])
        self.assertNotIn('resumePath(', kernels['Light'])
        self.assertNotIn('resumePath(', kernels['Shadow'])

    def test_sparse_stores(self):
        code = builder.generate()
        self.assertNotIn('@store_', code)
        self.assertEqual(code.count('paths[id]=state;'), 1)
        for stage, keys in (
            ('Volume', ('rng', 'throughput', 'sampleVolFog', 'rayOrig', 'volCrossings')),
            ('Shade', ('firstMotionVec', 'sampleAlbedo', 'radDiff', 'toonTransRemain')),
            ('Scatter', ('rng', 'throughput', 'giOrigin', 'giEligible', 'medIor')),
            ('Subsurface', ('rng', 'throughput', 'rayOrig', 'rayDir', 'radDiff', 'radSpec')),
        ):
            kernel = code.split('void '+stage+'(')[1].split('[numthreads')[0]
            for key in keys + ('bounce', 'justCrossedVol'):
                self.assertIn(f'paths[id].{key}=state.{key};', kernel, stage)

    def test_shadow_bounds(self):
        # Even when every eligible area sample casts shadows there must
        # be a free slot for the sky. Large light sets use two reservoirs.
        for lights in range(1, 64):
            for limit in (4, 6, 8):
                samples = (lights * 2 if lights <= 4 else
                           lights if lights <= limit else 4 + 1 + 2)
                self.assertLessEqual(samples + 1, 9)
        header = (builder.SH / 'wave_queues.hlsli').read_text(encoding='utf8')
        self.assertIn('SHADOW_SLOTS=9', header)
        self.assertIn('enqueue(6,slot)', header)
        for pixels in (1, 63, 64, 65, 1920*1080, 65535*64):
            groups = (pixels*9 + 63)//64
            x = min(groups, 65535)
            y = (groups+65534)//65535
            self.assertGreaterEqual(x*y*64, pixels*9)
            self.assertLessEqual(y, 9)

    def test_volume_specialization(self):
        source = builder.generate()
        variant = builder.uniform_volume(source)
        self.assertIn('void VolumeUniform(', variant)
        self.assertIn('const bool hasNoise = false;', variant)
        self.assertIn('bool hasNoise = (vm.transProjLayer >= 0);', source)
        self.assertIn('if (!didAtmoVol && bounce == 0u && gVolFogMode != 0u)', source)
        for call in ('integrateMeshVolumeSegment(', 'evalVolumeDirectLights(',
                     'evalMeshVolumeDirectLights(', 'traceShadowTransmittanceRGB('):
            self.assertEqual(variant.count(call), source.count(call))
        with self.assertRaises(ValueError):
            builder.uniform_volume(variant)

    def test_boundary_and_guide_writes(self):
        source = builder.generate()
        intersect = source.split('void Intersect(')[1].split('[numthreads')[0]
        self.assertIn('if(boundary && !inside)', intersect)
        self.assertIn('crossings<8u && wfIter+1<gMaxBounces+10', intersect)
        self.assertIn('enqueue(1-q,id)', intersect)
        shade = source.split('void Shade(')[1].split('[numthreads')[0]
        self.assertIn('bool guides=primary || state.passGuideThrough;', shade)
        self.assertIn('paths[id].firstNormal=', shade.split('if(guides){')[1].split('}')[0])
        self.assertIn('paths[id].firstMotionVec=', shade.split('if(primary){')[1].split('}')[0])
        self.assertNotIn('paths[id].prevN=', shade)
        self.assertNotIn('paths[id].camRayOrig=', shade)

    def test_group_paths_rank(self):
        # Match the 8 mask words per key, including an incomplete final block.
        for count in (1, 31, 32, 33, 127, 255, 256):
            for keys in ([31]*count, [(i*23 ^ (i//7)) % 32 for i in range(count)]):
                masks = [[0]*8 for _ in range(32)]
                for i, key in enumerate(keys):
                    masks[key][i//32] |= 1 << (i%32)
                sizes = [sum(bin(w).count('1') for w in row) for row in masks]
                result = [None]*count
                for i, key in enumerate(keys):
                    words = masks[key][:i//32+1]
                    words[-1] &= (1 << (i%32))-1
                    index = sum(sizes[:key]) + sum(bin(w).count('1') for w in words)
                    self.assertIsNone(result[index])
                    result[index] = i
                self.assertEqual(result, sorted(range(count), key=keys.__getitem__))

    def test_compiled_kernels(self):
        for name in ('Generate','Intersect','Shade','Light','Resolve','Schedule',
                     'Volume','Subsurface','Shadow','Scatter','GroupPaths','VolumeUniform'):
            with (builder.SH/('wave'+name+'.dxil')).open('rb') as f:
                self.assertEqual(f.read(4), b'DXBC', name)

