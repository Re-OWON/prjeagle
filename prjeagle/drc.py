#!/usr/bin/env python3
"""Design-rule check for EG4X20 bitstreams: refuse / flag configurations that are KNOWN (silicon oracles,
bisections on hardware) not to work on the real chip, so that such builds never reach hardware.

Works on any decoded design (netlist.py output dir: cells.json + nets.json, optionally the bitstream for the
header and the decoder log for its anomalies), i.e. on TD builds, nextpnr builds and bisection hybrids alike;
bitgen.py runs the same checks on its own output before it writes fpga.bin (env EG4_DRC=error|warn|off), plus the
placement rule on the routed JSON. All rules are chip-generic (chipfacts.py, decoded cell parameters,
header bits); nothing here names a design.

Rules (ERROR = certainly broken on silicon, WARNING = suspicious, INFO = noted, not counted):
  R1  ERROR   BRAM9K port in x9 mode (DATA_WIDTH 9 = default, not PDPW8K) that can write, with addr[0] tied to GND:
              silicon si3: an x9 write happens iff addr[0] = 1 (addr[0] is the write enable; open = 1 = writes).
              On hardware, GND ties on the frame-buffer RAMs' low address bits scrambled the LCD. (x4 ignores its low
              address bits on writes and reads: si3, no rule.)
      ERROR   BRAM9K in PDPW8K with any addra/addrb[3:0] tied to GND: on hardware a RAM (WEAMUX 1, write strobe
              on cea) with addr[3:0] on GND was never written (its readout stayed 0); stock leaves
              them open (= 1). si4 saw no gate with signal-driven low bits and wea writes, so this is a GND rule.
  R2  ERROR   slice with a used flip-flop (q has sinks) whose sr is unrouted while SRMUX is the pin (no SRMUX 0 /
              INV): silicon si2: an open sr reads 1 = reset ASSERTED, the flip-flops never leave REGSET.
  R3  ERROR   (routed JSON) LUT / FF bels or a non-DPRAM MSLICE in slice 0/1 of a tile holding a DPRAM cell: MODE
              DPRAM is ONE bit (MC1_DISRAM) for both MSLICEs, the logic becomes RAM (seen on hardware as a broken trace band).
      WARNING (decode) a flip-flop used in a DPRAM-mode MSLICE pair: TD never does this, nextpnr did when it put
              logic there; the LUT part of such logic is invisible in a decode (its INIT reads as RAM init).
  R4  ERROR   design has an EG_LOGIC_MBOOT (decoded MBOOT) but header cfg2 bit 0 (mult_boot_en) is clear: the chip
              ignores the reboot trigger (seen on hardware and in silicon test si1; TD sets the bit exactly then).
      ERROR   cfg2 PLL enable bits 23..26 (bit 23+k = block k: 0 x0y0, 1 x0y71, 2 x40y71, 3 x40y0) != the decoded PLL
              sites: TD sets bit 23+k iff block k is written (588 builds, 0 violations); on hardware a written PLL
              without its bit has no clock; a bit without a written PLL enables an unconfigured PLL.
      WARNING cfg2 bit 0 set without an MBOOT.
  R5a ERROR   output pad (MODE OUT) with the TS latch (TO_DFFMODE LATCH, TO_REGSET SET) and an unrouted ts: the open
              ts reads 1, the latch passes it, the output is off (on hardware: a colour channel lost). MODE BI: WARNING.
  R5b WARNING ODDR pad (ODDRMODE set) whose do_0 and do_1 are the same constant level (open = 1): the pad outputs a
              constant where a clock is normally forwarded (on hardware: forwarded clocks stopped, flat traces).
  R5c WARNING IO register / DDR pad (DO_DFFMODE / IN_DFFMODE / ODDRMODE / IDDRMODE) with none of its clock pins
              routed (the register never clocks; on hardware: black screen).
  R5d INFO    GND ties on pins that read 1 when open (chipfacts OPEN1) and that the cell's width ignores; with --ref:
      WARNING every open -> GND change against a reference decode on such pins .
  R7  ERROR   decoder anomaly "iol iogclk without its gclk_to_io / iospine enable" (IO-register clock through a
              bit-less join: no clock on silicon, black screen); decoder anomaly "pibtest differs" (a block CE / SR
              constant of the decode != the pib PIBTEST value); decoder anomaly "clock tile without pip group" (the tile
              loses all its arcs, so R9, R10 and R11 do not see a clock that passes it); decoder anomaly "IO clock in use
              without a source" (an IO clock line with a load in an IO pad tile or the clock divider of its bank, and neither
              a CLKI nor a BRIDGE term in the IO clock tile of the bank: not set, or fed from the fabric, an arc without a
              config bit). A line used only by the other bank of its pair (BRIDGE) or as PLL feedback is not seen.
  R8  (uarch only) new LUT4 / DFF in a whole-slice cell's slice without a free half / with differing settings.
  R9  ERROR   EMB32K clka / clkb fed by local fabric routing (tile clk0 / clk1 <- local*) instead of the global
              clock network: silicon tests si8 / si10 vs si11: writes and OUTREG clock, the read latch
              never loads. 9K RAMs and slices on local clocks work: 32K only.
  R10 INFO    a pad-driven net enters the global clock network through a fabric entry (premux / centre-mux / csb
              pibclk*): TD takes the pad's dedicated path when it has one; TD oracle: 10 s6 hops into
              gclk_ctmux pibclkt0 = 1.78 ns skew. nextpnr: -o clk_dedicated (default on).
              INFO only: the decode does not tell whether the pad has a dedicated path (TD's own t_cov / t_bram2
              builds enter through pibclk too); smoke t_cov / t_binit / t_regset / t_bram2 show it.
  R11         every entry of a net from the fabric into the global network (premux / centre-mux pibclk) is followed back
              over the decoded routing to its source:
      ERROR   RE-ENTRY: a global line feeds the entry, at any distance (silicon tests si13 vs si11: global ->
              X16Y0/clk0 -> premux pibclk2 -> global gives no usable clock edge). Clock and data nets; data is not
              silicon-tested.
      ERROR   an entry that cannot be followed back to the driver of its net.
      WARNING a CLOCK net with several entries, each fed by the driver over fabric: skew between them.
      INFO    a data net with several entries, each fed by the driver over fabric: ordinary paths of the timing
              analysis (no silicon evidence).
              One entry plus clk0/1 -> fabric exits is fine (data route-throughs, e.g. an EXMC data pin).
              The INFO line asks for one check on hardware: in the first image that has it, the block of the named net is
              checked on the chip and the result recorded, before a second image with such a line is used.
  R12 ERROR   MBOOT with ADDR_SOURCE_SEL DYNAMIC and any of the 8 dynamic_addr pins (PIB x0y70 D7 C7 B7 A7 C6 B6 A6 D6)
              without an arc (no GND, no net): an open pin floats high, so a constant-0 address bit that the
              build dropped (a GND_DRV cell skipped by the bitgen) makes the reload address wrong (RELOAD-B review F1/D3).
              A decode with one GND arc removed fails it; STATIC mode is not checked (the address is in the fuses).

Usage: drc.py NL_DIR [--bitstream FPGA.BIN] [--netlog NETLIST.LOG] [--ref REF_NL_DIR]
                  [--mode error|warn] [--json OUT.json] [--list N]
NL_DIR's parent: fpga.bin and netlist.log are used when present and not given. Exit 1 if an ERROR (mode error).
"""
import argparse
import collections
import json
import os
import re
import subprocess
import sys
import tempfile

