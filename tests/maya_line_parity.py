"""Isolated Maya CPU PNG vs preview and Live line layer regression.

mayapy -s -B tests/maya_line_parity.py <fresh_output_directory> [--quick]
Raw packets can also be replayed through the native compareExact viewer.
"""
from pathlib import Path
import argparse
import json
import os
import sys
from itertools import chain
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT)]


def read_png(path):
    from PySide6.QtGui import QImage
    import numpy as np
    im = QImage(str(path)).convertToFormat(QImage.Format_RGBA8888)
    assert not im.isNull(), path
    return np.frombuffer(im.constBits(), np.uint8).reshape(im.height(), im.width(), 4).copy()


def presets(cmds):
    import numpy as np
    from reatoon import png_pattern, stroke_presets, maya_brush_maps
    y, x = np.indices((12, 24))
    shape = png_pattern.pack(np.where((x % 12 < 9) & (abs(y - 5.5) <= 4), 255, 0), 'stripe.png')
    stamp = png_pattern.pack(np.where(((x - 11) / 11)**2 + ((y - 6) / 5)**2 < 1,
                                      np.where((y + x) % 4, 255, 96), 0), 'stamp.png')
    def ramp(a, b):
        n = cmds.shadingNode('ramp', asTexture=True)
        cmds.setAttr(n + '.type', 1)
        for i, c in enumerate([a, b]):
            cmds.setAttr(n + '.colorEntryList[%d].position' % i, i)
            cmds.setAttr(n + '.colorEntryList[%d].color' % i, *c, type='double3')
        return maya_brush_maps.binding(n, cmds, 1., 'map1')
    color = ramp((.06,.65,.82), (.94,.22,.04))
    width = ramp((.15,)*3, (1.,)*3)
    both = dict(color=color, width=width)
    cases = {}
    for i in range(len(stroke_presets.SHAPES)):
        for j in range(len(stroke_presets.BRUSHES)):
            patch = dict(stroke_presets.patch('shape', i), **stroke_presets.patch('brush', j))
            if i == 7:
                patch['line_image'] = shape
            if j == 4:
                patch.update(brush_image=stamp, brush_stamp_spacing=9.)
            for name, maps in [('plain', {}), ('color', {'color':color}),
                               ('width', {'width':width}), ('both', both)]:
                cases['s%d-b%d-%s' % (i, j, name)] = dict(patch, brush_maps=maps)
    return cases, both


def fixture(cmds, w, h):
    camera, lens = cmds.camera(name='ParityCamera', focalLength=44)
    cmds.setAttr(camera+'.translateZ', 8.0)
    cmds.setAttr(lens+'.orthographicWidth', 6.)
    cmds.setAttr('defaultResolution.width', w)
    cmds.setAttr('defaultResolution.height', h)
    cmds.setAttr('defaultResolution.deviceAspectRatio', w/h)
    a = cmds.polyCube(w=2.1, h=2., d=1.5, name='Fold', ch=False)[0]
    cmds.rotate(16, -32, 8, a)
    cmds.move(-.65, 0, 0, a)
    b = cmds.polyCube(w=2., h=1.4, d=1.6, name='Cross', ch=False)[0]
    cmds.rotate(-9, 18, -13, b)
    cmds.move(.82, -.12, -.12, b)
    cmds.select(clear=True)
    return lens, a, b


