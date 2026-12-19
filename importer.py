# -*- coding: utf-8 -*-
"""
gn_toolkit.importer — Node-tree reconstruction from JSON.

Contains ``import_node_tree_recursive`` and all the helper functions it
needs (zone creation, dynamic socket mapping, switch item helpers).

Every function receives an ``ImportErrorTracker`` instance instead of
mutating a global counter.
"""

from __future__ import annotations

import logging
import os
import warnings

import bpy

from .codec import unclean_value, _is_vector_type, _is_2d_vector_type, _is_color_type, _is_int_type, _is_bool_type, _is_float_type, _is_string_type, _is_non_scalar_type
from .constants import (
    _VOLATILE_TYPES,
    ZONE_INPUTS,
    ZONE_OUTPUTS,
    SOCKET_TYPE_MAP,
    OPTIONAL_SOCKET_PROPS,
    EXPLICITLY_HANDLED_PROPS,
    INTERFACE_SOCKET_TYPE_REMAP,
    NON_RECREATABLE_FALLBACKS,
    NODE_UID_PROP,
    is_group_node_bl_idname,
    parse_interface_socket_variant,
)
from .error_tracker import ImportErrorTracker
from .file_utils import sanitize_filename, write_json_file
from .modifier_utils import (
    build_identifier_remap,
    remap_modifier_animation,
    restore_modifier_bakes,
    restore_modifier_inputs,
    snapshot_modifier_bakes,
    snapshot_modifier_inputs,
)
from .socket_utils import (
    normalize_socket_type,
    attempt_create_item,
    find_robust_socket,
)
from .serializer import ensure_node_uids, serialize_node_tree
from .hash_utils import node_socket_is_active

_log = logging.getLogger("GNToolkit.importer")

# Sentinel for "no tracker available" — used by low-level helpers that
# may be called outside the main import flow.
_WARN = object()

# GeometryNodeCombineList (Blender 5.3): fallback mapping from the serialized
# socket type to the node's ``data_type`` enum, used only when a dump has no
# ``properties.data_type``.  The enum calls the float type FLOAT while the
# socket type is VALUE; every other list-capable type keeps its name.
_COMBINE_LIST_TYPE_BY_SOCKET: dict[str, str] = {
    "VALUE": "FLOAT",
    "INT": "INT",
    "BOOLEAN": "BOOLEAN",
    "VECTOR": "VECTOR",
    "RGBA": "RGBA",
    "ROTATION": "ROTATION",
    "MATRIX": "MATRIX",
    "STRING": "STRING",
    "MENU": "MENU",
    "OBJECT": "OBJECT",
    "IMAGE": "IMAGE",
    "GEOMETRY": "GEOMETRY",
    "COLLECTION": "COLLECTION",
    "TEXTURE": "TEXTURE",
    "MATERIAL": "MATERIAL",
    "BUNDLE": "BUNDLE",
    "CLOSURE": "CLOSURE",
    "FONT": "FONT",
    "SCENE": "SCENE",
    "TEXT": "TEXT",
    "MASK": "MASK",
    "SOUND": "SOUND",
    "INT_VECTOR": "INT_VECTOR",
}


# ---------------------------------------------------------------------------
# Socket subtype application (Blender 5.1+)
# ---------------------------------------------------------------------------

_SOCKET_SUBTYPE_MAP: dict[str, str] = {
    "NodeSocketFloatAngle": "ANGLE",
    "NodeSocketFloatDistance": "DISTANCE",
    "NodeSocketFloatFactor": "FACTOR",
    "NodeSocketFloatPercentage": "PERCENTAGE",
    "NodeSocketFloatTime": "TIME",
    "NodeSocketFloatTimeAbsolute": "TIME_ABSOLUTE",
    "NodeSocketFloatFrequency": "FREQUENCY",
    "NodeSocketFloatMass": "MASS",
    "NodeSocketFloatPixel": "PIXEL",
    "NodeSocketFloatColorTemperature": "COLOR_TEMPERATURE",
    "NodeSocketFloatWavelength": "WAVELENGTH",
    "NodeSocketFloatTranslation": "TRANSLATION",
    # Int subtypes: Blender 5.1 NodeTreeInterfaceSocketInt only supports
    # NONE and FACTOR.  PERCENTAGE is NOT a valid Int subtype — setting it
    # causes slow C-level warnings for every socket on every import.
    "NodeSocketIntPercentage": None,
    "NodeSocketIntFactor": "FACTOR",
    "NodeSocketIntPixel": "PIXEL",
    "NodeSocketVectorAcceleration": "ACCELERATION",
    "NodeSocketVectorDirection": "DIRECTION",
    "NodeSocketVectorEuler": "EULER",
    "NodeSocketVectorXYZ": "XYZ",
    "NodeSocketVectorTranslation": "TRANSLATION",
    "NodeSocketVectorVelocity": "VELOCITY",
    "NodeSocketStringFilePath": "FILE_PATH",
    # Not settable via subtype on any engine — never attempt
    "NodeSocketFloatUnsigned": None,
    "NodeSocketIntUnsigned": None,
}


def _apply_socket_subtype(interface_item, raw_socket_type: str,
                           i_data: dict, tracker: ImportErrorTracker) -> None:
    """Apply the correct subtype to a remapped interface socket.

    Blender 5.1's interface.new_socket() does not accept subtype sockets
    directly (e.g. NodeSocketFloatAngle).  We create them as the base type
    (NodeSocketFloat) and then set the subtype property.

    Invalid subtypes (e.g. PERCENTAGE on Int sockets) are mapped to None
    in _SOCKET_SUBTYPE_MAP and silently skipped.
    """
    subtype = _SOCKET_SUBTYPE_MAP.get(raw_socket_type)
    if subtype is None:
        variant = parse_interface_socket_variant(raw_socket_type)
        subtype = variant[2] if variant else None
    if subtype is None:
        return

    if not hasattr(interface_item, 'subtype'):
        if hasattr(interface_item, 'subtype_property'):
            try:
                interface_item.subtype_property = subtype
            except (TypeError, AttributeError, ValueError, RuntimeError):
                pass
        return

    # NOTE: do NOT pre-validate against bl_rna.properties['subtype']
    # .enum_items — Blender 5.2 reports only ["DEFAULT"] there even though
    # the full subtype enum is accepted by setattr (the enum is validated
    # per socket type in C).  Pre-validating against it silently dropped
    # every subtype on 5.2.
    try:
        interface_item.subtype = subtype
    except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
        tracker.record(
            f"Could not set subtype '{subtype}' on interface socket "
            f"'{i_data.get('name')}': {exc}", level="DEBUG",
        )


# ---------------------------------------------------------------------------
# Collection helpers
# ---------------------------------------------------------------------------

def _reset_collection(coll, tracker: ImportErrorTracker | None = None) -> None:
    """Clear all items from a Blender collection, handling different API versions.

    Some collections have a ``clear()`` method; others must be removed
    one by one via ``remove()``.
    """
    if coll is None:
        return
    if hasattr(coll, 'clear'):
        try:
            coll.clear()
            return
        except (TypeError, AttributeError, ValueError, RuntimeError):
            pass
    # Fallback: remove items one by one from the end
    while len(coll) > 0:
        try:
            coll.remove(coll[-1])
        except (TypeError, AttributeError, ValueError, RuntimeError):
            if tracker is not None:
                tracker.record(f"Could not clear collection item", level="DEBUG")
            break


def _populate_collection(coll, items_data: list[dict], tracker: ImportErrorTracker) -> None:
    """Populate a collection from serialized item data.

    Each item dict should have at least ``"socket_type"`` and ``"name"``.
    """
    for itm in items_data:
        dt = itm.get("socket_type", "FLOAT")
        s_name = itm.get("name", "Item")
        attempt_create_item(coll, dt, s_name)


# ---------------------------------------------------------------------------
# Dynamic socket mapping
# ---------------------------------------------------------------------------

def map_dynamic_sockets(old_data, new_node, remap_dict, node_key):
    """Map old socket identifiers to new ones by sequential name+type match.

    This is the definitive solution for ID collisions on volatile nodes:
    once a node is fully constructed, we match by name and type rather
    than by recycled identifiers.
    """
    if not old_data or not new_node:
        return

    used_in = set()
    remap_dict.setdefault(node_key + "_IN", {})
    for old_s in old_data.get("inputs", []):
        for i, new_s in enumerate(new_node.inputs):
            if i not in used_in and new_s.name == old_s.get("name") and new_s.type == old_s.get("type", new_s.type):
                remap_dict[node_key + "_IN"][old_s["identifier"]] = new_s.identifier
                used_in.add(i)
                break

    used_out = set()
    remap_dict.setdefault(node_key + "_OUT", {})
    for old_s in old_data.get("outputs", []):
        for i, new_s in enumerate(new_node.outputs):
            if i not in used_out and new_s.name == old_s.get("name") and new_s.type == old_s.get("type", new_s.type):
                remap_dict[node_key + "_OUT"][old_s["identifier"]] = new_s.identifier
                used_out.add(i)
                break


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Switch / menu item helpers
# ---------------------------------------------------------------------------

def ensure_switch_items(node, target_count, switch_type, tracker: ImportErrorTracker):
    """Ensure that *node* has at least *target_count* items for the given switch type."""
    if switch_type == 'index' and hasattr(node, "index_switch_items"):
        coll = node.index_switch_items
        while len(coll) < target_count:
            try:
                coll.new()
            except Exception as e:
                tracker.record(f"Index Switch item creation failed: {e}", level="WARN")
                break
        return

    if switch_type == 'menu' and hasattr(node, 'enum_items'):
        coll = node.enum_items
        while len(coll) < target_count:
            try:
                coll.new(name=f"Item_{len(coll)}")
            except Exception as e:
                tracker.record(f"Menu Switch item creation failed: {e}", level="WARN")
                break
        return


# ---------------------------------------------------------------------------
# Step 1 helper: Interface reconstruction
# ---------------------------------------------------------------------------

def _rebuild_interface(ng, data: dict, interface_map: dict, tracker: ImportErrorTracker) -> None:
    """Reconstruct the node-tree interface from serialized data.

    Handles both the modern ``interface`` API and the legacy
    ``inputs``/``outputs`` path.
    """
    use_interface_api = hasattr(ng, 'interface')

    if "interface_items" in data and use_interface_api:
        panel_map = {}
        legacy_enums = {
            inp['identifier']: inp.get('enum_items')
            for inp in data.get('inputs', [])
            if inp.get('socket_type') == 'NodeSocketMenu'
        }
        # Rebuilt from scratch on every import: names of sockets that had
        # to be recreated as a different (base) type.
        try:
            if "gnt_degraded_sockets" in ng.keys():
                del ng["gnt_degraded_sockets"]
        except Exception:
            pass

        for i_data in data["interface_items"]:
            item_type = i_data.get("item_type")
            new_item = None
            try:
                if item_type == 'PANEL':
                    new_item = ng.interface.new_panel(i_data["name"])
                    parent_name = i_data.get("parent", "") or ""
                    parent_item = panel_map.get(parent_name) if parent_name else None
                    if parent_item is not None:
                        try:
                            ng.interface.move_to_parent(
                                new_item, parent_item,
                                len(parent_item.interface_items))
                        except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                            tracker.record(
                                f"Could not nest interface panel '{i_data['name']}' "
                                f"inside '{parent_name}': {exc}",
                                level="WARN",
                            )
                    panel_map[i_data["name"]] = new_item
                elif item_type == 'SOCKET':
                    raw_socket_type = i_data.get("bl_socket_idname", i_data.get("socket_type", "NodeSocketFloat"))
                    force_dimensions = None
                    variant = parse_interface_socket_variant(raw_socket_type)
                    fallback = NON_RECREATABLE_FALLBACKS.get(raw_socket_type)

                    if fallback is not None:
                        # Exists as a class but the Python API cannot build
                        # it (no subtype enum value / no dimensions / the
                        # bl_socket_idname recast crashes Blender): create
                        # the base type and warn below.
                        creation_type = fallback
                    elif variant is not None:
                        # 5.x variants (NodeSocketVectorFactor2D,
                        # NodeSocketFloatAngle, ...): new_socket() accepts
                        # only the base type; dimensions and subtype are
                        # applied right after creation.
                        creation_type, force_dimensions, _variant_subtype = variant
                    else:
                        creation_type = INTERFACE_SOCKET_TYPE_REMAP.get(raw_socket_type, raw_socket_type)

                    kwargs = {
                        "name": i_data.get("name", "Socket"),
                        "in_out": i_data.get("in_out", "INPUT"),
                        "socket_type": creation_type,
                    }

                    parent_item = panel_map.get(i_data.get("parent", ""))
                    if parent_item:
                        try:
                            kwargs["parent"] = parent_item
                            new_item = ng.interface.new_socket(**kwargs)
                        except TypeError:
                            del kwargs["parent"]
                            new_item = ng.interface.new_socket(**kwargs)
                            try:
                                new_item.parent = parent_item
                            except (TypeError, AttributeError, ValueError, RuntimeError):
                                pass
                    else:
                        new_item = ng.interface.new_socket(**kwargs)

                    if new_item and force_dimensions is not None and hasattr(new_item, 'dimensions'):
                        try:
                            new_item.dimensions = force_dimensions
                        except (TypeError, AttributeError, ValueError, RuntimeError):
                            tracker.record(
                                f"Could not set dimensions={force_dimensions} on interface socket "
                                f"'{i_data.get('name')}'", level="DEBUG",
                            )

                    # Apply subtype for remapped float/int/vector sockets
                    if (new_item and fallback is None and raw_socket_type != creation_type
                            and (raw_socket_type in INTERFACE_SOCKET_TYPE_REMAP
                                 or variant is not None)):
                        _apply_socket_subtype(new_item, raw_socket_type, i_data, tracker)

                    interface_map[i_data.get("identifier", "")] = new_item.identifier

                    # Post-creation type verification: Blender may silently
                    # create a socket with a different type than requested.
                    # Any mismatch means the socket is degraded (its saved
                    # default value and the links using it cannot be
                    # restored), so it must be VISIBLE in the report — never
                    # silent (the NodeSocketVectorFactor2D bug).
                    if new_item and hasattr(new_item, 'bl_socket_idname'):
                        actual_type = new_item.bl_socket_idname
                        if actual_type != raw_socket_type:
                            tracker.record(
                                f"Interface socket '{i_data.get('name')}': "
                                f"'{raw_socket_type}' cannot be recreated by this Blender "
                                f"version — created as '{actual_type}'. Its saved default "
                                f"value and any links using it will not be restored.",
                                level="WARN",
                            )
                            # Remember the requested name so re-exports
                            # keep it instead of silently downgrading the
                            # JSON to the fallback type.
                            try:
                                if ng.get("gnt_degraded_sockets") is None:
                                    ng["gnt_degraded_sockets"] = {}
                                ng["gnt_degraded_sockets"][new_item.identifier] = raw_socket_type
                            except Exception:
                                pass
            except Exception as e:
                tracker.record(f"Failed to create interface item '{i_data.get('name')}': {e}")

            if new_item:
                _apply_interface_item_properties(new_item, i_data, item_type, legacy_enums, tracker)

                # After applying properties (especially enum_items on Menu
                # sockets), Blender may have triggered an interface rebuild
                # that changed the socket's identifier.  Re-read the actual
                # identifier and update the interface_map if necessary.
                if item_type == 'SOCKET':
                    actual_id = getattr(new_item, 'identifier', None)
                    old_id = i_data.get("identifier", "")
                    if actual_id and old_id and actual_id != interface_map.get(old_id):
                        interface_map[old_id] = actual_id

    else:
        # Fallback legacy
        for item_data in data.get("inputs", []):
            old_id = item_data['identifier']
            new_sock = None
            try:
                if use_interface_api:
                    new_sock = ng.interface.new_socket(
                        name=item_data['name'],
                        in_out='INPUT',
                        socket_type=item_data.get('bl_idname', item_data['socket_type']),
                    )
                else:
                    new_sock = ng.inputs.new(item_data['type'], item_data['name'])
            except Exception as e:
                tracker.record(f"Failed legacy input socket '{item_data['name']}': {e}")
            if new_sock:
                interface_map[old_id] = new_sock.identifier

        for item_data in data.get("outputs", []):
            old_id = item_data['identifier']
            new_sock = None
            try:
                if use_interface_api:
                    new_sock = ng.interface.new_socket(
                        name=item_data['name'],
                        in_out='OUTPUT',
                        socket_type=item_data.get('bl_idname', item_data['socket_type']),
                    )
                else:
                    new_sock = ng.outputs.new(item_data['type'], item_data['name'])
            except Exception as e:
                tracker.record(f"Failed legacy output socket '{item_data['name']}': {e}")
            if new_sock:
                interface_map[old_id] = new_sock.identifier


