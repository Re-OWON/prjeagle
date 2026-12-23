"""prjeagle.sta.sdf learn: a key that gets two values keeps the worst one, in any cell order and any --merge order.
Pads with a delay element: the INDEL / OUTDEL value is decoded, is part of the key, and is refused without an exact key."""
import argparse
import collections
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

from prjeagle import bitgen, verilog
from prjeagle.netlist import pad_delay_params
from prjeagle.sta import analyze, sdf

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


# ---- pads with a delay element. Values: TD's SDF of a build with INDEL 1 / 13 / 16 and OUTDEL 3 (max columns 2352, 3992, 4943;
# SETUP ipad 2889 = 1054 without a delay + 1835, the delay element at INDEL 13)
PLAIN_IN = {"IOTYPE": "PCI33", "MODE": "IN"}
PLAIN_OUT = {"DRIVE": "4", "IOTYPE": "LVCMOS18", "MODE": "OUT"}
IDDR = {"IDDRMODE": "DDRX1", "IN_DFFMODE": "FF", "IOTYPE": "PCI33", "MODE": "IN"}


def indel(par, v):
    return dict(par, INDELMUX="FIXDEL", INDEL=str(v))


def outdel(par, v):
    return dict(par, OUTDELMUX="FIXDEL", OUTDEL=str(v))


def key(par, *rest):
    return "\t".join(("PAD", sdf.signature({"params": par})) + rest)


class PadDelayDecode(unittest.TestCase):
    def decode(self, par):
        """parameters -> bitgen's terms -> the bits that exist -> decoded parameters"""
        props, mem = {k: v for k, v in par.items() if "DEL" not in k}, {}
        # yosys JSON form of a number (32 binary digits), as bitgen reads it from the routed netlist
        num = {k: format(int(v), "032b") if v.isdigit() else v for k, v in par.items()}
        for t in bitgen.delay_terms("IOL0", num, "pad"):
            m = re.match(r"(\w+)\(IOL0[.,](\w+),(\w+)\)$", t)
            if m.group(1) == "MEMORY":
                mem[m.group(2)] = mem.get(m.group(2), 0) | 1 << int(m.group(3))
            elif m.group(2) == "INDELMUX" or "DO_DFFMODE" in par:   # chip database: OUTDELMUX * (DO_DFFMODE | ODDRMODE)
                props[m.group(2)] = m.group(3)
        return dict(props, **pad_delay_params(props, mem))

    def test_every_value_round_trips(self):
        for v in range(1, 32):
            for par in (PLAIN_IN, IDDR):
                self.assertEqual(self.decode(indel(par, v)), indel(par, v))
        oddr = dict(PLAIN_OUT, DO_DFFMODE="FF", ODDRMODE="DDRX1")
        for v in (1, 2, 3):
            self.assertEqual(self.decode(outdel(oddr, v)), outdel(oddr, v))
        for v in (2, 3):
            self.assertEqual(self.decode(outdel(PLAIN_OUT, v)), outdel(PLAIN_OUT, v))

    def test_outdel_1_on_a_plain_output_is_refused(self):
        # no bit in the chip and TD times it 69 ps slower than a plain pad (4793 vs 4724): no image can carry it
        with self.assertRaises(SystemExit) as r:
            self.decode(outdel(PLAIN_OUT, 1))
        self.assertIn("OUTDEL 1 on a plain output", str(r.exception))
        oddr = dict(PLAIN_OUT, DO_DFFMODE="FF", ODDRMODE="DDRX1")
        self.assertEqual(self.decode(outdel(oddr, 1)), outdel(oddr, 1))     # behind a register the FIXDEL bit exists

    def test_short_digit_string_is_decimal(self):
        # "10" and "11" are binary strings to param_int; as a delay value they are ten and eleven. 32 digits stay yosys JSON binary.
        bits = lambda t: sorted(int(x.rsplit(",", 1)[1].rstrip(")")) for x in t if x.startswith("MEMORY(IOL0,INDEL,"))
        for s, v in (("10", 10), ("11", 11), ("1", 1), ("13", 13), (format(10, "032b"), 10), (10, 10)):
            par = dict(PLAIN_IN, INDELMUX="FIXDEL", INDEL=s)
            self.assertEqual(bits(bitgen.delay_terms("IOL0", par, "pad")), [i for i in range(5) if (v - 1) >> i & 1], s)

    def test_pad_without_delay_is_unchanged(self):
        for par in (PLAIN_IN, PLAIN_OUT, IDDR):
            self.assertEqual(pad_delay_params(par, {}), {})
            self.assertFalse(sdf.pad_delay({"type": "PAD", "params": par}))


