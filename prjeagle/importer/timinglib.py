"""TD speed model: the TimingLib section of arch.txt -> timing/timinglib.json.

In arch.txt the TimingLib section follows the 'kcap' line (header 'TimingLib <cells> <routing> <derates> 0')
and ends before 'bcc_info':

  cell arcs     '<group>:<arc>... <derate>' + 2 lines 'rise_min rise_max fall_min fall_max' (ps)
  clock tree    'gclk:<from>_<to> <derate> 1 1' + a count line + 2 lines of 4 values
  routing       'wiredelay:<from>_<to>[_md] <derate> 4 4' + fanout breakpoints + 2 lines of
                4 x breakpoints values (per breakpoint rise_min rise_max fall_min fall_max)
  derates       '<name>_derate <base%> 1.0 1.0 <ncorners> <nvolt> <ntemp>' + voltages (x 10 mV) +
                temperatures + per corner a name line and an nvolt x ntemp table in %

The two value lines of an entry are kept as one ("value"/"table") plus "same_rows" (are they equal).
"""


def parse(lines, source="arch.txt"):
    start = next(i for i, l in enumerate(lines) if l.strip() == "kcap")
    hdr = lines[start + 1].split()
    out = {"source": source, "header": hdr, "cells": {}, "gclk": {}, "wire": {}, "derate": {},
           "units": "ps; each 4-tuple = rise_min, rise_max, fall_min, fall_max"}
    i = start + 2
    n = len(lines)

    def ints(k):
        return [int(v) for v in lines[k].split()]

    while i < n:
        l = lines[i].strip()
        if l.startswith("bcc_info"):
            break
        if not l:
            i += 1
            continue
        f = l.split()
        if f[0].startswith("wiredelay:"):
            idx, v1, v2 = ints(i + 1), ints(i + 2), ints(i + 3)
            out["wire"][f[0][len("wiredelay:"):]] = {
                "derate": f[1], "fanout": idx, "table": [v1[4 * k:4 * k + 4] for k in range(len(idx))],
                "same_rows": v1 == v2}
            i += 4
        elif "_derate" in f[0] and len(f) == 7 and ":" not in f[0]:
            ncorner = int(f[4])
            volts = [v / 100 for v in ints(i + 1)]
            temps = ints(i + 2)
            corners = {}
            j = i + 3
            for _ in range(ncorner):
                vals = ints(j + 1)
                corners[lines[j].strip()] = [vals[k * len(temps):(k + 1) * len(temps)] for k in range(len(volts))]
                j += 2
            out["derate"][f[0]] = {"base_pct": int(f[1]), "volt": volts, "temp": temps, "corners": corners}
            i = j
        elif len(f) == 4 and f[2] == "1" and f[3] == "1":       # gclk:/pll: entries
            v1, v2 = ints(i + 2), ints(i + 3)
            out["gclk"][f[0]] = {"derate": f[1], "value": v1, "same_rows": v1 == v2}
            i += 4
        elif len(f) == 2 and ":" in f[0]:
            v1, v2 = ints(i + 1), ints(i + 2)
            out["cells"][f[0]] = {"derate": f[1], "value": v1, "same_rows": v1 == v2}
            i += 3
        else:
            raise ValueError("TimingLib: unparsed line %d: %r" % (i + 1, l))
    return out
