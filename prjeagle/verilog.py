#!/usr/bin/env python3
"""Write gate-level Verilog (TangDynasty EG_PHY_* primitives) from the output of prjeagle.netlist.

Every used slice, IO, RAM, multiplier and PLL becomes one EG_PHY_* instance with the
parameters decoded from the bitstream. Nets are named after their driver pin
(e.g. x20y30_s1_q0); top-level ports use the ball names / nets of the optional pin CSV.

Usage:
  python -m prjeagle.verilog DB_DIR NETLIST_DIR --top NAME --pll-fin pll0=125.000,... -o gate_level.v
         [--pins PINS.csv] [--names NAMES.json] [--gclk DRIVERS.json] [--blocks BLOCKS.json]
         [--sim | --td-consts] [--phys DECODED ARCS RAW] [--bram DIR]

  DB_DIR       chip database directory (arch.txt = pad table, macros/eagle_macro.v = primitive library)
  NETLIST_DIR  output directory of `python -m prjeagle.netlist` (cells.json, nets.json)
  --pins       CSV with the columns ball,net[,iotype]: top-level port name and IO standard per BGA ball
  --pll-fin    PLL input frequencies in MHz for the timing tools, "<cell>=<MHz>,..." (design data of the caller)
  --blocks     JSON {"cells": {cell: {...}}}: adds BLOCK/ROLE/CONF attributes to instances
"""
import argparse
import collections
import csv
import json
import os
import re
import sys

from . import chipfacts, diffpads, padtable

PRIM = {"MSLICE": "EG_PHY_MSLICE", "LSLICE": "EG_PHY_LSLICE", "PAD": "EG_PHY_PAD", "BRAM": "EG_PHY_BRAM",
        "FIFO": "EG_PHY_FIFO", "EMB_32K": "EG_PHY_BRAM32K", "DSP": "EG_PHY_MULT18", "PLL": "EG_PHY_PLL",
        "MBOOT": "EG_LOGIC_MBOOT", "OSC": "EG_PHY_OSC",
        "CSB": "EG_PHY_CSB", "IOCLK": "EG_PHY_IOCLK", "CLKDIV": "EG_PHY_CLKDIV"}


# memory-init blocks (DIR/t0_id<NNN>.bin, one file per memory block id); main() defaults it to NETLIST_DIR/../dump/bram
BRAM_DIR = None


# cell types whose open (unrouted) input bits read 1; the writer itself uses chipfacts.OPEN1 (per pin, all
# modes); this tuple stays for other scripts that import it
OPEN1_BLOCKS = ("BRAM", "BRAM32K", "EMB_32K", "FIFO", "DSP", "PLL", "PAD")

def bram_init_params(c, stats):
    """INIT_xx / INITP_xx of a block RAM from its type-0 memory-init blocks (id = the site's RID).
    9K: block RID = 1024 words of 9 bits, MSB first; word k = {INITP bit k, INIT byte k}.
    32K: blocks RID..RID+3, word k of block j = INIT byte 1024 j + k (9th bit unused).
    (TD oracle: EG_LOGIC_BRAM INIT_FILE -> TD's pack.v INIT_xx -> its ed blocks)
    Returns {} for all-zero contents (TD writes no blocks for them in small designs)."""
    rid = c.get("mem", {}).get("RID")
    if not BRAM_DIR or rid is None:
        return {}
    def words(bid):
        f = os.path.join(BRAM_DIR, "t0_id%03d.bin" % bid)
        if not os.path.exists(f):
            return [0] * 1024
        v = int.from_bytes(open(f, "rb").read()[:1152], "big")
        return [(v >> (9216 - 9 * (k + 1))) & 0x1FF for k in range(1024)]
    out = {}
    if c["type"] == "BRAM":
        w = words(rid)
        init = sum((x & 0xFF) << (8 * k) for k, x in enumerate(w))
        initp = sum((x >> 8) << k for k, x in enumerate(w))
        if not init and not initp:
            return {}
        for i in range(32):
            out["INIT_%02X" % i] = "256'h%064x" % (init >> (256 * i) & ((1 << 256) - 1))
        for i in range(4):
            out["INITP_%02X" % i] = "256'h%064x" % (initp >> (256 * i) & ((1 << 256) - 1))
    else:
        w = sum((words(rid + j) for j in range(4)), [])
        if any(x >> 8 for x in w):
            stats["BRAM32K init: 9th bit set (ignored)"] += 1
        init = sum((x & 0xFF) << (8 * k) for k, x in enumerate(w))
        if not init:
            return {}
        for i in range(128):
            out["INIT_%02X" % i] = "256'h%064x" % (init >> (256 * i) & ((1 << 256) - 1))
    stats["block RAM with initial contents"] += 1
    return out


