"""Index the current viewport assignment snapshot for Delete, Undo and Redo.

The weak object handle is the identity. Paths are used only for shader
membership records and the native ABI. Any ambiguous mutation falls back to
the ordinary scan, including a different object appearing under an old name.
"""
from collections import defaultdict


def _shape(row):
    return row.partition('.f[')[0]


def invalidate_queued_sets(groups, handles, snapshots):
    """Mark only queued, already-proven edits for conservative invalidation.

    None is an explicit change, distinct from both an empty set and a cache
    miss. Keep the notifications queued so the normal redraw, line revision
    and graph invalidation still run. No Maya set reads inside a callback.
    """
    if not groups:
        return
    for handle in handles:
        try:
            if not handle.isValid() or not handle.isAlive():
                continue
            key = handle.hashCode()
        except RuntimeError:
            continue
        if key in groups:
            snapshots[key] = None


def consume_invalidated_set(snapshots, key):
    if key in snapshots and snapshots[key] is None:
        del snapshots[key]
        return True
    return False


class EventMap(dict):
    """DAG and assignment notifications collected until the next viewport tick."""

    def __init__(self):
        super().__init__()
        self.repeated = set()
        self.changes = {}
        self.uncertain = set()

    def clear(self):
        super().clear()
        self.repeated.clear()
        self.changes.clear()
        self.uncertain.clear()

    def observe(self, handle):
        key = handle.hashCode()
        previous = self.get(key)
        if previous is not None:
            if previous != handle:
                return False
            self.repeated.add(key)
        self[key] = handle
        return True

    def connection(self, key, sg, plug, made):
        # A reconnect of an object group can have different face membership.
        # It is only safe to cancel *whole-shape* disconnect/reconnect pairs.
        if sg is None or plug is None or not plug.startswith('instObjGroups'):
            self.uncertain.add(key)
            return
        if '.' in plug:
            self.uncertain.add(key)
        changes = self.changes.setdefault(key, {})
        endpoint = (sg, plug)
        changes[endpoint] = changes.get(endpoint, 0) + (1 if made else -1)

    def assignment_plan(self, detached, changed):
        """A restored owner must also recover the original shading groups.

        Maya can restore a node and then assign a different shader in the
        same tick. Its handle survives, but its material binding cannot.
        Keep the net endpoint counts across the split Delete and Undo.
        """
        candidate = detached.copy()
        for key in changed:
            delta = self.changes.get(key, {})
            net = {end: count for end, count in delta.items() if count}
            if not delta and key in self.uncertain:
                return None
            if self[key].isValid():
                if candidate.pop(key, None) != net:
                    return None
            else:
                if any(count > 0 for count in net.values()):
                    return None
                candidate[key] = {end: -count for end, count in net.items()}
        return candidate

    def patched_groups(self, changed):
        """Shading engines with a net connection change on a patched shape."""
        return {group for key in changed
                for (group, _), delta in self.changes.get(key, {}).items() if delta}

    def cancelled(self, key, assigned):
        if key not in self.repeated or key in self.uncertain:
            return False
        changes = self.changes.get(key)
        return (bool(changes) and not any(changes.values())) if assigned else not changes


