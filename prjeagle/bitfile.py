#!/usr/bin/env python3
"""Parse an Anlogic EG4 (Eagle) raw bitstream (the raw bitstream a vendor tool writes, or an update-image FPGA section).

Checks every CRC16 and prints a summary. Optionally dumps:
  frames.bin  - 1259 config frames x 488 bytes, ordered by frame address
  bram/       - one file per memory block (type_id.bin)

Format notes (based on prjtang libtang/src/Bitstream.cpp):
  - 0xFF padding, then preamble CC 55 AA 33
  - command blocks: op(1) flag(1) size(2 BE) payload(size-2) crc16(2)
      f0 device id, c2/c3 cfg, c7 frames, c8 mem frame size, c1 usercode,
      ca/c4 cfg, f5, f1 reset crc, f3 frame address (one-hot bitmask), f7 done
  - ec f0 NNNN: write NNNN consecutive frames starting at the f3 address;
      each frame = 488 data bytes + crc16 + 4 zero bytes
      (crc of the first frame also covers the 4 header bytes)
  - ed TTTT II: memory block, 1152 bytes + crc16 + 4 pad (type 1 = PLL per prjtang)
  - CRC16: poly 0x8005, init 0, bitwise, finalised by pushing 16 zero bits
"""
import argparse
import collections
import os
import sys

FRAME_BYTES = 488   # 3904 bits
MEM_BYTES = 1152    # 9216 bits
N_FRAMES = 1259
PREAMBLE = bytes.fromhex("cc55aa33")
# the header commands in stream order (after the preamble, before f5): field name -> op. The one table of bitwrite
# (extract, write) and this module's summary.
HEADER_OPS = {"idcode": 0xF0, "cfg1": 0xC2, "cfg2": 0xC3, "frames": 0xC7, "mem_frame": 0xC8, "usercode": 0xC1,
              "cfg_ca": 0xCA, "cfg_c4": 0xC4}
OP_DONE = 0xF7

DEVICES = {  # from prjtang devices.json
    0x00014C35: "EG4X20BG256 / EG4X15BG256",
    0x0A014C35: "EG4S20BG256",
    0x08014C35: "EG4A20BG256",
}


def _crc(data, c=0):
    for v in data:
        for i in range(7, -1, -1):
            f = c >> 15
            c = ((c << 1) | ((v >> i) & 1)) & 0xFFFF
            if f:
                c ^= 0x8005
    return c


def crc16(data):
    c = _crc(data)
    for _ in range(16):
        f = c >> 15
        c = (c << 1) & 0xFFFF
        if f:
            c ^= 0x8005
    return c


class Item(collections.namedtuple("Item", "kind a b c off end bad")):
    """One stream item of walk(): kind, the three kind-specific fields a b c, the byte range off..end it occupies
    in the stream and `bad` = the number of CRC16 mismatches inside it.
      kind "pad"  a = pad byte (FF / 00 / EE), b = run length, c = None
      kind "cmd"  a = op, b = flag byte, c = body (payload without CRC)
      kind "ec"   a = frame address of the first frame (last f3 write, None before any), b = flag byte, c = [frames]
      kind "ed"   a = memory block type, b = block id, c = the 1152 data bytes"""
    __slots__ = ()


def walk(d):
    """The one tokenizer of the command stream (parse and bitwrite.extract
    are built on it): yield an Item per pad run / command / ec frame block / ed memory block after the preamble."""
    q = d.find(PREAMBLE)
    if q < 0:
        raise ValueError("preamble not found")
    q += 4
    addr = None
    while q < len(d):
        op = d[q]
        if op in (0xFF, 0x00, 0xEE):
            s = q
            while q < len(d) and d[q] == op:
                q += 1
            yield Item("pad", op, q - s, None, s, q, 0)
            continue
        if op == 0xEC:
            n = int.from_bytes(d[q + 2:q + 4], "big")
            p = q + 4
            frs = []
            bad = 0
            for k in range(n):
                fb = d[p:p + FRAME_BYTES]
                exp = int.from_bytes(d[p + FRAME_BYTES:p + FRAME_BYTES + 2], "big")
                bad += (crc16(d[q:p + FRAME_BYTES]) if k == 0 else crc16(fb)) != exp   # the first frame's CRC covers the 4 header bytes
                frs.append(fb)
                p += FRAME_BYTES + 6
            yield Item("ec", addr, d[q + 1], frs, q, p, bad)
            q = p
            continue
        if op == 0xED:
            e = q + 4 + MEM_BYTES
            bad = crc16(d[q:e]) != int.from_bytes(d[e:e + 2], "big")
            yield Item("ed", int.from_bytes(d[q + 1:q + 3], "big"), d[q + 3], d[q + 4:e], q, e + 6, int(bad))
            q = e + 6
            continue
        size = int.from_bytes(d[q + 2:q + 4], "big")
        body = d[q + 4:q + 2 + size]
        bad = crc16(d[q:q + 2 + size]) != int.from_bytes(d[q + 2 + size:q + 4 + size], "big")
        if op == 0xF3:
            bits = int.from_bytes(body, "big")
            addr = [len(body) * 8 - 1 - i for i in range(len(body) * 8) if bits >> i & 1][0]
        yield Item("cmd", op, d[q + 1], body, q, q + 4 + size, int(bad))
        q += 4 + size


