"""Offline tests, no Bitwig jars needed: python3 -m unittest discover -s tests (from tools/automap/)."""
import gzip
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from automap.classfile import read_jar  # noqa: E402
from automap.evaluate import compose, evaluate, read_remap, score_rows  # noqa: E402
from automap.match import Matcher, arg_types  # noqa: E402
from automap.model import Model  # noqa: E402

# A tiny build "A": AA extends AB; AB has two ()V methods only told apart by
# which subclass overrides one of them; AC is a twin-free leaf.
A_ROWS = """H\tAA\tAB
H\tAB\tjava/lang/Object
H\tAC\tjava/lang/Object
H\tcom/x/Named\tjava/lang/Object
F\tAA\tfa\tLAC;\tq\tq\tq
M\tAA\tm1\t()V\tq\tq\tq
M\tAB\tm1\t()V\tq\tq\tq
M\tAB\tm2\t()V\tq\tq\tq
M\tAB\tgo\t(LAC;I)LAA;\tq\tq\tq
M\tAC\tvv\t(Ljava/lang/String;)V\tq\tq\tq
M\tcom/x/Named\tmake\t()LAB;\tq\tq\tq
"""
RENAME_C = {"AA": "ZZ", "AB": "ZY", "AC": "ZX", "com/x/Named": "com/x/Named"}
RENAME_M = {"fa": "gb", "m1": "n1", "m2": "n2", "go": "hh", "vv": "ww", "make": "make"}


def rename_desc(d):
    for a, b in RENAME_C.items():
        d = d.replace("L%s;" % a, "L%s;" % b)
    return d


def write_gz(path, text):
    with gzip.open(path, "wt") as f:
        f.write(text)


class SyntheticTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        b_rows = []
        gt = []
        for line in A_ROWS.splitlines():
            r = line.split("\t")
            if r[0] == "H":
                b_rows.append("H\t%s\t%s" % (RENAME_C[r[1]], RENAME_C.get(r[2], r[2])))
            else:
                t = (r[0], RENAME_C[r[1]], RENAME_M[r[2]], rename_desc(r[3]))
                b_rows.append("\t".join(t + ("q", "q", "q")))
                gt.append("\t".join(r[:4] + list(t[1:])))
        gt += ["C\t%s\t%s" % kv for kv in RENAME_C.items()]
        self.a_path = os.path.join(self.tmp, "a.tsv.gz")
        self.b_path = os.path.join(self.tmp, "b.tsv.gz")
        self.gt_path = os.path.join(self.tmp, "gt.tsv.gz")
        write_gz(self.a_path, A_ROWS)
        write_gz(self.b_path, "\n".join(b_rows) + "\n")
        write_gz(self.gt_path, "\n".join(gt) + "\n")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_roots_fold_overrides(self):
        a = Model.from_remaps([self.a_path], "a")
        self.assertNotIn(("M", "m1", "()V"), a.classes["AA"].members)  # override folded onto AB
        self.assertEqual(a.resolve("AA", "M", "m1", "()V"), ("AB", ("M", "m1", "()V")))
        self.assertEqual(a.mentions[("AB", ("M", "m1", "()V"))], {"AA"})

    def test_match_recovers_everything(self):
        a = Model.from_remaps([self.a_path], "a")
        b = Model.from_remaps([self.b_path], "b")
        m = Matcher(a, b, log=lambda s: None).run()
        cgt, mgt, _ = read_remap(self.gt_path)
        r = evaluate(m, cgt, mgt)
        for kind in ("class", "field", "method"):
            self.assertEqual(r[kind][0.0]["precision"], 1.0, kind)
            self.assertEqual(r[kind][0.0]["recall"], 1.0, kind)
        # m1/m2 share a signature; only the override in AA separates them
        self.assertEqual(m.mm[("AB", ("M", "m1", "()V"))][2], "mentions")

    def test_compose(self):
        a = Model.from_remaps([self.a_path], "a")
        b = Model.from_remaps([self.b_path], "b")
        m = Matcher(a, b, log=lambda s: None).run()
        human = os.path.join(self.tmp, "s__a.tsv.gz")
        write_gz(human, "C\tS1\tAA\nM\tS1\tx\t()LS1;\tAA\tgo\t(LAC;I)LAA;\n")
        rows = compose(human, m)
        self.assertIn((("M", "S1", "x", "()LS1;", "ZZ", "hh", "(LZX;I)LZZ;")), [r for r, _ in rows])
        truth = os.path.join(self.tmp, "s__b.tsv.gz")
        write_gz(truth, "C\tS1\tZZ\nM\tS1\tx\t()LS1;\tZZ\thh\t(LZX;I)LZZ;\n")
        s = score_rows(rows, truth)
        self.assertEqual((s["C"][0.0]["recall"], s["M"][0.0]["recall"]), (1.0, 1.0))

    def test_arg_types(self):
        self.assertEqual(arg_types("(I[[LA;JLjava/lang/String;)V"), ["I", "[[LA;", "J", "Ljava/lang/String;"])


