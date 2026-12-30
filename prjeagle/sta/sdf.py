#!/usr/bin/env python3
"""SDF writer for any decoded EG4X20 bitstream (from nextpnr, TD or a stock image): TD's TimingLib model applied to
the routing that is actually in the bitstream, instance/pin names of the netlist written by prjeagle.verilog.

Subcommands (python -m prjeagle.sta.sdf --db DB_DIR <cmd> ...):
  learn  TD.sdf TD.pnl TDROUTE.v NETLIST.v TILES/decoded.json -o IOP.json [--merge] [--checks CHECKS.json]
         cell IOPATH table: (cell type, configuration, in pin, out pin) -> TD's value, learned from a TD SDF; a key that
         gets several values (also against the table of --merge) keeps the envelope: smallest min, largest typ and max
         (iopath_envelope); a SETUP / HOLD key the worst one: largest max, see worst_triple
         (IOP.json / CHECKS.json are derived from vendor output: keep them out of a public repository)
  write  TILES/decoded.json NETLIST.v --iop IOP.json -o OUT.sdf [--checks CHECKS.json] [--report OUT.txt]
         PORT = routing delay per input pin (prjeagle.timing: pip class, _md, fanout bucket, rise/fall sums),
         IOPATH = the cell arcs of the table for the cell's configuration
  cmp    OUR.sdf TD.sdf TD.pnl TDROUTE.v NETLIST.v [--dump OUT.tsv]
         compare per pin (PORT) and per arc (IOPATH) with TD's SDF of the same bitstream

DB_DIR is the chip database directory (python -m prjeagle.importer): arch.txt, tilegrid.json, timing/timinglib.json.
Routing model: delay of a hop = wiredelay[class] at the fanout of its source node (used pips leaving it), classes from
prjeagle.timing.pip_class; SDF min = min(rise_min sum, fall_min sum), max = max(rise_max sum, fall_max sum). The
decoded routing is rebuilt as directed trees with the decoder's node rules (prjeagle.netlist) plus the hops that have
no bits: single-source muxes (clk -> clk_s, ce -> ce_s), centre-mux HPSPX -> HSPX, the csb links HPMX/VPMX -> VTK, and
the spine HSPX -> VPBX -> GCLK.
TD-built test design = a design built with TD and decoded, the reference for a rule.
"""
import argparse
import collections
import json
import os
import re
import sys

from .. import chipfacts, diffpads, netlist as NL, padtable, routing, timing as T

DB = None   # chip database directory, set by use_db()


def use_db(db_dir):
    """Chip database directory whose arch.txt / tilegrid.json / timing library every function below reads."""
    global DB
    DB = db_dir
    T.use_db(db_dir)


TYPES = {"MSLICE": "EG_PHY_MSLICE", "LSLICE": "EG_PHY_LSLICE", "PAD": "EG_PHY_PAD", "BRAM": "EG_PHY_BRAM",
         "EMB_32K": "EG_PHY_BRAM32K", "FIFO": "EG_PHY_FIFO", "DSP": "EG_PHY_MULT18", "PLL": "EG_PHY_PLL",
         "MBOOT": "EG_LOGIC_MBOOT"}
SIG_SKIP = re.compile(r"^(REG\d*_|SRMUX|CEMUX|CLKMUX|GSR|INIT|DFFMODE|INITVAL)")


def sdf_pin(p):
    m = re.match(r"^(\w+?)_(\d+)$", p)
    return "%s[%s]" % m.groups() if m else p


def signature(c):
    return ";".join("%s=%s" % (k, v) for k, v in sorted(c["params"].items()) if not SIG_SKIP.match(k))


CHK_DEFAULT = re.compile(r"^LSFXMUX[01]=LUTG$")


def signature_checks(c):
    """Configuration for SETUP / HOLD checks: every parameter but LUT / memory contents (the CE / SR
    muxes and register modes change the checks). LSFXMUXk=LUTG left out: default fx mux bits the decoder shows
    on TD halves (also without fx used) but not on ours; stock: 60 configurations learned with and without it, equal
    checks (= uarch td_signature_full)."""
    return ";".join(kv for kv in ("%s=%s" % (k, v) for k, v in sorted(c["params"].items()) if not k.startswith("INIT"))
                    if not CHK_DEFAULT.match(kv))


def load_checks(path):
    """A checks table with its keys in signature_checks form; a collapse to different values = error"""
    out = {}
    for k, v in json.load(open(path)).items():
        f = k.split("\t")
        f[1] = ";".join(x for x in f[1].split(";") if not CHK_DEFAULT.match(x))
        n = "\t".join(f)
        if out.setdefault(n, v) != v:
            raise SystemExit("load_checks %s: %s collapses to %s with %s != %s" % (path, k, n, v, out[n]))
    return out


# HARD BLOCK RULE (one rule, two implementations: = uarch td_hard_block): the worst learned value is no bound for a type whose
# internal registers move the delay by nanoseconds (DSP a / b SETUP 100 with input registers, 3663 without), so these types
# take the values of their exact key or none. What another key of the type has there is refused and counted at level "refused",
# and so is a used output a learned key has no line for (TD lists the outputs its learned design used: EMB_32K dob[9]): the cell
# is untimed there until its configuration is learned. An input with an arc to an output in the learned key is combinational
# in that configuration, TD asks for no check there (DSP with INPUTREGA only: b -> p): not refused.
HARD_BLOCKS = ("DSP", "FIFO", "EMB_32K", "BRAM")


def pad_delay(c):
    """a pad with a delay element (INDELMUX / OUTDELMUX, or an INDEL / OUTDEL field without its mux)"""
    p = c["params"]
    return c["type"] == "PAD" and any(str(p.get(k, 0)) != "0" or p.get(k + "MUX", "NODEL") != "NODEL" for k in ("INDEL", "OUTDEL"))


def word_pad(c):
    """a 1:4 input register (IDDRMODE DDRX2). It decodes without IN_DFFMODE=FF: isclk takes the bits at both edges, ipclk
    launches the four bits diq[0..3]"""
    return c["type"] == "PAD" and c["params"].get("IDDRMODE") == "DDRX2"


def exact_only(c):
    """Cells that take the values of their exact key or none: HARD_BLOCKS (HARD BLOCK RULE), and pads with a delay element.
    The delay taps move ipad -> di by 0.5 to 3.7 ns (TD: 2352 at INDEL 1, 5562 at 31, 1831 without a delay), so the key of a
    pad without them, or of another tap, is no bound. INDEL / OUTDEL are parameters, so signature() carries the value."""
    return c["type"] in HARD_BLOCKS or pad_delay(c)


def fallback_ok(c, pin, outs_used):
    """The configuration-free check fallback only where a register captures the pin: slice LUT input
    a..e[k] needs FF k used with D from F / FX (REGk_SD; an FX register takes both halves), mi[k] needs FF k used with
    D from MI (no REGk_SD) or an FX register (same rule as the uarch td_fallback_ok). fci needs a used q (TD
    writes no fci check on a carry slice without a register); MODE=DPRAM a..d = async read address: register rule."""
    if c["type"] in ("MSLICE", "LSLICE") and pin == "fci":
        return "q[0]" in outs_used or "q[1]" in outs_used
    m = re.match(r"^([a-e]|mi)\[([01])\]$", pin)
    if c["type"] not in ("MSLICE", "LSLICE") or not m:
        return True
    if str(c["params"].get("MODE", "")).strip() == "RAMW":     # RAM write port: inputs = RAM address / data
        return True
    k = int(m.group(2))
    sd = [str(c["params"].get("REG%d_SD" % j, "")).strip() for j in (0, 1)]
    fx = "FX" in sd
    if "q[%d]" % k not in outs_used:
        # an FX register takes both halves: its inputs of the other half are captured too while the FX register's own q is used
        # (TD, t_cov2: REG0_SD=FX, q[1] unused: SETUP / HOLD a[1] b[1] c[1] d[1] present)
        return any(sd[j] == "FX" and "q[%d]" % j in outs_used for j in (0, 1))
    return (sd[k] in ("F", "FX") or fx) if m.group(1) != "mi" else (sd[k] == "" or fx)


