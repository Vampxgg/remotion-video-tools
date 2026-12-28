import re
from difflib import SequenceMatcher
from functools import lru_cache


@lru_cache(maxsize=1)
def engine():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR(intra_op_num_threads=3, inter_op_num_threads=1)


def recognize(path):
    from PIL import Image, ImageOps

    lines = []
    with Image.open(path) as source:
        w, h = source.size
        for start in range(0, h, 1400):
            top = max(start - 90, 0)
            crop = source.crop((0, top, w, min(h, start + 1490))).convert("RGB")
            if min(crop.size) < 48:
                scale = 2
                crop = crop.resize((crop.width * scale, crop.height * scale))
            else:
                scale = 1
            # Leave room around tight text boxes, then return original image coordinates.
            pad = 16
            crop = ImageOps.expand(crop, border=pad, fill="white")
            boxes, _ = engine()(crop)
            for box, text, confidence in boxes or []:
                coords = [
                    [
                        round(max(0, min(w, (x - pad) / scale)), 2),
                        round(max(0, min(h, top + (y - pad) / scale)), 2),
                    ]
                    for x, y in box
                ]
                center = sum(y for x, y in coords) / len(coords)
                if start <= center < start + 1400 and text.strip():
                    lines.append(
                        {
                            "box": coords,
                            "text": text.strip(),
                            "confidence": float(confidence),
                        }
                    )
    return lines


def compact(s):
    return re.sub(r"\s+", "", s).casefold()


def reconcile(row, results, threshold=0.9):
    row = row.copy()
    issues = []
    filled = []
    for area, lines in results.items():
        name = area.rstrip("0123456789")
        if not lines:
            issues.append([name, "未识别到文字"])
            continue
        text = "\n".join(x["text"] for x in lines)
        score = min(x["confidence"] for x in lines)
        fields = {name: text if name == "jd" else text.replace("\n", "")}
        if name == "conditions":
            fields = {}
            for field, pattern in (
                ("degree", r"学历不限|本科|大专|中专|硕士|博士|高中|初中及以下|中技"),
                (
                    "experience",
                    r"经验不限|在校/应届|应届生|\d+(?:-\d+)?年(?:以上|以内)?",
                ),
            ):
                match = re.search(pattern, text)
                if match:
                    fields[field] = match[0]
        elif name == "city":
            fields = dict(
                zip(["city", "district", "business"], re.split("[·•\n]", text))
            )
        elif name in ("skills", "benefits"):
            fields = {name: [x["text"] for x in lines]}
        for field, value in fields.items():
            if not value:
                continue
            if score < threshold:
                issues.append([field, "置信度不足"])
                continue
            old = row.get(field)
            if not old:
                row[field] = value
                filled.append(field)
                continue
            a, b = [
                compact("".join(v) if isinstance(v, list) else v) for v in (old, value)
            ]
            if a != b and (
                field != "jd"
                or len(a) + len(b) > 12000
                or SequenceMatcher(None, a, b, autojunk=False).ratio() < 0.98
            ):
                issues.append([field, "可见文字与 OCR 冲突"])
    return row, issues, filled
