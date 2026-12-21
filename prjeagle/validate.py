#!/usr/bin/env python3
"""Check the TimingLib delay model (timing.py) against TD's own SDF of a routed design.

Usage: python -m prjeagle.validate DB_DIR DESIGN.pnl DESIGN.sdf [--report out.txt] [--timing td_timing.txt] [--dump sinks.tsv]

DESIGN.pnl  TD physical netlist (instances with location, nets with `route { a.b, ... }` arcs)
DESIGN.sdf  TD SDF of the same netlist (`write_verilog -back -sdf`, see run_sdf.tcl), 1 ps
--timing    TD timing report (report_timing) of the same design: the reported paths are recomputed from
            the model (net = predicted PORT of that sink, cell = TimingLib arc of the SDF IOPATH) and
            compared line by line

Per sink pin: route path driver -> sink from the PNL arcs (span taps joined to nodes with the
netlist.py rule), every hop classified by timing.pip_class / is_md, fanout = used pips leaving the
hop's source node, sum per timing.path_delay; compared with the SDF PORT (min and max).
"""
import argparse
import collections
import json
import os
import re
import sys

from . import timing as T  # noqa: E402
from . import netlist as NL  # noqa: E402

WR = re.compile(r"^x(\d+)y(\d+)_(.*)$")
SINK_RE = re.compile(r"^x(\d+)y(\d+)_([a-z]+(?:32k)?)(\d*)_(\w+?)(\d*)$")  # x9y10_slice2_b0, x8y0_emb32k0_dia8, x40y0_pll_di7


def node(w):
    m = WR.match(w)
    if not m:
        return ("chip", w)
    return NL.rnode(int(m.group(1)), int(m.group(2)), m.group(3))


def pip_x(d):
    """Tile of the pip that drives PNL destination name d (TD names a span by the tap it is used from)."""
    m = WR.match(d)
    x, y, w = int(m.group(1)), int(m.group(2)), m.group(3)
    if T.SPAN_RE.match(w):
        return T.span_beg(x, y, w)[0]
    return x


def hop(lib, s, d, fanout):
    ms, md_ = WR.match(s), WR.match(d)
    sw = ms.group(3) if ms else s
    dw = md_.group(3) if md_ else d
    md = False
    sm = T.SPAN_RE.match(sw)
    if sm and sm.group(1) in "ew" and ms and md_:
        bx, by, dd = T.span_beg(int(ms.group(1)), int(ms.group(2)), sw)
        md = T.is_md(pip_x(d), bx, sm.group(1))
    c = T.pip_class(sw, dw, md)
    if c is not None and md and c not in lib["wire"]:
        c = c[:-3]                                    # no _md variant for this class (never happens on data)
    return c


def read_pnl(path):
    t = open(path).read()
    loc = {}
    for n, mdl, l in re.findall(r'instance "([^"]+)"\s*\{\s*model (\w+);(?:(?!instance ").)*?location (\w+);', t, re.S):
        loc[n] = (mdl, l)
    i = t.index('\tnet "')
    nets = re.findall(r'\tnet "([^"]+)"\s*\{\s*pin\s*\{(.*?)\}\s*(?:route\s*\{(.*?)\})?\s*\}', t[i:], re.S)
    return loc, nets


def read_sdf(path):
    sdf = open(path).read()
    port, iop, chk, ctype = {}, {}, {}, {}
    for m in re.finditer(r'\(CELL\s*\(CELLTYPE "(\w+)"\)\s*\(INSTANCE (\S+?)\)(.*?)\n  \)', sdf, re.S):
        ty, inst, body = m.group(1), m.group(2).replace("\\", ""), m.group(3)
        ctype[inst] = ty
        for p, v in re.findall(r"\(PORT (\S+) \(([-\d:]+)\)\)", body):
            port[(inst, p)] = tuple(int(x) for x in v.split(":"))
        for i_, o, v in re.findall(r"\(IOPATH (?:\((?:posedge|negedge) )?(\S+?)\)? (\S+) \(([-\d:]+)\)", body):
            iop[(inst, i_, o)] = tuple(int(x) for x in v.split(":"))
        for k, p, e, c, v in re.findall(r"\((SETUP|HOLD|RECOVERY|REMOVAL) (\S+) \((posedge|negedge) (\S+)\) \(([-\d:]+)\)\)", body):
            chk[(inst, k, p, e, c)] = tuple(int(x) for x in v.split(":"))
    return ctype, port, iop, chk


