# -*- coding: utf-8 -*-
"""gnt_check --diff: readable semantic summary between two JSON versions.

Usage:
    python tests\\test_gnt_check_diff.py
"""

import contextlib
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_THIS_DIR)
sys.path.insert(0, _ROOT)

import gnt_check

PASSED = []
FAILED = []


def check(name, condition, detail=""):
    if condition:
        PASSED.append(name)
        print(f"[PASS] {name} {detail}")
    else:
        FAILED.append(name)
        print(f"[FAIL] {name} {detail}")


def run_diff(a_path, b_path, *extra):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = gnt_check.main(["--diff", a_path, b_path] + list(extra))
    return code, out.getvalue()


def math_node(name, value=1.0, op="ADD"):
    return {
        "name": name, "type": "ShaderNodeMath", "label": "", "parent": None,
        "inputs": [{"name": "Value", "identifier": "Value", "type": "VALUE",
                    "default_value": value}],
        "outputs": [{"name": "Value", "identifier": "Value", "type": "VALUE"}],
        "properties": {"operation": op, "color": [0.6, 0.6, 0.6]},
        "zone_items": [], "zone_paired_node": None, "menu_items_data": [],
    }


def base_group():
    return {
        "name": "G",
        "nodes": [math_node("Math", 1.0), math_node("Math.001", 2.0,
                                                    "MULTIPLY")],
        "links": [{"from_node": "Math", "from_socket_id": "Value",
                   "from_socket_name": "Value", "to_node": "Math.001",
                   "to_socket_id": "Value", "to_socket_name": "Value"}],
        "interface_items": [
            {"identifier": "Socket_0", "item_type": "SOCKET",
             "in_out": "OUTPUT", "name": "Geometry",
             "socket_type": "NodeSocketGeometry", "properties": {}},
        ],
    }


work = tempfile.mkdtemp(prefix="gnt_diff_")
a = base_group()
b = copy.deepcopy(a)
b["interface_items"].append(
    {"identifier": "Socket_1", "item_type": "SOCKET", "in_out": "INPUT",
     "name": "Demo Id", "socket_type": "NodeSocketInt",
     "properties": {"default_value": 0}})
for i in (1, 2, 3):
    b["nodes"].append(math_node("Demo_0%d" % i, 0.5 * i))
b["nodes"][0]["inputs"][0]["default_value"] = 1.5
b["nodes"].append({
    "name": "Reroute", "type": "NodeReroute", "label": "", "parent": None,
    "inputs": [{"name": "Input", "identifier": "Input", "type": "CUSTOM"}],
    "outputs": [{"name": "Output", "identifier": "Output",
                 "type": "CUSTOM"}],
    "properties": {}, "zone_items": [], "zone_paired_node": None,
    "menu_items_data": [],
})
b["links"] = [
    {"from_node": "Math", "from_socket_id": "Value",
     "from_socket_name": "Value", "to_node": "Reroute",
     "to_socket_id": "Input", "to_socket_name": "Input"},
    {"from_node": "Reroute", "from_socket_id": "Output",
     "from_socket_name": "Output", "to_node": "Math.001",
     "to_socket_id": "Value", "to_socket_name": "Value"},
]

path_a = os.path.join(work, "a.json")
path_b = os.path.join(work, "b.json")
with open(path_a, "w", encoding="utf-8") as f:
    json.dump(a, f)
with open(path_b, "w", encoding="utf-8") as f:
    json.dump(b, f)

code, out = run_diff(path_a, path_b)
check("1: interface addition reported", "+ input 'Demo Id'" in out,
      out.splitlines()[1] if len(out.splitlines()) > 1 else out)
check("2: added nodes grouped by prefix", "Demo_* (3)" in out)
check("3: input value change reported", "Value = 1 -> 1.5" in out, out)
check("4: reroute insertion is not a re-link", "Links re-linked" not in out,
      out)

d = copy.deepcopy(a)
d["links"] = [{"from_node": "Math.001", "from_socket_id": "Value",
               "from_socket_name": "Value", "to_node": "Math.001",
               "to_socket_id": "Value", "to_socket_name": "Value"}]
path_d = os.path.join(work, "d.json")
with open(path_d, "w", encoding="utf-8") as f:
    json.dump(d, f)
code_relink, out_relink = run_diff(path_a, path_d)
check("4b: true re-link detected", "Links re-linked (1)" in out_relink,
      out_relink)

code_same, out_same = run_diff(path_a, path_a)
check("5: identical versions report no changes",
      code_same == 0 and "No semantic changes." in out_same, out_same.strip())

pkg_a = os.path.join(work, "pkg_a.json")
pkg_b = os.path.join(work, "pkg_b.json")
for path, group in ((pkg_a, a), (pkg_b, b)):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"type": "GN_UNIFIED_PACKAGE", "version": "0",
                   "node_groups": {"G": group}}, f)