CLOCK_PINS = ("clk", "clka", "clkb", "clkr", "clkw")


def check_clocks(checks, ty, kind, pin):
    """The clock(s) of a hard-block input that no learned configuration has a check value for. A learned sibling of the same stem
    (dib: dia, rstb: rsta, bit index and a / b dropped) names it; else every clock the type has a check on (the log line is then
    given per clock, the one TD uses is among them)."""
    stem = re.sub(r"\[\d+\]$", "", pin).rstrip("ab") or pin
    stem_clk, all_clk = set(), set()
    for k in checks:
        t, _, kd, p, ec = k.split("\t")
        if t != ty:
            continue
        clk = ec.split(" ", 1)[1]
        all_clk.add(clk)
        if kd == kind and (re.sub(r"\[\d+\]$", "", p).rstrip("ab") or p) == stem:
            stem_clk.add(clk)
    return sorted(stem_clk or all_clk) or ["clk"]


def latch_sig(ty, sig, pin, has):
    """A latch has the checks of the same configuration as a flip-flop (TD SDF): an
    unlearned DFFMODE=LATCH signature is looked up as DFFMODE=FF / without DFFMODE (= the uarch check lookup)"""
    if (ty, sig, pin) in has or "DFFMODE=LATCH" not in sig.split(";"):
        return sig
    items = sig.split(";")
    for v in (";".join("DFFMODE=FF" if x == "DFFMODE=LATCH" else x for x in items),
              ";".join(x for x in items if x != "DFFMODE=LATCH")):
        if (ty, v, pin) in has:
            return v
    return sig


def relkey(pin, sig):
    """Settings that change a pin's check (second fallback level).
    RELKEY RULE (one rule, two implementations: = uarch/eg4.cc td_relkey, = td_fallback_order_test.py relkey): the bit
    index k of "pin[k]" is the whole decimal number inside the brackets (DSP a[11] -> 11, not the first digit 1); no
    index -> 0. A slice has k = 0 / 1 only; a DSP bit (k >= 2) finds no REGk_SD / LSFMUXk and keys on empty values."""
    d = dict(x.split("=", 1) for x in sig.split(";") if "=" in x)
    m = re.match(r"^(\w+?)(?:\[(\d+)\])?$", pin)
    base, k = (m.group(1), m.group(2) or "0") if m else (pin, "0")
    if base == "mi" or base in "abcde" and len(base) == 1:
        return "REG%s_SD=%s;LSFMUX%s=%s;MSFXMUX=%s" % (k, d.get("REG%s_SD" % k, ""), k, d.get("LSFMUX" + k, ""),
                                                      d.get("MSFXMUX", ""))
    if base == "sr":
        return "SRMUX=%s;CE1=%d" % (d.get("SRMUX", ""), d.get("CEMUX", "") == "1")   # CEMUX=1: 273, ce routed: 202
    if base == "ce":
        return "CEMUX=" + d.get("CEMUX", "")
    if base == "fci":
        # learned MSLICE RIPPLE: REG0 only -> 260 / -14, REG1 only -> 471 / -245; both registers: TD's SDF lists both arcs
        # (fci -> FF0 260 / -14 and fci -> FF1 471 / -245) under one name, learn keeps the worst (471 / -14). This key only
        # groups the fallback and does not tell REG0 only from both registers (the uarch relkey has the same key)
        return "REG0=%d" % ("REG0_SD" in d)
    return ""


def iop_key(c, i, o):
    """Table key; bit indices kept (adder bits differ), slice site parity kept (MSLICE/LSLICE pairs)."""
    return "%s\t%s\t%s\t%s" % (c["type"], signature(c), i, o)


# single-ended pad bits do not name the IO standard (TD IO-matrix builds: input bits equal for
# 1.8 / 2.5 / 3.3 V, LVCMOS33 8 mA == LVCMOS18 4 mA except LVCMOS18's slew bit), but TD's pad delay follows the
# standard (TD db: tarc_IBI_LVCMOS18 1843 vs tarc_IBI_LVCMOS33 1147). PAD IOPATH keys carry VCCIO=<v> for a non-3.3 V
# bank; 3.3 V keeps the plain key (all stock / own tables, every VCCIO group of the design drives 3.3 V-class bits).
def td_pad_vccio(tdroute):
    """TD instance -> VCCIO of its IOTYPE in route.v when not 3.3 V (no IOTYPE = TD default LVCMOS25)"""
    out = {}
    # escaped TD names (\g[0]$id_IN  ( -- IDDR / ODDR pads) = the SDF's g[0]$id_IN
    for m in re.finditer(r'EG_PHY_PAD\s*#\((.*?)\)\s*\n\s*\\?(\S+)\s+\(', open(tdroute).read(), re.S):
        t = re.search(r'\.IOTYPE\("(\w+)"\)', m.group(1))
        v = re.search(r'(12|15|18|25|33)', t.group(1) if t else "LVCMOS25").group(1)
        if v != "33":
            out[m.group(2)] = "%s.%s" % (v[0], v[1])
    return out


def pad_group(c):
    """VCCIO group (TD: left = banks 1+2, bottom 3+4, right 5+6, top 7+8) of a pad cell by its IO tile edge"""
    x, y = map(int, re.search(r"x(\d+)y(\d+)", c["tile"]).groups())
    return "L" if x == 0 else "R" if x == 40 else "B" if y == 0 else "T"


def decoded_vccio(nl):
    """VCCIO group -> '1.8' when a driven pad decodes LVCMOS18 with a slew term (every LVCMOS18 slew sets a bit,
    3.3 V-class outputs read as LVCMOS18/4 without one); groups with 3.3 V-class drivers or only inputs -> absent.
    HYPOTHESIS: 1.2 / 1.5 / 2.5 V groups are not detected (decoder IOTYPE unreliable for them, TD IO-matrix builds).
    LVCMOS33/25 MED slew has the LVCMOS18 4 mA SLOW bits: such a 3.3 V design reads 1.8 V (or a mixed group
    refusal) here -> pass its .adc (write --adc)."""
    g, cls = {}, collections.Counter()
    for c in nl.cells.values():
        if c["type"] == "PAD" and c["params"].get("MODE") in ("OUT", "BI"):
            p = c["params"]
            v = "1.8" if p.get("IOTYPE") == "LVCMOS18" and "SLEWRATE" in p else "3.3"
            cls[(pad_group(c), v)] += 1
            if v != "3.3":
                g[pad_group(c)] = v
    print("PAD VCCIO groups (driven pads):", " ".join("%s=%s:%d" % (k[0], k[1], n) for k, n in sorted(cls.items())))
    if any((k[0], "3.3") in cls for k in g.items()):
        raise SystemExit("sdf: VCCIO group with 1.8 V and 3.3 V-class drivers: %s" % sorted(cls.items()))
    return g


ADC_VOLT = {"LVDS25": "2.5", "LVDS33": "3.3", "LVCMOS12": "1.2", "LVCMOS15": "1.5", "LVCMOS18": "1.8", "LVCMOS25": "2.5", "LVCMOS33": "3.3",
            "LVTTL33": "3.3", "PCI33": "3.3"}


