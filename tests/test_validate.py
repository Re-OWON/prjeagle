"""prjeagle.validate (model vs TD SDF) on a synthetic timinglib, PNL and SDF; no real database."""
import tempfile
import unittest

from prjeagle import timing as T
from prjeagle import validate
from tests import synthetic


class Design(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="prjeagle-test-")
        cls.addClassCleanup(tmp.cleanup)
        d = tmp.name
        cls.db = synthetic.write_db(d)
        cls.pnl, cls.sdf = synthetic.write_design(d)
        cls.lib = T.load(cls.db)

    def test_read_pnl_and_sdf(self):
        loc, nets = validate.read_pnl(self.pnl)
        self.assertEqual(loc["u2"], ("slice", "x9y10_2"))
        self.assertEqual([n[0] for n in nets], ["n1"])
        ctype, port, iop, chk = validate.read_sdf(self.sdf)
        self.assertEqual(ctype, {"u2": "EG_PHY_LSLICE", "u3": "EG_PHY_LSLICE"})
        self.assertEqual(port[("u2", "b[0]")], (30, 41, 41))
        self.assertEqual(iop[("u2", "a[0]", "f[0]")], (1, 2, 3))
        self.assertEqual(iop[("u2", "clk", "q[0]")], (4, 5, 6))
        self.assertEqual(chk[("u2", "SETUP", "mi[0]", "posedge", "clk")], (7, 7, 7))

    def test_hop_classes(self):
        self.assertEqual(validate.hop(self.lib, "x9y10_q0", "x9y10_local0", 1), "q_x0")
        self.assertIsNone(validate.hop(self.lib, "x9y10_local0", "x9y10_slice2_b0", 1))      # pin hop: 0 ps

    def test_sinks_predict_equals_sdf_port(self):
        loc, nets = validate.read_pnl(self.pnl)
        _, port, _, _ = validate.read_sdf(self.sdf)
        rs = list(validate.sinks(self.lib, loc, nets, port))
        self.assertEqual(sorted(r["inst"] for r in rs), ["u2", "u3"])
        for r in rs:
            self.assertEqual(r["pin"], "b[0]")
            self.assertEqual(r["net_fanout"], 2)
            self.assertEqual(r["hops"][0][2], 2)                      # q0 drives two pips: fanout bucket <= 3
            (pmin, ptyp, pmax), unknown, sums = validate.predict(self.lib, r)
            self.assertEqual(unknown, [])
            self.assertEqual(sums, (30, 40, 31, 41))
            self.assertEqual((pmin, ptyp, pmax), (30, 41, 41))
            self.assertEqual((pmin, ptyp, pmax), r["sdf"])             # exact against the SDF PORT

    def test_predict_reports_unmodelled_class(self):
        r = {"hops": [("a", "b", 1, "not_in_lib")]}
        _, unknown, sums = validate.predict(self.lib, r)
        self.assertEqual(unknown, ["not_in_lib"])
        self.assertEqual(sums, (0, 0, 0, 0))

    def test_approx_delays_uses_pip_class_table(self):
        nx = {"clock_tree": {}, "src_slope_ps_per_fanout": {"q": 2.0},
              "pip_classes": {"q_x0": {"default_max": 21, "fanout": [1, 3], "delay_max": [21, 41], "int_delay": 5}}}
        av = validate.approx_delays(nx, [("s", "d", 2, "q_x0")])
        self.assertEqual(av["A fixed: fanout<=2 bucket, max(rise,fall)"], 21)
        self.assertEqual(av["B step: exact fanout bucket, max(rise,fall)"], 41)
        self.assertEqual(av["C linear: int_delay + slope[src]*fanout"], 9.0)


if __name__ == "__main__":
    unittest.main()
