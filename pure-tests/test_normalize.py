# -*- coding: utf-8 -*-
"""gnt_check --normalize: explicit one-time package wrapping.

Usage:
    python pure-tests\\test_normalize.py
"""

import contextlib
import io
import json
import os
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


def run(folder, write=False, backup=True):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = gnt_check.run_normalize(folder, write, backup, True)
    return code, json.loads(out.getvalue())


work = tempfile.mkdtemp(prefix="gnt_normalize_")
group = {
    "name": "A", "nodes": [
        {"name": "Math", "type": "ShaderNodeMath", "properties": {},
         "inputs": [], "outputs": []}],
    "links": [],
}
path_a = os.path.join(work, "A.json")
with open(path_a, "w", encoding="utf-8") as f:
    json.dump(group, f, indent=2)
path_b = os.path.join(work, "B.json")
with open(path_b, "w", encoding="utf-8") as f:
    json.dump({"type": "GN_UNIFIED_PACKAGE", "version": "0",
               "node_groups": {"B": group}}, f)
path_c = os.path.join(work, "C.json")
with open(path_c, "w", encoding="utf-8") as f:
    json.dump({"name": "C", "nodes": [], "owner_settings": {}}, f)
path_bad = os.path.join(work, "bad.json")
with open(path_bad, "w", encoding="utf-8") as f:
    f.write("{not json")

hu = gnt_check._load_hash_utils()
before_hash = hu.canonical_hash_from_json_data(group)
before_a = open(path_a, encoding="utf-8").read()

code, payload = run(work, write=False)
check("1: dry-run exits 0", code == 0, str(code))
check("2: dry-run finds the standalone", payload["would_change"] == [path_a],
      str(payload["would_change"]))
check("3: dry-run does not write", open(path_a, encoding="utf-8").read()
      == before_a)
check("4: packaged file is unchanged", payload["unchanged"] == 1,
      str(payload["unchanged"]))
check("5: embedded owner is skipped",
      any(s["path"] == path_c for s in payload["skipped"]),
      str(payload["skipped"]))
check("6: unreadable file is reported", payload["unreadable"] == [path_bad],
      str(payload["unreadable"]))

code, payload = run(work, write=True)
check("7: write exits 0", code == 0, str(code))
with open(path_a, encoding="utf-8") as f:
    normalized = json.load(f)
entry = normalized.get("node_groups", {}).get("A")
check("8: standalone becomes a one-group package",
      normalized.get("type") == "GN_UNIFIED_PACKAGE" and entry is not None)
check("9: canonical content is unchanged",
      hu.canonical_hash_from_json_data(entry) == before_hash)
check("10: backup is written", os.path.isfile(path_a + ".bak"))

code, payload = run(work, write=True)
check("11: second run is a no-op",
      code == 0 and payload["would_change"] == [] and payload["written"] == [],
      str(payload))

print(f"\n=== RESULTS: {len(PASSED)} passed, {len(FAILED)} failed ===")
if FAILED:
    for name in FAILED:
        print("  - " + name)
raise SystemExit(1 if FAILED else 0)
