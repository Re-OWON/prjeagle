import argparse

from . import DEFAULT_CHIP, import_td


def main():
    ap = argparse.ArgumentParser(prog="python -m prjeagle.importer",
                                 description="Build the prjeagle chip database from a local TD 5.0.3 install.")
    ap.add_argument("td_dir", help="TD installation directory (contains arch/)")
    ap.add_argument("out_dir", help="output database directory (created)")
    ap.add_argument("--chip", default=DEFAULT_CHIP, help="TD architecture name (default %(default)s)")
    a = ap.parse_args()
    import_td(a.td_dir, a.out_dir, a.chip)


if __name__ == "__main__":
    main()