@unittest.skipUnless(shutil.which("javac"), "needs javac")
class ClassfileTest(unittest.TestCase):
    def test_reads_code_refs_in_memory(self):
        tmp = tempfile.mkdtemp()
        try:
            src = os.path.join(tmp, "T.java")
            with open(src, "w") as f:
                f.write("public class T extends Thread implements Runnable {\n"
                        " int f; static String s = \"hello\";\n"
                        " public void run() { f++; switch (f) { case 1: case 9: f = s.length(); } "
                        " Object o = new java.util.ArrayList<String>(); }\n}\n")
            subprocess.run(["javac", "-d", tmp, src], check=True, capture_output=True)
            jar = os.path.join(tmp, "t.jar")
            with zipfile.ZipFile(jar, "w") as z:
                z.write(os.path.join(tmp, "T.class"), "T.class")
            c = read_jar(jar)["T"]
            self.assertEqual(c.super, "java/lang/Thread")
            self.assertEqual(c.interfaces, ["java/lang/Runnable"])
            run = next(m for m in c.methods if m.name == "run")
            self.assertIn(("java/lang/String", "length", "()I"), run.calls)
            self.assertIn("java/util/ArrayList", run.types)
            self.assertIn("hello", c.strings)
        finally:
            shutil.rmtree(tmp)


def build_jar(tmp, name, sources):
    d = os.path.join(tmp, name)
    os.makedirs(d)
    for cls, body in sources.items():
        with open(os.path.join(d, cls + ".java"), "w") as f:
            f.write(body)
    subprocess.run(["javac", "-d", d] + [os.path.join(d, c + ".java") for c in sources], check=True, capture_output=True)
    jar = os.path.join(tmp, name + ".jar")
    with zipfile.ZipFile(jar, "w") as z:
        for c in sources:
            z.write(os.path.join(d, c + ".class"), c + ".class")
    return jar


V1 = {"Qa": "public class Qa { int f; public void a() { b(); } public void b() { f = 1; }"
            " public void c() { f = 2; System.out.println(\"x\"); } public int gone(String s) { return 0; } }",
      "Pa": "public class Pa { public void use(Qa q) { q.a(); q.c(); } }"}


def v2(hooked_calls_inner=True):
    call = "y();" if hooked_calls_inner else "g = 5;"
    return {"Rb": "public class Rb { int g; public void x() { %s } public void y() { g = 1; }"
                  " public void z() { g = 2; System.out.println(\"x\"); } }" % call,
            "Sb": "public class Sb { public void use(Rb r) { r.x(); r.z(); } }"}


