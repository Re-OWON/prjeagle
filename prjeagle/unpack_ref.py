#!/usr/bin/env python3
"""Unpack an EG4X20 bitstream into per-tile settings.

Every config bit in the database is a boolean expression over "terms" of the design:
  ARCVAL(dst,src)        routing arc used
  PROPERTY(site.prop,v)  property prop of site has value v
  MEMORY(site,name,i)    bit i of a memory value (LUT init, delay, ...)
  SELECTOR(site,name,i)  bit i of a numeric setting (divider, phase, ...)
  COMP(site) / WIRE(w) / PORTS(site.pin,x)   site used / wire used / pin used
TD computes bit = expr(terms). We invert that per tile instance:
  1. MEMORY/SELECTOR terms that are a bit on their own: value = bit
  2. ARCVAL/PROPERTY/COMP/WIRE/PORTS terms: a term is true when every bit whose
     expression contains it as a plain OR term is set; within one group (same arc
     destination, same property) terms whose bits are a strict subset of another
     true term's bits are dropped
  3. every bit's expression is evaluated with the decoded terms and compared with
     the bitstream; mismatches are reported (they show where the decoding is wrong)

Usage:
  unpack.py DB frames.bin [--bram DIR/bram] [--out DIR] [--tiles plb,pib] [--limit N]
Writes DIR/tiles.txt (one block per used tile) and DIR/settings.csv.
"""
import argparse
import collections
import csv
import json
import os
import re
import sys

from . import chipdb  # noqa: E402

TERM_RE = re.compile(r"^(\w+)\((.*)\)$")


def parse_term(s):
    m = TERM_RE.match(s)
    if not m:
        return (s, ())          # TRUE / FALSE
    return (m.group(1), tuple(m.group(2).split(",")))


def group_of(kind, args):
    """Key of the one-hot group a term belongs to (None = independent)."""
    if kind == "ARCVAL":
        return ("ARC", args[0])
    if kind == "PROPERTY":
        return ("PROP", args[0])
    return None


class TileType:
    """Precomputed structure of one tile type's bit expressions."""

    def __init__(self, name, entries):
        self.name = name
        self.entries = entries
        self.terms = {}            # term string -> (kind, args)
        self.or_bits = collections.defaultdict(set)   # term -> entry indices (plain OR use)
        self.complex_use = collections.defaultdict(set)
        self.direct = {}           # entry idx -> term (expr is exactly one term)
        self.rpn = []
        for i, e in enumerate(entries):
            sym = e["data"]
            rpn = [sym.get(t, t) for t in e["rpn"]]
            self.rpn.append(rpn)
            for t in sym.values():
                self.terms[t] = parse_term(t)
            plain_or = all(t in ("+",) or t in sym for t in e["rpn"])
            if len(e["rpn"]) == 1 and e["rpn"][0] in sym:
                self.direct[i] = sym[e["rpn"][0]]
            for t in sym.values():
                (self.or_bits if plain_or else self.complex_use)[t].add(i)


def eval_rpn(rpn, val):
    """'(' is a syntax token, never a variable: the lone-'(' vendor entries (never_set) are the constant False;
    any other '(' raises (chipdb.normalize_rpn removes the pll_matrix ones at load)."""
    if rpn == ["("]:
        return False
    st = []
    for t in rpn:
        if t == "+":
            b, a = st.pop(), st.pop()
            st.append(a or b)
        elif t == "*":
            b, a = st.pop(), st.pop()
            st.append(a and b)
        elif t == "~":
            st.append(not st.pop())
        elif t == "TRUE":
            st.append(True)
        elif t == "FALSE":
            st.append(False)
        elif t in ("(", ")"):
            raise ValueError("syntax token %r in rpn %r" % (t, rpn))
        else:
            st.append(bool(val.get(t, False)))
    return st[-1] if st else False