class PadDelayInferIo(unittest.TestCase):
    def test_delay_pad_is_refused_under_infer_io(self):
        w = verilog.Writer.__new__(verilog.Writer)
        w.top = {"pad": ("p", "A1", "IN")}
        with self.assertRaises(SystemExit) as r:
            w.infer_pad("pad", {"params": dict(indel(PLAIN_IN, 3))})
        self.assertIn("INDEL", str(r.exception))
        with self.assertRaises(SystemExit):
            w.infer_pad("pad", {"params": dict(outdel(PLAIN_OUT, 2))})
        with self.assertRaises(SystemExit):
            w.infer_pad("pad", {"params": dict(PLAIN_IN, INDEL="2")})     # a field without its mux
        w.stats = collections.Counter()
        w.net = lambda cell, port: None
        w.nc = set()
        self.assertEqual(w.infer_pad("pad", {"params": dict(PLAIN_IN, INDELMUX="NODEL", INDEL="0")}), [])


class PadDelayWrite(unittest.TestCase):
    IOP = {key(PLAIN_IN, "ipad", "di"): [1596, 1831, 1831], key(PLAIN_OUT, "do[0]", "opad"): [4491, 4724, 4724],
           key(indel(PLAIN_IN, 1), "ipad", "di"): [2121, 2352, 2352],
           key(IDDR, "ipclk", "diq[0]"): [400, 567, 567], key(indel(IDDR, 13), "ipclk", "diq[0]"): [400, 567, 567]}
    CHK = {key(IDDR, "SETUP", "ipad", "posedge ipclk"): [1054] * 3, key(IDDR, "HOLD", "ipad", "posedge ipclk"): [-969] * 3,
           key(indel(IDDR, 13), "SETUP", "ipad", "posedge ipclk"): [2889] * 3,
           key(indel(IDDR, 13), "HOLD", "ipad", "posedge ipclk"): [-2700] * 3}

    def write(self, par):
        """one `write` run on a fake design of one pad -> (SDF text, log)"""
        pins = {"di": (("di",), "out")} if par["MODE"] == "IN" else {"do_0": (("do",), "in")}
        if "IN_DFFMODE" in par:
            pins = {"ipclk": (("ck",), "in"), "diq_0": (("diq",), "out")}
        nl = mock.Mock(cells={"pad_x0y5_0": {"type": "PAD", "tile": "x0y5", "params": dict(par), "mem": {}, "pins": pins}},
                       nets={(n,): {"sinks": [1], "drivers": [("cell",)]} for n in ("di", "do", "ck", "diq")})
        nl.uf.find = lambda n: n
        ports = {("pad_x0y5_0", p): (1, 2, []) for p, sp in (("do[0]", "do_0"), ("ipclk", "ipclk")) if sp in pins}
        with tempfile.TemporaryDirectory(prefix="prjeagle-test-") as d:
            f = lambda n: os.path.join(d, n)
            for n, t in (("iop", json.dumps(self.IOP)), ("chk", json.dumps(self.CHK)),
                         ("v", "\n  EG_PHY_PAD #(.X(1))\n    pad_x0y5_0 (.di(di));\n")):
                with open(f(n), "w") as h:
                    h.write(t)
            a = argparse.Namespace(decoded="-", clktree=None, adc=None, iop=f("iop"), checks=f("chk"), netlist=f("v"),
                                   o=f("o.sdf"), report=None)
            buf = io.StringIO()
            with mock.patch.object(sdf, "load_decode", return_value=(None, None, nl)), \
                    mock.patch.object(sdf.T, "load", return_value=None), \
                    mock.patch.object(sdf, "route_ports", return_value=(ports, {}, {})), contextlib.redirect_stdout(buf):
                sdf.cmd_write(a)
            with open(a.o) as h:
                return h.read(), buf.getvalue()

    def test_exact_key_and_plain_pads(self):
        for par, line in ((indel(PLAIN_IN, 1), "(IOPATH ipad di (2121:2352:2352))"), (PLAIN_IN, "(IOPATH ipad di (1596:1831:1831))"),
                          (PLAIN_OUT, "(IOPATH do[0] opad (4491:4724:4724))")):
            text, log = self.write(par)
            self.assertIn(line, text)
            self.assertNotIn("refused", log)

    def test_unlearned_value_is_refused(self):
        # neither the pad without a delay (subset rule) nor another value stands in
        for par in (indel(PLAIN_IN, 16), outdel(PLAIN_OUT, 3), dict(indel(PLAIN_IN, 1), IOTYPE="LVCMOS18")):
            text, log = self.write(par)
            self.assertNotIn("IOPATH", text)
            self.assertIn("FALLBACK instances\trefused\tPAD\t1", log)
            self.assertNotIn("FALLBACK instances\tsubset", log)

    def test_subset_rule_kept_without_delay(self):
        text, log = self.write(dict(PLAIN_IN, SRMODE="ASYNC"))
        self.assertIn("(IOPATH ipad di (1596:1831:1831))", text)
        self.assertIn("FALLBACK instances\tsubset\tPAD\t1", log)

    def test_input_register_check(self):
        text, log = self.write(indel(IDDR, 13))
        self.assertIn("(SETUP ipad (posedge ipclk) (2889:2889:2889))", text)
        self.assertIn("(HOLD ipad (posedge ipclk) (-2700:-2700:-2700))", text)
        self.assertNotIn("refused", log)
        text, log = self.write(indel(IDDR, 14))
        self.assertNotIn("SETUP", text)
        self.assertIn("REFUSED CHK\tPAD\t%s\tSETUP\tipad\tipclk" % sdf.signature({"params": indel(IDDR, 14)}), log)
        self.assertIn("FALLBACK instances\trefused\tPAD\t1", log)
        text, log = self.write(IDDR)     # no delay: no ball check line, the analyzer has its own values
        self.assertNotIn("SETUP", text)
        self.assertNotIn("refused", log)


