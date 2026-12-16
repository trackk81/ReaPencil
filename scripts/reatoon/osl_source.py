"""Read Maya OSL ports and MtoA's already-loaded shader registry.

An aiOslShader owns its compiled source in .code. The Attribute Editor keeps
unfinished edits separately in .codeCache. External OSO shaders have their
own Maya node types. Discovery never initializes Arnold, compiles source, or
loads plugins. It must run on the Maya thread.
"""
import os
import re
from functools import lru_cache
from typing import NamedTuple

try:
    from maya import cmds
except ImportError:  # Host-free tests and tooling can still query known types.
    cmds = None


class Source(NamedTuple):
    code: str
    path: str
    shader: str
    inputs: dict
    outputs: dict
    output: str
    channel: int | None
    aliases: dict

    @property
    def output_type(self):
        return self.outputs.get(self.output, '')

    def input_plug(self, name):
        return self.aliases.get(name, name)

    def output_plug(self, name):
        return self.aliases.get(name, name)


def resolve_path(raw):
    """Resolve an existing file in the current Maya project or scene directory."""
    if not raw or not isinstance(raw, str) or '\0' in raw:
        return ''
    path = os.path.expanduser(os.path.expandvars(raw))
    if os.path.isabs(path):
        return os.path.normpath(path) if os.path.isfile(path) else ''
    root = cmds.workspace(query=True, rootDirectory=True)
    candidate = os.path.join(root, path)
    if os.path.isfile(candidate):
        return os.path.abspath(candidate)
    scene = cmds.file(query=True, sceneName=True)
    if scene:
        candidate = os.path.join(os.path.dirname(scene), path)
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
    return ''


@lru_cache(maxsize=48)
def _gpu_file(path, stamp, size):
    """Read the bounded OSL text only. Never invoke a preprocessor or shader."""
    if not 0 < size <= 131072:
        raise ValueError('OSL source size')
    with open(path, 'rb') as stream:
        code = stream.read(size+1).decode('utf-8-sig')
    if '\0' in code or len(code) > 32768:
        raise ValueError('OSL source size or encoding')
    return code


