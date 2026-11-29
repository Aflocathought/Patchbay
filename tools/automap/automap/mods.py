"""Mod-centric mode: only the Bitwig names installed mods actually use.

References come from each mod's mod.json (hook targets, opens), uses.tsv
(written by BML's build tool) and the constant-pool/bytecode references of its
helper.jar. Every reference is resolved through the match and scored against
the ground-truth remap.
"""
import glob
import json
import os
import zipfile

from .classfile import parse_class
from .match import desc_types

# folders whose sub-folders are mods; --mods-dir replaces it
MOD_DIRS = [os.path.join(os.environ.get("BML_INSTALL", "."), "mods")]
ACCEPT = 0.5  # confidence at which a row is taken without review


def build_key(ba):
    return "%s-%s" % (ba["platform"].lower(), ba["bitwig_version"])


def find_mods(dirs=None):
    seen = {}
    for d in dirs or MOD_DIRS:
        for p in sorted(glob.glob(os.path.join(d, "*", "mod.json"))):
            mod = json.load(open(p))
            mid = mod.get("mod", {}).get("id") or os.path.basename(os.path.dirname(p))
            seen.setdefault(mid, (os.path.dirname(p), mod))
    return seen


def mod_refs(mdir, mod, model):
    """Set of ('C', class) and (kind, owner, name, desc) the mod needs, in source names."""
    refs = set()

    def cls(n):
        if n in model.classes:
            refs.add(("C", n))

    def mem(kind, owner, name, desc):
        if owner in model.classes:
            refs.add((kind, owner, name, desc))
            cls(owner)
        for t in desc_types(desc):
            cls(t)

    for t in (mod.get("targets") or {}).values():
        if t.get("kind") == "class":
            cls(t.get("class") or t.get("owner"))
        elif t.get("kind") in ("field", "method"):
            mem("F" if t["kind"] == "field" else "M", t["owner"], t["name"], t["descriptor"])
    up = os.path.join(mdir, "uses.tsv")
    if os.path.exists(up):
        for line in open(up, encoding="utf-8"):
            r = line.rstrip("\n").split("\t")
            if r[0] == "C":
                cls(r[1])
            elif r[0] in ("F", "M") and len(r) >= 4:
                mem(r[0], r[1], r[2], r[3])
    hp = os.path.join(mdir, "helper.jar")
    if os.path.exists(hp):
        with zipfile.ZipFile(hp) as z:
            for e in z.namelist():
                if not e.endswith(".class"):
                    continue
                c = parse_class(z.read(e))
                for p in [c.super] + c.interfaces:
                    cls(p)
                for _, d, _ in c.fields:
                    for t in desc_types(d):
                        cls(t)
                for m in c.methods:
                    for t in desc_types(m.desc):
                        cls(t)
                    for o, n, d in m.calls:
                        mem("M", o, n, d)
                    for _, o, n, d in m.fields:
                        mem("F", o, n, d)
                    for t in m.types:
                        if t:
                            cls(t.lstrip("[").removeprefix("L").removesuffix(";"))
    return refs


def judge(m, ref, cgt, mgt):
    """-> (status, confidence). status: ok / wrong / unresolved / gone / jdk."""
    if ref[0] == "C":
        truth = cgt.get(ref[1])
        p = m.cm.get(ref[1])
        if truth is None:
            return ("gone" if p is None else "wrong"), (p[1] if p else 0)
        if p is None:
            return "unresolved", 0
        return ("ok" if p[0] == truth else "wrong"), p[1]
    kind, owner, name, desc = ref
    r = m.a.resolve(owner, kind, name, desc)
    if r is None:  # not in the source model: libs/JDK member (keeps its name) or a model gap
        return ("unresolved", 0) if ref in mgt else ("jdk", 1.0)
    t = mgt.get(ref) or mgt.get((r[0],) + r[1])
    p = m.mm.get(r)
    po = m.cm.get(owner)
    if t is None:
        return ("gone" if p is None else "wrong"), (p[1] if p else 0)
    if p is None or po is None:
        return "unresolved", 0
    ok = p[0][1][1] == t[2] and po[0] == cgt.get(owner)
    return ("ok" if ok else "wrong"), min(p[1], po[1])


def predicted(m, ref):
    if ref[0] == "C":
        p = m.cm.get(ref[1])
        return p[0] if p else ""
    r = m.a.resolve(*ref[1:2], ref[0], *ref[2:])
    p = m.mm.get(r) if r else None
    o = m.cm.get(ref[1])
    return "%s.%s%s" % (o[0], p[0][1][1], p[0][1][2]) if p and o else ""


