"""Markdown tables from chain-report.json files: python3 -m automap.summary results/chain-*/chain-report.json"""
import json
import sys
from collections import Counter

from .chain import reason_kind


def mod_cols(mods):
    refs = sum(r.get("accepted", 0) + r.get("flagged", 0) for r in mods)
    acc = sum(r.get("accepted", 0) for r in mods)
    wrong = sum(r.get("wrong", 0) for r in mods)
    scored = any("ok" in r or "wrong" in r for r in mods)
    auto = sum(1 for r in mods if r.get("flagged", 0) == 0 and r.get("wrong", 0) == 0)
    flags = "%d" % (refs - acc)
    if scored:
        flags += " (%d real, %d false)" % (sum(r.get("true_flag", 0) for r in mods), sum(r.get("false_flag", 0) for r in mods))
    return "%.1f%% of %d | %s | %s | %d/%d" % (100 * acc / max(refs, 1), refs, flags, wrong if scored else "–", auto, len(mods))


def short(step):
    """macos-6.1->macos-6.1.1 -> 6.1->6.1.1; keeps the platform when it changes or isn't macOS."""
    x, y = step.split("->")
    if x.split("-")[0] == y.split("-")[0]:
        p = x.split("-")[0]
        x, y = x.split("-", 1)[1], y.split("-", 1)[1]
        return "%s->%s" % (x, y) if p == "macos" else "%s %s->%s" % (p, x, y)
    return step


def main(paths):
    steps = []
    for p in paths:
        steps += json.load(open(p))
    print("| Chain | Step | Classes matched | Whole map vs official (C / F / M, P/R at ≥0.5; P over rows the official map has) | Mods: accepted | flagged | wrong | 100% auto |")
    print("|---|---|---|---|---|---|---|---|")
    for s in steps:
        sc = s.get("score") or {}
        x, y = s["step"].split("->")
        pref = [x] if x.split("-")[0] != y.split("-")[0] else []  # cross-platform step: score the direct pair
        src = next((k for k in pref + ["macos-6.1.4", "macos-6.1.3", "windows-6.1.4", "windows-6.1.3", "linux-6.1.4", "linux-6.1.3"] if k in sc), None)
        whole = " / ".join("%.4f/%.4f" % (sc[src][k].get("precision_vs_rows", sc[src][k]["precision"]), sc[src][k]["recall"]) for k in "CFM") + " (%s)" % src if src else "no official map"
        print("| %s | %s | %.1f%% | %s | %s |" % (s["chain"], short(s["step"]), 100 * s["classes"] / s.get("classes_a", s["classes"]),
              whole, mod_cols(s["mods"]) if s["mods"] else "– | – | – | –"))
    print()
    print("Flagged refs by reason (all mods):")
    print()
    for s in steps:
        flags = [(r["mod"], ref, why) for r in s["mods"] for ref, why in r["flags"]]
        if not flags:
            continue
        kinds = Counter(reason_kind(w) for _, _, w in flags)
        print("- %s %s: %s" % (s["chain"], short(s["step"]), ", ".join("%s %d" % kv for kv in kinds.most_common())))
        for mod, ref, why in flags[:30]:
            print("  - `%s` %s: %s" % (mod, ref, why))


if __name__ == "__main__":
    main(sys.argv[1:])
