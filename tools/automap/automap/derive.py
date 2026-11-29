"""Reference packs for Windows/Linux targets, built only from official data.

BML ships packs that target macOS only, but each macOS pack for version V also
holds the official remap P-V__macos-V for the other platforms P. Where that
remap is 1:1, its inverse plus the pack's other remaps give every S__P-V:

    S__P-V = S__macos-V  then  (P-V__macos-V)^-1

Rows the inverse can't carry are left out (unscored). These packs are used as
ground truth for Windows/Linux steps and as chain starts ("derived official").

  python3 -m automap.derive --pack <maps>/macos-6.1.4-map1 --platform windows --out <dir>
"""
import argparse
import gzip
import json
import os

from .chain import Pack, sha256
from .evaluate import _CMap, read_remap, translate_desc


def invert(path):
    """Inverse of remap P__M: (class map M->P, member map (M owner, kind, name, desc) -> (P owner, kind, name, desc)).
    A class with two sources is dropped from the class map (not 1:1)."""
    cls, mem, h = read_remap(path)
    icls, dup = {}, set()
    for p, m in cls.items():
        if m in icls:
            dup.add(m)
        icls[m] = p
    for m in dup:
        del icls[m]
    imem = {}
    for (po, k, pn, pd), (mo, _, mn, md) in mem.items():
        t = (mo, k, mn, md)
        # alias rows share a target: keep the one whose owner is the inverse of the target owner
        if t not in imem or icls.get(mo) == po:
            imem[t] = (po, k, pn, pd)
    # hierarchy of M, read off P's through the class map (same code, renamed)
    ih = [(cls.get(c, c), cls.get(p, p)) for c, p in h]
    return icls, imem, ih


def derive_rows(s_m, icls, imem):
    """Rows of S__P from S__M (path) and the inverse of P__M."""
    cls, mem, h = read_remap(s_m)
    cm = _CMap(icls)
    cm.known = frozenset(icls) | frozenset(cls.values())
    rows = [("H", c, p) for c, p in h]
    rows += [("C", s, icls[m]) for s, m in sorted(cls.items()) if m in icls]
    for (so, k, sn, sd), t in sorted(mem.items()):
        p = imem.get(t)
        if p is None or t[0] not in icls:
            continue
        td = translate_desc(t[3], cm)
        if td is None:
            continue
        rows.append((k, so, sn, sd, icls[t[0]], p[2], td))
    return rows


def inverse_rows(icls, imem, ih):
    """macos-V__P-V itself: the inverse of P-V__macos-V as remap rows."""
    rows = [("H", c, p) for c, p in ih]
    rows += [("C", m, p) for m, p in sorted(icls.items())]
    for (mo, k, mn, md), (po, _, pn, pd) in sorted(imem.items()):
        if mo in icls and po == icls[mo]:
            rows.append((k, mo, mn, md, po, pn, pd))
    return rows


def derive_pack(mac_pack, platform, out_root):
    src = Pack(mac_pack)
    mkey = src.target
    target = platform + "-" + mkey.split("-", 1)[1]
    if target not in src.remaps:
        raise SystemExit("%s has no remap %s__%s" % (mac_pack, target, mkey))
    icls, imem, ih = invert(src.remaps[target])
    pid = target + "-derived"
    path = os.path.join(out_root, pid)
    os.makedirs(os.path.join(path, "remap"), exist_ok=True)
    out = {mkey: inverse_rows(icls, imem, ih)}
    for s, p in sorted(src.remaps.items()):
        if s != target:
            out[s] = derive_rows(p, icls, imem)
    sha = {}
    for s, rows in sorted(out.items()):
        rel = "remap/%s__%s.tsv.gz" % (s, target)
        with gzip.open(os.path.join(path, rel), "wt", encoding="utf-8") as f:
            for r in rows:
                f.write("\t".join(r) + "\n")
        sha[rel] = sha256(os.path.join(path, rel))
    builds = {b["build_key"]: b for b in src.builds}
    json.dump({"format_version": 2, "builds": [builds[k] for k in sorted(builds)]}, open(os.path.join(path, "builds.json"), "w"), indent=2)
    sha = {"builds.json": sha256(os.path.join(path, "builds.json")), **sha}
    json.dump({"format": "bml-map-pack-v2", "id": pid, "version": "0.0.0-derived", "target_build_key": target,
               "target_jar_sha256": builds[target]["bitwig_jar_sha256"], "file_sha256": sha},
              open(os.path.join(path, "map.json"), "w"), indent=2)
    return path, {s: len(r) for s, r in out.items()}


def main():
    ap = argparse.ArgumentParser(prog="automap.derive")
    ap.add_argument("--pack", required=True, action="append", help="official macOS pack dir (repeatable)")
    ap.add_argument("--platform", required=True, action="append", choices=("windows", "linux"))
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    for p in a.pack:
        for pl in a.platform:
            path, n = derive_pack(p, pl, a.out)
            print(path, " ".join("%s:%d" % kv for kv in sorted(n.items())))


if __name__ == "__main__":
    main()
