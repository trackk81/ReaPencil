"""Byte-bounded LRU for decoded images and evaluated material graphs."""
from collections import OrderedDict


class PixelCache:
    def __init__(self, limit, array_index=None):
        self.limit = limit
        self.bytes_used = 0
        self._array_index = array_index
        self._entries = OrderedDict()

    def __contains__(self, key):
        return key in self._entries

    def __len__(self):
        return len(self._entries)

    def __getitem__(self, key):
        value, _ = self._entries[key]
        self._entries.move_to_end(key)
        return value

    def get(self, key, default=None):
        if key in self._entries:
            return self[key]
        return default

    def __setitem__(self, key, value):
        pixels = value if self._array_index is None else value[self._array_index]
        # A channel or cropped view can keep a much larger allocation alive.
        while hasattr(getattr(pixels, 'base', None), 'nbytes'):
            pixels = pixels.base
        size = getattr(pixels, 'nbytes', 0)
        previous = self._entries.pop(key, None)
        if previous is not None:
            self.bytes_used -= previous[1]
        if size <= self.limit:
            self._entries[key] = (value, size)
            self.bytes_used += size
        self._trim()

    def set_limit(self, limit):
        self.limit = limit
        self._trim()

    def _trim(self):
        while self.bytes_used > self.limit or len(self._entries) > 4096:
            _, (_, size) = self._entries.popitem(last=False)
            self.bytes_used -= size

    def source_view(self):
        # Share only immutable images with the bounded, temporary drag cache.
        child = PixelCache(self.limit, self._array_index)
        for key, (value, _) in self._entries.items():
            if key and key[0] in ('file', 'aiImage'):
                child[key] = value
        return child

    def clear(self):
        self._entries.clear()
        self.bytes_used = 0
