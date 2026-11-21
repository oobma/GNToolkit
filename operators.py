# -*- coding: utf-8 -*-
"""
gn_toolkit.operators — Blender Operator and Panel classes.

Operators orchestrate the import/export workflow.  They no longer contain
data-processing logic; that lives in ``serializer`` and ``importer``.
"""

from __future__ import annotations

import bpy
import json
import logging
import os
import time
import traceback
from bpy_extras.io_utils import ExportHelper, ImportHelper
from bpy.props import StringProperty, BoolProperty

from .codec import clean_value, unclean_value, reset_coercion_count, coercion_count
from .constants import (ADDON_VERSION, EMBEDDED_KINDS,
                        PACKAGE_EXPORT_METHOD,
                        is_graph_tree_name, is_group_node_bl_idname,
                        is_trackable_tree_type)
from .error_tracker import ImportErrorTracker
from .file_utils import FilenameAllocator, sanitize_filename, write_json_file
from .importer import (_import_node_tree_gen, backup_group_tree,
                       find_stale_group_references,
                       import_node_tree_recursive, merge_derived_groups)
from .modifier_utils import (
    apply_modifier_bake_meta,
    iter_modifier_sockets,
    modifier_input_is_attribute,
    modifier_task_bake_entry,
    modifier_uses_rna_inputs,
    remap_input_keys,
)
from .serializer import serialize_embedded_entry, serialize_node_tree
from .socket_utils import custom_inner_tree_names, get_tree_dependencies
from .sync_manager import SyncManager, _ensure_package_shape

_log = logging.getLogger("GNToolkit.operators")


def _embedded_export_owners(kind: str) -> list:
    """Local owners (materials/worlds) with a node tree, for exports."""
    coll = bpy.data.materials if kind == "material" else bpy.data.worlds
    return [o for o in coll
            if getattr(o, "use_nodes", False)
            and getattr(o, "node_tree", None) is not None
            and getattr(o, "library", None) is None]


def _embedded_folder_entry(kind: str, owner) -> dict:
    """Package-shaped single-owner file for folder exports."""
    return {
        "version": ADDON_VERSION,
        "type": "GN_UNIFIED_PACKAGE",
        "export_method": PACKAGE_EXPORT_METHOD,
        EMBEDDED_KINDS[kind]: {
            owner.name: serialize_embedded_entry(owner, kind, derived=False,
                                             assign_uids=True),
        },
    }


def _serialize_modifier_inputs(mod) -> dict:
    """Export a NODES modifier's inputs/outputs in the package key format.

    Keys mirror the legacy ID-property naming (``Socket_8``,
    ``Socket_8_use_attribute``, ``Socket_8_attribute_name``) so packages
    round-trip identically on every engine.
    """
    if modifier_uses_rna_inputs(mod):
        data = {}
        props = mod.properties
        for attr, item in iter_modifier_sockets(props.inputs):
            try:
                raw_val = item["value"]
            except (KeyError, TypeError):
                continue  # non-value sockets (Geometry, Menu, ...) have no value
            data[attr] = clean_value(raw_val)
            try:
                data[attr + "_use_attribute"] = modifier_input_is_attribute(item["type"])
            except (KeyError, TypeError):
                data[attr + "_use_attribute"] = False
            try:
                data[attr + "_attribute_name"] = item["attribute_name"]
            except (KeyError, TypeError):
                data[attr + "_attribute_name"] = ""
        for attr, item in iter_modifier_sockets(props.outputs):
            try:
                data[attr + "_attribute_name"] = item["attribute_name"]
            except (KeyError, TypeError):
                pass
        return data
    # Legacy path (NODES modifiers from older Blender stored their inputs
    # as dynamic ID-properties).  Blender 5.x no longer exposes
    # IDProperties on some modifier types — ``bpy_struct.keys()`` raises
    # TypeError — and such modifiers have no readable legacy inputs, so
    # they serialize as empty instead of aborting the export.
    try:
        return {k: clean_value(v) for k, v in dict(mod).items()}
    except TypeError:
        return {}


def _modifier_task_data(obj, mod, idx: int) -> dict | None:
    """One serialized NODES modifier task (None when unreadable).

    A single modifier with unreadable state must not abort an export of
    the whole file (a real 5.1-splash case: legacy ID-properties raised
    TypeError mid-package); the offender is logged and skipped.
    """
    try:
        inputs = _serialize_modifier_inputs(mod)
    except Exception as exc:
        _log.warning("Modifier '%s' on '%s' skipped in export: %s",
                     mod.name, obj.name, exc)
        return None
    return {
        "object": obj.name,
        "modifier_name": mod.name,
        "node_group": mod.node_group.name if mod.node_group else None,
        "order": idx,
        "show_viewport": mod.show_viewport,
        "show_render": mod.show_render,
        "inputs": inputs,
        **modifier_task_bake_entry(mod),
    }


def _apply_modifier_inputs(mod, inputs: dict, identifier_map: dict | None = None) -> None:
    """Apply a modifier's serialized inputs (legacy or RNA path).

    *identifier_map* translates the serialized keys (identifiers at export
    time) to the rebuilt tree's current identifiers — the interface is
    renumbered on every import.
    """
    inputs = remap_input_keys(inputs, identifier_map)
    if not modifier_uses_rna_inputs(mod):
        for k, v in inputs.items():
            try:
                mod[k] = unclean_value(v)
            except (TypeError, AttributeError, ValueError, RuntimeError):
                pass
        return
    props = mod.properties
    input_ids = {attr for attr, _ in iter_modifier_sockets(props.inputs)}
    output_ids = {attr for attr, _ in iter_modifier_sockets(props.outputs)}
    for k, v in inputs.items():
        try:
            if k.endswith("_use_attribute"):
                base = k[:-len("_use_attribute")]
                if base in input_ids:
                    props.inputs[base]["type"] = "ATTRIBUTE" if v else "VALUE"
            elif k.endswith("_attribute_name"):
                base = k[:-len("_attribute_name")]
                if base in input_ids:
                    props.inputs[base]["attribute_name"] = v
                elif base in output_ids:
                    props.outputs[base]["attribute_name"] = v
            else:
                if k in input_ids:
                    props.inputs[k]["value"] = unclean_value(v)
        except (TypeError, AttributeError, ValueError, RuntimeError, KeyError):
            pass