def _apply_interface_item_properties(new_item, i_data: dict, item_type: str,
                                     legacy_enums: dict, tracker: ImportErrorTracker) -> None:
    """Apply properties and default values to a newly created interface item."""
    # For Menu sockets, create enum_items FIRST, then set default_value.
    # The order is critical: Blender rejects default_value if enum_items
    # is empty, and enum_items may be cleared by interface updates.
    menu_default = None
    if item_type == 'SOCKET' and i_data.get("socket_type") == 'NodeSocketMenu':
        items_source = i_data.get("enum_items")
        if not items_source:
            items_source = legacy_enums.get(i_data.get("identifier"))

        props = i_data.get("properties", {})
        menu_default = props.get("default_value")
        if menu_default is None:
            menu_default = i_data.get("default_value")

        if items_source and hasattr(new_item, 'enum_items'):
            _reset_collection(new_item.enum_items, tracker)
            for ei in items_source:
                try:
                    item_id = ei.get("identifier")
                    if not item_id:
                        item_id = ei.get("name")
                    new_item.enum_items.new(
                        name=ei.get("name", "Item"),
                        identifier=item_id,
                        description=ei.get("description", ""),
                    )
                except Exception as e:
                    tracker.record(f"Creando enum item: {e}")

            # Now that enum_items exist, try to set default_value
            # Skip empty-string defaults — they are not valid enum items.
            if menu_default is not None and hasattr(new_item, 'default_value') and str(menu_default) != "":
                try:
                    setattr(new_item, 'default_value', str(menu_default))
                except Exception as menu_exc:
                    # Blender may have cleared enum_items during interface
                    # rebuild — this is a known timing issue.  We'll retry
                    # in _post_sync_interface.
                    tracker.record(
                        f"Interface menu '{i_data.get('name')}' initial set failed: {menu_exc} "
                        f"(enum_items={[e.identifier for e in new_item.enum_items]})",
                        level="DEBUG",
                    )

            # After enum_items are populated, set menu_expanded on Menu
            # sockets.  This property controls whether the menu is shown
            # expanded in the modifier UI and must be set AFTER enum_items
            # exist for Blender to accept it.
            menu_expanded = props.get("menu_expanded")
            if menu_expanded is not None and hasattr(new_item, 'menu_expanded'):
                try:
                    setattr(new_item, 'menu_expanded', menu_expanded)
                except Exception:
                    pass

            # Also set the 'optional' toggle on Menu sockets after enum_items
            optional = props.get("optional")
            if optional is not None and hasattr(new_item, 'optional'):
                try:
                    setattr(new_item, 'optional', optional)
                except Exception:
                    pass

        elif menu_default is not None and hasattr(new_item, 'default_value'):
            # No enum_items data — default_value cannot be set until
            # enum_items exist.  _post_sync_interface will retry after
            # wiring, when Blender populates enum_items from internal
            # connections.  Skip silently to reduce noise.
            pass

    props = i_data.get("properties", {})
    if "subtype" in props and hasattr(new_item, 'subtype'):
        try:
            sub_val = props["subtype"]
            # Skip empty strings and 'NONE' — 'NONE' is the default for all
            # socket types and setting it explicitly on Int sockets causes
            # Blender 5.1 RNA warnings (value 13 / PERCENTAGE mismatch).
            if sub_val and sub_val != 'NONE':
                setattr(new_item, 'subtype', sub_val)
        except Exception:
            tracker.record(f"Could not set subtype on '{i_data.get('name')}'", level="DEBUG")

    # A dimension edited on a BASE socket class (plain NodeSocketVector set
    # to 2) is serialized explicitly; encoded variants carry it in the class
    # name and are built from the remap path instead.  Set before
    # default_value (set last) so the default keeps its 3-component storage.
    dims_val = props.get("dimensions")
    if dims_val is not None and hasattr(new_item, 'dimensions'):
        try:
            setattr(new_item, 'dimensions', int(dims_val))
        except Exception:
            tracker.record(f"Could not set dimensions on '{i_data.get('name')}'", level="DEBUG")

    for p_name in OPTIONAL_SOCKET_PROPS:
        # 'subtype' is handled explicitly above with empty-string guard;
        # skip it here to avoid overwriting the guarded assignment.
        if p_name == 'subtype':
            continue
        # menu_expanded and optional are handled explicitly above for Menu
        # sockets (they must be set after enum_items exist).  Skip them here
        # to avoid overwriting with a potentially stale value, but only for
        # Menu sockets.  For other socket types, let the loop set them.
        # optional_label has no enum_items dependency and is applied here
        # for every socket type (Menu sockets included).
        if p_name in ('menu_expanded', 'optional'):
            if i_data.get("socket_type") == 'NodeSocketMenu':
                continue
        if p_name in props and hasattr(new_item, p_name):
            try:
                setattr(new_item, p_name, props[p_name])
            except Exception:
                tracker.record(
                    f"Could not set {p_name} on '{i_data.get('name')}'", level="DEBUG",
                )

    for p_name, p_val in props.items():
        if p_name in EXPLICITLY_HANDLED_PROPS:
            continue
        try:
            ctx = f"Interface item '{i_data.get('name')}' property '{p_name}'"
            setattr(new_item, p_name, unclean_value(p_val, i_data.get("socket_type", "VALUE"), context=ctx))
        except Exception:
            tracker.record(
                f"Could not set property '{p_name}' on interface item '{i_data.get('name')}'",
                level="DEBUG",
            )

    # default_value MUST be set LAST, after all other properties.
    # Setting properties like subtype, default_input, min_value, max_value
    # can cause Blender to reset default_value back to the Blender default
    # (e.g. 0 for int sockets).  By setting default_value after everything
    # else, we ensure the serialized value takes precedence.
    default_val = props.get("default_value")
    if default_val is None:
        default_val = i_data.get("default_value")

    if default_val is not None and hasattr(new_item, 'default_value'):
        try:
            if i_data.get("socket_type", "") == 'NodeSocketMenu':
                if default_val == "":
                    # Empty string is not a valid menu default_value — skip
                    pass
                else:
                    new_item.default_value = str(default_val)
            else:
                type_hint = i_data.get("bl_socket_idname") or i_data.get("socket_type") or "VALUE"
                ctx = f"Interface item '{i_data.get('name')}' default_value"
                result = unclean_value(default_val, type_hint, context=ctx)
                # Interface item default_value ALWAYS requires 3-component
                # vectors, even for 2D sockets (NodeSocketVector2D).
                if (_is_vector_type(type_hint)
                        and isinstance(result, (list, tuple))
                        and len(result) == 2):
                    result = list(result) + [0.0]
                try:
                    new_item.default_value = result
                except (TypeError, AttributeError, ValueError, RuntimeError) as vec_exc:
                    # Some 2D interface sockets genuinely require 2 components.
                    # If 3-component assignment failed with "2 items" message,
                    # retry with just the first 2 components.
                    if (_is_vector_type(type_hint)
                            and isinstance(result, (list, tuple))
                            and len(result) == 3
                            and "2 items" in str(vec_exc)):
                        new_item.default_value = result[:2]
                    else:
                        raise
        except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
            # For Menu sockets: the primary handler already tried and
            # _post_sync_interface will retry — skip secondary coercion
            # to avoid duplicate error messages.
            if i_data.get("socket_type", "") == 'NodeSocketMenu':
                # Silently skip — will be retried in post-sync
                pass
                return
            # Try secondary coercion based on the interface item's socket type
            socket_type = i_data.get("bl_socket_idname") or i_data.get("socket_type") or "VALUE"
            coerced = _coerce_interface_value(default_val, socket_type)
            if coerced is not _SKIP:
                try:
                    new_item.default_value = coerced
                except (TypeError, AttributeError, ValueError, RuntimeError) as exc2:
                    tracker.record(
                        f"Interface item '{i_data.get('name')}' could not set default_value "
                        f"(primary: {exc}; secondary: {exc2})",
                        level="DEBUG",
                    )
                    _log.debug(f"[DEFAULT_VALUE] Interface item '{i_data.get('name')}' "
                          f"kept Blender default (assignment failed: {exc2})")
            else:
                tracker.record(
                    f"Interface item '{i_data.get('name')}' could not set default_value ({exc})",
                    level="DEBUG",
                )

    # Writing default_value clamps an out-of-range max up to min (observed
    # 5.1/5.2: min=0 with the max=-FLT_MAX "unset" sentinel becomes max=0),
    # so the serialized range props are re-asserted after the write.
    _repair_interface_range(new_item, props, tracker)


# ---------------------------------------------------------------------------
# Step 1 helper: Zone output items
# ---------------------------------------------------------------------------

def _populate_zone_output_items(node, node_data: dict, tracker: ImportErrorTracker) -> None:
    """Recreate the dynamic items of a zone OUTPUT node.

    Zone pairs are established later with ``pair_with_output()``; the
    output's items must exist BEFORE the pairing so the input node's
    sockets are complete right after it.
    """
    node_type = node_data.get("type")
    items_data = node_data.get("zone_items", [])

    if node_type == "GeometryNodeRepeatOutput":
        coll = getattr(node, "repeat_items", None)
        if coll is not None and isinstance(items_data, list):
            _reset_collection(coll, tracker)
            _populate_collection(coll, items_data, tracker)
    elif node_type == "GeometryNodeSimulationOutput":
        coll = getattr(node, "state_items",
                       getattr(node, "simulation_items", None))
        if coll is not None and isinstance(items_data, list):
            _reset_collection(coll, tracker)
            _populate_collection(coll, items_data, tracker)
    elif node_type == "GeometryNodeForeachGeometryElementOutput":
        for prop_name in ("main_items", "generation_items", "input_items"):
            coll = getattr(node, prop_name, None)
            saved_list = items_data.get(prop_name, []) if isinstance(items_data, dict) else []
            if coll is not None:
                _reset_collection(coll, tracker)
                _populate_collection(coll, saved_list, tracker)
    elif node_type == "NodeClosureOutput":
        for prop_name in ("input_items", "output_items"):
            coll = getattr(node, prop_name, None)
            saved_list = items_data.get(prop_name, []) if isinstance(items_data, dict) else []
            if coll is not None:
                _reset_collection(coll, tracker)
                _populate_collection(coll, saved_list, tracker)


# ---------------------------------------------------------------------------
# Step 1 helper: MenuSwitch item identifiers
# ---------------------------------------------------------------------------

def _rebuild_menu_switch_items(node, menu_names: list, target_ids: list,
                               tracker: ImportErrorTracker) -> None:
    """Recreate MenuSwitch items with the serialized ``Item_*`` identifiers.

    A fresh MenuSwitch node carries two default items (Item_0, Item_1) and
    ``enum_items.new()`` continues a per-node monotonic counter (Item_2,
    ...) even after a ``clear()``; identifiers cannot be assigned through
    RNA in 5.x.  Modifier menu values are matched against these identifier
    suffixes, so rebuilding with different suffixes makes every serialized
    selection resolve to nothing.  The desired suffixes are reproduced by
    growing the collection up to the highest wanted one and removing the
    unwanted items (removing does not renumber the survivors).
    """
    want = sorted(set(target_ids))
    if not want or len(want) != len(menu_names):
        want = list(range(len(menu_names)))
    coll = node.enum_items

    def ids():
        return [
            int(s.identifier[5:])
            for s in node.inputs
            if getattr(s, 'identifier', '').startswith('Item_')
            and s.identifier[5:].isdigit()
        ]

    try:
        for _ in range(128):
            cur = ids()
            if cur and max(cur) >= want[-1]:
                break
            coll.new(name="Item")
        cur = ids()
        for i in range(len(cur) - 1, -1, -1):
            if cur[i] not in want:
                coll.remove(coll[i])
        for i, name_val in enumerate(menu_names):
            coll[i].name = name_val
        if ids() != want:
            tracker.record(
                f"MenuSwitch '{node.name}': item identifiers {ids()} do not "
                f"match the serialized {want}; menu values select by suffix "
                f"and may not resolve",
                level="DEBUG",
            )
    except (TypeError, AttributeError, ValueError, RuntimeError,
            IndexError) as exc:
        tracker.record(
            f"MenuSwitch '{node.name}': could not rebuild enum items: {exc}",
            level="DEBUG",
        )


# ---------------------------------------------------------------------------
# Step 1 helper: Embedded struct properties (ColorRamp, CurveMapping, ...)
# ---------------------------------------------------------------------------

def _restore_struct_prop(node, prop_name: str, data: dict, tracker) -> None:
    """Restore an embedded read-only struct property from its serialized
    dump (see ``serializer.serialize_struct_value``)."""

    try:
        target = getattr(node, prop_name)
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return
    struct_name = data.get("__struct__", "")
    try:
        if struct_name == "ColorRamp":
            _apply_scalar_props(target, data, skip=("elements",))
            _restore_color_ramp_elements(target, data.get("elements", []))
        elif struct_name == "CurveMapping":
            _apply_scalar_props(target, data, skip=("curves",))
            _restore_curve_mapping_curves(target, data.get("curves", []))
        elif struct_name == "ImageUser":
            _apply_scalar_props(target, data, skip=("frame_current",))
        else:
            # Unknown struct: restore plain scalars, best effort.
            _apply_scalar_props(target, data)
            tracker.record(
                f"Node '{node.name}': struct '{struct_name}' on "
                f"'{prop_name}' restored best-effort (no dedicated writer)",
                level="DEBUG")
    except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
        tracker.record(
            f"Node '{node.name}': could not restore struct "
            f"'{struct_name}' on '{prop_name}': {exc}", level="DEBUG")


def _restore_missing_ref_placeholder(node, prop_name, prop_val, tracker) -> None:
    """Create a named placeholder for an unresolved Image/Text/Object ref.

    Datablocks are environment, not versioned: references travel by NAME.
    When the target file lacks the datablock, Blender's own append would
    still leave a placeholder carrying the name; doing the same keeps the
    reference round-tripping (and the canonical hash stable) instead of
    silently dereferencing the node to None — the real 5.1-splash clone
    case (image/object refs read as changed forever otherwise).  Only the
    reference survives; the datablock's content is NOT restored.
    """
    if not isinstance(prop_val, dict):
        return
    kind = prop_val.get("type")
    name = prop_val.get("name")
    if kind not in ("Image", "Text", "Object", "Collection", "Material") \
            or not name:
        return
    if getattr(node, prop_name, None) is not None:
        return
    collections = {
        "Image": bpy.data.images,
        "Text": bpy.data.texts,
        "Object": bpy.data.objects,
        "Collection": bpy.data.collections,
        "Material": bpy.data.materials,
    }
    placeholder = collections[kind].get(name)
    if placeholder is None:
        try:
            if kind == "Image":
                placeholder = bpy.data.images.new(name, 1, 1)
            elif kind == "Text":
                placeholder = bpy.data.texts.new(name)
            elif kind == "Object":
                placeholder = bpy.data.objects.new(name, None)
                bpy.context.scene.collection.objects.link(placeholder)
            else:
                placeholder = collections[kind].new(name)
        except Exception as exc:
            tracker.record(
                f"Could not create placeholder {kind} '{name}': {exc}",
                level="DEBUG")
            return
        tracker.record(
            f"{kind} '{name}' did not exist — created as a placeholder so "
            f"the node reference survives (the {kind.lower()} content is "
            f"not versioned)", level="NOTICE")
    try:
        setattr(node, prop_name, placeholder)
    except (TypeError, AttributeError, ValueError, RuntimeError):
        pass


