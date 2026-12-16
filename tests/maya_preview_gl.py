"""Replay maya_line_parity.py packets through the real Maya preview GL pass.

Compile the ReaPencilToon test library with /DREAPENCIL_TEST_GL first.
mayapy -s -B tests/maya_preview_gl.py MATRIX_DIR --library TEST_MLL [--out DIR]
A private standalone process owns the offscreen GL context and never opens Maya UI.
"""
import argparse
import ctypes as c
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT)]


def native(path):
    lib = c.CDLL(str(path))
    lib.rp_ink_exact_view.argtypes = [c.c_char_p, c.c_double, c.POINTER(c.c_double)]
    lib.rp_ink_packet.argtypes = [c.c_char_p, c.c_wchar_p, c.c_void_p, c.c_size_t,
                                  c.c_uint, c.c_uint, c.POINTER(c.c_float)]
    lib.rp_ink_capture.argtypes = [c.c_wchar_p]
    lib.rp_ink_exact_view.restype = lib.rp_ink_packet.restype = lib.rp_ink_capture.restype = None
    lib.rp_ink_stats.restype = c.c_char_p
    lib.rp_ink_test_draw.restype = c.c_int
    return lib


def replay(lib, source, out, matrix):
    import numpy as np
    from maya_line_parity import read_png
    from tools.compare_live_ink import line_scores, on_white
    w, h = matrix['width'], matrix['height']
    gl = c.WinDLL('opengl32')
    gl.glGetString.restype = c.c_char_p
    renderer = gl.glGetString(0x1F01).decode()
    print('GL', renderer, gl.glGetString(0x1F02).decode(), flush=True)
    gl.glViewport(0, 0, w, h)
    gl.glDisable(0x0BD0)  # GL_DITHER
    gl.glClearColor.argtypes = [c.c_float] * 4
    gl.glClearColor(1., 1., 1., 0.)  # CPU beauty RGB is white-matted, alpha is independent.
    pixels = np.empty((h, w, 4), np.uint8)
    rows = []
    try:
        for item in matrix['cases']:
            i, name = item['frame'], item['name']
            if 'error' in item:
                raise RuntimeError('Invalid reference case ' + name)
            layer = (source / 'preview' / str(i)).read_bytes()
            if len(layer) != pixels.nbytes:
                raise ValueError('Unexpected preview packet size in ' + name)
            dest = out / ('lines_%03d.ink' % i)
            gl.glClear(0x4000)
            lib.rp_ink_exact_view(b'|camera|shape', i, (c.c_double * 32)())
            lib.rp_ink_packet(b'modelPanel4', '', layer, len(layer), w, h, None)
            lib.rp_ink_capture(str(dest))
            if not lib.rp_ink_test_draw():
                raise RuntimeError('GL draw failed: ' + lib.rp_ink_stats().decode(errors='replace'))
            gl.glReadPixels(0, 0, w, h, 0x1908, 0x1401, c.c_void_p(pixels.ctypes.data))
            err = gl.glGetError()
            if err:
                raise RuntimeError('OpenGL error 0x%x for %s' % (err, name))
            # The capture is glGetTexImage, the second check is the final GL
            # fragment after UV orientation and premultiplied alpha blending.
            upload = dest.read_bytes() == layer
            composite = np.array_equal(pixels[::-1], on_white(np.frombuffer(layer, np.uint8).reshape(h, w, 4)))
            cpu = read_png(source / ('ref%03d_beauty.png' % i))
            scores = line_scores(cpu, pixels[::-1])
            rows.append(dict(frame=i, name=name, upload=upload, composite=composite, **scores))
    finally:
        lib.rp_ink_packet(None, None, None, 0, 0, 0, None)
        report = dict(width=w, height=h, renderer=renderer, cases=rows)
        (out / 'gl.json').write_text(json.dumps(report, indent=2))
    failed = [r for r in rows if not r['upload'] or not r['composite'] or r['score'] < 99]
    if not rows or failed:
        raise AssertionError('Preview GL failed %d/%d: %s' % (len(failed), len(rows), failed[:4]))
    print('PASS GL', len(rows), 'min', min(r['score'] for r in rows),
          'max delta', max(r['max_delta'] for r in rows), flush=True)


def run(args):
    from PySide6.QtGui import QGuiApplication, QOffscreenSurface, QOpenGLContext, QSurfaceFormat
    from PySide6.QtOpenGL import QOpenGLFramebufferObject, QOpenGLFramebufferObjectFormat
    matrix = json.loads((args.source / 'matrix.json').read_text())
    app = QGuiApplication.instance() or QGuiApplication([])
    if not isinstance(app, QGuiApplication):
        raise RuntimeError('Expected a QGuiApplication in standalone Maya')
    fmt = QSurfaceFormat()
    fmt.setVersion(4, 5)
    fmt.setProfile(QSurfaceFormat.CoreProfile)
    context = QOpenGLContext()
    context.setFormat(fmt)
    if not context.create():
        raise RuntimeError('Cannot create the OpenGL Core context via ' + app.platformName())
    surface = QOffscreenSurface()
    surface.setFormat(context.format())
    surface.create()
    if not surface.isValid() or not context.makeCurrent(surface):
        raise RuntimeError('Cannot bind the offscreen OpenGL surface')
    target_format = QOpenGLFramebufferObjectFormat()
    target_format.setInternalTextureFormat(0x8058)  # GL_RGBA8
    target = QOpenGLFramebufferObject(matrix['width'], matrix['height'], target_format)
    if not target.isValid() or not target.bind():
        raise RuntimeError('Cannot bind the RGBA8 framebuffer')
    try:
        lib = native(args.library)
        args.out.mkdir(parents=True, exist_ok=False)
        replay(lib, args.source, args.out, matrix)
    finally:
        target.release()
        del target
        context.doneCurrent()
        surface.destroy()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('source', type=Path)
    parser.add_argument('--library', type=Path, required=True)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    args.source, args.library = args.source.resolve(), args.library.resolve()
    args.out = (args.out or args.source / 'preview_gl').resolve()
    with tempfile.TemporaryDirectory(prefix='rp-preview-gl-') as private:
        os.environ.update(MAYA_APP_DIR=private, MAYA_SKIP_USERSETUP_PY='1', MAYA_DISABLE_CIP='1')
        # Maya standalone enforces Qt's "minimal" platform, which has no GL.
        # Use mayapy's Qt directly for the native draw (the DAG was exported
        # by maya_line_parity.py and need not be evaluated in this process).
        os.environ['QT_QPA_PLATFORM'] = 'windows'
        run(args)
