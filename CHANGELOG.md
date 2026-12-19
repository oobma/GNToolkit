# Changelog

All notable changes to this project are documented in this file.

## [Unreleased]

### Fixed

- **Blender 5.3 `Combine List` round-trips.** `GeometryNodeCombineList` keeps
  its list items in a collection: the `Item_N` input sockets are generated
  from `data_type`, and Blender does NOT compact their identifiers when an
  item is removed (a real export carries `Item_0` + `Item_4` on the same
  node). The importer now sets `data_type`, recreates one item per serialized
  `Item_*` input and maps the old identifiers to the new sockets by name and
  type; the node type is in `_VOLATILE_TYPES`, so defaults and links are
  matched the same way. Without this, a 5.3 package imported "successfully"
  but the extra items vanished: `SP - Arc from Line` and `SP - Queen
  Surface` lost `Item_1..N` sockets, their values and their links (SurfacePsycho
  0.11.0, 627 groups: 624/627 canonical hashes).
- **Group-node sockets that repeat a name across types resolve to the right
  socket.** The group-link fix of 0.4.5 counted the occurrence across every
  same-named socket, then indexed the list filtered by name+type: the index
  went out of range and fell back to the FIRST socket of that type, so a
  later `links.new()` silently replaced an earlier link. SurfacePsycho's
  `SP - Blend Surface [Intern]` interface has eight INPUT sockets named
  `Output` of five types; importing `SP - Blend Surfaces` dropped 3 of its 21
  links to that group (and the same index offset is fixed for the restored
  default values of group-like nodes). Round-trip of the 627-group SP 0.11.0
  package: **627/627** canonical hashes, 0 warnings. Regression:
  `tests/test_combine_list_roundtrip.py` (38 checks, Blender 5.3).

## [0.4.5] - 2026-11-30

### Fixed

- **Group-node links survive interface renumbering.** Links into or out of
  a Group node are resolved by socket **name** (with the occurrence index
  disambiguating duplicated names) before their serialized identifier.
  Rebuilding a referenced group recreates its interface from scratch, so
  an identifier written by a parent JSON from another numbering generation
  could match a DIFFERENT socket and silently cross-wire the tree (real
  case: a G3 solver read `UV_Su <- Suv` and computed `D3 = 0`; the
  canonical hash, which compares links by name, did not see the rewiring
  because the round-trip check imported the file alone). The identifier is
  still the fallback for renamed sockets (which keep it). Regression:
  `tests/test_group_link_ids.py` (16 checks, Blender 5.1/5.2).
- **Renaming a tracked entry no longer leaves the package key stale.**
  Save moves the package key from the old name to the new one, updates
  the metadata and repairs a package left inconsistent by an earlier
  rename. A collision or an external JSON edit still blocks the write;
  consumers that still reference the old name are counted in the Save
  report (their JSON is not rewritten automatically).
- **Save As writes the sidecar at the new path.** A saved copy no longer
  opens as untracked just because the metadata was already clean.
- **Loading or saving no longer marks the .blend as modified.** The
  in-.blend metadata fallback is written in `save_pre` (part of the
  save) instead of after load/save, which used to leave the dirty flag
  on without a user edit.
- **Stage + Commit in the same action.** Stage writes the real index
  before returning, so the immediate commit no longer reports "Nothing
  staged" while the queued stage job is still pending.
- **Folder-tracked entries stay by reference.** A group tracked from a
  per-group folder whose JSON carries no dependency copies is measured
  without its external dependencies. Tracking, status, Save, Save All,
  Save Modified and Pull now share one rule, so the first Refresh no
  longer reports a false "Changed in JSON" and a Save no longer embeds
  the whole dependency set into the entry. Track from folder also records
  the hash-algorithm version in the sidecar again: a missing field made
  the next status pass re-measure with the embed default and store a
  poisoned baseline (and also left both sides marked "changed").
- **Untracked dependency warnings are policy-aware.** Dependencies of a
  reference entry are reported as external references instead of groups
  that were "NOT saved".

### Added

- **Stale package warning.** A package/folder import compares every Group
  node's socket identifiers with the interface of the referenced entry and
  reports, before rebuilding, `Group 'X': N socket identifier(s) are not in
  the interface of 'Y' (...) - the JSON pair is out of sync (re-save the
  parent)` as a `WARN`. Links whose translated identifier points at a
  different socket are counted in the import report as well, so a
  mixed-numbering package no longer imports silently. `docs/AUTOMATION.md`
  documents the cause (writing JSONs and re-importing individual files in
  the same session) and the recommended export/verify recipe.
- **Explicit external-dependency policy per entry.** The sidecar records
  `reference` (the entry stores name references only) or `embed` (local
  untracked dependencies travel as a serialized copy under
  `derived_node_groups`). Legacy sidecars migrate once through
  `policy_version` - no canonical hash change. Switch an entry from the
  Active row or the Changes menu; the JSON is only rewritten by the next
  Save, which either retracts or adds the copies. Embedded materials and
  worlds follow the same policy.
- **Docs:** the user guide and JSON format describe the reference/embed
  policies and the branch-over-an-external-library workflow.
- **Pre-import backup (opt-in).** `import_package(...,
  backup_dir=...)` and `import_node_tree_recursive(...,
  backup_dir=...)` write a restorable
  `<name>.pre-import.json.bak` before overwriting an existing group. A
  failed backup aborts that group instead of overwriting it. The batch
  import dialog has the same option (off by default).
- **Detach tracking metadata.** A Track-panel action removes the
  sidecar (kept as `.gntsync.bak`), the metadata text block and the
  `gnt_sync_id` labels from a copied .blend; JSON files are untouched.
- **Orphan UUIDs are relabeled by Track from folder.** A copied .blend
  whose trees still carry a label but cannot see the sidecar is tracked
  again with a new label instead of being silently skipped. A sidecar
  that exists but cannot be read aborts the operation to avoid
  duplicates.
- **Structured import receipt.** `import_package` now also returns
  `seconds`, `warnings`, `issues` and `records` (level/message) without
  removing the existing counters.
- **Diff filters.** `gnt_check --diff` accepts `--content` (hide custom
  properties and pure layout moves), `--custom` (only custom
  properties), `--summary` and `--json`; the default output is
  unchanged.
- **`gnt_check --normalize`.** Explicit one-time wrapping of standalone
  group JSONs into the package shape (`--write` to apply, `.json.bak`
  copies by default, no invented `node_uids`).
- **Downgrade guard.** A sidecar with a newer `hash_version` or
  `policy_version` than the add-on is never re-stamped; the add-on
  warns instead. `gnt_check --health` reports entries whose package key
  no longer matches their internal name.

## [0.4.4] - 2026-10-31

### Added

- **Per-file Git staging (VS Code model).** The Git panel lists the
  changed tracked JSON files with a Stage/Unstage button each, plus
  Stage all/Unstage all. Stage writes the real Git index, so the state
  survives restarts and other Git tools see it; the panel marks files
  edited after staging. `Git commit...` now commits exactly the staged
  files (the button shows the count and is disabled while the index is
  empty); a file staged by another tool still blocks the commit. In a
  package layout the file is the unit: the row shows how many groups it
  carries, and no JSON is ever written in parts. Both engines implement
  `stage_paths`/`unstage_paths` (the embedded engine restores index
  entries from HEAD directly, including repositories with no commits).
- **Headless package import.** `operators.import_package(path, ...)`
  runs the batch import synchronously (children first, one accumulated
  interface map, embedded materials/worlds, modifier tasks) and
  `gn.import_batch_json` uses it automatically in `--background`, so CI
  can import a package with the installed extension and no window. The
  interface-map contract (one dict for the whole batch, never cleared
  between groups) is now documented on
  `import_node_tree_recursive`; clearing it silently misroutes parent
  links (22/41 groups vs 41/41 measured).
- **Custom properties in the semantic diff.** `gnt_check --diff` and the
  commit-message suggestion now report node, tree and embedded-owner
  custom-property changes (`custom 'sp_version' = "0.10.3" ->
  "0.10.4"`), while the add-on's own `gnt_*` bookkeeping stays invisible.
  A version stamp written by another add-on is explained instead of
  showing up as unexplained modified groups. No hash change.
- **Docs:** `docs/AUTOMATION.md` gains the interface-map/`import_package`
  reference and a "Migrating exports from older versions" recipe
  (re-export, `--diff`, expect only content differences, re-stamp).
- **Object-level animation is protected.** Keyframes that drive a NODES
  modifier input (Molecular Nodes style) live on the Object, not on the
  tree. Exports now carry an informational `object_animation` map (object
  -> data paths; the canonical hash ignores it), `gnt_check` and the
  Changes list warn about it, and a Pull remaps the fcurve/driver data
  paths to the rebuilt socket identifiers so the animation keeps working.
  A socket removed by the update leaves the curve untouched and reports
  a warning. Curves are still not versioned.
- **Existing-group guard in the import API.**
  `import_node_tree_recursive` takes a keyword-only `overwrite_existing`:
  `True` snapshots and restores the external links of consumer groups
  around the rebuild, `False` raises, and the default (`None`) keeps the
  historical behavior with a `UserWarning`. `import_package` and the Pull
  pass `True`; the restore is idempotent, so a repeated overwrite does not
  duplicate links. The hard default (`False`) is planned for 0.5.0.
- Tests: `tests/test_headless_import.py` (10, both 5.1 and 5.2),
  `tests/test_import_api_guard.py` (13, both 5.1 and 5.2),
  `tests/test_object_animation.py` (16, both 5.1 and 5.2),
  `tests/test_git_staging.py` (40, both engines on 5.1 and 5.2),
  `pure-tests/test_gnt_check_diff.py` (25).

### Fixed

- Git helpers normalize the repository root, so a script passing
  `bpy.path.abspath("//")` (a trailing separator on Windows) no longer
  sees every staged JSON as "staged outside the tracked JSON".
- Stage/unstage keeps the Git panel rendered (the cached repo entry is
  patched instead of cleared), so consecutive clicks no longer collapse
  the panel to "Checking git state...".
- The Git panel's "Working tree" row counts only unstaged changes: a fully
  staged file no longer appears as both staged and changed.

## [0.4.3] - 2026-10-24

### Added

- **Stable node identity for graph merges (S1).** Tracked trees now carry
  a `gnt_node_uid` custom property per node and a `node_uids` map in the
  JSON entry. The map is outside the canonical hash (no `HASH_VERSION`
  change), survives renames, is restored on import, and is carried by
  the merge independently of the adopted structure. Nodes without a
  persisted id get a deterministic UUIDv5 at export, keeping exports
  byte-identical across processes.
- **Graph matcher and per-entity diff (S2).** Pure helpers in `merge.py`
  match nodes by UID, name+type, signature and topology, and report
  added/removed/renamed/changed nodes and links for a 3-way graph merge.
- **Graph merge (S3).** When all three sides carry complete node
  identities, a three-way merge decides nodes and links per entity:
  disjoint adds/removals/renames/rewires and value edits merge cleanly;
  delete/edit, structural divergence on the same node, rename/rename and
  link contention stay explicit conflicts. Names, links and value keys
  are remapped by UID. Entries without identities keep the previous
  whole-side structure behavior. `MERGE_VERSION` is now 4.
- **Verified merge application (S4).** After writing a merged entry the
  add-on rebuilds it and compares the live canonical hash with the
  merged hash. A rebuild failure or hash mismatch restores the original
  JSON (and re-imports it); a write error leaves the file untouched and
  is reported instead of raising.
- **Per-entity conflict editor (S5).** Graph conflicts appear in the
  merge report with an Ours / Base / JSON / Delete choice per node or
  link; Apply waits until every entity is decided, then writes and
  rebuilds the chosen merge.
- Tests: `pure-tests/test_node_identity.py` (8),
  `pure-tests/test_merge_graph.py` (54, including the identity property
  over random graphs), `pure-tests/test_gnt_check_diff.py` (20, rename
  presentation + commit summaries) and
  `tests/test_node_identity_blender.py` (17) plus
  `tests/test_merge_graph_blender.py` (15), both on 5.1 and 5.2;
  `tests/test_merge_conflict.py` covers the graph apply and the
  per-entity editor (41); `tests/test_git_commit_guard.py` (10) covers
  the staged-index guard on 5.1 and 5.2.

### Changed

- The export/track/import paths assign node identities; JSON gains the
  additive `node_uids` map on the first export (canonical hashes and
  baselines do not move).
- **Git panel exposes HEAD and the working tree.** The repository box now
  shows `HEAD: <hash> <subject>`, the current branch, its upstream (with
  `ahead`/`behind` when one is configured) and `Working tree: clean` or
  `N tracked JSON changed`. The `.blend` and `.gntsync` remain outside Git
  by design.
- **Git commit messages describe the commit, not the last save.** The
  suggested message is computed from the tracked JSON diff against HEAD
  (the actual commit content), so a History restore/revert no longer
  reuses the save-time suggestion.
- **Renames in human diffs and commit suggestions.** `gnt_check --diff`,
  the history preview and the commit-message suggestion match nodes with
  the same identity rules as the merge (UIDs first, then type/signature/
  topology); a renamed node is reported as `old -> new` and its edits and
  links stay attached to it instead of appearing as delete + add.

### Fixed

- The pending-save notice after Apply now says **Rebuild applied** instead
  of "Pull applied", so a merge-driven rebuild is described correctly.
- When the historical merge base lacks node identities, the report now
  explains that graph merge is unavailable and the whole-side fallback is
  used; re-exporting/committing the base with this version enables it.
- **Multi-input link order is part of the merge.** The order of the
  links feeding the same socket (Join Geometry, Mix, ...) is semantic:
  a reorder done on one side is applied, and a divergent reorder on both
  sides is an explicit `link/order` conflict with Ours / Base / JSON
  choices. Previously the merged entry silently kept the base order.
- Adding a link to a multi-input socket no longer reports a false
  "more than one link would feed the same socket" conflict; adding
  different links from both sides still conflicts.
- **Git commit refuses foreign staged files.** `git commit` commits the
  whole index; if another Git client left files staged outside the
  add-on's tracked JSON, the commit now cancels with an actionable
  message instead of including them. The Git panel shows the index state
  (`Index: clean` / `N staged`, with the foreign count in red) and
  disables the commit button until those paths are unstaged.

## [0.4.2] - 2026-10-22

### Changed

- **UX overhaul: task-based panels and one Changes list.** The sidebar
  category is now **GNToolkit** and is split into **Sync** (daily status,
  Changes, review), **Track** (context-aware tracking setup), **Explore**
  (graph + JSON history), **Git** (repository actions) and **Advanced**
  (Package, Project Health, Geometry Nodes Validation). The old
  `JSON Package` / `Sync Issues` / `Geometry Validation` top-level panels
  are gone.
- **One save button that respects marks.** `Save selected (N)` when rows
  are marked, `Save changed (N)` otherwise; `Save all` is a secondary menu
  action with confirmation. The `Changes` list gains status filters, a
  50-row default cap with **Show all**, primary Save/Pull/Merge actions,
  a Mark/Unmark button and a `...` menu (Go to item, History, Ignore,
  Discard, Keep JSON/Blend).
- **Collaboration settings moved to Add-on Preferences.** Credentials,
  Git engine, network timeout, **Check JSON on open** and **Fetch remotes
  on open** are no longer permanent forms/toggles in the Git panel; the
  panel shows repository state, actions, conflict warnings and cached
  history only. Git history is cached (no `git log`/keyring call on every
  redraw), and a one-click **Credentials & Git settings...** button opens
  the add-on preferences.
- **Context-aware Active entry.** Materials and worlds now show their
  Active row and History too; tracking follows the editor (Track
  group/material/world/scene compositor), instead of offering every
  tracking action in every editor. Texture node trees no longer expose
  invalid actions.
- **History lives in Explore.** The time machine moved out of Sync;
  selecting a revision focuses the marked board bars and the board legend
  gains a **History diff** entry. **Follow board selection** defaults to
  off and can be enabled in Explore.
- **Reroutes are no longer semantic noise.** Semantic diffs, commit
  messages and JSON history bypass `NodeReroute` pass-throughs, so adding
  or moving a reroute does not appear as a node change; the graph board
  draws routing nodes in neutral grey and shows the last graph report
  (including clipped links) in Explore.
- **Project Health and validation.** The old Sync Issues list is replaced
  by **Project Health** (audit, dependencies, no duplicate changes list);
  **Geometry Nodes Validation** reports `Not run` / `Clean` / `N issues`,
  no longer claims a clean result before running and no longer sends the
  user to the console.