def _apply_custom_properties(target, props, ctx: str, tracker) -> None:
    """Restore serialized custom (ID) properties on a node or tree.

    Values are plain JSON (int/float/str/bool/list/dict); Blender converts
    lists/dicts to IDPropertyArray/Group.  The add-on's own gnt_* keys are
    skipped defensively (the serializer never writes them).
    """
    if not isinstance(props, dict):
        return
    for key, val in props.items():
        if str(key).startswith("gnt_") or val is None:
            continue
        try:
            target[key] = val
        except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
            tracker.record(f"{ctx}: could not set custom property '{key}': {exc}",
                           level="DEBUG")


def _repair_interface_range(item, props: dict, tracker) -> None:
    """Re-assert serialized min_value/max_value after a default_value write.

    Writing default_value clamps an out-of-range max up to min (observed
    on 5.1/5.2: min=0 with the max=-FLT_MAX "unset" sentinel becomes
    max=0), so the serialized range props are re-asserted after any
    default_value write; the default itself survives the re-assert
    (probed on float/int/vector sockets).
    """
    for p_name in ("min_value", "max_value"):
        want = props.get(p_name)
        if want is None or not hasattr(item, p_name):
            continue
        try:
            if getattr(item, p_name) != want:
                setattr(item, p_name, want)
        except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
            tracker.record(
                f"Interface item '{getattr(item, 'name', '?')}': could not "
                f"repair {p_name} after default_value ({exc})", level="DEBUG")


def _apply_scalar_props(target, data: dict, skip: tuple = ()) -> None:
    """setattr every plain scalar of a struct dump (enums, floats, bools).

    Keys the target does not expose (e.g. an older dump restored on a
    newer Blender) are skipped.
    """
    for key, val in data.items():
        if key == "__struct__" or key in skip or isinstance(val, (dict, list)):
            continue
        try:
            setattr(target, key, val)
        except (AttributeError, TypeError, ValueError, RuntimeError):
            pass


def _restore_color_ramp_elements(ramp, elements: list) -> None:
    """Rebuild a ColorRamp's elements from the serialized dump."""
    if not elements:
        return
    elems = ramp.elements
    while len(elems) > len(elements):
        elems.remove(elems[-1])
    while len(elems) < len(elements):
        elems.new(0.0)
    for element, elem_data in zip(elems, elements):
        for key, val in elem_data.items():
            if key == "__struct__":
                continue
            try:
                setattr(element, key, val)
            except (AttributeError, TypeError, ValueError, RuntimeError):
                pass


def _restore_curve_mapping_curves(mapping, curves: list) -> None:
    """Rebuild a CurveMapping's curves/points from the serialized dump."""
    for curve_index, curve_data in enumerate(curves):
        if curve_index >= len(mapping.curves):
            break
        curve = mapping.curves[curve_index]
        if isinstance(curve_data, dict):
            points = curve_data.get("points", [])
            _apply_scalar_props(curve, curve_data, skip=("points",))
        else:
            points = curve_data
        pts = curve.points
        while len(pts) > len(points):
            pts.remove(pts[-1])
        while len(pts) < len(points):
            pts.new(0.0, 0.0)
        for point, point_data in zip(pts, points):
            for key, val in point_data.items():
                if key in ("__struct__", "select"):
                    continue
                try:
                    setattr(point, key, val)
                except (AttributeError, TypeError, ValueError, RuntimeError):
                    pass


# ---------------------------------------------------------------------------
# Step 1 helper: Node-specific configuration
# ---------------------------------------------------------------------------

def _configure_special_node(new_node, node_data: dict, node_type: str,
                            zone_socket_remap: dict, tracker: ImportErrorTracker) -> None:
    """Apply type-specific configuration (dynamic items, enum rebuilds, etc.)."""

    if node_type == "GeometryNodeIndexSwitch":
        expected_inputs = len(
            [i for i in node_data.get("inputs", []) if i.get('identifier') not in ('Index', '__extend__')]
        )
        if expected_inputs > 2:
            ensure_switch_items(new_node, expected_inputs, 'index', tracker)
        map_dynamic_sockets(node_data, new_node, zone_socket_remap, new_node.name)

    elif node_type == "GeometryNodeMenuSwitch":
        if hasattr(new_node, 'enum_items'):
            # Recreate the items in the SERIALIZED SOCKET order (Item_*) so
            # the item names and their value sockets keep their positions;
            # menu_items_data is only a fallback (its order can differ from
            # the sockets, which shuffled item names/values on rebuild).
            menu_names = [
                inp["name"]
                for inp in node_data.get("inputs", [])
                if inp.get("identifier", "").startswith("Item_")
            ]
            if not menu_names and node_data.get("menu_items_data"):
                menu_names = [m["name"] for m in node_data["menu_items_data"]]

            if menu_names:
                menu_ids = [
                    int(inp["identifier"][5:])
                    for inp in node_data.get("inputs", [])
                    if inp.get("identifier", "").startswith("Item_")
                    and inp["identifier"][5:].isdigit()
                ]
                _rebuild_menu_switch_items(new_node, menu_names, menu_ids,
                                           tracker)
        map_dynamic_sockets(node_data, new_node, zone_socket_remap, new_node.name)

    elif node_type == "GeometryNodeCaptureAttribute":
        capture_data = node_data.get("capture_items_data", [])
        if hasattr(new_node, 'capture_items'):
            _reset_collection(new_node.capture_items, tracker)
            for itm in capture_data:
                dt = itm.get("data_type", "FLOAT")
                nm = itm.get("name", "Attribute")
                attempt_create_item(new_node.capture_items, dt, nm)
            map_dynamic_sockets(node_data, new_node, zone_socket_remap, new_node.name)
        elif capture_data:
            try:
                new_node.data_type = capture_data[0].get("data_type", "FLOAT")
            except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                tracker.record(
                    f"CaptureAttribute '{new_node.name}': could not set data_type: {exc}", level="DEBUG",
                )

    elif node_type == "GeometryNodeFieldToGrid":
        # 5.2 node: the field sockets are dynamic grid items (Field_N in
        # the serialized inputs).  Recreate them (name + socket type)
        # before defaults and links; the outputs (Grid_N) follow.
        coll = getattr(new_node, "grid_items", None)
        items = [inp for inp in node_data.get("inputs", [])
                 if str(inp.get("identifier", "")).startswith("Field_")]
        if coll is not None and items:
            _reset_collection(coll, tracker)
            for inp in items:
                raw_type = (inp.get("bl_idname") or inp.get("socket_type")
                            or inp.get("type") or "FLOAT")
                attempt_create_item(coll, raw_type, inp.get("name", "Density"))
            map_dynamic_sockets(node_data, new_node, zone_socket_remap,
                                new_node.name)

    elif node_type == "FunctionNodeFormatString":
        # 5.2 node: the placeholder sockets are dynamic items.  The JSON
        # carries them as Item_N inputs; recreate the items (name + type)
        # before defaults and links so their sockets exist.
        coll = getattr(new_node, "format_items", None)
        items = [inp for inp in node_data.get("inputs", [])
                 if str(inp.get("identifier", "")).startswith("Item_")]
        if coll is not None and items:
            _reset_collection(coll, tracker)
            for inp in items:
                raw_type = (inp.get("bl_idname") or inp.get("socket_type")
                            or inp.get("type") or "FLOAT")
                attempt_create_item(coll, raw_type, inp.get("name", "Value"))
            map_dynamic_sockets(node_data, new_node, zone_socket_remap,
                                new_node.name)

    elif node_type == "GeometryNodeCombineList":
        # 5.3 node: the "Item_N" input sockets are generated from the
        # combine_list_items collection and their socket type is driven by
        # node.data_type.  The identifiers are NOT compacted when an item
        # is removed (the 627-group SP 0.11.0 export carries Item_0 and
        # Item_4 on the same node), so the ids are volatile: recreate the
        # items (data type first) and map the serialized ids by name/type
        # before defaults and links are applied.
        coll = getattr(new_node, "combine_list_items", None)
        items = [inp for inp in node_data.get("inputs", [])
                 if str(inp.get("identifier", "")).startswith("Item_")]
        if coll is not None and items:
            data_type = (node_data.get("properties") or {}).get("data_type")
            if data_type is None:
                data_type = _COMBINE_LIST_TYPE_BY_SOCKET.get(items[0].get("type"))
            if data_type is not None and hasattr(new_node, "data_type"):
                try:
                    new_node.data_type = data_type
                except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                    tracker.record(
                        f"Combine List '{new_node.name}': could not set "
                        f"data_type '{data_type}': {exc}", level="DEBUG",
                    )
            _reset_collection(coll, tracker)
            for _inp in items:
                try:
                    coll.new()
                except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                    tracker.record(
                        f"Combine List '{new_node.name}': could not create "
                        f"item socket '{_inp.get('name')}': {exc}", level="DEBUG",
                    )
                    break
            map_dynamic_sockets(node_data, new_node, zone_socket_remap,
                                new_node.name)

    elif node_type == "GeometryNodeBake":
        bake_data = node_data.get("bake_items_data")
        coll = getattr(new_node, "bake_items", None)
        if coll is not None and bake_data:
            _reset_collection(coll, tracker)
            for itm in bake_data:
                if not isinstance(itm, dict):
                    continue
                socket_type = itm.get("socket_type", "FLOAT")
                name = itm.get("name", "Value")
                try:
                    item = coll.new(socket_type, name)
                except (TypeError, ValueError, RuntimeError) as exc:
                    tracker.record(
                        f"Bake '{new_node.name}': could not add item "
                        f"'{name}': {exc}", level="DEBUG")
                    continue
                try:
                    item.is_attribute = bool(itm.get("is_attribute", False))
                except (TypeError, AttributeError, ValueError, RuntimeError):
                    pass
                try:
                    item.attribute_domain = itm.get("attribute_domain",
                                                    "POINT")
                except (TypeError, AttributeError, ValueError, RuntimeError):
                    pass

    elif node_type in ("GeometryNodeFieldToList", "GeometryNodeClosureToList"):
        # 5.2 list nodes: the output socket is named after the active
        # list item, so the item set (name + socket type) must be
        # recreated before links are wired.
        items_data = node_data.get("list_items_data")
        if items_data and hasattr(new_node, 'list_items'):
            _reset_collection(new_node.list_items, tracker)
            for itm in items_data:
                dt = itm.get("socket_type", "FLOAT")
                nm = itm.get("name", "Value")
                attempt_create_item(new_node.list_items, dt, nm)
            active_index = node_data.get("properties", {}).get("active_index", 0)
            try:
                new_node.active_index = int(active_index or 0)
            except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                tracker.record(
                    f"{node_type} '{new_node.name}': could not set active_index: {exc}",
                    level="DEBUG",
                )
        map_dynamic_sockets(node_data, new_node, zone_socket_remap, new_node.name)

    elif node_type == "NodeEvaluateClosure":
        for prop_name in ["input_items", "output_items"]:
            coll = getattr(new_node, prop_name, None)
            saved_list = node_data.get("zone_items", {}).get(prop_name, [])
            if coll is not None:
                _reset_collection(coll, tracker)
                _populate_collection(coll, saved_list, tracker)
        map_dynamic_sockets(node_data, new_node, zone_socket_remap, new_node.name)

    elif node_type in ("NodeCombineBundle", "NodeSeparateBundle", "GeometryNodeViewer"):
        coll = None
        for prop_name in ['bundle_items', 'viewer_items', 'items']:
            if hasattr(new_node, prop_name):
                temp_coll = getattr(new_node, prop_name)
                if not callable(temp_coll):
                    coll = temp_coll
                    break

        if coll is None:
            coll = (
                new_node.inputs
                if node_type in ("NodeCombineBundle", "GeometryNodeViewer")
                else new_node.outputs
            )

        if coll is not None:
            is_native_io = coll == new_node.inputs or coll == new_node.outputs
            if not is_native_io:
                _reset_collection(coll, tracker)

            source_list = (
                node_data.get("inputs", [])
                if node_type in ("NodeCombineBundle", "GeometryNodeViewer")
                else node_data.get("outputs", [])
            )
            for sock_data in source_list:
                sid = sock_data.get("identifier", "")
                nm = sock_data.get("name", "Item")

                if sid in ("__extend__", "Bundle"):
                    continue
                if sid == "Geometry" or nm == "Geometry":
                    if any(s.type == 'GEOMETRY' for s in new_node.inputs):
                        continue

                dt = sock_data.get("bl_idname", sock_data.get("socket_type", "FLOAT"))
                attempt_create_item(coll, dt, nm)

            map_dynamic_sockets(node_data, new_node, zone_socket_remap, new_node.name)

    elif node_type in ZONE_OUTPUTS:
        # Zone output: recreate the dynamic items (repeat/state/foreach/
        # closure) before the pairing phase establishes the pair — the
        # input node's sockets are only complete after pairing.  The
        # socket remap for zone nodes runs in the pairing phase.
        _populate_zone_output_items(new_node, node_data, tracker)


# ---------------------------------------------------------------------------
# Step 2 helper: Apply default values
# ---------------------------------------------------------------------------

# Sentinel returned by _coerce_to_socket_type when the assignment should be
# skipped entirely (e.g. Reroute sockets, non-scalar sockets, enum errors).
_SKIP = object()


def _coerce_interface_value(val, socket_type: str):
    """Force-convert *val* to match the interface item's socket type.

    This mirrors ``_coerce_to_socket_type`` but works on interface items
    (which don't have a ``sock.node`` attribute).  Used as a secondary
    coercion path when ``unclean_value`` fails.
    """
    # --- Menu socket (NodeSocketMenu) ---
    # Menu sockets require a string enum identifier as default_value.
    if socket_type == 'NodeSocketMenu':
        if isinstance(val, str) and val:
            return val
        return _SKIP

    # Non-scalar sockets — skip
    if _is_non_scalar_type(socket_type):
        return _SKIP

    # --- Bool socket ---
    if _is_bool_type(socket_type):
        if val is None:
            return _SKIP
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return bool(val)
        if isinstance(val, str):
            low = val.lower()
            return low in ("true", "1", "yes")
        if isinstance(val, list) and len(val) == 1:
            return bool(val[0])
        return _SKIP

    # --- Int socket ---
    if _is_int_type(socket_type):
        if val is None:
            return _SKIP
        if isinstance(val, bool):
            return int(val)
        if isinstance(val, (int, float)):
            return int(val)
        if isinstance(val, str):
            try:
                return int(val)
            except (ValueError, TypeError):
                return _SKIP
        if isinstance(val, list) and len(val) == 1:
            return int(val[0]) if isinstance(val[0], (int, float, bool)) else _SKIP
        return _SKIP

    # --- Float socket ---
    if _is_float_type(socket_type):
        if val is None:
            return _SKIP
        if isinstance(val, bool):
            return float(val)
        if isinstance(val, (int, float)):
            return float(val)
        if isinstance(val, str):
            try:
                return float(val)
            except (ValueError, TypeError):
                return _SKIP
        if isinstance(val, list) and len(val) == 1:
            return float(val[0]) if isinstance(val[0], (int, float, bool)) else _SKIP
        return _SKIP

    # --- Vector/Rotation socket ---
    if _is_vector_type(socket_type):
        # Interface item default_value ALWAYS requires 3 components, even
        # for 2D vector sockets (NodeSocketVector2D).  The 'dimensions'
        # property only affects the UI display, not the default_value
        # storage format.  A 2-component list will always raise
        # "sequences of dimension 0 should contain 3 items, not 2".
        dim = 3  # Always 3 for interface items
        if val is None:
            return [0.0] * dim
        if isinstance(val, (int, float, bool)):
            f = float(val)
            return [f] * dim
        if isinstance(val, (list, tuple)):
            comps = [float(v) if isinstance(v, (int, float, bool)) else 0.0 for v in val]
            if len(comps) >= dim:
                return comps[:dim]
            return comps + [0.0] * (dim - len(comps))
        return [0.0] * dim

    # --- Color/RGBA socket ---
    if _is_color_type(socket_type):
        if val is None:
            return [0.0, 0.0, 0.0, 1.0]
        if isinstance(val, (int, float, bool)):
            f = float(val)
            return [f, f, f, 1.0]
        if isinstance(val, (list, tuple)):
            comps = [float(v) if isinstance(v, (int, float, bool)) else 0.0 for v in val]
            if len(comps) == 3:
                return comps + [1.0]
            if len(comps) >= 4:
                return comps[:4]
            return comps + [0.0] * (4 - len(comps))
        return [0.0, 0.0, 0.0, 1.0]

    # --- String socket ---
    if _is_string_type(socket_type):
        if val is None:
            return _SKIP
        if isinstance(val, str):
            return val
        return str(val)

    return _SKIP


