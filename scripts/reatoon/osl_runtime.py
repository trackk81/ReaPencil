"""Evaluate OSL which cannot be expressed by the GPU interpreter.

Only uniform and UV graphs are sampled outside the real scene. The executable
uses the installed Arnold runtime in its own process, never Maya's universe.
All DAG reads, texture uploads and refresh callbacks stay on the main thread.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import queue
import re
import struct
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

from . import osl_vm as vm


class SceneRequired(RuntimeError):
    """These results require real scene data and cannot use a synthetic UV grid."""


class Pending(RuntimeError):
    """The viewport will re-extract this material when its result is ready."""


@dataclass(frozen=True)
class Layer:
    bytecode: str
    # (OSL name, type, value), where a link value is (prior layer, output).
    params: tuple


@dataclass(frozen=True)
class Request:
    header: bytes
    layers: tuple
    outputs: tuple
    width: int
    height: int
    key: str


def _string(s):
    data = s.encode('utf-8')
    if len(data) > 65536 or b'\0' in data:
        raise ValueError('Invalid OSL string')
    return struct.pack('<I', len(data)) + data


def make_request(layers, outputs, resolution=512, searchpath='', dependencies=()):
    """Build the whole connected OSL DAG in dependency order. Never sample P/N
    on a dummy object or substitute a constant for live shading inputs.
    """
    if not layers or len(layers) > 64 or not outputs or len(outputs) > 32:
        raise SceneRequired('OSL graph size or output type')
    uv = set()
    h = hashlib.sha256(b'RP_OSL_RUNTIME_1')
    payload = bytearray(_string(searchpath))
    for i, layer in enumerate(layers):
        shader, _, symbols, _ = vm.parse_oso(layer.bytecode)
        for sym in symbols:
            if sym.kind == 'global':
                if sym.name not in ('u', 'v'):
                    raise SceneRequired(f'{shader} uses {sym.name}')
                uv.add(sym.name)
            if sym.vtype == 'closure':
                raise SceneRequired(f'{shader} uses closures')
        # Include parameter initializer sections as well as ___main___.
        for op in re.findall(r'(?m)^[ \t]*([a-zA-Z_]\w*)\b', layer.bytecode):
            if op in {'trace', 'getattribute', 'getmessage', 'setmessage', 'closure',
                      'pointcloud_write', 'pointcloud_search', 'pointcloud_get',
                      'raytype', 'getmatrix', 'transform', 'transformv', 'transformn',
                      'backfacing', 'calculatenormal', 'area', 'gettextureinfo3d', 'texture3d',
                      'get_userdata', 'surfacearea', 'dict_find', 'dict_next', 'dict_value',
                      'printf', 'fprintf', 'error', 'warning', 'exitmessage'}:
                raise SceneRequired(f'{shader} uses {op}')
        if len(layer.params) > 512:
            raise SceneRequired('Too many OSL parameters')
        h.update(hashlib.sha256(layer.bytecode.encode('utf-8')).digest())
        payload += struct.pack('<I', len(layer.params))
        for name, kind, value in layer.params:
            payload += _string(name) + _string(kind)
            if kind == 'link':
                index, output = value
                if index < 0 or index >= i:
                    raise ValueError('Invalid OSL graph order')
                payload += struct.pack('<I', index) + _string(output)
            elif kind == 'string':
                payload += _string(value)
            elif kind == 'int':
                payload += struct.pack('<i', int(value))
            elif kind == 'float':
                payload += struct.pack('<f', value)
            elif kind in vm._VEC3_TYPES:
                payload += struct.pack('<3f', *value)
            else:
                raise SceneRequired(f'{name} has unsupported input type {kind}')
    resolution = max(2, min(2048, int(resolution)))
    width = resolution if 'u' in uv else 1
    height = resolution if 'v' in uv else 1
    if width * height * len(outputs) > 16777216:
        raise SceneRequired('OSL texture output budget exceeded')
    payload += struct.pack('<I', len(outputs))
    for name, kind in outputs:
        if kind not in vm._VEC3_TYPES and kind not in vm._SCALAR_TYPES:
            raise SceneRequired(f'{name} has unsupported output type {kind}')
        payload += _string(name)
    header = struct.pack('<4I', 0x314f5052, width, height, len(layers)) + bytes(payload)
    h.update(header)
    h.update(repr(tuple(outputs)).encode('utf-8'))
    h.update(repr(tuple(dependencies)).encode('utf-8'))
    compiler = vm.find_oslc()
    files = [Path(__file__).resolve().parents[2] / 'plug-ins/2025/ReaPencilOsl.exe']
    if compiler:
        files.append(Path(compiler).with_name('ai.dll'))
    for path in files:
        if path.is_file():
            stat = path.stat()
            h.update(repr((str(path), stat.st_size, stat.st_mtime_ns)).encode('utf-8'))
    return Request(header, tuple(layers), tuple(outputs), width, height, h.hexdigest())


def evaluate(req):
    """Run in a disposable folder. Accept only a complete, finite RGB buffer."""
    import numpy as np
    exe = Path(__file__).resolve().parents[2] / 'plug-ins/2025/ReaPencilOsl.exe'
    oslc = vm.find_oslc()
    if not exe.is_file() or not oslc or not Path(oslc).with_name('ai.dll').is_file():
        raise RuntimeError('ReaPencilOsl.exe or Arnold for Maya is missing')
    env = os.environ.copy()
    env['PATH'] = str(Path(oslc).parent) + os.pathsep + env.get('PATH', '')
    env.pop('ARNOLD_PLUGIN_PATH', None)
    env.pop('OSL_SHADER_PATH', None)
    with tempfile.TemporaryDirectory(prefix='rp_osl_eval_') as folder:
        folder = Path(folder)
        (folder / 'request.bin').write_bytes(req.header)
        for i, layer in enumerate(req.layers):
            (folder / f'rp_osl_{i}.oso').write_bytes(layer.bytecode.encode('utf-8'))
        proc = subprocess.run([str(exe)], cwd=folder, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=45,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        log = (proc.stderr + proc.stdout).decode('utf-8', errors='replace')
        errors = [v for v in log.splitlines() if 'ERROR' in v or 'ReaPencil OSL:' in v
                  or 'could not set ' in v or 'failed to find shader' in v]
        path = folder / 'result.bin'
        count = len(req.outputs) * req.height * req.width * 3
        if proc.returncode or errors or not path.exists() or path.stat().st_size != count * 4:
            detail = ' '.join(errors)[:420] or f'OSL worker exited ({proc.returncode})'
            raise RuntimeError(detail)
        pixels = np.fromfile(path, dtype='<f4').reshape(len(req.outputs), req.height, req.width, 3)
        if not np.isfinite(pixels).all():
            raise ValueError('Invalid OSL pixel data')
        return pixels


# Only the main thread reads these dictionaries. Jobs are throttled and
# coalesced by shader content, including parameter values and upstream nodes.
_cache = OrderedDict()
_jobs = OrderedDict()
_running = set()
_waiting = {}
_done = queue.Queue()
_timer = None
_errors = {}
_MAX_BYTES = 128 << 20
_epoch = 0


def _cache_put(key, pixels):
    _cache[key] = pixels
    while len(_cache) > 1 and (len(_cache) > 256 or sum(v.nbytes for v in _cache.values()) > _MAX_BYTES):
        _cache.popitem(last=False)


def _worker(req, epoch):
    try:
        _done.put((epoch, req.key, evaluate(req), None))
    except Exception as exc:
        _done.put((epoch, req.key, None, str(exc)))


def _poll():
    touched = set()
    while True:
        try:
            epoch, key, pixels, error = _done.get_nowait()
        except queue.Empty:
            break
        _running.discard((epoch, key))
        if epoch != _epoch:
            continue
        if error:
            if len(_errors) >= 256:
                _errors.pop(next(iter(_errors)))
            _errors[key] = (time.monotonic(), error)
        else:
            _cache_put(key, pixels)
        for node, pending in list(_waiting.items()):
            if pending == key:
                _waiting.pop(node)
                touched.add(node)
    while _jobs and len(_running) < 2:
        key, req = _jobs.popitem(last=False)
        if key not in _waiting.values():
            continue
        _running.add((_epoch, key))
        threading.Thread(target=_worker, args=(req, _epoch), name='ReaPencilArnoldOSL',
                         daemon=True).start()
    if not _running and not _jobs and _timer is not None:
        _timer.stop()
    if touched:
        from . import toon_viewport
        toon_viewport._invalidate_osl_nodes(touched)


def cancel(node):
    _waiting.pop(node, None)


def reset():
    global _epoch
    _epoch += 1
    _waiting.clear()
    _jobs.clear()
    _errors.clear()
    _cache.clear()


def request_pixels(req, node=None):
    """For batch/standalone calls wait for the result. In an interactive
    viewport, debounce edits and never call Arnold on the UI thread.
    """
    global _timer
    if node:
        _waiting.pop(node, None)
    if req.key in _cache:
        _cache.move_to_end(req.key)
        return _cache[req.key]
    if req.key in _errors:
        when, msg = _errors[req.key]
        if time.monotonic() - when < 30:
            raise RuntimeError(msg)
        _errors.pop(req.key)
    if not node:
        pixels = evaluate(req)
        _cache_put(req.key, pixels)
        return pixels
    from PySide6 import QtCore
    if _timer is None:
        _timer = QtCore.QTimer()
        _timer.setInterval(65)
        _timer.timeout.connect(_poll)
    _waiting[node] = req.key
    active = set(_waiting.values())
    for old in tuple(_jobs):
        if old not in active:
            _jobs.pop(old)
    if (_epoch, req.key) not in _running:
        _jobs[req.key] = req
    if not _timer.isActive():
        _timer.start()
    raise Pending(f'{node} · Arnold OSL')


def make_opacity(req, pixels, upload, node, output):
    """Use a native type-2 probe so camera, shadow, playback and GI rays see
    the same OSL mask. Their hit shaders share this input, not a full VM.
    """
    import numpy as np
    from .shader_graph_compiler import VmGraphBuilder
    selected = [i for i, (name, _) in enumerate(req.outputs) if name == output]
    if len(req.outputs) != 1 and not selected:
        raise SceneRequired('Ambiguous OSL opacity output')
    idx = selected[0] if selected else 0
    name, kind = req.outputs[idx]
    rgb = pixels[idx]
    rgba = np.ones((req.height, req.width, 4), dtype=np.float32)
    rgba[..., :3] = rgb
    tex = upload(rgba, node, name, req.key)
    if tex < 0:
        raise SceneRequired('OSL opacity texture upload failed')
    b = VmGraphBuilder('ArnoldOpacity')
    slot = b.add_param('Mask', 'color', (1., 1., 1.))
    reg = b.alloc_reg()
    # Both native hit interpreters use sub=1 for a vector copy. Mode 3
    # never runs in the main material VM or the JIT material dispatch.
    b.emit(vm.OP_ASSIGN, reg, slot, sub_op=1)
    b.output_regs[name] = (reg, kind)
    prog = b.finalize()
    prog.runtime_key = req.key
    prog.runtime_probes = (dict(type=2, flags=0, samples=int(tex), target_param_slot=0,
                                param0=(1., 1., 0., 0.), param1=(0., 0., 0., 0.),
                                white=(1., 1., 1., 0.), black=(0., 0., 0., 0.)),)
    return prog


def make_program(req, pixels, upload, node):
    """Bridge sampled results back into ordinary ReaPencil GPU stages. Keep
    changing colours and texture IDs out of the JIT cache key.
    """
    import numpy as np
    from .shader_graph_compiler import VmGraphBuilder
    b = VmGraphBuilder('ArnoldOSL')
    means = {}
    for idx, (name, kind) in enumerate(req.outputs):
        rgb = pixels[idx]
        dest = b.alloc_reg()
        means[name] = tuple(float(x) for x in rgb.mean(axis=(0, 1), dtype=np.float64))
        if req.width == 1 and req.height == 1:
            val = b.add_param(f'_sample{idx}', kind, means[name])
            b.emit(vm.OP_ASSIGN, dest, val)
        else:
            rgba = np.ones((req.height, req.width, 4), dtype=np.float32)
            rgba[..., :3] = rgb
            tex = upload(rgba, node, name, req.key)
            if tex < 0:
                raise RuntimeError('OSL texture upload failed')
            slot = b.add_param(f'_texture{idx}', 'float', (tex, tex, tex))
            b.emit(vm.OP_TEXTURE, dest, slot, vm.GLOBAL_IDS['u'], vm.GLOBAL_IDS['v'], sub_op=2)
        b.output_regs[name] = (dest, kind)
    b.emit(vm.OP_RET)
    prog = b.finalize()
    prog.runtime_means = means
    prog.runtime_key = req.key
    return prog
