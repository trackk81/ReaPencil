"""Bake trusted OSL outputs in a private Arnold CPU preview session.

Run as mayapy -I -B osl_arnold_worker.py <request.json> or --stream to
keep one editable graph alive between slider events. The parent owns the
temporary directory, timeout and cache. Interchange arrays are scene-linear
RGB float32, with v increasing from the first row. No Maya scene is opened.
"""
import ctypes
from contextlib import ExitStack
from functools import partial
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import numpy as np


def _load(root):
    # Import only the installed MtoA binding. A scene's plugin search path may
    # contain unrelated native libraries, so never use it to load an OSO.
    for key in ('ARNOLD_PLUGIN_PATH', 'ARNOLD_PLUGIN_PATHS', 'OSL_SHADER_PATHS'):
        os.environ.pop(key, None)
    bindir = root / 'bin'
    if not (bindir / 'ai.dll').is_file() or not (root / 'scripts/arnold/__init__.py').is_file():
        raise RuntimeError('Arnold for Maya 2025 was not found')
    os.environ['PATH'] = str(bindir) + os.pathsep + os.environ.get('PATH', '')
    sys.path.insert(0, str(root / 'scripts'))
    with os.add_dll_directory(str(bindir)):
        import arnold
    return arnold


def _local(name):
    path = Path(name).resolve(strict=True)
    if path.parent != Path.cwd() or not path.is_file():
        raise ValueError('Expected a private worker input')
    return path


