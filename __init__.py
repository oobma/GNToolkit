# -*- coding: utf-8 -*-
"""
GNToolkit — Blender Add-on Package

Version control with semantics for Blender node trees: node groups are
serialized to deterministic JSON (the DNA — source of truth) while the
.blend stays a working cache (RNA), with per-group sync statuses,
dependency-aware import and a Git collaboration loop. The JSON side is
pure Python, so the same status checks run headless (gnt_check) without
opening Blender. Geometry Nodes, Shader and Compositor node groups are supported.
"""

import bpy
import logging
import os

from .constants import ADDON_VERSION
from .operators import classes as operator_classes
from .sync_operators import classes as sync_operator_classes
from .sync_ui import classes as ui_classes
from .sync_manager import sync_manager, SyncStatus


# bl_info must be a literal dict (addon_utils parses it with
# ast.literal_eval; f-strings/comprehensions break Preferences).
# Keep "version" in sync with ADDON_VERSION in constants.py.
bl_info = {
    "name": "GNToolkit",
    "author": "oobma",
    "version": (0, 4, 5),
    "blender": (4, 2, 0),
    "location": "Node Editor > Sidebar > GNToolkit",
    "description": "Version control with semantics for Blender node trees.",
    "category": "Node",
}


# ---------------------------------------------------------------------------
# Persistent handlers for load/save synchronization
# ---------------------------------------------------------------------------

_check_timer: object = None


@bpy.app.handlers.persistent
def _on_load_post(scene):
    """Load sync metadata when a .blend file is opened."""
    try:
        sync_manager.load()
        # Do NOT compute full statuses on load — tree hashing is too
        # expensive with many groups.  A deferred JSON-side-only check
        # (pure Python, chunked via timers) detects files that changed
        # outside Blender and shows a non-intrusive notice.
        _schedule_json_check()
    except Exception:
        pass
    try:
        if sync_manager.metadata.get("tracked_groups"):
            from .git_integration import queue_status_refresh
            from .sync_operators import ensure_git_pump, git_online_allowed
            try:
                entry = bpy.context.preferences.addons.get(__package__)
                prefs = entry.preferences if entry is not None else None
                fetch = bool(getattr(prefs, "fetch_on_load", True))
            except Exception:
                fetch = True
            queue_status_refresh(fetch=git_online_allowed() and fetch)
            ensure_git_pump()
    except Exception:
        pass


def _schedule_json_check():
    """Schedule the deferred JSON-side sync check shown after load."""
    global _check_timer
    if _check_timer is not None:
        return
    try:
        if not sync_manager.metadata.get("tracked_groups"):
            return
        entry = bpy.context.preferences.addons.get(__package__)
        prefs = entry.preferences if entry is not None else None
        if not getattr(prefs, "check_on_load", True):
            return
    except Exception:
        return

    sync_manager.start_json_check()

    def _tick():
        global _check_timer
        try:
            done = sync_manager.step_json_check(200)
        except Exception:
            done = True
        if not done:
            return 0.05
        _check_timer = None
        report = sync_manager.load_report
        if report:
            n_changed = sum(1 for e in report.values()
                            if e.get("status") == SyncStatus.JSON_MISSING)
            msg = f"GNToolkit: {len(report)} group(s) out of sync with JSON"
            if n_changed:
                msg += f" ({n_changed} JSON file(s) missing)"

            def _show_status(text=msg):
                try:
                    bpy.context.workspace.status_text_set(text)
                except Exception:
                    pass

            def _hide_status():
                try:
                    bpy.context.workspace.status_text_set(None)
                except Exception:
                    pass

            bpy.app.timers.register(_show_status, first_interval=0.1)
            bpy.app.timers.register(_hide_status, first_interval=6.0)
        return None

    _check_timer = bpy.app.timers.register(_tick, first_interval=1.0)


@bpy.app.handlers.persistent
def _on_save_pre(filepath, scene=None):
    """Refresh the in-.blend metadata fallback before the file is written.

    The text block must be part of the saved .blend, and writing it in
    ``save_post`` left the freshly saved file marked as modified.  Save
    As passes the NEW path here, while ``bpy.data.filepath`` may still
    hold the old one, so relative JSON paths are resolved against
    ``filepath``.
    """
    try:
        sync_manager._relativize_json_paths(filepath)
        from .constants import SIDECAR_TEXT_BLOCK_NAME
        from .sync_metadata import write_text_block
        if sync_manager.metadata.get("tracked_groups"):
            write_text_block(sync_manager.metadata)
        else:
            stale = bpy.data.texts.get(SIDECAR_TEXT_BLOCK_NAME)
            if stale is not None:
                bpy.data.texts.remove(stale)
    except Exception:
        pass


