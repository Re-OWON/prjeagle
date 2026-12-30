"""prjeagle.uarch_timing on a synthetic chipdb meta carrying pip_class_idx."""
import contextlib
import io
import json
import os
import tempfile
import unittest

from prjeagle import uarch_timing
from tests import synthetic


class PadNorm(unittest.TestCase):
    def test_pull_and_tsmux_leave_the_signature(self):
        with contextlib.redirect_stdout(io.StringIO()):
            res = uarch_timing.pad_norm(synthetic.IOPATH, 4)
        # PULLUP / NONE and TSMUX 0 / INV collapse to one key; the VCCIO=1.8 group is left out
        pads = [k for k in res if k.startswith("PAD\t")]
        self.assertEqual(pads, ["PAD\tIOTYPE=LVCMOS33\tdo\tpad"])
        self.assertEqual(res[pads[0]], [40, 41, 42])

    def test_a_bank_voltage_that_the_iotype_names_leaves_the_signature(self):
        # LVCMOS25 in a 2.5 V bank is served without the term, else nextpnr has no delay for such a pad; a pad in a
        # bank of another voltage than its IOTYPE has other delays: left out and counted
        tab = {"PAD\tDRIVE=4;IOTYPE=LVCMOS25;TSMUX=0|INV;VCCIO=2.5\tdo[0]\topad": [5790, 6077, 6077],
               "PAD\tDRIVE=4;IOTYPE=LVCMOS33;TSMUX=0|INV;VCCIO=2.5\tdo[0]\topad": [99, 99, 99]}
        with contextlib.redirect_stdout(io.StringIO()) as log:
            res = uarch_timing.pad_norm(tab, 4)
        self.assertEqual(res, {"PAD\tDRIVE=4;IOTYPE=LVCMOS25\tdo[0]\topad": [5790, 6077, 6077]})
        self.assertIn("PAD keys: 2 -> 1 after PULLMODE/TSMUX merge, 1 VCCIO-tagged left out", log.getvalue())

    def test_lvcmos25_of_a_3v3_bank_is_named_lvcmos33(self):
        # without it both keys become the same one with two values: refused, or the 3.3 V pad has no delay
        tab = {"PAD\tDRIVE=4;IOTYPE=LVCMOS25;TSMUX=0|INV;VCCIO=2.5\tdo[0]\topad": [5790, 6077, 6077],
               "PAD\tDRIVE=4;IOTYPE=LVCMOS25;TSMUX=0|INV\tdo[0]\topad": [1, 2, 3]}
        with contextlib.redirect_stdout(io.StringIO()):
            res = uarch_timing.pad_norm(tab, 4)
        self.assertEqual(res, {"PAD\tDRIVE=4;IOTYPE=LVCMOS25\tdo[0]\topad": [5790, 6077, 6077],
                               "PAD\tDRIVE=4;IOTYPE=LVCMOS33\tdo[0]\topad": [1, 2, 3]})

    def test_shipped_slow_output_has_one_delay_per_bank_voltage(self):
        # the 2.5 V value under the plain name would time every slow output of a 3.3 V bank 0.8 ns too late
        with open(os.path.join(os.path.dirname(uarch_timing.__file__), "data", "eg4x20", "eg4_iopath.json")) as h:
            tab = json.load(h)
        key = "PAD\tDRIVE=4;IOTYPE=%s;MODE=OUT%s\tdo[0]\topad"
        self.assertEqual(tab[key % ("LVCMOS25", ";PULLMODE=NONE;TSMUX=0|INV")], [5010, 5265, 5265])
        self.assertEqual(tab[key % ("LVCMOS25", ";PULLMODE=NONE;TSMUX=0|INV;VCCIO=2.5")], [5790, 6077, 6077])
        with contextlib.redirect_stdout(io.StringIO()):
            res = uarch_timing.pad_norm(tab, 4)
        self.assertEqual(res[key % ("LVCMOS33", "")], [5010, 5265, 5265])
        self.assertEqual(res[key % ("LVCMOS25", "")], [5790, 6077, 6077])

    def test_merged_keys_that_disagree_are_refused(self):
        tab = {"PAD\tIOTYPE=X;PULLMODE=UP\tdo\tpad": [1, 2, 3], "PAD\tIOTYPE=X;PULLMODE=NONE\tdo\tpad": [1, 2, 4]}
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            uarch_timing.pad_norm(tab, 4)


class Main(unittest.TestCase):
    def run_main(self):
        tmp = tempfile.TemporaryDirectory(prefix="prjeagle-test-")
        self.addCleanup(tmp.cleanup)
        d = tmp.name
        db, meta, iop = synthetic.write_db(d), synthetic.write_meta(d), synthetic.write_iopath(d)
        out = os.path.join(d, "td_timing.txt")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            uarch_timing.main([db, meta, iop, "-o", out])
        with open(out) as f:
            return f.read().splitlines(), buf.getvalue()

    def test_pip_class_lines_follow_the_meta_index(self):
        lines, log = self.run_main()
        p = {l.split()[2]: l for l in lines if l.startswith("P ")}
        self.assertEqual(len(p), len(synthetic.PIP_CLASS_IDX))
        # sorted by index; <idx> <name> <nbuckets> then (breakpoint rmin rmax fmin fmax) per bucket + the unlimited row
        self.assertEqual([l.split()[1] for l in lines if l.startswith("P ")],
                         [str(i) for i in range(len(synthetic.PIP_CLASS_IDX))])
        self.assertEqual(p["q_x0"], "P 0 q_x0 3 1 10 20 11 21 3 30 40 31 41 -1 30 40 31 41")
        self.assertEqual(p["ZERO"], "P 1 ZERO 1 -1 0 0 0 0")
        self.assertEqual(p["SPINE"], "P 2 SPINE 1 -1 6 8 10 12")           # vpbx_gclk + hspx_vpbx
        self.assertEqual(p["SPINE_C"], "P 3 SPINE_C 1 -1 5 6 7 8")
        self.assertEqual(p["FFD_F"], "P 4 FFD_F 1 -1 100 110 101 111")
        self.assertEqual(p["FFD_MI"], "P 5 FFD_MI 1 -1 200 210 201 211")
        self.assertEqual(p["FFD_FX"], "P 6 FFD_FX 1 -1 300 310 301 311")
        self.assertEqual(p["gclk:vpbx_gclk"], "P 7 gclk:vpbx_gclk 1 -1 5 6 7 8")
        self.assertEqual(p["no_such_class"], "P 8 no_such_class 1 -1 0 0 0 0")
        self.assertIn("no timing for pip class no_such_class (index 8)", log)

    def test_iopath_lines_and_counts(self):
        lines, log = self.run_main()
        i = [l for l in lines if l.startswith("I ")]
        self.assertIn("I PAD IOTYPE=LVCMOS33 do pad 40 41 42", i)
        self.assertIn("I MSLICE MODE=LOGIC;SRMODE=ASYNC a f 10 11 12", i)
        self.assertEqual(len(i), 3)                                   # 2 MSLICE + 1 merged PAD
        self.assertIn("%d pip classes, 3 IOPATH entries" % len(synthetic.PIP_CLASS_IDX), log)
        self.assertIn("0 SETUP/HOLD checks", log)


if __name__ == "__main__":
    unittest.main()
