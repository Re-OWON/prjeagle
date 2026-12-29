# prjeagle

Documentation and tools for the Anlogic EG4 (EG4S20) FPGA bitstream, in the
style of Project X-Ray / Project Trellis.

The project provides an EG4 fabric database and bitstream tools. They are used
by the himbaechel uarch of nextpnr-eg4 (a fork of nextpnr).

## Status

Chip database: format spec `docs/db-format.md` (format_version 1) and the importer
`python -m prjeagle.importer <TD dir> <out db dir>`, which builds it from a local TD 5.0.3 install.
The bitstream tools move in next.

## Documentation

| Document | Content |
|---|---|
| [docs/db-format.md](docs/db-format.md) | chip database format (format_version 1) |
| [docs/bitstream-format.md](docs/bitstream-format.md) | raw bitstream container: header commands, frames, CRC16, pre-load, memory blocks |
| [docs/gate-level-sta.md](docs/gate-level-sta.md) | gate-level Verilog writer and the decoded-bitstream timing analysis (`prjeagle.verilog`, `prjeagle.sta.*`) |
| [docs/tile-settings.md](docs/tile-settings.md) | `decoded.json`, the term syntax and how terms map to frame bits |

## Modules

Every module runs as `python -m prjeagle.<module>` (run from the repository root, or install the package). `DB` / `DB_DIR` is the chip database directory.

| Module | Use | Purpose |
|---|---|---|
| `prjeagle.importer` | `python -m prjeagle.importer <TD dir> <out db dir> [--chip eagle_20]` | builds the chip database from a local TD 5.0.3 install |
| `prjeagle.chipdb` | `python -m prjeagle.chipdb coverage DB frames.bin [--variants] [--unknown N]` | loads the database (tile grid, bit tables); `coverage` maps config bits to tiles and checks coverage |
| `prjeagle.routing` | `python -m prjeagle.routing DB_DIR/arch.txt` | routing architecture (pip groups, wires) from `arch.txt`; prints a summary |
| `prjeagle.chipfacts` | `python -m prjeagle.chipfacts --cxx > open1_pins.inc` | chip-generic facts shared by the tools; `--cxx` writes the "open input reads 1" table for the uarch |
| `prjeagle.bitfile` | `python -m prjeagle.bitfile BITSTREAM [--dump DIR]` | parses a raw bitstream, checks every CRC16, dumps `frames.bin` and the memory blocks (`bram/`) |
| `prjeagle.unpack` | `python -m prjeagle.unpack DB frames.bin [--bram DIR/bram] [--out DIR] [-j N] [--cache-dir DIR]` | decodes frames into per-tile settings (`decoded.json`, `tiles.txt`, `settings.csv`); fast decoder, `--reference` runs `unpack_ref` |
| `prjeagle.unpack_fast` | `python -m prjeagle.unpack_fast DB frames.bin ...` | the fast decoder behind `unpack` (db tables cached, see "Decode cache") |
| `prjeagle.unpack_ref` | `python -m prjeagle.unpack_ref DB frames.bin ...` | the original pure-Python decoder, kept for identity checks |
| `prjeagle.pack` | `python -m prjeagle.pack DB decoded.json --frames out_frames.bin` | inverse of `unpack`: tile settings back into config frames |
| `prjeagle.bitwrite` | `python -m prjeagle.bitwrite write PARAMS PRELOAD frames.bin BRAMDIR out.bin` | writes a raw bitstream from frames and memory blocks (`extract` records header params and pre-load from a stream) |
| `prjeagle.bitgen` | `python -m prjeagle.bitgen ROUTED.json META.json DB_DIR PARAMS.json PRELOAD.json OUT_DIR` | routed nextpnr design (JSON) to tile settings, frames and bitstream |
| `prjeagle.bels` | `python -m prjeagle.bels SYNTH.json META.json OUT.txt [--pads-only]` | BEL constraints for a netlist whose instance names are sites |
| `prjeagle.padtable` | `python -m prjeagle.padtable ARCH.TXT DIR/decoded.json [--package bga256x]` | BGA ball to pad to IO tile site to decoded IO settings |
| `prjeagle.netlist` | `python -m prjeagle.netlist DB_DIR TILES_DIR/decoded.json --out DIR` | flat netlist (`cells.json`, `nets.json`) of a decoded design |
| `prjeagle.drc` | `python -m prjeagle.drc NL_DIR [--bitstream FPGA.BIN] [--mode error\|warn]` | design-rule check: flags configurations known to misbehave on silicon |
| `prjeagle.timing` | (library, no command line) | EG4X20 delay model from `timing/timinglib.json`: pip classes, fanout buckets, cell arcs |
| `prjeagle.delaymodel` | `python -m prjeagle.delaymodel DB_DIR -o delays.json [--fit DESIGN.pnl DESIGN.sdf]` | `timinglib.json` to the `delays.json` numbers the nextpnr chip database needs |
| `prjeagle.uarch_timing` | `python -m prjeagle.uarch_timing DB_DIR CHIPDB_META.json IOPATH.json [CHECKS.json] -o OUT.txt` | per pip timing class (`pip_class_idx` of the chipdb meta) fanout tables plus cell IOPATH / check table for the uarch's exact delay model (`-o td_timing=FILE`) |
| `prjeagle.validate` | `python -m prjeagle.validate DB_DIR DESIGN.pnl DESIGN.sdf [--report out.txt] [--timing td_timing.txt]` | checks the delay model against the SDF of a routed vendor design, per sink pin |
| `prjeagle.verilog` | `python -m prjeagle.verilog DB_DIR NL_DIR --top NAME --pll-fin pll0=125.000 -o design.v` | gate-level Verilog (`EG_PHY_*` primitives) of a decoded netlist |
| `prjeagle.sta.sdf` | `python -m prjeagle.sta.sdf --db DB_DIR write decoded.json design.v --iop IOP.json -o design.sdf` | SDF of the routing in a bitstream (`learn` / `write` / `cmp`) |
| `prjeagle.sta.analyze` | `python -m prjeagle.sta.analyze --db DB_DIR design.v design.sdf --clock NET=MHz --tsv sta.tsv` | setup / hold analysis of the annotated netlist |
| `prjeagle.sta.compare` | `python -m prjeagle.sta.compare NP_EP.tsv STA.tsv` | compares nextpnr's endpoint slacks with `sta.analyze` |