def apply_modifier_tasks(mod_data_list: list, interface_maps: dict | None) -> int:
    """Attach/update NODES modifiers from serialized tasks, in stack order.

    Each task may carry the original stack position as ``order`` (position
    in ``obj.modifiers`` at export time).  Tasks are applied grouped by
    object and sorted by that order, so chained modifiers (A -> B) keep
    their evaluation order; tasks from older packages without ``order``
    keep their incoming order after the ordered ones.  The viewport/render
    enable flags (``show_viewport`` / ``show_render``) are restored when
    present — a modifier the artist switched off must stay off after a
    rebuild, or the visible result changes.

    Returns the number of tasks applied.
    """
    interface_maps = interface_maps or {}
    tasks = sorted(mod_data_list,
                   key=lambda m: (m.get("object", ""),
                                  m.get("order", 1 << 30)))
    applied = 0
    for m in tasks:
        obj = bpy.data.objects.get(m.get("object", ""))
        if not obj:
            continue
        mod = obj.modifiers.get(m["modifier_name"])
        if not mod:
            mod = obj.modifiers.new(m["modifier_name"], 'NODES')
        if m.get("node_group"):
            ng = bpy.data.node_groups.get(m["node_group"])
            if ng:
                mod.node_group = ng
        if "show_viewport" in m:
            mod.show_viewport = bool(m["show_viewport"])
        if "show_render" in m:
            mod.show_render = bool(m["show_render"])
        _apply_modifier_inputs(mod, m.get("inputs", {}),
                               interface_maps.get(m.get("node_group")))
        apply_modifier_bake_meta(mod, m.get("bake"))
        applied += 1
    return applied


