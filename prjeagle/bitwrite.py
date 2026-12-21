#!/usr/bin/env python3
"""Write a raw EG4X20 bitstream from frames + memory blocks (inverse of bitfile.py).

Stream layout (docs/bitstream-format.md):
  32 x FF, preamble CC55AA33
  f0 idcode, c2 cfg1, c3 cfg2, c7 frames, c8 mem frame size, c1 usercode, ca cfg_ca, c4 cfg_c4, f5
  pre-load: 14 x (f1, f3 address, ec frames, 15 x 00), fixed per device and package
  f1, ec 1259 frames (no new address: continues at frame address 6 from the last pre-load write)
  ed blocks (memory init; type 1 = PLL), f7 done, 32 x FF, tail of 00 bytes

Header words, lead-in, tail and the EG4X20 BG256 pre-load are generated from the documented fields below
(complete_params, default_preload). A params / pre-load file overrides them; extract writes both from a
bitstream (e.g. one the user built with their own vendor tool install, for another package).

Usage:
  bitwrite.py extract BITSTREAM params.json preload.json   (record params + pre-load from a bitstream)
  bitwrite.py write PARAMS PRELOAD frames.bin BRAMDIR out.bin [--compare ref.bin]
  PARAMS / PRELOAD = "-": generated defaults (no file)
"""
import json
import os
import sys

from . import bitfile as A  # noqa: E402

FB = A.FRAME_BYTES


# Generated stream fields (docs/bitstream-format.md "Generated defaults"). Header words in stream order;
# cfg2 bits 23..26 (PLL enable) and bit 0 (multiboot enable) are clear here, the bitstream generator sets them.
IDCODE_EG4X20 = 0x00014C35
LEAD_FF = 32
TAIL_FF = 32
DEFAULT_HEADER = [
    ("idcode", IDCODE_EG4X20),
    ("cfg1", 0x69010500),                  # bit 12 (persist) clear; other bits constant in every stream we know
    ("cfg2", 0xD0304BB0),                  # bits 23..26 and 0 design-dependent, the rest constant
    ("frames", A.N_FRAMES << 16 | FB),
    ("mem_frame", A.MEM_BYTES),
    ("usercode", 0x00000000),              # design id: user choice
    ("cfg_ca", 0x00000000),
    ("cfg_c4", 0x00000038),
]
ED_BYTES = 4 + A.MEM_BYTES + 2 + 4         # one ed block with CRC and pad: 1162
N_PLL = 4
CFG1_PERSIST = 1 << 12                     # cfg1 bit 12: config pins stay config pins in user mode (docs/bitstream-format.md)

# Pre-load of the EG4X20 in the BG256 package: (f3 frame address, set bits of each frame written there).
# Bit p = file bit p of the frame (byte p // 8, MSB first). Purpose unknown (docs/bitstream-format.md "Pre-load").
PRELOAD_EG4X20_BG256 = [
    (1262, [[751, 946, 1083, 1329, 1362, 1407, 1440, 1491, 1524, 1602]]),
    (959, [[13]]),
    (928, [[11], [37]]),
    (835, [[11], [37]]),
    (526, [[37]]),
    (6, [[1083, 1407]]),
    (1263, [[937, 1338, 1431, 1500, 1593],
            [751, 760, 946, 1083, 1092, 1329, 1353, 1362, 1407, 1416, 1440, 1491, 1515, 1524, 1602]]),
    (960, [[3]]),
    (930, [[16]]),
    (928, [[11, 15]]),
    (837, [[16]]),
    (835, [[11, 15]]),
    (527, [[15]]),
    (6, [[1083, 1092, 1407, 1416]]),
]


