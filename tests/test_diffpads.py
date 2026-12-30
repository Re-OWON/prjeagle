"""The second leg of an LVDS pair. Without its settings the pad has no termination and the lane reads noise; a pair on the
wrong ball or with a used second leg would drive against the other side."""
import unittest

from prjeagle.diffpads import leg_terms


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


if __name__ == "__main__":
    unittest.main()