from . import bels  # noqa: E402
from . import chipfacts  # noqa: E402
from .netlist import rnode  # noqa: E402

ERROR, WARNING, INFO = "ERROR", "WARNING", "INFO"
SLICES = ("MSLICE", "LSLICE")
IOREG_KEYS = ("DO_DFFMODE", "IN_DFFMODE", "ODDRMODE", "IDDRMODE")
PAD_CLOCKS = ("clk", "ipclk", "isclk", "opclk", "osclk")


class Findings(list):
    def add(self, rule, level, msg, pins=()):
        self.append({"rule": rule, "level": level, "msg": msg, "pins": list(pins)})

    def count(self, level):
        return sum(1 for f in self if f["level"] == level)


def pstr(v):
    """parameter value as a plain string (routed JSON values may carry a trailing blank)"""
    return str(v).strip()


# ---------------------------------------------------------------- decoded design model
class Decoded:
    """cells.json + nets.json of netlist.py: pin states open / GND / VCC / sig  and used outputs."""

    def __init__(self, nl_dir):
        self.dir = nl_dir
        self.cells = json.load(open(os.path.join(nl_dir, "cells.json")))
        nets = json.load(open(os.path.join(nl_dir, "nets.json")))
        self.state = {}
        self.used = set()
        for n in nets.values():
            if n["sinks"]:
                for c, p in n["drivers"]:
                    self.used.add((c, p))
            if not n["drivers"]:
                continue
            dc, dp = n["drivers"][0]
            v = ("GND" if dp == "gnd" else "VCC") if dc == "const" else "sig"
            for c, p in n["sinks"]:
                self.state[(c, p)] = v

    def st(self, cell, pin):
        return self.state.get((cell, pin), "open")

    def level(self, cell, pin):
        """logic level of an input: 0 / 1 for constants (open = 1 on this chip), None for a signal"""
        return {"GND": 0, "VCC": 1, "open": 1}.get(self.st(cell, pin))


