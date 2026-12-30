"""Scene-local remove/restore packets for the independent DXR viewer.

A deleted Maya object may remain alive in the undo queue. Retain a weak
MObjectHandle, never the mesh. Numeric ids are valid only in this snapshot.
"""
from collections import defaultdict


class HistoryLinks:
    """Match inMesh break/restore pairs without swallowing real modeling edits."""
    def __init__(self):
        self.detached = {}
        self.pending = {}
        self.blocked = set()

    def clear_events(self):
        self.pending.clear()
        self.blocked.clear()

    def connection(self, identity, source, plug, made):
        self.pending.setdefault(identity, []).append((source, plug, bool(made)))

    def plan(self, paths, before, after, dirty):
        # The connection callback can follow the dirty callback. Verify the
        # original source and output, including coalesced Delete + Undo.
        candidate = self.detached.copy()
        for path, key in paths.items():
            links = self.pending.get(key, ())
            if key in self.blocked or (path in dirty and not links):
                return None
            hidden = key in before
            for source, plug, made in links:
                if made != hidden:
                    return None
                if made:
                    if candidate.pop(key, None) != (source, plug):
                        return None
                else:
                    candidate[key] = (source, plug)
                hidden = not made
            if (links or key in self.detached) and hidden != (key in after):
                return None
            if links:
                source = links[-1][0]
                # A surviving shared operator can be edited while its target is
                # absent. Only reuse a producer retired by the same deletion.
                if source.isValid() == hidden:
                    return None
        return candidate


class Membership:
    def __init__(self, directory, om):
        self.om = om
        self.history = HistoryLinks()
        self.detached = {}
        self.owners = {}
        self.ambiguous = set()
        self.absent = set()
        self.revision = 0
        self.after_look = 0
        manifest = directory / 'deleteSlots'
        if not manifest.is_file():
            return
        slots = defaultdict(list)
        for row in manifest.read_text(encoding='utf8').splitlines():
            kind, index, path = row.split(' ', 2)
            if kind not in ('S', 'P') or not index.isdecimal():
                continue
            slots[path].append((kind, int(index)))
        for path, entries in slots.items():
            try:
                dag = om.MSelectionList().add(path).getDagPath(0)
                handle = om.MObjectHandle(dag.node())
                identity = handle.hashCode()
                # One shape can have unrelated instances or be reparented.
                # A path-specific change must go through ordinary capture.
                if (identity in self.owners or len(entries) != 1 or dag.isInstanced()
                        or dag.fullPathName() != path):
                    self.ambiguous.add(identity)
                    continue
                self.owners[identity] = (handle, path, *entries[0])
            except RuntimeError:
                continue

    def plan(self, events, replaced, exists):
        """Return a complete candidate state. No partial updates on failure."""
        absent = self.absent.copy()
        changed = {}
        for identity, event in events.items():
            if identity in self.ambiguous or identity not in self.owners:
                return None
            owner, path, kind, slot = self.owners[identity]
            if path in replaced:
                return None
            if event.isValid():
                if not owner.isValid() or owner.object() != event.object():
                    return None
                try:
                    dag = self.om.MDagPath.getAPathTo(event.object())
                    if dag.isInstanced() or dag.fullPathName() != path:
                        return None
                except RuntimeError:
                    return None
                absent.discard(identity)
            else:
                if owner.isValid() or exists(path):
                    return None
                absent.add(identity)
            if kind == 'S':
                changed[path] = identity
        return absent, changed

    def restored_assignment(self, events, paths, after):
        """A single restored mesh reconnected to a different whole-shape SG."""
        if len(events) != 1 or len(paths) != 1:
            return None
        path, key = next(iter(paths.items()))
        if (key not in self.absent or key in after or key not in events or
                key in events.repeated or key in events.uncertain):
            return None
        _, owner_path, kind, slot = self.owners[key]
        if kind != 'S' or path != owner_path:
            return None
        old = self.detached.get(key, {})
        delta = events.changes.get(key, {})
        if len(old) != 1 or len(delta) != 2:
            return None
        (group, plug), count = next(iter(old.items()))
        # The original endpoint was made and broken during this tick.
        # A changed compound/instance plug may represent per-face data.
        if (count != 1 or plug not in ('instObjGroups', 'instObjGroups[0]') or
                delta.get((group, plug)) != 0):
            return None
        for (target, attr), net in delta.items():
            if target != group and attr == plug and net == 1:
                return path, key, slot, target
        return None

    def publish(self, absent, version, write, after_look=0):
        if absent == self.absent:
            return
        entries = [self.owners[k][2:] for k in sorted(absent)]
        revision = self.revision + 1
        # Each message is a full mask, so coalesced delete/undo/redo events
        # and a late acknowledgement from an old scene cannot lose a change.
        body = ' '.join('%s %d' % item for item in entries)
        # A restore with a new material must stay hidden until the viewer
        # has applied its route, even when a later mask supersedes this one.
        required = max(self.after_look, after_look)
        suffix = f' L {required}' if required else ''
        write('membership', f'{version} {revision} {len(entries)} {body}{suffix}\n')
        self.after_look = required
        self.absent = absent
        self.revision = revision
