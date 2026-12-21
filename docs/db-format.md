# prjeagle chip database format

The chip database describes the EG4 fabric of one TD architecture (default `eagle_20`, the EG4X20 /
EG4S20 die). It is built locally from the user's own TD 5.0.3 installation:

    python -m prjeagle.importer <TD dir> <out db dir> [--chip eagle_20]

`<TD dir>` is the TD installation root (it contains `arch/`). The importer reads two files from it:
`arch/<chip>.db` (the obfuscated architecture file) and `arch/<family>_macro.v` (the primitive macro
library, `<family>` = the chip name up to the first `_`). Nothing in the database is distributed with
prjeagle; the database directory must never be committed.

`format_version` is **1**. It is an integer in `meta.json`; it is raised on every incompatible change of
any file below (renamed/removed file or field, changed meaning). Adding a file or a field does not
raise it. Consumers check it and refuse unknown versions.

## Directory layout

| File | Content | Producer |
|---|---|---|
| `meta.json` | format version, chip, source hashes, file list, counts | importer |
| `arch.txt` | plain-text rendering of `arch/<chip>.db` (routing, block ports, pad table, TimingLib, ...) | importer (`tdarch`) |
| `tilegrid.json` | tile instances: type, grid position, frame/bit origin, sites | importer (`tdarch`, section `bil_info`) |
| `bits/<tile type>.json` | config bit database per bitstream cell type | importer (`tdarch`, section `bcc_info`) |
| `timing/timinglib.json` | TD speed model (TimingLib section of `arch.txt`) | importer (`timinglib`) |
| `macros/<family>_macro.v` | verbatim copy of TD's primitive macro library | importer (copy) |

All JSON files are UTF-8 (ASCII content). `tilegrid.json` and `bits/*.json` are written with
`json.dump(..., indent=4)`, `timing/timinglib.json` and `meta.json` with `indent=1`; key order is
the insertion order given below. For a given TD file the output is byte-reproducible.

## meta.json

| Field | Type | Meaning |
|---|---|---|
| `format_version` | int | this spec's version (1) |
| `chip` | str | TD architecture name, e.g. `eagle_20` |
| `td_version` | str | TD release the importer targets (`5.0.3`) |
| `sources.arch_db` / `sources.macros` | {`file`, `sha256`} | TD-relative path and sha256 of each input file |
| `files` | {role: path} | `arch`, `tilegrid`, `bits` (pattern), `timinglib`, `macros` |
| `counts` | {name: int} | `arch_lines`, `bit_types`, `tiles`, `timing_cells`, `timing_gclk`, `timing_wire`, `timing_derate` |

## arch.txt

One output line per line of `arch/<chip>.db`, in file order, with every encoded name decoded and fields
joined by one space. Exceptions: each token of a bit expression (`bcc_info`) is written on its own line
as its symbol (`FALSE`, `TRUE`, `(`, `)`, `+`, `*`, `~`, `?`, or an operand letter `A`, `B`, ...); a
bit data line is written as `<letter> <term>`. Sections in order: key line, architecture headers and
element tables, routing (wires and pips), models, architecture (pad) table, pack xml, `kcap`, TimingLib,
optional pcie/serdes, `bcc_info`, `bil_info`, bel type names, trailing property lines.

Consumers parse these sections of `arch.txt` (the rest is kept for completeness and future use):

| Section | Located by | Content |
|---|---|---|
| pip groups | first line `0 40 0 71 150` (header `x0 x1 y0 y1 n`), up to the block table | per group: header line of 5 ints, then mux lines `<dst> <n> <src_1> ... <src_n> ...`. Group 0 = the routing tile shared by `plb` and `pib` tiles (mux destination -> source wires; one source and no config bit = fixed connection). Groups 1.. = the clock / IO tile types. |
| block table | first line `adc <n>` after the pip groups | lines `<block type> <id>` (e.g. `lslice`, `iol_tb`, ...) |
| port maps | after the block table, up to the line starting `4 architecture` | per block id: `<block id> <nsites>`; per site `<site> <nports>`; per port `<port> <x> <n>` then n locations of 4 tokens `<k> <wire> <dx> <dy>` (may share lines): the routing-tile wire a site port reaches, offset from the block's tile |
| pad table | header line `21 padn fnc type <package> ...` | rows `21 <fields>` in header order: `padn` (int), `fnc` (pad name `p<side><n><letter>`), `type`, per package `<pkg>`, `<pkg>_cfg`, `<pkg>_bank`, and `lvds_in`. Consumers use package `bga256x`. |
| TimingLib | line `kcap`, then `TimingLib <cells> <routing> <derates> 0` | see `timing/timinglib.json` |

## tilegrid.json

Object: tile instance name -> tile. One entry per TD tile instance (3317 for `eagle_20`); several
instances can share one grid position (a routing tile `plb`/`pib` plus IO, clock or macro tiles).

| Field | Type | Meaning |
|---|---|---|
| `type` | str | tile type; also the name of its bit file `bits/<type>.json` (if any) |
| `x`, `y` | int | grid position, 0..40 x 0..71 for `eagle_20`; every position has exactly one `plb` or `pib` |
| `rows`, `cols` | int | extent of the tile's config bit block |
| `start_frame`, `start_bit` | int | origin of the bit block in the configuration frames (db bit numbering, 3892 bits per frame) |
| `flag` | int | 1 = tile has config bits; 0 = no bits (then `rows`, `cols`, `start_frame`, `start_bit` are 0) |
| `sites` | [{`name`, `type`}] | placement sites by tile type: `plb` slice0/1 `mslice` + slice2/3 `lslice`; `iol_pair*` pad0..1 `iol`; `iol_quad*` pad0..3 `iol`; `emb_slice` emb0..3 `emb` + fifo0..3 `fifo`; `emb32k` emb32k0..1; `dsp` mult0..3 `mult18`; `config`, `osc`, `pwrmnt`, `pll_matrix` (`pll`) one site each; others none |

