"""prjeagle.drc rule R11: every entry from the fabric into the global clock network is followed back to its source."""
import json
import os
import tempfile
import unittest

from prjeagle import drc

# driver q0 of x10y10, one 6-tile span down to x10y4, one 6-tile span right to x16y4
SPAN = [["x10y10", "S6BEG0", "Q0"], ["x10y4", "E6BEG0", "S6END0"]]
PREMUX = "gclk_premux_x19y0"


def to_premux(clk, port):
    """x16y4 -> x16y2 -> x16y0/clk<k> = pibclk<port> of the bottom premux -> a global line"""
    return [["x16y4", "S2BEG%d" % clk, "E6END0"], ["x16y2", "S2BEG%d" % clk, "S2END%d" % clk],
            ["x16y0", "CLK%d" % clk, "S2END%d" % clk], [PREMUX, "VPMX%dB" % port, "PIBCLK%d" % port]]


def judge(arcs, sink="ce", flipflop=True, driver=("src", "q_0")):
    """R11 findings of one net that q0 of a slice at x10y10 drives; flipflop: the slice at its end uses its q0"""
    with tempfile.TemporaryDirectory() as d:
        for name, content in (("arcs", [a + ["n1"] for a in arcs]),
                              ("cells", {"src": {"type": "LSLICE", "pins": {"q_0": [[10, 10, "q0"], "out"]}},
                                         "dst": {"type": "LSLICE", "pins": {}}}),
                              ("nets", {"n1": {"drivers": [driver], "sinks": [["dst", sink]]},
                                        "n2": {"drivers": [["dst", "q_0"]],
                                               "sinks": [["src", "a_0"]] if flipflop else []}})):
            with open(os.path.join(d, name + ".json"), "w") as f:
                json.dump(content, f)
        F = drc.Findings()
        drc.r11_clk_reentry(d, F)
        return [(f["level"], f["pins"]) for f in F]


class ClockEntries(unittest.TestCase):
    def refused_reentry(self, arcs, path):
        for sink in ("ce", "clk"):
            with self.subTest(sink=sink):
                (level, (pin,)), = judge(arcs, sink)
                self.assertEqual(level, drc.ERROR)
                self.assertIn(path, pin)

    def test_one_entry_is_no_finding(self):
        self.assertEqual(judge(SPAN + to_premux(0, 2), "clk"), [])

    def test_entry_of_the_constant_net(self):
        self.assertEqual(judge([["x16y19", "D5", "GND"], ["gclk_ctmux_x16y19", "HPSPX9", "PIBCLKT0"]],
                               driver=("const", "gnd")), [])

    def test_global_line_in_the_tile_of_the_entry(self):
        self.refused_reentry(SPAN + to_premux(0, 2) + [["x16y0", "CLK1", "GCLK7"], [PREMUX, "VPMX3B", "PIBCLK3"]],
                             "PIBCLK3 <- x16y0/CLK1 <- GCLK7")

    def test_port_2_of_the_left_premux(self):
        self.refused_reentry([["x0y36", "CLK0", "GCLK7"], ["gclk_premux_x0y37", "HPMX1L", "PIBCLK2"]],
                             "gclk_premux_x0y37/PIBCLK2 <- x0y36/CLK0 <- GCLK7")

    def test_port_0_of_the_bottom_premux(self):
        self.refused_reentry([["x19y0", "CLK0", "GCLK7"], [PREMUX, "VPMX3B", "PIBCLK0"]],
                             "gclk_premux_x19y0/PIBCLK0 <- x19y0/CLK0 <- GCLK7")

    def test_global_line_further_back(self):
        # both entries stand in one clock tile; the second is fed from a global line two tiles away
        self.refused_reentry(SPAN + to_premux(0, 2) + [
            ["x18y1", "CLK0", "GCLK7"], ["x18y1", "W2BEG3", "CLK0"], ["x16y1", "S1BEG3", "W2END3"],
            ["x16y0", "CLK1", "S1END3"], [PREMUX, "VPMX3B", "PIBCLK3"]],
            "PIBCLK3 <- x16y0/CLK1 <- x16y1/S1BEG3 <- x18y1/W2BEG3 <- x18y1/CLK0 <- GCLK7")

    def test_global_line_into_the_d5_entry_of_a_centre_mux(self):
        self.refused_reentry(SPAN + to_premux(0, 2) + [
            ["x18y18", "CLK0", "GCLK7"], ["x18y18", "W2BEG3", "CLK0"], ["x16y18", "D5", "W2END3"],
            ["gclk_ctmux_x16y18", "HPSPX7", "PIBCLKB0"]], "PIBCLKB0 <- x16y18/D5 <- x18y18/W2BEG3")

    def test_parallel_entries_of_a_data_net(self):
        centre = [["x16y4", "N6BEG0", "E6END0"], ["x16y10", "N6BEG0", "N6END0"], ["x16y16", "N2BEG0", "N6END0"],
                  ["x16y18", "CLK0", "N2END0"], ["gclk_ctmux_x16y18", "HPSPX7", "PIBCLKB1"]]
        for tiles, second in (("one tile", to_premux(1, 3)), ("two tiles", centre)):
            with self.subTest(tiles):
                (level, (pin,)), = judge(SPAN + to_premux(0, 2) + second)
                self.assertEqual(level, drc.INFO)
                self.assertIn("net n1", pin)
                self.assertIn(PREMUX + "/PIBCLK2", pin)

    def test_parallel_entries_of_a_clock_net(self):
        for sink in ("clk", "dpram_wclk", "refclk_3"):
            with self.subTest(sink):
                (level, _), = judge(SPAN + to_premux(0, 2) + to_premux(1, 3), sink)
                self.assertEqual(level, drc.WARNING)

    def test_clk_pin_of_a_slice_without_flipflop_is_data(self):
        # ys7_syn seed 2: x2y9/clk1 carries a clock enable into the fabric beside two carry slices
        (level, _), = judge(SPAN + to_premux(0, 2) + to_premux(1, 3), "clk", flipflop=False)
        self.assertEqual(level, drc.INFO)

    def test_entry_that_cannot_be_followed(self):
        route = SPAN + to_premux(0, 2)
        for what, arcs in (("gap in the route", route[1:]), ("constant", route[1:] + [["x10y10", "S6BEG0", "GND"]]),
                           ("ring", route[1:] + [["x10y10", "S6BEG0", "S6END0"], ["x10y16", "S6BEG0", "N6END0"],
                                                 ["x10y10", "N6BEG0", "S6END0"]]),
                           ("unknown port", SPAN + [["gclk_csb_x19y35", "CSB0IN0", "PIBCLK0"]])):
            with self.subTest(what):
                (level, (pin,)), = judge(arcs)
                self.assertEqual(level, drc.ERROR)
                self.assertIn("net n1", pin)


if __name__ == "__main__":
    unittest.main()