class NegedgeFallback(unittest.TestCase):
    """configuration-free check of a slice register: a falling-edge one takes the worst of both edges, an exact key stays"""
    CHK = {"LSLICE\tREG0_SD=X\tHOLD\tsr\tposedge clk": [9] * 3, "LSLICE\tCLKMUX=INV;REG0_SD=Y\tHOLD\tsr\tnegedge clk": [-55] * 3}

    def write(self, **par):
        c = {"type": "LSLICE", "tile": "x1y1", "params": par, "mem": {}, "pins": {"sr": (("sr",), "in"), "clk": (("ck",), "in")}}
        nl = mock.Mock(cells={"x1y1_s2": c}, nets={(n,): {"sinks": [1], "drivers": [("cell",)]} for n in ("sr", "ck")})
        nl.uf.find = lambda n: n
        with tempfile.TemporaryDirectory(prefix="prjeagle-test-") as d:
            f = lambda n: os.path.join(d, n)
            for n, t in (("iop", "{}"), ("chk", json.dumps(self.CHK)), ("v", "\n  EG_PHY_LSLICE #(.X(1))\n    x1y1_s2 (.sr(sr));\n")):
                with open(f(n), "w") as h:
                    h.write(t)
            a = argparse.Namespace(decoded="-", clktree=None, adc=None, iop=f("iop"), checks=f("chk"), netlist=f("v"), o=f("o.sdf"), report=None)
            ports = {("x1y1_s2", p): (1, 2, []) for p in ("sr", "clk")}
            with mock.patch.object(sdf, "load_decode", return_value=(None, None, nl)), mock.patch.object(sdf.T, "load", return_value=None), \
                    mock.patch.object(sdf, "route_ports", return_value=(ports, {}, {})), contextlib.redirect_stdout(io.StringIO()):
                sdf.cmd_write(a)
            with open(a.o) as h:
                return h.read()

    def test_worst_of_both_edges(self):
        self.assertIn("(HOLD sr (negedge clk) (9:9:9))", self.write(REG0_SD="Z", CLKMUX="INV"))
        self.assertIn("(HOLD sr (posedge clk) (9:9:9))", self.write(REG0_SD="Z"))

    def test_exact_key_stays(self):
        self.assertIn("(HOLD sr (negedge clk) (-55:-55:-55))", self.write(REG0_SD="Y", CLKMUX="INV"))


