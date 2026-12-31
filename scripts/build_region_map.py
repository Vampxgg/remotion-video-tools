# -*- coding: utf-8 -*-
"""离线生成全量城市地域映射表 static/regions/region_map.json。

数据源（均免登录、公开）：
- BOSS 直聘：https://www.zhipin.com/wapi/zpCommon/data/city.json
    结构 省→市→区，省节点 name 即省份名，市节点 code 即 BOSS 搜索用编码。
- 智联招聘：https://dict.zhaopin.cn/dict/dictOpenService/getDict?dictNames=region_relation
    JSONP（var zpBaseData = ...），扁平节点数组，根 parentIntKey=489，
    城市节点 strKey 即搜索用 cityId，父节点为省份。

同省别名由 static/regions/region_aliases.json 维护，不在别名中存平台编码。

用法：
    python scripts/build_region_map.py --catalog-only   # 只生成对外目录
    python scripts/build_region_map.py --from-existing  # 仅用现有快照
    python scripts/build_region_map.py [--keep-raw]     # 重新下载
"""

import argparse
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

import httpx

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if __package__ in (None, ""):
    sys.path.insert(0, str(_PROJECT_ROOT))

from utils.region_labels import district_table, index_cities

_OUT_DIR = _PROJECT_ROOT / "static" / "regions"
_OUT_FILE = _OUT_DIR / "region_map.json"

BOSS_URL = "https://www.zhipin.com/wapi/zpCommon/data/city.json"
ZHILIAN_URL = (
    "https://dict.zhaopin.cn/dict/dictOpenService/getDict?dictNames=region_relation"
)
ZHILIAN_ROOT_KEY = 489  # 中国根节点 parentIntKey
MUNICIPALITIES = {"北京", "上海", "天津", "重庆"}

_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def _fetch(url: str) -> bytes:
    with httpx.Client(timeout=30.0, headers=_HEADERS, follow_redirects=True) as client:
        resp = client.get(url)
        resp.raise_for_status()
        return resp.content


def _insert(cities: dict, name: str, entry: dict) -> None:
    if not entry.get("province") or (name in cities and cities[name] != entry):
        raise ValueError(f"地区缺少省份或名称冲突: {name} {cities.get(name)} / {entry}")
    cities[name] = entry


def _parse_boss(raw: bytes) -> Dict[str, Dict[str, Any]]:
    """BOSS city.json -> {city: {province, boss_code}}。"""
    data = json.loads(raw.decode("utf-8"))
    province_nodes = (data.get("zpData") or {}).get("cityList") or []
    cities: Dict[str, Dict[str, Any]] = {}
    for prov in province_nodes:
        province = prov.get("name")
        for city in prov.get("subLevelModelList") or []:
            name = city.get("name")
            code = city.get("code")
            if not name or code is None:
                continue
            entry = {"province": province, "boss_code": int(code)}
            _insert(cities, name, entry)
    return cities


def _parse_zhilian(raw: bytes) -> Dict[str, Dict[str, Any]]:
    """智联 region_relation JSONP -> {city: {province, zhilian_id}}。"""
    text = raw.decode("utf-8")
    start = text.index("[")
    end = text.rindex("]") + 1
    nodes = json.loads(text[start:end])

    by_int_key: Dict[int, Dict[str, Any]] = {}
    province_keys: Dict[int, str] = {}
    for n in nodes:
        ik = n.get("intKey")
        if ik is None:
            continue
        by_int_key[ik] = n
        if n.get("parentIntKey") == ZHILIAN_ROOT_KEY:
            province_keys[ik] = n.get("value")

    cities: Dict[str, Dict[str, Any]] = {}

    def _add(name: str, province: str, str_key: Any) -> None:
        if not name or str_key is None:
            return
        entry = {"province": province, "zhilian_id": str(str_key)}
        _insert(cities, name, entry)

    # 直辖市：省节点本身即城市
    for ik, province in province_keys.items():
        if province in MUNICIPALITIES:
            node = by_int_key[ik]
            _add(province, province, node.get("strKey"))

    # 普通城市：父节点为省节点
    for n in nodes:
        parent = n.get("parentIntKey")
        if parent in province_keys:
            _add(n.get("value"), province_keys[parent], n.get("strKey"))

    return cities


def _split_sources(cities: dict) -> tuple[dict, dict]:
    """从旧版或合并后的快照还原各平台原始名称，不把别名当作平台数据。"""
    boss, zhilian = {}, {}
    for name, info in cities.items():
        for source, field, rows in (("boss", "boss_code", boss), ("zhilian", "zhilian_id", zhilian)):
            if info.get(field) is not None:
                _insert(rows, info.get(f"{source}_name", name),
                        {"province": info["province"], field: info[field]})
    return boss, zhilian


