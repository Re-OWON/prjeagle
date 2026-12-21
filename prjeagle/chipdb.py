#!/usr/bin/env python3
"""Anlogic EG4X20 bit database: map config bits to tiles and check coverage.

Input is the chip database directory written by `python -m prjeagle.importer` (docs/db-format.md):
DB/tilegrid.json, DB/bits/<tiletype>.json.

Bit placement rule (confirmed by coverage on a stock EG4X20 bitstream):
  - each bit entry has (frame, bit) relative to a base tile;
    base = own tile if entry type is NONE, else the tile of that type at (x+xoff, y+yoff)
  - db position = (base.start_frame + frame, base.start_bit + bit)
  - entries with pll_info=1 live in the PLL memory blocks, not in the frames
  - file position inside a frame: see Layout. frames.bin index = db frame.

Usage:
  python -m prjeagle.chipdb coverage DB frames.bin [--variants] [--unknown N]
"""
import argparse
import collections
import json
import os
import sys

FRAMES = 1259
FRAME_BITS = 3904      # bits per frame in the bitstream
DB_FRAME_BITS = 3892   # bits per frame in the database


class Layout:
    """Maps a database bit index (0..3891) to a bit index in the 488-byte frame.

    gaps:    list of (db_index, n): n unused file bits are inserted before db_index
    reverse: file bit order reversed
    """

    def __init__(self, name, gaps=(), lead=0, reverse=False):
        self.name, self.gaps, self.lead, self.reverse = name, list(gaps), lead, reverse

    def file_bit(self, b):
        p = self.lead + b + sum(n for at, n in self.gaps if b >= at)
        return FRAME_BITS - 1 - p if self.reverse else p

    def __repr__(self):
        return self.name


# 6 unused bits after each of the two global clock spine rows (y=54 and y=18).
DEFAULT_LAYOUT = Layout("gaps6@974,2920", gaps=[(974, 6), (2920, 6)])
VARIANTS = [
    DEFAULT_LAYOUT,
    Layout("lead12", lead=12),
    Layout("trail12"),
    Layout("lead12-rev", lead=12, reverse=True),
    Layout("trail12-rev", reverse=True),
    Layout("gaps6-rev", gaps=[(974, 6), (2920, 6)], reverse=True),
]


def rpn_wellformed(rpn):
    """True iff the postfix list is one expression: every operator finds its operands, one value is left.
    Leaves are variable names and the constants TRUE / FALSE."""
    n = 0
    for t in rpn:
        if t in ("+", "*"):
            if n < 2:
                return False
            n -= 1
        elif t == "~":
            if n < 1:
                return False
        else:
            n += 1
    return n == 1


TRIMC_RPN = ["A", "B", "+", "C", "(", "+"]  # the only vendor form with a '(' next to terms (pll_matrix MC1_TRIMC<n>_BYPASS_N)


def normalize_rpn(entry, where="?"):
    """Vendor rpn lists carry '(' as a syntax token the database dump left in the output (the importer keeps the
    parser's operator stack residue); '(' is never a variable (EG4-PLL-PAREN).
    - the whole expression is a lone '(' without terms (emb_32k F_ESCLKINV_EMB0/1): kept as ['('], never_set()
      and eval_rpn treat it as the constant False;
    - exactly TRIMC_RPN (pll_matrix MC1_TRIMC<n>_BYPASS_N, A B + C ( + = infix A+B+(C)): the unbalanced '(' is
      dropped, the expression is A or B or C;
    - every other list with a '(' (or a ')' or any malformed list) raises ValueError naming the entry.
    Returns the normalized list (the entry's rpn is replaced in place)."""
    rpn = entry["rpn"]
    if rpn == ["("] and not entry["data"]:
        return rpn
    if ")" in rpn:
        raise ValueError("%s: ')' in rpn %r" % (where, rpn))
    if "(" in rpn:
        if rpn != TRIMC_RPN:
            raise ValueError("%s: '(' in rpn %r is neither the lone '(' nor the TRIMC form" % (where, rpn))
        rpn = [t for t in rpn if t != "("]
    if not rpn_wellformed(rpn):
        raise ValueError("%s: malformed rpn %r" % (where, entry["rpn"]))
    entry["rpn"] = rpn
    return rpn


