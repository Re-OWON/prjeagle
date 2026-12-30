#!/usr/bin/env python3
"""Build a flat netlist of an EG4X20 design from unpack.py output.

Model (TD oracle = a design built with TD and decoded, the reference for a rule):
  node        (x, y, wire) in a routing tile (plb/pib share one wire set), or
              ('T', tile, wire) inside a clock tile, or ('G', name) for a chip-wide wire
  spans       <dir><len>MID/END taps are the same wire as <dir><len>BEG at the source tile;
              N=+y, E=+x, length 1/2/6, MID at half; wires leaving the grid come back
              mirrored (low edge p=-v-1, high edge p=2*max+1-v)
  arcs        decoded ARCVAL(dst,src) of each tile join dst and src
  fixed       single-source mux entries of the routing tile (ce_s0<-ce0, clk_s0<-clk0, ...)
  carry       fci0(x,y) <- fco1(x,y-1), fci2(x,y) <- fco3(x,y-1), fci1 <- fco0, fci3 <- fco2
  dpram       MSLICE0/1 write port <- LSLICE2 (RAMW) outputs of the same tile
  block pins  port maps from the chip db: block site port -> (wire, dx, dy)
  clocks      gclkN in a routing tile (x,y) -> centre mux of its half (y<36 / y>=36, n<8 / n>=8):
              horizontal spine HSPXnL (x<16) or HSPXnR (x>16), VPBXn{B,T} for x=16
              (checked: every used column branch has its spine-tile enable)

Usage:
  python -m prjeagle.netlist DB_DIR TILES_DIR/decoded.json --out DIR
Writes DIR/nets.json and DIR/cells.json, prints self-checks.
"""
import argparse
import collections
import json
import os
import re
import sys

from . import routing  # noqa: E402
from . import chipfacts  # noqa: E402
from . import padtable  # noqa: E402

MAXX, MAXY = 40, 71
SPAN = {"1": {"end": 1}, "2": {"mid": 1, "end": 2}, "6": {"mid": 3, "end": 6}}
VEC = {"n": (0, 1), "s": (0, -1), "e": (1, 0), "w": (-1, 0)}
OPP = {"n": "s", "s": "n", "e": "w", "w": "e"}
SPAN_RE = re.compile(r"^([nesw])([126])(beg|mid|end)(\d+)$")
ARC_RE = re.compile(r"^ARCVAL\((\w+),(\w+)\)$")
PROP_RE = re.compile(r"^PROPERTY\(([\w]+)\.(\w+),([\w]+)\)$")
PIBTEST_RE = re.compile(r"^PROPERTY\(PIBTEST\.(CE|SR)MUX(\d),(\w+)\)$")
PIBCLK_RE = re.compile(r"^PROPERTY\(PIBTEST\.CLKS(\d)MUX,(\w+)\)$")
# block control pin -> its own mux param when the name does not follow PIN.upper() + "MUX"
PIN_MUX = {"rst": ("INRSTMUX", "OUTRSTMUX"), "ce": ("INCEMUX", "OUTCEMUX")}
MEM_RE = re.compile(r"^(MEMORY|SELECTOR)\((\w+),(\w+),(\d+)\)$")


def pad_delay_params(par, mem):
    """INDEL / OUTDEL of a pad as decoded parameters (inverse of prjeagle.bitgen delay_terms). par, mem = PROPERTY and MEMORY
    values of the IOL site. The field bits hold value - 1, so a FIXDEL mux without field bits is value 1. The OUTDELMUX bit
    exists only behind an output register: on a plain output the OUTDEL bits alone say FIXDEL.
    Not decodable: OUTDEL 1 on a plain output sets no bit at all and reads like a pad without a delay (TD times it 69 ps slower)."""
    out = {}
    for k in ("INDEL", "OUTDEL"):
        if par.get(k + "MUX") == "FIXDEL" or mem.get(k):
            out[k] = str(mem.get(k, 0) + 1)
    if mem.get("OUTDEL") and not (par.get("DO_DFFMODE") or par.get("ODDRMODE")):
        out["OUTDELMUX"] = "FIXDEL"
    return out
ROUTING_TYPES = ("plb", "pib")
# dedicated pad -> PLL reference input (PIO2PLL_n). TD reference builds (128 builds, every gclk /
# gpll pad x every PLL site; all 40 (site, n) consistent): PIO2PLL_0..3 tap the
# premux outputs gckio<s0>_0..3, PIO2PLL_4..7 gckio<s1>_0..3 (pad gclkio<s>_k+4 reaches them only over the premux arc
# GCKIO<S>_k <- GCLKIO<S>_k+4, set by TD also for a PLL-only pad: 32 of 32 pad pairs), PIO2PLL_8/9 = the PLL's own
# gpll<k>_clkin0/1 (TD: only as the pad's single load; with fabric loads TD takes REFCLK_11/10, another site = TD_ERROR). Terms: pll_m REFCLK <- PIO2PLL_n
# (n = 0: the all-zero mux state, no term) + for n <= 7 the pad buffer bit MC1_PIO2PLL in the pll<k> tile (terms
# REFCLK,PIO2PLL_n and, n even, FBCLK,PIO2PLL_n: one bit); n = 8/9 no pll<k> term.
PIO2PLL_SIDES = {"pll0": "bl", "pll1": "lt", "pll2": "tr", "pll3": "rb"}   # x0y0 x0y71 x40y71 x40y0


