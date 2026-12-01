"""Carry BML map packs along a line of builds and check every installed mod.

For each step X -> Y the two jars are matched once. Every remap S__X of the
pack for X is pushed through the match into S__Y (plus X__Y itself), then the
rows that installed mods use are re-decided by the verifying resolver: an
accepted ref gets the verified row, a flagged ref loses its row so BML reports
it missing instead of loading a wrong guess. Packs are written in BML's
bml-map-pack-v2 layout.
"""
import glob
import gzip
import hashlib
import json
import os
import time
from collections import Counter

from .evaluate import _CMap, compose, read_remap, score_rows, translate_desc
from .match import Matcher
from .model import Model, real_member_name
from .modres import Decision, ModResolver
from .mods import build_key, find_mods, mod_constraints, mod_refs

FORMAT = "bml-map-pack-v2"


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def direct_rows(m):
    """The X__Y remap straight from the match (declaring and alias owners)."""
    cmap = _CMap({x: y for x, (y, _, _) in m.cm.items()})
    cmap.known = frozenset(m.a.classes)
    conf = {x: c for x, (_, c, _) in m.cm.items()}
    rows = []
    for n, c in sorted(m.a.classes.items()):
        rows += [(("H", n, p), 1.0) for p in sorted(c.parents)]
        if n in cmap:
            rows.append((("C", n, cmap[n]), conf[n]))
    for (ro, k), ((_, bk), c, _) in m.mm.items():
        td = translate_desc(k[2], cmap)
        if td is None:
            continue
        for o in [ro] + sorted(m.a.mentions.get((ro, k), ())):
            if o in cmap:
                rows.append(((k[0], o, k[1], k[2], cmap[o], bk[1], td), min(c, conf[o])))
    return rows


class Pack:
    """target key, builds.json entries, {source key: remap path}."""

    def __init__(self, path):
        self.path = path
        meta = json.load(open(os.path.join(path, "map.json")))
        self.target = meta["target_build_key"]
        self.target_sha = meta["target_jar_sha256"]
        self.builds = json.load(open(os.path.join(path, "builds.json")))["builds"]
        self.remaps = {os.path.basename(p).split("__")[0]: p for p in glob.glob(os.path.join(path, "remap", "*.tsv.gz"))}

    @staticmethod
    def write(path, pack_id, target, jar, builds, rows_by_src, min_conf):
        os.makedirs(os.path.join(path, "remap"), exist_ok=True)
        sha = {}
        # every row with its confidence, next to the pack (not in it): rows below min_conf were left out
        conf = gzip.open(path.rstrip("/") + ".confidence.tsv.gz", "wt", encoding="utf-8")
        conf.write("# remap\tconfidence\twritten\trow\n")
        for src, rows in sorted(rows_by_src.items()):
            rel = "remap/%s__%s.tsv.gz" % (src, target)
            with gzip.open(os.path.join(path, rel), "wt", encoding="utf-8") as f:
                for r, c in rows:
                    if c >= min_conf:
                        f.write("\t".join(r) + "\n")
                    conf.write("%s\t%.3f\t%s\t%s\n" % (src, c, "yes" if c >= min_conf else "no", "\t".join(r)))
            sha[rel] = sha256(os.path.join(path, rel))
        conf.close()
        json.dump({"format_version": 2, "builds": builds}, open(os.path.join(path, "builds.json"), "w"), indent=2)
        sha = {"builds.json": sha256(os.path.join(path, "builds.json")), **sha}
        json.dump({"format": FORMAT, "id": pack_id, "version": "0.0.0-auto", "target_build_key": target,
                   "target_jar_sha256": sha256(jar), "file_sha256": sha}, open(os.path.join(path, "map.json"), "w"), indent=2)
        return Pack(path)


class _Names:
    def __init__(self, classes):
        self.classes = classes


def to_x(ref, cls, mem, parents, fallback=True):
    """A ref in source names -> X names through remap S__X (None if the map lacks it).
    A member named through a subclass is looked up on its ancestors (H rows), then
    re-attached to the subclass's X name."""
    if ref[0] == "C":
        return ("C", cls[ref[1]]) if ref[1] in cls else None
    todo, seen = [ref[1]], set()
    while todo:
        o = todo.pop(0)
        if o in seen:
            continue
        seen.add(o)
        t = mem.get((o, ref[0], ref[2], ref[3]))
        if t:
            owner = cls.get(ref[1], t[0]) if ref[1] in cls else t[0]
            return (ref[0], owner, t[2], t[3])
        todo += parents.get(o, ())
    if fallback and ref[1] in cls:  # no row anywhere: a JDK/libs member (name(), getClass()...) keeps its name
        cm = _CMap(cls)
        cm.known = frozenset(cls)
        d = translate_desc(ref[3], cm)
        if d is not None:
            return (ref[0], cls[ref[1]], ref[2], d)
    return None


def reason_kind(reason):
    for k in ("removed", "descriptor", "hook pattern", "body changed", "ambiguous", "static", "weak", "newer than the source pack", "not in"):
        if k in reason:
            return k
    return reason