def default_preload(idcode=IDCODE_EG4X20):
    """The generated pre-load in the preload.json form ([{addr, frames: [hex]}])."""
    if idcode != IDCODE_EG4X20:
        raise SystemExit("no generated pre-load for idcode %08x (known: EG4X20 BG256, %08x); pass a pre-load file "
                         "(bitwrite.py extract) from a stream of that device and package" % (idcode, IDCODE_EG4X20))
    out = []
    for addr, frames in PRELOAD_EG4X20_BG256:
        fr = []
        for bits in frames:
            b = bytearray(FB)
            for p in bits:
                b[p // 8] |= 0x80 >> (p % 8)
            fr.append(bytes(b).hex())
        out.append({"addr": addr, "frames": fr})
    return out


def tail_zeros(n_pll):
    """Zero tail length: one ed block size per PLL block not written (fits every stream we know)."""
    return ED_BYTES * (N_PLL - n_pll)


def set_persist(header, persist):
    """header ([key, hex] pairs) with cfg1 bit 12 set (persist True) or cleared (False); None leaves the header as it is.
    The vendor tool sets the bit exactly when asked for it (bitgen option persist_bit:1), the design plays no part."""
    if persist is None:
        return header
    def cfg1(v):
        return "%08x" % ((int(v, 16) & ~CFG1_PERSIST) | (CFG1_PERSIST if persist else 0))
    return [[k, cfg1(v) if k == "cfg1" else v] for k, v in header]


def full_header(header=()):
    """The 8 header words in stream order: given [key, hex] pairs override the generated values."""
    given = dict(header)
    unknown = set(given) - {k for k, _ in DEFAULT_HEADER}
    if unknown:
        raise SystemExit("unknown header fields %s" % sorted(unknown))
    return [[k, given.get(k, "%08x" % v)] for k, v in DEFAULT_HEADER]


def complete_params(P):
    """Fill what a params dict leaves out with the generated fields (header, lead-in, memory block list, tail)."""
    P = dict(P)
    P["header"] = full_header(P.get("header", ()))
    P.setdefault("lead_ff", LEAD_FF)
    P.setdefault("mem_blocks", [])
    if "tail" not in P:
        n_pll = len({m[1] for m in P["mem_blocks"] if m[0] == 1})
        P["tail"] = [[0xFF, TAIL_FF], [0, tail_zeros(n_pll)]]
    return P


def load_params(params_f):
    """A params file, or the generated defaults for "-"."""
    return complete_params({} if params_f == "-" else json.load(open(params_f)))


def load_preload(preload_f, idcode=IDCODE_EG4X20):
    """A pre-load file, or the generated pre-load for "-"."""
    return default_preload(idcode) if preload_f == "-" else json.load(open(preload_f))


def cmd(op, payload, flag=0):
    size = len(payload) + 2
    blk = bytes([op, flag]) + size.to_bytes(2, "big") + payload
    return blk + A.crc16(blk).to_bytes(2, "big")


def f3(addr):
    v = 1 << (158 * 8 - 1 - addr)          # 158-byte one-hot mask (size field 160 includes the CRC)
    return cmd(0xF3, v.to_bytes(158, "big"))


def ec(frames, flag=0xF0):
    hdr = bytes([0xEC, flag]) + len(frames).to_bytes(2, "big")
    out = bytearray(hdr)
    for k, fr in enumerate(frames):
        c = A.crc16(hdr + fr) if k == 0 else A.crc16(fr)
        out += fr + c.to_bytes(2, "big") + bytes(4)
    return bytes(out)


def ed(typ, bid, data):
    hdr = bytes([0xED]) + typ.to_bytes(2, "big") + bytes([bid])
    return hdr + data + A.crc16(hdr + data).to_bytes(2, "big") + bytes(4)


def split(d):
    """(params, pre-load) of a bitstream: the header words, lead-in, memory block kinds and tail pad (the write() input
    params.json) and the device pre-load frame writes (eg4_preload.json)."""
    names = {op: name for name, op in A.HEADER_OPS.items()}
    items = list(A.walk(d))
    params = {"lead_ff": d.find(A.PREAMBLE), "header": [], "mem_blocks": [], "tail": []}
    pre = []
    for it in items:
        if it.kind == "cmd" and it.a in names:
            params["header"].append([names[it.a], it.c.hex()])
        if it.kind == "ec" and len(it.c) < 100:
            pre.append({"addr": it.a, "frames": [f.hex() for f in it.c]})
        if it.kind == "ed":
            params["mem_blocks"].append([it.a, it.b, "pll" if it.a == 1 else ("zero" if not any(it.c) else "data")])
    i = max(k for k, it in enumerate(items) if it.kind == "cmd" and it.a == A.OP_DONE)
    params["tail"] = [[it.a, it.b] for it in items[i + 1:] if it.kind == "pad"]
    return params, pre


def extract(src, params_out, preload_out):
    params, pre = split(open(src, "rb").read())
    json.dump(params, open(params_out, "w"), indent=1)
    json.dump(pre, open(preload_out, "w"))
    print("header %d cmds, pre-load %d writes, %d memory blocks" % (len(params["header"]), len(pre), len(params["mem_blocks"])))


def write(params_f, preload_f, frames_f, bramdir, out, compare=None):
    P = load_params(params_f)
    pre = load_preload(preload_f, int(dict(P["header"])["idcode"], 16))
    s = bytearray(b"\xff" * P["lead_ff"]) + A.PREAMBLE
    for k, v in P["header"]:
        s += cmd(A.HEADER_OPS[k], bytes.fromhex(v))
    s += cmd(0xF5, b"\x00\x00")
    for w in pre:
        s += cmd(0xF1, b"\x00\x00") + f3(w["addr"]) + ec([bytes.fromhex(f) for f in w["frames"]]) + bytes(15)
    raw = open(frames_f, "rb").read()
    s += cmd(0xF1, b"\x00\x00") + ec([raw[i * FB:(i + 1) * FB] for i in range(A.N_FRAMES)]) + bytes(15)
    for typ, bid, kind in P["mem_blocks"]:
        p = os.path.join(bramdir, "t%d_id%03d.bin" % (typ, bid))
        data = open(p, "rb").read() if os.path.exists(p) else bytes(A.MEM_BYTES)
        s += ed(typ, bid, data)
    s += cmd(0xF7, b"\x00\x00")
    for b, n in P["tail"]:
        s += bytes([b]) * n
    open(out, "wb").write(s)
    print("wrote %s, %d bytes" % (out, len(s)))
    if compare:
        r = open(compare, "rb").read()
        diff, first = A.byte_diff(s, r)
        print("vs %s: %s (%d differing bytes, first at %s, lengths %d/%d)" % (
            compare, "BYTE-IDENTICAL" if diff == 0 else "different", diff, first, len(s), len(r)))


def main():
    if len(sys.argv) >= 5 and sys.argv[1] == "extract":
        extract(*sys.argv[2:5])
    elif len(sys.argv) >= 7 and sys.argv[1] == "write":
        cmpf = sys.argv[sys.argv.index("--compare") + 1] if "--compare" in sys.argv else None
        write(*sys.argv[2:7], compare=cmpf)
    else:
        print(__doc__)
        return 1


if __name__ == "__main__":
    sys.exit(main())
