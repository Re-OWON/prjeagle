"""Reader for the obfuscated TD architecture file arch/<chip>.db.

The file is line-oriented text. Numbers are stored in clear; names are stored with a running
Vigenere-style shift over the printable range 0x20..0x7c, keyed by a word on the first line. The key
position advances once per encoded character and runs over the whole file. A '!' escapes the next
character (taken literally, one key step for the pair).

The reader walks the file section by section (layout below) and produces:

  text      the plain-text rendering of the whole file, one output line per input line, names decoded
            (bit expressions: one token per line) -> db file arch.txt
  bits      bit database per bitstream cell type (section "bcc_info") -> db files bits/<type>.json
  tilegrid  tile instances with their frame/bit origin (section "bil_info") -> db file tilegrid.json

Section order (counts on header lines drive the walk):
  key line; per architecture: name, grid header, element tables; routing (wires and pips);
  models; architecture table (pads); pack xml; TimingLib; optional pcie/serdes; bcc_info; bil_info;
  bel type names; trailing property lines up to the foot marker.

The layout knowledge follows Project Tang's tools/unlogic.py (ISC, Copyright (C) 2018 The Project Tang
Authors); this is an independent restructured implementation producing the same output.
"""
import json
import os

PRINT_LO = 0x20
SHIFT_SPAN = 0x5D
ESCAPE = 0x21

# opcode -> token of a bit expression (infix "expr" and postfix "rpn"); codes >= 10 are operand letters
OPCODES = {0: "FALSE", 1: "TRUE", 2: "?", 3: "(", 4: ")", 5: "+", 6: "?", 7: "*", 8: "~", 9: "?"}

# fixed site lists per tile type (tilegrid "sites")
SITES = {
    "plb": [("slice0", "mslice"), ("slice1", "mslice"), ("slice2", "lslice"), ("slice3", "lslice")],
    "emb_slice": [("emb%d" % i, "emb") for i in range(4)] + [("fifo%d" % i, "fifo") for i in range(4)],
    "emb32k": [("emb32k0", "emb32k"), ("emb32k1", "emb32k")],
    "dsp": [("mult%d" % i, "mult18") for i in range(4)],
    "config": [("config", "config")],
    "osc": [("osc", "osc")],
    "pwrmnt": [("pwrmnt", "pwrmnt")],
    "pll_matrix": [("pll", "pll")],
}


def tile_sites(ttype):
    if ttype.startswith("iol_pair"):
        s = [("pad%d" % i, "iol") for i in range(2)]
    elif ttype.startswith("iol_quad"):
        s = [("pad%d" % i, "iol") for i in range(4)]
    else:
        s = SITES.get(ttype, [])
    return [{"name": n, "type": t} for n, t in s]


def opcode_token(code):
    return chr(55 + code) if code >= 10 else OPCODES[code]


class FormatError(Exception):
    pass


def check(cond, what):
    if not cond:
        raise FormatError(what)