@unittest.skipUnless(shutil.which("javac"), "needs javac")
class ModResolverTest(unittest.TestCase):
    """A hook on Qa.a() that replaces its call to Qa.b(): carried over when the body
    still makes that call, flagged (not guessed) when it does not; a removed method is flagged."""

    def resolve(self, hooked_calls_inner):
        from automap.modres import ModResolver
        tmp = tempfile.mkdtemp()
        try:
            a = Model.from_jar(build_jar(tmp, "a", V1), "a")
            b = Model.from_jar(build_jar(tmp, "b", v2(hooked_calls_inner)), "b")
        finally:
            shutil.rmtree(tmp)
        m = Matcher(a, b, log=lambda s: None).run()
        outer, inner, gone = ("M", "Qa", "a", "()V"), ("M", "Qa", "b", "()V"), ("M", "Qa", "gone", "(Ljava/lang/String;)I")
        return ModResolver(m).resolve([outer, inner, gone, ("M", "Qa", "c", "()V")], [(outer, inner)]), outer, inner, gone

    def test_unchanged_hook_is_accepted(self):
        d, outer, inner, gone = self.resolve(True)
        self.assertEqual((d[outer].status, d[outer].pred), ("accept", ("M", "Rb", "x", "()V")))
        self.assertEqual(d[inner].pred, ("M", "Rb", "y", "()V"))
        self.assertEqual(d[("M", "Qa", "c", "()V")].pred, ("M", "Rb", "z", "()V"))
        self.assertEqual(d[gone].status, "flag")
        self.assertIn("removed", d[gone].reason)

    def test_changed_hook_is_flagged(self):
        d, outer, inner, gone = self.resolve(False)
        self.assertEqual(d[outer].status, "flag")


def match_sources(a_src, b_src):
    tmp = tempfile.mkdtemp()
    try:
        a = Model.from_jar(build_jar(tmp, "a", a_src), "a")
        b = Model.from_jar(build_jar(tmp, "b", b_src), "b")
    finally:
        shutil.rmtree(tmp)
    return Matcher(a, b, log=lambda s: None).run()