- **Git panel explains Git vs GNT counts.** When Git sees modified files
  but the sync layer is synced, the row says that the JSON may contain
  uncommitted changes (Git compares the worktree with HEAD; GNToolkit
  compares the .blend with the working JSON). A verified
  **Discard cosmetic-only changes** action restores files only when the
  diff contains no semantic changes.
- Pluralization and label consistency across statuses, filters, history
  and validation (`1 issue`, `4 revisions`, `No changes`, etc.).
- New/updated tests: live-verification fixes (Pull/Keep/Merge cache,
  external conflict and re-elevation, custom float rounding, Refresh
  pump), smoke, Changes list, audit UI, time machine, graph view,
  shader/embedded context, reroute diff and UI icons; full release gate
  passed (5.1/5.2/4.2).

### Added

- **Stale-board notice.** Explore now warns when the graph board was
  built before a status change (Pull/Save/Keep/Merge/Refresh/Track) and
  offers a Rebuild button that reuses the board scope. Boards are still
  snapshots: nothing rebuilds automatically, and the notice stays hidden
  while the History box is open.
- **Background project audit.** `Advanced > Project Health > Run` now
  processes the tracked JSONs in batches, shows `Auditing x/y`, keeps
  Blender responsive and offers Cancel; headless runs stay synchronous.
- **Cluster view for the project graph.** `Graph View` gains a
  **Clusters (by prefix)** scope: one bar per name prefix with the
  aggregated status and edges, plus a `Clusters...` button in Explore.
  This complements the >250-group warning for whole-project boards.
- **Track All Worlds.** The Track panel can now track every local world
  with a node tree into one master JSON (same contract as Track All
  Materials: `worlds` section, curated settings, owner UUID).
- **Background geometry validation with Cancel.** `Validate` processes
  two groups per UI tick, shows `Validating x/y...`, keeps Blender
  responsive and exposes a Cancel button; headless runs stay synchronous.
  Each issue gains **Go to node**, which opens the group and selects the
  offending node.
- **Status marks on the graph board.** Non-synced bars are prefixed with
  `~` (edited), `J` (changed in JSON), `!` (conflict), `M` (missing) or
  `F` (JSON missing), so the board does not rely on color alone; Explore
  documents the marks.
- **Verified cosmetic-only discard (Git).** When Git reports changed
  tracked JSONs but GNToolkit is synced, the panel explains that Git
  compares worktree vs HEAD; **Discard cosmetic-only changes** restores
  files from HEAD only after verifying that every changed entry is
  semantically equal, and aborts on any node/value change.
- **Sidecar UUID warning.** The Sync panel warns when metadata entries
  match local owners only by name and have different UUIDs, recommending
  restoring the matching sidecar or re-tracking. Automatic repair was
  deliberately not shipped: a test with a sidecar from another state
  could associate a local group with the wrong JSON.

- **Compositor node groups are tracked, exported, imported and merged.**
  `COMPOSITING` (`CompositorNodeTree`) joins Geometry Nodes and Shader in
  the trackable set: Track Group/Track All, the per-group status/save/pull
  loop, Export JSON Package (new **Compositor groups** category, on by
  default), folder exports and the three-way merge work the same way.
  Blender 5.x scene compositors are normal node groups, so the scene's
  compositor is covered; a new **Track Scene Compositor** button tracks
  the active scene's group without depending on the active editor.
  Compositor entries carry an informational `compositor_scenes` list: on
  import/rebuild, a scene without a compositor (or pointing at a missing
  group) is assigned the rebuilt group, while a different valid
  assignment is preserved and scenes are never created. The list is not
  part of the canonical hash (no `HASH_VERSION` bump) and `MERGE_VERSION`
  stays 3. Limits: Blender 4.2's scene compositor (`Scene.node_tree`, not
  a node group) is not covered; compositor trees with Render
  Layers/Cryptomatte depend on the referenced scene's view layers/passes,
  which are not versioned (the scene-owner boundary) — a clone into a
  file without that scene cannot recreate those pass sockets/links, while
  pulling into the project file works; and library-linked groups are
  skipped by Track All (exportable as content; make them local to sync
  them). Covered by the new compositor corpus test (36 checks, 5.1/5.2).
- **Merge covers Shader node groups.** A three-way merge now fuses Shader
  groups per item exactly like Geometry Nodes: socket defaults, node
  labels/properties, custom properties and tree/interface properties
  use the base/ours/theirs decision, the structure is adopted whole, and
  exact-content renames are paired (group and file level). The add-on's
  **Merge** action and the diverged **Sync Changes** flow use the same
  path. No hash change (`HASH_VERSION` 23). Covered by the pure merge
  suites and the external shader corpus (31 checks).
- **Merge covers materials and worlds (embedded trees).** A three-way
  merge now fuses `materials`/`worlds` entries per item: the shader tree
  (values and structural adoption) and the curated `owner_settings`
  (properties and custom properties) use the base/ours/theirs decision.
  One-side additions/removals, both-added and delete/modify follow the
  same rules as node groups. Available in the add-on's **Merge** action,
  the diverged **Sync Changes** flow and `gnt_check --merge` (new
  `embedded` report); `MERGE_VERSION` is now 3 (`HASH_VERSION` stays
  23). Owner renames remain delete + add. Covered by the pure suites and
  the external material corpus (10 checks).
- **`gnt_check --cross-version OLD NEW`.** Compares two exports of the same
  project made with different Blender versions, matching nodes and sockets
  by name. Sockets added by the newer version are reported as additive
  (with type and default value); removed nodes/sockets, type or value
  changes on sockets present in both, interface/link/structure changes and
  added/removed groups are destructive. Exit codes: 0 no destructive
  change, 1 destructive (or any change with `--strict`), 2 unreadable
  input. `--json` emits the full report. The command only reads JSON
  exports; it never launches Blender. Covered by the pure suite
  (`cross-version`, 24 checks).

### Fixed

- **The history box kept an obsolete "Pull to rebuild" note** after a
  successful Pull (individual or batch) or Keep JSON; it now switches to
  Ready with `Pulled`/`Kept JSON - the .blend matches the JSON`.
- **Track Group could fail silently.** Registering an operator subclass
  after its base leaves the base without a Python class on Blender
  4.2/5.1/5.2 (`gn.sync_link` returned FINISHED without tracking). The
  compositor operator is now registered before the group operator.
- **The disposable graph board could be tracked and exported.** The
  `GNT Graph` board and its `GNT Graph Port N` helper trees no longer
  count for Track All, cannot be tracked (Track Group or API) and are
  omitted from package/active exports; they also no longer appear as the
  Active entry when the board is open.
- **Status no longer goes stale after Pull, Keep JSON/Keep Blend and Merge.**
  The affected uid is re-checked immediately (and stale `load_report`
  entries are cleared), so the row disappears and the count is right
  without pressing Refresh. Batch Pull does the same for every pending
  entry.
- **External JSON changes are checked against the .blend side.** If the
  JSON changed and the group also has local edits, the panel now shows
  **Conflict** instead of `In JSON` (and keeps re-elevating a previously
  flagged `In JSON` after a local edit), so a single Pull can never
  silently overwrite local work.
- **Merge Custom numeric values use the canonical float rounding.** A
  custom `9.2` is stored as `9.2`, not the raw float32
  `9.199999809...`, so the merged JSON and the rebuilt tree hash match
  and the entry ends Synced.
- **Refresh Status reports progress and can be cancelled.** Two groups
  per batch, a persistent timer, a fixed `Checking x/y...` row with
  Cancel and a native progress bar; the first large batch no longer
  freezes the UI.
- **Partial status caches are visible.** The summary uses the real
  tracked total from metadata and shows “Status partially checked”
  instead of undercounting after a reload or a targeted refresh.

- **Blender 5.2 dynamic item sockets rebuild faithfully.** Three node
  families whose sockets are created from dynamic item collections lost
  their links on import: Capture Attribute items of type Rotation and
  Matrix (the RNA enum is `ROTATION`/`MATRIX`, the serialized attribute
  type is `QUATERNION`/`FLOAT4X4`), Format String placeholders (the
  `Item_N` inputs are now recreated from the serialized format string
  sockets), and Field to Grid grid items (recreated from the `Field_N`
  inputs). Rebuilding a public third-party asset library (414
  groups, 957 dependency references, depth 10) is now 414/414 canonical
  hash-identical with 0 import warnings; covered by the gate
  (`dynamic item sockets 5.2`, 16 checks).
- **Interface menu defaults are no longer reported as failed before
  wiring.** Menu socket defaults are deferred to the final menu pass on
  both input and output sockets (the enum is only populated once the
  Menu Switch is linked), removing false WARN records on import.
- **Canonical hash: derived interface `enum_items` excluded** (they come
  from the Menu Switch behind the Group Input; the serializer captured
  them only opportunistically, so source and rebuilt trees disagreed
  without content changes). `HASH_VERSION` is now 23; stored baselines
  are re-stamped by the existing migration.
- **Build guard: a bundled wheel may not pin the Python version.**
  `build_platform.py` now reads `Requires-Python` from every wheel in
  `wheels/` and refuses any upper bound (`<`, `<=`, `~=`, `==`), so a
  dependency pin such as `~=3.11.0` cannot silently enter a release and
  make the extension uninstallable when Blender changes its Python
  (5.1+ ships 3.13). Lower bounds (`>=`, `>`) and exclusions (`!=`) keep
  working; a wheel without the field is accepted. The guard is static
  (wheel metadata only); the dynamic proof stays the release gate's real
  installs. Covered by the pure suite (`wheel python guard`, 12 checks).

## [0.4.1] - 2026-10-17

### Added

- **Time machine: browse and restore an entry's JSON history.** Every
  tracked entry (node group, material, world) offers a **History** box
  (button next to the active group, on every Changes row; on the GNT
  Graph board, selecting a group opens the box automatically and
  closing it stops following that selection until it changes): the
  revisions of its JSON file (date, author and commit message, newest
  first, up to 50), a readable diff of the selected revision against the
  current entry, and **Restore This Revision**, which writes that entry
  back into the JSON. Selecting a revision marks on the GNT Graph board
  the groups of the same file that differ from the current JSON and
  wraps the board in a labelled HISTORY MODE frame; closing the box (or
  clicking outside the nodes) clears the marks and the frame. Only the
  JSON side is touched — the
  entry becomes "Changed in JSON" and a Pull rebuilds the group; the
  rest of the package and the .blend stay as they are. Works with both
  engines (embedded and system Git); without a repository, or before
  the file was ever committed, the box says so instead.
- **Merge conflicts resolve item by item (in the add-on).** A conflicted
  group no longer stops at the report: every value conflict offers
  Ours / Base / JSON and, for simple scalars (float, int, bool, string),
  a custom value typed in place; a structure that changed differently on
  both sides asks for one whole side. **Apply Chosen Merge** writes the
  merged package, rebuilds the group in the .blend and ends Synced - only
  when every conflict has a decision; nothing is written before that. The
  editor works on the sides captured when Merge was pressed (if the
  group changed after that, Apply asks for a new Merge), and a partial
  decision stays visible in the report. The git-sync conflict report
  remains informative: those merges abort as before and are resolved in
  the add-on or with your Git client.
- **A diverged Sync merges the tracked JSON files instead of stopping.**
  When "Git Sync" cannot fast-forward because local and remote commits
  both moved, the tracked package files are now merged 3-way per item:
  values (socket defaults, labels, properties, custom properties), the
  modifiers task list per task with its inputs merged per key (local
  override values survive upstream edits), and materials/worlds/unknown
  sections per entry. `ours` is the local HEAD, `theirs` the upstream
  branch, `base` their merge-base; the result is written, committed as a
  real two-parent merge commit and pushed. Nothing is written at all
  when any item conflicts (the per-item report lands in the merge report
  box) — and files that are not tracked JSON changed on both sides abort
  the operation so they are never merged blindly. Tracked files must be
  committed first (the messages say so). Like the in-addon conflict
  merge, v1 covers Geometry Nodes groups; other tree types are adopted
  whole when only one side changed them.
- **Conflicted groups merge in the add-on, per item.** A conflict row
  (Changes list or the Conflicts box) now offers **Merge**: the pure
  merge core decides the .blend edits against the JSON changes with the
  common base recovered from the JSON file's git history (the newest
  revision whose entry hash matches the recorded baseline — no new
  storage). A clean merge writes the merged entry into its package and
  rebuilds the group, so local edits survive an upstream update
  (the values-only P4 case) and the group ends Synced. Anything that
  cannot be merged is reported per item (base/ours/theirs) in a merge
  report box and **nothing is written** — Keep JSON / Keep Blend remain
  the manual exits. v1 covers Geometry Nodes groups; shader/material
  entries report as not covered. In-addon merge now ships in both
  extension builds (`merge.py` entered the file list).
- **Semantic 3-way merge preview (`gnt_check --merge BASE OURS THEIRS`).**
  The headless checker previews the merge of the three sides on values
  only — socket defaults, node labels/properties, custom properties and
  tree properties — with a per-item base/ours/theirs decision; the
  decision core (`merge.py`, pure Python) compares the canonical forms,
  so the same folds and exclusions as the hash apply. The structure is
  never guessed: it is adopted whole from the side that changed it, and
  both-changed-differently cases are reported as per-element conflicts —
  an edit that cannot be placed on the adopted structure is an explicit
  conflict, never a silent drop. Sides are folders, JSON files or git
  revisions (`--repo`/`--subdir`; BASE is typically `git merge-base`);
  added/removed/delete-modify group rules and exact-content rename
  handling included.
  Geometry Nodes groups are covered; other tree types are notices
  (`--strict` turns them into a failure). Reports only — never writes
  files; conflicts exit `1` and any unreadable JSON in any side exits
  `2`. `--json` for machine output. `docs/CI_TEMPLATE.md` has a
  pull-request merge-base recipe.
- **Exact-content renames are merged, not guessed (merge v2).** A group
  removed on one side and added under a new name on that same side with
  an identical content fingerprint (the group name is not part of it) is
  a rename: the other side's value edits merge onto the renamed entry,
  the report carries a `renamed` status (old name removed, notice
  "renamed from ..."), and a rename while the other side deleted the old
  name keeps the rename with a notice. The same group renamed to two
  different names on both sides is now an explicit `rename/rename`
  conflict — before, both copies silently landed in the package. Pairs
  form only on unique 1-to-1 fingerprint matches (ambiguity never
  guesses) and only for Geometry Nodes trees; `MERGE_VERSION` is now 2.
  The generic "possible renames" notice fires only for leftovers without
  an exact-content match. The diverged **Sync applies the same rule to
  whole JSON files** in folder layouts: a tracked file renamed on one
  side (deleted and re-added with identical content) pairs up and the
  other side's edits land on the new file — both directions; both sides
  renaming the same file to different names refuses with a per-file
  `rename/rename` conflict, and a file deleted on both sides now stays
  deleted (it used to be rewritten as an empty package).
- **Export JSON Package can filter by category.** The export dialog gains
  an "Include:" set of switches — Geometry Nodes groups, Shader groups,
  NODES modifiers, materials and worlds — all on by default (unchanged
  behavior); unselected categories are left out of both the single-file
  package and the folder export (no empty subfolders). NODES modifiers
  are exported only together with the Geometry Nodes groups they
  reference: deselecting the groups skips them and says so. The batch
  script (`scripts/export_all_json.py`) gains
  `--categories gn,shader,modifiers,materials,worlds` for the same
  filtering headless.
- **Custom group nodes from third-party add-ons keep their inner tree.**
  A node class that owns a per-instance `node_tree` (a
  `ShaderNodeCustomGroup` subclass — the official template style or the
  `...NodeGroup` naming alike) now serializes that tree **embedded**
  (`inner_tree`) instead of a name reference: edits made inside the node
  travel with it and survive in-place rebuilds and clones, exactly like
  Blender persists them. On rebuild the class-generated inner tree is
  discarded (only when nothing references it) so the saved content wins
  and no orphan accumulates. These inner trees are never standalone
  entries — Track All, Export JSON Package and the dependency collectors
  skip them. A missing add-on still degrades with a clear issue.