class Database:
    def __init__(self, dbdir):
        self.dbdir = dbdir
        tg = json.load(open(os.path.join(dbdir, "tilegrid.json")))
        self.tiles = tg
        self.at = collections.defaultdict(dict)  # (x, y) -> {type: (name, tile)}
        for name, t in tg.items():
            self.at[(t["x"], t["y"])][t["type"]] = (name, t)
        self.bits = {}
        bdir = os.path.join(dbdir, "bits")
        for f in os.listdir(bdir):
            if f.endswith(".json"):
                self.bits[f[:-5]] = json.load(open(os.path.join(bdir, f)))
                for j, e in enumerate(self.bits[f[:-5]]):
                    normalize_rpn(e, "%s entry %d %s" % (f[:-5], j, e["name"]))

    def base_tile(self, name, tile, entry):
        if entry["type"] == "NONE":
            return name, tile
        key = (tile["x"] + entry["xoff"], tile["y"] + entry["yoff"])
        return self.at[key][entry["type"].lower()]

    def placed_bits(self):
        """Yield (tile_name, tile_type, entry, db_frame, db_bit) for every frame bit.

        PLL-memory bits (pll_info=1) are yielded with db_frame=None.
        """
        for name, t in self.tiles.items():
            for e in self.bits.get(t["type"], ()):
                if e["pll_info"]:
                    yield name, t["type"], e, None, None
                    continue
                _, base = self.base_tile(name, t, e)
                yield name, t["type"], e, base["start_frame"] + e["frame"], base["start_bit"] + e["bit"]


def load_frames(path):
    d = open(path, "rb").read()
    fb = FRAME_BITS // 8
    assert len(d) == FRAMES * fb, "frames.bin size"
    setbits = set()
    for f in range(FRAMES):
        row = d[f * fb:(f + 1) * fb]
        for i, byte in enumerate(row):
            if byte:
                for k in range(8):
                    if byte & (0x80 >> k):  # MSB first, as libtang reads it
                        setbits.add((f, i * 8 + k))
    return setbits


def coverage(db, setbits, layout):
    known = set()
    owner = {}
    collisions = 0
    for name, ttype, e, fr, b in db.placed_bits():
        if fr is None:
            continue
        pos = (fr, layout.file_bit(b))
        if pos in owner and owner[pos][0] != name:
            collisions += 1
        owner[pos] = (name, ttype, e["name"])
        known.add(pos)
    hit = setbits & known
    return len(hit), len(known), collisions, owner


def cmd_coverage(a):
    db = Database(a.db)
    setbits = load_frames(a.frames)
    print("set bits in %s: %d" % (a.frames, len(setbits)))
    layouts = VARIANTS if a.variants else [DEFAULT_LAYOUT]
    best = None
    for lay in layouts:
        hit, known, coll, owner = coverage(db, setbits, lay)
        print("layout %-16s db bits placed %7d  set bits explained %7d = %6.2f%%  (overlaps %d)"
              % (lay, known, hit, 100.0 * hit / len(setbits), coll))
        if best is None or hit > best[0]:
            best = (hit, lay, owner)
    hit, lay, owner = best
    unk = sorted(setbits - set(owner))
    print("best layout %s: %d unexplained set bits" % (lay, len(unk)))
    if unk:
        # group unexplained bits by tile column (frame range) and row (bit range)
        col_of = {}
        for name, t in db.tiles.items():
            if t["flag"] == -1 and t["type"] in ("pib", "plb", "emb_32k", "emb_slice",
                                                  "miscs_mic_io_l", "miscs_mic_io_r",
                                                  "miscs_mic_io_t", "miscs_mic_io_b"):
                for f in range(t["start_frame"], t["start_frame"] + t["rows"]):
                    col_of.setdefault(f, t["x"])
        g = collections.Counter((col_of.get(f, "?"), b // 54) for f, b in unk)
        print("unexplained by (column x, frame-bit//54):")
        for k, n in g.most_common(a.unknown):
            print("  ", k, n)
        byframe = collections.Counter(f for f, b in unk)
        print("frames with most unexplained bits:", byframe.most_common(10))
    # per tile type usage summary
    used = collections.Counter()
    for pos in setbits:
        if pos in owner:
            used[owner[pos][1]] += 1
    print("set bits by tile type:")
    for k, n in used.most_common():
        print("  %-22s %7d" % (k, n))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("coverage", help="share of set bits that map to a known db bit")
    c.add_argument("db")
    c.add_argument("frames")
    c.add_argument("--variants", action="store_true", help="try several frame layouts")
    c.add_argument("--unknown", type=int, default=20, help="show N groups of unexplained bits")
    a = ap.parse_args()
    {"coverage": cmd_coverage}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
