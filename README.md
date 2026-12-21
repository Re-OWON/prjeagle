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

## Chip database

The chip database is built locally by the user from their own Anlogic TD 5.0.3
installation. No vendor-derived data is distributed in this repository: no
TD files, no `.bba` or `.bin` files, no vendor macro libraries.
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
input clocks, clocks to analyse) are arguments; the IOPATH / checks tables of `prjeagle.sta.sdf` are learned from a
TD-built design's SDF and stay local like the preload files.

## License

ISC, see `LICENSE`.

## Releases

Release tags are named `vMAJOR.MINOR`. The `main` branch has a linear history.
