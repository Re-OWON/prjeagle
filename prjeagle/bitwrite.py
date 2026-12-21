#!/usr/bin/env python3
"""Write a raw EG4X20 bitstream from frames + memory blocks (inverse of bitfile.py).

Stream layout (as TangDynasty writes it, checked against a stock file and a TD 5.0.3 rebuild):
  32 x FF, preamble CC55AA33
  f0 idcode, c2 cfg1, c3 cfg2, c7 frames, c8 mem frame size, c1 usercode, ca cfg_ca, c4 cfg_c4, f5
  device pre-load: 14 x (f1, f3 address, ec frames, 15 x 00)  -- fixed per device (eg4_preload.json)
  f1, ec 1259 frames (no new address: continues at frame address 6 from the last pre-load write)
  ed blocks (memory init; type 1 = PLL), f7 done, 32 x FF, tail of 00 bytes

Usage:
  bitwrite.py extract BITSTREAM params.json preload.json   (record params + pre-load from a bitstream)
  bitwrite.py write params.json preload.json frames.bin BRAMDIR out.bin [--compare ref.bin]
"""
import json
import os
import sys

from . import bitfile as A  # noqa: E402

FB = A.FRAME_BYTES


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
    P = json.load(open(params_f))
    pre = json.load(open(preload_f))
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
