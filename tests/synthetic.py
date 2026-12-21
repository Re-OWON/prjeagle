"""Tiny synthetic chip database pieces for the tests (stdlib only, no vendor data, no real database).

Every number is invented for the test; the structure follows docs/db-format.md (timing/timinglib.json) and the
chipdb meta of the nextpnr uarch generator (`pip_class_idx`: pip timing class name -> index).
"""
import json
import os

# wire class q_x0: fanout buckets <= 1 and <= 3, one (rise_min, rise_max, fall_min, fall_max) row each
WIRE_Q_X0 = {"derate": "d", "fanout": [1, 3], "table": [[10, 20, 11, 21], [30, 40, 31, 41]], "same_rows": True}


def timinglib():
    return {
        "source": "arch.txt",
        "units": "ps; each 4-tuple = rise_min, rise_max, fall_min, fall_max",
        "wire": {"q_x0": WIRE_Q_X0},
        "gclk": {"gclk:vpbx_gclk": {"derate": "d", "value": [5, 6, 7, 8], "same_rows": True},
                 "gclk:hspx_vpbx": {"derate": "d", "value": [1, 2, 3, 4], "same_rows": True}},
        "cells": {"lutdelay:dmux:dmux:f:d": {"derate": "d", "value": [100, 110, 101, 111], "same_rows": True},
                  "lutdelay:dmux:dmux:mi:d": {"derate": "d", "value": [200, 210, 201, 211], "same_rows": True},
                  "lutdelay:dmux:dmux:fx:d": {"derate": "d", "value": [300, 310, 301, 311], "same_rows": True}},
        "derate": {},
    }


def write_db(root):
    """Database directory with timing/timinglib.json only; returns its path."""
    db = os.path.join(root, "db")
    os.makedirs(os.path.join(db, "timing"))
    with open(os.path.join(db, "timing", "timinglib.json"), "w") as f:
        json.dump(timinglib(), f)
    return db


# pip timing classes of the meta: every branch of uarch_timing.main (wire, gclk, ZERO, SPINE, SPINE_C, FFD_*,
# and a class the library does not know)
PIP_CLASS_IDX = {"q_x0": 0, "ZERO": 1, "SPINE": 2, "SPINE_C": 3, "FFD_F": 4, "FFD_MI": 5, "FFD_FX": 6,
                 "gclk:vpbx_gclk": 7, "no_such_class": 8}


def write_meta(root):
    p = os.path.join(root, "chipdb_meta.json")
    with open(p, "w") as f:
        json.dump({"pip_class_idx": PIP_CLASS_IDX}, f)
    return p


# IOPATH table (cell type \t signature \t in pin \t out pin -> [min, typ, max]) as sta.sdf learn writes it
IOPATH = {"MSLICE\tMODE=LOGIC;SRMODE=ASYNC\ta\tf": [10, 11, 12],
          "MSLICE\tMODE=LOGIC\ta\tf": [10, 11, 12],
          "PAD\tIOTYPE=LVCMOS33;PULLMODE=PULLUP;TSMUX=0\tdo\tpad": [40, 41, 42],
          "PAD\tIOTYPE=LVCMOS33;PULLMODE=NONE;TSMUX=INV\tdo\tpad": [40, 41, 42],
          "PAD\tIOTYPE=LVCMOS33;VCCIO=1.8\tdo\tpad": [99, 99, 99]}


def write_iopath(root):
    p = os.path.join(root, "iopath.json")
    with open(p, "w") as f:
        json.dump(IOPATH, f)
    return p


# TD physical netlist excerpt (the regexes of validate.read_pnl): net n1 drives two slice pins through q0 -> local0/1
PNL = '''instance "u2" { model slice; location x9y10_2; }
instance "u3" { model slice; location x9y10_3; }
instance "u1" { model slice; location x9y10_0; }
	net "n1" {
		pin { "u1.q", out; "u2.b", in; "u3.b", in; }
		route { x9y10_q0.x9y10_local0, x9y10_local0.x9y10_slice2_b0, x9y10_q0.x9y10_local1, x9y10_local1.x9y10_slice3_b0, }
	}
'''

# SDF excerpt (read_sdf regexes): PORT of the two sink pins, one IOPATH and one SETUP of u2
SDF = '''(CELL (CELLTYPE "EG_PHY_LSLICE")
  (INSTANCE u2)
    (TIMINGCHECK (SETUP mi[0] (posedge clk) (7:7:7)))
    (DELAY (ABSOLUTE
      (PORT b[0] (30:41:41))
      (IOPATH a[0] f[0] (1:2:3))
      (IOPATH (posedge clk) q[0] (4:5:6))
    ))
  )
(CELL (CELLTYPE "EG_PHY_LSLICE")
  (INSTANCE u3)
    (DELAY (ABSOLUTE
      (PORT b[0] (30:41:41))
    ))
  )
'''


def write_design(root):
    pnl, sdf = os.path.join(root, "design.pnl"), os.path.join(root, "design.sdf")
    for path, text in ((pnl, PNL), (sdf, SDF)):
        with open(path, "w") as f:
            f.write(text)
    return pnl, sdf
