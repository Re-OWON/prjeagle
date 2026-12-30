#!/usr/bin/env python3
"""Routed nextpnr-himbaechel eg4 design (JSON) -> EG4 tile settings (decoded.json) -> frames -> bitstream.

Reads the JSON written by `nextpnr-himbaechel --device EG4X20 ... --write routed.json`:
  cells   attribute NEXTPNR_BEL "X<x>Y<y>/<bel>", parameters INIT / REGSET / SRMODE / MODE
  nets    attribute ROUTING "wire;pip;strength;..." with pip names "X<x>Y<y>/<dst>/<src>"
and writes tile terms in the format of unpack.py (decoded.json):
  ARC pips          ARCVAL(DST,SRC) in the routing tile (plb/pib) at (x, y)
  FIXED pips        nothing (clk_s*<-clk*, ce_s*<-ce* have no config bits)
  FFD_F / FFD_MI    PROPERTY(SLICE<s>.REG<k>_SD,F) / nothing (MI is the bit-less default)
  clock tile pips   "<td tile>.<dst>" / "<td tile>.<src>": ARCVAL(DST,SRC) if the tile type has bits for it (else it is
                    fixed or the all-zero choice), plus WIRE(DST) if the type has an enable term for that wire
                    (centre mux HPSPX/HSPX, premux HPMX/VPMX, spine column branches VPBX<n>T/B)
  LUT4 at LUT<n>    MEMORY(SLICE<s>,LUT<k>,i) (MSLICE, s < 2) or MEMORY(SLICE<s>,LUTF<k>,i) (LSLICE) per set INIT bit
  DFF at FF<n>      REG<k>_REGSET,RESET (REGSET RESET; SET is bit-less); per slice: CEMUX,1 if CE is unconnected
                    (else CEMUX,INV if inverted), SRMUX,0 if SR is unconnected (else SRMUX,INV), SRMODE,SYNC,
                    CLKMUX,INV, DFFMODE,LATCH
  IOB / EG_PHY_PAD  IOL<site> terms: electrical keys (PAD_ELEC_KEYS) only from the cell parameters
                    (the pad table of the --pads file); a used pad lacking IOTYPE or
                    PULLMODE (DRIVE on OUT / BI, not LVDS) is refused; second leg of an LVDS pair: diffpads.py; MODE / TSMUX from iob_templates.json; SRMODE from --pads
  global            config tile CFG.DONE_PERSISTN / INIT_PERSISTN (TD writes them in every design)
then pack.encode -> frames.bin and bitwrite.write -> fpga.bin (header words, pre-load and tail generated from the
documented fields in bitwrite.py; PARAMS / PRELOAD files override them).

Usage:
  bitgen.py ROUTED.json META.json DB_DIR PARAMS.json PRELOAD.json OUT_DIR [--pads PADS.json]
  PARAMS.json: header words / lead-in / tail (bitwrite.py extract form); fields it leaves out and "-" = generated.
  PRELOAD.json: the pre-load frame writes (bitwrite.py extract form); "-" = generated (EG4X20 BG256 only).
  Environment: EG4_USERCODE = hex usercode word; EG4_PERSIST = 1 / 0 sets / clears cfg1 bit 12 (persist, the vendor
  tool's persist_bit:1); unset keeps the PARAMS value (default clear).
  --pads: pads.json ({ball: pad-table row}): every used pad must be a row with the cell's MODE and
  electrical keys (one source, stale pin file refused); its SRMODE (ASYNC or "-") is the pad's IOL SRMODE term.

TD oracle = a design built with TD and decoded, the reference for an encoding.
"""
import collections
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
from . import bels  # noqa: E402   bel_loc: the one NEXTPNR_BEL parse
from . import bitwrite  # noqa: E402
from . import chipdb  # noqa: E402
from . import pack  # noqa: E402
from . import diffpads  # noqa: E402   second leg of an LVDS pair
from . import padtable  # noqa: E402
from . import chipfacts  # noqa: E402   TS-latch sites / open-1 pins (chip data, single source)
from . import netlist as NL  # noqa: E402   PIO2PLL table (dedicated pad -> PLL reference clock)

FIXED_DST = re.compile(r"^(clk_s|ce_s)\d$")
# Terms TD 5.0.3 writes in every design (29 of 29 decoded TD builds): config persist options, and
# TO_DFFMODE=LATCH / TO_REGSET=SET on 18 pad sites whether the pad is unused, an input or an output (meaning unknown).
GLOBAL_TERMS = {"config_x0y68": ["PROPERTY(CFG.DONE_PERSISTN,ENABLE)", "PROPERTY(CFG.INIT_PERSISTN,ENABLE)"]}
# the 18 TS-latch sites are chip data: chipfacts.ts_latch_sites(meta) (chipdb meta when it carries them,
# else the measured table in chipfacts.py); added to GLOBAL_TERMS in generate()


def ts_latch_terms(meta):
    out = {}
    for _t, _s in chipfacts.ts_latch_sites(meta):
        out.setdefault(_t, []).extend(["PROPERTY(IOL%d.TO_DFFMODE,LATCH)" % _s, "PROPERTY(IOL%d.TO_REGSET,SET)" % _s])
    return out


# EG_PHY_PLL defaults TD writes for a parameter the design leaves out (= the simulation model defaults), read
# from decoded TD builds (t_pll): FPHASE 0, the analog set (GMC/ICP/KVCO/LPF), CPHASE 1 (also on unused C3/C4),
# FREQ_LOCK_ACCURACY 2, PLLRST/STDBY/SYNC ENABLE
PLL_TD_DEFAULTS = dict({"CLKC%d_FPHASE" % k: 0 for k in range(5)}, **{"CLKC%d_CPHASE" % k: 1 for k in range(5)},
                       GMC_GAIN=7, GMC_TEST=14, ICP_CURRENT=14, KVCO=7, LPF_CAPACITOR=3, LPF_RESISTOR=1,
                       FREQ_LOCK_ACCURACY=2, PLLRST_ENA="ENABLE", STDBY_ENABLE="ENABLE", SYNC_ENABLE="ENABLE")

# parameters whose TD default (eg4_cells_bb.v) sets bits; an absent one gets the TD default (TD's
# pack.v writes every param, our maps and the decode of TD bits leave some out). FIFO DATA_WIDTH not filled: 18 sets
# F_DOUBLEWIDE, a 9-bit FIFO decodes width-less. FIFO thresholds have no usable default -> refuse.
TD_DEFAULTS = {"EG_PHY_BRAM": dict(MODE="DP8K", RESETMODE="SYNC", READBACK="OFF"),
               "EG_PHY_BRAM32K": dict(SRMODE="SYNC", READBACK="OFF"),
               "EG_PHY_FIFO": dict(MODE="FIFO8K", READBACK="OFF"),
               "EG_PHY_MULT18": dict(INPUTREGA="ENABLE", INPUTREGB="ENABLE", OUTPUTREG="ENABLE", MODE="MULT18X18C",
                                     SRMODE="ASYNC")}
FIFO_REQUIRED = ("AE", "AF", "F", "AEP1", "AFM1", "FM1", "EP1")


# EG4-EMB32K-CLKINV-ENC (source: TD ground truth, 20/20 probe builds): an EMB32K CLKAMUX / CLKBMUX = INV
# is encoded, not refused. The vendor db's emb_32k entries MC1_CLK_1 {PROPERTY(EMB32Kn.CLKAMUX,INV)} and MC1_CLK_0
# {PROPERTY(EMB32Kn.CLKBMUX,INV)} sit in the PIB tile beside the block (emb y+2 for z0 = EMB32K0, y+6 for z1 = EMB32K1,
# e.g. emb x8y9 -> PIB x8y11 / x8y15); pack.encode sets that PIB bit from the term in the emb_32k tile. The same
# bit is the PIB's CLKS1MUX / CLKS0MUX INV: TD folds a fabric ~clk on clka / clkb into it (probe2 anot / bnot = ainv /
# binv), and it is the same in DP and SP mode (probe2 sp_ainv_z0). Our techmaps / packer never write CLKAMUX / CLKBMUX
# on EG_PHY_BRAM32K and the packer emits no fabric-inverted clock net, so only a hand-written netlist reaches the term.
# The vendor db's emb_32k F_ESCLKINV_EMB0 / EMB1 stay malformed (rpn lone "(", no term; never_set in eg4_db /
# eg4_unpack) and TD never sets them (probe2): any ESCLK term on an emb_32k site stays refused.
EMB32K_ESCLK = re.compile(r"PROPERTY\(EMB(?:32K)?[01]\.ESCLK,\w+\)$")


def refuse_emb32k_esclk(terms, where):
    """SystemExit when a term list of an emb_32k site asks for an ESCLK setting (no db term, no TD oracle, see above)."""
    bad = sorted(t for t in terms if EMB32K_ESCLK.match(t))
    if bad:
        raise SystemExit("bitgen: %s: %s needs an EMB32K ESCLK inversion: the vendor bit db's emb_32k F_ESCLKINV_EMB0 / "
                         "EMB1 entries are malformed (lone '(' , no term) so it cannot be encoded or decoded, and TD "
                         "never sets it (EG4-EMB32K-ESCLKINV)" % (where, ", ".join(bad)))

