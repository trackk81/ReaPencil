"""Short-lived, isolated Arnold sessions for interactive material edits.

Only the Maya thread manages the queue. Each channel owns one subprocess,
one private scratch folder and at most one job. No Maya calls on its thread.
"""
import atexit
from collections import OrderedDict
import json
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time

from . import osl_bake as bake
from .texture_cache import PixelCache


class _Session:
    def __init__(self, job):
        self.tmp = tempfile.TemporaryDirectory(prefix='ReaPencilDrag-')
        self.folder = Path(self.tmp.name)
        self.layout = None
        self.install = job.executable, job.data['arnold']
        self.proc = subprocess.Popen(
            [job.executable, '-I', '-B', '-X', 'utf8', str(bake.WORKER), '--stream'],
            cwd=self.folder, env=bake._environment(self.folder),
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self._lock = threading.Lock()
        # Close stdin and wait for Arnold before TemporaryDirectory's Python
        # exit finalizer attempts to delete its working directory on Windows.
        atexit.register(self.close)

    def render(self, job, size, stop):
        # Never mutate the full-quality job, which can also be cached or queued.
        data = dict(job.data, width=size, height=size, layout=job.layout)
        if self.layout != job.layout:
            bake._inputs(job, self.folder)
        marker = self.folder/'status.json'
        marker.unlink(missing_ok=True)
        (self.folder/'request.json').write_text(json.dumps(data, allow_nan=False), encoding='utf8')
        self.proc.stdin.write(b'run\n')
        self.proc.stdin.flush()
        deadline = time.monotonic() + 15
        while not marker.is_file():
            if stop.wait(.004) or time.monotonic() > deadline:
                raise TimeoutError('Arnold draft interrupted')
            if self.proc.poll() is not None:
                raise RuntimeError('Arnold draft process ended')
        status = json.loads(marker.read_text(encoding='utf8'))
        if not status['ok']:
            raise RuntimeError(status.get('error', 'Arnold draft failed'))
        result = bake._outputs(self.folder, data)
        self.layout = job.layout
        return result

    def close(self):
        with self._lock:
            if self.proc is None:
                return
            self._shutdown()
            self.proc = None
            atexit.unregister(self.close)

    def _shutdown(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        try:
            self.tmp.cleanup()
        except OSError:
            pass  # External scanners can briefly retain a file handle.


class _Channel:
    """Use a quiet process while the artist edits, release it after idle time."""
    def __init__(self):
        self.slot = None
        self.busy = False
        self.stop = threading.Event()
        self.inbox = queue.Queue()
        threading.Thread(target=self._loop, daemon=True, name='ReaPencilDraft').start()

    def close(self):
        self.stop.set()
        self.inbox.put(None)

    def _loop(self):
        session = None
        try:
            while not self.stop.is_set():
                try:
                    item = self.inbox.get(timeout=90 if session else None)
                except queue.Empty:
                    session.close()
                    session = None
                    continue
                if item is None:
                    break
                job, size, defer, done = item
                try:
                    if session and session.install != (job.executable, job.data['arnold']):
                        session.close()
                        session = None
                    if not session:
                        session = _Session(job)
                    result = session.render(job, size, self.stop)
                except Exception:
                    # The full-resolution path has its own error reporting.
                    if session:
                        session.close()
                        session = None
                    result = None
                if not self.stop.is_set():
                    defer(done, result)
                del item, job, done, result
        finally:
            if session:
                session.close()


class Drafts:
    """One in-flight and one latest edit per output group, never a drag backlog."""
    def __init__(self, workers):
        self.limit = max(1, min(3, workers))
        self.channels = []
        self.cache = PixelCache(48 << 20, array_index=1)
        self.waiting = OrderedDict()
        self.running = {}
        self.failed = OrderedDict()
        self.generation = 0

    def clear(self):
        self.generation += 1
        for channel in self.channels:
            channel.close()
        self.channels.clear()
        self.waiting.clear()
        self.running.clear()
        self.cache.clear()
        self.failed.clear()

    def cancel(self, slot):
        self.waiting.pop(slot, None)
        self.running.pop(slot, None)

    def request(self, job, slot, defer, notify, dragging):
        # Return (last usable draft, ready for full-quality refinement).
        size = min(96 if dragging else 256, job.data['width'], job.data['height'])
        key = (job.digest, size)
        old, pixels = self.cache.get(slot, (None, None))
        if (old and old[0] == job.digest and old[1] >= size) or job.layout in self.failed:
            self.cancel(slot)
            return pixels, True
        if self.running.get(slot) == key:
            self.waiting.pop(slot, None)
        else:
            if (len(self.waiting) >= 256 or job.size > 32 << 20
                    or sum(j.size for s, (j, _) in self.waiting.items() if s != slot) + job.size > 96 << 20):
                self.cancel(slot)
                return pixels, True
            self.waiting[slot] = job, size
            self._pump(defer, notify)
        return pixels, False

    def _pump(self, defer, notify):
        for slot in list(self.waiting):
            if slot in self.running:
                continue
            channel = next((c for c in self.channels if not c.busy and c.slot == slot), None)
            if not channel and len(self.channels) < self.limit:
                channel = _Channel()
                self.channels.append(channel)
            if not channel:
                channel = next((c for c in self.channels if not c.busy), None)
            if not channel:
                break
            job, size = self.waiting.pop(slot)
            self._submit(channel, slot, job, size, defer, notify)

    def _submit(self, channel, slot, job, size, defer, notify):
        key, layout, generation = (job.digest, size), job.layout, self.generation
        channel.slot, channel.busy = slot, True
        self.running[slot] = key

        def finish(pixels):
            if generation != self.generation:
                return
            channel.busy = False
            if self.running.get(slot) == key:
                self.running.pop(slot)
                if pixels is None:
                    self.failed[layout] = True
                    if len(self.failed) > 64:
                        self.failed.popitem(last=False)
                else:
                    # Show completed intermediate positions even while a newer
                    # mouse sample is pending. Never wait for the drag to stop.
                    self.cache[slot] = (key, pixels)
                self._pump(defer, notify)
                notify({slot}, None)
            else:
                self._pump(defer, notify)

        channel.inbox.put((job, size, defer, finish))
