from urllib.parse import urlencode

from utils import boss_filters, region_map

from .labels import LABELS
from .schema import Halt, key, split_jd


def query(word, code, filters):
    city = region_map.city_for_boss_code(code)
    if not city or set(filters) - LABELS.keys() or not word.strip():
        raise Halt("无法核对搜索词、城市编码或筛选条件", "invalid_parameter")
    params = dict(filters, city=code, query=word, page=1)
    return {
        "city": city,
        "city_labels": region_map.city_labels(city),
        "word": word,
        "url": "https://www.zhipin.com/web/geek/jobs?" + urlencode(params),
        "filters": {LABELS[k]: len(v.split(",")) for k, v in filters.items()},
        "industry_codes": filters["industry"].split(",")
        if filters.get("industry")
        else [],
    }


class UnconfirmedFilter(Halt):
    """A single candidate lacks evidence for a requested filter."""


def check_fields(row, city, filters, *, allow_missing=False):
    if (row.get("city") or "").strip() not in region_map.city_labels(city):
        raise Halt("岗位城市与搜索条件不符")
    for dim, field in (
        ("education", "degree"),
        ("experience", "experience"),
        ("district", "district"),
    ):
        wanted = filters.get(boss_filters.field_name(dim))
        if allow_missing and not row.get(field):
            continue
        if wanted and boss_filters.map_value(
            dim, row.get(field), city
        ) not in wanted.split(","):
            raise UnconfirmedFilter("无法核验岗位筛选条件 " + field)


def flat_job(row, word, code, page, include_raw):
    if not key(row.get("url")) or not row.get("title"):
        raise Halt("缺少公开岗位 ID 或标题")
    parts = split_jd(row.get("jd"))
    job = {
        "encrypt_job_id": key(row["url"]),
        "job_name": row.get("title"),
        "keyword": word,
        "page": page,
        "company_name": row.get("company"),
        "company_industry": row.get("industry"),
        "company_scale": row.get("scale"),
        "company_stage": row.get("stage"),
        "brand_logo": row.get("logo"),
        "salary": row.get("salary"),
        "city": row.get("city"),
        "district": row.get("district"),
        "business_district": row.get("business"),
        "experience": row.get("experience"),
        "degree": row.get("degree"),
        "skills": row.get("skills"),
        "labels": row.get("labels"),
        "welfare": row.get("benefits"),
        "publish_date": row.get("published"),
        "job_description": row.get("jd"),
        "responsibilities": parts.get("responsibilities"),
        "requirements": parts.get("requirements"),
        "description_status": "success" if row.get("jd") else "not_requested",
        "detail_url": row["url"],
        "query_city_code": code,
    }
    if include_raw:
        job["raw"] = row.copy()
    return job
