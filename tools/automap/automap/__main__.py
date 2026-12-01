"""automap command line.

  python3 -m automap self  --jar bitwig.jar --out results/self
  python3 -m automap cross --a macos-6.1.4 --b-jar bitwig.jar --gt <A__B remap> --out results/x
        [--compose <S__A human remap> --compose-gt <S__B remap>] [--mods]

A side / B side: --a-jar/--b-jar for a bitwig.jar, or --a/--b <build key> to
rebuild the build from the source columns of every installed remap named
<key>__*.tsv.gz, except remaps into --exclude keys (default: the other side's
build, so the ground truth never feeds the model).
"""
import argparse
import glob
import json
import os
import sys
import time

from .evaluate import compose, evaluate, read_remap, score_rows, write_remap
from .match import Matcher
from .model import Model

BML = os.environ.get("BML_INSTALL", ".")  # an unpacked BML install: its maps/ and mods/ are the defaults


def pack_model(key, exclude, maps_dir):
    paths = sorted(p for p in glob.glob(os.path.join(maps_dir, "*", "remap", key + "__*.tsv.gz"))
                   if os.path.basename(p)[:-7].split("__")[1] not in exclude)
    if not paths:
        sys.exit("no remap files for source build " + key)
    m = Model.from_remaps(paths, key)
    m.sources = [os.path.basename(p) for p in paths]
    return m


def build_key_of_jar(path, maps_dir):
    import hashlib
    h = hashlib.sha256(open(path, "rb").read()).hexdigest()
    for p in glob.glob(os.path.join(maps_dir, "*", "builds.json")):
        for b in json.load(open(p))["builds"]:
            if b["bitwig_jar_sha256"] == h:
                return b["build_key"]
    return "jar-" + h[:12]


def write_predictions(m, path):
    import gzip
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write("# kind\ta\tb\tconfidence\thow\n")
        for x, (y, c, how) in sorted(m.cm.items()):
            f.write("C\t%s\t%s\t%.3f\t%s\n" % (x, y, c, how))
        for (o, k), ((bo, bk), c, how) in sorted(m.mm.items()):
            f.write("%s\t%s.%s%s\t%s.%s%s\t%.3f\t%s\n" % (k[0], o, k[1], k[2], bo, bk[1], bk[2], c, how))