def decode_tile(tt, bits, soft=frozenset()):
    """bits: list of 0/1 per entry; soft: entries whose set bit may come from another tile.

    Returns (true_terms set, mismatching entry indices, term values)."""
    true = set()
    for i, t in tt.direct.items():
        if bits[i]:
            true.add(t)
    cand = {}
    for t, idx in tt.or_bits.items():
        if t in true or t in ("TRUE", "FALSE"):
            continue
        kind, _ = tt.terms[t]
        if kind in ("MEMORY", "SELECTOR"):
            continue
        if idx and all(bits[i] for i in idx):
            cand[t] = idx
    # drop terms whose bit set is a strict subset of another candidate in the same group
    groups = collections.defaultdict(list)
    for t in cand:
        groups[group_of(*tt.terms[t]) or t].append(t)
    for g, ts in groups.items():
        for t in ts:
            if not any(cand[t] < cand[u] for u in ts if u != t):
                true.add(t)
    val = {t: True for t in true}

    def wrong(i, v):
        r = eval_rpn(tt.rpn[i], v)
        return r != bool(bits[i]) and not (i in soft and not r)

    bad = [i for i in range(len(tt.entries)) if wrong(i, val)]
    if bad:
        val = local_search(tt, wrong, val, bad)
        true = {t for t, v in val.items() if v}
        bad = [i for i in range(len(tt.entries)) if wrong(i, val)]
    val = disambiguate(tt, wrong, val)
    true = {t for t, v in val.items() if v}
    return true, bad, val


def disambiguate(tt, wrong, val):
    """A group with several true values (e.g. CSA0 = 0|1): keep the single value that
    still reproduces every bit, if exactly one does (bits with AND terms can decide it)."""
    if not hasattr(tt, "uses"):
        local_search(tt, wrong, val, [])     # builds tt.uses / tt.members
    groups = collections.defaultdict(list)
    for t, v in val.items():
        if v and t in tt.terms:
            g = group_of(*tt.terms[t])
            if g:
                groups[g].append(t)
    for g, ts in groups.items():
        if len(ts) < 2:
            continue
        idx = set()
        for t in ts:
            idx |= tt.uses[t]
        ok = []
        for keep in ts:
            w = dict(val)
            for t in ts:
                w[t] = t == keep
            if not any(wrong(i, w) for i in idx):
                ok.append(keep)
        if len(ok) == 1:
            for t in ts:
                val[t] = t == ok[0]
    return val


def local_search(tt, wrong, val, bad):
    """Greedy repair: change one group value / flip one term while mismatches drop."""
    if not hasattr(tt, "uses"):
        tt.uses = collections.defaultdict(set)
        for i, e in enumerate(tt.entries):
            for t in e["data"].values():
                tt.uses[t].add(i)
        tt.members = collections.defaultdict(list)
        for t, (k, args) in tt.terms.items():
            g = group_of(k, args)
            if g:
                tt.members[g].append(t)

    def cost(idx, v):
        return sum(wrong(i, v) for i in idx)

    def moves_for(entries):
        seen = set()
        for i in entries:
            for t in tt.entries[i]["data"].values():
                if t in ("TRUE", "FALSE"):
                    continue
                g = group_of(*tt.terms[t])
                if g:
                    if g in seen:
                        continue
                    seen.add(g)
                    cur = [u for u in tt.members[g] if val.get(u)]
                    opts = [[]] + [[u] for u in tt.members[g]]
                    for o in opts:
                        if o != cur:
                            yield [(u, False) for u in cur] + [(u, True) for u in o]
                else:
                    if t not in seen:
                        seen.add(t)
                        yield [(t, not val.get(t, False))]

    def apply(v, mv):
        w = dict(v)
        for t, x in mv:
            w[t] = x
        return w

    def affected(mv):
        s = set()
        for t, _ in mv:
            s |= tt.uses[t]
        return s

    badset = set(bad)
    for _ in range(50):
        best = None
        for mv in moves_for(sorted(badset)):
            idx = affected(mv)
            d = cost(idx, apply(val, mv)) - cost(idx, val)
            if d < 0 and (best is None or d < best[0]):
                best = (d, mv)
        if best is None:
            # try pairs of moves among the mismatching entries
            mvs = list(moves_for(sorted(badset)))
            for j, m1 in enumerate(mvs):
                v1 = apply(val, m1)
                for m2 in mvs[j + 1:]:
                    mv = m1 + m2
                    idx = affected(mv)
                    d = cost(idx, apply(v1, m2)) - cost(idx, val)
                    if d < 0 and (best is None or d < best[0]):
                        best = (d, mv)
            if best is None:
                best = joint_search(tt, wrong, val, badset, cost, apply, affected)
            if best is None:
                break
        val = apply(val, best[1])
        badset = {i for i in range(len(tt.entries)) if wrong(i, val)}
        if not badset:
            break
    return val