- **OSL Script nodes version their code.** The Text datablocks referenced
  by Script nodes travel in the entry under `texts` and are restored
  BEFORE sockets and links, so the node parses again and its wiring to
  the Material Output (with the node's parameter defaults) survives a
  clone. Re-importing over local edits overwrites the text — the JSON
  wins, as everywhere on Pull — and reports it. `External` mode stays
  reference-only (declared limit, like images: the `.osl` file lives
  outside the project).

### Changed

- **The Export JSON Package dialog defaults to Use Folder Structure**:
  it opens exporting one file per group (`NodeGroups/` + `Modifiers/`
  folders) — the layout the folder workflow and the collaboration loop
  use — and the single-file package is one untick away.
- **Sync-status decisions come from a single shared rule.** The
  comparison that turns the stored/current hashes into "Synced",
  "Edited Locally", "Changed in JSON" or "Conflict" now lives in one
  dependency-free function used by both the add-on and the headless
  checker (`gnt_check.py`), so their verdicts cannot drift apart. No
  visible behavior change and no hash-version bump: statuses, reports
  and stored baselines stay identical.

### Fixed

- **Refresh Status repaints the GNT Graph board in place.** The board
  used to bake its status colors when it was built, so an edited group
  kept its old color until the board was rebuilt; now a completed status
  check recolors the existing bars (history-diff marks, when active,
  are preserved).
- **The merge report stays visible after applying.** A completed merge
  now refreshes that group's status immediately, so the Sync panel shows
  the "merged" report and the group as Synced instead of asking for
  Refresh Status first. Refresh Status still clears the report.
- **Fast-forward pulls no longer fail on clean CRLF worktrees.** With
  `core.autocrlf` set to `true` or `input`, the embedded engine compared
  the JSON file on disk (CRLF) against the raw repository blob (LF) and
  reported "local modifications would be overwritten" even when the file
  had no real edits. The check now normalizes the worktree content first,
  as git does; genuine local edits are still refused. (The bundled
  dulwich 1.2.17 predates the upstream fix for this.)
- **Repositories that are both ahead and behind now report it.** The
  "Git status" parser only understood a leading `behind` inside the
  tracking bracket (`[behind N, ahead M]`); with git's usual
  `[ahead N, behind M]` order the behind count silently stayed 0, so a
  diverged branch looked merely ahead in the panel. Both orders parse
  now — this is also what lets the Sync button detect a diverged branch
  and start the semantic merge.
- **Canonicalizing no longer modifies the caller's data.** Folding a
  variant socket class (e.g. `NodeSocketFloatAngle`) into its base class
  plus subtype/dimensions wrote the folded properties into the nested
  dict shared with the caller's JSON, so hashing a dict could silently
  mutate it. The copy is now taken before the fold (variants and the 2D
  default truncation alike); the canonical output — and therefore every
  hash — is unchanged (no hash-version bump).
- **The Script node's compiled `bytecode` is no longer stored.** It is a
  session cache whose listing embeds absolute temporary paths, so
  identical content hashed differently between processes (a permanent
  false "modified" for OSL projects) and leaked local paths into the
  committed JSON. With it excluded, the canonical hash of an identical
  OSL material is the same across separate Blender processes (verified
  in the gate).
- **The diverged sync no longer hangs on deleted files.** The job pump
  treated a finished task whose payload was `None` as still pending, so
  any merge step that legitimately reads a missing blob — a file deleted
  on one side, or a deleted-on-both path — waited forever (latent since
  the diverged-sync merge shipped); completion now comes from an
  explicit task flag.
- **The Dulwich engine's diff hid deletions.** Tree-change entries carry
  no `new` side for a deletion; the path fallback crashed and the diff
  came back empty, so deleted files were invisible to the merge
  planning.
- **The system-Git engine's diff hid deletions behind rename
  detection.** `git diff --name-only` collapses a delete + add into a
  single new path; the engine now diffs with `--no-renames` so both
  halves reach the rename pairing.
- **Merge commits tolerate paths already deleted.** Staging a path gone
  from both the worktree and the index (the old half of a rename, or a
  file deleted on both sides) made `git add` refuse the pathspec and
  `porcelain.remove` abort; both engines stage only what exists or is
  tracked.

`HASH_VERSION` 22 — stored baselines re-stamp automatically; entries
containing custom group nodes re-sync once.

## [0.4.0] - 2026-10-13

### Added

- **Materials and worlds are tracked (embedded trees, owner-aware).** The
  Shader Editor's material and world node trees now sync like groups:
  "Track Material" / "Track World" on the active owner, "Track All
  Materials" to one master file, or a folder export with `Materials/`
  and `Worlds/` next to `NodeGroups/` — with per-entry statuses, staged
  saves, pulls, conflicts and the import picker (embedded entries are
  listed kind-qualified). Each entry versions its node tree **plus a
  curated allowlist of the owner's settings** (mix mode, shadows,
  culling, refraction/SSS/volume, displacement, viewport display,
  Freestyle, pass index; world color, sun and lightgroup) and the
  owner's custom properties; a `shadow_method` only 4.2 has folds to its
  default for parity. Cloning recreates missing owners with the tree and
  those settings — and warns that nothing else of the datablock travels.
  Not versioned: object material slots, and the per-session
  `is_runtime_data` tree flag is excluded from the hash. The graph view
  stays Geometry Nodes-only for now.
- **Shader node groups are tracked too (multi-editor, scope A).** Geometry
  Nodes and Shader node groups now share the whole loop: the same
  track/save/pull/conflict model, folder exports, master JSON files and
  selective import cover both editors, and nested shader groups resolve
  dependency-first like geometry ones. A group entry carries a `tree_type`
  marker **only when it is not a Geometry Nodes tree** (absent means
  Geometry Nodes, so Geometry Nodes packages stay byte-identical); the
  importer creates each entry with its own tree kind and refuses a type
  mismatch over a same-named tree of another kind instead of corrupting
  it. `HASH_VERSION` 17 folds the marker in; stored baselines are
  re-stamped by the existing migration, so updating produces no churn.
  Compositor trees are **not tracked yet**, and Texture node trees never
  will be (legacy format).
- **The animation boundary is declared.** Keyframes, drivers and NLA on
  node trees are still not versioned — and now that is explicit instead
  of silent: trees with animation data export an informational
  `has_animation` flag that never moves the canonical hash, the Sync
  panel warns next to the active group and on its Changes rows, and
  `gnt_check.py` prints a `[WARNING]` for those groups (never a failure).
- **Graph view (add-on).** A "Graph View…" action in the Sync panel
  draws the dependency graph — the whole project or the neighbourhood of
  the selected group (±`hops`) — as a **disposable node tree** in the
  Node Editor: one node per group coloured by sync status, real links
  for the dependencies, untracked references included and clearly
  marked, plus a legend.  Nothing is saved: the board (and its helper
  trees) disappears on reload, and "Clear Graph" removes it by hand.
  "Graph Poster…" exports the same board to a standalone **SVG poster**
  (no Graphviz, opens in any browser) with the legend and per-status
  counts.  Groups are drawn as compact bars sized to fit their name; the
  columns are packed by real node widths and centre-justified, nodes are
  aligned and swapped to keep the cables short and the crossings low,
  and links flow left-to-right.  Every cable that would jump over an
  intermediate column gets its own **routing points** (one per column,
  participating in the ordering and the alignment): the board chains
  them through tiny Reroute nodes and the poster draws them as smooth
  polylines, so long dependencies travel down the columns instead of
  sweeping across the drawing.  The levels come from a **network-simplex
  ranking** of the dependency graph (minimum total span, the classic
  choice in layered graph drawers), so far fewer cables are long to begin
  with, and the vertical fit is an order-preserving isotonic regression,
  which cannot inflate columns.  On a 51-group neighbourhood this takes
  the mid-lane layout from 32 long cables / 66 routing nodes to 11 / 14
  with the same crossings; the whole layout stays deterministic and
  headless-testable.  Collapsed bars are not all one size: Blender keeps
  a compact socket slot per socket beyond the third (1-3 sockets -> 28
  px, +10 px each: a twelve-input hub draws ~118 px).  The board now
  reserves each bar's **real collapsed height** and packs the columns
  with it, so groups with many sockets no longer overlap their
  neighbours.  Unused sockets stay hidden by default (the state Ctrl+H
  toggles): only the sockets that carry a link are drawn, keeping the
  compact bars clean.  Routing dots are anchored at their layout
  waypoint and every routing row reserves the worst-case dot footprint:
  a Reroute may draw its dot up to 50 px below its location depending
  on its height property, so the rows are sized for that — routing dots
  can never land on top of a bar.  The poster canvas follows the real
  bounding box, labels switch between light and dark ink to stay
  readable on every status fill, and the Graph Poster dialog offers the
  **"As arranged on the board"** layout source: the SVG then reproduces
  the node editor's current arrangement (e.g. after an external node
  arrangement) instead of the compact auto layout.
- **`gnt_check --render` (repository tool).** The JSON-side checker can
  now draw Graphviz diagrams from the same data: the whole project graph
  (with added/removed/changed coloring against another folder or git
  revision), the neighborhood of one group (`--focus`/`--hops`), a single
  group — optionally at its stored node positions — and a node-level
  semantic diff; SVG by default, PNG for the detail views with `--png`.
  Needs the Graphviz binaries (a missing install exits with a clear
  message; `--dot-only` writes just the source).  Placement is not
  canonical and the docs say so.  The case-study graphs under
  `docs/case-studies/` are regenerated with this command.
- **Configurable network timeout.** A "Network Timeout" preference
  (10 s–1 h, 5 minutes by default) governs how long fetch, pull and push
  may take before cancelling, on both engines. The automatic fetch on
  file open keeps its own fixed, short 10 s wait so opening a file never
  hangs on a slow remote.
- **Bake configuration is versioned.** The bake metadata of NODES
  modifiers (one element per Bake node, with mode/target, custom path and
  custom frame range) and the item list of Bake nodes (names, socket
  types, attribute flags and domains) now round-trips and participates in
  change detection and hashing. The baked data itself (binary caches) is
  never stored. Groups using bakes show a one-time "Changed" after
  updating — the bake metadata enters the fingerprint — and re-sync with
  a normal commit.
- **Untracked dependency groups travel with their parent.** When a
  tracked group references local groups that are not tracked, the parent's
  JSON entry now embeds them (marked as derived content): editing an
  untracked nested group moves the parent's fingerprint (no more false
  "Synced"), and a clone from a single file rebuilds the whole subtree.
  Once the nested group is tracked on its own, its embedded copy is
  retracted on the next export (one-time "Changed" on the parent).
  Library-linked groups stay out of scope, as before. `HASH_VERSION` 16
  folds both new contents in.
- **Image sequence settings are versioned.** The playback settings of a
  texture node's image user (frame offset, duration and start, cyclic
  playback, auto-refresh, tile) now round-trip and participate in the
  canonical hash. `HASH_VERSION` 18 folds them in: groups using image
  textures show a one-time "Changed" after updating and re-sync with a
  normal save (same documented pattern as bakes). `frame_current` stays
  runtime and is never stored.

### Changed

- **The JSON side speaks "save"; "commit" now belongs to Git only (the
  Sync panel gets a VS Code-style changes list).** "Commit with Review"
  is replaced by a collapsible **Changes** list: one row per out-of-sync
  group with mark (+), unmark (−), discard local edits (↩, with
  confirmation) and bring-from-JSON (→) actions, plus a single
  "Save N marked to JSON" button; nothing is marked by default and
  marked rows regroup at the top under **Marked (N)**, like VS Code's
  staged list.
  Untracked dependency groups appear as rows with their own Track
  button. The JSON-side labels become "Save … to JSON" ("Save Modified"
  and "Save All" stay as shortcuts); the Git transport keeps
  "Git Commit…" and gains VS Code's "Sync Changes" wording for its
  pull+push button.
- **One distribution for everything: the GitHub package is an extension
  too.** The release asset is now `GNToolkit-<version>-github.zip` — the
  same extension layout as the platform package plus the optional
  system-Git engine, with Blender installing the bundled wheels when the
  extension is enabled. The legacy `scripts/addons` zip, its wheel-path
  loader and the platform-strip source markers are gone; the repository
  contains no `sys.path`/`sys.modules` manipulation anywhere.
  `build_platform.py` builds both boxes (add `--include-git` for the
  GitHub one). **Migrating:** replace a manual install once — install
  the extension package and remove the old `scripts/addons/GNToolkit`
  folder; the two cannot coexist.

### Fixed

- **Real-file fidelity, found by the new splash roundtrip gate step.**
  Cloning the real `blender-5.1-splash` scene (151 groups + 47
  materials) now round-trips with zero divergences and all 198 entries
  Synced after Track Folder. Fixes: Bake node outputs are matched by
  NAME (their `Item_N` ids are positional and were rewired to
  neighbouring sockets); missing Image/Text/Object/Collection/Material
  node references are recreated as NAMED PLACEHOLDERS so the reference
  survives (content is not versioned — Blender's own append does the
  same, a notice says so); homonymous interface INPUT/OUTPUT items
  canonicalize by (name, direction) so the recreation order Blender
  imposes no longer reads as a change; `color_tag` folds its default and
  the sanitized ''. `HASH_VERSION` 21.
- **Group Input/Output socket defaults no longer swap when identifiers
  were recycled.** Legacy files store interface sockets with renumbered
  ids (`Socket_2` on the first display socket, real `blender-5.1-splash`
  case); the rebuild matched serialized defaults by that stale id and
  silently exchanged values between adjacent sockets (Fill/Falloff
  0.8/0.5), which surfaced as false "Changed in JSON" right after
  tracking a fresh clone. Interface sockets are now matched by
  name/position (the rebuilt interface order), like group-node sockets
  already were.
- **Import reports no longer count freshly created owners as issues.**
  Creating a missing material/world while importing is logged as an
  informational notice (Console) instead of adding to the "issue(s)"
  count of the finish message — a clean 47-material clone now reports
  "47 material/world imported, 0 issue(s)".
- **Exporting a package no longer aborts on unreadable NODES
  modifiers.** A single modifier whose legacy ID-properties cannot be
  read (Blender 5.x raises TypeError for some types; hit with the real
  `blender-5.1-splash` scene, 1799 modifiers) now serializes with empty
  inputs and is logged, and any unexpected per-modifier error skips that
  modifier instead of killing the whole export.
- **Cross-version tracking is normalized.** Properties that exist in
  only some Blender versions (or whose default text differs per version)
  now fold to absent when they carry their default, class-level `bl_*`
  tree text (tooltips/labels) and the per-session `is_runtime_data` flag
  are excluded from the hash, and `default_input` folds both its enum
  default and the sanitized `''` that older exports wrote for invalid
  legacy values, so
  the same group hashes identically when tracked from 4.2 and from 5.x:
  a project tracked from 4.2 is reported as synced when opened in 5.x
  (and vice versa after one import). Non-default values stay real
  differences. `HASH_VERSION` 21; stored baselines are re-stamped by the
  existing migration as usual.
- **Node references survive import again when a mode switch resets
  them.** Enum properties are now applied before the remaining ones, so
  the `mode` switch of Script and IES Texture nodes no longer clears
  their `script` / `filepath` values during import.
- **Interface socket ranges survive import.** Writing a socket's default
  value clamps an out-of-range max up to min (Blender leaves the
  `-FLT_MAX` "unset" sentinel as `0`); the serialized `min_value` /
  `max_value` are now re-asserted after the default value is written, in
  both the creation and the post-wiring passes.

## [0.3.3] - 2026-10-10

### Fixed

- **Interface socket subtypes set on a base class are serialized.** The
  serializer read `subtype` through the ID-property getter
  (`item.get('subtype')`), which raises on interface items and was
  swallowed: a plain Float socket with a manually chosen subtype (Angle,
  Distance, …) or a Vector with Translation/XYZ was written to the JSON
  without it, so the rebuilt group degraded to the base type. The read now
  uses the RNA attribute (the earlier 5.2 fix covered subtype *classes*
  only, via the class-name remap).
- **A vector dimension edited on a base class survives the roundtrip.** A
  plain Vector socket set to 2D (no `...2D` class name) lost its dimension
  on import: `dimensions` was skipped on the premise that the class name
  always carries it. It is now serialized explicitly when the class name
  does not encode it, and restored by the importer. Regression: both
  covered by the RNA oracle on the real 582 groups.
- **Socket `hide` on Group Input/Output proxies survives the roundtrip.**
  Blender re-synchronises the proxy sockets whenever the interface changes
  during wiring and post-sync, resetting their per-instance `hide` state
  after the defaults pass; a late pass re-applies it (7 real groups).
- **The canonical hash folds socket-class variants to their base form.**
  The same interface socket can be spelled as a 5.2 variant class
  (`NodeSocketFloatAngle`, `NodeSocketVectorXYZ`) or as its base class
  plus a subtype/dimensions property; the importer recreates variants
  from the base type and Blender keeps the recast class, so source and
  rebuilt trees disagreed on `bl_socket_idname` and the folder-recreation
  gate hashed identical content as different (41 groups). The
  canonicaliser now folds both spellings to base + `dimensions`/`subtype`
  — the same equivalence the RNA oracle declares in its contract.
  `HASH_VERSION` 15 (includes the subtype/dimensions serialization above;
  14 was never released).