# FBCLK mux arc the decoder shows for the internal feedback paths (alias cover of the FEEDBK_PATH
# MC1_FBK_SEL bits; writing it adds no bit) (TD oracles on all 4 PLL sites)
PLL_FB_INT_ARCS = {"VCO_PHASE_0": "ECLK_3", "CLKC0_INT": "PIO2PLL_4"}

PLL_DB_NAMES = {"PLLMRST_ENA": "MRST_ENA", "PLLC2RST_ENA": "CLKC2RST_ENA", "PLLC34RST_ENA": "CLKC34RST_ENA"}


def param_int(v):
    if isinstance(v, int):
        return v
    v = v.strip()
    if re.fullmatch(r"[01xz]+", v):        # yosys/nextpnr JSON binary string (MSB first)
        return int(v.replace("x", "0").replace("z", "0"), 2)
    return int(v, 0)


def param_str(v):
    """yosys/nextpnr JSON: a string parameter that looks like bits has a trailing space; others are plain."""
    return v.strip() if isinstance(v, str) else str(v)


CLEAR_BITS = []      # (tile, bit entry name) to clear after encoding
PAD_ELEC_KEYS = ("IOTYPE", "DRIVE", "SLEWRATE", "PULLMODE", "DIFFRESISTOR")   # electrical keys of the pad table
PAD_UNSET = "-"      # no term
USED_PADS = []       # (iol tile, site, cell name, MODE, parameters) of every used pad (IOB / EG_PHY_PAD), for --pads


def pad_final_check(cname, mode, keys):
    """the PAD cell parameters are final (pad table); a missing key is refused,
    not defaulted (an absent PULLMODE written as NONE sets MC12_USR_PD = a pull the table does not say)."""
    lvds = param_str(keys.get("IOTYPE", "")) in diffpads.LVDS   # an LVDS driver has no DRIVE setting
    need = ("IOTYPE", "PULLMODE") + (("DRIVE",) if mode in ("OUT", "BI") and not lvds else ())
    miss = [k for k in need if k not in keys]
    if miss:
        raise SystemExit("bitgen: used pad %s (MODE %s) lacks %s: no default, set it in the pad table (--pads)"
                         "" % (cname, mode, "/".join(miss)))


FF_SLICES = set()    # (plb tile, slice) holding a fine-grained DFF
BRAM_SITES = []      # (tile, token) of every block RAM / FIFO site cell
INIT_RAMS = []       # (tile, token, prim, explicit RID or None, contents, cell name, INIT params present) of every block RAM
USED_RIDS = set()    # memory-init ids given explicitly (RID parameter)
USED_SLICES = {}     # (plb tile, slice) with any cell -> set of halves whose flip-flop is used
HALF_FINE = collections.defaultdict(set)   # (plb tile, slice) -> terms written by LUT4 / DFF cells
PACK_HALF = collections.defaultdict(list)  # (plb tile, half n) -> [(cell, type, {pin: bit})] of LSLICE LUT cells
HALF_SITE = {}                             # (plb tile, slice) -> (terms of the whole-slice cell, q used)


DELAY_MAX = {"INDEL": 31, "OUTDEL": 3}   # pad delay fields (TD oracle: field bits = value - 1)
# pad shapes carrying a delay in TD oracle: (MODE, register mode param, DDR mode param) ->
# plain (both absent) or DDRX1 (FF + DDRX1); input register only, latch, BI pads not TD-seen with a delay
DELAY_SHAPE = {"INDEL": ("IN", "IN_DFFMODE", "IDDRMODE"), "OUTDEL": ("OUT", "DO_DFFMODE", "ODDRMODE")}


def delay_int(v):
    """INDEL / OUTDEL value: a string of 32 binary digits is the yosys JSON number (MSB first), any other string is decimal
    ("10" is ten, not binary two; a short bit string cannot be told from a decimal number)."""
    if isinstance(v, str):
        v = v.strip()
        if not re.fullmatch(r"[01xz]{32}", v):
            return int(v, 10) if re.fullmatch(r"[0-9]+", v) else param_int(v)
    return param_int(v)


def delay_terms(tok, par, cname):
    """INDELMUX / OUTDELMUX FIXDEL + INDEL 1..31 / OUTDEL 1..3 -> terms of IOL site tok. TD oracle: INDEL v sets
    MEMORY(IOL<k>,INDEL,i) for the bits of v - 1 (1 -> none, 13 -> 2,3, 31 -> 1..4), OUTDEL the same (3 -> 1); the
    OUTDELMUX FIXDEL bit is TD's expression OUTDELMUX * (DO_DFFMODE | ODDRMODE), so a plain output gets OUTDEL bits only.
    Value 0 / DYNDEL not TD-seen -> refused. OUTDEL 1 on a plain output sets no bit and TD times it 69 ps slower than
    a plain pad (hold-out run 2: 4793 vs 4724) -> refused, no image can carry it."""
    out = []
    for k, top in DELAY_MAX.items():
        mux = param_str(par.get(k + "MUX", "NODEL"))
        if mux == "NODEL" and delay_int(par.get(k, 0)) == 0:
            continue
        val = delay_int(par.get(k, 0))
        if mux != "FIXDEL" or not 1 <= val <= top:
            raise SystemExit("bitgen: pad %s %sMUX %s %s %d: only FIXDEL with 1..%d is TD-seen (oracle)"
                             % (cname, k, mux, k, val, top))
        mode, reg, ddr = DELAY_SHAPE[k]
        shape = tuple(param_str(par.get(q, "")) or "NONE" for q in ("MODE", reg, ddr))
        if shape not in ((mode, "NONE", "NONE"), (mode, "FF", "DDRX1")):
            raise SystemExit("bitgen: pad %s %s on MODE %s %s %s %s %s: TD-seen only on a plain %s pad or DDRX1"
                             " (oracle)" % (cname, k, shape[0], reg, shape[1], ddr, shape[2], mode))
        if k == "OUTDEL" and val == 1 and shape == (mode, "NONE", "NONE"):
            raise SystemExit("bitgen: pad %s OUTDEL 1 on a plain output: no bit exists and TD times it 69 ps slower than a pad"
                             " without a delay (oracle): not buildable, use OUTDEL 2 or 3 or no delay" % cname)
        out.append("PROPERTY(%s.%sMUX,FIXDEL)" % (tok, k))
        out += ["MEMORY(%s,%s,%d)" % (tok, k, i) for i in range(top.bit_length()) if (val - 1) >> i & 1]
    return out