def _coerce_to_socket_type(val, sock, bl_id: str):
    """Force-convert *val* to the type expected by *sock*'s ``bl_idname``.

    This is the secondary coercion path: it is called only when the primary
    ``unclean_value`` conversion failed to produce a type Blender accepts.
    It uses the socket's ACTUAL ``bl_idname`` as ground truth, bypassing
    any mismatch between the serialized type and the recreated socket type.

    Returns the coerced value, or ``_SKIP`` if the assignment should be
    skipped entirely.
    """
    # NodeReroute: sockets are multi-type and have no meaningful default_value
    if sock.node.bl_idname == "NodeReroute":
        return _SKIP

    # --- Menu socket (NodeSocketMenu) ---
    # Menu sockets require a string enum identifier as default_value.
    # Non-string values cannot be coerced to a valid enum identifier,
    # so skip them.  String values are passed through directly.
    if bl_id == 'NodeSocketMenu':
        if isinstance(val, str) and val:
            return val
        return _SKIP

    # Non-scalar sockets (Geometry, Object, Material, etc.) have no
    # meaningful scalar default_value — skip entirely.
    if _is_non_scalar_type(bl_id):
        return _SKIP

    # --- Bool socket ---
    if _is_bool_type(bl_id):
        if val is None:
            return _SKIP  # Keep Blender default
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return bool(val)
        if isinstance(val, str):
            low = val.lower()
            if low in ("true", "1", "yes"):
                return True
            return False
        if isinstance(val, list):
            # Single-element list: unwrap
            if len(val) == 1:
                return bool(val[0]) if isinstance(val[0], (int, float, bool)) else False
            # Multi-element list (e.g. vector→bool): extract first component
            first = val[0] if val else 0
            if isinstance(first, (int, float, bool)):
                return bool(first)
            return False
        return _SKIP

    # --- Int socket ---
    if _is_int_type(bl_id):
        if val is None:
            return _SKIP  # Keep Blender default
        if isinstance(val, bool):
            return int(val)
        if isinstance(val, (int, float)):
            return int(val)
        if isinstance(val, str):
            try:
                return int(val)
            except (ValueError, TypeError):
                return _SKIP
        if isinstance(val, list):
            # Single-element list: unwrap
            if len(val) == 1:
                return int(val[0]) if isinstance(val[0], (int, float, bool)) else _SKIP
            # Multi-element list (e.g. vector→int): extract first component
            first = val[0] if val else 0
            if isinstance(first, (int, float, bool)):
                return int(first)
            return _SKIP
        return _SKIP

    # --- Float socket ---
    if _is_float_type(bl_id):
        if val is None:
            return _SKIP  # Keep Blender default
        if isinstance(val, bool):
            return float(val)
        if isinstance(val, (int, float)):
            return float(val)
        if isinstance(val, str):
            try:
                return float(val)
            except (ValueError, TypeError):
                return _SKIP
        if isinstance(val, list):
            # Single-element list: unwrap
            if len(val) == 1:
                return float(val[0]) if isinstance(val[0], (int, float, bool)) else _SKIP
            # Multi-element list (e.g. vector→float): extract first component
            first = val[0] if val else 0.0
            if isinstance(first, (int, float, bool)):
                return float(first)
            return _SKIP
        return _SKIP

    # --- Vector/Rotation socket ---
    if _is_vector_type(bl_id):
        dim = 2 if _is_2d_vector_type(bl_id) else 3
        if val is None:
            return [0.0] * dim
        if isinstance(val, (int, float, bool)):
            f = float(val)
            return [f] * dim
        if isinstance(val, (list, tuple)):
            comps = [float(v) if isinstance(v, (int, float, bool)) else 0.0 for v in val]
            if len(comps) >= dim:
                return comps[:dim]
            return comps + [0.0] * (dim - len(comps))
        return [0.0] * dim

    # --- Color/RGBA socket ---
    if _is_color_type(bl_id):
        if val is None:
            return [0.0, 0.0, 0.0, 1.0]
        if isinstance(val, (int, float, bool)):
            f = float(val)
            return [f, f, f, 1.0]
        if isinstance(val, (list, tuple)):
            comps = [float(v) if isinstance(v, (int, float, bool)) else 0.0 for v in val]
            if len(comps) == 3:
                return comps + [1.0]
            if len(comps) >= 4:
                return comps[:4]
            # Pad shorter lists
            return comps + [0.0] * (4 - len(comps))
        return [0.0, 0.0, 0.0, 1.0]

    # --- String socket ---
    if _is_string_type(bl_id):
        if val is None:
            return _SKIP  # Can't assign None to string
        if isinstance(val, str):
            return val
        return str(val)

    return _SKIP


def _apply_default_values_gen(data: dict, node_map: dict, zone_socket_remap: dict,
                              tracker: ImportErrorTracker, holder: dict,
                              progress_base: float = 0.45, progress_span: float = 0.25):
    """Set default_value and hide on all sockets for all nodes (generator).

    Yields ``(fraction, message)`` progress tuples roughly every 100
    sockets so a modal driver can repaint the UI between chunks, and
    stores the deferred string defaults list in
    ``holder["deferred_string_defaults"]`` for the caller.
    """
    deferred_string_defaults: list[tuple] = []

    total_sockets = sum(
        len(nd.get("inputs", [])) + len(nd.get("outputs", []))
        for nd in data["nodes"]
    ) or 1
    sockets_done = 0
    _next_yield_at = 40

    def _tick():
        nonlocal sockets_done, _next_yield_at
        sockets_done += 1
        if sockets_done >= _next_yield_at:
            _next_yield_at += 40
            frac = progress_base + progress_span * min(sockets_done / total_sockets, 1.0)
            return (frac, f"defaults {sockets_done}/{total_sockets}")
        return None

    # Input sockets that are connected in the serialized data. Their
    # default_value is functionally dead (the link overrides it at
    # runtime), and writing it is expensive: each default_value write on
    # Blender 5.1+ re-validates the whole node tree (O(tree size)).  Skip
    # them entirely.
    connected_inputs = {
        (lk.get("to_node"), lk.get("to_socket_id"))
        for lk in data.get("links", [])
    }
    connected_outputs = {
        (lk.get("from_node"), lk.get("from_socket_id"))
        for lk in data.get("links", [])
    }

    for node_data in data["nodes"]:
        node_name = node_data.get("name")
        if node_name not in node_map:
            continue
        node = node_map[node_name]
        is_dynamic = node.bl_idname in _VOLATILE_TYPES

        # NodeReroute has multi-type sockets whose type depends on
        # connections; at import time no connections exist yet, so the
        # socket type and default_value are meaningless.  Skip entirely.
        if node.bl_idname == "NodeReroute":
            continue

        # Compare / Random Value: the 5.1 exports carry every type variant
        # plus mode/operation-gated sockets, but the node only exposes the
        # ACTIVE ones.  Skipping the inactive records removes the
        # "socket not found" warnings and the pointless write attempts.
        node_props = node_data.get("properties", {}) if isinstance(node_data.get("properties"), dict) else {}

        # Group-like nodes: their sockets mirror the interface, which can
        # repeat a name with different types (SP 0.11.0 "Output" inputs).
        # find_robust_socket filters those candidates by name+type, so the
        # positional index must count same-name sockets of the same type;
        # counting every same-named socket made the index overflow the
        # filtered list and fall back to its FIRST socket.
        is_group_like = (is_group_node_bl_idname(node.bl_idname)
                         or node.bl_idname in ("NodeGroupInput", "NodeGroupOutput"))
        name_counts = {}
        for inp_data in node_data.get("inputs", []):
            if not node_socket_is_active(node.bl_idname, node_props,
                                         inp_data.get("name", ""), inp_data.get("type", ""),
                                         inp_data.get("identifier", "")):
                continue
            prog = _tick()
            if prog:
                yield prog
            sid = inp_data.get("identifier")
            sname = inp_data.get("name")
            serialized_sid = sid
            count_key = ((sname, inp_data.get("type"))
                         if is_group_like else sname)
            nidx = name_counts.get(count_key, 0)
            name_counts[count_key] = nidx + 1

            if node.name + "_IN" in zone_socket_remap:
                remapped = zone_socket_remap[node.name + "_IN"].get(sid)
                if remapped:
                    sid = remapped

            sock = find_robust_socket(node, node.inputs, sid, sname, inp_data.get("type"),
                                      dynamic_hint=is_dynamic, name_index=nidx)

            if sock:
                if "hide" in inp_data and hasattr(sock, "hide"):
                    sock.hide = inp_data["hide"]
                if "default_value" in inp_data and hasattr(sock, "default_value"):
                    if (node_name, serialized_sid) in connected_inputs:
                        continue
                    # Use the ACTUAL socket's bl_idname as primary type hint,
                    # because the interface rebuild may have changed the socket
                    # type (e.g. NodeSocketMatrix → NodeSocketInt in Blender 5.0).
                    bl_id = getattr(sock, 'bl_idname', '') or ''
                    serialized_bl_id = inp_data.get("bl_idname", "")
                    type_hint = bl_id or serialized_bl_id or inp_data.get("type") or "VALUE"
                    raw_val = inp_data["default_value"]
                    ctx = f"Node '{node.name}' input '{sname}'"

                    # When the serialized type is String but the socket
                    # runtime type is NOT String, the socket type is
                    # likely incorrect due to the referenced group not
                    # being fully reconstructed yet.  Try direct string
                    # assignment first; if that fails, defer to post-wiring
                    # rather than coercing to a wrong type.
                    if (isinstance(raw_val, str)
                            and _is_string_type(serialized_bl_id)
                            and not _is_string_type(bl_id)):
                        try:
                            sock.default_value = raw_val
                            continue
                        except (TypeError, AttributeError, ValueError, RuntimeError):
                            # Direct assignment failed — defer for post-wiring
                            deferred_string_defaults.append((sock, raw_val, serialized_bl_id, ctx))
                            continue

                    # Menu socket defaults are deferred to Step 6
                    # (_final_menu_defaults_pass): the enum identifiers may
                    # only exist after wiring, and Step 6 sets them once
                    # Blender has fully populated enum_items.
                    if bl_id == 'NodeSocketMenu':
                        continue

                    # Skip the (expensive) write when the current value
                    # already matches: reading is O(1) in Blender 5.1,
                    # writing re-validates the whole tree (O(tree size)).
                    # Convert without context to avoid console warnings on
                    # the probe pass.
                    try:
                        probe_val = unclean_value(raw_val, type_hint)
                        if probe_val == sock.default_value:
                            continue
                    except (TypeError, AttributeError, ValueError, RuntimeError):
                        pass

                    try:
                        sock.default_value = unclean_value(raw_val, type_hint, context=ctx)
                    except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                        # Primary conversion failed — try aggressive secondary
                        # coercion based on the socket's ACTUAL bl_idname.
                        exc_str = str(exc)
                        coerced = _coerce_to_socket_type(raw_val, sock, bl_id)
                        if coerced is not _SKIP:
                            try:
                                sock.default_value = coerced
                            except (TypeError, AttributeError, ValueError, RuntimeError) as exc2:
                                tracker.record(
                                    f"Node '{node.name}' socket '{sname}': "
                                    f"could not set default_value (primary: {exc}; "
                                    f"secondary: {exc2})",
                                    level="WARN",
                                )
                                _log.debug(f"[DEFAULT_VALUE] Node '{node.name}' socket '{sname}': "
                                      f"kept Blender default (assignment failed: {exc2})")
                        else:
                            # Expected skip — socket type has no meaningful
                            # scalar default_value (e.g. Geometry, Object) or
                            # the value was None/internally non-assignable.
                            # Only log at DEBUG to reduce noise.
                            tracker.record(
                                f"Node '{node.name}' socket '{sname}': "
                                f"skipped default_value assignment ({exc})",
                                level="DEBUG",
                            )
            else:
                # Socket not found — value will remain at Blender's default
                if "default_value" in inp_data:
                    tracker.record(
                        f"Node '{node.name}': input socket '{sname}' (id={sid}) not found, "
                        f"default_value not restored",
                        level="WARN",
                    )
                    _log.debug(f"[DEFAULT_VALUE] Node '{node.name}': input socket '{sname}' "
                          f"(id={sid}) not found - default_value kept at Blender default")

        out_name_counts = {}
        for out_data in node_data.get("outputs", []):
            prog = _tick()
            if prog:
                yield prog
            sid = out_data.get("identifier")
            sname = out_data.get("name")
            out_key = ((sname, out_data.get("type"))
                       if is_group_like else sname)
            oidx = out_name_counts.get(out_key, 0)
            out_name_counts[out_key] = oidx + 1

            if node.name + "_OUT" in zone_socket_remap:
                remapped = zone_socket_remap[node.name + "_OUT"].get(sid)
                if remapped:
                    sid = remapped

            sock = find_robust_socket(node, node.outputs, sid, sname, out_data.get("type"),
                                      dynamic_hint=is_dynamic, name_index=oidx)
            if sock:
                if "hide" in out_data and hasattr(sock, "hide"):
                    sock.hide = out_data["hide"]
                # Restore default_value for output sockets (e.g., ShaderNodeValue)
                if "default_value" in out_data and hasattr(sock, "default_value"):
                    bl_id = getattr(sock, 'bl_idname', '') or ''
                    serialized_bl_id = out_data.get("bl_idname", "")
                    type_hint = bl_id or serialized_bl_id or out_data.get("type") or "VALUE"
                    raw_val = out_data["default_value"]
                    ctx = f"Node '{node.name}' output '{sname}'"

                    # Menu socket defaults are deferred to Step 6
                    # (_final_menu_defaults_pass): the enum identifiers may
                    # only exist after wiring.
                    if bl_id == 'NodeSocketMenu':
                        continue

                    try:
                        sock.default_value = unclean_value(raw_val, type_hint, context=ctx)
                    except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                        coerced = _coerce_to_socket_type(raw_val, sock, bl_id)
                        if coerced is not _SKIP:
                            try:
                                sock.default_value = coerced
                            except (TypeError, AttributeError, ValueError, RuntimeError) as exc2:
                                tracker.record(
                                    f"Node '{node.name}' output '{sname}': "
                                    f"could not set default_value (primary: {exc}; "
                                    f"secondary: {exc2})",
                                    level="WARN",
                                )
                                _log.debug(f"[DEFAULT_VALUE] Node '{node.name}' output '{sname}': "
                                      f"kept Blender default (assignment failed: {exc2})")
                        else:
                            tracker.record(
                                f"Node '{node.name}' output '{sname}': "
                                f"skipped default_value assignment ({exc})",
                                level="DEBUG",
                            )
            else:
                if "default_value" in out_data:
                    raw_sid = out_data.get("identifier")
                    if (node_name, raw_sid) in connected_outputs:
                        tracker.record(
                            f"Node '{node.name}': output socket '{sname}' (id={sid}) not found",
                            level="WARN",
                        )
                        _log.debug(f"[DEFAULT_VALUE] Node '{node.name}': output socket '{sname}' "
                              f"(id={sid}) not found")
                    else:
                        _log.debug(
                            f"[DEFAULT_VALUE] Node '{node.name}': unlinked output socket "
                            f"'{sname}' (id={sid}) not found; default not restored"
                        )

    holder["deferred_string_defaults"] = deferred_string_defaults


# ---------------------------------------------------------------------------
# Step 3 helper: Wire links
# ---------------------------------------------------------------------------

def _positional_group_socket(node, nodes_data, node_name: str, sid: str,
                             is_input: bool):
    """Resolve a Group node socket by its serialized POSITION.

    When the referenced tree was not rebuilt in this pass, its interface
    identifiers are stale.  Names are not unique (interfaces can carry
    duplicated names, e.g. two 'Switch Target End' sockets), so a name
    match alone cannot tell the pair apart — both links would land on the
    first socket and the second ``links.new`` would silently REPLACE the
    first.  The node's serialized socket ORDER mirrors the referenced
    interface, so the socket's index disambiguates the duplicates.

    Returns the socket, or None when the serialized data cannot be
    matched positionally (caller falls back to name-based lookup).
    """
    nd = next((n for n in nodes_data if n["name"] == node_name), None)
    if nd is None:
        return None
    s_list = nd.get("inputs" if is_input else "outputs", [])
    idx = None
    for i, s in enumerate(s_list):
        if s.get("identifier") == sid:
            idx = i
            break
    if idx is None:
        return None
    socks = node.inputs if is_input else node.outputs
    if idx >= len(socks):
        return None
    cand = socks[idx]
    exp_name = s_list[idx].get("name")
    if exp_name is not None and getattr(cand, 'name', '') != exp_name:
        return None
    return cand


