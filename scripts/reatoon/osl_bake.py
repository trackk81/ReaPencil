"""Small, bounded bridge to the isolated Arnold process. No Maya imports here.

The host owns the cache, queue and callbacks on its main thread. Each worker
receives only data and returns numeric arrays. A renderer crash or timeout
cannot take down the host's Arnold session.
"""
from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading

import numpy as np

from .texture_cache import PixelCache

WORKER = Path(__file__).with_name("osl_arnold_worker.py")
_MAX_INPUT = 128 * 1024**2
_MAX_WAITING = 192 * 1024**2


@dataclass
class Request:
    executable: str
    data: dict
    arrays: dict
    mesh: dict = field(default_factory=dict)
    digest: str = ""
    size: int = 0
    layout: str = ""


def prepare(executable, arnold, root, source, params, width, height,
            mesh=None, eye=None, programs=(), frame=None, fps=None, bundle=()):
    """Snapshot numeric bindings before the host returns to the event loop."""
    if not (1 <= width <= 2048 and 1 <= height <= 2048):
        raise ValueError('Invalid OSL texture dimensions')
    data = dict(arnold=str(arnold), root=str(root), width=width, height=height,
                params={}, types=source.inputs, output=source.output,
                output_type=source.output_type)
    if bundle:
        if len(bundle) > 7 or (1 + len(bundle)) * width * height * 12 > _MAX_WAITING:
            raise ValueError('OSL output bundle exceeds the preview budget')
        data['bundle'] = [dict(item) for item in bundle]
    job = Request(str(executable), data, {})
    h = hashlib.sha256()

    def store(value):
        if value.nbytes + job.size > _MAX_INPUT:
            raise ValueError('OSL input exceeds the 128 MiB preview budget')
        x = np.array(value, order='C', copy=True)
        if x.dtype.kind not in 'iuf' or not np.isfinite(x).all():
            raise ValueError('Invalid OSL input')
        job.size += x.nbytes
        h.update(str((x.dtype.str, x.shape)).encode())
        h.update(memoryview(x).cast('B'))
        return x

    def bind(name, value):
        if isinstance(value, np.ndarray):
            key = 'input%d.npy' % len(job.arrays)
            job.arrays[key] = store(np.asarray(value, np.float32))
            value = {'array': key}
        elif isinstance(value, str) and value and not value.startswith(('//', chr(92)*2)):
            # A texture republished with the same name should invalidate its
            # bake on the next material sync. Other strings include menus.
            try:
                path = Path(os.path.expandvars(value))
                if path.suffix:
                    stat = (Path(root)/path).stat()
                    h.update(str((name, stat.st_mtime_ns, stat.st_size)).encode())
            except (OSError, ValueError):
                pass
        return value

    def program(src, bindings):
        item = {'params': {k: bind(k, v) for k, v in sorted(bindings.items())}}
        if src.code:
            if len(src.code) > 1024**2:
                raise ValueError('OSL source exceeds 1 MiB')
            item['code'] = src.code
        else:
            path = Path(src.path)
            if path.suffix.lower() not in ('.osl', '.oso'):
                raise ValueError('No Arnold OSL source available')
            stat = path.stat()
            h.update(str((stat.st_mtime_ns, stat.st_size)).encode())
            item['filename'] = str(path)
        return item

    if programs:
        data['programs'] = [program(src, bindings) for src, bindings in programs]
    data.update(program(source, params))
    if frame is not None:
        data.update(frame=frame, fps=fps)
    if mesh:
        data['mesh'] = 'mesh.npz'
        if eye is not None:
            data['eye'] = list(map(float, eye))
        for name, array in sorted(mesh.items()):
            h.update(name.encode())
            job.mesh[name] = store(array)
    payload = json.dumps(data, allow_nan=False, sort_keys=True).encode()
    if len(payload) > 8 * 1024**2:
        raise ValueError('OSL parameters are too large')
    # The stream worker rebinds top-level numeric parameters in place.
    # Keep every other part of the request (including upstream programs,
    # texture bytes, file revisions, camera and mesh) in its graph identity.
    def binding(value):
        if isinstance(value, (int, float, list, tuple)):
            return 'numeric', len(value) if isinstance(value, (list, tuple)) else 1
        if isinstance(value, dict) and 'utility' in value:
            return value['utility'], {k: binding(v) for k, v in value['params'].items()}
        return value

    layout = h.copy()
    fields = {k: binding(v) for k, v in data['params'].items()}
    layout.update(json.dumps(dict(data, params=fields), sort_keys=True).encode())
    job.layout = layout.hexdigest()
    h.update(payload)
    job.size += len(payload)
    job.digest = h.hexdigest()
    return job