code_pkg, out_pkg = run_diff(pkg_a, pkg_b)
check("6: unified packages supported",
      code_pkg == 0 and "Demo Id" in out_pkg and "== G " in out_pkg, out_pkg)

c = copy.deepcopy(a)
c["nodes"][0]["location"] = [999.0, 999.0]
path_c = os.path.join(work, "c.json")
with open(path_c, "w", encoding="utf-8") as f:
    json.dump(c, f)
code_mv, out_mv = run_diff(path_a, path_c)
check("7: pure moves counted, not reported as changes",
      "only moved" in out_mv and "Nodes changed" not in out_mv, out_mv.strip())

rename = copy.deepcopy(a)
rename["nodes"][0]["name"] = "MathRenamed"
for link in rename["links"]:
    if link["from_node"] == "Math":
        link["from_node"] = "MathRenamed"
    if link["to_node"] == "Math":
        link["to_node"] = "MathRenamed"
path_rename = os.path.join(work, "rename.json")
with open(path_rename, "w", encoding="utf-8") as f:
    json.dump(rename, f)
code_rn, out_rn = run_diff(path_a, path_rename)
check("7b: node rename reported",
      "Nodes renamed (1)" in out_rn
      and "Math -> MathRenamed" in out_rn, out_rn)
check("7c: rename is not add + remove",
      "Nodes added" not in out_rn and "Nodes removed" not in out_rn,
      out_rn)
check("7d: rename keeps links quiet",
      "Links added" not in out_rn and "Links removed" not in out_rn,
      out_rn)

rename_edit = copy.deepcopy(rename)
rename_edit["nodes"][0]["inputs"][0]["default_value"] = 1.7
path_re = os.path.join(work, "rename_edit.json")
with open(path_re, "w", encoding="utf-8") as f:
    json.dump(rename_edit, f)
code_re, out_re = run_diff(path_a, path_re)
check("7e: renamed node edits stay with the new name",
      "MathRenamed: Value = 1 -> 1.7" in out_re, out_re)

sd = gnt_check._load_semantic_diff()
result = sd.compare_groups(a, rename_edit)
summary = sd.summarize_group("G", result) if result else ""
check("7f: rename reaches the commit summary",
      "1 node(s) renamed" in summary
      and "1 node(s) changed" in summary, summary)

uid_a = copy.deepcopy(a)
uid_a["node_uids"] = {"Math": "uid-1", "Math.001": "uid-2"}
uid_r = copy.deepcopy(rename)
uid_r["node_uids"] = {"MathRenamed": "uid-1", "Math.001": "uid-2"}
path_uid_a = os.path.join(work, "uid_a.json")
path_uid_r = os.path.join(work, "uid_r.json")
for path, group in ((path_uid_a, uid_a), (path_uid_r, uid_r)):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(group, f)
code_uid, out_uid = run_diff(path_uid_a, path_uid_r)
check("7g: rename matched by UID",
      "Nodes renamed (1)" in out_uid
      and "Math -> MathRenamed" in out_uid, out_uid)

commit_summary = sd.summarize_commit_groups({"G": a}, {"G": rename_edit})
check("7h: commit summary describes HEAD -> working",
      "1 node(s) renamed" in commit_summary
      and "1 node(s) changed" in commit_summary, commit_summary)
check("7i: commit summary adds new groups",
      sd.summarize_commit_groups({}, {"G": a}) == "add G (2 nodes)",
      sd.summarize_commit_groups({}, {"G": a}))
check("7j: commit summary removes groups",
      sd.summarize_commit_groups({"G": a}, {}) == "G: removed",
      sd.summarize_commit_groups({"G": a}, {}))
check("7k: commit summary ignores identical groups",
      sd.summarize_commit_groups({"G": a}, {"G": copy.deepcopy(a)}) == "",
      sd.summarize_commit_groups({"G": a}, {"G": copy.deepcopy(a)}))

# --- custom properties (informative; never part of the layout noise) ------
tree_old = copy.deepcopy(a)
tree_old["custom_properties"] = {"sp_version": "0.10.3"}
tree_new = copy.deepcopy(a)
tree_new["custom_properties"] = {"sp_version": "0.10.4"}
result_tree = sd.compare_groups(tree_old, tree_new)
report_tree = "\n".join(sd.format_group_report("G", result_tree)) \
    if result_tree else ""
check("10a: tree custom property change reported",
      result_tree is not None
      and "Custom properties (1)" in report_tree
      and "'sp_version' = \"0.10.3\" -> \"0.10.4\"" in report_tree,
      report_tree)
summary_tree = sd.summarize_group("G", result_tree) if result_tree else ""
check("10b: custom property change reaches the commit summary",
      "1 custom property change(s)" in summary_tree, summary_tree)

