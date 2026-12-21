"""Stream container rules of bitwrite: the zero tail length by PLL block count (0..4 blocks) and the cfg1 persist bit.

Data-free: the streams are written from zero frames; the rules themselves were checked on 663 vendor-built streams
(docs/bitstream-format.md "Tail"). The tail is read back from the written bytes, not from tail_zeros()."""
import contextlib
import io
import json
import os
import tempfile
import unittest

from prjeagle import bitfile as A
from prjeagle import bitwrite as W


def write_stream(pll_ids, header=(), tail=None):
    """Write a stream of zero frames with PLL blocks of the given ids (generated header, pre-load, tail); bytes."""
    with tempfile.TemporaryDirectory(prefix="prjeagle_test_") as d:
        return _write_stream(d, pll_ids, header, tail)


def _write_stream(d, pll_ids, header, tail):
    P = {"header": list(header), "mem_blocks": [[1, k, "pll"] for k in pll_ids]}
    if tail is not None:
        P["tail"] = tail
    json.dump(W.complete_params(P), open(os.path.join(d, "p.json"), "w"))
    open(os.path.join(d, "frames.bin"), "wb").write(bytes(A.N_FRAMES * A.FRAME_BYTES))
    os.mkdir(os.path.join(d, "bram"))
    out = os.path.join(d, "o.bin")
    with contextlib.redirect_stdout(io.StringIO()):
        W.write(os.path.join(d, "p.json"), "-", os.path.join(d, "frames.bin"), os.path.join(d, "bram"), out)
    return open(out, "rb").read()


def tail_of(stream):
    """The pad runs after the f7 done command, [(byte, length), ..]."""
    items = list(A.walk(stream))
    i = max(k for k, it in enumerate(items) if it.kind == "cmd" and it.a == A.OP_DONE)
    return [(it.a, it.b) for it in items[i + 1:] if it.kind == "pad"]


def header_word(stream, op):
    return next(it.c.hex() for it in A.walk(stream) if it.kind == "cmd" and it.a == op)


class Tail(unittest.TestCase):
    def test_one_ed_block_size_per_pll_block_not_written(self):
        self.assertEqual(W.ED_BYTES, 1162)
        self.assertEqual([W.tail_zeros(n) for n in range(5)], [4648, 3486, 2324, 1162, 0])

    def test_written_stream_tail_by_pll_block_count(self):
        # vendor streams seen: 0 blocks 89, 1 block 555, 2 blocks 18, 3 blocks 1 (ids 0,1,3), 4 blocks none; ids do not matter
        for ids, zeros in (([], 4648), ([0], 3486), ([3], 3486), ([0, 2], 2324), ([0, 1, 3], 1162), ([0, 1, 2, 3], 0)):
            with self.subTest(pll_ids=ids):
                want = [(0xFF, 32)] + ([(0, zeros)] if zeros else [])
                self.assertEqual(tail_of(write_stream(ids)), want)

    def test_stream_end_is_f7_then_tail(self):
        s = write_stream([1])
        self.assertTrue(s.endswith(b"\xff" * 32 + bytes(3486)))

    def test_params_tail_overrides(self):
        self.assertEqual(tail_of(write_stream([0], tail=[[0xFF, 32], [0, 100]])), [(0xFF, 32), (0, 100)])


class Persist(unittest.TestCase):
    def test_default_is_clear(self):
        self.assertEqual(header_word(write_stream([]), 0xC2), "69010500")

    def test_set_persist_sets_only_bit_12(self):
        h = W.full_header()
        on = dict(W.set_persist(h, True))
        self.assertEqual(on["cfg1"], "69011500")
        self.assertEqual({k: v for k, v in on.items() if k != "cfg1"}, {k: v for k, v in h if k != "cfg1"})
        self.assertEqual(dict(W.set_persist(W.set_persist(h, True), False)), dict(h))

    def test_none_leaves_the_header(self):
        h = W.full_header([["cfg1", "69011500"]])
        self.assertEqual(W.set_persist(h, None), h)

    def test_written_stream_carries_persist_with_a_valid_crc(self):
        s = write_stream([0], header=W.set_persist(W.full_header(), True))
        self.assertEqual(header_word(s, 0xC2), "69011500")
        self.assertEqual(sum(it.bad for it in A.walk(s)), 0)

    def test_persist_does_not_change_other_stream_bytes(self):
        a, b = write_stream([0, 2]), write_stream([0, 2], header=W.set_persist(W.full_header(), True))
        self.assertEqual(len(a), len(b))
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        self.assertTrue(all(i < 80 for i in diff), diff)     # cfg1 word (one byte) and its CRC16 only
        self.assertLessEqual(len(diff), 3)


if __name__ == "__main__":
    unittest.main()