def parse(d):
    """Walk the stream: CRC errors counted, frames by frame address, memory blocks, header commands (op, body)."""
    if PREAMBLE not in d:
        raise ValueError("preamble not found")
    res = {"cmds": [], "frames": {}, "mem": [], "crc_errors": 0, "ops": collections.Counter()}
    res["end"] = d.find(PREAMBLE) + 4
    for it in walk(d):
        res["end"] = it.end
        if it.kind == "pad":
            continue
        res["crc_errors"] += it.bad
        if it.kind == "ec":
            res["ops"][0xEC] += 1
            for k, fb in enumerate(it.c):
                res["frames"][it.a + k] = fb
        elif it.kind == "ed":
            res["ops"][0xED] += 1
            res["mem"].append((it.a, it.b, it.c))
        else:
            res["ops"][it.a] += 1
            if it.a not in (0xF1, 0xF3, 0xF5):
                res["cmds"].append((it.a, it.c))
    return res


def byte_diff(a, b):
    """Byte compare of two images: (number of differing bytes incl. the length difference, offset of the first
    differing byte or None). The one byte-diff summary of bitwrite.py --compare."""
    n = sum(1 for x, y in zip(a, b) if x != y) + abs(len(a) - len(b))
    return n, next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), None)


def header_word(data, op):
    """The Item of the first header command `op` (a 32-bit word: 4 payload bytes + CRC16), searched in the first 256 bytes."""
    for it in walk(data):
        if it.off >= 256:
            break
        if it.kind == "cmd" and it.a == op:
            if len(it.c) != 4:
                raise ValueError("command 0x%02X is not a 32-bit word" % op)
            return it
    raise ValueError("command 0x%02X not found in the header" % op)


def set_word(data, op, value):
    """Replace the 32-bit payload of header command `op` and fix its CRC16."""
    it = header_word(data, op)
    b = bytearray(data)
    b[it.off + 4:it.off + 8] = value.to_bytes(4, "big")
    b[it.off + 8:it.off + 10] = crc16(bytes(b[it.off:it.off + 8])).to_bytes(2, "big")
    return bytes(b)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bitstream", help="raw EG4 bitstream (fpga.bin)")
    ap.add_argument("--dump", metavar="DIR", help="write frames.bin and bram/ here")
    a = ap.parse_args()
    d = open(a.bitstream, "rb").read()
    r = parse(d)
    names = {op: name for name, op in HEADER_OPS.items()}
    names[OP_DONE] = "done"
    for op, body in r["cmds"]:
        val = int.from_bytes(body, "big") if body else 0
        extra = ""
        if op == HEADER_OPS["idcode"]:
            extra = "  (" + DEVICES.get(val, "unknown") + ")"
        if op == HEADER_OPS["frames"]:
            extra = "  (%d frames x %d bits)" % (val >> 16, (val & 0xFFFF) * 8)
        print("%-10s 0x%08x%s" % (names.get(op, hex(op)), val, extra))
    fr = r["frames"]
    setbits = sum(bin(int.from_bytes(f, "big")).count("1") for f in fr.values())
    print("frames     %d written (addr %d..%d), %d config bits set (%.1f%%)"
          % (len(fr), min(fr), max(fr), setbits, 100 * setbits / (len(fr) * FRAME_BYTES * 8)))
    used = [(t, i) for t, i, m in r["mem"] if any(m)]
    print("mem blocks %d, non-empty: %s" % (len(r["mem"]), ", ".join("type%d/id%d" % u for u in used) or "none"))
    print("crc errors %d, parsed %d of %d bytes" % (r["crc_errors"], r["end"], len(d)))
    if a.dump:
        os.makedirs(os.path.join(a.dump, "bram"), exist_ok=True)
        for f_ in os.listdir(os.path.join(a.dump, "bram")):   # an older dump's blocks in a reused dir must not be decoded
            os.remove(os.path.join(a.dump, "bram", f_))
        lo = min(fr)
        with open(os.path.join(a.dump, "frames.bin"), "wb") as f:
            for i in range(lo, lo + N_FRAMES):
                f.write(fr.get(i, bytes(FRAME_BYTES)))
        for t, i, m in r["mem"]:
            open(os.path.join(a.dump, "bram", "t%d_id%03d.bin" % (t, i)), "wb").write(m)
        print("dumped to", a.dump)
    sys.exit(1 if r["crc_errors"] else 0)


if __name__ == "__main__":
    main()
