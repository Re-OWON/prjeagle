# Gate-level netlist and timing of a decoded bitstream

Chain (all steps read the chip database directory `DB_DIR` made by `python -m prjeagle.importer`):

    fpga.bin --prjeagle.unpack--> decoded.json --prjeagle.netlist--> NL_DIR (cells.json, nets.json, arcs.json)
    NL_DIR --prjeagle.verilog--> design.v --prjeagle.sta.sdf write--> design.sdf --prjeagle.sta.analyze--> sta.tsv

## prjeagle.verilog

`python -m prjeagle.verilog DB_DIR NL_DIR --top NAME --pll-fin CELL=MHz[,...] -o design.v [options]`

Writes one `EG_PHY_*` instance per used slice, IO, RAM, multiplier and PLL, with the parameters decoded from the
bitstream. Nets are named after their driver pin (`x20y30_s1_q0`).

| Argument | Meaning |
|---|---|
| `DB_DIR` | `arch.txt` (pad table) and `macros/eagle_macro.v` (primitive parameter defaults and ports) |
| `--top` | module name of the written netlist |
| `--pll-fin` | PLL input frequencies in MHz for timing tools, e.g. `pll0=125.000` |
| `--pins` | CSV with columns `ball,net[,iotype]`: top-level port name and IO standard per ball (default: none) |
| `--names` | JSON `{"cell.port": "net_name"}`: rename nets by driver pin |
| `--gclk` | JSON list of driver pins whose nets get an `EG_PHY_GCLK` |
| `--blocks` | JSON `{"cells": {cell: {...}}}`: adds `BLOCK` / `ROLE` / `CONF` attributes |
| `--sim` | unconnected input bits as `1'bz` (simulation models) |
| `--td-consts` | open input bits that read 1 on the chip as `1'b1` (the form TD accepts) |
| `--bram` | directory of memory-init blocks `t0_id<NNN>.bin` (default `NL_DIR/../dump/bram`) |
| `--phys DECODED ARCS RAW` | exact physical annotation as attributes |

## prjeagle.sta.sdf

`python -m prjeagle.sta.sdf --db DB_DIR write decoded.json design.v --iop IOP.json [--checks CHECKS.json] -o design.sdf`

PORT = routing delay per input pin from the pips in the bitstream (`prjeagle.timing`: pip class, macro-column
crossing, fanout bucket), IOPATH = cell arcs, TIMINGCHECK = TD's setup / hold checks. The IOPATH and checks tables
are learned from a TD SDF (`learn` subcommand: `TD.sdf TD.pnl TDROUTE.v design.v decoded.json -o IOP.json
[--checks CHECKS.json] [--merge]`); they derive from vendor output and are not part of this repository.
`--adc FILE` takes the VCCIO group voltages from a TD `.adc`, `--clktree FILE` writes the clock-pin routes with
prefix delays for the hold pass. A pad register that samples at both clock edges also gets its clock route as a comment
line of the SDF (`// CLOCK ROUTE`); `analyze --io` reads it. `cmp` compares an SDF with TD's SDF of the same bitstream.

## prjeagle.sta.analyze

`python -m prjeagle.sta.analyze --db DB_DIR design.v design.sdf --clock NET=MHz [...] [--top N] [--paths N] [--tsv OUT]`

Setup (and, with `--clktree`, hold / removal) analysis between registers of the same clock net, IO registers and
RAM / multiplier arcs, with TD's model, max delays. A check that cannot be judged is reported as VOID and the run
exits 3. A register input that no clock launches into (an asynchronous input, a PLL lock) has no row and does not change
the exit code; `UNJUDGED: <n> endpoints with no launch in any clock (first: ...)` counts them (constant inputs are left out).
An input launched only by another clock is not in that count: see `--cross`. `--db` supplies `timing/timinglib.json` (pad IO-register setup / hold, IDDR ball arcs), or pass `--timinglib FILE`.

A 1:4 input register (IDDRMODE DDRX2) is timed as a register: `ipclk` launches `diq[0..3]`, and an arc without a learned key is a REFUSED line and an IOREG VOID. The vendor tool lists no checks for this pad, so the ball against `isclk` and the recovery and removal of `rst` against `ipclk` take the speed model values of the 1:2 register (line IOREG ASSUMED); `rst` against `isclk` is not timed (line IOREG UNTIMED).

`--io` prints for every pad register that samples at both clock edges one line `IOREG EDGES`: setup and hold window at the
clock root for a rising and for a falling data edge, and the band (highest minus lowest delay) of the clock pieces that all
such registers of the clock net share, with the names of these pieces. The windows contain the band. Where only the
difference between the registers counts, because the clock is shifted against all of them together, it is taken off once
from setup plus hold. That the rising and the falling edge of one wire lie at the same place of their bands is assumed.
`IOREG EDGES VOID` = an SDF without the clock routes (written by an older version).

## prjeagle.sta.compare

`python -m prjeagle.sta.compare NP_EP.tsv sta.tsv [--show N] [--tol PS]`: nextpnr's endpoint dump
(`EG4_TMG_EPDUMP=FILE`) against `sta.tsv`: per clock endpoints, failing, worst slack and Fmax, and per matched
endpoint the slack difference.
