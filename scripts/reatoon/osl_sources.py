"""Source tracking and backend selection for MtoA OSL nodes."""
from __future__ import annotations

import hashlib
from functools import lru_cache
import os
from pathlib import Path
import re

from . import osl_runtime as rt
from . import osl_vm as vm

_files = {}
_timer = None
_status = {}


RESOLUTION_OPT = 'reaPencilPreviewOslResolution'
RESOLUTIONS = (256, 512, 1024, 2048)


def resolution():
    from maya import cmds
    value = cmds.optionVar(q=RESOLUTION_OPT) if cmds.optionVar(exists=RESOLUTION_OPT) else 512
    return value if value in RESOLUTIONS else 512


def set_resolution(value):
    from maya import cmds
    from . import toon_viewport as tv
    if value not in RESOLUTIONS:
        raise ValueError('Invalid OSL sampling resolution')
    cmds.optionVar(intValue=(RESOLUTION_OPT, value))
    tv._invalidate_osl_nodes([n for n, (route, _) in _status.items()
                              if route in ('Arnold UV', 'Compiling', 'Error')])


def require_scene(node, reason):
    rt.cancel(node)
    _status[node] = ('Arnold scene', reason)
    raise rt.SceneRequired(reason)


def status():
    """Snapshot for the viewport and support diagnostics, keyed by Maya node."""
    return dict(_status)