class Index:
    def __init__(self):
        self.clear()

    def clear(self):
        self.events = EventMap()
        self.set_edits = set()
        self.other_changes = False
        self.owners = {}
        self.paths = {}
        self.rows = ()
        self.proxies = ()
        self.absent = set()
        self.detached = {}
        self.om = None

    def observe(self, obj):
        if self.om is None:
            return
        handle = self.om.MObjectHandle(obj)
        if not self.events.observe(handle):
            self.other_changes = True

    def assignment(self, obj, sg=None, plug=None, made=False):
        if self.om is not None:
            key = self.om.MObjectHandle(obj).hashCode()
            self.set_edits.add(key)
            self.events.connection(key, sg, plug, made)

    def bind(self, signature, om, changed=None):
        old = self.owners
        self.clear()
        if not signature or signature[2] is None or any(r[1] == 'instancer' for r in signature[2]):
            return
        self.om = om
        self.rows, self.proxies = signature[1:]
        slots = defaultdict(set)
        for i, (_, targets, _) in enumerate(self.rows):
            for row in targets:
                slots[_shape(row)].add(i)
        for entry in self.proxies:
            slots[entry[0]].add(-1)
        for path in signature[0]:
            slots.pop(path, None)
        self.paths = slots
        ambiguous = set()
        # A real full scan refreshes every owner. On a validated incremental
        # assignment pass reuse only handles still valid on unchanged paths.
        if changed is not None:
            for k, (handle, path) in old.items():
                if path not in changed and path in slots and handle.isValid():
                    self.owners[k] = handle, path
            pending = slots.keys() - {p for _, p in self.owners.values()}
        else:
            pending = slots.keys()
        for path in pending:
            try:
                dag = om.MSelectionList().add(path).getDagPath(0)
                if dag.isInstanced():
                    continue
                handle = om.MObjectHandle(dag.node())
                key = handle.hashCode()
                if key in self.owners:
                    ambiguous.add(key)
                self.owners[key] = handle, path
            except (RuntimeError, TypeError):
                continue
        for k in ambiguous:
            self.owners.pop(k, None)

    def drain(self):
        result = self.events, self.set_edits, self.other_changes
        self.events = EventMap()
        self.set_edits = set()
        self.other_changes = False
        return result

    def plan(self, changes, signature, ramps, sg_indices, exists):
        events, assignments, unsafe = changes
        if (not events or unsafe or not self.om or not signature or
                assignments - events.keys() or len(self.rows) != len(signature[1])):
            return None
        absent = self.absent.copy()
        touched = set()
        for key, event in events.items():
            if key not in self.owners:
                return None
            handle, path = self.owners[key]
            if event.isValid():
                if not handle.isValid() or handle.object() != event.object():
                    return None
                try:
                    dag = self.om.MDagPath.getAPathTo(event.object())
                    if dag.isInstanced() or dag.fullPathName() != path:
                        return None
                except (RuntimeError, TypeError):
                    return None
                if path not in self.absent:
                    if not isinstance(events, EventMap) or not events.cancelled(key, key in assignments):
                        return None
                    continue
                absent.discard(path)
            else:
                if handle.isValid() or exists(path):
                    return None
                if path in self.absent:
                    if not isinstance(events, EventMap) or not events.cancelled(key, key in assignments):
                        return None
                    continue
                absent.add(path)
            touched.update(self.paths[path])
        removed, added = absent - self.absent, self.absent - absent
        if not (removed or added):
            return absent, [], signature, 0, 0
        edits, new = [], list(signature[1])
        proxy_rows = signature[2]
        if -1 in touched:
            touched.remove(-1)
            proxy_rows = tuple(r for r in self.proxies if r[0] not in absent)
        mixed = 0
        for i in sorted(touched):
            name, rows, _ = self.rows[i]
            if sg_indices.get(name) != i or name != new[i][0]:
                return None
            # Vertex ramp coefficients are stored by full path. Removing and
            # restoring the same owner can reuse immutable rows. A new shape
            # or an edited field still goes through the full ramp compiler.
            if name in ramps:
                cached = set(ramps[name])
                if not cached or any(row not in cached for row in rows):
                    return None
            extra, drop, keep = [], set(), []
            mixed_added, mixed_removed = set(), set()
            for row in rows:
                path = _shape(row)
                if path in removed:
                    drop.add(path)
                    if row != path:
                        mixed_removed.add(path)
                if path in added:
                    extra.append(row)
                    if row != path:
                        mixed_added.add(path)
                if path not in absent:
                    keep.append(row)
            mixed += len(mixed_added) - len(mixed_removed)
            new[i] = (name, tuple(keep), new[i][2])
            edits.append((i, name, extra, drop))
        mesh_count = sum(-1 not in self.paths[p] for p in added) - sum(-1 not in self.paths[p] for p in removed)
        return absent, edits, (signature[0], tuple(new), proxy_rows), mesh_count, mixed
