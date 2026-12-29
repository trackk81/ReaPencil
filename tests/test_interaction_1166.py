"""ReaPencil preview interaction regression tests for Maya 2025 mayapy."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
from reatoon import osl_sources, rtx_proxy_loader as proxies, toon_viewport as tv


class ReaPanelTests(unittest.TestCase):
    def test_no_scene_switch(self):
        with mock.patch.dict(osl_sources._status, clear=True), mock.patch.object(osl_sources.rt, "cancel") as cancel:
            with self.assertRaises(osl_sources.rt.SceneRequired):
                osl_sources.require_scene("probe", "needs a scene ray")
            self.assertEqual(osl_sources.status()["probe"], ("Arnold scene", "needs a scene ray"))
            cancel.assert_called_once_with("probe")

    def test_no_ipr_callbacks_or_old_ui(self):
        folder = SCRIPTS / "reatoon"
        self.assertFalse((folder / "osl_ipr.py").exists())
        for name in ("toon_viewport", "preview_settings", "osl_sources", "preview_renderers"):
            source = (folder / (name + ".py")).read_text("utf8")
            for retired in ("osl_ipr", "reaPencilPreviewOslAutoArnold", "cmds.arnoldViewport("):
                self.assertNotIn(retired, source, name)

    def test_gpu_click_stays_in_visible_region_before_scaling(self):
        # PySide installs a process-wide import hook. Later tests provide
        # lightweight Maya module doubles which are not Python modules.
        import builtins
        self.addCleanup(setattr, builtins, "__import__", builtins.__import__)
        from PySide6 import QtCore, QtGui
        from reatoon import preview_picking as picking

        widget, lib = mock.Mock(), mock.Mock()
        widget.visibleRegion.return_value = QtGui.QRegion(0, 0, 640, 360)
        widget.devicePixelRatioF.return_value = 1.5
        lib.rp_toon_pick_object.return_value = b"|front"
        with mock.patch.object(picking, "cmds") as mc, mock.patch.object(
            picking, "getCppPointer", return_value=(77,)
        ):
            mc.getPanel.return_value = "modelPanel"
            mc.currentCtx.return_value = "selectSuperContext"
            mc.selectMode.return_value = True
            mc.selectPref.return_value = 4
            mc.modelEditor.return_value = "reaPencilPreview"
            hit = picking.ViewportClick._hit
            for x, y in ((640, 150), (32, 360), (-1, 0), (120, -1)):
                self.assertIsNone(hit("panel", widget, QtCore.QPointF(x, y), lib))
            lib.rp_toon_pick_object.assert_not_called()
            self.assertEqual(hit("panel", widget, QtCore.QPointF(500, 340), lib), b"|front")
            lib.rp_toon_pick_object.assert_called_once_with(b"panel", 77, 750, 510)

    def test_click_shader_packaged(self):
        shader = SCRIPTS / "reatoon/shaders/rtx_pick.dxil"
        self.assertEqual(shader.read_bytes()[:4], b"DXBC")
        self.assertTrue(shader.with_suffix(".hlsl").is_file())
        self.assertIn("rtx_pick.dxil", (ROOT / "tools/package_portable.py").read_text("utf8"))


class MembershipTests(unittest.TestCase):
    def setUp(self):
        self.slots = mock.patch.object(tv, "_sg_to_bucket_idx", {"a": 0, "b": 1})
        self.ramps = mock.patch.object(tv, "_vertex_ramp_targets", {})
        self.slots.start()
        self.ramps.start()
        self.addCleanup(self.slots.stop)
        self.addCleanup(self.ramps.stop)

    @staticmethod
    def sig(a=("m",), b=("n",), first=1, extra=()):
        return extra, (("a", tuple(a), first), ("b", tuple(b), 2)), ()

    def test_material_edit_and_then_duplicate(self):
        proxy = (("shape", "aiStandIn"),)
        old = self.sig()[:2] + (proxy,)
        changed = tv._edited_material_signature(old, [("a", 0, {"weight": .2, "_local": 17})])
        self.assertEqual(changed[1][0], ("a", ("m",), (("weight", .2),)))
        self.assertIs(changed[2], proxy)
        cp = self.sig(("m", "c"), first=(("weight", .2),))
        self.assertEqual(tv._target_changes(changed, cp), [(0, "a", ("c",), ())])
        self.assertIsNone(tv._edited_material_signature(old, [("a", 1, {})]))
        self.assertIsNone(tv._edited_material_signature(None, []))

    def test_stable(self):
        self.assertEqual(tv._target_changes(self.sig(), self.sig()), [])
        self.assertIsNone(tv._target_changes(None, self.sig()))

    def test_single_shape_copy_and_undo(self):
        base, cp = self.sig(), self.sig(("m", "c"))
        self.assertEqual(tv._target_changes(base, cp), [(0, "a", ("c",), ())])
        self.assertEqual(tv._target_changes(cp, base), [(0, "a", (), ("c",))])

    def test_partial_face_copy_and_undo(self):
        base = self.sig()
        cp = self.sig(("m", "c.f[0:2]", "c.f[8]"), ("n", "c.f[3:7]"))
        self.assertEqual(tv._target_changes(base, cp),
                         [(0, "a", ("c.f[0:2]", "c.f[8]"), ()), (1, "b", ("c.f[3:7]",), ())])
        self.assertEqual(tv._target_changes(cp, base),
                         [(0, "a", (), ("c",)), (1, "b", (), ("c",))])

    def test_reassign_existing_surface(self):
        before = self.sig(("m", "c"))
        self.assertIsNone(tv._target_changes(before, self.sig(("m",), ("n", "c"))))
        self.assertIsNone(tv._target_changes(before, self.sig(("m", "c.f[0]"), ("n", "c.f[1]"))))
        partial = self.sig(("m", "c.f[0]"), ("n", "c.f[1]"))
        self.assertIsNone(tv._target_changes(partial, self.sig(("m", "c.f[0]"), ("n",))))
        self.assertIsNone(tv._target_changes(partial, self.sig(("m", "c.f[0]"), ("n", "c.f[1:3]"))))

    def test_rebuild_on_material_or_slot_change(self):
        old = self.sig()
        for new in (self.sig(first=2), self.sig(a=()), self.sig(extra=("unshaded",)), self.sig(a=("m", "m"))):
            self.assertIsNone(tv._target_changes(old, new))
        tv._vertex_ramp_targets["a"] = [123]
        self.assertIsNone(tv._target_changes(old, self.sig(("m", "c"))))
        tv._sg_to_bucket_idx["b"] = 7
        self.assertIsNone(tv._target_changes(old, old))


class ProxyTests(unittest.TestCase):
    def test_same_asset_once_per_sync_all_instances(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "asset.ass"
            source.write_bytes(b"")
            key = (str(source), source.stat().st_mtime_ns, 0, "")
            asset = dict(key="|".join(str(v) for v in key), has_internal_shaders=True)
            cmds = mock.Mock()
            cmds.currentTime.return_value = 1
            cmds.nodeType.return_value = "aiStandIn"
            cmds.getAttr.side_effect = lambda name: str(source) if name.endswith(".dso") else 0
            cmds.listConnections.return_value = []
            signature = (("|one|shape", "aiStandIn"), ("|two|shape", "aiStandIn"))
            lib = mock.Mock()
            lib.rp_toon_rtx_proxy_reuse_asset.return_value = True
            with mock.patch.object(proxies, "cmds", cmds), \
                    mock.patch.dict(proxies._PROXY_ASSET_CACHE, {key: asset}, clear=True), \
                    mock.patch.object(proxies, "_resolve_proxy_path", return_value=str(source)) as resolve:
                for i in (1, 2):
                    self.assertEqual(proxies.sync_proxies_to_cpp(lib, signature=signature), 2)
                    self.assertEqual(resolve.call_count, i)
            cmds.ls.assert_not_called()
            self.assertEqual(lib.rp_toon_rtx_proxy_add_node.call_count, 4)
            self.assertEqual(lib.rp_toon_rtx_proxy_end.call_count, 2)
            lib.rp_toon_rtx_proxy_add_asset.assert_not_called()

    def test_changed_proxy_signature_requires_success(self):
        with mock.patch.object(tv, "_last_proxy_sig", ()), \
                mock.patch.object(proxies, "sync_proxies_to_cpp", side_effect=RuntimeError("retry")) as upload:
            tv._sync_proxy_members(())
            upload.assert_not_called()
            with self.assertRaises(RuntimeError):
                tv._sync_proxy_members((("new", "aiStandIn"),))
            self.assertEqual(tv._last_proxy_sig, ())

    def test_remove_last_proxy(self):
        lib = mock.Mock()
        self.assertEqual(proxies.sync_proxies_to_cpp(lib, signature=()), 0)
        lib.rp_toon_rtx_proxy_begin.assert_called_once_with()
        lib.rp_toon_rtx_proxy_end.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
