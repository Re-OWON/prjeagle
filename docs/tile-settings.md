# Tile settings (`decoded.json`) and their mapping to frame bits

A configured design is described per tile as a set of true **terms**. The chip database
([db-format.md](db-format.md), `bits/<tile type>.json`) says which frame bit is set for which
combination of terms. Encoding evaluates every bit expression on the terms; decoding inverts
that. The frames and the container are described in [bitstream-format.md](bitstream-format.md).

## decoded.json

One JSON object, tile instance name (as in `tilegrid.json`) -> object:

| Field | Meaning |
|---|---|
| `type` | tile type (the key into `bits/`) |
| `x`, `y` | grid position |
| `terms` | sorted list of the true terms of the tile, strings |

The decoder lists only used tiles (a tile with at least one set bit). The encoder reads the same
file; it needs only `terms` per tile.

Two readable renderings of the same data are written by the decoder: `tiles.txt` (one block per used
tile, `.tile <name> <type> x=<x> y=<y> bits=<set bits> mismatches=<n>`, followed by one line per
setting) and `settings.csv` (columns: tile, type, x, y, kind, key, value).

## Term syntax

A term is `KIND(arg,arg,...)`, no spaces, arguments separated by commas; the two constants `TRUE` and
`FALSE` have no arguments. Names are upper case in the database.

| Term | Meaning | Boolean or value |
|---|---|---|
| `ARCVAL(dst,src)` | the routing arc src -> dst is used (a pip) | boolean |
| `PROPERTY(site.prop,value)` | property `prop` of site `site` has value `value` (an enumerated or binary string such as `ENABLE`, `INV`, `4`, `0000000000000101`) | boolean per value |
| `MEMORY(site,name,i)` | bit i of a numeric memory value of the site, e.g. LUT contents, delay | bit of a number |
| `SELECTOR(site,name,i)` | bit i of a numeric setting, e.g. a divider, a phase, a RAM id | bit of a number |
| `COMP(site)` | the site is used | boolean |
| `WIRE(w)` | the wire w is used (clock enable of a clock-tree wire) | boolean |
| `PORTS(site.pin,x)` | the pin is used (the second argument: meaning unknown) | boolean |

`MEMORY` and `SELECTOR` terms are listed one per set bit: `MEMORY(SLICE0,LUT0,5)` present means bit 5
of that value is 1. A value is `sum(1 << i)` over its present terms; `tiles.txt` prints it as
`mem <site>.<name> = 0x...`. A `PROPERTY` group with several true values is joined with `|` in the
text rendering (`prop IOL2.TSMUX = 0|INV`): both values are true for that property, the bits of both are set.

Terms are scoped to their tile. For a routing tile (`plb` / `pib`) the arcs are the tile's own
muxes; for a clock tile the same `ARCVAL(dst,src)` form names the wires of that tile type. Some
arcs have no config bit (fixed connections, or the all-zero choice of a mux); such an arc has no
term. A mux whose selected input is the all-zero choice therefore shows no term at all.

## From a term to a frame bit

An entry of `bits/<type>.json` has a name, an offset (`frame`, `bit`) inside the bit block of a base
tile, and a boolean expression over operand letters (`expr` infix, `rpn` postfix, `data` letter ->
term). Operators: `+` or, `*` and, `~` not, constants `TRUE` / `FALSE`. Entries with `pll_info` = 1 are
bits of a PLL memory block, not of the frames.

Position of an entry of tile T:

1. Base tile B = T when the entry's `type` is `NONE`; otherwise the tile of that type at
   (`T.x + xoff`, `T.y + yoff`) (a bit of one tile may live in the block of a neighbour or of an
   overlaid tile).
2. Database position = (`B.start_frame` + `frame`, `B.start_bit` + `bit`).
3. File position = (frame, `layout(bit)`), the 3892 -> 3904 bit map of the frame bit order in
   [bitstream-format.md](bitstream-format.md). Frame k is frame k of the 1259-frame main write.

The bit is set when the expression is true under the tile's terms (an operand letter whose term is not in
`terms` is false). Several entries, of the same or of different tiles, can share one file position;
the bit is the OR of their expressions. Bits not claimed by any entry never occur.