def edit_cases(cmds, a, b, both, profile, base):
    """Mutate a real Maya Line graph between frames, including undo and redo."""
    from reatoon import line_graph as g, maya_scene
    cmds.undoInfo(state=True)
    maya_scene.save_settings(base)
    line = g.create_line()
    node = g.create_line_set(line, overrides=dict(line_width=2., line_color=[.9, .03, .12]))
    g.add_targets(node, [a, b])
    yield 'edit-before', None
    with maya_scene.undo_chunk('Adjust line width'):
        g.set_settings(node, dict(g.get_settings(node), line_width=8.5))
    yield 'edit-width', None
    cmds.undo()
    assert g.get_settings(node)['line_width'] == 2.
    yield 'edit-undo', None
    cmds.redo()
    assert g.get_settings(node)['line_width'] == 8.5
    yield 'edit-redo', None
    g.remove_targets(node, [b])
    yield 'edit-remove', None
    g.add_targets(node, [b + '.f[0:3]'])
    yield 'edit-faces', None
    g.add_targets(node, [b + '.e[0:7]'])
    yield 'edit-edges', None
    other = g.create_line_set(line, overrides=dict(line_color=[.06,.28,.91],
                                line_width=3., brush_maps=both, line_pattern=2))
    g.add_targets(other, [b])
    yield 'edit-two-sets', None
    g.reorder_sets(line, [node, other])
    yield 'edit-reorder', None
    g.set_settings(node, dict(hidden_lines=True, line_width=4.))
    yield 'edit-hidden', None
    g.set_settings(other, dict(line_width=4., hidden_lines=True,
                   hidden_style=dict(brush_maps=both, line_width=2., brush_preset=3)))
    yield 'edit-hidden-maps', None
    g.set_active(node, False)
    yield 'edit-inactive', None
    g.set_active(node, True)
    cmds.setAttr(a+'.visibility', False)
    yield 'edit-visibility', None
    cmds.setAttr(a+'.visibility', True)
    g.reorder_sets(line, [other, node])
    g.set_settings(other, dict(brush_maps=both, width_variation=.55, seed=7, taper=.7,
                                 alpha_profile=profile, width_profile=profile, dash_length=7.,
                                 dash_gap=3., distance_reduction=.03, line_width=6.))
    yield 'edit-profile-seed', None
    g.set_settings(other, dict(g.get_settings(other), seed=109))
    yield 'edit-reseed', None
    g.create_merge_group(targets=[a,b])
    yield 'edit-merge', None
    second = g.create_line()
    shader = g.create_line_set(second, overrides=dict(brush_maps=both, line_opacity=.73,
                                    blend_mode=4, line_width=2.25))
    material = cmds.shadingNode('lambert', asShader=True)
    sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
    cmds.connectAttr(material+'.outColor', sg+'.surfaceShader')
    cmds.sets([a, b], e=True, forceElement=sg)
    g.add_targets(shader, [material], kind='shaders')
    assert g.get_targets(shader)['shaders'] == [material]
    yield 'edit-shader', None
    g.set_priority(line, 3)
    yield 'edit-priority', None
    cmds.setAttr(b+'.translateX', .23)
    yield 'edit-motion', None
    g.set_active(line, False)
    yield 'edit-layer-off', None
    cmds.polyUVSet(a, copy=True, uvSet='map1', newUVSet='alternate')
    g.add_targets(shader, [a])
    g.set_settings(shader, dict(brush_maps=dict(color=both['color'],
                              width=dict(both['width'],uv_set='alternate'))))
    yield 'edit-uv-set', None


def panel_key(camera, w, h):
    """Build the panel projection from Maya's viewing frustum, independently of render_scene."""
    import maya.api.OpenMaya as om
    fn = om.MFnCamera(om.MSelectionList().add(camera).getDagPath(0))
    left, right, bottom, top = fn.getViewingFrustum(w/h, False, False, False)
    projection = [0.] * 16
    ortho = fn.isOrtho()
    scale = 1. if ortho else fn.nearClippingPlane
    projection[0], projection[5] = 2*scale/(right-left), 2*scale/(top-bottom)
    off = 12 if ortho else 8
    sign = -1 if ortho else 1
    projection[off] = sign*(right+left)/(right-left)
    projection[off+1] = sign*(top+bottom)/(top-bottom)
    return camera, w, h, (), tuple(projection)

def animated_cases(cmds, a, b, camera, both, base):
    from reatoon import line_graph as g, maya_scene
    maya_scene.save_settings(base)
    line = g.create_line()
    node = g.create_line_set(line, overrides=dict(line_width=4.5, brush_maps=both, line_pattern=3))
    g.add_targets(node, [a,b])
    for plug, start, end in [(a+'.translateY', -.2, .9), (b+'.rotateY', -2., 45.),
                             (camera+'.focalLength', 40., 54.),
                             (both['color']['node']+'.colorEntryList[1].colorR', .01, .95)]:
        cmds.setKeyframe(plug, time=1, value=start)
        cmds.setKeyframe(plug, time=12, value=end)
    for frame in range(1,13):
        cmds.currentTime(frame)
        yield 'key-%02d'%frame, None


