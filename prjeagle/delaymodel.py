#!/usr/bin/env python3
"""TimingLib (DB_DIR/timing/timinglib.json) -> delays.json: the delay numbers the nextpnr chip database needs.

Usage: python -m prjeagle.delaymodel DB_DIR -o delays.json [--fit DESIGN.pnl DESIGN.sdf]

--fit  a routed TD design + its SDF: used only for (a) the weights of the linear
       fanout fit (how often each class is used at each fanout) and (b) the estimateDelay fit
       (SDF PORT vs Manhattan distance). Without it the fanout fit is unweighted and no estimate is given.

All values in ps, corner 1.10 V / 85 C / TT ("slow" = TimingLib max, "fast" = TimingLib min = max x base
derate). Per routing class :
  delay_max[k], delay_min[k]   per fanout breakpoint k (2, 4, 8, 12): max(rise_max, fall_max), min(rise_min,
                               fall_min) -> per-hop merge of rise/fall (TD keeps rise and fall sums apart)
  default                      the fanout <= 2 bucket (80 % of all hops in the measured designs have source fanout <= 2)
  int_delay, src_slope         linear fit d(n) = int_delay + slope[src kind] * n (n = used pips leaving the
                               source node) for himbaechel's RC term
"""
import argparse
import collections
import json
import os
import sys

from . import timing as T  # noqa: E402


def mm(v):
    return min(v[0], v[2]), max(v[1], v[3])


def src_kind(c):
    return c.split(":")[-1].split("_")[0]