def adc_vccio(adc):
    """VCCIO group -> voltage (non-3.3 V only) from a TD .adc (IOSTANDARD per LOCATION ball): the decoded bits
    cannot tell LVCMOS33/25 MED slew from LVCMOS18 4 mA SLOW, so a design whose .adc is known (TD
    oracles) gives the standard. Do not pass an .adc whose LVCMOS18 / 4 entries stand for a LVCMOS33 8 mA SLOW pad (the
    decoder shows both alike). Mixed voltages in one group are refused."""
    pads = padtable.load_pads(chipfacts.arch_of(DB))
    xy = {}
    for p in pads:
        m = re.match(r"p([lrtb])(\d+)([a-d])$", p["pad"])
        if m and p["ball"] not in ("-", ""):
            xy[p["ball"].upper()] = padtable.SIDE_XY[m.group(1)](int(m.group(2)))
    text = open(adc).read()
    locs = re.findall(r"LOCATION\s*=\s*(\w+);\s*IOSTANDARD\s*=\s*(\w+)", text)
    nloc = len(re.findall(r"set_pin_assignment[^\n]*\bLOCATION\b", text))   # set_inst_assignment LOCATION = a site
    if nloc != len(locs):   # a pin LOCATION the pattern misses would drop its ball silently
        raise SystemExit("sdf: %s has %d pin LOCATION entries, %d with an IOSTANDARD right after" % (adc, nloc, len(locs)))
    g = collections.defaultdict(set)
    for ball, std in locs:
        if std not in ADC_VOLT:
            raise SystemExit("sdf: .adc IOSTANDARD %s (ball %s) has no voltage entry" % (std, ball))
        g[pad_group({"tile": "x%dy%d" % xy[ball.upper()]})].add(ADC_VOLT[std])
    mixed = {k: sorted(v) for k, v in g.items() if len(v) > 1}
    if mixed:
        raise SystemExit("sdf: .adc VCCIO group with mixed voltages: %s" % mixed)
    print("PAD VCCIO groups (.adc %s):" % adc, " ".join("%s=%s" % (k, min(v)) for k, v in sorted(g.items())))
    return {k: min(v) for k, v in g.items() if min(v) != "3.3"}


def is_lvds(iotype):
    return bool(set(str(iotype).split("|")) & set(diffpads.LVDS))


def with_vccio(c, v):
    """An LVDS pad gets no VCCIO term: LVDS25 and LVDS33 set the same bits and have the same delays in the speed model."""
    if is_lvds(c["params"].get("IOTYPE", "")):
        return c
    return dict(c, params=dict(c["params"], VCCIO=v)) if v else c


# ------------------------------------------------------------------------------------------------- decode side
def load_decode(decoded_path):
    arch = routing.Arch(chipfacts.arch_of(DB))
    tg = json.load(open(os.path.join(DB, "tilegrid.json")))
    nl = NL.Netlist(arch, json.load(open(decoded_path)), tg,
                    padtable.load_pads(chipfacts.arch_of(DB)))
    nl.db_dir = DB
    nl.build()
    return arch, tg, nl


CLOCK_GLOB = NL.CLOCK_GLOB   # one pattern with prjeagle.netlist add_clock_tiles (the ioclk / clkdiv wires were missing here)


def clock_node(tile):
    """Node naming of a clock tile's wires (prjeagle.netlist add_clock_tiles; its stored closure is late-bound)."""
    def node(w):
        w = w.lower()
        if w in ("gnd", "vdd") or CLOCK_GLOB.match(w):
            return ("G", w)
        return ("T", tile, w)
    return node


class Graph:
    """Directed routing edges: dst node -> (src node, [classes], src wire for md/fanout bookkeeping)."""

    def __init__(self, arch, tg, nl, lib):
        self.lib = lib
        self.par = {}
        self.arc_src = collections.Counter()           # used decoded pips leaving a node
        dec = nl.dec
        glob_fixed = {}
        for g in arch.groups[1:]:
            for dst, srcs in g["mux"].items():
                if len(srcs) == 1:
                    glob_fixed.setdefault(dst, srcs[0])
        self.n_arcs = 0
        for tile, dst, src, dn in nl.arcs:
            d = dec[tile]
            ty, x, y = d["type"], d["x"], d["y"]
            dl, sl = dst.lower(), src.lower()
            cls = []
            if ty in NL.ROUTING_TYPES:
                m = re.match(r"^gclk(\d+)$", sl)
                if m:
                    sn = nl.gclk_node(x, y, int(m.group(1)))
                    if x != 16:
                        cls.append("gclk:hspx_vpbx")
                    cls.append("gclk:vpbx_gclk")
                else:
                    sn = nl.src_node(x, y, sl)
                md = T.is_md_tile(x, y, sl)
                c = T.pip_class(sl, dl, md, lib)
                if c is not None and md and c not in lib["wire"]:
                    c = c[:-3]
                if c is not None:
                    cls.append(c)
            elif tile in nl.clock_tiles:
                node = clock_node(tile)
                sn = node(sl)
                c = T.pip_class(sl, dl, False, lib)
                if c is not None:
                    cls.append(c)
            elif ty.startswith("iol_"):
                ms = re.match(r"^[io][sp]clkswi(\d)$", dl)
                site = int(ms.group(1)) if ms else -1
                cell = next((c for c in nl.cells.values() if c["type"] == "PAD" and c["tile"] == tile and
                             c["site"] == site), None)
                if sl.startswith("clk") and cell:
                    sn = tuple(cell["pins"]["clk"][0])
                elif sl.startswith("iogclk"):
                    sn = nl.gclk_node(x, y, int(sl[6:]))
                    cls += (["gclk:hspx_vpbx"] if x != 16 else [])
                    # left / right IOLs: iogclkN <- iovpbxNb|t <- vpbxN (arch; the chip database generator), no
                    # vpbx_gclk hop; TD-built test design (x0y54_iovpbx0b.x0y4x_iogclk0): ipclk/osclk 1456:1711 =
                    # spine to VPBX exactly (iovpbx hop 0 ps: left + right seen; TD-built test design: 14 pads right/bottom/top = TD).
                    # bottom / top: iogclk <- gclk of a routing column (gclk_to_io) -> the gclk hop stays.
                    if ty not in ("iol_quad_l", "iol_quad_r"):
                        cls.append("gclk:vpbx_gclk")
                else:
                    continue
            else:
                continue
            self.add(tuple(dn) if isinstance(dn, list) else dn, sn, cls, decoded=True)
            self.n_arcs += 1
        # bit-less hops
        routing_xy = {(d["x"], d["y"]) for d in dec.values() if d["type"] in NL.ROUTING_TYPES}
        fixed = {d: s[0] for d, s in arch.route.items() if len(s) == 1}
        self.fixed = {}
        for (x, y) in routing_xy:
            for dst, src in fixed.items():
                c = T.pip_class(src, dst, False, lib)
                self.fixed[(x, y, dst)] = ((x, y, src), [c] if c else [])
        for tile, (gs, _) in nl.clock_tiles.items():
            node = clock_node(tile)
            for g in gs:
                for dst, srcs in arch.groups[g]["mux"].items():
                    if len(srcs) == 1 and node(dst) not in self.par:
                        c = T.pip_class(srcs[0], dst, False, lib)
                        self.fixed[node(dst)] = (node(srcs[0]), [c] if c else [])
        # ctmux HPSPXn without a decoded source = VTK0 (all-zero encoding, prjeagle.netlist)
        for tile, (gs, _) in nl.clock_tiles.items():
            node = clock_node(tile)
            d = dec[tile]
            if d["type"].startswith("gclk_ctmux"):
                for k in range(16):
                    if node("hpspx%d" % k) not in self.par:
                        self.fixed.setdefault(node("hpspx%d" % k), (node("vtk0"), ["gclk:vtk_hpspx"]))
            # fabric clocks entering premux / centre mux through block ports (no delay in TD)
            if d["type"].startswith("gclk_premux"):
                bid = arch.block_id["gclk_premux_lr" if d["type"][-1] in "lr" else "gclk_premux_tb"]
                for i in range(4):
                    wire, dx, dy = arch.ports[bid][0]["pibclk_%d" % i][0]
                    self.fixed[node("pibclk%d" % i)] = (NL.rnode(d["x"] + dx, d["y"] + dy, wire), [])
            elif d["type"].startswith("gclk_ctmux"):
                bid = arch.block_id["gclk_ctmux"]
                for i in range(2):
                    wire, dx, dy = arch.ports[bid][0]["pibclk_%d" % i][0]
                    for hb in "bt":
                        self.fixed[node("pibclk%s%d" % (hb, i))] = (NL.rnode(d["x"] + dx, d["y"] + dy, wire), [])
        for cn, c in nl.cells.items():
            if c["type"] == "PLL":
                for p_, (node_, d_) in c["pins"].items():
                    m = re.match(r"^clkc_(\d)$", p_)
                    if m and d_ == "out":
                        self.fixed[("G", "%s_clkc%s" % (cn, m.group(1)))] = (tuple(node_), [])
            if c.get("clock_pad"):
                self.fixed[("G", c["clock_pad"])] = (tuple(c["pins"]["di"][0]), [])
        for dst, src in glob_fixed.items():
            if ("G", dst) not in self.par:
                c = T.pip_class(src, dst, False, lib)
                self.fixed.setdefault(("G", dst), (("G", src), [c] if c else []))

    def add(self, dn, sn, cls, decoded):
        self.par[dn] = (sn, cls)
        if decoded:
            self.arc_src[sn] += 1

    def parent(self, n):
        if n in self.par:
            return self.par[n]
        return self.fixed.get(n)