# ---------------------------------------------------------------- rules on a decoded design
def bram_port_writes(d, name, c, port):
    """True / None (maybe) / False: can port A/B of a BRAM9K write? WExMUX 0 = never; pin (or INV) with GND / open."""
    mux = pstr(c["params"].get("WE%sMUX" % port, "SIG"))
    if mux == "0":
        return False
    if mux == "1":
        return True
    lv = d.level(name, "we" + port.lower())
    if lv is None:
        return None
    return bool(lv ^ (mux == "INV"))


def r1_bram_x9(d, F):
    hits = []
    pdpw = []
    for name, c in sorted(d.cells.items()):
        if c["type"] == "BRAM" and pstr(c["params"].get("MODE", "")).startswith("PDPW"):
            pdpw += ["%s.addr%s_%d" % (name, p, b) for p in "ab" for b in range(4) if d.st(name, "addr%s_%d" % (p, b)) == "GND"]
            continue
        if c["type"] != "BRAM" or pstr(c["params"].get("MODE", "")).startswith("FIFO"):
            continue
        for port in "AB":
            if pstr(c["params"].get("DATA_WIDTH_%s" % port, "9")) != "9":
                continue
            w = bram_port_writes(d, name, c, port)
            pin = "addr%s_0" % port.lower()
            s = d.st(name, pin)
            if w is not False and s == "GND":
                hits.append("%s.%s" % (name, pin))
            elif w is not False and s == "sig":
                F.add("R1", INFO, "%s port %s x9: addr[0] driven by a signal = write enable of that port (si3)"
                      % (name, port), ["%s.%s" % (name, pin)])
    if hits:
        F.add("R1", ERROR, "%d BRAM9K x9 write port(s) with addr[0] tied to GND: x9 writes only when addr[0] = 1 "
              "(silicon si3; scrambled display on hardware) -> leave it open (reads 1)" % len(hits), hits)
    if pdpw:
        F.add("R1", ERROR, "%d PDPW8K low address pin(s) tied to GND: the RAM is not written on silicon (hardware "
              "2026-11-14 hist RAM, meas 0) -> leave them open or tie 1 as stock" % len(pdpw), pdpw)


def r2_slice_sr(d, F):
    hits = []
    for name, c in sorted(d.cells.items()):
        if c["type"] not in SLICES:
            continue
        if not any((name, q) in d.used for q in ("q_0", "q_1")):
            continue
        if pstr(c["params"].get("SRMUX", "SR")) in ("0", "INV"):
            continue
        if d.st(name, "sr") == "open":
            hits.append("%s.sr" % name)
    if hits:
        F.add("R2", ERROR, "%d slice(s) with used flip-flops, sr unrouted and SRMUX = pin: an open sr reads 1 = reset "
              "asserted (silicon si2) -> SRMUX 0 (no reset) or route sr" % len(hits), hits)


def r3_dpram_decoded(d, F):
    tiles = collections.defaultdict(dict)
    for name, c in d.cells.items():
        if c["type"] == "MSLICE":
            tiles[c["tile"]][c["site"]] = (name, c)
    hits = []
    for t, s in sorted(tiles.items()):
        if not any(pstr(c["params"].get("MODE", "")) == "DPRAM" for _, c in s.values()):
            continue
        for name, c in s.values():
            hits += ["%s.%s" % (name, q) for q in ("q_0", "q_1") if (name, q) in d.used]
    if hits:
        F.add("R3", WARNING, "%d flip-flop output(s) used in DPRAM-mode MSLICE pairs: TD never places logic there; "
              "logic in a DPRAM half becomes RAM (MODE DPRAM = one bit for slices 0/1; F6n CH2 loss). Fine only if "
              "the tile is a ROM (write enable constant 0) and the slice holds nothing but the FFs" % len(hits), hits)


def tiles_mboot(tiles_f):
    """MBOOT from the config tile terms (decoded.json), for decodes made before eg4_netlist emitted an MBOOT cell"""
    if not tiles_f or not os.path.exists(tiles_f):
        return False
    return any("PROPERTY(CFG.MBOOT_AUTO_SEL,ENABLE)" in v.get("terms", ())
               for v in json.load(open(tiles_f)).values() if v.get("type") == "config")


