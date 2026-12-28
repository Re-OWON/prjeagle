"""The setup / hold analysis says in one line how many register inputs no clock launches into: an asynchronous source is
counted once and named, a constant and an input launched by any clock are not; the exit code stays as without them."""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

from prjeagle.sta import analyze

LAUNCH = '  EG_PHY_MSLICE #(.MODE("LOGIC")) src (.clk(ck), .q({nc_1, qa}));\n'
PORT_CLK, CLK_TO_Q = "(PORT clk (1000:1100:1100))", "(IOPATH clk q[0] (137:146:146))"
SETUP, HOLD = "(SETUP mi[0] (posedge clk) (50:60:60))", "(HOLD mi[0] (posedge clk) (20:30:30))"
LINE = "UNJUDGED: %d endpoints with no launch in any clock"


class Unjudged(unittest.TestCase):
    def run_analyze(self, sinks, logic="", logic_sdf=(), clocks=("ck=100",), launch=(PORT_CLK, CLK_TO_Q)):
        """sinks = {instance: (net at mi[0], clock net, check lines)} -> (UNJUDGED lines, whole output, exit code)"""
        net, cells = "\n" + LAUNCH + logic, [("src", launch, []), *logic_sdf]
        for name, (d, ck, checks) in sinks.items():
            net += '\n  EG_PHY_MSLICE #(.MODE("LOGIC")) %s (.clk(%s), .mi({1\'b0, %s}), .q({nc_3, nc_2}));\n' % (name, ck, d)
            cells.append((name, [PORT_CLK, "(PORT mi[0] (200:300:300))"], checks))
        sdf = "".join('  (CELL\n    (CELLTYPE "EG_PHY_MSLICE")\n    (INSTANCE %s)\n    (DELAY\n%s    )\n    (TIMINGCHECK\n%s    )\n  )\n' % (
            n, "".join("      %s\n" % x for x in delays), "".join("      %s\n" % x for x in checks)) for n, delays, checks in cells)
        with tempfile.TemporaryDirectory(prefix="prjeagle-test-") as d:
            files = {"v": net, "sdf": sdf, "lib": json.dumps({"cells": {}})}
            for n, t in files.items():
                with open(os.path.join(d, n), "w") as h:
                    h.write(t)
            argv = ["analyze", os.path.join(d, "v"), os.path.join(d, "sdf"), "--timinglib", os.path.join(d, "lib")]
            buf, rc = io.StringIO(), 0
            with mock.patch.object(sys, "argv", argv + [x for c in clocks for x in ("--clock", c)]), \
                    contextlib.redirect_stdout(buf):
                try:
                    analyze.main()
                except SystemExit as e:
                    rc = e.code
        return [x for x in buf.getvalue().splitlines() if x.startswith("UNJUDGED")], buf.getvalue(), rc

    def test_only_the_input_without_a_launch_is_counted_and_the_exit_code_stays(self):
        judged = {"clocked": ("qa", "ck", [SETUP, HOLD])}
        lines, out, rc = self.run_analyze(judged)
        self.assertEqual((lines, rc), ([LINE % 0], 0))
        more = dict(judged, lonely=("async_in", "ck", [SETUP, HOLD]), tied=("1'b1", "ck", [SETUP, HOLD]))
        lines, out_more, rc = self.run_analyze(more)
        self.assertEqual((lines, rc), ([LINE % 1 + " (first: lonely.mi[0])"], 0))
        rest = [[x for x in o.splitlines() if not x.startswith("UNJUDGED")] for o in (out, out_more)]
        self.assertEqual(rest[0], rest[1])      # no row and no other line from the two new inputs

    def test_exit_code_of_a_void_run_stays_3(self):
        bad = {"clocked": ("qa", "ck", [SETUP]), "lonely": ("async_in", "ck", [SETUP])}
        lines, out, rc = self.run_analyze(bad, launch=(CLK_TO_Q,))      # the launching register without its clock PORT
        self.assertIn("SLICE VOID", out)
        self.assertEqual((lines, rc), ([LINE % 1 + " (first: lonely.mi[0])"], 3))

    def test_an_input_with_only_a_setup_check_is_counted(self):
        lines, _, _ = self.run_analyze({"lonely": ("async_in", "ck", [SETUP])})
        self.assertEqual(lines, [LINE % 1 + " (first: lonely.mi[0])"])

    def test_an_input_with_only_a_hold_check_is_counted(self):
        lines, _, _ = self.run_analyze({"lonely": ("async_in", "ck", [HOLD])})
        self.assertEqual(lines, [LINE % 1 + " (first: lonely.mi[0])"])

    def test_a_launch_from_another_clock_is_no_missing_launch(self):
        for clocks in (("ck=100", "ck2=50"), ("ck2=50",)):
            lines, _, _ = self.run_analyze({"crossing": ("qa", "ck2", [SETUP, HOLD])}, clocks=clocks)
            self.assertEqual(lines, [LINE % 0])

    def test_logic_is_followed_to_its_sources(self):
        lut = '\n  EG_PHY_MSLICE #(.MODE("LOGIC")) lut (.a({%s, %s}), .f({f1, f0}));\n'
        arcs = [("lut", ["(IOPATH a[0] f[0] (100:200:200))", "(IOPATH a[1] f[1] (100:200:200))"], [])]
        sinks = {"s0": ("f0", "ck", [SETUP, HOLD]), "s1": ("f1", "ck", [SETUP, HOLD])}
        for a1, a0, want in (("1'b0", "async_in", LINE % 1 + " (first: s0.mi[0])"),      # f1 is a constant
                             ("qa", "f0", LINE % 1 + " (first: s0.mi[0])"),               # f0 is a loop without a source
                             ("f0", "qa", LINE % 0)):
            lines, _, _ = self.run_analyze(sinks, lut % (a1, a0), arcs)
            self.assertEqual(lines, [want])
        lines, _, _ = self.run_analyze(sinks, lut % ("1'b0", "qa"), [("lut", [], [])])   # a net into a LUT without IOPATH
        self.assertEqual(lines, [LINE % 1 + " (first: s0.mi[0])"])

    def test_six_names_at_most(self):
        lines, _, _ = self.run_analyze({"s%d" % i: ("async_in", "ck", [SETUP, HOLD]) for i in range(8)})
        self.assertEqual(lines, [LINE % 8 + " (first: %s)" % " ".join("s%d.mi[0]" % i for i in range(6))])


if __name__ == "__main__":
    unittest.main()