def ff_used(nl, c):
    """A slice clock / ce / sr pin is a real sink only when the slice has a register in use (or is a RAMW write
    port): the decoder attaches every clk_s<n> behind a used tile clock, TD routes only the clocked slices."""
    if c["type"] not in ("MSLICE", "LSLICE"):
        return True
    for q in ("q_0", "q_1"):
        if q in c["pins"] and nl.nets.get(nl.uf.find(tuple(c["pins"][q][0])), {}).get("sinks"):
            return True
    return c["params"].get("MODE") == "RAMW"          # DPRAM MSLICEs write with the RAMW slice's clock


# netlist register clock pins (= prjeagle.sta.analyze CLKPINS). Pads: clk, or ipclk / osclk when the IO register is clocked through
# the ipclkswi / osclkswi node ODDR pads on osclk had no clock-tree route -> no CRPR credit)
CLOCK_PINS = ("clk", "clka", "clkb", "clkr", "clkw", "ipclk", "osclk", "isclk")
ROUTE_LINE = "  // CLOCK ROUTE "   # SDF comment: cell, clock pin, JSON list of route_ports' trunk entries


def pad_clock_root(nl, n):
    """A global clock root node of a pad-fed clock: ('G', 'gckio<s>_<k>') or ('G', 'gclkio<s>_<k>')."""
    return isinstance(n, tuple) and len(n) == 2 and n[0] == "G" and re.match(r"^gcl?kio[lrtb]_\d$", n[1]) is not None


def route_ports(arch, tg, nl, lib):
    """{(cell, sdf pin): (min, max, [(cls, fanout)])} for every input pin whose route reaches its driver."""
    g = Graph(arch, tg, nl, lib)
    drv = {}
    for cn, c in nl.cells.items():
        for p, (node, d) in c["pins"].items():
            if d == "out":
                drv[tuple(node) if isinstance(node, list) else node] = (cn, p)
    paths = {}
    drv_class = {}   # union-find class of a driver's output net -> that driver's own node
    for node in drv:
        drv_class.setdefault(nl.uf.find(node), node)
    used_fixed = collections.Counter()
    seen_fixed = set()
    stat = collections.Counter()


    for cn, c in nl.cells.items():
        for p, (node, d) in c["pins"].items():
            if d != "in":
                continue
            if p in ("clk", "ce", "sr") and not ff_used(nl, c):
                stat["slice %s pin without a register in use (skipped)" % p] += 1
                continue
            n = tuple(node) if isinstance(node, list) else node
            hops = []
            guard = 0
            while n not in drv and guard < 200:
                guard += 1
                pr = g.parent(n)
                if pr is None:
                    # the walk ends on a node that has no routing parent: a clock-pad node (gckio<s>_<k> merged with the pad's
                    # gclkio<s>_<k> and its di output, prjeagle.netlist add_gckio_default) is the pad's own output net
                    dn = drv_class.get(nl.uf.find(n)) if pad_clock_root(nl, n) else None
                    if dn is not None:
                        n = dn
                    break
                sn, cls = pr
                hops.append((sn, n, cls, n not in g.par))
                n = sn
            if n not in drv:
                stat["no driver reached"] += 1
                continue
            if not hops:
                stat["direct (no hop)"] += 1
                continue
            paths[(cn, p)] = hops
            for sn, dn, cls, fx in hops:
                if fx and (sn, dn) not in seen_fixed:
                    seen_fixed.add((sn, dn))
                    used_fixed[sn] += 1
    out = {}
    trunk = {}   # clock pins: route from the driver as [node, prefix min, prefix max] per hop (CRPR common path),
                 # then the wire classes of the hop and the four prefix sums rise min, rise max, fall min, fall max
    for k, hops in paths.items():
        hs = []
        desc = []
        pfx = []
        for sn, dn, cls, fx in reversed(hops):
            fo = g.arc_src[sn] + used_fixed[sn]
            for c in cls:
                hs.append(T.wire_delay(lib, c, fo))
                desc.append("%s/%d" % (c, fo))
            if k[1] in CLOCK_PINS:
                pmn, _, pmx = T.path_delay(hs) if hs else (0, 0, 0)
                pfx.append([str(dn), pmn, pmx, list(cls), *(sum(h[k] for h in hs) for k in range(4))])
        mn, _, mx = T.path_delay(hs) if hs else (0, 0, 0)
        out[(k[0], sdf_pin(k[1]))] = (mn, mx, desc)
        if pfx:
            trunk["%s %s" % (k[0], sdf_pin(k[1]))] = pfx
        stat["routed"] += 1
    return out, stat, trunk


# ------------------------------------------------------------------------------------------------- TD SDF side
def read_sdf(path):
    sdf = open(path).read()
    cells = []
    for m in re.finditer(r'\(CELL\s*\(CELLTYPE "(\w+)"\)\s*\(INSTANCE (\S+?)\)(.*?)\n  \)', sdf, re.S):
        ty, inst, body = m.group(1), m.group(2).replace('\\', ''), m.group(3)
        port = {p: tuple(int(x) for x in v.split(":")) for p, v in re.findall(r'\(PORT (\S+) \(([-\d:]+)\)\)', body)}
        iop = {}
        for i, o, v in re.findall(r'\(IOPATH (?:\((?:posedge|negedge) )?(\S+?)\)? (\S+) \(([-\d:]+)\)', body):
            iop[(i, o)] = tuple(int(x) for x in v.split(":"))
        cells.append((ty, inst, port, iop))
    return cells


