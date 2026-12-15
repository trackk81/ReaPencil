"""Run with Python + NumPy and an Arnold SDK. Set ARNOLD_ROOT outside Maya 2025."""
import itertools
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np


def check(ai, universe):
    import reatoon
    from reatoon import arnold_math, rtx_proxy_loader as proxy

    names = itertools.count()
    images = []

    def node(kind):
        return ai.AiNode(universe, kind, f'{kind}_{next(names)}')

    def evaluate(n):
        return proxy._eval_arnold_node(ai, n, '', {}, bake_res=8)

    def upload(tx, key):
        assert np.isfinite(tx).all(), key
        images.append(tx)
        return len(images) - 1

    def material(n):
        recorder = SimpleNamespace(_tex_cache={}, _upload_texture_array=upload)
        with patch.object(reatoon, 'toon_viewport', recorder, create=True):
            return proxy._extract_arnold_material(ai, n)

    for key in arnold_math.INPUTS:
        name = re.sub(r'(?<!^)([A-Z])', r'_\1', key[2:]).lower()
        op = node(name)
        assert op, name
        v, tx = evaluate(op)
        assert tx is None and np.isfinite(v).all(), (name, v)

    power = node('pow')
    ai.AiNodeSetRGB(power, 'base', .5, .25, .3)
    ai.AiNodeSetRGB(power, 'exponent', 2., 3., 1.)
    np.testing.assert_allclose(evaluate(power)[0][:3], (.25, .015625, .3))
    dot = node('dot')
    ai.AiNodeSetVec(dot, 'input1', 1., 2., 3.)
    ai.AiNodeSetVec(dot, 'input2', 2., 1., 0.)
    np.testing.assert_allclose(evaluate(dot)[0][:3], (4.,)*3)
    sel = node('switch_rgba')
    ai.AiNodeSetInt(sel, 'index', 17)
    ai.AiNodeSetRGBA(sel, 'input17', .25, .5, .75, 1.)
    assert evaluate(sel)[0] == (.25, .5, .75, 1.)

    # MtoA exports UV region masks as state_float -> uv_transform.r ->
    # compare -> switch_rgba -> channel-wise multiply.
    u = node('state_float')
    ai.AiNodeSetStr(u, 'variable', 'u')
    uv = node('uv_transform')
    ai.AiNodeLink(u, 'passthrough.r', uv)
    compare = node('compare')
    ai.AiNodeSetStr(compare, 'test', '>=')
    ai.AiNodeLinkOutput(uv, 'r', compare, 'input1')
    ai.AiNodeSetFlt(compare, 'input2', .5)
    ai.AiNodeLink(compare, 'index', sel)
    ai.AiNodeSetRGBA(sel, 'input0', 0., 1., 1., 1.)
    ai.AiNodeSetRGBA(sel, 'input1', 1., 0., 0., 1.)
    product = node('multiply')
    ai.AiNodeSetRGB(product, 'input1', 0., 0., 0.)
    ai.AiNodeLinkOutput(sel, 'r', product, 'input1.r')
    ai.AiNodeSetRGB(product, 'input2', .5, .5, .5)
    _, tx = evaluate(product)
    assert np.all(tx[:, :4, 0] == 0.) and np.all(tx[:, 4:, 0] == .5)

    surf = node('standard_surface')
    ai.AiNodeSetRGB(surf, 'emission_color', .1, .5, 1.)
    ai.AiNodeLinkOutput(product, 'r', surf, 'emission')
    ai.AiNodeLinkOutput(sel, 'g', surf, 'opacity')
    ai.AiNodeLink(u, 'specular_roughness', surf)
    ai.AiNodeLinkOutput(sel, 'b', surf, 'metalness')
    ai.AiNodeSetFlt(surf, 'specular', .25)
    m = material(surf)
    assert min(m.emissionTexIdx, m.opacityTexIdx, m.pbrTexIdx) >= 0 and m.emissionWeight == 1.
    emission = images[m.emissionTexIdx]
    assert np.all(emission[:, :256, 1] == 0.) and np.all(emission[:, 256:, 1] == .25)
    opacity = images[m.opacityTexIdx]
    assert np.all(opacity[:, :256, 0] == 1.) and np.all(opacity[:, 256:, 0] == 0.)
    pbr = images[m.pbrTexIdx]
    assert np.array_equal(pbr[..., 0], opacity[..., 0])
    assert np.all(pbr[..., 2:] == 1.) and m.specWeight == .25 and m.specRoughness == m.metalness == 1.
    np.testing.assert_allclose(pbr[0, :, 1], (np.arange(512) + .5) / 512)

    p = node('openpbr_surface')
    ai.AiNodeSetFlt(p, 'base_weight', .5)
    ai.AiNodeSetFlt(p, 'base_metalness', .25)
    ai.AiNodeSetFlt(p, 'geometry_opacity', .75)
    ai.AiNodeSetFlt(p, 'thin_film_weight', 1.)
    ai.AiNodeSetFlt(p, 'thin_film_thickness', .5)
    ai.AiNodeSetFlt(p, 'subsurface_radius', 2.)
    ai.AiNodeSetRGB(p, 'subsurface_radius_scale', .25, .5, .75)
    switch = node('switch_shader')
    ai.AiNodeSetInt(switch, 'index', 11)
    ai.AiNodeLink(p, 'input11', switch)
    m = material(switch)
    assert m.baseWeight == .5 and m.metalness == .25 and m.opacity == .75
    assert m.thinFilmThickness == 500 and m.sssScale == 2 and m.sssRadius[:] == [.25, .5, .75]
    print('PASS Arnold stand-in maps, surface switches, OpenPBR and', len(arnold_math.INPUTS), 'math nodes')


if __name__ == '__main__':
    sdk = Path(os.environ.get('ARNOLD_ROOT', r'C:\Program Files\Autodesk\Arnold\maya2025'))
    sys.path[:0] = [str(Path(__file__).resolve().parents[1] / 'scripts'), str(sdk / 'scripts')]
    if os.name == 'nt':
        dlls = os.add_dll_directory(str(sdk / 'bin'))
        os.environ['PATH'] = str(sdk / 'bin') + os.pathsep + os.environ['PATH']
    import arnold
    arnold.AiBegin()
    u = arnold.AiUniverse()
    try:
        with patch.dict(sys.modules, {'maya': SimpleNamespace(cmds=None), 'maya.api': SimpleNamespace(OpenMaya=None)}):
            check(arnold, u)
    finally:
        arnold.AiUniverseDestroy(u)
        arnold.AiEnd()
