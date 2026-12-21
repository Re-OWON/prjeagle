#!/usr/bin/env python3
"""Routing architecture of the EG4X20 from the chip database arch.txt.

Reads three sections of `unlogic.py --decrypt` output:
  pip groups   per tile type: mux destination wire -> list of source wires
               (group 0 = the logic/routing tile used by plb and pib tiles;
               an entry with one source and no config bit is a fixed connection)
  block table  block type name -> id  (lines 'adc 39', 'lslice 91', ...)
  port maps    block id -> site -> port -> [(wire, dx, dy)] in the routing tiles

Usage: python -m prjeagle.routing ARCH.TXT   (prints a summary)
"""
import collections
import sys


def _ints(f):
    return all(x.lstrip("-").isdigit() for x in f)


class Arch:
    def __init__(self, path):
        L = open(path).read().split("\n")
        self.lines = L
        self._find_sections()
        self._parse_pips()
        self._parse_ports()

    def _find_sections(self):
        L = self.lines
        # pip section starts with the routing tile header '0 40 0 71 150' (x0 x1 y0 y1 n)
        self.pip_start = next(i for i, l in enumerate(L) if l.split() == ["0", "40", "0", "71", "150"])
        # block table: first line 'adc <n>' after the pip section
        self.blk_start = next(i for i in range(self.pip_start, len(L)) if L[i].startswith("adc "))
        self.arch_line = next(i for i in range(self.blk_start, len(L)) if L[i].startswith("4 architecture"))

    def _parse_pips(self):
        L = self.lines
        self.groups = []
        cur = None
        for k in range(self.pip_start, self.blk_start):
            f = L[k].split()
            if len(f) == 5 and _ints(f):
                cur = {"line": k + 1, "hdr": f, "mux": {}}
                self.groups.append(cur)
            elif cur is not None and len(f) >= 2 and f[1].isdigit() and not f[0].isdigit():
                n = int(f[1])
                cur["mux"][f[0]] = f[2:2 + n]
        self.route = self.groups[0]["mux"]

    def _parse_ports(self):
        L = self.lines
        k = self.blk_start
        self.block_id = {}
        while True:
            f = L[k].split()
            if len(f) == 2 and not f[0].isdigit() and f[1].isdigit():
                self.block_id[f[0]] = int(f[1])
                k += 1
            else:
                break
        self.block_name = {v: n for n, v in self.block_id.items()}
        self.ports = {}   # block id -> site -> port -> [(wire, dx, dy)]
        while k < self.arch_line:
            f = L[k].split()
            if len(f) != 2 or not _ints(f):
                k += 1
                continue
            bid, nsites = int(f[0]), int(f[1])
            k += 1
            sites = {}
            for _ in range(nsites):
                site, nports = map(int, L[k].split())
                k += 1
                ports = {}
                for _ in range(nports):
                    p = L[k].split()
                    name, n = p[0], int(p[2])
                    k += 1
                    toks = []
                    while len(toks) < 4 * n:      # locations: 4 tokens each, may share a line
                        toks += L[k].split()
                        k += 1
                    ports[name] = [(toks[j + 1], int(toks[j + 2]), int(toks[j + 3]))
                                   for j in range(0, 4 * n, 4)]
                sites[site] = ports
            self.ports[bid] = sites
            if bid == max(self.block_id.values()):
                break


def main():
    a = Arch(sys.argv[1])
    print("pip groups:", len(a.groups), "routing tile muxes:", len(a.route))
    fixed = {d: s[0] for d, s in a.route.items() if len(s) == 1}
    print("routing tile fixed connections:", len(fixed), sorted(fixed.items())[:40])
    print("blocks:", a.block_id)
    for bid, sites in sorted(a.ports.items()):
        dys = collections.Counter(dy for s in sites.values() for locs in s.values() for _, dx, dy in locs)
        dxs = collections.Counter(dx for s in sites.values() for locs in s.values() for _, dx, dy in locs)
        multi = sum(1 for s in sites.values() for locs in s.values() if len(locs) != 1)
        print("  %-16s id %2d sites %s ports/site %s dx %s dy %s multi-loc %d" % (
            a.block_name.get(bid), bid, sorted(sites), [len(p) for p in sites.values()],
            dict(dxs), dict(sorted(dys.items())), multi))


if __name__ == "__main__":
    main()