def joint_search(tt, wrong, val, badset, cost, apply, affected, budget=20000):
    """Enumerate all value combinations of the property groups of one site
    (e.g. IOL2.IOTYPE x DRIVE x OPENDRAIN x MODE) seen in the mismatching bits."""
    import itertools
    by_site = collections.defaultdict(set)
    for i in badset:
        for t in tt.entries[i]["data"].values():
            if t in ("TRUE", "FALSE"):
                continue
            g = group_of(*tt.terms[t])
            if g and g[0] == "PROP":
                by_site[g[1].split(".")[0]].add(g)
    best = None
    for site, groups in by_site.items():
        groups = sorted(groups)
        opts = [[None] + tt.members[g] for g in groups]
        n = 1
        for o in opts:
            n *= len(o)
        if n > budget:
            continue
        cur = {g: [u for u in tt.members[g] if val.get(u)] for g in groups}
        base_mv = [(u, False) for g in groups for u in cur[g]]
        idx = affected([(u, 0) for g in groups for u in tt.members[g]])
        c0 = cost(idx, val)
        for combo in itertools.product(*opts):
            mv = base_mv + [(u, True) for u in combo if u]
            d = cost(idx, apply(val, mv)) - c0
            if d < 0 and (best is None or d < best[0]):
                best = (d, mv)
    return best


def pll_bits(block, entries):
    """PLL memory block: 32 identical 36-byte records; a record is 32 words of 9 bits,
    MSB first. db entry (frame, bit) = word frame, bit counted from the word's LSB.
    (confirmed: 0 expression mismatches for both PLLs used in a stock bitstream)"""
    s = "".join(format(b, "08b") for b in block[:36])
    words = [s[i * 9:(i + 1) * 9] for i in range(32)]
    return [int(words[e["frame"]][8 - e["bit"]]) for e in entries]


def tile_bit_positions(db, layout):
    """tile name -> list of (entry idx, frame, filebit) for frame bits."""
    pos = collections.defaultdict(list)
    idx_of = {}
    for name, t in db.tiles.items():
        for i, e in enumerate(db.bits.get(t["type"], ())):
            if e["pll_info"]:
                continue
            _, base = db.base_tile(name, t, e)
            pos[name].append((i, base["start_frame"] + e["frame"],
                              layout.file_bit(base["start_bit"] + e["bit"])))
    return pos


def never_set(entry):
    """True for an entry whose expression is the constant FALSE (db filler such as the pib MC1_UNUSED_<n> entries,
    rpn ['FALSE']): its tile never sets that bit. Also true for the vendor-malformed entries whose whole expression
    is a lone '(' without terms (emb_32k F_ESCLKINV_EMB0/EMB1, raw db text lines "(" / "" / "(", cnt 0; EG4-RPN-PAREN):
    eval_rpn evaluates the lone '(' as the constant False, so they are False in every tile state."""
    return entry["rpn"] == ["FALSE"] or (entry["rpn"] == ["("] and not entry["data"])