class Reader:
    def __init__(self, fp):
        self.fp = fp
        self.key = ""
        self.kpos = 0
        self.text = []

    # ---------------------------------------------------------------- low level
    def unshift(self, s):
        out = []
        i = 0
        n = len(self.key)
        while i < len(s):
            c = ord(s[i])
            k = ord(self.key[self.kpos]) if n else 0
            self.kpos = self.kpos + 1 if self.kpos + 1 < n else 0
            if c == ESCAPE:
                i += 1
                out.append(s[i])
            else:
                z = c - k
                if c < k:
                    z += SHIFT_SPAN
                if z < PRINT_LO:
                    z += SHIFT_SPAN
                out.append(" " if c == PRINT_LO else chr(z))
            i += 1
        return "".join(out)

    def fields(self, enc=(), enc_all_but=None):
        """Read one line; decode the fields at positions enc (or all but enc_all_but)."""
        f = self.fp.readline().split()
        if enc_all_but is not None:
            idx = [i for i in range(len(f)) if i not in enc_all_but]
        else:
            idx = enc
        for i in idx:
            f[i] = self.unshift(f[i])
        return f

    def line(self, enc=(), enc_all_but=None, echo=True):
        f = self.fields(enc, enc_all_but)
        if echo:
            self.text.append(" ".join(f))
        return f

    def ints(self, enc=()):
        return self.line(enc)

    def blank(self):
        check(len(self.line()) == 0, "expected an empty line")

    def wire_block(self):
        """Header 'a b c d n' + n lines with all fields but #1 encoded."""
        h = self.line()
        for _ in range(int(h[4])):
            self.line(enc_all_but=[1])
        return h

    def zero_wire_block(self):
        h = self.wire_block()
        check(h[:4] == ["0", "0", "0", "0"], "wire block header not zero")

    # ---------------------------------------------------------------- sections
    def read(self):
        f = self.line()
        self.key = f[1]
        narch = int(f[2])
        ph1 = self.key == "ph1_100"
        for _ in range(narch):
            self.line(enc=[0])
        for _ in range(narch):
            self.arch_section()
        self.routing(ph1)
        self.models()
        n = int(self.line()[0])                              # architecture (pad) table
        for _ in range(n):
            self.line(enc_all_but=[0])
        h = self.line()                                       # pack xml
        check(h[0] == "pack", "pack section")
        for _ in range(int(h[1])):
            self.line(enc=[0])
        check(self.line()[0] == "kcap", "kcap marker")
        self.timinglib()
        self.optional_pcie_serdes()
        bits = self.bcc_info()
        tiles = self.bil_info()
        return bits, tiles

    def arch_section(self):
        self.line(enc=[0, 1, 2, 3, 4, 5])
        self.line()
        cnt = self.line()
        for j in range(5):
            for _ in range(int(cnt[j])):
                self.line(enc=[0])
        self.line()
        self.line()
        num = self.line()
        for j in range(4):
            if int(num[j]):
                self.line(enc=[1 + 2 * k for k in range(int(num[j]))])
        n_el = self.line()
        el = self.line()
        check(int(n_el[0]) == len(el), "element count")
        self.line()
        self.line()
        blk = self.line()
        for _ in range(int(blk[1])):
            b = self.line()
            for j in range(3, 49):
                check(int(self.line()[0]) == j, "block row index")
                self.line()
                self.line()
                cnt = self.line()
                for c in range(5):
                    for _ in range(int(cnt[c])):
                        self.line(enc=[0])
            for _ in range(int(b[8])):
                self.line()

    def routing(self, ph1):
        h = self.line()
        for _ in range(int(h[0])):
            self.wire_block()
        for _ in range(16):
            self.zero_wire_block()
        for i in range(int(h[1])):
            idx = int(self.line()[0])
            check(idx in (i, i + 1), "pip group index")
            self.zero_wire_block()
        for _ in range(19 if ph1 else 9):
            self.zero_wire_block()
        if ph1:
            for _ in range(2):
                self.line()
                for _ in range(2):
                    self.line()
                    self.zero_wire_block()
            for _ in range(5):
                self.zero_wire_block()
            n = int(self.line()[0])
            for _ in range(n):
                self.line(enc=[0])

    def models(self):
        n = int(self.line()[0])
        for _ in range(n):
            self.line(enc=[0])
        for _ in range(n):
            m = self.line()
            for _ in range(int(m[1])):
                p = self.line()
                for _ in range(int(p[1])):
                    q = self.line(enc=[0])
                    k = int(q[2])
                    if k in (1, 2, 3):
                        self.line(enc=[1, 5, 9][:k])
                    else:
                        self.text.append(self.text[-1])      # no detail line: header echoed twice

    def timinglib(self):
        h = self.line(enc=[0])
        check(h[0] == "TimingLib", "TimingLib header")
        for _ in range(int(h[1])):                            # cell arcs
            self.line(enc=[0, 1])
            self.line()
            self.line()
        for _ in range(int(h[2])):                            # routing classes
            self.line(enc=[0, 1])
            self.line()
            self.line()
            self.line()
        for _ in range(int(h[3])):                            # derate tables
            d = self.line(enc=[0])
            self.line()
            self.line()
            for _ in range(int(d[4])):
                self.line(enc=[0])
                self.line()
            self.blank()

    def optional_pcie_serdes(self):
        f = self.fp.readline().split()
        if not f:
            self.text.append("")
            return
        f[0] = self.unshift(f[0])
        self.text.append(" ".join(f))
        for _ in range(int(f[1])):                            # pcie
            self.line(enc=[0])
        s = self.line(enc=[0])                                # serdes
        for _ in range(int(s[1])):
            self.line(enc=[0])
        self.blank()

    def expr_tokens(self, n):
        out = []
        for _ in range(n):
            t = opcode_token(int(self.fields()[0]))
            self.text.append(t)
            out.append(t)
        self.blank()
        return out

    def bcc_info(self):
        h = self.line(enc=[0])
        check(h[0] == "bcc_info", "bcc_info header")
        bits = {}
        for _ in range(int(h[1])):
            c = self.line(enc=[0])
            entries = []
            for _ in range(int(c[3])):
                u = self.line(enc=[0, 1])
                e = {"name": u[0], "type": u[1], "frame": int(u[2]), "bit": int(u[3]),
                     "xoff": int(u[4]), "yoff": int(u[5]), "map_wire_arc": int(u[6]), "remap": int(u[7]),
                     "pll_info": int(u[8]), "cnt": int(u[11]), "expr": [], "rpn": [], "data": {}}
                for k in (6, 7, 8):
                    check(u[k] in ("0", "1"), "bit flag")
                check(int(u[7]) == (0 if u[1] == "NONE" else 1), "remap flag")
                n_expr, n_rpn, n_data = int(u[9]), int(u[10]), int(u[11])
                e["expr"] = self.expr_tokens(n_expr)
                e["rpn"] = self.expr_tokens(n_rpn)
                for _ in range(n_data):
                    d = self.fields(enc=[1])
                    letter = chr(55 + int(d[0]))
                    self.text.append(letter + " " + d[1])
                    e["data"][letter] = d[1]
                self.blank()
                entries.append(e)
            bits[c[0]] = entries
            self.blank()
        self.blank()
        return bits

    def bil_info(self):
        h = self.line(enc=[0])
        check(h[0] == "bil_info", "bil_info header")
        ncol, nrow, n_inst, n_beltype = int(h[1]), int(h[2]), int(h[7]), int(h[8])
        tiles = {}
        total = 0
        for _ in range(nrow * ncol):
            g = self.line()
            x, y, n = int(g[0]), int(g[1]), int(g[2])
            total += n
            for _ in range(n):
                u = self.line(enc=[0, 1])
                check(int(u[2]) == x and int(u[3]) == y, "tile position")
                t = {"type": u[1], "x": x, "y": y, "rows": int(u[4]), "cols": int(u[5]),
                     "start_frame": int(u[6]), "start_bit": int(u[7]), "flag": int(u[8]),
                     "sites": tile_sites(u[1])}
                if t["flag"] == 0:
                    check(u[4:8] == ["0", "0", "0", "0"], "flagless tile with frame data")
                tiles[u[0]] = t
                self.blank()
        check(total == n_inst, "tile instance count")
        self.blank()
        for _ in range(n_beltype):
            self.line(enc=[0])
        self.blank()
        while True:
            f = self.line(enc=[0])
            if f[0] in ("power%%20no", "FOOT_IOB"):
                break
        self.line()
        return tiles


def read_arch(path):
    """Decode arch/<chip>.db -> (text lines, bits {type: [entries]}, tilegrid {instance: tile})."""
    with open(path, encoding="ascii") as fp:
        r = Reader(fp)
        bits, tiles = r.read()
    return r.text, bits, tiles


def write_db(text, bits, tiles, out_dir):
    """Write arch.txt, tilegrid.json and bits/<type>.json (JSON layout: indent 4, insertion order)."""
    os.makedirs(os.path.join(out_dir, "bits"), exist_ok=True)
    with open(os.path.join(out_dir, "arch.txt"), "w", encoding="ascii") as f:
        f.write("\n".join(text) + "\n")
    for name, entries in bits.items():
        with open(os.path.join(out_dir, "bits", name + ".json"), "w") as f:
            json.dump(entries, f, indent=4)
    with open(os.path.join(out_dir, "tilegrid.json"), "w") as f:
        json.dump(tiles, f, indent=4)
