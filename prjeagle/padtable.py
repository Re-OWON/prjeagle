#!/usr/bin/env python3
"""EG4X20BG256 pin map: BGA ball -> pad -> IO tile site -> decoded IO settings.

Pad table: the 'architecture' table in the chip database arch.txt
(see docs/db-format.md), header line '21 padn fnc type bga256a ...'.
Pad name p<side><n><letter>: side l/r/t/b, n = tile y (l/r) or x (t/b),
letter a..d = IOL0..3 of that IO tile (l: x=0, r: x=40, t: y=71, b: y=0).

Usage:
  python -m prjeagle.padtable ARCH.TXT DIR/decoded.json [--package bga256x] [--csv out.csv] [--adc out.adc]
  --all lists unused pads too.
"""
import argparse
import collections
import csv
import json
import re
import sys

from .chipfacts import PACKAGE

SIDE_XY = {"l": lambda n: (0, n), "r": lambda n: (40, n), "t": lambda n: (n, 71), "b": lambda n: (n, 0)}


def load_pads(path, package=PACKAGE):
    lines = open(path).read().split("\n")
    i = next(k for k, l in enumerate(lines) if l.startswith("21 padn fnc"))
    hdr = lines[i].split()[1:]
    col = {h: j for j, h in enumerate(hdr)}
    pads = []
    for l in lines[i + 1:]:
        f = l.split()
        if len(f) != len(hdr) + 1 or f[0] != "21":
            break
        r = dict(zip(hdr, f[1:]))
        pads.append({"padn": int(r["padn"]), "pad": r["fnc"], "type": r["type"],
                     "ball": r[package].upper(), "cfg": r[package + "_cfg"],
                     "bank": r[package + "_bank"], "lvds": r["lvds_in"], "lvds_out": r["lvds_out"]})
    assert col
    return pads


def io_settings(decoded):
    """(x, y, iol index) -> {prop: value} from decoded.json of IO tiles."""
    out = collections.defaultdict(dict)
    for name, d in decoded.items():
        if not d["type"].startswith("iol_"):
            continue
        for t in d["terms"]:
            m = re.match(r"PROPERTY\(IOL(\d)\.(\w+),(\w+)\)", t)
            if m:
                k = (d["x"], d["y"], int(m.group(1)))
                p = m.group(2)
                out[k][p] = out[k][p] + "|" + m.group(3) if p in out[k] else m.group(3)
            m = re.match(r"ARCVAL\((\w+),(\w+)\)", t)
            if m:
                out[(d["x"], d["y"], "arcs")][m.group(1)] = m.group(2)
    return out


def classify(s):
    """Rough role from IO settings alone (guess level; refined with the netlist)."""
    mode, std = s.get("MODE", ""), s.get("IOTYPE", "")
    if "INRSTMUX" in s or "INCEMUX" in s:
        return "input, IO register"
    if std == "LVCMOS33" and mode == "OUT":
        return "output 3.3V fast"
    return {"IN": "input", "OUT": "output", "BI": "bidir"}.get(mode, "")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("arch", help="arch.txt of the chip database")
    ap.add_argument("decoded")
    ap.add_argument("--package", default=PACKAGE, help="bga256x = EG4X20BG256")
    ap.add_argument("--csv")
    ap.add_argument("--adc", help="write a TangDynasty .adc constraint file")
    ap.add_argument("--all", action="store_true")
    a = ap.parse_args()

    pads = load_pads(a.arch, a.package)
    io = io_settings(json.load(open(a.decoded)))
    rows = []
    for p in pads:
        m = re.match(r"p([lrtb])(\d+)([a-d])$", p["pad"])
        if not m or p["ball"] in ("-", ""):
            continue
        x, y = SIDE_XY[m.group(1)](int(m.group(2)))
        k = "abcd".index(m.group(3))
        s = io.get((x, y, k), {})
        if not s and not a.all:
            continue
        rows.append({"ball": p["ball"], "pad": p["pad"].upper(), "bank": p["bank"], "tile": "x%dy%d" % (x, y),
                     "iol": k, "cfg": p["cfg"], "mode": s.get("MODE", ""), "iotype": s.get("IOTYPE", ""),
                     "drive": s.get("DRIVE", ""), "pull": s.get("PULLMODE", ""),
                     "extra": " ".join("%s=%s" % (kk, v) for kk, v in sorted(s.items())
                                       if kk not in ("MODE", "IOTYPE", "DRIVE", "PULLMODE")),
                     "role": classify(s)})
    rows.sort(key=lambda r: (int(r["bank"]) if r["bank"].isdigit() else 99, r["ball"][0], int(r["ball"][1:])))
    w = csv.DictWriter(open(a.csv, "w", newline="") if a.csv else sys.stdout, fieldnames=list(rows[0]))
    w.writeheader()
    w.writerows(rows)
    if a.adc:
        with open(a.adc, "w") as f:
            f.write("# FPGA pin constraints recovered from the bitstream (prjeagle.padtable)\n")
            f.write("# net names are placeholders until the netlist names them\n")
            for r in rows:
                net = "%s_%s" % ({"IN": "in", "OUT": "out", "BI": "io"}.get(r["mode"], "pad"), r["ball"].lower())
                f.write("set_pin_assignment {%s} { LOCATION = %s; IOSTANDARD = %s; %s}\n" % (
                    net, r["ball"], r["iotype"] or "LVCMOS33",
                    ("DRIVESTRENGTH = %s; " % r["drive"]) if r["drive"] else ""))
    print("%d pads listed" % len(rows), file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
