#!/usr/bin/env python3
"""EG4X20 delay model recovered from TD 5.0.3's TimingLib (the TimingLib of the chip database, timing/timinglib.json).

Importable API (wire names are the routing-tile wire names of our chip database / bit db, lower case:
`f3`, `q5`, `fx2`, `local4`, `a0..mi7`, `ce1`, `sr0`, `clk0`, `clk_s2`, `gclk7`, `n2beg3`, `w6end1`, ...):

    lib = load(db_dir)                              # DB_DIR/timing/timinglib.json (docs/db-format.md)
    k = wire_kind("w2end4")                         # -> "x2"
    c = pip_class("w2end4", "s1beg1", md=True)      # -> "x2_x1_md" (None: no delay / not a routing hop)
    md = is_md_tile(16, 42, "w2end4")               # pip in tile x16: does the source span cross a macro column?
    d = wire_delay(lib, "x2_x1_md", fanout=3)       # -> (rise_min, rise_max, fall_min, fall_max) in ps

TD's routing delay of one sink = sum over the route's hops from the driver pin to the sink pin of
wiredelay[pip_class](fanout of the hop's SOURCE node = number of used pips leaving it), with
  - fanout looked up as a step function: first breakpoint >= fanout (2, 4, 8, 12; clock tables 4, 8, 16, 24),
    clamped to the last one (no extrapolation);
  - rise and fall summed separately; the SDF PORT value is (min(sum rise_min, sum fall_min) :
    max(sum rise_max, sum fall_max)) -- min/max per path, not per hop;
  - `_md` classes for horizontal spans (E/W) whose segment from the BEG tile to the pip tile crosses the
    boundary on the east side of a macro column (EMB/DSP columns x = 8, 16, 24, 32): east-going
    exists c in [beg_x, pip_x), west-going exists c in [pip_x, beg_x), c in MACRO_COLS. N/S spans never.
  - the MID or END tap used makes no difference (only via md);
  - pin hops (wire -> slice/block pin, block pin -> f/q wire, ce -> ce_s) are 0; LUT route-throughs
    isb -> f / isb -> q are wiredelay isb_f (275) / isb_q (220), isb -> fx is 0; the sink pin's mux
    (`cfgmux` for ce/sr/clk, `dmux` for the FF D input) belongs to the cell (setup or IOPATH).
  - global clock tree: `gclk:<a>_<b>` hops (one value, no fanout), routing-tile `gclk -> clk` 0,
    `clk -> clk_s` = wiredelay clk_sclk, pad-side clock wires up to gckio<n> 0, PLL output pin 0.
Validated exact (0 ps) against TD's SDF on every modelled sink of full TD-routed designs.
"""
import json
import os
import re

DB_DIR = None   # chip database directory of the default library, set by use_db()
MACRO_COLS = (8, 16, 24, 32)           # all-pib columns with EMB/DSP (tilegrid.json); md boundary = c | c+1
MAXX, MAXY = 40, 71
SPAN_RE = re.compile(r"^([nesw])([126])(beg|mid|end)(\d+)$")
SPAN_DIST = {"1": {"end": 1}, "2": {"mid": 1, "end": 2}, "6": {"mid": 3, "end": 6}}
ISB = ("a", "b", "c", "d", "e", "mi", "ce", "sr")
# chip-wide clock wires (PNL / netlist.py names, digits stripped) -> TimingLib gclk token
CLOCK_KIND = {"pllclk": "pllclk", "hpmxl": "hpmx", "hpmxr": "hpmx", "vpmxt": "vpmx", "vpmxb": "vpmx",
              "vtk": "vtk", "hpspx": "hpspx", "hspxl": "hspx", "hspxr": "hspx", "vpbxt": "vpbx",
              "vpbxb": "vpbx", "pibclk": "pibclk", "csbi": "csbi", "csbo": "csbo", "gckio": "gckio", "clkdiv": "clkdiv",
              "dpclkio": "dpclkio",
              # names of the clock-tile pip groups (routing.py) not seen in the validated designs (unverified)
              "csbin": "csbi", "pibclkb": "pibclk", "pibclkt": "pibclk", "ioclkdiv": "clkdiv",
              "piopll_": "pllio", "refclk": "refclk"}
