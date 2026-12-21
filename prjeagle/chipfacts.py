#!/usr/bin/env python3
"""Chip-generic EG4X20 facts shared by every tool (decoder writers, uarch, bitgen, sim models).

ONE source of truth for (1) which cell input pins read 1 when nothing drives them and (2) the TS-latch pad sites.
Nothing in here is design data: every entry is a property of the chip (or of TD 5.0.3's fixed bitstream content),
with its evidence below.  Imported by verilog.py, bitgen.py and drc.py; a nextpnr uarch gets the same table as a
generated include:

    python3 -m prjeagle.chipfacts --cxx > open1_pins.inc

1. OPEN = 1 ("open input reads 1")
   The EG4 routing fabric has a GND source in every routing tile (ARCVAL(<pin>,GND)) but no VCC source: a pin that no
   pip drives sits at the idle level of its input mux, which is 1.  TD itself never routes VCC: in a stock
   decode not one block input is tied to VCC, all constant-1 block inputs are simply open.
   Evidence that open = 1 on silicon, per pin class:
     - slice LUT inputs a..e: oracle t_const1 and silicon (si1: a..e open = 1); slice mi: TD's t_const1
       convention and silicon si2 (open mi = 1); slice ce: si2 open ce = enabled (pin mux);
     - FIFO csr/csw: TD leaves the chip selects open for an enabled FIFO (FIFO oracles);
     - BRAM9K / BRAM32K dia/dib/addra/addrb, FIFO dia/dib, MULT18 a/b, PLL psclksel, PAD do/ts: open in stock;
       GND on the BRAM9K addra/addrb low bits scrambles the LCD, GND on pad do_1 stops the forwarded DAC/ADC clocks
       (observed on a board: black / scrambled LCD);
     - PLL di/daddr (DRP data/address): fabric data pins like the above (no oracle on silicon).
   Pins NOT in the table are treated as driven (a VCC net is not dropped: LUT-FFFF fallback in the uarch): clocks,
   dedicated cascade/carry inputs (fci, acin/bcin, MSLICE dpram_*), and single-bit control pins that have a
   configuration mux (CEAMUX, RSTAMUX, WEAMUX, ..., TD writes the mux constant AND routes GND there; open would be
   read by our sim models through their z rules, which are not all "1").
   Table keys are TD primitive names; DECODED maps the decoder's cell types (netlist.py) onto them.

   OPEN1_CONTROL: control pins that ALSO read 1 when open on silicon but must NEVER be left open for a constant
   (not a free constant-1 pin; not in OPEN1 / the open1 include): slice sr (silicon test si2: open sr = 1 =
   reset ASSERTED, pin mux, SRMODE SYNC and ASYNC, LSLICE and MSLICE; SRMUX INV -> inactive). A used flip-flop with
   no reset needs SRMUX 0 (TD writes it; bitgen.py adds it for slice cells that lack it), and a constant-1 sr is
   routed (LUT-FFFF fallback in the uarch), never dropped.  Sim models: eg4_prims.v / mk_vl.py open sr = 1.

2. TS-latch pad sites
   TD 5.0.3 writes TO_DFFMODE=LATCH + TO_REGSET=SET on 18 BGA256X pad sites in every design, used or not
   (29/29 decoded TD builds; IO matrix of 70 TD builds).  On those
   sites the pad's ts goes through a latch that is SET, so an open ts (= 1) disables the output: TD therefore
   ties ts to GND for every OUT pad there (IO-matrix build: all 5 OUT sites ARCVAL(T,GND), none of the IN sites) and
   leaves MC1_TSINV clear.  The set is package dependent (BGA256A builds: none, QFN88: pl59b) and is NOT derivable
   from the package table (the bga256a/kgda configuration-function columns give 39 pads, e.g. d2..d7 are not
   latched while d8..d11 are), so it is measured chip data for the bga256x package.
"""
import os
import re
import sys

# The default package (EG4X20BG256) and the PLL site table.
PACKAGE = "bga256x"                             # EG4X20BG256
# PLL BEL -> block id (the order of the PLL sites X0Y0 / X0Y71 / X40Y71 / X40Y0 in the chip db)
SITE_K = {"X0Y0/PLL": 0, "X0Y71/PLL": 1, "X40Y71/PLL": 2, "X40Y0/PLL": 3}