def site_terms(c, site, stats):
    """Terms of a site cell (EG_PHY_* primitive in decoded form: parameters = decoded settings)."""
    tok, prim = site["token"], site["prim"]
    par = {k: v for k, v in c["parameters"].items()}
    out = []
    if prim in ("EG_PHY_MSLICE", "EG_PHY_LSLICE"):
        for k, v in par.items():
            if k.startswith("INIT_"):
                val = param_int(v)
                out += ["MEMORY(%s,%s,%d)" % (tok, k[5:], i) for i in range(16) if val >> i & 1]
            else:
                out.append("PROPERTY(%s.%s,%s)" % (tok, k, param_str(v)))
        # silicon test: an open slice sr reads 1 = reset ASSERTED (pin mux, SYNC and ASYNC). A slice
        # cell whose sr is unconnected while one of its flip-flops is used gets SRMUX 0 (as TD writes it), unless the
        # cell sets SRMUX itself.
        if "SRMUX" not in par and not os.environ.get("EG4_SI_NOSRMUX"):   # env: damaged check
            def _open(bits):     # no routed net: missing, x/z, or a leftover "0" string (unrouted = reads 1)
                return not bits or all(b in ("0", "x", "z") for b in bits)
            qs = c["connections"].get("q", [])
            if _open(c["connections"].get("sr", [])) and any(isinstance(b, int) for b in qs):
                out.append("PROPERTY(%s.SRMUX,0)" % tok)
                stats["[si] slice sr open -> SRMUX 0"] += 1
    elif prim == "EG_PHY_PAD":
        mode = param_str(par.get("MODE", "IN"))
        pad_final_check(c.get("name"), {"BIDIR": "BI"}.get(mode, mode), par)
        USED_PADS.append((site["td_tile"], int(tok[3:]), c.get("name"), mode, {k: param_str(v) for k, v in par.items()}))
        for k, v in par.items():
            if k == "BALL" or k.replace("MUX", "") in DELAY_MAX:
                continue
            out.append("PROPERTY(%s.%s,%s)" % (tok, k, param_str(v)))
        out += delay_terms(tok, par, c.get("name"))
        # template keys the cell lacks, functional keys only (MODE, TSMUX 0/INV); electrical keys never from the
        # template (pad table only, pad_final_check)
        for k, v in TEMPLATES["default/%s" % mode]:
            if k not in par and k not in PAD_ELEC_KEYS:
                out.append("PROPERTY(%s.%s,%s)" % (tok, k, v))
        if param_str(par.get("IOTYPE", "")) == "PCI33" and param_str(par.get("PCICLAMP", "OFF")) != "ON":
            # the decoder reads TD's LVCMOS33 inputs on some sites as PCI33 (same bits except the clamp)
            CLEAR_BITS.append((site["td_tile"], "MC12_CLAMP_%s" % tok[3:]))
    elif prim in ("EG_PHY_BRAM", "EG_PHY_FIFO", "EG_PHY_BRAM32K", "EG_PHY_MULT18", "EG_PHY_PLL", "EG_LOGIC_MBOOT"):
        if prim == "EG_PHY_MULT18":
            # DSP cascade (operand from the neighbour's acout / bcout): TD 5.0.3 aborts on an instantiated acin
            # (ARC-8011, also with cascade_dsp on) and never builds one from RTL (t_s7dsp) -> no TD oracle -> refused.
            # Whitelist: TD writes no SOURCExMUX term (t_mult, t_s7dsp) and leaves source<x>
            # open -> only SOURCExMUX absent / "SIG" with an open (or x) pin; "1" (own db bits, never TD-written), "INV",
            # "0", any other string, a constant or a net on the pin are refused.
            for s in "ab":
                v = param_str(par.get("SOURCE%sMUX" % s.upper(), "SIG"))
                bits = c["connections"].get("source" + s, [])
                pin = "net" if any(isinstance(b, int) for b in bits) else "/".join(bits) if bits else "open"
                if v != "SIG" or any(b != "x" for b in bits):
                    raise SystemExit("bitgen: MULT18 %s: SOURCE%sMUX %s, source%s pin %s selects the DSP cascade "
                                     "or is not TD-seen, no TD oracle (P4)" % (c.get("name"), s.upper(), v, s, pin))
        if prim == "EG_PHY_PLL":
            # a parameter the RTL leaves out still has a non-zero field (FPHASE 0 = field 5, analog defaults): TD
            # writes its default (PLL_TD_DEFAULTS), not 0
            par = dict(PLL_TD_DEFAULTS, **par)
            # macro names (eg4_cells_bb) vs bit-db names; an unknown PROPERTY sets no bit (silently dropped)
            par = {PLL_DB_NAMES.get(k, k): v for k, v in par.items()}
            # only TD-seen feedback paths (TD oracles on all 4 sites): CLKC<k>_EXT over a
            # connected fbclk (no FEEDBK_PATH bits; nextpnr checks fbclk = an own clkc[k]), internal VCO_PHASE_0 /
            # CLKC0_INT with fbclk open (PROPERTY bits from the loop below + the FBCLK mux arcs written further down)
            fb_on = any(isinstance(b, int) for b in c["connections"].get("fbclk", []))
            fb_path = param_str(par.get("FEEDBK_PATH", "VCO_PHASE_0"))
            if not (re.match(r"CLKC[0-4]_EXT$", fb_path) and fb_on or fb_path in PLL_FB_INT_ARCS and not fb_on):
                raise SystemExit("bitgen: PLL %s: FEEDBK_PATH %s with fbclk %s: not TD-seen (CLKC0..4_EXT need "
                                 "fbclk, VCO_PHASE_0 / CLKC0_INT need it open; F92 g2exit Q1.3 / G5)"
                                 % (site["td_tile"], fb_path, "connected" if fb_on else "open"))
            if fb_path in PLL_FB_INT_ARCS and param_str(par.get("INTFB_WAKE", "DISABLE")) != "DISABLE":
                raise SystemExit("bitgen: PLL %s: INTFB_WAKE with an internal feedback path: bits "
                                 "PLL.INT_FEEDBK_PATH never written, no TD oracle (review 2026-11-17-g5 4)" % site["td_tile"])
            # TD derives other CLKCn_FPHASE / CPHASE fields for ZERODELAY / SOURCESYNC (TD
            # oracles); no FEEDBK_MODE term in the db, so only the modes TD builds bit-identical to NORMAL
            fb_mode = param_str(par.get("FEEDBK_MODE", "NORMAL"))
            if fb_mode not in ("NORMAL", "NOCOMP"):
                raise SystemExit("bitgen: PLL %s: FEEDBK_MODE %s: TD derives other phase fields, not encoded "
                                 "(only NORMAL / NOCOMP, batch-1 review 1)" % (site["td_tile"], fb_mode))
            # NOCOMP builds bit-identical to NORMAL only with CLKC0_EXT feedback at the default phase point (TD
            # oracle; CLKC1..4_EXT x NOCOMP has no TD oracle)
            if fb_mode == "NOCOMP" and fb_path != "CLKC0_EXT":
                raise SystemExit("bitgen: PLL %s: FEEDBK_MODE NOCOMP with FEEDBK_PATH %s: TD-oracled only with "
                                 "CLKC0_EXT feedback (IMAGE 4 SCOPE c)" % (site["td_tile"], fb_path))
            # REFCLK_SEL sets no bit (TD builds EXTRNAL and INTERNAL bit-identical); EXTRNAL needs a pad refclk (checked at the route)
            if param_str(par.get("REFCLK_SEL", "INTERNAL")) not in ("INTERNAL", "EXTRNAL"):
                raise SystemExit("bitgen: PLL %s: REFCLK_SEL %s: no TD oracle (IMAGE 4 SCOPE c)"
                                 % (site["td_tile"], param_str(par["REFCLK_SEL"])))
            par["FEEDBK_PATH"] = fb_path                     # absent = the primitive default (eg4_cells_bb.v)
            if fb_path.endswith("_EXT"):
                par.pop("FEEDBK_PATH", None)                  # TD sets no bit for CLKC0..4_EXT (decoded TD builds)
        par = dict(TD_DEFAULTS.get(prim, {}), **par)
        miss = [k for k in FIFO_REQUIRED if prim == "EG_PHY_FIFO" and k not in par]
        if miss:
            raise SystemExit("bitgen: EG_PHY_FIFO %s leaves out %s (no TD default known, F92 g2exit Q1.6)"
                             % (c.get("name"), ",".join(miss)))
        fields = mem_fields(site["td_type"])
        for k, v in par.items():
            if k in ("FIN", "DYNCFG") or k.startswith(("INITVAL_", "INIT_", "INITP_")):   # DYNCFG: generate()
                continue                                      # timing only / memory contents (ed blocks)
            if param_str(v) == "SIG":
                continue                                      # the pin itself: bit-less default (techmaps)
            if prim == "EG_LOGIC_MBOOT":
                if k == "ADDR_SOURCE_SEL":
                    if param_str(v) == "DYNAMIC":
                        out.append("PROPERTY(CFG.ADDR_SOURCE_SEL,DYNAMIC)")
                elif k == "STATIC_ADDR":
                    val = param_int(v)
                    out += ["SELECTOR(CFG,STATIC_ADDR,%d)" % i for i in range(8) if val >> i & 1]
                continue
            kw = fields.get((tok, k))
            if kw:
                val = param_int(v)
                if prim == "EG_PHY_PLL":
                    if re.match(r"(CLKC\d|REFCLK|FBCLK)_DIV$", k) or k == "ICP_CURRENT":
                        val -= 1                              # field = parameter - 1 (verilog.py)
                    elif re.match(r"CLKC\d_FPHASE$", k):
                        # the phase-interpolator power bits (MC1_P*_PDN) test the parameter value itself
                        val = (val + 5) % 8                   # field = (parameter + 5) mod 8
                        # the phase-interpolator power bits (MC1_P*_PDN) test the field value
                        out.append("PROPERTY(PLL.%s,%s)" % (k, format(val, "016b")))
                out += ["%s(%s,%s,%d)" % (kw, tok, k, i) for i in range(val.bit_length()) if val >> i & 1]
            else:
                out.append("PROPERTY(%s.%s,%s)" % (tok, k, param_str(v)))
        if prim == "EG_LOGIC_MBOOT":
            out.append("PROPERTY(CFG.MBOOT_AUTO_SEL,ENABLE)")
        if prim == "EG_PHY_BRAM32K":
            refuse_emb32k_esclk(out, "EG_PHY_BRAM32K %s" % c.get("name"))
        if prim in ("EG_PHY_BRAM", "EG_PHY_FIFO", "EG_PHY_BRAM32K"):
            BRAM_SITES.append((site["td_tile"], tok))
        if prim in ("EG_PHY_BRAM", "EG_PHY_BRAM32K"):
            init_contents(site, tok, prim, par, c.get("name", ""))
        if prim in ("EG_PHY_BRAM", "EG_PHY_FIFO"):
            out.append("COMP(%s)" % tok)                  # the 9K site is in use (decoder: COMP(EMBn))
        if prim == "EG_PHY_PLL":
            out.append("COMP(PLL)")
            conn = c["connections"]
            # reference clock: terms from the routed pip into <bel>.refclk (routing section below)
            fb_path = param_str(par.get("FEEDBK_PATH", ""))
            if any(isinstance(b, int) for b in conn.get("fbclk", [])) or fb_path in PLL_FB_INT_ARCS:
                out.append("ARCVAL(FBCLK,FBCLK_8)")         # feedback from the fabric input (also covered by the internal paths' bits)
            if fb_path in PLL_FB_INT_ARCS:
                out.append("ARCVAL(FBCLK,%s)" % PLL_FB_INT_ARCS[fb_path])   # alias arc of the internal path (no extra bit)
    elif prim in ("EG_PHY_CSB", "EG_PHY_IOCLK", "EG_PHY_CLKDIV"):     # (netlist.add_clk_cells)
        ps = {k: param_str(v) for k, v in par.items()}
        if prim == "EG_PHY_CSB":
            if ps.get("HOLD", "YES") == "YES":
                out.append("PROPERTY(%s.HOLD,YES)" % tok)
            if ps.get("PRESELECT", "NONE") in ("CLK0", "CLK1"):
                out.append("PROPERTY(%s.PRESELECT,%s)" % (tok, ps["PRESELECT"]))
            # INITOUT 0/1 and IOCLK STOPCLK ENABLE/DISABLE give bit-identical TD bitstreams (TD oracle
            # t_p15csbio: the one differing bit is HOLD) -> no INITOUT / IOCLK.STOP term, as TD
            if ps.get("TESTMODE", "DISABLE") == "ENABLE":
                raise SystemExit("bitgen: EG_PHY_CSB %s TESTMODE ENABLE: no TD oracle (P15)" % tok)
        elif prim == "EG_PHY_IOCLK":
            pass                                             # STOPCLK writes no TD bit (see above)
        else:
            out.append("COMP(CLKDIV)")
            if param_int(par.get("DIV", 2)) == 2:            # only bit 1 exists (MC1_DIV2); DIV 4 = clear
                out.append("MEMORY(CLKDIV,DIV,1)")
            if ps.get("GSR", "DISABLE") == "DISABLE":
                out.append("PROPERTY(CLKDIV.GSR,DISABLE)")
    elif prim == "EG_PHY_OSC":
        # no site bits (TD oracle: only the PLL REFCLK term + osc_dis routing); STDBY ENABLE = MC1_PIB_CTRL_OSC
        # (osc.json), no TD oracle -> refused here too (the decoder reads it)
        if param_str(par.get("STDBY", "DISABLE")) != "DISABLE":
            raise SystemExit("bitgen: OSC %s: STDBY %s has no TD oracle (batch-1 review 6)"
                             % (c.get("name"), param_str(par["STDBY"])))
    else:
        raise SystemExit("site cell %s: primitive %s not supported yet" % (c.get("name"), prim))
    stats[prim] += 1
    res = []
    for t in out:                  # decoded alternatives "A|B" (several terms of one key set in the bitstream)
        m = re.match(r"^PROPERTY\(([\w.]+),(.*)\)$", t)
        if m and "|" in m.group(2):
            res += ["PROPERTY(%s,%s)" % (m.group(1), v) for v in m.group(2).split("|")]
        else:
            res.append(t)
    return res