# pad-side clock wires up to the premux input gckio<n> (pad inck_1 -> gclkio{l,r,t,b}_n -> gckio{l,r,t,b}_n
# -> gckio<n>): 0 in TD, the pad's ipad->di IOPATH covers the input buffer
for _p in ("inck_", "gclkiol_", "gclkior_", "gclkiot_", "gclkiob_", "gckiol_", "gckior_", "gckiot_", "gckiob_"):
    CLOCK_KIND[_p] = "padclk"


def use_db(db_dir):
    """Chip database directory (python -m prjeagle.importer) whose timing library load() reads by default."""
    global DB_DIR, _LIB
    DB_DIR, _LIB = db_dir, None


def load(path=None):
    """The TimingLib: `path` is a chip database directory or a timinglib.json file (default: the use_db() one)."""
    path = path or DB_DIR
    if path is None:
        raise SystemExit("timing: no chip database (call use_db(DB_DIR) or pass a path)")
    if os.path.isdir(path):
        path = os.path.join(path, "timing", "timinglib.json")
    return json.load(open(path))


def wire_kind(w):
    """TD wire class token of a routing-tile wire name (no coordinates)."""
    w = w.lower()
    m = SPAN_RE.match(w)
    if m:
        return "x" + m.group(2)
    b = re.sub(r"\d+$", "", w)
    if b == "local":
        return "x0"
    if b == "fx":                                   # fx0..3 = MSLICE 0/1, fx4..7 = LSLICE 2/3
        return "mfx" if int(w[2:]) < 4 else "lfx"
    if b in ("f", "q", "gclk"):
        return b
    if b in ISB:
        return "isb"
    if b == "clk":
        return "clk"
    if b == "clk_s":
        return "sclk"
    if b == "ce_s":
        return "ce_s"
    if b == "gnd":
        return "gnd"
    nb = re.sub(r"\d+", "", w)
    if nb in CLOCK_KIND:
        return CLOCK_KIND[nb]
    return "PIN"                                    # slice<k>_a0, emb0_doa3, dsp1_p4, pad2_di, pll3_clkc0 ...


def pip_class(src, dst, md=False, lib=None):
    """TimingLib class of a pip src->dst, or None for a zero-delay hop. md: see is_md_tile."""
    a, b = wire_kind(src), wire_kind(dst)
    if a in ("PIN", "gnd", "padclk") or b in ("PIN", "ce_s", "padclk"):
        return None
    if (a == "gclk" and b == "clk") or (a == "clk" and b == "pibclk"):
        return None                                 # spine -> routing-tile clock mux, fabric -> premux input: 0 in TD
    if a == "isb" and b in ("mfx", "lfx"):
        return None                                 # route-through to fx: 0 in TD (5 sinks); isb->f 275, isb->q 220
    if b == "sclk":
        return "clk_sclk"
    if a == "pllio" and b == "refclk":
        return "pll:pllio_refclk"
    if a in ("pllclk", "hpmx", "vpmx", "vtk", "hpspx", "hspx", "vpbx", "pibclk", "csbi", "csbo", "gckio",
             "clkdiv", "dpclkio"):
        c = "gclk:%s_%s" % (a, b)
        if lib is None or c in lib["gclk"]:
            return c
        return None
    c = "%s_%s" % (a, b)
    if md:
        c += "_md"
    return c


