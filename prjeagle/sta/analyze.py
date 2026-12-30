#!/usr/bin/env python3
"""Setup / hold STA of a decoded bitstream with TD's model (SDF from prjeagle.sta.sdf write: PORT = routing per input
pin, IOPATH = cell arcs, TIMINGCHECK = TD's SETUP checks).

Usage: python -m prjeagle.sta.analyze --db DB_DIR NETLIST.v DESIGN.sdf --clock NET=MHz [--clock ...] [--top N] [--paths N] [--tsv OUT]
(NETLIST.v from prjeagle.verilog, DESIGN.sdf from prjeagle.sta.sdf write; --db gives timing/timinglib.json.)
For each register-to-register path launched and captured by the same clock net (slice clk -> q, BRAM clka/clkb ->
doa/dob, MULT18 clk -> p), through LUT / carry / fx arcs:
  (BRAM clk -> do = the SDF IOPATH of the cell's own learned configuration; prjeagle.sta.sdf HARD BLOCK RULE)
  arrival(sink pin) = clk arrival at launch clk pin (its PORT: the clock tree) + clk->out + sum(PORT + IOPATH)
  slack = period + clk arrival at the capture clk pin - SETUP(pin) - arrival
Max delays throughout (slow corner, as TD's report). Combinational loops (latches) are cut (visited set).
VOID = a check that cannot be judged (missing SDF arc / clock / data): reported and the run exits 3, never PASS.
UNJUDGED = the register inputs on the --clock nets that no clock launches into (an asynchronous input, a PLL lock): no
row, no verdict and no change of the exit code; one line with their count and the first names (not in an --io run).
TD-built test design = a design built with TD and decoded, the reference for a rule.
"""
import argparse
import collections
import json
import os
import re
import sys
import types

from ..diffpads import LVDS
from .sdf import ROUTE_LINE, pad_delay, use_db as dec_sdf_use_db


def isnet(e):
    return bool(re.match(r"^[A-Za-z_]\w*$", e)) and not e.startswith("nc_")


def pname(p, k, n):
    return "%s[%d]" % (p, k) if n > 1 or p in ("a", "b", "c", "d", "e", "mi", "f", "fx", "q", "dia", "dib", "doa",
                                                "dob", "addra", "addrb", "p", "csa", "csb") else p


OUTS = {"f", "fx", "fco", "q", "doa", "dob", "p", "di", "diq", "empty_flag", "full_flag", "afull_flag", "aempty_flag"}


def libv(key):
    return LIB[key]["value"]


IOREG_SU = {"do": "iol:tarc_setup_DO_DFFMODE_FF:iol_do_dff:d:outclk", "ts": "iol:tarc_setup_TO_DFFMODE_FF:iol_to_dff:ts:outclk"}
IOREG_HD = {"do": "iol:tarc_hold_DO_DFFMODE_FF:iol_do_dff:d:outclk", "ts": "iol:tarc_hold_TO_DFFMODE_FF:iol_to_dff:ts:outclk"}
IDFF_SU, IDFF_HD = "iol:tarc_setup_IN_DFFMODE_FF:iol_idff:di:inclk", "iol:tarc_hold_IN_DFFMODE_FF:iol_idff:di:inclk"
IOREG_RECOV = "iol:tarc_recovery_SRMODE_ASYNC:iol_to_dff:rst:outclk"   # TD: IDDR and ODDR rst alike
IOREG_REMOV = "iol:tarc_remove_SRMODE_ASYNC:iol_to_dff:rst:outclk"
HB_TYPES = ("EG_PHY_BRAM", "EG_PHY_BRAM32K", "EG_PHY_MULT18", "EG_PHY_FIFO")

REGOUT = {"q": "clk", "doa": "clka", "dob": "clkb", "p": "clk", "diq": "ipclk"}
CLKPINS = ("clk", "clka", "clkb", "clkr", "clkw", "ipclk", "osclk")
PADCLK = {"ipclk": "clk", "osclk": "clk"}   # SDF clock-pin names of the pad IO registers -> netlist pin


def clknet(inst, cp):
    pins = cells[inst][1]
    el = pins.get(cp) or (pins.get(PADCLK.get(cp, cp), [""]) if cells[inst][0] == "EG_PHY_PAD" else [""])
    return el[0] if el and isnet(el[0]) else None


def shared_clock(routes):
    """The clock pieces that all routes have in common, from the driver on: (band in ps, names of the pieces), (0, "none")
    without any. One wire has one delay at a time, so its band is no difference between two registers. Rising and falling
    edge each have a band of their own; the smaller one is common to every pair of edges."""
    k = 0
    while all(len(r) > k for r in routes) and len({r[k][0] for r in routes}) == 1:
        k += 1
    if not k:
        return 0, "none"
    rmin, rmax, fmin, fmax = routes[0][k - 1][4:8]
    names = ["%s->%s" % (c, re.sub(r"[^\w,]+", "", hop[0])) for hop in routes[0][:k] for c in hop[3]]
    return min(rmax - rmin, fmax - fmin), "+".join(names) or "none"


def edge_lines(windows, routes):
    """One line per input register that samples at both clock edges: its window per data edge, and the band of the clock
    pieces shared by all such registers of its clock net. windows = [(ball, pad, clock net, {edge: (buffer min, buffer max,
    setup, hold)}, clock min, clock max)] in ps, routes = {pad: route}. The clock is taken at its earliest and latest over
    both clock edges, because either clock edge can meet either data edge."""
    nets = collections.defaultdict(list)
    for w in windows:
        nets[w[2]].append(w[1])
    shared = {ck: shared_clock([routes[n] for n in ns]) for ck, ns in nets.items() if all(n in routes for n in ns)}
    for ball, n, ck, edges, cmn, cmx in sorted(windows, key=lambda w: w[:3]):
        if ck not in shared:
            yield "IOREG EDGES VOID %s %s clk %s: the SDF has no clock route of every register on this net" % (ball, n, ck)
            continue
        yield "IOREG EDGES %-14s %s clk %s %s shared by %d registers: band %.3f in %s" % (
            ball, n, ck, " ".join("%s setup %.3f hold %.3f" % (e, (dmx - cmn + su) / 1000, (cmx - dmn + hd) / 1000)
                                  for e, (dmn, dmx, su, hd) in edges.items()),
            len(nets[ck]), shared[ck][0] / 1000, shared[ck][1])


def clkarr(inst, cp):
    return port.get((inst, cp), 0)


def arrival(net, dom):
    """max arrival (ps) of net for paths launched by clock net dom; -1e18 if none; (value, predecessor)"""
    key = (net, dom)
    if key in memo:
        return memo[key]
    if key in busy:
        loopcut[net] += 1
        return (-1e18, None)
    busy.add(key)
    best = (-1e18, None)
    d = drv.get(net)
    if d:
        inst, op = d
        base = op.split("[")[0]
        ty = cells[inst][0]
        if base in REGOUT and not (base == "q" and False):
            # every clock pin with an IOPATH to this output launches it (BRAM PDPW8K doa: clka and clkb),
            # as nextpnr's td_timing model; without such an arc the fixed REGOUT clock
            cps = [i for i in iop[(inst, op)] if i in CLKPINS] or [REGOUT[base]]
            if ty in HB_TYPES and cps[0] not in iop[(inst, op)]:
                # hard-block output without its clock IOPATH (e.g. MULT18 unsigned p[8..15], unused in a TD-built test design: no clk2q 0
                if (inst, op) not in HB_NOARC:
                    HB_NOARC.add((inst, op))
                    print("HB VOID: %s %s %s used, no clock -> %s IOPATH in the SDF" % (ty, inst, op, op))
                cps = []
            for cp in cps:
                if (inst, cp) in IOREG_VOID:
                    continue   # IOREG VOID printed: no launch at clock arrival 0
                if ty == "EG_PHY_PAD" and cp not in iop[(inst, op)]:
                    # IO register output without its clock IOPATH (e.g. diq[1]): no clk2q = 0
                    if (inst, op) not in IOREG_NOARC:
                        IOREG_NOARC.add((inst, op))
                        print("IOREG VOID: %s %s used, no %s -> %s IOPATH in the SDF" % (inst, op, cp, op))
                    continue
                if clknet(inst, cp) == dom[0] and (inst in NEG) == dom[1]:   # dom = (clock net, falling)
                    v = clkarr(inst, cp) + iop[(inst, op)].get(cp, 0)
                    if v > best[0]:
                        best = (v, ("launch", inst, cp, op))
        elif dom[0] == "@pad" and inst == dom[1] and op == "di":   # --io: the pad's ball launches
            best = (REGOUT_PAD[inst], ("launch", inst, "ball", op))
        elif base in ("f", "fx", "fco"):
            for ip, dl in iop[(inst, op)].items():
                pb = ip.split("[")[0]
                el = cells[inst][1].get(pb, [])
                k = int(ip[ip.index("[") + 1:-1]) if "[" in ip else 0
                if k >= len(el) or not isnet(el[k]):
                    continue
                a, _ = arrival(el[k], dom)
                if a < -1e17:
                    continue
                v = a + port.get((inst, ip), 0) + dl
                if v > best[0]:
                    best = (v, ("comb", inst, ip, op, el[k]))
    busy.discard(key)
    memo[key] = best
    return best


