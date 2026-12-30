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


if __name__ == "__main__":
    unittest.main()