def r12_mboot_dynamic_addr(d, F):
    """R12: a DYNAMIC MBOOT needs an arc (GND or a net) on every dynamic_addr pin; the decode's open state = no arc."""
    for name, c in d.cells.items():
        if c["type"] != "MBOOT" or c.get("params", {}).get("ADDR_SOURCE_SEL") != "DYNAMIC":
            continue
        pins = {}
        for p in c.get("pins", {}):
            m = re.fullmatch(r"(?:mboot_)?dynamic_addr[_\[]?(\d+)\]?", p)
            if m:
                pins[int(m.group(1))] = p
        missing = [i for i in range(8) if i not in pins]
        if missing:
            F.add("R12", ERROR, "MBOOT %s ADDR_SOURCE_SEL DYNAMIC: dynamic_addr bit(s) %s not in the decode (cannot be checked)"
                  % (name, missing), [name])
        opn = sorted(i for i, p in pins.items() if d.st(name, p) == "open")
        if opn:
            F.add("R12", ERROR, "MBOOT %s ADDR_SOURCE_SEL DYNAMIC: dynamic_addr bit(s) %s have no arc (neither GND nor a net): "
                  "the open pin floats high, the reload address is wrong (RELOAD-B review F1)" % (name, opn),
                  ["%s.%s" % (name, pins[i]) for i in opn])


# PLL block id k = header cfg2 bit 23+k and bitstream mem block (1, k)
PLL_BLOCK_ID = {"x0y0": 0, "x0y71": 1, "x40y71": 2, "x40y0": 3}


def r4_header(d, F, cfg2, mboot_terms=False):
    has_mboot = mboot_terms or any(c["type"] == "MBOOT" for c in d.cells.values())
    if cfg2 is None:
        F.add("R4", INFO, "no bitstream header given: cfg2 checks skipped (design has %s)"
              % ("an MBOOT" if has_mboot else "no MBOOT"))
        return
    if has_mboot and not cfg2 & 1:
        F.add("R4", ERROR, "design has EG_LOGIC_MBOOT but header cfg2 = %08x has bit 0 (mult_boot_en) clear: the chip "
              "ignores the reboot trigger (silicon test si1)" % cfg2, ["mboot"])
    if cfg2 & 1 and not has_mboot:
        F.add("R4", WARNING, "header cfg2 = %08x enables multiboot (bit 0) but the design has no EG_LOGIC_MBOOT "
              "(TD sets the bit exactly with one)" % cfg2)
    sites = sorted(PLL_BLOCK_ID[c["tile"].rsplit("_", 1)[-1]] for c in d.cells.values() if c["type"] == "PLL")
    en = [k for k in range(4) if cfg2 >> (23 + k) & 1]
    if en != sites:
        F.add("R4", ERROR, "header cfg2 = %08x PLL enables (bits 23..26) %s != decoded PLL blocks %s: TD sets bit 23+k "
              "iff block k is written (588 builds); a PLL without its bit has no clock" % (cfg2, en, sites))


def r5_pads(d, F, ts_sites=None):
    ts_err, ts_warn, oddr, noclk = [], [], [], []
    for name, c in sorted(d.cells.items()):
        if c["type"] != "PAD":
            continue
        p = {k: pstr(v) for k, v in c["params"].items()}
        mode = p.get("MODE", "")
        latch = p.get("TO_DFFMODE") == "LATCH" and p.get("TO_REGSET", "SET") == "SET"
        if not latch and ts_sites is not None and (c.get("tile"), c.get("site")) in ts_sites:
            latch = p.get("TO_DFFMODE", "LATCH") == "LATCH"
        if latch and mode in ("OUT", "BI") and d.st(name, "ts") == "open":
            (ts_err if mode == "OUT" else ts_warn).append("%s.ts" % name)
        if p.get("ODDRMODE") and mode in ("OUT", "BI"):
            l0, l1 = d.level(name, "do_0"), d.level(name, "do_1")
            if l0 is not None and l0 == l1:
                oddr.append("%s.do_0/do_1 = %d/%d (%s/%s)" % (name, l0, l1, d.st(name, "do_0"), d.st(name, "do_1")))
        if any(p.get(k) for k in IOREG_KEYS) and all(d.st(name, k) == "open" for k in PAD_CLOCKS if k in c["pins"]):
            noclk.append("%s.clk" % name)
    if ts_err:
        F.add("R5a", ERROR, "%d output pad(s) behind the SET TS latch with ts unrouted: open ts = 1 = output off "
              "(on hardware: a colour channel lost) -> tie ts to GND" % len(ts_err), ts_err)
    if ts_warn:
        F.add("R5a", WARNING, "%d bidirectional pad(s) behind the SET TS latch with ts unrouted (never drives)"
              % len(ts_warn), ts_warn)
    if oddr:
        F.add("R5b", WARNING, "%d ODDR pad(s) with both data inputs at the same constant level: constant output "
              "where a forwarded clock is usual (do_1 GND = flat traces on hardware; open reads 1)" % len(oddr), oddr)
    if noclk:
        F.add("R5c", WARNING, "%d IO register pad(s) without any routed clock pin" % len(noclk), noclk)


