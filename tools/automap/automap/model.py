"""One build's structure, from a bitwig.jar or rebuilt from map-pack rows.

A Model keeps, per class: its parents (superclass + interfaces as one set, the
way H rows give them) and its *root* members: declared members that do not
also appear (same name + descriptor) in a bitwig ancestor. Overrides and the
packs' inherited alias rows are therefore folded onto the ancestor that
introduces the member, identically for jars and for packs.
"""
import gzip
import random
import re

from .classfile import read_jar

DESC_CLASS = re.compile(r"L([^;]+);")


def simple(name):
    return name.rsplit("/", 1)[-1]


def package(name):
    return name.rsplit("/", 1)[0] if "/" in name else ""


def real_class_name(name):
    """True when a class name is not obfuscated (outer simple name > 3 chars).
    The obfuscator escapes Windows device names (aux, con) as case-coded
    4-letter names (auXX, cOnn); those are obfuscated too."""
    s = simple(name).split("$")[0]
    if len(s) == 4 and s[0].islower() and s[:3].lower() in ("aux", "con", "nul", "prn") and s[3].lower() == s[2].lower():
        return False
    return len(s) > 3


def real_member_name(name):
    return len(name) > 3


class Member:
    __slots__ = ("kind", "name", "desc", "strings", "calls", "fields", "types", "ninsn", "ops", "has_code", "access")

    def __init__(self, kind, name, desc, access=None):
        self.kind, self.name, self.desc, self.access = kind, name, desc, access
        self.has_code = False
        self.strings = self.calls = self.fields = self.types = ()
        self.ninsn = self.ops = 0


class Cls:
    __slots__ = ("name", "parents", "members", "strings")

    def __init__(self, name):
        self.name = name
        self.parents = set()
        self.members = {}   # (kind, name, desc) -> Member, root members only
        self.strings = set()


