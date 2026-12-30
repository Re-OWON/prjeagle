"""1:4 input registers (IDDRMODE DDRX2) in the delay file and in the timing analysis. Such a pad decodes without IN_DFFMODE and
with its word clock on the pin clk; what the tables or the netlist lack for it is named, never left out without a word."""
import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from prjeagle.sta import analyze, sdf

PAR = {"DIFFRESISTOR": "130", "IDDRMODE": "DDRX2", "INCEMUX": "1", "INRSTMUX": "RST", "IOTYPE": "LVDS25|LVDS33", "MODE": "IN",
       "SRMODE": "ASYNC"}
SIG = ";".join("%s=%s" % x for x in sorted(PAR.items()))
DDRX1 = "PAD\tIDDRMODE=DDRX1;IN_DFFMODE=FF;IOTYPE=PCI33;MODE=IN\tipclk\tdiq[%d]"


class Write(unittest.TestCase):
    def write(self, iop, vccio=None):
        """one `write` run on a design of one 1:4 pad -> (SDF text, log)"""
        pins = {"clk": (("ck",), "in"), "isclk": (("fast",), "in"), "ipclk": (("open",), "in"), "rst": (("rst",), "in")}
        pins.update({"diq_%d" % k: (("q%d" % k,), "out") for k in range(4)})
        nets = {(n,): {"sinks": [1], "drivers": [("cell",)]} for n in ("ck", "fast", "rst", "q0", "q1", "q2", "q3")}
        nl = mock.Mock(cells={"pad_x40y5_0": {"type": "PAD", "tile": "x40y5", "params": dict(PAR), "mem": {}, "pins": pins}}, nets=nets)
        nl.uf.find = lambda n: n
        ports = {("pad_x40y5_0", p): (1, 2, []) for p in ("clk", "isclk", "rst")}
        with tempfile.TemporaryDirectory(prefix="prjeagle-test-") as d:
            f = lambda n: os.path.join(d, n)
            for n, t in (("iop", json.dumps(iop)), ("chk", "{}"), ("v", "\n  EG_PHY_PAD #(.X(1))\n    pad_x40y5_0 (.di(di));\n")):
                with open(f(n), "w") as h:
                    h.write(t)
            a = argparse.Namespace(decoded="-", clktree=None, adc="x" if vccio else None, iop=f("iop"), checks=f("chk"),
                                   netlist=f("v"), o=f("o.sdf"), report=None)
            buf = io.StringIO()
            with mock.patch.object(sdf, "load_decode", return_value=(None, None, nl)), \
                    mock.patch.object(sdf, "adc_vccio", return_value={"R": vccio}), \
                    mock.patch.object(sdf.T, "load", return_value=None), \
                    mock.patch.object(sdf, "route_ports", return_value=(ports, {}, {})), contextlib.redirect_stdout(buf):
                sdf.cmd_write(a)
            with open(a.o) as h:
                return h.read(), buf.getvalue()

    def test_arcs_without_a_key_are_named(self):
        # a table with the 1:2 register only: its values are not taken, and diq[2], diq[3] have no key of any kind
        for iop in ({DDRX1 % k: [463, 567, 567] for k in (0, 1)}, {}):
            text, log = self.write(iop)
            self.assertNotIn("IOPATH", text)
            for k in range(4):
                self.assertIn("REFUSED PAD\t%s\tipclk\tdiq[%d]" % (SIG, k), log)

    def test_arcs_of_the_exact_key(self):
        iop = {"PAD\t%s\tipclk\tdiq[%d]" % (SIG, k): [463, 567, 567 + k] for k in range(4)}
        for vccio in (None, "2.5"):      # an LVDS key does not depend on the bank voltage
            text, log = self.write(iop, vccio)
            self.assertIn("(PORT ipclk (1:2:2))", text)
            self.assertNotIn("PORT clk", text)
            for k in range(4):
                self.assertIn("(IOPATH ipclk diq[%d] (463:567:%d))" % (k, 567 + k), text)
            self.assertNotIn("REFUSED", log)