def td_to_ours(cells, pnl, tdroute, netlist, names=False):
    """TD instance names -> our netlist names (as sdf2dly.py)."""
    t = open(pnl).read()
    loc = {}
    for n, mdl, l in re.findall(r'instance "([^"]+)"\s*\{\s*model (\w+);(?:(?!instance ").)*?location (\w+);', t, re.S):
        loc[n] = (mdl, l)
    tdr = open(tdroute).read()
    tdpad = {}
    # bus pads: TD route.v writes .opad(o[18]) (inputs i_2), decoded netlists o_18 -> one form
    padname = lambda m: re.sub(r"\[(\d+)\]$", r"_\1", m.group(1).lstrip("\\").strip())
    padre = r'\.(?:ipad|opad|bpad)\(([\\\w\[\] ]+)\)'
    for m in re.finditer(r'EG_PHY_PAD\s*#\(.*?\)\s*\n\s*\\?(\S+)\s+\((.*?)\);', tdr, re.S):   # escaped names
        pm = re.search(padre, m.group(2))
        if pm:
            tdpad[m.group(1)] = padname(pm)
        else:
            pm = re.search(r'\.di\((\w+)_pad\)', m.group(2))
            if pm:
                tdpad[m.group(1)] = pm.group(1)
    net = open(netlist).read()
    ours, ourpad = set(), {}
    for m in re.finditer(r'\n  (EG_PHY_\w+)(\s*#\(.*?\))?\s*\n\s*(\S+) \((.*?)\);', net, re.S):
        ours.add(m.group(3))
        if m.group(1) == 'EG_PHY_PAD':
            pm = re.search(padre, m.group(4))
            if pm:
                ourpad[padname(pm)] = m.group(3)
    out = {}
    for ty, inst, port, iop in cells:
        if ty == 'EG_PHY_PAD':
            o = inst if inst in ours else ourpad.get(tdpad.get(inst))
        elif inst in loc and loc[inst][0] == 'mult18':                    # multipliers by location
            o = 'dsp_' + loc[inst][1]
        elif inst in loc and loc[inst][0] in ('emb', 'emb32k', 'fifo'):   # TD may move a block RAM away from the
            o = 'emb_' + loc[inst][1]                                    # site its name says (deep image 32K RAMs)
        elif inst in loc and loc[inst][0] in ('lslice', 'mslice'):
            o = 'x%sy%s_s%s' % re.match(r'x(\d+)y(\d+)_(\d+)$', loc[inst][1]).groups()
        else:
            o = inst
        if o in ours:
            out[o] = (ty, port, iop)
            if names:
                out[inst] = o
    if names:
        return {k: v for k, v in out.items() if isinstance(v, str)}
    return out


# ------------------------------------------------------------------------------------------------- commands
def worst_triple(values):
    """The one triple a table keeps when a key got several: the largest max column (ties: larger typ, then min), one real
    triple, min and typ stay the ones of the same entry. SETUP and IOPATH: the slowest; HOLD: the largest hold value,
    the one that asks for the most data delay. Independent of the order the values come in."""
    return max(values, key=lambda v: (v[2], v[1], v[0]))


def iopath_envelope(values):
    """The one triple a table keeps for an IOPATH key that got several values: smallest min, largest typ and max (the ENVELOPE
    RULE of widen). worst_triple keeps the whole triple of the slowest entry, whose min can be larger than the min of another
    entry of the key and then hides a hold violation. SETUP / HOLD keys stay on worst_triple (their max column is the check).
    Independent of the order the values come in."""
    acc = None
    for v in values:
        acc = widen(acc, v)
    return acc


def cmd_learn(a):
    _, _, nl = load_decode(a.decoded)
    td = td_to_ours(read_sdf(a.sdf), a.pnl, a.tdroute, a.netlist)
    pv = td_pad_vccio(a.tdroute)   # non-3.3 V pads of the TD build
    vccio = {o: pv[i] for i, o in td_to_ours([(t, i, {}, {}) for t, i, _, _ in read_sdf(a.sdf)], a.pnl, a.tdroute,
                                             a.netlist, names=True).items() if i in pv}
    tab = json.load(open(a.o)) if a.merge and os.path.exists(a.o) else {}
    vals = collections.defaultdict(collections.Counter)
    for k, v in tab.items():
        vals[k][tuple(v)] += 1   # an old table entry is one more value of its key, the worst one is kept
    n = 0
    for cn, c in nl.cells.items():
        if cn not in td:
            continue
        for (i, o), v in td[cn][2].items():
            vals[iop_key(with_vccio(c, vccio.get(cn)), i, o)][v] += 1
            n += 1
    conf = {k: c for k, c in vals.items() if len(c) > 1}
    out = {k: list(iopath_envelope(c)) for k, c in vals.items()}
    json.dump(out, open(a.o, "w"), indent=0, sort_keys=True)
    if a.checks:
        # TD's SETUP / HOLD checks per (type, configuration, data pin, clock edge)
        ck = load_checks(a.checks) if a.merge and os.path.exists(a.checks) else {}
        cv = collections.defaultdict(collections.Counter)
        for k, v in ck.items():
            cv[k][tuple(v)] += 1
        sdf = open(a.sdf).read()
        chk = {}
        for m in re.finditer(r'\(CELL\s*\(CELLTYPE "(\w+)"\)\s*\(INSTANCE (\S+?)\)(.*?)\n  \)', sdf, re.S):
            chk[m.group(2).replace("\\", "")] = re.findall(
                r"\((SETUP|HOLD) (\S+) \((posedge|negedge) (\S+)\) \(([-\d:]+)\)\)", m.group(3))
        rev = {}
        for ty, inst, port, iop in read_sdf(a.sdf):
            rev[inst] = inst
        tdmap = td_to_ours([(t, i, {}, {}) for t, i, _, _ in read_sdf(a.sdf)], a.pnl, a.tdroute, a.netlist, names=True)
        for inst, o in tdmap.items():
            c = nl.cells.get(o)
            if c is None:
                continue
            for kind, pin, edge, clk, v in chk.get(inst, []):
                cv["%s\t%s\t%s\t%s\t%s %s" % (c["type"], signature_checks(with_vccio(c, vccio.get(o))), kind, pin, edge, clk)][
                    tuple(int(x) for x in v.split(":"))] += 1
        cout = {k: list(worst_triple(c)) for k, c in cv.items()}
        json.dump(cout, open(a.checks, "w"), indent=0, sort_keys=True)
        cconf = {k: c for k, c in cv.items() if len(c) > 1}
        print("checks: %d keys (%d with more than one value, the worst kept)" % (len(cout), len(cconf)))
        for k, c in list(cconf.items())[:20]:
            print("  conflict", k, "kept", cout[k], "of", sorted(c))
    print("learned %d IOPATH entries -> %d keys (%d with more than one value, the envelope kept)" % (n, len(out), len(conf)))
    for k, c in list(conf.items())[:20]:
        print("  conflict", k, "kept", out[k], "of", sorted(c))


def check_worst(checks):
    """Fallback for a configuration without a check for a routed input (TD lists checks only for the inputs its learned
    design routed): worst case per (type, kind, pin, clock) = the largest max column over all learned keys
    (max setup, max hold), independent of key order -- the uarch's timing rule, so nextpnr's STA and this SDF see the same endpoints.
    A learned 0 is a check like any other (EMB_32K: every hold is 0) and larger than a negative hold.
    Returns (chk_has {(type, sig, pin)}, chk_gen {(type, kind, pin, clk)[+ relkey] -> triple})."""
    chk_has = set()
    chk_gen = {}
    for k in sorted(checks):
        ty_, sig_, kind_, pin_, clk_ = k.split("\t")
        chk_has.add((ty_, sig_, pin_))
        for g in ((ty_, kind_, pin_, clk_), (ty_, kind_, pin_, clk_, relkey(pin_, sig_))):   # second level: relkey
            if g not in chk_gen or checks[k][2] > chk_gen[g][2]:
                chk_gen[g] = checks[k]
    return chk_has, chk_gen


def widen(acc, v):
    """ENVELOPE RULE (one rule, two implementations: = uarch td_widen): an IOPATH value that stands for several learned keys is
    their smallest min and largest typ / max, never the triple of one key: the slowest key's min (DSP clk -> p 3291 of a key
    without the output register, 791 with it) hides a hold violation. acc None = the first key."""
    return tuple(v) if acc is None else (min(acc[0], v[0]), max(acc[1], v[1]), max(acc[2], v[2]))


def gen_class(settings):
    """Which pads a PAD key serves as a fallback, from its settings {"K=V"}: "LVDS" = LVDS pads, "VCCIO=<v>" = single-ended pads
    of a bank at that voltage, "" = the other pads (and every cell that is no pad). One class never widens another: a 2.5 V
    output is 0.8 ns slower than the slowest 3.3 V one, an LVDS output 0.8 ns faster than the fastest."""
    kv = dict(x.split("=", 1) for x in settings if "=" in x)
    return "LVDS" if is_lvds(kv.get("IOTYPE", "")) else "VCCIO=" + kv["VCCIO"] if "VCCIO" in kv else ""


