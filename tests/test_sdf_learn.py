"""prjeagle.sta.sdf learn: a key that gets two values keeps the worst one, in any cell order and any --merge order."""
import argparse
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from prjeagle.sta import sdf

# MSLICE carry slice, both registers used: TD's SDF gives fci SETUP 260 / HOLD -14 on one instance, 471 / -245 on another
# (the same decoded configuration, so one table key).
PARAMS = {"MODE": "RIPPLE", "REG0_SD": "F", "REG1_SD": "F"}
CELLS = {"x1y1_s0": 260, "x2y2_s0": 471}
HOLD = {260: -14, 471: -245}
SLOW = {260: 100, 471: 200}      # IOPATH fci fco, so the delay table has a conflict too; the max column differs, typ and min too


def sdf_text(order):
    out = []
    for n in order:
        v, h, d = CELLS[n], HOLD[CELLS[n]], SLOW[CELLS[n]]
        out.append('  (CELL (CELLTYPE "EG_PHY_MSLICE") (INSTANCE %s)\n    (DELAY (ABSOLUTE (IOPATH fci fco (%d:%d:%d))))\n'
                   '    (TIMINGCHECK (SETUP fci (posedge clk) (%d:%d:%d)) (HOLD fci (posedge clk) (%d:%d:%d)))\n  )\n'
                   % (n, d - 10, d - 5, d, v, v, v, h, h, h))
    return "".join(out)


class Learn(unittest.TestCase):
    def learn(self, d, tag, order, merge):
        """one `learn` run on a fake design with the cells in `order`; returns (iopath table, checks table, log)"""
        sdf_path = os.path.join(d, tag + ".sdf")
        with open(sdf_path, "w") as f:
            f.write(sdf_text(order))
        nl = mock.Mock(cells={n: {"type": "MSLICE", "params": dict(PARAMS)} for n in CELLS})
        iop = {n: ("EG_PHY_MSLICE", {}, {("fci", "fco"): tuple(x for x in (SLOW[CELLS[n]] - 10, SLOW[CELLS[n]] - 5, SLOW[CELLS[n]]))})
               for n in CELLS}
        a = argparse.Namespace(sdf=sdf_path, pnl="-", tdroute="-", netlist="-", decoded="-", merge=merge,
                               o=os.path.join(d, "iopath.json"), checks=os.path.join(d, "checks.json"))
        buf = io.StringIO()
        with mock.patch.object(sdf, "load_decode", return_value=(None, None, nl)), \
                mock.patch.object(sdf, "td_pad_vccio", return_value={}), \
                mock.patch.object(sdf, "td_to_ours", side_effect=lambda c, p, t, n, names=False: {k: k for k in CELLS} if names else iop), \
                contextlib.redirect_stdout(buf):
            sdf.cmd_learn(a)
        return json.load(open(a.o)), json.load(open(a.checks)), buf.getvalue()

    def check_worst(self, iopath, checks):
        sig = sdf.signature_checks({"params": PARAMS})
        self.assertEqual(checks["MSLICE\t%s\tSETUP\tfci\tposedge clk" % sig], [471, 471, 471])
        self.assertEqual(checks["MSLICE\t%s\tHOLD\tfci\tposedge clk" % sig], [-14, -14, -14])   # the larger hold value
        # IOPATH: the envelope of the two cells (smallest min, largest typ and max), not the triple of the slowest cell
        self.assertEqual(iopath["MSLICE\t%s\tfci\tfco" % sdf.signature({"params": PARAMS})], [90, 195, 200])

    def test_cell_order_does_not_matter(self):
        for order in (["x1y1_s0", "x2y2_s0"], ["x2y2_s0", "x1y1_s0"]):
            with tempfile.TemporaryDirectory(prefix="prjeagle-test-") as d:
                iopath, checks, log = self.learn(d, "a", order, False)
                self.check_worst(iopath, checks)
                self.assertIn("(1 with more than one value", log)
                self.assertEqual(log.count("with more than one value"), 2)

    def test_merge_order_does_not_matter(self):
        # the two cells come from two runs: the table of the first run is merged into by the second, in both orders
        for first, second in (("x1y1_s0", "x2y2_s0"), ("x2y2_s0", "x1y1_s0")):
            with tempfile.TemporaryDirectory(prefix="prjeagle-test-") as d:
                self.learn_one(d, "a", first, False)
                iopath, checks, log = self.learn_one(d, "b", second, True)
                self.check_worst(iopath, checks)
                self.assertEqual(log.count("with more than one value"), 2)

    def learn_one(self, d, tag, name, merge):
        saved = dict(CELLS)
        try:
            for n in list(CELLS):
                if n != name:
                    del CELLS[n]
            return self.learn(d, tag, [name], merge)
        finally:
            CELLS.update(saved)

    def test_iopath_envelope(self):
        # a key with several values: smallest min, largest typ and max over all of them, whatever the order (the stored min
        # of the slowest triple alone hides a hold violation: DSP clk -> p 3291 without, 791 with the output register)
        for vals in ([(3291, 3500, 3600), (791, 933, 933)], [(791, 933, 933), (3291, 3500, 3600)]):
            self.assertEqual(sdf.iopath_envelope(vals), (791, 3500, 3600))
        self.assertEqual(sdf.iopath_envelope([(5, 6, 7)]), (5, 6, 7))
        self.assertEqual(sdf.iopath_envelope([(-3, 0, 1), (2, 2, 2)]), (-3, 2, 2))

    def test_worst_triple(self):
        self.assertEqual(sdf.worst_triple([(1, 2, 3), (0, 5, 3), (9, 1, 2)]), (0, 5, 3))     # tie on max: larger typ wins
        self.assertEqual(sdf.worst_triple([(0, 5, 3), (1, 5, 3)]), (1, 5, 3))                # then larger min
        self.assertEqual(sdf.worst_triple([(-245, -245, -245), (-14, -14, -14)]), (-14, -14, -14))
        self.assertEqual(sdf.worst_triple([(260, 260, 260), (471, 471, 471)]), sdf.worst_triple([(471, 471, 471), (260, 260, 260)]))


if __name__ == "__main__":
    unittest.main()
