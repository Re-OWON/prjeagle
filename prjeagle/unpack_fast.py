#!/usr/bin/env python3
"""Fast EG4 bitstream decoder: same algorithm and byte-identical output as unpack_ref.py.

unpack.py calls main() here; unpack_ref.py is the original pure-Python implementation, kept for
identity checks (unpack.py --reference runs it). What makes it fast:
  - db cache: tile list, per-tile-type TileType objects and every tile's (entry, frame-bit) positions are
    built once and pickled in the cache directory (never in the chip database directory): --cache-dir, else
    $EG4_UNPACK_CACHE_DIR, else $XDG_CACHE_HOME/prjeagle, else ~/.cache/prjeagle; one file per database
    (eg4_unpack_<hash of the db path>.pkl). Keyed on the sha1 of all db files + the decoder sources; a stale or
    unreadable cache is rebuilt (atomic replace).
  - C-level gathers instead of per-bit Python: frames expanded once to one byte per bit, each tile's bits taken
    with operator.itemgetter; "every OR bit set" tested with int bit masks. (No numpy: gf's nix python has none.)
  - bit expressions compiled to Python lambdas (one per entry, built per used tile type) instead of RPN
    interpretation; full-tile evaluation in one generated function.
  - memo of decode results per (tile type, bit pattern, soft bits).
  - optional -j N worker processes (fork) over the used tiles.
The decode steps themselves (candidates, group subset rule, local/joint search, disambiguation) are the
reference code with the evaluator swapped, in the same order, so results are identical.
"""
import collections
import csv
import hashlib
import json
import operator
import os
import pickle
import re
import sys
from array import array

from . import chipdb  # noqa: E402
from . import unpack_ref as ref  # noqa: E402  (TileType, eval_rpn, parse_term, group_of, pll_bits, summarize, ...)

CACHE_VERSION = 3
CACHE_ENV = "EG4_UNPACK_CACHE_DIR"
parse_term, group_of, eval_rpn = ref.parse_term, ref.group_of, ref.eval_rpn


# ---------------------------------------------------------------- db cache
def cache_dir(override=None):
    """Directory of the decode cache: explicit override, else $EG4_UNPACK_CACHE_DIR, else
    $XDG_CACHE_HOME/prjeagle, else ~/.cache/prjeagle. Never the chip database directory."""
    d = override or os.environ.get(CACHE_ENV)
    if d:
        return d
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = xdg if xdg and os.path.isabs(xdg) else os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "prjeagle")


def cache_path(dbdir, override=None):
    """Cache file of dbdir: one file per database directory (a shared cache directory serves several databases)."""
    tag = hashlib.sha1(os.path.realpath(dbdir).encode()).hexdigest()[:12]
    return os.path.join(cache_dir(override), "eg4_unpack_%s.pkl" % tag)


def _db_files(dbdir):
    fs = [os.path.join(dbdir, "tilegrid.json")]
    bdir = os.path.join(dbdir, "bits")
    fs += [os.path.join(bdir, f) for f in sorted(os.listdir(bdir)) if f.endswith(".json")]
    return fs


def _cache_key(dbdir):
    h = hashlib.sha1(b"eg4_unpack_fast v%d\n" % CACHE_VERSION)
    here = os.path.dirname(os.path.abspath(__file__))
    for f in [os.path.join(here, "unpack_fast.py"), os.path.join(here, "chipdb.py"),
              os.path.join(here, "unpack_ref.py")] + _db_files(dbdir):
        h.update(os.path.basename(f).encode() + b"\0")
        with open(f, "rb") as fh:
            h.update(fh.read())
    return h.hexdigest()


