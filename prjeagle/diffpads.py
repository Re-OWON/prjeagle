"""Differential pads: the second leg of an LVDS pair.

A design names only the positive leg of a pair. The columns lvds_in / lvds_out of the chip's pad table say which pad is its
other leg; that pad needs settings of its own, written here:
  input   MODE IN, IOTYPE DIFF_SSTL18 and the DIFFRESISTOR of the positive leg
  output  TSMUX 0 / INV (its driver is on, as that of the positive leg)
Refused: a pair on a pad that is not a positive leg, a second leg that the design uses itself, a bidirectional pair, an
input without the 130 ohm termination (no other value has been seen in an image) and a termination on an output.

A decoded image shows the second leg of an input as a pad of its own; second_inputs finds these, so that the written
netlist has one input per pair.
"""
import re

LVDS = ("LVDS25", "LVDS33")      # the same bits: the bank voltage is a fact of the board
TERMINATION = "130"
NEG_IN = "DIFF_SSTL18"


def leg_terms(used, pads):
    """used: (iol tile, site, cell name, MODE, parameters with BALL) per used pad; pads: rows of padtable.load_pads.
    -> {iol tile: set of terms of the second legs}"""
    by_ball = {p["ball"]: p for p in pads}
    taken = {(tile, site): cell for tile, site, cell, _, _ in used}
    out = {}
    for tile, site, cell, mode, par in used:
        diff = par.get("IOTYPE") in LVDS
        ohm = par.get("DIFFRESISTOR")
        want = TERMINATION if diff and mode == "IN" else None
        if ohm != want:
            raise SystemExit("bitgen: pad %s (MODE %s, IOTYPE %s): DIFFRESISTOR %s, must be %s"
                             % (cell, mode, par.get("IOTYPE"), ohm, want or "absent"))
        if not diff:
            continue
        if mode not in ("IN", "OUT"):
            raise SystemExit("bitgen: pad %s: LVDS on MODE %s, only IN and OUT are known" % (cell, mode))
        ball = par.get("BALL", "").upper()
        row = by_ball.get(ball)
        pair = row["lvds" if mode == "IN" else "lvds_out"] if row else "-"
        neg = re.fullmatch(r"pos_of_(\w+)", pair)
        # both legs lie in one IO tile, the second one site after the first
        if not neg or neg.group(1) != row["pad"][:-1] + "abcd"[site + 1:site + 2]:
            raise SystemExit("bitgen: pad %s: ball %s is not the positive leg of an LVDS %s pair (%s)"
                             % (cell, ball, mode, pair))
        if (tile, site + 1) in taken:
            raise SystemExit("bitgen: pad %s: the second leg of its pair is used by %s" % (cell, taken[tile, site + 1]))
        keys = [("MODE", "IN"), ("IOTYPE", NEG_IN), ("DIFFRESISTOR", ohm)] if mode == "IN" else [("TSMUX", "0"), ("TSMUX", "INV")]
        out.setdefault(tile, set()).update("PROPERTY(IOL%d.%s,%s)" % (site + 1, k, v) for k, v in keys)
    return out


# not a use of a second leg, which has MODE IN and no input register: a clock, and the settings of the tristate register.
# Images of the vendor tool have both on second legs; the netlist names them in the comment line.
IDLE_PINS = ("clk", "ipclk", "isclk", "opclk", "osclk")
IDLE_SETTINGS = ("TO_DFFMODE", "TO_REGSET")


def second_inputs(cells):
    """cells: {cell name: (row of padtable.load_pads, parameters, memory fields, pins that are on a net)} per decoded pad.
    -> {cell name of the second leg of an LVDS input: text that names its ball}; a second leg with a use of its own is refused"""
    by_pad = {row["pad"]: cell for cell, (row, _, _, _) in cells.items()}
    out = {}
    for cell, (row, par, mem, pins) in cells.items():
        pair = re.fullmatch(r"neg_of_(\w+)", row["lvds"])
        first = by_pad.get(pair.group(1)) if pair else None
        if first is None:
            continue
        frow, fpar, _, _ = cells[first]
        if fpar.get("MODE") != "IN" or not set(fpar.get("IOTYPE", "").split("|")) & set(LVDS):
            continue
        leg = {"MODE": "IN", "IOTYPE": NEG_IN, "DIFFRESISTOR": fpar.get("DIFFRESISTOR")}
        own = ["%s=%s" % (k, par.get(k)) for k in leg if par.get(k) != leg[k]]
        own += ["%s=%s" % kv for kv in sorted(par.items()) if kv[0] not in leg and kv[0] not in IDLE_SETTINGS]
        own += ["%s=%s" % kv for kv in sorted(mem.items())] + ["pin %s" % p for p in sorted(pins) if p not in IDLE_PINS]
        if own:
            raise SystemExit("verilog: %s: ball %s is the second leg of the LVDS input on ball %s and has a use of its own (%s)"
                             % (cell, row["ball"], frow["ball"], ", ".join(own)))
        idle = ["%s=%s" % kv for kv in sorted(par.items()) if kv[0] in IDLE_SETTINGS] + ["pin %s" % p for p in sorted(pins)]
        out[cell] = "ball %s: second leg of the LVDS input on ball %s, no pad of its own%s" % (
            row["ball"], frow["ball"], " (not mapped: %s)" % " ".join(idle) if idle else "")
    return out