def parse_macros(path):
    """module -> {'params': {name: default}, 'ports': {name: (dir, width)}}"""
    txt = open(path).read()
    mods = {}
    for m in re.finditer(r"^module\s+(\w+)\s*(.*?)^endmodule", txt, re.S | re.M):
        name, body = m.group(1), m.group(2)
        body = re.sub(r"//[^\n]*", "", body)
        params = {}
        for pm in re.finditer(r"parameter\s+(?:\[[^\]]*\]\s*)?(\w+)\s*=\s*([^;]+);", body):
            params[pm.group(1)] = pm.group(2).strip()
        ports = {}
        for pm in re.finditer(r"\b(input|output|inout)\s+(?:wire\s+|reg\s+)?(\[(\d+)\s*:\s*(\d+)\]\s*)?([^;]+);", body):
            w = int(pm.group(3)) - int(pm.group(4)) + 1 if pm.group(2) else 1
            for n in pm.group(5).split(","):
                n = n.strip()
                if re.match(r"^\w+$", n):
                    ports[n] = (pm.group(1), w)
        mods[name] = {"params": params, "ports": ports}
    return mods


def vname(s):
    return re.sub(r"\W", "_", s)


def split_port(p):
    m = re.match(r"^(\w+?)_(\d+)$", p)
    return (m.group(1), int(m.group(2))) if m else (p, None)