def gen_key(ty, cls, i, o):
    return "%s|%s|%s" % (ty + (":" + cls if cls else ""), i, o)


def gen_worst(tab):
    """Generic IOPATH fallback per (type, in, out) without configuration: the envelope (widen) of all its keys in the
    table, the uarch's td_iop_generic rule (td_load), independent of key order. The keys of pads are kept apart by gen_class.
    gen = exact pins as the uarch keys it; gen_col = the same with bit indices collapsed [n] -> [*], used only for a pin
    the table has no exact key for (prjeagle.sta.sdf only; the uarch writes no arc there).
    Returns (gen, gen_col, sub); sub = (type, in, out) -> [(settings, value)] in key order (= the uarch IOPATH list)."""
    gen = {}
    gen_col = {}
    sub = collections.defaultdict(list)
    for k, v in sorted(tab.items()):
        ty, sig, i, o = k.split("\t")
        e = {x for x in sig.split(";") if x}
        sub[(ty, i, o)].append((e, v))
        cls = gen_class(e) if ty == "PAD" else ""
        for d_, gk_ in ((gen, gen_key(ty, cls, i, o)),
                        (gen_col, gen_key(ty, cls, re.sub(r"\[\d+\]", "[*]", i), re.sub(r"\[\d+\]", "[*]", o)))):
            d_[gk_] = widen(d_.get(gk_), v)
    return gen, gen_col, sub