def _pio2pll(pll, n):
    """-> (source global node, {td tile prefix: terms}) of PIO2PLL_n of a PLL type."""
    if n >= 8:
        src = "gpll%s_clkin%d" % (pll[3], n - 8)
    else:
        src = "gckio%s_%d" % (PIO2PLL_SIDES[pll][n // 4], n % 4)
    terms = {"pll_m_": ("ARCVAL(REFCLK,PIO2PLL_%d)" % n,) if n else ()}
    if n < 8:
        terms["pll_pll_"] = ("ARCVAL(REFCLK,PIO2PLL_%d)" % n,) + (("ARCVAL(FBCLK,PIO2PLL_%d)" % n,) if n % 2 == 0 else ())
    return src, terms


# pll type -> PIO2PLL index -> (source global node, {td tile prefix: terms})
PIO2PLL = {pll: {n: _pio2pll(pll, n) for n in range(10)} for pll in PIO2PLL_SIDES}

# the internal oscillator (EG_PHY_OSC, tile osc_x0y60, osc_dis on its a6) reaches only pll1's REFCLK mux
# (chip db arch.txt line 1199 'osc 1 osc_clk', the other PLLs 'osc 1 gnd'; no premux 'intosc' source is wired).
# TD oracle: built only at x0y71 (other sites TD_ERROR); terms pll_m REFCLK <- OSC + osc_dis GND (ARCVAL(A6,GND)).
OSC_TILE, OSC_DIS_WIRE, OSC_PLL = "osc_x0y60", "a6", "pll1"


def pio2pll_index(pll, m_terms, p_terms):
    """PIO2PLL index selected by the decoded pll_m / pll<k> tile terms, None if they match no table row exactly."""
    refsel = {a for a in m_terms if a.startswith("ARCVAL(REFCLK,")}
    pbits = {a for a in p_terms if "PIO2PLL" in a}
    for n, (_, t) in PIO2PLL.get(pll, {}).items():
        if refsel == set(t["pll_m_"]) and pbits == set(t.get("pll_pll_", ())):
            return n
    return None


def mirror(v, mx):
    """Coordinate after leaving the grid: returns (coord, flipped)."""
    if v < 0:
        return -v - 1, True
    if v > mx:
        return 2 * mx + 1 - v, True
    return v, False


class UF:
    def __init__(self):
        self.p = {}

    def find(self, a):
        p = self.p
        p.setdefault(a, a)
        while p[a] != a:
            p[a] = p[p[a]]
            a = p[a]
        return a

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[ra] = rb


def span_source(x, y, wire):
    """For a MID/END tap at (x,y) return the BEG node that drives the same wire."""
    m = SPAN_RE.match(wire)
    if not m or m.group(3) == "beg":
        return None
    d, ln, kind, idx = m.groups()
    dist = SPAN[ln][kind]
    # search the BEG position: walk backwards dist steps with mirroring
    vx, vy = VEC[d]
    bx, by = x - vx * dist, y - vy * dist
    bd = d
    if vx:
        bx, f = mirror(bx, MAXX)
    else:
        by, f = mirror(by, MAXY)
    if f:
        bd = OPP[d]
    return (bx, by, "%s%sbeg%s" % (bd, ln, idx))


def rnode(x, y, wire):
    """Canonical routing node."""
    wire = wire.lower()
    s = span_source(x, y, wire)
    return s if s else (x, y, wire)


# wires that exist once chip-wide (node ("G", name)); prjeagle.sta.sdf clock_node names clock-tile wires with the same pattern
CLOCK_GLOB = re.compile(r"^(hpmx\d[lr]|vpmx\d[tb]|vtk\d+|pll\d_clkc\d|gckio[lrtb]_\d|gclkio[lrtb]_\d|"
                        r"gpll\d_clkin\d|dpclkio_\d|osc_clk|fclk[lrtb]_\d|fclkct_\d|"
                        r"ioclk\d_clko\d|clkdiv\d_div[1x])$")     # bank IO clocks / dividers


class Netlist:
    def __init__(self, arch, decoded, tilegrid, pads=None):
        self.a = arch
        self.dec = decoded
        self.tg = tilegrid
        self.uf = UF()
        self.drivers = collections.defaultdict(list)   # node -> [pin]
        self.sinks = collections.defaultdict(list)
        self.cells = {}
        self.anomalies = collections.Counter()
        self.route_dst = set(arch.route)
        self.used_arcs = 0
        self.arcs = []          # (tile, dst, src, node) for every decoded arc that was used
        self.pads = pads

    # ---------- routing ----------
    def add_routing(self):
        fixed = {d: s[0] for d, s in self.a.route.items() if len(s) == 1}
        coords = {(d["x"], d["y"]) for d in self.dec.values() if d["type"] in ROUTING_TYPES}
        for n, d in self.dec.items():
            if d["type"] not in ROUTING_TYPES:
                continue
            x, y = d["x"], d["y"]
            for t in d["terms"]:
                m = ARC_RE.match(t)
                if m:
                    dst, src = m.group(1).lower(), m.group(2).lower()
                    dn = rnode(x, y, dst)
                    self.uf.union(dn, self.src_node(x, y, src))
                    self.arcs.append((n, m.group(1), m.group(2), dn))
                    self.used_arcs += 1
        for (x, y) in coords:
            for dst, src in fixed.items():
                self.uf.union((x, y, dst), (x, y, src))

    def src_node(self, x, y, src):
        if src in ("gnd", "vdd", "vcc"):
            return ("G", src)
        m = re.match(r"^gclk(\d+)$", src)
        if m:
            return self.gclk_node(x, y, int(m.group(1)))
        return rnode(x, y, src)

    def gclk_node(self, x, y, n):
        upper = y >= 36
        spine_y = 54 if upper else 18
        sub = "t" if y >= spine_y else "b"
        half = ("u" if upper else "l") + ("l" if n < 8 else "u")
        tile = {"ll": "gclk_ctmux_x16y18", "lu": "gclk_ctmux_x16y19",
                "ul": "gclk_ctmux_x16y54", "uu": "gclk_ctmux_x16y55"}[half]
        self.gclk_uses[(x, spine_y, "vpbx%d%s" % (n, sub))] += 1
        # left/right half columns hang on the horizontal spines, the centre column on VPBX
        if x != 16:
            # a half spine carries the clock only with its enable WIRE(HSPXn<L|R>) in the centre mux tile
            # (same class as the centre-column rule below): without it the column is undriven (own node, no source)
            side = "l" if x < 16 else "r"
            if "WIRE(HSPX%d%s)" % (n, side.upper()) not in self.dec.get(tile, {}).get("terms", []):
                self.anomalies["half spine undriven: gclk%d x%s16 without WIRE(HSPX%d%s) in %s" % (
                    n, "<" if x < 16 else ">", n, side.upper(), tile)] += 1
                return ("T", tile, "hspx%d%s_off" % (n, side))
            return ("T", tile, "hspx%d%s" % (n, side))
        return ("T", tile, "vpbx%d%s" % (n, sub))

    # ---------- clock tiles ----------
    GLOB = None

    def add_clock_tiles(self):
        glob = CLOCK_GLOB
        # chip-wide fixed links (both ends global), e.g. csb vtk <- hpmx/vpmx: the csb tile has no bits
        for g in self.a.groups[1:]:
            for dst, srcs in g["mux"].items():
                if len(srcs) == 1 and glob.match(dst) and glob.match(srcs[0]):
                    self.uf.union(("G", dst), ("G", srcs[0]))
        # which pip group belongs to which clock tile type: match decoded arcs
        for n, d in self.dec.items():
            ty = d["type"]
            if ty in ROUTING_TYPES or not ty.startswith(("gclk_", "pll_matrix", "ioclk")):
                continue
            arcs = [ARC_RE.match(t).groups() for t in d["terms"] if ARC_RE.match(t)]
            if ty.startswith("gclk_ctmux"):
                # HPSPXn <- VTK0 is the all-zero encoding (its row/column bits are 'WIRE and not VTK0..').
                # If a spine of clock n is enabled but HPSPXn has no decoded source, it is VTK0. Added before the
                # group match: a ctmux tile whose only spines are VTK0 ones has no ARCVAL term at all (TD
                # oracle: x16y18 = WIRE(HSPX0L) only, else the PLL feedback clkc0 is lost)
                wires = {t[5:-1].lower() for t in d["terms"] if t.startswith("WIRE(")}
                srcd = {dst.lower() for dst, _ in arcs}
                for k in range(16):
                    if ({"hspx%dl" % k, "hspx%dr" % k} & wires) and "hpspx%d" % k not in srcd:
                        arcs.append(("HPSPX%d" % k, "VTK0"))
                        self.anomalies["assumed HPSPX%d <- VTK0 (all-zero encoding) in %s" % (k, n)] += 1
                # VPBXn{B,T} <- HSPXn{L,R} shares its bit with WIRE(HSPXnR) (MC1_SP_EN_nU): the centre column
                # is clocked only with both WIRE(HSPXnL) and WIRE(HSPXnR) (TD oracle t_ub1lb, every TD/stock decode;
                # a DSP there with HSPX4R only stayed unclocked on the unit) -> one bit = centre column undriven
                for dst, src in list(arcs):
                    m = re.match(r"^VPBX(\d+)[BT]$", dst)
                    if m and src.startswith("HSPX") and not {"hspx%sl" % m.group(1), "hspx%sr" % m.group(1)} <= wires:
                        arcs.remove((dst, src))
                        self.anomalies["centre column undriven: %s <- %s without both HSPX enables in %s" % (dst, src, n)] += 1
            if not arcs:
                continue
            if ty.startswith("ioclk_bk"):
                # the clki mux encodings overlap (PCLKIO0 = SEL_0, PCLKIO1 = SEL_0 + SEL_3, ...): the decoder
                # lists every choice whose bits are set; keep the one with the most bits (oracle t_bufiopad).
                # bridge<k> <- clki<k> (MC1_SLCL_N) is not a pip of group 16 + b: dropped. Group = bank's group.
                ab = self.arc_bits(ty)
                arcs = [(dd, ss) for dd, ss in arcs if not dd.upper().startswith("BRIDGE") and not any(
                    d2 == dd and (d2, s2) != (dd, ss) and ab.get((dd, ss), set()) < ab.get((d2, s2), set())
                    for d2, s2 in arcs)]
                gs = [16 + int(ty[8:])]
            else:
                gs = self.match_groups(arcs)
            if gs is None:
                self.anomalies["clock tile without pip group: " + ty] += 1
                continue

            def node(w):
                w = w.lower()
                if w in ("gnd", "vdd"):
                    return ("G", w)
                if glob.match(w):
                    return ("G", w)
                return ("T", n, w)
            for dst, src in arcs:
                self.uf.union(node(dst), node(src))
                self.arcs.append((n, dst, src, node(dst)))
            for g in gs:
                for dst, srcs in self.a.groups[g]["mux"].items():
                    if len(srcs) == 1:
                        self.uf.union(node(dst), node(srcs[0]))
            self.clock_tiles[n] = (gs, node)
            self.clock_tile_ports(n, ty, d["x"], d["y"], node)

    def add_gckio_default(self):
        """Premux 2:1 muxes gckio<s>_<k> (k < 4): <- gclkio<s>_<k+4> has a bit, the all-zero state selects the
        pad gclkio<s>_<k> (oracles t_gckpad: premux VPMX7T <- GCKIO0 with T8 = gclkiot_0, t_bufiopad: ioclk
        PCLKIO1 <- gckiol_0 with J16 = gclkiol_0). Applied whether the premux tile has terms or not."""
        tiles = {"l": "gclk_premux_x0y37", "r": "gclk_premux_x40y37", "b": "gclk_premux_x19y0", "t": "gclk_premux_x19y71"}
        for side, t in tiles.items():
            terms = set(self.dec.get(t, {}).get("terms", []))
            for k in range(4):
                if "ARCVAL(GCKIO%s_%d,GCLKIO%s_%d)" % (side.upper(), k, side.upper(), k + 4) not in terms:
                    self.uf.union(("G", "gckio%s_%d" % (side, k)), ("G", "gclkio%s_%d" % (side, k)))

    def clock_tile_ports(self, n, ty, x, y, node):
        """Fabric clocks entering premux / centre mux tiles through their block ports."""
        if ty.startswith("gclk_premux"):
            bid = self.a.block_id["gclk_premux_lr" if ty[-1] in "lr" else "gclk_premux_tb"]
            for i in range(4):
                wire, dx, dy = self.a.ports[bid][0]["pibclk_%d" % i][0]
                self.uf.union(node("pibclk%d" % i), rnode(x + dx, y + dy, wire))
        elif ty.startswith("gclk_ctmux"):
            bid = self.a.block_id["gclk_ctmux"]
            for i in range(2):
                wire, dx, dy = self.a.ports[bid][0]["pibclk_%d" % i][0]
                for hb in "bt":
                    self.uf.union(node("pibclk%s%d" % (hb, i)), rnode(x + dx, y + dy, wire))
        elif ty.startswith("ioclk_bk"):                       # fabric clocks into the IO clock muxes
            for i in range(2):
                wire, dx, dy = self.a.ports[self.a.block_id["ioclk"]][0]["pibclk%d_0" % i][0]
                self.uf.union(node("pibclk%d_0" % i), rnode(x + dx, y + dy, wire))

    def add_pad_clocks(self, pads):
        """Clock-capable pads drive chip-wide clock wires named by their config function."""
        by_pad = {}
        for p in pads:
            m = re.match(r"p([lrtb])(\d+)([a-d])$", p["pad"])
            if m:
                n = int(m.group(2))
                xy = {"l": (0, n), "r": (40, n), "t": (n, 71), "b": (n, 0)}[m.group(1)]
                by_pad[(xy, "abcd".index(m.group(3)))] = p["cfg"]
        for cell, c in self.cells.items():
            if c["type"] != "PAD":
                continue
            cfg = by_pad.get(((c["x"], c["y"]), c["site"]), "")
            for f in re.split(r"[/,]", cfg):
                if re.match(r"^(gclkio[lrtb]_\d|gpll\d_clkin\d|dpclkio_\d)$", f):
                    self.uf.union(("G", f), c["pins"]["di"][0])
                    c["clock_pad"] = f

    def add_iol_clock_muxes(self):
        """IO register clock muxes (isclk/osclk/ipclk/opclk) decoded in the IO tiles."""
        site_cells = {(c["tile"], c["site"]): c for c in self.cells.values() if c["type"] == "PAD"}
        for n, d in self.dec.items():
            if not d["type"].startswith("iol_"):
                continue
            x, y = d["x"], d["y"]
            # ipclkswi / opclkswi: sources clk ioclkbkx_0 iogclk0 iogclk1 (EG4X20 arch), bits only for the
            # last three (bits/iol_quad_*.json) -> no term = clk, the pad's local clock pin (TD oracle t_p14ioreg:
            # x0y41_0 IDDR clocked over clk0, TD SDF PORT ipclk + ipclk -> diq). isclk / osclk: clk has a bit, default gnd.
            # Applied where the input register is used (IN_DFFMODE set); opclk: no used config seen, left open.
            set_ = set(ARC_RE.match(t).group(1).lower() for t in d["terms"] if ARC_RE.match(t))
            for k in range(4):
                c = site_cells.get((n, k))
                if c and c["params"].get("IN_DFFMODE") and "ipclkswi%d" % k not in set_:
                    self.uf.union(rnode(x, y, "ipclkswi%d" % k), c["pins"]["clk"][0])
            for t in d["terms"]:
                m = ARC_RE.match(t)
                if not m:
                    continue
                dst, src = m.group(1).lower(), m.group(2).lower()
                ms = re.match(r"^[io][sp]clkswi(\d)$", dst)
                if not ms:
                    self.anomalies["iol arc not handled: %s<-%s" % (dst, src)] += 1
                    continue
                c = site_cells.get((n, int(ms.group(1))))
                if src.startswith("clk") and c:
                    sn = c["pins"]["clk"][0]
                elif src.startswith("iogclk") and not self.iogclk_enabled(x, y, int(src[6:])):
                    # the feed of iogclk (gclk_to_io / iospine tile) is not enabled: no clock arrives
                    self.anomalies["iol iogclk without its gclk_to_io / iospine enable: %s" % n] += 1
                    continue
                elif src.startswith("iogclk"):
                    sn = self.gclk_node(x, y, int(src[6:]))
                elif src.startswith("ioclkbkclko") and self.iol_bank(n):   # IO clock of the bank
                    sn = ("G", "ioclk%d_clko%s" % (self.iol_bank(n), src[-1]))
                else:
                    self.anomalies["iol clock source not handled: " + src] += 1
                    continue
                self.uf.union(rnode(x, y, dst), sn)
                self.arcs.append((n, m.group(1), m.group(2), rnode(x, y, dst)))

    def check_ioclk_sources(self):
        """An IO clock line in use, by an IO pad tile or the clock divider of its bank, without a source in the IO clock
        tile of the bank. CLKI<k> <- PIBCLKSWI<k> (from the fabric) has no config bit and cannot be told from an unset mux.
        ARCVAL(BRIDGE<k>,CLKI<k>) is the source from the other bank of the pair; that line is not followed further."""
        loads = collections.Counter()
        for n, _, src, _ in self.arcs:
            m = re.match(r"IOCLKBKCLKO(\d)$", src.upper())
            if m:
                loads[self.iol_bank(n), int(m.group(1))] += 1
        for c in self.cells.values():
            if c["type"] == "CLKDIV":
                loads[tuple(int(i) for i in re.findall(r"\d", c["pins"]["clki"][0][1]))] += 1
        sourced = {(int(d["type"][8:]), int(m.group(1))) for d in self.dec.values() if d["type"].startswith("ioclk_bk")
                   for t in d["terms"] for m in [re.match(r"ARCVAL\((?:CLKI|BRIDGE)(\d),", t)] if m}
        for (bank, line), count in loads.items():
            if (bank, line) not in sourced:
                self.anomalies["IO clock in use without a source: bank %d line %d" % (bank, line)] += count

    # ---------- clock-network cells ----------
    def arc_bits(self, ty):
        """ARCVAL (dst, src) -> set of bit entries whose expression names it positively (bit db of a tile type)."""
        cache = self.__dict__.setdefault("_arc_bits", {})
        if ty not in cache:
            db = self.db_dir
            out = collections.defaultdict(set)
            path = os.path.join(db, "bits", ty + ".json")
            for e in (json.load(open(path)) if os.path.exists(path) else []):
                if "~" in e["expr"]:
                    continue
                for v in e["data"].values():
                    for m in re.finditer(r"ARCVAL\((\w+),(\w+)\)", v):
                        out[(m.group(1), m.group(2))].add(e["name"])
            cache[ty] = out
        return cache[ty]

    def iol_bank(self, iol_tile):
        """IO bank of an IOL tile (from the package pad list), or None."""
        if not hasattr(self, "_iol_bank"):
            self._iol_bank = {}
            at = {(t["x"], t["y"]): n for n, t in self.tg.items() if t["type"].startswith("iol_")}
            for p in self.pads or []:
                m = re.match(r"p([lrtb])(\d+)([a-d])$", p["pad"])
                if m and p["bank"].isdigit():
                    k = int(m.group(2))
                    xy = {"l": (0, k), "r": (40, k), "t": (k, 71), "b": (k, 0)}[m.group(1)]
                    if xy in at:
                        self._iol_bank[at[xy]] = int(p["bank"])
        return self._iol_bank.get(iol_tile)

    # iogclk feeds (oracles t_io, t_iogclk, t_iogclk2): bottom / top column -> gclk_to_io column (WIRE(IOGCLKm)),
    # left / right: iospine of the quarter (WIRE(IOVPBXm<B|T>)); same table as eg4_chipdb.GCLK_TO_IO_COVER
    GCLK_TO_IO_COVER = {4: 5, 12: 13, 20: 21, 22: 21, 28: 29, 30: 29, 33: 34, 36: 34}

    def iogclk_enabled(self, x, y, m):
        if y in (0, 71) and x not in (0, 40):   # a corner tile belongs to the left / right column (TD build, ball R2)
            gx = self.GCLK_TO_IO_COVER.get(x)
            t, w = ("gclk_to_io_x%dy%d" % (gx, y), "WIRE(IOGCLK%d)" % m) if gx is not None else (None, None)
        else:
            sy = 18 if y < 36 else 54
            t, w = "iospine_x%dy%d" % (x, sy), "WIRE(IOVPBX%d%s)" % (m, "B" if y < sy else "T")
        return bool(t) and w in self.dec.get(t, {}).get("terms", [])

    def add_clk_cells(self):
        """CSB (gclk_csb: dynamic clock switch, EG_PHY_CSB), IOCLK (ioclk_bk<b>: bank IO clock, EG_PHY_IOCLK) and
        CLKDIV (clkdiv_bk<b>: bank clock divider, EG_PHY_CLKDIV). Oracles t_bufgmux, t_csbce, t_bufio, t_ioclk*.
          CSB<k>: clki[0/1] = csb<k>in0/1 (muxes with WIRE enables), clko = csb<k>out (-> vtk32 / vtk33),
                  ce/sel/ignr from the block ports; HOLD = YES if PROPERTY(CSB_<k>.HOLD,YES) else NO
          IOCLK<k> of bank b: clki = clki<k> (mux), clko = ioclk<b>_clko<k> (-> IOL ioclkbkclko<k> of bank b,
                  clock divider input), stop from the block port; STOPCLK from PROPERTY(IOCLK.STOP<k>,ENABLE)
          CLKDIV of bank b (COMP(CLKDIV)): clki = ioclk<b>_clko0, or clko1 with ARCVAL(CLKDIVMUX<b>OUT,..IN1);
                  div1 / divx = clkdiv<b>_div1 / _divx (-> premux ioclk<k>div0/1); DIV = MEMORY(CLKDIV,DIV,i)
                  value (2 = bit 1, 4 = none); GSR = DISABLE if PROPERTY(CLKDIV.GSR,DISABLE) else ENABLE; rst / rls ports"""
        for n, d in self.dec.items():
            ty, x, y, terms = d["type"], d["x"], d["y"], d["terms"]
            ts = set(terms)
            if ty == "gclk_csb":
                bid = self.a.block_id["gclk_csb"]
                for k in (0, 1):
                    props = {m.group(2): m.group(3) for t in terms for m in [PROP_RE.match(t)]
                             if m and m.group(1) == "CSB_%d" % k}
                    if not props and not any(t.startswith("WIRE(CSB%dIN" % k) for t in terms):
                        continue
                    cell = "csb%d" % k
                    par = {"HOLD": props.pop("HOLD", "NO")}
                    if "INITOUT" in props:
                        par["INITOUT"] = "1" if props.pop("INITOUT") == "POS" else "0"
                    par.update(props)
                    self.cells[cell] = {"type": "CSB", "tile": n, "x": x, "y": y, "site": k, "params": par,
                                        "mem": {}, "pins": {}}
                    self.place_ports(cell, bid, k, x, y, outputs=lambda p: False,
                                     only=lambda p: p.startswith(("ce_", "sel_", "ignr_")))
                    pins = self.cells[cell]["pins"]
                    pins["clki_0"] = [("T", n, "csb%din0" % k), "in"]
                    pins["clki_1"] = [("T", n, "csb%din1" % k), "in"]
                    pins["clko"] = [("T", n, "csb%dout" % k), "out"]
            elif ty.startswith("ioclk_bk"):
                b = int(ty[8:])
                ports = self.a.ports[self.a.block_id["ioclk"]]
                for k in (0, 1):
                    if not any(t.startswith("ARCVAL(CLKI%d," % k) for t in terms):
                        continue
                    cell = "ioclk%d_%d" % (b, k)
                    par = {"STOPCLK": "ENABLE" if "PROPERTY(IOCLK.STOP%d,ENABLE)" % k in ts else "DISABLE"}
                    wire, dx, dy = ports[k]["stop"][0]
                    self.cells[cell] = {"type": "IOCLK", "tile": n, "x": x, "y": y, "site": k, "params": par,
                                        "mem": {}, "pins": {"clki": [("T", n, "clki%d" % k), "in"],
                                                            "stop": [rnode(x + dx, y + dy, wire), "in"],
                                                            "clko": [("G", "ioclk%d_clko%d" % (b, k)), "out"]}}
            elif ty.startswith("clkdiv_bk") and "COMP(CLKDIV)" in ts:
                b = int(ty[9:])
                div = sum(1 << int(m.group(4)) for t in terms for m in [MEM_RE.match(t)]
                          if m and m.group(2) == "CLKDIV" and m.group(3) == "DIV")
                src = 1 if "ARCVAL(CLKDIVMUX%dOUT,CLKDIVMUX%dIN1)" % (b, b) in ts else 0
                # the field has only bit 1 (MC1_DIV2): DIV 2 sets it, DIV 4 leaves it clear (oracle t_bufio4)
                par = {"DIV": "2" if div & 2 else "4", "GSR": "DISABLE" if "PROPERTY(CLKDIV.GSR,DISABLE)" in ts else "ENABLE"}
                ports = self.a.ports[self.a.block_id["ioclk"]][0]
                pins = {"clki": [("G", "ioclk%d_clko%d" % (b, src)), "in"],
                        "clkdiv1": [("G", "clkdiv%d_div1" % b), "out"],
                        "clkdivx": [("G", "clkdiv%d_divx" % b), "out"]}
                for p in ("rst", "rls"):
                    wire, dx, dy = ports[p][0]
                    pins[p] = [rnode(x + dx, y + dy, wire), "in"]
                self.cells["clkdiv%d" % b] = {"type": "CLKDIV", "tile": n, "x": x, "y": y, "site": 0, "params": par,
                                              "mem": {}, "pins": pins}

    def match_groups(self, arcs):
        """Smallest set of pip groups (1 or 2) that contains every arc of a clock tile."""
        def has(g, dst, src):
            mux = self.a.groups[g]["mux"]
            return dst.lower() in mux and src.lower() in mux[dst.lower()]
        n = len(self.a.groups)
        for g in range(1, n):
            if all(has(g, d, s) for d, s in arcs):
                return [g]
        for g in range(1, n):
            for h in range(g + 1, n):
                if all(has(g, d, s) or has(h, d, s) for d, s in arcs):
                    return [g, h]
        return None

    # ---------- blocks ----------
    def pin(self, cell, port, node, direction):
        r = node
        (self.drivers if direction == "out" else self.sinks)[r].append((cell, port))

    def place_ports(self, cell, bid, site, x, y, outputs, only=None):
        for port, locs in self.a.ports[bid][site].items():
            if only and not only(port):
                continue
            wire, dx, dy = locs[0]
            node = rnode(x + dx, y + dy, wire)
            d = "out" if outputs(port) else "in"
            self.cells[cell]["pins"][port] = [node, d]

    def add_cells(self):
        dec = self.dec
        for n, d in dec.items():
            ty, x, y, terms = d["type"], d["x"], d["y"], d["terms"]
            props = collections.defaultdict(dict)
            mems = collections.defaultdict(lambda: collections.defaultdict(int))
            for t in terms:
                m = PROP_RE.match(t)
                if m:
                    site, k, v = m.groups()
                    old = props[site].get(k)
                    props[site][k] = v if old is None else old + "|" + v
                m = MEM_RE.match(t)
                if m:
                    _, site, k, i = m.groups()
                    mems[site][k] |= 1 << int(i)
            if ty == "plb":
                self.add_slices(n, x, y, terms, props, mems)
            elif ty.startswith("iol_"):
                self.add_iols(n, ty, x, y, props, mems)
            elif ty == "emb_slice":
                self.add_emb(n, x, y, terms, props, mems)
            elif ty == "emb_32k":
                self.add_generic(n, "emb_32k", x, y, props, mems, sites=(0, 1), prefix="EMB32K",
                                 used=lambda s: bool(props.get(s)))
            elif ty == "dsp":
                self.add_generic(n, "dsp", x, y, props, mems, sites=(0, 1, 2, 3), prefix="MULT18_",
                                 used=lambda s: bool(props.get(s)))   # an unregistered MULT18X18C sets only SIGNED*MUX
            elif ty == "config" and "MBOOT_AUTO_SEL" in props.get("CFG", {}):
                # multiboot (EG_LOGIC_MBOOT): rebootn at PIB (x, y+1).a4, dynamic_addr at (x, y+2) (chip db)
                cfg = props["CFG"]
                static = sum(1 << int(m.group(1)) for t in terms
                             for m in [re.match(r"SELECTOR\(CFG,STATIC_ADDR,(\d)\)", t)] if m)
                self.cells["mboot"] = {"type": "MBOOT", "tile": n, "x": x, "y": y, "mem": {}, "pins": {},
                                       "params": {"ADDR_SOURCE_SEL": "DYNAMIC" if "ADDR_SOURCE_SEL" in cfg else "STATIC",
                                                  "STATIC_ADDR": "8'h%02x" % static}}
                for port, locs in self.a.ports[self.a.block_id["config"]][0].items():
                    if port.startswith("mboot_"):
                        wire, dx, dy = locs[0]
                        self.cells["mboot"]["pins"][port[len("mboot_"):]] = [rnode(x + dx, y + dy, wire), "in"]
            elif ty == "pll_matrix":
                pt = [k for k, v in self.tg.items() if v["x"] == x and v["y"] == y and re.match(r"pll\d$", v["type"])][0]
                bid = self.a.block_id["pll_l" if x == 0 else "pll_r"]
                cell = "pll%s" % self.tg[pt]["type"][3:]
                # the pll<k> tile at the same place holds PLL.DYNCFG (F_USEREN, oracle t_plldyn)
                pprops = {m.group(2): m.group(3) for t in self.dec.get(pt, {}).get("terms", [])
                          for m in [PROP_RE.match(t)] if m and m.group(1) == "PLL"}
                self.cells[cell] = {"type": "PLL", "tile": n, "params": dict(props.get("PLL", {}), **pprops),
                                    "mem": {k: v for k, v in mems.get("PLL", {}).items()}, "pins": {}}
                self.place_ports(cell, bid, 0, x, y, outputs=lambda p: p.startswith(("clkc_", "extlock", "do_", "int_lock",
                                                                                     "psdone", "dyn_status", "mfgout", "refmuxclk")))
                for i in range(5):  # dedicated global outputs
                    self.uf.union(("G", "%s_clkc%d" % (self.tg[pt]["type"], i)), self.cells[cell]["pins"]["clkc_%d" % i][0])
                # reference clock from its dedicated pad (PIO2PLL) instead of the fabric input refclk_11
                # (the MC1_PIO2PLL bit is only the pad buffer enable; the select is the pll_m REFCLK
                # mux -> the pll_m REFCLK terms and the pll<k> PIO2PLL terms equal one table row; the source is
                # the premux output gckio<s>_k, so the premux arc decides which pad of the pair it is)
                pterms = self.dec.get(pt, {}).get("terms", [])
                refsel = {a for a in terms if a.startswith("ARCVAL(REFCLK,")}
                pins = self.cells[cell]["pins"]
                pio = pio2pll_index(self.tg[pt]["type"], terms, pterms)
                if pio is not None:
                    pins["refclk_11"][0] = ("G", PIO2PLL[self.tg[pt]["type"]][pio][0])
                # the pll_m REFCLK mux term picks the one reference input that is connected
                # (REFCLK_11 -> refclk_11 = clk0, REFCLK_10 -> refclk_10 = a0, PIO2PLL above); none or two -> no reference
                # the decoded pin refclk_11 = the SELECTED reference (a0 below, OSC, PIO2PLL
                # pad, or the fabric clk0); which input it came through is the REFCLK term (the pll_post decode check reads that)
                elif refsel == {"ARCVAL(REFCLK,REFCLK_10)"} and "refclk_10" in pins:
                    pins["refclk_11"] = pins["refclk_10"]
                elif refsel == {"ARCVAL(REFCLK,OSC)"} and self.tg[pt]["type"] == OSC_PLL:
                    # the internal oscillator (no bits of its own; osc_dis = a6 of its tile, TD routes GND there)
                    pins["refclk_11"][0] = ("G", "osc_clk")
                    ot = self.tg[OSC_TILE]
                    # STDBY ENABLE = MC1_PIB_CTRL_OSC (osc.json PROPERTY(OSC.STDBY,ENABLE))
                    # (bit of a MISCS_MIC_IO_L tile, yoff 2: searched in every decoded tile, the chip has one OSC)
                    ostb = any("PROPERTY(OSC.STDBY,ENABLE)" in d.get("terms", []) for d in self.dec.values())
                    self.cells["osc"] = {"type": "OSC", "tile": OSC_TILE,
                                         "params": {"STDBY": "ENABLE" if ostb else "DISABLE"}, "mem": {},
                                         "pins": {"osc_dis": [rnode(ot["x"], ot["y"], OSC_DIS_WIRE), "in"],
                                                  "osc_clk": [("G", "osc_clk"), "out"]}}
                elif refsel != {"ARCVAL(REFCLK,REFCLK_11)"}:
                    pins.pop("refclk_11", None)
                pins.pop("refclk_10", None)

    def slice_used(self, s, props, mems, terms, x, y):
        return bool(mems.get(s) or props.get(s))

    def add_slices(self, n, x, y, terms, props, mems):
        for s in range(4):
            site = "SLICE%d" % s
            if not (mems.get(site) or props.get(site)):
                continue
            kind = "mslice" if s < 2 else "lslice"
            cell = "%s_s%d" % (n, s)
            self.cells[cell] = {"type": kind.upper(), "tile": n, "x": x, "y": y, "site": s,
                                "params": dict(props.get(site, {})),
                                "mem": {k: v for k, v in mems.get(site, {}).items()}, "pins": {}}
            outs = lambda p, k=kind: p.startswith(("f_", "fx_", "q_", "fco")) or (k == "lslice" and p.startswith("dpram"))
            mode = props.get(site, {}).get("MODE", "LOGIC")
            # RAM write-port pins only in DPRAM/RAMW mode, carry pins only in RIPPLE mode
            only = lambda p, m=mode: not ((p.startswith("dpram") and m not in ("DPRAM", "RAMW")) or
                                          (p in ("fci", "fco") and m != "RIPPLE"))
            self.place_ports(cell, self.a.block_id[kind], s, x, y, outputs=outs, only=only)

    def add_iols(self, n, ty, x, y, props, mems):
        bid = self.a.block_id[{"iol_quad_t": "iol_tb", "iol_quad_b": "iol_tb", "iol_quad_l": "iol_lr",
                               "iol_quad_r": "iol_lr", "iol_pair_t": "iol_pair_t", "iol_pair_b": "iol_pair_b",
                               "iol_pair01_l": "iol_pair_lr_01", "iol_pair01_r": "iol_pair_lr_01",
                               "iol_pair23_r": "iol_pair_lr_23", "iol_pair23_b": "iol_pair_tb_23"}[ty]]
        for s in self.a.ports[bid]:
            site = "IOL%d" % s
            if "MODE" not in props.get(site, {}):
                continue
            cell = "pad_%s_%d" % (n, s)
            mem = dict(mems.get(site, {}))
            self.cells[cell] = {"type": "PAD", "tile": n, "x": x, "y": y, "site": s,
                                "params": dict(props[site], **pad_delay_params(props[site], mem)), "mem": mem, "pins": {}}
            self.place_ports(cell, bid, s, x, y, outputs=lambda p: p.startswith(("di", "diq")))

    def add_emb(self, n, x, y, terms, props, mems):
        for s in range(4):
            site = "EMB%d" % s
            if "COMP(%s)" % site not in terms:
                continue
            mode = props.get(site, {}).get("MODE", "")
            bid = self.a.block_id["fifo" if mode.startswith("FIFO") else "emb"]
            cell = "%s_%d" % (n, s)
            self.cells[cell] = {"type": "FIFO" if bid == self.a.block_id["fifo"] else "BRAM", "tile": n, "x": x, "y": y,
                                "site": s, "params": dict(props[site]), "mem": dict(mems.get(site, {})), "pins": {}}
            self.place_ports(cell, bid, s, x, y, outputs=lambda p: p.startswith(("do", "full", "empty", "afull", "aempty")))

    def add_generic(self, n, kind, x, y, props, mems, sites, prefix, used):
        bid = self.a.block_id[kind]
        for s in sites:
            site = "%s%d" % (prefix, s)
            if not used(site):
                continue
            cell = "%s_%d" % (n, s)
            self.cells[cell] = {"type": kind.upper(), "tile": n, "x": x, "y": y, "site": s,
                                "params": dict(props.get(site, {})), "mem": dict(mems.get(site, {})), "pins": {}}
            self.place_ports(cell, bid, s if s in self.a.ports[bid] else 0, x, y,
                             outputs=lambda p: p.startswith(("do", "p_", "acout", "bcout")))

    def add_implicit(self):
        """Carry chains and DPRAM write ports (no pips in the db)."""
        for cell, c in self.cells.items():
            if c["type"] not in ("MSLICE", "LSLICE"):
                continue
            x, y, s = c["x"], c["y"], c["site"]
            if s in (0, 2):
                self.uf.union((x, y, "fci%d" % s), (x, y - 1, "fco%d" % (s + 1)))
            else:
                self.uf.union((x, y, "fci%d" % s), (x, y, "fco%d" % (s - 1)))
        tiles = {(c["x"], c["y"]) for c in self.cells.values() if c["type"] in ("MSLICE", "LSLICE")}
        for x, y in tiles:
            for i in range(4):
                self.uf.union((x, y, "dpram_di%d" % i), (x, y, "dpram_di%d" % (i + 4)))
                self.uf.union((x, y, "dpram_waddr%d" % i), (x, y, "dpram_waddr%d" % (i + 8)))
                self.uf.union((x, y, "dpram_waddr%d" % (i + 4)), (x, y, "dpram_waddr%d" % (i + 8)))
            for k in ("wclk", "we", "mode"):
                for s in (0, 1):
                    self.uf.union((x, y, "dpram_%s%d" % (k, s)), (x, y, "dpram_%s2" % k))

    # ---------- nets ----------
    def build(self):
        self.gclk_uses = collections.Counter()
        self.clock_tiles = {}
        self.add_routing()
        self.add_clock_tiles()
        self.add_gckio_default()
        self.add_cells()
        self.add_clk_cells()
        self.add_implicit()
        if self.pads:
            self.add_pad_clocks(self.pads)
        self.add_iol_clock_muxes()
        self.check_ioclk_sources()
        nets = collections.defaultdict(lambda: {"drivers": [], "sinks": []})
        for cell, c in self.cells.items():
            for port, (node, d) in c["pins"].items():
                r = self.uf.find(node)
                nets[r]["drivers" if d == "out" else "sinks"].append([cell, port])
        for g in (("G", "gnd"), ("G", "vdd")):
            r = self.uf.find(g)
            nets[r]["drivers"].append(["const", g[1]])
        self.nets = nets
        self.check_pibtest()
        return nets

    def check_pibtest(self):
        """PIBTEST.CEMUX<k> / SRMUX<k> / CLKS<k>MUX (pib tiles next to BRAM / DSP / IOL / PLL) = TD's constant for the block control
        wire ce<k> / sr<k> (cell pins on ce<k>, ce_s<k> <- ce<k>, sr<k>). A pin with its own 0 / 1 mux param (CEAMUX, WEAMUX,
        RSTANMUX ...) ignores the wire (TD writes WEAMUX 1 next to PIBTEST 0, its sims PASS: t_binit t_bram2 t_mem
        t_rom t_s7ram, stock) -> not checked. Without one the decode takes the wire's net (GND = 0, an INV param inverts):
        a value != PIBTEST = anomaly 'pibtest differs' (eg4_drc R7 ERROR); CLKS<k>MUX INV (TD t_cov) <-> every *CLKMUX param of
        the cell on clk<k> INV. Routed (non-constant) pins: PIBTEST 0 = pass-through, INV = the cell's own INV mux param mirrored
        (TD t_cov: 20 pins, INCEMUX/OUTCEMUX/OUTRSTMUX INV). The bits of 1 are those of INV and those of the arc from GND, and some
        arcs have the latter too (GCLK6 into ce1, ce3), so 1 on a routed pin is INV. (PIBTEST INV or 1) != (param INV)
        = 'pibtest differs' (HYPOTHESIS H-p12-pibtest-routed; TD writes 0 behind routed arcs, e.g. tiles x8y23 / x8y25)."""
        pib = {}
        for d in self.dec.values():
            for t in d.get("terms", []):
                m = PIBTEST_RE.match(t)
                if m:
                    pib[(d["x"], d["y"], m.group(1).lower() + m.group(2))] = m.group(3)
                m = PIBCLK_RE.match(t)
                if m:
                    pib[(d["x"], d["y"], "clk" + m.group(1))] = m.group(2)
        if not pib:
            return
        pib_tiles = {(x, y) for x, y, _ in pib}
        const = {self.uf.find(("G", "gnd")): "0", self.uf.find(("G", "vdd")): "1"}
        for cell, c in self.cells.items():
            for port, (node, d) in c["pins"].items():
                if d != "in" or len(node) != 3 or not isinstance(node[0], int):
                    continue
                m = re.match(r"^(ce|sr|clk)(?:_s)?(\d)$", node[2])
                want = pib.get((node[0], node[1], m.group(1) + m.group(2))) if m else None
                if want is None:
                    if m and (node[0], node[1]) in pib_tiles:
                        self.pibtest_noterm = getattr(self, "pibtest_noterm", 0) + 1
                    continue
                base, prm = port.split("_")[0], c.get("params", {})
                if m.group(1) == "clk":   # CLKS<k>MUX INV = the block clock inverted: the cell's clock mux params say INV too
                    inv = sorted({prm[q] == "INV" for q in prm if q.endswith("CLKMUX")}) or [False]   # no param = not inverted
                    self.pibtest_checked = getattr(self, "pibtest_checked", 0) + 1
                    if inv != [want == "INV"]:
                        self.anomalies["pibtest differs: %s.%s pib CLKS %s decode %s" % (c["type"], port, want, inv)] += 1
                    continue
                pars = [prm[q] for q in PIN_MUX.get(base, ()) + (port.upper() + "MUX", port.upper().replace("_", "") + "MUX",
                                                                  base.upper() + "MUX") if q in prm]
                net = const.get(self.uf.find(node))
                if pars and all(q in ("0", "1") for q in pars):   # own constant param governs (TD: WEAMUX 1 next to PIBTEST 0)
                    continue
                if len({q == "INV" for q in pars}) > 1:   # t_cov: IN/OUT CE (RST) params always agree
                    self.anomalies["pibtest differs: %s.%s mixed CE params %s, not TD-seen" % (c["type"], port, pars)] += 1
                    continue
                par = next((q for q in pars if q not in ("0", "1")), None)
                self.pibtest_checked = getattr(self, "pibtest_checked", 0) + 1
                if net is None:   # routed: PIBTEST mirrors the cell's INV param, else 0
                    if (want in ("1", "INV")) != (par == "INV"):
                        self.anomalies["pibtest differs: %s.%s pib %s routed param %s" % (c["type"], port, want, par)] += 1
                    continue
                got = {"0": "1", "1": "0"}[net] if par == "INV" else net
                if got != want:
                    self.anomalies["pibtest differs: %s.%s pib %s decode %s" % (c["type"], port, want, got)] += 1

    def checks(self):
        n = self.nets
        size = collections.Counter(self.uf.find(k) for k in list(self.uf.p))
        used = {k: v for k, v in n.items() if v["sinks"] and v["drivers"]}
        c = collections.Counter()
        for k, v in n.items():
            if size[k] > 1 and v["sinks"] and not v["drivers"]:
                c["ROUTED nets with sinks, no driver"] += 1
                c["  sink pins on them"] += len(v["sinks"])
            if size[k] > 1 and v["drivers"] and not v["sinks"]:
                c["ROUTED nets with driver, no sink"] += 1
            nd = len(v["drivers"])
            if v["sinks"] and nd == 0:
                c["nets with sinks but no driver"] += 1
            if nd > 1:
                c["nets with >1 driver"] += 1
            if nd and not v["sinks"]:
                c["driven nets without sinks"] += 1
        c["nets with driver and sinks"] = len(used)
        c["cells"] = len(self.cells)
        c["arcs used"] = self.used_arcs
        c["pibtest pins checked"] = getattr(self, "pibtest_checked", 0)   # check_pibtest coverage
        c["pibtest pins without term"] = getattr(self, "pibtest_noterm", 0)   # ce/sr/clk<k> pin in a pib tile, no PIBTEST<k> term
        return c


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db", help="chip database directory (tilegrid.json, arch.txt, bits/)")
    ap.add_argument("decoded")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    arch = routing.Arch(chipfacts.arch_of(a.db))
    tg = json.load(open(os.path.join(a.db, "tilegrid.json")))
    nl = Netlist(arch, json.load(open(a.decoded)), tg, padtable.load_pads(chipfacts.arch_of(a.db)))
    nl.db_dir = a.db
    nl.build()
    for k, v in sorted(nl.checks().items()):
        print("%-34s %7d" % (k, v))
    for k, v in nl.anomalies.most_common():
        print("anomaly:", k, v)
    os.makedirs(a.out, exist_ok=True)
    out = {}
    root_id = {}
    for i, (k, v) in enumerate(sorted(nl.nets.items(), key=lambda kv: str(kv[0]))):
        if v["drivers"] or v["sinks"]:
            out["n%d" % i] = {"root": list(k), "drivers": v["drivers"], "sinks": v["sinks"]}
            root_id[k] = "n%d" % i
    arcs = [[t, d, sname, root_id.get(nl.uf.find(node))] for t, d, sname, node in nl.arcs]
    # json.dumps (one shot = the C encoder; json.dump always runs the pure-Python one): same bytes, ~2x faster
    with open(os.path.join(a.out, "arcs.json"), "w") as f:
        f.write(json.dumps(arcs))
    print("arcs recorded %d, on a net with cells %d" % (len(arcs), sum(1 for x in arcs if x[3])))
    with open(os.path.join(a.out, "nets.json"), "w") as f:
        f.write(json.dumps(out))
    with open(os.path.join(a.out, "cells.json"), "w") as f:
        f.write(json.dumps(nl.cells, default=list))
    nl.out_nets = out
    return nl


if __name__ == "__main__":
    main()
