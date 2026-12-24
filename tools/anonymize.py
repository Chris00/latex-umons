#!/usr/bin/env python3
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

Requirements: pip install pymupdf opencv-python-headless numpy
Debian: apt install python3-pymupdf python3-opencv python3-numpy
"""

# pyright: reportUnusedCallResult=false
import argparse
import math
import sys
from pathlib import Path
from typing import NamedTuple

import cv2
import numpy as np
import pymupdf

# ---------------------------------------------------------------------------
# Geometry of the identification boxes made by tests.cls (in points).  Only
# ratios are used, so the absolute scale of the scan does not matter.
BOX_W = 532.9 - 374.2          # frame width

IN = 1.5                       # stay just inside the frame lines...
OUT = 1.5                      # ... or just outside them


class Layout(NamedTuple):
    """A box.  The distances are measured from the top frame line; those of
    the labels are to the top of their characters (ascenders included)."""
    name: str
    height: float              # between the centres of the frame lines
    prenom: float              # label "Prénom :"
    third: float | None        # label of the 3rd line, if any

    # Areas are fractions of the box: (u0, v0, u1, v1) with u along the
    # width (left -> right) and v along the height (top -> bottom); (0, 0)
    # and (1, 1) are the centres of the top-left and bottom-right frame
    # corners.  "Nom :" ends at u~0.23 and "Prénom :" at u~0.335.

    def _limits(self):
        """Bottoms of the areas of Nom, of its descenders, and of Prénom."""
        end = self.height - IN if self.third is None else self.third
        return ((self.prenom - 4.6) / self.height,
                (self.prenom + 1.3) / self.height, end / self.height)

    def erase_zones(self):
        nom, desc, prenom = self._limits()
        right = 1 - IN / BOX_W
        return [
            (0.240, IN / self.height, right, nom),   # Nom
            (0.240, nom, 0.345, desc),   # descenders of Nom above "Prénom :"
            (0.345, nom, right, prenom),      # Prénom (with its descenders)
        ]

    def outside_zones(self):
        """Names written past the right side of the frame.  Only the non-red
        ink is erased there, so as to keep the grader's marks often put next
        to the box."""
        nom, _, prenom = self._limits()
        left = 1 + OUT / BOX_W
        return [(left, -0.050, 1.400, nom), (left, nom, 1.400, prenom)]


# The third line may be Matricule or Section: it is kept in both cases.
LAYOUTS = [
    Layout("2 lines, other pages", 49.8, 31.7, None),
    Layout("2 lines, first page", 52.8, 32.9, None),
    Layout("3 lines", 63.75, 27.0, 46.9),
    Layout("4 lines, other pages", 75.35, 22.8, 40.6),
    Layout("4 lines, first page", 83.7, 27.0, 46.9),
]
BOX_H = 63.75                  # typical height, for the size of the filters
BOX_H_MIN = min(la.height for la in LAYOUTS)
BOX_H_MAX = max(la.height for la in LAYOUTS)
# Tolerance on the height of a layout, relative to the width of the box.  It
# must exclude the title line, 6.5pt below the box on some first pages.
H_TOL = 0.04
# ---------------------------------------------------------------------------


def estimate_skew(bw, min_len: float):
    """Return the skew of the page in degrees (positive: the text lines go
    down to the right), from the long, nearly horizontal straight lines
    (frame of the identification box, rule under the title, ...)."""
    segs = cv2.HoughLinesP(bw, 1, np.pi / 720, threshold=int(min_len / 2),
                           minLineLength=int(min_len), maxLineGap=5)
    # No segment: None, or an empty array since OpenCV 5.1.
    if segs is None or len(segs) == 0:
        return 0.0
    # The shape is (n, 1, 4) with OpenCV 4 but (n, 4) with OpenCV 5.
    x0, y0, x1, y1 = np.reshape(segs, (-1, 4)).T.astype(float)
    ang = np.degrees(np.arctan2(y1 - y0, x1 - x0))
    ang = (ang + 90) % 180 - 90                 # direction-independent
    length = np.hypot(x1 - x0, y1 - y0)
    keep = np.abs(ang) < 10
    if not keep.any():
        return 0.0
    ang, length = ang[keep], length[keep]
    # Length-weighted median: robust to a few long handwritten strokes.
    order = np.argsort(ang)
    cum = np.cumsum(length[order])
    return float(ang[order][np.searchsorted(cum, cum[-1] / 2)])


def find_box(gray, dpi: int):
    """Return the 4 corners (TL, TR, BR, BL, in reading orientation) of the
    identification box in the grayscale page image and its Layout, or None."""
    px_per_pt = dpi / 72.0
    exp_w, exp_h = BOX_W * px_per_pt, BOX_H * px_per_pt

    _, bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)

    # Deskew the page so that the frame lines are horizontal and vertical:
    # the morphological filters below then keep them whole.
    skew = estimate_skew(bw, exp_w / 2)
    hgt, wid = bw.shape
    rot = cv2.getRotationMatrix2D((wid / 2, hgt / 2), skew, 1.0)
    bw = cv2.warpAffine(bw, rot, (wid, hgt), flags=cv2.INTER_NEAREST,
                        borderValue=0)

    def opened(close, kernel):
        # Bridge small breaks in the scanned lines, then keep only the
        # straight lines at least `kernel` long (this drops the handwriting).
        k = cv2.getStructuringElement(cv2.MORPH_RECT, close)
        m = cv2.morphologyEx(bw, cv2.MORPH_CLOSE, k)
        k = cv2.getStructuringElement(cv2.MORPH_RECT, kernel)
        return cv2.morphologyEx(m, cv2.MORPH_OPEN, k)

    vl = opened((1, 9), (1, max(int(0.35 * exp_h), 3)))
    hl = opened((9, 1), (max(int(0.2 * exp_w), 3), 1))
    # Tolerate a residual skew of the horizontal lines of a pixel or two.
    hl = cv2.dilate(hl, np.ones((5, 1), np.uint8))

    # Candidate left/right sides of the frame: vertical segments at most as
    # long as the box (they may be shorter: the frame is often broken).
    n, _, stats, _ = cv2.connectedComponentsWithStats(vl)
    sides = []
    for x, y, w, h, _ in stats[1:]:
        if w <= 0.1 * exp_h and h <= 1.1 * BOX_H_MAX * px_per_pt:
            sides.append((x + w / 2, y, y + h))

    best, best_layout, best_score = None, LAYOUTS[0], math.inf
    for xa, ya0, ya1 in sides:
        for xb, yb0, yb1 in sides:
            if not 0.8 * exp_w < xb - xa < 1.2 * exp_w:
                continue
            if min(ya1, yb1) - max(ya0, yb0) < 0.3 * BOX_H_MIN * px_per_pt:
                continue
            # The top and bottom of the frame: two rows, at a distance given
            # by one of the layouts, well covered by horizontal lines
            # between the sides and close to the ends of the latter.
            w = xb - xa
            cols = hl[:, int(round(xa)):int(round(xb)) + 1]
            cov = (cols > 0).mean(axis=1)
            # Because of the dilation, cov is constant around a line: the
            # smoothed coverage is the largest at its centre.
            peak = np.convolve(cov, np.ones(5) / 5, mode="same")
            y0, y1 = min(ya0, yb0), max(ya1, yb1)
            r = int(0.25 * exp_h)
            rows = np.flatnonzero(cov >= 0.5)
            tops = rows[np.abs(rows - y0) <= r]
            bottoms = rows[np.abs(rows - y1) <= r]
            if len(tops) == 0 or len(bottoms) == 0:
                continue
            top, bottom = np.meshgrid(tops, bottoms, indexing="ij")
            h = bottom - top
            # The sides may be broken (hence too short) but should not go
            # past the top and the bottom.
            over = np.maximum(top - y0, 0) + np.maximum(y1 - bottom, 0)
            under = np.maximum(y0 - top, 0) + np.maximum(bottom - y1, 0)
            base = (abs(w / exp_w - 1) + (2 - peak[top] - peak[bottom])
                    + (over + 0.5 * under) / exp_h)
            for layout in LAYOUTS:
                err = np.abs(h / (layout.height * w / BOX_W) - 1)
                score = np.where(err <= H_TOL, base + err, math.inf)
                k = np.unravel_index(np.argmin(score), score.shape)
                if score[k] < best_score:
                    best_score, best_layout = score[k], layout
                    best = np.array([[xa, top[k]], [xb, top[k]],
                                     [xb, bottom[k]], [xa, bottom[k]]],
                                    dtype=np.float64)

    if best is None:
        return None

    # Back to the coordinates of the (skewed) page image.
    inv = cv2.invertAffineTransform(rot)
    tl, tr, br, bl = (best @ inv[:, :2].T + inv[:, 2]).astype(np.float32)
    # The box lives in the top half of the page; if it is found in the
    # bottom half, the sheet was scanned upside down: swap the corners.
    if (tl[1] + br[1]) / 2 > hgt / 2:
        tl, tr, br, bl = br, bl, tl, tr
    return np.array([tl, tr, br, bl], dtype=np.float32), best_layout


def box_to_image(corners, u, v):
    """Map box-relative coordinates (u, v) in [0,1]^2 to image pixels."""
    tl, tr, br, bl = corners
    top = tl + (tr - tl) * u
    bottom = bl + (br - bl) * u
    return top + (bottom - top) * v


def zone_polygon(corners, zone):
    u0, v0, u1, v1 = zone
    poly = [box_to_image(corners, u, v)
            for u, v in [(u0, v0), (u1, v0), (u1, v1), (u0, v1)]]
    return np.round(np.array(poly)).astype(np.int32)


def red_ink(img):
    """Mask of the red pixels (grader's annotations) of an RGB image."""
    r, g, b = (img[:, :, k].astype(np.int16) for k in range(3))
    red = (r - np.maximum(g, b) > 40).astype(np.uint8)
    return cv2.dilate(red, np.ones((3, 3), np.uint8)) > 0  # keep the edges


def erase_fields(img, corners, layout: Layout):
    for zone in layout.erase_zones():
        cv2.fillPoly(img, [zone_polygon(corners, zone)], (255, 255, 255))
    mask = np.zeros(img.shape[:2], np.uint8)
    for zone in layout.outside_zones():
        cv2.fillPoly(mask, [zone_polygon(corners, zone)], 1)
    img[(mask > 0) & ~red_ink(img)] = 255


DETECT_DPI = 200    # resolution at which the identification box is searched


def render(page, dpi):
    """The page as an RGB image (numpy array) at the given resolution."""
    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB)
    return np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w, 3).copy()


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
