# EG4 raw bitstream format

The raw bitstream of the EG4X20 die (EG4S20 / EG4X20 / EG4A20 device ids, see below) as
read and written by the prjeagle tools. The statements come from the parser and writer that
round-trip bitstreams byte for byte; they are an observed model, not a vendor specification.
Where the meaning of a field is not known it says "unknown". The chip database that maps frame
bits to design terms is described in [db-format.md](db-format.md); the term syntax in
[tile-settings.md](tile-settings.md).

All multi-byte integers are big endian. Bit numbering inside a byte is MSB first (bit 0 is
`0x80`).

## Stream layout

    FF x lead         lead-in, 0xFF bytes (32 in every stream we know)
    CC 55 AA 33       preamble
    header commands   f0 c2 c3 c7 c8 c1 ca c4, in this order
    f5                command, payload 00 00 (function unknown)
    pre-load          n x ( f1, f3 address, ec 1..2 frames, 15 x 00 ), n = 14 for the EG4X20 BG256
    f1                command, payload 00 00 (see "f1")
    ec                the main frame write: 1259 frames, 15 x 00 after the block
    ed ...            memory blocks (BRAM init, PLL settings), in (type, id) order
    f7                done, payload 00 00
    pad               0xFF run, then a run of 0x00 (see "Tail")

Between two items the parser accepts runs of `FF`, `00` or `EE` bytes as padding. The parser finds
the preamble by search; everything before it is ignored.

## Command blocks

Every command except `ec` and `ed` has this form:

| Offset | Size | Field |
|---|---|---|
| 0 | 1 | op |
| 1 | 1 | flag (0 in every stream we write; unknown whether other values occur) |
| 2 | 2 | size = payload length + 2 (the CRC counts) |
| 4 | size - 2 | payload |
| 2 + size | 2 | CRC16 over bytes 0 .. 2 + size - 1 |

### Header commands

Header fields are 32-bit words (4 payload bytes), written in this order, each with the form above:

| Field | Op | Meaning |
|---|---|---|
| `idcode` | `f0` | device id. Known values: `00014C35` (EG4X20 / EG4X15, BG256), `0A014C35` (EG4S20, BG256), `08014C35` (EG4A20, BG256) |
| `cfg1` | `c2` | configuration options. Bit 12 = "persist" (config pins stay in user mode after configuration; needed by the multiboot trigger), see "cfg1 persist bit". Other bits: meaning unknown; `69010500` with bit 12 masked in every stream we know |
| `cfg2` | `c3` | configuration options. Bits 23..26 = PLL enable, bit 23 + k enables the PLL with block id k (set exactly when the stream has a type 1 memory block with id k). Bit 0 = multiboot enable (set exactly when the design instantiates the multiboot primitive; without it the chip ignores the reboot pin). Other bits: `d0304bb0` with bits 23..26 and 0 masked in every stream we know, meaning unknown |
| `frames` | `c7` | high 16 bits = number of frames in the main write, low 16 bits = bytes per frame. Here 1259 and 488 (3904 bits) |
| `mem_frame` | `c8` | bytes per memory block, here 1152 (9216 bits) |
| `usercode` | `c1` | a design id word. No function in configuration found; TD writes a different value per design (of the form `00aabbaa` in TD 5.0.3, `00000000` in TD 4.6), the meaning is otherwise unknown |
| `cfg_ca` | `ca` | unknown. `00000000` in every TD 4.6 and TD 5.0.3 build we know; `03f00000` in a vendor-built stream read from a product's flash; changing it showed no effect |
| `cfg_c4` | `c4` | unknown, `00000038` in every stream we know |

### f5, f1, f3, f7

- `f5`: written once after the header, payload `00 00`. Function unknown.
- `f1`: payload `00 00`, written before every frame write. The name "reset crc" in our notes is a
  guess from its position; unknown.
- `f3`: frame address, a one-hot mask of 158 bytes (size field 160, so the mask has 1264 bits). The
  frame address is the index of the set bit counted from the most significant bit of the first
  byte. The next `ec` writes starting at this address.
- `f7`: end of configuration ("done"), payload `00 00`.

## Frames (`ec`)

| Offset | Size | Field |
|---|---|---|
| 0 | 1 | `ec` |
| 1 | 1 | flag, `f0` in every stream we know (meaning unknown) |
| 2 | 2 | n = number of frames |
| 4 | 488 | frame 0 data |
| 492 | 2 | CRC16 of frame 0 |
| 494 | 4 | zero |
| 498 + 494 k | ... | frame k+1: 488 data, 2 CRC, 4 zero |

