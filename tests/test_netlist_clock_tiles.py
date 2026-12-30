"""prjeagle.netlist: the clock tiles of a decode, and what the design-rule check makes of them."""
import types
import unittest

from prjeagle import drc, netlist

PREMUX = {"mux": {"vpmx0b": ["gckio0", "pibclk3"]}}


def decode(dec, groups=(PREMUX,), tilegrid=None):
    """Netlist of these tiles after the steps of build() that read the clock tiles"""
    arch = types.SimpleNamespace(
        route={}, groups=[{"mux": {}}, *groups], block_id={"gclk_premux_tb": 0},
        ports={0: {0: {"pibclk_%d" % i: [("clk%d" % (i % 2), -3 * (i // 2), 0)] for i in range(4)}}})
    nl = netlist.Netlist(arch, dec, tilegrid or {})
    nl.clock_tiles = {}
    nl.add_clock_tiles()
    return nl


class UnmatchedTile(unittest.TestCase):
    def findings(self, arc):
        nl = decode({"gclk_premux_x19y0": {"type": "gclk_premux_b", "x": 19, "y": 0, "terms": [arc]}})
        F = drc.Findings()
        drc.r7_anomalies(F, nl.anomalies)
        return len(nl.arcs), [(f["rule"], f["level"]) for f in F]

    def test_a_clock_tile_that_loses_its_arcs_is_an_error(self):
        self.assertEqual(self.findings("ARCVAL(VPMX0B,PIBCLK3)"), (1, []))
        self.assertEqual(self.findings("ARCVAL(VPMX0B,NOWHERE)"), (0, [("R7", drc.ERROR)]))


class IoClockSource(unittest.TestCase):
    """Bank 3: IO clock tile and divider at x16y0, a pad tile at x5y0. The fabric arc into an IO clock has no config bit."""

    def findings(self, ioclk=(), pad=(), divider=()):
        dec = {n: {"type": ty, "x": x, "y": 0, "terms": list(terms)} for n, ty, x, terms in (
            ("ioclk_x16y0", "ioclk_bk3", 16, ioclk), ("clkdiv_x16y0", "clkdiv_bk3", 16, divider),
            ("iol_x5y0", "iol_quad_b", 5, pad)) if terms}
        block = {"pibclk0_0": [("a6", 0, 0)], "pibclk1_0": [("c6", 0, 0)], "rls": [("c4", 0, 0)], "rst": [("a4", 0, 0)],
                 "stop": [("c5", 0, 0)]}
        arch = types.SimpleNamespace(route={}, block_id={"ioclk": 0, "iol_tb": 1},
                                     ports={0: {0: block, 1: {"stop": [("a5", 0, 0)]}}, 1: {}},
                                     groups=[{"mux": {}}] * 19 + [{"mux": {"pclkio0": ["gckiob_1"]}}])
        nl = netlist.Netlist(arch, dec, {"iol_x5y0": {"type": "iol_quad_b", "x": 5, "y": 0}},
                             [{"pad": "pb5a", "bank": "3", "cfg": ""}])
        nl.db_dir = ""
        nl.build()
        F = drc.Findings()
        drc.r7_anomalies(F, nl.anomalies)
        return [(f["rule"], f["level"], f["pins"]) for f in F]

    def refused(self, line):
        return [("R7", drc.ERROR, ["IO clock in use without a source: bank 3 line %d" % line])]

    def test_a_line_in_use_without_a_source_is_an_error(self):
        other = ["ARCVAL(CLKI0,PCLKIO0)", "ARCVAL(BRIDGE0,CLKI0)", "PROPERTY(IOCLK.STOP1,ENABLE)"]
        for terms in ([], other):
            with self.subTest(terms):
                self.assertEqual(self.findings(terms, pad=["ARCVAL(OSCLKSWI2,IOCLKBKCLKO1)"]), self.refused(1))
        self.assertEqual(self.findings(divider=["COMP(CLKDIV)"]), self.refused(0))
        self.assertEqual(self.findings(other, divider=["COMP(CLKDIV)", "ARCVAL(CLKDIVMUX3OUT,CLKDIVMUX3IN1)"]), self.refused(1))

    def test_a_line_with_a_source_or_without_a_load_is_none(self):
        for source in ("ARCVAL(CLKI1,PCLKIO0)", "ARCVAL(BRIDGE1,CLKI1)"):
            with self.subTest(source):
                self.assertEqual(self.findings([source], pad=["ARCVAL(ISCLKSWI0,IOCLKBKCLKO1)"]), [])
        self.assertEqual(self.findings(["PROPERTY(IOCLK.STOP1,ENABLE)"], pad=["ARCVAL(ISCLKSWI0,CLK0)"]), [])


if __name__ == "__main__":
    unittest.main()