def sinks(lib, loc, nets, port):
    """Yield dicts per routed sink pin."""
    byloc = {l: n for n, (m, l) in loc.items()}
    for name, pins, route in nets:
        if not route:
            continue
        arcs = [a.split(".", 1) for a in re.findall(r"(\S+?),", route) if "." in a]
        par, ch = {}, collections.Counter()
        for s, d in arcs:
            ns, nd = node(s), node(d)
            par[nd] = (ns, s, d)
            ch[ns] += 1
        nf = len(re.findall(r'"([^"]+)", (\w+);', pins)) - 1
        for nd, (ns, s, d) in par.items():
            if ch[nd]:
                continue
            m = SINK_RE.match(d)
            inst = pin = None
            if m:
                x, y, kind, k, p, idx = m.groups()
                inst = byloc.get("x%sy%s_%s" % (x, y, k or "0"))
                pin = p + ("[%s]" % idx if idx != "" else "")
            r = {"net": name, "sink": d, "inst": inst, "pin": pin, "net_fanout": nf, "hops": []}
            w = nd
            path = []
            while w in par:
                ns_, s_, d_ = par[w]
                path.append((s_, d_, ch[ns_]))
                w = ns_
            path.reverse()
            for s_, d_, fo in path:
                c = hop(lib, s_, d_, fo)
                r["hops"].append((s_, d_, fo, c))
            r["sdf"] = port.get((inst, pin)) if inst else None
            yield r