The CRC of the first frame covers the 4 header bytes plus its 488 data bytes; the CRC of every
other frame covers its 488 data bytes only. A block ends after the last frame's 4 zero bytes.

Our model of the frame address: an `ec` block writes its frames to consecutive addresses starting
at the address of the most recent `f3`. The main write has no `f3` of its own and starts at the
address of the last pre-load write (address 6 in the streams we know). Frame k of the main
write is frame k of the database (`start_frame` in tilegrid.json). Whether the hardware
continues counting from the previous block instead is unknown; the model reproduces every stream
we have byte for byte.

### Frame bit order

A frame has 3904 bits, file bit p = byte p // 8, bit 7 - p % 8 (MSB first). The database numbers
only 3892 bits per frame; a database bit b maps to file bit

    p = b                   for b < 974
    p = b + 6               for 974 <= b < 2920
    p = b + 12              for b >= 2920

(6 unused bits are inserted before database bits 974 and 2920, at the two global clock spine rows
y = 54 and y = 18. No database bit maps to the file positions 974..979 and 2926..2931.) Five
other layouts (leading or trailing 12 unused bits, with and without reversed order, and the
reversed default) are kept as variants for the coverage check of set bits against the database;
the layout above is the one in use.

### Pre-load

Before the main write, a stream carries a fixed sequence of frame writes, each `f1`, an `f3`
address, an `ec` block of one or two frames, and 15 zero bytes. Their purpose is unknown (they
write to the same address range as the main write, which then overwrites them in the parser's
model). The sequence depends on the device / package and the vendor tool version, not on the
design: 146 TD 5.0.3 builds of the EG4X20 in the BG256 package carry the same 14 writes (as does a
vendor-built stream read from a product's flash); TD 4.6 writes 8, and other packages (BGA256A
with idcode `08014C35`: 25, QFN88 with `0C014C35`: 2) write other sequences.

The 14 writes for the EG4X20 BG256 (TD 5.0.3), in stream order. "Set bits" are the frame's
file bits (see "Frame bit order"), every other bit of the 488-byte frame is 0; a write of two
frames lists the bits of each frame separated by `|`.

| # | Address | Set bits |
|---|---|---|
| 0 | 1262 | 751 946 1083 1329 1362 1407 1440 1491 1524 1602 |
| 1 | 959 | 13 |
| 2 | 928 | 11 \| 37 |
| 3 | 835 | 11 \| 37 |
| 4 | 526 | 37 |
| 5 | 6 | 1083 1407 |
| 6 | 1263 | 937 1338 1431 1500 1593 \| 751 760 946 1083 1092 1329 1353 1362 1407 1416 1440 1491 1515 1524 1602 |
| 7 | 960 | 3 |
| 8 | 930 | 16 |
| 9 | 928 | 11 15 |
| 10 | 837 | 16 |
| 11 | 835 | 11 15 |
| 12 | 527 | 15 |
| 13 | 6 | 1083 1092 1407 1416 |

In the database these bits fall into routing tiles at the chip edge (x = 40 and y = 71) and the
left / right IO tiles; one (write 4) is at a position no database entry names. Writes 6..13 revisit
the addresses of writes 0..5 (some one or two frames later); why is unknown.

## Memory blocks (`ed`)

| Offset | Size | Field |
|---|---|---|
| 0 | 1 | `ed` |
| 1 | 2 | type |
| 3 | 1 | id |
| 4 | 1152 | data |
| 1156 | 2 | CRC16 over bytes 0 .. 1155 |
| 1158 | 4 | zero |

Known types:

- **Type 0: block RAM initial contents.** Id = the block RAM's `RID` number. A 9 Kbit block RAM
  uses one block of 1024 words of 9 bits, MSB first: word k = (parity bit k) << 8 | (data
  byte k). A 32 Kbit RAM uses four consecutive blocks (id a multiple of 4); word k of block j
  is data byte 1024 j + k; the 9th bit of each word is unused. The block ids are numbered by
  the vendor tool: all 9 Kbit RAMs first from 4 in order of cell name, then the 32 Kbit RAMs on the
  next multiples of 4, zero contents included (a RAM whose cell has no INIT parameters gets no
  block). The numbering is from observed streams of small designs; the rule for ids below 4 is unknown.
  In the vendor's Verilog the data are `INIT_00..` (256-bit words, byte 0 least significant) and
  `INITP_00..` (parity).
- **Type 1: PLL settings.** Id = the PLL number. The 1152 bytes are 32 identical copies of a
  36-byte record; a record is 32 words of 9 bits, MSB first. Byte 3 of the record holds the PLL
  number. Database entries with `pll_info` = 1 address these bits: `frame` = word index,
  `bit` = bit counted from the word's least significant bit.