def check_mods(m, x_key, y_key, x_remaps, rows_by_src, truth=None, log=print):
    """Resolve every installed mod built against a source of pack X; patch rows_by_src in place.

    x_remaps: {S: remap path S__X} (X itself maps by identity). truth: {S: official S__Y path} for scoring."""
    res = ModResolver(m)
    out = []
    for mid, (mdir, mod) in sorted(find_mods().items()):
        ba = mod.get("built_against")
        s = build_key(ba) if ba else None
        if s == y_key or (s != x_key and s not in x_remaps):
            continue
        if s == x_key:
            cls, mem = {n: n for n in m.a.classes}, None
            names = m.a
        else:
            cls, mem, h = read_remap(x_remaps[s])
            parents = {}
            for c, p in h:
                parents.setdefault(c, []).append(p)
            names = _Names(set(cls))
        cons = mod_constraints(mod)
        refs = mod_refs(mdir, mod, names) | {i for _, i in cons if i[1] in names.classes}
        kept = {}
        if mem is None:
            tx = {r: r for r in refs}
        else:
            tx = {r: to_x(r, cls, mem, parents) for r in refs}
            # no row anywhere in the owner's hierarchy: the official map treats it as a libs/JDK
            # member (e.g. overrides of libs.jar methods) that keeps its name; BML does the same
            kept = {r: v for r, v in tx.items() if v and r[0] != "C" and to_x(r, cls, mem, parents, False) is None}
            for r in kept:
                tx[r] = None
        xrefs = {v for v in tx.values() if v} | set(kept.values())
        xcons = [(tx[a], tx[b]) for a, b in cons if tx.get(a) and tx.get(b)]
        dec = res.resolve(xrefs, xcons)
        rows = dict((r[1:4] if r[0] != "C" else ("C", r[1]), (r, c)) for r, c in rows_by_src.get(s, ()))
        if truth and s in truth:
            gcls, gmem, gh = read_remap(truth[s])
            gpar = {}
            for c, p in gh:
                gpar.setdefault(c, []).append(p)

        def official(r):
            """The official answer as BML finds it: the owner's row, else an ancestor's (H rows)."""
            if r[0] == "C":
                return gcls.get(r[1])
            v = to_x(r, gcls, gmem, gpar, False)
            return (v[1], v[0], v[2], v[3]) if v else None
        st = Counter()
        flags = []
        for r in sorted(refs):
            v = tx[r]
            if r in kept:  # kept name: it must still be there in Y, if X declares it in bitwig.jar
                k, xo, n, xd = kept[r]
                bo, bd = m.cm.get(xo, (None,))[0], m.b_desc(xd)
                if bo and bd and m.b.resolve(bo, k, n, bd):
                    continue
                if m.a.resolve(xo, k, n, xd) is None:
                    if xo not in m.a.classes or real_member_name(n):  # libs/JDK member: BML keeps the name
                        continue
                    # the mod's source build has it, X doesn't (newer member), so the match can't carry it. Take the
                    # one member of Y that is new (no X counterpart), has the descriptor, and is named like the
                    # owner's other same-named members (overloads share one obfuscated name); else flag it
                    new = [kk for kk in (m.b.classes[bo].members if bo in m.b.classes else ())
                           if kk[0] == k and kk[2] == bd and (bo, kk) not in m.rmm]
                    sib = {row[5] for row, _ in rows.values() if row[0] == k and row[1] == r[1] and row[2] == n}
                    hit = [kk for kk in new if kk[1] in sib]
                    if len(hit) == 1:
                        d = Decision("accept", (k, bo, hit[0][1], bd), 0.9, "new member")
                    else:
                        st["flagged"] += 1
                        why = "not in %s (member newer than the source pack); new %s members of that shape in target: %s" % (
                            x_key, bo, " ".join(kk[1] for kk in new[:5]) or "none")
                        if truth and s in truth:
                            t = official(r)
                            st["false_flag" if t is not None else "true_flag"] += 1
                            why += " [official: %s]" % (" ".join(t) if t else "no row, really changed")
                        flags.append((r, why))
                        continue
                else:
                    # X declares it under that name but Y renamed it: the source map just has no row (e.g. the member
                    # is newer than the pack the chain started from), so carry the X member like any other ref
                    v = kept[r]
                    d = dec.get(v)
                    if d is None or d.status != "accept" or d.how in ("kept-name", "outside bitwig.jar"):
                        st["flagged"] += 1
                        flags.append((r, "kept-name member gone in target"))
                        continue
            else:
                d = dec.get(v) if v else None
            if d is not None and r[0] != "C" and d.how in ("kept-name", "outside bitwig.jar"):
                continue
            key = ("C", r[1]) if r[0] == "C" else (r[1], r[2], r[3])
            if d is None:
                st["flagged"] += 1
                flags.append((r, "not in source map"))
                rows.pop(key, None)
                continue
            if d.status == "accept":
                st["accepted"] += 1
                new = ("C", r[1], d.pred[1]) if r[0] == "C" else (r[0], r[1], r[2], r[3]) + d.pred[1:]
                rows[key] = (new, max(d.conf, 0.9))
                if truth and s in truth:
                    t = official(r)
                    if t is None and r[0] != "C" and r[1] in gcls:
                        st["unscored"] += 1
                    elif t is not None:
                        ok = (t == d.pred[1]) if r[0] == "C" else (t[0] == d.pred[1] and t[2] == d.pred[2] and t[3] == d.pred[3])
                        st["ok" if ok else "wrong"] += 1
                        if not ok and len(flags) < 40:
                            flags.append((r, "WRONG vs official: got %s, official %s" % (" ".join(d.pred), t)))
                    else:
                        st["unscored"] += 1
            else:
                st["flagged"] += 1
                why = d.reason
                if truth and s in truth:
                    t = official(r)
                    st["false_flag" if t is not None else "true_flag"] += 1
                    why += " [official: %s]" % (" ".join(t) if isinstance(t, tuple) else t if t else "no row, really changed")
                flags.append((r, why))
                rows.pop(key, None)
        rows_by_src[s] = list(rows.values())
        out.append(dict(mod=mid, source=s, flags=[(" ".join(r), why) for r, why in flags], **st))
        log("  mod %-38s [%s] accepted %4d flagged %3d%s" % (mid, s, st["accepted"], st["flagged"],
            "  (vs official: ok %d wrong %d unscored %d, flags confirmed %d false %d)" % (st["ok"], st["wrong"], st["unscored"], st["true_flag"], st["false_flag"]) if truth and s in truth else ""))
        for r, why in flags[:6]:
            log("      %s: %s" % (" ".join(r), why))
    return out


