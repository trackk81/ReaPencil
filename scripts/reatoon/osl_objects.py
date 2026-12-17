"""Per-DAG-path bindings for object-space RTX OSL layers.

A shading engine owns one compiled graph. Native material records own the
transform inputs. Their names are internal and never become Maya nodes.
"""


def matrix_slots(layers):
    """Only op 30 with object transforms has a second (forward) matrix."""
    for i, layer in enumerate(layers):
        flags = layer[6]
        op = flags >> 24
        if op in (31, 34) or (op == 9 and flags & 262146 == 262146):
            yield i, 0
        elif op == 30 and flags & 1:
            yield i, 0
            yield i + 1, 1


def required(spec):
    return bool(spec) and any(matrix_slots(spec.get('rtx_proj_layers') or ()))


def rebind(spec, matrices):
    """Copy the layer headers, sharing the compiled instructions and maps."""
    layers = spec.get('rtx_proj_layers') or ()
    updated = None
    for i, direction in matrix_slots(layers):
        matrix = matrices[direction]
        if layers[i][0] != matrix:
            if updated is None:
                updated = list(layers)
            updated[i] = (matrix, *layers[i][1:])
    if updated is None:
        return spec
    return dict(spec, rtx_proj_layers=tuple(updated))


def split_targets(sg, targets):
    """Keep full DAG names, including instances and ranges of polygon faces."""
    groups = {}
    for target in targets:
        path = target.partition('.f[')[0]
        groups.setdefault(path, []).append(target)
    # Preserve the original SG name for native lookup. Suffixes contain a
    # separator that is illegal in Maya names, avoiding collisions with SGs.
    return tuple((sg if i == 0 else sg + '#' + path, path, groups[path])
                 for i, path in enumerate(sorted(groups)))


def pair(matrix):
    if matrix.isSingular():
        raise ValueError('Degenerate object space')
    return tuple(matrix.inverse()), tuple(matrix)