def pin_net(inst, pin):
    """the net on a cell pin given as in the SDF (a[1], ce); None if constant or open"""
    base, _, bit = pin.rstrip("]").partition("[")
    el, k = cells[inst][1].get(base, []), int(bit or 0)
    return el[k] if k < len(el) and isnet(el[k]) else None


def unlaunched(net):
    """True if net can change but no register clocked by any net launches into it, by the launch rules of arrival().
    A net made of constants only (LUTs without a net input) cannot change: False."""
    state = {}          # net -> True while its own cone is walked: met again = a combinational loop, which can change
    changes = False

    def launched(n):
        nonlocal changes
        if n in state:
            changes |= state[n]
            return False
        state[n] = True
        inst, op = drv.get(n, (None, ""))
        base = op.split("[")[0]
        if base in REGOUT:
            timed_only = cells[inst][0] in HB_TYPES + ("EG_PHY_PAD",)      # no launch without the clock IOPATH
            cps = [i for i in iop.get((inst, op), ()) if i in CLKPINS] or ([] if timed_only else [REGOUT[base]])
            if any(clknet(inst, cp) and (inst, cp) not in IOREG_VOID for cp in cps):
                return True
            changes = True
        elif base in ("f", "fx", "fco"):
            arcs = iop.get((inst, op), ())
            if any(src and launched(src) for src in (pin_net(inst, ip) for ip in arcs)):
                return True
            if not arcs and any(pin_net(inst, p + op[len(base):]) for p in "abcde"):
                changes = True      # nets into a LUT without any IOPATH: arrival() ends here
        else:
            changes = True
        state[n] = False
        return False

    return not launched(net) and changes


def path(net, dom):
    out = []
    seen = set()
    while net and net not in seen and len(out) < 64:
        seen.add(net)
        a, pr = arrival(net, dom)
        if pr is None:
            break
        if pr[0] == "launch":
            out.append("%.3f  launch %s.%s -> %s (clk arrival %.3f)" % (a / 1000, pr[1], pr[2], pr[3],
                                                                        clkarr(pr[1], pr[2]) / 1000))
            break
        out.append("%.3f  %s %s -> %s  (route %.3f + cell %.3f)" % (a / 1000, pr[1], pr[2], pr[3],
                                                                    port.get((pr[1], pr[2]), 0) / 1000,
                                                                    iop[(pr[1], pr[3])][pr[2]] / 1000))
        net = pr[4]
    return out[::-1]


def arrmin(net, dom):
    """min arrival (ps) of net for paths launched by clock net dom; 1e18 if none; (value, launch instance)"""
    key = (net, dom)
    if key in mmemo:
        return mmemo[key]
    if key in mbusy:
        mloop[0] += 1
        MLOOPN[net] += 1
        return (1e18, None)
    mbusy.add(key)
    outer, mloop[0] = mloop[0], 0
    best = (1e18, None)
    d = drv.get(net)
    if d:
        inst, op = d
        base = op.split("[")[0]
        if base in REGOUT:
            for cp in [i for i in iopmin[(inst, op)] if i in CLKPINS] or [REGOUT[base]]:
                if cp in iopmin[(inst, op)] and clknet(inst, cp) == dom[0] and (inst in NEG) == dom[1]:
                    v = portmin.get((inst, cp), clkarr(inst, cp)) + iopmin[(inst, op)][cp]
                    if v < best[0]:
                        best = (v, inst)
        elif base in ("f", "fx", "fco"):
            for ip, dl in iopmin[(inst, op)].items():
                pb = ip.split("[")[0]
                el = cells[inst][1].get(pb, [])
                k = int(ip[ip.index("[") + 1:-1]) if "[" in ip else 0
                if k >= len(el) or not isnet(el[k]):
                    continue
                a, li = arrmin(el[k], dom)
                if a < 1e17 and a + portmin.get((inst, ip), 0) + dl < best[0]:
                    best = (a + portmin.get((inst, ip), 0) + dl, li)
    mbusy.discard(key)
    if not mloop[0] or not mbusy:   # partial min (hit a busy ancestor) not memoized
        mmemo[key] = best
    mloop[0] += outer
    return best
# full min-delay pass over every HOLD / removal endpoint (hold margin rule): data arcs (clk -> q
# IOPATH, cell, net) min x HOLD_DERATE (BRAM / hard blocks: x max); clock: the trunk every sink of the clock net shares
# (prjeagle.sta.sdf write --clktree; prefix = the same nodes) is common and cancels, launch rest min x HOLD_DERATE, capture rest max,
# HOLD max. The net-wide trunk is the shortest common path of any pair -> less CRPR credit than the true pair = conservative.
# No trunk data (other clock net, pad clock without route) -> no CRPR. An endpoint whose data cone reaches a driver type
# arrmin_h cannot traverse = VOID.
HOLD_DERATE = 0.5
CLK_OCV = 0.05   # hold margin clock term: sibling-branch on-chip variation, HYPOTHESIS H-s7-clk-ocv