def mod_constraints(mod):
    """(hooked method ref, matched call/field ref) pairs from REPLACE_INVOKE hooks."""
    tg = mod.get("targets") or {}

    def ref(t):
        if not t or t.get("kind") not in ("field", "method"):
            return None
        return ("F" if t["kind"] == "field" else "M", t["owner"], t["name"], t["descriptor"])
    out = []
    for h in mod.get("hooks") or []:
        mt = h.get("match")
        if not isinstance(mt, dict):
            continue
        outer = ref(tg.get(h.get("target")))
        if "target" in mt:
            inner = ref(tg.get(mt["target"]))
        elif "owner" in mt:
            kind = "F" if "FIELD" in mt.get("opcode", "") or mt.get("opcode", "").startswith(("GET", "PUT")) else "M"
            inner = (kind, mt["owner"], mt["name"], mt["descriptor"])
        else:
            inner = None
        if outer and inner:
            out.append((outer, inner))
    return out


def truth_of(ref, cgt, mgt, model=None):
    if ref[0] == "C":
        t = cgt.get(ref[1])
        return ("C", t) if t else None
    kind, owner, name, desc = ref
    t = mgt.get((owner, kind, name, desc))
    if t is None and model is not None and owner in model.classes:
        r = model.resolve(owner, kind, name, desc)  # official maps list a member under its declaring class only
        t = mgt.get((r[0], kind, r[1][1], r[1][2])) if r else None
    if t is None or owner not in cgt:
        return None
    return (kind, cgt[owner], t[2], t[3])


def coverage(m, source_key, mgt, cgt, log=print, refs_out=None):
    """Verified resolution of every mod ref; scored against the official map if given."""
    from .modres import ModResolver
    res = ModResolver(m)
    rows = []
    detail = open(refs_out, "w") if refs_out else None
    if detail:
        detail.write("mod\tdecision\tverdict\tconfidence\tref\tprediction\thow/reason\n")
    for mid, (mdir, mod) in sorted(find_mods().items()):
        ba = mod.get("built_against")
        if not ba or build_key(ba) != source_key:
            continue
        cons = mod_constraints(mod)
        refs = mod_refs(mdir, mod, m.a) | {i for _, i in cons if i[1] in m.a.classes}
        dec = res.resolve(refs, cons)
        st = dict(refs=len(refs), accepted=0, flagged=0, ok=0, wrong=0, false_flag=0, true_flag=0, unscored=0)
        flags = []
        for ref in sorted(refs):
            d = dec[ref]
            if ref[0] != "C" and d.how in ("kept-name", "outside bitwig.jar"):
                continue  # JDK/libs names: nothing to map
            st["accepted" if d.status == "accept" else "flagged"] += 1
            if cgt:
                t = truth_of(ref, cgt, mgt, m.a)
                if d.status == "accept":
                    v = "unscored" if t is None else ("ok" if d.pred == t else "wrong")
                else:
                    v = "true_flag" if t is None or (d.pred and d.pred != t) else "false_flag"
                st[v] += 1
            else:
                v = ""
            if d.status == "flag":
                flags.append("%s: %s" % (" ".join(ref), d.reason))
            if detail:
                detail.write("%s\t%s\t%s\t%.2f\t%s\t%s\t%s\n" % (mid, d.status, v, d.conf, " ".join(ref),
                             " ".join(d.pred) if d.pred else "", d.how or d.reason))
        st["need"] = st["accepted"] + st["flagged"]
        rows.append(dict(mod=mid, flags=flags, **st))
        log("mod %-40s refs %4d  accepted %4d (ok %4d wrong %d unscored %d)  flagged %3d (map agrees changed %d, false flag %d)"
            % (mid, st["need"], st["accepted"], st["ok"], st["wrong"], st["unscored"], st["flagged"], st["true_flag"], st["false_flag"]))
        for f in flags[:8]:
            log("    flag " + f)
    g = rows
    if g:
        tot = {k: sum(r[k] for r in g) for k in ("need", "accepted", "ok", "wrong", "flagged", "true_flag", "false_flag")}
        full = sum(1 for r in g if r["flagged"] == 0 and r["wrong"] == 0)
        log("%s: %d mods, %d refs, accepted %.1f%% (wrong %d), flagged %d (false flags %d), mods 100%% automatic %d/%d"
            % ("all", len(g), tot["need"], 100 * tot["accepted"] / max(tot["need"], 1),
               tot["wrong"], tot["flagged"], tot["false_flag"], full, len(g)))
    return rows