def _merge(
    boss: Dict[str, Dict[str, Any]],
    zhilian: Dict[str, Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """同省、同名优先。只合并明确别名和唯一互补的「市」后缀。"""
    groups = json.loads((_OUT_DIR / "region_aliases.json").read_text(encoding="utf-8"))
    canonical = {}
    for province, entries in groups.items():
        for name, aliases in entries.items():
            for label in [name, *aliases]:
                if (province, label) in canonical:
                    raise ValueError(f"别名重复: {province} {label}")
                canonical[province, label] = name

    for name in boss.keys() - zhilian.keys():
        province = boss[name]["province"]
        other = name.removesuffix("市") if name.endswith("市") else name + "市"
        if (other in zhilian and other not in boss and zhilian[other]["province"] == province
                and (province, name) not in canonical and (province, other) not in canonical):
            canonical[province, name] = other

    cities = {}
    owners = {}
    for platform, field, rows in (("boss", "boss_code", boss), ("zhilian", "zhilian_id", zhilian)):
        seen = set()
        for label, row in rows.items():
            province, code = row["province"], row[field]
            name = canonical.get((province, label), label)
            entry = cities.setdefault(name, {"province": province, "boss_code": None, "zhilian_id": None})
            if not province or entry["province"] != province or entry[field] is not None or code in seen:
                raise ValueError(f"地区或编码冲突: {platform} {province} {label} {code} -> {name}")
            seen.add(code)
            entry[field] = code
            if name != label:
                entry[f"{platform}_name"] = label

    for name, entry in cities.items():
        aliases = set(groups.get(entry["province"], {}).get(name, []))
        aliases.update(entry.get(f"{source}_name", name) for source in ("boss", "zhilian"))
        aliases.discard(name)
        for label in [name, *aliases]:
            if owners.setdefault(label, name) != name:
                raise ValueError(f"跨地区别名冲突: {label}")
        if aliases:
            entry["aliases"] = sorted(aliases)
            for source, field in (("boss", "boss_code"), ("zhilian", "zhilian_id")):
                if entry[field] is not None:
                    entry.setdefault(f"{source}_name", name)
    return dict(sorted(cities.items()))


def build_catalog(cities: dict) -> dict:
    """仅导出独立搜索范围和筛选能力，平台编码留在采集端。"""
    platforms = (("boss", "boss_zhipin", "boss_code"), ("zhilian", "zhilian", "zhilian_id"))
    tables = {
        key: json.loads((_OUT_DIR.parent / key / "filters.json").read_bytes())["district"]
        for key, _, _ in platforms
    }
    index = index_cities(cities)
    rows, districts = [], {}
    for name in sorted(cities):
        info = index[name]
        province = info["province"]
        if province in MUNICIPALITIES and name != province:
            continue
        sources, options = [], {}
        for key, source, field in platforms:
            if info[field] is None:
                continue
            sources.append(source)
            table = tables[key]
            by_city = table["by_city"]
            values = district_table(name, key, by_city, info)
            if not values:
                values = by_city.get(table.get("city_aliases", {}).get(name), {})
            for district in sorted(values):
                options.setdefault(district, []).append(source)
        rows.append(dict(province=province, city=name, sources=sources,
                         aliases=sorted(set(info["labels"]) - {name})))
        if options:
            districts[f"{province}/{name}"] = options
    payload = {"cities": rows, "districts": districts}
    content = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {"version": hashlib.sha256(content.encode()).hexdigest(), **payload}


def export_catalog(catalog: dict) -> None:
    path = _OUT_FILE.with_name("region_catalog.json")
    path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"已导出 {len(catalog['cities'])} 个地区至 {path}")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="生成全量城市地域映射表")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--keep-raw", action="store_true", help="下载并另存两份原始响应快照")
    mode.add_argument("--from-existing", action="store_true", help="离线重建，保留原始快照时间和来源")
    mode.add_argument("--catalog-only", action="store_true", help="仅从现有地区及区县字典离线导出目录")
    args = parser.parse_args()
    if args.catalog_only:
        export_catalog(build_catalog(json.loads(_OUT_FILE.read_bytes())["cities"]))
        return 0
    if args.from_existing:
        snapshot = json.loads(_OUT_FILE.read_text(encoding="utf-8"))
        boss_cities, zhilian_cities = _split_sources(snapshot["cities"])
    else:
        boss_raw = _fetch(BOSS_URL)
        zhilian_raw = _fetch(ZHILIAN_URL)
        boss_cities = _parse_boss(boss_raw)
        zhilian_cities = _parse_zhilian(zhilian_raw)
        snapshot = {"generated_at": datetime.now().isoformat(timespec="seconds"),
                    "sources": {"boss": BOSS_URL, "zhilian": ZHILIAN_URL}}
    if not boss_cities or not zhilian_cities:
        raise ValueError("平台字典为空，终止生成")
    cities = _merge(boss_cities, zhilian_cities)

    provinces = sorted({c["province"] for c in cities.values() if c.get("province")})
    only_boss = sum(1 for c in cities.values() if c["boss_code"] and not c["zhilian_id"])
    only_zhilian = sum(1 for c in cities.values() if c["zhilian_id"] and not c["boss_code"])

    payload = {
        "generated_at": snapshot["generated_at"],
        "sources": snapshot["sources"],
        "counts": {
            "cities": len(cities),
            "provinces": len(provinces),
            "boss_cities": len(boss_cities),
            "zhilian_cities": len(zhilian_cities),
            "only_boss": only_boss,
            "only_zhilian": only_zhilian,
        },
        "provinces": provinces,
        "cities": cities,
    }

    catalog = build_catalog(cities)
    _OUT_DIR.mkdir(parents=True, exist_ok=True)
    _OUT_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    export_catalog(catalog)
    print(f"已写出 {_OUT_FILE}")
    print(
        f"  城市 {len(cities)} / 省份 {len(provinces)} "
        f"(BOSS {len(boss_cities)}, 智联 {len(zhilian_cities)}, "
        f"仅BOSS {only_boss}, 仅智联 {only_zhilian})"
    )

    if args.keep_raw:
        (_OUT_DIR / "_raw_boss_city.json").write_bytes(boss_raw)
        (_OUT_DIR / "_raw_zhilian_region.txt").write_bytes(zhilian_raw)
        print("已另存原始快照")

    # 抽样自检
    for sample in ("南充", "厦门", "深圳", "北京"):
        print(f"  样例 {sample}: {cities.get(sample)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