def span_beg(x, y, tap):
    """(x, y, dir) of the BEG of the span whose MID/END tap `tap` is seen at (x, y); edge mirroring as in
    netlist.span_source."""
    m = SPAN_RE.match(tap.lower())
    d, ln, kind = m.group(1), m.group(2), m.group(3)
    if kind == "beg":
        return x, y, d
    dist = SPAN_DIST[ln][kind]
    vx, vy = {"n": (0, 1), "s": (0, -1), "e": (1, 0), "w": (-1, 0)}[d]
    bx, by = x - vx * dist, y - vy * dist
    opp = {"n": "s", "s": "n", "e": "w", "w": "e"}
    if bx < 0:
        bx, d = -bx - 1, opp[d]
    elif bx > MAXX:
        bx, d = 2 * MAXX + 1 - bx, opp[d]
    if by < 0:
        by, d = -by - 1, opp[d]
    elif by > MAXY:
        by, d = 2 * MAXY + 1 - by, opp[d]
    return bx, by, d


def is_md(pip_x, beg_x, direction):
    if direction == "e":
        lo, hi = beg_x, pip_x
    elif direction == "w":
        lo, hi = pip_x, beg_x
    else:
        return False
    return any(lo <= c < hi for c in MACRO_COLS)


def is_md_tile(x, y, src):
    """md flag of a pip located in routing tile (x, y) whose source is span tap `src` of that tile."""
    m = SPAN_RE.match(src.lower())
    if not m or m.group(1) in "ns" or m.group(3) == "beg":
        return False
    bx, by, d = span_beg(x, y, src)
    # after mirroring the wire enters the tile from the other side; the crossing test is done on the
    # straight part between BEG and the tap (no macro column is within 6 of the chip edge)
    return is_md(x, bx, m.group(1))


def wire_delay(lib, cls, fanout=1):
    """(rise_min, rise_max, fall_min, fall_max) ps of one hop of class `cls` with `fanout` used pips
    leaving its source node."""
    if cls is None:
        return (0, 0, 0, 0)
    if cls in lib["gclk"]:                          # gclk:* / pll:* clock-tree hops
        return tuple(lib["gclk"][cls]["value"])
    e = lib["wire"][cls]
    for bp, row in zip(e["fanout"], e["table"]):
        if fanout <= bp:
            return tuple(row)
    return tuple(e["table"][-1])


def path_delay(hops):
    """hops: list of (rise_min, rise_max, fall_min, fall_max) -> SDF triple (min, typ, max) as TD writes
    it (typ = max)."""
    rmin = sum(h[0] for h in hops)
    rmax = sum(h[1] for h in hops)
    fmin = sum(h[2] for h in hops)
    fmax = sum(h[3] for h in hops)
    return min(rmin, fmin), max(rmax, fmax), max(rmax, fmax)


def cell_arc(lib, name):
    """TimingLib cell arc -> (min, max) as in the SDF IOPATH/TIMINGCHECK (min over rise/fall min,
    max over rise/fall max)."""
    v = lib["cells"][name]["value"]
    return min(v[0], v[2]), max(v[1], v[3])


def srmode_fill(tab):
    """IOPATH table (type\\tsignature\\tin\\tout -> value): a SLICE signature with SRMODE=SYNC takes the
    arcs of the same signature without it (SRMODE switches only the FF reset, no LUT/carry path; sr has no
    IOPATH). The SYNC keys were learned from fewer stock cells (12/12 pairs a subset, 0 value differences):
    e.g. MSLICE MODE=RIPPLE;SRMODE=SYNC lacked a[0]->f[0]/f[1] and a known signature's arc set counts as
    exact (uarch td_cell_arc) -> untimed arcs. A value disagreement is refused."""
    by = {}
    for k in tab:
        f = k.split("\t")
        if len(f) == 4 and f[0] in ("MSLICE", "LSLICE"):
            by.setdefault((f[0], f[1]), []).append((f[2], f[3]))
    res, added = dict(tab), 0
    for (ty, sig), _ in by.items():
        kv = sig.split(";")
        if "SRMODE=SYNC" not in kv:
            continue
        base = ";".join(x for x in kv if x != "SRMODE=SYNC")
        for i, o in by.get((ty, base), []):
            if i == "sr":
                continue
            bk, sk = "\t".join((ty, base, i, o)), "\t".join((ty, sig, i, o))
            if sk not in tab:
                res[sk] = tab[bk]
                added += 1
            elif tab[sk] != tab[bk]:
                raise SystemExit("srmode_fill: %r %r vs base %r" % (sk, tab[sk], tab[bk]))
    return res, added