Other types: unknown (none seen).

Written blocks are sorted by (type, id). An all-zero block is written when the design declares the
memory, even without content.

## CRC16

Polynomial `0x8005`, initial value 0, input and output not reflected, no final xor (the
common "CRC-16/BUYPASS" parameters). Check value: for the bytes `31 32 .. 39` the result is
`0xFEE8`.

## Tail

After `f7` the stream has a run of `FF` bytes (32) and then a run of `00` bytes. The zero count
is 1162 x (4 - number of PLL blocks written), 1162 being the size of one `ed` block with its CRC
and pad: 4648 with no PLL block, 3486 with one, 2324 with two, 1162 with three (0 with four, not seen). Checked on
every vendor stream we know: 663 TD 5.0.3 BG256 builds (89 with no PLL block, 555 with one, 18 with two, 1 with three:
ids 0, 1 and 3; no zero byte more or less in any), the earlier 150 TD 4.6 / 5.0.3 builds (0 and 2 blocks) and one
stream read from a product's flash (2 blocks). The count is the number of type 1 `ed` blocks, whatever their ids. The tail has no
known function. A loader that reads the stream from flash may need it as padding; unknown.

## cfg1 persist bit

Bit 12 of `cfg1` (`69010500` -> `69011500`) is set by one vendor bitgen option, `persist_bit:1` ("the SPI pins stay
configuration pins in user mode"); the design (netlist, pads, primitives) has no part in it. Evidence (vendor tool
runs, the same routed design written with different options): `-g persist_bit:1` alone gives `69011500`; against
the run without options 3 bytes differ (the cfg1 byte `05` -> `15` and its CRC16), nothing else. The tool reads only
the first `-g` option: `-g ucode:.. -g persist_bit:1` writes `69010500` (the persist option is ignored), and 22 calls
on another design that gave `ucode` first and then one of mclk frequency / divider, osc divider, cascade / jtag mode,
done phase, done pin override, multiboot enable or persist all wrote streams byte-identical to the run without
options, so they say nothing about those options. The persist option as the first option with a second one in the
same quoted string (`"persist_bit:1 mult_boot_en:1"`) also gives `69011500`. `cfg2` bit 0 (multiboot enable) is the
separate bit that follows the design's multiboot primitive (see the `cfg2` row); a stream that must reload by the
multiboot trigger needs both the primitive and the persist bit.

The bitstream generator takes the bit from the environment variable `EG4_PERSIST`: `1` sets it, `0` clears it, unset
leaves the params file's `cfg1` (generated default: clear). Nothing else in the stream changes with it.

## Generated defaults

The writer generates every container field that does not depend on a vendor tool run. A params
file (header words, lead-in, tail; the `extract` form) or a pre-load file overrides them, field by
field for the header words.

| Field | Source | Generated value |
|---|---|---|
| lead-in | generated | 32 x `FF` |
| `idcode` | generated | `00014C35` (EG4X20 BG256); other devices: params file |
| `cfg1` | generated | `69010500` (persist off); bit 12 on with the bitstream generator's persist option |
| `cfg2` | generated | `d0304bb0`, plus the PLL enable bits and the multiboot bit from the design |
| `frames` | generated | `04eb01e8` (1259 frames, 488 bytes) |
| `mem_frame` | generated | `00000480` (1152 bytes) |
| `usercode` | user choice | `00000000`; params file or the bitstream generator's usercode option |
| `cfg_ca` | generated | `00000000` (the TD value); the other known value only from a params file |
| `cfg_c4` | generated | `00000038` |
| `f5`, `f1`, `f7`, `f3` | generated | structure, see above |
| pre-load | generated for EG4X20 BG256 | the table in "Pre-load"; other packages or tool versions: pre-load file |
| memory blocks | from the design | block RAM contents and PLL settings |
| tail | generated | 32 x `FF`, then 1162 x (4 - PLL blocks) x `00` |

To record a params / pre-load file for a device or package without a generated pre-load, build a
design for it with the vendor tool and run `python -m prjeagle.bitwrite extract <raw stream>
params.json preload.json`. Such files come from a vendor tool run and stay out of this repository.

## Tools

| Tool | Does |
|---|---|
| parser | walks the stream (pad / command / `ec` / `ed` items), checks every CRC, `--dump DIR` writes `frames.bin` (1259 x 488 bytes in address order) and `bram/t<type>_id<NNN>.bin` |
| writer | `extract` records header, pre-load and block kinds from a stream; `write` rebuilds a stream from `frames.bin`, `bram/` and those records (byte-identical for unmodified input), or with `-` for a record from the generated defaults |
