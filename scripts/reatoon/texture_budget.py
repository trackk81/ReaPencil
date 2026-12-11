"""Admission estimates for viewport texture work. Header inspection never decodes pixels."""
import ctypes
import os
import re
import struct
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait


_MIB = 1024 * 1024
_MAX_WORK = 512 * _MIB
_MAX_HEADER = 256 * 1024
_JPEG_SOF = {0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf}


class _MemoryStatus(ctypes.Structure):
    _fields_ = [('length', ctypes.c_uint32), ('load', ctypes.c_uint32)] + [
        (name, ctypes.c_uint64) for name in (
            'physical', 'available_physical', 'commit', 'available_commit',
            'virtual', 'available_virtual', 'extended',
        )
    ]


def _available_bytes():
    if os.name == 'nt':
        state = _MemoryStatus()
        state.length = ctypes.sizeof(state)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(state)):
            # ullAvailPageFile is remaining commitment available to this process.
            return min(state.available_physical, state.available_commit, state.available_virtual)
    else:
        try:
            return os.sysconf('SC_AVPHYS_PAGES') * os.sysconf('SC_PAGE_SIZE')
        except (AttributeError, OSError, ValueError):
            pass
    return None


def work_budget_bytes():
    """Re-sample memory pressure at admission time, leaving room for the Maya scene."""
    available = _available_bytes()
    if available is None:
        return 128 * _MIB
    return max(0, min(_MAX_WORK, available // 4, available - 512 * _MIB))


def _jpeg_info(f):
    f.seek(2)
    while f.tell() < _MAX_HEADER and f.read(1) == b'\xff':
        marker = f.read(1)
        while marker == b'\xff' and f.tell() < _MAX_HEADER:
            marker = f.read(1)
        if not marker or marker in (b'\xda', b'\xd9'):
            return None
        length, = struct.unpack('>H', f.read(2))
        if length < 2:
            return None
        if marker[0] in _JPEG_SOF and length >= 8:
            bits, h, w, channels = struct.unpack('>BHHB', f.read(6))
            # JPEG progressive decode may keep coefficient blocks as well as the QImage.
            return w, h, max(12, 4 + channels * 2 * ((bits + 7) // 8))
        f.seek(length - 2, 1)
    return None


def _exr_info(f):
    # Only flat, single-part EXRs have one bounded pixel footprint.
    f.seek(4)
    version, = struct.unpack('<I', f.read(4))
    if version & (0x800 | 0x1000):
        return None
    data = f.read(_MAX_HEADER)
    pos = 0
    channels = None
    data_size = None
    display_size = None
    while pos < len(data) and data[pos]:
        end = data.index(0, pos)
        name = data[pos:end]
        pos = data.index(0, end + 1) + 1  # skip attribute type
        size, = struct.unpack_from('<I', data, pos)
        start = pos + 4
        pos = start + size
        if pos > len(data):
            return None
        if name in (b'dataWindow', b'displayWindow') and size == 16:
            x0, y0, x1, y1 = struct.unpack_from('<4i', data, start)
            dims = (x1 - x0 + 1, y1 - y0 + 1)
            if min(dims) <= 0:
                return None
            if name == b'dataWindow':
                data_size = dims
            else:
                display_size = dims
        elif name == b'channels':
            p = start
            channels = 0
            while p < pos and data[p]:
                p = data.index(0, p, pos) + 1 + 16  # type, pLinear/padding, x/y sampling
                channels += 1
            if p != pos - 1:
                return None
    if not channels or not data_size or pos >= len(data):
        return None
    w, h = data_size
    if display_size:
        w, h = max(w, display_size[0]), max(h, display_size[1])
    return w, h, max(32, 8 * channels)  # codec pixels plus float MImage


def _tiff_info(f, head):
    # Read dimensions and channel count from scalar SHORT/LONG tags in the first IFD.
    endian = '<' if head[:2] == b'II' else '>'
    offset, = struct.unpack_from(endian + 'I', head, 4)
    f.seek(offset)
    count, = struct.unpack(endian + 'H', f.read(2))
    if count * 12 > _MAX_HEADER:
        return None
    entries = f.read(count * 12)
    if len(entries) != count * 12:
        return None
    values = {}
    for tag, kind, amount, raw in struct.iter_unpack(endian + 'HHI4s', entries):
        if kind in (3, 4) and amount == 1 and tag in (256, 257, 277):
            values[tag], = struct.unpack_from(endian + ('H' if kind == 3 else 'I'), raw)
    if 256 in values and 257 in values:
        return values[256], values[257], max(32, values.get(277, 4) * 8)
    return None


def _image_info(f, path):
    head = f.read(64)
    if head.startswith(b'\x89PNG\r\n\x1a\n') and head[12:16] == b'IHDR':
        w, h, bits = struct.unpack_from('>IIB', head, 16)
        return w, h, 16 if bits > 8 else 8
    if head.startswith(b'\xff\xd8'):
        return _jpeg_info(f)
    if head.startswith(b'v/1\x01'):
        return _exr_info(f)
    if head.startswith((b'#?RADIANCE', b'#?RGBE')):
        f.seek(0)
        match = re.search(rb'(?m)^[-+]([XY])\s+(\d+)\s+[-+]([XY])\s+(\d+)[ \t]*\r?$', f.read(_MAX_HEADER))
        if match and match[1] != match[3]:
            dims = {match[1]: int(match[2]), match[3]: int(match[4])}
            return dims[b'X'], dims[b'Y'], 32
    if head.startswith((b'II*\x00', b'MM\x00*')):
        return _tiff_info(f, head)
    if head.startswith(b'BM'):
        dib_size, = struct.unpack_from('<I', head, 14)
        if dib_size == 12:
            w, h = struct.unpack_from('<HH', head, 18)
        elif dib_size >= 40:
            w, h = struct.unpack_from('<ii', head, 18)
        else:
            return None
        return w, abs(h), 8
    if os.path.splitext(path)[1].lower() == '.tga' and len(head) >= 18 and head[2] in (1, 2, 3, 9, 10, 11):
        w, h = struct.unpack_from('<HH', head, 12)
        return w, h, 8
    return None


def estimate_texture(path):
    """Return (estimated peak decode bytes, retained RGBA32F bytes), or (None, None)."""
    try:
        with open(path, 'rb') as f:
            info = _image_info(f, path)
        if info is None:
            return None, None
        w, h, bytes_per_source_pixel = info
        if w < 1 or h < 1:
            return None, None
        scale = min(1.0, 1024.0 / max(w, h))
        # Match both viewport decoders' resize tolerance, including 1025 px inputs.
        nw, nh = (max(1, round(w * scale)), max(1, round(h * scale))) if scale < .999 else (w, h)
        output = nw * nh * 16
        # Reduced QImage/float intermediate, conversion temporaries, and final RGBA32F.
        peak = w * h * bytes_per_source_pixel + output * 4 + _MIB
        return peak, output
    except (OSError, ValueError, OverflowError, struct.error):
        return None, None


def weighted_map(function, items, estimate, max_workers, *, budget=None):
    """Yield (item, result) on the caller's thread. Oversize/unknown work runs alone.

    estimate(item) returns bytes or None. budget is a byte limit or a callable
    sampled before each admission. The iterator holds at most one lookahead.
    """
    if budget is None:
        budget = work_budget_bytes
    workers = max(1, int(max_workers))
    iterator = iter(items)
    end = object()
    pending = {}
    reserved = 0
    exclusive = False
    job = next(iterator, end)
    cost = estimate(job) if job is not end else None
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while job is not end or pending:
            while job is not end and len(pending) < workers and not exclusive:
                limit = max(0, int(budget() if callable(budget) else budget))
                if cost is not None and cost < 0:
                    raise ValueError('Estimated work bytes must be non-negative')
                if pending and (cost is None or reserved + cost > limit):
                    break
                exclusive = cost is None or cost > limit
                future = pool.submit(function, job)
                pending[future] = job, cost
                reserved += cost or 0
                del future
                job = next(iterator, end)
                cost = estimate(job) if job is not end else None

            completed, unfinished = wait(pending, return_when=FIRST_COMPLETED)
            del unfinished
            while completed:
                future = completed.pop()
                item, weight = pending.pop(future)
                reserved -= weight or 0
                yield item, future.result()
                del item, future
            if not pending:
                exclusive = False

