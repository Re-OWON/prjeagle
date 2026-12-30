"""The second leg of an LVDS pair. Without its settings the pad has no termination and the lane reads noise; a pair on the
wrong ball or with a used second leg would drive against the other side. In the netlist of a decoded image a pair is one input."""
import io
import unittest

from prjeagle.diffpads import leg_terms
from prjeagle.verilog import Writer


def pad(ball, name, pair):
    return {"ball": ball, "pad": name, "lvds": pair, "lvds_out": pair}


PADS = [pad("A1", "pr7a", "pos_of_pr7b"), pad("A2", "pr7b", "neg_of_pr7a"),
        pad("B1", "pr7c", "pos_of_pr7d"), pad("B2", "pr7d", "neg_of_pr7c")]
IN = {"IOTYPE": "LVDS25", "DIFFRESISTOR": "130", "BALL": "A1"}
OUT = {"IOTYPE": "LVDS25", "BALL": "B1"}


class DiffPads(unittest.TestCase):
    def test_second_legs(self):
        got = leg_terms([("t", 0, "lane", "IN", IN), ("t", 2, "clk", "OUT", OUT)], PADS)
        self.assertEqual(got, {"t": {"PROPERTY(IOL1.MODE,IN)", "PROPERTY(IOL1.IOTYPE,DIFF_SSTL18)",
                                     "PROPERTY(IOL1.DIFFRESISTOR,130)", "PROPERTY(IOL3.TSMUX,0)", "PROPERTY(IOL3.TSMUX,INV)"}})

    def test_single_ended_pads_add_nothing(self):
        self.assertEqual(leg_terms([("t", 0, "x", "IN", {"IOTYPE": "LVCMOS18", "BALL": "A1"})], PADS), {})

    def test_refused(self):
        single = {"IOTYPE": "LVCMOS18", "BALL": "A2"}
        for what, used in (("not the positive leg", [("t", 1, "x", "IN", dict(IN, BALL="A2"))]),
                           ("used by other", [("t", 0, "x", "IN", IN), ("t", 1, "other", "IN", single)]),
                           ("DIFFRESISTOR None", [("t", 0, "x", "IN", {"IOTYPE": "LVDS25", "BALL": "A1"})]),
                           ("must be absent", [("t", 2, "x", "OUT", dict(OUT, DIFFRESISTOR="130"))]),
                           ("only IN and OUT", [("t", 2, "x", "BIDIR", OUT)])):
            with self.subTest(what), self.assertRaisesRegex(SystemExit, what):
                leg_terms(used, PADS)

    LEG = {"MODE": "IN", "IOTYPE": "DIFF_SSTL18", "DIFFRESISTOR": "130"}      # as decoded, ball J4 of an image with K3 as input

    def netlist(self, leg, leg_net="open"):
        """the written netlist of a decoded image with the pair A1 / A2, whose input data go to an output on B1"""
        def cell(site, params):
            return {"type": "PAD", "x": 40, "y": 7, "site": site, "params": params, "mem": {}, "pins": {"di": 0, "do_0": 0, "clk": 0}}
        cells = {"p0": cell(0, {"MODE": "IN", "IOTYPE": "LVDS25|LVDS33", "DIFFRESISTOR": "130"}), "p1": cell(1, leg),
                 "p2": cell(2, {"MODE": "OUT", "IOTYPE": "LVCMOS25"})}
        nets = {"n": {"drivers": [["p0", "di"]], "sinks": [["p2", "do_0"], ["p1", leg_net]]}}
        prim = {"params": {"MODE": '"IN"', "IOTYPE": '"LVCMOS33"'},
                "ports": {"ipad": ("input", 1), "opad": ("output", 1), "di": ("output", 1), "do": ("input", 4), "ts": ("input", 1)}}
        w = Writer(cells, nets, {"EG_PHY_PAD": prim}, PADS, [])
        f = io.StringIO()
        w.write(f, "t")
        return f.getvalue()

    def test_decoded_pair_is_one_input(self):
        for leg, pin in ((self.LEG, "open"), (dict(self.LEG, TO_DFFMODE="LATCH", TO_REGSET="SET"), "clk")):
            text = self.netlist(leg, pin)
            self.assertEqual(text[text.index("module"):text.index(");")], "module t (\n  input pad_a1,\n  output pad_b1")
            self.assertEqual(text.count("EG_PHY_PAD"), 2)
            self.assertIn("// ball A2: second leg of the LVDS input on ball A1, no pad of its own", text)
        self.assertIn("(not mapped: TO_DFFMODE=LATCH TO_REGSET=SET pin clk)", text)

    def test_decoded_second_leg_with_a_use_is_refused(self):
        for what, leg, pin in (("pin do_0", self.LEG, "do_0"), ("IDDRMODE=DDRX1", dict(self.LEG, IDDRMODE="DDRX1"), "open"),
                               ("IOTYPE=LVCMOS25", dict(self.LEG, IOTYPE="LVCMOS25"), "open")):
            with self.subTest(what), self.assertRaisesRegex(SystemExit, "ball A2 .* use of its own .*" + what):
                self.netlist(leg, pin)


if __name__ == "__main__":
    unittest.main()
