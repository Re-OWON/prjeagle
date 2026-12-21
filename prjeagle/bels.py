#!/usr/bin/env python3
"""BEL constraints for a netlist whose instance names are sites (the gate-level netlist naming):
  x<X>y<Y>_s<S> -> X<X>Y<Y>/SLICE<S>      pad_<iol tile>_<site> -> its PAD bel
  <emb tile>_<site> -> EMB<site> / FIFO<site> / EMB32K<site>   <dsp tile>_<site> -> MULT18_<site>
  pll<N> -> PLL of pll_matrix N        mboot -> MBOOT        osc -> OSC
Usage: python -m prjeagle.bels SYNTH.json META.json OUT.txt [--pads-only]
"""
import json
import re
import sys

BEL_RE = re.compile(r"^X(\d+)Y(\d+)/(\w+)$")
BEL_KIND_RE = re.compile(r"^(\w+?)(\d+)$")


def bel_loc(bel, strict=False):
    """The one parse of a nextpnr BEL name "X<x>Y<y>/<bel>" (NEXTPNR_BEL of a routed-JSON cell) -> (x, y, bel name),
    None when it does not match (strict: ValueError)."""
    m = BEL_RE.match(bel or "")
    if m is None:
        if strict:
            raise ValueError("not a BEL name: %r" % (bel,))
        return None
    return int(m.group(1)), int(m.group(2)), m.group(3)


def cell_bel_loc(cell):
    """bel_loc of a routed-JSON cell (None: unplaced / other attribute)"""
    return bel_loc(cell.get("attributes", {}).get("NEXTPNR_BEL", ""))


def bel_kind(name):
    """BEL name "SLICE0" / "LUT7" -> ("SLICE", 0) / ("LUT", 7), None without a trailing number"""
    m = BEL_KIND_RE.match(name)
    return (m.group(1), int(m.group(2))) if m else None


def main():
    syn, meta_f, out = sys.argv[1:4]
    pads_only = "--pads-only" in sys.argv
    meta = json.load(open(meta_f))
    by_name = {}
    for bel, s in meta["sites"].items():
        t, tok, prim = s["td_tile"], s["token"], s["prim"]
        if prim in ("EG_PHY_MSLICE", "EG_PHY_LSLICE"):
            by_name[(t + "_s" + tok[5:], prim)] = bel
        elif prim == "EG_PHY_PAD":
            by_name[("pad_%s_%s" % (t, tok[3:]), prim)] = bel
        elif prim in ("EG_PHY_BRAM", "EG_PHY_FIFO", "EG_PHY_BRAM32K", "EG_PHY_MULT18"):
            by_name[("%s_%s" % (t, re.search(r"(\d+)$", tok).group(1)), prim)] = bel
        elif prim == "EG_PHY_PLL":
            by_name[(s["pll"], prim)] = bel
        elif prim == "EG_LOGIC_MBOOT":
            by_name[("mboot", prim)] = bel
        elif prim == "EG_PHY_OSC":                       # [clk] F92 G5 (eg4_netlist cell "osc")
            by_name[("osc", prim)] = bel
        elif prim == "EG_PHY_CSB":                       # [clk] eg4_netlist names csb<k>, ioclk<b>_<k>, clkdiv<b>
            by_name[("csb" + tok[-1], prim)] = bel
        elif prim == "EG_PHY_IOCLK":
            by_name[("ioclk%d_%d" % (s["bank"], s["site"]), prim)] = bel
        elif prim == "EG_PHY_CLKDIV":
            by_name[("clkdiv%d" % s["bank"], prim)] = bel
    mod = [m for m in json.load(open(syn))["modules"].values() if m.get("attributes", {}).get("top")][0]
    n = 0
    with open(out, "w") as f:
        for c, v in sorted(mod["cells"].items()):
            if pads_only and v["type"] != "EG_PHY_PAD":
                continue
            bel = by_name.get((c, v["type"]))
            if bel:
                f.write("%s %s\n" % (c, bel))
                n += 1
    print("%d BEL constraints -> %s" % (n, out))


if __name__ == "__main__":
    sys.exit(main())