# ---- block RAM initial contents -> type-0 memory-init blocks ("ed" commands)
# Layout from a TD oracle (EG_LOGIC_BRAM INIT_FILE -> TD's INIT_xx -> its blocks):
#   9K  (EG_PHY_BRAM):    one block, id = RID = WID; 1024 words of 9 bits, MSB first: word k = {INITP bit k, INIT byte k}
#   32K (EG_PHY_BRAM32K): four blocks RID..RID+3 (RID a multiple of 4); word k of block j = INIT byte 1024 j + k
# id rule (TD oracles t_bram2 / t_binit / t_mem3 / t_rom, RID in TD's pack.v): TD numbers EVERY block RAM, zero-init too
# (FIFOs none): all 9K first from 4 in cell-name order, then the 32K on the next multiples of 4 in cell-name order;
# placement plays no part. A block for every RAM whose cell carries INIT_xx/INITP_xx parameters, zero
# contents too (TD 5.0.3 writes zero blocks for all-zero INIT_*; cells without INIT get none);
# presence, not value, decides (power-up = sim).
INIT_BLOCKS = {}     # id -> 1152 bytes


def init_contents(site, tok, prim, par, cname):
    n = 128 if prim == "EG_PHY_BRAM32K" else 32
    init = sum(param_int(par.get("INIT_%02X" % i, 0)) << (256 * i) for i in range(n))
    initp = 0 if prim == "EG_PHY_BRAM32K" else sum(param_int(par.get("INITP_%02X" % i, 0)) << (256 * i) for i in range(4))
    has = any(k.startswith(("INIT_", "INITP_")) for k in par)
    rid = param_int(par["RID"]) if "RID" in par else None
    if rid is not None:
        USED_RIDS.update(range(rid, rid + (4 if prim == "EG_PHY_BRAM32K" else 1)))
    INIT_RAMS.append((site["td_tile"], tok, prim, rid, init, initp, cname, has))


def init_block(words):
    v = 0
    for w in words:
        v = v << 9 | (w & 0x1FF)
    return v.to_bytes(1152, "big")


def assign_init_blocks(terms, stats):
    nxt = 4
    nm = collections.Counter(r[6] for r in INIT_RAMS)
    if ("" in nm or any(v > 1 for v in nm.values())):     # the id order is by name
        raise SystemExit("BRAM id rule: empty or duplicate cell names %s" % sorted(k for k, v in nm.items() if v > 1 or not k)[:4])
    for tile, tok, prim, rid, init, initp, cname, has in sorted(INIT_RAMS, key=lambda r: (r[2] == "EG_PHY_BRAM32K", r[6])):
        k32 = prim == "EG_PHY_BRAM32K"
        if rid is None:
            while True:
                if k32:
                    nxt = (nxt + 3) // 4 * 4
                ids = range(nxt, nxt + (4 if k32 else 1))
                if not USED_RIDS.intersection(ids):
                    break
                nxt += 1
            rid = nxt
            USED_RIDS.update(ids)
            nxt = ids[-1] + 1
            terms[tile].update("SELECTOR(%s,%s,%d)" % (tok, f, i) for f in ("RID", "WID") for i in range(9) if rid >> i & 1)
            stats["block RAMs numbered (TD id rule, FIX 8)"] += 1
        if not (init or initp or has):
            continue
        if k32:
            by = init.to_bytes(4096, "little")
            for j in range(4):
                INIT_BLOCKS[rid + j] = init_block(by[1024 * j:1024 * (j + 1)])
        else:
            by = init.to_bytes(1024, "little")
            INIT_BLOCKS[rid] = init_block([(initp >> k & 1) << 8 | by[k] for k in range(1024)])
        stats["block RAMs with initial contents" if init or initp else "block RAMs with all-zero INIT (zero blocks, TD)"] += 1


_fields = {}


def mem_fields(ty):
    """(site token, field) -> MEMORY / SELECTOR for the multi-bit fields of a tile type (bit database)."""
    if ty not in _fields:
        f = {}
        for e in json.load(open(os.path.join(DB_DIR, "bits", ty + ".json"))):
            for v in e["data"].values():
                m = re.match(r"(MEMORY|SELECTOR)\((\w+),(\w+),\d+\)$", v)
                if m:
                    f[(m.group(2), m.group(3))] = m.group(1)
        _fields[ty] = f
    return _fields[ty]


