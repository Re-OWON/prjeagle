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
| [docs/tile-settings.md](docs/tile-settings.md) | `decoded.json`, the term syntax and how terms map to frame bits |

## Chip database

The chip database is built locally by the user from their own Anlogic TD 5.0.3
installation. No vendor-derived data is distributed in this repository: no
TD files, no `.bba` or `.bin` files, no vendor macro libraries.
`scripts/check-no-vendor.sh` checks a commit range (or the staged changes)
for such files and is meant to run as a pre-push hook.

## License

ISC, see `LICENSE`.

## Releases

Release tags are named `vMAJOR.MINOR`. The `main` branch has a linear history.