def unused_by_width(c, pin):
    """True if this OPEN1 input of a BRAM / FIFO is ignored by the configured width (silicon si1-si4)."""
    m = re.match(r"^(addr|di)([ab])_(\d+)$", pin)
    if not m or c["type"] not in ("BRAM", "FIFO"):
        return False
    kind, port, bit = m.group(1), m.group(2).upper(), int(m.group(3))
    p = c["params"]
    if pstr(p.get("MODE", "")).startswith("PDPW"):
        return kind == "addr" and bit < 4
    w = int(pstr(p.get("DATA_WIDTH_%s" % port, "9")) or 9)
    low = {9: 3, 18: 4, 4: 2, 2: 1, 1: 0}.get(w, 0)
    if kind == "addr":
        return bit < low and not (w == 9 and bit == 0)          # x9 addr[0] = write enable (R1)
    return bit >= w if w < 9 else False


def r5d_open1_gnd(d, F, ref=None):
    n = collections.Counter()
    for name, c in d.cells.items():
        if c["type"] in SLICES:
            continue
        for pin, (_, dirn) in c["pins"].items():
            if dirn == "in" and d.st(name, pin) == "GND" and chipfacts.open1(c["type"], pin) \
                    and unused_by_width(c, pin):
                n["%s %s" % (c["type"], re.sub(r"_\d+$", "", pin))] += 1
    if n:
        F.add("R5d", INFO, "GND ties on width-ignored pins that read 1 when open (TD leaves them open; silicon "
              "ignores them except x9 addr[0]): %s" % ", ".join("%s %d" % kv for kv in sorted(n.items())))
    if ref is None:
        return
    hits = []
    for name, c in sorted(d.cells.items()):
        rc = ref.cells.get(name)
        if c["type"] in SLICES or not rc or rc["type"] != c["type"]:
            continue
        for pin, (_, dirn) in sorted(c["pins"].items()):
            if dirn == "in" and chipfacts.open1(c["type"], pin) and ref.st(name, pin) == "open" \
                    and d.st(name, pin) == "GND":
                hits.append("%s.%s" % (name, pin))
    if hits:
        F.add("R5d", WARNING, "%d pin(s) open in the reference (reads 1) but tied to GND here" % len(hits), hits)


def r7_anomalies(F, anomalies):
    bad = {k: v for k, v in anomalies.items() if "iol iogclk without" in k}
    if bad:
        F.add("R7", ERROR, "IO-register clock(s) through a bit-less join (decoder: iol iogclk without its gclk_to_io / "
              "iospine enable): no clock on silicon (black screen)", sorted(bad))
    pib = {k: v for k, v in anomalies.items() if k.startswith("pibtest differs")}
    if pib:   # block control constant (CE / SR) of the decode != TD's PIBTEST value: the model runs another block
        F.add("R7", ERROR, "block control constant(s) differ from the pib PIBTEST value (decoder: pibtest differs)", sorted(pib))
    lost = sorted(k for k in anomalies if k.startswith("clock tile without pip group"))
    if lost:
        F.add("R7", ERROR, "clock tile(s) the decoder cannot match to the routing architecture: their arcs are lost, R9, R10 and "
              "R11 do not see them", lost)
    dark = sorted(k for k in anomalies if k.startswith("IO clock in use without a source"))
    if dark:
        F.add("R7", ERROR, "IO clock line(s) with loads and no source in the decode: not set, or fed from the fabric, which has no "
              "config bit", dark)


def check_decoded(nl_dir, cfg2=None, anomalies=None, ref_dir=None, tiles=None):
    F = Findings()
    d = Decoded(nl_dir)
    r1_bram_x9(d, F)
    r2_slice_sr(d, F)
    r3_dpram_decoded(d, F)
    r4_header(d, F, cfg2, tiles_mboot(tiles))
    r12_mboot_dynamic_addr(d, F)
    r5_pads(d, F)
    r5d_open1_gnd(d, F, Decoded(ref_dir) if ref_dir else None)
    r7_anomalies(F, anomalies or {})
    r9_bram32k_clk(nl_dir, F)
    r10_pad_pibclk(nl_dir, F)
    r11_clk_reentry(nl_dir, F)
    return F


