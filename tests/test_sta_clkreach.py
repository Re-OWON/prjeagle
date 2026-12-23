"""A register clock whose route walks back to a clock PAD (gckio<s>_<k> merged with the pad's di) or to a bank clock divider
(clkdiv<b>_div1 / _divx, ioclk<b>_clko<k>) reaches its driver: route_ports gives the pin its PORT. """
import collections
import unittest
from unittest import mock

from prjeagle.sta import sdf

LIB = {"gclk": {"gclk:vpbx_gclk": {"value": [100, 200, 110, 210]}}, "wire": {}}
PAD_DI = (18, 71, "q0")
CLK0 = (1, 2, "clk0")


class FakeUF:
    def __init__(self, merged):
        self.merged = merged

    def find(self, n):
        return self.merged.get(n, n)


class FakeGraph:
    """Routing parents: the slice clock <- the clock root node (one gclk hop), the root has no parent."""
    ROOT = None

    def __init__(self, *a):
        self.par = {}
        self.arc_src = collections.Counter()

    def parent(self, n):
        return (self.ROOT, ["gclk:vpbx_gclk"]) if n == CLK0 else None


def netlist(root, merged):
    FakeGraph.ROOT = root
    cells = {"pad": {"type": "PAD", "pins": {"di": [PAD_DI, "out"]}},
             "ram": {"type": "BRAM", "pins": {"clka": [CLK0, "in"]}}}
    return mock.Mock(cells=cells, uf=FakeUF(merged))


class ClockPadReach(unittest.TestCase):
    def ports(self, root, merged):
        with mock.patch.object(sdf, "Graph", FakeGraph):
            return sdf.route_ports(None, None, netlist(root, merged), LIB)

    def test_clock_pad_root_reaches_the_pad_di(self):
        root = ("G", "gckiot_0")
        out, stat, trunk = self.ports(root, {root: PAD_DI})
        self.assertEqual(out[("ram", "clka")][:2], (100, 210))
        self.assertEqual(stat["routed"], 1)

    def test_clock_pad_root_without_a_driver_stays_unreached(self):
        root = ("G", "gckiot_0")
        out, stat, _ = self.ports(root, {})
        self.assertEqual(out, {})
        self.assertEqual(stat["no driver reached"], 1)

    def test_other_root_is_not_guessed(self):
        root = ("G", "vtk3")   # same union-find class as the pad di, but no clock-pad node: no walk end rule
        out, stat, _ = self.ports(root, {root: PAD_DI})
        self.assertEqual(out, {})
        self.assertEqual(stat["no driver reached"], 1)

    def test_clock_divider_wires_are_chip_wide_nodes(self):
        node = sdf.clock_node("gclk_premux_x0y37")
        for w in ("clkdiv1_div1", "clkdiv1_divx", "ioclk1_clko0"):
            self.assertEqual(node(w), ("G", w))


if __name__ == "__main__":
    unittest.main()