def _group_socket_record(nodes_data, node_name: str, sid: str,
                         is_input: bool):
    """Return ``(name, occurrence)`` for a serialized Group-node socket.

    ``occurrence`` counts the same-named sockets OF THE SAME TYPE that
    precede it in the serialized list: ``_resolve_group_link_socket``
    filters the candidates by name+type and then indexes that filtered list,
    so an occurrence counted across every same-named socket overflowed it
    and fell back to the first socket of the type.  Real case (SP 0.11.0,
    Blender 5.3): a Group node whose interface has eight INPUT sockets named
    "Output" of five different types; the VALUE/INT duplicates coalesced onto
    the first socket of their type and three links replaced earlier ones.
    The rebuild preserves the interface order within each name+type bucket.
    Returns ``(None, None)`` when the record is missing or the socket has no
    serialized name.
    """
    nd = next((n for n in nodes_data if n.get("name") == node_name), None)
    if nd is None:
        return None, None
    s_list = nd.get("inputs" if is_input else "outputs", [])
    for idx, s in enumerate(s_list):
        if s.get("identifier") != sid:
            continue
        sname = s.get("name")
        if not sname:
            return None, None
        stype = s.get("type")
        occurrence = sum(1 for prev in s_list[:idx]
                         if prev.get("name") == sname
                         and prev.get("type") == stype)
        return sname, occurrence
    return None, None


def _resolve_group_link_socket(node, sockets, nodes_data, node_name: str,
                               raw_sid: str, lookup_sid: str, sname: str | None,
                               expected_type: str | None, is_input: bool):
    """Resolve a link endpoint that sits on a Group node.

    Group-node socket identifiers mirror the referenced interface, and a
    rebuild renumbers that interface from scratch.  A serialized identifier
    can therefore point at a DIFFERENT socket after a rebuild (Blender
    recycles the numbering), which silently rewires the link; the interface
    map only translates ids written in the same numbering generation as the
    child JSON.  The serialized NAME (plus the occurrence among same-named
    sockets) is the stable key, so it wins over the identifier — the same
    rule the importer already applies to Group-node defaults.

    ``raw_sid`` is the identifier stored in the parent JSON (used to locate
    its socket record); ``lookup_sid`` is the identifier to try after the
    map translation (used only when the name is not available, e.g. a
    renamed interface item keeps its identifier).

    Returns ``(socket, id_conflict)``.  ``id_conflict`` is True when the
    name-based resolution disagrees with the identifier-based one, i.e. the
    parent's numbering is stale; the caller reports the count.
    """
    record_name, occurrence = _group_socket_record(
        nodes_data, node_name, raw_sid, is_input)
    if not sname:
        sname = record_name
    if sname:
        cands = [x for x in sockets if x.name == sname]
        typed = [x for x in cands if expected_type is None
                 or x.type == expected_type]
        pick_from = typed or cands
        if pick_from:
            idx = 0 if occurrence is None else occurrence
            sock = (pick_from[idx] if 0 <= idx < len(pick_from)
                    else pick_from[0])
            id_sock = None
            if lookup_sid:
                id_sock = next((x for x in sockets
                                if x.identifier == lookup_sid), None)
            conflict = (id_sock is not None
                        and id_sock.identifier != sock.identifier)
            return sock, conflict
    if lookup_sid:
        sock = next((x for x in sockets if x.identifier == lookup_sid), None)
        if sock is not None:
            return sock, bool(sname and sock.name != sname)
    return None, False


def _wire_links_gen(ng, data: dict, node_map: dict, interface_map: dict,
                    group_interface_maps: dict | None, zone_socket_remap: dict,
                    tracker: ImportErrorTracker, holder: dict,
                    progress_base: float = 0.70, progress_span: float = 0.20):
    """Create all links between nodes in the tree (generator).

    Group-node sockets are resolved by NAME (the interface identifiers are
    renumbered by every rebuild); see ``_resolve_group_link_socket``.

    Yields ``(fraction, message)`` progress tuples roughly every 50
    links so a modal driver can repaint the UI between chunks.
    """
    links_list = data.get("links", [])
    total_links = len(links_list) or 1
    stale_group_links = 0
    for li, link_data in enumerate(links_list):
        if li % 20 == 0:
            frac = progress_base + progress_span * min(li / total_links, 1.0)
            yield (frac, f"links {li}/{total_links}")
        from_node = node_map.get(link_data["from_node"])
        to_node = node_map.get(link_data["to_node"])

        if not (from_node and to_node):
            tracker.record(
                f"Link skipped (node not in map): {link_data['from_node']} "
                f"-> {link_data['to_node']}",
                level="DEBUG",
            )
            continue

        from_raw_id = link_data["from_socket_id"]
        from_id = from_raw_id
        from_serialized_name = link_data.get("from_socket_name")
        from_name = link_data.get("from_socket_name", from_id)
        to_raw_id = link_data["to_socket_id"]
        to_id = to_raw_id
        to_serialized_name = link_data.get("to_socket_name")
        to_name = link_data.get("to_socket_name", to_id)

        from_expected_type = next(
            (s.get("type") for nd in data["nodes"] if nd["name"] == link_data["from_node"]
             for s in nd.get("outputs", []) if s.get("identifier") == from_raw_id),
            None,
        )
        to_expected_type = next(
            (s.get("type") for nd in data["nodes"] if nd["name"] == link_data["to_node"]
             for s in nd.get("inputs", []) if s.get("identifier") == to_raw_id),
            None,
        )

        # 1. Group Input/Output Remap
        from_name_only = False
        from_sock_pre = None
        if from_node.type == 'GROUP_INPUT':
            from_id = interface_map.get(from_id, from_id)
        elif is_group_node_bl_idname(from_node.bl_idname) and getattr(from_node, "node_tree", None) and group_interface_maps is not None:
            ref_name = from_node.node_tree.name
            ref_map = group_interface_maps.get(ref_name)
            mapped = ref_map.get(from_raw_id) if ref_map is not None else None
            if mapped is not None:
                from_id = mapped
            # Group-node sockets are identified across generations by their
            # NAME: the interface map only covers ids written in the same
            # numbering generation as the child JSON.  Only a translated id
            # that still points at a DIFFERENT socket is reported; an id the
            # map cannot translate is the expected path for a legitimate
            # rebuild (cross-version imports included) and is covered by the
            # package-level stale-reference check.
            from_sock_pre, id_conflict = _resolve_group_link_socket(
                from_node, from_node.outputs, data["nodes"],
                link_data["from_node"], from_raw_id, from_id,
                from_serialized_name, from_expected_type, is_input=False)
            if id_conflict and mapped is not None:
                stale_group_links += 1
            if from_sock_pre is None:
                from_sock_pre = _positional_group_socket(
                    from_node, data["nodes"], link_data["from_node"],
                    from_raw_id, is_input=False,
                )
            if from_sock_pre is None:
                from_name_only = True

        to_name_only = False
        to_sock_pre = None
        if to_node.type == 'GROUP_OUTPUT':
            to_id = interface_map.get(to_id, to_id)
        elif is_group_node_bl_idname(to_node.bl_idname) and getattr(to_node, "node_tree", None) and group_interface_maps is not None:
            ref_name = to_node.node_tree.name
            ref_map = group_interface_maps.get(ref_name)
            mapped = ref_map.get(to_raw_id) if ref_map is not None else None
            if mapped is not None:
                to_id = mapped
            to_sock_pre, id_conflict = _resolve_group_link_socket(
                to_node, to_node.inputs, data["nodes"],
                link_data["to_node"], to_raw_id, to_id,
                to_serialized_name, to_expected_type, is_input=True)
            if id_conflict and mapped is not None:
                stale_group_links += 1
            if to_sock_pre is None:
                to_sock_pre = _positional_group_socket(
                    to_node, data["nodes"], link_data["to_node"],
                    to_raw_id, is_input=True,
                )
            if to_sock_pre is None:
                to_name_only = True

        # 2. Dynamic Status
        from_is_dynamic = from_node.bl_idname in _VOLATILE_TYPES
        to_is_dynamic = to_node.bl_idname in _VOLATILE_TYPES

        # 3. Post-Creation Sequential Remap
        if from_node.name + "_OUT" in zone_socket_remap:
            remapped = zone_socket_remap[from_node.name + "_OUT"].get(from_id)
            if remapped:
                from_id = remapped

        if to_node.name + "_IN" in zone_socket_remap:
            remapped = zone_socket_remap[to_node.name + "_IN"].get(to_id)
            if remapped:
                to_id = remapped

        from_sock = None
        if from_sock_pre is not None:
            from_sock = from_sock_pre
        else:
            from_sock = find_robust_socket(
                from_node, from_node.outputs, from_id, from_name,
                from_expected_type, dynamic_hint=from_is_dynamic,
                name_only=from_name_only,
            )

        if to_node.bl_idname == "GeometryNodeViewer" and to_name == "Geometry":
            to_sock = next(
                (s for s in to_node.inputs if s.name == "Geometry" and s.type == 'GEOMETRY'), None
            )
        elif to_sock_pre is not None:
            to_sock = to_sock_pre
        else:
            to_sock = find_robust_socket(
                to_node, to_node.inputs, to_id, to_name,
                to_expected_type, dynamic_hint=to_is_dynamic,
                name_only=to_name_only,
            )

        if from_sock and to_sock:
            try:
                ng.links.new(from_sock, to_sock)
            except Exception as e:
                tracker.record(
                    f"Failed to link {from_node.name}.{from_name} -> {to_node.name}.{to_name}: {e}",
                    level="WARN",
                )
        else:
            tracker.record(
                f"Socket not found: {from_node.name}.{from_name} -> {to_node.name}.{to_name} "
                f"(name_only from={from_name_only} to={to_name_only})",
                level="WARN",
            )

    if stale_group_links:
        tracker.record(
            f"{stale_group_links} link(s) to Group nodes were resolved by socket "
            f"name or identifier because their serialized identifiers no longer "
            f"point at the expected socket (the parent JSON may be out of sync "
            f"with the referenced group - re-save it)", level="WARN")

    yield (progress_base + progress_span, f"links {total_links}/{total_links}")


def find_stale_group_references(json_cache: dict) -> list[dict]:
    """Find parent entries whose Group-node identifiers disagree with the child.

    A coherent package export writes the same identifiers on both sides:
    the sockets of a Group node mirror the interface of the referenced tree,
    so a parent exported in the same numbering generation as its child
    records ids that exist in the child's ``interface_items``.  A rebuild
    renumbers the interface, so a parent saved against a DIFFERENT
    generation (for example, re-importing a file in place between two saves)
    carries ids the child no longer has; importing such a parent can only
    resolve those links by socket name/position.

    Pure (no ``bpy``): used by the package importers to warn before wiring.
    Returns a list of ``{"parent", "child", "missing"}`` dicts.
    """
    stale = []
    for parent_name, parent in json_cache.items():
        if not isinstance(parent, dict):
            continue
        for node in parent.get("nodes", []):
            if not isinstance(node, dict):
                continue
            ref = node.get("node_tree_reference")
            if not ref or ref == parent_name or ref not in json_cache:
                continue
            child = json_cache.get(ref)
            if not isinstance(child, dict):
                continue
            items = child.get("interface_items")
            if not isinstance(items, list):
                continue
            known = {"INPUT": set(), "OUTPUT": set()}
            for item in items:
                if not isinstance(item, dict):
                    continue
                if item.get("item_type", "SOCKET") != "SOCKET":
                    continue
                direction = item.get("in_out")
                identifier = item.get("identifier")
                if direction in known and identifier:
                    known[direction].add(identifier)
            missing = []
            for s in node.get("inputs", []):
                sid = s.get("identifier") if isinstance(s, dict) else None
                if sid and sid not in known["INPUT"]:
                    missing.append(sid)
            for s in node.get("outputs", []):
                sid = s.get("identifier") if isinstance(s, dict) else None
                if sid and sid not in known["OUTPUT"]:
                    missing.append(sid)
            if missing:
                stale.append({"parent": parent_name, "child": ref,
                              "missing": list(dict.fromkeys(missing))})
    return stale


# ---------------------------------------------------------------------------
# Step 4 helper: Populate enum_items from internal nodes
# ---------------------------------------------------------------------------

def _populate_enum_items_from_internal(ng, interface_item, interface_identifier: str,
                                       tracker: ImportErrorTracker) -> bool:
    """Populate enum_items on an interface Menu socket from internal nodes.

    When the JSON has no enum_items data for a Menu socket (because the
    serializer couldn't capture them), this function searches the node
    tree for a MenuSwitch node connected to the Group Input's socket
    that corresponds to this interface item.

    After wiring (Step 3), Blender populates enum_items on MenuSwitch
    nodes, so we can copy them to the interface item.

    Returns True if enum_items were successfully populated.
    """
    group_input = next((n for n in ng.nodes if n.bl_idname == 'NodeGroupInput'), None)
    if not group_input:
        return False

    # Find the Group Input socket corresponding to this interface item
    gi_socket = None
    for sock in group_input.outputs:
        if getattr(sock, 'identifier', '') == interface_identifier:
            gi_socket = sock
            break

    if gi_socket is None:
        # Fallback: match by name
        item_name = getattr(interface_item, 'name', '')
        for sock in group_input.outputs:
            if sock.name == item_name and hasattr(sock, 'bl_idname') and 'Menu' in sock.bl_idname:
                gi_socket = sock
                break

    if gi_socket is None:
        return False

    # Follow links from Group Input to find connected MenuSwitch nodes
    for link in ng.links:
        if link.from_socket != gi_socket:
            continue
        target_node = link.to_node

        # Direct connection to MenuSwitch
        if target_node.bl_idname == "GeometryNodeMenuSwitch" and hasattr(target_node, 'enum_items'):
            if len(target_node.enum_items) > 0:
                for ei in target_node.enum_items:
                    try:
                        interface_item.enum_items.new(
                            name=ei.name,
                            identifier=getattr(ei, 'identifier', ei.name),
                            description=getattr(ei, 'description', ''),
                        )
                    except Exception:
                        pass
                return len(interface_item.enum_items) > 0

        # Connection to a Group node — look at the referenced tree's
        # interface for Menu sockets with enum_items
        if is_group_node_bl_idname(target_node.bl_idname) and hasattr(target_node, 'node_tree') and target_node.node_tree:
            ref_tree = target_node.node_tree
            if hasattr(ref_tree, 'interface'):
                # Find the Group node's input socket that received the link
                target_sock = link.to_socket
                target_sock_name = getattr(target_sock, 'name', '')
                for ref_item in ref_tree.interface.items_tree:
                    if (ref_item.item_type == 'SOCKET'
                            and getattr(ref_item, 'socket_type', '') == 'NodeSocketMenu'
                            and hasattr(ref_item, 'enum_items')
                            and len(ref_item.enum_items) > 0
                            and getattr(ref_item, 'name', '') == target_sock_name):
                        for ei in ref_item.enum_items:
                            try:
                                interface_item.enum_items.new(
                                    name=ei.name,
                                    identifier=getattr(ei, 'identifier', ei.name),
                                    description=getattr(ei, 'description', ''),
                                )
                            except Exception:
                                pass
                        return len(interface_item.enum_items) > 0

    return False


# ---------------------------------------------------------------------------
# Step 4 helper: Post-sync interface defaults
# ---------------------------------------------------------------------------