def r9_bram32k_clk(nl_dir, F):
    """EMB32K clka / clkb must come from the global network: no clk0 / clk1 <- local* arc on its net"""
    cells = json.load(open(os.path.join(nl_dir, "cells.json")))
    nets = json.load(open(os.path.join(nl_dir, "nets.json")))
    af = os.path.join(nl_dir, "arcs.json")
    want = {}                                       # (tile, WIRE, net) -> cell.pin
    for nid, n in nets.items():
        for c, p in n["sinks"]:
            if p in ("clka", "clkb") and cells.get(c, {}).get("type") == "EMB_32K":
                pw = cells[c]["pins"].get(p)
                if pw:
                    (x, y, w), _ = pw
                    want[("x%dy%d" % (x, y), w.upper(), nid)] = "%s.%s" % (c, p)
    if not want:
        return
    if not os.path.exists(af):
        F.add("R9", INFO, "%s has no arcs.json: EMB32K clock-source check skipped" % nl_dir)
        return
    hits = ["%s <- %s/%s (net %s)" % (want[(t, d, n)], t, s, n) for t, d, s, n in json.load(open(af))
            if (t, d, n) in want and s.upper().startswith("LOCAL")]
    if hits:
        F.add("R9", ERROR, "%d EMB32K clock pin(s) fed by local fabric routing instead of the global clock network: "
              "the 32K read latch never loads (silicon si8 / si10 vs si11)" % len(hits), sorted(hits))


def r10_pad_pibclk(nl_dir, F):
    """Pad clock through a fabric entry (pibclk) into the global network"""
    af = os.path.join(nl_dir, "arcs.json")
    if not os.path.exists(af):
        return
    cells = json.load(open(os.path.join(nl_dir, "cells.json")))
    nets = json.load(open(os.path.join(nl_dir, "nets.json")))
    hits = set()
    for t, d, s, n in json.load(open(af)):
        if t.startswith("gclk_") and s.upper().startswith("PIBCLK"):
            drv = nets.get(n, {}).get("drivers", [])
            if drv and cells.get(drv[0][0], {}).get("type") == "PAD":
                hits.add("net %s from %s.%s enters at %s/%s" % (n, drv[0][0], drv[0][1], t, s))
    if hits:
        F.add("R10", INFO, "%d pad clock(s) enter the global network through a fabric entry (pibclk) instead of "
              "the pad's dedicated path (skew; [c34] t_io 1.78 ns)" % len(hits), sorted(hits))


def _pibclk_node(tile, port):
    """Routing node (x, y, wire) that IS a fabric-entry port (eg4_chipdb unions, block ports of the chip db), else None:
    premux lr pibclk0/1 = (x, y) clk0/1, 2/3 = (x, y-1) clk0/1; premux tb 2/3 = (x-3, y); ctmux pibclk[bt]0 = d5, 1 = clk0"""
    m = re.match(r"^gclk_(premux|ctmux)_x(\d+)y(\d+)$", tile)
    p = re.match(r"^PIBCLK([BT]?)(\d)$", port.upper())
    if not m or not p:
        return None
    x, y, k = int(m.group(2)), int(m.group(3)), int(p.group(2))
    if m.group(1) == "ctmux":
        return (x, y, "clk0" if k == 1 else "d5")
    if k >= 2:
        x, y = (x, y - 1) if x in (0, 40) else (x - 3, y)
    return (x, y, "clk%d" % (k % 2))


def _fabric_feeds(arcs):
    """Decoded routing-tile arcs -> node -> [source]; a source is a node, or the name of a constant or global line"""
    feeds = collections.defaultdict(list)
    for t, d, s, _ in arcs:
        m = re.match(r"^x(\d+)y(\d+)$", t)
        if m:
            x, y, s = int(m.group(1)), int(m.group(2)), s.lower()
            line = s in ("gnd", "vdd", "vcc") or s.startswith("gclk")
            feeds[rnode(x, y, d)].append(s if line else rnode(x, y, s))
    return feeds