def soft_claimants(db, claims):
    """claims: position -> [(tile name, entry idx)] (any position key). Returns {(name, idx, position)} for the
    claimants of a shared position whose set bit may come from ANOTHER claimant, i.e. some other claimant's
    expression is not the constant FALSE. Only these entries are soft (decode_tile accepts them unexplained).
    A claimant shared only with constant-FALSE entries is the sole possible source of a set bit, so it is decoded
    as a normal (hard) bit. EG4-PACK-2BITS: gclk_premux_t/_b MC1_GCLK_CE_7 shares its bit with pib
    MC1_UNUSED_2 (FALSE); made soft, the decoder dropped PROPERTY(PREMUX.CEMUX7,1) and the round trip of the
    ni5 bitstream missed frame 518 bits 3 and 3853."""
    out = set()
    for p, c in claims.items():
        if len(c) < 2:
            continue
        for name, i in c:
            if any(not never_set(db.bits[db.tiles[m]["type"]][j]) for m, j in c if (m, j) != (name, i)):
                out.add((name, i, p))
    return out


def summarize(true_terms):
    """Group decoded terms into readable lines."""
    arcs, props, mem, other = [], {}, collections.defaultdict(dict), []
    for t in sorted(true_terms):
        kind, args = parse_term(t)
        if kind == "ARCVAL":
            arcs.append("%s <- %s" % (args[0], args[1]))
        elif kind == "PROPERTY":
            props.setdefault(args[0], []).append(args[1])
        elif kind in ("MEMORY", "SELECTOR"):
            mem[(kind, args[0], args[1])][int(args[2])] = 1
        else:
            other.append(t)
    return arcs, props, mem, other