class FxAndHardBlockChecks(unittest.TestCase):
    """STA-CHK-SILENT: a check of a cell is never dropped without a line in the log"""

    def write(self, ty, par, ins, outs, chk):
        """one `write` run on a fake cell of type ty with routed inputs ins and used outputs outs -> (SDF text, log)"""
        pins = {k: ((k,), "in") for k in ins}
        pins.update({k: ((k,), "out") for k in outs})
        c = {"type": ty, "tile": "x1y1", "params": par, "mem": {}, "pins": pins}
        nl = mock.Mock(cells={"x1y1_s2": c}, nets={(n,): {"sinks": [1], "drivers": [("cell",)]} for n in list(ins) + list(outs)})
        nl.uf.find = lambda n: n
        with tempfile.TemporaryDirectory(prefix="prjeagle-test-") as d:
            f = lambda n: os.path.join(d, n)
            for n, t in (("iop", "{}"), ("chk", json.dumps(chk)),
                         ("v", "\n  %s #(.X(1))\n    x1y1_s2 (.a(a));\n" % sdf.TYPES[ty])):
                with open(f(n), "w") as h:
                    h.write(t)
            a = argparse.Namespace(decoded="-", clktree=None, adc=None, iop=f("iop"), checks=f("chk"), netlist=f("v"), o=f("o.sdf"), report=None)
            ports = {("x1y1_s2", p): (1, 2, []) for p in ins}
            buf = io.StringIO()
            with mock.patch.object(sdf, "load_decode", return_value=(None, None, nl)), mock.patch.object(sdf.T, "load", return_value=None), \
                    mock.patch.object(sdf, "route_ports", return_value=(ports, {}, {})), contextlib.redirect_stdout(buf):
                sdf.cmd_write(a)
            with open(a.o) as h:
                return h.read(), buf.getvalue()

    def test_fx_register_takes_the_other_half(self):
        # TD t_cov2: REG0_SD=FX, q[1] unused: SETUP / HOLD a[1] present (learned key of another configuration: the fallback)
        chk = {"MSLICE\tREG0_SD=X\tSETUP\ta[1]\tposedge clk": [848] * 3, "MSLICE\tREG0_SD=X\tHOLD\ta[1]\tposedge clk": [-570] * 3}
        par = {"REG0_SD": "FX", "REG1_SD": ""}
        fb = lambda p, q, pin="a[1]": sdf.fallback_ok({"type": "MSLICE", "params": p}, pin, q)
        self.assertTrue(fb(par, {"q[0]"}))
        self.assertFalse(fb(par, set()))                    # the FX register's own q unused
        self.assertFalse(fb({"REG0_SD": "F"}, {"q[0]"}))    # no FX register
        text, log = self.write("MSLICE", par, ["a[1]", "clk"], ["q[0]"], chk)
        self.assertIn("(SETUP a[1] (posedge clk) (848:848:848))", text)
        self.assertIn("(HOLD a[1] (posedge clk) (-570:-570:-570))", text)

    FIFO = {"FIFO\tMODE=FIFO8K\tSETUP\tdia[0]\tposedge clkw": [250] * 3, "FIFO\tMODE=FIFO8K\tHOLD\tdia[0]\tposedge clkw": [200] * 3,
            "FIFO\tMODE=FIFO8K\tSETUP\tre\tposedge clkr": [300] * 3}

    def test_hard_block_pin_without_value_is_refused(self):
        # t_fifo9: dib[*] has no value in any configuration (TD SETUP 250 / HOLD 200 on posedge clkw)
        par = {"MODE": "FIFO8K"}
        text, log = self.write("FIFO", par, ["dia[0]", "dib[0]", "oreb", "clkw"], ["do"], self.FIFO)
        self.assertIn("(SETUP dia[0] (posedge clkw) (250:250:250))", text)
        sig = sdf.signature_checks({"params": par})
        for kind in ("SETUP", "HOLD"):
            self.assertNotIn("%s dib[0]" % kind, text)
            self.assertIn("REFUSED CHK\tFIFO\t%s\t%s\tdib[0]\tclkw" % (sig, kind), log)     # clock from the learned sibling dia
            self.assertNotIn("REFUSED CHK\tFIFO\t%s\t%s\tdib[0]\tclkr" % (sig, kind), log)
        self.assertIn("REFUSED CHK\tFIFO\t%s\tSETUP\toreb\tclkr" % sig, log)   # no sibling: every clock of the type
        self.assertIn("REFUSED CHK\tFIFO\t%s\tSETUP\toreb\tclkw" % sig, log)
        self.assertNotIn("REFUSED CHK\tFIFO\t%s\tSETUP\tclkw" % sig, log)        # a clock pin has no check
        self.assertNotIn("REFUSED CHK\tFIFO\t%s\tSETUP\tdia[0]" % sig, log)

    def test_hard_block_pin_with_value_is_not_refused(self):
        text, log = self.write("FIFO", {"MODE": "FIFO8K"}, ["dia[0]", "re", "clkw"], ["do"], self.FIFO)
        self.assertNotIn("REFUSED CHK", log)


