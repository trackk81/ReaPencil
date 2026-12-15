"""Vectorized Arnold math node operations on a single RGB value or an image."""
import numpy as np


# Actual MtoA input names. Missing inputs imply constants from Maya's plugs.
INPUTS = dict.fromkeys(('aiAbs', 'aiNegate', 'aiComplement', 'aiExp', 'aiSqrt',
                        'aiFraction', 'aiSign', 'aiReciprocal', 'aiIsFinite',
                        'aiLength', 'aiNormalize', 'aiRgbToVector', 'aiVectorToRgb',
                        'aiTrigo'), ('input',))
INPUTS.update(dict.fromkeys(('aiAdd', 'aiSubtract', 'aiMultiply', 'aiDivide',
                             'aiMin', 'aiMax', 'aiCross', 'aiDot'), ('input1', 'input2')))
INPUTS.update(aiPow=('base', 'exponent'), aiLog=('input', 'base'),
              aiModulo=('input', 'divisor'), aiAtan=('y', 'x'))

OPTIONS = dict.fromkeys(('aiLength', 'aiRgbToVector', 'aiVectorToRgb'), ('mode',))
OPTIONS.update(aiAtan=('units',), aiTrigo=('function', 'units', 'frequency', 'phase'))


def _normalize(v):
    return v / np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1.e-12)


def _trig(v, function, degrees, frequency, phase):
    index = int(function)
    angle = v * frequency + phase
    if index in (3, 4, 5):
        if index in (3, 4):
            angle = np.clip(angle, -1., 1.)
        result = (np.arccos, np.arcsin, np.arctan)[index-3](angle)
        return np.rad2deg(result) if degrees else result
    if degrees:
        angle = np.deg2rad(angle)
    if index in (6, 7, 8):
        return (np.cosh, np.sinh, np.tanh)[index-6](np.clip(angle, -20., 20.))
    return (np.cos, np.sin, np.tan)[index](angle)


def _evaluate(nt, x, y, options):
    if nt == 'aiAdd':
        return x + y
    if nt == 'aiSubtract':
        return x - y
    if nt == 'aiMultiply':
        return x * y
    if nt == 'aiDivide':
        return x / np.where(np.abs(y) < 1.e-6, np.float32(1.e-6), y)
    if nt == 'aiPow':
        return np.power(x, y)
    if nt == 'aiMin':
        return np.minimum(x, y)
    if nt == 'aiMax':
        return np.maximum(x, y)
    if nt == 'aiModulo':
        return np.fmod(x, y)
    if nt == 'aiDot':
        return np.sum(x * y, axis=-1, keepdims=True)
    if nt == 'aiCross':
        return np.cross(x, y)
    if nt == 'aiAbs':
        return np.abs(x)
    if nt == 'aiNegate':
        return -x
    if nt == 'aiComplement':
        return 1. - x
    if nt == 'aiExp':
        return np.exp(np.clip(x, -20., 20.))
    if nt == 'aiLog':
        return np.log(np.maximum(x, 1.e-6)) / np.log(y)
    if nt == 'aiSqrt':
        return np.sqrt(np.maximum(x, 0.))
    if nt == 'aiFraction':
        return x - np.floor(x)
    if nt == 'aiSign':
        return np.sign(x)
    if nt == 'aiReciprocal':
        return np.reciprocal(x)
    if nt == 'aiIsFinite':
        return np.all(np.isfinite(x), axis=-1, keepdims=True)
    if nt == 'aiNormalize':
        return _normalize(x)
    if nt == 'aiLength':
        if options[0] == 0:
            return np.sum(np.abs(x), axis=-1, keepdims=True)
        norm2 = np.sum(x*x, axis=-1, keepdims=True)
        return norm2 if options[0] == 2 else np.sqrt(norm2)
    if nt == 'aiRgbToVector':
        return 2.*x - 1. if options[0] else x
    if nt == 'aiVectorToRgb':
        if options[0] == 2:
            return .5*x + .5
        return _normalize(x) if options[0] else x
    if nt == 'aiAtan':
        angle = np.arctan2(x, y)
        return np.rad2deg(angle) if options[0] else angle
    if nt == 'aiTrigo':
        return _trig(x, *options)
    raise ValueError(nt)


def evaluate(nt, options, x, y=None):
    """Broadcast constants over image operands. Never upload non-finite pixels."""
    with np.errstate(all='ignore'):
        result = np.asarray(_evaluate(nt, x, y, options), dtype=np.float32)
    if result is x or result is y:
        result = result.copy()
    result = np.nan_to_num(result, copy=False, nan=0., posinf=0., neginf=0.)
    return np.broadcast_to(result, (*result.shape[:-1], 3))