@unittest.skipUnless(shutil.which("javac"), "needs javac")
class TwinTest(unittest.TestCase):
    """Same-signature members and identical-looking classes, told apart by the
    evidence around them. B renames everything and swaps declaration order."""

    def test_twin_setters_by_field(self):
        from automap.modres import ModResolver
        m = match_sources(
            {"Qa": "public class Qa { int lo; long hi; public void a(double v) { lo = (int) v; }"
                   " public void b(double v) { hi = (long) v; } }"},
            {"Rb": "public class Rb { long gg; int ff; public void y(double v) { gg = (long) v; }"
                   " public void x(double v) { ff = (int) v; } }"})
        r = ModResolver(m)
        xa = m.a.classes["Qa"].members[("M", "a", "(D)V")]
        x = m.b.classes["Rb"].members[("M", "x", "(D)V")]
        y = m.b.classes["Rb"].members[("M", "y", "(D)V")]
        # lo (int) and hi (long) match by type; a writes lo, so it is the method writing ff
        self.assertEqual((r.field_sim(xa, x), r.field_sim(xa, y)), (1.0, 0.0))
        d = r.resolve([("M", "Qa", "a", "(D)V"), ("M", "Qa", "b", "(D)V")])
        self.assertEqual(d[("M", "Qa", "a", "(D)V")].pred, ("M", "Rb", "x", "(D)V"))
        self.assertEqual(d[("M", "Qa", "b", "(D)V")].pred, ("M", "Rb", "y", "(D)V"))

    def test_bodiless_twins_by_call_site(self):
        from automap.modres import ModResolver
        # abstract setters with no body and no override: only the order of the
        # calls in the (matched) caller tells them apart
        m = match_sources(
            {"Qa": "public abstract class Qa { public abstract void a(double v); public abstract void b(double v); }",
             "Pa": "public class Pa { public void use(Qa q) { q.a(1); q.b(2); System.out.println(\"fade\"); } }"},
            {"Rb": "public abstract class Rb { public abstract void y(double v); public abstract void x(double v); }",
             "Sb": "public class Sb { public void use(Rb r) { r.x(1); r.y(2); System.out.println(\"fade\"); } }"})
        r = ModResolver(m)
        ra = ("Qa", ("M", "a", "(D)V"))
        self.assertEqual(r.site_votes(ra, "Rb", "(D)V"), {("M", "x", "(D)V"): 1})
        d = r.resolve([("M", "Qa", "a", "(D)V"), ("M", "Qa", "b", "(D)V")])
        self.assertEqual(d[("M", "Qa", "a", "(D)V")].pred, ("M", "Rb", "x", "(D)V"))
        self.assertEqual(d[("M", "Qa", "b", "(D)V")].pred, ("M", "Rb", "y", "(D)V"))

    def test_identical_lambdas_by_creator(self):
        from automap.modres import ModResolver
        # two byte-identical static methods, used only as method references
        lam = "private static Boolean %s(Integer i) { return i > 1; } "
        m = match_sources(
            {"Qa": "public class Qa { " + lam % "p" + lam % "q" +
                   "public Object one() { System.out.println(\"one\"); return (java.util.function.Function<Integer, Boolean>) Qa::p; }"
                   "public Object two() { System.out.println(\"two\"); return (java.util.function.Function<Integer, Boolean>) Qa::q; } }"},
            {"Rb": "public class Rb { " + lam % "v" + lam % "u" +
                   "public Object two() { System.out.println(\"two\"); return (java.util.function.Function<Integer, Boolean>) Rb::v; }"
                   "public Object one() { System.out.println(\"one\"); return (java.util.function.Function<Integer, Boolean>) Rb::u; } }"})
        one = m.a.classes["Qa"].members[("M", "one", "()Ljava/lang/Object;")]
        self.assertIn(("Qa", "p", "(Ljava/lang/Integer;)Ljava/lang/Boolean;"), one.calls)
        p = ("M", "Qa", "p", "(Ljava/lang/Integer;)Ljava/lang/Boolean;")
        d = ModResolver(m).resolve([p])
        self.assertEqual((d[p].status, d[p].pred[2]), ("accept", "u"))

    def test_twin_classes_by_override_code(self):
        # Ca and Da look the same from outside; only their run() bodies differ
        base = "public abstract class %s { public abstract int run(String s); }"
        kid = "public class %s extends %s { public int run(String s) { return s.%s(); } }"
        m = match_sources(
            {"Ba": base % "Ba", "Ca": kid % ("Ca", "Ba", "length"), "Da": kid % ("Da", "Ba", "hashCode"),
             "Fa": "public class Fa { Ba x() { return new Ca(); } Ba y() { return new Da(); } }"},
            {"Bb": base % "Bb", "Zb": kid % ("Zb", "Bb", "hashCode"), "Yb": kid % ("Yb", "Bb", "length"),
             "Fb": "public class Fb { Bb y() { return new Zb(); } Bb x() { return new Yb(); } }"})
        self.assertEqual(m.cm["Ca"][0], "Yb")
        self.assertEqual(m.cm["Da"][0], "Zb")

    def test_escaped_device_names_are_obfuscated(self):
        from automap.model import real_class_name
        self.assertEqual([real_class_name(n) for n in ("auXX", "cOnn", "a/aUxx", "Conn", "auxiliary", "abcd")],
                         [False, False, False, True, True, True])


if __name__ == "__main__":
    unittest.main()