class PadDelayAnalyze(unittest.TestCase):
    LIB = {"iol:tarc_IBI_LVCMOS33:INPUTPIN:ipad:di": [1147, 1195, 1175, 1224], analyze.IDFF_SU: [-198, -206, -170, -177],
           analyze.IDFF_HD: [171, 178, 199, 207]}

    def window(self, par, checks):
        """analyze --io on one input register pad, clock arrival 0 -> the output"""
        prm = ", ".join('.%s(%s)' % (k, v if v.isdigit() else '"%s"' % v) for k, v in sorted(par.items()))
        with tempfile.TemporaryDirectory(prefix="prjeagle-test-") as d:
            f = lambda n: os.path.join(d, n)
            for n, t in (("v", "\n  EG_PHY_PAD #(%s)\n    pad_x0y5_0 (.ipad(ball), .ipclk(ck), .diq({nc_1, nc_0}));\n" % prm),
                         ("lib", json.dumps({"cells": {k: {"value": v} for k, v in self.LIB.items()}})),
                         ("sdf", '  (CELL\n    (CELLTYPE "EG_PHY_PAD")\n    (INSTANCE pad_x0y5_0)\n    (PORT ipclk (0:0:0))\n%s  )\n' % checks)):
                with open(f(n), "w") as h:
                    h.write(t)
            buf = io.StringIO()
            with mock.patch.object(sys, "argv", ["analyze", f("v"), f("sdf"), "--timinglib", f("lib"), "--io", "ball"]), \
                    contextlib.redirect_stdout(buf), self.assertRaises(SystemExit):
                analyze.main()
            return buf.getvalue()

    def test_ball_check_of_the_exact_key(self):
        chk = "    (SETUP ipad (posedge ipclk) (2889:2889:2889))\n    (HOLD ipad (posedge ipclk) (-2700:-2700:-2700))\n"
        self.assertIn("window at clock root: setup 2.889 hold -2.700", self.window(indel(IDDR, 13), chk))
        self.assertIn("window at clock root: setup 1.054 hold -0.940", self.window(IDDR, ""))

    def test_no_check_is_void(self):
        out = self.window(indel(IDDR, 13), "")
        self.assertIn("IO VOID: pad_x0y5_0 (ball) input register", out)
        self.assertNotIn("window at clock root", out)


if __name__ == "__main__":
    unittest.main()