def main():
    # the script body: it runs when the file is executed; the module-level defs above read these names as globals
    global A, SLICE_VOID, CAPNEG, HB_IOPIN, HB_NOARC, HFAIL, HOLD_FAIL, HVOID, INST, IOHOLD_NOARC, IOREG_NOARC, IOREG_NOTE
    global IOREG_VOID, LATCH, LIB, MLOOPN, NEG, NEXACT, NOROUTE, P0, PADIN, PF, PRM, REGOUT_PAD, T, TRK, UNTRAV, _
    global a, am, ap, arr, arrmin_h, atball, b, ball, best, best_, body, busy, c, cM, cap, cd, cells, ck, clk, cm
    global cmemo, cmn, cmx, cnc, cnt, common, cone_h, cons, cp, cpad, cps, crp, d, dat, ddr, dec_sdf, dep, dmin, dmn
    global dmx, dom, doms, drv, drv_groups, e, edges, el, f, ffs, fl, gvcc, hbusy, hd, hloop, hmemo, hold, hrows, i
    global inst, iop, iopmin, ioreg_win, ip, j, k, k_, key, latch, lc, ld, li, lk, ln, lnc, loads, loopcut, ls, m
    global mbusy, memo, mhz, mloop, mmemo, modes, n, n0, name, need, net, nop, o, ob, out, outside, p, pad_rows
    global pads, padvccio, pb, pf, pfs, pins, pm, port, portmin, pr, prm, r, rcp, req, rows, rx, same, sdf, setup
    global side, skew, spec, src, su, t, tsink, ty, v, vsrc, w, wc, worst, wt, x

    sys.setrecursionlimit(100000)
    ap = argparse.ArgumentParser()
    ap.add_argument("netlist")
    ap.add_argument("sdf")
    ap.add_argument("--clock", action="append", default=[])
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--paths", type=int, default=5)
    ap.add_argument("--tsv", default=None)
    ap.add_argument("--io", default=None, help="regex on pad ball nets: print pad-to-register / to-ball arrivals, no --clock needed")
    ap.add_argument("--path-to", action="append", default=[], help="also print the path to SITE.PIN (repeatable)")
    ap.add_argument("--cross", action="append", default=[], help="LAUNCHNET=CAPNET: per endpoint clocked by "
                    "CAPNET the arrival of paths launched by LAUNCHNET (rising) minus the capture clock arrival (cross-clock)")
    ap.add_argument("--clktree", default=None, help="prjeagle.sta.sdf write --clktree JSON: full hold / removal pass "
                    "(data min x HOLD_DERATE, BRAM 0.5 x max, CRPR on the clock net's common trunk) -> exit 3 on FAIL / VOID")
    ap.add_argument("--db", default=None, help="chip database directory: timing/timinglib.json = TD speed model "
                    "(pad IO-register setup / hold, IDDR ball arcs)")
    ap.add_argument("--timinglib", default=None, help="timinglib.json file instead of DB_DIR/timing/timinglib.json")
    ap.add_argument("--adc", default=None, help="TD .adc of the design: bank voltages for the IDDR ball arcs "
                    "(as prjeagle.sta.sdf --adc; default = its decoded-bit rule)")
    A = ap.parse_args()

    t = open(A.netlist).read()
    INST = re.compile(r"\n  (EG_\w+)(\s*#\(.*?\))?\s+(\S+) \((.*?)\);", re.S)
    cells = {}
    drv = {}
    NEG = set()
    LATCH = set()   # slices with DFFMODE LATCH
    PRM = {}       # EG_PHY_PAD parameters (IO-register modes, IOTYPE)
    for m in INST.finditer(t):
        ty, name, body = m.group(1), m.group(3), m.group(4)
        pins = {}
        for pm in re.finditer(r"\.(\w+)\(", body):
            i = pm.end(); dep = 1; j = i
            while dep:
                dep += {"(": 1, ")": -1}.get(body[j], 0); j += 1
            e = body[i:j - 1].strip()
            el = [x.strip() for x in e[1:-1].split(",")] if e.startswith("{") else [e]
            pins[pm.group(1)] = el[::-1]               # index = bit
        cells[name] = (ty, pins)
        prm = m.group(2) or ""
        if '.DFFMODE("LATCH")' in prm:   # latch-mode slice (latch mode): classified in the hold pass
            LATCH.add(name)
        if ty == "EG_PHY_PAD":
            PRM[name] = {k: s or d for k, s, d in re.findall(r'\.(\w+)\((?:"([^"]*)"|(\d+))\)', prm)}
            if PRM[name].get("IDDRMODE") == "DDRX2":   # 1:4 input register: decodes without IN_DFFMODE
                PRM[name]["IN_DFFMODE"] = "FF"
        if re.search(r'\.CLKMUX\("INV"\)', prm):
            NEG.add(name)          # falling-edge registers; latches too (TD: latch = register on its CLKMUX edge)
    loads = collections.defaultdict(list)
    for n, (ty, pins) in cells.items():
        for p, el in pins.items():
            for k, e in enumerate(el):
                if not isnet(e):
                    continue
                if p in OUTS:
                    drv[e] = (n, pname(p, k, len(el)))
                else:
                    loads[e].append((n, pname(p, k, len(el))))

    sdf = open(A.sdf).read()
    routes = {n: json.loads(r) for n, r in re.findall(r"^%s(\S+) \S+ (.*)$" % re.escape(ROUTE_LINE), sdf, re.M)}
    port, iop, setup, portmin, hold = {}, collections.defaultdict(dict), {}, {}, {}
    iopmin = collections.defaultdict(dict)   # min column (clock pad ipad -> di for the IDDR window at the clock ball)
    for m in re.finditer(r'\(CELL\s*\(CELLTYPE "(\w+)"\)\s*\(INSTANCE (\S+?)\)(.*?)\n  \)', sdf, re.S):
        inst, body = m.group(2), m.group(3)
        for p, v in re.findall(r"\(PORT (\S+) \(([-\d:]+)\)\)", body):
            port[(inst, p)] = int(v.split(":")[2])
        for i, o, v in re.findall(r"\(IOPATH (\S+) (\S+) \(([-\d:]+)\)\)", body):
            iop[(inst, o)][i] = int(v.split(":")[2])
            iopmin[(inst, o)][i] = int(v.split(":")[0])
        for p, clk, v in re.findall(r"\(SETUP (\S+) \((?:posedge|negedge) (\S+)\) \(([-\d:]+)\)\)", body):
            setup[(inst, p)] = (clk, int(v.split(":")[2]))
        for p, clk, v in re.findall(r"\(HOLD (\S+) \((?:posedge|negedge) (\S+)\) \(([-\d:]+)\)\)", body):
            hold[(inst, p)] = (clk, int(v.split(":")[2]))
        for p, v in re.findall(r"\(PORT (\S+) \(([-\d:]+)\)\)", body):
            portmin[(inst, p)] = int(v.split(":")[0])

    # a register slice whose output q is used must have its clock-pin PORT and a clk -> q IOPATH: without them the launch
    # reads as clock arrival 0 + clk2q 0 (arrival() above), optimistic. A slice whose register is not in use stays silent
    # (its mi / ce / sr checks without a clk are normal).
    SLICE_VOID = []
    for n, (ty, pins) in sorted(cells.items()):
        if ty not in ("EG_PHY_MSLICE", "EG_PHY_LSLICE"):
            continue
        qs = [pname("q", k, len(pins["q"])) for k, e in enumerate(pins.get("q", [])) if isnet(e) and loads.get(e)]
        if qs and ((n, "clk") not in port or any("clk" not in iop.get((n, q), {}) for q in qs)):
            SLICE_VOID.append(n)
    if SLICE_VOID:
        print("SLICE VOID: %d slices with a used register output q and no PORT clk or no clk -> q IOPATH in the SDF (first: %s)" % (
            len(SLICE_VOID), " ".join(SLICE_VOID[:6])))

    # pads with a delay element: the ball check of the input register from the SDF (sta.sdf write: exact configuration only)
    delay_pads = {n for n, p in PRM.items() if pad_delay({"type": "PAD", "params": p})}
    ballchk = {n: (setup.pop((n, "ipad"), None), hold.pop((n, "ipad"), None)) for n in delay_pads}

    # pad IO registers. From the SDF: their clock-pin PORT (ipclk / osclk; netlist pin clk) and the clock -> output IOPATH
    # (ipclk -> diq = iol clk2q, osclk -> opad = ODDR clk2q + output buffer). TD's SDF also lists their SETUP / HOLD (do[k], ts,
    # ipad), sta.sdf write does not (but for the ipad of a pad with a delay element): the checks come from TD's speed model
    # (timinglib.json 'iol:' setup / hold arcs), max over rise / fall as the SDF max column, equal to or stricter than TD's lines.
    tl = A.timinglib or (os.path.join(A.db, "timing", "timinglib.json") if A.db else None)
    if not tl:
        raise SystemExit("analyze: give --db DB_DIR (or --timinglib FILE)")
    if A.adc and not A.db:
        raise SystemExit("analyze: --adc needs --db DB_DIR (pad table)")
    if A.db:
        dec_sdf_use_db(A.db)
    LIB = json.load(open(tl))["cells"]
    CAPNEG = set()   # (pad, pin) captured on the falling clock edge
    IOREG_NOTE = []
    IOREG_VOID = set()   # (pad, clock pin) without its PORT in the SDF
    IOREG_NOARC = set()   # (pad, output) launched without its clock IOPATH
    HB_NOARC = set()   # (hard block, output) used without its clock IOPATH -> VOID, exit 3
    for n, pr in PRM.items():
        # netlist clock pin clk, or ipclk / osclk (prjeagle.verilog names them)
        if not any(isnet(e) for c in ("clk", "ipclk", "osclk") for e in cells[n][1].get(c, [])):
            # a register without a decoded clock net (decode gap, e.g. opclk left open) is VOID, never skipped
            ffs = [m for m in ("IN_DFFMODE", "DO_DFFMODE", "TO_DFFMODE") if pr.get(m) == "FF"]
            if ffs:
                print("IOREG VOID: %s %s without a decoded clock net" % (n, "/".join(ffs)))
                IOREG_VOID.add((n, "clk"))
            continue
        if pr.get("DO_DFFMODE") == "FF":
            ddr = pr.get("ODDRMODE", "OFF") != "OFF"
            for k in ((0, 1) if ddr else (0,)):
                setup[(n, "do[%d]" % k)] = ("osclk", max(libv(IOREG_SU["do"])))
                hold[(n, "do[%d]" % k)] = ("osclk", max(libv(IOREG_HD["do"])))
            if ddr:
                # HYPOTHESIS: ODDR d1 (do[1]) is sampled on the falling edge (our simulation model);
                # the half-cycle check is the conservative choice if it is sampled on the rising edge instead
                CAPNEG.add((n, "do[1]"))
        if pr.get("TO_DFFMODE") == "FF":
            setup[(n, "ts")] = ("osclk", max(libv(IOREG_SU["ts"])))
            hold[(n, "ts")] = ("osclk", max(libv(IOREG_HD["ts"])))
        # fabric-driven IOL reset: TD writes SRMODE ASYNC for IDDR / ODDR even with ASYNCRST DISABLE and times rst as
        # recovery (+0.032 = lib max) on the rising edge, in and out side alike (TD-built test design, removal
        # is the hold-side check (below). SYNC rst and the ce pins: no TD oracle (the fork packs only IDDR / ODDR:
        # INCEMUX 1, OUTCEMUX never set) -> VOID, never silently untimed
        rcp = [cp for cp, side, mode in (("ipclk", "INRSTMUX", "IN_DFFMODE"), ("osclk", "OUTRSTMUX", "DO_DFFMODE"))
               if pr.get(mode) == "FF" and pr.get(side) == "RST"]
        # RSTMUX INV: the decoder leaves rst open (prjeagle.verilog unused_rst), the chip uses it -> VOID
        # "0" = rst tied off (primitive simulation model default): no reset, nothing to time; the TO register shares OUTRSTMUX
        for side, modes in (("INRSTMUX", ("IN_DFFMODE",)), ("OUTRSTMUX", ("DO_DFFMODE", "TO_DFFMODE"))):
            if any(pr.get(m) == "FF" for m in modes) and pr.get(side) not in (None, "RST", "0"):
                print("IOREG VOID: %s %s %s (rst not decoded, no TD oracle)" % (n, side, pr.get(side)))
                IOREG_VOID.add((n, "rst"))
        if rcp and any(isnet(e) for e in cells[n][1].get("rst", [])):
            if pr.get("SRMODE") != "ASYNC" or (n, "rst") not in port or len(set((cells[n][1].get(cp) or cells[n][1].get("clk", [""]))[0] for cp in rcp)) > 1:
                print("IOREG VOID: %s rst used with SRMODE %s, PORT rst %s, clocks %s (no TD oracle)" % (
                    n, pr.get("SRMODE"), "yes" if (n, "rst") in port else "missing", " ".join(rcp)))
                IOREG_VOID.add((n, "rst"))
            else:
                setup[(n, "rst")] = (min(rcp, key=lambda cp: port.get((n, cp), 0)),
                                     max(libv(IOREG_RECOV)))   # both clocks: the earlier PORT arrival
                # removal (hold side of the async rst; TD 'removal check' rows): the later clock
                hold[(n, "rst")] = (max(rcp, key=lambda cp: port.get((n, cp), 0)), max(libv(IOREG_REMOV)))
        # TO register (ts) with rst RST: not in rcp (recovery / removal TD oracles are IDDR / ODDR only) -> VOID
        if pr.get("TO_DFFMODE") == "FF" and pr.get("OUTRSTMUX") == "RST" and any(isnet(e) for e in cells[n][1].get("rst", [])):
            print("IOREG VOID: %s TO register rst used (no TD oracle)" % n)
            IOREG_VOID.add((n, "rst"))
        if any(pr.get(x) not in (None, "1") for x in ("INCEMUX", "OUTCEMUX")) and \
                any(isnet(e) for e in cells[n][1].get("ce", [])):
            print("IOREG VOID: %s ce used (INCEMUX %s OUTCEMUX %s): no TD oracle" % (n, pr.get("INCEMUX"), pr.get("OUTCEMUX")))
            IOREG_VOID.add((n, "ce"))
        if not any(pr.get(x) == "FF" for x in ("DO_DFFMODE", "TO_DFFMODE", "IN_DFFMODE")):
            IOREG_NOTE.append(n)   # clk routed to the IOL, no register mode: nothing to time
            continue
        if pr.get("IDDRMODE") == "DDRX2" and not (clknet(n, "isclk") and (n, "isclk") in port):
            print("IOREG VOID: %s IDDRMODE DDRX2 without a decoded clock net or PORT isclk" % n)
            IOREG_VOID.add((n, "isclk"))
        # a register without its TD clock-pin PORT (SDF of an older SDF writer: PORT clk, no ipclk -> diq) = VOID, never 0
        cps = (["ipclk"] if pr.get("IN_DFFMODE") == "FF" else []) + \
            (["osclk"] if "FF" in (pr.get("DO_DFFMODE"), pr.get("TO_DFFMODE")) else [])
        for cp in cps:
            if (n, cp) not in port:
                print("IOREG VOID: %s %s register without PORT %s (stale SDF?)" % (n, pr.get("MODE"), cp))
                IOREG_VOID.add((n, cp))   # no rows / checks for it (a stale SDF would print clk 0.000 rows)
                for k in [k for k in setup if k[0] == n and setup[k][0] == cp]:
                    del setup[k]
    # the vendor tool lists no check for a 1:4 input register: what stands in for them, and what stays untimed, is named
    word_pads = sorted(n for n, pr in PRM.items() if pr.get("IDDRMODE") == "DDRX2")
    if word_pads:
        print("IOREG ASSUMED: %d pads IDDRMODE DDRX2 (first: %s): the vendor tool lists no checks for them; ball -> isclk and "
              "recovery / removal of rst -> ipclk take the speed model values of the 1:2 register" % (len(word_pads), word_pads[0]))
    word_rst = [n for n in word_pads if PRM[n].get("INRSTMUX") == "RST" and any(isnet(e) for e in cells[n][1].get("rst", []))]
    if word_rst:
        print("IOREG UNTIMED: %d pads IDDRMODE DDRX2 (first: %s): rst -> isclk is not timed" % (len(word_rst), word_rst[0]))
    # IDDR diq[0] and diq[1] launch on the rising ipclk edge in both PIPEMODEs (TD-built test design: NONE and PIPED q1 paths all
    # rise-launched, full cycle; settles HYPOTHESIS). This is TD's STA model, not silicon: a non-piped q1
    # may change at the fall.
    # TODO(R8a): unit check at the first design use of IDDR PIPEMODE NONE q1
    REGOUT_PAD = {}   # --io pad instance -> its ball -> di arc (ps)


    memo = {}
    busy = set()
    loopcut = collections.Counter()   # nets where arrival() met its own in-progress key = a cut combinational loop


    if A.io:
        # pad paths (max delays, slow corner): a pad whose ball net matches --io launches at its ball (t = 0) via
        # its ipad/bpad -> di arc (domain ('@pad', pad instance)). IN = ball -> each register / BRAM / MULT input with a
        # SETUP check (+ that register's clock-pin arrival = its clock tree, + setup); OUT = every launch (register clock
        # net, or an --io pad through logic) -> do[0] / ts of a matching pad -> its ball (+ the pad's do/ts -> ball arc).
        rx = re.compile(A.io)
        pads = {}
        for n, (ty, pins) in cells.items():
            if ty != "EG_PHY_PAD":
                continue
            for b in ("bpad", "ipad", "opad"):
                el = pins.get(b, [])
                if el and isnet(el[0]) and rx.search(el[0]):
                    pads[n] = (b, el[0])
        print("IO pads matched: %d" % len(pads))
        for n, (b, ball) in sorted(pads.items(), key=lambda x: x[1][1]):
            el = cells[n][1].get("di", [])
            if el and isnet(el[0]) and b in ("bpad", "ipad"):
                drv[el[0]] = (n, "di")
                # prjeagle.sta.sdf names a BI pad's arcs ipad -> di / do[0] -> opad (no bpad); a missing arc = VOID, not 0
                REGOUT_PAD[n] = next((iop[(n, "di")][x] for x in ("bpad", "ipad") if x in iop[(n, "di")]), None)
                if REGOUT_PAD[n] is None:
                    print("IO VOID: %s (%s) has no ball -> di IOPATH" % (n, ball))
                    del REGOUT_PAD[n]
        pad_rows = []
        ioreg_win = []
        edge_win = []   # the same registers, those that sample at both clock edges
        from . import sdf as dec_sdf   # its VCCIO group rule (one source for SDF pad arcs and IDDR ball arcs)
        gvcc = dec_sdf.adc_vccio(A.adc) if A.adc else dec_sdf.decoded_vccio(types.SimpleNamespace(cells={
            n: {"type": "PAD", "params": p, "tile": n} for n, p in PRM.items() if re.search(r"x\d+y\d+", n)}))

        # groups without a driven pad: decoded_vccio cannot see their voltage -> 3.3 V is ASSUMED
        # (fastest IBI key; every bank 3.3 V) and the IOREG IN row says so; --adc makes it known
        # own name: rebinding the global drv (net -> driver) would break arrival()
        drv_groups = {dec_sdf.pad_group({"tile": n}) for n, p in PRM.items() if re.search(r"x\d+y\d+", n)
                      and p.get("MODE") in ("OUT", "BI")}

        def vsrc(n):
            return "adc" if A.adc else "decoded" if dec_sdf.pad_group({"tile": n}) in drv_groups else "ASSUMED"

        def padvccio(n):
            # no tile in the name (TD route names) -> '?' = no lib key = IO VOID
            return gvcc.get(dec_sdf.pad_group({"tile": n}), "3.3") if re.search(r"x\d+y\d+", n) else "?"
        for n, (b, ball) in pads.items():
            pr = PRM.get(n, {})
            if pr.get("IN_DFFMODE") == "FF" and clknet(n, "ipclk") and (n, "ipclk") not in IOREG_VOID:
                # ball -> IDDR / input register: the input buffer arc of a plain IN pad of the same IOTYPE (TD speed
                # model tarc_IBI_<IOTYPE> ipad:di); HYPOTHESIS: no extra IOL arc in front of the idff
                # (input delay element off; with one: ballchk below)
                # standard by the bank voltage, not the decoded IOTYPE: LVCMOS18 / 4 also decodes from LVCMOS33
                # (bit alias; TD-built test design: LVCMOS33 pads decode LVCMOS18, TD SETUP ipad 1054 = IBI_LVCMOS33 1224 - 170)
                # LVDS: the name is a fact of the pin list; LVDS25 and LVDS33 have the same value
                x2 = pr.get("IDDRMODE") == "DDRX2"
                std = pr["IOTYPE"] if pr.get("IOTYPE") in LVDS else "LVCMOS" + padvccio(n).replace(".", "")
                key = "iol:tarc_IBI_%s:INPUTPIN:ipad:di" % std
                cp = "isclk" if x2 else "ipclk"   # the clock that samples the ball
                if (n, cp) in IOREG_VOID:
                    continue
                if key not in LIB or n in delay_pads and None in ballchk[n] or pr.get("IDDRMODE", "DDRX1") not in ("DDRX1", "DDRX2"):
                    print("IO VOID: %s (%s) input register: no %s / delay element without a learned SETUP and HOLD of its "
                          "configuration / IDDRMODE %s unseen" % (n, ball, key, pr.get("IDDRMODE")))
                    continue
                d, su, hd = libv(key), max(libv(IDFF_SU)), max(libv(IDFF_HD))
                if n in delay_pads:
                    # TD's check at the ball holds buffer + delay taps: SETUP = slowest path + su, HOLD = hd - fastest path
                    d = (hd - ballchk[n][1][1], ballchk[n][0][1] - su)
                pad_rows.append(("IN", ball, "%s.idff (input register)" % n, max(d), clknet(n, cp), clkarr(n, cp), su))
                # IDDRMODE DDRX1 captures at both clock edges (TD-built test design: TD checks ipad at the rise and
                # at the fall = half a period later, same window; TD's per-edge clock-pad columns lie inside our min:max)
                ioreg_win.append((ball, n, clknet(n, cp), min(d), max(d), portmin.get((n, cp), 0), clkarr(n, cp),
                                  su, hd, ("rise+fall" if pr.get("IDDRMODE") in ("DDRX1", "DDRX2") else "rise") +
                                  " vccio %s %s" % (padvccio(n), vsrc(n))))
                if pr.get("IDDRMODE") in ("DDRX1", "DDRX2"):
                    # library order: rise min, rise max, fall min, fall max of the data edge; the check at the ball of a
                    # pad with a delay element has no value per edge, so both edges take the whole window
                    b4, s4, h4 = libv(key), libv(IDFF_SU), libv(IDFF_HD)
                    edge_win.append((ball, n, clknet(n, cp), {
                        e: (min(d), max(d), su, hd) if n in delay_pads else
                        (min(b4[k:k + 2]), max(b4[k:k + 2]), max(s4[k:k + 2]), max(h4[k:k + 2]))
                        for e, k in (("rise", 0), ("fall", 2))}, portmin.get((n, cp), 0), clkarr(n, cp)))
            if pr.get("DO_DFFMODE") == "FF" and "osclk" not in iop[(n, "opad")] and (n, "osclk") not in IOREG_VOID:
                IOREG_NOARC.add((n, "opad"))   # the SDF writer refused a fallback: no row, VOID
                print("IOREG VOID: %s (%s) output register, no osclk -> opad IOPATH in the SDF" % (n, ball))
            elif pr.get("DO_DFFMODE") == "FF" and (n, "osclk") not in IOREG_VOID:
                # output register / ODDR -> ball: clock arrival at osclk + osclk -> opad (TD's own arc)
                pad_rows.append(("OUT", ball, "opad from %s (output register)" % clknet(n, "osclk"),
                                 clkarr(n, "osclk") + iop[(n, "opad")]["osclk"], None, 0, 0))
        for n, (b, ball) in pads.items():
            if n not in REGOUT_PAD:
                continue
            for (inst, p), (cp, su) in setup.items():
                pb = p.split("[")[0]
                el = cells[inst][1].get(pb, [])
                k = int(p[p.index("[") + 1:-1]) if "[" in p else 0
                if k >= len(el) or not isnet(el[k]):
                    continue
                a, _ = arrival(el[k], ("@pad", n))
                if a > -1e17:
                    pad_rows.append(("IN", ball, "%s.%s" % (inst, p), a + port.get((inst, p), 0), clknet(inst, cp),
                                     clkarr(inst, cp), su))
        doms = set((clknet(i, cp), fl) for (i, p), (cp, su) in setup.items() for fl in (False, True)) | \
            set(("@pad", n) for n in REGOUT_PAD)
        for n, (b, ball) in pads.items():
            if b not in ("bpad", "opad"):
                continue
            for ip in ("do[0]", "ts"):
                if PRM.get(n, {}).get({"do[0]": "DO_DFFMODE", "ts": "TO_DFFMODE"}[ip]) == "FF":
                    continue   # registered: the register -> ball row above
                el = cells[n][1].get(ip.split("[")[0], [])
                ob = next((x for x in ("bpad", "opad") if ip in iop[(n, x)]), None)
                if not el or not isnet(el[0]):
                    continue
                if ob is None:
                    print("IO VOID: %s (%s) %s connected, no %s -> ball IOPATH" % (n, ball, ip, ip))
                    continue
                for dom in doms:
                    a, _ = arrival(el[0], dom)
                    if a > -1e17:
                        src = dom[1] if dom[0] == "@pad" else "%s%s" % (dom[0], " (neg)" if dom[1] else "")
                        if dom[0] == "@pad":
                            src = pads[dom[1]][1]
                        pad_rows.append(("OUT", ball, "%s from %s" % (ip, src),
                                         a + port.get((n, ip), 0) + iop[(n, ob)][ip], None, 0, 0))
        worst = {}   # one row per (IN, ball, capture clock) / (OUT, ball, source): the worst arrival + endpoint count
        for r in pad_rows:
            ck = r[4] if r[4] is None or not re.match(r"x\d+y\d+_", r[4]) else "fabric"   # LUT-driven clocks (stock strobes)
            k = (r[0], r[1], ck if r[0] == "IN" else r[2])
            n0 = worst[k][1] + 1 if k in worst else 1
            worst[k] = (max(worst.get(k, (r, 0))[0], r, key=lambda x: x[3] - x[5]), n0)
        for r, cnt in sorted(worst.values(), key=lambda x: (x[0][0], x[0][1], -x[0][3])):
            print("%4d " % cnt, end="")
            print("%s %-14s %-60s arrival %8.3f ns%s" % (r[0], r[1], r[2][:60], r[3] / 1000,
                  "" if r[4] is None else "  capture clk %s arrival %.3f setup %.3f" % (r[4], r[5] / 1000, r[6] / 1000)))
        # input-register window at the ball vs the capture clock at its root (ns): the data must be stable from
        # su_ball before to hd_ball after the clock edge at the clock root (min / max arrivals from TD's min / max columns)
        # + the window vs the clock BALL when the clock root is a pad's di (its ipad -> di min / max in front of the
        # root): the pad budget (data ball vs clock ball); TD-built test design: TD rise setup -2.006 / hold 2.402 vs ours
        # -1.998 / 2.602 (conservative: min:max covers TD's per-edge clock-pad columns, hold uses the lib max)
        for ball, n, ck, dmn, dmx, cmn, cmx, su, hd, edges in sorted(ioreg_win):
            cpad = [i for i, (t, p) in cells.items() if t == "EG_PHY_PAD" and p.get("di", [""])[0] == ck
                    and "ipad" in iop.get((i, "di"), {})]
            atball = "" if len(cpad) != 1 else " | at clock ball %s: setup %.3f hold %.3f" % (
                cells[cpad[0]][1]["ipad"][0], (dmx - cmn - iopmin[(cpad[0], "di")]["ipad"] + su) / 1000,
                (cmx + iop[(cpad[0], "di")]["ipad"] - dmn + hd) / 1000)
            print("IOREG IN %-14s %s clk %s edges %s data %.3f..%.3f clk %.3f..%.3f setup %.3f hold %.3f -> window at clock "
                  "root: setup %.3f hold %.3f%s" % (ball, n, ck, edges, dmn / 1000, dmx / 1000, cmn / 1000, cmx / 1000,
                                                    su / 1000, hd / 1000, (dmx - cmn + su) / 1000, (cmx - dmn + hd) / 1000,
                                                    atball))
        for line in edge_lines(edge_win, routes):
            print(line)
        if IOREG_NOTE:
            print("IOREG clk routed, no register mode (not timed): %s" % " ".join(sorted(IOREG_NOTE)))
        # any IOREG VOID fails the run (the caller judges rc; a VOID pad's endpoints vanish)
        sys.exit(3 if IOREG_VOID or IOREG_NOARC or SLICE_VOID else 0)

    P0 = {}                                            # clock net -> (trunk min, trunk max): max of mins, min of maxes
    if A.clktree:
        TRK = json.load(open(A.clktree))
        tsink = collections.defaultdict(list)          # clock net -> sink prefix lists
        for key, pf in TRK.items():
            inst, cp = key.split(" ")
            if inst in cells:
                tsink[clknet(inst, cp)].append(pf)
        for net, pfs in tsink.items():
            k = 0
            while all(len(pf) > k for pf in pfs) and len({pf[k][0] for pf in pfs}) == 1:
                k += 1
            P0[net] = (max(pf[k - 1][1] for pf in pfs), min(pf[k - 1][2] for pf in pfs)) if k else (0, 0)

    unjudged = set()   # (instance, pin) no clock launches into, from the setup and the hold loop
    rows = []
    for spec in A.clock:
        dom, mhz = spec.split("=")
        T = 1e6 / float(mhz)
        for (inst, p), (cp, su) in setup.items():
            if clknet(inst, cp) != dom:
                continue
            pb = p.split("[")[0]
            el = cells[inst][1].get(pb, [])
            k = int(p[p.index("[") + 1:-1]) if "[" in p else 0
            if k >= len(el) or not isnet(el[k]):
                continue
            if unlaunched(el[k]):
                unjudged.add((inst, p))
            # per launch edge: same edge as the capture register -> T, opposite edge -> T / 2
            for fl in (False, True):
                a, _ = arrival(el[k], (dom, fl))
                if a < -1e17:
                    continue
                arr = a + port.get((inst, p), 0)
                req = (T if fl == ((inst in NEG) != ((inst, p) in CAPNEG)) else T / 2) + clkarr(inst, cp) - su
                # conservative slack: capture clock at its min column (portmin), no CRPR credit; TD takes the
                # capture clock at min + CRPR (TD-built test design report); ours at max would be 0.09-0.15 ns optimistic
                cons = req - clkarr(inst, cp) + portmin.get((inst, cp), clkarr(inst, cp)) - arr
                rows.append((req - arr, dom, T, inst, p, arr, clkarr(inst, cp), su, el[k], fl, cons))
    best_ = {}                                              # one row per endpoint: the worse launch edge
    for x in rows:
        k_ = (x[1], x[3], x[4])
        if k_ not in best_ or x[0] < best_[k_][0]:
            best_[k_] = x
    rows = sorted(best_.values())
    for spec in A.clock:
        dom, mhz = spec.split("=")
        r = [x for x in rows if x[1] == dom]
        if not r:
            print("%s: no register-to-register paths found" % dom)
            continue
        w = r[0]
        need = w[2] - w[0]                                  # period that makes the worst path pass
        print("%s @ %s MHz (T %.3f ns): %d endpoints, %d failing, worst slack %.3f ns, total negative %.1f ns, "
              "Fmax %.1f MHz" % (dom, mhz, w[2] / 1000, len(r), sum(1 for x in r if x[0] < 0), w[0] / 1000,
                                sum(x[0] for x in r if x[0] < 0) / 1000, 1e6 / need))
        wc = min(r, key=lambda x: x[10])
        print("%s conservative (capture clk at min, no CRPR): %d failing, worst slack %.3f ns at %s.%s" % (
            dom, sum(1 for x in r if x[10] < 0), wc[10] / 1000, wc[3], wc[4]))
        # TD model (TD-built test design report): capture clock at min + CRPR. Credit = the net-wide trunk max - min
        # (--clktree; smallest over the sinks); the pad cell min/max delta of TD's CRP is outside our clock frame (cancels).
        # TD-built test design: IDDR TD 8.459 / 8.476 / 8.549 vs ours 8.459 / 8.463 / 8.553, ODDR do[0] TD 8.704 / 8.809 vs ours 8.679 /
        # 8.784 (worst <= 0.004 ns optimistic). Information only: the gate stays conservative (no CRPR).
        if dom in P0:
            crp = P0[dom][1] - P0[dom][0]
            wt = min(r, key=lambda x: x[10])
            print("%s TD-model (capture clk at min + trunk CRPR %.3f ns): %d failing, worst slack %.3f ns at %s.%s" % (
                dom, crp / 1000, sum(1 for x in r if x[10] + crp < 0), (wt[10] + crp) / 1000, wt[3], wt[4]))
        for x in r[:A.top]:
            print("  slack %7.3f  %-12s %-8s data %.3f  capture clk %.3f  setup %.3f  cons %.3f" % (
                x[0] / 1000, x[3], x[4], x[5] / 1000, x[6] / 1000, x[7] / 1000, x[10] / 1000))
        for x in r[:A.paths]:
            print("  path to %s.%s (slack %.3f):" % (x[3], x[4], x[0] / 1000))
            for ln in path(x[8], (dom, x[9])):
                print("    " + ln)
            print("    %.3f  -> %s.%s (route %.3f)" % (x[5] / 1000, x[3], x[4], port.get((x[3], x[4]), 0) / 1000))
    for x in rows:                                          # --path-to SITE.PIN
        if "%s.%s" % (x[3], x[4]) in A.path_to:
            print("  path to %s.%s (slack %.3f, %s):" % (x[3], x[4], x[0] / 1000, x[1]))
            for ln in path(x[8], (x[1], x[9])):
                print("    " + ln)
            print("    %.3f  -> %s.%s (route %.3f)" % (x[5] / 1000, x[3], x[4], port.get((x[3], x[4]), 0) / 1000))
    # a new combinational loop must not hide behind the cut: count + nets (the latch endpoints print in the hold pass)
    print("LOOP cuts (setup arrival): %d on %d nets%s" % (sum(loopcut.values()), len(loopcut),
          (": " + " ".join("%s:%d" % x for x in loopcut.most_common(8))) if loopcut else ""))
    # hold / removal across the IO-register / fabric boundary: the IOL clock arrives 0.3-0.6 ns before the fabric clock
    # (TD-built test design: osclk/ipclk 1.46-1.71, slice clk 1.79-2.06), so IOL diq -> fabric is the hold-critical direction.
    # Conservative: launch clock at its min column + min IOPATH / PORT, capture clock at max + HOLD max, no CRPR.
    # Timed: every hold endpoint whose min path starts at an IO register, and every IO register endpoint (do / ts / rst).
    # comb-loop guard: a net met again while busy contributes nothing (exact at the loop entry: a path round the loop
    # is >= the entry's own arrival, delays >= 0); a net whose min hit a busy ancestor misses that ancestor's other paths
    # -> not memoized (recomputed when asked outside that loop). mloop[0] = loop hits below the current call.
    mmemo, mbusy, mloop, MLOOPN = {}, set(), [0], collections.Counter()


    hrows = []
    for spec in A.clock:
        dom, mhz = spec.split("=")
        T = 1e6 / float(mhz)
        for (inst, p), (cp, hd) in hold.items():
            if clknet(inst, cp) != dom:
                continue
            el = cells[inst][1].get(p.split("[")[0], [])
            k = int(p[p.index("[") + 1:-1]) if "[" in p else 0
            if k >= len(el) or not isnet(el[k]):
                continue
            if unlaunched(el[k]):
                unjudged.add((inst, p))
            for fl in (False, True):
                a, li = arrmin(el[k], (dom, fl))
                if a > 1e17 or (cells[inst][0] != "EG_PHY_PAD" and cells[li][0] != "EG_PHY_PAD"):
                    continue
                # same capture edge: hold vs the launching edge; opposite edge: the capture edge is T / 2 earlier.
                # CAPNEG (ODDR do[1]) rests on HYPOTHESIS: hold takes no T / 2 credit (min over both
                # hypotheses)
                same = fl == ((inst in NEG) != ((inst, p) in CAPNEG)) or (inst, p) in CAPNEG
                hrows.append((a + portmin.get((inst, p), 0) + (0 if same else T / 2) - clkarr(inst, cp) - hd,
                              dom, inst, p, li, a + portmin.get((inst, p), 0), clkarr(inst, cp), hd))
    # an IOL <-> fabric endpoint with SETUP but no HOLD arc is not hold-checked above -> VOID (optimistic otherwise)
    IOHOLD_NOARC = set()
    for spec in A.clock:
        dom = spec.split("=")[0]
        for (inst, p), (cp, _) in setup.items():
            if (inst, p) in hold or clknet(inst, cp) != dom:
                continue
            el = cells[inst][1].get(p.split("[")[0], [])
            k = int(p[p.index("[") + 1:-1]) if "[" in p else 0
            if k >= len(el) or not isnet(el[k]):
                continue
            for fl in (False, True):
                a, li = arrmin(el[k], (dom, fl))
                if a < 1e17 and (cells[inst][0] == "EG_PHY_PAD" or cells[li][0] == "EG_PHY_PAD"):
                    if (inst, p) not in IOHOLD_NOARC:
                        print("IOHOLD VOID: %s %s (%s) launched from %s: SETUP without HOLD arc" % (inst, p, dom, li))
                    IOHOLD_NOARC.add((inst, p))
    for spec in A.clock:
        dom = spec.split("=")[0]
        r = sorted(x for x in hrows if x[1] == dom)
        if r:
            print("%s hold IOL<->fabric (launch clk min, capture clk max, no CRPR): %d endpoints, %d failing, worst hold "
                  "slack %.3f ns" % (dom, len(r), sum(1 for x in r if x[0] < 0), r[0][0] / 1000))
            for x in r[:A.top]:
                print("  hold %7.3f  %-12s %-8s from %-20s data min %.3f  capture clk %.3f  hold %.3f" % (
                    x[0] / 1000, x[2], x[3], x[4], x[5] / 1000, x[6] / 1000, x[7] / 1000))
    HOLD_FAIL = sum(1 for x in hrows if x[0] < 0)
    print("LOOP cuts (IOL hold min arrival): %d on %d nets%s" % (sum(MLOOPN.values()), len(MLOOPN),
          (": " + " ".join("%s:%d" % x for x in MLOOPN.most_common(8))) if MLOOPN else ""))
    print("UNJUDGED: %d endpoints with no launch in any clock%s" % (len(unjudged),
          " (first: %s)" % " ".join("%s.%s" % x for x in sorted(unjudged)[:6]) if unjudged else ""))
    for spec in A.cross:                                    # untimed cross-clock paths, e.g. TDC ps -> ut_core
        ld, cd = spec.split("=")
        for (inst, p), (cp, su) in sorted(setup.items()):
            if clknet(inst, cp) != cd:
                continue
            pb = p.split("[")[0]
            el = cells[inst][1].get(pb, [])
            k = int(p[p.index("[") + 1:-1]) if "[" in p else 0
            if k >= len(el) or not isnet(el[k]):
                continue
            a, _ = arrival(el[k], (ld, False))
            if a < -1e17:
                continue
            arr = a + port.get((inst, p), 0)
            am, _ = arrmin(el[k], (ld, False))     # min corner: min data arrival (hold model) - capture clock at min
            dmin = am + portmin.get((inst, p), 0) - portmin.get((inst, cp), clkarr(inst, cp)) if am < 1e17 else float("nan")
            print("CROSS %s -> %s  %-12s %-8s d %-40s q %s  data %.3f  capture clk %.3f  delta %.3f%s" % (
                ld, cd, inst, p, el[k], ",".join(e for e in cells[inst][1].get("q", []) if isnet(e)), arr / 1000,
                clkarr(inst, cp) / 1000, (arr - clkarr(inst, cp)) / 1000, " neg" if inst in NEG else "") + "  min delta %.3f" % (dmin / 1000))
    HFAIL, HVOID = [], []
    if A.clktree:
        hmemo, UNTRAV, PADIN = {}, collections.Counter(), collections.Counter()
        hbusy, hloop = set(), [0]   # comb-loop guard as arrmin (derated delays still >= 0)

        def arrmin_h(net, dom):
            """derated min data arrival (ps) at net for launches by clock net dom, trunk removed; (value, launch inst)"""
            key = (net, dom)
            if key in hmemo:
                return hmemo[key]
            if key in hbusy:
                hloop[0] += 1
                return (1e18, None)
            hbusy.add(key)
            outer, hloop[0] = hloop[0], 0
            best = (1e18, None)
            d = drv.get(net)
            if d:
                inst, op = d
                base = op.split("[")[0]
                if base in REGOUT:
                    for cp in [i for i in iopmin[(inst, op)] if i in CLKPINS] or [REGOUT[base]]:
                        if cp in iopmin[(inst, op)] and clknet(inst, cp) == dom[0] and (inst in NEG) == dom[1]:
                            c2q = iop[(inst, op)][cp] if cells[inst][0] in HB_TYPES else iopmin[(inst, op)][cp]
                            v = HOLD_DERATE * (portmin.get((inst, cp), clkarr(inst, cp)) - P0.get(dom[0], (0, 0))[0] + c2q)
                            if v < best[0]:
                                best = (v, inst)
                elif base in ("f", "fx", "fco"):
                    for ip, dl in iopmin[(inst, op)].items():
                        pb = ip.split("[")[0]
                        el = cells[inst][1].get(pb, [])
                        k = int(ip[ip.index("[") + 1:-1]) if "[" in ip else 0
                        if k >= len(el) or not isnet(el[k]):
                            continue
                        a, li = arrmin_h(el[k], dom)
                        if a < 1e17 and a + HOLD_DERATE * (portmin.get((inst, ip), 0) + dl) < best[0]:
                            best = (a + HOLD_DERATE * (portmin.get((inst, ip), 0) + dl), li)
                elif cells[inst][0] == "EG_PHY_PAD" and base == "di":   # primary input: no launch by an internal clock
                    PADIN[inst] += 1                                     # (external input timing = the IOL checks above)
                else:
                    UNTRAV[(cells[inst][0], base)] += 1
            hbusy.discard(key)
            if not hloop[0] or not hbusy:   # partial min not memoized
                hmemo[key] = best
            hloop[0] += outer
            return best

        # per-pair CRPR (common path to the divergence point of the launch / capture pair).
        # The net-wide trunk above is only a fast lower bound; an endpoint failing it is re-judged over every launch register
        # of its cone with the common prefix of the two clock-pin routes (clk.json; same node = same delay on both sides).
        PF = {tuple(k.split(" ")): pf for k, pf in TRK.items()}
        cmemo = {}

        def cone_h(net, dom):
            """{(launch inst, clock pin): derated c2q + data min (ps) to net} for launches by clock net dom"""
            key = (net, dom)
            if key in cmemo:
                return cmemo[key]
            cmemo[key] = {}
            out = {}
            d = drv.get(net)
            if d:
                inst, op = d
                base = op.split("[")[0]
                if base in REGOUT:
                    for cp in [i for i in iopmin[(inst, op)] if i in CLKPINS] or [REGOUT[base]]:
                        if cp in iopmin[(inst, op)] and clknet(inst, cp) == dom[0] and (inst in NEG) == dom[1]:
                            c2q = iop[(inst, op)][cp] if cells[inst][0] in HB_TYPES else iopmin[(inst, op)][cp]
                            out[(inst, cp)] = min(out.get((inst, cp), 1e18), HOLD_DERATE * c2q)
                elif base in ("f", "fx", "fco"):
                    for ip, dl in iopmin[(inst, op)].items():
                        pb = ip.split("[")[0]
                        el = cells[inst][1].get(pb, [])
                        k = int(ip[ip.index("[") + 1:-1]) if "[" in ip else 0
                        if k >= len(el) or not isnet(el[k]):
                            continue
                        add = HOLD_DERATE * (portmin.get((inst, ip), 0) + dl)
                        for lk, v in cone_h(el[k], dom).items():
                            if v + add < out.get(lk, 1e18):
                                out[lk] = v + add
            cmemo[key] = out
            return out

        def common(lk, ck):
            """(min, max) clock delay of the common route prefix of launch / capture clock pins; (0, 0) without route data"""
            a = PF.get(lk) or PF.get((lk[0], PADCLK.get(lk[1], lk[1])))   # pad IO registers: SDF ipclk / osclk -> clk
            b = PF.get(ck) or PF.get((ck[0], PADCLK.get(ck[1], ck[1])))
            if not a or not b:
                NOROUTE[(lk if not a else ck)[0]] += 1
                return None
            k = 0
            while k < min(len(a), len(b)) and a[k][0] == b[k][0]:
                k += 1
            return (a[k - 1][1], a[k - 1][2]) if k else None

        NEXACT, NOROUTE = 0, collections.Counter()
        for spec in A.clock:
            dom, mhz = spec.split("=")
            T = 1e6 / float(mhz)
            r = []
            for (inst, p), (cp, hd) in hold.items():
                if clknet(inst, cp) != dom:
                    continue
                el = cells[inst][1].get(p.split("[")[0], [])
                k = int(p[p.index("[") + 1:-1]) if "[" in p else 0
                if k >= len(el) or not isnet(el[k]):
                    continue
                if (inst, cp) not in port:   # clkarr 0 = an optimistic capture clock -> VOID, not PASS
                    HVOID.append(("no-capture-port", "%s.%s" % (inst, cp)))
                    continue
                for fl in (False, True):
                    a, li = arrmin_h(el[k], (dom, fl))
                    if a > 1e17:
                        continue
                    same = fl == ((inst in NEG) != ((inst, p) in CAPNEG)) or (inst, p) in CAPNEG
                    cap = clkarr(inst, cp) - P0.get(dom, (0, 0))[1]
                    arr = a + HOLD_DERATE * portmin.get((inst, p), 0) + (0 if same else T / 2)
                    # exact per pair over the cone's launch registers (every endpoint: with the CLK_OCV clock term
                    # the trunk bound above is no longer a lower bound, it stays only as the no-route fallback)
                    NEXACT += 1
                    best = None
                    for lk, v in cone_h(el[k], (dom, fl)).items():
                        dat = v + HOLD_DERATE * portmin.get((inst, p), 0) + (0 if same else T / 2)
                        cmn = common(lk, (inst, cp))
                        if cmn is None:      # no provable common point: launch clock min x 0.5 vs capture max, no CRPR
                            lc, skew = HOLD_DERATE * portmin.get(lk, clkarr(*lk)), clkarr(inst, cp)
                        else:                # both non-common branches at one corner, CLK_OCV, worst of 0.5 x min / min / max
                            cm, cM = cmn
                            lnc = (portmin.get(lk, clkarr(*lk)) - cm, clkarr(*lk) - cM)
                            cnc = (portmin.get((inst, cp), clkarr(inst, cp)) - cm, clkarr(inst, cp) - cM)
                            skew = max((1 + CLK_OCV) * c - (1 - CLK_OCV) * l for c, l in (
                                (HOLD_DERATE * cnc[0], HOLD_DERATE * lnc[0]), (cnc[0], lnc[0]), (cnc[1], lnc[1])))
                            lc = 0
                        if best is None or lc + dat - skew - hd < best[0]:
                            best = (lc + dat - skew - hd, inst, p, lk[0], lc + dat, skew, hd)
                    if best is None:
                        HVOID.append(("no-launch-cone", "%s.%s" % (inst, p)))
                        continue
                    r.append(best)
                    continue
                    r.append((arr - cap - hd, inst, p, li, arr, cap, hd))
            r.sort()
            HFAIL += [x for x in r if x[0] < 0]
            print("%s HOLD (derate %.2f, CLK_OCV %.2f, trunk %.3f/%.3f ns): %d endpoint arcs, %d failing, worst %.3f ns" % (
                dom, HOLD_DERATE, CLK_OCV, P0.get(dom, (0, 0))[0] / 1000, P0.get(dom, (0, 0))[1] / 1000, len(r),
                sum(1 for x in r if x[0] < 0), r[0][0] / 1000 if r else float("nan")))
            for x in r[:A.top]:
                print("  hold %7.3f  %-12s %-8s from %-20s data %.3f  skew %.3f  hold %.3f" % (
                    x[0] / 1000, x[1], x[2], x[3], x[4] / 1000, x[5] / 1000, x[6] / 1000))
        print("HOLD per-pair judged %d endpoint arcs; pad inputs in cones (no launch): %s" % (
            NEXACT, " ".join("%s:%d" % x for x in sorted(PADIN.items())) or "none"))
        print("HOLD pairs without a clock route (no CRPR credit): %d (%s)" % (sum(NOROUTE.values()),
                                                                           " ".join(sorted(NOROUTE)[:8]) or "none"))
        for (ty, b), n in sorted(UNTRAV.items()):
            print("HOLD VOID driver %s.%s untraversed (%d cone hits)" % (ty, b, n))   # memoised cones count once
            HVOID.append((ty, b))
        # hold endpoints clocked by a net outside --clock would be neither FAIL nor VOID (silent non-coverage) -> VOID
        doms = {c.split("=")[0] for c in A.clock}
        # a LATCH slice on a non-clock enable is a latch group on a strobed enable net: reported, judged by the caller
        out = [(i, clknet(i, cp)) for (i, p), (cp, hd) in hold.items() if clknet(i, cp) not in doms | {None}]   # None: constant clock
        latch = collections.Counter(c for i, c in out if i in LATCH)
        print("HOLD LATCH endpoints on strobed enables: %d (%s)" % (sum(latch.values()),
              " ".join("%s:%d" % x for x in latch.most_common(8)) or "none"))
        outside = collections.Counter(c for i, c in out if i not in LATCH)
        for c in sorted(latch, key=str)[1:]:   # the design has ONE latch enable net (mb_dec, shared by all MultibootTrigger latches): a second latch enable net is not covered
            outside[c] += latch[c]
        print("HOLD VOID endpoints on clock nets outside --clock: %d (%s)" % (sum(outside.values()),
              " ".join("%s:%d" % x for x in outside.most_common(8)) or "none"))
        HVOID += [("outside-clock", str(c)) for c in outside]
        nop = [b for ty, b in HVOID if ty == "no-capture-port"]
        print("HOLD VOID endpoints without a capture clock PORT: %d (%s)" % (len(nop), " ".join(nop[:8]) or "none"))
    if A.tsv:
        with open(A.tsv, "w") as f:
            for x in rows:
                f.write("%.3f\t%s\t%s\t%s\t%.3f\t%.3f\t%.3f\n" % (x[0] / 1000, x[1], x[3], x[4], x[5] / 1000, x[6] / 1000,
                                                                 x[7] / 1000))
    # a net-driven hard-block input with neither a SETUP check nor an IOPATH in the SDF is no endpoint and no
    # path: VOID (learn its check), never silently untimed
    HB_IOPIN = collections.defaultdict(set)
    for (inst, o), d in iop.items():
        HB_IOPIN[inst] |= set(d)
    for e, ls in loads.items():
        for inst, p in ls:
            if cells[inst][0] in HB_TYPES and p not in CLKPINS and (inst, p) not in setup and p not in HB_IOPIN[inst]:
                HB_NOARC.add((inst, p))
                print("HB VOID: %s %s input %s driven by %s, no SETUP / IOPATH in the SDF" % (cells[inst][0], inst, p, e))
    if HB_NOARC:   # a hard-block launch without clk2q is optimistic: the gate fails
        print("HB VOID: %d hard-block bits (output without its clock IOPATH, input without SETUP / IOPATH) -> exit 3" % len(HB_NOARC))
        sys.exit(3)
    if HFAIL or HVOID:   # the full hold pass fails the gate
        print("HOLD FAIL: %d endpoint arcs below 0, %d untraversed driver kinds VOID -> exit 3" % (len(HFAIL), len(HVOID)))
        sys.exit(3)
    if HOLD_FAIL:   # a conservative IOL <-> fabric hold violation fails the gate
        print("HOLD FAIL: %d IOL <-> fabric hold endpoints below 0 -> exit 3" % HOLD_FAIL)
        sys.exit(3)
    if IOHOLD_NOARC:   # IOL <-> fabric endpoints without a HOLD arc = untimed hold
        print("IOHOLD VOID: %d IOL <-> fabric endpoints with SETUP but no HOLD arc -> exit 3" % len(IOHOLD_NOARC))
        sys.exit(3)
    if IOREG_VOID or IOREG_NOARC:   # VOID IO registers fail the gate (their endpoints are missing)
        print("IOREG VOID: %d pad pins (clock PORT missing / rst, ce untimeable), %d IO-register arcs missing -> exit 3" % (
            len(IOREG_VOID), len(IOREG_NOARC)))
        sys.exit(3)
    if SLICE_VOID:   # launches at arrival 0 are optimistic: the gate fails
        print("SLICE VOID: %d register slices without a clock PORT / clk -> q IOPATH -> exit 3" % len(SLICE_VOID))
        sys.exit(3)


if __name__ == "__main__":
    main()
