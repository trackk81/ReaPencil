"""Accelerate plain Q-tool clicks on known surfaces of large ReaPencil views."""
from maya import cmds
from PySide6 import QtCore, QtWidgets
from shiboken6 import getCppPointer


E = QtCore.QEvent.Type
_CLICK_EVENTS = frozenset((E.MouseButtonPress, E.MouseButtonRelease, E.MouseButtonDblClick,
                           E.KeyPress, E.KeyRelease, E.ApplicationDeactivate, E.FocusOut,
                           E.WindowDeactivate))
_PENDING_EVENTS = _CLICK_EVENTS.union((E.MouseMove, E.Hide, E.UngrabMouse, E.Wheel))


class ViewportClick:
    """Hold a single press until it becomes a click or a Maya drag."""

    def __init__(self):
        self.pending = None
        self.replaying = False
        self.keys = set()

    def reset(self):
        self.pending = None
        self.keys.clear()

    def _deliver(self, widget, press):
        self.replaying = True
        try:
            QtCore.QCoreApplication.sendEvent(widget, press)
        finally:
            self.replaying = False

    @staticmethod
    def _hit(panel, widget, pos, library):
        if (not library or not hasattr(library, 'rp_toon_pick_object') or not panel
                or cmds.getPanel(typeOf=panel) != 'modelPanel'
                or cmds.currentCtx() != 'selectSuperContext'
                or not cmds.selectMode(q=True, object=True)
                or cmds.selectPref(q=True, clickBoxSize=True) > 4
                or cmds.modelEditor(panel, q=True, rendererOverrideName=True) != 'reaPencilPreview'):
            return None
        # A model panel may render beyond the area exposed by Maya's docks.
        # visibleRegion() and QMouseEvent.position() both use logical pixels.
        if not widget.visibleRegion().contains(pos.toPoint()):
            return None
        scale = widget.devicePixelRatioF()
        return library.rp_toon_pick_object(panel.encode('utf8'), getCppPointer(widget)[0],
                                           int(pos.x() * scale), int(pos.y() * scale))

    def handle(self, widget, event, library, kind):
        if self.replaying or kind not in (_PENDING_EVENTS if self.pending else _CLICK_EVENTS):
            return False
        if kind == E.ApplicationDeactivate:
            self.reset()
            return False
        if kind in (E.FocusOut, E.WindowDeactivate):
            # The matching key-up may go to another editor or application.
            self.keys.clear()
            if not self.pending:
                return False
        if kind in (E.KeyPress, E.KeyRelease):
            if not event.isAutoRepeat():
                if kind == E.KeyPress:
                    self.keys.add(event.key())
                else:
                    self.keys.discard(event.key())
            return False
        if not isinstance(widget, QtWidgets.QWidget):
            return False
        left = QtCore.Qt.MouseButton.LeftButton
        if self.pending:
            identity, press, name, panel = self.pending
            same = getCppPointer(widget)[0] == identity
            if kind in (E.FocusOut, E.Hide, E.WindowDeactivate, E.UngrabMouse):
                if same:
                    self.pending = None
                return False
            if not same:
                if kind in (E.MouseButtonRelease, E.MouseButtonPress, E.MouseButtonDblClick):
                    self.pending = None
                return False
            if kind == E.MouseMove and not event.buttons() & left:
                self.pending = None
                return False
            moved = (press.position() - event.position()).manhattanLength() > 3.0
            plain = event.modifiers() == QtCore.Qt.KeyboardModifier.NoModifier and not self.keys
            if kind == E.MouseMove and plain and not moved and event.buttons() == left:
                return True
            self.pending = None
            if (kind == E.MouseButtonRelease and event.button() == left and plain and not moved):
                try:
                    # Revalidate the view, object mask, generation and DAG path on release.
                    if (cmds.getPanel(withFocus=True) == panel
                            and self._hit(panel, widget, press.position(), library) == name):
                        cmds.select(name.decode('utf8'), replace=True)
                        event.accept()
                        return True
                except (RuntimeError, ValueError, TypeError, AttributeError):
                    pass
            # Give Maya the original press before it processes a marquee or chord.
            if kind != E.MouseButtonPress or event.button() != left:
                self._deliver(widget, press)
            return False
        if (kind != E.MouseButtonPress or event.button() != left or event.buttons() != left
                or event.modifiers() != QtCore.Qt.KeyboardModifier.NoModifier or self.keys):
            return False
        panel = cmds.getPanel(withFocus=True)
        name = self._hit(panel, widget, event.position(), library)
        if not name or not name.startswith(b'|'):
            return False
        self.pending = (getCppPointer(widget)[0], event.clone(), name, panel)
        event.accept()
        return True
