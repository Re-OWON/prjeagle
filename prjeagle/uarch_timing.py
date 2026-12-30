#!/usr/bin/env python3
"""Tables for the uarch's exact TD delay model (-o td_timing=FILE): per chipdb pip timing class index the
TimingLib fanout table (rise_min rise_max fall_min fall_max per fanout bucket), plus the cell IOPATH / check table.

Usage: python -m prjeagle.uarch_timing DB_DIR CHIPDB_META.json IOPATH.json [CHECKS.json] -o OUT.txt
Lines:
  P <idx> <name> <nbuckets> {<breakpoint> <rmin> <rmax> <fmin> <fmax>}*     pip class (breakpoint -1 = no limit)
  I <type> <signature|*> <in pin> <out pin> <min> <typ> <max>               cell IOPATH (TD's value)
  C <type> <full signature> SETUP|HOLD <data pin> <clock pin> <ps>           TD's timing check (CHECKS.json)
Pip classes without a TimingLib entry: ZERO = 0; SPINE = gclk:hspx_vpbx + gclk:vpbx_gclk; SPINE_C = gclk:vpbx_gclk;
FFD_F/MI/FX = the D-input mux cell arcs (lutdelay:dmux:dmux:f|mi|fx:d).
"""
import argparse
import json
import os
import sys

from . import timing as T  # noqa: E402
from .sta.sdf import ADC_VOLT


# PAD keys in the uarch's terms: TD's pad arcs select on MODE / IOTYPE / DRIVE / SLEWRATE / register settings only
# (TD db), so PULLMODE and TSMUX (0 and INV share bits, the decode lists both) leave the signature. nextpnr cells
# carry no bank voltage (VCCIO=<v>, on the keys of a non-3.3 V group): the term goes where the IOTYPE names the same
# voltage, a key with another one is left out and counted. Keys that become equal must agree on the value, else refused.
# LVCMOS25 without a VCCIO term comes from a 3.3 V bank: at 4 mA the bits of LVCMOS33 SLOW print that name, and the
# cell says LVCMOS33 (nextpnr leaves SLEWRATE=SLOW out), so the key gets that name.
# HYPOTHESIS H-pad-pull-tsmux: the PULLMODE / TSMUX drop rests on the TD db attribute
# list; no TD oracle with a PULLUP pad or a TSMUX=INV pad compares the timed arcs yet.
PAD_DROP = ("PULLMODE=", "TSMUX=", "VCCIO=")


def pad_norm(tab, nf):
    res, skipped = {}, 0
    for k, v in tab.items():
        f = k.split("\t")
        if len(f) == nf and f[0] == "PAD":
            kv = f[1].split(";")
            cfg = dict(x.split("=", 1) for x in kv if "=" in x)
            if "VCCIO" in cfg and ADC_VOLT.get(cfg.get("IOTYPE")) != cfg["VCCIO"]:
                skipped += 1
                continue
            if cfg.get("IOTYPE") == "LVCMOS25" and "VCCIO" not in cfg:
                kv[kv.index("IOTYPE=LVCMOS25")] = "IOTYPE=LVCMOS33"
            f[1] = ";".join(x for x in kv if not x.startswith(PAD_DROP))
            k = "\t".join(f)
        if k in res and res[k] != v:
            raise SystemExit("uarch_timing: PAD keys merged by PULLMODE/TSMUX/VCCIO disagree: %r %r vs %r" % (k, res[k], v))
        res[k] = v
    print("PAD keys: %d -> %d after PULLMODE/TSMUX merge, %d VCCIO-tagged left out" % (
        sum(1 for k in tab if k.startswith("PAD\t")), sum(1 for k in res if k.startswith("PAD\t")), skipped))
    return res


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("db", help="chip database directory (timing/timinglib.json)")
    ap.add_argument("meta")
    ap.add_argument("iopath")
    ap.add_argument("checks", nargs="?", default=None)
    ap.add_argument("-o", required=True)
    a = ap.parse_args(argv)
    lib = T.load(a.db)
    meta = json.load(open(a.meta))
    out = []
    for name, idx in sorted(meta["pip_class_idx"].items(), key=lambda kv: kv[1]):
        rows = None
        if name in lib["wire"]:
            e = lib["wire"][name]
            rows = [(bp, r) for bp, r in zip(e["fanout"], e["table"])] + [(-1, e["table"][-1])]   # = wire_delay
        elif name in lib["gclk"]:
            rows = [(-1, lib["gclk"][name]["value"])]
        elif name == "ZERO":
            rows = [(-1, [0, 0, 0, 0])]
        elif name in ("SPINE", "SPINE_C"):
            v = list(lib["gclk"]["gclk:vpbx_gclk"]["value"])
            if name == "SPINE":
                v = [x + y for x, y in zip(v, lib["gclk"]["gclk:hspx_vpbx"]["value"])]
            rows = [(-1, v)]
        elif name.startswith("FFD_"):
            src = {"FFD_F": "f", "FFD_MI": "mi", "FFD_FX": "fx"}[name]
            rows = [(-1, lib["cells"]["lutdelay:dmux:dmux:%s:d" % src]["value"])]
        if rows is None:
            print("no timing for pip class %s (index %d): 0" % (name, idx))
            rows = [(-1, [0, 0, 0, 0])]
        out.append("P %d %s %d %s" % (idx, name, len(rows), " ".join("%d %d %d %d %d" % ((bp,) + tuple(r))
                                                                        for bp, r in rows)))
    tab, nfill = T.srmode_fill(json.load(open(a.iopath)))
    print("SRMODE=SYNC SLICE arcs filled from the base signature: %d" % nfill)
    n = 0
    for k, v in sorted(pad_norm(tab, 4).items()):
        ty, sig, i, o = k.split("\t")
        out.append("I %s %s %s %s %d %d %d" % (ty, sig.replace(" ", "_") or "-", i, o, v[0], v[1], v[2]))
        n += 1
    ckf = a.checks
    nc = 0
    if ckf:
        for k, v in sorted(pad_norm(json.load(open(ckf)), 5).items()):
            ty, sig, kind, pin, clk = k.split("\t")
            if not clk.startswith("posedge clk") and not clk.startswith("posedge "):
                continue
            out.append("C %s %s %s %s %s %d" % (ty, sig.replace(" ", "_") or "-", kind, pin, clk.split()[1], v[2]))
            nc += 1
    open(a.o, "w").write("\n".join(out) + "\n")
    print("%d SETUP/HOLD checks" % nc)
    print("%d pip classes, %d IOPATH entries -> %s" % (len(meta["pip_class_idx"]), n, a.o))


if __name__ == "__main__":
    main()
