"""Match the classes and root members of two Models.

Rounds, repeated until nothing new is matched:
  1. exact fingerprints: a class whose feature multiset (package, parents,
     member signatures, strings) is unique on both sides is matched;
  2. members of matched class pairs: grouped by signature, unique groups match;
     ambiguous groups use code similarity when both sides have bytecode;
  3. propagation: aligned descriptors of matched members, and (with code)
     aligned call / field-access lists, vote for class and member pairs;
  4. similarity: IDF-weighted overlap over an inverted index, mutual best with
     a margin.
Features that mention an unmatched Bitwig class use "?<package>" for it and
get sharper as more classes match, like Fabric Matcher's iterative passes.
"""
import math
from collections import Counter, defaultdict

from .model import DESC_CLASS, package, real_class_name, real_member_name


def desc_types(desc):
    """Classes named in a descriptor, in order (args then return)."""
    return DESC_CLASS.findall(desc)


def arg_types(desc):
    out, i, end = [], 1, desc.index(")")
    while i < end:
        j = i
        while desc[j] == "[":
            j += 1
        j = desc.index(";", j) + 1 if desc[j] == "L" else j + 1
        out.append(desc[i:j])
        i = j
    return out


class Matcher:
    def __init__(self, a, b, log=print):
        self.a, self.b, self.log = a, b, log
        self.cm = {}    # a class -> (b class, confidence, how)
        self.rcm = {}   # b class -> a class
        self.mm = {}    # (a owner, key) -> ((b owner, key), confidence, how)
        self.rmm = {}   # (b owner, key) -> (a owner, key)
        self.code = a.has_code and b.has_code
        # class -> members (owner, Member) whose descriptor names it: "used-by" context
        self.used = ({}, {})
        for side, mdl in ((0, a), (1, b)):
            for o, c in mdl.classes.items():
                for x in c.members.values():
                    for t in set(desc_types(x.desc)):
                        if t in mdl.classes and t != o:
                            self.used[side].setdefault(t, []).append((o, x))
        # class -> root members it overrides or is called through
        self.names = ({}, {})
        for side, mdl in ((0, a), (1, b)):
            for (o, k), cs in mdl.mentions.items():
                for c in cs:
                    self.names[side].setdefault(c, []).append((o, mdl.classes[o].members[k]))

    # ---- tokens -------------------------------------------------------------
    def tok(self, side, t):
        m = self.a if side == 0 else self.b
        if t not in m.classes:
            return t
        if side == 0:
            return "#" + t if t in self.cm else "?" + package(t)
        a = self.rcm.get(t)
        return "#" + a if a else "?" + package(t)

    def nd(self, side, desc):
        return DESC_CLASS.sub(lambda g: "L" + self.tok(side, g.group(1)) + ";", desc)

    def sig(self, side, x):
        s = x.kind + self.nd(side, x.desc)
        if x.name.startswith("<") or real_member_name(x.name):
            s += " " + x.name
        return s

    def features(self, side, c):
        f = Counter()
        f["P:" + package(c.name)] += 1
        for p in c.parents:
            f["S:" + self.tok(side, p)] += 1
        for x in c.members.values():
            f[self.sig(side, x)] += 1
        for o, x in self.used[side].get(c.name, ()):
            if not self.tok(side, o).startswith("?"):
                f["U:" + self.tok(side, o) + "." + self.sig(side, x)] += 1
        for o, x in self.names[side].get(c.name, ()):
            if not self.tok(side, o).startswith("?"):
                f["N:" + self.tok(side, o) + "." + self.sig(side, x)] += 1
        if self.code:
            for s in c.strings:
                f["s:" + s] += 1
        return f

    # ---- bookkeeping ----------------------------------------------------------
    def add_class(self, a, b, conf, how):
        if a in self.cm or b in self.rcm:
            return False
        self.cm[a] = (b, conf, how)
        self.rcm[b] = a
        return True

    def add_member(self, ao, ak, bo, bk, conf, how):
        if (ao, ak) in self.mm or (bo, bk) in self.rmm or ak[0] != bk[0]:
            return False
        self.mm[(ao, ak)] = ((bo, bk), conf, how)
        self.rmm[(bo, bk)] = (ao, ak)
        return True

    # ---- passes ---------------------------------------------------------------
    def anchors(self):
        n = 0
        for name in self.a.classes:
            if real_class_name(name) and name in self.b.classes:
                n += self.add_class(name, name, 1.0, "same-name")
        self.log("anchors: %d classes with unobfuscated names" % n)

    def exact_round(self, twins=False):
        """Classes whose features are unique and equal on both sides. With
        twins=True, split groups of identical-feature classes by code instead."""
        fa, fb = defaultdict(list), defaultdict(list)
        for n, c in self.a.classes.items():
            if n not in self.cm:
                fa[hash(frozenset(self.features(0, c).items()))].append(n)
        for n, c in self.b.classes.items():
            if n not in self.rcm:
                fb[hash(frozenset(self.features(1, c).items()))].append(n)
        n = 0
        for h, la in fa.items():
            lb = fb.get(h)
            if lb and len(la) == 1 and len(lb) == 1:
                n += self.add_class(la[0], lb[0], 0.95, "exact")
            elif twins and lb and len(la) * len(lb) <= 64:
                n += self.split_twins(la, lb)
        return n

    def decl_overrides(self, side):
        """class -> {root (owner, key): Member} for the overrides it declares."""
        if not hasattr(self, "_ovd"):
            self._ovd = []
            for mdl in (self.a, self.b):
                d = defaultdict(dict)
                for r, lst in mdl.overrides.items():
                    for o, x in lst:
                        d[o][r] = x
                self._ovd.append(d)
        return self._ovd[side]

    def class_code(self, a, b):
        """Summed code similarity of what two classes implement: own methods of
        the same signature, and overrides of the same matched root member."""
        ca, cb = self.a.classes[a], self.b.classes[b]
        gb = defaultdict(list)
        for y in cb.members.values():
            if y.ninsn:
                gb[self.sig(1, y)].append(y)
        s = 0.0
        for x in ca.members.values():
            ys = gb.get(self.sig(0, x)) if x.ninsn else None
            if ys:
                s += max(self.code_sim(x, y) for y in ys)
        ovb = self.decl_overrides(1).get(b, {})
        for r, x in self.decl_overrides(0).get(a, {}).items():
            p = self.mm.get(r)
            if p and p[0] in ovb:
                s += self.code_sim(x, ovb[p[0]])
        return s

    def split_twins(self, la, lb):
        """Pair up classes that look identical from outside (same features) by
        their code. A pair needs to be the best in its row and column, with a
        margin of 0.1 over every rival on either side."""
        if not self.code:
            return 0
        S = {(x, y): self.class_code(x, y) for x in la for y in lb}
        n = 0
        for x in la:
            s, y = max((S[x, y], y) for y in lb)
            rivals = [S[x, z] for z in lb if z != y] + [S[w, y] for w in la if w != x]
            if s > 0 and s - max(rivals, default=0) >= 0.1:
                n += self.add_class(x, y, 0.8, "twin-code")
        return n

    def member_round(self, final=False):
        n = 0
        for ao, (bo, cconf, _) in list(self.cm.items()):
            ca, cb = self.a.classes[ao], self.b.classes[bo]
            ua = [k for k in ca.members if (ao, k) not in self.mm]
            ub = [k for k in cb.members if (bo, k) not in self.rmm]
            if not ua or not ub:
                continue
            ga, gb = defaultdict(list), defaultdict(list)
            for k in ua:
                ga[self.sig(0, ca.members[k])].append(k)
            for k in ub:
                gb[self.sig(1, cb.members[k])].append(k)
            for s, la in ga.items():
                lb = gb.get(s)
                if not lb:
                    continue
                exact = "?" not in s
                if len(la) == 1 and len(lb) == 1:
                    n += self.add_member(ao, la[0], bo, lb[0], min(cconf, 1.0 if exact else 0.9), "sig")
                    continue
                k = self.by_mentions(ao, la, bo, lb, cconf)
                n += k
                if k:
                    continue
                if self.code:
                    n += self.by_code(ao, la, bo, lb, cconf)
                elif final and len(la) == len(lb):
                    # shortcut: no bytecode on one side -> same-signature twins are a guess
                    for x, y in zip(sorted(la), sorted(lb)):
                        n += self.add_member(ao, x, bo, y, cconf / len(la), "guess")
            if final:
                n += self.loose_members(ao, bo, cconf)
                n += self.kept_names(ao, bo, cconf)
        return n

    def b_desc(self, desc):
        """A descriptor in B's names, or None while a Bitwig class in it is unmatched."""
        bad = []

        def sub(g):
            t = g.group(1)
            if t not in self.a.classes:
                return g.group(0)
            if t not in self.cm:
                bad.append(t)
                return g.group(0)
            return "L" + self.cm[t][0] + ";"
        out = DESC_CLASS.sub(sub, desc)
        return None if bad else out

    def kept_names(self, ao, bo, cconf):
        """A member B does not declare under any Bitwig ancestor: it comes from
        libs/the JDK (an alias row such as Enum.ordinal()), so it keeps its name."""
        chain = [bo] + self.b.ancestors(bo)
        if not any(p not in self.b.classes and p != "java/lang/Object" for c in chain for p in self.b.classes[c].parents):
            return 0  # nothing outside bitwig.jar to inherit from
        n = 0
        for k in self.a.classes[ao].members:
            if (ao, k) in self.mm or k[1].startswith("<"):
                continue
            d = self.b_desc(k[2])
            if d is None:
                continue
            kb = (k[0], k[1], d)
            if self.b.resolve(bo, *kb) is None:
                n += self.add_member(ao, k, bo, kb, cconf * (0.6 if real_member_name(k[1]) else 0.4), "kept-name")
        return n

    def mention_key(self, side, owner, k):
        mdl = self.a if side == 0 else self.b
        return frozenset(self.tok(side, o) for o in mdl.mentions.get((owner, k), ()))

    def by_mentions(self, ao, la, bo, lb, cconf):
        """Split a same-signature group by which classes override / call through it."""
        ga, gb = defaultdict(list), defaultdict(list)
        for k in la:
            ga[self.mention_key(0, ao, k)].append(k)
        for k in lb:
            gb[self.mention_key(1, bo, k)].append(k)
        n = 0
        for s, xa in ga.items():
            xb = gb.get(s)
            if s and xb and len(xa) == 1 and len(xb) == 1 and any(t.startswith("#") for t in s):
                n += self.add_member(ao, xa[0], bo, xb[0], cconf * 0.9, "mentions")
        return n

    def loose_members(self, ao, bo, cconf):
        """Leftovers whose descriptor changed: unique (kind, return, arity)."""
        ca, cb = self.a.classes[ao], self.b.classes[bo]

        def shape(side, k):
            d = k[2]
            if k[0] == "F":
                return ("F", self.nd(side, d))
            return ("M", self.nd(side, d.split(")", 1)[1]), len(arg_types(d)))

        ga, gb = defaultdict(list), defaultdict(list)
        for k in ca.members:
            if (ao, k) not in self.mm and not k[1].startswith("<"):
                ga[shape(0, k)].append(k)
        for k in cb.members:
            if (bo, k) not in self.rmm and not k[1].startswith("<"):
                gb[shape(1, k)].append(k)
        n = 0
        for s, la in ga.items():
            lb = gb.get(s)
            if lb and len(la) == 1 and len(lb) == 1:
                n += self.add_member(ao, la[0], bo, lb[0], cconf * 0.6, "loose")
        return n

    def ref_tok(self, side, kind, ref, op=""):
        """A call/field reference as a side-independent token: the matched member
        when known, else owner token + descriptor."""
        o, n, d = ref
        mdl = self.a if side == 0 else self.b
        r = mdl.resolve(o, kind, n, d) if o in mdl.classes else None
        if r:
            a = r if side == 0 else self.rmm.get(r)
            if a and (side == 1 or a in self.mm):
                return "%s#%s.%s%s" % (op, a[0], a[1][1], a[1][2])
        return "%s%s.%s%s" % (op, self.tok(side, o), n if real_member_name(n) or o not in mdl.classes else "", self.nd(side, d))

    def code_sim(self, x, y):
        sx, sy = set(x.strings), set(y.strings)
        s = len(sx & sy) / len(sx | sy) if (sx or sy) else 0.5
        size = 1 - abs(x.ninsn - y.ninsn) / max(x.ninsn, y.ninsn, 1)
        calls = Counter(self.ref_tok(0, "M", r) for r in x.calls) + Counter(self.ref_tok(0, "F", r[1:], r[0]) for r in x.fields)
        callsb = Counter(self.ref_tok(1, "M", r) for r in y.calls) + Counter(self.ref_tok(1, "F", r[1:], r[0]) for r in y.fields)
        tot = sum((calls | callsb).values())
        c = sum((calls & callsb).values()) / tot if tot else 0.5
        return 0.35 * s + 0.25 * size + 0.3 * c + 0.1 * (x.ops == y.ops)

    def root_sim(self, ao, x, bo, y):
        """Code similarity of two root members; for bodiless (abstract/interface)
        ones, the mean similarity of their overrides in matched classes."""
        xa, xb = self.a.classes[ao].members[x], self.b.classes[bo].members[y]
        if xa.ninsn and xb.ninsn:
            return self.code_sim(xa, xb)
        ovb = dict(self.b.overrides.get((bo, y), ()))
        sims = [self.code_sim(ma, ovb[self.cm[oa][0]]) for oa, ma in self.a.overrides.get((ao, x), ())
                if oa in self.cm and self.cm[oa][0] in ovb]
        return sum(sims) / len(sims) if sims else 0.0

    def by_code(self, ao, la, bo, lb, cconf):
        if len(la) * len(lb) > 400:
            return 0  # shortcut: skip huge same-signature groups (quadratic), rare
        pairs = sorted(((self.root_sim(ao, x, bo, y), x, y) for x in la for y in lb), reverse=True)
        best_a, best_b = defaultdict(list), defaultdict(list)
        for s, x, y in pairs:
            best_a[x].append(s)
            best_b[y].append(s)
        n = 0
        for s, x, y in pairs:
            if (ao, x) in self.mm or (bo, y) in self.rmm:
                continue
            second = max([v for v in best_a[x][1:2]] + [v for v in best_b[y][1:2]] + [0])
            if s < 0.5 or s - second < 0.02:
                continue
            n += self.add_member(ao, x, bo, y, cconf * min(1.0, 0.5 + s - second), "code")
        return n

    def propagate(self):
        votes = defaultdict(Counter)
        mvotes = defaultdict(Counter)
        for (ao, ak), ((bo, bk), conf, _) in self.mm.items():
            ta, tb = desc_types(ak[2]), desc_types(bk[2])
            if len(ta) == len(tb):
                for x, y in zip(ta, tb):
                    if x in self.a.classes and y in self.b.classes and x not in self.cm and y not in self.rcm:
                        votes[x][y] += 1
            if self.code and ak[0] == "M":
                xa, xb = self.a.classes[ao].members[ak], self.b.classes[bo].members[bk]
                if len(xa.types) == len(xb.types):
                    for x, y in zip(xa.types, xb.types):
                        if x in self.a.classes and y in self.b.classes and x not in self.cm and y not in self.rcm:
                            votes[x][y] += 1
                for ra, rb in ((xa.calls, xb.calls), ([f[1:] for f in xa.fields], [f[1:] for f in xb.fields])):
                    if len(ra) != len(rb):
                        continue
                    for (o1, n1, d1), (o2, n2, d2) in zip(ra, rb):
                        if o1 in self.a.classes and o2 in self.b.classes:
                            if o1 not in self.cm and o2 not in self.rcm:
                                votes[o1][o2] += 1
                            k = "M" if ra is xa.calls else "F"
                            r1 = self.a.resolve(o1, k, n1, d1)
                            r2 = self.b.resolve(o2, k, n2, d2)
                            if r1 and r2 and r1 not in self.mm:
                                mvotes[r1][r2] += 1
        # hierarchy: a lone unmatched parent (or child) on both sides of a matched pair
        kids = ({}, {})
        for side, mdl in ((0, self.a), (1, self.b)):
            for n, c in mdl.classes.items():
                for p in c.parents:
                    kids[side].setdefault(p, []).append(n)
        for ao, (bo, _, _) in self.cm.items():
            for rel_a, rel_b in ((self.a.classes[ao].parents, self.b.classes[bo].parents),
                                 (kids[0].get(ao, ()), kids[1].get(bo, ()))):
                ua = [x for x in rel_a if x in self.a.classes and x not in self.cm]
                ub = [y for y in rel_b if y in self.b.classes and y not in self.rcm]
                if len(ua) == 1 and len(ub) == 1:
                    votes[ua[0]][ub[0]] += 1
        back = defaultdict(Counter)
        for x, c in votes.items():
            for y, v in c.items():
                back[y][x] += v
        n = 0
        for x, c in votes.items():
            (y, v), = c.most_common(1)
            tot = sum(c.values())
            if back[y].most_common(1)[0][0] == x and v / tot >= 0.75:
                n += self.add_class(x, y, min(0.9, 0.5 + 0.1 * v) * v / tot, "vote")
        m = 0
        for r1, c in mvotes.items():
            (r2, v), = c.most_common(1)
            if v / sum(c.values()) < 0.75:
                continue
            if self.cm.get(r1[0], (None,))[0] == r2[0]:
                m += self.add_member(r1[0], r1[1], r2[0], r2[1], min(0.95, 0.6 + 0.1 * v), "callvote")
        return n, m

    def similarity_round(self, min_score=0.5, max_df=64):
        fb = {n: self.features(1, c) for n, c in self.b.classes.items() if n not in self.rcm}
        fa = {n: self.features(0, c) for n, c in self.a.classes.items() if n not in self.cm}
        if not fa or not fb:
            return 0
        df = Counter()
        for f in fb.values():
            df.update(f.keys())
        index = defaultdict(list)
        for n, f in fb.items():
            for k in f:
                if df[k] <= max_df:
                    index[k].append(n)
        N = len(fb)

        def idf(k):
            return math.log(1 + N / (1 + df.get(k, 0)))

        def score(f1, f2):
            inter = sum(min(v, f2.get(k, 0)) * idf(k) for k, v in f1.items())
            union = sum(max(v, f2.get(k, 0)) * idf(k) for k, v in (f1 | f2).items())
            return inter / union if union else 0

        best = {}
        cand_of_b = defaultdict(list)
        for a, f in fa.items():
            cands = Counter()
            for k in f:
                for b in index.get(k, ()):
                    cands[b] += 1
            scored = sorted(((score(f, fb[b]), b) for b, _ in cands.most_common(20)), reverse=True)
            if scored:
                best[a] = scored
                for s, b in scored:
                    cand_of_b[b].append((s, a))
        n = 0
        for a, scored in best.items():
            s, b = scored[0]
            second = scored[1][0] if len(scored) > 1 else 0
            rb = max(cand_of_b[b])
            if rb[1] != a or s < min_score:
                continue
            second_b = sorted(cand_of_b[b], reverse=True)[1][0] if len(cand_of_b[b]) > 1 else 0
            margin = s - max(second, second_b)
            if margin < 0.05:
                continue
            n += self.add_class(a, b, min(0.9, s * (0.5 + margin)), "similar")
        return n

    # ---- driver -----------------------------------------------------------------
    def run(self, max_rounds=12):
        self.anchors()
        for r in range(max_rounds):
            e = 0
            while True:
                k = self.exact_round()
                e += k
                if not k:
                    break
            if not e:
                e = self.exact_round(twins=True)
            mem = self.member_round()
            pc, pm = self.propagate()
            s = self.similarity_round() if not (e or pc) else 0
            self.log("round %d: exact %d, members %d, vote classes %d, vote members %d, similar %d -> %d classes, %d members"
                     % (r, e, mem, pc, pm, s, len(self.cm), len(self.mm)))
            if not (e or mem or pc or pm or s):
                break
        self.log("final members: %d" % self.member_round(final=True))
        return self