def cmd_write(a):
    arch, tg, nl = load_decode(a.decoded)
    lib = T.load(DB)
    ports, stat, trunk = route_ports(arch, tg, nl, lib)
    if a.clktree:
        json.dump(trunk, open(a.clktree, "w"), indent=0, sort_keys=True)
    gvcc = adc_vccio(a.adc) if a.adc else decoded_vccio(nl)   # a given .adc wins over the bit guess
    vcc = lambda e: {x for x in e if x.startswith("VCCIO=")}
    tab = T.srmode_fill(json.load(open(a.iop)))[0]   # same fill as the uarch table writer (prjeagle.uarch_timing)
    checks = load_checks(a.checks) if a.checks else {}
    chk_has, chk_gen = check_worst(checks)
    gen, gen_col, sub = gen_worst(tab)
    net = open(a.netlist).read()
    ours = {}
    for m in re.finditer(r'\n  (EG_PHY_\w+|EG_LOGIC_\w+)(\s*#\(.*?\))?\s*\n\s*(\S+) \((.*?)\);', net, re.S):
        ours[m.group(3)] = m.group(1)
    byc = collections.defaultdict(dict)
    for (cn, p), (mn, mx, _) in ports.items():
        byc[cn][p] = (mn, mx)
    # IOPATH: which (in, out) pairs exist for a cell type comes from the table keys of the same type
    pairs = collections.defaultdict(set)
    for k in tab:
        ty, sig, i, o = k.split("\t")
        pairs[(ty, sig)].add((i, o))
    pairs_ty = collections.defaultdict(set)
    for (ty, sig), s in pairs.items():
        pairs_ty[ty] |= s
    istat = collections.Counter()
    fbk = collections.Counter()   # which (type, signature, in, out) took the (type, pins) fallback
    fbc = {}   # one cell per check-fallback signature (a design to build with TD)
    fbi = collections.defaultdict(set)   # (level, cell type) -> instances that took that level (FALLBACK instances lines)
    lines = ['(DELAYFILE', '  (SDFVERSION "3.0")', '  (DESIGN "%s")' % os.path.basename(a.netlist),
             '  (VENDOR "prjeagle.sta.sdf (TD TimingLib model)")', '  (DIVIDER .)', '  (TIMESCALE 1 ps)']
    for cn, c in sorted(nl.cells.items()):
        if cn not in ours:
            continue
        ty = TYPES.get(c["type"], ours[cn])
        if c["type"] == "PAD":
            c = with_vccio(c, gvcc.get(pad_group(c)))   # bank voltage into the key
        sig = signature(c)
        exact_kind = "delay pad" if c["type"] == "PAD" else "hard block"
        body = []
        pv = dict(byc.get(cn, {}))
        x2 = word_pad(c)

        def driven(node):
            dr = nl.nets.get(nl.uf.find(tuple(node)), {}).get("drivers", [])
            return any(x[0] != "const" for x in dr)
        own_ipclk = "ipclk" in c["pins"] and driven(c["pins"]["ipclk"][0])
        if c["type"] == "PAD" and "clk" in pv and "ipclk" not in pv and (x2 and not own_ipclk or "ipclk" in c["pins"] and
                nl.uf.find(tuple(c["pins"]["ipclk"][0])) == nl.uf.find(tuple(c["pins"]["clk"][0]))):
            # ipclk mux on its default source clk (prjeagle.netlist): TD writes the clk-pin arrival as PORT ipclk
            # (TD-built test design x0y41_0: TD ipclk 1606:1874 = our clk route)
            pv["ipclk"] = pv.pop("clk")
        for p, (mn, mx) in sorted(pv.items()):
            body.append('      (PORT %s (%d:%d:%d))' % (p, mn, mx, mx))
        # TD lists IOPATHs only between routed inputs and used outputs
        outs_used = {sdf_pin(p) for p, (node, d) in c["pins"].items()
                     if d == "out" and nl.nets.get(nl.uf.find(tuple(node)), {}).get("sinks")}
        # the pad port follows MODE as in prjeagle.verilog (BI = bpad: TD do/ts -> bpad, bpad -> di)
        padpin = {"IN": "ipad", "OUT": "opad"}.get(c["params"].get("MODE"), "bpad") if c["type"] == "PAD" else "opad"
        outs_used.add(padpin)
        # routed inputs; plus the bit-less connections (carry fci, IO register clocks) when driven
        # fci of a chain head is a false input: fco -> fci is hardwired to the slice below (another adder's
        # last fco), but the head's half 0 (the nextpnr ADD_CARRY legalisation) has propagate = LUT0 bits 12..15 all 0, so the
        # carry out is the generate term and fci reaches no output while half 0's sum f[0] is unused and unregistered (HYPOTHESIS:
        # fco = p ? fci : g, the legalisation encoding); without this, worst paths crossed two
        # adders this way. The LUT of half 0's f[0] sum is LUT0 in an MSLICE, LUTF0 in an LSLICE (all 0 = not in mem)
        lut0 = c.get("mem", {}).get("LUTF0" if c["type"] == "LSLICE" else "LUT0", 0)
        head = (c["type"] in ("MSLICE", "LSLICE") and not lut0 & 0xF000
                and not os.environ.get("PRJEAGLE_SDF_NEG_FCIHEAD")     # negative test: the false fci arcs come back
                and "f[0]" not in outs_used
                and not ("q[0]" in outs_used and str(c["params"].get("REG0_SD", "")).strip() == "F"))
        ins = set(byc.get(cn, {})) | {sdf_pin(p) for p, (node, d) in c["pins"].items() if d == "in" and driven(node)
                                       and (p == "fci" and not head or p.endswith("clk") and p != "clk")}
        iops = []
        cand = pairs.get((c["type"], sig)) or pairs_ty.get(c["type"], set())
        if x2:   # all four outputs, also those no key of the table names: an arc without a value is refused by name
            ins |= {"ipclk"}
            cand = cand | {("ipclk", "diq[%d]" % k) for k in range(4)}
        full = {"%s=%s" % (k_, str(v_).rstrip(" ")) for k_, v_ in c["params"].items() if not k_.startswith("INIT")}
        own = set(full)   # the cell's own settings (before the PULLMODE widening)
        if c["type"] == "PAD":   # TD db: no pad arc is selected by PULLMODE (attrs MODE/IOTYPE/DRIVE/SLEWRATE/regs)
            full |= {"PULLMODE=%s" % m for m in ("NONE", "PULLUP", "PULLDOWN", "KEEPER")}
        for i, o in sorted(cand):
            if o not in outs_used or i != padpin and i not in ins:
                continue
            k = "%s\t%s\t%s\t%s" % (c["type"], sig, i, o)
            if k in tab:
                v = tab[k]
                istat["exact configuration"] += 1
            elif exact_only(c):   # exact key or no arc
                istat["%s arc refused (no learned configuration)" % exact_kind] += 1
                fbk["REFUSED " + k] += 1
                fbi[("refused", c["type"])].add(cn)
                continue
            elif any(e <= full and vcc(e) == vcc(full) for e, _ in sub.get((c["type"], i, o), [])):
                # configuration not learned exactly: the envelope (widen) of the learned ones whose settings the cell all
                # has (= uarch td_cell_arc; e.g. LVCMOS18 OUT + SRMODE=ASYNC -> stock key); e_ = the one with most settings
                v, e_ = None, None
                for e, v_ in sub[(c["type"], i, o)]:
                    if e <= full and vcc(e) == vcc(full):   # never across bank voltages
                        v = widen(v, v_)
                        e_ = e if e_ is None or len(e) > len(e_) else e_
                miss = sorted({x.split("=")[0] for x in own - e_} - {"PULLMODE"})
                if c["type"] == "PAD" and i in ("ipclk", "osclk", "clk") and miss:
                    # an IO-register clock arc from a key lacking a setting other than PULLMODE (TD-proven
                    # irrelevant) can be 1.3 ns optimistic (see below): not written -> prjeagle.sta.analyze IOREG VOID
                    istat["PAD clock arc refused (subset lacks %s)" % "/".join(miss)] += 1
                    fbk["REFUSED " + k] += 1
                    fbi[("refused", c["type"])].add(cn)
                    continue
                istat["subset configuration"] += 1
                fbi[("subset", c["type"])].add(cn)
            elif x2 and i == "ipclk":   # the 1:2 register is another register: no fallback to its values
                istat["PAD clock arc refused (no learned configuration)"] += 1
                fbk["REFUSED " + k] += 1
                fbi[("refused", c["type"])].add(cn)
                continue
            else:
                cls = gen_class(full) if c["type"] == "PAD" else ""
                gk = gen_key(c["type"], cls, i, o)
                gtab = gen
                if gk not in gen:
                    gk = gen_key(c["type"], cls, re.sub(r"\[\d+\]", "[*]", i), re.sub(r"\[\d+\]", "[*]", o))
                    gtab = gen_col
                if gk not in gtab and not cls:
                    continue
                if c["type"] == "PAD" and i in ("ipclk", "osclk", "clk"):
                    # an IO-register clock arc of another configuration can be 1.3 ns optimistic
                    # (osclk -> opad 3379 vs TD 4684): not written -> prjeagle.sta.analyze IOREG VOID (learn the configuration)
                    istat["PAD clock arc refused (no learned configuration)"] += 1
                    fbk["REFUSED " + k] += 1
                    fbi[("refused", c["type"])].add(cn)
                    continue
                if cls == "LVDS" and gk not in gtab:   # the values of single-ended pads are no bound
                    istat["LVDS pad arc refused (no learned LVDS pad)"] += 1
                    fbk["REFUSED " + k] += 1
                    fbi[("refused", c["type"])].add(cn)
                    continue
                if gk not in gtab:   # a VCCIO class without a key: the values of another voltage are no bound
                    raise SystemExit("sdf: no %s V table entry for %s %s -> %s (learn it from a TD-built design with that VCCIO)"
                                     % (c["params"]["VCCIO"], cn, i, o))
                v = gtab[gk]
                istat["fallback (type, pins)"] += 1
                fbk[k] += 1
                fbi[("generic", c["type"])].add(cn)
            iops.append('      (IOPATH %s %s (%d:%d:%d))' % (i, o, v[0], v[1], v[2]))
        if exact_only(c):   # used outputs without an arc in the learned key (key not learned: in any key of the type)
            for o in sorted(outs_used - {padpin} - {o_ for _, o_ in cand}):
                istat["%s output refused (no learned arc)" % exact_kind] += 1
                fbk["REFUSED %s\t%s\t*\t%s" % (c["type"], sig, o)] += 1
                fbi[("refused", c["type"])].add(cn)
        # TD's SETUP / HOLD checks for the routed inputs (CHECKS table, full configuration)
        chks = []
        if checks:
            sigc0 = signature_checks(c)
            comb = {i_ for i_, _ in pairs.get((c["type"], sig), ())} if c["type"] in HARD_BLOCKS else set()
            for kind in ("SETUP", "HOLD"):
                for i in sorted(ins):
                    sigc = latch_sig(c["type"], sigc0, i, chk_has)
                    exact = (c["type"], sigc, i) in chk_has
                    if not exact and (i in comb or not fallback_ok(c, i, outs_used)):
                        continue
                    # capture edge: TD writes (negedge clk) for CLKMUX=INV registers (TD-built test design;
                    # latches alike (TD times a latch as a register on its CLKMUX edge, TD-built test design
                    neg = str(c["params"].get("CLKMUX", "")).strip() == "INV"
                    valued = False
                    for clk in ("clk", "clka", "clkb", "clkr", "clkw"):
                        v, edge = None, "posedge"
                        for e_ in (("negedge", "posedge") if neg else ("posedge", "negedge")):
                            w = checks.get("%s\t%s\t%s\t%s\t%s %s" % (c["type"], sigc, kind, i, e_, clk)) if exact \
                                else chk_gen.get((c["type"], kind, i, e_ + " " + clk, relkey(i, sigc)),
                                                 chk_gen.get((c["type"], kind, i, e_ + " " + clk)))
                            if w is None:
                                continue
                            if v is None:
                                v, edge = w, "negedge" if neg else e_
                            elif w[2] > v[2]:
                                v = w
                            if exact or not neg:
                                break       # a fallback of a falling-edge register takes the worst of both edges: the few
                                            # learned negedge keys do not cover the type (LSLICE sr hold -55, TD -35)
                        valued = valued or v is not None
                        if v is not None and not exact and exact_only(c):
                            istat["%s check refused (no learned configuration)" % exact_kind] += 1
                            fbk["REFUSED CHK\t%s\t%s\t%s\t%s\t%s" % (c["type"], sigc, kind, i, clk)] += 1
                            fbi[("refused", c["type"])].add(cn)
                            fbc.setdefault((c["type"], sigc), (cn, c["params"], sorted(ins), sorted(outs_used)))
                        elif v is not None:
                            chks.append('      (%s %s (%s %s) (%d:%d:%d))' % (kind, i, edge, clk, v[0], v[1], v[2]))
                            istat["checks"] += 1
                            if not exact:
                                istat["checks fallback"] += 1
                                fbk["CHK\t%s\t%s\t%s\t%s\t%s" % (c["type"], sigc, kind, i, clk)] += 1
                                fbi[("check", c["type"])].add(cn)
                                fbc.setdefault((c["type"], sigc), (cn, c["params"], sorted(ins), sorted(outs_used)))
                    if not valued and not exact and c["type"] in HARD_BLOCKS and i not in CLOCK_PINS:
                        # a routed hard-block input no learned configuration has a value for (FIFO dib / orea / oreb, BRAM rsta /
                        # rstb): TD writes a check, we none: named in the log, so the path is refused, not silently untimed
                        for clk in check_clocks(checks, c["type"], kind, i):
                            istat["%s check refused (no learned value)" % exact_kind] += 1
                            fbk["REFUSED CHK\t%s\t%s\t%s\t%s\t%s" % (c["type"], sigc, kind, i, clk)] += 1
                            fbi[("refused", c["type"])].add(cn)
                            fbc.setdefault((c["type"], sigc), (cn, c["params"], sorted(ins), sorted(outs_used)))
            if pad_delay(c) and (x2 or c["params"].get("IN_DFFMODE") == "FF"):
                # input register behind the delay element: prjeagle.sta.analyze takes the ball check of these lines. (Without
                # a delay it takes buffer + register from the speed model, so other pads get no line.)
                for kind in ("SETUP", "HOLD"):
                    v = checks.get("%s\t%s\t%s\tipad\tposedge ipclk" % (c["type"], sigc0, kind))
                    if v is None:
                        istat["delay pad check refused (no learned configuration)"] += 1
                        fbk["REFUSED CHK\t%s\t%s\t%s\tipad\tipclk" % (c["type"], sigc0, kind)] += 1
                        fbi[("refused", c["type"])].add(cn)
                        fbc.setdefault((c["type"], sigc0), (cn, c["params"], sorted(ins), sorted(outs_used)))
                    else:
                        chks.append('      (%s ipad (posedge ipclk) (%d:%d:%d))' % (kind, v[0], v[1], v[2]))
                        istat["checks"] += 1
        if not body and not iops and not chks:
            continue
        lines.append('  (CELL')
        lines.append('    (CELLTYPE "%s")' % ty)
        lines.append('    (INSTANCE %s)' % cn)
        if body:
            lines += ['    (DELAY', '    (ABSOLUTE'] + body + ['    )', '    )']
        if iops:
            lines += ['    (DELAY', '    (ABSOLUTE'] + iops + ['    )', '    )']
        if chks:
            lines += ['    (TIMINGCHECK'] + chks + ['    )']
        lines.append('  )')
        if c["type"] == "PAD" and c["params"].get("IDDRMODE") in ("DDRX1", "DDRX2"):
            # the clock that samples the ball: which pieces of it two pads share is in the route only, not in the PORT sums
            pin = "isclk" if word_pad(c) else "ipclk"
            route = trunk.get("%s %s" % (cn, pin)) or not word_pad(c) and trunk.get("%s clk" % cn)
            if route:
                lines.append(ROUTE_LINE + "%s %s %s" % (cn, pin, json.dumps(route)))
    lines.append(')')
    open(a.o, "w").write("\n".join(lines) + "\n")
    msg = ["routing: %s" % dict(stat), "IOPATH: %s" % dict(istat)]
    print("\n".join(msg))
    for k, n in fbk.most_common():
        print("IOPATH fallback\t%d\t%s" % (n, k))
    # one line per (level, cell type): the number of cell INSTANCES that took the level (an instance with several arcs counts once);
    # levels: generic = (type, pins) value of no learned configuration, subset = a learned configuration with fewer settings,
    # refused = a pad clock arc, or an arc / check of a hard block or a pad with a delay element not written, or a used output of
    # those without any arc in the table (exact_only; the cell's configuration is in its CHK fallback cell / IOPATH fallback REFUSED lines), check =
    # the configuration-free check fallback.
    # The marker line is always printed (a log without it comes from a STA without this count)
    print("FALLBACK instances counted\t%d cells" % len([1 for cn in nl.cells if cn in ours]))
    for (lv, t), cs in sorted(fbi.items()):
        print("FALLBACK instances\t%s\t%s\t%d" % (lv, t, len(cs)))
    for (t, sg), (cn, prm, ins_, outs_) in sorted(fbc.items()):
        print("CHK fallback cell\t%s\t%s\t%s\t%s\t%s\t%s" % (t, sg, cn, json.dumps(prm, sort_keys=True), " ".join(ins_),
                                                           " ".join(outs_)))
    if a.report:
        with open(a.report, "w") as f:
            f.write("\n".join(msg) + "\n")
            for (cn, p), (mn, mx, desc) in sorted(ports.items()):
                f.write("%s\t%s\t%d\t%d\t%s\n" % (cn, p, mn, mx, " ".join(desc)))