def _shader(ai, universe, request, root, index, resources):
    """Compile into an isolated folder and check actual instructions.

    Check compiled OSO so macros and included functions cannot silently add
    file writes. Reading textures and headers remains enabled. This is not
    a sandbox for untrusted shader programs.
    """
    # Keep native paths relative. Arnold's Windows loader may not resolve
    # non-ASCII components of the user's TEMP directory from an absolute path.
    folder = resources.enter_context(tempfile.TemporaryDirectory(prefix='osl_', dir='.'))
    directory = Path(folder).resolve().relative_to(Path.cwd())
    shader = directory / (directory.name + '.oso')
    code = request.get('code')
    includes = [root / 'osl/include', root / 'materialx/stdlib/genosl/include']
    if not code:
        path = Path(request['filename']).resolve(strict=True)
        if path.suffix.lower() not in ('.osl', '.oso') or path.stat().st_size > 32 << 20:
            raise ValueError('Invalid shader file')
        if path.suffix.lower() == '.oso':
            shader.write_bytes(path.read_bytes())
        else:
            code = path.read_text(encoding='utf-8-sig')
            includes.insert(0, path.parent)
    if code:
        if request.get('root'):
            includes.append(Path(request['root']))
        source = f'program_{index}.osl'
        Path(source).write_text(code, encoding='utf-8')
        args = [str(root / 'bin/oslc.exe'), '-q', *('-I' + str(d) for d in includes if d.is_dir()),
                '-o', str(shader), source]
        result = subprocess.run(args, timeout=12, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode:
            raise ValueError('Arnold OSL compilation failed')
    if not shader.is_file() or shader.stat().st_size > 32 << 20:
        raise ValueError('Missing or oversized compiled shader')
    data = shader.read_bytes()
    if not data.startswith(b'OpenShadingLanguage ') or b'\0' in data:
        raise ValueError('Invalid compiled shader')
    if re.search(rb'(?:^|[\r\n])[^\S\r\n]*(?:pointcloud_write|fprintf)\b', data):
        raise ValueError('OSL file writes are disabled for material previews')
    # Arnold registers OSO by its filename stem. Only scan this private
    # directory, never a project or shader library containing native plugins.
    ai.AiLoadPlugins(str(directory))
    node = ai.AiNode(universe, shader.stem, f'program_{index}')
    if not node:
        raise ValueError('Cannot load compiled OSL')
    return node


def _texture(ai, universe, index, path):
    data = np.load(_local(path), allow_pickle=False, mmap_mode='r')
    if (data.ndim != 3 or data.shape[2] not in (1, 3, 4)
            or not 0 < min(data.shape) or max(data.shape) > 4096
            or data.dtype != np.float32 or not np.isfinite(data).all()):
        raise ValueError('Invalid upstream image')
    # Both Arnold image I/O functions start with the top scanline.
    rgb = np.ascontiguousarray(data[::-1, :, :3])
    if rgb.shape[2] == 1:
        rgb = np.repeat(rgb, 3, axis=2)
    h, w = rgb.shape[:2]
    filename = f'input_{index}.exr'
    image = ai.AtImage(rgb.ctypes.data, w, h, w, h, 0, 0, 3, ai.AI_TYPE_FLOAT)
    if not ai.AiWriteImage(filename, image):
        raise IOError('Cannot write upstream image')
    node = ai.AiNode(universe, 'image', f'input_{index}')
    ai.AiNodeSetStr(node, 'filename', filename)
    ai.AiNodeSetStr(node, 'color_space', 'raw')
    ai.AiNodeSetStr(node, 'filter', 'closest')
    return node


def _output(ai, node, program, name):
    """Resolve the compiled signature, including preprocessing and raw OSO."""
    entry = ai.AiNodeGetNodeEntry(node)
    port = ai.AiNodeEntryLookUpOutput(entry, name) if name else None
    if (not port and name in ('outValue', 'outColor', '') and not program.get('code')
            and Path(program.get('filename', '')).suffix.lower() == '.oso'
            and ai.AiNodeEntryGetNumOutputs(entry)):
        port = ai.AiNodeEntryGetOutput(entry, 0)
    if not port:
        raise ValueError('OSL output not found: ' + name)
    return ai.AiParamGetName(port), ai.AiParamGetType(port)


def _utility(ai, node, spec):
    """Evaluate the two geometry-dependent masks on Arnold's actual UV hits."""
    kind = spec['utility']
    if kind not in ('curvature', 'ambient_occlusion'):
        raise ValueError('Unsupported OSL utility node')
    entry = ai.AiNodeGetNodeEntry(node)
    for key, value in spec.get('params', {}).items():
        param = ai.AiNodeEntryLookUpParameter(entry, key)
        t = ai.AiParamGetType(param) if param else None
        if key == 'samples':
            ai.AiNodeSetUInt(node, key, max(1, min(4, int(value))))
        elif key == 'output' and kind == 'curvature':
            modes = ('convex', 'concave', 'both')
            if type(value) is int and 0 <= value < len(modes):
                value = modes[value]
            if value not in modes:
                raise ValueError('Invalid curvature output mode')
            ai.AiNodeSetStr(node, key, value)
        elif t == ai.AI_TYPE_BOOLEAN:
            ai.AiNodeSetBool(node, key, bool(value))
        elif t == ai.AI_TYPE_FLOAT:
            ai.AiNodeSetFlt(node, key, float(value))
        elif t in (ai.AI_TYPE_RGB, ai.AI_TYPE_VECTOR):
            setter = ai.AiNodeSetRGB if t == ai.AI_TYPE_RGB else ai.AiNodeSetVec
            setter(node, key, *(value if isinstance(value, list) else [value] * 3))
        else:
            raise ValueError('Unsupported ' + kind + ' parameter: ' + key)


def _set_control(ai, node, kind, value):
    if kind == 'float':
        ai.AiNodeSetFlt(node, 'default', float(value))
    elif kind == 'rgb':
        ai.AiNodeSetRGB(node, 'default', *(value if isinstance(value, list) else [value] * 3))
    else:
        ai.AiNodeSetInt(node, 'default', int(value))


def _bind(ai, universe, node, program, parents, controls=None):
    types = {ai.AI_TYPE_FLOAT: 'float', ai.AI_TYPE_RGB: 'rgb', ai.AI_TYPE_VECTOR: 'rgb',
             ai.AI_TYPE_INT: 'int', ai.AI_TYPE_BOOLEAN: 'int'}
    entry = ai.AiNodeGetNodeEntry(node)
    for idx, (key, value) in enumerate(program.get('params', {}).items()):
        param = ai.AiNodeEntryLookUpParameter(entry, key)
        if not param or key == 'name' or value is None:
            continue
        t = ai.AiParamGetType(param)
        if controls is not None and t in types and not isinstance(value, dict):
            # OSL folds unlinked constants into the JIT code for downstream
            # layers (including the normal adapter). Keep editable inputs as
            # links to Arnold defaults so every layer reads the current value
            # without recompiling. The private mesh has no user attributes.
            kind = types[t]
            control = ai.AiNode(universe, 'user_data_' + kind, f'control_{idx}')
            if ai.AiNodeLink(control, key, node):
                controls[key] = partial(_set_control, ai, control, kind)
                controls[key](value)
                continue
        if isinstance(value, dict) and 'program' in value:
            index = value['program']
            if type(index) is not int or not 0 <= index < len(parents):
                raise ValueError('OSL link must reference an earlier program')
            src, source = parents[index]
            output, _ = _output(ai, src, source, value.get('output', ''))
            if not ai.AiNodeLinkOutput(src, output, node, key):
                raise ValueError('Cannot connect OSL output ' + output + ' to ' + key)
        elif isinstance(value, dict) and 'utility' in value:
            kind = value['utility']
            if kind not in ('curvature', 'ambient_occlusion'):
                raise ValueError('Unsupported OSL utility node')
            utility = ai.AiNode(universe, kind, f'utility_{len(parents)}_{idx}')
            _utility(ai, utility, value)
            if controls is not None:
                controls[key] = partial(_utility, ai, utility)
            if not ai.AiNodeLink(utility, key, node):
                raise ValueError('Cannot link Arnold utility to ' + key)
        elif isinstance(value, dict):
            texture = _texture(ai, universe, f'{len(parents)}_{idx}', value['array'])
            if not ai.AiNodeLink(texture, key, node):
                raise ValueError('Cannot link texture to ' + key)
        elif t in (ai.AI_TYPE_RGB, ai.AI_TYPE_VECTOR):
            setter = ai.AiNodeSetRGB if t == ai.AI_TYPE_RGB else ai.AiNodeSetVec
            setter(node, key, *(value if isinstance(value, list) else [value] * 3))
        elif t == ai.AI_TYPE_STRING:
            ai.AiNodeSetStr(node, key, str(value))
        elif t == ai.AI_TYPE_FLOAT:
            ai.AiNodeSetFlt(node, key, float(value))
        elif t in (ai.AI_TYPE_INT, ai.AI_TYPE_ENUM):
            ai.AiNodeSetInt(node, key, int(value))
        elif t == ai.AI_TYPE_BOOLEAN:
            ai.AiNodeSetBool(node, key, bool(value))
        elif t == ai.AI_TYPE_MATRIX:
            ai.AiNodeSetMatrix(node, key, ai.AtMatrix(*value))
        else:
            raise ValueError('Unsupported Arnold input type for ' + key)


_TANGENT = """
shader ReaTangent(vector commonNormal=0, vector gain=1, output color encoded=0) {
    vector n = normalize(vector(N));
    vector t = normalize(dPdu - n * dot(n, dPdu));
    vector b = normalize(cross(n, t));
    if (dot(b, dPdv) < 0) b = -b;
    vector target = normalize(commonNormal * gain);
    encoded = 0.5 * color(dot(target, t), dot(target, b), dot(target, n)) + 0.5;
}
"""


def _aov(ai, universe, node, program, item, index, primary):
    """Write one additional linear RGB layer during the same camera pass."""
    output, kind = _output(ai, node, program, item['output'])
    if kind in (ai.AI_TYPE_CLOSURE, ai.AI_TYPE_STRING):
        raise ValueError('Only numeric OSL outputs can be auxiliary layers')
    if item.get('tangent'):
        adapter = ai.AiNode(universe, 'osl', f'normal_{index}')
        ai.AiNodeSetStr(adapter, 'code', _TANGENT)
        if isinstance(item['tangent'], list):
            ai.AiNodeSetVec(adapter, 'param_gain', *item['tangent'])
        if not ai.AiNodeLinkOutput(node, output, adapter, 'param_commonNormal'):
            raise ValueError('Cannot link OSL normal')
        node, output = adapter, 'param_encoded'
    writer = ai.AiNode(universe, 'aov_write_rgb', f'writer_{index}')
    ai.AiNodeSetStr(writer, 'aov_name', f'layer_{index}')
    ai.AiNodeSetBool(writer, 'blend_opacity', False)
    if not (ai.AiNodeLinkOutput(node, output, writer, 'aov_input')
            and ai.AiNodeLink(primary, 'passthrough', writer)):
        raise ValueError('Cannot write OSL output ' + item['output'])
    return writer


def _material(ai, universe, request, root, resources):
    # Link upstream OSL directly, preserving closure types, derivatives and
    # multiple outputs. Each program sees the same shading context.
    parents = []
    for program in request.get('programs', ()):
        if 'root' not in program and request.get('root'):
            program = dict(program, root=request['root'])
        upstream = _shader(ai, universe, program, root, len(parents), resources)
        _bind(ai, universe, upstream, program, parents)
        parents.append((upstream, program))
    node = _shader(ai, universe, request, root, len(parents), resources)
    controls = {} if request.get('layout') else None
    _bind(ai, universe, node, request, parents, controls)
    bundle = request.get('bundle', ())
    primary = request.get('output') or (bundle[0]['output'] if bundle else '')
    output, kind = _output(ai, node, request, primary)
    if kind == ai.AI_TYPE_CLOSURE:
        # Preserve named closures. Front lighting with irradiance pi makes a
        # Lambertian swatch return the albedo. Emission needs no extra gain.
        material = ai.AiNode(universe, 'switch_shader', 'surface')
        light = ai.AiNode(universe, 'distant_light', 'neutral')
        ai.AiNodeSetFlt(light, 'intensity', math.pi)
        target = 'input0'
    elif kind in (ai.AI_TYPE_RGB, ai.AI_TYPE_RGBA, ai.AI_TYPE_VECTOR,
                  ai.AI_TYPE_FLOAT, ai.AI_TYPE_INT, ai.AI_TYPE_BOOLEAN):
        material = ai.AiNode(universe, 'flat', 'surface')
        target = 'color'
    else:
        raise ValueError('OSL output is not a numeric value or closure')
    if not ai.AiNodeLinkOutput(node, output, material, target):
        raise ValueError('OSL output cannot be linked')
    for index, item in enumerate(bundle):
        material = _aov(ai, universe, node, request, item, index, material)
    return material, kind == ai.AI_TYPE_CLOSURE, controls


def _geometry(ai, universe, request, material):
    mesh = ai.AiNode(universe, 'polymesh', 'sample_mesh')

    def upload(name, data, kind):
        values = np.ascontiguousarray(data, np.uint32 if kind == ai.AI_TYPE_UINT else np.float32)
        count = values.size if kind == ai.AI_TYPE_UINT else len(values)
        array = ai.AiArrayConvert(count, 1, kind, values.ctypes.data)
        ai.AiNodeSetArray(mesh, name, array)

    if request.get('mesh'):
        camera = ai.AiNode(universe, 'uv_camera', 'camera')
        with np.load(_local(request['mesh']), allow_pickle=False) as f:
            faces = f['faces']
            if faces.ndim != 2 or faces.shape[1] != 3 or not 0 < len(faces) <= 4_000_000:
                raise ValueError('Expected triangulated mesh')
            # Maya uses row vectors. Recover mesh-local data, then let Arnold
            # perform the transform so OSL object/common spaces stay distinct.
            matrix = None
            if 'object_matrix' in f:
                matrix = np.asarray(f['object_matrix'], np.float64)
                if (matrix.shape != (4, 4) or not np.isfinite(matrix).all()
                        or not np.allclose(matrix[:, 3], [0, 0, 0, 1])):
                    raise ValueError('Invalid mesh transform')
                inverse = np.linalg.inv(matrix[:3, :3])
                ai.AiNodeSetMatrix(mesh, 'matrix', ai.AtMatrix(*matrix.ravel()))
            upload('nsides', np.full(len(faces), 3, np.uint32), ai.AI_TYPE_UINT)
            for src, ids, attr, idx, dim in (
                    ('points', 'faces', 'vlist', 'vidxs', 3),
                    ('uv', 'uv_faces', 'uvlist', 'uvidxs', 2),
                    ('normals', 'normal_faces', 'nlist', 'nidxs', 3)):
                if src == 'normals' and src not in f:
                    continue
                data = f[src]
                indices = f[ids] if ids in f else faces
                if (data.ndim != 2 or data.shape[1] != dim or not np.isfinite(data).all()
                        or indices.shape != faces.shape or indices.dtype.kind not in 'iu'
                        or indices.min() < 0 or indices.max() >= len(data)):
                    raise ValueError('Invalid mesh attribute: ' + src)
                if matrix is not None:
                    if src == 'points':
                        data = (data - matrix[3, :3]) @ inverse
                    elif src == 'normals':
                        data = data @ matrix[:3, :3].T
                        data /= np.maximum(np.linalg.norm(data, axis=1, keepdims=True), 1e-20)
                upload(attr, data, ai.AI_TYPE_VECTOR if dim == 3 else ai.AI_TYPE_VECTOR2)
                upload(idx, indices, ai.AI_TYPE_UINT)
            ai.AiNodeSetPtr(camera, 'mesh', mesh)
            ai.AiNodeSetBool(camera, 'extend_edges', True)
            if request.get('eye') is not None:
                # A constant ray_origin alone leaves I aligned to the normal.
                # Start just in front of the sampled point so foreground
                # geometry does not occlude the atlas on perspective rays.
                rays = ai.AiNode(universe, 'osl', 'view_rays')
                ai.AiNodeSetStr(rays, 'code', """
                    shader ReaViewRays(point eye=0, output vector dir=0, output point origin=0) {
                        dir = normalize(P - eye);
                        origin = P - dir * .001;
                    }""")
                ai.AiNodeSetVec(rays, 'param_eye', *request['eye'])
                if not (ai.AiNodeLinkOutput(rays, 'param_dir', camera, 'ray_direction')
                        and ai.AiNodeLinkOutput(rays, 'param_origin', camera, 'ray_origin')):
                    raise ValueError('Could not bind UV camera rays')
    else:
        camera = ai.AiNode(universe, 'ortho_camera', 'camera')
        uv = np.array([(0, 0), (1, 0), (1, 1), (0, 1)], np.float32)
        upload('nsides', [4], ai.AI_TYPE_UINT)
        for key in ('vidxs', 'uvidxs'):
            upload(key, [0, 1, 2, 3], ai.AI_TYPE_UINT)
        upload('vlist', np.column_stack((2 * uv - 1, -np.ones(4))), ai.AI_TYPE_VECTOR)
        upload('uvlist', uv, ai.AI_TYPE_VECTOR2)
    ai.AiNodeSetPtr(mesh, 'shader', material)
    return camera


def _padding(valid):
    """Share a sparse three-texel dilation across the whole output bundle."""
    if valid is None or valid.all():
        return ()
    if not valid.any():
        raise ValueError('No visible samples in the UV tile')
    ids = np.arange(valid.size, dtype=np.int32).reshape(valid.shape)
    steps = []
    for _ in range(3):
        grown = valid.copy()
        # Use shifted views so samples never wrap around atlas edges.
        for pair in ((np.s_[:-1, :], np.s_[1:, :]), (np.s_[:, :-1], np.s_[:, 1:])):
            for src, dst in (pair, pair[::-1]):
                edge = valid[src] & ~grown[dst]
                if edge.any():
                    steps.append((ids[dst][edge], ids[src][edge]))
                    grown[dst] |= edge
        if grown.all():
            break
        valid = grown
    return steps


def _pad(pixels, valid, steps):
    if not steps:
        return
    flat = pixels.reshape(-1, pixels.shape[2])
    first = flat[valid.argmax(), :3]
    # UV holes must not turn uniform shader controls into varying maps.
    if np.all(pixels[..., :3] == first, where=valid[..., None]):
        pixels[..., :3] = first
        return
    for dst, src in steps:
        flat[dst] = flat[src]


def _read(ai, filename, w, h, channels):
    image = ai.AiReadImage(filename, ai.AI_TYPE_FLOAT)
    try:
        if (not image or not image.buffer or image.format != ai.AI_TYPE_FLOAT
                or (image.height, image.width, image.channels) != (h, w, channels)):
            raise IOError(f'Arnold did not return a float {channels}-channel image for {filename}')
        buf = ctypes.cast(image.buffer, ctypes.POINTER(ctypes.c_float))
        pixels = np.ctypeslib.as_array(buf, shape=(h, w, channels))[::-1].copy()
    finally:
        # Arnold's Python AtImage has no destructor. Match ai_texture.h.
        if image:
            ai.AiFree(image.aov_names)
            ai.AiFree(image.buffer)
    if not np.isfinite(pixels).all():
        raise ValueError('Non-finite OSL output')
    return pixels


def _resolution(ai, options, request):
    """Change only the render target when switching drag and settle quality."""
    w, h = int(request['width']), int(request['height'])
    if not 1 <= min(w, h) <= max(w, h) <= 4096:
        raise ValueError('Invalid OSL preview size')
    count = len(request.get('bundle', ()))
    if count > 64 or (4 + 3 * count) * w * h * 4 > 512 << 20:
        raise ValueError('Too many OSL preview layers')
    ai.AiNodeSetInt(options, 'xres', w)
    ai.AiNodeSetInt(options, 'yres', h)
    ai.AiNodeSetFlt(options, 'pixel_aspect_ratio', h / w)


def _build(ai, universe, request, root, resources):
    options = ai.AiUniverseGetOptions(universe)
    _resolution(ai, options, request)
    count = len(request.get('bundle', ()))
    ai.AiNodeSetBool(options, 'texture_auto_generate_tx', False)
    ai.AiNodeSetBool(options, 'abort_on_license_fail', True)
    if request.get('root'):
        ai.AiNodeSetStr(options, 'texture_searchpath', str(request['root']))
    for key in ('frame', 'fps'):
        if request.get(key) is not None:
            ai.AiNodeSetFlt(options, key, float(request[key]))
    material, closure, controls = _material(ai, universe, request, root, resources)
    camera = _geometry(ai, universe, request, material)
    if 'time' in request:
        for key in ('shutter_start', 'shutter_end'):
            ai.AiNodeSetFlt(camera, key, float(request['time']))
    ai.AiNodeSetPtr(options, 'camera', camera)
    ai.AiNodeSetInt(options, 'AA_samples', 1)
    # Up to three interactive workers can coexist. Reserve CPU for Maya.
    threads = min(6, max(1, (os.cpu_count() or 4) // 4)) if count else 2
    ai.AiNodeSetInt(options, 'threads', threads)
    ai.AiNode(universe, 'box_filter', 'filter')
    driver = ai.AiNode(universe, 'driver_exr', 'driver')
    ai.AiNodeSetStr(driver, 'filename', 'preview.exr')
    if request.get('layout'):
        ai.AiNodeSetStr(driver, 'compression', 'none')
    outputs = ai.AiArrayAllocate(1 + count, 1, ai.AI_TYPE_STRING)
    ai.AiArraySetStr(outputs, 0, 'RGBA RGBA filter driver')
    for index in range(count):
        driver = ai.AiNode(universe, 'driver_exr', f'driver_{index}')
        ai.AiNodeSetStr(driver, 'filename', f'preview_{index}.exr')
        if request.get('layout'):
            ai.AiNodeSetStr(driver, 'compression', 'none')
        ai.AiArraySetStr(outputs, 1 + index, f'layer_{index} RGB filter driver_{index}')
    ai.AiNodeSetArray(options, 'outputs', outputs)
    return closure, controls, options


def _render(ai, session, request, closure):
    w, h = request['width'], request['height']
    count = len(request.get('bundle', ()))
    if ai.AiRender(session) != 0:
        raise RuntimeError('Arnold OSL preview render failed')
    pixels = _read(ai, 'preview.exr', w, h, 4)
    valid = pixels[..., 3] > 0 if request.get('mesh') and not closure else None
    steps = _padding(valid)
    _pad(pixels, valid, steps)
    for index in range(count):
        layer = _read(ai, f'preview_{index}.exr', w, h, 3)
        _pad(layer, valid, steps)
        np.save(f'result_{index}.npy', layer, allow_pickle=False)
    np.save('result.npy', pixels[..., :3], allow_pickle=False)


class _Preview:
    """A single compiled graph, owned by this process on its main thread."""

    def __init__(self):
        self.ai = self.layout = None
        self.native = ExitStack()
        self.resources = ExitStack()

    def close(self):
        self.layout = None
        try:
            self.native.close()
        finally:
            self.resources.close()

    def process(self, path):
        request = json.loads(path.read_text(encoding='utf-8-sig'))
        layout = request.get('layout')
        size = request['width'], request['height']
        params = request.get('params', {})
        if layout and self.layout == layout and params.keys() == self.params.keys():
            edits = {k: v for k, v in params.items() if self.params[k] != v}
            if edits.keys() <= self.controls.keys():
                for key, value in edits.items():
                    self.controls[key](value)
            else:
                self.layout = None  # E.g. an unlinkable or matrix input.
        else:
            self.layout = None
        if self.layout is None:
            self.close()
            root = request.get('arnold') or os.environ.get('MTOA_LOCATION') or 'C:/Program Files/Autodesk/Arnold/maya2025'
            root = Path(root).resolve(strict=True)
            if self.ai is None:
                self.root, self.ai = root, _load(root)
            if self.root != root:
                raise ValueError('Cannot change the Arnold installation within a worker')
            ai = self.ai
            # Dispose native resources before deleting the OSO files. A new
            # layout also resets the registered shaders and texture cache.
            ai.AiBegin(ai.AI_SESSION_INTERACTIVE)
            self.native.callback(ai.AiEnd)
            universe = ai.AiUniverse()
            self.native.callback(ai.AiUniverseDestroy, universe)
            self.closure, self.controls, self.options = _build(ai, universe, request, root, self.resources)
            self.session = ai.AiRenderSession(universe, ai.AI_SESSION_INTERACTIVE)
            self.native.callback(ai.AiRenderSessionDestroy, self.session)
            self.layout = layout
        elif size != self.size:
            _resolution(self.ai, self.options, request)
        self.size = size
        self.params = params
        _render(self.ai, self.session, request, self.closure)


def main(arg):
    preview = _Preview()
    try:
        if arg != '--stream':
            path = Path(arg).resolve(strict=True)
            os.chdir(path.parent)
            preview.process(path)
            return
        for command in sys.stdin:
            try:
                if command.strip() != 'run':
                    raise ValueError('Expected run command')
                preview.process(Path('request.json'))
                status = {'ok': True}
            except Exception as exc:
                preview.close()
                status = {'ok': False, 'error': str(exc)[:512]}
            Path('status.tmp').write_text(json.dumps(status), encoding='utf-8')
            os.replace('status.tmp', 'status.json')
    finally:
        preview.close()


if __name__ == '__main__':
    main(sys.argv[1])
