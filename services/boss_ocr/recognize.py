"""Verify one capture without retaining screenshots or accessing any database."""

import io
import re
from hashlib import sha256
from pathlib import Path
from unicodedata import normalize

from PIL import Image, ImageChops, ImageOps, ImageStat

from .ego_lines import verified_lines
from .ocr import compact, recognize, reconcile
from .schema import CaptureRejected, key, salary


def digest(data):
    return sha256(data).hexdigest()


def merge_segments(base, boxes):
    """Only join exact viewport offsets with matching non-blank overlap."""
    if not boxes or len(boxes) > 30:
        raise CaptureRejected("正文截图数量异常")
    width, total = boxes[0]["width"], boxes[0]["total"]
    if not (1 <= width <= 4096 and 1 <= total <= 30000 and width * total <= 40000000):
        raise CaptureRejected("正文尺寸异常")
    canvas = Image.new("RGB", (width, total), "white")
    end = 0
    for i, b in enumerate(boxes):
        top, height = b["offset"], b["height"]
        if (
            b["total"] != total
            or b["width"] != width
            or top != (end - 64 if i else 0)
            or not end < top + height <= total
        ):
            raise CaptureRejected("正文片段断裂")
        with Image.open(f"{base}-{i}.png") as source:
            im = source.convert("RGB")
        if im.size != (width, height):
            raise CaptureRejected(
                f"正文截图尺寸异常，片段 {i + 1} 预期 {width}×{height}，实际 {im.width}×{im.height}"
            )
        contrast = ImageStat.Stat(im.convert("L")).stddev[0]
        if contrast < 3:
            raise CaptureRejected(
                f"正文截图像素异常，片段 {i + 1} 灰度标准差 {contrast:.2f}，最低要求 3"
            )
        if i:
            old = canvas.crop((0, top, width, end)).convert("L")
            new = im.crop((0, 0, width, 64)).convert("L")
            if (
                ImageStat.Stat(old).stddev[0] < 6
                or ImageStat.Stat(ImageChops.difference(old, new)).mean[0] > 2
            ):
                raise CaptureRejected("正文片段重叠不一致")
        canvas.paste(im, (0, top))
        end = top + height
    if end != total:
        raise CaptureRejected("正文不完整")
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def evidence(card, result, base):
    row = result["row"]
    jid = key(card.get("url"))
    if not jid or any(key(r.get("url")) != jid for r in [row, result["card"]]):
        raise CaptureRejected("列表与详情 ID 不匹配")
    for f in (
        "title",
        "salary",
        "company",
        "company_url",
        "city",
        "degree",
        "experience",
    ):
        vals = {compact(x[f]) for x in (card, result["card"], row) if x.get(f)}
        if f == "salary":
            vals = {v for v in vals if not re.search(r"[\ue000-\uf8ff]", v)}
        if len(vals) > 1:
            evidence_text=" / ".join(compact(x.get(f) or "")[:40] for x in (card,result["card"],row)) if f=="title" else ""
            raise CaptureRejected(f"同岗字段发生变化 {f} {evidence_text}")
    if not row.get("title") or not row.get("jd") or row.get("clipped"):
        raise CaptureRejected("标题或正文缺失")
    shots = {"jd": merge_segments(base, result["frames"])}
    for k in ("title", "salary"):
        if k in result["headers"]:
            shots[k] = Path(f"{base}-{k}.png").read_bytes()
    merged = {**card, **{k: v for k, v in row.items() if v and k != "clipped"}}
    if result.get("titleClipped") and row["title"] == card.get("title") == result[
        "card"
    ].get("title"):
        merged["_title_clipped"] = True
    return merged, shots