class GN_OT_ExportBatchJSON(bpy.types.Operator, ExportHelper):
    bl_idname = "gn.export_batch_json"
    bl_label = "Export JSON Package"
    bl_description = ("Export all node groups (Geometry Nodes, Shader and Compositor) and NODES "
                      "modifiers to JSON — a single package file, or one file per group "
                      "in folders with 'Use Folder Structure'")
    filename_ext = ".json"
    filter_glob: StringProperty(default="*.json", options={'HIDDEN'})

    use_folder_structure: BoolProperty(name="Use Folder Structure", default=True)
    use_minify: BoolProperty(name="Minify JSON", default=False)
    exclude_libraries: StringProperty(
        name="Exclude Libraries",
        description=("Semicolon-separated path fragments. Groups linked from a "
                     "library whose path contains any fragment are skipped "
                     "(e.g. Blender's datafiles or a third-party toolset)"),
        default="",
    )

    include_geometry: BoolProperty(
        name="Geometry Nodes groups", default=True,
        description="Include Geometry Nodes group trees")
    include_shader: BoolProperty(
        name="Shader groups", default=True,
        description="Include Shader node group trees")
    include_compositor: BoolProperty(
        name="Compositor groups", default=True,
        description="Include Compositor node group trees (scene compositors "
                    "and reusable compositor groups)")
    include_modifiers: BoolProperty(
        name="Modifiers (NODES)", default=True,
        description="Include NODES modifier setups (exported only together "
                    "with Geometry Nodes groups)")
    include_materials: BoolProperty(
        name="Materials", default=True,
        description="Include material node trees")
    include_worlds: BoolProperty(
        name="Worlds", default=True,
        description="Include world node trees")

    def draw(self, context):
        layout = self.layout
        col = layout.column(heading="Include:")
        col.prop(self, "include_geometry")
        col.prop(self, "include_shader")
        col.prop(self, "include_compositor")
        col.prop(self, "include_modifiers")
        col.prop(self, "include_materials")
        col.prop(self, "include_worlds")
        layout.separator()
        layout.prop(self, "use_folder_structure")
        layout.prop(self, "use_minify")
        layout.prop(self, "exclude_libraries")

    def execute(self, context):
        base_dir = os.path.dirname(self.filepath)
        modifiers_on = self.include_modifiers and self.include_geometry
        if not (self.include_geometry or self.include_shader
                or self.include_compositor
                or modifiers_on or self.include_materials
                or self.include_worlds):
            self.report({'ERROR'},
                        "Nothing to export - enable at least one category")
            return {'CANCELLED'}

        inner_names = custom_inner_tree_names()
        trackable = [t for t in bpy.data.node_groups
                     if is_trackable_tree_type(t.type)
                     and t.name not in inner_names
                     and not is_graph_tree_name(t.name)]

        fragments = [frag.strip().lower()
                     for frag in (self.exclude_libraries or "").split(";")
                     if frag.strip()]

        def _excluded(tree):
            if not fragments:
                return False
            lib = getattr(tree, "library", None)
            if lib is None:
                return False
            lib_path = (lib.filepath or "").lower()
            return any(frag in lib_path for frag in fragments)

        def _selected(tree):
            if tree.type == 'GEOMETRY':
                return self.include_geometry
            if tree.type == 'COMPOSITING':
                return self.include_compositor
            return self.include_shader

        excluded_names = {t.name for t in trackable if _excluded(t)}
        trees = [t for t in trackable
                 if t.name not in excluded_names and _selected(t)]
        auto_omit_note = ("; NODES modifiers skipped (Geometry Nodes "
                          "groups deselected)"
                          if self.include_modifiers
                          and not self.include_geometry else "")

        context.window_manager.progress_begin(0, len(trees) or 1)

        dump_args = {'separators': (',', ':')} if self.use_minify else {'indent': 4}

        def _modifier_excluded(mod):
            return bool(mod.node_group and mod.node_group.name in excluded_names)

        try:
            if self.use_folder_structure:
                if not os.path.exists(base_dir):
                    os.makedirs(base_dir)

                ng_names = FilenameAllocator()
                mod_names = FilenameAllocator()
                count_ng = 0
                if (self.include_geometry or self.include_shader
                        or self.include_compositor):
                    ng_dir = os.path.join(base_dir, "NodeGroups")
                    if not os.path.exists(ng_dir):
                        os.makedirs(ng_dir)
                    for i, tree in enumerate(trees):
                        context.window_manager.progress_update(i)
                        context.workspace.status_text_set(
                            f"Exporting: {tree.name}")
                        data = _ensure_package_shape(
                            serialize_node_tree(tree, derived=False,
                                                assign_uids=True))
                        stem = ng_names.allocate(tree.name, "node_group")
                        write_json_file(os.path.join(ng_dir, f"{stem}.json"),
                                        data, dump_args)
                        count_ng += 1

                count_mod = 0
                if modifiers_on:
                    mod_dir = os.path.join(base_dir, "Modifiers")
                    if not os.path.exists(mod_dir):
                        os.makedirs(mod_dir)
                    all_objects = bpy.data.objects
                    for obj in all_objects:
                        for idx, mod in enumerate(obj.modifiers):
                            if (mod.type == 'NODES'
                                    and not _modifier_excluded(mod)):
                                data = _modifier_task_data(obj, mod, idx)
                                if data is None:
                                    continue
                                stem = mod_names.allocate(
                                    f"{obj.name}_{mod.name}", "modifier")
                                write_json_file(
                                    os.path.join(mod_dir, f"{stem}.json"),
                                    data, dump_args)
                                count_mod += 1
                count_emb = 0
                for kind, sub in (("material", "Materials"),
                                  ("world", "Worlds")):
                    if kind == "material" and not self.include_materials:
                        continue
                    if kind == "world" and not self.include_worlds:
                        continue
                    owners = _embedded_export_owners(kind)
                    if not owners:
                        continue
                    own_dir = os.path.join(base_dir, sub)
                    if not os.path.exists(own_dir):
                        os.makedirs(own_dir)
                    own_names = FilenameAllocator()
                    for owner in owners:
                        data = _embedded_folder_entry(kind, owner)
                        stem = own_names.allocate(owner.name, kind)
                        write_json_file(os.path.join(own_dir, f"{stem}.json"),
                                        data, dump_args)
                        count_emb += 1
                self.report({'INFO'},
                            f"Exported {count_ng} group file(s), "
                            f"{count_mod} modifier file(s) and "
                            f"{count_emb} material/world file(s)."
                            + (f" Skipped {len(excluded_names)} group(s) from "
                               "excluded libraries." if excluded_names else "")
                            + auto_omit_note)
                adjusted = ng_names.adjusted + mod_names.adjusted
                if adjusted:
                    shown = "; ".join(f"{old} → {new}"
                                      for old, new in adjusted[:3])
                    if len(adjusted) > 3:
                        shown += f"; +{len(adjusted) - 3} more"
                    self.report({'WARNING'},
                                f"{len(adjusted)} filename(s) adjusted for "
                                f"unsafe or duplicate names: {shown}")
            else:
                master_data = {
                    "version": ADDON_VERSION,
                    "type": "GN_UNIFIED_PACKAGE",
                    "export_method": PACKAGE_EXPORT_METHOD,
                }
                if (self.include_geometry or self.include_shader
                        or self.include_compositor):
                    master_data["node_groups"] = {}
                    for i, tree in enumerate(trees):
                        context.window_manager.progress_update(i)
                        master_data["node_groups"][tree.name] = \
                            serialize_node_tree(tree, derived=False,
                                                assign_uids=True)

                if modifiers_on:
                    master_data["modifiers"] = []
                    all_objects = bpy.data.objects
                    for obj in all_objects:
                        for idx, mod in enumerate(obj.modifiers):
                            if (mod.type == 'NODES'
                                    and not _modifier_excluded(mod)):
                                task = _modifier_task_data(obj, mod, idx)
                                if task is not None:
                                    master_data["modifiers"].append(task)
                count_emb = 0
                for kind, section in EMBEDDED_KINDS.items():
                    if kind == "material" and not self.include_materials:
                        continue
                    if kind == "world" and not self.include_worlds:
                        continue
                    for owner in _embedded_export_owners(kind):
                        master_data.setdefault(section, {})[owner.name] = \
                            serialize_embedded_entry(owner, kind,
                                                     derived=False,
                                                     assign_uids=True)
                        count_emb += 1
                write_json_file(self.filepath, master_data, dump_args)
                self.report({'INFO'},
                            f"Package export completed "
                            f"({count_emb} material/world entr"
                            f"{'y' if count_emb == 1 else 'ies'})."
                            + (f" Skipped {len(excluded_names)} group(s) from "
                               "excluded libraries." if excluded_names else "")
                            + auto_omit_note)
        except PermissionError:
            self.report({'ERROR'},
                        f"Cannot write to {self.filepath} - save the .blend "
                        "file in a writable location and try again")
            return {'CANCELLED'}
        except Exception as e:
            self.report({'ERROR'}, f"Export failed: {e}")
            traceback.print_exc()
            return {'CANCELLED'}
        finally:
            context.window_manager.progress_end()
            context.workspace.status_text_set(None)
        return {'FINISHED'}