def predict(lib, r):
    hs = []
    unknown = []
    for s, d, fo, c in r["hops"]:
        if c is None:
            continue
        if c not in lib["gclk"] and c not in lib["wire"]:
            unknown.append(c)
            continue
        hs.append(T.wire_delay(lib, c, fo))
    sums = tuple(sum(h[k] for h in hs) for k in range(4))       # rise_min, rise_max, fall_min, fall_max
    return T.path_delay(hs), unknown, sums


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("db", help="chip database directory (timing/timinglib.json)")
    ap.add_argument("pnl")
    ap.add_argument("sdf")
    ap.add_argument("--report", default=None)
    ap.add_argument("--timing", default=None)
    ap.add_argument("--dump", default=None)
    ap.add_argument("--nextpnr", default=None, help="delays.json: also score the single-value approximations")
    a = ap.parse_args(argv)
    lib = T.load(a.db)
    out = []

    def say(s=""):
        out.append(s)
        print(s)

    loc, nets = read_pnl(a.pnl)
    ctype, port, iop, chk = read_sdf(a.sdf)
    say("design: %s  (%d instances, %d nets; SDF: %d PORT, %d IOPATH, %d checks)" %
        (a.pnl, len(loc), len(nets), len(port), len(iop), len(chk)))
    stat = collections.defaultdict(lambda: [0, 0, 0])     # bucket -> [n, exact max, exact min]
    excl = collections.Counter()
    err = collections.defaultdict(list)
    dump = open(a.dump, "w") if a.dump else None
    pred_port = {}
    nx = json.load(open(a.nextpnr)) if a.nextpnr else None
    approx = collections.defaultdict(list)
    for r in sinks(lib, loc, nets, port):
        if r["inst"] is None:
            excl["sink is not an SDF instance pin (%s)" % re.sub(r"\d+", "#", WR.match(r["sink"]).group(3))] += 1
            continue
        if r["sdf"] is None and r["hops"] and T.wire_kind(WR.match(r["hops"][0][0]).group(3)) == "gnd":
            excl["constant net (driven by gnd), no SDF PORT"] += 1
            continue
        if r["sdf"] is None:
            excl["no SDF PORT (%s, pin %s)" % (ctype.get(r["inst"], "?"), re.sub(r"\[\d+\]", "", r["pin"]))] += 1
            continue
        (pmin, ptyp, pmax), unk, sums = predict(lib, r)
        if unk:
            excl["unmodelled hop %s" % unk[0]] += 1
            continue
        av = approx_delays(nx, r["hops"]) if nx else {}
        for mode, v in av.items():
            approx[mode].append((v - r["sdf"][2], r["sdf"][2]))
        m = SINK_RE.match(r["sink"])
        if m and m.group(3) == "slice":
            pred_port[("x%sy%s_s%s" % m.group(1, 2, 4), r["pin"])] = sums + tuple(av[k] for k in sorted(av))
        clk = any(c and c in lib["gclk"] for _, _, _, c in r["hops"])
        b = "clock tree" if clk else ("fanout %d" % r["net_fanout"] if r["net_fanout"] <= 12 else "fanout >12")
        for bb in (b, "ALL"):
            st = stat[bb]
            st[0] += 1
            st[1] += pmax == r["sdf"][2]
            st[2] += pmin == r["sdf"][0]
        err[b].append(pmax - r["sdf"][2])
        if dump:
            dump.write("%s\t%s\t%d\t%d\t%d\t%d\t%s\n" % (r["inst"], r["pin"], r["sdf"][0], r["sdf"][2], pmin, pmax,
                       " ".join("%s/%d" % (c, fo) for _, _, fo, c in r["hops"] if c)))
    say("\nrouting delay per sink pin, model vs SDF PORT (exact = 0 ps difference):")
    say("%-12s %8s %10s %10s %10s" % ("bucket", "sinks", "max exact", "min exact", "max |err|"))
    order = sorted((k for k in stat if k != "ALL"), key=lambda k: (k == "clock tree", k == "fanout >12",
                                                                   int(k.split()[1]) if k.split()[-1].isdigit() else 0))
    for k in order + ["ALL"]:
        n, ex, exm = stat[k]
        e = [abs(v) for v in err[k]] if k != "ALL" else [abs(v) for vs in err.values() for v in vs]
        say("%-12s %8d %9.3f%% %9.3f%% %10d" % (k, n, 100.0 * ex / n, 100.0 * exm / n, max(e) if e else 0))
    if nx:
        say("\nsingle-value approximations for nextpnr (delays.json) vs SDF PORT max, all compared sinks:")
        say("  %-44s %8s %8s %8s %8s %9s" % ("mode", "mean", "mean|e|", "p95|e|", "max|e|", "mean rel"))
        for mode, ev in approx.items():
            e = sorted(abs(x) for x, _ in ev)
            say("  %-44s %8.1f %8.1f %8.1f %8.0f %8.2f%%" % (mode, sum(x for x, _ in ev) / len(ev), sum(e) / len(e),
                e[int(0.95 * len(e))], e[-1], 100.0 * sum(abs(x) / max(v, 1) for x, v in ev) / len(ev)))
    say("\nexcluded sinks (not compared):")
    for k, v in excl.most_common():
        say("  %6d  %s" % (v, k))

    # ---- cell arcs: SDF IOPATH / TIMINGCHECK values per cell type (constant per arc in TD)
    say("\ncell arcs in the SDF (value -> count), for the cell-timing part of the model:")
    agg = collections.defaultdict(collections.Counter)
    for (inst, i_, o), v in iop.items():
        agg[(ctype[inst], "IOPATH", re.sub(r"\[\d+\]", "[*]", i_), re.sub(r"\[\d+\]", "[*]", o))][v] += 1
    for (inst, k, p, e, c), v in chk.items():
        agg[(ctype[inst], k, re.sub(r"\[\d+\]", "[*]", p), e + " " + c)][v] += 1
    for k in sorted(agg):
        if k[0] in ("EG_PHY_MSLICE", "EG_PHY_LSLICE", "EG_PHY_PAD", "EG_PHY_BRAM", "EG_PHY_BRAM32K", "EG_PHY_MULT18",
                    "EG_PHY_FIFO"):
            say("  %-15s %-6s %-10s %-14s %s" % (k[0][7:], k[1], k[2], k[3],
                                                ", ".join("%s:%s x%d" % (v[0], v[2], n) for v, n in agg[k].most_common(4))))

    # ---- the cell part of the model vs the SDF (most common value of each arc)
    say("\ncell model (TimingLib arcs, delays.json composition) vs the most common SDF value:")
    ar = lambda n: T.cell_arc(lib, n)                                          # noqa: E731
    exp = {}
    for i, p_ in enumerate("abcd"):
        exp[("EG_PHY_MSLICE", "IOPATH", "%s[*]" % p_, "f[*]")] = ar("lutdelay:mslice_lut4:mslice_lut4:%s:f" % p_)
        exp[("EG_PHY_LSLICE", "IOPATH", "%s[*]" % p_, "f[*]")] = ar("lutdelay:lslice_lut5:lslice_lut5:%s:f" % p_)
    for ty in ("EG_PHY_MSLICE", "EG_PHY_LSLICE"):
        exp[(ty, "IOPATH", "clk", "q[*]")] = ar("sliceseq:tarc_input2q:slice_dff:clk:q")
        su, ho = ar("sliceseq:tarc_setup:slice_dff:d:clk")[1], ar("sliceseq:tarc_hold:slice_dff:d:clk")[1]
        dmi = ar("lutdelay:dmux:dmux:mi:d")
        exp[(ty, "SETUP", "mi[*]", "posedge clk")] = (dmi[1] + su, dmi[1] + su)
        exp[(ty, "HOLD", "mi[*]", "posedge clk")] = (ho - dmi[0], ho - dmi[0])
        cb = ar("cfgmux:pfb_ce:cfgmux_ce:isb:ce:buf")
        exp[(ty, "SETUP", "ce", "posedge clk")] = (cb[1] + su, cb[1] + su)
        exp[(ty, "HOLD", "ce", "posedge clk")] = (ho - cb[0], ho - cb[0])
        sb = ar("cfgmux:pfb_sr:cfgmux_sr:isb:sr:buf")
        ss, sh = ar("sliceseq:tarc_setup:slice_dff:sr:clk")[1], ar("sliceseq:tarc_hold:slice_dff:sr:clk")[1]
        exp[(ty, "SETUP", "sr", "posedge clk")] = (sb[1] + ss, sb[1] + ss)
        exp[(ty, "HOLD", "sr", "posedge clk")] = (sh - sb[0], sh - sb[0])
    lut_m = ar("lutdelay:mslice_lut4:mslice_lut4:a:f")
    df = ar("lutdelay:dmux:dmux:f:d")
    exp[("EG_PHY_MSLICE", "SETUP", "a[*]", "posedge clk")] = (lut_m[1] + df[1] + su,) * 2
    exp[("EG_PHY_MSLICE", "HOLD", "a[*]", "posedge clk")] = (ho - lut_m[0] - df[0],) * 2
    nok = 0
    for k, e in sorted(exp.items()):
        if k not in agg:
            continue
        v = agg[k].most_common(1)[0][0]
        got = (v[0], v[2])
        tag = "ok" if got == tuple(e) else "DIFF"
        if tag == "DIFF" and k[1] == "IOPATH" and k[3] == "f[*]":      # slices in RIPPLE (adder) mode
            sk = "lutdelay:%s_sum0:%s_adder2:%s0:sum0" % (("lslice", "lslice", k[2][0]) if "LSLICE" in k[0]
                                                         else ("mslice", "mslice", k[2][0]))
            if sk in lib["cells"] and got == ar(sk):
                tag = "ok (most slices of this design are adders: %s)" % sk
        nok += tag.startswith("ok")
        say("  %-6s %-6s %-6s %-12s SDF %5d:%-5d model %5d:%-5d %s" % (k[0][7:], k[1], k[2], k[3], got[0], got[1], e[0], e[1],
                                                                     tag))
    say("  %d/%d arcs equal" % (nok, sum(1 for k in exp if k in agg)))
    if a.timing:
        say("")
        say(check_paths(lib, a.timing, pred_port, port, iop))
    if a.report:
        open(a.report, "w").write("\n".join(out) + "\n")


