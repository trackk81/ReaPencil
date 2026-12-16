"""Preference and diagnostics for material and line-map execution in Maya."""
_BAKE_OPTION = 'reaPencilAllowLegacyTextureBake'
_warnings = {}


def allow_bake():
    """Only the explicit compatibility switch permits generating a UV tile."""
    try:
        from maya import cmds
        return bool(cmds.optionVar(exists=_BAKE_OPTION) and cmds.optionVar(query=_BAKE_OPTION))
    except (ImportError, AttributeError, RuntimeError):
        return False


def unsupported(node, reason):
    """Report the actual node rather than hiding a partial preview."""
    key = str(node)
    reason = str(reason)
    if _warnings.get(key) == reason:
        return
    _warnings[key] = reason
    if len(_warnings) > 200:
        _warnings.pop(next(iter(_warnings)))
    try:
        from maya import cmds
        cmds.warning('ReaPencil · %s · %s' % (key, reason))
    except (ImportError, RuntimeError, AttributeError):
        pass


def configure(value):
    from maya import cmds
    from . import line_parity, preview_maps, toon_viewport
    cmds.optionVar(intValue=(_BAKE_OPTION, int(bool(value))))
    _warnings.clear()
    preview_maps.reset_scene()
    toon_viewport._all_sgs_dirty = True
    toon_viewport._sg_spec_cache.clear()
    toon_viewport.mark_dirty()
    line_parity.invalidate_maps()
    cmds.refresh(force=True)