class DeriveTest(unittest.TestCase):
    """S__P from S__M and the inverse of P__M (reference packs for Windows/Linux)."""

    def test_derive_through_inverse(self):
        from automap.derive import derive_rows, inverse_rows, invert
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        # P (windows) -> M (macos): same code, class pB is called mB on macOS
        write_gz(os.path.join(tmp, "p_m.tsv.gz"), "H\tpA\tpB\nC\tpA\tpA\nC\tpB\tmB\n"
                 "M\tpB\tx\t(LpA;)V\tmB\ty\t(LpA;)V\nM\tpA\tx\t(LpA;)V\tmB\ty\t(LpA;)V\n")
        # S (older build) -> M
        write_gz(os.path.join(tmp, "s_m.tsv.gz"), "H\tsA\tsB\nC\tsA\tpA\nC\tsB\tmB\nC\tsC\tgone\n"
                 "M\tsB\tz\t(LsA;)V\tmB\ty\t(LpA;)V\n")
        icls, imem, ih = invert(os.path.join(tmp, "p_m.tsv.gz"))
        self.assertEqual(icls, {"pA": "pA", "mB": "pB"})
        # the alias row (owner pA) loses to the declaring row (owner pB = inverse of mB)
        self.assertEqual(imem[("mB", "M", "y", "(LpA;)V")], ("pB", "M", "x", "(LpA;)V"))
        self.assertEqual(ih, [("pA", "mB")])
        rows = derive_rows(os.path.join(tmp, "s_m.tsv.gz"), icls, imem)
        self.assertIn(("C", "sB", "pB"), rows)
        self.assertNotIn("sC", [r[1] for r in rows if r[0] == "C"])  # no inverse: left out
        self.assertIn(("M", "sB", "z", "(LsA;)V", "pB", "x", "(LpA;)V"), rows)
        inv = inverse_rows(icls, imem, ih)
        self.assertIn(("M", "mB", "y", "(LpA;)V", "pB", "x", "(LpA;)V"), inv)
        self.assertIn(("H", "pA", "mB"), inv)


class PackWriteTest(unittest.TestCase):
    def test_low_confidence_rows_stay_out_of_the_pack(self):
        from automap.chain import Pack
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        jar = os.path.join(tmp, "bitwig.jar")
        open(jar, "wb").write(b"x")
        rows = {"src-1": [(("C", "Aa", "Bb"), 0.9), (("C", "Cc", "Dd"), 0.2)]}
        Pack.write(os.path.join(tmp, "y-auto1"), "y-auto1", "y", jar, [], rows, 0.5)
        with gzip.open(os.path.join(tmp, "y-auto1", "remap", "src-1__y.tsv.gz"), "rt") as f:
            self.assertEqual(f.read(), "C\tAa\tBb\n")
        with gzip.open(os.path.join(tmp, "y-auto1.confidence.tsv.gz"), "rt") as f:
            self.assertEqual(f.read().splitlines()[1:], ["src-1\t0.900\tyes\tC\tAa\tBb", "src-1\t0.200\tno\tC\tCc\tDd"])


