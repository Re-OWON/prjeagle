#!/usr/bin/env python3
"""Unpack an EG4X20 bitstream into per-tile settings.

Every config bit in the database is a boolean expression over "terms" of the design:
  ARCVAL(dst,src)        routing arc used
  PROPERTY(site.prop,v)  property prop of site has value v
  MEMORY(site,name,i)    bit i of a memory value (LUT init, delay, ...)
  SELECTOR(site,name,i)  bit i of a numeric setting (divider, phase, ...)
  COMP(site) / WIRE(w) / PORTS(site.pin,x)   site used / wire used / pin used
TD computes bit = expr(terms). We invert that per tile instance (algorithm: unpack_ref.py).

Entry point. The decode runs in unpack_fast.py (cached db tables, compiled expressions, -j workers;
byte-identical output,); --reference runs the original pure-Python
implementation unpack_ref.py (for identity checks).

Usage:
  unpack.py DB frames.bin [--bram DIR/bram] [--out DIR] [--tiles plb,pib] [--limit N] [-j N] [--cache-dir DIR] [--reference]
  unpack.py --selftest DB     shared-bit (soft) regression, two tiles only (light, runs on the desktop)
Writes DIR/tiles.txt (one block per used tile), DIR/settings.csv and DIR/decoded.json.
"""
import os
import sys

# the reference API stays importable from here (pack.py's encode_ref uses TileType / eval_rpn; pll_bits)
from .unpack_ref import (TERM_RE, TileType, decode_tile, disambiguate, eval_rpn, group_of,  # noqa: E402,F401
                            joint_search, local_search, mem_value, never_set, parse_term, pll_bits,
                            soft_claimants, summarize, tile_bit_positions)


def compile_type(typ, ent):
    """The codec entry of one tile type for encoders: a TileType whose bit expressions are compiled
    (tt.fall(set_of_terms) -> the value of every entry, identity-checked against eval_rpn by eg4_unpack_fast)."""
    from . import unpack_fast
    tt = TileType(typ, ent)
    unpack_fast._compile(tt)
    return tt


# EG4-PACK-2BITS regression: gclk_premux MC1_GCLK_CE_7 shares its frame bit with a constant-FALSE pib entry
# (MC1_UNUSED_2). Terms = the decode of tile gclk_premux_x19y71 in a stock bitstream (frame 518 bit 3 was missing in the round
# trip); x19y0 = the same settings on the bottom twin (frame 518
# bit 3853; VPMX7B is the bottom wire of VPMX7T).
SELFTEST_TILES = {
    "gclk_premux_x19y71": ["ARCVAL(GCKIOT_0,GCLKIOT_4)", "ARCVAL(VPMX2T,PLL1CLK1)", "ARCVAL(VPMX7T,PLL1CLK0)",
                           "PROPERTY(PREMUX.CEMUX2,1)", "PROPERTY(PREMUX.CEMUX7,1)"],
    "gclk_premux_x19y0": ["ARCVAL(VPMX7B,PLL1CLK0)", "PROPERTY(PREMUX.CEMUX7,1)"],
}
SELFTEST_POS = {(518, 3), (518, 3853)}


