"""Build the prjeagle chip database from a local Anlogic TD 5.0.3 installation.

    python -m prjeagle.importer <TD dir> <out db dir> [--chip eagle_20]

The database layout is specified in docs/db-format.md. Everything in it is derived from the user's own
TD installation; none of it is distributed with prjeagle.
"""
import hashlib
import json
import os
import shutil
import time

from . import tdarch, timinglib

FORMAT_VERSION = 1
TD_VERSION = "5.0.3"
DEFAULT_CHIP = "eagle_20"
# sha256 of the TD 5.0.3 architecture files this importer was checked against (other files: warning only)
KNOWN_SHA256 = {
    "eagle_20": "2ddd3142aac023aaf7bc03a4823e44f41d1eefe3ff8b1432d67f6e1a86978609",
}


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def family(chip):
    return chip.split("_")[0]


def td_files(td_dir, chip):
    arch = os.path.join(td_dir, "arch")
    return os.path.join(arch, chip + ".db"), os.path.join(arch, family(chip) + "_macro.v")


def import_td(td_dir, out_dir, chip=DEFAULT_CHIP, log=print):
    t0 = time.time()
    db_path, macro_path = td_files(td_dir, chip)
    for p in (db_path, macro_path):
        if not os.path.isfile(p):
            raise SystemExit("importer: missing TD file %s (is %s a TD %s install?)" % (p, td_dir, TD_VERSION))
    db_sha = sha256(db_path)
    known = KNOWN_SHA256.get(chip)
    if known and known != db_sha:
        log("importer: warning: %s differs from the TD %s file this importer was checked against" %
            (os.path.basename(db_path), TD_VERSION))

    text, bits, tiles = tdarch.read_arch(db_path)
    tdarch.write_db(text, bits, tiles, out_dir)

    os.makedirs(os.path.join(out_dir, "timing"), exist_ok=True)
    lib = timinglib.parse(text)
    with open(os.path.join(out_dir, "timing", "timinglib.json"), "w") as f:
        json.dump(lib, f, indent=1)

    os.makedirs(os.path.join(out_dir, "macros"), exist_ok=True)
    macro_out = os.path.join(out_dir, "macros", os.path.basename(macro_path))
    shutil.copyfile(macro_path, macro_out)

    meta = {
        "format_version": FORMAT_VERSION,
        "chip": chip,
        "td_version": TD_VERSION,
        "sources": {
            "arch_db": {"file": "arch/" + os.path.basename(db_path), "sha256": db_sha},
            "macros": {"file": "arch/" + os.path.basename(macro_path), "sha256": sha256(macro_path)},
        },
        "files": {
            "arch": "arch.txt",
            "tilegrid": "tilegrid.json",
            "bits": "bits/<tile type>.json",
            "timinglib": "timing/timinglib.json",
            "macros": "macros/" + os.path.basename(macro_path),
        },
        "counts": {"arch_lines": len(text), "bit_types": len(bits), "tiles": len(tiles),
                   "timing_cells": len(lib["cells"]), "timing_gclk": len(lib["gclk"]),
                   "timing_wire": len(lib["wire"]), "timing_derate": len(lib["derate"])},
    }
    with open(os.path.join(out_dir, "meta.json"), "w") as f:
        json.dump(meta, f, indent=1)
        f.write("\n")
    log("importer: %s -> %s: %d arch lines, %d bit types, %d tiles, timing %d/%d/%d/%d, %.1f s" % (
        db_path, out_dir, len(text), len(bits), len(tiles), len(lib["cells"]), len(lib["gclk"]),
        len(lib["wire"]), len(lib["derate"]), time.time() - t0))
    return meta
