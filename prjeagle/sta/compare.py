#!/usr/bin/env python3
"""nextpnr's own setup STA (endpoint dump, env EG4_TMG_EPDUMP=FILE of a nextpnr with the timing core patch) vs the
--tsv of `python -m prjeagle.sta.analyze` of the decoded bitstream it wrote. Per clock: endpoints, failing, worst
slack, Fmax on both sides; per matched endpoint (clock, cell, pin) the slack difference.
Usage: python -m prjeagle.sta.compare NP_EP.tsv STA.tsv [--show N] [--tol PS]
nextpnr clock nets carry the '_pre' suffix (PLL output before the merged GCLK buffer); it is stripped."""
import argparse
import collections


def load(fn, strip):
    r = {}
    for line in open(fn):
        p = line.rstrip("\n").split("\t")
        if len(p) < 7:
            continue
        clk = p[1][:-4] if strip and p[1].endswith("_pre") else p[1]
        k = (clk, p[2], p[3])
        v = (float(p[0]), float(p[4]), float(p[5]), float(p[6]))
        if k not in r or v[0] < r[k][0]:
            r[k] = v
    return r


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("np")
    ap.add_argument("sta")
    ap.add_argument("--show", type=int, default=10)
    ap.add_argument("--tol", type=float, default=1.0, help="ps")
    A = ap.parse_args()
    np_, sd = load(A.np, True), load(A.sta, False)
    clocks = sorted({k[0] for k in sd})
    per = collections.defaultdict(lambda: [0, 0, 0.0])
    worst_diff = []
    allok = True
    for c in clocks:
        a = {k: v for k, v in np_.items() if k[0] == c}
        b = {k: v for k, v in sd.items() if k[0] == c}
        if not a:
            print("%-16s nextpnr: no endpoints" % c)
            allok = False
            continue
        T = None
        wa, wb = min(v[0] for v in a.values()), min(v[0] for v in b.values())
        both = set(a) & set(b)
        eq = sum(1 for k in both if abs(a[k][0] - b[k][0]) * 1000 <= A.tol)
        # Fmax = 1 / (T - worst slack); T from any endpoint: slack + arr - clk + setup
        k0 = next(iter(b))
        T = b[k0][0] + b[k0][1] - b[k0][2] + b[k0][3]
        fa, fb = 1000 / (T - wa), 1000 / (T - wb)
        print("%-16s nextpnr %6d ep %4d fail worst %8.3f Fmax %6.1f | decoded %6d ep %4d fail worst %8.3f Fmax %6.1f | "
              "matched %d, equal (<=%g ps) %d, only-np %d, only-decoded %d" % (
                  c, len(a), sum(1 for v in a.values() if v[0] < 0), wa, fa, len(b), sum(1 for v in b.values() if v[0] < 0),
                  wb, fb, len(both), A.tol, eq, len(set(a) - set(b)), len(set(b) - set(a))))
        allok &= abs(wa - wb) * 1000 <= A.tol
        for k in both:
            d = a[k][0] - b[k][0]
            if abs(d) * 1000 > A.tol:
                worst_diff.append((abs(d), k, a[k], b[k]))
    worst_diff.sort(reverse=True)
    for d, k, x, y in worst_diff[:A.show]:
        print("  diff %7.3f %-16s %-12s %-7s np slack/arr/clk/su %s  decoded %s" % (
            d, k[0], k[1], k[2], "/".join("%.3f" % v for v in x), "/".join("%.3f" % v for v in y)))
    print("RESULT %s: worst slack per clock %s" % ("EQUAL" if allok else "DIFFERENT", "equal" if allok else "differs"))


if __name__ == "__main__":
    main()