class Writer:
    def __init__(self, cells, nets, macros, pads, pins, rename=None):
        self.cells, self.nets, self.mac = cells, nets, macros
        self.pll_fin = {}   # PLL input frequencies in MHz for TD timing (--pll-fin, design data of the caller)
        rename = rename or {}
        self.pin_net = {}
        self.names = {}
        self.stats = collections.Counter()
        for nid, n in nets.items():
            if not n["drivers"] or not n["sinks"]:      # unread outputs stay unconnected
                continue
            d = n["drivers"][0]
            if d[0] == "const":
                name = "1'b0" if d[1] == "gnd" else "1'b1"
            else:
                name = vname(rename.get("%s.%s" % (d[0], d[1])) or "%s_%s" % (d[0], d[1]))
            self.names[nid] = name
            for c, p in n["drivers"] + n["sinks"]:
                self.pin_net[(c, p)] = nid
        self.top = {}
        ball, padrow = {}, {}
        for p in pads:
            m = re.match(r"p([lrtb])(\d+)([a-d])$", p["pad"])
            if m:
                n = int(m.group(2))
                xy = {"l": (0, n), "r": (40, n), "t": (n, 71), "b": (n, 0)}[m.group(1)]
                ball[(xy, "abcd".index(m.group(3)))] = p["ball"]
                padrow[(xy, "abcd".index(m.group(3)))] = p
        netname = {r["ball"]: r["net"] for r in pins if r["net"]}
        self.pinrow = {r["ball"]: r for r in pins}
        # cell of the second leg of an LVDS input -> its comment line; such a pad gets no port and no instance
        self.second_legs = diffpads.second_inputs(
            {c: (padrow[(v["x"], v["y"]), v["site"]], v["params"], v["mem"], [p for p in v["pins"] if self.net(c, p)])
             for c, v in cells.items() if v["type"] == "PAD" and ((v["x"], v["y"]), v["site"]) in padrow})
        for c, v in cells.items():
            if v["type"] == "PAD" and c not in self.second_legs:
                b = ball.get(((v["x"], v["y"]), v["site"]), "")
                self.top[c] = (netname.get(b) or "pad_" + b.lower(), b, v["params"].get("MODE", "IN"))

    def net(self, cell, port):
        nid = self.pin_net.get((cell, port))
        return self.names.get(nid) if nid else None

    def params(self, cell, c, prim):
        allowed = self.mac[prim]["params"]
        out, skipped = {}, []
        p = dict(c["params"])
        t = c["type"]
        if t == "MSLICE":
            for i in (0, 1):
                out["INIT_LUT%d" % i] = "16'h%04x" % c["mem"].get("LUT%d" % i, 0)
        elif t == "LSLICE":
            for k in ("LUTF0", "LUTG0", "LUTF1", "LUTG1"):
                out["INIT_" + k] = "16'h%04x" % c["mem"].get(k, 0)
        elif t == "PLL":
            for k, v in c["mem"].items():
                if re.match(r"(CLKC\d|REFCLK|FBCLK)_DIV$", k):
                    out[k] = str(v + 1)               # field holds N-1 (confirmed by TD round trip)
                elif re.match(r"CLKC\d_CPHASE$", k):
                    out[k] = str(v)                   # field = parameter (checked by TD round trip)
                elif re.match(r"CLKC\d_FPHASE$", k):
                    out[k] = str((v + 3) % 8)         # field = (parameter + 5) mod 8 (TD round trip)
                elif k == "ICP_CURRENT":
                    out[k] = str(v + 1)               # field = parameter - 1 (TD round trip)
                elif k in allowed:
                    out[k] = str(v)
            for k in ("GMC_GAIN", "GMC_TEST", "KVCO", "LPF_CAPACITOR", "LPF_RESISTOR", "FREQ_LOCK_ACCURACY"):
                out.setdefault(k, "0")                 # zero fields set no bits; say so explicitly
            out.setdefault("ICP_CURRENT", "1")
            for i in range(5):
                out.setdefault("CLKC%d_DIV" % i, "1")
                out.setdefault("CLKC%d_CPHASE" % i, "0")
                out.setdefault("CLKC%d_FPHASE" % i, "3")       # field 0 = parameter 3
            out.setdefault("REFCLK_DIV", "1")
            out.setdefault("FBCLK_DIV", "1")
            out["FEEDBK_PATH"] = '"CLKC0_EXT"'      # fbclk mux = fabric input (FBCLK_8), likely
            # CLKC<k>_EXT sets no bit; k = the own clkc output on the fbclk net
            # (TD oracles); a decoded internal path (VCO_PHASE_0 / CLKC0_INT) overrides it below
            fb = [self.net(cell, q) for q in c["pins"] if split_port(q)[0] == "fbclk"]
            for q in c["pins"]:
                base, k = split_port(q)
                if base == "clkc" and fb and fb[0] and self.net(cell, q) == fb[0]:
                    out["FEEDBK_PATH"] = '"CLKC%d_EXT"' % (k or 0)
            if self.pll_fin.get(cell):
                out["FIN"] = '"%s"' % self.pll_fin[cell]   # only used by TD timing analysis
            p = {k: v for k, v in p.items() if not k.endswith("FPHASE")}
        elif t == "MBOOT":
            out["ADDR_SOURCE_SEL"] = '"%s"' % p.pop("ADDR_SOURCE_SEL")
            out["STATIC_ADDR"] = p.pop("STATIC_ADDR")
        elif t == "FIFO":
            for k, v in c["mem"].items():
                if k in allowed:
                    out[k] = str(v)
            for k in ("AE", "AF", "F", "AEP1", "AFM1", "FM1", "EP1"):   # a 0 threshold has no bits
                if k in allowed:
                    out.setdefault(k, "0")
        if t in ("BRAM", "EMB_32K"):
            out.update(bram_init_params(c, self.stats))      # initial contents
        if t in ("BRAM", "EMB_32K", "FIFO"):
            # READBACK OFF has bits only where no other F_WEN_0 term is set (PDPW8K absorbs it in MODE,PDPW8K):
            # absent in the decode = not determinable from the bits; ON is the bit-less choice
            p.setdefault("READBACK", "ON")
        if t == "BRAM":
            # MODE SP8K has no bits (TD-built SP8K cells decode MODE-less); the bitgen fill DP8K sets F_WEN_0
            p.setdefault("MODE", "SP8K")
        if t == "DSP":
            # bit-less hardware values differ from the macro defaults (checked by TD round trip)
            p.setdefault("SRMODE", "SYNC")
            for k in ("INPUTREGA", "INPUTREGB", "OUTPUTREG"):
                p.setdefault(k, "DISABLE")
            p.setdefault("MODE", "MULT9X9C")
        if t == "PLL":
            # the bits mean ENABLE (TD writes them for an absent parameter = macro default
            # ENABLE); no bit = DISABLE, said explicitly (bitgen PLL_TD_DEFAULTS fills ENABLE for an absent one)
            for k in ("PLLRST_ENA", "STDBY_ENABLE", "SYNC_ENABLE"):
                p.setdefault(k, "DISABLE")
        if t == "BRAM":
            # BRAM9K RESETMODE: the bit means SYNC; no bit = ASYNC (TD-built twin designs differ only in
            # PROPERTY(EMBn.RESETMODE,SYNC); silicon test si10: rst clears asynchronously) - the macro default is SYNC
            p.setdefault("RESETMODE", "ASYNC")
        if t == "PAD" and "|" in p.get("TSMUX", ""):
            p["TSMUX"] = "INV" if self.net(cell, "ts") else "0"   # bit means INV or 0; routing decides
            self.stats["TSMUX resolved by routing"] += 1
        if t == "PAD":
            # SRMODE: only ASYNC has a bit (iol_*.json); bit-less = SYNC, not the
            # the primitive simulation model / macro default ASYNC
            p.setdefault("SRMODE", "SYNC")
        if t == "PAD" and p.get("IDDRMODE") == "DDRX1":   # other modes refused (pad_refusals)
            # PIPED is bit-less (TD-built test design: NONE pads carry the bit); the PAD default is NONE -> write PIPED
            p.setdefault("IDDRPIPEMODE", "PIPED")
        if t == "PAD":
            # the bits do not fix the IO standard; TD takes it from the pad instance, so use the pin CSV
            row = self.pinrow.get(self.top[cell][1], {})
            if getattr(self, "io_from_decode", False) and p.get("IOTYPE"):
                p["IOTYPE"] = p["IOTYPE"].split("|")[0]        # keep the decoded (bit-exact) value
            else:
                p["IOTYPE"] = row.get("iotype") or "LVCMOS33"
                if row.get("drive"):
                    p["DRIVE"] = row["drive"]
        for k, v in sorted(p.items()):
            if k in allowed and "|" not in v:
                q = v if re.match(r"^\d+$", v) and not allowed[k].startswith('"') else '"%s"' % v
                out[k] = q
            else:
                skipped.append("%s=%s" % (k, v))
        return out, skipped

    def pad_refusals(self, cell, p):
        """IOL settings the bit db encodes but no TD round trip has shown: refuse
        instead of decoding them as something else (iol_*.json values: IDDRMODE DDRX1|DDRX2, ODDRMODE
        DDRX1|DDRX2|DDRX2L, IN/OUTRSTMUX RST|INV; IN_REGSET SET: infer_pad only).
        Before adding a refusal, check that no TD oracle design uses the setting."""
        for ddr in ("IDDRMODE", "ODDRMODE"):
            if p.get(ddr, "OFF") not in (("OFF", "DDRX1", "DDRX2") if ddr == "IDDRMODE" else ("OFF", "DDRX1")):
                raise SystemExit("verilog: %s %s %s: not TD-seen (would decode as DDRX1)" % (cell, ddr, p[ddr]))
        for ddr, mux in (("IDDRMODE", "INRSTMUX"), ("ODDRMODE", "OUTRSTMUX")):
            if p.get(ddr, "OFF") != "OFF" and p.get(mux) == "INV":
                raise SystemExit("verilog: %s %s with an INV reset: not TD-seen (the reset would be dropped)" % (cell, ddr))
    def infer_pad(self, cell, c):
        """IO as plain ports (+ EG_LOGIC_IDDR/ODDR) so TD infers the pads and honours LOCATION.
        TD ignores pin constraints on instantiated EG_PHY_PAD cells."""
        p = c["params"]
        for k in ("INDEL", "OUTDEL"):
            if p.get(k + "MUX", "NODEL") != "NODEL" or str(p.get(k, 0)) != "0":
                raise SystemExit("verilog: %s %s %s %s: the inferred pad (--infer-io) has no delay element, TD would build a pad "
                                 "without it; write the instantiated pad form" % (cell, k + "MUX", p.get(k + "MUX", "NODEL"), p.get(k, 0)))
        top, ball, mode = self.top[cell]
        ovr = getattr(self, "_drv_override", {})
        n = lambda port: ovr.get((cell, port)) or self.net(cell, port)
        L = []
        rst = n("rst") or self.unused_rst()
        # TD maps ASYNCRST DISABLE back to SRMODE ASYNC (TD-built test design): a SYNC IOL reset
        # on an IDDR / ODDR pad has no TD round trip -> refuse instead of writing a DISABLE that TD rebuilds as ASYNC
        for ddr, mux in (("IDDRMODE", "INRSTMUX"), ("ODDRMODE", "OUTRSTMUX")):
            if p.get(ddr, "OFF") != "OFF" and p.get(mux) in ("RST", "INV") and p.get("SRMODE") != "ASYNC":
                raise SystemExit("verilog: %s %s with a %s reset and SRMODE %s: no TD equivalent (TD IOL DDR reset is "
                                 "always ASYNC)" % (cell, ddr, mux, p.get("SRMODE", "default")))
        if p.get("IDDRMODE") == "DDRX2":
            raise SystemExit("verilog: %s IDDRMODE DDRX2: the inferred pad (--infer-io) has no 1:4 register; write the "
                             "instantiated pad form" % cell)
        if p.get("IDDRMODE", "OFF") != "OFF":
            # EG_LOGIC_IDDR has no set value: IN_REGSET SET would reset q0/q1 to 0 -> refuse here only;
            # the physical EG_PHY_PAD form keeps it (the primitive simulation model iq0 = iset; TD round trip: packed as IOL FF)
            if p.get("IN_REGSET") == "SET":
                raise SystemExit("verilog: %s IDDR with IN_REGSET SET: EG_LOGIC_IDDR cannot express the set value" % cell)
            q0, q1 = n("diq_0"), n("diq_1")
            q0 = q0 or "nc_%s_q0" % vname(cell)
            q1 = q1 or "nc_%s_q1" % vname(cell)
            self.nc.update(x for x in (q0, q1) if x.startswith("nc_"))
            L.append("  EG_LOGIC_IDDR #(.ASYNCRST(\"%s\"), .PIPEMODE(\"%s\")) %s (.q1(%s), .q0(%s), .clk(%s), .d(%s), .rst(%s));" % (
                "ENABLE" if p.get("SRMODE") == "ASYNC" else "DISABLE",
                "NONE" if p.get("IDDRPIPEMODE") == "NONE" else "PIPED",   # PIPED is bit-less (TD round trip)
                vname(cell), q1, q0, n("isclk") or n("clk") or "1'b0", top,
                rst if p.get("INRSTMUX") == "RST" else self.unused_rst()))
            self.stats["inferred IO: IDDR"] += 1
            return L
        if n("di") and mode in ("IN", "BI"):
            L.append("  assign %s = %s;" % (n("di"), top))
        if mode in ("OUT", "BI"):
            if p.get("ODDRMODE", "OFF") != "OFF":
                o = "%s_oddr" % vname(cell)
                self.nc.add(o)
                L.append("  EG_LOGIC_ODDR #(.ASYNCRST(\"%s\")) %s (.q(%s), .clk(%s), .d1(%s), .d0(%s), .rst(%s));" % (
                    "ENABLE" if p.get("SRMODE") == "ASYNC" else "DISABLE", vname(cell), o, n("osclk") or "1'b0",
                    # an open ODDR data pin reads 1 on the chip (stock dac_clk / adc_clk1 forward their clock
                    # with do_1 open; tied to 0 the clocks stop on the unit)
                    n("do_1") or "1'b1", n("do_0") or "1'b1", rst if p.get("OUTRSTMUX") == "RST" else self.unused_rst()))
                data = o
                self.stats["inferred IO: ODDR"] += 1
            else:
                data = n("do_0") or "1'b0"
            ts = n("ts")
            if mode == "BI" or ts:
                # TSMUX INV: pad drives while ts = 1; TSMUX 0: always drives
                oe = ts if (ts and "INV" in p.get("TSMUX", "")) else "1'b1"
                L.append("  assign %s = %s ? %s : 1'bz;" % (top, oe, data))
            else:
                L.append("  assign %s = %s;" % (top, data))
        self.stats["inferred IO: %s" % mode] += 1
        return L

    def instance(self, cell, c):
        if c["type"] == "PAD" and cell in self.second_legs:
            self.stats["second legs of LVDS inputs (no pad)"] += 1
            return ["  // " + self.second_legs[cell]]
        if c["type"] == "PAD":
            self.pad_refusals(cell, c["params"])
        if c["type"] == "PAD" and getattr(self, "infer_io", False):
            return self.infer_pad(cell, c)
        prim = PRIM.get(c["type"])
        if not prim:
            self.stats["skipped cell type " + c["type"]] += 1
            return []
        ports = self.mac[prim]["ports"]
        conn = collections.defaultdict(dict)
        # slices with unused flip-flops: leave clk/ce/sr open (they share tile control
        # lines with the other slice of the pair and would form a conflicting control set)
        ff_used = getattr(self, "phys", False) or c["type"] not in ("MSLICE", "LSLICE") or any(
            self.net(cell, q) for q in ("q_0", "q_1"))       # physical mode keeps every pin
        if c["type"] == "LSLICE" and c["params"].get("MODE") == "RAMW":
            ff_used = True                                   # clk = write clock of the distributed RAM
        for port in c["pins"]:
            if not ff_used and port in ("clk", "ce", "sr"):
                self.stats["control pins dropped (FF unused)"] += 1
                continue
            n = self.net(cell, port)
            if n is None:
                continue
            n = getattr(self, "_drv_override", {}).get((cell, port), n)
            base, idx = split_port(port)
            if c["type"] == "PLL" and base in ("refclk", "fbclk"):
                idx = 0                      # refclk_11 / fbclk_8 = fabric inputs of the ref/fb muxes
            if base in ports:
                conn[base][idx or 0] = n
            elif port in ports:
                conn[port][0] = n
            elif getattr(self, "sim", False) and c["type"] == "PAD" and port == "clk":
                ports = dict(ports, clk=("input", 1))     # local IO-register clock (simulation model only)
                conn["clk"][0] = n
            else:
                self.stats["unmapped port %s.%s" % (c["type"], port)] += 1
        if c["type"] == "PAD" and getattr(self, "sim", False) and "ts" not in conn and \
                not getattr(self, "keep_open_ts", False):    # td2nl: no 1'b1 tie (nextpnr would add VCC LUTs)
            conn["ts"][0] = "1'b1"           # open ts reads 1 (with a TO register: output off)
        if c["type"] == "PAD":
            top, ball, mode = self.top[cell]
            conn[{"IN": "ipad", "OUT": "opad"}.get(mode, "bpad")][0] = top
        prm, skipped = self.params(cell, c, prim)
        lines = []
        if getattr(self, "phys", False) and c["type"] != "MBOOT":   # MBOOT settings stay in PHYS_TILE_config_*
            lines.append(self.phys_attr(cell, c))
        blk = getattr(self, "blocks", {}).get(cell)
        if blk:
            lines.append('  (* BLOCK="%s", ROLE="%s", CONF="%s" *)' % (blk["block"], blk["role"].replace('"', "'"), blk["conf"]))
        if skipped:
            lines.append("  // not mapped: " + " ".join(skipped))
        ptxt = ",\n    ".join(".%s(%s)" % kv for kv in sorted(prm.items()))
        lines.append("  %s %s%s (" % (prim, ("#(\n    %s)\n  " % ptxt) if ptxt else "", vname(cell)))
        items = []
        for base in sorted(conn):
            d, w = ports[base]
            bits = conn[base]
            if w == 1:
                if 0 not in bits:
                    self.stats["width mismatch %s.%s%s" % (c["type"], base, sorted(bits))] += 1
                    continue
                items.append(".%s(%s)" % (base, bits[0]))
            else:
                v = []
                for i in range(w - 1, -1, -1):
                    if i in bits:
                        v.append(bits[i])
                    else:
                        if d != "input":
                            v.append("")
                        else:
                            v.append(self.open_bit(c["type"], base))
                if d != "input":
                    v = [x or "nc_%s_%s_%d" % (vname(cell), base, i) for x, i in zip(v, range(w - 1, -1, -1))]
                    for x in v:
                        if x.startswith("nc_"):
                            self.nc.add(x)
                items.append(".%s({%s})" % (base, ", ".join(v)))
        lines.append("    " + ",\n    ".join(items) + ");")
        self.stats["instances " + prim] += 1
        return lines

    def unused_rst(self):
        """Reset of an IO DDR register whose RSTMUX is not RST: the pin is open on the chip -> left
        unconnected (the primitive's default); --open0: 1'b0"""
        return "1'b0" if getattr(self, "open0", False) else ""

    def open_bit(self, ctype, base):
        """Value written for an open (undriven) bit of a multi-bit input port, the same in every mode:
        a pin that reads 1 when open (chipfacts.OPEN1) -> 1'b1 (TD leaves it open, the nextpnr uarch leaves it
        unrouted, 2-state simulators see the chip's 1); any other pin -> 1'bz (left open). 1'b0 only comes from
        a decoded GND arc. keep_open_ts: every open bit stays 1'bz (bit-exact round trip).
        --open0: open bits of block cells 1'b0 (slices as above), only to reproduce the GND-tie faults."""
        self.stats["open input bits"] += 1
        if getattr(self, "open0", False) and ctype not in ("MSLICE", "LSLICE"):
            return "1'b0"         # --open0: block bits 0, slices as above
        if chipfacts.open1(ctype, base) and not getattr(self, "keep_open_ts", False):
            return "1'b1"
        return "1'bz"

    def add_phys(self, decoded, arcs, raw_bits):
        """Physical annotation: exact tile terms per instance, routing arcs per wire, leftovers."""
        self.phys = True
        self.decoded = decoded
        self.raw_bits = raw_bits
        self.site_terms = collections.defaultdict(list)     # (tile, site token) -> terms
        self.left = collections.defaultdict(list)           # tile -> leftover terms
        for tile, d in decoded.items():
            for t in d["terms"]:
                if t.startswith("ARCVAL("):
                    continue                                 # arcs come from arcs.json
                m = re.match(r"\w+\(([A-Za-z0-9_]+)", t)
                tok = m.group(1) if m else ""
                if d["type"] == "pll_matrix":
                    tok = "PLL"
                self.site_terms[(tile, tok)].append(t)
        self.route = collections.defaultdict(list)          # net id -> arcs
        for tile, dst, src, nid in arcs:
            if nid and nid in self.names and not self.names[nid].startswith("1'b"):
                self.route[nid].append("%s:%s<%s" % (tile, dst, src))
            else:
                self.left[tile].append("ARCVAL(%s,%s)" % (dst, src))
        self.used_sites = set()

    def site_token(self, c):
        t, s = c["type"], c.get("site", 0)
        return {"MSLICE": "SLICE%d", "LSLICE": "SLICE%d", "PAD": "IOL%d", "BRAM": "EMB%d", "FIFO": "EMB%d",
                "EMB_32K": "EMB32K%d", "DSP": "MULT18_%d", "PLL": "PLL"}[t].replace("%d", str(s)) if t != "PLL" else "PLL"

    def phys_attr(self, cell, c):
        """(* PHYS_TILE, PHYS_SITE, PHYS *) with every term of the site except LUT INIT bits,
        which are taken from the INIT_* parameters (so editing an INIT changes the bitstream)."""
        tok = self.site_token(c)
        key = (c["tile"], tok)
        self.used_sites.add(key)
        terms = list(self.site_terms.get(key, []))
        if c["type"] == "PLL":
            terms += [t for (tl, tk), ts in self.site_terms.items() if tl == c["tile"] and tk != "PLL" for t in ts]
            for (tl, tk) in list(self.site_terms):
                if tl == c["tile"]:
                    self.used_sites.add((tl, tk))
        if c["type"] in ("MSLICE", "LSLICE"):
            terms = [t for t in terms if not re.match(r"MEMORY\(SLICE\d,LUT", t)]
        return '  (* PHYS_TILE="%s", PHYS_SITE="%s", PHYS="%s" *)' % (c["tile"], tok, " ".join(sorted(terms)))

    def add_gclk(self, drivers):
        """Put an EG_PHY_GCLK on the nets driven by these pins (the original design's global
        clocks), so TD uses the same 16 nets on the global network."""
        self.gclk = []
        for nid, n in self.nets.items():
            if not n["drivers"] or nid not in self.names:
                continue
            d = n["drivers"][0]
            if "%s.%s" % (d[0], d[1]) in drivers:
                g = self.names[nid]
                pre = g + "_pre"
                self.gclk.append((pre, g, d))

    def write(self, f, module=None):
        module = module or self.top_name      # --top
        self.nc = set()
        body = []
        gclk = getattr(self, "gclk", [])
        rename_drv = {(d[0], d[1]): pre for pre, g, d in gclk}
        self._drv_override = rename_drv
        for cell in sorted(self.cells, key=lambda k: (self.cells[k]["type"], k)):
            body += self.instance(cell, self.cells[cell])
        ports = sorted(self.top.values())
        f.write("// Gate-level netlist of a decoded EG4X20 bitstream%s.\n" % (
            " (%s)" % self.source if getattr(self, "source", None) else ""))
        f.write("// Generated by prjeagle.verilog from the decoded bitstream. Primitives: TD eagle_macro.v.\n")
        f.write("// Net names follow the driving pin; top ports follow the pin file %s.\n" % getattr(self, "pins_file", ""))
        if getattr(self, "phys", False):
            for (tile, tok), ts in self.site_terms.items():
                if (tile, tok) not in self.used_sites:
                    self.left[tile] += ts
            f.write("// PHYS attributes: exact placement/routing/settings.\n")
            f.write('(* PHYS_RAW="%s" *)\n' % " ".join("%d:%d" % tuple(b) for b in self.raw_bits))
            for tile in sorted(self.left):
                f.write('(* PHYS_TILE_%s="%s" *)\n' % (tile, " ".join(sorted(self.left[tile]))))
        f.write("module %s (\n  %s);\n\n" % (module, ",\n  ".join(
            "%s %s" % ({"IN": "input", "OUT": "output"}.get(m, "inout"), n) for n, b, m in ports)))
        wires = sorted({n for n in self.names.values() if not n.startswith("1'b")} | {pre for pre, g, d in gclk})
        for pre, g, d in gclk:
            body.append("  EG_PHY_GCLK gclk_%s (.clki(%s), .clko(%s));" % (g, pre, g))
        wid = {v: k for k, v in self.names.items()}
        for w in wires:
            r = self.route.get(wid.get(w)) if getattr(self, "phys", False) else None
            if r:
                f.write('(* ROUTE="%s" *) wire %s;\n' % (" ".join(sorted(r)), w))
            else:
                f.write("wire %s;\n" % w)
        for w in sorted(self.nc):
            f.write("wire %s;\n" % w)
        f.write("\n" + "\n".join(body) + "\n\nendmodule\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db", help="chip database directory (arch.txt, macros/eagle_macro.v)")
    ap.add_argument("netlist_dir")
    ap.add_argument("--pins", help="CSV (ball,net[,iotype]): top-level port name and IO standard per BGA ball")
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--infer-io", action="store_true", help="IOs as ports + EG_LOGIC_IDDR/ODDR (TD honours LOCATION)")
    ap.add_argument("--phys", nargs=3, metavar=("DECODED", "ARCS", "RAW"),
                    help="add exact physical annotation (decoded.json, arcs.json, JSON list of raw set bits)")
    ap.add_argument("--gclk", help="JSON list of driver pins (cell.port) whose nets get an EG_PHY_GCLK")
    ap.add_argument("--blocks", help="JSON {\"cells\": {...}}: add BLOCK/ROLE/CONF attributes to instances")
    ap.add_argument("--sim", action="store_true", help="unconnected input bits as 1'bz (for a simulation model of the primitives)")
    ap.add_argument("--td-consts", action="store_true",
                    help="TD input form (open bits follow prjeagle/chipfacts.py in every mode: 1'b1 where the chip reads 1, e.g. LUT/mi inputs, FIFO cs)")
    ap.add_argument("--names", help="JSON {\"cell.port\": \"new_net_name\"} (driver pin -> name)")
    ap.add_argument("--bram", help="memory-init block dir (t0_id<NNN>.bin; default NETLIST_DIR/../dump/bram)")
    ap.add_argument("--top", required=True, help="module name of the written netlist")
    ap.add_argument("--pll-fin", required=True, help="PLL input frequencies in MHz for TD timing, e.g. pll3=10.000,pll0=125.000")
    ap.add_argument("--open0", action="store_true",
                    help="open block-input bits as 1'b0 (WRONG for the chip: only to reproduce GND-tie faults)")
    a = ap.parse_args()
    global BRAM_DIR
    BRAM_DIR = a.bram or os.path.join(a.netlist_dir, "..", "dump", "bram")
    cells = json.load(open(os.path.join(a.netlist_dir, "cells.json")))
    nets = json.load(open(os.path.join(a.netlist_dir, "nets.json")))
    w = Writer(cells, nets, parse_macros(os.path.join(a.db, "macros", "eagle_macro.v")), padtable.load_pads(chipfacts.arch_of(a.db)),
               list(csv.DictReader(open(a.pins))) if a.pins else [], json.load(open(a.names)) if a.names else None)
    w.infer_io = a.infer_io
    w.td_consts = a.td_consts
    w.sim = a.sim
    w.open0 = a.open0
    w.top_name = a.top
    w.source = os.path.normpath(a.netlist_dir)
    w.pins_file = a.pins or "-"
    w.pll_fin = dict(kv.split("=", 1) for kv in a.pll_fin.split(","))
    w.blocks = json.load(open(a.blocks))["cells"] if a.blocks else {}
    if a.phys:
        w.add_phys(json.load(open(a.phys[0])), json.load(open(a.phys[1])), json.load(open(a.phys[2])))
    if a.gclk:
        w.add_gclk(set(json.load(open(a.gclk))))
    with open(a.out, "w") as f:
        w.write(f)
    for k, v in sorted(w.stats.items()):
        print("%-50s %6d" % (k, v))


if __name__ == "__main__":
    main()