class Static:
    """Everything derived from the chip database alone."""

    def build(self, dbdir):
        db = chipdb.Database(dbdir)
        self.tiles = db.tiles
        self.at = db.at
        self.bits = db.bits
        self.types = {ty: ref.TileType(ty, ent) for ty, ent in db.bits.items()}
        for tt in self.types.values():
            _prep_type(tt)
        layout = chipdb.DEFAULT_LAYOUT
        fbits = chipdb.FRAME_BITS
        # tile order and positions exactly as ref.tile_bit_positions (dict order of db.tiles, entry order)
        # pos: tile name -> (lin positions, entry indices or None when they are 0..n-1, shared [(entry, lin)])
        pos = {}
        claims = collections.defaultdict(list)
        for name, t in db.tiles.items():
            ents, lins = [], []
            for i, e in enumerate(db.bits.get(t["type"], ())):
                if e["pll_info"]:
                    continue
                _, base = db.base_tile(name, t, e)
                ents.append(i)
                lins.append((base["start_frame"] + e["frame"]) * fbits + layout.file_bit(base["start_bit"] + e["bit"]))
            if ents:
                pos[name] = [array("l", lins), None if ents == list(range(len(db.bits[t["type"]]))) else ents, []]
                for i, p in zip(ents, lins):
                    claims[p].append((name, i))
        self.claims = {p: c for p, c in claims.items() if len(c) > 1}     # shared positions
        # soft entries: only claimants another claimant can explain (ref.soft_claimants, same set as ref)
        for name, i, p in sorted(ref.soft_claimants(db, self.claims), key=lambda x: (x[2], x[0], x[1])):
            pos[name][2].append((i, p))
        self.pos = pos
        return self


def _prep_type(tt):
    """Per-type tables used by the fast candidate test; also the local-search tables of ref.local_search."""
    tt.uses = collections.defaultdict(set)
    for i, e in enumerate(tt.entries):
        for t in e["data"].values():
            tt.uses[t].add(i)
    tt.members = collections.defaultdict(list)
    for t, (k, args) in tt.terms.items():
        g = group_of(k, args)
        if g:
            tt.members[g].append(t)
    # OR terms that can become candidates, in tt.or_bits order, with the int mask of their entries
    ol = []
    for t, idx in tt.or_bits.items():
        if t in ("TRUE", "FALSE"):
            continue
        if tt.terms[t][0] in ("MEMORY", "SELECTOR"):
            continue
        if not idx:
            continue
        ol.append((t, idx, sum(1 << i for i in idx)))
    tt.or_list = ol
    # literal (non-symbol) rpn tokens read from val: entries depending on them, for TileType.dep
    lit = collections.defaultdict(set)
    for i, e in enumerate(tt.entries):
        for tok in e["rpn"]:
            if tok not in e["data"] and tok not in ("+", "*", "~", "TRUE", "FALSE", "("):
                lit[tok].add(i)
    tt.lit = dict(lit)
    tt.direct_items = list(tt.direct.items())


def _try_load(path, key):
    try:
        with open(path, "rb") as f:
            k, st = pickle.load(f)
        if k == key:
            return st
    except Exception:                    # missing, truncated, other Python version, ...: rebuild
        pass
    return None


