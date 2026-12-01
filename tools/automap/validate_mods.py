#!/usr/bin/env python3
"""Check installed BML mods against one map pack, the way BML's preparation does
(docs/maps.md, "How BML picks and uses a pack", step 6), without Bitwig or Java.

  python3 validate_mods.py PACK [MODS_DIR ...]

PACK      a map pack folder (map.json, builds.json, remap/) or its ZIP
MODS_DIR  folders whose sub-folders are mods (default: $BML_INSTALL/mods)

For each mod: finds its built_against build in builds.json, the remap from it to
the pack's target, and a row for everything the mod needs: every mod.json target
a hook uses (target, match.target, ADD_METHOD method.from_target) or opens lists,
by exact source identity, and every uses.tsv row (C row per class, F/M row under
its declaring class). Prints one line per mod; exit code 1 if any mod is not
available. Pure Python 3, no dependencies.
"""
import glob
import gzip
import hashlib
import json
import os
import sys
import tempfile
import zipfile

DEFAULT_MODS = os.path.join(os.environ.get("BML_INSTALL", "."), "mods")


def open_pack(path):
    if zipfile.is_zipfile(path):
        tmp = tempfile.mkdtemp(prefix="pack-")
        zipfile.ZipFile(path).extractall(tmp)
        tops = [d for d in os.listdir(tmp) if os.path.isdir(os.path.join(tmp, d))]
        if len(tops) != 1:
            sys.exit("%s: a pack ZIP holds exactly one top-level folder" % path)
        path = os.path.join(tmp, tops[0])
    meta = json.load(open(os.path.join(path, "map.json")))
    for rel, want in meta["file_sha256"].items():
        h = hashlib.sha256(open(os.path.join(path, rel), "rb").read()).hexdigest()
        if h != want:
            sys.exit("%s: sha256 mismatch for %s (BML refuses the pack)" % (path, rel))
    listed = set(meta["file_sha256"])
    for p in glob.glob(os.path.join(path, "remap", "*")):
        if "remap/" + os.path.basename(p) not in listed:
            sys.exit("%s: remap/%s has no hash in map.json (BML refuses the pack)" % (path, os.path.basename(p)))
    return path, meta, json.load(open(os.path.join(path, "builds.json")))["builds"]


def read_rows(path):
    """{('C', cls)} | {(kind, owner, name, desc)} present in a remap."""
    have = set()
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            r = line.rstrip("\n").split("\t")
            if r[0] == "C":
                have.add(("C", r[1]))
            elif r[0] in ("F", "M"):
                have.add((r[0], r[1], r[2], r[3]))
    return have


def needs(mdir, mod):
    """What BML needs a row for: (ref, why)."""
    targets = mod.get("targets") or {}
    used = list(mod.get("opens") or [])
    for h in mod.get("hooks") or []:
        used += [h.get("target"), (h.get("match") or {}).get("target"), (h.get("method") or {}).get("from_target")]
    out = []
    for tid in dict.fromkeys(u for u in used if u):
        t = targets.get(tid)
        if t is None:
            out.append((("?", tid), "target id %s not declared in mod.json" % tid))
        elif t.get("kind") == "class":
            out.append((("C", t.get("class") or t.get("owner")), "target " + tid))
        else:
            out.append((("F" if t["kind"] == "field" else "M", t["owner"], t["name"], t["descriptor"]), "target " + tid))
    up = os.path.join(mdir, "uses.tsv")
    if os.path.exists(up):
        for line in open(up, encoding="utf-8"):
            r = line.rstrip("\n").split("\t")
            if r[0] == "C":
                out.append((("C", r[1]), "uses.tsv"))
            elif r[0] in ("F", "M") and len(r) > 4 and r[4] != "-":
                # member under its declaring class (5th column), as BML looks it up; "-" = not declared in bitwig.jar
                out.append(((r[0], r[4], r[2], r[3]), "uses.tsv"))
    return out


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        sys.exit(__doc__)
    pack, meta, builds = open_pack(argv[0])
    target = meta["target_build_key"]
    mods = {}
    for d in argv[1:] or [DEFAULT_MODS]:
        for p in sorted(glob.glob(os.path.join(d, "*", "mod.json"))):
            mod = json.load(open(p))
            mods.setdefault(mod.get("mod", {}).get("id") or os.path.basename(os.path.dirname(p)), (os.path.dirname(p), mod))
    print("pack %s (target %s), %d mods" % (meta["id"], target, len(mods)))
    remaps, bad = {}, 0
    for mid, (mdir, mod) in sorted(mods.items()):
        ba = mod.get("built_against") or {}
        hits = [b for b in builds if b["bitwig_version"] == ba.get("bitwig_version")
                and b["platform"].lower() == str(ba.get("platform", "")).lower()
                and b["architecture"].lower() == str(ba.get("architecture", "")).lower()]
        src = "%s %s %s" % (ba.get("platform"), ba.get("bitwig_version"), ba.get("architecture"))
        if len(hits) > 1:
            print("%-40s AMBIGUOUS  %s matches %d builds" % (mid, src, len(hits)))
            bad += 1
            continue
        if not hits:
            print("%-40s NOT AVAILABLE  built against %s, not listed in builds.json" % (mid, src))
            bad += 1
            continue
        key = hits[0]["build_key"]
        if key == target:
            print("%-40s EXACT" % mid)
            continue
        rp = os.path.join(pack, "remap", "%s__%s.tsv.gz" % (key, target))
        if not os.path.exists(rp):
            print("%-40s NOT AVAILABLE  no remap %s__%s" % (mid, key, target))
            bad += 1
            continue
        if rp not in remaps:
            remaps[rp] = read_rows(rp)
        need = needs(mdir, mod)
        miss = [(r, why) for r, why in need if r not in remaps[rp]]
        if miss:
            bad += 1
            print("%-40s NOT AVAILABLE  [%s] %d of %d names have no row:" % (mid, key, len(miss), len(need)))
            for r, why in miss[:20]:
                print("      %s  (%s)" % (" ".join(r), why))
        else:
            print("%-40s OK  [%s] %d names" % (mid, key, len(need)))
    print("%d of %d mods available" % (len(mods) - bad, len(mods)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