class GN_OT_ExportActiveJSON(bpy.types.Operator, ExportHelper):
    bl_idname = "gn.export_active_json"
    bl_label = "Export Active Group"
    bl_description = "Save the active node group plus its dependencies to a JSON package file"
    filename_ext = ".json"
    filter_glob: StringProperty(default="*.json", options={'HIDDEN'})

    use_minify: BoolProperty(name="Minify JSON", default=False)
    tree_name: StringProperty()

    def invoke(self, context, event):
        if not context.space_data or getattr(context.space_data, "type", "") != 'NODE_EDITOR':
            self.report({'ERROR'}, "Must be in Node Editor.")
            return {'CANCELLED'}

        tree = getattr(context.space_data, "node_tree", None)
        if not tree:
            self.report({'ERROR'}, "No active node tree.")
            return {'CANCELLED'}

        self.tree_name = tree.name
        self.filepath = sanitize_filename(tree.name, "node_group") + ".json"
        return super().invoke(context, event)

    def draw(self, context):
        self.layout.prop(self, "use_minify")

    def execute(self, context):
        tree = bpy.data.node_groups.get(self.tree_name)
        if not tree:
            self.report({'ERROR'}, f"Tree '{self.tree_name}' not found.")
            return {'CANCELLED'}
        if is_graph_tree_name(tree.name):
            self.report({'ERROR'},
                        "The graph board is a disposable view and cannot be exported")
            return {'CANCELLED'}

        dump_args = {'separators': (',', ':')} if self.use_minify else {'indent': 4}
        deps = get_tree_dependencies(tree)

        master_data = {
            "version": ADDON_VERSION,
            "type": "GN_UNIFIED_PACKAGE",
            "export_method": PACKAGE_EXPORT_METHOD,
            "node_groups": {},
            "modifiers": [],
        }

        for d_name, d_tree in deps.items():
            master_data["node_groups"][d_name] = \
                serialize_node_tree(d_tree, derived=False, assign_uids=True)

        obj = context.active_object
        if obj:
            for idx, mod in enumerate(obj.modifiers):
                if mod.type == 'NODES' and mod.node_group and mod.node_group.name == tree.name:
                    task = _modifier_task_data(obj, mod, idx)
                    if task is not None:
                        master_data["modifiers"].append(task)

        try:
            write_json_file(self.filepath, master_data, dump_args)
            self.report({'INFO'}, f"Exported '{tree.name}' successfully.")
        except PermissionError:
            self.report({'ERROR'},
                        f"Cannot write to {self.filepath} - save the .blend "
                        "file in a writable location and try again")
            return {'CANCELLED'}
        except Exception as e:
            self.report({'ERROR'}, f"Export failed: {e}")
            traceback.print_exc()
            return {'CANCELLED'}

        return {'FINISHED'}


def load_package_sources(filepath: str) -> tuple[dict, list, list]:
    """Load groups, modifiers and embedded entries from a package/folder.

    Accepts a unified package file, a standalone single-group file, or a
    folder (a folder export is detected by its NodeGroups/Modifiers/
    Materials/Worlds subfolders). Returns
    ``(json_cache, mod_data_list, embedded_entries)`` where each embedded
    entry is ``{"kind", "name", "data"}``.
    """
    json_cache = {}
    mod_data_list = []
    embedded_entries = []
    if os.path.isdir(filepath):
        ng_dir = os.path.join(filepath, "NodeGroups")
        mod_dir = os.path.join(filepath, "Modifiers")
        if os.path.exists(ng_dir):
            for f in os.listdir(ng_dir):
                if f.endswith('.json'):
                    with open(os.path.join(ng_dir, f), 'r', encoding='utf-8') as file:
                        data = json.load(file)
                    if "name" in data:
                        json_cache[data["name"]] = data
                    elif isinstance(data, dict) and "node_groups" in data:
                        json_cache.update(data["node_groups"])
        if os.path.exists(mod_dir):
            for f in os.listdir(mod_dir):
                if f.endswith('.json'):
                    with open(os.path.join(mod_dir, f), 'r', encoding='utf-8') as file:
                        mod_data_list.append(json.load(file))
        for kind, sub in (("material", "Materials"), ("world", "Worlds")):
            sub_dir = os.path.join(filepath, sub)
            if not os.path.exists(sub_dir):
                continue
            section = EMBEDDED_KINDS[kind]
            for f in os.listdir(sub_dir):
                if not f.endswith('.json'):
                    continue
                with open(os.path.join(sub_dir, f), 'r', encoding='utf-8') as file:
                    data = json.load(file)
                entries = (data.get(section)
                           if isinstance(data, dict) else None)
                if isinstance(entries, dict):
                    for name, entry in entries.items():
                        embedded_entries.append({"kind": kind, "name": name,
                                                 "data": entry})
                elif (isinstance(data, dict) and "nodes" in data
                        and "name" in data):
                    embedded_entries.append({"kind": kind,
                                             "name": data["name"],
                                             "data": data})
    else:
        with open(filepath, 'r', encoding='utf-8') as f:
            master_data = json.load(f)
        if master_data.get("type") == "GN_UNIFIED_PACKAGE":
            json_cache.update(master_data.get("node_groups", {}))
            mod_data_list = master_data.get("modifiers", [])
            for kind, section in EMBEDDED_KINDS.items():
                entries = master_data.get(section)
                if isinstance(entries, dict):
                    for name, entry in entries.items():
                        embedded_entries.append({"kind": kind, "name": name,
                                                 "data": entry})
        elif "name" in master_data and "nodes" in master_data:
            json_cache[master_data["name"]] = master_data
    merge_derived_groups(json_cache)
    return json_cache, mod_data_list, embedded_entries