def load_static(dbdir, cache=None):
    """Cached Static for dbdir (cache file under cache_dir(cache)). The key covers the content of every db file and of the decoder sources, so a
    stale cache is never used. Concurrent first use: one process builds under an flock, the others wait and
    load its result; the file is written to a temp name and renamed (readers never see a partial file).
    Unwritable cache dir: built in memory every time."""
    path = cache_path(dbdir, cache)
    key = _cache_key(dbdir)
    st = _try_load(path, key)
    if st is not None:
        return st
    lockf = None
    try:
        import fcntl
        os.makedirs(os.path.dirname(path), exist_ok=True)
        lockf = open(path + ".lock", "a")
        fcntl.flock(lockf, fcntl.LOCK_EX)
    except (OSError, ImportError):
        lockf = None
    try:
        st = _try_load(path, key)        # built by another process while we waited
        if st is not None:
            return st
        st = Static().build(dbdir)
        tmp = "%s.%d.tmp" % (path, os.getpid())
        try:
            with open(tmp, "wb") as f:
                pickle.dump((key, st), f, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp, path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        if os.environ.get("EG4_UNPACK_TIMING"):
            print("[eg4_unpack_fast] cache rebuilt: %s" % path, file=sys.stderr)
        return st
    finally:
        if lockf:
            lockf.close()


# ---------------------------------------------------------------- compiled evaluator
# Expressions are evaluated on T = the set of true terms: ref.eval_rpn reads bool(val.get(t, False)), which is
# exactly (t in T) for T = {t for t, x in val.items() if x}.
def _true_set(v):
    return {t for t, x in v.items() if x}


def _rpn_src(rpn, consts):
    """Python expression over T equal to ref.eval_rpn(rpn, val); None if the RPN is malformed.
    A pure OR of leaves becomes one C-level set test (consts collects the frozensets)."""
    if rpn == ["("]:
        return "False"                   # lone vendor '(' = constant False, as ref.eval_rpn
    if "(" in rpn or ")" in rpn:
        return None                      # not reachable after chipdb.normalize_rpn; ref.eval_rpn raises
    leaves = [t for t in rpn if t not in ("+", "*", "~")]
    if leaves and "*" not in rpn and "~" not in rpn and rpn.count("+") == len(leaves) - 1 \
            and rpn[0] != "+" and _wellformed(rpn):
        if "TRUE" in leaves:
            return "True"
        ts = [t for t in leaves if t != "FALSE"]
        if not ts:
            return "False"
        if len(set(ts)) == 1:
            return "(%r in T)" % ts[0]
        consts.append(frozenset(ts))
        return "(not T.isdisjoint(_S[%d]))" % (len(consts) - 1)
    st = []
    try:
        for t in rpn:
            if t == "+":
                b, a = st.pop(), st.pop()
                st.append("(%s or %s)" % (a, b))
            elif t == "*":
                b, a = st.pop(), st.pop()
                st.append("(%s and %s)" % (a, b))
            elif t == "~":
                st.append("(not %s)" % st.pop())
            elif t == "TRUE":
                st.append("True")
            elif t == "FALSE":
                st.append("False")
            else:
                st.append("(%r in T)" % t)
    except IndexError:
        return None
    return st[-1] if st else "False"


def _wellformed(rpn):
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


def _compile(tt):
    """tt.fn[i](T) == ref.eval_rpn(tt.rpn[i], val); tt.fall(T) -> list over all entries."""
    if getattr(tt, "fn", None) is not None:
        return
    consts, srcs = [], []
    for r in tt.rpn:
        s = _rpn_src(r, consts) if len(r) <= 180 else None     # stay far below the parser's nesting limit
        srcs.append(s)
    code = ["def _mk(_ev, _rpn, _S):", "  fs = []"]
    for i, s in enumerate(srcs):
        if s is None:
            code.append("  fs.append(lambda T, _r=_rpn[%d]: _ev(_r, dict.fromkeys(T, True)))" % i)
        else:
            code.append("  fs.append(lambda T: %s)" % s)
    code.append("  return fs")
    code.append("def _mkall(_fs, _S):")
    code.append("  def fall(T):")
    code.append("    return [")
    for i, s in enumerate(srcs):
        code.append("      %s," % (s if s is not None else "_fs[%d](T)" % i))
    code.append("    ]")
    code.append("  return fall")
    ns = {}
    exec(compile("\n".join(code), "<eg4 %s>" % tt.name, "exec"), ns)
    tt.fn = ns["_mk"](eval_rpn, tt.rpn, consts)
    tt.fall = ns["_mkall"](tt.fn, consts)


# ---------------------------------------------------------------- decode (ref.decode_tile with fast primitives)
_EXPAND = [bytes((b >> (7 - k)) & 1 for k in range(8)) for b in range(256)]
_TO01 = bytes.maketrans(b"\x00\x01", b"01")


def bits_int(bits):
    """list of 0/1 -> int with bit i = bits[i]"""
    return int(bytes(bits).translate(_TO01)[::-1], 2) if bits else 0


def decode_tile(tt, bits, soft=frozenset()):
    """bits: list of 0/1 per entry. Same result as ref.decode_tile."""
    _compile(tt)
    true = set()
    for i, t in tt.direct_items:
        if bits[i]:
            true.add(t)
    cand = {}
    bi = bits_int(bits)
    for t, idx, m in tt.or_list:
        if bi & m == m and t not in true:
            cand[t] = idx
    groups = collections.defaultdict(list)
    for t in cand:
        groups[group_of(*tt.terms[t]) or t].append(t)
    for g, ts in groups.items():
        for t in ts:
            if not any(cand[t] < cand[u] for u in ts if u != t):
                true.add(t)
    val = {t: True for t in true}
    fn = tt.fn
    bb = [bool(b) for b in bits]

    def wrong(i, v):
        r = fn[i](v if isinstance(v, set) else _true_set(v))
        return r != bb[i] and not (i in soft and not r)

    def all_bad(T):
        res = tt.fall(T)
        return [i for i, (r, b) in enumerate(zip(res, bb)) if r != b and not (i in soft and not r)]

    bad = all_bad(_true_set(val))
    if bad:
        val = local_search(tt, wrong, val, bad, bb, soft)
        true = {t for t, v in val.items() if v}
        bad = all_bad(_true_set(val))
    val = disambiguate(tt, wrong, val)
    true = {t for t, v in val.items() if v}
    return true, bad, val


def disambiguate(tt, wrong, val):
    """ref.disambiguate (tt.uses prebuilt), evaluating on true-term sets."""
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
            T = _true_set(w)
            if not any(wrong(i, T) for i in idx):
                ok.append(keep)
        if len(ok) == 1:
            for t in ts:
                val[t] = t == ok[0]
    return val


def _dep(tt, t):
    """entries whose value can change when term t changes"""
    return tt.uses.get(t, set()) | tt.lit.get(t, set())


def _apply_set(T, mv):
    W = set(T)
    for t, x in mv:
        if x:
            W.add(t)
        else:
            W.discard(t)
    return W


def local_search(tt, wrong, val, bad, bb, soft):
    """ref.local_search (tt.uses / tt.members prebuilt). Candidate moves are scored on true-term sets
    (val dicts are only built for the chosen move). Exact shortcuts: badset always equals the set of wrong
    entries of the current val, so cost(idx, val) = |idx & badset|; after a move only the entries that read a
    changed term (_dep) are re-evaluated; a single move's cost delta is reused while no entry it touches reads
    a changed term."""
    fn = tt.fn

    def cost(idx, v):
        if v is val:
            return len(badset.intersection(idx))
        T = v if isinstance(v, set) else _true_set(v)
        n = 0
        for i in idx:
            r = fn[i](T)
            if r != bb[i] and not (i in soft and not r):
                n += 1
        return n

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
    T = _true_set(val)
    dcache = {}
    for _ in range(50):
        best = None
        for mv in moves_for(sorted(badset)):
            key = tuple(mv)
            c = dcache.get(key)
            if c is None:
                idx = affected(mv)
                d = cost(idx, _apply_set(T, mv)) - cost(idx, val)
                dcache[key] = (idx, d)
            else:
                d = c[1]
            if d < 0 and (best is None or d < best[0]):
                best = (d, mv)
        if best is None:
            mvs = list(moves_for(sorted(badset)))
            for j, m1 in enumerate(mvs):
                T1 = _apply_set(T, m1)
                for m2 in mvs[j + 1:]:
                    mv = m1 + m2
                    idx = affected(mv)
                    d = cost(idx, _apply_set(T1, m2)) - cost(idx, val)
                    if d < 0 and (best is None or d < best[0]):
                        best = (d, mv)
            if best is None:
                best = ref.joint_search(tt, wrong, val, badset, cost, apply, affected)
            if best is None:
                break
        val = apply(val, best[1])
        T = _apply_set(T, best[1])
        ch = set()
        for t, _ in best[1]:
            ch |= _dep(tt, t)
        nb = (badset - ch) | {i for i in ch if wrong(i, T)}
        badset = {i for i in sorted(nb)}        # same insertion order as ref's range scan
        dcache = {k: c for k, c in dcache.items() if c[0].isdisjoint(ch)}
        if not badset:
            break
    return val


def summarize(true_terms, terms):
    """ref.summarize with the per-type parsed terms (parse_term only for terms not in the type)"""
    arcs, props, mem, other = [], {}, collections.defaultdict(dict), []
    for t in sorted(true_terms):
        kind, args = terms.get(t) or parse_term(t)
        if kind == "ARCVAL":
            arcs.append("%s <- %s" % (args[0], args[1]))
        elif kind == "PROPERTY":
            props.setdefault(args[0], []).append(args[1])
        elif kind in ("MEMORY", "SELECTOR"):
            mem[(kind, args[0], args[1])][int(args[2])] = 1
        else:
            other.append(t)
    return arcs, props, mem, other


# ---------------------------------------------------------------- driver
_W = {}          # worker state (inherited by fork)


def _decode_job(job):
    name, ty, bits, soft = job
    st, memo = _W["st"], _W["memo"]
    key = (ty, bytes(bits), soft)
    r = memo.get(key)
    if r is None:
        r = decode_tile(st.types[ty], bits, soft)
        memo[key] = r
    return r


def _decode_chunk(jobs):
    return [_decode_job(j) for j in jobs]


def _default_jobs():
    if os.environ.get("EG4_UNPACK_JOBS"):
        return int(os.environ["EG4_UNPACK_JOBS"])
    return max(1, min(8, (os.cpu_count() or 1) // 2))


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description=ref.__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db")
    ap.add_argument("frames")
    ap.add_argument("--out", default=None)
    ap.add_argument("--bram", default=None, help="bram/ dir from bitfile.py --dump (PLL blocks)")
    ap.add_argument("--tiles", default=None, help="only these tile types (comma list)")
    ap.add_argument("--limit", type=int, default=0, help="stop after N used tiles (debug)")
    ap.add_argument("-j", "--jobs", type=int, default=_default_jobs(),
                    help="worker processes for the tile decode (default $EG4_UNPACK_JOBS, else min(8, cpus/2))")
    ap.add_argument("--cache-dir", default=None,
                    help="decode cache directory (default $EG4_UNPACK_CACHE_DIR, else $XDG_CACHE_HOME/prjeagle, "
                         "else ~/.cache/prjeagle; never the chip database directory)")
    ap.add_argument("--reference", action="store_true", help="run the original pure-Python decoder")
    a = ap.parse_args(argv)
    if a.reference:
        rest = list(argv if argv is not None else sys.argv[1:])
        clean = []
        while rest:                      # drop the options ref does not know (--reference, -j N, --jobs[=]N)
            x = rest.pop(0)
            if x == "--reference":
                continue
            if x in ("-j", "--jobs", "--cache-dir"):
                rest and rest.pop(0)
                continue
            if x.startswith("--cache-dir="):
                continue
            if x.startswith("--jobs=") or (x.startswith("-j") and x[2:].isdigit()):
                continue
            clean.append(x)
        sys.argv = ["prjeagle.unpack_ref"] + clean
        return ref.main()

    import time
    t0 = time.time()
    tm = os.environ.get("EG4_UNPACK_TIMING")

    def phase(what):
        if tm:
            print("[eg4_unpack_fast] %-8s %6.2f s" % (what, time.time() - t0), file=sys.stderr)

    st = load_static(a.db, a.cache_dir)
    phase("load")
    raw = open(a.frames, "rb").read()
    # one byte (0/1) per frame bit, MSB first like ref's getbit
    allbits = b"".join(map(_EXPAND.__getitem__, raw))

    tiles = st.tiles
    only = set(a.tiles.split(",")) if a.tiles else None
    stats = collections.Counter()
    bad_by_entry = collections.Counter()
    out_txt = out_csv = None
    txt = []
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        out_txt = open(os.path.join(a.out, "tiles.txt"), "w")
        out_csv_f = open(os.path.join(a.out, "settings.csv"), "w", newline="")
        out_csv = csv.writer(out_csv_f)
        out_csv.writerow(["tile", "type", "x", "y", "kind", "key", "value"])
    # per-tile bit values; positions beyond the frames file raise IndexError like ref's getbit
    jobs = []
    for name in sorted(st.pos, key=lambda n: (tiles[n]["x"], tiles[n]["y"], n)):
        t = tiles[name]
        if only and t["type"] not in only:
            continue
        lins, ents, sh = st.pos[name]
        v = operator.itemgetter(*lins)(allbits) if len(lins) > 1 else (allbits[lins[0]],)
        if 1 not in v:
            continue
        if ents is None:
            bits = list(v)
        else:
            bits = [0] * len(st.bits[t["type"]])
            for i, b in zip(ents, v):
                bits[i] = b
        soft = frozenset(i for i, p in sh if allbits[p])
        jobs.append((name, t["type"], bits, soft))
        if a.limit and len(jobs) >= a.limit:
            break
    phase("bits")
    _W["st"], _W["memo"] = st, {}
    for ty in sorted({j[1] for j in jobs}):
        _compile(st.types[ty])          # once, before the workers fork
    phase("compile")
    if a.jobs > 1 and len(jobs) > 64:
        import multiprocessing as mp
        n = a.jobs
        # round-robin chunks so expensive tile kinds spread over workers
        chunks = [jobs[i::n * 4] for i in range(n * 4)]
        with mp.get_context("fork").Pool(n) as pool:
            parts = pool.map(_decode_chunk, chunks)
        res = [None] * len(jobs)
        for i, part in enumerate(parts):
            res[i::n * 4] = part
    else:
        res = [_decode_job(j) for j in jobs]
    results = {}
    types = {}
    for (name, ty, bits, soft), (true, bad, val) in zip(jobs, res):
        types.setdefault(ty, st.types[ty])
        results[name] = (bits, true, bad, val)
    phase("decode")
    # PLL settings live in memory blocks (cmd ed type 1, id = PLL number)
    if a.bram:
        for name, t in tiles.items():
            if t["type"] != "pll_matrix" or (only and "pll_matrix" not in only):
                continue
            pll_type = [ty for ty in st.at[(t["x"], t["y"])] if re.match(r"pll\d$", ty)][0]
            path = os.path.join(a.bram, "t1_id%03d.bin" % int(pll_type[3:]))
            if not os.path.exists(path):
                continue
            ent = st.bits["pll_matrix"]
            bits = ref.pll_bits(open(path, "rb").read(), ent)
            if not any(bits):
                continue
            tt = types.setdefault("pll_matrix", st.types["pll_matrix"])
            true, bad, val = decode_tile(tt, bits)
            results[name] = (bits, true, bad, val)
    phase("pll")
    # global check of shared set bits
    unexplained = collections.defaultdict(list)
    for p, claim in st.claims.items():
        if not allbits[p]:
            continue
        cl = [(n, i) for n, i in claim if n in results]
        if not cl:
            continue
        for n, _ in cl:
            _compile(types[tiles[n]["type"]])
        if not any(types[tiles[n]["type"]].fn[i](_true_set(results[n][3])) for n, i in cl):
            for n, i in cl:
                unexplained[n].append(i)
    phase("check")
    for name, (bits, true, bad, val) in results.items():
        t = tiles[name]
        ent = st.bits[t["type"]]
        bad = sorted(set(bad) | set(unexplained.get(name, ())))
        stats[(t["type"], "tiles")] += 1
        stats[(t["type"], "bits_set")] += sum(bits)
        stats[(t["type"], "bad")] += len(bad)
        for i in bad:
            bad_by_entry[(t["type"], ent[i]["name"], " ".join(ent[i]["expr"]))] += 1
        if out_txt:
            # same lines as ref (print -> collected lines, written once)
            terms = st.types[t["type"]].terms
            arcs, props, mem, other = summarize(true, terms)
            w = txt.append
            w(".tile %s %s x=%d y=%d bits=%d mismatches=%d\n" % (name, t["type"], t["x"], t["y"], sum(bits), len(bad)))
            for k, v in sorted(mem.items()):
                w("  %s %s.%s = 0x%x\n" % (k[0].lower(), k[1], k[2], ref.mem_value(v)))
                out_csv.writerow([name, t["type"], t["x"], t["y"], k[0], k[1] + "." + k[2], hex(ref.mem_value(v))])
            for k, v in sorted(props.items()):
                w("  prop %s = %s\n" % (k, "|".join(v)))
                out_csv.writerow([name, t["type"], t["x"], t["y"], "PROPERTY", k, "|".join(v)])
            for o in other:
                w("  %s\n" % o)
                k, args = terms.get(o) or parse_term(o)
                out_csv.writerow([name, t["type"], t["x"], t["y"], k, ",".join(args), 1])
            for arc in arcs:
                w("  arc %s\n" % arc)
                d, s = arc.split(" <- ")
                out_csv.writerow([name, t["type"], t["x"], t["y"], "ARC", d, s])
            for i in bad:
                w("  !mismatch %s (bit=%d) %s\n" % (ent[i]["name"], bits[i], " ".join(ent[i]["expr"])))
    if a.out:
        out_txt.write("".join(txt))
        out_txt.close()
        out_csv_f.close()
        # json.dumps uses the C encoder (json.dump does not); the text is the same
        with open(os.path.join(a.out, "decoded.json"), "w") as f:
            f.write(json.dumps({n: {"type": tiles[n]["type"], "x": tiles[n]["x"], "y": tiles[n]["y"],
                                    "terms": sorted(r[1])} for n, r in results.items()}))
    phase("output")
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