def step(m, x_key, x_pack, y_key, y_jar, out_dir, builds, truth=None, min_conf=0.5, log=print):
    """One link of the chain. x_pack: Pack or None (X is the start: only its own remaps)."""
    rows = {x_key: direct_rows(m)}
    x_remaps = dict(x_pack.remaps) if x_pack else {}
    for s, p in sorted(x_remaps.items()):
        if s != y_key:
            rows[s] = compose(p, m)
    mods = check_mods(m, x_key, y_key, x_remaps, rows, truth, log)
    pack = Pack.write(os.path.join(out_dir, "%s-auto1" % y_key), "%s-auto1" % y_key, y_key, y_jar, builds, rows, min_conf)
    score = {}
    for s, p in sorted((truth or {}).items()):
        if s in rows:
            sc = score_rows(rows[s], p)
            score[s] = {k: sc[k][min_conf] for k in sc}
            log("  %s__%s vs official: %s" % (s, y_key, "  ".join("%s P %.4f R %.4f" % (k, v["precision"], v["recall"]) for k, v in score[s].items())))
    return pack, mods, score


def run(builds, start_pack, out_dir, official=None, branches=(), log=print):
    """builds: [(key, jar)] in order; start_pack: official pack of builds[0].
    official: {key: official pack dir} for scoring.
    branches: [(label, start pack dir, [keys...])]: extra chains starting from another pack."""
    os.makedirs(out_dir, exist_ok=True)
    report = []
    jars = dict(builds)
    chains = [("chain", start_pack, [k for k, _ in builds])] + list(branches)
    known = {}
    for k, j in builds:
        plat = k.split("-")[0]
        # BML matches a mod's built_against architecture too: macOS builds are universal, the others x64
        known[k] = {"build_key": k, "bitwig_version": k.split("-", 1)[1], "platform": plat,
                    "architecture": "universal" if plat == "macos" else "x64", "bitwig_jar_sha256": sha256(j)}
    packs, pairs = {}, []
    for label, sp, keys in chains:
        packs[(label, keys[0])] = Pack(sp)
        for x, y in zip(keys, keys[1:]):
            if (x, y) not in pairs:
                pairs.append((x, y))
    models = {}
    for x, y in pairs:
        for old in [k for k in models if k not in (x, y)]:
            del models[old]
        for k in (x, y):
            if k not in models:
                models[k] = Model.from_jar(jars[k], k)
        t0 = time.time()
        m = Matcher(models[x], models[y], log=lambda s: None).run()
        log("== %s -> %s: matched %d/%d classes, %d members in %.0fs" % (x, y, len(m.cm), len(models[x].classes), len(m.mm), time.time() - t0))
        for label, _, keys in chains:
            if (label, x) not in packs or y not in keys or keys.index(y) != keys.index(x) + 1:
                continue
            log("-- %s" % label)
            xp = packs[(label, x)]
            for bb in xp.builds:
                known.setdefault(bb["build_key"], bb)
            bl = [known[s] for s in sorted(set(xp.remaps) | {x}) if s != y] + [known[y]]
            truth = Pack(official[y]).remaps if official and y in official else None
            pack, mods, score = step(m, x, xp, y, jars[y], os.path.join(out_dir, label), bl, truth, log=log)
            packs[(label, y)] = pack
            report.append(dict(chain=label, step="%s->%s" % (x, y), classes=len(m.cm), classes_a=len(models[x].classes),
                               members=len(m.mm), mods=mods, score=score, seconds=round(time.time() - t0)))
            json.dump(report, open(os.path.join(out_dir, "chain-report.json"), "w"), indent=1)
        del m
    return report
