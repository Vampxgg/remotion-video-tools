"""Recognize line crops in white-background JD screenshots in one batch.
No DOM text is passed to the recognizer. Return None for ambiguous page layouts.
"""

from difflib import SequenceMatcher
from unicodedata import normalize

import numpy as np
from PIL import Image

from .ocr import compact, engine, recognize


def line_boxes(gray):
    if np.mean(gray > 242) < 0.55:
        return []
    ink = gray < 196
    spans = np.flatnonzero(np.diff(np.r_[False, ink.any(axis=1), False])).reshape(-1, 2)
    bands = []
    for y, end in spans:
        if bands and y - bands[-1][1] <= 3:
            bands[-1][1] = end
        else:
            bands.append([y, end])
    bounds = []
    for i, (y, end) in enumerate(bands):
        if not 6 <= end - y <= 38:
            return []
        xs = np.flatnonzero(ink[y:end].any(axis=0))
        if len(xs) < 2:
            return []
        pad = 3
        top = max(0, y - pad, (y + bands[i - 1][1]) // 2 if i else 0)
        bottom = min(
            len(gray),
            end + pad,
            (end + bands[i + 1][0]) // 2 if i + 1 < len(bands) else len(gray),
        )
        bounds.append(
            tuple(
                map(
                    int,
                    (
                        max(0, xs[0] - pad),
                        top,
                        min(gray.shape[1], xs[-1] + 1 + pad),
                        bottom,
                    ),
                )
            )
        )
    return bounds


def verified_lines(path, visible):
    """Fallback on uncertain recognition, including a missing prefix or suffix."""

    def clean(s):
        return compact(normalize("NFKC", s))

    lines = read_lines(path)
    if lines and min(l["confidence"] for l in lines) >= 0.9:
        a = clean(visible)
        b = clean("".join(l["text"] for l in lines))
        if (
            a
            and a[:12] == b[:12]
            and a[-12:] == b[-12:]
            and len(a) + len(b) <= 12000
            and SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.98
        ):
            return [dict(l, method="projection") for l in lines]
    return [dict(l, method="detector") for l in recognize(path)]


def read_lines(path):
    with Image.open(path) as source:
        bounds = line_boxes(np.asarray(source.convert("L")))
        if not bounds:
            return None
        image = np.asarray(source.convert("RGB"))[:, :, ::-1]
        crops = [np.ascontiguousarray(image[y:b, x:r]) for x, y, r, b in bounds]
    read, _ = engine().text_rec(crops)
    if len(read) != len(bounds) or any(not text.strip() for text, score in read):
        return None
    return [
        {
            "box": [[x, y], [r, y], [r, b], [x, b]],
            "text": text.strip(),
            "confidence": float(score),
        }
        for (x, y, r, b), (text, score) in zip(bounds, read)
    ]