def _report_stale_group_references(json_cache: dict,
                                   tracker: ImportErrorTracker) -> None:
    """Warn about parent entries whose Group socket ids do not match the child.

    Group-node socket identifiers mirror the referenced interface; a rebuild
    renumbers it.  A parent JSON saved against a different numbering
    generation cannot be translated through the shared interface map, so its
    links are resolved by name/position.  Surface it instead of wiring
    silently (the import still succeeds and prefers names).
    """
    for stale in find_stale_group_references(json_cache):
        missing = stale["missing"]
        sample = ", ".join(missing[:4])
        if len(missing) > 4:
            sample += f" (+{len(missing) - 4})"
        tracker.record(
            f"Group '{stale['parent']}': {len(missing)} socket identifier(s) "
            f"are not in the interface of '{stale['child']}' ({sample}) - the "
            f"JSON pair is out of sync (re-save the parent). Links will be "
            f"resolved by socket name.", level="WARN")


def dependency_ordered_names(json_cache: dict) -> list:
    """Group names ordered so referenced child groups come BEFORE the
    groups that contain them.

    Rebuilding a group renumbers its interface-socket identifiers; when
    the target group already exists, parent links can only be resolved
    correctly through the interface map of an already-rebuilt child.  A
    dependency order therefore keeps every in-place update consistent
    (verified on the 582-group project: arbitrary order left hundreds of
    groups with dropped cross-group links, dependency order rebuilt all
    582 bit-identical).  Cycle-safe: a reference cycle is broken at the
    node currently being visited.
    """
    refs = {}
    for name, data in json_cache.items():
        children = set()
        for node_data in data.get("nodes", []):
            if is_group_node_bl_idname(node_data.get("type")):
                ref = node_data.get("node_tree_reference")
                if ref and ref in json_cache:
                    children.add(ref)
        refs[name] = children

    order = []
    seen = set()
    visiting = set()

    def visit(name):
        if name in seen or name in visiting:
            return
        visiting.add(name)
        for child in sorted(refs.get(name, ())):
            visit(child)
        visiting.discard(name)
        seen.add(name)
        order.append(name)

    for name in json_cache:
        visit(name)
    return order


def import_package(filepath: str, *, apply_modifiers: bool = True,
                   overwrite_existing: bool = False, context=None,
                   tracker: ImportErrorTracker | None = None,
                   group_interface_maps: dict | None = None,
                   backup_dir: str | None = None) -> dict:
    """Import a package file or a folder export, synchronously.

    This is the same recipe the batch-import modal runs, minus the UI:
    children are rebuilt before their parents, existing groups are skipped
    unless *overwrite_existing* is set, and ONE ``group_interface_maps``
    dict is shared by the whole loop so parent links are translated to the
    identifiers the rebuilt children received.  Embedded materials/worlds
    are recreated and stored modifier tasks are applied in stack order.

    Safe in ``--background`` (no window/context required); the operator
    ``gn.import_batch_json`` uses it when there is no window.  Raises on
    unreadable input; per-group failures are recorded in the tracker and
    returned in ``failed`` instead of aborting the batch.

    ``backup_dir`` (optional) writes a restorable copy of every existing
    group before it is rebuilt; a failed backup aborts that group.

    Returns a dict with ``ok``, ``groups``, ``imported``, ``skipped``,
    ``failed``, ``embedded_imported``, ``embedded_skipped``,
    ``modifiers``, ``errors``, ``coercions``, ``seconds``, ``warnings``,
    ``issues`` and ``records`` (``{level, message}`` entries).
    """
    started = time.perf_counter()
    if not os.path.isdir(filepath):
        parent = os.path.dirname(filepath)
        if parent and os.path.isdir(os.path.join(parent, "NodeGroups")):
            filepath = parent
    json_cache, mod_data_list, embedded_entries = load_package_sources(filepath)
    if not json_cache and not mod_data_list and not embedded_entries:
        return {"ok": False, "error": "No data found.", "groups": 0,
                "imported": 0, "skipped": 0, "failed": [],
                "embedded_imported": 0, "embedded_skipped": 0,
                "modifiers": 0, "errors": 0, "coercions": 0,
                "seconds": 0.0, "warnings": 0, "issues": 0, "records": []}

    if tracker is None:
        tracker = ImportErrorTracker()
    reset_coercion_count()
    _report_stale_group_references(json_cache, tracker)
    maps = group_interface_maps if group_interface_maps is not None else {}
    mod_tasks = list(mod_data_list) if apply_modifiers else []
    imported = 0
    skipped = 0
    failed = []
    embedded_imported = 0
    embedded_skipped = 0

    from .importer import import_embedded_entry

    for name in dependency_ordered_names(json_cache):
        existing = bpy.data.node_groups.get(name)
        if existing is not None and not overwrite_existing:
            skipped += 1
            continue
        try:
            tree = import_node_tree_recursive(
                json_cache[name], json_cache, maps, context, tracker,
                overwrite_existing=overwrite_existing,
                backup_dir=backup_dir)
        except Exception as exc:
            traceback.print_exc()
            tracker.record(f"Group '{name}': import failed: {exc}",
                           level="ERROR")
            failed.append(name)
            continue
        if tree is None:
            failed.append(name)
            continue
        imported += 1

    for item in embedded_entries:
        kind = item["kind"]
        name = item["name"]
        coll = bpy.data.materials if kind == "material" else bpy.data.worlds
        owner = coll.get(name)
        if (owner is not None and getattr(owner, "use_nodes", False)
                and getattr(owner, "node_tree", None) is not None
                and not overwrite_existing):
            embedded_skipped += 1
            continue
        owner = import_embedded_entry(
            item["data"], kind, json_cache, context, tracker,
            group_interface_maps=maps)
        if owner is not None:
            embedded_imported += 1
        else:
            embedded_skipped += 1

    if mod_tasks:
        apply_modifier_tasks(mod_tasks, maps)

    return {
        "ok": True,
        "groups": len(json_cache),
        "imported": imported,
        "skipped": skipped,
        "failed": failed,
        "embedded_imported": embedded_imported,
        "embedded_skipped": embedded_skipped,
        "modifiers": len(mod_tasks),
        "errors": tracker.error_count,
        "coercions": coercion_count(),
        "seconds": round(time.perf_counter() - started, 3),
        "warnings": tracker.warn_count,
        "issues": tracker.issue_count,
        "records": [{"level": level, "message": message}
                    for level, message in tracker.records],
    }


