"""netlist.check_pibtest: the inversion of a routed block clock enable in the terms PIBTEST.CEMUX<k> against the parameter of the
cell. The bits of PIBTEST 1 are those of INV and those of the arc from GND; GCLK6 into ce1 shares the latter."""
import types
import unittest

from prjeagle import netlist

X, Y = 37, 0


def anomalies(value, params):
    """of a pad with these parameters whose clock enable comes from a global line, in a tile with PIBTEST.CEMUX1 = value"""
    term = "PROPERTY(PIBTEST.CEMUX1,%s)" % value
    nl = netlist.Netlist(types.SimpleNamespace(route={}), {"x37y0": {"x": X, "y": Y, "terms": [term]}}, {})
    nl.cells["pad"] = {"type": "PAD", "params": params, "pins": {"ce": ((X, Y, "ce1"), "in")}}
    nl.uf.union((X, Y, "ce1"), ("G", "gclk6"))
    nl.check_pibtest()
    assert nl.pibtest_checked == 1
    return list(nl.anomalies)


class RoutedClockEnable(unittest.TestCase):
    def test_inverted(self):
        self.assertEqual(anomalies("INV", {"INCEMUX": "INV"}), [])

    def test_inverted_with_the_bits_of_the_constant_1(self):
        self.assertEqual(anomalies("1", {"INCEMUX": "INV"}), [])

    def test_the_cell_is_inverted_and_the_tile_is_not(self):
        self.assertEqual(anomalies("0", {"INCEMUX": "INV"}), ["pibtest differs: PAD.ce pib 0 routed param INV"])

    def test_not_inverted(self):
        self.assertEqual(anomalies("0", {}), [])
        for value in "1", "INV":
            self.assertEqual(anomalies(value, {}), ["pibtest differs: PAD.ce pib %s routed param None" % value])


if __name__ == "__main__":
    unittest.main()
