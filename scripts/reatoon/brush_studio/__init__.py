# -*- coding: utf-8 -*-
"""Brush Studio integration for ReaPencil (dockable 2-step workflow: Set List -> Set Inspector)."""
from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

_PANEL_MODULE = None


def icon_path() -> str:
    """Return the path to the Brush Studio icon PNG."""
    return (Path(__file__).resolve().parent.parent / "icons" / "brush_studio.png").as_posix()


def _load_panel():
    global _PANEL_MODULE
    if _PANEL_MODULE is not None:
        return _PANEL_MODULE
    path = Path(__file__).resolve().parent / "src" / "setpanel.py"
    spec = spec_from_file_location("_reapencil_brush_studio_setpanel", str(path))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    _PANEL_MODULE = module
    return module


def register():
    """Register Brush Studio Arnold C++ extensions (BSOutline, BSUnifiedShadow) if available."""
    module = _load_panel()
    try:
        module.m.outline.register()
        module.m.unified.register()
    except Exception as exc:
        try:
            from maya import cmds
            cmds.warning("Brush Studio | " + str(exc))
        except Exception:
            pass


def show():
    """Open dockable Brush Studio Window 1 (Container List). Window 2 opens when a studio is selected."""
    module = _load_panel()
    register()
    return module.show_list()


def close():
    """Close both Brush Studio workspace panels (Container List and Inspector) if open."""
    if _PANEL_MODULE is None:
        return
    try:
        _PANEL_MODULE.close_all()
    except Exception:
        pass


def _restore_list_workspace():
    try:
        module = _load_panel()
        register()
        module._restore_list_workspace()
    except Exception:
        pass


def _restore_inspector_workspace():
    try:
        module = _load_panel()
        register()
        module._restore_inspector_workspace()
    except Exception:
        pass


def _on_list_closed():
    try:
        if _PANEL_MODULE is not None:
            _PANEL_MODULE._on_list_closed()
    except Exception:
        pass


def _on_inspector_closed():
    try:
        if _PANEL_MODULE is not None:
            _PANEL_MODULE._on_inspector_closed()
    except Exception:
        pass


def _on_visibility_changed():
    try:
        from .. import post_process
        post_process._schedule_viewport_repaint()
    except Exception:
        pass


def refresh_language():
    """Rebuild open Brush Studio dockable windows when the ReaPencil UI language changes."""
    if _PANEL_MODULE is None:
        return
    try:
        _PANEL_MODULE.refresh_language()
    except Exception:
        pass
