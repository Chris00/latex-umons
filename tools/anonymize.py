#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy", "opencv-python-headless", "pymupdf"]
# ///
"""Erase the handwritten "Nom" and "Prénom" fields from scanned exam copies.

Each page of the exam has, in its top-right corner, a framed box

    +--------------------------+
    | Nom : ________________   |
    | Prénom : _____________   |
    | Matricule : __________   |   (optional)
    | Section : ____________   |   (optional)
    +--------------------------+

The script renders every page of a scanned PDF, locates that box (its
position, size and rotation are measured on the scan, so slightly skewed
or shifted scans are handled), paints the "Nom" and "Prénom" value areas
white (as well as what overflows past the right side of the box, except
red ink, so as to keep the grader's marks) and writes a new PDF made of
the cleaned page images.  Because the pages are rasterized, nothing of the
erased text survives in the output (unlike drawing a white rectangle over
the original PDF content).  The "Matricule" and "Section" fields are kept.

Usage:
    python3 anonymize.py scan1.pdf [scan2.pdf ...] [-o OUTDIR] [--debug]

Requirements: either uv (https://docs.astral.sh/uv/), to be run as
    uv run anonymize.py scan1.pdf ...
or, on Debian, apt install python3-pymupdf python3-opencv python3-numpy
"""

# pyright: reportUnusedCallResult=false
import argparse
import sys
from pathlib import Path

import cv2
import numpy as np
import pymupdf

from idbox import DETECT_DPI, Layout, find_box, red_ink, render, zone_polygon


def erase_fields(img, corners, layout: Layout):
    for zone in layout.erase_zones():
        cv2.fillPoly(img, [zone_polygon(corners, zone)], (255, 255, 255))
    mask = np.zeros(img.shape[:2], np.uint8)
    for zone in layout.outside_zones():
        cv2.fillPoly(mask, [zone_polygon(corners, zone)], 1)
    img[(mask > 0) & ~red_ink(img)] = 255


def anonymize(src, dst, dpi=200, quality=80, debug_dir=None):
    doc = pymupdf.open(src)
    out = pymupdf.open()
    failures: list[int] = []
    for i, page in enumerate(doc):
        img = render(page, dpi)
        # The box is always searched for at the same resolution, whatever
        # the output one: the detection needs the frame lines to be a few
        # pixels thick and its tolerances are tuned for that resolution.
        if dpi == DETECT_DPI:
            gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
        else:
            gray = cv2.cvtColor(render(page, DETECT_DPI), cv2.COLOR_RGB2GRAY)
        found = find_box(gray, DETECT_DPI)
        corners = None
        if found is None:
            failures.append(i + 1)
        else:
            corners, layout = found
            corners *= dpi / DETECT_DPI          # to output image pixels
            erase_fields(img, corners, layout)

        if debug_dir is not None:
            dbg = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
            if corners is not None:
                cv2.polylines(dbg, [np.round(corners).astype(np.int32)], True,
                              (0, 0, 255), 2)
            cv2.imwrite(str(debug_dir / f"{Path(src).stem}-p{i + 1:02d}.png"), dbg)

        ok, jpg = cv2.imencode(".jpg", cv2.cvtColor(img, cv2.COLOR_RGB2BGR),
                               [cv2.IMWRITE_JPEG_QUALITY, quality])
        new = out.new_page(width=page.rect.width, height=page.rect.height)
        new.insert_image(new.rect, stream=jpg.tobytes())

    out.save(dst, garbage=4, deflate=True)
    return failures


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pdfs", nargs="+", type=Path, help="scanned exam copies")
    ap.add_argument("-o", "--outdir", type=Path, default=Path("anonymized"),
                    help="output directory (default: ./anonymized)")
    ap.add_argument("--dpi", type=int, default=200,
                    help="resolution of the output pages (default: 200); "
                    + "the box is always detected at %d dpi" % DETECT_DPI)
    ap.add_argument("--quality", type=int, default=80,
                    help="JPEG quality of the output pages (default: 80)")
    ap.add_argument("--debug", action="store_true",
                    help="also save PNGs of each page with the detected box")
    args = ap.parse_args()

    args.outdir.mkdir(parents=True, exist_ok=True)
    debug_dir = None
    if args.debug:
        debug_dir = args.outdir / "debug"
        debug_dir.mkdir(exist_ok=True)

    for src in args.pdfs:
        dst = args.outdir / src.name
        if dst.resolve() == src.resolve():
            sys.exit(f"Refusing to overwrite the input {src}")
        failures = anonymize(src, dst, args.dpi, args.quality, debug_dir)
        print(f"{src} -> {dst}")
        if failures:
            # Usually blank versos / scratch pages, but worth a glance.
            print(f"  no Nom/Prénom box found (page left unchanged): "
                  + f"{', '.join(map(str, failures))}", file=sys.stderr)


if __name__ == "__main__":
    main()