def delay_table(db, fit=None):
    """Delay table (the content of delays.json) of the chip database DB (directory holding timing/timinglib.json).
    FIT = (design.pnl, design.sdf) adds the weighted fanout fit and the estimateDelay fit (see the module doc)."""
    lib = T.load(db)
    out = {"corner": "TD 5.0.3 TimingLib, 1.10 V / 85 C, TT; slow = TimingLib max, fast = min (= max x base derate)",
           "units": "ps", "source": "timing/timinglib.json of the chip database"}

    weights = collections.Counter()
    est = None
    if fit:
        from . import validate as V
        import numpy as np
        loc, nets = V.read_pnl(fit[0])
        ctype, port, iop, chk = V.read_sdf(fit[1])
        pts = []
        for r in V.sinks(lib, loc, nets, port):
            if r["sdf"] is None:
                continue
            hops = [(c, fo) for _, _, fo, c in r["hops"] if c]
            if any(c in lib["gclk"] for c, _ in hops):
                continue
            for c, fo in hops:
                weights[(c, min(fo, 16))] += 1
            m0, m1 = V.WR.match(r["hops"][0][0]), V.WR.match(r["sink"])
            if m0 and m1 and hops:
                pts.append((abs(int(m0.group(1)) - int(m1.group(1))), abs(int(m0.group(2)) - int(m1.group(2))),
                            r["sdf"][2]))
        A = np.array([[1, dx, dy] for dx, dy, _ in pts], float)
        y = np.array([v for _, _, v in pts], float)
        x = np.linalg.lstsq(A, y, rcond=None)[0]
        e = A @ x - y
        est = {"model": "delay = base + per_dx * |dx| + per_dy * |dy| (driver tile to sink tile, SDF PORT max, ps)",
               "base": round(float(x[0]), 1), "per_dx": round(float(x[1]), 2), "per_dy": round(float(x[2]), 2),
               "fit_rms": round(float(np.sqrt((e ** 2).mean())), 1), "points": len(pts), "design": fit[0]}
        tot = sum(v for (c, fo), v in weights.items())
        fod = collections.Counter()
        for (c, fo), v in weights.items():
            fod[fo] += v
        out["hop_fanout_share"] = {str(k): round(v / tot, 4) for k, v in sorted(fod.items())}

    # ---- routing classes
    classes = sorted(lib["wire"])
    kinds = sorted(set(src_kind(c) for c in classes))
    try:
        import numpy as np
        ci = {c: i for i, c in enumerate(classes)}
        ki = {k: len(classes) + i for i, k in enumerate(kinds)}
        rows, b, w = [], [], []
        for c in classes:
            for fo in range(1, 17):
                r = np.zeros(len(classes) + len(kinds))
                r[ci[c]] = 1
                r[ki[src_kind(c)]] = fo
                rows.append(r)
                b.append(mm(T.wire_delay(lib, c, fo))[1])
                w.append(weights[(c, fo)] + (0.01 if weights else (1.0 if fo in (1, 2, 4, 8, 12) else 0.0)))
        Am = np.array(rows) * np.sqrt(w)[:, None]
        sol = np.linalg.lstsq(Am, np.array(b) * np.sqrt(w), rcond=None)[0]
        lin_int = {c: float(sol[ci[c]]) for c in classes}
        lin_slope = {k: float(sol[ki[k]]) for k in kinds}
    except ImportError:
        lin_int, lin_slope = {}, {}
    pc = {}
    for c in classes:
        e = lib["wire"][c]
        pc[c] = {"fanout": e["fanout"],
                 "delay_max": [max(r[1], r[3]) for r in e["table"]],
                 "delay_min": [min(r[0], r[2]) for r in e["table"]],
                 "rise_max": [r[1] for r in e["table"]], "fall_max": [r[3] for r in e["table"]],
                 "default_max": max(e["table"][0][1], e["table"][0][3]),
                 "default_min": min(e["table"][0][0], e["table"][0][2])}
        if lin_int:
            pc[c]["int_delay"] = round(lin_int[c], 1)
        if weights:
            pc[c]["uses"] = sum(v for (cc, fo), v in weights.items() if cc == c)
    out["pip_classes"] = pc
    out["src_slope_ps_per_fanout"] = {k: round(v, 2) for k, v in lin_slope.items()}
    out["zero_delay_hops"] = [
        "any wire -> cell/block pin (slice<k>_*, emb*, dsp*, pad*, pll*, config*): the pin wire of the bel",
        "cell/block output pin -> f/q/fx wire",
        "ce<n> -> ce_s<n>, gnd -> anything (constant nets have no PORT in TD)",
        "gclk<n> -> clk<n> (routing-tile clock mux), clk<n> -> pibclk<n> (fabric -> premux)",
        "pad clock wires inck/gclkio*/gckio*_n -> gckio<n>",
        "isb (a..mi) -> fx route-through (isb -> f is isb_f 275, isb -> q is isb_q 220)",
        "carry fco -> fci (direct, no routing; 525 ps only in TD's read_pnl flow placeholder)",
    ]
    out["fixed_hops"] = {"clk_s<n> <- clk<m> (FIXED pip)": "clk_sclk", "ce_s<n> <- ce<n> (FIXED pip)": "0"}
    out["md_rule"] = {
        "macro_cols": list(T.MACRO_COLS),
        "rule": "pip in routing tile x whose source is an E/W span tap (MID or END) with BEG at bx: east-going: "
                "exists c in macro_cols with bx <= c < x; west-going: x <= c < bx. Then class '<a>_<b>_md'.",
        "column_patterns": {}}
    pats = {}
    taps = [d + l + k for d in "ew" for l in "126" for k in ("mid", "end") if not (l == "1" and k == "mid")]
    for x in range(T.MAXX + 1):
        pats[str(x)] = [t for t in taps if T.is_md_tile(x, 10, t + "0")]
    out["md_rule"]["column_patterns"] = pats
    # ---- clock tree
    out["clock_tree"] = {k: {"min": mm(v["value"])[0], "max": mm(v["value"])[1], "rise_max": v["value"][1],
                             "rise_min": v["value"][0]} for k, v in lib["gclk"].items()}
    # ---- cells
    def arc(n):
        return list(T.cell_arc(lib, n))
    C = {}
    C["LUT4_MSLICE"] = {"I%d" % i: arc("lutdelay:mslice_lut4:mslice_lut4:%s:f" % p) for i, p in enumerate("abcd")}
    C["LUT4_LSLICE"] = {"I%d" % i: arc("lutdelay:lslice_lut5:lslice_lut5:%s:f" % p) for i, p in enumerate("abcd")}
    C["LUT4_LSLICE"]["note"] = ("TD uses the lslice_lut5 arcs for every LSLICE logic LUT (SDF a->f 395:424 etc.); "
                               "lslice_lut4f/lut4g arcs exist in the lib but do not appear in the SDF")
    C["LUT5_LSLICE_e"] = arc("lutdelay:lslice_lut5:lslice_lut5:e:f")
    C["FFD_pip"] = {"f->ffd (REG_SD F, dmux f:d)": arc("lutdelay:dmux:dmux:f:d"),
                    "mi->ffd (REG_SD MI, dmux mi:d)": arc("lutdelay:dmux:dmux:mi:d"),
                    "fx->ffd (dmux fx:d)": arc("lutdelay:dmux:dmux:fx:d")}
    C["DFF"] = {"clk2q": arc("sliceseq:tarc_input2q:slice_dff:clk:q"),
                "setup_d": arc("sliceseq:tarc_setup:slice_dff:d:clk"), "hold_d": arc("sliceseq:tarc_hold:slice_dff:d:clk"),
                "setup_ce_core": arc("sliceseq:tarc_setup:slice_dff:ce:clk"), "hold_ce_core": arc("sliceseq:tarc_hold:slice_dff:ce:clk"),
                "setup_sr": arc("sliceseq:tarc_setup:slice_dff:sr:clk"), "hold_sr": arc("sliceseq:tarc_hold:slice_dff:sr:clk"),
                "sr2q_async": arc("sliceseq:tarc_input2q:slice_dff:sr:q"),
                "recovery_sr": arc("sliceseq:tarc_recovery:slice_dff:sr:clk"), "removal_sr": arc("sliceseq:tarc_remove:slice_dff:sr:clk"),
                "cfgmux_ce_buf": arc("cfgmux:pfb_ce:cfgmux_ce:isb:ce:buf"), "cfgmux_ce_inv": arc("cfgmux:pfb_ce:cfgmux_ce:isb:ce:inv"),
                "cfgmux_sr_buf": arc("cfgmux:pfb_sr:cfgmux_sr:isb:sr:buf"), "cfgmux_sr_inv": arc("cfgmux:pfb_sr:cfgmux_sr:isb:sr:inv"),
                "cfgmux_clk_buf": arc("cfgmux:pfb_clk:cfgmux_clk:isb:clk:buf"), "cfgmux_clk_inv": arc("cfgmux:pfb_clk:cfgmux_clk:isb:clk:inv")}
    D = C["DFF"]
    C["DFF_sdf_checks"] = {
        "note": "pin-level checks as TD writes them into the SDF (verified on TD designs): what the nextpnr "
                "DFF cell should carry; setup = mux max + core setup max, hold = core hold max - mux min",
        "D (after the ffd pip): setup / hold": [D["setup_d"][1], D["hold_d"][1]],
        "CE (CEMUX buf)": [D["cfgmux_ce_buf"][1] + D["setup_d"][1], D["hold_d"][1] - D["cfgmux_ce_buf"][0]],
        "CE (CEMUX INV)": [D["cfgmux_ce_inv"][1] + D["setup_d"][1], D["hold_d"][1] - D["cfgmux_ce_inv"][0]],
        "SR sync (SRMUX buf)": [D["cfgmux_sr_buf"][1] + D["setup_sr"][1], D["hold_sr"][1] - D["cfgmux_sr_buf"][0]],
        "SR sync (SRMUX INV)": [D["cfgmux_sr_inv"][1] + D["setup_sr"][1], D["hold_sr"][1] - D["cfgmux_sr_inv"][0]],
        "clk -> q [min, max]": D["clk2q"]}
    C["carry_mslice"] = {k.split(":", 2)[2]: arc(k) for k in lib["cells"] if k.startswith("lutdelay:mslice_") and "adder" in k}
    C["carry_lslice"] = {k.split(":", 2)[2]: arc(k) for k in lib["cells"] if k.startswith("lutdelay:lslice_") and "adder" in k}
    C["fxmux"] = {k.split(":", 2)[2]: arc(k) for k in lib["cells"] if "f5mux" in k or "f6mux" in k or "f7mux" in k}
    C["distram"] = {k.split(":", 1)[1]: arc(k) for k in lib["cells"] if k.startswith("slicedisram:")}
    C["blocks_sdf"] = {
        "note": "constant IOPATH / checks seen in TD's SDF of designs (validate.py prints them per design)",
        "BRAM9K clk->do (no outreg)": [3245, 3245], "BRAM9K setup/hold (addr, di, we, cs, ce)": [250, 200],
        "BRAM32K clk->do (no outreg)": [3970, 3970], "BRAM32K setup/hold": [991, 0],
        # REGMODE_A/B = OUTREG: the port's own output register (TD timing library timinglib.json emb32kseq
        # tarc_clk2qb_REGMODE_B_OUTREG clkb -> dob 590 ps, port A the same; TD oracle t_bram32k_oreg SDF clkb -> dob 590)
        "BRAM32K clk->do (outreg)": [590, 590],
        "FIFO clkr->dob": [3960, 3960], "FIFO flags": [650, 650], "FIFO setup/hold": [250, 200],
        "MULT18 clk->p (outreg)": [791, 933], "MULT18 clk->p (input reg only)": [3291, 3433],
        "MULT18 a/b->p (comb)": [3563, 3563], "MULT18 setup/hold a/b": [100, 100],
        "PAD ipad->di": [1596, 1831], "PAD do->opad (two values seen: IO standard / drive)": [[4491, 4724], [3238, 3419]],
        "PAD ipclk->diq (IOL input reg)": [463, 567], "PAD osclk->opad (IOL output reg)": [3216, 3379],
        "PAD setup/hold ipad->ipclk": [1054, -969]}
    C["lib_groups"] = sorted(set(k.split(":")[0] for k in lib["cells"]))
    out["cells"] = C
    if est:
        out["estimate_delay"] = est
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("db", help="chip database directory (timing/timinglib.json)")
    ap.add_argument("--fit", nargs=2, default=None)
    ap.add_argument("-o", "--out", required=True)
    a = ap.parse_args()
    out = delay_table(a.db, a.fit)
    json.dump(out, open(a.out, "w"), indent=1)
    est = out.get("estimate_delay")
    print("wrote %s: %d pip classes, %d clock-tree hops%s" % (a.out, len(out["pip_classes"]), len(out["clock_tree"]),
          "; estimate %s" % est if est else ""))
    if out["src_slope_ps_per_fanout"]:
        print("src slopes (ps per used downhill pip):", out["src_slope_ps_per_fanout"])


if __name__ == "__main__":
    main()
