#!/usr/bin/env python3
"""Erase the handwritten "Nom" and "Prénom" fields from scanned exam copies.

Each page of the exam has, in its top-right corner, a framed box

    +--------------------------+
    | Nom : ________________   |
    | Prénom : _____________   |
    | Section : ____________   |
    +--------------------------+

The script renders every page of a scanned PDF, locates that box (its
position, size and rotation are measured on the scan, so slightly skewed
or shifted scans are handled), paints the "Nom" and "Prénom" value areas
white and writes a new PDF made of the cleaned page images.  Because the
pages are rasterized, nothing of the erased text survives in the output
(unlike drawing a white rectangle over the original PDF content).

Usage:
    python3 anonymize.py scan1.pdf [scan2.pdf ...] [-o OUTDIR] [--debug]

Requirements: pip install pymupdf opencv-python-headless numpy
Debian: apt install python3-pymupdf python3-opencv python3-numpy
"""

import argparse
import math
import sys
from pathlib import Path

import cv2
import numpy as np
import pymupdf

# ---------------------------------------------------------------------------
# Geometry of the identification box, measured on exam260610.pdf (in points).
# Only ratios are used, so the absolute scale of the scan does not matter.
BOX_W = 532.9 - 374.2          # frame width
BOX_H = 106.9 - 43.15          # frame height
BOX_ASPECT = BOX_W / BOX_H     # ~2.49

# Areas to erase, as fractions of the box: (u0, v0, u1, v1) with u along
# the width (left -> right) and v along the height (top -> bottom).
# "Nom :" ends at u~0.23, "Prénom :" at u~0.335; the Nom/Prénom rows
# separate at v~0.366 and the "Section" row starts at v~0.72.
FRAME_INSET = 1.0 / BOX_W      # stay just inside the frame lines
ERASE_ZONES = [
    (0.240, FRAME_INSET * BOX_W / BOX_H, 1 - FRAME_INSET, 0.366),   # Nom
    (0.345, 0.366, 1 - FRAME_INSET, 0.690),                         # Prénom
]
# ---------------------------------------------------------------------------


def find_box(gray, dpi):
    """Return the 4 corners (TL, TR, BR, BL, in reading orientation) of the
    identification box in the grayscale page image, or None."""
    px_per_pt = dpi / 72.0
    exp_w, exp_h = BOX_W * px_per_pt, BOX_H * px_per_pt

    _, bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    # Thicken the thin frame lines so that a slight skew does not break them
    # into pieces shorter than the kernels below.
    bw = cv2.dilate(bw, np.ones((3, 3), np.uint8))

    # Keep only the long straight lines (drops the handwriting, which may
    # touch the frame) ...
    def lines(kw, kh, max_w, max_h):
        k = cv2.getStructuringElement(cv2.MORPH_RECT, (kw, kh))
        m = cv2.morphologyEx(bw, cv2.MORPH_OPEN, k)
        # ... except those much longer than the box, such as the rule under
        # the exam title that runs into the frame.
        n, lab, stats, _ = cv2.connectedComponentsWithStats(m)
        too_long = (stats[:, cv2.CC_STAT_WIDTH] > max_w) \
            | (stats[:, cv2.CC_STAT_HEIGHT] > max_h)
        too_long[0] = False
        m[too_long[lab]] = 0
        return m

    hl = lines(max(int(exp_w / 6), 3), 1, 1.3 * exp_w, math.inf)
    vl = lines(1, max(int(exp_h / 5), 3), math.inf, 1.3 * exp_h)
    frame = cv2.dilate(hl | vl, np.ones((5, 5), np.uint8))
    contours, _ = cv2.findContours(frame, cv2.RETR_EXTERNAL,
                                   cv2.CHAIN_APPROX_SIMPLE)

    best, best_score = None, math.inf
    for c in contours:
        # The frame is often not closed on the scan (faint or broken lines),
        # so work with its convex hull rather than with the contour itself.
        c = cv2.convexHull(c)
        (cx, cy), (w, h), angle = cv2.minAreaRect(c)
        if w < h:                       # normalise so that w is the long side
            w, h = h, w
            angle += 90
        # The scan may be slightly scaled (scanner "fit to page"): allow 20%.
        if not (0.8 * exp_w < w < 1.2 * exp_w and 0.8 * exp_h < h < 1.2 * exp_h):
            continue
        if abs(w / h - BOX_ASPECT) > 0.25:
            continue
        # The hull must really look like a rectangle (an L-shaped or
        # triangular set of lines has a much smaller filled fraction).
        fill = cv2.contourArea(c) / (w * h)
        if fill < 0.9:
            continue
        score = abs(w / exp_w - 1) + abs(h / exp_h - 1) + (1 - fill)
        if score < best_score:
            best, best_score = c, score

    if best is None:
        return None

    # Undo the growth due to the two dilations above (1 + 2 px per side) so
    # that the corners lie on the frame lines.
    (cx, cy), (w, h), angle = cv2.minAreaRect(best)
    pts = cv2.boxPoints(((cx, cy), (w - 6, h - 6), angle))  # any order
    # Sort into TL, TR, BR, BL for an (almost) upright box.
    s, d = pts.sum(axis=1), np.diff(pts, axis=1).ravel()
    tl, br = pts[np.argmin(s)], pts[np.argmax(s)]
    tr, bl = pts[np.argmin(d)], pts[np.argmax(d)]
    # The box lives in the top half of the page; if it is found in the
    # bottom half, the sheet was scanned upside down: swap the corners.
    if (tl[1] + br[1]) / 2 > gray.shape[0] / 2:
        tl, tr, br, bl = br, bl, tl, tr
    return np.array([tl, tr, br, bl], dtype=np.float32)


def box_to_image(corners, u, v):
    """Map box-relative coordinates (u, v) in [0,1]^2 to image pixels."""
    tl, tr, br, bl = corners
    top = tl + (tr - tl) * u
    bottom = bl + (br - bl) * u
    return top + (bottom - top) * v


def erase_fields(img, corners):
    for (u0, v0, u1, v1) in ERASE_ZONES:
        poly = np.array([box_to_image(corners, u, v)
                         for u, v in [(u0, v0), (u1, v0), (u1, v1), (u0, v1)]])
        cv2.fillPoly(img, [np.round(poly).astype(np.int32)], (255, 255, 255),
                     lineType=cv2.LINE_AA)


def anonymize(src, dst, dpi=200, quality=80, debug_dir=None):
    doc = pymupdf.open(src)
    out = pymupdf.open()
    failures = []
    for i, page in enumerate(doc):
        pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB)
        img = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w, 3).copy()
        gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)

        corners = find_box(gray, dpi)
        if corners is None:
            failures.append(i + 1)
        else:
            erase_fields(img, corners)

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
                    help="resolution of the output pages (default: 200)")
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
                  f"{', '.join(map(str, failures))}", file=sys.stderr)


if __name__ == "__main__":
    main()