def generate(routed, meta):
    top = [m for m in routed["modules"].values() if m.get("attributes", {}).get("top")] or list(routed["modules"].values())
    mod = top[0]
    terms = collections.defaultdict(set)
    tiles = meta["tiles"]
    stats = collections.Counter()
    pll_ref, pll_par, pad_ref, refclk_pips = {}, {}, set(), collections.Counter()   # per PLL tile: refclk connected / parameters; pad-fed PLL tiles; routed refclk pips

    def rtile(x, y):
        return tiles["X%dY%d" % (x, y)]["routing"]

    # LUT input permutation (chip database with EG4_LUTPERM=1): pips <phys><n> -> lp_<log><n>; the INITs
    # of the LUT half are rewritten for the physical pins (an unrouted physical input reads 1)
    perm = collections.defaultdict(dict)       # (x, y, n) -> {logical: physical}
    for name, n in mod["netnames"].items():
        r = n.get("attributes", {}).get("ROUTING", "")
        for m in re.finditer(r"X(\d+)Y(\d+)/lp_([abcd])(\d)/([abcd])\d", r):
            perm[(int(m.group(1)), int(m.group(2)), int(m.group(4)))][m.group(3)] = m.group(5)

    def permute(init, x, y, n):
        pm = perm.get((x, y, n))
        if not pm or all(k == v for k, v in pm.items()) or os.environ.get("EG4_NOPERM") == "1":   # damaged check
            return init
        stats["LUT halves permuted"] += 1
        out = 0
        for p in range(16):
            li = 0
            for i, lg in enumerate("abcd"):
                v = (p >> "abcd".index(pm[lg])) & 1 if lg in pm else 1
                li |= v << i
            if init >> li & 1:
                out |= 1 << p
        return out

    # ---- cells
    READ_BITS = {b_ for c_ in mod["cells"].values() for p_, v_ in c_["connections"].items()          # bits read by any cell / port
                 if c_.get("port_directions", {}).get(p_) == "input" for b_ in v_ if isinstance(b_, int)}
    READ_BITS |= {b_ for p_ in mod.get("ports", {}).values() if p_.get("direction") == "output"
                  for b_ in p_["bits"] if isinstance(b_, int)}
    nets_by_bit = {}
    for name, n in mod["netnames"].items():
        for b in n["bits"]:
            nets_by_bit.setdefault(b, name)
    for cname, c in mod["cells"].items():
        bel = c.get("attributes", {}).get("NEXTPNR_BEL")
        if not bel:
            raise SystemExit("cell %s is not placed" % cname)
        x, y, b = bels.bel_loc(bel, strict=True)
        conn = {p: v for p, v in c["connections"].items() if v and v[0] not in ("0", "1", "x", "z")}
        if c["type"] == "LUT4":
            n = int(b[3:])
            s, k = n // 2, n % 2
            init = permute(param_int(c["parameters"].get("INIT", 0)), x, y, n)
            mem = "LUT%d" % k if s < 2 else "LUTF%d" % k
            for i in range(16):
                if init >> i & 1:
                    terms[rtile(x, y)].add("MEMORY(SLICE%d,%s,%d)" % (s, mem, i))
                    HALF_FINE[(rtile(x, y), s)].add("MEMORY(SLICE%d,%s,%d)" % (s, mem, i))
            USED_SLICES.setdefault((rtile(x, y), s), set())
            stats["LUT4"] += 1
            if s >= 2:                                                           # LSLICE: LUTF/LUTG pairing check
                PACK_HALF[(rtile(x, y), n)].append((cname, "LUT4", {p_: v_[0] for p_, v_ in conn.items() if p_ in ("I0", "I1", "I2", "I3")}))
        elif c["type"] in ("LUT5", "LUT4G"):   # nextpnr -o pack (chip database EG4_PACKBELS=1)
            # LUT5 on bel LUT<n> (LSLICE half): INIT[15:0] -> LUTF, INIT[31:16] -> LUTG, LSFMUX FUNC5 (f = e ? G : F);
            # LUT4G on bel LUTG<n>: the half's LUTG (output fx, LSFXMUX default = LUTG); a..d permuted as the LUTF
            n = int(b[4:] if b.startswith("LUTG") else b[3:])
            s, k = n // 2, n % 2
            if s < 2:
                raise SystemExit("cell %s: %s on MSLICE bel %s" % (cname, c["type"], bel))
            init = param_int(c["parameters"].get("INIT", 0))
            mems = [("LUTF%d" % k, init & 0xFFFF), ("LUTG%d" % k, init >> 16 & 0xFFFF)] if c["type"] == "LUT5" else \
                [("LUTG%d" % k, init & 0xFFFF)]
            new = set()
            for mem, v in mems:
                v = permute(v, x, y, n)
                new |= {"MEMORY(SLICE%d,%s,%d)" % (s, mem, i) for i in range(16) if v >> i & 1}
            if c["type"] == "LUT5":
                new.add("PROPERTY(SLICE%d.LSFMUX%d,FUNC5)" % (s, k))
            else:   # TD writes LSFXMUX LUTG for every used fx (stock: 494 / 494 halves); its MC1_FX0MUXRIP_N bit is only
                    # implied by the default while the half's mi is unused (TD expression), so always write it
                new.add("PROPERTY(SLICE%d.LSFXMUX%d,LUTG)" % (s, k))
            terms[rtile(x, y)].update(new)
            HALF_FINE[(rtile(x, y), s)].update(new)
            PACK_HALF[(rtile(x, y), n)].append((cname, c["type"], {p_: v_[0] for p_, v_ in conn.items() if p_ in ("I0", "I1", "I2", "I3")}))
            USED_SLICES.setdefault((rtile(x, y), s), set())
            stats[c["type"]] += 1
        elif c["type"] == "DFF":
            n = int(b[2:])
            s, k = n // 2, n % 2
            t = terms[rtile(x, y)]
            t_before = set(t)                                                    # for HALF_FINE
            if param_str(c["parameters"].get("REGSET", "RESET")) == "RESET":
                t.add("PROPERTY(SLICE%d.REG%d_REGSET,RESET)" % (s, k))
            par = {k: param_str(v) for k, v in c["parameters"].items()}
            if "CE" not in conn:
                t.add("PROPERTY(SLICE%d.CEMUX,1)" % s)
            elif par.get("CEMUX", "CE") == "INV":
                t.add("PROPERTY(SLICE%d.CEMUX,INV)" % s)
            if "SR" not in conn:
                t.add("PROPERTY(SLICE%d.SRMUX,0)" % s)
            elif par.get("SRMUX", "SR") == "INV":
                t.add("PROPERTY(SLICE%d.SRMUX,INV)" % s)
            if par.get("SRMODE", "ASYNC") == "SYNC":
                t.add("PROPERTY(SLICE%d.SRMODE,SYNC)" % s)
            if par.get("CLKMUX", "CLK") == "INV":
                t.add("PROPERTY(SLICE%d.CLKMUX,INV)" % s)
            if par.get("DFFMODE", "FF") == "LATCH":
                t.add("PROPERTY(SLICE%d.DFFMODE,LATCH)" % s)
            stats["DFF"] += 1
            HALF_FINE[(rtile(x, y), s)].update(t - t_before)
            HALF_FINE[(rtile(x, y), s)].add("FF%d" % k)
            FF_SLICES.add((rtile(x, y), s))
            USED_SLICES.setdefault((rtile(x, y), s), set()).add(k)
        elif c["type"] == "IOB":
            io = meta["iob"][bel]
            mode = {"BIDIR": "BI"}.get(param_str(c["parameters"].get("MODE", "IN")), param_str(c["parameters"].get("MODE", "IN")))
            if mode not in ("IN", "OUT", "BI"):
                raise SystemExit("IOB %s: mode %s not supported" % (cname, mode))
            tmpl = TEMPLATES["default/%s" % mode]
            # electrical settings only from the cell (pad table / port attributes), final
            # (pad_final_check); the template gives the functional keys only (MODE, TSMUX), as for EG_PHY_PAD
            own = {k: param_str(v) for k, v in c["parameters"].items()
                   if k in PAD_ELEC_KEYS + ("OPENDRAIN", "HYSTERESIS", "PCICLAMP")}
            pad_final_check(cname, mode, own)
            for k, v in tmpl:
                if k not in own and k not in PAD_ELEC_KEYS:
                    terms[io["td_tile"]].add("PROPERTY(IOL%d.%s,%s)" % (io["site"], k, v))
            for k, v in sorted(own.items()):
                terms[io["td_tile"]].add("PROPERTY(IOL%d.%s,%s)" % (io["site"], k, v))
            if own:
                stats["IOB settings from the netlist / pin file"] += 1
            terms[io["td_tile"]].update(delay_terms("IOL%d" % io["site"], c["parameters"], cname))   # IDELAY / ODELAY folded into the pad
            USED_PADS.append((io["td_tile"], io["site"], cname, mode, {k: param_str(v) for k, v in c["parameters"].items()}))
            stats["IOB_" + mode] += 1
        elif c["type"] == "GND_DRV":
            pass
        elif bel in meta.get("sites", {}):
            site = dict(meta["sites"][bel])
            site["td_type"] = DBT[site["td_tile"]]["type"]
            if site["prim"] in ("EG_PHY_MSLICE", "EG_PHY_LSLICE"):
                qs = c["connections"].get("q", [])
                USED_SLICES.setdefault((site["td_tile"], int(site["token"][5:])), set()).update(
                    k for k, b in enumerate(qs) if isinstance(b, int))
            c["name"] = cname
            if perm and site["prim"] in ("EG_PHY_MSLICE", "EG_PHY_LSLICE"):   # LUT input permutation
                sl = int(site["token"][5:])
                c = dict(c, parameters=dict(c["parameters"]))
                for pk in list(c["parameters"]):
                    if re.match(r"^INIT_LUT[FG]?[01]$", pk):
                        c["parameters"][pk] = permute(param_int(c["parameters"][pk]), x, y, 2 * sl + int(pk[-1]))
            st_ = site_terms(c, site, stats)
            terms[site["td_tile"]].update(st_)
            if site["prim"] in ("EG_PHY_MSLICE", "EG_PHY_LSLICE"):                 # shared-slice check
                qs_ = [k for k, b_ in enumerate(c["connections"].get("q", [])) if isinstance(b_, int) and b_ in READ_BITS]
                fx_ = any(isinstance(b_, int) and b_ in READ_BITS for b_ in c["connections"].get("fx", []))
                HALF_SITE[(site["td_tile"], int(site["token"][5:]))] = (set(st_), qs_ + (["fx"] if fx_ else []))
            if site["prim"] == "EG_PHY_PLL" and param_str(c["parameters"].get("DYNCFG", "DISABLE")) == "ENABLE":
                terms[site["td_tile"].replace("pll_m_", "pll_pll_")].add("PROPERTY(PLL.DYNCFG,ENABLE)")
            if site["prim"] == "EG_PHY_PLL":
                pll_ref[site["td_tile"]] = any(isinstance(b_, int) for b_ in c["connections"].get("refclk", []))
                pll_par[site["td_tile"]] = c["parameters"]   # checked against the routed refclk source
        else:
            raise SystemExit("cell %s: type %s not supported" % (cname, c["type"]))

    # ---- slices shared by a whole-slice cell and new LUT4 / DFF cells (nextpnr -o use_stock_halves): the
    # two term sets must not collide (same LUT memory, different values of one setting, a shared FF setting the
    # whole cell leaves at its default while it uses a flip-flop). EG4_HALVES=warn only reports.
    hbad = []
    nshared = 0
    for key, fine in HALF_FINE.items():
        if key not in HALF_SITE:
            continue
        nshared += 1
        site_t, qs = HALF_SITE[key]
        if "fx" in qs:
            hbad.append("%s slice %d: the whole cell uses an fx output (both halves feed its mux)" % key)
            qs = [q_ for q_ in qs if q_ != "fx"]
        def props(ts):
            r = {}
            for t_ in ts:
                m_ = re.match(r"^PROPERTY\(SLICE\d\.(\w+),(.*)\)$", t_)
                if m_:
                    r.setdefault(m_.group(1), set()).add(m_.group(2))
            return r
        sp, fp = props(site_t), props(fine)
        mems = {re.sub(r",\d+\)$", "", t_) for t_ in site_t if t_.startswith("MEMORY(")}
        for t_ in fine:
            if t_.startswith("MEMORY(") and re.sub(r",\d+\)$", "", t_) in mems:
                hbad.append("%s slice %d: LUT memory %s set by both cells" % (key[0], key[1], t_))
        for k_, v_ in fp.items():
            if k_ in sp and sp[k_] != v_:
                hbad.append("%s slice %d: %s = %s (whole cell) vs %s (new cell)" % (key[0], key[1], k_, sp[k_], v_))
            elif k_ not in sp and qs and k_ in ("CEMUX", "SRMUX", "SRMODE", "CLKMUX", "DFFMODE"):
                hbad.append("%s slice %d: new cell sets %s = %s, the whole cell's used FF has the default" % (
                    key[0], key[1], k_, v_))
        for k in (0, 1):
            if "FF%d" % k in fine and k in qs:
                hbad.append("%s slice %d: FF%d used by both cells" % (key[0], key[1], k))
    if nshared:
        stats["[halves] slices shared by a whole-slice cell and new cells"] = nshared
    if hbad:
        for h_ in hbad[:20]:
            print("[halves] COLLISION " + h_, file=sys.stderr)
        if os.environ.get("EG4_HALVES", "error") != "warn":
            raise SystemExit("[halves] %d term collisions in shared slices" % len(hbad))

    # ---- LSLICE halves with several LUT cells (nextpnr -o pack): LUTF (LUT4) + LUTG (LUT4G) share the a..d pins
    # (one net per pin); a LUT5 uses LUTF and LUTG (nothing else in its half). EG4_PACK=warn only reports.
    pbad = []
    for key, lst in PACK_HALF.items():
        if len(lst) < 2:
            continue
        types = sorted(t_ for _, t_, _ in lst)
        if types != ["LUT4", "LUT4G"]:
            pbad.append("%s half %d: cells %s" % (key[0], key[1], ", ".join("%s (%s)" % (c_, t_) for c_, t_, _ in lst)))
            continue
        pa, pb = lst[0][2], lst[1][2]
        for p_ in ("I0", "I1", "I2", "I3"):
            if p_ in pa and p_ in pb and pa[p_] != pb[p_]:
                pbad.append("%s half %d: pin %s has two nets (%s / %s)" % (key[0], key[1], p_, lst[0][0], lst[1][0]))
    npk = sum(1 for v_ in PACK_HALF.values() if len(v_) == 2)
    if npk:
        stats["[pack] LSLICE halves with LUTF + LUTG cells"] = npk
    if pbad:
        for h_ in pbad[:20]:
            print("[pack] COLLISION " + h_, file=sys.stderr)
        if os.environ.get("EG4_PACK", "error") != "warn":
            raise SystemExit("[pack] %d LUT collisions in LSLICE halves" % len(pbad))

    # ---- routing
    for name, n in mod["netnames"].items():
        r = n.get("attributes", {}).get("ROUTING")
        if not r:
            continue
        f = r.split(";")
        for i in range(0, len(f) - 2, 3):
            pip = f[i + 1]
            if not pip:
                continue
            m = re.match(r"^X(\d+)Y(\d+)/([\w.]+)/([\w.]+)$", pip)
            x, y, dst, src = int(m.group(1)), int(m.group(2)), m.group(3), m.group(4)
            if dst == "PLL.refclk":                          # PLL reference clock source
                site = meta["sites"]["X%dY%d/PLL" % (x, y)]
                if src == "PLL.refclk_11":
                    terms[site["td_tile"]].add("ARCVAL(REFCLK,REFCLK_11)")   # from the fabric input
                elif src == "PLL.refclk_10":                 # fabric input a0 (TD oracle: this one term)
                    terms[site["td_tile"]].add("ARCVAL(REFCLK,REFCLK_10)")
                elif src == "PLL.G.osc":                     # internal oscillator (TD oracle: this one term)
                    # an operating-range rule, not an encoding gap (REFCLK_DIV encoding proven on silicon at 1 / 26)
                    if param_int(pll_par[site["td_tile"]].get("REFCLK_DIV", 1)) != 26:
                        raise SystemExit("bitgen: PLL %s: OSC refclk with REFCLK_DIV %d: OSC refclk silicon-read only at "
                                         "REFCLK_DIV 26 (PFD 13 MHz, V168); other PFD points unread (IMAGE 4 SCOPE d)"
                                         % (site["td_tile"], param_int(pll_par[site["td_tile"]].get("REFCLK_DIV", 1))))
                    terms[site["td_tile"]].add("ARCVAL(REFCLK,OSC)")
                else:                                        # dedicated pad (PIO2PLL_n, netlist.PIO2PLL table), TD's terms
                    pad_ref.add(site["td_tile"])
                    m_ = re.match(r"^PLL\.G\.pio2pll(\d)$", src)
                    if not m_:                               # named error, not an AttributeError
                        raise SystemExit("[clk] PLL %s: refclk source %s unknown (no TD oracle)" % (site["td_tile"], src))
                    k = int(m_.group(1))
                    for pre, ts in NL.PIO2PLL[site["pll"]][k][1].items():
                        terms[site["td_tile"].replace("pll_m_", pre)].update(ts)
                stats["pip PLL refclk"] += 1
                refclk_pips[site["td_tile"]] += 1
            elif "." in dst:                                   # clock tile pip: "<td tile>.<wire>"
                tile, d = dst.split(".", 1)
                s_ = src.split(".")[-1]
                if tile not in meta["clock_tiles"]:          # config-free helper pips (PLL / pad -> global wire)
                    stats["pip CLOCK (no bits)"] += 1
                    continue
                arcs, wires = clock_bits(meta["clock_tiles"][tile])
                if (d, s_) in arcs:
                    terms[tile].add("ARCVAL(%s,%s)" % (d.upper(), s_.upper()))
                if d in wires:
                    terms[tile].add("WIRE(%s)" % d.upper())
                stats["pip CLOCK"] += 1
            elif FIXED_DST.match(dst):
                stats["pip FIXED"] += 1
            elif dst.startswith("lp_"):                     # LUT permutation pip: no bits
                stats["pip PERM"] += 1
            elif dst.startswith("ffd"):
                nn = int(dst[3:])
                if src.startswith("f"):
                    terms[rtile(x, y)].add("PROPERTY(SLICE%d.REG%d_SD,F)" % (nn // 2, nn % 2))
                stats["pip FFD"] += 1
            else:
                terms[rtile(x, y)].add("ARCVAL(%s,%s)" % (dst.upper(), src.upper()))
                stats["pip ARC"] += 1
    # centre column: VPBXn<B|T> <- HSPXn<L|R> shares its bit with WIRE(HSPXnR) (MC1_SP_EN_nU); the column is
    # clocked only with WIRE(HSPXnL) set too, with or without a user at x < 16 (TD oracle, every TD/stock decode;
    # without it a DSP in that column stayed unclocked on the unit). Both enables are kept as routed.
    for ct in ("gclk_ctmux_x16y18", "gclk_ctmux_x16y19", "gclk_ctmux_x16y54", "gclk_ctmux_x16y55"):
        for t in terms.get(ct, ()):
            m = re.match(r"^ARCVAL\(VPBX\d+[BT],(HSPX\d+[LR])\)$", t)
            if m:   # the arc bit is the other side's enable; the source side's own WIRE term must be there too
                assert "WIRE(%s)" % m.group(1) in terms[ct], "%s: %s without WIRE(%s)" % (ct, t, m.group(1))
    # a slice whose only content is a flip-flop with all-default settings has no config bits of its own; the
    # decoder (eg4_netlist: slice used = has MEMORY/PROPERTY terms) would miss it. Mark it with LUT bit 0 of the
    # unused LUT (no LUT of that slice is used, its f output is unrouted: no effect on the chip)
    # same for a used slice whose LUTs are all constant 0 (INIT 0000 sets no bits): mark it with REG<k>_REGSET RESET
    # of a flip-flop that is not used (only its power-up value; no effect)
    plb_terms = set()
    for e in json.load(open(os.path.join(DB_DIR, "bits", "plb.json"))):
        plb_terms.update(e["data"].values())
    for (tile, s), ffs_used in USED_SLICES.items():
        tok = "SLICE%d" % s
        if any(t in plb_terms and t.startswith(("MEMORY(%s," % tok, "PROPERTY(%s." % tok)) for t in terms[tile]):
            continue
        free = [k for k in (0, 1) if k not in ffs_used]
        if free:
            terms[tile].add("PROPERTY(%s.REG%d_REGSET,RESET)" % (tok, free[0]))
            stats["constant-LUT slices marked"] += 1
    for (tile, s) in FF_SLICES:
        tok = "SLICE%d" % s
        if not any(t in plb_terms and t.startswith(("MEMORY(%s," % tok, "PROPERTY(%s." % tok)) for t in terms[tile]):
            terms[tile].add("MEMORY(%s,%s,0)" % (tok, "LUT0" if s < 2 else "LUTF0"))
            stats["FF-only slices marked"] += 1
    assign_init_blocks(terms, stats)
    global_terms = dict(GLOBAL_TERMS)                      # + TS-latch sites from the chip data
    for t, ts in ts_latch_terms(meta).items():
        global_terms[t] = global_terms.get(t, []) + ts
    for t, ts in global_terms.items():
        terms[t].update(ts)
    # TD's outputs on these sites have no MC1_TSINV (= TSMUX 0 / INV); the IOB template still writes it. Every TD OUT
    # pad on these sites (84 TD builds) leaves MC1_TSINV clear, and a TD ODDR output there (t_iogclk) has TSMUX "TS" + ts on GND
    # -> below, a GND ts drops our TSMUX 0 / INV (= TD's TS form; EG4_TSLATCH_TS=0 keeps the template's TSMUX)
    # an output pad on a TS-latch site drives only while its ts reads 0 (the latch is SET, an open ts reads
    # 1 = output off): TD ties ts to GND for every OUT pad there (TD IO-matrix builds: all OUT sites, no IN site;
    # stock: its 9 LVCMOS18 outputs on those sites). Same here when nothing else drives the pad's T pin.
    # EG4_TSLATCH_GND=0: off (bisection)
    if os.environ.get("EG4_TSLATCH_GND", "1") != "0":
        by_site = {(v["td_tile"], v["site"]): k for k, v in meta["iob"].items()}
        for td_tile, s in chipfacts.ts_latch_sites(meta):
            if "PROPERTY(IOL%d.MODE,OUT)" % s not in terms.get(td_tile, ()):
                continue
            key = by_site.get((td_tile, s))
            if not key or "T" not in meta["iob"][key].get("pins", {}):
                continue
            bx, by, _ = bels.bel_loc(key, strict=True)
            pt, w = rtile(bx, by), meta["iob"][key]["pins"]["T"].upper()
            if not any(x.startswith("ARCVAL(%s," % w) for x in terms[pt]):
                terms[pt].add("ARCVAL(%s,GND)" % w)
                stats["[clean] TS-latch output pads: ts tied to GND"] += 1
            if "ARCVAL(%s,GND)" % w in terms[pt] and os.environ.get("EG4_TSLATCH_TS", "1") != "0":
                tsm = {x for x in terms[td_tile] if x.startswith("PROPERTY(IOL%d.TSMUX," % s)}
                if tsm:
                    terms[td_tile] -= tsm
                    stats["TS-latch output pads: TSMUX TS form (MC1_TSINV clear)"] += 1
    for t, ts in diffpads.leg_terms(USED_PADS, padtable.load_pads(chipfacts.arch_of(DB_DIR))).items():
        terms[t] |= ts
        stats["LVDS pairs: second legs written"] += sum(".MODE,IN" in x or ".TSMUX,0" in x for x in ts)
    if PADS is not None:
        apply_pads(terms, stats)
    ext = sorted(t for t, p_ in pll_par.items() if param_str(p_.get("REFCLK_SEL", "INTERNAL")) == "EXTRNAL" and t not in pad_ref)
    if ext:                                              # TD oracle only with a dedicated-pad refclk
        raise SystemExit("[clk] PLL %s: REFCLK_SEL EXTRNAL without a pad refclk (PIO2PLL): no TD oracle (IMAGE 4 SCOPE c)" % ext)
    open_ = sorted(t for t, ref in pll_ref.items() if not ref)
    if open_:                                            # REF_SEL 0000 would pick PIO2PLL_0
        raise SystemExit("[clk] PLL %s: refclk open (no TD oracle; REF_SEL 0000 = the PIO2PLL_0 code)" % open_)
    bad = {t: refclk_pips[t] for t, ref in pll_ref.items() if ref and refclk_pips[t] != 1}
    if bad:                                              # e.g. a chipdb without the PLL.refclk wire (older generator)
        raise SystemExit("[clk] PLL refclk connected but %s routed refclk pips (need 1; chipdb db-f92 or newer)" % bad)
    return terms, stats


TEMPLATES = json.load(open(os.path.join(HERE, "data", "iob_templates.json")))
DB_DIR = None
DBT = None
_clock_bits = {}


def clock_bits(ty):
    """(ARCVAL (dst, src) set, WIRE name set) of a clock tile type from the bit database."""
    if ty not in _clock_bits:
        arcs, wires = set(), set()
        for e in json.load(open(os.path.join(DB_DIR, "bits", ty + ".json"))):
            for v in e["data"].values():
                for m in re.finditer(r"ARCVAL\((\w+),(\w+)\)", v):
                    arcs.add((m.group(1).lower(), m.group(2).lower()))
                for m in re.finditer(r"WIRE\((\w+)\)", v):
                    wires.add(m.group(1).lower())
        _clock_bits[ty] = (arcs, wires)
    return _clock_bits[ty]


def apply_pads(terms, stats):
    """--pads: every used pad is a pad-table row (by BALL) with the cell's MODE and electrical
    keys (the pad table and the netlist must agree; a mismatch is refused); the row's SRMODE is the IOL
    SRMODE term (a cell SRMODE that differs is refused). SRMODE is not a pin-file key (the fork copies pin keys onto the
    PAD cells and the PAD timing signature keeps register keys -> td_pad_nodata)."""
    n = collections.Counter()
    for tile, site, cname, mode, par in USED_PADS:
        ball = par.get("BALL", "").upper()
        row = PADS.get(ball)
        if not row:
            raise SystemExit("bitgen: used pad %s (ball %r) not in --pads" % (cname, ball))
        mode = {"BIDIR": "BI"}.get(mode, mode)
        bad = ["MODE %s != table %s" % (mode, row["MODE"])] if mode != row["MODE"] else []
        bad += ["%s %s != table %s" % (k, par.get(k, PAD_UNSET), row.get(k, PAD_UNSET)) for k in PAD_ELEC_KEYS if par.get(k, PAD_UNSET) != row.get(k, PAD_UNSET)]
        if "SRMODE" in par and par["SRMODE"] != row["SRMODE"]:
            bad.append("cell SRMODE %s != table %s" % (par["SRMODE"], row["SRMODE"]))
        if bad:
            raise SystemExit("bitgen: pad %s net %s (ball %s): %s (stale pads.json?)" % (cname, row["net"], ball, "; ".join(bad)))
        if row["SRMODE"] != PAD_UNSET:
            terms[tile].add("PROPERTY(IOL%d.SRMODE,%s)" % (site, row["SRMODE"]))
            n["SRMODE " + row["SRMODE"]] += 1
        n["pads"] += 1
    for k, v in sorted(n.items()):
        stats["PADS: " + k] = v


PADS = None          # --pads: ball -> pad-table row


def main():
    global DB_DIR, DBT, PADS
    argv = list(sys.argv)
    if "--pads" in argv:
        i = argv.index("--pads")
        PADS = {b.upper(): r for b, r in json.load(open(argv[i + 1])).items()}
        del argv[i:i + 2]
    routed_f, meta_f, db_dir, params_f, preload_f, out = argv[1:7]
    # every EG4_* option in effect, so a later re-judge of the log can compare all of them
    print("bitgen options %r" % {k: v for k, v in sorted(os.environ.items()) if k.startswith("EG4_")})
    DB_DIR = db_dir
    DBT = json.load(open(os.path.join(db_dir, "tilegrid.json")))
    routed = json.load(open(routed_f))
    meta = json.load(open(meta_f))
    terms, stats = generate(routed, meta)
    db = chipdb.Database(db_dir)
    decoded = {t: {"type": db.tiles[t]["type"], "x": db.tiles[t]["x"], "y": db.tiles[t]["y"], "terms": sorted(v)}
               for t, v in terms.items()}
    for t, d in decoded.items():
        if d["type"] == "emb_32k":                       # whole term list of the tile, every writer (not only site_terms)
            refuse_emb32k_esclk(d["terms"], "tile %s" % t)
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "decoded.json"), "w") as f:
        json.dump(decoded, f, indent=0)
    drc_p = drc_start(out, db_dir)                     # the DRC decode of decoded.json runs beside the encode
    print("cells/pips:", dict(stats))
    print("tiles %d, terms %d" % (len(decoded), sum(len(v["terms"]) for v in decoded.values())))
    bits, pll = pack.encode(db, decoded)
    for tile, ename in CLEAR_BITS:
        t = db.tiles[tile]
        for e in db.bits[t["type"]]:
            if e["name"] == ename:
                _, base = db.base_tile(tile, t, e)
                bits.discard((base["start_frame"] + e["frame"],
                              chipdb.DEFAULT_LAYOUT.file_bit(base["start_bit"] + e["bit"])))
    open(os.path.join(out, "frames.bin"), "wb").write(pack.frames_bytes(bits))
    print("config bits set: %d" % len(bits))
    bram = os.path.join(out, "bram")
    os.makedirs(bram, exist_ok=True)
    P = {} if params_f == "-" else json.load(open(params_f))
    P["header"] = bitwrite.full_header(P.get("header", ()))   # given words, the rest generated
    P.setdefault("mem_blocks", [])
    # PLL blocks come only from this design (the reference's pll blocks and an older run's t1 files in a
    # reused run dir configured PLLs the design does not place)
    P["mem_blocks"] = [m for m in P["mem_blocks"] if m[2] != "pll"]
    for f_ in os.listdir(bram):
        if f_.startswith("t1_id"):
            os.remove(os.path.join(bram, f_))
    # own id rule: a params file's type-0 blocks and an older run's t0 files are dropped; this design's blocks (INIT
    # params present, zero contents too) come from INIT_BLOCKS
    P["mem_blocks"] = [m for m in P["mem_blocks"] if m[0] != 0]
    for f_ in os.listdir(bram):
        if f_.startswith("t0_id"):
            os.remove(os.path.join(bram, f_))
    if os.environ.get("EG4_USERCODE"):                         # usercode option (default: the params file's, else 0)
        P["header"] = [[k, "%08x" % int(os.environ["EG4_USERCODE"], 16) if k == "usercode" else v] for k, v in P["header"]]
    if os.environ.get("EG4_PERSIST") in ("0", "1"):             # persist option: cfg1 bit 12 (default: the params file's, else clear)
        P["header"] = bitwrite.set_persist(P["header"], os.environ["EG4_PERSIST"] == "1")
    # PLL settings live in type-1 memory blocks (one per used PLL, id = PLL number), as TD writes them
    for bid, data in sorted(INIT_BLOCKS.items()):              # block RAM contents: type-0 blocks first
        open(os.path.join(bram, "t0_id%03d.bin" % bid), "wb").write(data)
    have = {(m[0], m[1]) for m in P["mem_blocks"]}             # blocks the params file lists (own params: none)
    P["mem_blocks"] = sorted(P["mem_blocks"] + [[0, bid, "data"] for bid in INIT_BLOCKS if (0, bid) not in have],
                             key=lambda m: (m[0], m[1]))
    for name, b in sorted(pll.items()):
        t = db.tiles[name]
        num = int([ty for ty in db.at[(t["x"], t["y"])] if ty.startswith("pll") and ty[3:].isdigit()][0][3:])
        open(os.path.join(bram, "t1_id%03d.bin" % num), "wb").write(pack.pll_block(b, db.bits["pll_matrix"], num))
        if [1, num, "pll"] not in P["mem_blocks"]:
            P["mem_blocks"].append([1, num, "pll"])
    P["mem_blocks"].sort(key=lambda m: (m[0], m[1]))          # block id order (as TD writes them)
    # cfg2 bits 23..26 = PLL enable per PLL block id k (bit 23 + k): TD 5.0.3 sets bit 23+k iff block (1, k) is written
    # (588 TD builds, 0 violations; x0y0 d0b04bb0, x0y71 d1304bb0, x40y71 d2304bb0, x40y0 d4304bb0).
    # Only bit 23 OR-ed in (+ stock bit 26) leaves the y71 PLLs (ids 1/2) disabled = no clock at all on the unit.
    # Cleared first: a stock header bit must not enable an unconfigured PLL.
    ids = {m[1] for m in P["mem_blocks"] if m[0] == 1}
    en = sum(1 << (23 + k) for k in ids)
    P["header"] = [[k, "%08x" % ((int(v, 16) & ~0x07800000) | en) if k == "cfg2" else v] for k, v in P["header"]]
    # cfg2 bit 0 = mult_boot_en: TD sets it exactly when the design has an EG_LOGIC_MBOOT (TD builds
    # with MBOOT: cfg2 d4b04bb1). Without it the chip ignores rebootn (the stock header value d4b04bb0 has it
    # clear: MBOOT trigger ignored on the unit). EG4_NOMBOOTEN=1 skips it (damaged check).
    mods = routed["modules"].values()
    has_mboot = any(c["type"] == "EG_LOGIC_MBOOT" for m in mods for c in m["cells"].values())
    if os.environ.get("EG4_NOMBOOTEN") != "1":
        P["header"] = [[k, "%08x" % ((int(v, 16) & ~1) | int(has_mboot)) if k == "cfg2" else v] for k, v in P["header"]]
    P = bitwrite.complete_params(P)                            # lead-in and tail (tail after the PLL blocks are known)
    pf = os.path.join(out, "bitstream_params.json")
    json.dump(P, open(pf, "w"), indent=1)
    drc_gate(routed, out, db_dir, P, drc_p)
    bitwrite.write(pf, preload_f, os.path.join(out, "frames.bin"), bram, os.path.join(out, "fpga.bin"))


