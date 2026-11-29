"""Resolve the Bitwig names a mod uses, with verification instead of guessing.

For every reference (class, field, method; in build A names) the resolver
either accepts one build B counterpart or flags the reference as changed, with
a reason. A candidate is accepted only if it passes the checks BML's offline
preparation would make (same kind, descriptor translated through the class
match, static stays static, and for REPLACE_INVOKE-style hooks the hooked body
still contains the matched call/field access), and its fingerprint (strings,
callees, callers/accessors, size, opcodes, harvested in A around the ref) beats
the other candidates clearly.
"""
import re
from collections import Counter, defaultdict

ACC_STATIC = 0x0008
OBJ = re.compile(r"L[^;]+;")


def skeleton(desc):
    return OBJ.sub("L;", desc)


def _index(mdl):
    """root member -> set of (owner, name, desc) of the methods that call/access it."""
    idx = defaultdict(set)

    def scan(o, x):
        for co, n, d in x.calls:
            for r in mdl.resolve_all(co, "M", n, d):
                idx[r].add((o, x.name, x.desc))
        for _, co, n, d in x.fields:
            for r in mdl.resolve_all(co, "F", n, d):
                idx[r].add((o, x.name, x.desc))
    for o, c in mdl.classes.items():
        for x in c.members.values():
            if x.has_code:
                scan(o, x)
    for lst in mdl.overrides.values():
        for o, x in lst:
            scan(o, x)
    return idx


class Decision:
    __slots__ = ("status", "pred", "conf", "how", "reason", "body_sim")

    def __init__(self, status, pred=None, conf=0.0, how="", reason="", body_sim=None):
        self.status, self.pred, self.conf, self.how, self.reason, self.body_sim = status, pred, conf, how, reason, body_sim

    def __repr__(self):
        return "Decision(%s %s %s %s)" % (self.status, self.pred, self.how, self.reason)


