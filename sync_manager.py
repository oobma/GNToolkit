# -*- coding: utf-8 -*-
"""
gn_toolkit.sync_manager — State detection and reconciliation for DNA/RNA sync.

Orchestrates the comparison of .blend and JSON states, provides actions
for import/export/ignore, and manages the SyncStatus lifecycle.

Supports per-group hashing within unified JSON packages (Solution 3),
cascade updates for dependencies, and auto-linking of imported groups.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time

import bpy

_log = logging.getLogger("GNToolkit.sync")


from .constants import (ADDON_VERSION, DERIVED_POLICY_EMBED,
                        DERIVED_POLICY_REFERENCE, DERIVED_POLICY_VERSION,
                        EMBEDDED_KINDS, HASH_VERSION,
                        LOCK_TIMEOUT_SECONDS, PACKAGE_EXPORT_METHOD,
                        READ_TIMEOUT_SECONDS, SyncStatus,
                        classify_sync_status, hashes_differ,
                        is_graph_tree_name, is_group_node_bl_idname,
                        is_trackable_tree_type, resolve_derived_policy)
from .error_tracker import ImportErrorTracker
from .file_utils import (sanitize_filename, snapshot_files, write_file_bytes,
                         write_json_file)
from .hash_utils import (
    canonical_hash_from_tree,
    canonical_hash_from_json_path,
    canonical_hash_from_json_data,
    canonical_hash_from_json_group,
    canonical_hash_from_json_embedded,
    canonicalize_node_tree_data,
    get_json_mtime,
)
from .importer import (import_node_tree_recursive, import_embedded_entry,
                       merge_derived_groups)
from .merge import merge_group_entries
from .serializer import (serialize_node_tree, serialize_embedded_entry,
                         canonical_hash_from_embedded, entry_derived)
from .socket_utils import custom_inner_tree_names, get_tree_dependencies
from .sync_metadata import (
    SYNC_UUID_PROP,
    generate_uuid,
    load_sync_metadata,
    save_sync_metadata,
    resolve_json_path,
    make_json_path_relative,
    store_uuid_on_tree,
    get_uuid_from_tree,
    find_uuid_for_tree,
    find_tree_by_uuid,
    get_tracked_group,
    get_tracked_group_by_name,
    add_tracked_group,
    update_tracked_group,
    set_ignored,
    is_ignored,
    remove_tracked_group,
    validate_metadata,
    _empty_metadata,
)
from .geometry_validator import (
    validate_node_tree,
    validate_all_tracked_trees,
    get_mesh_from_node_tree,
    format_issue_summary,
    ValidationIssue,
)


# ---------------------------------------------------------------------------
# Entry kinds (tracked node groups vs embedded trees: materials, worlds)
# ---------------------------------------------------------------------------
#
# A tracked "entry" identifies either a standalone node-group datablock
# (historical kind; the metadata key is absent for backward compatibility)
# or an embedded tree owned by a material/world.  Embedded entries share
# the whole status/save/pull machinery; identity, JSON section and
# datablock resolution differ, and those live in the helpers below.

_EMBEDDED_COLLECTIONS = {
    "material": "materials",
    "world": "worlds",
}

MERGE_BASE_SEARCH_LIMIT = 50

HISTORY_REVISION_LIMIT = 50


def entry_kind(info) -> str:
    """Kind of a tracked entry: 'group' (default) / 'material' / 'world'."""
    return (info or {}).get("kind", "group")


def entry_section(info) -> str:
    """JSON section that holds the entry."""
    kind = entry_kind(info)
    if kind == "group":
        return "node_groups"
    return EMBEDDED_KINDS.get(kind, "node_groups")


def resolve_owner(kind: str, name: str, sync_uuid: str | None = None):
    """Owner datablock of an embedded entry (material/world), or None.

    Resolves by name first, then by the sync uuid custom property (the
    owner survives tree rebuilds; linked-library datablocks are skipped
    because custom properties cannot be stored on them).
    """
    coll_name = _EMBEDDED_COLLECTIONS.get(kind)
    if coll_name is None:
        return None
    coll = getattr(bpy.data, coll_name)
    owner = coll.get(name)
    if owner is None:
        if not sync_uuid:
            return None
        for candidate in coll:
            if candidate.get(SYNC_UUID_PROP) == sync_uuid:
                return candidate
        return None
    stored = owner.get(SYNC_UUID_PROP)
    if sync_uuid and stored and stored != sync_uuid:
        return None
    return owner


def resolve_entry_tree(uid: str, info):
    """The node tree of a tracked entry (standalone group or embedded)."""
    kind = entry_kind(info)
    name = (info or {}).get("blend_name", "")
    if kind == "group":
        return find_tree_by_uuid(name, uid)
    owner = resolve_owner(kind, name, uid)
    if owner is None or not getattr(owner, "use_nodes", False):
        return None
    return getattr(owner, "node_tree", None)


def entry_blend_hash(uid: str, info) -> str | None:
    """Canonical hash of the .blend side of an entry (None if orphan).

    The measurement follows the entry's external-dependency policy:
    ``reference`` hashes the tree alone; ``embed`` includes the current
    local untracked dependency set.  Status, export and pull all go
    through this function so the two sides of the comparison always
    cover the same content.
    """
    kind = entry_kind(info)
    name = (info or {}).get("blend_name", "")
    policy = resolve_derived_policy(info)
    if kind == "group":
        tree = find_tree_by_uuid(name, uid)
        if tree is None:
            return None
        return canonical_hash_from_tree(
            tree, derived=entry_derived(tree, policy))
    owner = resolve_owner(kind, name, uid)
    if (owner is None or not getattr(owner, "use_nodes", False)
            or getattr(owner, "node_tree", None) is None):
        return None
    return canonical_hash_from_embedded(
        owner, kind, derived=entry_derived(owner.node_tree, policy))


def entry_json_hash(json_path: str, info) -> str | None:
    """Canonical hash of the JSON side of an entry (None if absent)."""
    kind = entry_kind(info)
    name = (info or {}).get("blend_name", "")
    if kind == "group":
        return canonical_hash_from_json_group(json_path, name)
    return canonical_hash_from_json_embedded(json_path, kind, name)


def package_entry(data, info):
    """Entry for *info* inside a loaded JSON file (None when absent)."""
    if not isinstance(data, dict):
        return None
    name = (info or {}).get("blend_name", "")
    if data.get("type") == "GN_UNIFIED_PACKAGE":
        entries = data.get(entry_section(info))
        if isinstance(entries, dict):
            return entries.get(name)
        return None
    if "nodes" in data:
        if entry_kind(info) == "group" or data.get("name") == name:
            return data
    return None


def package_put(data: dict, info, entry: dict) -> None:
    """Write an entry into a package dict, creating its section."""
    data.setdefault(entry_section(info), {})[info.get("blend_name", "")] = entry


class JsonLock:
    """Simple lock file to prevent concurrent JSON writes.

    Uses timestamp-based staleness detection: a lock older than
    3× LOCK_TIMEOUT_SECONDS is treated as orphaned (crashed session).
    """

    def __init__(self, json_path: str):
        self.lock_path = json_path + ".lock"

    def acquire(self, timeout: float = LOCK_TIMEOUT_SECONDS) -> bool:
        start = time.time()
        while time.time() - start < timeout:
            # Atomic create: only one process can win O_CREAT|O_EXCL.
            try:
                fd = os.open(self.lock_path,
                             os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except OSError:
                fd = None
            if fd is not None:
                try:
                    payload = f"{os.getpid()}\n{time.time()}".encode("utf-8")
                    while payload:
                        written = os.write(fd, payload)
                        if written <= 0:
                            break
                        payload = payload[written:]
                finally:
                    os.close(fd)
                return True

            # Lock exists — check if it's stale or already ours
            try:
                with open(self.lock_path, 'r', encoding='utf-8') as f:
                    content = f.read().strip().split('\n')
                if len(content) >= 2:
                    lock_pid = int(content[0])
                    lock_time = float(content[1])
                    age = time.time() - lock_time

                    # Already held by this process: re-entrant acquire
                    if lock_pid == os.getpid():
                        return True

                    # Stale if age exceeds the grace window
                    if age > LOCK_TIMEOUT_SECONDS * 3:
                        try:
                            os.remove(self.lock_path)
                            continue
                        except OSError:
                            pass
                else:
                    # Malformed lock file — remove it
                    try:
                        os.remove(self.lock_path)
                        continue
                    except OSError:
                        pass
            except (OSError, ValueError):
                # Corrupt lock file — remove it
                try:
                    os.remove(self.lock_path)
                    continue
                except OSError:
                    pass

            time.sleep(0.05)
        return False

    def release(self) -> None:
        try:
            if os.path.exists(self.lock_path):
                os.remove(self.lock_path)
        except OSError:
            pass

    def is_locked(self) -> bool:
        if not os.path.exists(self.lock_path):
            return False
        try:
            with open(self.lock_path, 'r', encoding='utf-8') as f:
                content = f.read().strip().split('\n')
            if len(content) >= 2:
                lock_pid = int(content[0])
                lock_time = float(content[1])
                age = time.time() - lock_time
                if lock_pid == os.getpid():
                    return False
                if age > LOCK_TIMEOUT_SECONDS * 3:
                    return False
                return True
            # Malformed lock file — treat as not locked
            return False
        except (OSError, ValueError):
            return False

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *args):
        self.release()


def read_json_tolerant(json_path: str, timeout: float = READ_TIMEOUT_SECONDS):
    """Read a JSON file, tolerating concurrent writes from other sessions.

    Waits while the lock file is present (another session is mid-write)
    and retries briefly when the file fails to parse (caught halfway
    through a write). Returns the parsed data, or None after giving up.

    Reads with 'utf-8-sig' so files saved with a UTF-8 BOM (legacy
    Windows editors) parse normally. Files that are not valid UTF-8
    (e.g. saved as ANSI/Windows-1252) cannot be recovered safely — the
    encoding is ambiguous and a wrong guess would silently corrupt the
    source of truth — so they return None; use json_read_failure_reason
    to tell the user why.
    """
    lock = JsonLock(json_path)
    start = time.time()
    while time.time() - start < timeout:
        if lock.is_locked():
            time.sleep(0.05)
            continue
        try:
            with open(json_path, 'r', encoding='utf-8-sig') as f:
                return json.load(f)
        except json.JSONDecodeError:
            time.sleep(0.05)
        except UnicodeDecodeError:
            return None
        except OSError:
            return None
    return None


def json_read_failure_reason(json_path: str) -> str | None:
    """Classify why read_json_tolerant gave up on *json_path*.

    Returns 'encoding' (not valid UTF-8, not recoverable safely),
    'conflict' (valid UTF-8 carrying git merge-conflict markers),
    'json' (valid UTF-8 but not parseable JSON), 'io' (missing or
    unreadable), or None when the file reads fine.
    """
    try:
        with open(json_path, 'rb') as f:
            raw = f.read()
    except OSError:
        return 'io'
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return 'encoding'
    if "<<<<<<<" in text:
        return 'conflict'
    try:
        json.loads(text)
    except json.JSONDecodeError:
        return 'json'
    return None


def _ensure_package_shape(data: dict) -> dict:
    """Wrap a standalone single-group export into the unified package shape.

    The write paths operate on ``node_groups``; standalone files ('Export
    package' with folder structure) carry the group at the top level
    instead. This normalizes them so the first write-back converts the
    file into a one-group package, which every reader (sync, F3 picker,
    batch import) already understands.
    """
    if (isinstance(data, dict) and "node_groups" not in data
            and "nodes" in data and data.get("name")):
        return {
            "version": ADDON_VERSION,
            "type": "GN_UNIFIED_PACKAGE",
            "export_method": PACKAGE_EXPORT_METHOD,
            "node_groups": {data["name"]: data},
            "modifiers": [],
        }
    return data


def _ensure_entry_package_shape(data: dict, kind: str) -> dict:
    """Kind-aware package wrapping for a merge side.

    Standalone group exports wrap into ``node_groups``; standalone
    material/world entries wrap into their own section so the per-item
    merge can find them (the standard folder export is package-shaped).
    """
    if kind == "group":
        return _ensure_package_shape(data)
    section = EMBEDDED_KINDS.get(kind)
    if (isinstance(data, dict) and section and section not in data
            and "nodes" in data and data.get("name")):
        return {
            "version": ADDON_VERSION,
            "type": "GN_UNIFIED_PACKAGE",
            "export_method": PACKAGE_EXPORT_METHOD,
            section: {data["name"]: data},
        }
    return data


def group_library_path(tree) -> str | None:
    """Return the library filepath for a node tree linked from a .blend
    library, or None for a local tree.  Library-linked trees cannot be
    tracked or rebuilt (Blender forbids editing library data)."""
    lib = getattr(tree, "library", None)
    if lib is None:
        return None
    return lib.filepath or lib.name


class SyncManager:
    """Orchestrates DNA/RNA synchronization state and actions."""

    def __init__(self):
        self.metadata: dict = _empty_metadata()
        self._status_cache: dict[str, SyncStatus] = {}
        self._untracked_deps_cache: list[dict] | None = None
        self._dirty: bool = False
        self._geometry_issues_cache: dict[str, list] = {}
        self._geometry_checked = False
        self.load_report: dict[str, dict] = {}
        self._json_check_remaining: list[tuple] = []
        self._json_check_files: dict[str, tuple] = {}
        self._pending_save: bool = False
        self._ext_scan_time: float = 0.0
        self._ext_verified: dict[str, float] = {}
        self._check_remaining: list = []
        self._check_total: int = 0
        self.commit_suggestion: str = ""
        self._staged: set = set()
        self._merge_sessions: dict[str, dict] = {}
        self.metadata_too_new: bool = False
        self.metadata_notice: str = ""
        self.last_export_error: str = ""
        self.last_rename_notice: str = ""

    # --- Load / save -------------------------------------------------------

    def load(self) -> None:
        self.metadata = load_sync_metadata()
        self._status_cache.clear()
        self._geometry_issues_cache.clear()
        self._geometry_checked = False
        self._untracked_deps_cache = None
        self.load_report.clear()
        self._dirty = False
        self._pending_save = False
        self._ext_verified = {}
        self._staged.clear()
        self._check_remaining = []
        self._check_total = 0
        self.metadata_too_new = False
        self.metadata_notice = ""
        self._ensure_hash_version()

    def _owner_for_entry(self, info: dict):
        """Best local owner for a tracked entry (group/material/world)."""
        name = info.get("blend_name", "")
        kind = entry_kind(info)
        if kind == "material":
            owner = bpy.data.materials.get(name)
        elif kind == "world":
            owner = bpy.data.worlds.get(name)
        else:
            owner = bpy.data.node_groups.get(name)
        if owner is not None and getattr(owner, "library", None) is not None:
            return None
        return owner

    def uuid_mismatch_count(self) -> int:
        """Entries whose recorded UUID differs from the local owner's UUID."""
        count = 0
        for uid, info in self.metadata.get("tracked_groups", {}).items():
            owner = self._owner_for_entry(info)
            if owner is None:
                continue
            if (owner.get(SYNC_UUID_PROP) or "") != uid:
                count += 1
        return count

    def save(self, force: bool = False) -> bool:
        if not self._dirty and not force:
            return True
        ok = save_sync_metadata(self.metadata)
        if ok:
            self._dirty = False
        return ok

    def _relativize_json_paths(self, blend_filepath: str | None = None) -> bool:
        """Rewrite stored JSON paths to blend-relative (//) form.

        Groups tracked before the .blend was first saved keep absolute
        JSON paths (there was no blend directory to make them relative
        to).  This is called on every save (save_pre handler): once a
        filepath exists, such paths are converted to relative form so
        the project stays portable.  ``blend_filepath`` is the path being
        saved (Save As must use the NEW path, because ``bpy.data.filepath``
        may still hold the old one in ``save_pre``).  Paths outside the
        blend directory or on another drive are left absolute
        (make_json_path_relative guarantees this).  Returns True when any
        path changed.
        """
        if blend_filepath:
            blend_dir = os.path.dirname(os.path.abspath(blend_filepath))
        else:
            blend_dir = self._saved_blend_dir()
        if not blend_dir:
            return False
        changed = False
        for info in self.metadata.get("tracked_groups", {}).values():
            jp = info.get("json_path", "")
            if not jp or jp.startswith("//"):
                continue
            rel = make_json_path_relative(jp, blend_dir)
            if rel != jp:
                info["json_path"] = rel
                changed = True
        if changed:
            self._dirty = True
        return changed

    def _ensure_hash_version(self) -> None:
        """Backward-compatible alias for the metadata migration."""
        self._ensure_metadata_current()

    def _ensure_metadata_current(self) -> None:
        """Re-stamp tracking baselines when the hash or policy changed.

        Two independent markers live in the sidecar: ``hash_version``
        (the canonical algorithm) and ``policy_version`` (how external
        dependencies are measured).  Either being stale invalidates the
        stored baselines.  Every entry is re-stamped with its own policy
        (``reference`` = tree alone, ``embed`` = tree + local untracked
        dependencies), preserving REAL divergence: an entry whose JSON
        matches its .blend becomes SYNCED; one that genuinely differs
        stays visible as JSON_MODIFIED (blend hash stored as the
        baseline, ``mtime`` forced off — same rule Track from Existing
        JSON uses).  Embedded trees (materials/worlds) take the same
        path.  No-op when both versions match.
        """
        stored_hash = self.metadata.get("hash_version")
        stored_policy = self.metadata.get("policy_version")
        hash_newer = (isinstance(stored_hash, int)
                      and stored_hash > HASH_VERSION)
        policy_newer = (isinstance(stored_policy, int)
                        and stored_policy > DERIVED_POLICY_VERSION)
        if hash_newer or policy_newer:
            # Never re-stamp a newer sidecar downwards: 0.4.4 would
            # silently flatten a policy it does not understand.  Leave the
            # file untouched and let the UI warn.
            self.metadata_too_new = True
            bits = []
            if hash_newer:
                bits.append("hash v%s > v%s" % (stored_hash, HASH_VERSION))
            if policy_newer:
                bits.append("policy v%s > v%s"
                            % (stored_policy, DERIVED_POLICY_VERSION))
            self.metadata_notice = (
                "This project was tracked by a newer GNToolkit (%s). "
                "Baselines were not changed; upgrade the add-on before "
                "saving." % ", ".join(bits))
            _log.warning(self.metadata_notice)
            return

        policy_stale = stored_policy != DERIVED_POLICY_VERSION
        hash_stale = stored_hash != HASH_VERSION
        if not policy_stale and not hash_stale:
            return
        tracked = self.metadata.get("tracked_groups", {})
        if tracked:
            json_data_cache = {}
            for info in tracked.values():
                jp = info.get("json_path", "")
                if jp in json_data_cache:
                    continue
                json_path = resolve_json_path(jp, self._blend_dir())
                if json_path and os.path.isfile(json_path):
                    json_data_cache[jp] = read_json_tolerant(json_path)
            for uid, info in tracked.items():
                # Legacy sidecars may predate the layout field; the file
                # shape is the tie-breaker for the policy fallback.
                if not info.get("layout"):
                    info["layout"] = self._group_layout(info)
                data = json_data_cache.get(info.get("json_path", ""))
                entry = (package_entry(data, info)
                         if isinstance(data, dict) else None)
                policy = resolve_derived_policy(info, entry)
                info["derived_policy"] = policy
                tree = resolve_entry_tree(uid, info)
                if tree is None or entry is None:
                    continue
                blend_hash = entry_blend_hash(uid, info)
                if blend_hash is None:
                    continue
                json_hash = canonical_hash_from_json_data(entry)
                mtime = 0.0
                if json_hash == blend_hash:
                    json_path = resolve_json_path(
                        info.get("json_path", ""), self._blend_dir())
                    if json_path and os.path.isfile(json_path):
                        mtime = os.path.getmtime(json_path)
                else:
                    json_hash = blend_hash
                update_tracked_group(
                    self.metadata, uid,
                    last_blend_hash=blend_hash,
                    last_json_hash=json_hash,
                    last_json_mtime=mtime,
                    derived_policy=policy,
                )
        self.metadata["hash_version"] = HASH_VERSION
        self.metadata["policy_version"] = DERIVED_POLICY_VERSION
        self._dirty = True
        self.save()

    # --- Change staging (the VS Code-style "Changes" list) -----------------
    #
    # Session-scoped set of tracked groups marked for the next save to
    # JSON.  Nothing is staged by default (nothing marked, like VS Code);
    # the set is pruned against the current change rows on every panel
    # build and reset when a file is loaded.

    def stage_change(self, sync_uuid: str) -> None:
        if sync_uuid:
            self._staged.add(sync_uuid)

    def unstage_change(self, sync_uuid: str) -> None:
        self._staged.discard(sync_uuid)

    def is_staged(self, sync_uuid: str) -> bool:
        return sync_uuid in self._staged

    def stage_all(self, sync_uuids) -> None:
        self._staged.update(uid for uid in sync_uuids if uid)

    def unstage_all(self) -> None:
        self._staged.clear()

    def staged_uuids(self) -> set:
        return set(self._staged)

    def prune_staged(self, valid_uuids) -> None:
        self._staged.intersection_update(valid_uuids)

    # --- Status detection --------------------------------------------------

    def check_status(self, sync_uuid: str) -> SyncStatus:
        """Determine the sync status of a tracked group.

        Uses per-group hashing within unified JSON packages so that
        only groups that actually changed show as modified.

        Checks the per-UUID cache first to avoid recomputation on
        every UI redraw.
        """
        cached = self._status_cache.get(sync_uuid)
        if cached is not None:
            return cached
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            return SyncStatus.UNTRACKED

        if resolve_entry_tree(sync_uuid, info) is None:
            return SyncStatus.ORPHAN

        json_path = resolve_json_path(info.get("json_path", ""), self._blend_dir())

        if not json_path or not os.path.isfile(json_path):
            return SyncStatus.JSON_MISSING

        # Layer 1: mtime fast check — if mtime hasn't changed, 
        # only .blend could have changed
        current_mtime = get_json_mtime(json_path)
        last_mtime = info.get("last_json_mtime", 0.0)

        if current_mtime is not None and current_mtime <= last_mtime:
            blend_hash_current = entry_blend_hash(sync_uuid, info)
            last_blend_hash = info.get("last_blend_hash", "")
            if hashes_differ(blend_hash_current, last_blend_hash):
                return SyncStatus.BLEND_MODIFIED
            return SyncStatus.SYNCED

        # Layer 2: compute per-entry JSON hash
        json_hash_current = entry_json_hash(json_path, info)
        # Fallback: if per-entry hash fails (e.g. standalone file), try whole-file
        if json_hash_current is None:
            json_hash_current = canonical_hash_from_json_path(json_path)

        # Layer 3: compute .blend hash
        blend_hash_current = entry_blend_hash(sync_uuid, info)
        last_blend_hash = info.get("last_blend_hash", "")
        last_json_hash = info.get("last_json_hash", "")

        if json_hash_current is None:
            return SyncStatus.JSON_MISSING

        return classify_sync_status(json_hash_current, last_json_hash,
                                    blend_hash_current, last_blend_hash)

    def check_all_statuses(self) -> dict[str, SyncStatus]:
        """Check all tracked groups, optimised for batch operation.

        Reads each JSON file only once and caches per-group hashes
        from the in-memory data, avoiding 439 separate disk reads.
        """
        self._ensure_hash_version()
        tracked = self.metadata.get("tracked_groups", {})
        if not tracked:
            self._status_cache = {}
            return self._status_cache
        self._clear_load_report()

        # Group by JSON path to batch-read files
        json_data_cache: dict[str, tuple] = {}  # path -> (data_dict, mtime)
        json_hash_cache: dict[str, dict[str, str]] = {}  # path -> {group_name: hash}

        # First pass: read each unique JSON file once
        unique_paths = set()
        for uid, info in tracked.items():
            jp = info.get("json_path", "")
            if jp:
                unique_paths.add(jp)

        for jp in unique_paths:
            json_path = resolve_json_path(jp, self._blend_dir())
            if json_path and os.path.isfile(json_path):
                data = read_json_tolerant(json_path)
                if data is not None:
                    mtime = os.path.getmtime(json_path)
                    json_data_cache[jp] = (data, mtime)
                    # Pre-compute per-entry hashes from in-memory data
                    # (keyed "section:name": groups + embedded sections).
                    if isinstance(data, dict) and data.get("type") == "GN_UNIFIED_PACKAGE":
                        entry_hashes = {}
                        for section in (("node_groups",)
                                        + tuple(EMBEDDED_KINDS.values())):
                            entries = data.get(section)
                            if isinstance(entries, dict):
                                for ename, edata in entries.items():
                                    entry_hashes["%s:%s" % (section, ename)] = \
                                        canonical_hash_from_json_data(edata)
                        json_hash_cache[jp] = entry_hashes

        # Second pass: compute status for each tracked group
        result = {}
        for uid, info in tracked.items():
            cached_status = self._status_cache.get(uid)
            if cached_status is not None:
                result[uid] = cached_status
                continue

            blend_name = info.get("blend_name", "")
            if resolve_entry_tree(uid, info) is None:
                result[uid] = SyncStatus.ORPHAN
                continue

            jp = info.get("json_path", "")
            cached = json_data_cache.get(jp)
            if cached is None:
                result[uid] = SyncStatus.JSON_MISSING
                continue

            data, current_mtime = cached
            last_mtime = info.get("last_json_mtime", 0.0)

            # Fast path: mtime unchanged
            if current_mtime <= last_mtime:
                blend_hash_current = entry_blend_hash(uid, info)
                last_blend_hash = info.get("last_blend_hash", "")
                if hashes_differ(blend_hash_current, last_blend_hash):
                    result[uid] = SyncStatus.BLEND_MODIFIED
                else:
                    result[uid] = SyncStatus.SYNCED
                continue

            # Full check: JSON changed, use cached per-entry hashes
            entry_hashes = json_hash_cache.get(jp, {})
            json_hash_current = entry_hashes.get(
                "%s:%s" % (entry_section(info), blend_name))
            if json_hash_current is None:
                # Fallback for standalone files
                standalone = (package_entry(data, info)
                              if isinstance(data, dict) else None)
                if standalone is not None:
                    json_hash_current = canonical_hash_from_json_data(standalone)
                else:
                    result[uid] = SyncStatus.JSON_MISSING
                    continue

            blend_hash_current = entry_blend_hash(uid, info)
            last_blend_hash = info.get("last_blend_hash", "")
            last_json_hash = info.get("last_json_hash", "")

            result[uid] = classify_sync_status(json_hash_current, last_json_hash,
                                               blend_hash_current, last_blend_hash)

        self._status_cache = result
        return result

    # --- Chunked full status check (Refresh Status) ------------------------

    def start_check_all(self) -> int:
        """Begin a chunked full status check; returns the group count.

        Used by the UI so a project with thousands of groups does not
        freeze Blender; ``check_all_statuses`` stays synchronous for
        tests and headless callers.
        """
        self._ensure_hash_version()
        tracked = self.metadata.get("tracked_groups", {})
        self._status_cache.clear()
        self._mark_board_stale()
        if not tracked:
            self._check_remaining = []
            self._check_total = 0
            return 0
        self._clear_load_report()
        self._check_remaining = list(tracked.keys())
        self._check_total = len(self._check_remaining)
        return self._check_total

    def step_check_all(self, limit: int = 20) -> tuple[int, int]:
        """Process up to *limit* groups of the chunked check.

        Returns ``(done, total)``; ``done == total`` when finished (or
        when no job is running).
        """
        while self._check_remaining and limit > 0:
            uid = self._check_remaining.pop()
            try:
                self._status_cache[uid] = self.check_status(uid)
            except Exception:
                pass
            limit -= 1
        total = self._check_total
        return total - len(self._check_remaining), total

    def check_busy(self) -> bool:
        return bool(self._check_remaining)

    def check_progress(self) -> tuple[int, int]:
        """``(done, total)`` of the running chunked check."""
        total = self._check_total
        return total - len(self._check_remaining), total

    def cancel_check_all(self) -> None:
        self._check_remaining = []
        self._check_total = 0

    # --- Load-time JSON-side check -----------------------------------------

    def start_json_check(self) -> None:
        """Begin a chunked JSON-side check (called after a .blend load).

        The JSON side is pure Python (no bpy), so the comparison can run
        without touching the expensive tree hashing that full status
        checks need.  Populates ``load_report`` with the groups whose
        JSON changed (or went missing) outside Blender.
        """
        self._json_check_remaining = list(self.metadata.get("tracked_groups", {}).items())
        self._json_check_files = {}
        self.load_report.clear()

    def step_json_check(self, limit: int = 100) -> bool:
        """Process up to *limit* tracked groups on the JSON side only.

        Uses the mtime fast path and per-group canonical hashes against
        the stored baselines.  Returns True when the check is complete.
        """
        if not self._json_check_remaining:
            return True
        batch = self._json_check_remaining[:limit]
        self._json_check_remaining = self._json_check_remaining[limit:]
        blend_dir = self._blend_dir()

        for uid, info in batch:
            json_path = resolve_json_path(info.get("json_path", ""), blend_dir)
            if not json_path or not os.path.isfile(json_path):
                self.load_report[uid] = {
                    "status": SyncStatus.JSON_MISSING,
                    "blend_name": info.get("blend_name", "?"),
                }
                continue
            last_mtime = info.get("last_json_mtime", 0.0)
            try:
                current_mtime = os.path.getmtime(json_path)
            except OSError:
                continue
            if current_mtime <= last_mtime:
                continue

            entry = self._json_check_files.get(json_path)
            if entry is None:
                data = read_json_tolerant(json_path)
                hashes = {}
                if isinstance(data, dict) and data.get("type") == "GN_UNIFIED_PACKAGE":
                    for section in (("node_groups",)
                                    + tuple(EMBEDDED_KINDS.values())):
                        entries = data.get(section)
                        if isinstance(entries, dict):
                            for ename, edata in entries.items():
                                hashes["%s:%s" % (section, ename)] = \
                                    canonical_hash_from_json_data(edata)
                self._json_check_files[json_path] = (data, hashes)
            else:
                data, hashes = entry

            blend_name = info.get("blend_name", "")
            json_hash = hashes.get("%s:%s" % (entry_section(info), blend_name))
            if json_hash is None:
                single = package_entry(data, info) if isinstance(data, dict) else None
                if single is not None:
                    json_hash = canonical_hash_from_json_data(single)
                else:
                    self.load_report[uid] = {
                        "status": SyncStatus.JSON_MISSING,
                        "blend_name": blend_name,
                    }
                    continue
            last_json_hash = info.get("last_json_hash", "")
            if last_json_hash and json_hash == last_json_hash:
                continue
            self.load_report[uid] = {
                "status": SyncStatus.JSON_MODIFIED,
                "blend_name": blend_name,
            }
        return not self._json_check_remaining

    def _clear_load_report(self) -> None:
        """Drop the load-time notice once an authoritative check/sync runs."""
        self.load_report.clear()

    def scan_external_json_changes(self, min_interval: float = 2.0) -> list[str]:
        """Detect tracked JSON files changed OUTSIDE Blender while the .blend
        stays open (git revert/checkout/pull from another tool).

        Cheap mtime scan against the stored baselines and a per-file
        "verified mtime" cache; for files whose mtime moved forward, the
        JSON-side hash check runs for the TRACKED groups sharing that file
        (the file is read once) and results land in ``load_report`` — the
        same channel the load-time check uses — with the status cache
        updated (BLEND_MODIFIED + JSON changed = CONFLICT).  Throttled:
        no-op if called more often than *min_interval* seconds.

        Returns the blend names newly flagged.
        """
        now = time.monotonic()
        if now - self._ext_scan_time < min_interval:
            return []
        self._ext_scan_time = now
        tracked = self.metadata.get("tracked_groups", {})
        if not tracked:
            return []
        blend_dir = self._blend_dir()
        if not blend_dir:
            return []

        by_path: dict[str, list[tuple[str, dict]]] = {}
        for uid, info in tracked.items():
            jp = info.get("json_path", "")
            if jp:
                by_path.setdefault(jp, []).append((uid, info))

        new_names: list[str] = []
        for jp, groups in by_path.items():
            json_path = resolve_json_path(jp, blend_dir)
            if not json_path or not os.path.isfile(json_path):
                continue
            try:
                current_mtime = os.path.getmtime(json_path)
            except OSError:
                continue
            if current_mtime <= self._ext_verified.get(json_path, 0.0):
                # Already scanned this mtime. A local .blend edit may have
                # happened afterwards, so upgrade flagged JSON changes to
                # CONFLICT instead of leaving a stale "In JSON".
                for uid, info in groups:
                    report = self.load_report.get(uid)
                    if (report is not None
                            and report.get("status") == SyncStatus.JSON_MODIFIED):
                        if hashes_differ(entry_blend_hash(uid, info),
                                         info.get("last_blend_hash", "")):
                            report["status"] = SyncStatus.CONFLICT
                            self._status_cache[uid] = SyncStatus.CONFLICT
                            new_names.append(info.get("blend_name", ""))
                continue
            last_mtime = max((info.get("last_json_mtime", 0.0) for _, info in groups),
                             default=0.0)
            if current_mtime <= last_mtime:
                continue
            if all(uid in self.load_report for uid, _ in groups):
                # Already flagged at this mtime — nothing new to learn.
                self._ext_verified[json_path] = current_mtime
                continue

            data = read_json_tolerant(json_path)

            for uid, info in groups:
                if uid in self.load_report:
                    continue
                blend_name = info.get("blend_name", "")
                gdata = package_entry(data, info)
                json_hash = (canonical_hash_from_json_data(gdata)
                             if gdata is not None else None)
                if json_hash is None:
                    self.load_report[uid] = {
                        "status": SyncStatus.JSON_MISSING,
                        "blend_name": blend_name,
                    }
                    self._status_cache[uid] = SyncStatus.JSON_MISSING
                    new_names.append(blend_name)
                    continue
                last_json_hash = info.get("last_json_hash", "")
                if last_json_hash and json_hash == last_json_hash:
                    continue
                # The JSON moved. Check the .blend side too: a cached
                # "synced" status may simply be stale because edits are
                # detected on Refresh. Never offer Pull for a group that
                # also has local changes.
                blend_hash = entry_blend_hash(uid, info)
                blend_changed = hashes_differ(
                    blend_hash, info.get("last_blend_hash", ""))
                status = (SyncStatus.CONFLICT if blend_changed
                          else SyncStatus.JSON_MODIFIED)
                self.load_report[uid] = {
                    "status": status,
                    "blend_name": blend_name,
                }
                self._status_cache[uid] = status
                new_names.append(blend_name)
            self._ext_verified[json_path] = current_mtime
        if new_names:
            self._mark_board_stale()
        return new_names

    # --- Linking / unlinking -----------------------------------------------

    def link_group(self, tree, json_path: str) -> str:
        """Link a node tree to a JSON file for DNA/RNA tracking.

        Serializes the tree (without full dependency chain), computes
        per-group hashes, and registers the main group plus any untracked
        dependencies in metadata.

        If the JSON file already exists, it reads it and updates the
        entry in-place to preserve other groups in the unified package.
        """
        if is_graph_tree_name(getattr(tree, "name", "")):
            raise ValueError("The graph board is a disposable view and "
                             "cannot be tracked")
        self._clear_load_report()
        sync_uuid = generate_uuid()
        store_uuid_on_tree(tree, sync_uuid)

        abs_path = json_path
        if not os.path.isabs(abs_path):
            abs_path = os.path.join(self._blend_dir(), abs_path)

        # Read existing JSON or create new
        if os.path.isfile(abs_path):
            master_data = read_json_tolerant(abs_path)
            if master_data is None:
                master_data = {
                    "version": ADDON_VERSION,
                    "type": "GN_UNIFIED_PACKAGE",
                    "export_method": PACKAGE_EXPORT_METHOD,
                    "node_groups": {},
                    "modifiers": [],
                }
        else:
            master_data = {
                "version": ADDON_VERSION,
                "type": "GN_UNIFIED_PACKAGE",
                "export_method": PACKAGE_EXPORT_METHOD,
                "node_groups": {},
                "modifiers": [],
            }

        # Normalize standalone single-group exports to package shape
        master_data = _ensure_package_shape(master_data)

        # Serialize ONLY the primary tree (no full dependency chain).
        # Track Group creates a package entry with the embed policy, but
        # the initial write is measured without copies: every local
        # dependency is auto-linked below, so the embed set is empty.
        master_data["node_groups"][tree.name] = serialize_node_tree(
            tree, derived=False, assign_uids=True)

        write_json_file(abs_path, master_data)

        # Per-group hash for the primary group
        blend_hash = canonical_hash_from_tree(tree, derived=False)
        json_hash = canonical_hash_from_json_group(abs_path, tree.name)
        if json_hash is None:
            json_hash = canonical_hash_from_json_path(abs_path)
        json_mtime = os.path.getmtime(abs_path)

        # Build dependency UUID list (scan without serializing)
        dep_uuids = []
        for node in tree.nodes:
            if is_group_node_bl_idname(node.bl_idname) and getattr(node, "node_tree", None):
                dep_name = node.node_tree.name
                if dep_name == tree.name:
                    continue
                dep_tree = bpy.data.node_groups.get(dep_name)
                if dep_tree is not None:
                    dep_uid = get_uuid_from_tree(dep_tree)
                    if dep_uid and dep_uid != sync_uuid:
                        dep_uuids.append(dep_uid)

        stored_path = make_json_path_relative(abs_path, self._saved_blend_dir())

        add_tracked_group(
            self.metadata, sync_uuid, tree.name, stored_path,
            blend_hash, json_hash, json_mtime,
            depends_on=dep_uuids, layout="package",
            derived_policy=DERIVED_POLICY_EMBED,
        )

        # Auto-link dependency groups that share the same JSON file
        self._auto_link_dependencies(tree, abs_path, stored_path, sync_uuid)

        self._dirty = True
        return sync_uuid

    def _auto_link_dependencies(self, tree, abs_path: str,
                                  stored_path: str, parent_uuid: str) -> list[str]:
        """Auto-link dependency groups that don't already have tracking.

        Scans the tree's nodes for Group node references and creates
        tracking entries for each untracked dependency. All dependencies
        share the same JSON file as the parent.
        """
        new_uuids = []
        visited = set()
        
        def scan_deps(t):
            if t.name in visited:
                return
            visited.add(t.name)
            for node in t.nodes:
                if is_group_node_bl_idname(node.bl_idname) and getattr(node, "node_tree", None):
                    dep_tree = node.node_tree
                    if dep_tree.name == t.name:
                        continue
                    
                    # Check if already tracked
                    existing_uid = get_uuid_from_tree(dep_tree)
                    if existing_uid:
                        continue
                    uid = find_uuid_for_tree(dep_tree, self.metadata)
                    if uid:
                        continue
                    
                    dep_uuid = generate_uuid()
                    store_uuid_on_tree(dep_tree, dep_uuid)
                    
                    dep_blend_hash = canonical_hash_from_tree(dep_tree, derived=False)
                    dep_json_hash = canonical_hash_from_json_group(abs_path, dep_tree.name)
                    if dep_json_hash is None:
                        dep_json_hash = canonical_hash_from_json_path(abs_path)
                    dep_mtime = os.path.getmtime(abs_path)
                    
                    add_tracked_group(
                        self.metadata, dep_uuid, dep_tree.name, stored_path,
                        dep_blend_hash, dep_json_hash, dep_mtime,
                        depends_on=[], layout="package",
                        derived_policy=DERIVED_POLICY_EMBED,
                    )
                    new_uuids.append(dep_uuid)
                    
                    # Recursively scan this dependency's deps
                    scan_deps(dep_tree)
        
        scan_deps(tree)
        return new_uuids

    def link_embedded(self, owner, kind: str, json_path: str) -> str | None:
        """Link a material/world node tree to a JSON package.

        Mirrors ``link_group`` for embedded trees: writes the entry
        (tree + curated owner settings) into the package preserving other
        entries, registers the metadata entry with its kind, and records
        the dependency group uuids.  Returns the sync uuid, or None when
        the owner cannot be tracked (linked-library datablock, no nodes).
        """
        if kind not in EMBEDDED_KINDS:
            return None
        if getattr(owner, "library", None) is not None:
            return None
        if (not getattr(owner, "use_nodes", False)
                or getattr(owner, "node_tree", None) is None):
            return None
        self._clear_load_report()
        sync_uuid = generate_uuid()
        owner[SYNC_UUID_PROP] = sync_uuid
        # Zero-user datablocks do not persist across save/reload (same
        # reason imported groups get a fake user); a tracked owner must
        # survive the save.
        try:
            owner.use_fake_user = True
        except Exception:
            pass

        abs_path = json_path
        if not os.path.isabs(abs_path):
            abs_path = os.path.join(self._blend_dir(), abs_path)

        master_data = read_json_tolerant(abs_path) if os.path.isfile(abs_path) else None
        if master_data is None:
            master_data = {
                "version": ADDON_VERSION,
                "type": "GN_UNIFIED_PACKAGE",
                "export_method": PACKAGE_EXPORT_METHOD,
                "node_groups": {},
            }
        master_data = _ensure_package_shape(master_data)

        info = {"kind": kind, "blend_name": owner.name}
        derived = entry_derived(owner.node_tree, DERIVED_POLICY_EMBED)
        package_put(master_data, info, serialize_embedded_entry(
            owner, kind, derived=derived, assign_uids=True))
        write_json_file(abs_path, master_data)

        blend_hash = canonical_hash_from_embedded(owner, kind,
                                                  derived=derived)
        json_hash = canonical_hash_from_json_embedded(abs_path, kind, owner.name)
        if json_hash is None:
            json_hash = canonical_hash_from_json_path(abs_path)
        json_mtime = os.path.getmtime(abs_path)

        dep_uuids = []
        for node in owner.node_tree.nodes:
            if is_group_node_bl_idname(node.bl_idname) and getattr(node, "node_tree", None):
                dep_uid = get_uuid_from_tree(node.node_tree)
                if dep_uid and dep_uid != sync_uuid:
                    dep_uuids.append(dep_uid)

        stored_path = make_json_path_relative(abs_path, self._saved_blend_dir())
        add_tracked_group(
            self.metadata, sync_uuid, owner.name, stored_path,
            blend_hash, json_hash, json_mtime,
            depends_on=dep_uuids, layout="package", kind=kind,
            derived_policy=DERIVED_POLICY_EMBED,
        )
        self._auto_link_dependencies(owner.node_tree, abs_path, stored_path,
                                     sync_uuid)
        self._dirty = True
        self._mark_board_stale()
        return sync_uuid

    def unlink_group(self, sync_uuid: str) -> None:
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            return
        self._clear_load_report()
        remove_tracked_group(self.metadata, sync_uuid)
        kind = entry_kind(info)
        if kind == "group":
            tree = bpy.data.node_groups.get(info.get("blend_name", ""))
            if tree is not None and SYNC_UUID_PROP in tree:
                del tree[SYNC_UUID_PROP]
        else:
            owner = resolve_owner(kind, info.get("blend_name", ""), sync_uuid)
            if owner is not None and SYNC_UUID_PROP in owner:
                del owner[SYNC_UUID_PROP]
        self._dirty = True
        self._mark_board_stale()

    def unlink_all_groups(self) -> int:
        """Stop tracking every group.

        Removes all tracking entries and clears the UUID custom property
        from the node trees. The JSON files and the node trees themselves
        are kept.

        Returns the number of groups that were tracked.
        """
        uids = list(self.metadata.get("tracked_groups", {}).keys())
        for uid in uids:
            self.unlink_group(uid)
        self._status_cache.clear()
        self._dirty = True
        self._mark_board_stale()
        return len(uids)

    # --- External connection preservation -----------------------------------

    @staticmethod
    def _save_external_connections(group_name: str) -> list[dict]:
        """Save all links in OTHER node groups that connect to the given group.

        When a group is reimported, its interface sockets change identifiers,
        which breaks any links from parent groups.  This function snapshots
        those links so they can be restored by name after the import.

        Returns a list of dicts, each with:
            parent_name, node_name, socket_name, socket_direction,
            from_socket_name, from_node_name, from_direction,
            to_socket_name, to_node_name, to_direction
        """
        target_tree = bpy.data.node_groups.get(group_name)
        saved = []
        for ng in bpy.data.node_groups:
            if ng is target_tree or not is_trackable_tree_type(ng.type):
                continue
            for node in ng.nodes:
                if getattr(node, 'node_tree', None) is not target_tree:
                    continue
                for link in ng.links:
                    from_node = link.from_node
                    to_node = link.to_node
                    from_sock = link.from_socket
                    to_sock = link.to_socket
                    if from_node == node or to_node == node:
                        direction = "output" if from_node == node else "input"
                        group_sock_name = from_sock.name if from_node == node else to_sock.name
                        entry = {
                            "parent_name": ng.name,
                            "group_node_name": node.name,
                            "group_socket_name": group_sock_name,
                            "group_socket_direction": direction,
                            "other_node_name": to_node.name if from_node == node else from_node.name,
                            "other_socket_name": to_sock.name if from_node == node else from_sock.name,
                            "other_socket_direction": "input" if from_node == node else "output",
                            "link_direction": "from_group" if from_node == node else "to_group",
                        }
                        saved.append(entry)
        return saved

    @staticmethod
    def _link_is_dangling(link, ng) -> bool:
        """True when a link's endpoints are missing or point at other nodes.

        Uses pointer equality (``==``), NOT ``is``: Blender creates
        distinct Python wrapper objects for the same C pointer depending
        on the access path (e.g. ``link.from_node`` vs
        ``link.from_socket.node``), so identity checks produce false
        positives on perfectly valid links.
        """
        fnode = getattr(link, "from_node", None)
        tnode = getattr(link, "to_node", None)
        fsock = getattr(link, "from_socket", None)
        tsock = getattr(link, "to_socket", None)
        return (fnode is None or tnode is None or fsock is None or tsock is None
                or getattr(fnode, "id_data", None) != ng
                or getattr(tnode, "id_data", None) != ng
                or getattr(fsock, "node", None) != fnode
                or getattr(tsock, "node", None) != tnode)

    @staticmethod
    def _validate_links(trees=None) -> list:
        """Return the names of trees containing corrupted (dangling) links.

        A link whose endpoints are None or do not belong to the tree means
        the node data was left in an inconsistent state (e.g. by an
        earlier crash mid-interface-rebuild).  Reading such links crashes
        Blender with an access violation, so the pull refuses to run on a
        corrupted file.
        """
        bad: list[str] = []
        if trees is None:
            trees = [t for t in bpy.data.node_groups
                     if is_trackable_tree_type(t.type)]
        for ng in trees:
            for link in ng.links:
                if SyncManager._link_is_dangling(link, ng):
                    bad.append(ng.name)
                    break
        return bad

    @staticmethod
    def _unlink_external_into(target_name: str, parents=None) -> None:
        """Remove all links OTHER trees have into *target_name*'s group nodes.

        The interface rebuild removes and recreates sockets; Blender's
        propagation of that churn onto referencing group nodes with live
        links can leave dangling link pointers (access violation).  The
        external connections are restored from the snapshot after the
        rebuild (batch snapshot / per-group restore), so the links are
        not lost — and no live link points into the tree while its
        interface churns.

        *parents* optionally limits the scan to known referencing trees
        (the batch passes the reverse-dependency graph, avoiding an
        O(N^2) scan); when None every trackable tree is scanned.
        """
        target = bpy.data.node_groups.get(target_name)
        if target is None:
            return
        if parents is None:
            trees = [t for t in bpy.data.node_groups
                     if is_trackable_tree_type(t.type)]
        else:
            trees = [bpy.data.node_groups.get(p) for p in parents]
        for ptree in trees:
            if ptree is None or ptree == target:
                continue
            for node in ptree.nodes:
                if not is_group_node_bl_idname(node.bl_idname):
                    continue
                if getattr(node, 'node_tree', None) != target:
                    continue
                for link in list(ptree.links):
                    if link.from_node == node or link.to_node == node:
                        try:
                            ptree.links.remove(link)
                        except (TypeError, AttributeError, ValueError, RuntimeError):
                            pass

    @staticmethod
    def _repair_dangling_links(trees=None) -> int:
        """Strip corrupted (dangling) links from the given trees.

        A crash mid-interface-rebuild can leave links whose sockets point
        at other nodes' (or other trees') sockets.  Such links are dead:
        the pull rebuilds their content from the JSON anyway.  Returns the
        number of removed links.
        """
        removed = 0
        if trees is None:
            trees = [t for t in bpy.data.node_groups
                     if is_trackable_tree_type(t.type)]
        for ng in trees:
            for link in list(ng.links):
                if not SyncManager._link_is_dangling(link, ng):
                    continue
                try:
                    ng.links.remove(link)
                    removed += 1
                except Exception:
                    pass
        return removed

    @staticmethod
    def _save_external_connections_batch(candidate_names: set) -> dict[str, list[dict]]:
        """Snapshot external connections for many target groups in ONE pass.

        Equivalent to calling ``_save_external_connections`` per name, but
        scans every tree only once — batch pulls with hundreds of groups
        would otherwise pay an O(N^2) scan (each target scans all trees).

        Returns {group_name: [entries]} with the same entry format as
        ``_save_external_connections``.
        """
        targets = {}
        for name in candidate_names:
            tree = bpy.data.node_groups.get(name)
            if tree is not None:
                targets[tree] = name
        saved: dict[str, list[dict]] = {name: [] for name in candidate_names}
        for ng in bpy.data.node_groups:
            if not is_trackable_tree_type(ng.type) or ng in targets:
                continue
            for node in ng.nodes:
                ref = getattr(node, 'node_tree', None)
                if ref is None or ref not in targets:
                    continue
                target_name = targets[ref]
                for link in ng.links:
                    from_node = link.from_node
                    to_node = link.to_node
                    from_sock = link.from_socket
                    to_sock = link.to_socket
                    if (from_node is None or to_node is None
                            or from_sock is None or to_sock is None):
                        continue
                    if from_node == node or to_node == node:
                        direction = "output" if from_node == node else "input"
                        group_sock_name = from_sock.name if from_node == node else to_sock.name
                        entry = {
                            "parent_name": ng.name,
                            "group_node_name": node.name,
                            "group_socket_name": group_sock_name,
                            "group_socket_direction": direction,
                            "other_node_name": to_node.name if from_node == node else from_node.name,
                            "other_socket_name": to_sock.name if from_node == node else from_sock.name,
                            "other_socket_direction": "input" if from_node == node else "output",
                            "link_direction": "from_group" if from_node == node else "to_group",
                        }
                        saved[target_name].append(entry)
        return saved

    @staticmethod
    def _restore_external_connections(group_name: str, saved: list[dict]) -> None:
        """Restore external connections saved by _save_external_connections.

        After the group's interface has been rebuilt with potentially new
        socket identifiers, this function reconnects the parent groups by
        matching socket *names* (which are stable) rather than identifiers.
        """
        target_tree = bpy.data.node_groups.get(group_name)
        if target_tree is None:
            return
        for entry in saved:
            ng = bpy.data.node_groups.get(entry["parent_name"])
            if ng is None:
                continue
            group_node = ng.nodes.get(entry["group_node_name"])
            if group_node is None:
                continue
            other_node = ng.nodes.get(entry["other_node_name"])
            if other_node is None:
                continue
            if group_node.id_data is not ng or other_node.id_data is not ng:
                continue

            group_sock_name = entry["group_socket_name"]
            other_sock_name = entry["other_socket_name"]

            group_sock = None
            if entry["group_socket_direction"] == "output":
                for s in group_node.outputs:
                    if s.name == group_sock_name:
                        group_sock = s
                        break
            else:
                for s in group_node.inputs:
                    if s.name == group_sock_name:
                        group_sock = s
                        break

            other_sock = None
            if entry["other_socket_direction"] == "output":
                for s in other_node.outputs:
                    if s.name == other_sock_name:
                        other_sock = s
                        break
            else:
                for s in other_node.inputs:
                    if s.name == other_sock_name:
                        other_sock = s
                        break

            if group_sock is None or other_sock is None:
                continue

            if entry["link_direction"] == "from_group":
                from_sock, to_sock = group_sock, other_sock
            else:
                from_sock, to_sock = other_sock, group_sock
            if any(link.from_socket == from_sock and link.to_socket == to_sock
                   for link in ng.links):
                continue
            ng.links.new(from_sock, to_sock)

    # --- Synchronization actions -------------------------------------------

    def _import_from_json_data(self, sync_uuid: str, tree_data: dict,
                                json_cache: dict, blend_name: str,
                                context=None,
                                group_interface_maps: dict | None = None,
                                preserve_external: bool = True,
                                unlink_parents=None) -> ImportErrorTracker:
        """Internal: import a node group from pre-loaded JSON data.

        Used by import_all_modified to avoid re-reading the JSON file
        from disk for each group.

        *group_interface_maps* must be SHARED across the pulls of a batch
        so that links into dependency group nodes are remapped against the
        freshly rebuilt interfaces (a fresh empty dict per group breaks
        the remap and loses those links).

        When *preserve_external* is False, the per-group external
        connection snapshot is skipped — the batch caller snapshots all
        candidates in one pass and restores them afterwards.

        *unlink_parents* optionally lists the trees whose links into this
        group are removed BEFORE the rebuild (the interface rebuild churns
        sockets and Blender's propagation onto live links can crash); the
        external connections are restored from the snapshot afterwards.
        """
        tracker = ImportErrorTracker()
        if group_interface_maps is None:
            group_interface_maps = {}

        # --- Save external connections for the target group only ---
        saved_connections = {}
        if preserve_external:
            conns = self._save_external_connections(blend_name)
            if conns:
                saved_connections[blend_name] = conns

        # --- Remove live external links into this tree (crash guard) ---
        self._unlink_external_into(blend_name, unlink_parents)

        ng = import_node_tree_recursive(
            tree_data, json_cache, group_interface_maps, context, tracker,
            overwrite_existing=True,
        )

        if ng is not None:
            # Restore UUID
            store_uuid_on_tree(ng, sync_uuid)
            update_tracked_group(self.metadata, sync_uuid, blend_name=ng.name)

            # --- Restore external connections after importing ---
            if preserve_external:
                for gname, conns in saved_connections.items():
                    if conns:
                        self._restore_external_connections(gname, conns)

        return tracker

    def import_from_json(self, sync_uuid: str, context=None) -> ImportErrorTracker:
        """Import a node group from JSON, overwriting the .blend version.

        Rebuilds modified tracked dependencies FIRST (dependency-first
        order), because a rebuilt dependency gets fresh interface socket
        identifiers — parents must wire their links against the fresh
        interface using a shared interface map, otherwise links into the
        dependency's group node are lost or land on the wrong sockets.

        Also updates the hashes of all other tracked groups that share
        the same JSON file (cascade update).
        """
        self._clear_load_report()
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            tracker = ImportErrorTracker()
            tracker.record(f"UUID {sync_uuid} not found in metadata")
            return tracker

        # Crash guard: strip dangling links left by an earlier crash (the
        # pull rebuilds their content from the JSON anyway) instead of
        # dereferencing them (access violation).
        corrupted = self._validate_links()
        if corrupted:
            removed = self._repair_dangling_links()
            still = self._validate_links()
            if still:
                tracker = ImportErrorTracker()
                tracker.record(
                    f"{len(still)} node tree(s) still contain dangling links "
                    f"after repair (e.g. {still[0]}) — the .blend was left in an "
                    f"inconsistent state. Save and restart Blender, then pull again."
                )
                return tracker
            _log.info("[Pull] repaired %d dangling link(s) left by a previous crash", removed)

        json_path = resolve_json_path(info.get("json_path", ""), self._blend_dir())
        if not os.path.isfile(json_path):
            tracker = ImportErrorTracker()
            tracker.record(f"JSON file not found: {json_path}")
            return tracker

        json_data = read_json_tolerant(json_path)
        if json_data is None:
            tracker = ImportErrorTracker()
            tracker.record(f"Could not read JSON file (unreadable or concurrent write): {json_path}")
            return tracker

        blend_name = info.get("blend_name", "")

        if entry_kind(info) != "group":
            return self._import_embedded_from_json(
                sync_uuid, info, json_path, json_data)

        target_tree = find_tree_by_uuid(blend_name, sync_uuid)
        if target_tree is not None and group_library_path(target_tree):
            tracker = ImportErrorTracker()
            tracker.record(
                f"'{blend_name}' is linked from a library "
                f"({group_library_path(target_tree)}) — make it local to pull"
            )
            return tracker

        real_names = set()
        if isinstance(json_data, dict) and json_data.get("type") == "GN_UNIFIED_PACKAGE":
            groups = json_data.get("node_groups", {})
            if not groups:
                tracker = ImportErrorTracker()
                tracker.record("No node groups found in JSON package")
                return tracker
            real_names = set(groups)
            json_cache = merge_derived_groups(groups)
        elif isinstance(json_data, dict) and "nodes" in json_data:
            json_cache = {blend_name: json_data}
            real_names = {blend_name}
        else:
            tracker = ImportErrorTracker()
            tracker.record(f"Unrecognized JSON format in {json_path}")
            return tracker

        json_path_stored = info.get("json_path", "")
        group_interface_maps = {}
        merged = ImportErrorTracker()

        # The target's whole connected component (dependencies AND parents)
        # is rebuilt: a rebuilt dependency renumbers its interface, which
        # removes the links its parents have into it — so parents must be
        # rebuilt in the same pass (dependency-first) and re-wire from the
        # JSON.  This mirrors the batch pull (import_all_modified).
        json_data_cache = {json_path_stored: json_data}
        modified_json_paths = {json_path_stored}
        all_names, all_graph, rev_graph, json_group_hashes, tracked_by_name = \
            self._build_pull_graphs(json_data_cache, modified_json_paths)

        rebuilt_names, affected_parents, _p_imported, _p_errors, _p_failures = \
            self._run_pull_pass(
                [(sync_uuid, info, json_path_stored)], context, json_data_cache,
                all_graph, rev_graph, all_names, tracked_by_name, group_interface_maps,
            )
        for _f_name, _f_reason in _p_failures:
            merged.record(f"'{_f_name}': {_f_reason}")
        pulled_names = set(rebuilt_names)

        # The external-connection restore rewired links of NON-rebuilt
        # parents into the rebuilt groups, so those parents' stored blend
        # baselines are stale: refresh them (mirrors the batch handling).
        for pname in affected_parents:
            p_uid, p_info, _p_jp = tracked_by_name.get(pname, (None, None, None))
            if p_uid is None:
                continue
            p_hash = entry_blend_hash(p_uid, p_info)
            if p_hash is not None:
                update_tracked_group(
                    self.metadata, p_uid,
                    last_blend_hash=p_hash,
                )

        # Verification: rebuilt groups that still differ from the JSON keep
        # the DIVERGENT baseline (visible) and are reported as warnings.
        still_divergent: list[str] = []
        for name in sorted(rebuilt_names):
            uid, r_info, r_jp = tracked_by_name.get(name, (None, None, None))
            if uid is None:
                continue
            tree = bpy.data.node_groups.get(name)
            if tree is None:
                continue
            jh = json_group_hashes.get(r_jp, {}).get(name)
            if jh is None:
                continue
            th = entry_blend_hash(uid, r_info)
            if th is not None and th != jh:
                still_divergent.append(name)

        # Honest re-stamp: matching rebuilt groups -> SYNCED; groups the
        # rebuild could not reproduce stay visible as "Changed in JSON".
        self._restamp_rebuilt(set(rebuilt_names), modified_json_paths, json_data_cache)

        for name in still_divergent:
            merged.record(f"'{name}' still differs from the JSON after pull", level="WARN")

        ng = bpy.data.node_groups.get(blend_name)
        if ng is not None:
            # Auto-link any newly imported groups that aren't tracked —
            # only REAL package entries: derived copies (embedded
            # untracked dependencies) are not top-level groups and must
            # not be auto-tracked.
            self._auto_link_imported_groups(json_path, json_cache,
                                            json_path_stored=json_path_stored,
                                            only_names=real_names)

            # Invalidate status cache for all groups sharing this JSON file
            for uid, ig in self.metadata.get("tracked_groups", {}).items():
                if ig.get("json_path", "") == json_path_stored:
                    self._status_cache.pop(uid, None)

            self._dirty = True

        # Crash guard + depsgraph flush (mirrors import_all_modified): the
        # rebuild churned interfaces; verify no dangling links accumulated
        # and resolve pending propagation before the UI redraws.
        pulled_trees = [t for n in pulled_names if (t := bpy.data.node_groups.get(n)) is not None]
        corrupted = self._validate_links(pulled_trees)
        if corrupted:
            merged.record(
                f"{len(corrupted)} rebuilt node tree(s) left dangling links "
                f"(e.g. {corrupted[0]}). The .blend state is inconsistent — "
                f"save and restart Blender, then pull again."
            )
            return merged
        try:
            bpy.context.view_layer.update()
        except Exception:
            pass

        self._pending_save = True
        return merged

    def _cascade_update_hashes(self, json_path: str, new_mtime: float,
                                exclude_uuid: str | None = None,
                                serialized_data: dict | None = None) -> None:
        """After an export, update hashes for all groups sharing the same JSON file.

        Reads the JSON file ONCE and computes all hashes from in-memory data,
        avoiding repeated disk reads. Blend hashes are computed from .blend
        trees only for groups that were actually serialized.

        For groups that share the JSON but were NOT serialized, only the
        JSON hash and mtime are updated (blend hash stays as-is).
        """
        serialized_names = set(serialized_data.keys()) if serialized_data else set()

        # Read JSON file ONCE
        json_data = read_json_tolerant(json_path)
        if json_data is None:
            return

        # Pre-compute per-entry JSON hashes (groups + embedded sections;
        # keyed "section:name").
        entry_hashes = {}
        if isinstance(json_data, dict) and json_data.get("type") == "GN_UNIFIED_PACKAGE":
            for section in (("node_groups",) + tuple(EMBEDDED_KINDS.values())):
                entries = json_data.get(section)
                if isinstance(entries, dict):
                    for ename, edata in entries.items():
                        entry_hashes["%s:%s" % (section, ename)] = \
                            canonical_hash_from_json_data(edata)
        elif isinstance(json_data, dict) and "nodes" in json_data:
            entry_hashes["node_groups:%s" % json_data.get("name", "")] = \
                canonical_hash_from_json_data(json_data)

        for uid, info in self.metadata.get("tracked_groups", {}).items():
            if uid == exclude_uuid:
                continue
            stored_path = info.get("json_path", "")
            abs_stored = resolve_json_path(stored_path, self._blend_dir())
            if abs_stored == json_path:
                blend_name = info.get("blend_name", "")
                if resolve_entry_tree(uid, info) is None:
                    continue
                dep_json_hash = entry_hashes.get(
                    "%s:%s" % (entry_section(info), blend_name))
                if dep_json_hash is None:
                    single = package_entry(json_data, info)
                    if single is not None:
                        dep_json_hash = canonical_hash_from_json_data(single)
                if dep_json_hash is None:
                    dep_json_hash = ""

                # Blend hash: only re-compute if this entry was serialized
                if blend_name in serialized_names:
                    dep_blend_hash = entry_blend_hash(uid, info)
                else:
                    dep_blend_hash = info.get("last_blend_hash", "")

                update_tracked_group(
                    self.metadata, uid,
                    last_blend_hash=dep_blend_hash,
                    last_json_hash=dep_json_hash,
                    last_json_mtime=new_mtime,
                )

    def _auto_link_imported_groups(self, json_path_abs: str, json_cache: dict,
                                    json_path_stored: str,
                                    only_names: set | None = None) -> None:
        """Auto-link groups that were imported as dependencies but aren't tracked.

        ``only_names`` restricts the pass to real package entries (when
        the cache also carries derived copies of untracked dependencies).
        """
        for group_name in json_cache:
            if only_names is not None and group_name not in only_names:
                continue
            tree = bpy.data.node_groups.get(group_name)
            if tree is None or group_library_path(tree):
                continue
            # Already tracked?
            existing_uid = get_uuid_from_tree(tree)
            if existing_uid:
                continue
            uid = find_uuid_for_tree(tree, self.metadata)
            if uid:
                continue

            # Create tracking entry
            dep_uuid = generate_uuid()
            store_uuid_on_tree(tree, dep_uuid)

            entry = json_cache.get(group_name)
            layout = "package" if len(json_cache) > 1 else "folder"
            policy, derived = self.derived_for_entry(
                tree, {"layout": layout}, entry)
            dep_blend_hash = canonical_hash_from_tree(tree, derived=derived)
            dep_json_hash = canonical_hash_from_json_group(json_path_abs, group_name)
            if dep_json_hash is None:
                dep_json_hash = canonical_hash_from_json_path(json_path_abs)
            dep_mtime = os.path.getmtime(json_path_abs)

            # Detect dependencies of this group
            dep_deps = get_tree_dependencies(tree)
            dep_dep_uuids = []
            for dd_name in dep_deps:
                if dd_name == group_name:
                    continue
                dd_tree = bpy.data.node_groups.get(dd_name)
                if dd_tree is not None:
                    dd_uid = get_uuid_from_tree(dd_tree)
                    if dd_uid:
                        dep_dep_uuids.append(dd_uid)

            add_tracked_group(
                self.metadata, dep_uuid, group_name, json_path_stored,
                dep_blend_hash, dep_json_hash, dep_mtime,
                depends_on=dep_dep_uuids,
                layout=layout,
                derived_policy=policy,
            )
            self._dirty = True

    # --- Untracked dependencies -------------------------------------------

    def _group_layout(self, info: dict) -> str:
        """Return "folder" or "package" for a tracked group's JSON layout.

        Prefers the layout recorded at tracking time; entries tracked
        before the field existed are inferred from the file: a package
        holding several groups is a master, anything else is one group
        per file.
        """
        layout = info.get("layout")
        if layout in ("folder", "package"):
            return layout
        json_path = resolve_json_path(info.get("json_path", ""), self._blend_dir())
        data = read_json_tolerant(json_path) if os.path.isfile(json_path) else None
        if (isinstance(data, dict) and isinstance(data.get("node_groups"), dict)
                and len(data["node_groups"]) > 1):
            return "package"
        return "folder"

    def derived_for_entry(self, tree, info, entry):
        """Policy and explicit ``derived`` set for an entry being adopted.

        When the JSON entry already carries ``derived_node_groups`` the
        exact dependency names are used (so the initial baseline matches
        the file); otherwise an embed entry measures its current local,
        untracked dependencies and a reference entry measures nothing.
        """
        policy = resolve_derived_policy(info, entry)
        if policy == DERIVED_POLICY_REFERENCE:
            return policy, False
        names = (entry or {}).get("derived_node_groups")
        if isinstance(names, dict) and names:
            explicit = {name: bpy.data.node_groups[name]
                        for name in names
                        if name in bpy.data.node_groups}
            if explicit:
                return policy, explicit
        return policy, entry_derived(tree, policy)

    @staticmethod
    def _file_holds_group(data, name: str) -> bool:
        """True when the JSON payload defines the group *name*."""
        if not isinstance(data, dict):
            return False
        groups = data.get("node_groups")
        if isinstance(groups, dict):
            return name in groups
        return data.get("name") == name and "nodes" in data

    def find_untracked_dependencies(self) -> list[dict]:
        """Return every untracked group reachable from a tracked group.

        Each entry: ``parent_uid``, ``parent_name``, ``child_name`` and
        ``layout``.  A child used by several parents is reported once
        (first parent wins).  Cached until the next invalidation.
        """
        if self._untracked_deps_cache is not None:
            return list(self._untracked_deps_cache)

        tracked = self.metadata.get("tracked_groups", {})
        tracked_names = {info.get("blend_name", "") for info in tracked.values()}
        found: dict[str, dict] = {}
        for uid, info in tracked.items():
            tree = bpy.data.node_groups.get(info.get("blend_name", ""))
            if tree is None:
                continue
            for dep_name in get_tree_dependencies(tree):
                if (dep_name == tree.name or dep_name in tracked_names
                        or dep_name in found):
                    continue
                dep_tree = bpy.data.node_groups.get(dep_name)
                if dep_tree is None or group_library_path(dep_tree):
                    continue
                if get_uuid_from_tree(dep_tree):
                    continue
                if find_uuid_for_tree(dep_tree, self.metadata):
                    continue
                found[dep_name] = {
                    "parent_uid": uid,
                    "parent_name": tree.name,
                    "child_name": dep_name,
                    "layout": self._group_layout(info),
                }
        self._untracked_deps_cache = list(found.values())
        return list(self._untracked_deps_cache)

    def _place_dependency_json(self, child, parent_json: str, layout: str,
                               policy: str) -> tuple[str, str]:
        """Write (or locate) the JSON file for a new dependency group.

        Returns ``(path, action)`` with action one of
        ``added-to-package``, ``created`` or ``tracked-existing``.  The
        written entry follows *policy* (reference = no copies; embed =
        the child's current untracked dependency set).
        """
        derived = entry_derived(child, policy)
        if layout == "package" and os.path.isfile(parent_json):
            data = read_json_tolerant(parent_json)
            if data is None:
                raise ValueError(f"Cannot read {parent_json}")
            data = _ensure_package_shape(data)
            data.setdefault("node_groups", {})[child.name] = serialize_node_tree(
                child, derived=derived, assign_uids=True)
            write_json_file(parent_json, data)
            return parent_json, "added-to-package"

        directory = os.path.dirname(parent_json) or self._blend_dir()
        stem = sanitize_filename(child.name, "node_group")
        candidate = os.path.join(directory, stem + ".json")
        if os.path.isfile(candidate):
            if self._file_holds_group(read_json_tolerant(candidate), child.name):
                return candidate, "tracked-existing"
            digest = hashlib.sha1(child.name.encode("utf-8")).hexdigest()[:6]
            candidate = os.path.join(directory, f"{stem}~{digest}.json")
            if os.path.isfile(candidate) and not self._file_holds_group(
                    read_json_tolerant(candidate), child.name):
                raise ValueError(f"No free filename for '{child.name}' in {directory}")
        if not os.path.isfile(candidate):
            write_json_file(candidate, serialize_node_tree(
                child, derived=derived, assign_uids=True))
            return candidate, "created"
        return candidate, "tracked-existing"

    def track_untracked_dependencies(self, only_names=None) -> dict:
        """Track (and file) untracked dependency groups.

        Folder layout: writes a per-group JSON next to the parent's file
        (reusing an existing one when it already holds the group).
        Package layout: adds the group to the parent's master file.

        Returns ``{"tracked": int, "errors": int, "entries": [...]}``.
        """
        deps = self.find_untracked_dependencies()
        if only_names is not None:
            wanted = set(only_names)
            deps = [dep for dep in deps if dep["child_name"] in wanted]
        if not deps:
            return {"tracked": 0, "errors": 0, "entries": []}

        new_uuids: dict[str, str] = {}
        entries = []
        errors = 0
        for dep in deps:
            child_name = dep["child_name"]
            child = bpy.data.node_groups.get(child_name)
            parent_info = get_tracked_group(self.metadata, dep["parent_uid"]) or {}
            if child is None:
                errors += 1
                continue
            parent_json = resolve_json_path(
                parent_info.get("json_path", ""), self._blend_dir())
            policy = (DERIVED_POLICY_EMBED if dep["layout"] == "package"
                      else DERIVED_POLICY_REFERENCE)
            try:
                target_path, action = self._place_dependency_json(
                    child, parent_json, dep["layout"], policy)
            except (PermissionError, OSError, ValueError) as exc:
                _log.warning("[Track deps] %s: %s", child_name, exc)
                errors += 1
                continue

            uid = generate_uuid()
            store_uuid_on_tree(child, uid)
            blend_hash = canonical_hash_from_tree(
                child, derived=entry_derived(child, policy))
            json_hash = canonical_hash_from_json_group(target_path, child_name)
            if json_hash is None:
                json_hash = canonical_hash_from_json_path(target_path)
            mtime = os.path.getmtime(target_path)
            stored_path = make_json_path_relative(target_path, self._saved_blend_dir())
            add_tracked_group(
                self.metadata, uid, child_name, stored_path,
                blend_hash, json_hash, mtime, layout=dep["layout"],
                derived_policy=policy,
            )
            new_uuids[child_name] = uid
            entries.append({"name": child_name, "path": target_path, "action": action})

        for dep in deps:
            uid = new_uuids.get(dep["child_name"])
            if uid is None:
                continue
            child = bpy.data.node_groups.get(dep["child_name"])
            if child is not None:
                dep_uuids = []
                for dd_name in get_tree_dependencies(child):
                    if dd_name == child.name:
                        continue
                    dd_tree = bpy.data.node_groups.get(dd_name)
                    if dd_tree is not None:
                        dd_uid = get_uuid_from_tree(dd_tree)
                        if dd_uid and dd_uid != uid:
                            dep_uuids.append(dd_uid)
                update_tracked_group(self.metadata, uid, depends_on=dep_uuids)
            parent_info = get_tracked_group(self.metadata, dep["parent_uid"])
            if parent_info is not None:
                parent_deps = list(parent_info.get("depends_on", []))
                if uid not in parent_deps:
                    parent_deps.append(uid)
                    update_tracked_group(
                        self.metadata, dep["parent_uid"], depends_on=parent_deps)

        self._dirty = True
        self._untracked_deps_cache = None
        return {"tracked": len(new_uuids), "errors": errors, "entries": entries}

    def _import_embedded_from_json(self, sync_uuid: str, info: dict,
                                   json_path: str, json_data) -> ImportErrorTracker:
        """Pull one embedded entry (material/world) from its package.

        The entry is rebuilt in place (owner created when missing) and
        the referenced group dependencies are imported when absent; the
        group connected-component pull (rebuilding existing divergent
        parents) still runs through the groups' own entries.
        """
        tracker = ImportErrorTracker()
        kind = entry_kind(info)
        name = info.get("blend_name", "")

        owner = resolve_owner(kind, name, sync_uuid)
        if owner is not None and getattr(owner, "library", None) is not None:
            tracker.record(
                f"'{name}' is linked from a library — make it local to pull")
            return tracker

        entry = package_entry(json_data, info)
        if entry is None:
            tracker.record(f"No '{kind}' entry '{name}' found in {json_path}")
            return tracker

        groups = {}
        if isinstance(json_data, dict):
            section = json_data.get("node_groups")
            if isinstance(section, dict):
                groups = merge_derived_groups(section)

        owner = import_embedded_entry(entry, kind, groups, None, tracker)
        if owner is None:
            return tracker

        # Re-stamp the identity on a freshly created/recreated owner so
        # later renames still resolve through the uuid fallback.
        if owner.get(SYNC_UUID_PROP) != sync_uuid:
            try:
                owner[SYNC_UUID_PROP] = sync_uuid
            except Exception:
                pass
        try:
            owner.use_fake_user = True
        except Exception:
            pass

        policy, derived = self.derived_for_entry(
            owner.node_tree, info, entry)
        entry_hash = canonical_hash_from_json_data(entry)
        blend_hash = canonical_hash_from_embedded(owner, kind,
                                                  derived=derived)
        divergent = blend_hash != entry_hash
        if divergent:
            tracker.record(
                f"'{name}': rebuilt but still differs from the JSON "
                f"(divergent content kept)", level="WARN")
        # Divergent rebuilds keep a divergent baseline (blend hash on both
        # sides, mtime 0) so the difference stays visible as "Changed in
        # JSON" — same contract the group pull uses.
        update_tracked_group(
            self.metadata, sync_uuid,
            last_blend_hash=blend_hash,
            last_json_hash=blend_hash if divergent else entry_hash,
            last_json_mtime=0.0 if divergent else os.path.getmtime(json_path),
            last_sync_time=time.time(),
            derived_policy=policy,
        )
        self._status_cache.pop(sync_uuid, None)
        self._dirty = True
        return tracker

    def export_to_json(self, sync_uuid: str, force: bool = False) -> bool:
        """Export .blend group to JSON.

        Safety check prevents overwrite if JSON was externally modified,
        unless *force* is True.

        Uses surgical update: reads existing JSON, serializes ONLY the
        modified group, updates its entry in-place, and writes back.
        This preserves all other groups in the unified package and
        avoids expensive dependency-chain serialization.

        After export, updates hashes for ALL tracked groups sharing
        the same JSON file (cascade update).
        """
        self._clear_load_report()
        self.last_export_error = ""
        self.last_rename_notice = ""
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            self.last_export_error = "Entry is no longer tracked."
            return False

        json_path = resolve_json_path(info.get("json_path", ""), self._blend_dir())
        if not json_path:
            self.last_export_error = "The JSON path could not be resolved."
            return False

        blend_name = info.get("blend_name", "")
        old_name = blend_name
        kind = entry_kind(info)
        tree = resolve_entry_tree(sync_uuid, info)
        if tree is None:
            self.last_export_error = "The .blend no longer has this entry."
            return False
        owner = (resolve_owner(kind, blend_name, sync_uuid)
                 if kind != "group" else None)
        if kind != "group" and owner is None:
            self.last_export_error = "The .blend no longer has this owner."
            return False
        new_name = tree.name if kind == "group" else owner.name
        renamed = bool(new_name and new_name != blend_name)
        section = entry_section(info)

        lock = JsonLock(json_path)
        if not lock.acquire():
            self.last_export_error = "Could not lock the JSON file."
            return False

        try:
            # Surgical update: read existing JSON, update only this entry
            if os.path.isfile(json_path):
                master_data = read_json_tolerant(json_path)
                if master_data is None:
                    master_data = {
                        "version": ADDON_VERSION,
                        "type": "GN_UNIFIED_PACKAGE",
                        "export_method": PACKAGE_EXPORT_METHOD,
                        "node_groups": {},
                        "modifiers": [],
                    }
            else:
                master_data = {
                    "version": ADDON_VERSION,
                    "type": "GN_UNIFIED_PACKAGE",
                    "export_method": PACKAGE_EXPORT_METHOD,
                    "node_groups": {},
                    "modifiers": [],
                }

            # Normalize standalone exports to the package shape
            master_data = _ensure_entry_package_shape(master_data, kind)
            entries = master_data.get(section)
            if not isinstance(entries, dict):
                entries = {}
                master_data[section] = entries

            # Repair a package whose key no longer matches the entry name
            # (a partially saved rename): the metadata and the datablock
            # already agree, but the JSON key is still the old one.
            repaired_key = False
            if blend_name not in entries:
                candidates = [
                    key for key, data in entries.items()
                    if isinstance(data, dict) and data.get("name") == blend_name
                ]
                if len(candidates) == 1:
                    candidate = candidates[0]
                    last_hash = info.get("last_json_hash", "")
                    if (not force and last_hash
                            and canonical_hash_from_json_data(
                                entries[candidate]) != last_hash):
                        self.last_export_error = (
                            "The JSON was modified externally; Pull first or "
                            "resolve the conflict.")
                        return False
                    entries[blend_name] = entries.pop(candidate)
                    repaired_key = True
                elif len(candidates) > 1:
                    self.last_export_error = (
                        "Several package entries claim '%s'; resolve the "
                        "duplicate before saving." % blend_name)
                    return False

            if renamed:
                # A tracked datablock was renamed.  Move the package key too:
                # writing under the old key with the new internal name left
                # the entry unfindable and blocked the next Save.
                old_entry = entries.get(blend_name)
                new_entry = entries.get(new_name)
                if old_entry is not None and new_entry is not None:
                    self.last_export_error = (
                        "Both '%s' and '%s' exist in the package; resolve "
                        "the duplicate before saving." % (blend_name, new_name))
                    return False
                if new_entry is None and old_entry is not None:
                    entry_name = old_entry.get("name")
                    if entry_name not in (None, blend_name, new_name):
                        self.last_export_error = (
                            "The package entry '%s' belongs to '%s'; refusing "
                            "to move it." % (blend_name, entry_name))
                        return False
                    old_hash = canonical_hash_from_json_data(old_entry)
                    last_hash = info.get("last_json_hash", "")
                    if not force and last_hash and old_hash != last_hash:
                        self.last_export_error = (
                            "The JSON was modified externally; Pull first or "
                            "resolve the conflict.")
                        return False
                    entries[new_name] = entries.pop(blend_name)
                elif new_entry is not None and not force:
                    last_hash = info.get("last_json_hash", "")
                    if (last_hash
                            and canonical_hash_from_json_data(new_entry) != last_hash):
                        self.last_export_error = (
                            "The package already has '%s' with different "
                            "content; resolve the duplicate before saving."
                            % new_name)
                        return False
                elif new_entry is None and os.path.isfile(json_path) and not force:
                    self.last_export_error = (
                        "The package has no entry for '%s'; Pull first or "
                        "save with force." % blend_name)
                    return False
                update_tracked_group(self.metadata, sync_uuid,
                                     blend_name=new_name)
                blend_name = new_name
            else:
                # Per-entry safety check: only block if THIS entry's hash changed
                if not force and not repaired_key and os.path.isfile(json_path):
                    current_json_hash = entry_json_hash(json_path, info)
                    if current_json_hash is None:
                        current_json_hash = canonical_hash_from_json_path(json_path)
                    last_known_hash = info.get("last_json_hash", "")
                    if current_json_hash != last_known_hash and last_known_hash:
                        self.last_export_error = (
                            "The JSON was modified externally; Pull first or "
                            "resolve the conflict.")
                        return False

            # Serialize ONLY the modified entry (no dependency chain).
            # The external-dependency policy decides whether the entry
            # carries copies of its untracked dependencies.
            policy = resolve_derived_policy(info)
            if kind == "group":
                entries[blend_name] = serialize_node_tree(
                    tree, derived=entry_derived(tree, policy),
                    assign_uids=True)
            else:
                entries[blend_name] = serialize_embedded_entry(
                    owner, kind, derived=entry_derived(tree, policy),
                    assign_uids=True)
            serialized_dict = {blend_name: entries.get(blend_name)}

            write_json_file(json_path, master_data)

            # Update primary entry hashes (info now carries the new name)
            new_blend_hash = entry_blend_hash(sync_uuid, info)
            new_json_hash = entry_json_hash(json_path, info)
            if new_json_hash is None:
                new_json_hash = canonical_hash_from_json_path(json_path)
            new_mtime = os.path.getmtime(json_path)
            update_tracked_group(
                self.metadata, sync_uuid,
                last_blend_hash=new_blend_hash,
                last_json_hash=new_json_hash,
                last_json_mtime=new_mtime,
            )

            # Cascade: update per-group hashes for all groups in this JSON
            self._cascade_update_hashes(json_path, new_mtime, exclude_uuid=sync_uuid,
                                        serialized_data=serialized_dict)
            self._dirty = True

            # Invalidate status cache for all groups sharing this JSON file
            # so the UI immediately reflects the resolved state
            for uid, ig in self.metadata.get("tracked_groups", {}).items():
                if ig.get("json_path", "") == info.get("json_path", ""):
                    self._status_cache.pop(uid, None)

            if renamed:
                consumers = self._rename_consumer_count(
                    sync_uuid, old_name, new_name, section, entries)
                if consumers:
                    self.last_rename_notice = (
                        "Renamed '%s' -> '%s'. %d consumer(s) still reference "
                        "the old name; update them or Pull after saving."
                        % (old_name, new_name, consumers))
                else:
                    self.last_rename_notice = (
                        "Renamed '%s' -> '%s'." % (old_name, new_name))

            return True
        finally:
            lock.release()

    def _plan_entry_rename(self, master_data, info, tree, owner):
        """Move a batch entry to its current datablock name.

        Returns ``(old_name, new_name)``.  The metadata is NOT changed
        here: the caller applies the new name only after the JSON write
        succeeds, so a failed batch does not leave the sidecar pointing
        at an entry that was never written.
        """
        kind = entry_kind(info)
        old_name = info.get("blend_name", "")
        new_name = (tree.name if kind == "group"
                    else getattr(owner, "name", old_name))
        section = entry_section(info)
        entries = master_data.setdefault(section, {})
        if not isinstance(entries, dict):
            entries = {}
            master_data[section] = entries

        if old_name not in entries:
            candidates = [
                key for key, data in entries.items()
                if isinstance(data, dict) and data.get("name") == old_name
            ]
            if len(candidates) > 1:
                raise RuntimeError(
                    "Several package entries claim '%s'" % old_name)
            if len(candidates) == 1:
                entries[old_name] = entries.pop(candidates[0])

        if new_name and new_name != old_name:
            if old_name in entries and new_name in entries:
                raise RuntimeError(
                    "Both '%s' and '%s' exist in the package"
                    % (old_name, new_name))
            if old_name in entries:
                entries[new_name] = entries.pop(old_name)
        return old_name, new_name

    def _rename_consumer_count(self, sync_uuid, old_name, new_name,
                               section, entries):
        """Entries that still reference *old_name* after a rename.

        Metadata dependencies are fast and cover other files; scanning the
        package entries catches stale metadata inside the same file.  This
        is a warning only: the consumer JSON is never rewritten here.
        """
        consumers = set()
        for other_uid, other in self.metadata.get("tracked_groups", {}).items():
            if other_uid == sync_uuid:
                continue
            if sync_uuid in (other.get("depends_on") or []):
                consumers.add(other.get("blend_name") or other_uid)
        if section == "node_groups" and isinstance(entries, dict):
            for key, data in entries.items():
                if key == new_name or not isinstance(data, dict):
                    continue
                for node in data.get("nodes", []):
                    if (isinstance(node, dict)
                            and node.get("node_tree_reference") == old_name):
                        consumers.add(key)
                        break
        return len(consumers)

    def take_rename_notice(self) -> str:
        """Return and clear the last rename warning (UI/operators)."""
        notice = self.last_rename_notice
        self.last_rename_notice = ""
        return notice

    def ignore_changes(self, sync_uuid: str) -> None:
        """Mark a tracked group as ignored.

        The real sync status is always computed — the ignored flag only
        affects UI visibility.  Does NOT modify any hashes so the actual
        state can be recovered at any time.
        """
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            return

        set_ignored(self.metadata, sync_uuid, True)
        self._status_cache.pop(sync_uuid, None)
        self._dirty = True

    def unignore_changes(self, sync_uuid: str) -> None:
        """Remove the ignored flag from a tracked group."""
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            return

        set_ignored(self.metadata, sync_uuid, False)
        self._status_cache.pop(sync_uuid, None)
        self._dirty = True

    def set_derived_policy(self, sync_uuid: str, policy: str) -> bool:
        """Switch an entry between the reference and embed policies.

        Metadata only: the JSON is not written here.  The next Save
        applies the new shape (retracts or adds the embedded dependency
        copies), and the status refresh shows the pending difference.
        """
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            return False
        if policy not in (DERIVED_POLICY_REFERENCE, DERIVED_POLICY_EMBED):
            return False
        if resolve_entry_tree(sync_uuid, info) is None:
            return False
        update_tracked_group(self.metadata, sync_uuid,
                             derived_policy=policy)
        self._status_cache.pop(sync_uuid, None)
        self._mark_board_stale()
        self._dirty = True
        self.save()
        return True

    def resolve_conflict(self, sync_uuid: str, keep: str):
        """Resolve a conflict by keeping one side.

        Returns the ``ImportErrorTracker`` for keep="json", the bool from
        ``export_to_json`` for keep="blend", or None for an unknown side —
        callers must surface failures instead of assuming success.
        """
        if keep == "blend":
            return self.export_to_json(sync_uuid, force=True)
        if keep == "json":
            return self.import_from_json(sync_uuid)
        return None

    def merge_conflict(self, sync_uuid: str,
                       overrides: dict | None = None) -> dict:
        """Resolve a CONFLICT by merging values per item (Geometry Nodes,
        Shader, Compositor, materials and worlds; specs 2026-10-16/19/20).

        Sides: ours = the live .blend entry, theirs = the JSON entry on
        disk, base = the entry recovered from the JSON file's git history
        (the newest revision whose canonical hash matches the recorded
        baseline hash).  A clean merge writes the merged entry back into
        the package and rebuilds it in the .blend; conflicts or an
        unrecoverable base change nothing and come back as a report.
        Never raises; every outcome is a status in the returned dict.

        Manual editor (spec 2026-10-17): the first call captures the three
        sides in a session; a later call with ``overrides`` re-merges the
        *captured* sides (the entry must be unchanged, checked by hash) and
        writes the result when the resolution is complete.
        """
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            return {"status": "unavailable", "name": "",
                    "reason": "this entry is not tracked"}
        name = info.get("blend_name", "")
        kind = entry_kind(info)
        if kind not in ("group", "material", "world"):
            return {"status": "unsupported", "name": name,
                    "notices": ["unknown entry kind '%s'" % kind],
                    "conflicts": [], "applied": []}
        owner = None
        if kind == "group":
            tree = resolve_entry_tree(sync_uuid, info)
            if tree is None:
                return {"status": "unavailable", "name": name,
                        "reason": "the group is not in the .blend (orphan)"}
        else:
            owner = resolve_owner(kind, name, sync_uuid)
            if owner is None:
                return {"status": "unavailable", "name": name,
                        "reason": "the %s is not in the .blend (orphan)"
                                  % kind}
            if getattr(owner, "library", None) is not None:
                return {"status": "unavailable", "name": name,
                        "reason": "the %s is linked from a library - make "
                                  "it local to merge" % kind}
            if (not getattr(owner, "use_nodes", False)
                    or getattr(owner, "node_tree", None) is None):
                return {"status": "unavailable", "name": name,
                        "reason": "the %s has no node tree" % kind}
            tree = owner.node_tree
        if not is_trackable_tree_type(getattr(tree, "type", "")):
            return {"status": "unsupported", "name": name,
                    "notices": ["tree type '%s' is not covered by merge "
                                "(Geometry Nodes, Shader and Compositor trees only)"
                                % getattr(tree, "bl_idname", "?")],
                    "conflicts": [], "applied": []}

        def _serialize_ours():
            policy = resolve_derived_policy(info)
            derived = entry_derived(tree, policy)
            if kind == "group":
                return serialize_node_tree(tree, derived=derived,
                                           assign_uids=True)
            return serialize_embedded_entry(owner, kind, derived=derived,
                                            assign_uids=True)

        json_path = resolve_json_path(info.get("json_path", ""),
                                      self._blend_dir())
        if not json_path or not os.path.isfile(json_path):
            return {"status": "unavailable", "name": name,
                    "reason": "the JSON file was not found"}

        session = self._merge_sessions.get(sync_uuid)
        if overrides is not None:
            if session is None:
                return {"status": "unavailable", "name": name,
                        "reason": "press Merge first - the conflict editor "
                                  "works on the captured sides"}
            current = _serialize_ours()
            if canonical_hash_from_json_data(current) != \
                    canonical_hash_from_json_data(session["ours"]):
                return {"status": "stale", "name": name,
                        "reason": "the %s changed since Merge was "
                                  "pressed - press Merge again" % kind}
            base = session["base"]
            ours = session["ours"]
            theirs = session["theirs"]
            base_rev = session.get("base_rev", "")
        else:
            last_json_hash = info.get("last_json_hash", "")
            if not last_json_hash:
                return {"status": "no_base", "name": name,
                        "reason": "no recorded baseline hash to look up "
                                  "in git"}

            from .git_integration import (find_git_repo, read_blob_at,
                                          revisions_for_path)
            repo_root = find_git_repo(json_path)
            if not repo_root:
                return {"status": "no_base", "name": name,
                        "reason": "the JSON file is not in a git repository "
                                  "- the merge base comes from git history"}

            json_data = read_json_tolerant(json_path)
            theirs = (package_entry(
                _ensure_entry_package_shape(json_data, kind), info)
                if json_data is not None else None)
            if theirs is None:
                return {"status": "unavailable", "name": name,
                        "reason": "the JSON file has no entry for this %s"
                                  % kind}

            ours = _serialize_ours()

            rel_path = os.path.relpath(json_path,
                                       repo_root).replace(os.sep, "/")
            base = None
            base_rev = ""
            for rev in revisions_for_path(repo_root, rel_path,
                                          MERGE_BASE_SEARCH_LIMIT):
                blob = read_blob_at(repo_root, rev["hash"], rel_path)
                if blob is None:
                    continue
                try:
                    data = json.loads(blob.decode("utf-8-sig"))
                except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                    continue
                entry = package_entry(
                    _ensure_entry_package_shape(data, kind), info)
                if entry is None:
                    continue
                if canonical_hash_from_json_data(entry) == last_json_hash:
                    base, base_rev = entry, rev
                    break
            if base is None:
                return {"status": "no_base", "name": name,
                        "reason": "the baseline content was not found in the "
                                  "JSON file's git history - commit the JSON "
                                  "with each save so merges can find it"}

            self._merge_sessions[sync_uuid] = {"base": base, "ours": ours,
                                               "theirs": theirs,
                                               "base_rev": base_rev}

        result = merge_group_entries(base, ours, theirs, name=name,
                                     overrides=overrides)
        report = {
            "status": result["status"],
            "name": name,
            "kind": kind,
            "uid": sync_uuid,
            "base_rev": base_rev,
            "adopted_structure": result.get("adopted_structure"),
            "merged_hash": result.get("merged_hash"),
            "applied": list(result.get("applied") or []),
            "conflicts": list(result.get("conflicts") or []),
            "notices": list(result.get("notices") or []),
        }
        if result["status"] != "merged":
            return report

        lock = JsonLock(json_path)
        if not lock.acquire():
            report["status"] = "unavailable"
            report["reason"] = "the JSON file is locked by another session"
            return report
        try:
            with open(json_path, "rb") as fh:
                original_bytes = fh.read()
        except OSError:
            original_bytes = None
        try:
            fresh = read_json_tolerant(json_path)
            if fresh is None:
                report["status"] = "unavailable"
                report["reason"] = "could not re-read the JSON file"
                return report
            fresh = _ensure_entry_package_shape(fresh, kind)
            package_put(fresh, info, result["merged"])
            write_json_file(json_path, fresh)
        except OSError as exc:
            report["status"] = "unavailable"
            report["reason"] = "the JSON file could not be written: %s" % exc
            return report
        finally:
            lock.release()

        tracker = self.import_from_json(sync_uuid)
        rebuilt_hash = entry_blend_hash(sync_uuid, info)
        if tracker is None or tracker.error_count or \
                (result.get("merged_hash")
                 and rebuilt_hash != result["merged_hash"]):
            restored = False
            if original_bytes is not None:
                try:
                    write_file_bytes(json_path, original_bytes)
                    self.import_from_json(sync_uuid)
                    restored = True
                except OSError:
                    restored = False
            report["status"] = "unavailable"
            report["reason"] = (
                "the merged JSON could not be rebuilt faithfully"
                + ("; the JSON was restored" if restored
                   else "; the JSON could not be restored"))
            self._merge_sessions.pop(sync_uuid, None)
            self.refresh_cached_statuses({sync_uuid})
            self._dirty = True
            return report
        self._merge_sessions.pop(sync_uuid, None)
        self.refresh_cached_statuses({sync_uuid})
        self._dirty = True
        return report

    # --- History (time machine) --------------------------------------------

    def history_revisions(self, sync_uuid: str) -> dict:
        """Revisions of a tracked entry's JSON file (newest first).

        Read-only: locates the entry, its JSON file and its git repository
        and lists the file's revisions with metadata.  Every outcome is a
        status in the returned dict (never raises).
        """
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            return {"status": "untracked", "name": "", "revisions": [],
                    "reason": "this entry is not tracked"}
        name = info.get("blend_name", "")
        json_path = resolve_json_path(info.get("json_path", ""),
                                      self._blend_dir())
        if not json_path or not os.path.isfile(json_path):
            return {"status": "no_path", "name": name, "revisions": [],
                    "reason": "the JSON file was not found"}
        from .git_integration import find_git_repo, revisions_for_path
        repo_root = find_git_repo(json_path)
        if not repo_root:
            return {"status": "no_repo", "name": name, "revisions": [],
                    "reason": "the JSON file is not in a git repository"}
        rel_path = os.path.relpath(json_path,
                                   repo_root).replace(os.sep, "/")
        revisions = revisions_for_path(repo_root, rel_path,
                                       HISTORY_REVISION_LIMIT)
        if not revisions:
            return {"status": "no_history", "name": name, "revisions": [],
                    "reason": "no revisions recorded for this file yet"}
        return {"status": "ok", "name": name, "kind": entry_kind(info),
                "json_path": json_path, "repo_root": repo_root,
                "revisions": revisions}

    def history_restore(self, sync_uuid: str, rev: str) -> dict:
        """Write the entry as it was in revision *rev* into the JSON file.

        Only the JSON side is touched: the entry is extracted from the
        package stored at *rev* and put into the current file (locked,
        atomic write).  The .blend is left alone — the entry becomes
        'Changed in JSON' and the user decides Pull / Keep JSON.  Never
        raises; every outcome is a status in the returned dict.
        """
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            return {"status": "untracked", "name": "",
                    "reason": "this entry is not tracked"}
        name = info.get("blend_name", "")
        json_path = resolve_json_path(info.get("json_path", ""),
                                      self._blend_dir())
        if not json_path or not os.path.isfile(json_path):
            return {"status": "no_path", "name": name,
                    "reason": "the JSON file was not found"}
        from .git_integration import find_git_repo, read_blob_at
        repo_root = find_git_repo(json_path)
        if not repo_root:
            return {"status": "no_repo", "name": name,
                    "reason": "the JSON file is not in a git repository"}
        rel_path = os.path.relpath(json_path,
                                   repo_root).replace(os.sep, "/")
        blob = read_blob_at(repo_root, rev, rel_path)
        if blob is None:
            return {"status": "no_revision", "name": name,
                    "reason": "the revision could not be read"}
        try:
            data = json.loads(blob.decode("utf-8-sig"))
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            return {"status": "no_revision", "name": name,
                    "reason": "the revision is not readable JSON"}
        entry = package_entry(_ensure_package_shape(data), info)
        if entry is None:
            return {"status": "entry_absent", "name": name,
                    "reason": "this entry does not exist in that revision"}

        lock = JsonLock(json_path)
        if not lock.acquire():
            return {"status": "locked", "name": name,
                    "reason": "the JSON file is locked by another session"}
        try:
            fresh = read_json_tolerant(json_path)
            if fresh is None:
                return {"status": "json_unreadable", "name": name,
                        "reason": "could not read the current JSON file"}
            fresh = _ensure_package_shape(fresh)
            package_put(fresh, info, entry)
            write_json_file(json_path, fresh)
        except OSError:
            return {"status": "write_failed", "name": name,
                    "reason": "could not write the JSON file"}
        finally:
            lock.release()

        self.invalidate_cache(sync_uuid)
        self._status_cache[sync_uuid] = self.check_status(sync_uuid)
        return {"status": "restored", "name": name, "rev": rev}

    def history_preview(self, sync_uuid: str, rev: str) -> dict:
        """Readable diff between revision *rev* and the current JSON entry.

        Read-only.  Returns ``{"status", "name", "identical", "lines"}``;
        the comparison is the same semantic diff used for commit messages
        (layout-only changes do not count).
        """
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            return {"status": "untracked", "name": "", "identical": False,
                    "lines": [], "reason": "this entry is not tracked"}
        name = info.get("blend_name", "")
        json_path = resolve_json_path(info.get("json_path", ""),
                                      self._blend_dir())
        if not json_path or not os.path.isfile(json_path):
            return {"status": "no_path", "name": name, "identical": False,
                    "lines": [], "reason": "the JSON file was not found"}
        from .git_integration import find_git_repo, read_blob_at
        repo_root = find_git_repo(json_path)
        if not repo_root:
            return {"status": "no_repo", "name": name, "identical": False,
                    "lines": [],
                    "reason": "the JSON file is not in a git repository"}
        rel_path = os.path.relpath(json_path,
                                   repo_root).replace(os.sep, "/")
        blob = read_blob_at(repo_root, rev, rel_path)
        if blob is None:
            return {"status": "no_revision", "name": name, "identical": False,
                    "lines": [], "reason": "the revision could not be read"}
        try:
            data = json.loads(blob.decode("utf-8-sig"))
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            return {"status": "no_revision", "name": name, "identical": False,
                    "lines": [],
                    "reason": "the revision is not readable JSON"}
        old = package_entry(_ensure_package_shape(data), info)
        if old is None:
            return {"status": "entry_absent", "name": name, "identical": False,
                    "lines": [],
                    "reason": "this entry does not exist in that revision"}
        current_data = read_json_tolerant(json_path)
        current = (package_entry(_ensure_package_shape(current_data), info)
                   if current_data is not None else None)
        if current is None:
            return {"status": "json_unreadable", "name": name,
                    "identical": False, "lines": [],
                    "reason": "could not read the current JSON file"}

        from . import semantic_diff
        identical = (semantic_diff.canonical_hash_ignoring_reroutes(old)
                     == semantic_diff.canonical_hash_ignoring_reroutes(current))
        lines = []
        if not identical:
            result = semantic_diff.compare_groups(current, old)
            if result is not None:
                lines = semantic_diff.format_group_report(name, result)
            if entry_kind(info) != "group" and \
                    old.get("owner_settings") != current.get("owner_settings"):
                lines.append("(owner settings differ)")
        return {"status": "ok", "name": name, "identical": identical,
                "lines": lines}

    def history_revision_diff(self, sync_uuid: str, rev: str) -> dict:
        """Names of tracked entries of the same JSON file whose content at
        *rev* differs from the current JSON entry (read-only).

        Used by the time machine to mark, on the GNT Graph board, which
        groups of the file a revision would change.
        """
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            return {"status": "untracked", "names": [],
                    "reason": "this entry is not tracked"}
        json_path = resolve_json_path(info.get("json_path", ""),
                                      self._blend_dir())
        if not json_path or not os.path.isfile(json_path):
            return {"status": "no_path", "names": [],
                    "reason": "the JSON file was not found"}
        from .git_integration import find_git_repo, read_blob_at
        repo_root = find_git_repo(json_path)
        if not repo_root:
            return {"status": "no_repo", "names": [],
                    "reason": "the JSON file is not in a git repository"}
        rel_path = os.path.relpath(json_path,
                                   repo_root).replace(os.sep, "/")
        blob = read_blob_at(repo_root, rev, rel_path)
        if blob is None:
            return {"status": "no_revision", "names": [],
                    "reason": "the revision could not be read"}
        try:
            data = json.loads(blob.decode("utf-8-sig"))
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            return {"status": "no_revision", "names": [],
                    "reason": "the revision is not readable JSON"}
        old_pkg = _ensure_package_shape(data)
        current_data = read_json_tolerant(json_path)
        if current_data is None:
            return {"status": "json_unreadable", "names": [],
                    "reason": "could not read the current JSON file"}
        current_pkg = _ensure_package_shape(current_data)

        names = []
        for _uid, other in (self.metadata.get("tracked_groups")
                            or {}).items():
            other_path = resolve_json_path(other.get("json_path", ""),
                                           self._blend_dir())
            if other_path != json_path:
                continue
            old = package_entry(old_pkg, other)
            cur = package_entry(current_pkg, other)
            if old is None and cur is None:
                continue
            if old is None or cur is None:
                changed = True
            else:
                from . import semantic_diff
                changed = (semantic_diff.canonical_hash_ignoring_reroutes(old)
                           != semantic_diff.canonical_hash_ignoring_reroutes(cur))
            if changed:
                name = other.get("blend_name", "")
                if name:
                    names.append(name)
        return {"status": "ok", "names": sorted(names)}

    # --- Cache invalidation ------------------------------------------------

    def invalidate_cache(self, sync_uuid: str | None = None) -> None:
        self._untracked_deps_cache = None
        if sync_uuid:
            self._status_cache.pop(sync_uuid, None)
            self._geometry_issues_cache.pop(sync_uuid, None)
        else:
            self._status_cache.clear()
            self._geometry_issues_cache.clear()
            self._geometry_checked = False
        self._mark_board_stale()

    def _mark_board_stale(self) -> None:
        try:
            from . import graph_view
            graph_view.mark_board_stale()
        except Exception:
            pass

    def mark_dirty(self) -> None:
        self._dirty = True

    def mark_pending_save(self) -> None:
        self._pending_save = True

    def clear_pending_save(self) -> None:
        self._pending_save = False

    def has_pending_save(self) -> bool:
        return self._pending_save

    # --- Dependency helpers -------------------------------------------------

    def get_dependents(self, sync_uuid: str) -> list[str]:
        result = []
        for uid, info in self.metadata.get("tracked_groups", {}).items():
            if sync_uuid in info.get("depends_on", []):
                result.append(uid)
        return result

    def get_dependencies(self, sync_uuid: str) -> list[str]:
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            return []
        return info.get("depends_on", [])

    # --- Utilities ---------------------------------------------------------

    def get_tracked_group(self, sync_uuid: str) -> dict | None:
        """Return the info dict for a tracked group, or None."""
        return get_tracked_group(self.metadata, sync_uuid)

    def get_blend_name(self, sync_uuid: str) -> str | None:
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            return None
        return info.get("blend_name")

    def get_json_path(self, sync_uuid: str) -> str | None:
        info = get_tracked_group(self.metadata, sync_uuid)
        if info is None:
            return None
        return resolve_json_path(info.get("json_path", ""), self._blend_dir())

    def get_all_tracked_uuids(self) -> list[str]:
        return list(self.metadata.get("tracked_groups", {}).keys())

    # --- Batch operations ---------------------------------------------------

    def link_all_groups(self, json_path: str, context=None) -> dict:
        """Link all trackable node groups (Geometry Nodes, Shader and Compositor) in
        the current .blend to a single master JSON file.

        Serializes every group, creates per-group tracking entries with
        per-group hashes, and auto-links all dependencies.

        Uses surgical update like export_all: the existing JSON is read and
        only the entries matching .blend groups are replaced, so groups that
        exist solely in the JSON (and any modifiers) are preserved.

        Returns a dict with counts:
            {"linked": int, "skipped": int, "errors": int}
        """
        # Collect all trackable node groups (custom nodes' inner trees are
        # per-instance content that travels embedded — never standalone
        # entries, decision 2026-10-15).
        inner_names = custom_inner_tree_names()
        all_groups = {ng.name: ng for ng in bpy.data.node_groups
                      if is_trackable_tree_type(ng.type)
                      and ng.name not in inner_names
                      and not is_graph_tree_name(ng.name)}
        linked_skipped = sum(1 for ng in all_groups.values()
                             if group_library_path(ng))
        if linked_skipped:
            _log.info("[Link All] skipping %d library-linked group(s) - "
                      "make them local to track", linked_skipped)
        all_groups = {name: ng for name, ng in all_groups.items()
                      if not group_library_path(ng)}
        if not all_groups:
            return {"linked": 0, "skipped": 0, "errors": 0, "linked_skipped": linked_skipped}

        total = len(all_groups)
        _log.info("[Link All] serializing %d groups...", total)

        abs_path = json_path
        if not os.path.isabs(abs_path):
            abs_path = os.path.join(self._blend_dir(), abs_path)

        # Step 1: build the unified package surgically — start from the
        # existing JSON (preserving entries without a .blend counterpart),
        # or from a fresh skeleton when the file does not exist.
        if os.path.isfile(abs_path):
            master_data = read_json_tolerant(abs_path)
            if (not isinstance(master_data, dict)
                    or not isinstance(master_data.get("node_groups"), dict)):
                master_data = {
                    "version": ADDON_VERSION,
                    "type": "GN_UNIFIED_PACKAGE",
                    "export_method": PACKAGE_EXPORT_METHOD,
                    "node_groups": {},
                    "modifiers": [],
                }
        else:
            master_data = {
                "version": ADDON_VERSION,
                "type": "GN_UNIFIED_PACKAGE",
                "export_method": PACKAGE_EXPORT_METHOD,
                "node_groups": {},
                "modifiers": [],
            }
        done = 0
        for name, tree in all_groups.items():
            master_data["node_groups"][name] = serialize_node_tree(
                tree, derived=False, assign_uids=True)
            done += 1
            if done % 50 == 0 or done == total:
                _log.info("[Link All] serialized %d/%d groups", done, total)
                if context and hasattr(context, 'workspace') and context.workspace:
                    context.workspace.status_text_set(f"Link All: serializing {done}/{total}...")
                bpy.app.timers.register(lambda: None, first_interval=0.0)

        _log.info("[Link All] writing JSON to %s...", abs_path)
        if context and hasattr(context, 'workspace') and context.workspace:
            context.workspace.status_text_set("Link All: writing JSON...")

        # Safety net: snapshot the JSON that is about to be overwritten
        blend_dir = self._saved_blend_dir()
        if blend_dir:
            backup_dir, snap_errors = snapshot_files([abs_path], blend_dir)
            if backup_dir:
                _log.info("[Link All] snapshot: %s", backup_dir)
            for err in snap_errors:
                _log.warning("[Link All] snapshot: %s", err)

        # Write the master JSON
        write_json_file(abs_path, master_data)

        _log.info("[Link All] JSON written, reading back from disk to compute hashes...")

        json_mtime = os.path.getmtime(abs_path)
        stored_path = make_json_path_relative(abs_path, self._saved_blend_dir())

        # Read JSON back from disk to ensure hashes match exactly what
        # check_status and export_to_json will compute later.
        with open(abs_path, 'r', encoding='utf-8') as f:
            disk_data = json.load(f)

        disk_groups = disk_data.get("node_groups", {}) if isinstance(disk_data, dict) else {}

        # Pre-compute all JSON hashes from the on-disk data
        group_hashes = {}
        for gname, gdata in disk_groups.items():
            group_hashes[gname] = {"json": canonical_hash_from_json_data(gdata)}

        # Pre-compute all blend hashes directly from Blender trees
        # (ensures consistency with check_status which uses entry_blend_hash)
        # Track All writes a package entry without copies first; every
        # local dependency becomes tracked in the same pass, so the
        # embed set is empty for the baseline.
        for name, tree in all_groups.items():
            group_hashes[name]["blend"] = canonical_hash_from_tree(
                tree, derived=False)

        # Step 2: create tracking entries for each group
        linked = 0
        skipped = 0
        errors = 0

        # First pass: generate all UUIDs so depends_on can reference them
        name_to_uuid = {}
        for name, tree in all_groups.items():
            existing_uid = get_uuid_from_tree(tree)
            if existing_uid:
                name_to_uuid[name] = existing_uid
                skipped += 1
                continue
            uid = find_uuid_for_tree(tree, self.metadata)
            if uid:
                name_to_uuid[name] = uid
                skipped += 1
                continue
            new_uuid = generate_uuid()
            store_uuid_on_tree(tree, new_uuid)
            name_to_uuid[name] = new_uuid
            linked += 1

        _log.info("[Link All] UUIDs assigned: %d new, %d existing", linked, skipped)

        # Second pass: create metadata entries using pre-computed hashes
        done = 0
        for name, tree in all_groups.items():
            done += 1
            sync_uuid = name_to_uuid.get(name)
            if sync_uuid is None:
                errors += 1
                continue

            # Use pre-computed hashes instead of re-serializing and re-reading
            blend_hash = group_hashes[name]["blend"]
            json_hash = group_hashes[name]["json"]

            # Skip if already tracked (avoid duplicates)
            existing_info = get_tracked_group(self.metadata, sync_uuid)
            if existing_info is not None:
                update_tracked_group(
                    self.metadata, sync_uuid,
                    last_blend_hash=blend_hash,
                    last_json_hash=json_hash,
                    last_json_mtime=json_mtime,
                    json_path=stored_path,
                )
                continue

            # Resolve dependency UUIDs
            deps = get_tree_dependencies(tree)
            dep_uuids = []
            for dep_name in deps:
                if dep_name == name:
                    continue
                dep_uid = name_to_uuid.get(dep_name)
                if dep_uid:
                    dep_uuids.append(dep_uid)

            add_tracked_group(
                self.metadata, sync_uuid, name, stored_path,
                blend_hash, json_hash, json_mtime,
                depends_on=dep_uuids, layout="package",
                derived_policy=DERIVED_POLICY_EMBED,
            )

            if done % 50 == 0 or done == total:
                _log.info("[Link All] tracking %d/%d groups", done, total)
                if context and hasattr(context, 'workspace') and context.workspace:
                    context.workspace.status_text_set(f"Link All: tracking {done}/{total}...")

        self._dirty = True
        # All groups are SYNCED after a fresh link — populate cache directly
        # without recomputing hashes (we just wrote them).
        for uid, info in self.metadata.get("tracked_groups", {}).items():
            self._status_cache[uid] = SyncStatus.SYNCED
        _log.info("[Link All] done: %d linked, %d skipped, %d errors, %d linked-skipped",
                  linked, skipped, errors, linked_skipped)
        if context and hasattr(context, 'workspace') and context.workspace:
            extra = f", {linked_skipped} linked-skipped" if linked_skipped else ""
            context.workspace.status_text_set(
                f"Link All: done ({linked} linked, {skipped} skipped{extra})"
            )
        self._mark_board_stale()
        return {"linked": linked, "skipped": skipped, "errors": errors,
                "linked_skipped": linked_skipped}

    def link_all_materials(self, json_path: str, context=None) -> dict:
        """Link every local material with a node tree to one master JSON.

        Mirrors ``link_all_groups``: serializes each material entry (tree
        + curated owner settings) into the package's ``materials``
        section, creates per-entry tracking metadata with kind
        ``material`` and refreshes already-tracked ones.

        Returns a dict with counts:
            {"linked": int, "skipped": int, "errors": int,
             "linked_skipped": int}
        """
        owners = [m for m in bpy.data.materials
                  if getattr(m, "use_nodes", False)
                  and getattr(m, "node_tree", None) is not None]
        linked_skipped = sum(1 for m in owners
                             if getattr(m, "library", None) is not None)
        owners = [m for m in owners
                  if getattr(m, "library", None) is None]
        if not owners:
            return {"linked": 0, "skipped": 0, "errors": 0,
                    "linked_skipped": linked_skipped}

        abs_path = json_path
        if not os.path.isabs(abs_path):
            abs_path = os.path.join(self._blend_dir(), abs_path)

        master_data = read_json_tolerant(abs_path) if os.path.isfile(abs_path) else None
        if not isinstance(master_data, dict):
            master_data = {
                "version": ADDON_VERSION,
                "type": "GN_UNIFIED_PACKAGE",
                "export_method": PACKAGE_EXPORT_METHOD,
                "node_groups": {},
            }
        master_data = _ensure_package_shape(master_data)

        for owner in owners:
            info = {"kind": "material", "blend_name": owner.name}
            package_put(master_data, info,
                        serialize_embedded_entry(
                            owner, "material",
                            derived=entry_derived(owner.node_tree,
                                                  DERIVED_POLICY_EMBED),
                            assign_uids=True))
        write_json_file(abs_path, master_data)
        json_mtime = os.path.getmtime(abs_path)
        stored_path = make_json_path_relative(abs_path, self._saved_blend_dir())

        linked = 0
        skipped = 0
        errors = 0
        synced_uids = []
        for owner in owners:
            try:
                blend_hash = canonical_hash_from_embedded(
                    owner, "material",
                    derived=entry_derived(owner.node_tree,
                                          DERIVED_POLICY_EMBED))
                json_hash = canonical_hash_from_json_embedded(
                    abs_path, "material", owner.name)
                if json_hash is None:
                    json_hash = canonical_hash_from_json_path(abs_path)

                existing_uid = owner.get(SYNC_UUID_PROP) or ""
                existing = (get_tracked_group(self.metadata, existing_uid)
                            if existing_uid else None)
                if existing is None:
                    for uid, ig in self.metadata.get("tracked_groups", {}).items():
                        if (entry_kind(ig) == "material"
                                and ig.get("blend_name") == owner.name):
                            existing_uid, existing = uid, ig
                            break

                if existing is not None:
                    update_tracked_group(
                        self.metadata, existing_uid,
                        last_blend_hash=blend_hash,
                        last_json_hash=json_hash,
                        last_json_mtime=json_mtime,
                        json_path=stored_path,
                        derived_policy=DERIVED_POLICY_EMBED,
                    )
                    synced_uids.append(existing_uid)
                    skipped += 1
                    continue

                sync_uuid = generate_uuid()
                owner[SYNC_UUID_PROP] = sync_uuid
                try:
                    owner.use_fake_user = True
                except Exception:
                    pass
                add_tracked_group(
                    self.metadata, sync_uuid, owner.name, stored_path,
                    blend_hash, json_hash, json_mtime,
                    depends_on=[], layout="package", kind="material",
                    derived_policy=DERIVED_POLICY_EMBED,
                )
                synced_uids.append(sync_uuid)
                linked += 1
            except Exception as exc:
                _log.warning("[Link All Materials] '%s': %s", owner.name, exc)
                errors += 1

        self._dirty = True
        for uid in synced_uids:
            self._status_cache[uid] = SyncStatus.SYNCED
        _log.info("[Link All Materials] done: %d linked, %d refreshed, %d errors",
                  linked, skipped, errors)
        self._mark_board_stale()
        return {"linked": linked, "skipped": skipped, "errors": errors,
                "linked_skipped": linked_skipped}

    def link_all_worlds(self, json_path: str, context=None) -> dict:
        """Link every local world with a node tree to one master JSON.

        Mirrors ``link_all_materials`` for the ``worlds`` section.
        """
        owners = [w for w in bpy.data.worlds
                  if getattr(w, "use_nodes", False)
                  and getattr(w, "node_tree", None) is not None]
        linked_skipped = sum(1 for w in owners
                             if getattr(w, "library", None) is not None)
        owners = [w for w in owners
                  if getattr(w, "library", None) is None]
        if not owners:
            return {"linked": 0, "skipped": 0, "errors": 0,
                    "linked_skipped": linked_skipped}

        abs_path = json_path
        if not os.path.isabs(abs_path):
            abs_path = os.path.join(self._blend_dir(), abs_path)

        master_data = read_json_tolerant(abs_path) if os.path.isfile(abs_path) else None
        if not isinstance(master_data, dict):
            master_data = {
                "version": ADDON_VERSION,
                "type": "GN_UNIFIED_PACKAGE",
                "export_method": PACKAGE_EXPORT_METHOD,
                "node_groups": {},
            }
        master_data = _ensure_package_shape(master_data)

        for owner in owners:
            info = {"kind": "world", "blend_name": owner.name}
            package_put(master_data, info,
                        serialize_embedded_entry(
                            owner, "world",
                            derived=entry_derived(owner.node_tree,
                                                  DERIVED_POLICY_EMBED),
                            assign_uids=True))
        write_json_file(abs_path, master_data)
        json_mtime = os.path.getmtime(abs_path)
        stored_path = make_json_path_relative(abs_path, self._saved_blend_dir())

        linked = 0
        skipped = 0
        errors = 0
        synced_uids = []
        for owner in owners:
            try:
                blend_hash = canonical_hash_from_embedded(
                    owner, "world",
                    derived=entry_derived(owner.node_tree,
                                          DERIVED_POLICY_EMBED))
                json_hash = canonical_hash_from_json_embedded(
                    abs_path, "world", owner.name)
                if json_hash is None:
                    json_hash = canonical_hash_from_json_path(abs_path)

                existing_uid = owner.get(SYNC_UUID_PROP) or ""
                existing = (get_tracked_group(self.metadata, existing_uid)
                            if existing_uid else None)
                if existing is None:
                    for uid, ig in self.metadata.get("tracked_groups", {}).items():
                        if (entry_kind(ig) == "world"
                                and ig.get("blend_name") == owner.name):
                            existing_uid, existing = uid, ig
                            break

                if existing is not None:
                    update_tracked_group(
                        self.metadata, existing_uid,
                        last_blend_hash=blend_hash,
                        last_json_hash=json_hash,
                        last_json_mtime=json_mtime,
                        json_path=stored_path,
                        derived_policy=DERIVED_POLICY_EMBED,
                    )
                    synced_uids.append(existing_uid)
                    skipped += 1
                    continue

                sync_uuid = generate_uuid()
                owner[SYNC_UUID_PROP] = sync_uuid
                try:
                    owner.use_fake_user = True
                except Exception:
                    pass
                add_tracked_group(
                    self.metadata, sync_uuid, owner.name, stored_path,
                    blend_hash, json_hash, json_mtime,
                    depends_on=[], layout="package", kind="world",
                    derived_policy=DERIVED_POLICY_EMBED,
                )
                synced_uids.append(sync_uuid)
                linked += 1
            except Exception as exc:
                _log.warning("[Link All Worlds] '%s': %s", owner.name, exc)
                errors += 1

        self._dirty = True
        for uid in synced_uids:
            self._status_cache[uid] = SyncStatus.SYNCED
        _log.info("[Link All Worlds] done: %d linked, %d refreshed, %d errors",
                  linked, skipped, errors)
        self._mark_board_stale()
        return {"linked": linked, "skipped": skipped, "errors": errors,
                "linked_skipped": linked_skipped}

    def export_all(self, force: bool = False, context=None) -> dict:
        """Export all tracked groups to their respective JSON files.

        Groups sharing the same JSON file are exported together in a
        single write operation.

        Uses surgical update: reads existing JSON, serializes each
        tracked group ONCE (no dependency chains), updates entries
        in-place, and writes back. This preserves all groups in the
        unified package and avoids redundant serialization.

        Returns a dict with counts:
            {"exported": int, "skipped": int, "errors": int}
        """
        tracked = self.metadata.get("tracked_groups", {})
        if not tracked:
            return {"exported": 0, "skipped": 0, "errors": 0}

        total = len(tracked)
        _log.info("[Export All] exporting %d tracked groups...", total)

        # Group tracked entries by JSON path
        json_groups: dict[str, list[str]] = {}
        for uid, info in tracked.items():
            jp = info.get("json_path", "")
            if jp not in json_groups:
                json_groups[jp] = []
            json_groups[jp].append(uid)

        exported = 0
        skipped = 0
        errors = 0
        done = 0
        rename_pairs = []

        blend_dir = self._saved_blend_dir()
        if blend_dir:
            planned = [resolve_json_path(jp, blend_dir) for jp in json_groups]
            backup_dir, snap_errors = snapshot_files(planned, blend_dir)
            if backup_dir:
                _log.info("[Export All] snapshot: %s", backup_dir)
            for err in snap_errors:
                _log.warning("[Export All] snapshot: %s", err)

        for jp, uids in json_groups.items():
            json_path = resolve_json_path(jp, self._blend_dir())
            if not json_path:
                errors += len(uids)
                continue

            # Collect all tracked entries for this JSON (serialize each ONCE)
            entries_to_export: list[tuple[dict, object, object]] = []
            abs_path = json_path

            for uid in uids:
                info = get_tracked_group(self.metadata, uid)
                if info is None:
                    continue
                kind = entry_kind(info)
                blend_name = info.get("blend_name", "")
                tree = resolve_entry_tree(uid, info)
                owner = (resolve_owner(kind, blend_name, uid)
                         if kind != "group" else None)
                if tree is None or (kind != "group" and owner is None):
                    continue

                # Serialize each tracked entry directly (no dependency chain)
                entries_to_export.append((info, tree, owner))

            if not entries_to_export:
                skipped += len(uids)
                continue

            _log.info("[Export All] serializing %d entries to %s...",
                      len(entries_to_export), os.path.basename(json_path))
            if context and hasattr(context, 'workspace') and context.workspace:
                context.workspace.status_text_set(f"Export All: writing {len(entries_to_export)} entries...")

            # Acquire lock
            lock = JsonLock(json_path)
            if not lock.acquire():
                errors += len(uids)
                continue

            try:
                # Read existing JSON to preserve non-tracked groups
                if os.path.isfile(json_path):
                    master_data = read_json_tolerant(json_path)
                    if master_data is None:
                        master_data = {
                            "version": ADDON_VERSION,
                            "type": "GN_UNIFIED_PACKAGE",
                            "export_method": PACKAGE_EXPORT_METHOD,
                            "node_groups": {},
                            "modifiers": [],
                        }
                else:
                    master_data = {
                        "version": ADDON_VERSION,
                        "type": "GN_UNIFIED_PACKAGE",
                        "export_method": PACKAGE_EXPORT_METHOD,
                        "node_groups": {},
                        "modifiers": [],
                    }

                # Normalize standalone exports to the package shape
                master_data = _ensure_entry_package_shape(
                    master_data, entry_kind(entries_to_export[0][0]))

                # Update only the tracked entries in-place
                serialized_dict = {}
                local_renames = []
                for info_e, tree_e, owner_e in entries_to_export:
                    kind_e = entry_kind(info_e)
                    old_e, name_e = self._plan_entry_rename(
                        master_data, info_e, tree_e, owner_e)
                    section_e = entry_section(info_e)
                    entries_e = master_data[section_e]
                    policy_e = resolve_derived_policy(info_e)
                    derived_e = entry_derived(tree_e, policy_e)
                    if kind_e == "group":
                        entries_e[name_e] = serialize_node_tree(
                            tree_e, derived=derived_e, assign_uids=True)
                    else:
                        entries_e[name_e] = serialize_embedded_entry(
                            owner_e, kind_e, derived=derived_e,
                            assign_uids=True)
                    serialized_dict[name_e] = entries_e[name_e]
                    if name_e != old_e:
                        local_renames.append((info_e, old_e, name_e))

                write_json_file(json_path, master_data)

                for info_e, old_e, name_e in local_renames:
                    info_e["blend_name"] = name_e
                    rename_pairs.append((old_e, name_e))

                new_mtime = os.path.getmtime(json_path)

                # Update all tracked groups that share this JSON
                self._cascade_update_hashes(json_path, new_mtime, serialized_data=serialized_dict)
                exported += len(uids)
                done += len(uids)
                self._dirty = True
                _log.info("[Export All] %d/%d groups exported", exported, total)

            except Exception as e:
                _log.warning("[Export All] error: %s", e)
                errors += len(uids)
            finally:
                lock.release()

        _log.info("[Export All] done: %d exported, %d skipped, %d errors",
                  exported, skipped, errors)
        if context and hasattr(context, 'workspace') and context.workspace:
            context.workspace.status_text_set(f"Export All: done ({exported} exported, {skipped} skipped)")
        return {"exported": exported, "skipped": skipped, "errors": errors,
                "renamed": len(rename_pairs),
                "rename_notes": ["%s -> %s" % pair for pair in rename_pairs]}

    def export_all_modified(self, force: bool = False, context=None) -> dict:
        """Export only groups that are BLEND_MODIFIED or CONFLICT.

        Detects changes by comparing blend hashes against stored hashes.
        Groups that are SYNCED, JSON_MODIFIED, or ORPHAN are left untouched.

        Returns a dict with counts:
            {"exported": int, "skipped": int, "errors": int}
        """
        tracked = self.metadata.get("tracked_groups", {})
        if not tracked:
            return {"exported": 0, "skipped": 0, "errors": 0}

        _log.info("[Export Modified] scanning for changes...")

        # Detect which groups are blend_modified or conflict
        groups_to_export: list[str] = []
        skipped = 0

        for uid, info in tracked.items():
            blend_name = info.get("blend_name", "")
            if resolve_entry_tree(uid, info) is None:
                skipped += 1
                continue

            current_blend_hash = entry_blend_hash(uid, info)
            stored_blend_hash = info.get("last_blend_hash", "")

            if stored_blend_hash and current_blend_hash != stored_blend_hash:
                groups_to_export.append(uid)
            else:
                skipped += 1

        total = len(tracked)
        to_export_count = len(groups_to_export)
        _log.info("[Export Modified] %d of %d groups need exporting, %d up-to-date",
                  to_export_count, total, skipped)

        if not groups_to_export:
            return {"exported": 0, "skipped": skipped, "errors": 0,
                    "renamed": 0, "rename_notes": []}

        # Group by JSON path for batch export
        json_groups: dict[str, list[str]] = {}
        for uid in groups_to_export:
            info = tracked[uid]
            jp = info.get("json_path", "")
            if jp not in json_groups:
                json_groups[jp] = []
            json_groups[jp].append(uid)

        exported = 0
        errors = 0
        rename_pairs = []

        blend_dir = self._saved_blend_dir()
        if blend_dir:
            planned = [resolve_json_path(jp, blend_dir) for jp in json_groups]
            backup_dir, snap_errors = snapshot_files(planned, blend_dir)
            if backup_dir:
                _log.info("[Export Modified] snapshot: %s", backup_dir)
            for err in snap_errors:
                _log.warning("[Export Modified] snapshot: %s", err)

        for jp, uids in json_groups.items():
            json_path = resolve_json_path(jp, self._blend_dir())
            if not json_path or not os.path.isfile(json_path):
                errors += len(uids)
                continue

            # Collect entries to serialize
            entries_to_serialize: list[tuple[dict, object, object]] = []
            for uid in uids:
                info = tracked[uid]
                kind = entry_kind(info)
                blend_name = info.get("blend_name", "")
                tree = resolve_entry_tree(uid, info)
                owner = (resolve_owner(kind, blend_name, uid)
                         if kind != "group" else None)
                if tree is not None and (kind == "group" or owner is not None):
                    entries_to_serialize.append((info, tree, owner))

            if not entries_to_serialize:
                errors += len(uids)
                continue

            _log.info("[Export Modified] serializing %d entries to %s...",
                      len(entries_to_serialize), os.path.basename(json_path))
            if context and hasattr(context, 'workspace') and context.workspace:
                context.workspace.status_text_set(f"Export Modified: writing {len(entries_to_serialize)} entries...")

            # Acquire lock
            lock = JsonLock(json_path)
            if not lock.acquire():
                errors += len(uids)
                continue

            try:
                # Read existing JSON
                master_data = read_json_tolerant(json_path)
                if master_data is None:
                    errors += len(uids)
                    continue

                # Normalize standalone exports to the package shape
                master_data = _ensure_entry_package_shape(
                    master_data, entry_kind(entries_to_serialize[0][0]))

                # Serialize and update only the modified entries
                serialized_dict = {}
                local_renames = []
                for info_e, tree_e, owner_e in entries_to_serialize:
                    kind_e = entry_kind(info_e)
                    old_e, name_e = self._plan_entry_rename(
                        master_data, info_e, tree_e, owner_e)
                    section_e = entry_section(info_e)
                    entries_e = master_data[section_e]
                    policy_e = resolve_derived_policy(info_e)
                    derived_e = entry_derived(tree_e, policy_e)
                    if kind_e == "group":
                        entries_e[name_e] = serialize_node_tree(
                            tree_e, derived=derived_e, assign_uids=True)
                    else:
                        entries_e[name_e] = serialize_embedded_entry(
                            owner_e, kind_e, derived=derived_e,
                            assign_uids=True)
                    serialized_dict[name_e] = entries_e[name_e]
                    if name_e != old_e:
                        local_renames.append((info_e, old_e, name_e))

                write_json_file(json_path, master_data)

                for info_e, old_e, name_e in local_renames:
                    info_e["blend_name"] = name_e
                    rename_pairs.append((old_e, name_e))

                # Update hashes for all groups sharing this JSON
                new_mtime = os.path.getmtime(json_path)
                self._cascade_update_hashes(json_path, new_mtime, serialized_data=serialized_dict)
                exported += len(uids)

                # Invalidate status cache for affected groups
                for uid in uids:
                    self._status_cache.pop(uid, None)
                # Also invalidate other groups sharing the same JSON
                for uid, ig in self.metadata.get("tracked_groups", {}).items():
                    if ig.get("json_path", "") == jp:
                        self._status_cache.pop(uid, None)

            finally:
                lock.release()

        self._dirty = True
        _log.info("[Export Modified] done: %d exported, %d skipped, %d errors",
                  exported, skipped, errors)
        if context and hasattr(context, 'workspace') and context.workspace:
            context.workspace.status_text_set(f"Export Modified: done ({exported} exported, {errors} errors)")
        return {"exported": exported, "skipped": skipped, "errors": errors,
                "renamed": len(rename_pairs),
                "rename_notes": ["%s -> %s" % pair for pair in rename_pairs]}

    def _build_pull_graphs(self, json_data_cache: dict, modified_json_paths: set):
        """Build the dependency graphs and hash caches for a pull.

        Returns ``(all_names, all_graph, rev_graph, json_group_hashes,
        tracked_by_name)`` — the shared inputs of ``_run_pull_pass``.
        """
        all_names: dict[str, tuple[str, dict, str]] = {}
        for uid, ig in self.metadata.get("tracked_groups", {}).items():
            jp = ig.get("json_path", "")
            if jp in modified_json_paths and entry_kind(ig) == "group":
                all_names[ig.get("blend_name", "")] = (uid, ig, jp)

        def _entry_for(name, jp):
            data = json_data_cache.get(jp)
            if not isinstance(data, dict):
                return None
            if data.get("type") == "GN_UNIFIED_PACKAGE":
                return data.get("node_groups", {}).get(name)
            if "nodes" in data:
                return data
            return None

        all_graph: dict[str, set[str]] = {}
        for name, (uid, ig, jp) in all_names.items():
            entry = _entry_for(name, jp)
            refs = set()
            if entry is not None:
                for node in entry.get("nodes", []):
                    ref = node.get("node_tree_reference")
                    if ref and ref != name and ref in all_names:
                        refs.add(ref)
            all_graph[name] = refs

        # Reverse graph (dependency -> parents): rebuilding a group renumbers
        # its interface, which BREAKS the links its parents have into it
        # (Blender removes links into recreated interface sockets).  Every
        # parent must therefore be rebuilt in the same pass, otherwise the
        # pull damages the very groups it is supposed to leave untouched —
        # and the next pull would re-break them again.
        rev_graph: dict[str, set[str]] = {}
        for name, refs in all_graph.items():
            for ref in refs:
                rev_graph.setdefault(ref, set()).add(name)

        # JSON hashes per group (from cached data) for post-pull verification
        json_group_hashes: dict[str, dict[str, str]] = {}
        for jp in modified_json_paths:
            data = json_data_cache.get(jp)
            if not isinstance(data, dict):
                continue
            if data.get("type") == "GN_UNIFIED_PACKAGE":
                json_group_hashes[jp] = {
                    gname: canonical_hash_from_json_data(gd)
                    for gname, gd in data.get("node_groups", {}).items()
                }
            elif "nodes" in data:
                json_group_hashes[jp] = {
                    data.get("name", ""): canonical_hash_from_json_data(data)
                }

        tracked_by_name: dict[str, tuple[str, dict, str]] = {}
        for uid, ig in self.metadata.get("tracked_groups", {}).items():
            tracked_by_name[ig.get("blend_name", "")] = (uid, ig, ig.get("json_path", ""))

        return all_names, all_graph, rev_graph, json_group_hashes, tracked_by_name

    def _run_pull_pass(self, candidates: list, context, json_data_cache: dict,
                       all_graph: dict, rev_graph: dict, all_names: dict,
                       tracked_by_name: dict, group_interface_maps: dict):
        """Rebuild *candidates* plus the transitive closure of their
        dependencies AND their parents, dependency-first, with the shared
        interface maps.

        Parents must be included: rebuilding a dependency renumbers its
        interface, which removes the links its parents have into it — the
        parents are rebuilt right after (dependency-first order) and
        re-wire from the JSON, so nothing is lost.

        Returns ``(rebuilt_names, affected_parents, local_imported,
        local_errors)``.  The rebuilt trees are NOT re-stamped here: the
        caller verifies each one against the JSON afterwards.
        """
        name_to_item: dict[str, tuple[str, dict, str]] = {}
        for uid, info, jp in candidates:
            name_to_item[info.get("blend_name", "")] = (uid, info, jp)

        # Expand the candidates with the transitive closure of their
        # dependencies AND their parents (bidirectional BFS).
        included = set(name_to_item)
        frontier = list(included)
        while frontier:
            name = frontier.pop()
            for ref in all_graph.get(name, ()):
                if ref not in included:
                    included.add(ref)
                    name_to_item[ref] = all_names[ref]
                    frontier.append(ref)
            for ref in rev_graph.get(name, ()):
                if ref not in included:
                    included.add(ref)
                    name_to_item[ref] = all_names[ref]
                    frontier.append(ref)

        # Dependency graph restricted to the included set (for the order)
        graph: dict[str, set[str]] = {
            name: {r for r in all_graph.get(name, ()) if r in included}
            for name in included
        }

        ordered = []
        indeg = {name: len(deps) for name, deps in graph.items()}
        ready = sorted(name for name, d in indeg.items() if d == 0)
        while ready:
            name = ready.pop(0)
            ordered.append(name)
            for other, deps in graph.items():
                if name in deps:
                    deps.discard(name)
                    indeg[other] -= 1
                    if indeg[other] == 0:
                        ready.append(other)
                        ready.sort()
        for name in graph:
            if name not in ordered:
                ordered.append(name)

        # Batch external-connection snapshot: ONE pass over all trees
        # instead of one full-tree scan per imported group (the per-group
        # scans made batch pulls O(N^2) and slower than a fresh import).
        # Must cover the FULL rebuild set (divergent + dependency closure).
        candidate_names = set(name_to_item)
        ext_snapshot = self._save_external_connections_batch(candidate_names)
        rebuilt_names: set[str] = set()
        affected_parents: set[str] = set()
        local_imported = 0
        local_errors = 0
        failure_list: list[tuple[str, str]] = []
        to_import_count = len(ordered)

        for done, name in enumerate(ordered, 1):
            uid, info, jp = name_to_item[name]
            blend_name = info.get("blend_name", "")

            _log.info("[Import Modified] importing '%s' (%d/%d)...",
                      blend_name, done, to_import_count)
            if context and hasattr(context, 'workspace') and context.workspace:
                context.workspace.status_text_set(f"Import Modified: {done}/{to_import_count} — {blend_name}")

            # Use cached JSON data instead of re-reading from disk
            data = json_data_cache.get(jp)
            if data is None:
                local_errors += 1
                failure_list.append((blend_name, "JSON file could not be read"))
                continue

            if isinstance(data, dict) and data.get("type") == "GN_UNIFIED_PACKAGE":
                groups = data.get("node_groups", {})
                real_count = len(groups)
                json_cache = merge_derived_groups(groups)
                tree_data = json_cache.get(blend_name)
                if (tree_data is None and real_count == 1
                        and next(iter(json_cache)) not in tracked_by_name):
                    # Single-group package: the group was renamed in the
                    # .blend after the JSON was exported — same content.
                    fallback_name = next(iter(json_cache))
                    _log.warning(
                        "[Import Modified] '%s' not found in the package - "
                        "using its only group '%s'", blend_name, fallback_name)
                    tree_data = json_cache[fallback_name]
            elif isinstance(data, dict) and "nodes" in data:
                json_cache = {blend_name: data}
                tree_data = data
            else:
                local_errors += 1
                failure_list.append((blend_name, "unsupported JSON layout"))
                continue

            if tree_data is None:
                local_errors += 1
                failure_list.append(
                    (blend_name, "group not found in the package — export "
                                 "it again or fix the tracking name"))
                continue

            # Use the fast internal import method (no disk reads, no cascade)
            try:
                tracker = self._import_from_json_data(
                    uid, tree_data, json_cache, blend_name, context,
                    group_interface_maps, preserve_external=False,
                    unlink_parents=rev_graph.get(blend_name, ()))
            except Exception as exc:
                local_errors += 1
                failure_list.append(
                    (blend_name, f"{type(exc).__name__}: {exc}"))
                continue
            rebuilt_names.add(blend_name)
            if tracker.has_issues:
                local_errors += 1
                reason = tracker.first_error_message or "import issue — check the console"
                failure_list.append((blend_name, reason))
            else:
                local_imported += 1

        # Restore external connections for NON-rebuilt parents only:
        # rebuilt groups already got their links from the JSON (dependency-
        # first order + shared interface maps), so restoring the old
        # snapshot into them would clobber those links (Blender allows a
        # single link per input socket).
        for name, entries in ext_snapshot.items():
            if not entries or name not in rebuilt_names:
                continue
            filtered = [e for e in entries if e.get("parent_name") not in rebuilt_names]
            if filtered:
                self._restore_external_connections(name, filtered)
                affected_parents.update(e.get("parent_name", "") for e in filtered)

        return (rebuilt_names, affected_parents, local_imported, local_errors,
                failure_list)

    def _restamp_rebuilt(self, rebuilt_all: set, modified_json_paths: set,
                         json_data_cache: dict) -> None:
        """Re-stamp the baselines of rebuilt groups after a pull.

        Groups whose rebuild reproduced the JSON become SYNCED (real
        mtime).  Groups that STILL differ keep the DIVERGENT baseline
        (blend hash on both sides + mtime 0) so the divergence stays
        visible as "Changed in JSON" instead of being silently absorbed.
        """
        for jp in modified_json_paths:
            json_path = resolve_json_path(jp, self._blend_dir())
            if not json_path or not os.path.isfile(json_path):
                continue

            new_mtime = os.path.getmtime(json_path)

            data = json_data_cache.get(jp)
            if data is None:
                continue

            if isinstance(data, dict) and data.get("type") == "GN_UNIFIED_PACKAGE":
                json_groups = data.get("node_groups", {})
            elif isinstance(data, dict) and "nodes" in data:
                json_groups = {data.get("name", ""): data}
            else:
                continue

            for uid, ig in self.metadata.get("tracked_groups", {}).items():
                if ig.get("json_path", "") != jp:
                    continue
                blend_name = ig.get("blend_name", "")
                if blend_name not in rebuilt_all:
                    continue
                tree = find_tree_by_uuid(blend_name, uid)
                if tree is None:
                    continue

                # JSON hash from cached data
                dep_json_hash = canonical_hash_from_json_data(json_groups.get(blend_name, {}))
                # Blend hash from the actual tree, measured with the
                # entry's external-dependency policy.
                dep_blend_hash = entry_blend_hash(uid, ig)
                if dep_blend_hash is None:
                    continue

                if dep_blend_hash != dep_json_hash:
                    # Rebuild did not reproduce the JSON content: keep the
                    # divergence visible (blend hash as the baseline, mtime 0
                    # disables the fast path so the JSON is compared).
                    update_tracked_group(
                        self.metadata, uid,
                        last_blend_hash=dep_blend_hash,
                        last_json_hash=dep_blend_hash,
                        last_json_mtime=0.0,
                    )
                else:
                    update_tracked_group(
                        self.metadata, uid,
                        last_blend_hash=dep_blend_hash,
                        last_json_hash=dep_json_hash,
                        last_json_mtime=new_mtime,
                    )

    def refresh_cached_statuses(self, uids) -> None:
        """Recheck specific entries after a pull so panels do not go stale."""
        for uid in set(uids):
            self.load_report.pop(uid, None)
            try:
                self._status_cache[uid] = self.check_status(uid)
            except Exception:
                pass
        self._mark_board_stale()

    def refresh_history_after_sync(self, uid: str | None = None,
                                   reason: str = "Synced") -> None:
        """Replace the restored 'Pull to rebuild' note once the entry is synced."""
        scene = getattr(bpy.context, "scene", None)
        state = getattr(scene, "gnt_history_state", None) if scene is not None else None
        if state is None or not state.uid or state.status != "restored":
            return
        if uid is not None and state.uid != uid:
            return
        try:
            if self.check_status(state.uid) != SyncStatus.SYNCED:
                return
        except Exception:
            return
        state.status = "ok"
        state.message = f"{reason} - the .blend matches the JSON"

    def import_all_modified(self, context=None, only_names=None) -> dict:
        """Import all groups that are JSON_MODIFIED, BLEND_MODIFIED, or CONFLICT.

        For JSON_MODIFIED: JSON has external changes, import to Blender.
        For BLEND_MODIFIED: Blender has changes, but user chose to overwrite with JSON.
        For CONFLICT: Both sides changed, import JSON to resolve.

        Uses fast JSON-hash comparison (no .blend serialization) to determine
        which groups need importing.  Groups that are SYNCED are left untouched.

        *only_names* restricts the pull to those blend names (used by the
        "Retry failed" flow).

        Returns a dict with counts:
            {"imported": int, "skipped": int, "errors": int,
             "auto_linked": int, "failures": [(name, reason), ...]}
        """
        tracked = self.metadata.get("tracked_groups", {})
        if only_names is not None:
            wanted = set(only_names)
            tracked = {uid: info for uid, info in tracked.items()
                       if info.get("blend_name", "") in wanted}
        if not tracked:
            return {"imported": 0, "skipped": 0, "errors": 0, "auto_linked": 0,
                    "linked_skipped": 0, "failures": []}

        # Crash guard: a crash mid-interface-rebuild can leave dangling
        # links (sockets pointing at other nodes' sockets).  Reading them
        # is an access violation; the links are dead anyway (the pull
        # rebuilds their content from the JSON), so strip them first.
        corrupted = self._validate_links()
        if corrupted:
            removed = self._repair_dangling_links()
            still = self._validate_links()
            if still:
                raise RuntimeError(
                    f"{len(still)} node tree(s) still contain dangling links "
                    f"after repair (e.g. {still[0]}) — the .blend was left in an "
                    f"inconsistent state. Save and restart Blender, then pull again."
                )
            _log.info("[Import Modified] repaired %d dangling link(s) left by a previous crash", removed)

        _log.info("[Import Modified] scanning for changes...")

        # --- Fast detection: compare json hashes from disk vs stored ---
        # Read each JSON file once and compute per-group hashes in memory.
        # No .blend serialization needed.
        json_data_cache: dict[str, dict] = {}
        json_hash_cache: dict[str, dict[str, str]] = {}

        unique_paths = set()
        for uid, info in tracked.items():
            jp = info.get("json_path", "")
            if jp:
                unique_paths.add(jp)

        for jp in unique_paths:
            json_path = resolve_json_path(jp, self._blend_dir())
            if json_path and os.path.isfile(json_path):
                data = read_json_tolerant(json_path)
                if data is not None:
                    json_data_cache[jp] = data
                    if isinstance(data, dict) and data.get("type") == "GN_UNIFIED_PACKAGE":
                        entry_hashes = {}
                        for section in (("node_groups",)
                                        + tuple(EMBEDDED_KINDS.values())):
                            entries = data.get(section)
                            if isinstance(entries, dict):
                                for ename, edata in entries.items():
                                    entry_hashes["%s:%s" % (section, ename)] = \
                                        canonical_hash_from_json_data(edata)
                        json_hash_cache[jp] = entry_hashes

        # Determine which entries need importing
        # Include: json_modified, blend_modified, and conflict
        groups_to_import: list[tuple[str, dict, str]] = []
        embedded_to_import: list[tuple[str, dict, str]] = []
        skipped = 0
        linked_skipped = 0

        for uid, info in tracked.items():
            blend_name = info.get("blend_name", "")
            jp = info.get("json_path", "")
            last_json_hash = info.get("last_json_hash", "")
            last_blend_hash = info.get("last_blend_hash", "")
            kind = entry_kind(info)

            if kind == "group":
                tree = find_tree_by_uuid(blend_name, uid)
                if tree is not None and group_library_path(tree):
                    linked_skipped += 1
                    skipped += 1
                    continue
            else:
                owner = resolve_owner(kind, blend_name, uid)
                if owner is not None and getattr(owner, "library", None) is not None:
                    linked_skipped += 1
                    skipped += 1
                    continue

            # Fast: compare stored json hash to current json hash
            entry_hashes = json_hash_cache.get(jp, {})
            current_json_hash = entry_hashes.get(
                "%s:%s" % (entry_section(info), blend_name))

            if current_json_hash is None:
                # Try standalone file
                data = json_data_cache.get(jp)
                single = package_entry(data, info) if isinstance(data, dict) else None
                if single is not None:
                    current_json_hash = canonical_hash_from_json_data(single)

            if current_json_hash is None:
                # Can't determine — skip
                skipped += 1
                continue

            json_changed = hashes_differ(current_json_hash, last_json_hash)

            # Also check if blend was modified (user wants to overwrite with
            # JSON). Only serialized when the JSON did NOT change: a changed
            # JSON makes the entry a candidate anyway, and serializing every
            # tree here costs a full pass over the project.
            blend_changed = False
            if (not json_changed) and last_blend_hash:
                if resolve_entry_tree(uid, info) is not None:
                    current_blend_hash = entry_blend_hash(uid, info)
                    blend_changed = hashes_differ(current_blend_hash, last_blend_hash)

            if json_changed or blend_changed:
                # Needs import (JSON changed or blend changed and user wants to overwrite)
                if kind == "group":
                    groups_to_import.append((uid, info, jp))
                else:
                    embedded_to_import.append((uid, info, jp))
            else:
                skipped += 1

        total = len(tracked)
        to_import_count = len(groups_to_import)
        _log.info("[Import Modified] %d of %d groups need importing, %d up-to-date",
                  to_import_count, total, skipped)

        if not groups_to_import and not embedded_to_import:
            return {"imported": 0, "skipped": skipped, "errors": 0, "auto_linked": 0,
                    "still_differ": 0, "linked_skipped": linked_skipped,
                    "failures": []}

        # --- Import each modified group using cached data ---
        imported = 0
        errors = 0
        auto_linked = 0
        failures: list[tuple[str, str]] = []

        # Track which JSON paths were modified for batch post-processing
        modified_json_paths: set[str] = set()
        for uid, info, jp in groups_to_import:
            modified_json_paths.add(jp)

        # Shared across ALL passes: maps every rebuilt group's JSON
        # interface identifiers to the identifiers of the tree that is
        # CURRENT in the .blend.
        group_interface_maps: dict = {}
        all_names, all_graph, rev_graph, json_group_hashes, tracked_by_name = \
            self._build_pull_graphs(json_data_cache, modified_json_paths)

        # --- Run the pull. ---
        # The rebuild set covers every dependency AND every parent
        # (bidirectional closure), so no parent is left with broken links.
        # Groups that STILL differ from the JSON after their rebuild are
        # reported and re-stamped as divergent (visible, not hidden).
        still_divergent: set[str] = set()
        rebuilt_all: set[str] = set()
        candidates = list(groups_to_import)
        if candidates:
            pass_no = 1
            _log.info("[Import Modified] pass %d: %d group(s) to import", pass_no, len(candidates))
            rebuilt_names, affected_parents, local_imported, local_errors, \
                local_failures = self._run_pull_pass(
                    candidates, context, json_data_cache, all_graph, rev_graph,
                    all_names, tracked_by_name, group_interface_maps,
                )
            rebuilt_all.update(rebuilt_names)
            imported += local_imported
            errors += local_errors
            failures.extend(local_failures)

            # The restore changed the blend content of the non-rebuilt parents
            # (their links into rebuilt groups were reconnected), so their
            # stored blend baselines are stale: refresh them.
            for pname in affected_parents:
                p_uid, p_info, _p_jp = tracked_by_name.get(pname, (None, None, None))
                if p_uid is None:
                    continue
                p_hash = entry_blend_hash(p_uid, p_info)
                if p_hash is not None:
                    update_tracked_group(
                        self.metadata, p_uid,
                        last_blend_hash=p_hash,
                    )

            # Verification: rebuilt groups whose tree still differs from the
            # JSON stay visible (divergent baseline) and are reported.
            for name in sorted(rebuilt_names):
                uid, info, jp = tracked_by_name.get(name, (None, None, None))
                if uid is None:
                    continue
                tree = bpy.data.node_groups.get(name)
                if tree is None:
                    continue
                jh = json_group_hashes.get(jp, {}).get(name)
                if jh is None:
                    continue
                th = entry_blend_hash(uid, info)
                if th is not None and th != jh:
                    still_divergent.add(name)

            if still_divergent:
                _log.info("[Import Modified] pass %d: %d group(s) still differ from the JSON",
                      pass_no, len(still_divergent))

        # --- Embedded entries (materials/worlds): dedicated rebuild path ---
        for uid, info, jp in embedded_to_import:
            ename = info.get("blend_name", "?")
            data = json_data_cache.get(jp)
            json_path = resolve_json_path(jp, self._blend_dir())
            if data is None or not json_path or not os.path.isfile(json_path):
                errors += 1
                failures.append((ename, "JSON unreadable"))
                continue
            tracker_e = self._import_embedded_from_json(uid, info, json_path, data)
            if tracker_e.error_count:
                errors += 1
                failures.append((ename, "import failed (see report)"))
            else:
                imported += 1
                for _lvl, msg in tracker_e.records:
                    if "still differ" in msg:
                        still_divergent.add(ename)

        # --- Post-processing: update hashes (honest), auto-link ---
        # Groups whose rebuild still differs from the JSON keep the
        # DIVERGENT baseline (blend hash on both sides + mtime 0) so the
        # divergence stays visible as "Changed in JSON" instead of being
        # silently absorbed.
        _log.info("[Import Modified] updating hashes for %d JSON file(s)...",
                      len(modified_json_paths))
        self._restamp_rebuilt(rebuilt_all, modified_json_paths, json_data_cache)

        # Auto-link new groups for this JSON
        for jp in modified_json_paths:
            data = json_data_cache.get(jp)
            if not isinstance(data, dict) or data.get("type") != "GN_UNIFIED_PACKAGE":
                continue
            for group_name in data.get("node_groups", {}):
                tree = bpy.data.node_groups.get(group_name)
                if tree and not get_uuid_from_tree(tree):
                    existing = find_uuid_for_tree(tree, self.metadata)
                    if not existing:
                        auto_linked += 1

        # Invalidate status cache for all affected groups
        for jp in modified_json_paths:
            for uid, ig in self.metadata.get("tracked_groups", {}).items():
                if ig.get("json_path", "") == jp:
                    self._status_cache.pop(uid, None)

        self._dirty = True
        still_count = len(still_divergent)
        _log.info("[Import Modified] done: %d imported, %d skipped, %d errors, "
                  "%d auto-linked, %d still differ after pull",
                  imported, skipped, errors, auto_linked,
                  len(still_divergent))

        # Crash guard: the rebuilds churn interfaces; verify the rebuilt
        # trees did not accumulate dangling links, and flush the depsgraph
        # so any pending interface propagation resolves INSIDE the script
        # instead of during the first UI redraw after the operator returns.
        rebuilt_trees = [t for n in rebuilt_all if (t := bpy.data.node_groups.get(n)) is not None]
        corrupted = self._validate_links(rebuilt_trees)
        if corrupted:
            raise RuntimeError(
                f"{len(corrupted)} rebuilt node tree(s) left dangling links "
                f"(e.g. {corrupted[0]}). The .blend state is inconsistent — "
                f"save and restart Blender, then pull again."
            )
        try:
            bpy.context.view_layer.update()
        except Exception:
            pass

        if context and hasattr(context, 'workspace') and context.workspace:
            extra = f", {linked_skipped} linked-skipped" if linked_skipped else ""
            context.workspace.status_text_set(
                f"Import Modified: done ({imported} imported, {errors} errors, "
                f"{still_count} still differ{extra})"
            )
        if imported:
            self._pending_save = True
        return {"imported": imported, "skipped": skipped, "errors": errors,
                "auto_linked": auto_linked, "still_differ": still_count,
                "linked_skipped": linked_skipped, "failures": failures}

    def get_status_summary(self) -> dict[str, int]:
        """Return a summary count of each sync status for all tracked groups.

        Uses the status cache.  Returns all zeros if the cache is empty
        (i.e. no Refresh Status has been run yet), so the UI stays responsive.
        Call invalidate_cache() + check_all_statuses() to populate.
        """
        if not self._status_cache:
            return {s.value: 0 for s in SyncStatus} | {"ignored": 0}
        counts = {s.value: 0 for s in SyncStatus}
        counts["ignored"] = 0
        for uid, status in self._status_cache.items():
            counts[status.value] += 1
            if is_ignored(self.metadata, uid):
                counts["ignored"] += 1
        return counts

    def _blend_dir(self) -> str:
        filepath = bpy.data.filepath
        if filepath:
            return os.path.dirname(os.path.abspath(filepath))
        return os.path.abspath(".")

    def _saved_blend_dir(self) -> str:
        """Directory of the saved .blend, or '' when it has never been saved.

        ``_blend_dir()`` falls back to the current working directory for
        unsaved sessions (handy for file dialogs), but tracked JSON paths
        must only be stored blend-relative (``//``) when there is a real
        .blend to be relative to: relative to the CWD they would break as
        soon as the file is saved elsewhere.  ``_relativize_json_paths``
        converts absolute stored paths on the first save.
        """
        filepath = bpy.data.filepath
        if not filepath:
            return ""
        return os.path.dirname(os.path.abspath(filepath))

    def count_local_changes(self) -> int:
        """Count tracked groups with local (.blend) changes.

        Uses the status cache when populated so that repeated calls
        (e.g. per click of the Import Modified button) do not serialize
        every node group. When the cache is empty, computes statuses
        once (same cost as Refresh Status) and stores them.

        Returns the number of groups with BLEND_MODIFIED or CONFLICT
        status.
        """
        if not self._status_cache:
            self.check_all_statuses()
        return sum(
            1 for s in self._status_cache.values()
            if s in (SyncStatus.BLEND_MODIFIED, SyncStatus.CONFLICT)
        )

    # --- Geometry validation ------------------------------------------------

    def validate_geometry(self) -> dict[str, list]:
        """Validate all tracked node trees for geometry issues.

        Runs generic validators (attribute references, group references,
        unlinked inputs, invalid outputs) on every tracked group.

        Never blocks — only populates the issues cache for UI display.

        Returns:
            Dict mapping UUID to list of ValidationIssue objects.
        """
        self._geometry_issues_cache = validate_all_tracked_trees()
        self._geometry_checked = True
        return self._geometry_issues_cache

    def get_geometry_issues(self, sync_uuid: str = None) -> list:
        """Get geometry issues for a specific UUID or all UUIDs.

        Args:
            sync_uuid: If provided, returns issues for this UUID only.
                      If None, returns all issues across all UUIDs.

        Returns:
            List of ValidationIssue objects.
        """
        if sync_uuid:
            return self._geometry_issues_cache.get(sync_uuid, [])

        all_issues = []
        for issues in self._geometry_issues_cache.values():
            all_issues.extend(issues)
        return all_issues

    def get_geometry_issue_count(self) -> int:
        """Total number of geometry issues across all tracked groups."""
        return sum(len(issues) for issues in self._geometry_issues_cache.values())

    def get_geometry_issue_summary(self) -> str:
        """Human-readable summary of geometry issues."""
        all_issues = self.get_geometry_issues()
        return format_issue_summary(all_issues)

    def has_geometry_issues(self) -> bool:
        """Check if any tracked group has geometry issues."""
        return bool(self._geometry_issues_cache)

    def has_geometry_validation_result(self) -> bool:
        """True when Validate has run since the last invalidation/load."""
        return self._geometry_checked

    def invalidate_geometry_cache(self) -> None:
        """Clear the geometry issues cache so it will be recomputed."""
        self._geometry_issues_cache.clear()
        self._geometry_checked = False


sync_manager = SyncManager()