def _post_sync_interface(ng, data: dict, interface_map: dict,
                         tracker: ImportErrorTracker) -> None:
    """Re-apply default values and UI properties to interface items after wiring.

    After connecting cables, Blender resets interface menus due to a
    latency bug.  This step re-applies the values using translated IDs.

    For Menu sockets, enum_items may have been cleared by Blender's
    interface update — this function re-creates them before setting
    the default_value.

    Also re-applies menu_expanded and optional properties that Blender
    may have reset during the wiring phase.
    """
    use_interface_api = hasattr(ng, 'interface')
    if not (use_interface_api and "interface_items" in data):
        return

    # Build legacy_enums for Menu sockets (same logic as _rebuild_interface)
    legacy_enums = {
        inp['identifier']: inp.get('enum_items')
        for inp in data.get('inputs', [])
        if inp.get('socket_type') == 'NodeSocketMenu'
    }

    for i_data in data["interface_items"]:
        if i_data.get("item_type") != 'SOCKET':
            continue

        old_item_id = i_data.get("identifier", "")
        new_item_id = interface_map.get(old_item_id, old_item_id)

        props = i_data.get("properties", {})
        default_val = props.get("default_value")
        if default_val is None:
            default_val = i_data.get("default_value")

        if not new_item_id:
            continue

        try:
            item = next(
                (x for x in ng.interface.items_tree if getattr(x, 'identifier', '') == new_item_id),
                None,
            )
            if not item:
                continue

            is_menu = i_data.get("socket_type", "") == 'NodeSocketMenu'

            # --- Menu socket handling ---
            if is_menu:
                # Re-create enum_items if they were cleared by Blender
                if hasattr(item, 'enum_items') and len(item.enum_items) == 0:
                    items_source = i_data.get("enum_items")
                    if not items_source:
                        items_source = legacy_enums.get(old_item_id)
                    if items_source:
                        _reset_collection(item.enum_items, tracker)
                        for ei in items_source:
                            try:
                                item_id = ei.get("identifier") or ei.get("name")
                                item.enum_items.new(
                                    name=ei.get("name", "Item"),
                                    identifier=item_id,
                                    description=ei.get("description", ""),
                                )
                            except Exception as e:
                                tracker.record(f"Post-sync enum item: {e}")

                    # Fallback: if enum_items are still empty (no JSON data),
                    # try to find them from internal MenuSwitch nodes in the
                    # tree that are connected to this interface socket via
                    # the Group Input node.  After wiring, these nodes have
                    # their enum_items populated by Blender.
                    if len(item.enum_items) == 0:
                        _populate_enum_items_from_internal(
                            ng, item, new_item_id, tracker,
                        )

                # Re-apply default_value for Menu sockets
                if default_val is not None and hasattr(item, 'default_value') and str(default_val) != "":
                    try:
                        item.default_value = str(default_val)
                    except Exception as menu_exc:
                        tracker.record(
                            f"Post-sync: could not set default_value on menu item "
                            f"'{i_data.get('name')}': {menu_exc} "
                            f"(enum_items={[e.identifier for e in item.enum_items] if hasattr(item,'enum_items') else 'N/A'})",
                            level="DEBUG",
                        )

                # Re-apply menu_expanded after enum_items are populated
                menu_expanded = props.get("menu_expanded")
                if menu_expanded is not None and hasattr(item, 'menu_expanded'):
                    try:
                        item.menu_expanded = menu_expanded
                    except Exception:
                        pass

                # Re-apply optional toggle
                optional = props.get("optional")
                if optional is not None and hasattr(item, 'optional'):
                    try:
                        item.optional = optional
                    except Exception:
                        pass

            # --- Non-menu socket: apply default_value with coercion ---
            elif default_val is not None and hasattr(item, 'default_value'):
                type_hint = i_data.get("bl_socket_idname") or i_data.get("socket_type") or "VALUE"
                ctx = f"Post-sync interface '{i_data.get('name')}' default_value"
                try:
                    result = unclean_value(default_val, type_hint, context=ctx)
                    # Interface item default_value ALWAYS requires 3-component
                    # vectors, even for 2D sockets (NodeSocketVector2D).
                    if (_is_vector_type(type_hint)
                            and isinstance(result, (list, tuple))
                            and len(result) == 2):
                        result = list(result) + [0.0]
                    try:
                        item.default_value = result
                    except (TypeError, AttributeError, ValueError, RuntimeError) as vec_exc:
                        # Some 2D interface sockets genuinely require 2 components.
                        if (_is_vector_type(type_hint)
                                and isinstance(result, (list, tuple))
                                and len(result) == 3
                                and "2 items" in str(vec_exc)):
                            item.default_value = result[:2]
                        else:
                            raise
                except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                    # Try secondary coercion
                    socket_type = i_data.get("bl_socket_idname") or i_data.get("socket_type") or "VALUE"
                    coerced = _coerce_interface_value(default_val, socket_type)
                    if coerced is not _SKIP:
                        try:
                            item.default_value = coerced
                        except Exception:
                            tracker.record(
                                f"Post-sync: could not set default_value on interface item "
                                f"'{i_data.get('name')}'",
                                level="DEBUG",
                            )
                    else:
                        tracker.record(
                            f"Post-sync: skipped default_value on interface item "
                            f"'{i_data.get('name')}' ({exc})",
                            level="DEBUG",
                        )

            # --- Also re-apply optional for non-Menu sockets ---
            if not is_menu:
                optional = props.get("optional")
                if optional is not None and hasattr(item, 'optional'):
                    try:
                        item.optional = optional
                    except Exception:
                        pass
                # The default_value write above re-clamps an out-of-range
                # max, so the serialized range is re-asserted here too.
                _repair_interface_range(item, props, tracker)

        except Exception:
            tracker.record(
                f"Post-sync: error processing interface item '{i_data.get('name')}'",
                level="DEBUG",
            )


# ---------------------------------------------------------------------------
# Step 5 helper: Re-apply Group node defaults
# ---------------------------------------------------------------------------

def _reapply_group_node_defaults(data: dict, node_map: dict,
                                  group_interface_maps: dict | None,
                                  tracker: ImportErrorTracker) -> None:
    """Re-apply default_value on Group node sockets after all other steps.

    After wiring (Step 3) and interface synchronisation (Step 4), Blender
    may have reset Group node socket default_values back to the interface
    defaults of the referenced subgroup.  This step re-applies the
    node-level defaults from the JSON data, ensuring that per-instance
    overrides are preserved.

    This is a targeted pass that ONLY processes group nodes (Geometry or
    Shader, by bl_idname), and ONLY sets default_value (no other
    properties).
    """
    if group_interface_maps is None:
        group_interface_maps = {}
    for node_data in data["nodes"]:
        node_name = node_data.get("name")
        if node_name not in node_map:
            continue
        node = node_map[node_name]

        # Only process Group nodes
        if not is_group_node_bl_idname(node.bl_idname):
            continue
        # Skip nodes without a referenced tree
        if not getattr(node, 'node_tree', None):
            continue

        ref_name = node.node_tree.name
        ref_map = group_interface_maps.get(ref_name, {})

        name_counts = {}
        for inp_data in node_data.get("inputs", []):
            raw_val = inp_data.get("default_value")
            if raw_val is None:
                continue
            sname = inp_data.get("name", "")
            sid = inp_data.get("identifier", "")
            nidx = name_counts.get(sname, 0)
            name_counts[sname] = nidx + 1
            # Resolve the socket by its UNIQUE identifier first: socket
            # names are frequently duplicated on the referenced interface
            # (e.g. two "Switch Target End" sockets), and a name match
            # would always hit the first one.  When the interface map is
            # unavailable (in-place rebuilds), disambiguate duplicates by
            # POSITION: the serialized record order matches the rebuild
            # socket order, so the Nth record maps to the Nth match.
            sock = None
            if ref_map and sid:
                mapped = ref_map.get(sid)
                if mapped:
                    sock = next(
                        (s for s in node.inputs if s.identifier == mapped), None,
                    )
            if sock is None:
                cands = [s for s in node.inputs if s.name == sname]
                if 0 <= nidx < len(cands):
                    sock = cands[nidx]
                elif cands:
                    sock = cands[0]
            if sock is None:
                continue
            if not hasattr(sock, 'default_value'):
                continue

            bl_id = getattr(sock, 'bl_idname', '') or ''
            ctx = f"Node '{node.name}' input '{sname}' (re-apply)"

            # Skip non-scalar sockets (Geometry, Object, etc.)
            if _is_non_scalar_type(bl_id):
                continue

            # Use the secondary coercion path which is safer and uses
            # the socket's ACTUAL bl_idname as ground truth.
            coerced = _coerce_to_socket_type(raw_val, sock, bl_id)
            if coerced is not _SKIP:
                # Skip the write when the value already matches (cheap
                # read; the write re-validates the whole tree).
                try:
                    if coerced == sock.default_value:
                        continue
                except (TypeError, AttributeError, ValueError, RuntimeError):
                    pass
                try:
                    sock.default_value = coerced
                except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                    tracker.record(
                        f"{ctx}: could not re-apply default_value: {exc}",
                        level="DEBUG",
                    )


def _reapply_interface_socket_hide(data: dict, node_map: dict,
                                   interface_map: dict,
                                   group_interface_maps: dict | None,
                                   tracker: ImportErrorTracker) -> None:
    """Re-apply socket ``hide`` on interface-driven sockets after step 5.

    The sockets of NodeGroupInput/NodeGroupOutput proxies and of Group nodes
    are re-synchronised by Blender whenever the interface changes during
    wiring and post-sync, which resets their per-instance ``hide`` state.
    This pass restores the serialized value on those sockets only (regular
    nodes keep the value applied in the earlier default pass).
    """
    if group_interface_maps is None:
        group_interface_maps = {}
    for node_data in data["nodes"]:
        node_name = node_data.get("name")
        if node_name not in node_map:
            continue
        node = node_map[node_name]
        blid = node.bl_idname
        if is_group_node_bl_idname(blid):
            ref_map = group_interface_maps.get(
                getattr(getattr(node, 'node_tree', None), 'name', ''), {})
        elif blid in ("NodeGroupInput", "NodeGroupOutput"):
            ref_map = interface_map or {}
        else:
            continue
        for direction, sockets in (("inputs", node.inputs),
                                   ("outputs", node.outputs)):
            name_counts = {}
            for s_data in node_data.get(direction, []):
                if "hide" not in s_data:
                    continue
                sname = s_data.get("name", "")
                sid = s_data.get("identifier", "")
                nidx = name_counts.get(sname, 0)
                name_counts[sname] = nidx + 1
                sock = None
                if ref_map and sid:
                    mapped = ref_map.get(sid)
                    if mapped:
                        sock = next((s for s in sockets
                                     if s.identifier == mapped), None)
                if sock is None:
                    cands = [s for s in sockets if s.name == sname]
                    if 0 <= nidx < len(cands):
                        sock = cands[nidx]
                    elif cands:
                        sock = cands[0]
                if sock is None or not hasattr(sock, "hide"):
                    continue
                try:
                    want = bool(s_data["hide"])
                    if bool(sock.hide) != want:
                        sock.hide = want
                except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                    tracker.record(
                        f"Node '{node_name}' {direction[:-1]} '{sname}': "
                        f"could not re-apply hide: {exc}", level="DEBUG")
                except Exception as exc:
                    tracker.record(
                        f"Node '{node_name}' {direction[:-1]} '{sname}': "
                        f"could not re-apply hide: {exc}", level="DEBUG")


# ---------------------------------------------------------------------------
# Step 6 helper: Final Menu defaults verification
# ---------------------------------------------------------------------------

def _final_menu_defaults_pass(ng, data: dict, interface_map: dict,
                              tracker: ImportErrorTracker) -> None:
    """Final verification and repair pass for Menu socket default_values.

    After all other steps (including _post_sync_interface and
    _reapply_group_node_defaults), this pass ensures that every
    NodeSocketMenu interface item has its correct default_value set.
    This is a safety net for timing issues where Blender's interface
    updates prevented earlier attempts from succeeding.

    The pass also handles node-level Menu sockets (inputs/outputs on
    Group nodes) whose default_value might not have been restored
    by the earlier steps.
    """
    if not (hasattr(ng, 'interface') and "interface_items" in data):
        return

    for i_data in data["interface_items"]:
        if i_data.get("item_type") != 'SOCKET':
            continue
        if i_data.get("socket_type", "") != 'NodeSocketMenu':
            continue

        props = i_data.get("properties", {})
        default_val = props.get("default_value")
        if default_val is None:
            default_val = i_data.get("default_value")
        if default_val is None or str(default_val) == "":
            continue

        old_item_id = i_data.get("identifier", "")
        new_item_id = interface_map.get(old_item_id, old_item_id)
        if not new_item_id:
            continue

        item = next(
            (x for x in ng.interface.items_tree
             if getattr(x, 'identifier', '') == new_item_id),
            None,
        )
        if not item or not hasattr(item, 'default_value'):
            continue

        # Check if default_value is already correct
        current_val = getattr(item, 'default_value', None)
        if str(current_val) == str(default_val):
            continue

        # If enum_items are empty, try to populate them from internal
        # nodes (MenuSwitch or Group nodes connected to Group Input)
        if hasattr(item, 'enum_items') and len(item.enum_items) == 0:
            _populate_enum_items_from_internal(ng, item, new_item_id, tracker)

        # Now try to set default_value
        if hasattr(item, 'enum_items') and len(item.enum_items) > 0:
            try:
                item.default_value = str(default_val)
            except Exception as e:
                tracker.record(
                    f"Final pass: could not set default_value on Menu "
                    f"'{i_data.get('name')}' (value={default_val!r}): {e} "
                    f"(enum_items={[ei.identifier for ei in item.enum_items]})",
                    level="DEBUG",
                )

    # --- Also verify node-level Menu socket default_values ---
    # Group node inputs of type NodeSocketMenu may not have been
    # handled by _reapply_group_node_defaults because that function
    # uses _coerce_to_socket_type which returns _SKIP for Menu types.
    for node_data in data["nodes"]:
        node_name = node_data.get("name")
        if node_name is None:
            continue
        # Find the node in the tree by name
        node = ng.nodes.get(node_name)
        if node is None:
            continue

        for direction, sockets in (("inputs", node.inputs),
                                   ("outputs", node.outputs)):
            for inp_data in node_data.get(direction, []):
                raw_val = inp_data.get("default_value")
                if raw_val is None:
                    continue
                sname = inp_data.get("name", "")
                sock = None
                for s in sockets:
                    if s.name == sname:
                        sock = s
                        break
                if sock is None:
                    continue
                bl_id = getattr(sock, 'bl_idname', '') or ''
                if bl_id != 'NodeSocketMenu':
                    continue
                if not hasattr(sock, 'default_value'):
                    continue

                # Try to set the string enum value on the Menu socket
                try:
                    sock.default_value = str(raw_val)
                except (TypeError, AttributeError, ValueError, RuntimeError):
                    # Socket might not have enum_items yet - skip silently
                    pass


# ---------------------------------------------------------------------------
# Main import logic
# ---------------------------------------------------------------------------

def json_group_closure(groups: dict, start: str) -> tuple[list[str], list[str]]:
    """Return the transitive dependency closure of a JSON group.

    Walks ``node_tree_reference`` links across the package *groups* (a
    unified ``node_groups`` dict or a single-group cache) depth-first,
    so the returned list orders dependencies before the groups that use
    them (post-order).  The second return value lists referenced groups
    that are NOT in the package — external references that cannot be
    imported and will be left unconnected.
    """
    ordered: list[str] = []
    external: list[str] = []
    visited: set[str] = set()

    def _visit(name: str) -> None:
        if name in visited:
            return
        visited.add(name)
        gdata = groups.get(name)
        if gdata is None:
            external.append(name)
            return
        for node in gdata.get("nodes", []):
            if not is_group_node_bl_idname(node.get("type")):
                continue
            ref = node.get("node_tree_reference")
            if ref and ref != name:
                _visit(ref)
        ordered.append(name)

    _visit(start)
    return ordered, external


def merge_derived_groups(json_cache: dict) -> dict:
    """Add each entry's ``derived_node_groups`` as lower-priority sources.

    Derived groups are the embedded copies of untracked dependencies; a
    real package entry always wins over a derived copy of the same name.
    Mutates and returns *json_cache* for chaining.
    """
    for name in list(json_cache):
        entry = json_cache.get(name)
        if not isinstance(entry, dict):
            continue
        derived = entry.get("derived_node_groups")
        if not isinstance(derived, dict):
            continue
        for d_name, d_data in derived.items():
            if (d_name and isinstance(d_data, dict)
                    and d_name not in json_cache):
                json_cache[d_name] = d_data
    return json_cache