PLL entries: the PLL tile's terms are evaluated the same way, but the result bit is written into the
type 1 memory block of that PLL (word `frame`, bit `bit` counted from the word's least significant
bit, see "Memory blocks" in bitstream-format.md); the PLL number is the digit in the tile type of
the PLL site at that grid position (`pll<n>`).

## Decoding (frames -> terms)

Per used tile, with `bits[i]` the frame bit of entry i:

1. An entry whose whole expression is one term sets that term when the bit is set (this covers
   `MEMORY` / `SELECTOR` bits and many `PROPERTY`s).
2. A term that is a plain OR operand (not inside an `*` or `~`) is a candidate when every
   entry using it that way has its bit set; `MEMORY` / `SELECTOR` terms are excluded (step 1). Candidates in
   one group are those that share the arc destination (`ARCVAL`, group key the dst) or the property (`PROPERTY`,
   key `site.prop`); a candidate whose entry set is a strict subset of another candidate's entry set in the
   same group is dropped (the larger one explains more bits).
3. Every entry is re-evaluated with the terms found and compared with its bit. A mismatch is
   repaired by a local search: change the value of one group or flip one independent term while
   the number of mismatches drops, then try pairs of changes, then all combinations of the
   property groups of one site (budget 20000 per site). Mismatches left over are
   reported (`!mismatch ...` lines in `tiles.txt`) and are the measure of a wrong decode.
4. A group that still has several true values (for example `0|1`) keeps the single value that
   reproduces all bits, if exactly one does.

Shared positions: a set bit claimed by several entries is explained when any claimant's expression
evaluates true. A claimant that shares its position only with entries whose expression is the
constant `FALSE` (database filler) is the only possible source and is decoded as a normal bit.
The other claimants of a shared bit are "soft": a set bit may stay unexplained for them (it can
come from the other claimant), but an unset bit that the expression says is true is still a mismatch.
Entries whose whole expression is the constant `FALSE` ("never set") also include the entries the
database ships with a lone `(` instead of an expression; they evaluate false.

The decoder is deterministic. The result is not proven unique: different term sets can give the
same bits in principle; the checks are the re-evaluation of step 3 and the round trip
(encode(decode(frames)) = frames). A round trip that lost two bits once came from a soft rule that
was too wide (every shared bit treated as soft), which is why the rule above is as narrow as it is.

## Encoding conventions seen in decoded designs

These are the conventions our placer-output encoder follows; each is inferred from decoded vendor
builds of small designs (we call such a build an oracle):

- Routing arcs: one `ARCVAL(dst,src)` in the routing tile at the sink's grid position, from the pip name
  `X<x>Y<y>/<dst>/<src>`. Pips with no config bit give no term.
- LUT contents: `MEMORY(SLICE<s>,LUT<k>,i)` per set bit i of the 16-bit INIT (LSLICE sites use
  `LUTF<k>`).
- Registers: `PROPERTY(SLICE<s>.REG<k>_SD,F)` selects the flip-flop input; set/reset mode and the
  clock-enable / set-reset / clock inversion are `REG<k>_REGSET`, `CEMUX`, `SRMUX`, `SRMODE`,
  `CLKMUX`, `DFFMODE` properties; a bit-less default exists for each (the unconnected or
  non-inverted case writes `CEMUX,1` / `SRMUX,0`).
- IO: an `IOL<n>` site has `IOTYPE`, `DRIVE`, `SLEWRATE`, `PULLMODE`, `MODE` and `TSMUX`
  properties; our tool refuses a used pad that lacks `IOTYPE` or `PULLMODE`.
- Block RAM: `SELECTOR(<site>,RID,i)` and `SELECTOR(<site>,WID,i)` carry the memory-init block
  id (bit i of the id); the contents go to the type 0 memory blocks.
- PLL: `COMP(PLL)`, `ARCVAL(REFCLK,...)`, `ARCVAL(FBCLK,...)` for the clock inputs and
  `PROPERTY(PLL.<field>,<binary string>)` for each divider / phase / analog setting, the string
  being the field's bits MSB first. The vendor tool writes a default for a parameter the design
  leaves out; the encoder repeats these defaults.
- Configuration tile: `PROPERTY(CFG.DONE_PERSISTN,ENABLE)` and `PROPERTY(CFG.INIT_PERSISTN,ENABLE)` appear in
  every decoded design.