# ---------------------------------------------------------------------------------------------- nextpnr side
_LIB = None


def load_delays(path):
    """The delay table written by delaymodel.py (delays.json)."""
    return json.load(open(path))


def chipdb_pip_class(src, dst, x=None, y=None):
    """Pip timing-class name for the chip database. src/dst: routing-tile wire names as in the nextpnr chip database generator
    (clock-tile wires without the '<td tile>.' prefix). x, y: the routing tile of the pip -- needed for the
    `_md` split (None: never md). Returns a key of chipdb_pip_classes()."""
    s, d = src.lower(), dst.lower()
    if re.match(r"^hsp\d+[bt]?$", s) and re.match(r"^vpbx\d+[bt]$", d):
        # chip database spine-tile pip hsp<n> -> vpbx<n>{b,t}; vpbx is joined with the column's gclk<n> wires.
        # Off-centre columns: carries TD's hspx_vpbx + vpbx_gclk. Centre column x=16 (source hsp<n>{b,t},
        # joined with the centre mux's vpbx, whose hspx -> vpbx pip already has gclk:hspx_vpbx): vpbx_gclk only.
        # Iospine columns (0 / 40): the chip database generator splits the pip (SPINE_IO hspx_vpbx + SPINE_G vpbx_gclk, HOLD-IOL).
        return "SPINE_C" if s[-1] in "bt" else "SPINE"
    if d.startswith("ffd"):
        return "FFD_MI" if s.startswith("mi") else ("FFD_FX" if s.startswith("fx") else "FFD_F")
    md = x is not None and is_md_tile(x, y, s)
    global _LIB
    if _LIB is None:
        _LIB = load()
    c = pip_class(s, d, md, _LIB)
    return c if c is not None else "ZERO"


def chipdb_pip_classes(nx=None, mode="fixed"):
    """{class: (fast_min, slow_max, int_delay_for_linear)} for every name chipdb_pip_class can return.
    mode "fixed": the fanout <= 2 bucket; "linear": int_delay (add the fanout term via node res / pip in_cap,
    README.md)."""
    nx = nx or load_delays()
    out = {"ZERO": (0, 0), "FFD_F": tuple(nx["cells"]["FFD_pip"]["f->ffd (REG_SD F, dmux f:d)"]),
           "FFD_MI": tuple(nx["cells"]["FFD_pip"]["mi->ffd (REG_SD MI, dmux mi:d)"]),
           "FFD_FX": tuple(nx["cells"]["FFD_pip"]["fx->ffd (dmux fx:d)"])}
    for c, e in nx["pip_classes"].items():
        out[c] = (e["default_min"], e["default_max"] if mode == "fixed" else max(0, int(round(e["int_delay"]))))
    for c, e in nx["clock_tree"].items():
        out[c] = (e["min"], e["max"])
    a, b = nx["clock_tree"]["gclk:hspx_vpbx"], nx["clock_tree"]["gclk:vpbx_gclk"]
    out["SPINE"] = (a["min"] + b["min"], a["max"] + b["max"])
    out["SPINE_C"] = (b["min"], b["max"])
    return out


MD_TAPS = ("e1end", "e2mid", "e2end", "e6mid", "e6end", "w1end", "w2mid", "w2end", "w6mid", "w6end")


def md_column_key(x):
    """Short key of the md pattern of routing-tile column x ('' = no md pip in this column). Routing tiles
    with equal (base tile type, key) have identical pip timing classes; 12 patterns over x = 0..40."""
    taps = [t for t in MD_TAPS if is_md_tile(x, 10, t + "0")]
    return "" if not taps else "MD_" + "_".join(taps)