def backup_group_tree(tree, backup_dir: str) -> str:
    """Write a restorable standalone copy before overwriting *tree*.

    ``backup_dir`` may be absolute or ``//``-relative.  The extension is
    ``.pre-import.json.bak`` (not ``.json``) so folder scans and
    ``gnt_check`` never pick the backup up as a recipe.  Raises if the
    copy cannot be written; callers must not overwrite in that case.
    """
    if not backup_dir:
        raise RuntimeError("No backup directory")
    directory = (bpy.path.abspath(backup_dir)
                 if backup_dir.startswith("//")
                 else os.path.abspath(backup_dir))
    os.makedirs(directory, exist_ok=True)
    stem = sanitize_filename(tree.name, fallback="group")
    path = os.path.join(directory, stem + ".pre-import.json.bak")
    data = serialize_node_tree(tree, derived=False, assign_uids=False)
    write_json_file(path, data)
    return path


def import_node_tree_recursive(
    data: dict,
    json_cache: dict,
    group_interface_maps: dict | None = None,
    context=None,
    tracker: ImportErrorTracker | None = None,
    _visiting: set | None = None,
    *,
    overwrite_existing: bool | None = None,
    backup_dir: str | None = None,
):
    """Reconstruct a node tree from its JSON representation.

    Synchronous wrapper around ``_import_node_tree_gen``: consumes the
    generator to completion and returns the created node tree.  The
    generator form exists so that the Batch Import modal can process a
    group in chunks and repaint the UI between chunks.

    Parameters
    ----------
    data : dict
        Serialized node tree data (as produced by ``serialize_node_tree``).
    json_cache : dict
        Cache of all serialized trees (name → data) for dependency resolution.
        Callers that import several groups in a loop MUST skip groups that
        are already present (``if bpy.data.node_groups.get(name): continue``)
        unless they pass ``overwrite_existing=True``: rebuilding an existing
        tree renumbers its interface identifiers and would break the links
        already wired from the groups imported before.
    group_interface_maps : dict, optional
        Translation table shared by the WHOLE batch: group name ->
        ``{old_identifier: new_identifier}``.  For every tree it rebuilds
        the importer records the identifiers it assigned (old JSON
        identifier -> Blender identifier), and parent groups use those maps
        to translate the identifiers stored in their own links.  Callers
        must pass ONE dict and keep it for the entire batch; clearing it
        between groups (``maps[name] = {}``) makes later parents wire their
        links to identifiers that no longer exist, silently losing or
        misrouting connections (measured: 22/41 groups rebuild correctly
        with a cleared map, 41/41 with the accumulated one).  When a
        referenced group has no entry, the importer falls back to
        positional socket matching, which is only safe when that tree kept
        its serialized identifiers (typically because it already existed
        and was skipped).
    context : Blender context, optional
        Used for status bar updates.
    tracker : ImportErrorTracker, optional
        Error tracker for this import operation.  If *None*, a fresh one
        is created internally.
    overwrite_existing : bool or None, optional (keyword-only)
        Controls rebuilding a tree that already exists.  ``None`` (default)
        keeps the historical behavior and emits a ``UserWarning``; ``True``
        snapshots and restores the external connections of consumer groups
        around the rebuild; ``False`` raises ``RuntimeError`` instead of
        rebuilding.  The hard default (``False``) is planned for 0.5.0.
    backup_dir : str, optional (keyword-only)
        When set and the tree already exists, write a restorable
        ``<name>.pre-import.json.bak`` before rebuilding.  If the backup
        cannot be written, the rebuild is aborted.

    Raises
    ------
    RuntimeError
        When the tree exists and *overwrite_existing* is ``False``.

    Warns
    -----
    UserWarning
        When the tree exists and *overwrite_existing* is ``None``: the
        rebuild renumbers the interface and breaks links from consumer
        groups that were not snapshotted.

    Notes
    -----
    Importing a package (several JSONs) needs three things this low-level
    function cannot enforce on its own: children before parents
    (``operators.dependency_ordered_names``), skipping trees that already
    exist, and one accumulated ``group_interface_maps`` for the whole
    loop.  ``operators.import_package`` implements that recipe (and the
    background branch of ``gn.import_batch_json`` uses it);
    ``scripts/import_all_json.py`` is the headless CLI on top of it.
    """
    name = data.get("name")
    existing = bpy.data.node_groups.get(name) if name else None
    if existing is not None:
        if overwrite_existing is False:
            raise RuntimeError(
                f"Group '{name}' already exists. Pass "
                "overwrite_existing=True to rebuild it (external consumer "
                "links are saved and restored), or skip it and sync it with "
                "operators.import_package(..., overwrite_existing=True)."
            )
        if overwrite_existing is None:
            warnings.warn(
                f"Group '{name}' already exists: rebuilding it in place "
                "renumbers its interface and can break links from consumer "
                "groups. Pass overwrite_existing=True to snapshot/restore "
                "them, or use operators.import_package(..., "
                "overwrite_existing=True).",
                UserWarning, stacklevel=2,
            )
    if existing is not None and backup_dir:
        backup_group_tree(existing, backup_dir)
    saved = None
    if existing is not None and overwrite_existing:
        from .sync_manager import SyncManager
        saved = SyncManager._save_external_connections(name)
    holder: dict = {}
    try:
        for _frac, _msg in _import_node_tree_gen(
            data, json_cache, group_interface_maps, context, tracker, holder,
            _visiting,
        ):
            pass
    finally:
        if saved is not None:
            try:
                from .sync_manager import SyncManager
                SyncManager._restore_external_connections(name, saved)
            except Exception:
                pass
    return holder.get("tree")


def _tree_is_unreferenced(tree) -> bool:
    """True when no node (anywhere) points at *tree*.

    ``tree.users`` is NOT usable for custom group nodes: the tree their
    ``init`` created keeps a phantom user count of 1 for the whole
    session even after the node switched away or was deleted (verified
    on 5.1/5.2), so the file itself is the source of truth.
    """
    for ng in bpy.data.node_groups:
        for node in ng.nodes:
            if getattr(node, "node_tree", None) is tree:
                return False
    for coll in (bpy.data.materials, bpy.data.worlds):
        for owner in coll:
            owner_tree = getattr(owner, "node_tree", None)
            if owner_tree is None:
                continue
            for node in owner_tree.nodes:
                if getattr(node, "node_tree", None) is tree:
                    return False
    return True


def _rebuild_custom_inner_tree(node, inner_data: dict, json_cache: dict,
                               group_interface_maps, context, tracker,
                               visiting: set) -> bool:
    """Rebuild the per-instance inner tree of a custom group node.

    Custom group classes create their inner tree in ``init``; the JSON
    carries the edited content.  The saved tree is rebuilt over a fresh
    datablock, assigned to the node, and the tree the class just
    generated is removed (only when users-free) so the per-instance
    content wins and no orphan accumulates (decision 2026-10-15).
    Returns True when the node ended up with the rebuilt content.
    """
    fresh = getattr(node, "node_tree", None)
    wanted = inner_data.get("name") or (fresh.name if fresh is not None else "")
    tree_type = inner_data.get("tree_type", "GeometryNodeTree")
    try:
        rebuilt = bpy.data.node_groups.new(wanted or "CustomGroupTree",
                                           tree_type)
    except Exception as exc:
        tracker.record(
            f"Node '{node.name}': could not create inner tree "
            f"'{wanted}': {exc}", level="WARN")
        return False
    try:
        node.node_tree = rebuilt
    except Exception as exc:
        tracker.record(
            f"Node '{node.name}': could not assign the restored inner "
            f"tree: {exc}", level="WARN")
        try:
            if rebuilt.users == 0:
                bpy.data.node_groups.remove(rebuilt)
        except Exception:
            pass
        return False

    holder = {}
    for _frac, _msg in _import_node_tree_gen(
            inner_data, json_cache, group_interface_maps, context, tracker,
            holder, set(visiting), target_tree=rebuilt):
        pass

    # Drop the class-generated tree once nothing references it.
    if fresh is not None and fresh is not rebuilt:
        try:
            if _tree_is_unreferenced(fresh):
                bpy.data.node_groups.remove(fresh)
        except Exception:
            pass
    # Same for leftovers holding the wanted name (an orphan left by the
    # in-place node rebuild) — keeps names canonical across successive
    # pulls instead of drifting to .001/.002.
    if wanted:
        stale = bpy.data.node_groups.get(wanted)
        if (stale is not None and stale is not rebuilt
                and _tree_is_unreferenced(stale)):
            try:
                bpy.data.node_groups.remove(stale)
            except Exception:
                pass
        if bpy.data.node_groups.get(wanted) is None:
            try:
                rebuilt.name = wanted
            except Exception:
                pass
    return True


def _apply_compositor_scenes(tree, data: dict, tracker) -> None:
    """Assign the rebuilt compositor group to the scenes that used it.

    ``compositor_scenes`` is an informational owner reference written by
    the serializer for ``CompositorNodeTree`` groups (5.0+).  Assignment
    is non-destructive: a scene that already uses a different, valid
    group keeps it.  A scene without a compositor (or pointing at a
    missing datablock) gets the rebuilt group.  Scenes are never created.
    """
    names = data.get("compositor_scenes")
    if not isinstance(names, list):
        return
    if getattr(tree, "bl_idname", "") != "CompositorNodeTree":
        return
    for scene_name in names:
        if not isinstance(scene_name, str) or not scene_name:
            continue
        scene = bpy.data.scenes.get(scene_name)
        if scene is None:
            tracker.record(
                f"Tree '{tree.name}': scene '{scene_name}' does not exist - "
                f"compositor group not assigned", level="NOTICE")
            continue
        if not hasattr(scene, "compositing_node_group"):
            continue
        try:
            current = scene.compositing_node_group
        except Exception:
            current = None
        if current == tree:
            continue
        if current is not None:
            try:
                current_missing = bpy.data.node_groups.get(current.name) is None
            except Exception:
                current_missing = True
            if not current_missing:
                tracker.record(
                    f"Tree '{tree.name}': scene '{scene_name}' keeps its "
                    f"compositor group '{current.name}'", level="DEBUG")
                continue
        try:
            scene.compositing_node_group = tree
            tracker.record(
                f"Scene '{scene_name}' now uses compositor group "
                f"'{tree.name}'", level="NOTICE")
        except Exception as exc:
            tracker.record(
                f"Scene '{scene_name}': could not assign compositor group "
                f"'{tree.name}': {exc}", level="WARN")