def main(argv=None):
    if os.environ.get("PYTHONHASHSEED") != "0":  # set iteration order decides ties; keep runs reproducible
        os.environ["PYTHONHASHSEED"] = "0"
        os.execv(sys.executable, [sys.executable, "-m", "automap"] + (sys.argv[1:] if argv is None else argv))
    ap = argparse.ArgumentParser(prog="automap")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("self")
    s.add_argument("--jar", required=True)
    s.add_argument("--no-code", action="store_true", help="structure only (what a map pack gives)")
    c = sub.add_parser("cross")
    for side in ("a", "b"):
        c.add_argument("--" + side, help="build key rebuilt from installed remaps")
        c.add_argument("--%s-jar" % side)
    c.add_argument("--exclude", nargs="*")
    c.add_argument("--gt", help="remap A__B used only for scoring")
    c.add_argument("--compose")
    c.add_argument("--compose-gt")
    c.add_argument("--min-conf", type=float, default=0.5, help="rows written to the composed remap")
    c.add_argument("--mods", action="store_true", help="mod-centric coverage for mods built against A")
    ch = sub.add_parser("chain", help="carry map packs along builds and check installed mods")
    ch.add_argument("--build", nargs=2, action="append", metavar=("KEY", "JAR"), required=True,
                    help="in order; the first must have an official pack")
    ch.add_argument("--branch", nargs="+", action="append", default=[], metavar="KEY",
                    help="extra chain from the official pack of the first KEY through the next KEYs")
    ch.add_argument("--official", nargs="*", default=[], metavar="DIR",
                    help="more reference packs (e.g. automap.derive output), used as starts and for scoring")
    for p in (s, c, ch):
        p.add_argument("--out", required=True)
        p.add_argument("--maps", default=os.path.join(BML, "maps"), help="folder of unpacked map packs")
        p.add_argument("--mods-dir", action="append", help="folder whose sub-folders are mods (repeatable)")
    args = ap.parse_args(argv)
    if args.mods_dir:
        from . import mods
        mods.MOD_DIRS[:] = args.mods_dir
    os.makedirs(args.out, exist_ok=True)
    logf = open(os.path.join(args.out, "log.txt"), "w")

    def log(msg):
        print(msg)
        logf.write(msg + "\n")
        logf.flush()

    t0 = time.time()
    if args.cmd == "chain":
        from .chain import run
        official = {}
        for p in glob.glob(os.path.join(args.maps, "*", "map.json")) + [os.path.join(d, "map.json") for d in args.official]:
            official[json.load(open(p))["target_build_key"]] = os.path.dirname(p)
        keys = [k for k, _ in args.build]
        branches = [("from-" + br[0] + ("-direct" if len(br) == 2 and keys.index(br[1]) - keys.index(br[0]) > 1 else ""),
                     official[br[0]], br) for br in args.branch]
        run(args.build, official[keys[0]], args.out, official, branches, log)
        log("done in %.0fs" % (time.time() - t0))
        return
    report = {"cmd": " ".join(sys.argv[1:] if argv is None else argv)}
    if args.cmd == "self":
        a = Model.from_jar(args.jar, "jar", code=not args.no_code)
        b, tc, tm = a.scrambled()
        log("A: %d classes, %d root members; B is A with obfuscated names scrambled" % (len(a.classes), a.n_members()))
        m = Matcher(a, b, log).run()
        cgt = tc
        mgt = {k: (v[0],) + v[1:] for k, v in tm.items()}
    else:
        keys = {}
        for side in ("a", "b"):
            jar = getattr(args, side + "_jar")
            keys[side] = getattr(args, side) or build_key_of_jar(jar, args.maps)
        models = {}
        for side, other in (("a", "b"), ("b", "a")):
            jar = getattr(args, side + "_jar")
            if jar:
                models[side] = Model.from_jar(jar, keys[side])
            else:
                excl = set(args.exclude) if args.exclude is not None else {keys[other]}
                models[side] = pack_model(keys[side], excl, args.maps)
                report[side + "_sources"] = models[side].sources
            log("%s = %s: %d classes, %d root members (%s)" % (side.upper(), keys[side], len(models[side].classes),
                models[side].n_members(), "jar" if jar else "rebuilt from remaps"))
        m = Matcher(models["a"], models["b"], log).run()
        cgt, mgt = ({}, {})
        if args.gt:
            cgt, mgt, _ = read_remap(args.gt)
        report["keys"] = keys
    log("matched %d classes, %d members in %.0fs" % (len(m.cm), len(m.mm), time.time() - t0))
    write_predictions(m, os.path.join(args.out, "predictions.tsv.gz"))
    if cgt:
        report["eval"] = evaluate(m, cgt, mgt)
        for kind in ("class", "field", "method"):
            for th, v in report["eval"][kind].items():
                log("%-6s conf>=%.1f  P %.4f  R %.4f  (tp %d fp %d [%d where official map has no row] truth %d; P vs rows %.4f)"
                    % (kind, th, v["precision"], v["recall"], v["tp"], v["fp"], v["extra"], v["truth"], v["precision_vs_rows"]))
    if args.cmd == "cross" and args.compose:
        rows = compose(args.compose, m)
        out = os.path.join(args.out, os.path.basename(args.compose).split("__")[0] + "__" + keys["b"] + ".auto.tsv.gz")
        write_remap(rows, out, min_conf=args.min_conf)
        write_remap(rows, out.replace(".auto.", ".all."))
        log("composed remap: %s (%d rows, %d with confidence >= %.2f; all rows in .all.)"
            % (out, len(rows), sum(1 for _, c in rows if c >= args.min_conf), args.min_conf))
        if args.compose_gt:
            report["compose"] = score_rows(rows, args.compose_gt)
            for kind, d in report["compose"].items():
                for th, v in d.items():
                    log("compose %s conf>=%.1f  P %.4f  R %.4f" % (kind, th, v["precision"], v["recall"]))
    if args.cmd == "cross" and args.mods:
        from .mods import coverage
        report["mods"] = coverage(m, keys["a"], mgt, cgt, log, os.path.join(args.out, "mod-refs.tsv"))
    json.dump(report, open(os.path.join(args.out, "report.json"), "w"), indent=1, default=str)
    log("done in %.0fs" % (time.time() - t0))


if __name__ == "__main__":
    main()