def mem_value(bits):
    return sum(1 << i for i in bits)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db")
    ap.add_argument("frames")
    ap.add_argument("--out", default=None)
    ap.add_argument("--bram", default=None, help="bram/ dir from bitfile.py --dump (PLL blocks)")
    ap.add_argument("--tiles", default=None, help="only these tile types (comma list)")
    ap.add_argument("--limit", type=int, default=0, help="stop after N used tiles (debug)")
    a = ap.parse_args()

    db = chipdb.Database(a.db)
    raw = open(a.frames, "rb").read()
    fb = chipdb.FRAME_BITS // 8

    def getbit(f, b):
        return raw[f * fb + b // 8] >> (7 - b % 8) & 1

    types = {}
    pos = tile_bit_positions(db, chipdb.DEFAULT_LAYOUT)
    only = set(a.tiles.split(",")) if a.tiles else None
    stats = collections.Counter()
    bad_by_entry = collections.Counter()
    out_txt = out_csv = None
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        out_txt = open(os.path.join(a.out, "tiles.txt"), "w")
        out_csv = csv.writer(open(os.path.join(a.out, "settings.csv"), "w", newline=""))
        out_csv.writerow(["tile", "type", "x", "y", "kind", "key", "value"])
    # positions claimed by more than one tile: the bitstream bit is the OR of all claimants
    claims = collections.defaultdict(list)
    for name, lst in pos.items():
        for i, f, b in lst:
            claims[(f, b)].append((name, i))
    shared = {p for p, c in claims.items() if len(c) > 1}
    softable = soft_claimants(db, claims)
    results = {}
    for name in sorted(pos, key=lambda n: (db.tiles[n]["x"], db.tiles[n]["y"], n)):
        t = db.tiles[name]
        if only and t["type"] not in only:
            continue
        ent = db.bits[t["type"]]
        bits = [0] * len(ent)
        soft = set()
        for i, f, b in pos[name]:
            bits[i] = getbit(f, b)
            if bits[i] and (name, i, (f, b)) in softable:
                soft.add(i)
        if not any(bits):
            continue
        if t["type"] not in types:
            types[t["type"]] = TileType(t["type"], ent)
        tt = types[t["type"]]
        true, bad, val = decode_tile(tt, bits, frozenset(soft))
        results[name] = (bits, true, bad, val)
        if a.limit and len(results) >= a.limit:
            break
    # PLL settings live in memory blocks (cmd ed type 1, id = PLL number)
    if a.bram:
        for name, t in db.tiles.items():
            if t["type"] != "pll_matrix" or (only and "pll_matrix" not in only):
                continue
            pll_type = [ty for ty in db.at[(t["x"], t["y"])] if re.match(r"pll\d$", ty)][0]
            path = os.path.join(a.bram, "t1_id%03d.bin" % int(pll_type[3:]))
            if not os.path.exists(path):
                continue
            ent = db.bits["pll_matrix"]
            bits = pll_bits(open(path, "rb").read(), ent)
            if not any(bits):
                continue
            tt = types.setdefault("pll_matrix", TileType("pll_matrix", ent))
            true, bad, val = decode_tile(tt, bits)
            results[name] = (bits, true, bad, val)
    # global check of shared set bits
    unexplained = collections.defaultdict(list)
    for p in shared:
        if not getbit(*p):
            continue
        cl = [(n, i) for n, i in claims[p] if n in results]
        if not cl:
            continue
        if not any(eval_rpn(types[db.tiles[n]["type"]].rpn[i], results[n][3]) for n, i in cl):
            for n, i in cl:
                unexplained[n].append(i)
    for name, (bits, true, bad, val) in results.items():
        t = db.tiles[name]
        ent = db.bits[t["type"]]
        bad = sorted(set(bad) | set(unexplained.get(name, ())))
        stats[(t["type"], "tiles")] += 1
        stats[(t["type"], "bits_set")] += sum(bits)
        stats[(t["type"], "bad")] += len(bad)
        for i in bad:
            bad_by_entry[(t["type"], ent[i]["name"], " ".join(ent[i]["expr"]))] += 1
        arcs, props, mem, other = summarize(true)
        if out_txt:
            print(".tile %s %s x=%d y=%d bits=%d mismatches=%d" % (name, t["type"], t["x"], t["y"], sum(bits), len(bad)), file=out_txt)
            for k, v in sorted(mem.items()):
                print("  %s %s.%s = 0x%x" % (k[0].lower(), k[1], k[2], mem_value(v)), file=out_txt)
                out_csv.writerow([name, t["type"], t["x"], t["y"], k[0], k[1] + "." + k[2], hex(mem_value(v))])
            for k, v in sorted(props.items()):
                print("  prop %s = %s" % (k, "|".join(v)), file=out_txt)
                out_csv.writerow([name, t["type"], t["x"], t["y"], "PROPERTY", k, "|".join(v)])
            for o in other:
                print("  %s" % o, file=out_txt)
                k, args = parse_term(o)
                out_csv.writerow([name, t["type"], t["x"], t["y"], k, ",".join(args), 1])
            for arc in arcs:
                print("  arc %s" % arc, file=out_txt)
                d, s = arc.split(" <- ")
                out_csv.writerow([name, t["type"], t["x"], t["y"], "ARC", d, s])
            for i in bad:
                print("  !mismatch %s (bit=%d) %s" % (ent[i]["name"], bits[i], " ".join(ent[i]["expr"])), file=out_txt)
    if a.out:
        with open(os.path.join(a.out, "decoded.json"), "w") as f:
            json.dump({n: {"type": db.tiles[n]["type"], "x": db.tiles[n]["x"], "y": db.tiles[n]["y"],
                           "terms": sorted(r[1])} for n, r in results.items()}, f)
    used = len(results)
    tot_set = sum(v for (k, s), v in stats.items() if s == "bits_set")
    tot_bad = sum(v for (k, s), v in stats.items() if s == "bad")
    print("used tiles %d, set bits %d, mismatching bits %d" % (used, tot_set, tot_bad))
    for ty in sorted({k for k, _ in stats}):
        print("  %-22s tiles %5d  bits %7d  mismatches %6d" % (ty, stats[(ty, "tiles")], stats[(ty, "bits_set")], stats[(ty, "bad")]))
    print("most frequent mismatching entries:")
    for k, n in bad_by_entry.most_common(25):
        print("  %5d %s" % (n, k))


if __name__ == "__main__":
    main()
