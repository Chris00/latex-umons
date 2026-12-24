"""Compare words handwritten by the same person on different days.

Each image is described by a sequence of local stroke orientations, from left
to right.  Two sequences are compared by dynamic time warping: a word may be
stretched, but its strokes must come in the same order.  This does not read
the words, hence works for the worst handwritings provided they are regular.
"""

import cv2
import numpy as np

HEIGHT = 48         # of the normalized images
STEP = 6            # width described by an element of the sequence
CELLS, BINS = 6, 8  # vertical cells, orientations

# Logarithm of the likelihood ratio "same person" / "other person" as a
# function of the distance: a - b * distance.  Fitted on 163 samples of 47
# public signatures (rakshitdabral/Signature-Verification-Dataset).  It is
# bounded: one may write differently, or two persons similarly.
LLR_A, LLR_B = 16.5, 38.5
LLR_MIN, LLR_MAX = -4.0, 7.0


def _ink(img):
    """Binary image of the ink, without specks, or None."""
    # The printed rulers (option of tests.cls) are lighter than this.
    ink = (img.min(axis=2) < 115).astype(np.uint8)
    _, labels, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    area = stats[1:, cv2.CC_STAT_AREA]
    if len(area) == 0:
        return None
    keep = np.r_[False, area >= 0.02 * area.max()]
    ink = keep[labels].astype(np.uint8)
    x, y, w, h = cv2.boundingRect(ink)
    return ink[y:y + h, x:x + w]


def _normalize(ink):
    """Same height, position and stroke width whatever the pen."""
    rows = ink.sum(axis=1)
    y = np.arange(len(rows))
    centre = (rows * y).sum() / rows.sum()
    spread = max(np.sqrt((rows * (y - centre)**2).sum() / rows.sum()), 1.0)
    # The height of the ink is not used: it depends on a few long strokes.
    scale = 2 * HEIGHT / (4 * spread)
    size = (max(int(ink.shape[1] * scale), HEIGHT),
            max(int(ink.shape[0] * scale), 8))
    big = cv2.resize(ink * 255, size, interpolation=cv2.INTER_AREA)
    big = (big > 90).astype(np.uint8)
    dist = cv2.distanceTransform(big, cv2.DIST_L2, 3)
    ridge = (dist >= cv2.dilate(dist, np.ones((3, 3))) - 0.01) & (big > 0)
    strokes = cv2.dilate(ridge.astype(np.float32), np.ones((5, 5)))
    move = np.array([[0.5, 0, 0], [0, 0.5, HEIGHT / 2 - centre * scale / 2]])
    return cv2.warpAffine(strokes, move, (max(size[0] // 2, 24), HEIGHT),
                          flags=cv2.INTER_AREA)


def features(img):
    """The sequence describing an RGB image, or None if it is empty."""
    ink = _ink(img)
    if ink is None:
        return None
    img = cv2.GaussianBlur(_normalize(ink), (0, 0), 1)
    img = cv2.copyMakeBorder(img, 2, 2, 2, 2, cv2.BORDER_CONSTANT)
    norm, angle = cv2.cartToPolar(cv2.Sobel(img, cv2.CV_32F, 1, 0),
                                  cv2.Sobel(img, cv2.CV_32F, 0, 1))
    angle = (angle % np.pi) / np.pi * BINS
    low = np.floor(angle)
    n = max(img.shape[1] // STEP, 2)
    seq = []
    for k in range(BINS):
        # Share each pixel between the two nearest orientations.
        part = norm * ((low % BINS == k) * (1 - angle + low)
                       + ((low + 1) % BINS == k) * (angle - low))
        part = cv2.GaussianBlur(part, (0, 0), STEP / 2)
        seq.append(cv2.resize(part, (n, CELLS), interpolation=cv2.INTER_AREA))
    seq = np.sqrt(np.maximum(np.concatenate(seq).T, 0))
    seq /= np.linalg.norm(seq, axis=1, keepdims=True) + 0.15
    return seq.astype(np.float32)


def distances(a, others):
    """Distances between the sequence a and each one of a list."""
    if not others:
        return np.zeros(0)
    lengths = np.array([len(b) for b in others])
    m, r = lengths.max(), len(others)
    padded = np.zeros((r, m, a.shape[1]), np.float32)
    for k, b in enumerate(others):
        padded[k, :len(b)] = b
    cost = np.maximum(1 - np.einsum("ik,rjk->ijr", a, padded), 0)
    prev = np.full((m + 1, r), np.inf)
    prev[0] = 0
    for row in cost:
        best = np.minimum(prev[:-1], prev[1:])
        prev = np.full((m + 1, r), np.inf)
        for j in range(m):
            prev[j + 1] = row[j] + np.minimum(best[j], prev[j])
    return prev[lengths, np.arange(r)] * 2 / (len(a) + lengths)


def log_ratio(distance):
    """Evidence (> 0) that a word was written by the same person."""
    return np.clip(LLR_A - LLR_B * distance, LLR_MIN, LLR_MAX)