class OutputMaps(dict):
    """A single LRU entry for all outputs from one shader evaluation."""

    @property
    def nbytes(self):
        return sum(arr.nbytes for arr in self.values())

    def add(self, item, pixels):
        # Keep full float precision. Constants and replicated scalar maps
        # only occupy one pixel or channel, even for a 2K bake.
        if np.all(pixels == pixels[0, 0]):
            pixels = pixels[:1, :1].copy()
        if (np.array_equal(pixels[..., 0], pixels[..., 1]) and
                np.array_equal(pixels[..., 0], pixels[..., 2])):
            pixels = pixels[..., :1].copy()
        gain = item.get('tangent')
        scale = (1., 1., 1.) if gain is True else tuple(gain or ())
        self[item['output'], scale] = pixels

    def rgb(self, port, scale=()):
        pixels = self.get((port, scale))
        if pixels is None or pixels.shape[-1] == 3:
            return pixels
        return np.broadcast_to(pixels, (*pixels.shape[:2], 3))


def _read_output(output, shape):
    if output.stat().st_size > 12*shape[0]*shape[1] + 4096:
        raise ValueError('Unexpected OSL texture size')
    rgb = np.load(output, allow_pickle=False)
    if rgb.shape != shape or rgb.dtype != np.float32 or not np.isfinite(rgb).all():
        raise ValueError('Invalid OSL texture')
    return rgb


def _inputs(job, folder):
    for name, value in job.arrays.items():
        np.save(folder/name, value, allow_pickle=False)
    if job.mesh:
        np.savez(folder/'mesh.npz', **job.mesh)


def _environment(tmp):
    env = dict(os.environ, MAYA_SKIP_USERSETUP_PY='1', MAYA_APP_DIR=str(tmp))
    for name in ('ARNOLD_PLUGIN_PATH', 'MTOA_EXTENSIONS_PATH',
                 'PYTHONPATH', 'PYTHONHOME', 'MAYA_SCRIPT_PATH'):
        env.pop(name, None)
    return env


def _outputs(folder, data):
    shape = (data['height'], data['width'], 3)
    if not data.get('bundle'):
        return _read_output(folder/'result.npy', shape)
    maps = OutputMaps()
    maps.add(data, _read_output(folder/'result.npy', shape))
    for i, item in enumerate(data['bundle']):
        maps.add(item, _read_output(folder/f'result_{i}.npy', shape))
    return maps