def _entry_source(node, feeds, drivers):
    """Follow a node back to all its sources -> (kind, end, path): "global" (a global line at any distance), "lost" (an
    end that is neither, or no end at all) or "driver" (every way back ends at the same pin of `drivers`)"""
    ends, seen, todo = [], {node}, [(node, (node,))]
    while todo:
        n, path = todo.pop()
        if n in drivers:
            ends.append(("driver", n, path))
        elif isinstance(n, str):
            ends.append(("global" if n.startswith("gclk") else "lost", n, path))
        elif n not in feeds:
            ends.append(("lost", n, path))
        for s in feeds.get(n, ()) if n not in drivers else ():
            if s not in seen:
                seen.add(s)
                todo.append((s, path + (s,)))
    for kind in ("global", "lost"):
        for e in ends:
            if e[0] == kind:
                return e
    if len({e[1] for e in ends}) != 1:                     # a loop without a source, or several drivers
        return "lost", node, (node,)
    return ends[0]


def _clock_nets(cells, nets):
    """Nets on a clock pin: clk, clka, isclk, dpram_wclk, refclk_3, clki_0 ..., not the PLL's clock enables and phase
    selects, and not the clk pin of a slice without a used flip-flop (tile clk0/1 also carries data into the fabric)"""
    used = {c for n in nets.values() if n["sinks"] for c, p in n["drivers"] if p in ("q_0", "q_1")}
    return {k for k, n in nets.items() for c, p in n["sinks"]
            if "clk" in p and not p.startswith(("enclk", "psclksel"))
            and (p != "clk" or cells[c]["type"] not in SLICES or c in used)}


def r11_clk_reentry(nl_dir, F):
    """Fabric entries into the global network: each is followed back to its source"""
    af = os.path.join(nl_dir, "arcs.json")
    if not os.path.exists(af):
        return
    arcs = json.load(open(af))
    entries = collections.defaultdict(set)                 # net -> {(clock tile, port)}
    for t, _, s, n in arcs:
        if t.startswith("gclk_") and s.upper().startswith("PIBCLK"):
            entries[n].add((t, s))
    if not entries:
        return
    cells = json.load(open(os.path.join(nl_dir, "cells.json")))
    nets = json.load(open(os.path.join(nl_dir, "nets.json")))
    feeds = _fabric_feeds(arcs)
    name = lambda n: n.upper() if isinstance(n, str) else "x%dy%d/%s" % (n[0], n[1], n[2].upper())
    reentry, lost, parallel = {}, {}, {}
    for net, ports in entries.items():
        drivers = {p if c == "const" else tuple(cells[c]["pins"][p][0]) for c, p in nets.get(net, {}).get("drivers", [])}
        nodes, bad = set(), False
        for t, port in sorted(ports):
            node = _pibclk_node(t, port)
            kind, end, path = _entry_source(node, feeds, drivers) if node else ("lost", None, ())
            nodes.add(node)
            if kind != "driver":
                bad = True
                (reentry if kind == "global" else lost).setdefault(net, []).append(
                    " <- ".join(["%s/%s" % (t, port)] + [name(n) for n in path]))
        if not bad and len(nodes) > 1:
            parallel[net] = ["%s/%s" % e for e in sorted(ports)]
    clocks = _clock_nets(cells, nets)
    text = lambda d, sep: ["net %s%s: %s" % (n, " (clock)" if n in clocks else "", sep.join(v))
                           for n, v in sorted(d.items(), key=lambda e: str(e[0]))]
    if reentry:
        F.add("R11", ERROR, "%d net(s) re-enter the global network: global line -> fabric -> premux / centre-mux pibclk "
              "-> global line (silicon si13: a clock has no usable edge; data not silicon-tested)" % len(reentry),
              text(reentry, "; "))
    if lost:
        F.add("R11", ERROR, "%d net(s) enter the global network from the fabric with an entry that cannot be followed "
              "back to the net's driver" % len(lost), text(lost, "; "))
    clk = {n: e for n, e in parallel.items() if n in clocks}
    data = {n: e for n, e in parallel.items() if n not in clk}
    if clk:
        F.add("R11", WARNING, "%d CLOCK net(s) enter the global network from the fabric more than once, each entry fed by "
              "the driver (skew between the entries; no silicon evidence)" % len(clk), text(clk, ","))
    if data:
        F.add("R11", INFO, "%d data net(s) enter the global network from the fabric more than once, each entry fed by the "
              "driver over fabric (ordinary timed paths; no silicon evidence)" % len(data), text(data, ","))