def _stamp(path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _poll_files():
    from . import toon_viewport as tv
    dirty = set()
    for name, paths in list(_files.items()):
        if name not in tv._node_to_sgs:
            _files.pop(name, None)
            continue
        for path, old in list(paths.items()):
            new = _stamp(path)
            if old != new:
                paths[path] = new
                dirty.add(name)
    if not _files:
        _timer.stop()
    if dirty:
        tv._invalidate_osl_nodes(dirty)


def _track(node, paths):
    global _timer
    if not paths:
        _files.pop(node, None)
        return
    _files[node] = {p: _stamp(p) for p in paths}
    from PySide6 import QtCore
    if _timer is None:
        _timer = QtCore.QTimer()
        _timer.setInterval(550)
        _timer.timeout.connect(_poll_files)
    if not _timer.isActive():
        _timer.start()


def reset():
    if _timer is not None:
        _timer.stop()
    _files.clear()
    _status.clear()
    rt.reset()


def _read(node, scene, include_dirs, watch):
    cmds = scene.cmds
    def attr(name):
        try:
            if cmds.attributeQuery(name, node=node, exists=True):
                value = cmds.getAttr(node + '.' + name)
                if isinstance(value, str):
                    return value
        except RuntimeError:
            pass
        return ''
    src = attr('code')
    inc = list(include_dirs or ())
    files = []
    scene_path = cmds.file(q=True, sn=True)
    if scene_path:
        parent = Path(scene_path).parent
        inc.append(str(parent))
        for sub in ('src', 'osl', 'shaders'):
            inc.extend(str(d / sub) for d in (parent, parent.parent))
    if not src.strip():
        value = next((v for v in map(attr, ('filename', 'shader', 'oslPath', 'file', 'shadername')) if v), '')
        if not value:
            raise ValueError(f'{node} has no compiled OSL source')
        path = Path(os.path.expandvars(value)).expanduser()
        if not path.is_absolute() or not path.suffix:
            roots = ([''] if path.is_absolute() else
                     [cmds.workspace(q=True, rootDirectory=True)] + vm._collect_include_dirs(inc))
            candidates = [Path(root) / (str(path) + suffix) for root in roots
                          for suffix in (('',) if path.suffix else ('.osl', '.oso', ''))]
            path = next((p for p in candidates if p.is_file()), candidates[0])
        path = path.resolve()
        files.append(path)
        if watch:
            _track(node, files)
        src = path.read_text(encoding='utf-8-sig')
        if path.suffix.lower() == '.oso':
            return src, hashlib.sha256(src.encode('utf8')).hexdigest()[:24], files
        inc.insert(0, str(path.parent))
    if '#include' in src or re.search(r'#\s+include', src):
        files.extend(path for path, _ in vm.include_files(src, vm._collect_include_dirs(inc),
                                                          include_missing=watch))
    if watch:
        _track(node, files)
    oso, key = vm.compile_osl_code_to_oso(src, include_dirs=inc)
    return oso, key, files


def _request(node, source, scene, include_dirs, watch):
    layers, index, visiting = [], {}, set()
    files = set()
    search = []
    cmds = scene.cmds
    root = cmds.workspace(q=True, rootDirectory=True)
    if root:
        search.extend((os.path.join(root, 'sourceimages'), root))

    def visit(current, data=None):
        if current in visiting or len(visiting) >= 64:
            raise rt.SceneRequired(f'{node} cyclic or excessively deep graph')
        if current in index:
            return index[current]
        visiting.add(current)
        oso, key, paths = data or _read(current, scene, include_dirs, watch)
        files.update(paths)
        search.extend(str(p.parent) for p in paths)
        params = []
        _, _, symbols, _ = vm.parse_oso(oso)
        init = set(re.findall(r'(?m)^\s*code\s+(\w+)', oso))
        for sym in symbols:
            if sym.kind == 'const' and sym.vtype == 'string':
                _texture_dependency(sym.default_val, search, files)
            if sym.kind != 'param':
                continue
            name, kind = sym.name, sym.vtype
            attr = scene._match_maya_osl_attr(current, name)
            if not attr:
                continue  # retain the bytecode default
            upstream, out, _ = scene._src_plug(current, attr)
            if upstream and scene._node_type(upstream) == 'aiOslShader':
                output = scene._normalize_osl_output_attr(upstream, out)
                params.append((name, 'link', (visit(upstream), output)))
                continue
            if upstream and scene._has_shading_time_upstream(upstream):
                raise rt.SceneRequired(f'{current}.{attr} depends on {upstream}')
            if kind == 'string':
                value = cmds.getAttr(f'{current}.{attr}') or ''
                if not isinstance(value, str):
                    value = cmds.getAttr(f'{current}.{attr}', asString=True)
                _texture_dependency(value, search, files)
            elif kind in vm._VEC3_TYPES or kind in vm._SCALAR_TYPES:
                default = vm._val_to_float4(kind, sym.default_val)[:3]
                if upstream:
                    ok, rgb = scene.eval_static_value(current, attr, default)
                    if not ok:
                        raise rt.SceneRequired(f'{current}.{attr} requires a shading context')
                else:
                    rgb = scene._get_vec3_raw(current, attr, default)
                value = tuple(rgb) if kind in vm._VEC3_TYPES else rgb[0]
            else:
                continue
            if name not in init or upstream or value != sym.default_val:
                params.append((name, kind, value))
        visiting.remove(current)
        index[current] = len(layers)
        layers.append(rt.Layer(oso, tuple(params)))
        return index[current]

    visit(node, source)
    if watch:
        _track(node, files)
    _, _, symbols, _ = vm.parse_oso(source[0])
    outputs = [(z.name, z.vtype) for z in symbols if z.kind == 'oparam' and z.vtype != 'string']
    return rt.make_request(layers, outputs, resolution=resolution(),
                           searchpath=os.pathsep.join(dict.fromkeys(search)),
                           dependencies=sorted((str(f), _stamp(f)) for f in files))


def _texture_dependency(value, search, files):
    if value and isinstance(value, str) and len(value) < 1024 and Path(value).suffix.lower() in {
            '.exr', '.tx', '.tif', '.tiff', '.hdr', '.png', '.bmp', '.jpg', '.jpeg', '.tga', '.dds'}:
        path = Path(os.path.expandvars(value))
        if not path.is_absolute():
            path = next((Path(d) / path for d in search if (Path(d) / path).is_file()), path)
        files.add(path.resolve())


def _source_digest(src):
    return hashlib.sha256(src.replace('\r\n', '\n').strip().encode('utf8')).digest()


@lru_cache(maxsize=1)
def _brush_sources():
    """Keep interactive Brush Studio on its existing GPU path. Recognize only
    the exact supplied text (also with local headers embedded by the editor).
    A custom shader with the same name is not a bundled brush.
    """
    known = set()
    root = Path(__file__).resolve().parent / 'brush_studio' / 'src'
    for path in root.glob('*.osl'):
        try:
            source = path.read_text(encoding='utf-8-sig')
            known.add(_source_digest(source))
            for header in root.glob('*.h'):
                token = f'#include "{header.name}"'
                if token in source:
                    source = source.replace(token, header.read_text(encoding='utf-8-sig'))
            known.add(_source_digest(source))
        except (OSError, UnicodeError):
            continue
    return known


def _arnold_noise(prog, node, scene):
    if not any((op & 255) in (vm.OP_NOISE, vm.OP_CELLNOISE) for op, *_ in prog.instrs):
        return False
    try:
        text = scene.cmds.getAttr(node + '.code')
    except (AttributeError, RuntimeError):
        text = None
    return not isinstance(text, str) or _source_digest(text) not in _brush_sources()


def _native_noise(prog):
    # Simplex remains on the worker/approximation path. The compiler flags
    # unsupported dimensions, optional arguments and dynamic noise names.
    return not prog.warnings and all(
        ((packed >> 19) & 7) in (0, 1, 2, 5) and (packed >> 16) & 3
        for packed, *_ in prog.instrs if (packed & 255) == vm.OP_NOISE)


_HIT_OPS = frozenset((
    vm.OP_NOP, vm.OP_ASSIGN, vm.OP_ADD, vm.OP_SUB, vm.OP_MUL, vm.OP_DIV,
    vm.OP_NEG, vm.OP_COMPREF, vm.OP_MAKE_VEC3, vm.OP_ABS, vm.OP_POW,
    vm.OP_MIN, vm.OP_MAX, vm.OP_CLAMP, vm.OP_MIX, vm.OP_STEP,
    vm.OP_SMOOTHSTEP, vm.OP_DISTANCE, vm.OP_TRANSFORM_P, vm.OP_CELLNOISE,
    vm.OP_NOISE, vm.OP_RET,
))


def _hit_compatible(prog, output):
    """Intersection of the two inline opacity interpreters.

    Only straight-line programs fit the bounded hit loop. The scene extractor
    also validates the number and type of connected texture probes.
    """
    if (not _native_noise(prog) or prog.uses_derivatives or prog.num_regs > 12
            or len(prog.instrs) > 96 or not prog.output_regs
            or (output not in prog.output_regs and len(prog.output_regs) != 1)):
        return False
    for packed, a, b, c in prog.instrs:
        op = packed & 255
        if op not in _HIT_OPS:
            return False
        if op == vm.OP_TRANSFORM_P and ((packed >> 16 & 15) > 2 or (packed >> 20 & 15) > 2):
            return False
        if any(vm.GLOBAL_BASE + 6 <= arg < vm.CONST_BASE for arg in (a, b, c)):
            return False
    return True


def resolve(node, scene, include_dirs=(), *, opacity_output=None):
    """Use native GPU code when it preserves all operations. Otherwise ask
    Arnold to execute the complete OSL, including any upstream OSL layers.
    """
    from . import toon_viewport as tv
    watch = not scene.cmds.about(batch=True)
    if watch:
        rt.cancel(node)
    try:
        source = _read(node, scene, include_dirs, watch)
        oso, key, _ = source
        prog = vm._PROGRAM_MEM_CACHE.get(key)
        try:
            if prog is None:
                prog = vm.compile_oso_to_vm(oso, key)
                if len(vm._PROGRAM_MEM_CACHE) >= 512:
                    vm._PROGRAM_MEM_CACHE.pop(next(iter(vm._PROGRAM_MEM_CACHE)))
                vm._PROGRAM_MEM_CACHE[key] = prog
            reason = '; '.join(dict.fromkeys(prog.warnings))
            if not prog.output_regs:
                reason = reason or 'OSL has no register output'
        except (ValueError, TypeError, ArithmeticError, KeyError, IndexError, RuntimeError) as exc:
            reason = str(exc) or type(exc).__name__
        # Prefer the worker for UV-only masks. A point/camera-dependent
        # cutout instead needs the true surface at each ray intersection.
        hit_candidate = not reason and opacity_output is not None and _hit_compatible(prog, opacity_output)
        # Verified noise forms can be evaluated at the actual surface, including
        # custom UV programs. Do not wait for an asynchronous 2D bake first.
        noise_preview = (not reason and opacity_output is None and not _native_noise(prog)
                         and _arnold_noise(prog, node, scene))
        if noise_preview:
            reason = 'Arnold noise'
        if opacity_output is not None:
            reason = reason or 'Arnold opacity'
        if not reason:
            _status[node] = ('GPU', key)
            return prog
        try:
            req = _request(node, source, scene, include_dirs, watch)
        except rt.SceneRequired as exc:
            if hit_candidate:
                _status[node] = ('GPU opacity', key)
                return prog
            if not noise_preview:
                raise
            reason = f'3D noise · {exc}'
            _status[node] = ('GPU approximation', reason)
            return prog
        _status[node] = ('Compiling', reason)
        try:
            pixels = rt.request_pixels(req, node if watch else None)
        except rt.Pending:
            raise
        except (ValueError, RuntimeError, OSError) as exc:
            if not watch or any(v is None for v in _files.get(node, {}).values()):
                raise
            # The bytecode is valid, but its standalone context may lack a
            # renderer extension available in the user's Maya installation.
            raise rt.SceneRequired(f'{node} · Arnold OSL worker · {exc}') from exc
        if opacity_output is not None:
            result = rt.make_opacity(req, pixels, tv._osl_upload_runtime, node, opacity_output)
        else:
            result = rt.make_program(req, pixels, tv._osl_upload_runtime, node)
        _status[node] = ('Arnold UV' if req.width * req.height > 1 else 'Arnold uniform', reason)
        return result
    except rt.Pending:
        raise
    except rt.SceneRequired as exc:
        _status[node] = ('Arnold scene', str(exc))
        raise
    except Exception as exc:
        missing = next((f for f, stamp in _files.get(node, {}).items() if stamp is None), None)
        if missing:
            detail = f'Missing file · {missing.name}'
            _status[node] = ('Missing file', missing.name)
        else:
            detail = str(exc)
            _status[node] = ('Error', detail[:500])
        raise RuntimeError(f'{node}: {detail}') from exc
