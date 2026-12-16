"""Regression tests for interactive brush edits, file changes and CPU layers."""
import importlib.util
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
import reatoon
from reatoon import brush_effects, brush_maps, maya_brush_maps as maps, renderer
from reatoon.cpu_brush import _clip_packed_depth
from reatoon.packed_segments import PackedSegments


class BrushFiles(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.image = Path(folder.name)/'map.png'
        self.image.write_bytes(b'original')
        self.paths = {'file1':str(self.image), 'other':str(self.image)}
        self.inputs = {'ramp1':['file1','place'], 'file1':['place']}
        self.cmds = cmds = MagicMock()
        cmds.getAttr.side_effect = lambda attr, settable=False: (
            True if settable else self.paths[attr.split('.')[0]])
        cmds.workspace.side_effect = lambda expandName: expandName
        cmds.ls.side_effect = lambda name, uuid=False, long=False: [
            'id-'+name if uuid else name.removeprefix('id-')]
        cmds.listHistory.side_effect = lambda node, **kw: self.inputs.get(node, [])
        cmds.nodeType.side_effect = lambda node: 'file' if node in self.paths else node
        cmds.referenceQuery.return_value = False
        self.styles = dict(
            brush_maps={'width':dict(uuid='id-file1', node='renamed')},
            hidden_style=dict(feature_brushes=dict(outline=dict(
                brush_maps={'color':dict(uuid='id-ramp1')}))))

    def test_shared_file_and_hidden_feature_are_invalidated_once_per_edit(self):
        watch = maps.FileWatch()
        watch.reset([self.styles, self.styles], self.cmds)
        self.assertEqual(watch.poll(self.cmds), set())
        self.image.write_bytes(b'replacement')
        watch.reset([self.styles], self.cmds)
        self.assertEqual(watch.poll(self.cmds), {'id-file1', 'id-ramp1'})
        self.assertEqual(watch.poll(self.cmds), set())
        self.cmds.warning.assert_called_once()
        self.cmds.setAttr.assert_not_called()
        self.image.unlink()
        self.assertEqual(watch.poll(self.cmds), {'id-file1', 'id-ramp1'})
        self.image.write_bytes(b'recovered')
        self.assertEqual(watch.poll(self.cmds), {'id-file1', 'id-ramp1'})
        self.paths['file1'] = str(self.image.with_name('new.png'))
        self.assertEqual(watch.poll(self.cmds), {'id-file1', 'id-ramp1'})

    def test_rewire_and_zero_amount_retire_old_dependencies(self):
        watch = maps.FileWatch()
        watch.reset([self.styles], self.cmds)
        self.styles['brush_maps']['width']['amount'] = 0.
        self.inputs['ramp1'] = ['other']
        watch.reset([self.styles], self.cmds)
        self.assertEqual(watch.roots, {'id-other':{'id-ramp1'}})
        self.image.write_bytes(b'after rewire')
        self.assertEqual(watch.poll(self.cmds), {'id-ramp1'})
        watch.reset([], self.cmds)
        self.assertFalse(watch.stamps)
        self.assertFalse(watch.poll(self.cmds))

    def test_explicit_reload_includes_root_and_preflights_referenced_inputs(self):
        root = self.styles['brush_maps']['width']
        self.assertEqual(maps.reload_map(root, self.cmds), 'id-file1')
        self.cmds.setAttr.assert_called_once_with('file1.fileTextureName', str(self.image), type='string')
        self.cmds.setAttr.reset_mock()
        self.inputs['ramp1'].append('other')
        self.cmds.referenceQuery.side_effect = lambda node, **kw: node == 'other'
        with self.assertRaisesRegex(ValueError, 'referenced'):
            maps.reload_map(dict(uuid='id-ramp1'), self.cmds)
        self.cmds.setAttr.assert_not_called()
        self.image.unlink()
        with self.assertRaisesRegex(ValueError, 'not found'):
            maps.reload_map(root, self.cmds)
        self.cmds.setAttr.assert_not_called()


def ui_module(name, cmds):
    spec = importlib.util.spec_from_file_location('reatoon._edit_'+name, ROOT/'scripts'/'reatoon'/(name+'.py'))
    module = importlib.util.module_from_spec(spec)
    fake = SimpleNamespace(cmds=cmds, api=SimpleNamespace(OpenMaya=MagicMock()))
    with patch.dict(sys.modules, {'maya':fake, 'maya.api':fake.api}), \
            patch.object(reatoon, 'line_graph', MagicMock(), create=True), \
            patch.object(reatoon, 'maya_scene', MagicMock(), create=True):
        spec.loader.exec_module(module)
    return module


class EditorRouting(unittest.TestCase):
    def test_live_slider_coalesces_drag_and_commits_final_value_in_one_undo(self):
        cmds = MagicMock()
        cmds.about.return_value = True
        ui = ui_module('brush_ui',cmds)
        ui._editor = lambda:SimpleNamespace(_safe=lambda fn,v:fn(v))
        applied = []
        ui._live_slider('amount',applied.append)
        callbacks = cmds.floatSliderGrp.call_args.kwargs
        cmds.floatSliderGrp.side_effect = [.2,.6,.9]
        with patch.object(ui.time,'monotonic',side_effect=[1.,1.001,1.02]):
            callbacks['dragCommand']()
            callbacks['dragCommand']()
            callbacks['dragCommand']()
            callbacks['changeCommand']()
        self.assertEqual(applied,[.2,.6,.9])
        self.assertEqual([call.kwargs.get('openChunk') for call in cmds.undoInfo.call_args_list],[True,None])
        self.assertTrue(cmds.undoInfo.call_args.kwargs['closeChunk'])

    def test_presets_use_cpu_inheritance_and_update_only_the_selected_brush(self):
        ui = ui_module('brush_ui', MagicMock())
        raw = dict(renderer.DEFAULTS, brush_preset=3, line_pattern=5, brush_density=.3,
                   width_depth_reduction=[1.,3.,1.,0.], brush_maps={'color':dict(uuid='red')},
                   hidden_style=dict(brush_preset=1, feature_brushes=dict(crease=dict(line_width=6.))))
        hidden = ui.resolve_values(raw, True, 'crease')
        self.assertEqual([hidden[k] for k in ('brush_preset','line_pattern','brush_density','line_width')],
                         [1,5,.3,6.])
        self.assertFalse(hidden['brush_maps'])
        self.assertFalse(hidden['width_depth_reduction'])
        ui._target(raw, True, 'crease').update(brush_preset=2)
        self.assertEqual(ui.resolve_values(raw, True, 'crease')['brush_preset'], 2)
        self.assertEqual(ui.resolve_values(raw, True)['brush_preset'], 1)
        self.assertEqual(raw['brush_preset'], 3)
        del raw['hidden_style']
        with self.assertRaises(ValueError):ui._target(raw, True, 'crease')
        self.assertNotIn('hidden_style', raw)

    def test_retained_texture_detach_and_rebind_never_reuses_old_pixels(self):
        cmds = MagicMock()
        cmds.about.return_value = True
        cmds.ls.side_effect = lambda name, **kw:[name]
        cmds.nodeType.return_value = 'ramp'
        cmds.listHistory.return_value = []
        preview = ui_module('preview_maps', cmds)
        preview._lib = lib = MagicMock()
        descriptor = dict(uuid='ramp')
        style = dict(brush_maps={'color':descriptor})
        gpu = MagicMock()
        gpu.sample_map.return_value = dict(pixels=np.ones((2,2,3)))
        with patch.dict(sys.modules, {'reatoon.gpu_line_engine':gpu}):
            for i in range(3):
                preview.watch([style, style])
                self.assertEqual(len(preview._callbacks), 2)
                preview.texture(descriptor)
                preview.texture(descriptor)
                preview.watch([])
                self.assertFalse(preview._textures)
        self.assertEqual(gpu.sample_map.call_count, 3)
        calls = lib.rt_map_texture.call_args_list
        self.assertEqual([v.args[0] for v in calls], [0,0,0])
        self.assertEqual(len(set(v.args[-1] for v in calls)), 3)


def camera():
    return dict(eye=np.zeros(3), basis=np.eye(3), ortho=True, width=128, height=64,
                span=4., focal=64., near=.1, far=100.)


def source(**changes):
    settings = dict(renderer.DEFAULTS, line_width=10., line_color=[1.,0.,0.],
                    brush_maps={'width':dict(texture_id='width'), 'color':dict(texture_id='color')},
                    distance_reduction=.5, width_variation=.4, taper=.8, seed=42)
    settings.update(changes)
    packed = PackedSegments()
    packed.parts = [dict(points=np.array([[[-1.,0.,2.],[1.,0.,2.]]]),
                         settings=settings, flags=np.array([4],np.uint16), count=1,
                         mesh_index=0, mesh='line', line='ink',
                         map_uvs={'':np.array([[[0.,.5],[1.,.5]]])})]
    packed.count = 1
    return packed


def textures():
    return {'width':dict(pixels=np.full((2,2,3),.5)), 'color':dict(pixels=np.array([[[0.,1.,0.]]]))}


class CombinedBrushTests(unittest.TestCase):
    def test_plain_sibling_keeps_hidden_edges_in_mapped_profile_pass(self):
        from reatoon import brush_map_geometry
        def triangle(name,radius,z):
            return dict(name=name,line_set=name,faces=[[0,1,2]],triangles=[[0,1,2]],triangle_faces=[0],
                        vertices=[[-radius,-radius,z],[radius,-radius,z],[0.,radius,z]])
        front,back = triangle('front',1.,0.),triangle('back',.4,-.5)
        front['_brush_map_uvs'] = {'':brush_map_geometry.build_uv_lookup(
            front,[3],[0,1,2],[3],[0,1,2],[[0.,0.],[1.,0.],[.5,1.]])}
        style = dict(brush_maps={'color':dict(texture_id='color')},line_width=3.,
                     width_profile=[[0.,0.,0.,0.,.8,0.,0.],[0.,0.,0.,1.,1.,0.,0.]],
                     width_variation=.4,taper=.5,distance_reduction=.1)
        blocker = dict(hidden_lines=True,hidden_color=[1.,0.,0.],line_color=[0.,0.,1.])
        scene = dict(meshes=[front,back],camera=dict(position=[0.,0.,4.],target=[0.,0.,0.]),
                     line_sets=dict(front=style,back=blocker),brush_map_textures=textures())
        opts = dict(width=96,height=96,supersample=1,line_only=True,auxiliary_outputs=False,
                    intersections=False,wireframe=True,_match_line_png=True)
        image = renderer.render(scene,None,opts)
        self.assertGreater(int(image[...,0].sum()),100)
        self.assertGreater(int(image[...,1].sum()),100)
        self.assertEqual(int(image[...,2].sum()),0)

    def test_modifier_phase_taper_and_width_map_survive_batch_boundaries(self):
        packed = source(dash_length=5., dash_gap=3.)
        brush_maps.coordinates(packed,camera())
        part = packed.parts[0]
        part['edge_ids'] = np.array([13])
        with patch.object(brush_maps, 'BATCH_SIZE', 11):
            batches = list(brush_maps._piece_batches(part,camera(),1,textures()))
        self.assertGreater(len(batches),1)
        t = np.concatenate([p['profile_u'] for p in batches]).mean(axis=1)
        phase = np.random.default_rng(42+13).uniform(0.,2*np.pi)
        expected = 10.*.5/(1.+.5*2.)*(1.+.4*np.sin(t*np.pi*6.+phase))*(1.-.8*np.abs(2.*t-1.))
        np.testing.assert_allclose(np.concatenate([p['mapped_widths'] for p in batches]),expected)
        np.testing.assert_array_equal(np.concatenate([p['flags'] for p in batches])!=0, (t*64)%8<5)
        self.assertTrue(all(not brush_maps.varying_width(p['settings']) for p in batches))
        self.assertEqual(part['settings']['taper'],.8)

    def test_uvless_dashed_edge_does_not_collapse_to_one_sample(self):
        packed = source(dash_length=4., taper=0., width_variation=0., distance_reduction=0.)
        brush_maps.coordinates(packed,camera())
        part = packed.parts[0]
        part['map_uvs'][''].fill(np.nan)
        batches = list(brush_maps._piece_batches(part,camera(),1,textures()))
        flags = np.concatenate([p['flags'] for p in batches])
        self.assertTrue(np.any(flags==0))
        self.assertTrue(np.any(flags!=0))

    def test_original_edge_ids_survive_depth_and_screen_culling(self):
        packed = source()
        part = packed.parts[0]
        points = part['points']
        part['points'] = np.concatenate([points+[0.,0.,110.],points+[100.,0.,0.],points])
        part['flags'] = np.repeat(part['flags'],3)
        part['edge_ids'] = np.arange(3)
        part.pop('map_uvs')
        packed.count = part['count'] = 3
        clipped = _clip_packed_depth(packed,camera(),1)
        np.testing.assert_array_equal(clipped.parts[0]['edge_ids'],[2])

    def test_combined_profile_modifiers_and_maps_draw_native_coverage(self):
        curve = [[0.,0.,0.,0.,.8,0.,0.],[0.,0.,0.,1.,1.,0.,0.]]
        for mapped in (True,False):
            with self.subTest(mapped=mapped):
                packed = source(width_profile=curve, dash_length=7., dash_gap=3.)
                if not mapped:packed.parts[0]['settings'].pop('brush_maps')
                self.assertTrue(brush_effects.required(list(packed.styles())))
                visible = np.zeros((64,128,4),np.float32)
                image,stats = brush_effects.render(packed,camera(),np.full((64,128),np.inf),
                    np.zeros((64,128,3)),visible,None,1,map_textures=textures())
                self.assertTrue(np.isfinite(image).all())
                self.assertGreater(float(image[...,3].sum()),10.)
                self.assertGreater(float(image[...,int(mapped)].sum()),10.)
                self.assertGreater(stats['map_samples'],1)


if __name__=='__main__':
    unittest.main()
