"""Ground truth loading, scoring, and composing a human remap with a match."""
import gzip
from collections import Counter

from .model import DESC_CLASS

THRESHOLDS = (0.0, 0.5, 0.9)


def read_remap(path):
    """(classes {src: tgt}, members {(owner, kind, name, desc): (towner, kind, tname, tdesc)}, H rows)."""
    cls, mem, h = {}, {}, []
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            r = line.rstrip("\n").split("\t")
            if r[0] == "C":
                cls[r[1]] = r[2]
            elif r[0] in ("F", "M"):
                mem[(r[1], r[0], r[2], r[3])] = (r[4], r[0], r[5], r[6])
            elif r[0] == "H":
                h.append((r[1], r[2]))
    return cls, mem, h


def _score(items):
    """items: (predicted or None, truth or None, conf) -> per-threshold P/R."""
    out = {}
    n_truth = sum(1 for p, t, c in items if t is not None)
    for th in THRESHOLDS:
        tp = fp = extra = 0
        for p, t, c in items:
            if p is None or c < th:
                continue
            if p == t:
                tp += 1
            else:
                fp += 1
                extra += t is None
        # extra: a match where the official map has no row (it calls the thing removed/changed)
        out[th] = dict(tp=tp, fp=fp, extra=extra, truth=n_truth,
                       precision=tp / (tp + fp) if tp + fp else 0.0,
                       precision_vs_rows=tp / (tp + fp - extra) if tp + fp - extra else 0.0,
                       recall=tp / n_truth if n_truth else 0.0)
    return out


def evaluate(m, cgt, mgt, max_errors=15):
    """Score a finished Matcher against truth maps.

    cgt: {a class: b class}; mgt: {(a owner, kind, name, desc): (b owner, kind, name, desc)}.
    Domain: every class and root member of model A. Truth targets missing from
    model B are dropped (the B model cannot contain them).
    """
    a, b = m.a, m.b
    citems, errs = [], []
    for n in a.classes:
        t = cgt.get(n)
        if t is not None and t not in b.classes:
            t = None
        p = m.cm.get(n)
        citems.append((p[0] if p else None, t, p[1] if p else 0))
        if p and p[0] != t and len(errs) < max_errors:
            errs.append("C %s -> %s (truth %s, %s %.2f)" % (n, p[0], t, p[2], p[1]))
    mitems = {"F": [], "M": []}
    how_err, how_all = Counter(), Counter()
    merrs = []
    for o, c in a.classes.items():
        for k in c.members:
            t = mgt.get((o,) + k)
            p = m.mm.get((o, k))
            pred = (p[0][0],) + p[0][1] if p else None
            if t is not None and pred != t and (t[0] not in b.classes or t[1:] not in b.classes[t[0]].members):
                t = None  # target not in model B: nothing to find
            mitems[k[0]].append((pred, t, p[1] if p else 0))
            if p:
                how_all[p[2]] += 1
                if pred != t:
                    how_err[p[2]] += 1
                    if len(merrs) < max_errors:
                        merrs.append("%s %s.%s%s -> %s.%s%s (truth %s, %s %.2f)" % (
                            k[0], o, k[1], k[2], pred[0], pred[2], pred[3],
                            "%s.%s%s" % (t[0], t[2], t[3]) if t else "none", p[2], p[1]))
    return {
        "class": _score(citems),
        "field": _score(mitems["F"]),
        "method": _score(mitems["M"]),
        "member_errors_by_method": {h: "%d/%d" % (how_err[h], how_all[h]) for h in how_all},
        "class_errors": errs,
        "member_errors": merrs,
    }


def translate_desc(desc, cmap):
    """Translate a descriptor with a class map; None if a Bitwig class is unmapped."""
    bad = []

    def sub(g):
        n = g.group(1)
        if n in cmap:
            return "L" + cmap[n] + ";"
        if n in cmap.known:  # a Bitwig class without a match
            bad.append(n)
        return g.group(0)
    out = DESC_CLASS.sub(sub, desc)
    return None if bad else out


class _CMap(dict):
    known = frozenset()


def compose(human_path, m):
    """Rows of human remap S->A pushed through match A->B: an S->B remap.

    Returns [(row tuple, conf)]; H rows are copied (they describe S)."""
    cls, mem, h = read_remap(human_path)
    cmap = _CMap({x: y for x, (y, _, _) in m.cm.items()})
    cmap.known = frozenset(m.a.classes)
    conf_c = {x: c for x, (_, c, _) in m.cm.items()}
    rows = [(("H", s, p), 1.0) for s, p in h]
    for s, x in cls.items():
        if x in cmap:
            rows.append((("C", s, cmap[x]), conf_c[x]))
    for (so, k, sn, sd), (xo, _, xn, xd) in mem.items():
        r = m.a.resolve(xo, k, xn, xd)
        if not r or xo not in cmap:
            continue
        p = m.mm.get(r)
        if not p:
            continue
        td = translate_desc(xd, cmap)
        if td is None:
            continue
        rows.append(((k, so, sn, sd, cmap[xo], p[0][1][1], td), min(p[1], conf_c[xo])))
    return rows


def score_rows(rows, gt_path):
    """P/R of composed rows against a real remap, per row kind (alias rows included)."""
    cls, mem, _ = read_remap(gt_path)
    got = {"C": {}, "F": {}, "M": {}}
    for r, c in rows:
        if r[0] == "C":
            got["C"][r[1]] = (r[2], c)
        elif r[0] in ("F", "M"):
            got[r[0]][(r[1], r[0], r[2], r[3])] = (r[4:], c)
    out = {}
    truth = {"C": cls, "F": {k: v for k, v in mem.items() if k[1] == "F"}, "M": {k: v for k, v in mem.items() if k[1] == "M"}}
    for kind in ("C", "F", "M"):
        t = truth[kind]
        items = []
        for k, (p, c) in got[kind].items():
            tv = t.get(k)
            if kind != "C" and tv is not None:
                tv = (tv[0], tv[2], tv[3])
            items.append((p, tv, c))
        missing = sum(1 for k in t if k not in got[kind])
        items += [(None, 1, 0)] * missing
        out[kind] = _score(items)
    return out


def write_remap(rows, path, min_conf=0.0):
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for r, c in rows:
            if c >= min_conf:
                f.write("\t".join(r) + "\n")