class Model:
    def __init__(self, label):
        self.label = label
        self.classes = {}
        self.has_code = False
        # (root owner, key) -> classes other than the root that name the member:
        # overrides, plus references through a subclass. Packs carry the latter
        # as alias rows (they are exactly the jar's call sites through a
        # non-declaring owner), so jars and packs give the same signal.
        self.mentions = {}
        self.overrides = {}  # (root owner, key) -> [(owner, Member)] declared overrides with their code
        self._anc = {}

    # ---- construction ---------------------------------------------------
    @classmethod
    def from_jar(cls, path, label, code=True):
        m = cls(label)
        m.has_code = code
        raw = read_jar(path, with_code=code)
        decl = {}
        for name, ci in raw.items():
            c = m.classes[name] = Cls(name)
            if ci.super:
                c.parents.add(ci.super)
            c.parents.update(ci.interfaces)
            ms = decl[name] = []
            for fn, fd, fa in ci.fields:
                ms.append(Member("F", fn, fd, fa))
            for mi in ci.methods:
                x = Member("M", mi.name, mi.desc, mi.access)
                if code:
                    x.has_code = True
                    x.strings, x.calls, x.fields, x.types = mi.strings, mi.calls, mi.fields, mi.types
                    x.ninsn, x.ops = mi.ninsn, mi.ops
                    c.strings.update(mi.strings)
                ms.append(x)
        m._set_roots(decl)
        if code:
            for ci in raw.values():
                for mi in ci.methods:
                    for o, n, d in mi.calls:
                        m._mention(o, ("M", n, d))
                    for _, o, n, d in mi.fields:
                        m._mention(o, ("F", n, d))
        return m

    def _mention(self, owner, key):
        if owner in self.classes and key not in self.classes[owner].members:
            r = self.resolve(owner, *key)
            if r:
                self.mentions.setdefault(r, set()).add(owner)

    @classmethod
    def from_remaps(cls, paths, label):
        """Rebuild a source build from the source columns of its remap files."""
        m = cls(label)
        decl = {}
        for p in paths:
            with gzip.open(p, "rt", encoding="utf-8") as f:
                for line in f:
                    r = line.rstrip("\n").split("\t")
                    k = r[0]
                    if k == "H":
                        m._cls(r[1]).parents.add(r[2])
                    elif k == "C":
                        m._cls(r[1])
                    elif k in ("F", "M"):
                        m._cls(r[1])
                        decl.setdefault(r[1], {})[(k, r[2], r[3])] = None
        m._set_roots({o: [Member(*key) for key in ks] for o, ks in decl.items()})
        return m

    def _cls(self, name):
        c = self.classes.get(name)
        if c is None:
            c = self.classes[name] = Cls(name)
        return c

    def ancestors(self, name):
        if name in self._anc:
            return self._anc[name]
        # sorted: set order changes with the hash seed, and resolve() returns the first hit
        seen, todo = [], sorted(self.classes[name].parents, reverse=True) if name in self.classes else []
        s = set()
        while todo:
            p = todo.pop()
            if p in s or p not in self.classes:
                continue
            s.add(p)
            seen.append(p)
            todo.extend(sorted(self.classes[p].parents, reverse=True))
        self._anc[name] = seen
        return seen

    def _set_roots(self, decl):
        keys = {o: {(x.kind, x.name, x.desc) for x in ms} for o, ms in decl.items()}
        for o, ms in decl.items():
            anc_keys = set()
            for a in self.ancestors(o):
                anc_keys |= keys.get(a, set())
            c = self.classes[o]
            for x in ms:
                k = (x.kind, x.name, x.desc)
                if k not in anc_keys:
                    c.members[k] = x
        for o, ms in decl.items():
            for x in ms:
                k = (x.kind, x.name, x.desc)
                self._mention(o, k)
                if x.has_code and k not in self.classes[o].members:
                    r = self.resolve(o, *k)
                    if r:
                        self.overrides.setdefault(r, []).append((o, x))

    # ---- lookups --------------------------------------------------------
    def resolve(self, owner, kind, name, desc):
        """(root owner, key) that a reference through `owner` lands on, or None."""
        k = (kind, name, desc)
        for o in [owner] + self.ancestors(owner) if owner in self.classes else []:
            if k in self.classes[o].members:
                return o, k
        return None

    def resolve_all(self, owner, kind, name, desc):
        """Every root a reference through `owner` can land on (diamonds: class + interface)."""
        k = (kind, name, desc)
        if owner not in self.classes:
            return []
        return [(o, k) for o in [owner] + self.ancestors(owner) if k in self.classes[o].members]

    def n_members(self):
        return sum(len(c.members) for c in self.classes.values())

    # ---- self-test helper -----------------------------------------------
    def scrambled(self, seed=1):
        """Copy with every obfuscated class and member name replaced by a fresh
        random one (consistently, incl. code references). Returns (model, truth)
        where truth maps original (class or member key) -> scrambled."""
        rnd = random.Random(seed)
        alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        used = set()

        def fresh():
            while True:
                s = "".join(rnd.choice(alphabet) for _ in range(3))
                if s not in used:
                    used.add(s)
                    return s

        cmap = {}
        for n in self.classes:
            if not real_class_name(n):
                p = package(n)
                cmap[n] = (p + "/" if p else "") + fresh()
        mnames = {}

        def mn(name):
            if name.startswith("<") or real_member_name(name):
                return name
            if name not in mnames:
                mnames[name] = fresh()
            return mnames[name]

        def cn(name):
            return cmap.get(name, name)

        def dn(desc):
            return DESC_CLASS.sub(lambda g: "L" + cn(g.group(1)) + ";", desc)

        out = Model(self.label + "-scrambled")
        out.has_code = self.has_code
        truth_c, truth_m = {}, {}
        items = list(self.classes.items())
        rnd.shuffle(items)
        for n, c in items:
            nc = out.classes[cn(n)] = Cls(cn(n))
            truth_c[n] = nc.name
            nc.parents = {cn(p) for p in c.parents}
            nc.strings = c.strings
            for k, x in c.members.items():
                y = self._scramble_member(x, cn, mn, dn)
                nk = (y.kind, y.name, y.desc)
                nc.members[nk] = y
                truth_m[(n,) + k] = (nc.name,) + nk
        for (o, k), v in self.overrides.items():
            out.overrides[(cn(o), (k[0], mn(k[1]), dn(k[2])))] = [(cn(x), self._scramble_member(y, cn, mn, dn)) for x, y in v]
        for (o, k), v in self.mentions.items():
            out.mentions[(cn(o), (k[0], mn(k[1]), dn(k[2])))] = {cn(x) for x in v}
        return out, truth_c, truth_m

    @staticmethod
    def _scramble_member(x, cn, mn, dn):
        y = Member(x.kind, mn(x.name), dn(x.desc), x.access)
        if x.has_code:
            y.has_code = True
            y.strings, y.ninsn, y.ops = x.strings, x.ninsn, x.ops
            y.calls = [(cn(o), mn(a), dn(d)) for o, a, d in x.calls]
            y.fields = [(op, cn(o), mn(a), dn(d)) for op, o, a, d in x.fields]
            y.types = [cn(t) if t else t for t in x.types]
        return y