@bpy.app.handlers.persistent
def _on_save_post(scene):
    """Save the sidecar when the .blend file is saved.

    ``force`` covers Save As: the metadata may not be dirty, but the new
    .blend has no sidecar yet and must get one (otherwise the saved copy
    opens as untracked).
    """
    try:
        from .constants import SIDECAR_EXTENSION
        force = bool(bpy.data.filepath) and not os.path.isfile(
            bpy.data.filepath + SIDECAR_EXTENSION)
        sync_manager.save(force=force)
        sync_manager.clear_pending_save()
    except Exception:
        pass


@bpy.app.handlers.persistent
def _on_undo_post(scene):
    """Invalidate the status cache after undo/redo."""
    try:
        sync_manager.invalidate_cache()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

_all_classes = list(operator_classes) + list(sync_operator_classes) + list(ui_classes)


def _setup_logging():
    """Addon-wide file+console logging (file in Blender's temp dir)."""
    logger = logging.getLogger("GNToolkit")
    if logger.handlers:
        return
    logger.setLevel(logging.DEBUG if os.environ.get("GNT_DEBUG")
                    else logging.INFO)
    try:
        fh = logging.FileHandler(
            os.path.join(bpy.app.tempdir, "gntoolkit.log"), mode="w",
            encoding="utf-8")
        fh.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logger.addHandler(fh)
    except Exception:
        pass
    sh = logging.StreamHandler()
    sh.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(sh)


def register():
    _setup_logging()

    for cls in _all_classes:
        bpy.utils.register_class(cls)

    from .sync_ui import GN_SyncPrefs
    bpy.types.Scene.gnt_sync_prefs = bpy.props.PointerProperty(type=GN_SyncPrefs)

    from .sync_operators import GN_ImportState
    bpy.types.Scene.gnt_import_state = bpy.props.PointerProperty(type=GN_ImportState)

    from .sync_operators import GN_FailedImportsState
    bpy.types.Scene.gnt_failed_imports = bpy.props.PointerProperty(
        type=GN_FailedImportsState)

    from .sync_ui import GN_AuditState
    bpy.types.Scene.gnt_audit_state = bpy.props.PointerProperty(type=GN_AuditState)

    from .sync_ui import GN_MergeState
    bpy.types.Scene.gnt_merge_state = bpy.props.PointerProperty(type=GN_MergeState)

    from .sync_ui import GN_HistoryState
    bpy.types.Scene.gnt_history_state = bpy.props.PointerProperty(
        type=GN_HistoryState)

    from .sync_ui import start_board_history_pump
    start_board_history_pump()

    bpy.app.handlers.load_post.append(_on_load_post)
    bpy.app.handlers.save_pre.append(_on_save_pre)
    bpy.app.handlers.save_post.append(_on_save_post)
    bpy.app.handlers.undo_post.append(_on_undo_post)


def unregister():
    global _check_timer
    if _check_timer is not None:
        try:
            bpy.app.timers.unregister(_check_timer)
        except Exception:
            pass
        _check_timer = None

    from .sync_operators import stop_git_pump, stop_check_pump
    stop_check_pump()
    stop_git_pump()
    from .sync_ui import stop_board_history_pump
    stop_board_history_pump()

    del bpy.types.Scene.gnt_sync_prefs
    del bpy.types.Scene.gnt_import_state
    del bpy.types.Scene.gnt_failed_imports
    del bpy.types.Scene.gnt_audit_state
    del bpy.types.Scene.gnt_merge_state
    del bpy.types.Scene.gnt_history_state

    for cls in reversed(_all_classes):
        bpy.utils.unregister_class(cls)

    if _on_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load_post)
    if _on_save_pre in bpy.app.handlers.save_pre:
        bpy.app.handlers.save_pre.remove(_on_save_pre)
    if _on_save_post in bpy.app.handlers.save_post:
        bpy.app.handlers.save_post.remove(_on_save_post)
    if _on_undo_post in bpy.app.handlers.undo_post:
        bpy.app.handlers.undo_post.remove(_on_undo_post)