### Verified

- **Independent RNA oracle in the release gate.** A generic RNA walker
  (no GNToolkit imports, no project lists) dumps source and rebuilt
  GeometryNodeTrees and a pure-Python comparator diffs them against the
  declarative contract S v1 (every exclusion carries its rationale).
  Runs on the 5.2 all-nodes fixture and the real 582-group project, with
  an automated double negative control (mutated default and deleted tree/
  node custom properties must be detected). Currently: zero differences
  outside S on both corpora. Test-only artifact (`tests/diag_rna_oracle.py`,
  local), four gate steps.

## [0.3.2] - 2026-10-10

### Added

- **`gnt_check.py --diff A B`**: readable semantic summary of what changed
  between two JSON versions (folders or files, standalone files or unified
  packages): interface items, nodes added/removed grouped by name prefix,
  value/property changes and re-linked connections; layout-only properties
  (position, sizes, selection) are ignored. With `--repo` and `--subdir`,
  A and B can be git revisions (e.g. `--diff HEAD~1 HEAD --repo . --subdir
  motor/NodeGroups`). Repo tool, not part of the extension package.
  Motivated by live feedback ("human readable commits" for large
  single-tree projects). Regression: `tests/test_gnt_check_diff.py`
  (9, gate).
- **Commit-message suggestion.** "Git Commit…" pre-fills its message from
  the same semantic comparison: groups changed since their JSON plus the
  new ones, with compact counts ("SP - SubD to Compound: +37/-4 nodes,
  +83/-37 links; add SP - Split N-Gons (307 nodes)"). The comparison lives
  in the shared `semantic_diff.py` module (also used by `gnt_check --diff`).
  Regression: `repro_folder_flow` check 7b (gate).
- **ColorRamp and CurveMapping contents are versioned.** The Color Ramp
  (`ShaderNodeValToRGB`) and the Float/Vector Curve nodes keep their ramp
  and curve data in read-only struct properties that were skipped
  silently: editing a ramp did not move the canonical hash and the
  importer rebuilt the node with its default content. The serializer now
  dumps those structs (`__struct__` marker: elements with position/color,
  curves/points with locations and handle types) and the importer restores
  them; the real project's four custom ramps round-trip 582/582.
  Regression: `tests/test_struct_props.py` (15, gate 5.1/5.2).
- **Custom properties are versioned.** User-defined ID properties on node
  trees and nodes (the real projects store `sp_version` on every tree and
  `_nd_orig_use`/`_nd_orig_color` on many nodes) lived only in the .blend:
  a rebuilt group lost them and editing them did not move the canonical
  hash.  They are now serialized (`custom_properties`, omitted when
  empty; the add-on's own `gnt_*` bookkeeping stays out), hashed and
  restored on import (`HASH_VERSION` 13).  Regression:
  `tests/test_custom_props.py` (12, gate 5.1/5.2).

### Fixed

- **Panels refresh automatically after sync actions.** Track Group, Track
  All, Track Folder, Track deps, Commit All, Commit Modified, Commit to
  JSON, the commit review and Stop Tracking now recalculate statuses and
  invalidate the git state, so the Sync/Collaboration panels show the new
  numbers immediately instead of keeping stale values (and the subtle
  "No status yet" hint) until a manual Refresh Status.
- **Canonical folder export.** "Export package" with folder structure now
  writes one-group packages (the same shape the commits write), so the
  first commit after a folder export no longer rewrites every file: a
  one-group change is a one-file diff (previously the whole folder was
  re-serialized into the package shape). Regression: `repro_folder_flow`
  check 2b (gate).
- **"Changed in JSON" rows offer "Commit".** The issue row for a group
  whose JSON differs from the tracked baseline now includes a Commit button
  (keep the .blend version; the safety guard is bypassed for this explicit
  action) plus a line explaining the direction ("Pull applies the JSON,
  Commit keeps the .blend version").
- **Enum-flag properties are serialized in a stable order.** RNA enum-flag
  properties (e.g. the `mode` of a "Set Handle Type" node) come back as
  Python sets, whose iteration order changes between processes (string hash
  randomisation): two exports of the same .blend could produce different
  JSON and different hashes. Sets are now sorted in `codec.clean_value`;
  baselines are re-stamped automatically (`HASH_VERSION` 10). Regression:
  `tests/diag_enum_flag_determinism.py` (two Blender processes with
  different `PYTHONHASHSEED` must serialize identical JSON).
- **Tiny float values are no longer collapsed to zero.** The serializer
  rounded floats to 6 *decimals*, so values with `|v| < 5e-7` — e.g. the
  default `Epsilon` of Compare nodes (1e-7), 114 sockets in the real
  project — were stored as `0.0`: the JSON did not represent the source and
  a rebuild restored `0.0`. Tiny magnitudes now keep float32-level
  significant digits; normal magnitudes keep the previous rounding
  (`HASH_VERSION` 11). Regression: `tests/diag_float_precision.py`
  (gate 5.1/5.2).
- **Data-type-driven socket defaults were invisible to the hash.** The
  active-socket table was keyed `"COLOR"`/`"VECTOR"` while Blender reports
  `"RGBA"` (Compare) and `"FLOAT_VECTOR"` (Random Value): those active
  sockets were treated as inactive and dropped from the canonical hash, so
  editing the default of a color Compare or a vector Random Value did not
  move the hash — a real false "Synced" on 5.1 and 5.2. The tables now use
  the identifiers Blender actually reports, per node, and an unknown data
  type keeps its sockets (a visible mismatch beats a silent drop).
  Regression: `tests/test_socket_active_types.py` (13, gate 5.1/5.2).
- **Tiny float components collapsed in mathutils values.** The 0e20e5d
  precision policy covered scalars, but the contiguous mathutils branch
  still rounded to 6 absolute decimals: a rotation socket default of 3e-7
  (an Euler on the Rotation input of Rotate Rotation) serialized as 0.0.
  Both branches share `_round_float` now (`HASH_VERSION` 12). Regression:
  `tests/diag_float_precision.py` checks 10-12.
- **`None` values stay `null`** in the serializer instead of the string
  `"None"` (latent today: the properties that can be `None` are skipped).
- **Deterministic import order**: `dependency_ordered_names` sorts each
  node's children before recursing (the set iteration order could vary
  between processes; the rebuilt scene was unaffected).
- **Console ASCII follow-up**: report messages built in variables
  (`parts.append`/`msg =`) are ASCII too — a few em dashes and arrows had
  survived the earlier sweep and showed as mojibake.

### Changed

- **Import reports count value coercions**: non-trivial coercions and
  fallbacks during an import are summarized in the result ("N value
  coercion(s)"; details in the log with `GNT_DEBUG=1`) instead of being
  silent.
- **Cross-process determinism sweep in the gate**:
  `tests/diag_export_determinism.py` exports the real 582-group project in
  two Blender processes with different `PYTHONHASHSEED` values and requires
  all 638 files to be byte-identical.
- **Distinct buttons in Sync Issues**: the panel no longer repeats the
  "Refresh Status" label three times; it offers "Check Statuses" (nothing
  checked yet) and "Re-check Issues" (collapsed list / bottom), leaving the
  main "Refresh Status" in the Sync panel.
- **Commit with Review also lists diverged groups**: groups whose JSON
  differs from the tracked baseline appear with the default *Skip* (a
  conscious *Keep Blend* commits the .blend version over the JSON).

## [0.3.1] - 2026-10-08

### Fixed

- **No manual Python path/module handling.** The embedded engine relies on
  Blender installing the packaged wheels when the extension is enabled: the
  `sys.path` fallback was removed from the engine and from the network
  worker (the legacy add-on build keeps it in a block that is stripped from
  the platform package), and the worker receives the wheel location through
  the standard `PYTHONPATH` environment variable. The engine cache reset no
  longer reads Python's module registry — it only clears its own cached
  repository state.
- **Import feedback.** Import Package/Folder reports imported vs skipped
  ("already exist") counts, and both import dialogs point to *Update
  existing groups* (or *Pull from JSON* for tracked groups) when a group was
  skipped — an import that changes nothing no longer looks like a silent
  success.
- **Pull identity.** A pull can no longer import an arbitrary group from a
  package under a missing group's identity: when the tracked name is not in
  the package, the pull fails with a clear reason (the single-group rename
  tolerance is preserved, and individual pulls surface their failures
  instead of reporting success).
- **History dates.** The embedded engine added the commit timezone — which
  dulwich reports in seconds — as if it were minutes, shifting the dates
  shown in the history panel by days.
- **Cyclic JSON is stopped.** A hand-edited package where two groups
  reference each other no longer recurses until `RecursionError`; the import
  reports the cycle and continues with the rest.
- **Stuck progress bar.** *Track Group* now ends its progress indicator on
  every cancelled path.
- **Renamed files in the system-Git engine.** `git status` renames/copies
  (`-z` pairs) are parsed correctly instead of listing a mangled path.
- **Multi-input connection order is now part of the canonical hash.** The
  order of the links into a multi-input socket (e.g. Join Geometry) is
  functional — it defines the index ranges of each domain, and external
  node tools may deliberately change it. Serialization and rebuild already
  preserved it; the hash compared the links as a sorted set, so a reorder
  was invisible to status checks. Baselines are re-stamped automatically
  (`HASH_VERSION` 9).
- **ASCII-only console messages.** Blender's console on Windows (codepage
  850) rendered typographic characters in reports/logs as mojibake
  (`Package import finished … ÔÇö`); every report, log and print string is
  plain ASCII now.
- **`gnt_check.py` version guard.** The sidecar records the hash-algorithm
  version that produced its baselines; a checker from a different release
  now refuses to compare (exit `3`, with instructions) instead of reporting
  every group as changed. README and the CI template document that the
  checker and the add-on must come from the same release.

### Changed

- **Manifest copyright** now credits the authors of the bundled wheels
  (dulwich, keyring and dependencies) alongside the add-on author.
- **Manifest build rules** (`[build] paths_exclude_pattern`): a standard
  `blender --command extension build` from the repository no longer packs
  the system-Git engine, docs, scripts, tests, tools or dev files. The
  uploaded package is still built with `build_platform.py`, which
  additionally strips the legacy-only code blocks and enforces the
  compliance guards (Blender's build cannot remove code blocks).
- **Reproducible platform build**: `build_platform.py` (repository tool,
  next to `gnt_check.py` in the GitHub repository) is the canonical builder
  for the uploaded package: it applies the platform file set, strips the
  legacy-only source blocks and enforces the compliance guards, so the
  package can be rebuilt from a clean checkout. The build is deterministic;
  the maintainer gate only adds Blender's `--command extension validate`.
- README scopes `gnt_check.py` and `scripts/` as GitHub repository tools
  (they are not part of the extension package).
- **Network timeout**: raised from 60 s to 300 s with a message that
  distinguishes a timeout from a failed operation.
- **Unencrypted-token warning**: saving credentials without an OS vault now
  warns in the panel and in the save report instead of reporting success.
- **Atomic lock files** (`O_CREAT|O_EXCL`) and a shorter wait (2 s) for
  interactive reads, so concurrent sessions cannot both "acquire" a lock and
  a locked file stalls the UI for less time.
- **Console noise**: importer/codec diagnostics (`[DEFAULT_VALUE]`,
  `[COERCE]`, `[OK]`) go to the add-on log at debug level; set `GNT_DEBUG=1`
  to see them on the console. Issue messages from the tracker are also
  written to the log file now. Measured on a live Windows console: a printed
  line costs ~0.36 ms while a dropped debug record is ~0.0003 ms, so large
  imports no longer spend seconds scrolling the console.
- **Issue tracker naming**: `has_issues`/`issue_count` are the documented
  names (`has_errors` remains as a legacy alias) and `warn_count` counts
  warnings only.

## [0.3.0] - 2026-10-07

### Added

- **Embedded Git engine.** Collaboration no longer needs any external
  program: a pure-Python engine (dulwich, bundled as wheels) handles the
  repository state, commits, history and the network operations. The
  platform build ships only this engine; the GitHub builds also keep the
  optional system-Git engine (`Automatic` uses it when installed).
- **Network worker.** Fetch/pull/push run in a small out-of-process worker
  (Blender's bundled Python) polled between UI ticks and cancellable at
  any time; credentials travel over its standard input, never in command
  lines or logs.
- **Per-host credentials** with a layered store: session → environment
  (`GNT_GIT_TOKEN`) → OS keyring → add-on preferences, plus Save/Forget in
  the Collaboration panel (masked token field; when the vault stores the
  record the plain-text field is cleared).
- **Fast panel refresh.** Repository state is served from a stat signature
  when nothing changed (~28 ms on the 582-group reference project) and
  re-scanned only when index, refs or tracked files actually changed.

### Changed

- **Collaboration messaging**: the panel no longer presents Git as a
  requirement — the engine is bundled and everything else keeps working.
- **Commit identity** falls back to `GNToolkit <noreply@localhost>` when
  the repository has no configured user.

## [0.2.9] - 2026-10-05

### Changed

- **The legacy add-on list description fits on one line again.** It now
  reads just the tagline ("Version control with semantics for Blender node
  trees.") instead of a paragraph that was cut off in the Preferences list.

- **Git is presented as what it is: optional.** The Collaboration panel now
  reads "Git not found — collaboration is optional / Everything else works
  without Git" instead of asking to install it as if it were required, and
  the messages shown when Git Commit or Git Sync cannot run say "install
  Git only for Collaboration". Only that panel uses Git;
  everything else works without it — JSON commit and import (Commit,
  Commit Modified, Commit All, Commit with Review, Pull from JSON) and
  package export/import (active group, batch, folder, multi-group),
  tracking (Track Group / Track All /
  Track Folder / Track from Existing JSON, dependency auto-link), per-group
  statuses (Synced, Edited Locally, Changed in JSON, Conflict, Missing…),
  external JSON change detection (mtime + hash), JSON↔.blend conflict
  resolution (Keep JSON / Keep Blend), selective import + picker (F3),
  audits (impact, duplicates, health, cross-project) + geometry validation,
  and sidecar save/reload, backups and atomic writes. Every Git entry point
  degrades gracefully, now covered by `tests/diag_no_git.py`, which runs
  the core flow (link, statuses, export, save/reload) with Git stripped
  from `PATH`.

### Fixed

- **Tracking a group before the .blend is saved stored a bogus `//` path**
  (relative to the process working directory instead of the future file).
  Once the .blend was saved elsewhere, the tracked JSON resolved to a
  non-existent location and the group showed as *JSON File Missing*.
  Tracked paths now stay absolute until the first save; the save handler
  converts them to blend-relative, as intended.

- **Backing up a JSON on another drive no longer aborts the operation.**
  The backup mirror path used `os.path.relpath`, which raises on Windows
  when the JSON and the .blend live on different drives; the copy now
  falls back to the file name instead of failing the whole batch. Mass
  writes also skip the snapshot while the .blend has never been saved
  (there is no project folder to back up to yet) instead of writing a
  stray `backups/` next to the process working directory.

## [0.2.8] - 2026-10-02

### Added

- **Dependency impact now covers object/modifier consumers.** Besides the
  groups that depend on a group (direct + transitive closure from the sidecar
  metadata), `gnt_check.py --impact` — auto-discovering the `Modifiers/`
  exports next to the sidecar or via `--modifiers DIR` — and the Sync Issues
  audit report the **objects using the group as a modifier** (from the
  exports, or the live .blend inside Blender). `--json` gains a `modifiers`
  list.

- **Optional impact step in the CI template** (`docs/CI_TEMPLATE.md`):
  `gnt_check.py --impact "Group" --baseline …` as an informational check.

- **Conflict resolution is now reachable from the Sync panel.** A
  conflict box is always visible: with conflicts it lists the conflicted
  groups with Keep JSON / Keep Blend buttons (first 8 rows, the rest
  pointed to Sync Issues); without conflicts the same buttons stay
  visible but disabled ("when a group differs on both sides"), so the
  resolution path is discoverable before the first conflict; before the
  first status check the panel hints "No status yet — click Refresh
  Status" instead of staying silent.

- **Save reminder after pull.** SyncManager tracks a pending-save flag set
  by every pull/rebuild (Pull from JSON, Keep JSON, Import Modified,
  picker Import). The Sync panel shows "Pull applied — save the .blend to
  persist (Ctrl+S)" until the file is saved.

- **External JSON change detection.** While the .blend stays open, a
  throttled mtime scan (Sync panel draw, ~2 s cadence) detects tracked
  JSON files changed outside Blender — git revert/checkout/pull from
  another tool — and flags the affected groups as "Changed in JSON" (or
  Conflict when they also had local edits), with a status-bar notice,
  without a manual Refresh. Content is verified by hash, so a file that
  only changed timestamp is not flagged and not re-read.

- **Library-linked node groups are detected and excluded from
  tracking/rebuild.** Node trees linked from a .blend library
  (`tree.library`) cannot be edited by Blender: Track Group, Track All,
  Track Folder…, Track from Existing JSON, untracked-dependency discovery
  and the import auto-link skip them and report the count ("make them
  local to track"); Pull and Keep JSON refuse them explicitly ("is linked
  from a library — make it local to pull"); the project audit gains a
  `library-linked` bucket; batch Pull reports `linked-skipped`.

- **Headless export script** (`scripts/export_all_json.py`): export every
  Geometry Nodes group to a GNToolkit folder export in
  `blender --background`, documented in the README and the manual.
  `--make-local` turns the library-linked trees that participate in the
  export (geometry groups, their transitive group-node references and
  geometry-nodes modifiers) into local copies first — so a setup linked
  from an addon's `assets.blend` can be versioned and pulled back.

- **Scale: JSON files are parsed once, not once per group.** Parsed data
  and per-group canonical hashes are cached by `(path, mtime, size)` with
  a small LRU (4 files), so committing, pulling or checking one group of
  a 1000+ group package does not re-parse the whole file each time; a
  touch-only change is not re-read. `hash_utils.clear_json_cache()` drops
  the cache.

- **Refresh Status runs in chunks.** `gn.sync_check` processes the
  project in batches through the timer pump, showing `Checking M/N…` in
  the panel and keeping Blender responsive on very large projects; the
  synchronous `check_all_statuses()` API is unchanged for headless use.

- **The Sync Issues list caps the drawn rows** at 200 with an "…and N
  more" line — counters stay exact and the panel stays responsive with
  thousands of issues.

- **Mass operations ask before running.** Track All and Commit
  All/Commit Modified show a confirmation with the group/file counts
  (plus skipped library-linked groups for Track All) whenever more than
  one group is affected.

- **Backups before overwriting.** Mass writes (Track All, Commit All,
  Commit Modified) copy the JSON files they are about to replace into
  `<blend folder>/backups/<timestamp>/` and keep the last 5 snapshots.

- **Failed pulls are listed and retryable.** A batch Pull keeps each
  failing group's name and reason in the Sync panel with a **Retry
  Failed** button (and a Dismiss button); one raising group no longer
  aborts the whole batch.

- **Port a multi-file library without touching the sources.** The batch
  export can skip groups linked from given libraries
  (`gn.export_batch_json`'s *Exclude Libraries* field, or the script's
  repeatable `--exclude-library`), and the new headless
  `scripts/import_all_json.py` rebuilds a folder/package export into one
  master .blend where every group is local. Export each source read-only,
  import the union into the master, track it: a library spread over
  several linked .blend files (asset levels) becomes a single versioned
  project. `--make-local` in the export script now only writes the .blend
  when `--save` is given — without it the conversion is in-memory and the
  source file is never rewritten.

### Removed

- **Dead `gn.sync_resolve` operator** (superseded by
  `gn.sync_resolve_blend` / `gn.sync_resolve_json`).

### Fixed

- **Imported groups keep their fake user.** The importer forced
  `use_fake_user` before applying the serialized tree properties, and
  those then set it back to `false`: importing groups into a fresh .blend
  and saving dropped every zero-user group. The file-management flags
  (`use_fake_user`, `use_extra_user`) are no longer applied from the JSON
  and the fake user is forced after the properties.

- **Conflict resolution reports failures instead of pretending success.**
  Keep JSON / Keep Blend now surface errors (a library-linked group, an
  unwritable JSON file) as an error report instead of the previous
  unconditional success message.

- **`--health` / `missing_json_files` now resolve Blender-relative paths.**
  Tracked `json_path`s are stored as `//582/NodeGroups/…`; joining them
  naively made every file look missing on real sidecars (583/583 false
  positives on the reference project). Paths are now resolved against the
  sidecar folder, `//` marker included.

## [0.2.7] - 2026-09-29

### Added

- **Cross-project identity (`gnt_check --cross`).** Compare two or more
  projects (folders of per-group JSONs, or standalone/package JSON files)
  by canonical content hash, without Blender: *shared* buckets (the same
  logic shipped in several projects, even under different names), *forks*
  (a group name present in several projects with diverging versions, with
  the per-version spread) and per-project group/unreadable counts.
  Deterministic, supports `--json`; `--strict` exits non-zero when
  divergent forks exist (a library repository can gate on it). Pure
  `audit.cross_project`, covered by `tests/test_cross_project.py` in the
  release gate.

- **Copyable CI template for project repositories (`docs/CI_TEMPLATE.md`).**
  A ready-to-copy CI recipe that fetches `gnt_check.py` at a pinned tag and
  runs the JSON-side status check (`--strict`) plus the duplicate and health
  audits on every proposed change touching `NodeGroups/` or the `.gntsync`
  sidecar: an accidental overwrite, a missing file or an unresolved merge
  conflict fails the change before anyone merges. The two commands are the
  same on any CI runner — the document includes an example workflow for a
  hosted CI service. The template is part of this repository only — it never
  enters the extension zip. Pinned to `v0.2.7`; until that tag exists, pin
  `v0.2.5` (the template's commands are unchanged between tags).

### Changed

- **Public framing.** The tagline and store copy now read *"version
  control with semantics for Blender node trees"* (Geometry Nodes is the
  first supported tree type) instead of "for Geometry Nodes": README,
  `blender_manifest.toml` tagline, `bl_info` description and the store
  text. The tagline ships inside the manifest, so the platform listing
  shows it from the next version upload; the store description can be
  updated from the extension edit page right away.

- **Author metadata aligned with the manifest**: `bl_info` now mirrors the
  `blender_manifest.toml` maintainer.

### Fixed

- **The JSON lock no longer interrogates the operating system**
  (`sync_manager.py`). The stale-lock check used a Windows-only OS call
  (`ctypes.windll.kernel32.OpenProcess`) to test whether the PID that took
  the lock was still alive; it is replaced by time-based staleness — a lock
  older than 3× `LOCK_TIMEOUT_SECONDS` (15 s) is treated as orphaned — while
  keeping the same-PID re-entrancy. Same behaviour, and no OS-level or
  platform-specific calls remain in the add-on.

## [0.2.6] - 2026-09-28

### Fixed

- **UTF-8 BOM removed from `sync_operators.py`.** Python tolerates a BOM
  when importing, so the release gate never blinked, but a BOM breaks
  plain-text tooling that parses the shipped files with `ast.parse`
  (`SyntaxError: invalid non-printable character U+FEFF` on line 1). The
  three bytes are gone.

- **Repo row display name no longer builds on a literal backslash**
  (`git_integration.py`): `root.rstrip("\\/")` became
  `os.path.basename(os.path.normpath(root))` — same result for drive
  roots and UNC paths, with no backslash-based stripping left.

## [0.2.5] - 2026-09-28

### Added

- **Untracked dependency groups are detected and filed before a commit.**
  A tracked group that gains a new nested group locally used to commit a
  reference to a group that exists in no JSON — the collaborator (or a
  later folder import) got a dangling Group node with no sockets. The
  Sync Issues panel now lists every untracked dependency group found in
  the .blend (one row per child: name, parent and a **Track** button),
  and **Commit with Review…** shows one row per child (default: track)
  so they are filed and committed together with their parent. Tracking
  follows the layout recorded for the parent at tracking time (`layout`
  metadata, inferred from the file for older entries): folder exports
  get a per-group JSON next to the parent's file — reusing an existing
  file when it already holds the group, never rewriting it — while
  master packages get the group added to the same file (surgical
  update). Plain **Commit** / **Commit Modified** / **Commit All**
  buttons only warn ("N untracked dependency group(s) were NOT
  committed") — no surprise writes. The hidden `gn.sync_link_deps`
  operator (it scanned the parent's JSON, so a brand-new .blend group
  was invisible to it) is removed. Regression:
  `tests/test_untracked_deps.py` (20 checks on 5.1 and 5.2, in the
  release gate).

- **Headless JSON-side status check (`gnt_check.py`).** The JSON side is
  now usable without Blender: `python gnt_check.py <folder-or-package>
  [--baseline project.blend.gntsync | flat.json]` hashes every group with
  the same canonical hasher the addon uses inside Blender and reports
  synced / changed / missing groups (exit 0/1/2, `--json` for machines,
  `--strict` to fail on unreadable files, `--selftest` to prove the
  hasher runs without bpy). Baseline accepts a `.gntsync` sidecar (paths
  resolved against its directory) or a flat `{group: hash}` JSON. The
  module loads `hash_utils`/`constants` through a synthetic package, so
  no addon module is touched and `bpy` is never imported. The release
  gate gained a `gnt_check` step (selftest + optional folder validation),
  and the README documents the CI/hook workflow. Reference run: 582
  groups in ~2.5 s. The description now centers the semantics — sync is
  one application of the change/conflict layer — while the supported
  scope stays explicit: Geometry Nodes groups today.

- **Project audits: impact, duplicate logic and health (`audit.py`).**
  Pure-Python audit layer over the data the addon already stores,
  exposed through `gnt_check`:
  - `--impact <group>` — reverse dependency graph + transitive closure
    over the metadata's `depends_on` uuids: *what breaks if I change this
    group?* Accepts a group name or uid, cycle-safe, reports direct vs
    transitive dependents. Reference: a utility group with 209 dependents
    in the 582-group project.
  - `--duplicates` — content hash that ignores group identity (the group
    name and the name-derived `node_tool_idname`) so the same logic under
    two names is found deterministically.
  - `--health` — consolidated JSON-side report: unreadable JSONs, git
    conflict markers (so the checker does not die on a conflicted file),
    missing files recorded in the metadata, `depends_on` references to
    untracked groups, and duplicate buckets.
  - All modes support `--json`; `--health --strict` exits 2 on
    unreadable/conflicted files. Pure tests: `tests/test_audit.py`
    (26 checks, no bpy) — in the release gate.
  - **In the addon**, the Sync Issues panel gains an **Audit** box
    (Run / Clear) that fills a Scene-level report (`Scene.gnt_audit_state`,
    same pattern as the import picker): summary line plus one entry per
    finding (duplicate buckets, untracked references, missing/unreadable/
    conflicted files, and the impact of the group selected in the Node
    Editor — or an explicit group passed to `gn.audit_project`). JSONs are
    read through `audit.group_data_from_file`, so a conflicted file is
    reported instead of crashing the audit. UI test:
    `tests/test_audit_ui.py` (8 checks on 5.1 and 5.2) — in the gate.

- **"Fetch remotes on open" is now an explicit preference (on by
  default).** The silent fetch that every tracked repository received
  when a .blend was opened now lives behind a Collaboration-panel toggle
  and respects Blender's *Allow Online Access* setting, so network access
  is never implicit; `Git Sync`/fetch require online access while the
  local `git status` refresh and Git Commit keep working offline.
- **File logging and friendlier write-permission errors.** Link/Export/
  Import progress messages go through a `GNToolkit` logger that writes
  `gntoolkit.log` in `bpy.app.tempdir` (overwritten per session) while
  keeping the terminal output identical; a JSON write to a read-only or
  unwritable location reports "save the .blend file in a writable
  location and try again" instead of a generic failure.

### Fixed

- **Rebuilt Menu Switch items keep their serialized `Item_*`
  identifiers.** A fresh Menu Switch node carries two default items
  (`Item_0`, `Item_1`) and creating items after `clear()` continues the
  node's counter (`Item_2`, ...); identifiers cannot be assigned through
  RNA in 5.x. Modifier menu values are matched against those identifier
  suffixes, so a rebuilt menu whose serialized value pointed at
  `Item_0`/`Item_1` resolved to no item and every menu-driven chain
  evaluated empty (the 8 known object divergences of the headless
  recreation verifier: displaced surfaces rendered undisplaced). The
  rebuild now grows the item collection up to the highest serialized
  suffix and removes the unwanted items, reproducing the original
  identifiers exactly; the recreation verifier reports 35/35 with the
  allowlist now EMPTY (any divergence fails again). Regression:
  `tests/verify_project_recreation.py` and `tests/test_52_new_nodes_e2e.py`.

- **Modifier inputs with legacy identifiers survive 5.2 imports again.** On
  Blender 5.2, NODES modifier inputs are keyed by interface-socket identifier:
  sockets added recently use `Socket_N`, but sockets inherited from older files
  keep `Input_N`. The input iterator filtered for the `Socket` prefix, so every
  legacy-keyed input (e.g. an explicit Resolution=32 on a Curvatures Probe) was
  silently dropped on export, import and Pull, falling back to the interface
  default and changing the evaluated result. Regression:
  `tests/test_modifier_inputs_pull.py` (D1/D2, 5.1 and 5.2).

- **Modifier enable flags survive package import.** `show_viewport` and
  `show_render` are now serialized with each modifier task and restored on
  import — a modifier the artist switched off used to come back enabled
  after a recreation, changing the visible result. Older packages without
  the keys import unchanged. Regression: `tests/test_modifier_flags.py`
  (7 checks, 5.1 and 5.2, in the gate).

- **Group inputs with duplicated socket names round-trip again.** The
  final re-apply pass resolved same-named sockets by the FIRST name match
  whenever the interface map was unavailable (in-place rebuilds), so the
  second duplicate's value overwrote the first: a Switch input flipped on
  re-import and two reference groups hashed differently. Defaults and
  re-apply now disambiguate duplicates by POSITION (the Nth serialized
  record maps to the Nth same-named socket), matching the positional
  semantics already used for link wiring; all 582 reference groups hash
  identical again and in-place rebuilds are idempotent. Regression:
  `tests/test_dup_socket_defaults.py` (5 checks, 5.1 and 5.2, in the
  gate).

- **Menu Switch items are rebuilt in serialized socket order.**
  `menu_items_data` order can differ from the item sockets, which shuffled
  item names/values on rebuild; the `Item_*` sockets now drive the
  recreation (`menu_items_data` stays as fallback).

- **Connected-socket defaults are no longer serialized.** The canonical
  hash and the importer already ignore defaults of linked sockets (the
  link drives the value), so writing them only produced phantom
  differences on every re-export of a real project. Existing JSON files
  import unchanged.

- **Native crash when rebuilding a group whose modifiers carry array
  inputs (5.2).** `IDPropertyArray` values captured by the modifier-input
  snapshot are views into the modifier's id-properties storage, which is
  freed when the interface is rebuilt; restoring the captured view crashed
  Blender with an `EXCEPTION_ACCESS_VIOLATION` (reproduced in-place on the
  582-group reference project). Snapshots now materialize arrays to tuples
  (and drop dangling datablock pointers), so the values survive the
  rebuild and the restore can never write a stale view. Regression:
  `tests/test_modifier_array_restore.py` (3 checks on 5.2; skips on legacy
  pre-5.2 modifier inputs).

- **Package imports rebuild groups in dependency order (children first).**
  Rebuilding an existing project in arbitrary order resolves parent links
  through stale child-socket identifiers: with overlapping identifiers the
  link's recorded id resolves to the wrong socket, and cross-group links
  end up dropped or misrouted. `GN_OT_ImportBatchJSON` now orders its
  group list with `dependency_ordered_names()` (cycle-safe); on the
  582-group reference project this rebuilt all 582 groups bit-identical
  where arbitrary order left hundreds of groups diverging. Regression:
  `tests/test_import_order.py` (8 checks on 5.1 and 5.2; in the gate).

- **One broken group no longer kills the modal import.** An exception
  while rebuilding a group now aborts only that group: it is recorded in
  the tracker (ERROR, with traceback) and the modal continues with the
  remaining groups — previously an unhandled exception ended the modal
  mid-import (observed in the wild at 415/582 groups) and left the
  project half-updated.

- **Modifier stack order survives package import.** The folder/package
  export did not record each NODES modifier's position in the object's
  stack, and the import applied the modifier files in folder order —
  chained modifiers (e.g. a convert-then-mesh chain) were attached
  reversed and the evaluated result was different or empty in a freshly
  recreated scene (verified on the 582-group project: 6 vertices with the
  original order, 0 with the folder order). Modifier entries now carry
  `order` (their index in `obj.modifiers`) and the import applies them
  sorted per object via the new `apply_modifier_tasks()` helper;
  packages exported by older versions (no `order`) keep the previous
  behavior. New regression: `tests/test_modifier_order.py` (9 checks on
  5.1 and 5.2 — order, evaluated geometry, an order-sensitivity control
  and the legacy fallback; in the gate). Note: object transforms,
  modifier enable/disable flags and mesh geometry still do not
  round-trip by design.

- **Package import was not undoable as a single step.** `GN_OT_ImportBatchJSON`
  ("Import Package/Folder") mutated `bpy.data` from its modal timer without
  declaring `bl_options = {'UNDO'}`, so the first Ctrl+Z after an import
  restored the last registered undo step — which could predate the import and
  silently roll back user work along with it. It now declares
  `{'REGISTER', 'UNDO'}`: Blender pushes the undo event when the modal returns
  `FINISHED`, making the whole import (groups + modifiers, including "Update
  existing groups") one undoable/redoable step; ESC/cancel does not push and
  headless/background runs are unaffected. The sync operators (Pull, batch
  pull, picker import) already had `UNDO`.

- **NODES modifier inputs were silently reset on every Pull/import.**
  Blender 5.2 stores modifier inputs keyed by the referenced tree's
  interface-socket identifier; rebuilding a group renumbers the
  interface, which orphaned the stored values and reset every configured
  input to its default (e.g. a meshing chain dropping from 18 to 8
  patches while the rebuilt graph itself was 100% faithful).  The
  importer now snapshots every modifier that references the tree being
  rebuilt — before the interface is cleared — and restores the values
  through an identifier remap built by `(name, in_out)` matching
  (`modifier_utils.py`); this covers Pull, batch pull, single-group
  import and package import in one place.  The package import path
  (`_apply_modifier_inputs`) also translates the serialized keys
  (export-time identifiers) through the rebuild's interface map instead
  of assuming they still match, and no longer depends on the tree being
  built in the same order.  Menu inputs are plain integer indices (they
  were already serialized) and are restored by the same pass.  The 5.1
  legacy ID-property path (where Blender itself renames the stored keys)
  is preserved as a harmless no-op.  Regression:
  `tests/test_modifier_inputs_pull.py` (15 checks on 5.2 / 14 on 5.1,
  in the release gate) — verified to fail (A5-A7) with the restore
  disabled.

- **Menu socket defaults on nodes were never serialized.** `MENU` was
  listed in `_NON_SCALAR_SOCKET_TYPES`, so `serialize_node` skipped
  `default_value` on every `NodeSocketMenu` input/output.  Per-node
  overrides on Group nodes were reset to the referenced interface
  default on import, silently changing geometry: a menu-switched meshing
  chain produced no meshed instances where the original produced the
  full patch set (the reconstructed object "disappeared").  Menu sockets
  now serialize their string enum identifier (empty identifiers are
  still omitted, matching the importer); node-level menu defaults are
  deferred to the importer's final menu pass (where `enum_items` already
  exist) instead of warning on the early attempt.  Regression: smoke T21
  (5.1), E2E T9 (5.2) and the name-agnostic folder diagnostic
  `tests/diag_menu_defaults.py` (every node-level menu default must
  reach the JSON and every rebuilt group must hash identically).
  Packages exported with the old serializer keep the lossy value and now
  show "Changed in JSON" until re-exported.

- **Nested interface panels were flattened on import.** `_rebuild_interface`
  created every PANEL with `new_panel()` but never attached it to its parent
  (the panel `parent` is read-only in the Python API; nesting requires
  `interface.move_to_parent()`), so a panel inside a panel came back at the
  root of the interface while its sockets kept pointing at it.  Panels now
  nest exactly as serialized.  The canonical hash keeps the interface item
  `parent` (empty parents excluded) so this class of divergence is visible
  in sync from now on: HASH_VERSION 8, stored baselines are re-stamped
  automatically.  Regression: smoke T22.

- **Interface socket presentation flags were lost.** `is_panel_toggle`
  and `structure_type` were skipped by the serializer and `optional_label`
  was never applied on Menu sockets, so a bool socket acting as its
  panel's toggle came back as a plain checkbox inside the panel and
  list/field structure types reset to AUTO (12 / 5 / 9 sockets in the
  reference project).  All three now roundtrip and are covered by the
  canonical hash (HASH_VERSION 8); Blender only accepts `is_panel_toggle`
  once the socket is nested in its panel, which the importer guarantees
  by parenting every item before applying properties.  Regression: smoke
  T22.

- **Blender 5.x interface sockets are now handled as a complete,
  self-verified matrix.** `parse_interface_socket_variant()` decomposes
  every `NodeSocket<Base><Subtype>[2D|3D|4D]` name (Vector's 30 classes,
  the Float/Int/String subtypes, and the integer-vector family) into base
  type + dimensions + subtype; the importer builds them in that order.
  The 12 GN-valid classes the Python API cannot build (Float/Int
  `Unsigned`, the 10 integer-vector variants — no UNSIGNED enum value, no
  `dimensions` on Int, and the `bl_socket_idname` recast crashes Blender
  with an access violation) now fall back to their base type and are
  **visible in the import report** (one WARN each: "cannot be recreated
  by this Blender version").  The tree remembers the requested names so a
  re-export never silently downgrades the JSON, and the canonical hash
  maps them to the fallback so sync shows no phantom "Changed in JSON"
  (HASH_VERSION 7).  New test `tests/verify_folder_recreation.py` sweeps
  every class discovered from `bpy.types` (never a hand list) and fails
  when a future Blender exposes one the parser does not know.

- **Blender 5.2 vector interface sockets with subtype + extra dimensions
  were dropped on import (`NodeSocketVectorFactor2D` and the whole
  family).** The 5.2 interface API accepts only the base socket types and
  the remap/subtype tables only covered the float/int/string/vector-3D
  subtypes plus the plain 2D vector variants, so `new_socket()` raised on
  e.g. `NodeSocketVectorFactor2D`.  A 582-group folder export with 10
  such sockets logged 10 `[ERROR] Failed to create interface item …`,
  lost the 14 links into/out of them (6 groups) and kept none of their
  saved defaults.  The base+dimensions+subtype recipe now recreates every
  creatable variant (including the 4D ones) exactly.

- **4-component vector defaults serialized as `mathutils.Quaternion`
  reprs.** `clean_value` handled `Vector`/`Color`/`Euler` but not
  `Quaternion`/`Matrix`, so a 4D vector subtype default (e.g.
  `NodeSocketVectorEuler4D`) became an unparseable string
  (`"<Quaternion …>"`).  Quaternions now serialize as `[w, x, y, z]`,
  matrices as rows, and `unclean_value` builds 4-component values for
  `…4D` socket types.

- **Spurious "Changed in JSON" for groups whose JSON carries `-0.0`.**
  `round(-1e-9, 6)` writes `-0.0`, which `json.dumps` prints differently
  from `0.0`; Blender stores float32 and flips the sign on re-export, so
  two identical trees hashed differently (2 groups on the real project).
  The canonical hash now normalises `-0.0` to `0.0` (stored baselines
  migrate automatically via the re-baseline mechanism).

- **Git jobs no longer run in a worker thread.** Every git call now
  happens on the main thread: a job is a small generator of stages
  executed by the existing timer pump — short local commands
  (`status`/`add`/`commit`/`rev-parse`) run inline (tens of
  milliseconds), fetch/pull/push are started as child processes and
  polled across ticks (output to temporary files, never pipes, so a
  verbose command cannot deadlock on a full buffer), and the Python
  batches (tracked-path resolution, conflict scans over hundreds of
  files) yield control between chunks. The job bodies receive the blend
  directory and the sync metadata in their payload, resolved on the main
  thread at submit time: they no longer reach into Blender data
  (`bpy.data.filepath`) off the main thread, which the previous
  worker did through the sync manager.   `shutdown_git_worker` is now
  `shutdown_git_jobs`. A repo whose `git status` fails shows the error
  in its panel row instead of failing the whole refresh.

- **JSON writes are atomic.** Packages, standalone exports and the
  `.gntsync` sidecar go through `file_utils.write_json_file`, which
  writes to a temporary file in the destination directory and swaps it
  into place with `os.replace` — previously `open(path, 'w')` truncated
  the destination first, so a crash, a full disk or a stalled write
  could leave a half-written source of truth and destroy the previous
  good copy. A failed write now leaves the old file untouched (and no
  `.tmp` files behind).

- **Folder exports can no longer silently overwrite each other.** File
  names use the same lossy cleaning rule as always (alphanumerics,
  spaces and underscores kept; `A/B` and `A:B` both become `A_B`), so
  the second file used to replace the first and the report counted node
  trees instead of files. The exporter now allocates
  unique stems (`A_B`, `A_B~<hash>` for the colliding one), falls back
  to `unnamed` for empty names and prefixes Windows reserved device
  names (`CON` → `_CON` — `CON.json` cannot be created), and reports
  the number of files actually written plus every adjusted name
  (`old → new`). The cleaning rule itself is unchanged, so existing
  folder-export paths keep working (verified against the 439 group
  names of the reference project: 0 differences). The active-group
  export dialog sanitizes its default file name too.

- **"Pull from JSON" raised `name 'conflicts' is not defined` after the
  import.** The batch pull's completion log still referenced a
  `conflicts` counter removed in an earlier refactor, so the operator
  reported `Pull failed` (the import itself had already been applied).
  Found by the new Blender 4.2 platform suite; the log now reports the
  counters that exist (`imported`, `skipped`, `errors`, `auto-linked`,
  `still differ`).

- **"Reveal" buttons were Windows-only.** Both *Reveal JSON in Explorer*
  and *Reveal Repository* called `os.startfile`, which does not exist on
  macOS/Linux (the operators only warned). They now use Blender's native
  `bpy.ops.wm.path_open`, so the folder opens in the system file browser
  on every platform.

## [0.2.4] - 2026-09-09

### Added

- **Collaboration panel (thin Git transport).** A new "Collaboration"
  panel (between Sync and Sync Issues) turns any git repository holding
  tracked JSONs into a collaboration backend — Git stays the authority
  for history, merge and credentials, the addon only drives the CLI
  (`git_integration.py`):
  - One row per detected repository (walking up from the tracked JSONs
    to the nearest `.git`): repo name, state (`clean` / `N to commit` /
    `ahead N` / `behind N` from `git status --porcelain -b`), and
    **Git Commit…** / **Git Sync** / **Reveal** buttons.
  - **Git Commit…** (dialog with a message field) stages **only the
    tracked JSON files that changed** — never `git add -A`, never the
    .blend.
  - **Git Sync** = `git pull --ff-only` + `git push`: remote changes
    arrive only when the branch is simply behind (no automatic merge,
    ever); diverged versions are refused with a clear message. After a
    clean sync the tracked groups of the files the pull changed are
    re-checked automatically ("Changed in JSON" appears without a
    manual Refresh Status); `git_sync(..., report_files=True)` returns
    the repo-relative paths the pull modified.
  - **Merge-conflict detection**: `json_read_failure_reason` gained a
    `'conflict'` reason; tracking/importing a conflicted JSON reports
    "has merge conflicts — resolve them with your git client" and the
    panel lists conflicted files with a Reveal button.
  - **History** (collapsible): the repository's latest commits and the
    active group's file history (10 entries each).
  - State refreshes on load, on Refresh Status and after every Git
    operation (cached — no subprocess per redraw); "Git not found" and
    "not a git repository" states are reported with guidance.
  - **Fetch on load**: opening a .blend now silently fetches every
    tracked repo's remote before the state refresh
    (`refresh_git_state(fetch=True)` in the load handler), so `behind`
    reflects the shared repository as-is without touching Git Sync
    first. Offline/repository-less setups are a no-op (10s timeout,
    errors swallowed — `git status` semantics otherwise unchanged).
- **Folder workflow (per-group JSON files as full sync participants).**
  The "Use Folder Structure" export (`NodeGroups/` + `Modifiers/`) is no
  longer a one-shot snapshot — it round-trips through the sync layer:
  - **Track Folder…** (`gn.sync_link_folder`): picks any file inside an
    exported folder (the `NodeGroups/` subfolder is detected) and tracks
    every group found in the JSONs against its own file — read-only,
    per-group hashes, `depends_on` edges recorded in a second pass,
    `linked/skipped/errors` report. Accepts standalone and one-group
    package files (mixed folders work).
  - **Track from Existing JSON** accepts single-group exports: a file
    with `nodes` + `name` tracks that one group (same normalization the
    F3 picker already had). Modifier exports and unrecognizable JSONs
    get clear error messages naming the file and the expected shapes.
  - **Import Package/Folder** (`gn.import_batch_json`): picking any file
    inside a folder export recreates the whole folder — groups
    (dependency-first via the shared interface maps) and modifiers
    (`Apply Modifiers` is now **on by default**; modifiers attach to
    existing objects with matching names, as before). The loader
    (`load_package_sources`) handles package files, standalone files and
    folders, including one-group packages produced by a commit.
  - **Write-back to standalone exports**: `export_to_json`/`export_all`/
    `export_all_modified`/`link_group` normalize a standalone single-group
    file into a one-group `GN_UNIFIED_PACKAGE` on the first commit
    (previously a `KeyError` — committing to a per-group export failed).
- **Encoding robustness**: JSON reads accept UTF-8 with or without BOM
  (`utf-8-sig`) and a non-UTF-8 file (e.g. saved as ANSI/Windows-1252 by
  an editor) no longer crashes with a raw traceback — the tolerant reader
  returns None and the operators report a clear, actionable message
  ("not valid UTF-8 — re-save it as UTF-8…") via the new
  `json_read_failure_reason()` classifier (encoding / json / io). The
  status-check hash reader got the same hardening.
- **Collapsible panel lists**: the Sync panel's JSON files list (one row
  per tracked file — hundreds after a folder workflow) and the Sync
  Issues list are collapsible via disclosure toggles; JSON files default
  collapsed.
- **Import diagnostics**: skipped links (endpoint not in the node map)
  are recorded as DEBUG records, and the wiring WARNs include the
  resolution flags.

### Fixed

- **"Missing in Blend" returned after every save for restored groups.**
  Blender does not persist zero-user node groups across save/reload; a
  group restored from JSON (or batch-imported) that nothing references
  disappeared from the .blend on the next open, so the sync layer
  reported it as orphan forever. The importer now gives every tree it
  creates a fake user (`use_fake_user`) so imported/restored groups
  survive saving (the canonical hash excludes that flag — sync
  detection is unaffected).
- **Links into group nodes with duplicated socket names were lost,
  silently and order-dependently.** When a dependency was not rebuilt in
  the same pass, wiring fell back to name-only socket lookup; interfaces
  can carry duplicated names (e.g. two "Switch Target End"), so both
  links of a pair landed on the FIRST socket and the second `links.new`
  silently replaced the first (a socket takes one incoming link). The
  importer now resolves such sockets **positionally**: the node's
  serialized socket order mirrors the referenced interface, so the index
  disambiguates the duplicates exactly (`_positional_group_socket`, with
  a name sanity check and fallback to the previous path). Recreation of
  the 439-group reference project from a folder export is now
  **439/439 byte-identical** (nodes, links and canonical hashes) on
  5.1.1 and 5.2.0 — previously 8 groups lost 1-4 links.
- **`ImportErrorTracker.has_errors`/`warn_count` semantics** are
  unchanged, but the recreation suite now proves the roundtrip: the
  previous "headless imports lose links" known issue is closed by the
  positional fix above.
- **Folder import skipped committed per-group files**: a standalone file
  that had been committed (converted to a one-group package) lost its
  top-level `name`, so the folder loader skipped it (4 of 5 groups).
  `load_package_sources` merges `node_groups` from package-shaped files
  in the folder.
- **Git transport (found by the two-user collaboration e2e)**:
  - `repos_for_tracked` resolved tracked paths without the blend dir
    (`resolve_json_path` requires it) — the Collaboration panel found
    no repositories.
  - `ahead`/`behind` parsing kept the `]` of `[ahead 1]` (`int("1]")`)
    and silently reported 0.
  - tracked-file matching compared backslash relpaths against git's
    forward-slash status lines — changed files were invisible; all
    paths are normalized to `/` before comparing.
  - untracked directories were collapsed (`?? dir/`) and paths with
    spaces arrived quoted (`?? "dir/a b.json"`); status now runs with
    `-uall -z` (NUL-separated, unquoted, individual files), and a
    "No commits yet on <branch>" head line parses as that branch.

### Tests

- Smoke suite (Blender 5.1): **131 checks** (+T8 encoding checks, T8b
  standalone write-back, T8c folder loader, T8d duplicated-socket
  regression, T8e git transport — 15 checks over a real temporary
  repository: status/commit/log/sync-fast-forward/divergence-refusal/
  conflict markers, with a bare local remote; skipped with a warning
  when git is not installed). New-node E2E (Blender 5.2): 40 checks
  (unchanged).
- Reproduction suite `tests/repro_folder_flow.py` (24 checks on 5.1 and 5.2):
  the full folder workflow — export by folders, per-group track, commit
  to a standalone file, folder batch track, master package track,
  folder recreation with modifiers, non-UTF-8 guard.
- Recreation suite `tests/recreate_from_folder_test.py` (out-of-battery,
  run manually): exports all 439 groups of the reference project by
  folders, resets to an empty file and reimports everything from the
  folder — verifying counts, canonical hashes and dependency closure
  (113-group chain resolved deps-first). Passes 9/9 on 5.1.1 and 5.2.0.
- Collaboration e2e `tests/git_collab_e2e.py` (out-of-battery, run
  manually): a full two-user simulation over a local bare remote —
  folder export into a repo, track, colleague clone/edit/push, sync
  (fast-forward), "Changed in JSON" + pull into the .blend, addon
  commit (standalone→package conversion visible to the colleague) and
  push. Passes 18/18 on 5.1.1 and 5.2.0.

## [0.2.3] - 2026-08-15

### Added

- **Deterministic JSON serialization (F1).** Node entries are emitted in
  name order (per-node item collections also sorted by name), so
  renaming/reordering produces minimal, stable git diffs and re-exporting
  an unchanged group is byte-identical (roundtrip verified by the smoke
  test). Links and interface items keep their creation order: link order
  is functional (some volatile 5.2 nodes change their socket layout while
  links are being made) and a NODES modifier requires the first interface
  output to be geometry.
- **Check on open (F2).** After loading a .blend, a deferred JSON-side
  check (pure Python, chunked via timers — no tree hashing at load)
  compares the package hashes against the stored baselines and shows a
  non-intrusive notice ("N group(s) out of sync with JSON", status bar +
  Sync panel + issues list). Toggleable via the `check_on_load` pref
  (plug icon next to Refresh Status).
- **Selective group import (F3).** "Import Group from JSON…" imports one
  group plus its missing dependency closure from any JSON package:
  - Panel picker with Blender's native search widget (`prop_search`),
    a plan preview under the field (CHECKMARK in-blend / NODETREE to
    import / ERROR divergent / STATUS_WARNING external refs) and a
    "Track to JSON…" button that tracks the selected group to a package
    of your choice (no active-tree dependency).
  - Existing groups are **never overwritten** (skip mode); aligning
    existing groups goes through Track + Pull / Keep JSON.
  - Divergence detection ignores the socket records of group nodes whose
    reference is not in the package (unverifiable noise).
  - Live refresh pump redraws the picker every 0.5s while open, so a JSON
    edit on disk shows up in under a second.
- **Commit with Review (F4).** "Commit with Review…" lists every locally
  edited group (conflicts default to Skip) and applies a per-group
  decision: Keep JSON / Keep Blend / Skip.
- Test packages (tests/, gitignored): `test_package_icons.json` (the four
  picker icon states) and `test_package_search.json` (40 groups for
  search testing).

### Fixed

- **`GN_SyncPrefs` properties were silently unregistered**: the assignment
  syntax (`prop = bpy.props.X()`) registers nothing on Blender 4.x/5.x —
  converted to the annotation syntax (regression guard added to the smoke
  test).
- **`UILayout.prop_search` argument shape**: `search_data` must be the
  owning object with the collection property name, not the collection.
- **EnumProperty items with icons require 5-tuples** (id, name, desc,
  icon, number) on Blender 5.x — the 4-tuple is rejected.
- **Icon enums**: `WARNING` was removed from the UI icon set in 5.2
  (now `STATUS_WARNING`); `WindowManager.invoke_confirm` keeps the small
  enum where `WARNING` is valid. The two must not be mixed.
- **Picker performance**: the in-blend map and the package parse are
  cached (mtime/group-count keyed) — drawing the picker over a 439-group
  package costs ~0.3 ms instead of ~600 ms per redraw.
- **Divergent status spurious for external references**: group nodes whose
  reference is not in the package carry socket records that depend on
  whatever tree is attached at import time; the picker's divergence
  check drops them.
- **Track Group report** now includes the tree name and the destination
  package; UI strings no longer leak internal jargon.
- **`bpy.app.timers.register` returns None in script/background
  contexts** — the refresh pump tracks its registration with a flag,
  never with the handle.
- **Zone pairs are created with `pair_with_output()`** — a public RNA
  method on the zone input nodes, no operator and no Node Editor area
  (works headless). The importer's `add_zone` machinery (`run_add_zone_operator`,
  `ensure_zone_area`/`restore_zone_area`, zone sessions) was removed
  (~300 lines); all four zone types roundtrip headless (T14b/T14c).
  See the Technical note below.

### Tests

- Smoke suite (Blender 5.1): 99 checks (deterministic roundtrip, minimal
  rename diff, JSON-side check, selective import, zone pairs via
  `add_zone`, commit review, picker states).
- New-node E2E (Blender 5.2): 40 checks (unchanged).

## Technical note: zone node pairing (Simulation/Repeat/Foreach/Closure)

**Zone pairs are created with `node.pair_with_output(output_node)` — a
public RNA method on the zone INPUT subclasses — verified on Blender
5.1.1 and 5.2.0 (2026-08-15). No operator, no Node Editor area; works
headless.**

The earlier investigation (2026-08-08) concluded that
`bpy.ops.node.add_zone` was the only way to establish the pairing, because
it only inspected *properties*: the input subclasses expose `paired_output`
as read-only, the base `Node` and the output subclasses expose nothing.
That conclusion was wrong — the pairing API is an **instance method**
(`pair_with_output`), which was found by checking the RNA function table
(`bl_rna.functions`) on all four zone input types in 5.1 and 5.2, and by
cross-checking how Tree Clipper (`Algebraic-UG/tree_clipper`) imports
zones in its 3-OS CI.

Current architecture (0.2.4):

- The importer creates **all** nodes via `nodes.new` (zone inputs and
  outputs included), populates the zone output's dynamic items
  (repeat_items/state_items/main+generation+input_items/input+output_items)
  during creation, then — after every node exists and before defaults and
  links — calls `input.pair_with_output(output)`. The input node's socket
  set is complete right after pairing. Items live on the OUTPUT node (only
  Repeat/Simulation mirror them onto the input). Legacy data without
  pairing info leaves the nodes unpaired (created as regular nodes).
- `run_add_zone_operator`, `ensure_zone_area`/`restore_zone_area`,
  `begin_zone_session`/`end_zone_session`, the `_zone_session`/
  `_zone_area_state` state and the operators' `finally` cleanup blocks
  are **gone** — no Node Editor area is ever touched, which also removes
  the "imports from layouts without the Node Editor silently drop zone
  input nodes" failure mode.
- The serialized format is unchanged (`zone_paired_node` by name) — no
  migration, no hash change.

The operator remains negligible-cheap (0.4-0.7 ms per call, ~74 ms for all
106 zones of the reference project); the new path drops the context setup
(pin/unpin + temp_override) entirely. The smoke suite now roundtrips all
four zone types headless (T14b/T14c), including evaluation of a repeat
zone through a NODES modifier.

## [0.2.2] - 2026-08-12 (updated 2026-08-13: roundtrip-fidelity fixes and the 5.2 new-node E2E)

### Added

- **Blender 5.2 LTS support.** The full headless test suite
  (180/180 checks) passes on Blender 5.1.1 and 5.2.0 with the same
  code; see `docs/history/port-5.2.md` for the research and the changes.

### Changed

- **Canonical hash v5 — version-independent fingerprints.** A project
  tracked in 5.1 and opened in 5.2 (or vice versa) converges without
  noise:
  - `node_socket_is_active()` (shared with the importer) keeps only the
    sockets a node actually exposes for its active configuration:
    Compare (A/B of the active data type; C for `mode=DOT_PRODUCT`;
    Angle for `mode=DIRECTION`; Epsilon only for FLOAT/VECTOR with
    EQUAL/NOT_EQUAL), Random Value (active Min/Max + ID/Seed),
    Boolean Math (NOT has a single input), Capture Attribute (5.2-only
    `Selection`), Value to String (5.2-only `Base`/`Padding`),
    Subdivision Surface (5.2-only `Quality`).
  - Engine-dependent properties are excluded: all `bl_*` UI-template
    limits (e.g. `bl_height_max` differs between versions), the 5.2-only
    `vector_dimensions` (Vector input node), `height` (Frame layout,
    auto-resized by 5.2 rebuilds) and `use_fake_user` (file flag).
  - Duplicated canonical link tuples are collapsed: 5.1 exports carry
    the same link twice under type-variant sockets (e.g. Compare `A`
    and `A_INT`, both named "A").
  - Stored baselines migrate automatically via the auto-rebaseline
    mechanism (HASH_VERSION bump).
- **Modifier inputs/outputs are version-gated** (`operators.py`):
  legacy `modifier["identifier"]` custom properties below 5.2, the new
  RNA path (`modifier.properties.inputs/outputs["Socket_N"]
  ["value"/"type"/"attribute_name"]`) on 5.2+.

### Fixed

- **Frame parenting was lost on every import/rebuild**: the serializer
  never wrote the node `parent` (frame) relationship, so children were
  recreated at the right positions but unparented. Nodes now serialize
  their parent frame name, the importer re-parents children in a
  deferred pass (the frame may appear after its children in the package;
  Blender converts the absolute location to the frame's local space, so
  the visual position is preserved), and the canonical hash includes the
  relationship (HASH_VERSION 5 — older packages without the field hash
  the same as an explicit None, so old JSONs keep converging).
- **~310 "socket not found" warnings** (C/Angle/Epsilon) during pulls on
  5.2: the defaults pass now skips inactive socket records.
- **Importing 5.2-exported packages on 5.1**: Compare/Random Value
  sockets resolve by name+type first, so links land on the correct
  type-variant socket.

### Fixed (2026-08-13 — roundtrip fidelity, found by the new-node E2E)

- **`clean_value` serialized a Collection data-block as an empty dict.**
  The ID check ran after the container checks and a Collection's class
  name contains "collection", so it was treated as a `bpy_prop_collection`
  (which iterates its contents). Interface-socket Collection defaults
  now round-trip as `{"type": "Collection", "name": ...}` references
  (8dedd10).
- **`list_items` of the 5.2 list nodes was non-deterministic garbage.**
  `GeometryNodeFieldToList` / `GeometryNodeClosureToList` keep their
  typed items in a `list_items` collection; the generic RNA loop
  serialized it as `bpy_struct` reprs containing memory addresses
  (the JSON changed on every export) and the importer never restored it.
  Items (name + socket type) are now serialized as `list_items_data` and
  recreated before wiring, since the nodes' output socket is named after
  the active item (c83e12e).
- **Interface socket subtypes silently degraded to base types on 5.2.**
  Blender 5.2 reports only `["DEFAULT"]` for the interface-socket
  `subtype` enum items, so the importer's pre-validation (and the
  serializer's subtype read) dropped every subtype: `FloatAngle`,
  `FloatDistance`, `StringFilePath`, ... were recreated as plain
  `Float`/`String`, changing hashes and losing the socket types. The
  enum pre-validation is gone (the `setattr` itself raises on genuinely
  invalid values) and the subtype/remap tables now cover the 5.2
  subtypes (`FloatFrequency`, `FloatMass`, `FloatPixel`,
  `FloatColorTemperature`, `FloatWavelength`, `IntPixel`,
  `StringFilePath`) (968a236).

### Verified (2026-08-13)

- **Default-value precision policy (unchanged, now documented):** socket
  default values are serialized with `round(6)` (six decimals — policy
  since the initial commit); Blender stores float32, so a value like
  `0.8` reads back as `0.800000011920929`, but the roundtrip is stable:
  re-serialization always yields `0.8`. Color defaults are 4-component
  (`bpy_prop_array`), so the RGBA alpha is preserved. Node `location` is
  serialized raw (full float32 precision) and is excluded from the
  canonical hash.
- **New headless E2E for the 5.2 node set** (test #10 of the regression
  suite, see `docs/history/port-5.2.md`): `tests/test_52_new_nodes_e2e.py` plus
  the generated fixture `tests/gn52_all_nodes.blend` (builder:
  `tests/prepare_52_fixture.py`). The fixture is one object with a NODES
  modifier whose tree covers all 25 instantiable 5.2 node classes and
  every GN-valid socket type (including Menu/Sound/Font/Bundle/Closure/
  IntVector and the `Scene Frame`/`Self Object` interface default-input
  modes). The test verifies: serialization determinism, canonical-hash
  agreement, and that the modifier output geometry (vertex counts,
  attribute values, attribute names) is byte-identical after an import
  roundtrip. 40/40 checks.

## [0.2.1] - 2026-08-09

### Added
- **Auto-rebaseline of tracking baselines when the hash algorithm
  version changes.** `HASH_VERSION` is recorded in the sync metadata; on
  load or Refresh Status, if the stored version differs, every baseline
  is silently re-stamped with the current algorithm using the same rule
  as Track from Existing JSON — matching groups become SYNCED, genuinely
  divergent groups stay visible as Changed in JSON. Without this, an
  addon update that refines the hash would report a spurious
  "everything changed" once (stored hashes use the old algorithm).
- New **Stop Tracking All** button in the Sync panel: unlinks every
  tracked group in one click (with a confirmation dialog). Removes the
  tracking metadata and the UUID custom properties; the JSON files and
  the node trees are kept. Backed by `sync_manager.unlink_all_groups()`.
- Batch Import: new **Update existing groups** option (off by default).
  When enabled, groups that already exist in the file are rebuilt in place
  from the JSON — the datablock is kept, so modifiers referencing the group
  stay valid, and external links (from parent groups into the group's
  interface sockets) are snapshot and restored by name after the rebuild.
  This enables in-place refresh of a distributed .blend without the
  "import into a fresh file" ritual.
- Sync panel now shows **JSON remotes**: the list of distinct JSON files
  the tracked groups point at (resolved full paths), each with its group
  count, a copy-path button, a "Reveal in Explorer" button (Windows), and
  an error icon when the file is missing from disk. The panel header also
  shows the active group's JSON (**Active: name → file.json**) so the
  user always knows where a commit goes or a pull comes from. Two new
  operators: `gn.sync_copy_json_path` and `gn.sync_reveal_json_path`.

### Changed
- **Link All Groups** now updates the master JSON surgically, matching
  `export_all`: the existing JSON is read and only entries for groups
  present in the .blend are replaced, so JSON-only groups and modifiers
  are preserved instead of being wiped by an overwrite.
- **UI vocabulary moved to git-style terms** with clarifying tooltips on
  every operator; DNA/RNA jargon was removed from buttons (kept in
  tooltips and docs):
  - Track Group / Track All / Track from Existing JSON (was Link Group /
    Link All / Initialize Sync from JSON) — "Track All" writes the JSON
    from the .blend (first commit); "Track from Existing JSON" reads an
    existing JSON and never modifies it.
  - Stop Tracking (was Unlink).
  - Commit to JSON / Commit Modified to JSON / Commit All to JSON
    (was Export / Export Modified / Export All).
  - Pull from JSON / Restore from JSON (was Import / Import Modified /
    Re-import).
  - Keep JSON / Keep Blend (was Keep DNA / Keep RNA); status labels now
    read Edited Locally / Changed in JSON / Missing in Blend / JSON File
    Missing; summary shows "To commit" / "To pull".
  - Main panel renamed "JSON Package" with a "Snapshot" section
    (Export Package / Import Package); "Pipeline Tools" label removed.

### Fixed

- **Pulls crashed Blender with access violations (interactive sessions).**
  Three crash vectors were removed from the pull paths (batch and
  per-group):
  - The interface rebuild of a dependency clears and recreates its
    sockets while the parents' group nodes still hold **live links into
    them**; Blender's propagation of that churn can leave dangling link
    pointers. Both pulls now **remove the external links into a group
    before rebuilding it** (they are re-created from the external-
    connection snapshot afterwards) — the batch uses the already-known
    reverse dependency graph, so there is no extra full-project scan.
  - Zone pairs were created with a fresh `temp_override` + pin/unpin of
    `space.node_tree` per zone, plus `ensure_zone_area()` mutating the
    area type mid-pull. Zone creation now uses **one pinned Node Editor
    session per rebuilt tree** (created once, restored in `finally`),
    and both pull operators always restore the zone area, even on
    failure.
  - Pending interface propagation was resolved during the first UI
    redraw after the operator returned ("crash just after the pull").
    Both pulls now **flush the depsgraph** (`view_layer.update()`) and
    **validate every rebuilt tree's links** before returning.
- **Dangling-link detection and self-repair.** A crash mid-interface-
  rebuild can leave links whose sockets point at other nodes' (or other
  trees') sockets; reading them crashes Blender again ("crash almost
  immediately on the next pull"). The pull now checks every tree's links
  first (pointer equality — NOT Python identity, which produces false
  positives because Blender wraps the same C pointer differently per
  access path), strips the dead links (their content is rebuilt from the
  JSON anyway), and refuses with a clear message if any remain. The
  snapshot/restore steps skip links with missing endpoints instead of
  dereferencing them.
- **Per-group Pull (Pull from JSON) now rebuilds the target's whole
  connected component — dependencies AND parents — with the same
  verification and honest re-stamping as the batch.** It previously
  rebuilt only the target and its dependencies: renumbering a dependency
  interface broke the links its (unrebuilt) parents had into it, and the
  cascade hash update silently absorbed the damage (the project looked
  SYNCED while dozens of groups were broken). The per-group pull now
  goes through the same machinery as the batch (bidirectional closure,
  external-connection snapshot/restore, tree-vs-JSON verification, still
  divergent groups reported and kept visible), so a per-group pull can
  no longer break or hide anything.
- **Pull rebuilt the wrong-socket links and then hid the damage.** The
  pull's rebuild set covered only the divergent groups plus their
  *dependencies*; rebuilding a dependency renumbers its interface, which
  removes the links its *parents* have into it (Blender drops links into
  recreated interface sockets), so a pull could break more groups than it
  repaired — and the unconditional baseline re-stamping then made the
  damage invisible (a second pull found "nothing to do"). The pull now
  rebuilds the transitive closure in **both directions** (dependencies
  and parents), the rebuilt trees are **verified against the JSON**, and
  any group the rebuild cannot reproduce stays visible as "Changed in
  JSON" and is counted in the report ("N still differ after pull")
  instead of being silently absorbed. On the reference project a single
  pull now aligns all 439 groups byte-perfect (25,439/25,439 links, 0
  errors, 0 residual divergence) — previously it left ~108 groups
  divergent.
- **Links into/out of dependency group nodes landed on wrong sockets
  when the dependency was not rebuilt in the same pass.** The identifier
  remap (`group_interface_maps`) is only available for rebuilt
  dependencies; with the raw (stale) identifier, the socket lookup fell
  back to a bare-id match that could hit a *different* socket after the
  roundtrip — and `links.new` on an already-linked input silently
  replaced the correct link, so links were lost without any error. When
  the dependency has no registered map the lookup now matches by socket
  name only (with the type hint), never by the stale identifier.
- **Per-instance Group-node socket defaults lost on interfaces with
  duplicated socket names.** `_reapply_group_node_defaults` resolved
  sockets by name with a first-match, so with two same-named sockets
  (e.g. two "Switch Target End") the JSON override was always written to
  the first one; it now resolves through the dependency's identifier
  map (unique) and only falls back to the name.
- **Canonical hash normalization (HASH_VERSION 3).** `use_extra_user`
  (fake user — a file-management flag, not content) and
  `location_absolute` are excluded; the 2D vector socket subtypes
  `NodeSocketVectorTranslation2D`/`NodeSocketVector2D` hash as one type
  (the importer cannot create the Translation subtype via
  `interface.new_socket`); datablock-reference defaults (fonts, objects)
  and null defaults are dropped — they cannot round-trip (the .blend may
  not contain the referenced datablock, and re-created ones get
  different names). Existing baselines migrate automatically via the
  auto-rebaseline mechanism.
- **Font references by name now reuse the existing datablock**
  (`vectorfont` resolves against `bpy.data.fonts` — previously the
  collection lookup used a nonexistent `vectorfonts` name and the
  assignment was skipped).
- **Batch pull (Import Modified) and per-group Pull now rebuild the
  transitive dependency closure.** A rebuilt group wires its links
  against the freshly rebuilt interfaces of its dependencies (shared
  interface maps); skipping a "matching" dependency leaves its reordered
  identifiers in place and breaks the parent's wiring (215 links lost
  without the closure). The external-connection snapshot covers the full
  rebuild set, and the affected non-rebuilt parents are re-baselined
  after the restore (both in the batch and the per-group pull), so the
  result is byte-perfect except for a known edge: groups whose
  dependencies have **duplicated interface socket names** (e.g. two
  identically-named "Tension" sockets in one interface) — name-based
  restoration is ambiguous there and a handful of links cannot be
  reconnected (5 of 25,439 on the reference project, verified).
- **Canonical hash is now name-based and roundtrip-robust.** The hash
  previously included interface/socket *identifiers*, which the import
  roundtrip reorders (cosmetic), so every reimported group looked
  changed: tracking an imported project against its own JSON reported
  hundreds of false divergences and a full Pull equaled a fresh Import
  Package. The canonical form now keys interface items and links by
  socket **names** (identifiers dropped), drops volatile fields
  (`width`, `select`, `socket_idname`, socket `bl_idname` subtypes,
  `hide`, enum/menu `description`, interface panel `parent`,
  `optional_label`/`menu_expanded`), and ignores `default_value` of
  connected sockets (matched by unique identifier — socket names are
  frequently shared, e.g. the three "Value" inputs of a Math node).
  Real changes (defaults, nodes, links to different-named sockets) are
  still detected; the remaining importer fidelity noise is small (on the
  reference project a fresh track reports only the genuinely affected
  groups) and one Pull repairs it.
- **Batch Import modal: restored the two-phase progress tick and finer
  chunks.** The modal set the new group's "0% · name" status and
  immediately entered the blocking first chunk, so the status bar kept
  showing the previous group at "100% · N% total" during the first
  (possibly long) chunk of a huge group. The tick now returns before
  running the chunk (paints the new group's name at 0%), and the chunk
  granularity is finer (10 nodes / 40 sockets / 20 links) so the
  displayed progress updates more often during heavy groups.
- **Node `width` excluded from serialization and the canonical hash.**
  Reroute/box widths are cosmetic and not restorable after a roundtrip
  (Blender resets them), so they poisoned the hash and made every group
  with a non-default width report as changed. `width` is now skipped in
  `NODE_PROPS_TO_SKIP` (new exports no longer carry it; old JSONs still
  import) and excluded in `HASH_EXCLUDE_NODE_PROPS` (the hash ignores it
  on both sides, so the noise disappears even for existing JSON files).
- **Pull (per-group and batch) lost and swapped links into dependency
  group nodes on real dependency webs.** The pull path rebuilt each group
  with a fresh empty interface map and without dependency ordering: when
  a parent was rebuilt before (or while) its dependency changed interface
  socket identifiers, links into the dependency's group node were dropped
  or landed on the wrong sockets (the manual test on the real project
  lost 12 of Meshing's 85 links; `import_all_modified` reported 21
  groups with wiring errors). Fixes:
  - `group_interface_maps` is now **shared** across the pulls of a batch
    (and per-group pull), so links into freshly rebuilt dependencies are
    remapped correctly.
  - Pull order is **dependency-first**: `import_all_modified` topologically
    sorts its candidates over the JSON reference graph; `import_from_json`
    recursively pulls modified dependencies before the target (using
    json-changed semantics, matching the batch, so roundtrip fidelity
    noise does not trigger unnecessary dependency rebuilds).
  - Verified on the real project: batch pull now imports all 430
    divergent groups with **0 wiring errors**, Meshing keeps all 85 links
    with zero missing or extra signatures, and the real JSON changes
    (Resolution 32 / Trim Contour off, Torus +2 nodes) apply correctly.
- **Batch pull (Import Modified) spent O(N²) on external-connection
  scans.** Each imported group snapshotted links from ALL other trees
  (`_save_external_connections` scans every node group), making a
  400+ group pull slower than a fresh package import. The snapshot is
  now taken ONCE for all candidates (`_save_external_connections_batch`,
  one pass) and restored afterwards for non-rebuilt parents only —
  rebuilt groups already get their links from the JSON (dependency-first
  order), so restoring into them would clobber JSON-wired links. The
  post-pull cascade hash update is also limited to the rebuilt groups
  (the pull never writes the JSON, so other baselines cannot change).
  With the batch pull now verified to reproduce **all 25,439 links of
  the reference project byte-for-byte** (global link-total invariant
  matches the JSON exactly), the O(N²) scans are gone and the remaining
  pull cost is the rebuild work itself plus one JSON hash pass.
- **Import summary counted DEBUG records as warnings/errors.**
  `ImportErrorTracker` now distinguishes informational records (DEBUG,
  DEFAULT_VALUE) from real issues (WARN+); `warn_count`/`has_errors`
  reflect only the latter. The Batch Import summary and the Pull report
  use `warn_count`, so a clean import no longer reports "19 warnings".
- **"Track from Existing JSON" silently swallowed pre-existing divergence
  between the .blend and the JSON.** The operator stored both current
  hashes as the tracking baseline, so groups whose JSON content already
  differed from the .blend (e.g. after the JSON was updated externally)
  showed SYNCED and 0 issues — the user could not see that a Pull was
  needed. Divergent groups now store the .blend hash as the baseline
  (with the mtime fast-path disabled), so Refresh Status reports them as
  **Changed in JSON** and the operator report includes
  "N differ from the JSON (use Pull to apply)". Matching groups keep the
  previous behavior (SYNCED).
- **`JsonLock` deadlocked on its own lock file, silently clobbering the
  whole JSON package on every commit.** `export_to_json` and `export_all`
  acquire the lock and then call `read_json_tolerant`, which treated the
  process's OWN lock as foreign and waited until timeout, fell back to an
  empty skeleton and wrote back only the committed group — wiping every
  other group from the package (found by the new real-project e2e suite:
  committing one group left 438 of 439 groups deleted). The lock is now
  process-aware: `acquire` is re-entrant and `is_locked` ignores locks
  held by the same PID; foreign live locks still block as before.
- `bl_info` was not a literal dict (it used f-strings), which broke
  `addon_utils` parsing — the addon could not be listed or enabled from
  Preferences. It is now literal; the smoke test keeps its version in sync
  with `constants.py`.
- Zone output nodes could be duplicated when the serialized node order had an
  output entry before its paired input (the normal creation path ran first
  and collided with the pair created by `bpy.ops.node.add_zone`). The main
  import loop now skips zone outputs whose paired input exists in the data.
- Zone creation depended on the current screen having a Node Editor area;
  imports from any other layout silently dropped all zone input nodes
  (106 nodes on the reference project). `ensure_zone_area()` now converts an
  existing area temporarily (restored at the end of the import).

### Performance (found via per-group profiling of a 439-group project)

Blender 5.1+ re-validates the whole node tree on every RNA mutation
(socket `default_value`, `location`, `links.new`) — measured O(tree size)
per write. Import of a 795-node group costs tens of seconds of pure RNA
write time. Mitigations applied:

- `importer`: socket `default_value` writes are skipped for inputs that are
  connected in the serialized data (the link overrides the default at
  runtime) and for sockets whose current value already matches (reading is
  O(1) in Blender 5.1). Import of the reference project: 262s → 200s
  (~23%), pathological groups ~74s → ~52s.
- `serializer`: output-socket `default_value` is no longer serialized for
  GEOMETRY trees (outputs are computed, never stored). Old JSON files that
  still contain output defaults import unchanged (backward compatible).
- `operators` (Batch Import modal): the progress bar now paints from 0%
  immediately and uses a two-phase tick so the percentage is drawn before
  each task runs — previously the cursor did not show progress until the
  UI got control back from the heavy synchronous tasks (~19% in practice).
  Progress counts all tasks (groups + modifiers) instead of groups only,
  and the status bar shows the name of the group being imported (visible
  during heavy, UI-blocking groups).
- `importer`: the generic node-property loop now skips writes whose value
  already matches the current one (some property writes, e.g. `mute`, are
  O(tree size) like socket writes on Blender 5.1+). The 795-node reference
  group imports in ~35s vs ~74s originally (isolated measurement).
- **Chunked import (Batch Import modal)**: the importer core is now a
  generator (`_import_node_tree_gen`) that yields progress every ~25 nodes,
  ~100 sockets and ~50 links. The modal drives one chunk per timer tick, so
  the UI repaints during even the heaviest groups: the progress bar shows a
  monotonic overall percentage (never resets), the status bar shows
  `Group i/439: <name> — NN% · MM% total`, and the OS busy cursor no longer
  appears. ESC now cancels between chunks. `import_node_tree_recursive`
  remains a synchronous wrapper (unchanged behavior for all other callers;
  verified byte-identical node/link/zone totals against the pre-refactor
  code).
- **Modifiers are opt-in on Batch Import**: applying the modifiers stored
  in the JSON to existing objects with matching names was surprising (the
  default Cube would silently receive a stored modifier). The operator now
  has an "Apply Modifiers" checkbox (off by default); when off, modifiers
  are skipped entirely.

### Known issues

- **Importer roundtrip is not byte-identical.** Reimported node groups are
  functionally faithful (node/link counts, socket values and connections
  verified on a 439-group project), but interface socket identifiers may be
  assigned in a different order than the original (e.g. `Socket_0`/`Socket_1`
  swapped) and Reroute node widths reset to Blender's default. *(Resolved in
  0.2.4: the recreation suite proves canonical-hash-identical roundtrips;
  identifier reordering remains cosmetic and hash-excluded.)*
- **Zone input nodes are only recreated when the serialized data carries
  pairing info.** Data exported by this addon does; older JSON files and
  hand-built trees (e.g. the smoke test's tiny zone nodes, created via
  `nodes.new`) do not, so those zones are dropped. Background mode has a
  virtual screen, so screen availability is never the blocker — see the
  "Technical note: zone node pairing" at the top of this file.
- **Batch imports run from a headless/background session lose some links in
  groups that reference other node groups** *(Resolved in 0.2.4 by the
  positional group-socket resolution — see the 0.2.4 section above:
  439/439 groups recreate identically headless.)*

Remaining known characteristic: very large node trees (hundreds of nodes)
still import slowly because of the per-mutation tree re-validation in
Blender 5.1's node system; this is inherent to the API and cannot be
avoided from Python.

### Findings from the real-project e2e suite (439 groups, real deps)

- **Link fidelity on roundtrip**: links into/out of group-reference nodes
  could land on swapped sockets when a dependency's interface identifiers
  are reordered during import (counts preserved; 8 of 85 links on one
  deep meshing chain). *(Resolved in 0.2.4 — the positional
  group-socket resolution recreates every link exactly; 439/439 groups
  hash-identical from a folder export.)*
- **Blender drops zero-user node groups on save** (verified with pure
  Blender): a package imported into a fresh file and saved without
  references keeps only groups referenced by other groups; leaf groups
  referenced solely by object modifiers are lost unless fake users are
  set. Distribution .blend files must reference the groups (modifiers or
  `use_fake_user`).

## [0.2.0] - 2026-08-08

### Added
- DNA/RNA synchronization subsystem: JSON (DNA) is the source of truth, .blend (RNA) is the working cache.
- `sync_manager.py`: state detection (SYNCED, BLEND_MODIFIED, JSON_MODIFIED, CONFLICT, ORPHAN, JSON_MISSING), per-group canonical hashing within unified JSON packages, batch operations (link all, export all, export modified, import modified), cascade hash updates, PID-based JSON lock file, external connection preservation on reimport.
- `sync_metadata.py`: `.gntsync` sidecar file + text block cache, UUID tracking per node group.
- `sync_operators.py`: 15 operators (link, unlink, import, export, ignore, unignore, resolve, check, link dependencies, link all, export all, export modified, import modified, initialize).
- `sync_ui.py`: N-panel with batch operations, filterable issues list, geometry validation panel, conflict resolution.
- `hash_utils.py`: deterministic canonical SHA-256 hashing (sorted structures, volatile properties excluded).
- `geometry_validator.py`: generic issue detection (missing attributes, degenerate geometry, invalid outputs, missing groups, unlinked inputs, type mismatches).
- Load/save/undo handlers in `__init__.py` for persistent synchronization.

### Changed
- All 8 modules from 0.1.4 evolved in place (`__init__.py`, `constants.py`, `importer.py`, `serializer.py`).

## [0.1.4] - earlier

### Added
- Batch JSON export/import for Geometry Nodes groups and modifier setups.
- Standalone group export, unified package format, folder-structure export.
- Socket identifier collision evasion for volatile nodes (zones, menus, captures).