def cmd_cmp(a):
    ours = {}
    for ty, inst, port, iop in read_sdf(a.our):
        ours[inst] = (ty, port, iop)
    td = td_to_ours(read_sdf(a.sdf), a.pnl, a.tdroute, a.netlist)
    ZERO = {'fci', 'dpram_di', 'dpram_mode', 'dpram_waddr', 'dpram_wclk', 'dpram_we'}
    st = collections.Counter()
    errs = collections.defaultdict(list)
    dump = open(a.dump, "w") if a.dump else None
    for inst, (ty, port, iop) in td.items():
        if ty in ('EG_PHY_GCLK', 'EG_PHY_CONFIG'):
            continue
        o = ours.get(inst)
        for p, v in port.items():
            if p.split("[")[0] in ZERO:
                continue
            ov = o[1].get(p) if o else None
            kind = "clock pin" if p in ("clk", "clka", "clkb", "clkr", "clkw", "ipclk", "osclk", "isclk", "opclk") \
                else "data pin"
            if ov is None:
                st["PORT missing in ours (%s %s)" % (ty, re.sub(r"\[\d+\]", "", p))] += 1
                continue
            dmx, dmn = ov[2] - v[2], ov[0] - v[0]
            st["PORT compared (%s)" % kind] += 1
            st["PORT max exact (%s)" % kind] += dmx == 0
            st["PORT min exact (%s)" % kind] += dmn == 0
            errs[kind].append(dmx)
            if dump and (dmx or dmn):
                dump.write("PORT\t%s\t%s\t%s\tTD %d:%d\tours %d:%d\n" % (inst, ty, p, v[0], v[2], ov[0], ov[2]))
        for k, v in iop.items():
            ov = o[2].get(k) if o else None
            if ov is None:
                st["IOPATH missing in ours"] += 1
                if dump:
                    dump.write("IOPMISS\t%s\t%s\t%s\t%s\n" % (inst, ty, k, v))
                continue
            st["IOPATH compared"] += 1
            st["IOPATH exact"] += tuple(ov) == tuple(v)
            if dump and tuple(ov) != tuple(v):
                dump.write("IOP\t%s\t%s\t%s\tTD %s\tours %s\n" % (inst, ty, k, v, ov))
    for inst, (ty, port, iop) in ours.items():
        t = td.get(inst)
        for p in port:
            if p.split("[")[0] in ZERO:
                continue
            if t is None or p not in t[1]:
                st["PORT extra in ours"] += 1
    for k in sorted(st):
        print("%-50s %8d" % (k, st[k]))
    for kind, e in errs.items():
        ae = sorted(abs(x) for x in e)
        print("%s: max |err| %d ps, p99 %d ps, mean err %.2f ps" % (kind, ae[-1], ae[int(0.99 * len(ae))],
                                                                    sum(e) / len(e)))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True, help="chip database directory")
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("learn")
    for x in ("sdf", "pnl", "tdroute", "netlist", "decoded"):
        p.add_argument(x)
    p.add_argument("-o", required=True)
    p.add_argument("--merge", action="store_true")
    p.add_argument("--checks", default=None, help="also learn SETUP/HOLD checks into this JSON")
    p = sp.add_parser("write")
    p.add_argument("decoded")
    p.add_argument("netlist")
    p.add_argument("--iop", required=True, help="cell IOPATH table written by `learn`")
    p.add_argument("--checks", default=None, help="SETUP/HOLD checks table written by `learn --checks` (none: no TIMINGCHECK rows)")
    p.add_argument("-o", required=True)
    p.add_argument("--report", default=None)
    p.add_argument("--clktree", default=None, help="JSON: clock-pin routes with prefix delays (prjeagle.sta.analyze hold CRPR)")
    p.add_argument("--adc", default=None, help="TD .adc of the design: VCCIO groups from its IOSTANDARDs")
    p = sp.add_parser("cmp")
    for x in ("our", "sdf", "pnl", "tdroute", "netlist"):
        p.add_argument(x)
    p.add_argument("--dump", default=None)
    a = ap.parse_args()
    use_db(a.db)
    {"learn": cmd_learn, "write": cmd_write, "cmp": cmd_cmp}[a.cmd](a)


if __name__ == "__main__":
    main()
