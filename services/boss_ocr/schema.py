import re
from urllib.parse import urlsplit


class Halt(RuntimeError):
    def __init__(self, message, code="boss_page_invalid"):
        super().__init__(message)
        self.code = code


def key(url):
    u = urlsplit(url or "")
    m = re.fullmatch(r"/job_detail/([a-zA-Z0-9_~-]{1,100})\.html", u.path)
    if u.scheme == "https" and u.netloc == "www.zhipin.com" and m:
        return m[1]


def salary(text):
    m = re.fullmatch(
        r"\s*(\d+(?:\.\d+)?)\s*[kK]?\s*[-~–—至]\s*(\d+(?:\.\d+)?)\s*[kK](?:\s*[·•xX*]\s*(\d{2})薪)?\s*",
        text or "",
    )
    lo = hi = months = None
    if m and float(m[1]) <= float(m[2]):
        lo, hi = float(m[1]), float(m[2])
        months = int(m[3]) if m[3] else None
    return {"text": text or None, "min": lo, "max": hi, "months": months}


def split_jd(text):
    sections = re.split(
        r"(?m)^\s*(?:[一二三四五六\d]+[、.]\s*)?[【\[]?(岗位职责|工作职责|工作内容|任职要求|职位要求|岗位要求|任职资格)[】\]]?\s*[:：]?\s*",
        text or "",
    )
    parts = {}
    for title, body in zip(sections[1::2], sections[2::2]):
        parts[
            "requirements" if "要求" in title or "资格" in title else "responsibilities"
        ] = body.strip() or None
    return parts