def run(job):
    """Never load custom Maya startup code, user Python packages or project DLLs."""
    with tempfile.TemporaryDirectory(prefix='ReaPencilOSL-') as tmp:
        folder = Path(tmp)
        _inputs(job, folder)
        path = folder/'request.json'
        path.write_text(json.dumps(job.data, allow_nan=False), encoding='utf8')
        env = _environment(tmp)
        args = [job.executable, '-I', '-B', '-X', 'utf8', str(WORKER), path.name]
        timeout = 40 if job.mesh else 25
        if job.data.get('bundle') and max(job.data['width'], job.data['height']) > 1024:
            timeout *= 2
        with (folder/'error.log').open('w+b') as err:
            proc = subprocess.run(args, cwd=tmp, env=env, check=False,
                                  timeout=timeout, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=err,
                                  creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if proc.returncode:
                err.seek(max(0, err.tell()-512))
                msg = err.read().decode('utf8', 'replace').strip().splitlines()
                raise RuntimeError(msg[-1][:250] if msg else 'Arnold OSL worker exited %s' % proc.returncode)
        return _outputs(folder, job.data)


class Baker:
    """Bounded workers, deduplicated by complete source, inputs and geometry."""

    def __init__(self, workers=1):
        self.workers = max(1, min(3, workers))
        self.cache = PixelCache(192 * 1024**2)
        self.failed = OrderedDict()
        self.waiting = OrderedDict()
        self.listeners = {}
        self.latest = {}
        self.displayed = OrderedDict()
        self.running = {}
        self.generation = 0

    def clear(self):
        self.generation += 1
        self.cache.clear()
        self.failed.clear()
        self.waiting.clear()
        self.listeners.clear()
        self.latest.clear()
        self.displayed.clear()

    def cancel(self, slot):
        previous = self.latest.pop(slot, None)
        if previous in self.listeners:
            self.listeners[previous].discard(slot)
            if not self.listeners[previous] and previous in self.waiting:
                self.waiting.pop(previous)
                self.listeners.pop(previous)

    def request(self, job, slot, defer, notify):
        """When defer is None (batch), wait for a complete material before export."""
        key = job.digest
        previous = self.latest.get(slot)
        # Leave the last completed image visible while the artist changes
        # parameters. This lookup retains no additional image data.
        last = self.cache.get(self.displayed.get(slot)) if defer is not None else None
        if previous == key and key in self.listeners:
            self.latest[slot] = key
            return last
        self.cancel(slot)
        if key in self.cache:
            self.displayed[slot] = key
            self.displayed.move_to_end(slot)
            if len(self.displayed) > 4096:
                self.displayed.popitem(last=False)
            return self.cache[key]
        if key in self.failed:
            return None
        if defer is None:
            try:
                rgb = run(job)
            except Exception as exc:
                self._failed(key, str(exc))
                notify({slot}, str(exc))
                return None
            self.cache[key] = rgb
            return rgb
        if key not in self.listeners:
            if (len(self.waiting) >= 1024 or
                    job.size + sum(j.size for j in self.waiting.values()) > _MAX_WAITING):
                # Try again once earlier jobs have completed, without retaining
                # another large mesh or image on this queue.
                self.latest[slot] = None
                return last
            self.waiting[key] = job
            self.listeners[key] = set()
        self.latest[slot] = key
        self.listeners[key].add(slot)
        self._start(defer, notify)
        return last

    def _failed(self, key, error):
        self.failed[key] = error
        if len(self.failed) > 512:
            self.failed.popitem(last=False)

    def _start(self, defer, notify):
        if not self.waiting or len(self.running) >= self.workers:
            return
        key = next(iter(self.waiting))
        job = self.waiting[key]
        # Leave large geometry snapshots and 2K buffers exclusive use of
        # the worker budget. Smaller independent materials can run together.
        large = job.size > 32 << 20 or max(job.data['width'], job.data['height']) > 1024
        if self.running and (large or any(self.running.values())):
            return
        self.waiting.pop(key)
        generation = self.generation
        token = (generation, key)
        self.running[token] = large

        def finish(rgb, error):
            self.running.pop(token)
            try:
                if generation == self.generation:
                    slots = self.listeners.pop(key, set())
                    for slot in slots:
                        self.latest.pop(slot, None)
                    if error:
                        self._failed(key, error)
                    else:
                        self.cache[key] = rgb
                    if slots:
                        notify(slots, error)
                    if not self.waiting and not self.running:
                        retry = {slot for slot, digest in self.latest.items() if digest is None}
                        if retry:
                            self.latest.clear()
                            notify(retry, None)
            finally:
                self._start(defer, notify)

        def worker():
            try:
                rgb = run(job)
            except Exception as exc:
                defer(finish, None, str(exc))
            else:
                defer(finish, rgb, None)

        threading.Thread(target=worker, daemon=True, name='ReaPencilOSL').start()
        if self.waiting:
            self._start(defer, notify)