def retry_reading(st, raw, scales, area, line=None, *, single_line=False):
    """Re-read the same pixels twice. Keep original OCR and each pass as separate evidence."""
    with Image.open(io.BytesIO(raw)) as image:
        if line:
            xs, ys = zip(*line["box"])
            image = image.crop(
                (
                    max(0, min(xs) - 4),
                    max(0, min(ys) - 3),
                    min(image.width, max(xs) + 4),
                    min(image.height, max(ys) + 3),
                )
            )
        attempts = []
        for scale in scales:
            scaled = image.resize(
                (round(image.width * scale), round(image.height * scale)),
                Image.Resampling.LANCZOS,
            )
            stream = io.BytesIO()
            if single_line:
                # A tight salary crop already contains exactly one text line.
                scaled = ImageOps.expand(scaled.convert("RGB"), border=4, fill="white")
                scaled.save(stream, "PNG")
            else:
                ImageOps.autocontrast(ImageOps.grayscale(scaled)).save(stream, "PNG")
            sha = digest(stream.getvalue())
            if sha in st:
                extra = st[sha]
            else:
                if single_line:
                    from .ocr import engine

                    reads, _ = engine()(scaled, use_det=False, use_cls=False)
                    w, h = scaled.size
                    extra = [
                        {
                            "text": t,
                            "confidence": float(conf),
                            "box": [[0, 0], [w, 0], [w, h], [0, h]],
                        }
                        for t, conf in reads or []
                    ]
                else:
                    extra = recognize(io.BytesIO(stream.getvalue()))
                st[sha] = extra
            attempts.append({"scale": scale, "sha": sha, "lines": extra})
    evidence = {"area": area, "box": line["box"] if line else None, "reads": attempts}
    if single_line:
        evidence["mode"] = "single_line"
    valid = [
        a["lines"][0]
        for a in attempts
        if len(a["lines"]) == 1 and a["lines"][0]["confidence"] >= 0.9
    ]
    if len(valid) != 2 or compact(valid[0]["text"]) != compact(valid[1]["text"]):
        return None, evidence
    return valid[0], evidence


def validate_ocr(shots, row):
    st = {}
    lines = {}
    for area, png in shots.items():
        stream = io.BytesIO(png)
        lines[area] = (
            verified_lines(stream, row["jd"]) if area == "jd" else recognize(stream)
        )
    visible = dict(row)
    if re.search(r"[\ue000-\uf8ff]", visible.get("salary") or ""):
        visible["salary"] = None

    def canon(t):
        return normalize("NFKC", t).replace("⼀", "一")

    checks = {
        a: [{**v, "text": canon(v["text"])} for v in values]
        for a, values in lines.items()
    }
    for k in ("title", "jd"):
        if visible.get(k):
            visible[k] = canon(visible[k])
    rechecks = []
    for i, line in enumerate(checks.get("jd", [])):
        if line["confidence"] >= 0.9 or not line.get("box") or len(rechecks) >= 4:
            continue
        again, rec = retry_reading(st, shots["jd"], (3, 4), "jd", line)
        rechecks.append(rec)
        if again and compact(canon(again["text"])) in compact(visible.get("jd") or ""):
            checks["jd"][i] = {
                **line,
                "text": canon(again["text"]),
                "confidence": again["confidence"],
            }
    wages = checks.get("salary", [])
    if "salary" in shots and (len(wages) != 1 or wages[0]["confidence"] < 0.9):
        if visible.get("salary"):
            again, rec = retry_reading(
                st, shots["salary"], (2, 3), "salary", single_line=True
            )
        else:
            again, rec = retry_reading(st, shots["salary"], (2.5, 3), "salary")
        rechecks.append(rec)
        checks["salary"] = [again] if again else []
    merged, issues, filled = reconcile(visible, checks)
    verified_prefix = False
    if row.get("title"):
        merged["title"] = row["title"]
        merged.pop("_title_clipped", None)
        titles = checks.get("title", [])
        if (
            row.get("_title_clipped")
            and titles
            and min(x["confidence"] for x in titles) >= 0.90
        ):
            prefix = compact("".join(x["text"] for x in titles)).rstrip(".…")
            if len(prefix) >= 8 and compact(visible["title"]).startswith(prefix):
                verified_prefix = True
                issues = [i for i in issues if i != ["title", "可见文字与 OCR 冲突"]]
    if "salary" in filled:
        merged["salary"] = re.sub(r"\s+", "", merged["salary"])
        if salary(merged["salary"])["min"] is None and not re.fullmatch(
            r"(薪资)?面议|\d+(?:-\d+)?元/(?:天|时|小时)", merged["salary"]
        ):
            issues.append(["salary", "无法核验截图薪资"])
    if "title" not in shots:
        issues.append(["title", "无标题截图证据"])
    if any(not merged.get(k) for k in ("title", "company", "city", "salary", "jd")):
        issues.append(["row", "关键字段缺失"])
    return merged, {
        "issues": issues,
        "filled": filled,
        "verified_title_prefix": verified_prefix,
        "rechecks": rechecks,
        "images": {k: digest(v) for k, v in shots.items()},
    }