def _import_node_tree_gen(
    data: dict,
    json_cache: dict,
    group_interface_maps: dict | None = None,
    context=None,
    tracker: ImportErrorTracker | None = None,
    holder: dict | None = None,
    _visiting: set | None = None,
    target_tree=None,
):
    """Reconstruct a node tree from its JSON representation (generator).

    Same logic as the synchronous wrapper, but yields ``(fraction, message)``
    progress tuples at phase boundaries and every ~25 nodes so a modal
    driver can repaint the UI between chunks.  The created tree is stored
    in ``holder["tree"]``.

    ``target_tree`` rebuilds that exact datablock instead of looking the
    tree up by ``data["name"]`` (embedded trees: the owner's node_tree,
    whose datablock name may differ from the owner name or collide with a
    group's name).
    """
    if tracker is None:
        tracker = ImportErrorTracker()
    if group_interface_maps is None:
        group_interface_maps = {}
    if holder is None:
        holder = {}
    if _visiting is None:
        _visiting = set()

    name = data["name"]

    if name in _visiting:
        tracker.record(
            f"Cyclic group reference detected at '{name}' — import stopped")
        return
    _visiting.add(name)

    # Referenced Text datablocks (OSL scripts): restore BEFORE the nodes
    # so script references resolve during property application and the
    # Script node can parse its sockets.  JSON wins over local edits
    # (Pull semantics, decision 2026-10-15); a differing local text is
    # reported.
    texts = data.get("texts")
    if isinstance(texts, dict):
        for t_name in sorted(texts):
            raw = texts[t_name]
            content = raw.get("text") if isinstance(raw, dict) else raw
            if not isinstance(content, str):
                continue
            try:
                text = bpy.data.texts.get(t_name)
                if text is None:
                    text = bpy.data.texts.new(t_name)
                    text.write(content)
                elif text.as_string() != content:
                    text.clear()
                    text.write(content)
                    tracker.record(
                        f"Text '{t_name}' updated from JSON (local content "
                        f"overwritten)", level="WARN")
                text.use_fake_user = True
            except Exception as exc:
                tracker.record(
                    f"Text '{t_name}': could not restore from JSON: {exc}",
                    level="WARN")

    if context:
        context.workspace.status_text_set(f"Rebuilding: {name}...")

    # Resolve dependencies
    for node_data in data["nodes"]:
        if is_group_node_bl_idname(node_data["type"]):
            ref_name = node_data.get("node_tree_reference")
            if ref_name and ref_name in json_cache and not bpy.data.node_groups.get(ref_name):
                import_node_tree_recursive(
                    json_cache[ref_name], json_cache, group_interface_maps, context, tracker,
                    _visiting,
                )

    # Get or create the node tree
    if target_tree is not None:
        ng = target_tree
    else:
        ng = bpy.data.node_groups.get(name)
    wanted_type = data.get("tree_type", "GeometryNodeTree")
    if ng is not None and getattr(ng, "bl_idname", wanted_type) != wanted_type:
        tracker.record(
            f"Tree '{name}': type mismatch (.blend has {ng.bl_idname}, "
            f"package has {wanted_type}) - import skipped")
        return
    mod_snapshots = None
    bake_snapshots = None
    old_iface_items = None
    if ng:
        # Modifier inputs are keyed by interface-socket identifier; the
        # rebuild below renumbers them, so capture the values first and
        # restore them once the new interface exists.
        mod_snapshots, old_iface_items = snapshot_modifier_inputs(ng)
        bake_snapshots = snapshot_modifier_bakes(ng)
        for node in ng.nodes:
            ng.nodes.remove(node)
        if hasattr(ng, 'interface'):
            for item in list(ng.interface.items_tree):
                if item is not None:
                    ng.interface.remove(item)
        else:
            ng.inputs.clear()
            ng.outputs.clear()
    else:
        ng = bpy.data.node_groups.new(name, wanted_type)

    # Apply tree-level properties
    for prop_name, prop_val in data.get("tree_properties", {}).items():
        if prop_name in ("use_fake_user", "use_extra_user"):
            # File-management flags, not content (excluded from the
            # canonical hash): the fake user is forced below so that
            # imported groups survive save/reload.
            continue
        try:
            ctx = f"Tree '{name}' property '{prop_name}'"
            setattr(ng, prop_name, unclean_value(prop_val, context=ctx))
        except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
            tracker.record(f"Tree '{name}': could not set property '{prop_name}': {exc}", level="DEBUG")
            _log.debug(f"[DEFAULT_VALUE] Tree '{name}' property '{prop_name}': "
                  f"kept Blender default (assignment failed: {exc})")

    _apply_custom_properties(ng, data.get("custom_properties"), f"Tree '{name}'", tracker)

    # Blender does NOT persist zero-user node groups across save/reload;
    # an imported group must survive the save, so give it a fake user.
    # (The canonical hash excludes use_fake_user, so sync is unaffected.)
    # Embedded trees (target_tree: owned by a material/world) are kept
    # alive by their owner and do not need it.
    if target_tree is None:
        try:
            ng.use_fake_user = True
        except Exception:
            pass

    # --- Interface ---
    interface_map = {}
    yield (0.05, "interface")
    _rebuild_interface(ng, data, interface_map, tracker)

    if group_interface_maps is not None:
        group_interface_maps[name] = interface_map

    # --- Step 1: Node creation ---
    node_map = {}
    zone_socket_remap = {}

    total_nodes = len(data["nodes"]) or 1
    for ni, node_data in enumerate(data["nodes"]):
        if ni % 10 == 0:
            frac = 0.05 + 0.40 * min(ni / total_nodes, 1.0)
            yield (frac, f"nodes {ni}/{total_nodes}")
        node_name = node_data.get("name")
        node_type = node_data.get("type")
        new_node = None

        if node_name in node_map:
            new_node = node_map[node_name]
        else:
            try:
                new_node = ng.nodes.new(node_type)
            except RuntimeError as e:
                tracker.record(f"Failed to create node '{node_name}' (Type: {node_type}): {e}")
                continue
            except Exception as e:
                tracker.record(f"Unexpected error creating node '{node_name}': {e}", level="CRITICAL")
                continue
            new_node.name = node_name
            node_map[node_name] = new_node

        if new_node is None:
            continue

        # Type-specific configuration
        _configure_special_node(new_node, node_data, node_type, zone_socket_remap, tracker)

        # Location, label, and generic properties
        if "location" in node_data:
            new_node.location = node_data["location"]
        if "label" in node_data:
            new_node.label = node_data["label"]

        node_props = node_data.get("properties", {})
        # Enum writes can reset state that depends on them (ShaderNodeScript
        # and ShaderNodeTexIES 'mode' clears script/filepath), so enum
        # properties are applied FIRST and the remaining properties after
        # them; the order within each group stays the serialized RNA order.
        rna_props = {p.identifier: p for p in new_node.bl_rna.properties}
        ordered_props = sorted(
            node_props.items(),
            key=lambda kv: 0 if (kv[0] in rna_props
                                 and rna_props[kv[0]].type == 'ENUM') else 1,
        )
        for prop_name, prop_val in ordered_props:
            if isinstance(prop_val, dict) and "__struct__" in prop_val:
                _restore_struct_prop(new_node, prop_name, prop_val, tracker)
                continue
            try:
                ctx = f"Node '{new_node.name}' property '{prop_name}'"
                final_val = unclean_value(prop_val, context=ctx)
                if prop_name == 'color' and isinstance(final_val, (list, tuple)) and len(final_val) == 4:
                    final_val = list(final_val[:3])
                # Skip the write when the current value already matches
                # (reads are O(1); some property writes on Blender 5.1+,
                # e.g. mute, re-validate the whole tree like socket writes).
                try:
                    if getattr(new_node, prop_name) == final_val:
                        # An unresolved Image/Text ref reads as None == the
                        # (also None) final value: still needs a placeholder.
                        _restore_missing_ref_placeholder(new_node, prop_name,
                                                         prop_val, tracker)
                        continue
                except (TypeError, AttributeError, ValueError, RuntimeError):
                    pass
                setattr(new_node, prop_name, final_val)
                _restore_missing_ref_placeholder(new_node, prop_name,
                                                 prop_val, tracker)
            except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                # If the value is a dict (serialized data-block), try to
                # resolve it directly via bpy.data and assign the result.
                if isinstance(prop_val, dict) and "name" in prop_val:
                    resolved = unclean_value(prop_val, context=ctx)
                    if resolved is not None and not isinstance(resolved, dict):
                        try:
                            setattr(new_node, prop_name, resolved)
                            continue
                        except (TypeError, AttributeError, ValueError, RuntimeError):
                            pass
                tracker.record(
                    f"Node '{new_node.name}': could not set property '{prop_name}': {exc}",
                    level="DEBUG",
                )

        _apply_custom_properties(new_node, node_data.get("custom_properties"),
                                 f"Node '{new_node.name}'", tracker)

        if isinstance(node_data.get("inner_tree"), dict):
            # Third-party custom group class: restore its per-instance
            # inner tree (checked before the name-reference path because
            # suffix-named custom classes also match is_group_node_bl_idname).
            _rebuild_custom_inner_tree(new_node, node_data["inner_tree"],
                                       json_cache, group_interface_maps,
                                       context, tracker, _visiting)
        elif is_group_node_bl_idname(node_type):
            ref_name = node_data.get("node_tree_reference")
            if ref_name:
                ref_tree = bpy.data.node_groups.get(ref_name)
                if ref_tree:
                    new_node.node_tree = ref_tree

        if node_type == "ShaderNodeScript":
            # The Script node's sockets are derived from the OSL source:
            # nudge the parse so they materialize before the socket
            # defaults and link passes run (best effort — parsing needs
            # the Cycles OSL front-end; the link pass reports whatever is
            # still missing).
            try:
                new_node.update()
            except Exception:
                pass

    # --- Step 1.3: Zone pairing ---
    # Zone pairs are established with pair_with_output() (a direct RNA
    # call — no operator, no Node Editor area) once every node exists.
    # The output's dynamic items were populated during creation, so the
    # input node's socket set is complete right after pairing — before
    # defaults and links run.  Legacy data without pairing info leaves
    # the nodes unpaired (as standalone nodes).
    for node_data in data["nodes"]:
        node_type = node_data.get("type")
        if node_type not in ZONE_INPUTS:
            continue
        n_in = node_map.get(node_data.get("name"))
        if n_in is None:
            continue
        out_name = node_data.get("zone_paired_node")
        n_out = node_map.get(out_name) if out_name else None
        if n_out is not None:
            try:
                paired_ok = n_in.pair_with_output(n_out)
            except Exception as exc:
                paired_ok = False
                tracker.record(f"Zone '{node_data.get('name')}': pair_with_output raised {exc}",
                               level="WARN")
            if not paired_ok:
                tracker.record(f"Zone '{node_data.get('name')}': pair_with_output failed",
                               level="WARN")
        map_dynamic_sockets(node_data, n_in, zone_socket_remap, node_data.get("name"))
        if n_out is not None:
            out_data = next((nd for nd in data["nodes"] if nd["name"] == out_name), None)
            if out_data is not None:
                map_dynamic_sockets(out_data, n_out, zone_socket_remap, out_name)

    # --- Step 1.5: Frame parenting ---
    # Deferred until every node exists: the parent frame may be
    # serialized AFTER its children.  Parenting converts the child's
    # absolute location to the frame's local space, so the visual
    # position is preserved.
    for node_data in data["nodes"]:
        pname = node_data.get("parent")
        if not pname:
            continue
        child = node_map.get(node_data.get("name"))
        parent_node = node_map.get(pname)
        if child is not None and parent_node is not None:
            try:
                child.parent = parent_node
            except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                tracker.record(
                    f"Node '{node_data.get('name')}': could not set parent "
                    f"'{pname}': {exc}",
                    level="DEBUG",
                )
        elif pname not in node_map:
            tracker.record(
                f"Node '{node_data.get('name')}': parent frame '{pname}' "
                f"not found in the package",
                level="DEBUG",
            )

    uid_map = data.get("node_uids")
    if isinstance(uid_map, dict):
        for node_name, uid in uid_map.items():
            node = node_map.get(node_name)
            if node is not None and isinstance(uid, str) and uid:
                node[NODE_UID_PROP] = uid
    ensure_node_uids(ng)

    # --- Step 2: Default values ---
    yield (0.45, "defaults")
    for _prog in _apply_default_values_gen(data, node_map, zone_socket_remap, tracker, holder):
        yield _prog
    deferred_string_defaults = holder.get("deferred_string_defaults", [])

    # --- Step 3: Wiring ---
    yield (0.70, "links")
    for _prog in _wire_links_gen(ng, data, node_map, interface_map, group_interface_maps,
                                 zone_socket_remap, tracker, holder):
        yield _prog

    # --- Step 3.5: Retry deferred string defaults ---
    # After wiring, the referenced group's interface is fully built and
    # Blender may have propagated the correct socket types to Group nodes.
    # We retry the string defaults by looking up the socket FRESH from the
    # node (not using the old socket reference, which may have been
    # invalidated by interface updates).
    #
    # IMPORTANT: We do NOT unset/re-set node_tree to force a refresh,
    # because node.node_tree = None destroys all sockets and invalidates
    # any connected links, which can cause Blender to crash (segfault)
    # when the C-level link pointers become dangling.
    for sock, raw_val, serialized_bl_id, ctx in deferred_string_defaults:
        # The saved 'sock' reference may be stale after wiring (Blender
        # may have rebuilt the node's sockets).  Re-lookup by node+name.
        node = getattr(sock, 'node', None) if sock is not None else None
        if node is None:
            continue

        # Find the socket fresh from the node's current inputs
        sock_name = getattr(sock, 'name', '')
        fresh_sock = None
        for s in node.inputs:
            if s.name == sock_name:
                fresh_sock = s
                break
        if fresh_sock is None:
            tracker.record(
                f"{ctx}: deferred string default skipped (socket no longer exists)",
                level="DEBUG",
            )
            continue

        current_bl_id = getattr(fresh_sock, 'bl_idname', '') or ''

        if _is_string_type(current_bl_id):
            # Socket type has been corrected — assign the string value
            try:
                fresh_sock.default_value = raw_val
            except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                tracker.record(
                    f"{ctx}: deferred string default could not be set "
                    f"(runtime type={current_bl_id}): {exc}",
                    level="DEBUG",
                )
        else:
            # Socket type is still NOT String.  The serialized type was
            # String but Blender gave us a different type (e.g.
            # NodeSocketFloatFactor, NodeSocketInt, NodeSocketBool).
            # Direct string assignment would crash (ACCESS_VIOLATION),
            # but we can try to COERCE the value to the runtime type.
            # This handles cases like serialized string "1" that should
            # become int 1 or float 1.0 on the actual socket.
            coerced = _coerce_to_socket_type(raw_val, fresh_sock, current_bl_id)
            if coerced is not _SKIP:
                try:
                    fresh_sock.default_value = coerced
                    tracker.record(
                        f"{ctx}: deferred string default coerced from "
                        f"string to {type(coerced).__name__} for runtime "
                        f"type {current_bl_id}",
                        level="DEBUG",
                    )
                except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                    tracker.record(
                        f"{ctx}: deferred string default could not be set "
                        f"(coerced to {type(coerced).__name__}, "
                        f"runtime type={current_bl_id}): {exc}",
                        level="DEBUG",
                    )
            else:
                # Value is genuinely non-coercible (e.g. "Knot" → int)
                tracker.record(
                    f"{ctx}: deferred string default skipped — "
                    f"socket type is {current_bl_id}, value cannot be coerced "
                    f"from string",
                    level="DEBUG",
                )

    # --- Step 4: Post-synchronisation of interface ---
    yield (0.92, "post-sync")
    _post_sync_interface(ng, data, interface_map, tracker)

    # --- Step 5: Re-apply Group node default values ---
    # After wiring and interface synchronisation, Blender may have reset
    # Group node socket default_values back to the interface defaults of
    # the referenced subgroup.  This step re-applies the node-level
    # defaults from the JSON data, ensuring that per-instance overrides
    # (like Self Side = 1 instead of the interface default 0) are
    # preserved.
    _reapply_group_node_defaults(data, node_map, group_interface_maps, tracker)

    # --- Step 5b: Re-apply hide on interface-driven sockets ---
    # NodeGroupInput/Output proxies and Group node sockets are re-synced by
    # Blender during interface changes, which resets their per-instance
    # ``hide`` state (observed on 7 real groups, 2026-10-10).
    _reapply_interface_socket_hide(data, node_map, interface_map,
                                   group_interface_maps, tracker)

    # --- Step 6: Final Menu defaults verification ---
    # Safety net for NodeSocketMenu default_values that weren't set by
    # earlier steps due to Blender's interface timing issues.  This pass
    # verifies all Menu interface items and node-level Menu sockets,
    # and attempts to set any remaining default_values.
    _final_menu_defaults_pass(ng, data, interface_map, tracker)

    # --- Step 7: Modifier inputs surviving the interface rebuild ---
    if mod_snapshots:
        remap = build_identifier_remap(old_iface_items, ng)
        restored = restore_modifier_inputs(mod_snapshots, remap)
        if restored:
            tracker.record(
                f"Restored {restored} modifier input(s) after rebuilding "
                f"'{name}'", level="DEBUG",
            )
        changed, unmatched = remap_modifier_animation(mod_snapshots, remap)
        if changed:
            tracker.record(
                f"Remapped {changed} modifier animation path(s) after "
                f"rebuilding '{name}'", level="DEBUG",
            )
        for obj_name, path in unmatched:
            tracker.record(
                f"Animation on '{obj_name}' references a modifier input "
                f"removed from '{name}' ({path}); the curve was left "
                "untouched", level="WARN",
            )

    # --- Step 7b: Modifier bake metadata surviving the node rebuild ---
    if bake_snapshots:
        restored_bakes = restore_modifier_bakes(bake_snapshots)
        if restored_bakes:
            tracker.record(
                f"Restored {restored_bakes} bake setting(s) after rebuilding "
                f"'{name}'", level="DEBUG",
            )

    # --- Step 8: Scene owner references (compositor, 5.0+) ---
    _apply_compositor_scenes(ng, data, tracker)

    _log.debug(f"[OK] Reconstruction of node '{name}' completed.")
    yield (1.0, "done")
    holder["tree"] = ng


# ---------------------------------------------------------------------------
# Embedded trees (owner-aware tracking: materials, worlds)
# ---------------------------------------------------------------------------

_EMBEDDED_COLLECTIONS = {
    "material": "materials",
    "world": "worlds",
}


def ensure_embedded_owner(kind: str, name: str, tracker) -> object | None:
    """Return (creating if needed) the owner datablock of an embedded tree.

    A missing material/world is created so a clone from a package can
    start from nothing; the tracker gets a WARN because only the node
    tree and the curated owner settings travel in JSON — the rest of the
    datablock state (users, asset data, preview, ...) does not.
    """
    coll_name = _EMBEDDED_COLLECTIONS.get(kind)
    if coll_name is None:
        tracker.record(f"Unknown embedded-tree kind '{kind}'")
        return None
    coll = getattr(bpy.data, coll_name)
    owner = coll.get(name)
    if owner is not None:
        return owner
    try:
        owner = coll.new(name)
    except Exception as exc:
        tracker.record(f"Could not create {kind} '{name}': {exc}")
        return None
    tracker.record(
        f"{kind.capitalize()} '{name}' did not exist — created (only its "
        f"node tree and the versioned settings are restored)", level="NOTICE")
    return owner


def apply_owner_settings(owner, kind: str, settings, tracker) -> None:
    """Restore the curated datablock settings and custom props of an owner."""
    if not isinstance(settings, dict):
        return
    props = settings.get("properties")
    if isinstance(props, dict):
        for pid, val in props.items():
            if not hasattr(owner, pid):
                tracker.record(
                    f"{kind.capitalize()} '{owner.name}': setting '{pid}' "
                    f"does not exist in this Blender version — skipped",
                    level="DEBUG")
                continue
            try:
                ctx = f"{kind.capitalize()} '{owner.name}' property '{pid}'"
                setattr(owner, pid, unclean_value(val, context=ctx))
            except (TypeError, AttributeError, ValueError, RuntimeError) as exc:
                tracker.record(
                    f"{kind.capitalize()} '{owner.name}': could not set "
                    f"property '{pid}': {exc}", level="DEBUG")
    _apply_custom_properties(owner, settings.get("custom_properties"),
                             f"{kind.capitalize()} '{owner.name}'", tracker)


def import_embedded_entry(entry: dict, kind: str, json_cache: dict,
                          context=None, tracker=None,
                          group_interface_maps: dict | None = None):
    """Rebuild one embedded tree (and its owner) from a package entry.

    The owner is created when missing (NOTICE); the tree is rebuilt in
    place (``target_tree``) so datablock-name collisions with groups are
    irrelevant; the curated owner settings are applied after the tree.

    ``group_interface_maps`` must be the ACCUMULATED map of every group
    rebuilt in this import (the modal keeps one for the whole operation):
    the material/world links into those groups carry pre-rebuild socket
    identifiers, and without the map a recycled id silently rewires the
    link to a neighbouring socket.  Returns the owner, or None when it
    cannot be resolved.
    """
    if tracker is None:
        tracker = ImportErrorTracker()
    if group_interface_maps is None:
        group_interface_maps = {}
    name = entry.get("name") or ""
    owner = ensure_embedded_owner(kind, name, tracker)
    if owner is None:
        return None
    if not getattr(owner, "use_nodes", False):
        try:
            owner.use_nodes = True
        except Exception:
            pass
    tree = getattr(owner, "node_tree", None)
    if tree is None:
        tracker.record(
            f"{kind.capitalize()} '{name}': no node tree after enabling "
            f"nodes — skipped")
        return None
    holder = {}
    for _frac, _msg in _import_node_tree_gen(
            entry, json_cache, group_interface_maps, context, tracker, holder,
            target_tree=tree):
        pass
    apply_owner_settings(owner, kind, entry.get("owner_settings"), tracker)
    return owner