# TD primitive -> {port base: width}; every bit of these ports reads 1 when open
OPEN1 = {
    # slice ce: an unconnected ce enables the flip-flops (bit-less CEMUX default, eg4_prims.v "ce unconnected = enabled")
    # slice mi: open = 1 (TD's t_const1 convention; silicon si2). slice sr: see OPEN1_CONTROL (never a free pin)
    "EG_PHY_MSLICE": {"a": 2, "b": 2, "c": 2, "d": 2, "mi": 2, "ce": 1},
    "EG_PHY_LSLICE": {"a": 2, "b": 2, "c": 2, "d": 2, "e": 2, "mi": 2, "ce": 1},
    "EG_PHY_BRAM": {"dia": 9, "dib": 9, "addra": 13, "addrb": 13},
    "EG_PHY_BRAM32K": {"dia": 16, "dib": 16, "addra": 11, "addrb": 11},
    "EG_PHY_FIFO": {"dia": 9, "dib": 9, "csr": 3, "csw": 3},
    "EG_PHY_MULT18": {"a": 18, "b": 18},
    "EG_PHY_PLL": {"psclksel": 3, "di": 8, "daddr": 6},
    "EG_PHY_PAD": {"do": 4, "ts": 1},
    "EG_LOGIC_ODDR": {"d0": 1, "d1": 1},     # = EG_PHY_PAD do[0] / do[1] (the uarch merges it into the pad)
}
# read 1 when open on silicon, but NOT free constant-1 pins (see the docstring); never exported to the uarch
OPEN1_CONTROL = {
    "EG_PHY_MSLICE": {"sr": 1},     # si2: open sr = reset asserted
    "EG_PHY_LSLICE": {"sr": 1},
}
# decoder cell type (netlist.py / cells.json) -> TD primitive
DECODED = {"MSLICE": "EG_PHY_MSLICE", "LSLICE": "EG_PHY_LSLICE", "BRAM": "EG_PHY_BRAM", "EMB_32K": "EG_PHY_BRAM32K",
           "FIFO": "EG_PHY_FIFO", "DSP": "EG_PHY_MULT18", "PLL": "EG_PHY_PLL", "PAD": "EG_PHY_PAD"}

# 18 BGA256X TS-latch pad sites (td tile, IOL site index), see the module docstring
TS_LATCH_SITES = {
    PACKAGE: [("iol4_l_x0y44", 0), ("iol4_l_x0y44", 1), ("iol4_l_x0y44", 2), ("iol4_l_x0y47", 0),
                ("iol4_l_x0y47", 1), ("iol4_l_x0y47", 2), ("iol4_l_x0y47", 3), ("iol4_l_x0y53", 3),
                ("iol4_l_x0y56", 2), ("iol4_l_x0y59", 3), ("iol4_r_x40y47", 3), ("iol4_r_x40y53", 3),
                ("iol4_t_x12y71", 2), ("iol4_t_x12y71", 3), ("iol4_t_x22y71", 3), ("iol4_t_x9y71", 1),
                ("iol4_t_x9y71", 2), ("iol4_t_x9y71", 3)],
}


def arch_of(db_dir):
    """The architecture text (pad table, routing architecture) of a chip database directory."""
    return os.path.join(db_dir, "arch.txt")


def prim_of(cell_type):
    """TD primitive for a decoded cell type or a TD primitive name (None if unknown)."""
    return DECODED.get(cell_type, cell_type if cell_type in OPEN1 else None)


def port_base(port):
    """'addra[3]' / 'addra_3' / 'addra' -> 'addra'."""
    m = re.match(r"^(\w+?)(?:\[\d+\]|_\d+)$", port)
    return m.group(1) if m else port


def open1(cell_type, port):
    """True if this input pin (any spelling) of this cell type reads 1 when nothing drives it."""
    p = prim_of(cell_type)
    if not p:
        return False
    tab = OPEN1[p]
    if port in tab:                      # exact base name first (e.g. 'do', not 'd' + '_o')
        return True
    return port_base(port) in tab


def open_level(cell_type, port):
    """1 if this input pin reads 1 when open on silicon (OPEN1 or OPEN1_CONTROL), else None (unknown / other)."""
    p = prim_of(cell_type)
    if not p:
        return None
    if open1(cell_type, port):
        return 1
    tab = OPEN1_CONTROL.get(p, {})
    return 1 if (port in tab or port_base(port) in tab) else None


def ts_latch_sites(meta=None, package=PACKAGE):
    """The TS-latch sites: from the chipdb meta when it carries them (meta['ts_latch_sites']), else this table."""
    if meta and meta.get("ts_latch_sites"):
        return [tuple(x) for x in meta["ts_latch_sites"]]
    return list(TS_LATCH_SITES[package])


def cxx():
    """C++ table for a nextpnr uarch (python -m prjeagle.chipfacts --cxx)."""
    L = ["// GENERATED by python -m prjeagle.chipfacts --cxx: DO NOT EDIT (one source of truth for 'open input reads 1').",
         "// {cell type, port base}: an input of this port whose net is VCC is left unrouted (the chip reads it as 1).",
         "static const char *const EG4_OPEN1_PINS[][2] = {"]
    for prim in sorted(OPEN1):
        for base in sorted(OPEN1[prim]):
            L.append('    {"%s", "%s"},' % (prim, base))
    L += ["};", ""]
    return "\n".join(L)


if __name__ == "__main__":
    if "--package" in sys.argv:
        print(PACKAGE)
    elif "--cxx" in sys.argv:
        sys.stdout.write(cxx())
    else:
        for prim in sorted(OPEN1):
            print("%-16s %s" % (prim, " ".join("%s[%d]" % kv for kv in sorted(OPEN1[prim].items()))))