def drc_start(out, db_dir):
    """Start drc_gate's decoder run (netlist.py on OUT/decoded.json -> OUT/drc_nl, log drc_netlist.log)
    at once (it only needs decoded.json); drc_gate waits for it. None when EG4_DRC=off."""
    if os.environ.get("EG4_DRC", "error") == "off":
        return None
    import subprocess
    nl, log = os.path.join(out, "drc_nl"), os.path.join(out, "drc_netlist.log")
    f = open(log, "w")
    p = subprocess.Popen([sys.executable, "-m", "prjeagle.netlist",
                          db_dir, os.path.join(out, "decoded.json"),
                          "--out", nl], stdout=f, stderr=subprocess.STDOUT)
    p.logf = f
    return p


def drc_gate(routed, out, db_dir, P, drc_p=None):
    """Design-rule check of what is about to be written (drc.py): placement
    rule on the routed JSON, then our own decoded.json decoded by netlist.py (as any bitstream) + the header.
    EG4_DRC=error (default): an ERROR refuses the bitstream (no fpga.bin); warn: report only; off: skip."""
    mode = os.environ.get("EG4_DRC", "error")
    fb = os.path.join(out, "fpga.bin")
    if os.path.exists(fb):
        os.remove(fb)                                      # never leave an older image next to a refused one
    if mode == "off":
        print("[drc] off (EG4_DRC=off)")
        return
    import subprocess
    from . import drc
    F = drc.check_routed(routed)
    nl, log = os.path.join(out, "drc_nl"), os.path.join(out, "drc_netlist.log")
    if drc_p is not None:                                  # started by drc_start beside the encode
        rc = drc_p.wait()
        drc_p.logf.close()
    else:
        with open(log, "w") as f:
            rc = subprocess.run([sys.executable, "-m", "prjeagle.netlist",
                                 db_dir, os.path.join(out, "decoded.json"),
                                 "--out", nl], stdout=f, stderr=subprocess.STDOUT).returncode
    if rc:
        raise SystemExit("[drc] decoder failed on %s (see %s): bitstream NOT written; EG4_DRC=off to bypass"
                         % (os.path.join(out, "decoded.json"), log))
    cfg2 = int(dict(P["header"])["cfg2"], 16) if "cfg2" in dict(P["header"]) else None
    F += drc.check_decoded(nl, cfg2=cfg2, anomalies=drc.read_anomalies(log),
                               tiles=os.path.join(out, "decoded.json"))
    with open(os.path.join(out, "drc.txt"), "w") as f:
        drc.report(F, out=f, nlist=1000, title="[drc]")
    ne = drc.report(F, title="[drc]")
    if ne and mode == "error":
        raise SystemExit("[drc] %d design-rule ERROR(s): bitstream NOT written (see %s; EG4_DRC=warn to write anyway)"
                         % (ne, os.path.join(out, "drc.txt")))


if __name__ == "__main__":
    sys.exit(main())
