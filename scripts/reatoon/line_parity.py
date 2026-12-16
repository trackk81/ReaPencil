"""Shared CPU line layer used by ReaPencil Preview and Live.

Maya evaluation belongs to snapshot() on the UI thread. render() consumes
only the resulting arrays and settings and is safe on a preview worker.
"""
import threading

OPTION = 'reaPencilMatchCpuLines'
_revision = 0
# Both views can request a frame after the same edit. Serialize their large
# depth workspaces and writes to shared edge/BVH caches, never the Maya UI.
_render_lock = threading.Lock()


def enabled():
    from maya import cmds
    return not cmds.optionVar(exists=OPTION) or bool(cmds.optionVar(query=OPTION))


def revision():
    return _revision


def invalidate_maps(identities=()):
    """Invalidate even if a file was reloaded with an identical path and UUID."""
    global _revision
    _revision += 1
    from . import viewport
    viewport.request_refresh(style_changed=True, ink_attr='brush_maps')


def settings_for(scene, base, *, auxiliary=False, exact_visibility=True):
    """Use the same resolved line sets and frozen texture keys in all views."""
    settings = dict(base)
    settings.update(scene.get('settings', {}))
    settings.update(line_sets=scene.get('line_sets', {}), line_only=True,
                    auxiliary_outputs=bool(auxiliary), exact_visibility=bool(exact_visibility),
                    triangle_outlines=True)
    return settings


def snapshot(camera, width, height, aspect, *, mesh_filter=None, camera_override=None, base=None):
    from . import maya_scene
    values = dict(maya_scene.load_settings() if base is None else base)
    values.update(width=int(width), height=int(height))
    values = maya_scene.validate_settings(values)
    if camera_override is None:
        camera_override = maya_scene._camera(camera, float(aspect or (width / height)))
    # The same export as Maya's offline line pass, including alpha cutouts,
    # crease provenance, subdivision, component sets and Maya-evaluated maps.
    scene = maya_scene.export_scene(camera, values, camera_override=camera_override,
                                    include_normals=False, include_materials=False,
                                    geometry_purpose='render', as_arrays=True,
                                    mesh_filter=mesh_filter, allow_empty=True)
    return scene, settings_for(scene, values)


def render(scene, settings):
    from . import renderer
    # Resolution can change while reusing a frozen scene. The caller's
    # current dimensions take priority over the original export dimensions.
    options = dict(settings, line_sets=scene.get('line_sets', settings.get('line_sets', {})),
                   line_only=True, auxiliary_outputs=False, exact_visibility=True,
                   triangle_outlines=True, _match_line_png=True)
    options.pop('_preview_intersections', None)
    options.pop('_preview_profiles', None)
    with _render_lock:
        return renderer.render(scene, None, options)
