"""Pixel header estimates and bounded texture-work admission without Maya or a codec."""
import ctypes
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reatoon import texture_budget as tb


class TextureEstimateTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)

    def estimate(self, name, header):
        path = Path(self.folder.name, name)
        path.write_bytes(header)
        return tb.estimate_texture(path)

    def test_png_resolution_channels_and_depth(self):
        def png(bits):
            return b'\x89PNG\r\n\x1a\n' + struct.pack('>I4sIIBBBBB', 13, b'IHDR', 8192, 4096, bits, 6, 0, 0, 0)
        peak8, output = self.estimate('texture.png', png(8))
        peak16, out16 = self.estimate('texture.png', png(16))
        self.assertEqual(output, 1024 * 512 * 16)
        self.assertEqual(output, out16)
        self.assertGreater(peak8, 8192 * 4096 * 4)
        self.assertGreater(peak16, peak8)

    def test_jpeg_header_skips_metadata(self):
        jpeg = b'\xff\xd8\xff\xe1' + struct.pack('>H', 102) + bytes(100)
        jpeg += b'\xff\xc2' + struct.pack('>HBHHB', 17, 8, 80, 160, 3)
        self.assertEqual(self.estimate('texture.jpg', jpeg)[1], 160 * 80 * 16)

    def test_flat_exr_channels_and_display_region(self):
        def attr(name, kind, data):
            return name + b'\0' + kind + b'\0' + struct.pack('<I', len(data)) + data
        chan = b'R\0' + struct.pack('<iB3xii', 2, 0, 1, 1) + b'\0'
        attrs = (attr(b'channels', b'chlist', chan) +
                 attr(b'dataWindow', b'box2i', struct.pack('<4i', -10, -5, 89, 94)) +
                 attr(b'displayWindow', b'box2i', struct.pack('<4i', 0, 0, 299, 199)) + b'\0')
        def exr(version):
            return b'v/1\x01' + struct.pack('<I', version) + attrs
        peak, output = self.estimate('single.exr', exr(2))
        self.assertEqual(output, 300 * 200 * 16)
        self.assertGreater(peak, 300 * 200 * 16)
        self.assertEqual(self.estimate('deep.exr', exr(0x800 | 2)), (None, None))

    def test_tiff_and_hdr(self):
        def entry(tag, val):
            return struct.pack('<HHII', tag, 4, 1, val)
        tif = b'II*\0' + struct.pack('<IH', 8, 3) + entry(256, 512) + entry(257, 128) + entry(277, 4)
        hdr = b'#?RADIANCE\nFORMAT=32-bit_rle_rgbe\n\n+X 512 -Y 128\n'
        for name, raw in [('test.tx', tif), ('test.hdr', hdr)]:
            peak, out = self.estimate(name, raw)
            self.assertEqual(out, 512 * 128 * 16)
            self.assertGreaterEqual(peak, 512 * 128 * 32)

    def test_invalid_or_missing_image_is_exclusive(self):
        self.assertEqual(tb.estimate_texture(Path(self.folder.name, 'missing')), (None, None))
        for raw in (b'', b'v/1\x01\x02', b'\xff\xd8\xff\xc0\x00', b'II*\0\0'):
            self.assertEqual(self.estimate('invalid', raw), (None, None))

    def test_work_budget_responds_to_headroom(self):
        mib = 1024 * 1024
        with patch.object(tb, '_available_bytes', side_effect=[320 * mib, 700 * mib, 16_384 * mib, None]):
            self.assertEqual(tb.work_budget_bytes(), 0)
            self.assertGreater(tb.work_budget_bytes(), 0)
            self.assertEqual(tb.work_budget_bytes(), 512 * mib)
            self.assertGreater(tb.work_budget_bytes(), 0)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows memory accounting')
    def test_low_commit_limits_admission_even_if_ram_is_free(self):
        mib = 1024 * 1024
        def report(ptr):
            state = ctypes.cast(ptr, ctypes.POINTER(tb._MemoryStatus)).contents
            state.available_physical = 10_240 * mib
            state.available_virtual = 256_000 * mib
            state.available_commit = 620 * mib
            return 1
        with patch.object(ctypes.windll.kernel32, 'GlobalMemoryStatusEx', side_effect=report):
            self.assertEqual(tb.work_budget_bytes(), 108 * mib)


class AdmissionTests(unittest.TestCase):
    def test_concurrency_and_exclusive_work(self):
        weights = [4, 4, 18, 3, None, 4, 4]
        barrier = threading.Barrier(2, timeout=5)
        lock = threading.Lock()
        active = []
        snapshots = []
        def work(i):
            with lock:
                active.append(i)
                snapshots.append(tuple(active))
            if i in (0, 1, 5, 6):
                barrier.wait()
            with lock:
                active.remove(i)
            return i + 1
        result = dict(tb.weighted_map(work, range(len(weights)), weights.__getitem__, 5, budget=10))
        self.assertEqual(result, {i:i + 1 for i in range(len(weights))})
        self.assertTrue(any(len(active) > 1 for active in snapshots))
        for active in snapshots:
            if any(weights[i] is None or weights[i] > 10 for i in active):
                self.assertEqual(len(active), 1)
            else:
                self.assertLessEqual(sum(weights[i] for i in active), 10)

    def test_empty_input_and_zero_budget(self):
        self.assertEqual(list(tb.weighted_map(str, [], lambda _: None, 3, budget=0)), [])
        self.assertEqual(dict(tb.weighted_map(str, [4, 5], lambda _: None, 3, budget=lambda: 0)), {4:'4', 5:'5'})

    def test_error_surfaces_on_consumer_thread(self):
        def fail(item):
            raise ValueError('decode')
        with self.assertRaisesRegex(ValueError, 'decode'):
            list(tb.weighted_map(fail, [1], lambda _: 7, 1, budget=10))

