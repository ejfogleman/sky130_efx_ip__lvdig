#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Pin-access check for sky130_efx_lvdig layouts (make pins).

Every cell must let a user connect to any pin with the library's standard
access, drawn on the L grid (L = 0.18 um) with no knowledge of the cell's
insides:

  - every port label (any layer) lies on the L grid;
  - every li (locali) pin label is exactly 2L x 2L;
  - a "standard pad" on an li pin -- met1 on the label box, with an mcon (efx
    mcon: viali inset L/2) and optionally a via1 on top -- is DRC clean:
      * li (locali or an li-carrying contact) lies under the whole mcon;
      * no met1 of another net within 0.14 um of the pad (met1.2) or under it.
        met1 of the pin's own net (it reaches the pin's li through a viali
        inside the label box) may touch or overlap the pad.

Checks run on a flattened copy of each cell (Magic "flatten"): the device
subcells hold li (source/drain strips) that the cell's own .mag file doesn't
show. Flattened files go to lvs/pins/ (git-ignored).

  scripts/check_pins.py [cell ...]   # default: every sky130_efx_lvdig__ layout
                                     # in mag/ except allcells
Exit status 1 if any pin fails.
"""
import glob
import math
import os
import subprocess
import sys

L = 36            # 0.18 um in Magic internal units (magscale 1 2: 0.005 um)
M1_SPACE = 28     # 0.14 um, met1.2
# layers that carry li: locali and the contacts to or from it
LI = {"locali", "viali", "polycont", "ndiffc", "pdiffc", "nsubdiffcont",
      "psubdiffcont"}
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "lvs", "pins")


def flatten(cells):
    os.makedirs(OUT, exist_ok=True)
    tcl = []
    for c in cells:
        tcl += [f"load {c}", f"flatten {c}_flat", f"load {c}_flat",
                f"save {OUT}/{c}"]
    tcl.append("quit -noprompt")
    subprocess.run(["magic", "-dnull", "-noconsole"], input="\n".join(tcl),
                   text=True, cwd=os.path.join(ROOT, "mag"), check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def parse(path):
    layer, rects, labels = None, {}, []
    with open(path) as f:
        for line in f:
            t = line.split()
            if not t:
                continue
            if t[0] == "<<":
                layer = t[1]
            elif t[0] == "rect":
                rects.setdefault(layer, []).append(tuple(map(int, t[1:5])))
            elif t[0] in ("flabel", "rlabel") and "." not in t[-1]:
                # flabel <layer> [s] x0 y0 x1 y1 ...: "s" marks a sticky label;
                # names with "." are the flattened device cells' own labels
                k = 3 if t[2] == "s" else 2
                labels.append((t[1], tuple(map(int, t[k:k + 4])), t[-1]))
    return rects, labels


def touch(a, b):
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def gap(a, b):
    dx = max(b[0] - a[2], a[0] - b[2], 0)
    dy = max(b[1] - a[3], a[1] - b[3], 0)
    return math.hypot(dx, dy)


def components(rects):
    """met1 rectangles grouped into connected shapes (union-find)."""
    parent = list(range(len(rects)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i, a in enumerate(rects):
        for j in range(i):
            if touch(a, rects[j]):
                parent[find(i)] = find(j)
    return [find(i) for i in range(len(rects))]


def covered(box, rects):
    x0, y0, x1, y1 = box
    return all(any(a <= x <= c and b <= y <= d for a, b, c, d in rects)
               for x in range(x0, x1 + 1, 2) for y in range(y0, y1 + 1, 2))


def check(cell, path):
    rects, labels = parse(path)
    m1 = rects.get("metal1", [])
    comp = components(m1)
    li = [r for k, v in rects.items() if k in LI for r in v]
    viali = rects.get("viali", [])
    errors = []
    for layer, b, name in labels:
        if any(v % L for v in b):
            errors.append(f"{name} ({layer}): label {b} not on the L grid")
            continue
        if layer != "locali":
            continue
        if (b[2] - b[0], b[3] - b[1]) != (2 * L, 2 * L):
            errors.append(f"{name}: li label is {(b[2]-b[0])*.005:.2f} x "
                          f"{(b[3]-b[1])*.005:.2f} um, not 2L x 2L")
            continue
        pad = b
        mc = (b[0] + L // 2, b[1] + L // 2, b[2] - L // 2, b[3] - L // 2)
        if not covered(mc, li):
            errors.append(f"{name}: no li under the whole mcon of a pad on "
                          f"the label (li narrower than 2L?)")
        # the pin's own met1: shapes reached through a viali in the label box
        # (Magic stores a contact as its own layer, cut out of the metals, so
        # the met1 around a viali touches it rather than overlapping it)
        own = {comp[i] for i, r in enumerate(m1)
               if any(overlap(v, b) and touch(v, r) for v in viali)}
        for i, r in enumerate(m1):
            if comp[i] in own:
                continue
            if overlap(r, pad):
                errors.append(f"{name}: other-net met1 {r} under the pad")
            elif gap(r, pad) < M1_SPACE:
                errors.append(f"{name}: other-net met1 {r} "
                              f"{gap(r, pad)*.005:.3f} um from the pad "
                              f"(needs 0.14)")
    return errors


def main():
    cells = sys.argv[1:] or sorted(
        os.path.basename(p)[:-4]
        for p in glob.glob(os.path.join(ROOT, "mag", "sky130_efx_lvdig__*.mag"))
        if not p.endswith("__allcells.mag"))
    cells = [c if c.startswith("sky130_efx_lvdig__") else
             "sky130_efx_lvdig__" + c for c in cells]
    flatten(cells)
    nbad = 0
    for c in cells:
        errs = check(c, os.path.join(OUT, c + ".mag"))
        if errs:
            nbad += 1
            print(f"{c}:")
            for e in errs:
                print("   " + e)
    print(f"pins: {len(cells)} cells, {nbad} with pin-access errors")
    return 1 if nbad else 0


if __name__ == "__main__":
    sys.exit(main())