def gpu_source(source):
    """Resolve a source-backed OSL node for the numeric RTX compiler only.

    Keep discover() unchanged for Arnold: native .oso loads still refer to the
    original file and retain its registered aliases. A sibling .osl can be used
    for a registered binary if its shader name and requested output agree.
    """
    if source.code:
        code = source.code
    else:
        stem, ext = os.path.splitext(source.path)
        if ext.lower() not in ('.osl', '.oso'):
            raise ValueError('No OSL source file')
        path = stem + '.osl' if ext.lower() == '.oso' else source.path
        if not os.path.isfile(path):
            raise ValueError('A compiled OSO needs matching .osl source for GPU execution')
        stat = os.stat(path)
        code = _gpu_file(path, stat.st_mtime_ns, stat.st_size)
    # Built-ins used below are part of our compiler. Other preprocessor
    # statements are deliberately not expanded and fail lexical validation.
    if '#' in code:
        code = re.sub(r'^[ \t]*#[ \t]*include[ \t]*(?:<stdosl\.h>|"stdosl\.h")[ \t]*\r?$',
                      '', code, flags=re.M)
    if source.code:
        return source._replace(code=code)
    cleaned = re.sub(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"', ' ', code, flags=re.S)
    shader = re.search(r'\b(?:shader|surface)\s+(\w+)', cleaned)
    if not shader or (ext.lower() == '.oso' and source.shader and shader[1] != source.shader):
        raise ValueError('Source shader name does not match the registered shader')
    declared = {name: kind for kind, name in re.findall(
        r'\boutput\s+(int|float|color|point|vector|normal)\s+(\w+)\s*=', cleaned[shader.end():])}
    output = source.output
    if output not in declared and output in ('', 'outValue', 'outColor') and declared:
        output = next(iter(declared))
    if output not in declared:
        raise ValueError('Missing numeric OSL output')
    return source._replace(code=code, output=output, outputs=declared)


_external = None


def _registered():
    """Snapshot descriptors only, never retain pointers into Arnold's universe."""
    global _external
    if _external is not None:
        return _external
    # Negative lookups must also be cheap in scenes without MtoA. Rebuild
    # when _watch_toon_nodes refreshes the set of Maya node types.
    _external = {}
    try:
        if not cmds.pluginInfo('mtoa', query=True, loaded=True):
            return {}
        import arnold as ai
        if not ai.AiArnoldIsActive():
            return {}
    except (ImportError, RuntimeError, AttributeError):
        return {}

    types = {
        ai.AI_TYPE_RGB: 'color', ai.AI_TYPE_RGBA: 'color',
        ai.AI_TYPE_CLOSURE: 'closure', ai.AI_TYPE_VECTOR: 'vector',
        ai.AI_TYPE_FLOAT: 'float', ai.AI_TYPE_STRING: 'string',
        ai.AI_TYPE_INT: 'int', ai.AI_TYPE_UINT: 'int', ai.AI_TYPE_BYTE: 'int',
        ai.AI_TYPE_BOOLEAN: 'int', ai.AI_TYPE_ENUM: 'int',
    }

    def name_override(entry, name):
        result = ai.AtStringStruct()
        if ai.AiMetaDataGetStr(entry, name, 'maya.name', ai.byref(result)):
            return str(result)
        return ''

    def ports(entry, count, get, aliases):
        result = {}
        for i in range(count(entry)):
            param = get(entry, i)
            name = str(ai.AiParamGetName(param))
            kind = types.get(ai.AiParamGetType(param))
            if kind and name != 'name':
                result[name] = kind
                alias = name_override(entry, name)
                if alias:
                    aliases[name] = alias
        return result

    registry = {}
    maya_types = set(cmds.pluginInfo('mtoa', query=True, dependNode=True) or [])
    iterator = ai.AiUniverseGetNodeEntryIterator(ai.AI_NODE_SHADER)
    try:
        while not ai.AiNodeEntryIteratorFinished(iterator):
            entry = ai.AiNodeEntryIteratorGetNext(iterator)
            path = str(ai.AiNodeEntryGetFilename(entry) or '')
            if not path.lower().endswith(('.oso', '.osl')):
                continue
            shader = str(ai.AiNodeEntryGetName(entry))
            maya_type = name_override(entry, None) or 'ai' + ''.join(
                part[:1].upper() + part[1:] for part in shader.split('_'))
            if maya_type not in maya_types:
                continue
            aliases = {}
            inputs = ports(entry, ai.AiNodeEntryGetNumParams, ai.AiNodeEntryGetParameter, aliases)
            outputs = ports(entry, ai.AiNodeEntryGetNumOutputs, ai.AiNodeEntryGetOutput, aliases)
            registry[maya_type] = Source('', path, shader, inputs, outputs, '', None, aliases)
    finally:
        ai.AiNodeEntryIteratorDestroy(iterator)
    _external = registry
    return registry


def external_types(refresh=False):
    """Maya node type to registered file. Refresh when MtoA reloads plugins."""
    global _external
    if refresh:
        _external = None
    return {typ: source.path for typ, source in _registered().items()}


def is_osl_type(ntype):
    if ntype == 'aiOslShader':
        return True
    if _external is not None:
        return ntype in _external
    return isinstance(ntype, str) and ntype.startswith('ai') and ntype in _registered()


def _embedded_ports(node, code):
    # The Maya category lists the compiled top-level ports, excluding child
    # components. Only closures and string menus need source disambiguation.
    clean = re.sub(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"', ' ', code, flags=re.S)
    special = {name: kind.split()[0] for kind, name in
               re.findall(r'\b(closure\s+color|string)\s+(\w+)', clean)}

    def ports(**flags):
        result = {}
        for name in cmds.listAttr(node, userDefined=True, category='oslAttribute', **flags) or []:
            kind = cmds.getAttr(node + '.' + name, type=True)
            if name in special:
                kind = special[name]
            elif kind in ('float3', 'double3'):
                kind = 'color' if cmds.attributeQuery(name, node=node, usedAsColor=True) else 'vector'
            elif kind in ('long', 'short', 'byte', 'bool', 'enum'):
                kind = 'int'
            elif kind == 'double':
                kind = 'float'
            result[name] = kind
        return result

    return ports(write=True), ports(read=True)


def discover(node, output=None, code=None):
    """Return the actual OSL output, optional RGB/XYZ component and typed ports.

    Input keys are OSL parameter names. MtoA registers them as the Maya long
    name on aiOslShader and short name on standalone .oso nodes.
    """
    ntype = cmds.nodeType(node)
    if ntype == 'aiOslShader':
        if code is None:
            code = cmds.getAttr(node + '.code') or ''
        inputs, outputs = _embedded_ports(node, code)
        path = shader = ''
        if not code:
            shader = cmds.getAttr(node + '.shadername') or ''
            if shader.lower().endswith(('.oso', '.osl')):
                path = resolve_path(shader)
                shader = os.path.splitext(os.path.basename(shader))[0]
                registered = next((s for s in _registered().values() if path and
                                   os.path.normcase(s.path) == os.path.normcase(path)), None)
            else:
                registered = next((s for s in _registered().values() if s.shader == shader), None) if shader else None
            if registered:
                # A generic node referencing a registered shader can expose
                # only outValue. The first named output is Arnold's default.
                shader, path = registered.shader, registered.path
                outputs = outputs or registered.outputs
        source = Source(code, path, shader, inputs, outputs, '', None, {})
    else:
        source = _registered().get(ntype, Source('', '', '', {}, {}, '', None, {}))

    return select_output(node, source, output)


def select_output(node, source, output):
    """Resolve a named component without rescanning the compiled node."""
    port = (output or '').rsplit('.', 1)[-1]
    channel = None
    if port and port not in source.outputs and cmds.attributeQuery(port, node=node, exists=True):
        port = cmds.attributeQuery(port, node=node, longName=True)
        parent = cmds.attributeQuery(port, node=node, listParent=True)
        if parent:
            children = cmds.attributeQuery(parent[0], node=node, listChildren=True)
            channel = children.index(port)
            port = parent[0]
        port = next((name for name in source.outputs if source.output_plug(name) == port), port)
    if port not in source.outputs and port in ('', 'outValue', 'outColor'):
        port = next(iter(source.outputs), port)
    return source._replace(output=port, channel=channel)
