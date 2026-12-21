#!/usr/bin/env python3
"""Encode decoded EG4 tile settings back into config frames (inverse of unpack.py).

Input: decoded.json from unpack.py (per tile: the true design terms). Every database bit is
computed with its expression from those terms; positions claimed by several tiles get the OR.
PLL settings are written back into the PLL memory blocks.

Usage:
  pack.py DB decoded.json --frames out_frames.bin [--raw raw_bits.json]
              [--bram-template DIR] [--bram-out DIR] [--compare frames.bin [--write-raw raw.json]]
"""
import argparse
import collections
import json
import os
import sys

from . import chipdb  # noqa: E402
from . import unpack  # noqa: E402


def encode(db, decoded):
    """Return (set of (frame, filebit), {pll_tile: [bit per pll_matrix entry]}).
    Bit expressions evaluated with unpack.compile_type's compiled evaluator (tt.fall(T) == [eval_rpn(rpn, val)
    for every entry], the decoder's own identity-checked code) instead of RPN interpretation per entry: same result,
    bitgen encode ~10x faster. EG4_PACK_REF=1: the original interpreter loop (encode_ref)."""
    if os.environ.get("EG4_PACK_REF") == "1":
        return encode_ref(db, decoded)
    import itertools
    lay = chipdb.DEFAULT_LAYOUT
    types = {}
    out = set()
    pll = {}
    for name, d in decoded.items():
        t = db.tiles[name]
        typ = t["type"]
        ent = db.bits[typ]
        tt = types.get(typ)
        if tt is None:
            tt = types[typ] = unpack.compile_type(typ, ent)
            tt.nopll = [not e["pll_info"] for e in ent]
        vals = tt.fall(set(d["terms"]))
        if typ == "pll_matrix":
            pll[name] = [int(v) for v in vals]
            continue
        for e in itertools.compress(ent, [a and b for a, b in zip(vals, tt.nopll)]):
            _, base = db.base_tile(name, t, e)
            out.add((base["start_frame"] + e["frame"], lay.file_bit(base["start_bit"] + e["bit"])))
    return out, pll


def encode_ref(db, decoded):
    """The original encode (RPN interpreter per entry), kept for identity checks (EG4_PACK_REF=1)."""
    lay = chipdb.DEFAULT_LAYOUT
    types = {}
    out = set()
    pll = {}
    for name, d in decoded.items():
        t = db.tiles[name]
        ent = db.bits[t["type"]]
        tt = types.get(t["type"]) or types.setdefault(t["type"], unpack.TileType(t["type"], ent))
        val = {x: True for x in d["terms"]}
        if t["type"] == "pll_matrix":
            pll[name] = [int(unpack.eval_rpn(tt.rpn[i], val)) for i in range(len(ent))]
            continue
        for i, e in enumerate(ent):
            if e["pll_info"] or not unpack.eval_rpn(tt.rpn[i], val):
                continue
            _, base = db.base_tile(name, t, e)
            out.add((base["start_frame"] + e["frame"], lay.file_bit(base["start_bit"] + e["bit"])))
    return out, pll


def frames_bytes(bits):
    fb = chipdb.FRAME_BITS // 8
    buf = bytearray(chipdb.FRAMES * fb)
    for f, b in bits:
        buf[f * fb + b // 8] |= 0x80 >> (b % 8)
    return bytes(buf)


def pll_block(bits, entries, pll_num):
    """Inverse of unpack.pll_bits: 32 identical records of 36 bytes = 32 x 9-bit words.
    Byte 3 of each record holds the PLL number (checked on stock blocks)."""
    rec = bytearray(36)
    rec[3] = pll_num
    s = list("".join(format(b, "08b") for b in rec))
    for e, v in zip(entries, bits):
        s[e["frame"] * 9 + 8 - e["bit"]] = "1" if v else "0"
    rec = bytes(int("".join(s[i:i + 8]), 2) for i in range(0, 288, 8))
    return rec * 32


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db")
    ap.add_argument("decoded")
    ap.add_argument("--frames", required=True)
    ap.add_argument("--compare")
    ap.add_argument("--raw", help="JSON list of [frame, filebit] set bits the database cannot attribute (OR-ed in)")
    ap.add_argument("--write-raw", help="with --compare: save the reference bits that were not reproduced as a raw list")
    ap.add_argument("--bram-template", help="bram/ dir of a dumped bitstream, only to compare PLL blocks")
    ap.add_argument("--bram-out")
    a = ap.parse_args()
    db = chipdb.Database(a.db)
    bits, pll = encode(db, json.load(open(a.decoded)))
    if a.raw:
        bits |= {tuple(x) for x in json.load(open(a.raw))}
    data = frames_bytes(bits)
    open(a.frames, "wb").write(data)
    print("encoded %d set bits" % len(bits))
    if a.compare:
        ref = chipdb.load_frames(a.compare)
        extra, missing = bits - ref, ref - bits
        print("vs %s: identical bits %d, extra %d, missing %d" % (a.compare, len(bits & ref), len(extra), len(missing)))
        if a.write_raw:
            json.dump(sorted(missing), open(a.write_raw, "w"))
        for name, lst in (("extra", extra), ("missing", missing)):
            for p in sorted(lst)[:10]:
                print("   %s frame %d bit %d" % (name, p[0], p[1]))
    if a.bram_out:
        os.makedirs(a.bram_out, exist_ok=True)
        ent = db.bits["pll_matrix"]
        for name, b in pll.items():
            t = db.tiles[name]
            num = [ty for ty in db.at[(t["x"], t["y"])] if ty.startswith("pll") and ty[3:].isdigit()][0][3:]
            fn = "t1_id%03d.bin" % int(num)
            blk = pll_block(b, ent, int(num))
            open(os.path.join(a.bram_out, fn), "wb").write(blk)
            if a.bram_template:
                tmpl = open(os.path.join(a.bram_template, fn), "rb").read()
                print("PLL block %s: %s" % (fn, "identical" if blk == tmpl else "DIFFERENT"))


if __name__ == "__main__":
    main()