class GN_OT_ImportBatchJSON(bpy.types.Operator, ImportHelper):
    bl_idname = "gn.import_batch_json"
    bl_label = "Import JSON Package"
    bl_options = {'REGISTER', 'UNDO'}
    bl_description = ("Recreate all node groups (Geometry Nodes, Shader and Compositor) and modifiers "
                      "from a JSON package — "
                      "or pick any file inside a folder export ('Export package' with folder "
                      "structure) to recreate its NodeGroups/Modifiers folders; "
                      "'Update existing groups' rebuilds existing ones in place")
    filename_ext = ".json"
    filter_glob: StringProperty(default="*.json", options={'HIDDEN'})

    apply_modifiers: BoolProperty(
        name="Apply Modifiers",
        description="Apply the modifiers stored in the JSON to existing objects "
                    "with matching names",
        default=True,
    )

    overwrite_existing: BoolProperty(
        name="Update existing groups",
        description="Replace the content of groups that already exist in the "
                    "file with the JSON version. Modifiers referencing them "
                    "and external links are preserved",
        default=False,
    )

    backup_before_overwrite: BoolProperty(
        name="Back up before overwriting",
        description="Write a restorable .pre-import.json.bak copy of each "
                    "existing group before rebuilding it. The import of a "
                    "group is skipped if its backup cannot be written",
        default=False,
    )

    backup_folder: StringProperty(
        name="Backup folder",
        description="Folder for the pre-import backups (// is relative to "
                    "the saved .blend)",
        subtype='DIR_PATH',
        default="//.gnt_backups",
    )

    _from_ui = False
    _timer = None
    json_cache = {}
    group_interface_maps = {}
    _tracker: ImportErrorTracker = None  # type: ignore[assignment]

    _group_names = []
    _mod_data_list = []
    _embedded_entries = []
    _current_gen = None
    _current_name = ""
    _groups_done = 0
    _total_groups = 0
    _groups_imported = 0
    _groups_skipped = 0
    _embedded_imported = 0
    _embedded_skipped = 0
    _embedded_total = 0
    _start_time: float = 0.0

    def invoke(self, context, event):
        """UI path: the file browser + the modal progress loop."""
        self._from_ui = True
        return ImportHelper.invoke(self, context, event)

    def _should_run_modal(self, context) -> bool:
        """True only for a UI invocation with a window.

        A script calling ``bpy.ops.gn.import_batch_json(filepath=...)`` uses
        EXEC_DEFAULT: it must get the synchronous path (and a structured
        result through ``import_package``) instead of a RUNNING_MODAL that
        waits for buttons nobody is pressing.
        """
        return (self._from_ui and not bpy.app.background
                and getattr(context, "window", None) is not None)

    def draw(self, context):
        self.layout.prop(self, "apply_modifiers")
        self.layout.prop(self, "overwrite_existing")
        self.layout.prop(self, "backup_before_overwrite")
        if self.backup_before_overwrite:
            self.layout.prop(self, "backup_folder")

    def _resolve_backup_dir(self) -> str | None:
        if not self.backup_before_overwrite or not self.overwrite_existing:
            return None
        if not bpy.data.filepath:
            raise RuntimeError(
                "Save the .blend before using the pre-import backup")
        folder = (self.backup_folder or "").strip() or "//.gnt_backups"
        return (bpy.path.abspath(folder)
                if folder.startswith("//") else folder)

    def cancel_modal(self, context):
        if self._timer:
            context.window_manager.event_timer_remove(self._timer)
        context.window_manager.progress_end()
        context.workspace.status_text_set(None)
        context.window.cursor_modal_restore()

    def _execute_synchronous(self, context):
        """Import the whole package without the modal (headless/CI)."""
        if not self.filepath:
            self.report({'ERROR'}, "No file selected.")
            return {'CANCELLED'}
        self._tracker = ImportErrorTracker()
        try:
            backup_dir = self._resolve_backup_dir()
            result = import_package(
                self.filepath,
                apply_modifiers=self.apply_modifiers,
                overwrite_existing=self.overwrite_existing,
                context=context,
                tracker=self._tracker,
                backup_dir=backup_dir,
            )
        except Exception as e:
            traceback.print_exc()
            self.report({'ERROR'}, f"Read error: {str(e)}")
            return {'CANCELLED'}
        if not result.get("ok"):
            self.report({'ERROR'}, result.get("error", "No data found."))
            return {'CANCELLED'}
        counts = (f"{result['imported']} imported, "
                  f"{result['skipped']} skipped (already exist)")
        if result["embedded_imported"] or result["embedded_skipped"]:
            counts += (f", {result['embedded_imported']} material/world "
                       f"imported, {result['embedded_skipped']} skipped")
        if result["failed"] or result["errors"]:
            self.report({'WARNING'},
                        f"Package import finished - {counts} - "
                        f"{result['errors']} issue(s) (check the console).")
        else:
            self.report({'INFO'},
                        f"Package import finished - {counts}.")
        return {'FINISHED'}

    def execute(self, context):
        if not self._should_run_modal(context):
            return self._execute_synchronous(context)
        self._tracker = ImportErrorTracker()
        reset_coercion_count()

        filepath = self.filepath
        if not os.path.isdir(filepath):
            parent = os.path.dirname(filepath)
            if os.path.isdir(os.path.join(parent, "NodeGroups")):
                filepath = parent
        self.json_cache = {}
        self.group_interface_maps = {}
        mod_data_list = []
        embedded_entries = []
        try:
            self._resolved_backup_dir = self._resolve_backup_dir()
        except Exception as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}

        try:
            self.json_cache, mod_data_list, embedded_entries = \
                load_package_sources(filepath)
        except Exception as e:
            self.report({'ERROR'}, f"Read error: {str(e)}")
            return {'CANCELLED'}

        _report_stale_group_references(self.json_cache, self._tracker)

        # Children first: rebuilding a group renumbers its interface
        # identifiers, so parents must be rebuilt after their children have
        # final interfaces (and their maps recorded) or cross-group links
        # resolve against stale identifiers and get dropped.
        self._group_names = dependency_ordered_names(self.json_cache)
        # Modifiers are only applied when explicitly requested: applying them
        # silently to existing objects with matching names is surprising
        # (e.g. the default Cube matching a stored modifier's object name).
        self._mod_data_list = mod_data_list if self.apply_modifiers else []
        self._embedded_entries = list(embedded_entries)
        self._embedded_total = len(self._embedded_entries)
        self._current_gen = None
        self._current_name = ""
        self._pending_restore = None
        self._groups_done = 0
        self._total_groups = len(self._group_names)
        self._groups_imported = 0
        self._groups_skipped = 0
        self._embedded_imported = 0
        self._embedded_skipped = 0

        if not self._group_names and not mod_data_list and not self._embedded_entries:
            self.report({'ERROR'}, "No data found.")
            return {'CANCELLED'}

        context.window_manager.progress_begin(0, 100)
        context.window_manager.progress_update(0)
        self._start_time = time.perf_counter()
        self._timer = context.window_manager.event_timer_add(0.02, window=context.window)
        context.window.cursor_modal_set('WAIT')

        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def _start_next_group(self, context) -> bool:
        """Begin importing the next pending group. Returns True if started."""
        while self._group_names:
            name = self._group_names.pop(0)
            existing = bpy.data.node_groups.get(name)
            if existing and not self.overwrite_existing:
                self._groups_done += 1
                self._groups_skipped += 1
                continue
            if existing and self._resolved_backup_dir:
                try:
                    backup_group_tree(existing, self._resolved_backup_dir)
                except Exception as exc:
                    self._groups_done += 1
                    self._tracker.record(
                        f"Group '{name}': backup failed: {exc}",
                        level="ERROR")
                    continue
            # Rebuilding an existing group replaces its interface sockets,
            # which breaks links from parent groups: snapshot them first so
            # they can be reconnected by name once the import finishes.
            self._pending_restore = None
            if existing:
                self._pending_restore = (
                    name, SyncManager._save_external_connections(name)
                )
            self._current_gen = _import_node_tree_gen(
                self.json_cache[name], self.json_cache, self.group_interface_maps,
                None, self._tracker, {},
            )
            self._current_name = name
            context.workspace.status_text_set(
                f"Group {self._groups_done + 1}/{self._total_groups}: {name} — 0%"
            )
            return True
        return False

    def _process_modifiers(self, context):
        """Apply modifier tasks in stack order (they are fast)."""
        context.workspace.status_text_set("Importing: modifiers...")
        apply_modifier_tasks(self._mod_data_list, self.group_interface_maps)

    def _process_embedded(self, context):
        """Recreate ONE pending material/world entry per modal tick.

        Processing all owners in one call froze the UI at 99% for a whole
        minute on the real 5.1-splash clone (47 owners, ~1.5 s each): the
        modal must yield between owners so the status text and the
        progress bar keep moving.
        """
        if not self._embedded_entries:
            return
        item = self._embedded_entries.pop(0)
        kind = item["kind"]
        name = item["name"]
        total = max(self._embedded_total, 1)
        done = total - len(self._embedded_entries)
        context.workspace.status_text_set(
            f"Materials/worlds {done}/{total}: {name}")
        try:
            context.window_manager.progress_update(
                98 + min(2, int(2 * done / total)))
        except Exception:
            pass
        from .importer import import_embedded_entry
        coll = (bpy.data.materials if kind == "material"
                else bpy.data.worlds)
        owner = coll.get(name)
        if (owner is not None and getattr(owner, "use_nodes", False)
                and getattr(owner, "node_tree", None) is not None
                and not self.overwrite_existing):
            self._embedded_skipped += 1
            return
        imported_owner = import_embedded_entry(
            item["data"], kind, self.json_cache, context, self._tracker,
            group_interface_maps=self.group_interface_maps)
        if imported_owner is not None:
            self._embedded_imported += 1
        else:
            self._embedded_skipped += 1

    def modal(self, context, event):
        if event.type == 'ESC':
            self.report({'WARNING'}, "Cancelled by user")
            self.cancel_modal(context)
            return {'CANCELLED'}

        if event.type == 'TIMER':
            # All groups done (and no group currently being imported):
            # apply modifiers and finish.
            if self._current_gen is None and not self._group_names:
                if self._embedded_entries:
                    self._process_embedded(context)
                    if self._embedded_entries:
                        return {'RUNNING_MODAL'}
                self._process_modifiers(context)
                elapsed = time.perf_counter() - self._start_time
                counts = (f"{self._groups_imported} imported, "
                          f"{self._groups_skipped} skipped (already exist)")
                if self._embedded_imported or self._embedded_skipped:
                    counts += (f", {self._embedded_imported} material/world "
                               f"imported, {self._embedded_skipped} skipped")
                coercions = coercion_count()
                if coercions:
                    counts += (f", {coercions} value coercion(s) "
                               "(GNT_DEBUG=1 for details)")
                if self._tracker and self._tracker.has_issues:
                    msg = (f"Package import finished in {elapsed:.1f}s - "
                           f"{counts} - {self._tracker.issue_count} issue(s) "
                           "(Check Console).")
                    self.report({'WARNING'}, msg)
                else:
                    msg = f"Package import finished in {elapsed:.1f}s - {counts}."
                    if self._groups_skipped:
                        msg += (" Enable 'Update existing groups' to rebuild "
                                "existing ones in place (or Pull from JSON for "
                                "tracked groups).")
                    self.report({'INFO'}, msg)
                self.cancel_modal(context)
                return {'FINISHED'}

            if self._current_gen is None:
                if not self._start_next_group(context):
                    return {'PASS_THROUGH'}
                # Two-phase tick: return before running the first chunk so
                # the "0%" status of the new group actually paints. A long
                # first chunk (huge group, synchronous dependency imports)
                # would otherwise leave the previous group's text on screen.
                return {'PASS_THROUGH'}

            context.window.cursor_modal_set('WAIT')
            try:
                frac, msg = next(self._current_gen)
                group_pct = int(frac * 100)
                # Monotonic overall progress: groups already done + the
                # current group's fraction. Never resets, so the cursor
                # percentage advances smoothly across the whole import.
                overall_pct = int(((self._groups_done + frac) / max(self._total_groups, 1)) * 100)
                context.window_manager.progress_update(overall_pct)
                context.workspace.status_text_set(
                    f"Group {self._groups_done + 1}/{self._total_groups}: "
                    f"{self._current_name} — {group_pct}% · {overall_pct}% total"
                )
                # The percentage drawn next to the cursor only repaints when
                # the area under it redraws. Force a redraw on every chunk
                # so the number advances even while the mouse is still.
                for _area in context.screen.areas:
                    _area.tag_redraw()
            except StopIteration:
                self._current_gen = None
                self._groups_done += 1
                self._groups_imported += 1
                if self._pending_restore:
                    restore_name, restore_saved = self._pending_restore
                    self._pending_restore = None
                    if restore_name == self._current_name:
                        SyncManager._restore_external_connections(
                            restore_name, restore_saved
                        )
                overall_pct = int((self._groups_done / max(self._total_groups, 1)) * 100)
                context.window_manager.progress_update(overall_pct)
            except Exception as exc:
                # One broken group must not kill the whole import (observed
                # in the wild: the modal died mid-way and left the project
                # half-updated).  Record the failure, restore any pending
                # external links and continue with the next group.
                traceback.print_exc()
                _log.debug(f"[IMPORT ERROR] Group '{self._current_name}': {exc}")
                self._tracker.record(
                    f"Group '{self._current_name}': import failed: {exc}",
                    level="ERROR",
                )
                self._current_gen = None
                self._groups_done += 1
                if self._pending_restore:
                    restore_name, restore_saved = self._pending_restore
                    self._pending_restore = None
                    if restore_name == self._current_name:
                        try:
                            SyncManager._restore_external_connections(
                                restore_name, restore_saved
                            )
                        except Exception:
                            pass
                overall_pct = int((self._groups_done / max(self._total_groups, 1)) * 100)
                context.window_manager.progress_update(overall_pct)

        return {'PASS_THROUGH'}