@unittest.skipUnless(shutil.which("javac"), "needs javac")
class KeptNameTest(unittest.TestCase):
    """A mod ref with no row in the source map keeps its name in X. When X declares it
    in bitwig.jar but Y renamed it, it is carried through the match, not flagged."""

    def check(self, name, desc, x=None, y=None, smap="H\tQa\tjava/lang/Object\nC\tQa\tQa\nC\tPa\tPa\n"):
        from automap import chain
        x = x or {"Qa": "public class Qa { int f; public int added(String s) { return s.length() + f; }"
                   " public void a() { f = 1; System.out.println(\"q\"); } }",
             "Pa": "public class Pa { public int use(Qa q) { q.a(); return q.added(\"k\"); } }"}
        y = y or {"Rb": "public class Rb { int g; public int zz(String s) { return s.length() + g; }"
                   " public void b() { g = 1; System.out.println(\"q\"); } }",
             "Sb": "public class Sb { public int use(Rb r) { r.b(); return r.zz(\"k\"); } }"}
        m = match_sources(x, y)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        # source map S__X: classes only, no row for Qa.added (as if the member were newer than the map)
        write_gz(os.path.join(tmp, "s.tsv.gz"), smap)
        mdir = os.path.join(tmp, "mod")
        os.makedirs(mdir)
        mod = {"built_against": {"platform": "src", "bitwig_version": "1", "architecture": "x64"},
               "targets": {"t": {"kind": "method", "owner": "Qa", "name": name, "descriptor": desc}},
               "hooks": [{"target": "t"}]}
        old = chain.find_mods
        chain.find_mods = lambda: {"m": (mdir, mod)}
        try:
            rows = {"src-1": chain.compose(os.path.join(tmp, "s.tsv.gz"), m)}
            out = chain.check_mods(m, "a", "b", {"src-1": os.path.join(tmp, "s.tsv.gz")}, rows, log=lambda s: None)
        finally:
            chain.find_mods = old
        return out[0], rows

    def test_member_missing_from_source_map_is_carried(self):
        out, rows = self.check("added", "(Ljava/lang/String;)I")
        self.assertEqual((out.get("flagged", 0), out["flags"]), (0, []))
        self.assertIn(("M", "Qa", "added", "(Ljava/lang/String;)I", "Rb", "zz", "(Ljava/lang/String;)I"),
                      [r for r, _ in rows["src-1"]])

    def test_member_newer_than_x_is_flagged(self):
        """X doesn't have it at all (obfuscated name, no row): flagged with a reason, no row written."""
        out, rows = self.check("zq", "(I)V")
        self.assertEqual(out.get("flagged", 0), 1)
        self.assertIn("member newer than the source pack", out["flags"][0][1])
        self.assertNotIn("zq", [r[2] for r, _ in rows["src-1"] if r[0] == "M"])

    def test_new_overload_is_taken_by_its_siblings_name(self):
        """X lacks Qa.zq(String); Y's only new (String)V member of the owner carries the overloads' name."""
        x = {"Qa": "public class Qa { int f; public void zq(int i) { f = i * 3; System.out.println(\"q\"); } }",
             "Pa": "public class Pa { public void use(Qa q) { q.zq(2); } }"}
        y = {"Rb": "public class Rb { int g; public void k(int i) { g = i * 3; System.out.println(\"q\"); }"
                   " public void k(String s) { g = s.length(); } public void w(String s) { g = 2; } }",
             "Sb": "public class Sb { public void use(Rb r) { r.k(2); r.k(\"a\"); r.w(\"b\"); } }"}
        smap = "C\tQa\tQa\nC\tPa\tPa\nM\tQa\tzq\t(I)V\tQa\tzq\t(I)V\n"
        out, rows = self.check("zq", "(Ljava/lang/String;)V", x, y, smap)
        self.assertEqual((out.get("flagged", 0), out["flags"]), (0, []))
        self.assertIn(("M", "Qa", "zq", "(Ljava/lang/String;)V", "Rb", "k", "(Ljava/lang/String;)V"),
                      [r for r, _ in rows["src-1"]])


class ValidateModsTest(unittest.TestCase):
    """PR/validate_mods.py: a mod is OK only if every name it uses has a row in the remap."""

    def test_missing_row_fails(self):
        import hashlib
        import json
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        pack = os.path.join(tmp, "pack")
        os.makedirs(os.path.join(pack, "remap"))
        write_gz(os.path.join(pack, "remap", "src-1-x64__dst-1-x64.tsv.gz"), "C\tA\tB\nM\tA\tm\t()V\tB\tn\t()V\n")
        rel = "remap/src-1-x64__dst-1-x64.tsv.gz"
        json.dump({"builds": [{"build_key": "src-1-x64", "bitwig_version": "1", "platform": "src", "architecture": "x64"}]},
                  open(os.path.join(pack, "builds.json"), "w"))
        sha = hashlib.sha256(open(os.path.join(pack, rel), "rb").read()).hexdigest()
        json.dump({"id": "p", "target_build_key": "dst-1-x64", "file_sha256": {rel: sha}}, open(os.path.join(pack, "map.json"), "w"))

        def run(desc):
            mods = os.path.join(tmp, "mods" + desc[-1])
            os.makedirs(os.path.join(mods, "m"))
            json.dump({"mod": {"id": "m"}, "built_against": {"platform": "src", "bitwig_version": "1", "architecture": "x64"},
                       "targets": {"t": {"kind": "method", "owner": "A", "name": "m", "descriptor": desc}},
                       "hooks": [{"target": "t"}]}, open(os.path.join(mods, "m", "mod.json"), "w"))
            return subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "..", "validate_mods.py"), pack, mods],
                                  capture_output=True, text=True).returncode

        self.assertEqual((run("()V"), run("()I")), (0, 1))