class Analyze(unittest.TestCase):
    LIB = {"iol:tarc_IBI_LVDS25:INPUTPIN:ipad:di": [1050, 1094, 1315, 1370], analyze.IDFF_SU: [-198, -206, -170, -177],
           analyze.IDFF_HD: [171, 178, 199, 207], analyze.IOREG_RECOV: [-87, -91, -32, -33], analyze.IOREG_REMOV: [225, 234, 280, 292]}
    PORTS = {"ipclk": 1000, "isclk": 700, "rst": 9500}

    def run_analyze(self, *args, ports=PORTS, arcs=range(4)):
        """one 1:4 pad; a slice in the word clock resets it, another one takes diq[3] -> (output, exit code)"""
        prm = ", ".join('.%s("%s")' % x for x in sorted(dict(PAR, IOTYPE="LVDS25").items()))
        net = ('\n  EG_PHY_PAD #(%s)\n    pad_x40y5_0 (.ipad(ball), .clk(word), .isclk(fast), .rst(r), .diq({q3, q2, q1, q0}));\n'
               '\n  EG_PHY_MSLICE #(.MODE("LOGIC"))\n    s0 (.clk(word), .mi({nc_0, nc_1}), .q({nc_2, r}));\n'
               '\n  EG_PHY_MSLICE #(.MODE("LOGIC"))\n    s1 (.clk(word), .mi({nc_3, q3}), .q({nc_4, nc_5}));\n' % prm)
        cell = '  (CELL\n    (CELLTYPE "%s")\n    (INSTANCE %s)\n%s  )\n'
        text = cell % ("EG_PHY_PAD", "pad_x40y5_0", "".join("    (PORT %s (%d:%d:%d))\n" % (p, v, v, v) for p, v in ports.items()) +
                       "".join("    (IOPATH ipclk diq[%d] (463:567:567))\n" % k for k in arcs))
        text += cell % ("EG_PHY_MSLICE", "s0", "    (PORT clk (1100:1100:1100))\n    (IOPATH clk q[0] (137:146:146))\n")
        text += cell % ("EG_PHY_MSLICE", "s1", "    (PORT clk (1100:1100:1100))\n    (PORT mi[0] (300:300:300))\n"
                        "    (SETUP mi[0] (posedge clk) (60:60:60))\n    (HOLD mi[0] (posedge clk) (30:30:30))\n")
        with tempfile.TemporaryDirectory(prefix="prjeagle-test-") as d:
            f = lambda n: os.path.join(d, n)
            for n, t in (("v", net), ("sdf", text), ("lib", json.dumps({"cells": {k: {"value": v} for k, v in self.LIB.items()}}))):
                with open(f(n), "w") as h:
                    h.write(t)
            buf, code = io.StringIO(), 0
            with mock.patch.object(sys, "argv", ["analyze", f("v"), f("sdf"), "--timinglib", f("lib"), *args]), \
                    contextlib.redirect_stdout(buf):
                try:
                    analyze.main()
                except SystemExit as e:
                    code = e.code or 0
            return buf.getvalue(), code

    def test_ball_is_sampled_by_the_fast_clock_at_both_edges(self):
        out, code = self.run_analyze("--io", "ball")
        # 1370 - 700 - 170 before, 700 - 1050 + 207 after the edge at the root of isclk
        self.assertIn("clk fast edges rise+fall", out)
        self.assertIn("window at clock root: setup 0.500 hold -0.143", out)
        self.assertIn("IOREG ASSUMED: 1 pads IDDRMODE DDRX2", out)
        self.assertNotIn("not timed)", out)
        self.assertEqual(code, 0)

    def test_outputs_launch_and_reset_is_checked_by_the_word_clock(self):
        out, _ = self.run_analyze("--clock", "word=100", "--top", "9")
        self.assertRegex(out, r"slack +9\.173 +s1 +mi\[0\] +data 1\.867")           # 10000 + 1100 - 60 - 1867
        self.assertRegex(out, r"slack +0\.286 +pad_x40y5_0 +rst +data 10\.746")     # 10000 + 1000 + 32 - 10746
        self.assertRegex(out, r"hold +\d+\.\d+ +pad_x40y5_0 +rst ")
        self.assertIn("rst -> isclk is not timed", out)

    def test_missing_arc_and_missing_clock_are_void(self):
        out, code = self.run_analyze("--clock", "word=100", arcs=range(3))
        self.assertIn("IOREG VOID: pad_x40y5_0 diq[3] used, no ipclk -> diq[3] IOPATH", out)
        self.assertEqual(code, 3)
        for gone in ("ipclk", "isclk"):
            out, code = self.run_analyze("--io", "ball", ports={p: v for p, v in self.PORTS.items() if p != gone})
            self.assertRegex(out, r"IOREG VOID: pad_x40y5_0 .*PORT %s" % gone)
            self.assertEqual(code, 3)


if __name__ == "__main__":
    unittest.main()