def approx_delays(nx, hops):
    """Per-sink delay under the himbaechel-style approximations (one number per hop, summed)."""
    out = {"A fixed: fanout<=2 bucket, max(rise,fall)": 0.0, "B step: exact fanout bucket, max(rise,fall)": 0.0,
           "C linear: int_delay + slope[src]*fanout": 0.0}
    for s, d, fo, c in hops:
        if c is None:
            continue
        if c in nx["clock_tree"]:
            v = nx["clock_tree"][c]["max"]
            for k in out:
                out[k] += v
            continue
        e = nx["pip_classes"][c]
        out["A fixed: fanout<=2 bucket, max(rise,fall)"] += e["default_max"]
        k = next((i for i, bp in enumerate(e["fanout"]) if fo <= bp), len(e["fanout"]) - 1)
        out["B step: exact fanout bucket, max(rise,fall)"] += e["delay_max"][k]
        out["C linear: int_delay + slope[src]*fanout"] += e["int_delay"] + nx["src_slope_ps_per_fanout"][c.split("_")[0]] * fo
    return out


def check_paths(lib, path, pred_port, port, iop):
    """Recompute TD's reported setup paths with the model. Per path: launch clock arrival, every data
    net (edge r/f as reported -> sum of rise_max or fall_max hops of that sink; carry fci nets 0) and the
    capture clock (rise_min sum); cell lines are taken from the report (they are the TimingLib cell arcs,
    see the SDF section). Prints worst |diff| of arrival and data path delay."""
    txt = open(path).read()
    rows = []
    skipped = 0
    ncapmax = [0]
    for blk in re.split(r"\n Slack \(setup check\):", txt)[1:]:
        m = re.search(r"Data Path Delay:\s+([\d.]+)ns", blk)
        sl = re.match(r"\s*(-?[\d.]+) ns", blk)
        if not m or not sl:
            continue
        launch, rest = blk.split("launch clock edge", 1)
        data, capture = rest.split("Arrival time", 1)
        arr_rep = float(re.search(r"^\s+([\d.]+)", capture).group(1))
        dp_rep = float(m.group(1))
        ok = True

        def netd(line, which):
            f = line.split()
            site, pin = f[0].rsplit(".", 1)
            e = re.search(r"net(?:\s+\(fanout = \d+\))?\s+([\d.]+)\s*([rf]?)", line)
            inc, edge = float(e.group(1)), e.group(2) or "r"
            if pin == "fci":
                return inc, 0.0
            p = pred_port.get((site, pin))
            if p is None:
                return inc, None
            if which == "data":                      # TD lists the SDF value max(sum rise, sum fall) on data nets
                return inc, max(p[1], p[3]) / 1000.0
            k = {"max": {"r": 1, "f": 3}, "min": {"r": 0, "f": 2}}[which][edge]   # clock nets: edge-specific
            return inc, p[k] / 1000.0

        lc = [l for l in launch.split("\n") if " net " in l and ".clk" in l]
        cc = [l for l in capture.split("\n") if " net " in l and ".clk" in l]
        if not lc or not cc:
            skipped += 1
            continue
        l_rep, l_mod = netd(lc[-1], "max")
        c_rep, c_mod = netd(cc[-1], "min")
        c_rep2, c_mod2 = netd(cc[-1], "max")
        if c_mod is not None and abs(c_rep - c_mod2) < abs(c_rep - c_mod):       # TD uses the max corner for some capture clocks
            c_mod = c_mod2
            ncapmax[0] += 1
        d_rep = d_mod = 0.0
        d_apx = collections.Counter()
        for l in data.split("\n"):
            f = l.split()
            if len(f) < 3 or f[0].startswith("-"):
                continue
            if re.search(r"\snet\s", l):
                r_, m_ = netd(l, "data")
                if m_ is None:
                    ok = False
                    break
                d_rep += r_
                d_mod += m_
                p_ = pred_port.get(tuple(l.split()[0].rsplit(".", 1)))
                if p_ and len(p_) > 4:
                    for i_, v_ in enumerate(p_[4:]):
                        d_apx[i_] += v_ / 1000.0
                else:
                    for i_ in range(3):
                        d_apx[i_] += r_
                if abs(r_ - m_) > 0.0005 and os.environ.get("VDEBUG"):
                    print("net mismatch:", l.strip()[:120], m_, pred_port.get(tuple(l.split()[0].rsplit(".", 1))))
            else:
                v = re.search(r"\s(-?[\d.]+)\s*[rf]?\s+[\d.]+\s*$", l)
                if v:
                    d_rep += float(v.group(1))
                    d_mod += float(v.group(1))
                    for i_ in range(3):
                        d_apx[i_] += float(v.group(1))
        if not ok or l_mod is None or c_mod is None:
            skipped += 1
            continue
        rows.append((float(sl.group(1)), dp_rep, l_rep, l_mod, c_rep, c_mod, d_rep, d_mod, arr_rep,
                     tuple(d_apx[i] for i in range(3))))
    if not rows:
        return "timing report: no comparable paths"
    out = ["timing report %s: %d setup paths recomputed (%d skipped: sink not modelled / no clock line)" %
           (path, len(rows), skipped)]
    dd = [abs(r[6] - r[7]) for r in rows]
    dl = [abs(r[2] - r[3]) for r in rows]
    dc = [abs(r[4] - r[5]) for r in rows]
    out.append("  launch clock net (rise, max) max |diff| %.3f ns; capture clock net max |diff| %.3f ns (rise min; "
               "rise max on %d paths, as TD does across clock trees); data path (cells from the report, nets from the "
               "model) max |diff| %.3f ns" % (max(dl), max(dc), ncapmax[0], max(dd)))
    w = min(rows)
    out.append("  worst path: slack %.3f ns, data path %.3f ns; launch clock %.3f (TD) / %.3f (model), data %.3f / %.3f, "
               "capture clock %.3f / %.3f ns" % (w[0], w[1], w[2], w[3], w[6], w[7], w[4], w[5]))
    if any(r[9][0] for r in rows):
        names = ["A fixed", "B step", "C linear"]
        out.append("  worst path data delay with the nextpnr approximations: " +
                   ", ".join("%s %.3f ns (%+.1f %%)" % (n_, w[9][i], 100 * (w[9][i] - w[6]) / w[6]) for i, n_ in enumerate(names)))
        for i, n_ in enumerate(names):
            e = [100 * (r[9][i] - r[6]) / r[6] for r in rows]
            out.append("    %s over all %d paths: mean %+.2f %%, range %+.2f .. %+.2f %%" % (n_, len(e), sum(e) / len(e), min(e), max(e)))
    return "\n".join(out)


if __name__ == "__main__":
    main()