class ModResolver:
    def __init__(self, m):
        self.m = m
        self.ca = _index(m.a) if m.code else {}
        self.cb = _index(m.b) if m.code else {}

    # ---- fingerprints ------------------------------------------------------
    def a_tok(self, t):
        """A caller (owner, name, desc) in B names, or None while unmatched."""
        o, n, d = t
        bo = self.m.cm.get(o)
        r = self.m.a.resolve(o, "M", n, d)
        p = self.m.mm.get(r) if r else None
        return (bo[0], p[0][1][1], p[0][1][2]) if bo and p else None

    def b_known(self, t):
        """True when the B caller (owner, name, desc) has a matched A counterpart."""
        o, n, d = t
        r = self.m.b.resolve(o, "M", n, d)
        return o in self.m.rcm and r in self.m.rmm

    def caller_sim(self, ra, rb):
        """Jaccard of the matched callers/accessors; unmatched ones say nothing."""
        A = {x for x in map(self.a_tok, self.ca.get(ra, ())) if x}
        B = {t for t in self.cb.get(rb, ()) if self.b_known(t)}
        if not A and not B:
            return None
        inter = len(A & B)
        return inter / (len(A) + len(B) - inter)

    def code_of(self, side, t):
        """The code of method t = (owner, name, desc) as declared in owner, or None."""
        mdl = self.m.a if side == 0 else self.m.b
        o, n, d = t
        r = mdl.resolve(o, "M", n, d)
        if not r:
            return None
        if r[0] == o:
            return mdl.classes[o].members[r[1]]
        if not hasattr(self, "_decls"):
            self._decls = [{(oo, kk): x for (_, kk), lst in md.overrides.items() for oo, x in lst} for md in (self.m.a, self.m.b)]
        return self._decls[side].get((o, r[1]))

    def site_votes(self, ra, bo, want_d):
        """Call-site context: in each matched caller, the k-th reference to a
        same-signature member of the owner in A votes for the k-th such
        reference in the caller's B counterpart. -> Counter of B keys."""
        ao, ka = ra
        kind = ka[0]
        votes = Counter()

        def seq(side, x, owner, d):
            mdl = self.m.a if side == 0 else self.m.b
            refs = x.calls if kind == "M" else [f[1:] for f in x.fields]
            out = []
            for o, n, dd in refs:
                if dd == d and o in mdl.classes:
                    r = mdl.resolve(o, kind, n, dd)
                    if r and r[0] == owner:
                        out.append(r[1])
            return out
        for t in self.ca.get(ra, ()):
            tb = self.a_tok(t)
            xa, xb = self.code_of(0, t), self.code_of(1, tb) if tb else None
            if xa is None or xb is None:
                continue
            sa, sb = seq(0, xa, ao, ka[2]), seq(1, xb, bo, want_d)
            if len(sa) == len(sb):
                for k, kb in zip(sa, sb):
                    if k == ka:
                        votes[kb] += 1
        return votes

    def field_sim(self, xa, xb):
        """Which matched fields a method reads/writes (opcode + field), Jaccard."""
        m = self.m
        A, B = set(), set()
        for op, o, n, d in xa.fields:
            r = m.a.resolve(o, "F", n, d) if o in m.a.classes else None
            p = m.mm.get(r) if r else None
            if p:
                A.add((op, p[0]))
        for op, o, n, d in xb.fields:
            r = m.b.resolve(o, "F", n, d) if o in m.b.classes else None
            if r in m.rmm:
                B.add((op, r))
        if not A and not B:
            return None
        return len(A & B) / len(A | B)

    def override_sim(self, ao, ka, bo, kb):
        """Mean code similarity of the overrides in matched subclasses (vtable)."""
        ovb = dict(self.m.b.overrides.get((bo, kb), ()))
        sims = [self.m.code_sim(x, ovb[self.m.cm[o][0]]) for o, x in self.m.a.overrides.get((ao, ka), ())
                if o in self.m.cm and self.m.cm[o][0] in ovb]
        return sum(sims) / len(sims) if sims else None

    def score(self, ao, ka, bo, kb, votes=None):
        """Weighted mean of the evidence that exists for this pair: body code
        (strings, callees, field accesses, size, opcodes), matched-field
        accesses, overrides, matched callers and call-site positions."""
        xa, xb = self.m.a.classes[ao].members[ka], self.m.b.classes[bo].members[kb]
        parts = []
        body = None
        if ka[0] == "M" and self.m.code:
            ov = self.override_sim(ao, ka, bo, kb)
            if xa.ninsn or xb.ninsn or ov is not None:  # two bodiless methods: no body evidence at all
                body = self.m.root_sim(ao, ka, bo, kb)
                parts.append((0.6, body))
            if xa.ninsn and xb.ninsn:
                f = self.field_sim(xa, xb)
                if f is not None:
                    parts.append((0.2, f))
                if ov is not None:
                    parts.append((0.3, ov))
        c = self.caller_sim((ao, ka), (bo, kb))
        if c is not None:
            parts.append((0.4, c))
        if votes and sum(votes.values()) >= 2:  # one call site can be a reordered body
            parts.append((0.4, votes.get(kb, 0) / sum(votes.values())))
        if not parts:
            return 0.0, body
        return sum(w * v for w, v in parts) / sum(w for w, _ in parts), body

    # ---- checks ------------------------------------------------------------
    def hard_ok(self, xa, xb, want_d):
        if want_d is not None:
            if xb.desc != want_d:
                return "descriptor"
        elif skeleton(xb.desc) != skeleton(xa.desc):
            return "descriptor"
        if xa.access is not None and xb.access is not None and (xa.access ^ xb.access) & ACC_STATIC:
            return "static"
        return None

    @staticmethod
    def body_has(xb, inner, mdl):
        kind, o, n, d = inner
        r = mdl.resolve(o, kind, n, d) if o in mdl.classes else None
        refs = xb.calls if kind == "M" else [f[1:] for f in xb.fields]
        for co, cn, cd in refs:
            if (co, cn, cd) == (o, n, d):
                return True
            if r and co in mdl.classes and mdl.resolve(co, kind, cn, cd) == r:
                return True
        return False

    def body(self, root, k, owner):
        """The code of member k as declared in owner (an override when owner != root)."""
        if owner == root:
            return self.m.b.classes[root].members[k]
        if not hasattr(self, "_decl"):
            # the root chosen for an interface method can differ between builds: index by declaring owner
            self._decl = {(o, kk): x for (_, kk), lst in self.m.b.overrides.items() for o, x in lst}
        return self._decl.get((owner, k)) or self.m.b.classes[root].members[k]

    # ---- resolution --------------------------------------------------------
    def resolve(self, refs, constraints=()):
        """refs: iterable of ('C', cls) / (kind, owner, name, desc) in A names.
        constraints: (hooked method ref, inner ref) pairs: B's hooked body must
        contain the B counterpart of the inner ref. -> {ref: Decision}."""
        need = defaultdict(list)
        for t, inner in constraints:
            need[t].append(inner)
        out = {}
        inner_refs = {i for v in need.values() for i in v}
        order = sorted(refs, key=lambda r: (r not in inner_refs, r[0] != "C", r))
        for ref in order:
            out[ref] = self.resolve_one(ref, [(i, out.get(i)) for i in need.get(ref, ())])
        # an undecided inner ref of an accepted hook: the hooked body must contain it
        for t, inner in constraints:
            do, di = out.get(t), out.get(inner)
            if not do or not di or do.status != "accept" or di.status == "accept" or inner[1] not in self.m.a.classes:
                continue
            hits = self.in_body(do.pred, inner)
            if len(hits) == 1:
                out[inner] = Decision("accept", hits[0], 0.9, "hook body")
            elif not hits:
                out[t] = Decision("flag", do.pred, do.conf, "", "hook pattern gone (hooked body has no candidate for %s)" % inner[2])
        return out

    def in_body(self, outer_pred, inner):
        """B refs in the hooked body that could be inner: same kind, owner and descriptor shape."""
        m = self.m
        r = m.b.resolve(outer_pred[1], "M", outer_pred[2], outer_pred[3])
        ra = m.a.resolve(inner[1], inner[0], inner[2], inner[3])
        if not r or not ra or ra[0] not in m.cm:
            return []
        x = self.body(r[0], r[1], outer_pred[1])
        want_owner = m.cm[ra[0]][0]
        want_d = m.b_desc(inner[3])
        refs = x.calls if inner[0] == "M" else [f[1:] for f in x.fields]
        hits = []
        for o, n, d in refs:
            rb = m.b.resolve(o, inner[0], n, d) if o in m.b.classes else None
            if rb and rb[0] == want_owner and (d == want_d if want_d else skeleton(d) == skeleton(inner[3])):
                p = (inner[0], m.cm.get(inner[1], (o,))[0], n, d)
                if p not in hits:
                    hits.append(p)
        return hits

    def resolve_class(self, name):
        m = self.m
        p = m.cm.get(name)
        if p is None:
            return Decision("flag", reason="class removed (no counterpart)")
        if p[1] >= 0.5:
            return Decision("accept", ("C", p[0]), p[1], p[2])
        ka = m.a.classes[name].members
        agree = sum(1 for k in ka if (name, k) in m.mm and m.mm[(name, k)][0][0] == p[0])
        if ka and agree / len(ka) >= 0.5:
            return Decision("accept", ("C", p[0]), 0.9, "members")
        return Decision("flag", ("C", p[0]), p[1], p[2], "class changed (weak match)")

    def resolve_one(self, ref, inners):
        m = self.m
        if ref[0] == "C":
            return self.resolve_class(ref[1])
        kind, owner, name, desc = ref
        if owner not in m.a.classes:
            return Decision("accept", ref, 1.0, "outside bitwig.jar")
        po = self.resolve_class(owner)
        if po.status != "accept":
            return Decision("flag", reason="owner " + po.reason)
        bowner = po.pred[1]
        r = m.a.resolve(owner, kind, name, desc)
        want_d = m.b_desc(desc)
        if r is None:  # libs/JDK member: keeps its name
            if want_d is None:
                return Decision("flag", reason="descriptor class removed")
            return Decision("accept", (kind, bowner, name, want_d), 1.0, "kept-name")
        ao, ka = r
        xa = m.a.classes[ao].members[ka]
        bo = m.cm.get(ao, (None,))[0]
        if bo is None:
            return Decision("flag", reason="declaring class removed")
        cb = m.b.classes[bo]
        if ka[1].startswith("<"):
            cands = [k for k in cb.members if k[1] == ka[1] and k[0] == kind]
        else:
            cands = [k for k in cb.members if k[0] == kind and not k[1].startswith("<")]
        if not cands:
            return Decision("flag", reason="member removed (class has no %s left)" % ("fields" if kind == "F" else "methods"))
        why = {}
        passing = []
        for k in cands:
            w = self.hard_ok(xa, cb.members[k], want_d)
            if w is None and kind == "M":
                for inner, dec in inners:
                    if dec is None or dec.status != "accept":
                        continue
                    if not self.body_has(self.body(bo, k, bowner), dec.pred, m.b):
                        w = "hook pattern"
                        break
            if w:
                why[k] = w
            else:
                passing.append(k)
        p = m.mm.get(r)

        def pred(k):
            return (kind, bowner, k[1], k[2])
        votes = self.site_votes((ao, ka), bo, want_d) if len(passing) > 1 and want_d else None
        scored = sorted(((self.score(ao, ka, bo, k, votes), k) for k in passing), key=lambda t: -t[0][0])
        if p and p[0][0] == bo and p[0][1] in passing and p[1] >= 0.5:
            s = dict((k, v) for v, k in scored)[p[0][1]]
            others = [v[0] for v, k in scored if k != p[0][1]]
            if len(passing) == 1 or s[0] >= 0.5 or s[0] >= max(others, default=0) + 0.1:
                return Decision("accept", pred(p[0][1]), max(p[1], 0.9), p[2] + "+checked", "%.2f vs %.2f" % (s[0], max(others, default=0)), s[1])
            # bodiless (abstract/interface) methods: body evidence is weak, callers decide
            c = self.caller_sim((ao, ka), (bo, p[0][1])) or 0
            co = [self.caller_sim((ao, ka), (bo, k)) or 0 for k in passing if k != p[0][1]]
            if c >= 0.5 and c >= max(co, default=0) + 0.3:
                return Decision("accept", pred(p[0][1]), max(p[1], 0.9), p[2] + "+callers", body_sim=s[1])
        if scored:
            (best, body), k = scored[0]
            second = scored[1][0][0] if len(scored) > 1 else 0.0
            if (best >= 0.5 and best - second >= 0.15) or (len(scored) == 1 and best >= 0.35):
                return Decision("accept", pred(k), 0.9, "verified", "%.2f vs %.2f" % (best, second), body)
            if len(scored) == 1:
                return Decision("flag", pred(k), best, "", "body changed (only candidate, similarity %.2f)" % best, body)
            return Decision("flag", pred(k), best, "", "ambiguous (%d candidates, best %.2f vs %.2f)" % (len(scored), best, second), body)
        # nothing passes: say which check fails for the most similar candidate
        best = max(cands, key=lambda k: self.score(ao, ka, bo, k)[0])
        s = self.score(ao, ka, bo, best)[0]
        w = why.get(best)
        if w == "descriptor" and s >= 0.5:
            return Decision("flag", pred(best), s, "", "descriptor changed (likely %s%s)" % (best[1], best[2]))
        if w == "hook pattern":
            return Decision("flag", pred(best), s, "", "hook pattern gone (hooked call/field not in body)")
        if w == "static":
            return Decision("flag", pred(best), s, "", "static/instance changed")
        return Decision("flag", reason="member removed (no candidate with the same descriptor)")
