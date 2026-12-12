"""Read the supported input subset of external Arnold surface materials."""
from functools import lru_cache
import math
from pathlib import Path
from xml.etree import ElementTree as ET

SCALARS = {
    'base':'base_weight', 'base_weight':'base_weight', 'metalness':'pbr_metalness',
    'base_metalness':'pbr_metalness', 'base_diffuse_roughness':'pbr_diffuse_roughness',
    'diffuse_roughness':'pbr_diffuse_roughness', 'specular':'spec_weight',
    'specular_weight':'spec_weight', 'specular_roughness':'spec_roughness',
    'specular_ior':'pbr_spec_ior', 'coat':'pbr_coat_weight', 'coat_weight':'pbr_coat_weight',
    'coat_roughness':'pbr_coat_roughness', 'coat_ior':'pbr_coat_ior',
    'transmission':'pbr_transmission','transmission_weight':'pbr_transmission',
    'subsurface':'pbr_subsurface','subsurface_weight':'pbr_subsurface',
    'emission':'emission_weight','emission_luminance':'emission_weight',
    'geometry_opacity':'pbr_scalar_opacity', 'fuzz_weight':'pbr_sheen_weight',
}
COLORS = {'base_color':'base_color', 'specular_color':'spec_color',
          'coat_color':'pbr_coat_color', 'emission_color':'emission_color',
          'transmission_color':'pbr_trans_color', 'subsurface_color':'shadow_color',
          'fuzz_color':'pbr_sheen_color'}


@lru_cache(maxsize=32)
def materialx(path, name, stamp):
    """No includes, external shader execution or automatic network fetches."""
    if path.stat().st_size > 16*1024*1024:
        return None
    root = ET.parse(path).getroot()
    nodes = {e.get('name'): e for e in root if e.get('name')}
    node = nodes.get(name) if name else next((e for e in root if e.tag == 'surfacematerial'), None)
    if node is None and not name:
        node = next((e for e in root if e.tag in ('standard_surface','open_pbr_surface')), None)
    if node is not None and node.tag == 'surfacematerial':
        ref = next((e.get('nodename') for e in node if e.get('name')=='surfaceshader'), None)
        node = nodes.get(ref)
    if node is None or node.tag not in ('standard_surface','open_pbr_surface'):
        return None
    data = {}
    for item in node.findall('input'):
        key = item.get('name','').lower()
        if key not in SCALARS and key not in COLORS:
            continue
        source = nodes.get(item.get('nodename'))
        if source is not None and key=='base_color' and source.tag=='image':
            filename = next((e.get('value') for e in source if e.get('name')=='file'),None)
            if filename and not filename.startswith(('//', chr(92)*2)):
                data['image'] = str(path.parent/filename)
            continue
        if not item.get('value'):
            continue
        numbers = tuple(float(t) for t in item.get('value').split(','))
        if not all(math.isfinite(v) for v in numbers):
            continue
        if key in SCALARS and len(numbers)==1:
            data[SCALARS[key]] = numbers[0]
        elif key in COLORS and len(numbers)==3:
            data[COLORS[key]] = numbers
    return data


def read_axf(root, path, directory, scale):
    """Run only in a separate mayapy process. Never touch Maya's active Arnold universe."""
    import ctypes as c
    import os
    import sys
    sys.path.insert(0,str(root/'scripts'))
    with os.add_dll_directory(str(root/'bin')):
        import arnold as ai
        dll = c.CDLL(str(root/'bin'/'AxFtoA.dll'))
        export = dll.AxFtoAGetShader
        export.argtypes = [c.POINTER(ai.AtUniverse),c.c_char_p,c.c_char_p,c.c_float]
        export.restype = c.POINTER(ai.AtNode)
        ai.AiBegin()
        universe = ai.AiUniverse()
        try:
            dll.AxFtoASessionStart()
            node = export(universe,str(path).encode(),str(directory).encode(),scale)
            if not node:
                raise ValueError('AxF conversion failed')
            return read_surface(ai, node)
        finally:
            dll.AxFtoASessionEnd()
            ai.AiUniverseDestroy(universe)
            ai.AiEnd()


def read_surface(ai, node):
    entry = ai.AiNodeGetNodeEntry(node)
    data = {}
    for name,key in {**SCALARS, **COLORS}.items():
        param = name.replace('_ior','_IOR')
        if not ai.AiNodeEntryLookUpParameter(entry, param):
            continue
        link = ai.AiNodeGetLink(node, param)
        if link:
            if name=='base_color' and ai.AiNodeEntryGetName(ai.AiNodeGetNodeEntry(link))=='image':
                data['image'] = ai.AiNodeGetStr(link,'filename')
            continue
        if name in COLORS:
            c = ai.AiNodeGetRGB(node,param)
            data[key] = (c.r,c.g,c.b)
        else:
            data[key] = ai.AiNodeGetFlt(node,param)
    if not data:
        raise ValueError('Unknown AxF shader model')
    return data


if __name__ == '__main__':
    import json
    import sys
    root, path, directory, scale = sys.argv[1:]
    data = read_axf(Path(root),Path(path),Path(directory),float(scale))
    (Path(directory)/'surface.json').write_text(json.dumps(data,allow_nan=False),encoding='utf8')