## bits/\<tile type\>.json

List of config bit entries of one bitstream cell type (147 files for `eagle_20`). An entry's
absolute position is (`base.start_frame + frame`, `base.start_bit + bit`), with base = the tile itself
if `type` is `NONE`, else the tile of type `type` at (`x + xoff`, `y + yoff`).

| Field | Type | Meaning |
|---|---|---|
| `name` | str | bit name |
| `type` | str | `NONE` or the base tile type (see above) |
| `frame`, `bit` | int | offset inside the base tile's bit block |
| `xoff`, `yoff` | int | grid offset of the base tile |
| `map_wire_arc` | 0/1 | the expression names wires/arcs |
| `remap` | 0/1 | 1 exactly when `type` is not `NONE` |
| `pll_info` | 0/1 | 1 = bit lives in the PLL parameter memory, not in the frames |
| `cnt` | int | number of `data` operands |
| `expr` | [str] | condition for the bit to be set, infix tokens (`(` `)` `+` = or, `*` = and, `~` = not, `TRUE`, `FALSE`, `?`, operand letters `A`..) |
| `rpn` | [str] | the same condition in postfix order |
| `data` | {letter: term} | operand letter -> term. Terms: `ARCVAL(<dst>,<src>)` (a pip; wire names upper case, consumers lower-case them), `WIRE(<w>)` (wire in use), `PROPERTY(...)`, `COMP(...)`, `PORTS(...)`, `MEMORY(...)`, `SELECTOR(...)`, `TRUE`, `FALSE`. A term can hold several sub-terms. |

Consumers derive from `bits/plb.json` the set of routing pips (every `ARCVAL` that is also a mux entry of
pip group 0); from the clock tile types (`gclk_premux_*`, `gclk_csb`, `gclk_ctmux_*`, `gclk_fclk`,
`gclk_spine_*`, `gclk_iospine_*`) the clock pips (`ARCVAL`) and enable wires (`WIRE`); from the IO and
bank clock types (`iol_*`, `clkdiv_bk*`, ...) the pips of site pins. A tile type without a file has no
config bits.

## timing/timinglib.json

TD's speed model, all values in ps, corner as stored by TD (the table maxima are the 1.10 V / 85 C point).

| Field | Content |
|---|---|
| `source` | `arch.txt` |
| `header` | the `TimingLib` header fields |
| `units` | `ps; each 4-tuple = rise_min, rise_max, fall_min, fall_max` |
| `cells` | `<group>:<arc>...` -> {`derate`: derate table name, `value`: 4-tuple, `same_rows`: bool} |
| `gclk` | clock-tree hop `gclk:<from>_<to>` / `pll:...` -> {`derate`, `value`, `same_rows`} |
| `wire` | routing class `<src kind>_<dst kind>[_md]` -> {`derate`, `fanout`: breakpoints, `table`: one 4-tuple per breakpoint, `same_rows`} |
| `derate` | `<name>_derate` -> {`base_pct`, `volt`: [V], `temp`: [C], `corners`: {corner: nvolt x ntemp table in %}} |

`same_rows`: TD stores every value line twice; true when both copies are equal (all entries in TD 5.0.3).

Fitted delay models (per-class fanout fits, estimate-delay fits) are not part of the database: they
are derived from `timinglib.json` plus routed reference designs by separate tools.

## macros/\<family\>_macro.v

Verbatim copy of TD's Verilog primitive library. Consumers read the module headers (module name, port
names and directions, parameters) of the `EG_PHY_*` / `EG_LOGIC_*` primitives to name bel pins.

## Use by the nextpnr-eg4 chip database generator

The generator takes `DB_DIR` = the database directory and the architecture text = `DB_DIR/arch.txt`, the
macro library = `DB_DIR/macros/<family>_macro.v`, the routing timing classes from
`DB_DIR/timing/timinglib.json`. It reads: `tilegrid.json` (`type`, `x`, `y`, instance names),
`bits/*.json` (`data` terms `ARCVAL`, `WIRE`), and from `arch.txt` the pip groups, block table, port maps
and pad table.

## Tools that read the database

All take the database directory as `DB` / `DB_DIR` and run as `python -m prjeagle.<module>`. The full list with use lines is the Modules table of the [README](../README.md#modules); by the files they read:

| Files read | Modules |
|---|---|
| `tilegrid.json`, `bits/*.json` | `chipdb` (`coverage`), `unpack`, `unpack_fast`, `unpack_ref`, `pack`, `netlist`, `bitgen`, `sta.sdf` (tile grid) |
| `arch.txt` | `routing`, `padtable`, `netlist`, `verilog`, `sta.sdf` |
| `timing/timinglib.json` | `timing` (library), `delaymodel`, `uarch_timing` (with the chipdb meta's `pip_class_idx`), `validate`, `sta.sdf`, `sta.analyze` |
| `macros/<family>_macro.v` | `verilog` (primitive and port names) |
| no database file (bitstream, design or meta files only) | `bitfile`, `bitwrite`, `bels`, `drc`, `chipfacts`, `sta.compare` |

`unpack` additionally keeps a derived cache outside the database directory (README, "Decode cache"); the database directory is read-only for every tool.