def run(out, quick, w, h, edits_only, animated):
    import numpy as np
    from maya import cmds
    from reatoon import line_parity, live_viewer, maya_scene, rtx_ink, direct_maps, maya_brush_maps
    def forbidden_tile(*args, **kwargs):
        raise AssertionError("Unexpected full UV tile evaluation during direct line rendering")
    maya_brush_maps._sample = forbidden_tile
    maya_brush_maps._sample_fast_ramp = forbidden_tile
    from tools.compare_live_ink import line_scores, on_white
    cmds.loadPlugin(str(ROOT/'plug-ins'/'reaPencil.py'), quiet=True)
    cmds.optionVar(intValue=(line_parity.OPTION, 1))
    camera, a, b = fixture(cmds, w, h)
    cases, both = presets(cmds)
    base = dict(width=w, height=h, supersample=2, line_width=5.25, line_color=[.04,.08,.22],
                intersections=False)
    if quick:
        cases = {k:cases[k] for k in ('s0-b0-plain','s0-b0-color','s2-b1-both','s4-b2-width',
                                       's6-b3-plain','s7-b0-plain','s0-b4-both','s7-b4-both')}
    profile = [[0,0,0,0,.25,0,0],[0,0,0,.52,1,0,0],[0,0,0,1,.1,0,0]]
    cases.update({
        'hidden': dict(hidden_lines=True, hidden_style=dict(line_color=[.98,.3,.1], dash_length=5, dash_gap=2)),
        'hidden-preset': dict(hidden_lines=True, hidden_style=dict(brush_preset=2, brush_maps=both)),
        'feature-maps': dict(feature_brushes=dict(outline=dict(brush_maps=both,brush_preset=1),
                                                    hard=dict(line_color=[1,.3,0],line_width=2.))),
        'cross': dict(intersections=True, self_intersections=True,
                      feature_brushes=dict(intersection=dict(line_width=6.,line_color=[.9,.1,.1]))),
        'wire': dict(wireframe=True, crease=False, outline=False, brush_preset=3),
        'relative': dict(relative_line_size=True, line_width=8., brush_size_scale=.78),
        'profile': dict(width_profile=profile, alpha_profile=profile, brush_maps=both),
        'fade': dict(alpha_depth_reduction=[5.,10.,1.,.2], width_depth_reduction=[5.,10.,1.,.2],
                     brush_maps=both,brush_preset=1),
        'dashes': dict(dash_length=8,dash_gap=3,brush_maps=both),
        'rough-opacity': dict(line_opacity=.42, brush_preset=1, brush_maps=both),
        'orthographic': dict(brush_maps=both, brush_preset=2),
        'lens-shift': dict(brush_maps=both, line_pattern=3),
        'smooth': dict(enabled_smooth_mesh=True, line_width=2.5),
        'motion-a': dict(brush_maps=both),
        'motion-b': dict(brush_maps=both),
    })
    if not quick:
        for i in range(16):
            cases['blend-%02d'%i] = dict(blend_mode=i,line_opacity=.78,brush_maps=both)
        for i in range(1,5):
            cases['ss-%d'%i] = dict(supersample=i, brush_maps=both, line_pattern=3)
    if edits_only or animated:
        cases = {}
    output = out/'ink1'
    output.mkdir()
    (out/'preview').mkdir()
    results = []
    live = live_viewer.Session('', camera, 1, 1, w, h)
    panel = rtx_ink.Preview(None)
    panel.timer.stop()
    panel.parity = True
    live.cameras = [camera]
    live.ink_camera, live.ink_vector = 0, False
    live.folder, live.ink_serial, live.ink_shared = out, 1, False
    assert (w,h) == (live.width,live.height)
    try:
        edits = edit_cases(cmds, a, b, both, profile, base) if not quick or edits_only else ()
        if animated:
            live.last = 12
            edits = animated_cases(cmds, a, b, camera, both, base)
        for index,(case, patch) in enumerate(chain(cases.items(), edits),1):
            t = time.monotonic()
            row = dict(frame=index, name=case)
            try:
                if patch is not None:
                    cmds.setAttr(camera+'.orthographic',case=='orthographic')
                    cmds.setAttr(camera+'.horizontalFilmOffset',.09 if case=='lens-shift' else 0.)
                    cmds.setAttr(a+'.displaySmoothMesh',2 if case=='smooth' else 0)
                    cmds.setAttr(b+'.translateY',.6 if case=='motion-b' else -.12)
                    settings = dict(base)
                    settings.update(patch)
                    maya_scene.save_settings(settings)
                ref = maya_scene.render_scene(str(out/('ref%03d'%index)),camera,
                                               maya_scene.load_settings(),auxiliary_outputs=False)
                cpu = read_png(ref['paths']['beauty'])
                state = (index, (False, True, ()))
                scene, cfg = panel._snapshot_panel(panel_key(camera, w, h), state)
                preview = direct_maps.submit(panel.worker, line_parity.render, scene, cfg).result(timeout=90)
                preview.tofile(out/'preview'/str(index))
                target = cmds.currentTime(q=True)
                if animated:
                    cmds.currentTime(1)
                    assert not live._static_line_range()
                sc, opts = live.snapshot_ink(target)
                if animated:
                    assert cmds.currentTime(q=True) == 1
                packet = direct_maps.submit(live.worker, line_parity.render, sc, opts).result(timeout=90)
                live._commit_ink(index,packet)
                actual = np.fromfile(output/str(index),np.uint8).reshape(h,w,4)
                row['preview'] = line_scores(cpu,on_white(preview))
                row['live'] = line_scores(cpu,on_white(actual))
                row['ms'] = round((time.monotonic()-t)*1000,2)
                assert min(row['preview']['score'],row['live']['score']) >= 99, row
                if index % 10 == 0 or quick:
                    print('CASE',case, row['preview']['score'], row['live']['score'],row['ms'],flush=True)
            except Exception as exc:
                traceback.print_exc()
                row['error'] = repr(exc)
                print('FAIL',case,repr(exc),flush=True)
            results.append(row)
            if index>=4 and all('error' in r for r in results):
                break
    finally:
        panel.stop()
        live.worker.shutdown(wait=True)
        (out/'matrix.json').write_text(json.dumps(dict(width=w,height=h,cases=results),indent=2))
    failed = [r['name'] for r in results if 'error' in r]
    print('MATRIX',len(results),'failed',len(failed),failed[:15],flush=True)
    if failed:
        raise RuntimeError('Line comparison failed')
    for i,name in enumerate(cases,1):
        if name.endswith('-both') and name.startswith('s') and not quick:
            original = np.fromfile(output/str(i-3),np.uint8).reshape(h,w,4)
            color = np.fromfile(output/str(i-2),np.uint8).reshape(h,w,4)
            width = np.fromfile(output/str(i-1),np.uint8).reshape(h,w,4)
            assert np.any(original[:,:,:3]!=color[:,:,:3]), ('inactive color map',name)
            assert np.any(original[:,:,3]!=width[:,:,3]), ('inactive width map',name)
    if animated:
        assert len({(output/str(i)).read_bytes() for i in range(1,13)}) == 12
    elif not quick or edits_only:
        frames = {r['name']:r['frame'] for r in results}
        def same(a, b):
            return (output/str(frames['edit-'+a])).read_bytes() == (output/str(frames['edit-'+b])).read_bytes()
        assert same('before','undo') and same('width','redo')
        for a,b in [('before','width'),('width','remove'),('remove','faces'),('two-sets','reorder'),
                    ('profile-seed','reseed'),('priority','motion'),('motion','layer-off')]:
            assert not same(a,b), ('Inactive edit', a, b)
    print('PASS line surfaces',len(results),flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('out',type=Path)
    parser.add_argument('--animated', action='store_true')
    parser.add_argument('--edits-only', action='store_true')
    parser.add_argument('--quick',action='store_true')
    parser.add_argument('--width',type=int,default=256)
    parser.add_argument('--height',type=int,default=160)
    args = parser.parse_args()
    args.out = args.out.resolve()
    args.out.mkdir(parents=True,exist_ok=False)
    # On Windows mayaLog can stay locked until mayapy exits.
    private = args.out / 'maya_prefs'
    private.mkdir()
    os.environ.update(MAYA_APP_DIR=str(private), MAYA_SKIP_USERSETUP_PY='1', MAYA_DISABLE_CIP='1')
    from maya import standalone as maya_standalone
    maya_standalone.initialize(name='python')
    try:
        run(args.out, args.quick, args.width, args.height, args.edits_only, args.animated)
    finally:
        maya_standalone.uninitialize()