gnt_old = copy.deepcopy(a)
gnt_old["custom_properties"] = {"gnt_uid": "one"}
gnt_new = copy.deepcopy(a)
gnt_new["custom_properties"] = {"gnt_uid": "two"}
check("10c: gnt_* bookkeeping stays invisible",
      sd.compare_groups(gnt_old, gnt_new) is None,
      str(sd.compare_groups(gnt_old, gnt_new)))

node_old = copy.deepcopy(a)
node_old["nodes"][0]["custom_properties"] = {"tag": 1}
node_new = copy.deepcopy(a)
node_new["nodes"][0]["custom_properties"] = {"tag": 2}
report_node = "\n".join(
    sd.format_group_report("G", sd.compare_groups(node_old, node_new)))
check("10d: node custom property change reported",
      "Math: custom 'tag' = 1 -> 2" in report_node, report_node)

owner_old = copy.deepcopy(a)
owner_old["owner_settings"] = {"custom_properties": {"sp_version": "1"}}
owner_new = copy.deepcopy(a)
owner_new["owner_settings"] = {"custom_properties": {"sp_version": "2"}}
report_owner = "\n".join(
    sd.format_group_report("G", sd.compare_groups(owner_old, owner_new)))
check("10e: embedded owner custom property change reported",
      "owner custom 'sp_version' = \"1\" -> \"2\"" in report_owner,
      report_owner)

path_tree_old = os.path.join(work, "tree_old.json")
path_tree_new = os.path.join(work, "tree_new.json")
for path, group in ((path_tree_old, tree_old), (path_tree_new, tree_new)):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(group, f)

code_c, out_c = run_diff(path_a, path_b, "--content")
check("11a: --content keeps the recipe changes",
      code_c == 0 and "Demo Id" in out_c and "Custom properties" not in out_c,
      out_c)
code_cm, out_cm = run_diff(path_tree_old, path_tree_new, "--content")
check("11b: --content hides a custom-only change",
      code_cm == 0 and "No semantic changes." in out_cm, out_cm)

code_cu, out_cu = run_diff(path_tree_old, path_tree_new, "--custom")
check("11c: --custom shows the custom change",
      code_cu == 0 and "Custom properties (1)" in out_cu
      and "sp_version" in out_cu, out_cu)

code_s, out_s = run_diff(path_tree_old, path_tree_new, "--summary")
check("11d: --summary counts content and custom-only",
      code_s == 0 and "custom-only: 1" in out_s
      and "content: 0" in out_s, out_s)

code_j, out_j = run_diff(path_a, path_b, "--json")
payload = json.loads(out_j)
check("11e: --json emits a parseable payload",
      code_j == 0 and payload.get("mode") == "all"
      and "G" in payload.get("groups", {}), out_j[:200])

code_jc, out_jc = run_diff(path_tree_old, path_tree_new, "--content", "--json")
payload_c = json.loads(out_jc)
check("11f: --content --json filters the groups",
      code_jc == 0 and payload_c.get("mode") == "content"
      and payload_c.get("groups") == {}, out_jc[:200])

if shutil.which("git") is None:
    print("[SKIP] git not available; revision mode not tested")
else:
    repo_dir = os.path.join(work, "repo")
    sub = os.path.join(repo_dir, "NodeGroups")
    os.makedirs(sub)

    def git(*args):
        return subprocess.run(["git", "-C", repo_dir] + list(args),
                              capture_output=True, text=True)

    git("init")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@localhost")
    with open(os.path.join(sub, "G.json"), "w", encoding="utf-8") as f:
        json.dump(a, f)
    git("add", ".")
    git("commit", "-m", "A")
    with open(os.path.join(sub, "G.json"), "w", encoding="utf-8") as f:
        json.dump(b, f)
    git("add", ".")
    git("commit", "-m", "B")

    out_git = io.StringIO()
    with contextlib.redirect_stdout(out_git):
        code_git = gnt_check.main(["--diff", "HEAD~1", "HEAD",
                                   "--repo", repo_dir,
                                   "--subdir", "NodeGroups"])
    text_git = out_git.getvalue()
    check("8: git revisions supported (--repo/--subdir)",
          code_git == 0 and "Demo Id" in text_git
          and "Nodes added" in text_git
          and "re-linked" not in text_git,
          text_git.strip().splitlines()[0] if text_git else "")

    out_err = io.StringIO()
    with contextlib.redirect_stdout(out_err):
        code_err = gnt_check.main(["--diff", "HEAD~1", "HEAD"])
    check("9: missing --repo gives an actionable error",
          code_err == 2 and "--repo" in out_err.getvalue(),
          out_err.getvalue().strip())

print()
print(f"=== RESULTS: {len(PASSED)} passed, {len(FAILED)} failed ===")
if FAILED:
    for f in FAILED:
        print(f"  - {f}")
sys.exit(1 if FAILED else 0)