The options of each tool are in its module docstring (`python -m prjeagle.<module> --help` where it has a parser).

## Decode cache

`prjeagle.unpack` caches the decoder tables derived from the chip database (about 45 MB for `eagle_20`, built in a few seconds). The cache is never written into the database directory. Default: `$XDG_CACHE_HOME/prjeagle`, else `~/.cache/prjeagle`; override with `--cache-dir DIR` or the environment variable `EG4_UNPACK_CACHE_DIR`. One file per database directory (`eg4_unpack_<hash of the db path>.pkl`), keyed on the content of every database file and of the decoder sources, so a changed database or decoder rebuilds it. Concurrent first use builds once (file lock). `EG4_UNPACK_TIMING=1` prints the phase times and when the cache was rebuilt.

## Tests

    python -m pytest tests        # or: python -m unittest discover -s tests -t .

The tests use a small synthetic database (timing library, chipdb meta with `pip_class_idx`, PNL / SDF excerpt) built in a temporary directory; no real database and no vendor file is needed.

## Chip database

The chip database is built locally by the user from their own Anlogic TD 5.0.3
installation. This repository holds no file of that installation: no TD
files, no `.bba` or `.bin` files, no vendor macro libraries. Two timing tables
are in it, `eg4_iopath.json` and `eg4_checks.json` in `prjeagle/data/eg4x20/`:
cell delays and setup / hold limits, learned from the output of TD 5.0.3 on our
own test designs (`PROVENANCE.txt` there).
`scripts/check-no-vendor.sh` checks a commit range (or the staged changes)
for such files and is meant to run as a pre-push hook.

## Bitstream header and pre-load

The bitstream writer generates the container fields (header words, the pre-load frame writes
of the EG4X20 BG256, lead-in and tail) from the fields documented in
[docs/bitstream-format.md](docs/bitstream-format.md) ("Generated defaults"); no vendor file is
needed. For another package or to reproduce a specific vendor stream's header (e.g. its
usercode), make a params / pre-load file from your own TD install: build a design for that device
with TD, then

    python -m prjeagle.bitwrite extract design.bin params.json preload.json

and pass the files to the bitstream generator in place of `-`. Keep them out of the repository
(`.gitignore` covers `*preload*.json`).

## Gate-level netlist and timing of a decoded bitstream

    python -m prjeagle.verilog DB_DIR NL_DIR --top NAME --pll-fin pll0=125.000 -o design.v [--pins pins.csv]
    python -m prjeagle.sta.sdf --db DB_DIR write decoded.json design.v --iop IOP.json [--checks CHECKS.json] -o design.sdf
    python -m prjeagle.sta.analyze --db DB_DIR design.v design.sdf --clock NET=MHz ... --tsv sta.tsv
    python -m prjeagle.sta.compare nextpnr_endpoints.tsv sta.tsv

`prjeagle.verilog` writes the decoded netlist (`python -m prjeagle.netlist`) as `EG_PHY_*` primitives,
`prjeagle.sta.sdf` annotates it with the delays of the routing in the bitstream, `prjeagle.sta.analyze` runs
setup / hold analysis on it and `prjeagle.sta.compare` compares the result with nextpnr's endpoint dump.
See [docs/gate-level-sta.md](docs/gate-level-sta.md). The board-specific inputs (pin file, top module name, PLL
input clocks, clocks to analyse) are arguments; the IOPATH / checks tables of `prjeagle.sta.sdf` are the two
files in `prjeagle/data/eg4x20/`.

## License

ISC, see `LICENSE`.

## Releases

Release tags are named `vMAJOR.MINOR`. The `main` branch has a linear history.