def selftest(dbdir):
    """Encode SELFTEST_TILES (pack.encode), decode each tile with the production soft set
    (soft_claimants) and the fast decoder, re-encode: the frame bits must be identical. Also checks that the
    previous rule (every set shared bit soft) loses the two bits, so the test exercises the defect."""
    from . import chipdb
    from . import pack
    from . import unpack_fast as fast
    db = chipdb.Database(dbdir)
    lay = chipdb.DEFAULT_LAYOUT
    pos = tile_bit_positions(db, lay)
    claims = {}
    for name, lst in pos.items():
        for i, f, b in lst:
            claims.setdefault((f, b), []).append((name, i))
    softable = soft_claimants(db, claims)
    fails = []
    # rule: a shared position with exactly one settable claimant makes that claimant hard, the FALSE ones soft
    n1 = 0
    for p, c in claims.items():
        if len(c) < 2:
            continue
        live = [(m, j) for m, j in c if not never_set(db.bits[db.tiles[m]["type"]][j])]
        for m, j in c:
            want = any(x != (m, j) for x in live)
            if ((m, j, p) in softable) != want:
                fails.append("soft rule at %s: %s entry %d" % (p, m, j))
        n1 += len(live) == 1
    ref_bits, _ = pack.encode(db, {n: {"terms": t} for n, t in SELFTEST_TILES.items()})
    if not SELFTEST_POS <= ref_bits:
        fails.append("encode misses %s" % sorted(SELFTEST_POS - ref_bits))
    for rule in ("new", "old"):
        dec = {}
        for name in SELFTEST_TILES:
            t = db.tiles[name]
            ent = db.bits[t["type"]]
            tt = TileType(t["type"], ent)
            fast._prep_type(tt)
            bits = [0] * len(ent)
            soft = set()
            for i, f, b in pos[name]:
                bits[i] = int((f, b) in ref_bits)
                shared = len(claims[(f, b)]) > 1
                if bits[i] and ((name, i, (f, b)) in softable if rule == "new" else shared):
                    soft.add(i)
            true, bad, _ = fast.decode_tile(tt, bits, frozenset(soft))
            dec[name] = {"terms": sorted(true)}
        out, _ = pack.encode(db, dec)
        lost = sorted(SELFTEST_POS - out)
        print("%s soft rule: re-encoded %d bits, reference %d, extra %d, missing %d %s"
              % (rule, len(out), len(ref_bits), len(out - ref_bits), len(ref_bits - out), lost))
        if rule == "new" and out != ref_bits:
            fails.append("round trip differs")
        if rule == "old" and not lost:
            fails.append("old rule keeps %s: the test no longer exercises the defect" % sorted(SELFTEST_POS))
    print("shared positions with one settable claimant: %d" % n1)
    # EG4-RPN-PAREN: the vendor-malformed lone '(' entries (no terms; emb_32k F_ESCLKINV_EMB0/1 in every emb_32k tile)
    # evaluate False (constant) in eval_rpn, count as never set, share no position, and the fast decoder compiles them
    # identically to eval_rpn.
    paren = [(m, j) for m, t in db.tiles.items() for j, e in enumerate(db.bits.get(t["type"], ())) if e["rpn"] == ["("]
             and not e["pll_info"]]
    names = sorted({db.bits[db.tiles[m]["type"]][j]["name"] for m, j in paren})
    types = sorted({db.tiles[m]["type"] for m, j in paren})
    n32 = sum(1 for t in db.tiles.values() if t["type"] == "emb_32k")
    print("lone '(' frame-bit entries: %d in %s, names %s" % (len(paren), types, names))
    if names != ["F_ESCLKINV_EMB0", "F_ESCLKINV_EMB1"] or types != ["emb_32k"] or len(paren) != 2 * n32:
        fails.append("lone '(' entry set changed: %s %s %d" % (names, types, len(paren)))
    for m, j in paren:
        e = db.bits[db.tiles[m]["type"]][j]
        if not never_set(e) or eval_rpn(e["rpn"], {}) is not False:
            fails.append("lone '(' entry %s %d is not never_set / not False" % (m, j))
        if e["data"]:
            fails.append("lone '(' entry %s %d has terms" % (m, j))
        if any(len(claims[(f, b)]) > 1 for i, f, b in pos[m] if i == j):
            fails.append("lone '(' entry %s %d shares its position" % (m, j))
    if types:
        ent = db.bits["emb_32k"]
        tt = TileType("emb_32k", ent)
        fast._prep_type(tt)
        fast._compile(tt)
        for k in (605, 845):
            if tt.fall({"PROPERTY(EMB0.ESCLK,INV)", "PROPERTY(EMB1.ESCLK,INV)"})[k] or tt.fall(set())[k]:
                fails.append("fast decoder: lone '(' entry %d is not False" % k)
    # EG4-PLL-PAREN: the 5 pll_matrix MC1_TRIMC<n>_BYPASS_N entries (vendor rpn A B + C ( + = infix A+B+(C) lose the
    # unbalanced '(' at load and are A or B or C in both decoders; no db rpn keeps a '(' besides the lone ones.
    import itertools
    stray = [(t, j) for t, ent in db.bits.items() for j, e in enumerate(ent)
             if (e["rpn"] != ["("] and ("(" in e["rpn"] or ")" in e["rpn"]))]
    if stray:
        fails.append("rpn tokens '(' / ')' left after load: %s" % stray[:5])
    trim = [(j, e) for j, e in enumerate(db.bits["pll_matrix"]) if e["name"].startswith("MC1_TRIMC")
            and e["name"].endswith("_BYPASS_N")]
    print("pll_matrix TRIMC*_BYPASS_N entries: %d %s" % (len(trim), [e["name"] for _, e in trim]))
    if sorted(e["name"] for _, e in trim) != ["MC1_TRIMC%d_BYPASS_N" % n for n in range(5)]:
        fails.append("pll_matrix TRIMC*_BYPASS_N entry set changed")
    ptt = TileType("pll_matrix", db.bits["pll_matrix"])
    fast._prep_type(ptt)
    fast._compile(ptt)
    for j, e in trim:
        if e["rpn"] != ["A", "B", "+", "C", "+"]:
            fails.append("%s rpn %s, expected A B + C +" % (e["name"], e["rpn"]))
        terms = [e["data"][k] for k in "ABC"]
        for combo in itertools.product((False, True), repeat=3):
            on = {t for t, c in zip(terms, combo) if c}
            want = any(combo)
            r = eval_rpn(ptt.rpn[j], {t: True for t in on})
            f = ptt.fall(on)[j]
            if r is not want or f is not want:
                fails.append("%s %s: ref %s fast %s, expected A or B or C = %s" % (e["name"], combo, r, f, want))
    # normalize_rpn: '(' dropped when the rest is well formed, lone '(' kept, everything else malformed is rejected
    ok = chipdb.normalize_rpn({"rpn": ["A", "B", "+", "C", "(", "+"], "data": {"A": "x"}})
    if ok != ["A", "B", "+", "C", "+"]:
        fails.append("normalize_rpn did not drop the '(': %s" % ok)
    if chipdb.normalize_rpn({"rpn": ["("], "data": {}}) != ["("]:
        fails.append("normalize_rpn changed the lone '('")
    for bad in (["(", "("], ["A", ")", "+"], ["A", "B"], ["+"], ["A", "+"], [], ["A", "(", "B", ")", "+"],
                ["A", "("], ["(", "A"], ["A", "(", "+"], ["A", "B", "+", "(", "+"], ["A", "B", "+", "C", "(", "+", "("]):
        try:
            chipdb.normalize_rpn({"rpn": list(bad), "data": {"A": "x"}}, "selftest entry")
            fails.append("normalize_rpn accepted %s" % bad)
        except ValueError as ex:
            if "selftest entry" not in str(ex):
                fails.append("normalize_rpn error without the entry name: %s" % ex)
    for bad in (["A", "(", "+"], ["(", "A", "+"]):
        try:
            eval_rpn(bad, {"A": True})
            fails.append("eval_rpn accepted '(' in %s" % bad)
        except ValueError:
            pass
    if fast._rpn_src(["A", "(", "+"], []) is not None or fast._rpn_src(["("], []) != "False":
        fails.append("_rpn_src '(' handling")
    for f in fails:
        print("FAIL", f)
    print("selftest %s" % ("FAIL" if fails else "PASS"))
    return 1 if fails else 0


def main():
    if sys.argv[1:2] == ["--selftest"]:
        sys.exit(selftest(sys.argv[2]))
    from . import unpack_fast
    return unpack_fast.main()


if __name__ == "__main__":
    main()