class GN_PT_AdvancedPanel(bpy.types.Panel):
    """Parent for one-shot tools (package, project health, validation)."""

    bl_label = "Advanced"
    bl_idname = "GN_PT_AdvancedPanel"
    bl_space_type = 'NODE_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'GNToolkit'
    bl_order = 4
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        space = getattr(context, "space_data", None)
        tree = getattr(space, "node_tree", None)
        return is_trackable_tree_type(getattr(tree, "type", ""))

    def draw(self, context):
        self.layout.label(
            text="One-shot tools: package, project health and validation",
            icon='INFO')


class GN_PT_MainPanel(bpy.types.Panel):
    bl_label = "Package"
    bl_idname = "GN_PT_MainPanel"
    bl_space_type = 'NODE_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'GNToolkit'
    bl_parent_id = "GN_PT_AdvancedPanel"
    bl_order = 0
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        layout.label(text="One-shot export/import of the whole project.",
                     icon='INFO')
        layout.label(text="This does not create tracking; use Track for that.")

        row = layout.row(align=True)
        row.operator("gn.export_batch_json", text="Export package...",
                     icon='EXPORT')
        row.operator("gn.import_batch_json", text="Import package/folder...",
                     icon='IMPORT')

        row2 = layout.row(align=True)
        row2.operator("gn.export_active_json", text="Export active group...",
                      icon='FILE_BACKUP')
        row2.operator("gn.sync_import_group_file", text="Import one group...",
                      icon='IMPORT')


classes = (GN_OT_ExportBatchJSON, GN_OT_ExportActiveJSON,
           GN_OT_ImportBatchJSON, GN_PT_AdvancedPanel, GN_PT_MainPanel)