# ---------------------------------------------------------------- routed JSON (nextpnr) rules
def check_routed(routed):
    """R3 on a nextpnr routed JSON : exact, sees LUT4 / DFF bels"""
    F = Findings()
    mods = routed["modules"]
    mod = next((m for m in mods.values() if m.get("attributes", {}).get("top")), next(iter(mods.values())))
    tiles = collections.defaultdict(list)
    for name, c in mod["cells"].items():
        loc = bels.cell_bel_loc(c)
        kind_n = bels.bel_kind(loc[2]) if loc else None
        if kind_n:
            tiles[(loc[0], loc[1])].append((kind_n[0], kind_n[1], name, c))
    hits = []
    for (x, y), cells in sorted(tiles.items()):
        dp = [c for kind, n, _, c in cells if kind == "SLICE" and n < 2 and c["type"] == "EG_PHY_MSLICE"
              and pstr(c["parameters"].get("MODE", "")) == "DPRAM"]
        if not dp:
            continue
        for kind, n, name, c in cells:
            if (kind in ("LUT", "FF") and n < 4) or (kind == "SLICE" and n < 2 and c not in dp):
                hits.append("X%dY%d %s%d %s (%s)" % (x, y, kind, n, name, c["type"]))
    if hits:
        F.add("R3", ERROR, "%d LUT / FF / non-DPRAM cell(s) in the MSLICE pair of a DPRAM tile: they become RAM "
              "(MODE DPRAM is one bit for slices 0/1; [ch2] F6n CH2 loss)" % len(hits), hits)
    return F


# ---------------------------------------------------------------- helpers
def read_cfg2(bitstream):
    from . import bitfile
    for op, body in bitfile.parse(open(bitstream, "rb").read())["cmds"]:
        if op == 0xC3:
            return int.from_bytes(body, "big")
    return None


def read_anomalies(log):
    out = {}
    for line in open(log):
        m = re.match(r"^anomaly: (.*) (\d+)$", line.strip())
        if m:
            out[m.group(1)] = int(m.group(2))
    return out


def report(F, out=sys.stdout, nlist=20, title="eg4_drc"):
    for f in sorted(F, key=lambda f: ({ERROR: 0, WARNING: 1, INFO: 2}[f["level"]], f["rule"])):
        print("%s %-7s %s: %s" % (title, f["level"], f["rule"], f["msg"]), file=out)
        for p in f["pins"][:nlist]:
            print("    %s" % p, file=out)
        if len(f["pins"]) > nlist:
            print("    ... %d more" % (len(f["pins"]) - nlist), file=out)
    ne, nw = F.count(ERROR), F.count(WARNING)
    rules = sorted({f["rule"] for f in F if f["level"] in (ERROR, WARNING)})
    # (the clean summary avoids the word "error": the regression scripts grep 'RESULT|ERROR|rror' and take line 1)
    tag = (" [" + " ".join(rules) + "]") if rules else ""
    if ne:
        print("%s FAIL: %d ERROR(s), %d warning(s)%s" % (title, ne, nw, tag), file=out)
    else:
        print("%s PASS: no design-rule violation, %d warning(s)%s" % (title, nw, tag), file=out)
    return ne


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("nl_dir")
    ap.add_argument("--bitstream")
    ap.add_argument("--netlog")
    ap.add_argument("--ref")
    ap.add_argument("--routed", help="nextpnr routed JSON: also run the placement rule R3 on it")
    ap.add_argument("--mode", default=os.environ.get("EG4_DRC", "error"), choices=("error", "warn", "off"))
    ap.add_argument("--json")
    ap.add_argument("--list", type=int, default=20)
    a = ap.parse_args()
    if a.mode == "off":
        print("eg4_drc: off")
        return 0
    up = os.path.dirname(os.path.abspath(a.nl_dir.rstrip("/")))
    bs = a.bitstream or (os.path.join(up, "fpga.bin") if os.path.exists(os.path.join(up, "fpga.bin")) else None)
    lg = a.netlog or (os.path.join(up, "netlist.log") if os.path.exists(os.path.join(up, "netlist.log")) else None)
    tl = os.path.join(up, "tiles", "decoded.json")
    print("eg4_drc: %s  bitstream %s  decoder log %s" % (a.nl_dir, bs or "-", lg or "-"))
    F = check_decoded(a.nl_dir, cfg2=read_cfg2(bs) if bs else None, anomalies=read_anomalies(lg) if lg else None,
                      ref_dir=a.ref, tiles=tl)
    if a.routed:
        F += check_routed(json.load(open(a.routed)))
    ne = report(F, nlist=a.list)
    if a.json:
        json.dump(F, open(a.json, "w"), indent=1)
    return 1 if ne and a.mode == "error" else 0


if __name__ == "__main__":
    sys.exit(main())
