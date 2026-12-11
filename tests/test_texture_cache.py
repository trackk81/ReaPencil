"""Regression coverage for viewport pixel ownership and cache eviction."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from reatoon.texture_cache import PixelCache


def pixels(size, base=None):
    return SimpleNamespace(nbytes=size, base=base)


class PixelCacheTests(unittest.TestCase):
    def test_lru_and_replacement(self):
        cache = PixelCache(8)
        cache["a"] = pixels(4)
        cache["b"] = pixels(4)
        self.assertEqual(cache.get("a").nbytes, 4)
        cache["c"] = pixels(3)
        self.assertNotIn("b", cache)
        self.assertIn("a", cache)
        cache["a"] = pixels(9)
        self.assertNotIn("a", cache)
        self.assertEqual(cache.bytes_used, 3)

    def test_graph_view_charges_the_owner(self):
        cache = PixelCache(100, array_index=1)
        cache["view"] = (None, pixels(4, base=pixels(96)), "signature")
        self.assertEqual(cache.bytes_used, 96)
        cache.set_limit(95)
        self.assertNotIn("view", cache)
        self.assertEqual(cache.bytes_used, 0)

    def test_zero_budget_keeps_scalar_entries_and_clear_resets_size(self):
        cache = PixelCache(0, array_index=1)
        cache["image"] = (None, pixels(4))
        cache["color"] = ((0.5, 0.5, 0.5), None)
        self.assertIsNone(cache.get("image"))
        self.assertIn("color", cache)
        cache.clear()
        self.assertEqual((len(cache), cache.bytes_used), (0, 0))
