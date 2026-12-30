"""The line IOREG EDGES of `analyze --io`: with a wrong window or a wrong shared band a lane judge passes a board whose data
lanes do not fit into the bit, and the user gets wrong samples."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from prjeagle.sta import analyze, sdf

LIB = {"iol:tarc_IBI_LVDS25:INPUTPIN:ipad:di": [1000, 1040, 1200, 1250], analyze.IDFF_SU: [-90, -100, -60, -70],
       analyze.IDFF_HD: [50, 55, 70, 80]}
# one piece shared by both pads (rise 500..590, fall 510..602), then for each pad a piece of the same class on a wire of its own
MID = ["('G', 'mid')", 500, 602, ["gclk:a"], 500, 590, 510, 602]
OWN = {"pad_x40y5_0": ["(40, 5, 'clk0')", 600, 722, ["gclk:b"], 600, 700, 615, 722],
       "pad_x40y9_0": ["(40, 9, 'clk0')", 700, 832, ["gclk:b"], 700, 800, 725, 832]}


def report(with_route):
    net, text = "", "(DELAYFILE\n"
    for n, hop in OWN.items():
        net += ('\n  EG_PHY_PAD #(.IDDRMODE("DDRX2"), .IOTYPE("LVDS25"), .MODE("IN"))\n    %s (.ipad(ball_%s), .clk(word), .isclk(fast));\n'
                % (n, n))
        text += '  (CELL\n    (CELLTYPE "EG_PHY_PAD")\n    (INSTANCE %s)\n    (PORT ipclk (9:9:9))\n    (PORT isclk (%d:%d:%d))\n  )\n' % (
            n, hop[1], hop[2], hop[2])
        if n in with_route:
            text += sdf.ROUTE_LINE + "%s isclk %s\n" % (n, json.dumps([MID, hop]))
    with tempfile.TemporaryDirectory(prefix="prjeagle-test-") as d:
        lib = json.dumps({"cells": {k: {"value": v} for k, v in LIB.items()}})
        for name, content in (("v", net), ("sdf", text + ")\n"), ("lib", lib)):
            with open(os.path.join(d, name), "w") as h:
                h.write(content)
        out, argv = io.StringIO(), ["analyze", d + "/v", d + "/sdf", "--timinglib", d + "/lib", "--io", "."]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
            analyze.main()
    return [x for x in out.getvalue().splitlines() if x.startswith("IOREG EDGES")]


class Edges(unittest.TestCase):
    def test_window_per_data_edge_and_the_shared_piece_only(self):
        # setup = buffer max - clock min + register setup, hold = clock max - buffer min + register hold, per data edge:
        #   pad y5, rise: 1040 - 600 - 90 = 350, 722 - 1000 + 55 = -223; fall: 1250 - 600 - 60 = 590, 722 - 1200 + 80 = -398
        #   pad y9, rise: 1040 - 700 - 90 = 250, 832 - 1000 + 55 = -113; fall: 1250 - 700 - 60 = 490, 832 - 1200 + 80 = -288
        # shared: `mid` alone, the smaller of 590 - 500 = 90 (rise) and 602 - 510 = 92 (fall)
        tail = " shared by 2 registers: band 0.090 in gclk:a->G,mid"
        self.assertEqual(report(OWN), [
            "IOREG EDGES ball_pad_x40y5_0 pad_x40y5_0 clk fast rise setup 0.350 hold -0.223 fall setup 0.590 hold -0.398" + tail,
            "IOREG EDGES ball_pad_x40y9_0 pad_x40y9_0 clk fast rise setup 0.250 hold -0.113 fall setup 0.490 hold -0.288" + tail])

    def test_a_missing_route_gives_no_numbers(self):
        lines = report(["pad_x40y5_0"])
        self.assertEqual([x.split()[2] for x in lines], ["VOID", "VOID"])


if __name__ == "__main__":
    unittest.main()
